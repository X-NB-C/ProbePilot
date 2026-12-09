"""MCU control bridge for STM32 (live pyOCD/CMSIS-DAP SWD) and ESP32 (UART) with graceful Replay fallback."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class McuControlResult:
    ok: bool
    family: str  # "stm32" | "esp32" | "ch32"
    transport: str  # "swd_live" | "uart_live" | "replay_sync"
    pin_name: str
    mode: str  # "blink" | "on" | "off" | "toggle"
    freq_hz: float
    active_level: str
    message: str
    wire_command: str
    expected_animation: dict[str, Any] = field(default_factory=dict)
    hardware_info: dict[str, Any] = field(default_factory=dict)
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_stm32_pin(pin_name: str) -> tuple[str, int] | None:
    m = re.search(r"P([A-K])(\d{1,2})", pin_name.upper())
    if not m:
        return None
    bit = int(m.group(2))
    if not (0 <= bit <= 15):
        return None
    return m.group(1), bit


def _parse_esp32_gpio(pin_name: str) -> int:
    m = re.search(r"(?:GPIO|IO)(\d{1,2})", pin_name.upper())
    if m:
        return int(m.group(1))
    m2 = re.search(r"(\d{1,2})", pin_name)
    return int(m2.group(1)) if m2 else 2


def _stm32_series(mcu_part: str) -> str:
    up = (mcu_part or "").upper()
    if "STM32H7" in up or "H743" in up or "H750" in up or "H7B0" in up:
        return "h7"
    if "STM32F4" in up or "STM32F7" in up or "STM32G4" in up or "STM32L4" in up:
        return "f4"
    return "f1"


def _stm32_gpio_regs(mcu_part: str, port_letter: str) -> dict[str, int | str]:
    """Return verified RCC clock-enable & GPIO register addresses for STM32F1 / F4 / H7."""
    idx = ord(port_letter.upper()) - ord("A")
    series = _stm32_series(mcu_part)
    if series == "h7":
        # RM0433 / stm32h743xx.h: D3_AHB1PERIPH_BASE = 0x58020000, RCC_BASE = 0x58024400, AHB4ENR = +0xE0
        base = 0x58020000 + idx * 0x400
        return {
            "series": "h7",
            "rcc_enr": 0x580244E0,
            "rcc_bit": idx,
            "base": base,
            "moder": base + 0x00,
            "otyper": base + 0x04,
            "idr": base + 0x10,
            "odr": base + 0x14,
            "bsrr": base + 0x18,
        }
    if series == "f4":
        base = 0x40020000 + idx * 0x400
        return {
            "series": "f4",
            "rcc_enr": 0x40023830,
            "rcc_bit": idx,
            "base": base,
            "moder": base + 0x00,
            "otyper": base + 0x04,
            "idr": base + 0x10,
            "odr": base + 0x14,
            "bsrr": base + 0x18,
        }
    # STM32F1xx default
    base = 0x40010800 + idx * 0x400
    return {
        "series": "f1",
        "rcc_enr": 0x40021018,
        "rcc_bit": idx + 2,
        "base": base,
        "crl": base + 0x00,
        "crh": base + 0x04,
        "idr": base + 0x08,
        "odr": base + 0x0C,
        "bsrr": base + 0x10,
    }


def _parse_lks32_pin(pin_name: str) -> tuple[int, int] | None:
    """Parse LKS32MC08x pin notation like `P0.11`, `P1.0`, `P2.12`, `P3.5`."""
    m = re.search(r"\bP([0-3])\.(\d{1,2})\b", (pin_name or "").upper())
    if not m:
        return None
    port_num, bit = int(m.group(1)), int(m.group(2))
    if 0 <= bit <= 15:
        return port_num, bit
    return None


def _lks32_gpio_regs(port_num: int) -> dict[str, int | str]:
    """LKS32MC08x verified GPIO0..GPIO3 register block (`0x40012000 + port * 0x40`)."""
    base = 0x40012000 + (port_num & 0x3) * 0x40
    return {
        "series": "lks32",
        "base": base,
        "pie": base + 0x00,
        "poe": base + 0x04,
        "pdi": base + 0x08,
        "pdo": base + 0x0C,
        "idr": base + 0x0C,  # PDO holds live driven output state even when PIE=0
        "odr": base + 0x0C,
        "pode": base + 0x18,
        "bsrr": base + 0x0C,  # Managed via atomic RMW on PDO when core halted
    }


def list_pyocd_probes() -> list[dict[str, str]]:
    """Return connected CMSIS-DAP / WCH-Link / ST-Link probes via pyOCD (non-blocking)."""
    try:
        from pyocd.core.helpers import ConnectHelper  # type: ignore

        probes = ConnectHelper.get_all_connected_probes(blocking=False) or []
        return [
            {
                "unique_id": str(getattr(p, "unique_id", "")),
                "description": str(getattr(p, "description", "CMSIS-DAP Probe")),
                "vendor": str(getattr(p, "vendor_name", "")),
                "product": str(getattr(p, "product_name", "")),
            }
            for p in probes
        ]
    except Exception:
        return []


def scan_mcu_interfaces() -> dict[str, Any]:
    """Scan connected SWD probes (CMSIS-DAP / ST-Link), CLI tools, and USB-Serial ports."""
    swd_tools = {
        "STM32_Programmer_CLI": shutil.which("STM32_Programmer_CLI"),
        "openocd": shutil.which("openocd"),
        "pyocd": shutil.which("pyocd"),
        "st-flash": shutil.which("st-flash"),
    }
    available_swd = {k: v for k, v in swd_tools.items() if v}
    pyocd_installed = False
    swd_probes: list[dict[str, str]] = []
    try:
        import pyocd  # type: ignore  # noqa: F401

        pyocd_installed = True
        swd_probes = list_pyocd_probes()
    except ImportError:
        pyocd_installed = False

    serial_ports: list[dict[str, str]] = []
    pyserial_ok = False
    try:
        import serial.tools.list_ports as list_ports  # type: ignore

        pyserial_ok = True
        for p in list_ports.comports():
            hwid = str(p.hwid or "")
            desc = str(p.description or "")
            if "BTHENUM" in hwid.upper() or "蓝牙" in desc or "BLUETOOTH" in desc.upper():
                continue
            serial_ports.append({"port": p.device, "description": desc, "hwid": hwid})
    except ImportError:
        pyserial_ok = False

    return {
        "swd_tools": available_swd,
        "pyocd_installed": pyocd_installed,
        "swd_probes": swd_probes,
        "swd_ready": len(swd_probes) > 0 or len(available_swd) > 0,
        "pyserial_installed": pyserial_ok,
        "serial_ports": serial_ports,
        "esp32_serial_ready": len(serial_ports) > 0,
    }


def _decode_cortex_cpuid(cpuid: int) -> str:
    part = (cpuid >> 4) & 0xFFF
    rev = (cpuid >> 20) & 0xF
    patch = cpuid & 0xF
    names = {
        0xC20: "Cortex-M0",
        0xC60: "Cortex-M0+",
        0xC23: "Cortex-M3",
        0xC24: "Cortex-M4",
        0xC27: "Cortex-M7",
        0xD21: "Cortex-M33",
    }
    return f"{names.get(part, f'ARM-0x{part:03X}')} r{rev}p{patch}"


def probe_swd_target(mcu_part: str = "") -> dict[str, Any]:
    """Connect briefly via pyOCD SWD, read CPUID + DBGMCU_IDCODE, and detect existing Flash firmware & run state."""
    try:
        from pyocd.core.helpers import ConnectHelper  # type: ignore
    except ImportError:
        return {"ok": False, "error": "未安装 pyocd（请运行 pip install pyocd）。"}

    # Pause any active blink session briefly so probes don't conflict
    _LIVE_BLINKER.stop()
    try:
        session = ConnectHelper.session_with_chosen_probe(
            blocking=False,
            target_override="cortex_m",
            options={"frequency": 400_000, "connect_mode": "attach", "resume_on_disconnect": True},
        )
        if session is None:
            return {"ok": False, "error": "未检测到已连接的 CMSIS-DAP / WCH-Link / ST-Link 烧录器。"}
        with session:
            target = session.target
            cpuid = target.read32(0xE000ED00)
            core_name = _decode_cortex_cpuid(cpuid)
            series = _stm32_series(mcu_part)
            if ((cpuid >> 4) & 0xFFF) == 0xC27:
                series = "h7"
            dbgmcu = 0
            try:
                dbgmcu = target.read32(0x5C001000 if series == "h7" else 0xE0042000)
            except Exception:
                pass
            dev_id = dbgmcu & 0xFFF
            chip_hint = {
                0x450: "STM32H742/H743/H750/H753",
                0x480: "STM32H7A3/H7B0/H7B3",
                0x410: "STM32F103 Medium-density",
                0x414: "STM32F103 High-density",
                0x413: "STM32F405/F407",
                0x431: "STM32F411",
            }.get(dev_id, mcu_part or f"DevID 0x{dev_id:03X}")

            # Read Flash Vector Table (0x08000000 for STM32/GD32, or 0x00000000 for LKS32/Cortex-M0/NXP/Nordic)
            flash_sp = 0xFFFFFFFF
            flash_reset = 0xFFFFFFFF
            core_state = "unknown"
            try:
                core_state = str(target.get_state()).split(".")[-1].lower()
            except Exception:
                pass
            for vbase in (0x08000000, 0x00000000):
                try:
                    sp = target.read32(vbase)
                    rv = target.read32(vbase + 4)
                    if sp not in (0xFFFFFFFF, 0x00000000) and (
                        (0x08000000 <= (rv & 0xFFFFFFFE) < 0x08400000)
                        or (0x00000010 <= (rv & 0xFFFFFFFE) < 0x00400000)
                    ):
                        flash_sp, flash_reset = sp, rv
                        break
                except Exception:
                    continue
            has_firmware = (
                flash_sp not in (0xFFFFFFFF, 0x00000000)
                and (
                    (0x08000000 <= (flash_reset & 0xFFFFFFFE) < 0x08400000)
                    or (0x00000010 <= (flash_reset & 0xFFFFFFFE) < 0x00400000)
                )
            )
            fw_summary = (
                f"检测到片内已有程序（{core_state.upper()} · SP=0x{flash_sp:08X} · Reset=0x{flash_reset:08X}）"
                if has_firmware
                else "片内 Flash 为空片 (0xFFFFFFFF)，建议先烧录测试固件"
            )
            return {
                "ok": True,
                "probe": str(session.probe.description),
                "unique_id": str(session.probe.unique_id),
                "cpuid": f"0x{cpuid:08X}",
                "core": core_name,
                "dbgmcu_idcode": f"0x{dbgmcu:08X}",
                "chip_detected": chip_hint,
                "series": series,
                "has_firmware": has_firmware,
                "core_state": core_state,
                "flash_sp": f"0x{flash_sp:08X}",
                "flash_reset": f"0x{flash_reset:08X}",
                "firmware_summary": fw_summary,
            }
    except Exception as exc:
        return {"ok": False, "error": f"SWD 握手失败（请检查板卡供电及 SWDIO/SWCLK/GND 接线）：{exc}"}


def monitor_live_gpio_pin(
    mcu_part: str,
    pin_name: str,
    active_level: str = "low",
    duration_sec: float = 2.4,
) -> dict[str, Any]:
    """Non-invasively sample a live running MCU's GPIO IDR over SWD to measure existing firmware's real blink frequency!"""
    try:
        from pyocd.core.helpers import ConnectHelper  # type: ignore
    except ImportError:
        return {"ok": False, "error": "未安装 pyocd。"}

    parsed_stm = _parse_stm32_pin(pin_name)
    parsed_lks = _parse_lks32_pin(pin_name)
    if not parsed_stm and not parsed_lks:
        return {"ok": False, "error": f"无法识别引脚名: {pin_name}"}
    _LIVE_BLINKER.stop()
    try:
        session = ConnectHelper.session_with_chosen_probe(
            blocking=False,
            target_override="cortex_m",
            options={"frequency": 400_000 if parsed_lks else 1_000_000, "connect_mode": "attach", "resume_on_disconnect": True},
        )
        if session is None:
            return {"ok": False, "error": "未检测到在线 SWD 烧录器。"}
        with session:
            target = session.target
            cpuid = target.read32(0xE000ED00)
            if parsed_lks:
                port_num, bit = parsed_lks
                regs = _lks32_gpio_regs(port_num)
            else:
                port_letter, bit = parsed_stm  # type: ignore[misc]
                eff_part = mcu_part or ("STM32H743" if ((cpuid >> 4) & 0xFFF) == 0xC27 else "")
                regs = _stm32_gpio_regs(eff_part, port_letter)
            idr_addr = int(regs["idr"])
            # Ensure target is running if previously halted
            try:
                if "HALTED" in str(target.get_state()).upper():
                    target.resume()
            except Exception:
                pass

            edges: list[float] = []
            samples_on = 0
            total_samples = 0
            last_on: bool | None = None
            t_start = time.perf_counter()
            while (time.perf_counter() - t_start) < duration_sec:
                now = time.perf_counter() - t_start
                val = target.read32(idr_addr)
                bit_hi = bool((val >> bit) & 1)
                is_on = (not bit_hi) if active_level == "low" else bit_hi
                total_samples += 1
                if is_on:
                    samples_on += 1
                if last_on is not None and is_on != last_on:
                    edges.append(now)
                last_on = is_on
                time.sleep(0.025)

            measured_hz = 0.0
            if len(edges) >= 2:
                # 2 edges = 1 full cycle
                span = edges[-1] - edges[0]
                if span > 0.05:
                    measured_hz = round(((len(edges) - 1) / 2.0) / span, 2)
            duty_pct = round((samples_on / max(total_samples, 1)) * 100.0, 1)
            if measured_hz > 0.05:
                summary = f"✅ 片内运行程序正在驱动 {pin_name} 以 {measured_hz:.2f} Hz 自动闪烁（占空比 {duty_pct}%，共捕获 {len(edges)} 次跳变）"
            elif duty_pct >= 95.0:
                summary = f"💡 {pin_name} 当前处于【常亮】状态（未检测到翻转）"
            else:
                summary = f"⚫ {pin_name} 当前处于【常灭】状态（未检测到翻转）"
            return {
                "ok": True,
                "pin_name": pin_name,
                "idr_addr": f"0x{idr_addr:08X}",
                "measured_freq_hz": measured_hz,
                "duty_pct": duty_pct,
                "edge_count": len(edges),
                "summary": summary,
            }
    except Exception as exc:
        return {"ok": False, "error": f"实时监测引脚失败：{exc}"}


def flash_firmware_via_swd(
    firmware_path: str | Path,
    archive_member: str | None = None,
    mcu_part: str = "",
    swd_freq_hz: int = 100_000,
) -> dict[str, Any]:
    """Flash a `.hex` or `.bin` firmware (standalone file or inside a `.zip`) via pyOCD SWD."""
    try:
        from pyocd.core.helpers import ConnectHelper  # type: ignore
        from pyocd.flash.file_programmer import FileProgrammer  # type: ignore
    except ImportError:
        return {"ok": False, "error": "未安装 pyocd，无法通过 SWD 烧录固件。"}

    src = Path(firmware_path).resolve()
    if not src.is_file():
        return {"ok": False, "error": f"固件文件不存在: {src}"}

    _LIVE_BLINKER.stop()

    # Map MCU part to pyOCD target name
    series = _stm32_series(mcu_part)
    pyocd_target = "stm32h743xx" if series == "h7" else ("stm32f407xx" if series == "f4" else "stm32f103rc")

    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        if archive_member and zipfile.is_zipfile(src):
            tmp_dir = tempfile.TemporaryDirectory()
            ext = Path(archive_member).suffix or ".hex"
            flash_file = Path(tmp_dir.name) / f"firmware{ext}"
            with zipfile.ZipFile(src) as zf:
                flash_file.write_bytes(zf.read(archive_member))
        else:
            # Copy to ASCII temp path so pyOCD never chokes on Chinese/space paths
            tmp_dir = tempfile.TemporaryDirectory()
            flash_file = Path(tmp_dir.name) / f"firmware{src.suffix.lower() or '.hex'}"
            flash_file.write_bytes(src.read_bytes())

        t0 = time.perf_counter()
        session = ConnectHelper.session_with_chosen_probe(
            blocking=False,
            target_override=pyocd_target,
            options={"frequency": swd_freq_hz, "connect_mode": "attach", "resume_on_disconnect": True},
        )
        if session is None:
            return {"ok": False, "error": "未检测到在线 CMSIS-DAP / WCH-Link / ST-Link 烧录器。"}
        with session:
            target = session.target
            target.halt()
            FileProgrammer(session).program(str(flash_file))
            target.reset_and_halt()
            target.resume()
            elapsed = round(time.perf_counter() - t0, 2)
            return {
                "ok": True,
                "target": pyocd_target,
                "probe": str(session.probe.description),
                "firmware": archive_member or src.name,
                "elapsed_sec": elapsed,
                "message": f"✅ 烧录成功！（{archive_member or src.name} -> {pyocd_target}，耗时 {elapsed}s，芯片已复位运行）",
            }
    except Exception as exc:
        return {"ok": False, "error": f"SWD 烧录失败（{pyocd_target}）：{exc}"}
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


class _LiveSwdBlinker:
    """Thread-safe live SWD register-level LED controller (no firmware needed!)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._seq = 0
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_info: dict[str, Any] = {}

    def _notify_locked(self) -> None:
        self._seq += 1
        self._cond.notify_all()

    def stop(self) -> None:
        with self._lock:
            self._stop_evt.set()
            t = self._thread
            self._thread = None
            self._active_info = {"running": False, "led_on": False}
            self._notify_locked()
        if t is not None and t.is_alive():
            t.join(timeout=2.5)

    def _configure_pin_output(self, target: Any, regs: dict[str, int | str], bit: int) -> None:
        if regs["series"] == "lks32":
            poe_addr = int(regs["poe"])
            pode_addr = int(regs["pode"])
            f_addr = int(regs["base"]) + 0x20 + (bit // 4) * 4
            shift = (bit % 4) * 4
            f_val = target.read32(f_addr)
            target.write32(f_addr, f_val & ~(0xF << shift))  # GPIO alternate function = 0
            pode = target.read32(pode_addr)
            target.write32(pode_addr, pode & ~(1 << bit))    # Push-pull
            poe = target.read32(poe_addr)
            target.write32(poe_addr, poe | (1 << bit))       # Output enable
            return

        rcc_enr = int(regs["rcc_enr"])
        rcc_bit = int(regs["rcc_bit"])
        enr_val = target.read32(rcc_enr)
        if not (enr_val & (1 << rcc_bit)):
            target.write32(rcc_enr, enr_val | (1 << rcc_bit))
            _ = target.read32(rcc_enr)  # Read-back barrier

        if regs["series"] in ("h7", "f4"):
            moder_addr = int(regs["moder"])
            otyper_addr = int(regs["otyper"])
            moder = target.read32(moder_addr)
            moder = (moder & ~(0b11 << (bit * 2))) | (0b01 << (bit * 2))  # General purpose output
            target.write32(moder_addr, moder)
            otyper = target.read32(otyper_addr)
            target.write32(otyper_addr, otyper & ~(1 << bit))  # Push-pull
        else:
            # STM32F1 CRL/CRH (0b0010 = Output 2MHz push-pull)
            cr_addr = int(regs["crl"]) if bit < 8 else int(regs["crh"])
            shift = (bit % 8) * 4
            cr = target.read32(cr_addr)
            cr = (cr & ~(0xF << shift)) | (0x2 << shift)
            target.write32(cr_addr, cr)

    @staticmethod
    def _write_bsrr_or_pdo(target: Any, is_lks: bool, addr: int, mask32: int) -> None:
        if not is_lks:
            target.write32(addr, mask32)
        else:
            set_hi = mask32 & 0xFFFF
            clr_lo = (mask32 >> 16) & 0xFFFF
            cur = target.read32(addr)
            target.write32(addr, (cur & ~clr_lo) | set_hi)

    def apply(
        self,
        mcu_part: str,
        port_letter: str,
        bit: int,
        mode: str,
        freq_hz: float,
        active_level: str,
        lks_port: int | None = None,
    ) -> dict[str, Any]:
        self.stop()
        try:
            from pyocd.core.helpers import ConnectHelper  # type: ignore
        except ImportError:
            return {"ok": False, "reason": "pyocd_not_installed"}

        is_lks = lks_port is not None
        pin_label = f"P{lks_port}.{bit}" if is_lks else f"P{port_letter}{bit}"
        session = ConnectHelper.session_with_chosen_probe(
            blocking=False,
            target_override="cortex_m",
            options={"frequency": 400_000 if is_lks else 1_000_000, "connect_mode": "attach", "resume_on_disconnect": True},
        )
        if session is None:
            return {"ok": False, "reason": "no_probe"}

        try:
            session.open()
            target = session.target
            cpuid = target.read32(0xE000ED00)
            core_name = _decode_cortex_cpuid(cpuid)
            if is_lks:
                regs = _lks32_gpio_regs(int(lks_port))
            else:
                eff_part = mcu_part
                if not eff_part and ((cpuid >> 4) & 0xFFF) == 0xC27:
                    eff_part = "STM32H743"
                regs = _stm32_gpio_regs(eff_part, port_letter)
            bsrr_addr = int(regs["bsrr"])
            on_mask = (1 << (bit + 16)) if active_level == "low" else (1 << bit)
            off_mask = (1 << bit) if active_level == "low" else (1 << (bit + 16))

            # Halt core while controlling LED directly via SWD so any flashed firmware doesn't overwrite GPIO
            if mode in ("on", "blink", "toggle"):
                try:
                    target.halt()
                except Exception:
                    pass
                self._configure_pin_output(target, regs, bit)

            if mode == "off":
                try:
                    target.halt()
                    self._configure_pin_output(target, regs, bit)
                    self._write_bsrr_or_pdo(target, is_lks, bsrr_addr, off_mask)
                    target.resume()
                finally:
                    session.close()
                return {
                    "ok": True,
                    "probe": str(session.probe.description),
                    "core": core_name,
                    "regs": regs,
                    "bsrr_addr": bsrr_addr,
                    "on_mask": on_mask,
                    "off_mask": off_mask,
                }

            if mode == "on":
                self._write_bsrr_or_pdo(target, is_lks, bsrr_addr, on_mask)
                _ = target.read32(int(regs["idr"]))
                with self._lock:
                    self._active_info = {
                        "running": False,
                        "pin": pin_label,
                        "pin_states": {pin_label: True},
                        "freq_hz": 0.0,
                        "led_on": True,
                        "toggle_count": 1,
                        "probe": str(session.probe.description),
                        "core": core_name,
                    }
                    self._notify_locked()
                session.close()
                return {
                    "ok": True,
                    "probe": str(session.probe.description),
                    "core": core_name,
                    "regs": regs,
                    "bsrr_addr": bsrr_addr,
                    "on_mask": on_mask,
                    "off_mask": off_mask,
                }

            # Live continuous hardware-locked blink loop with monotonic deadline compensation (ZERO drift!)
            half_period = 0.5 / max(freq_hz, 0.2)
            stop_evt = threading.Event()
            idr_addr = int(regs["idr"])

            with self._lock:
                self._active_info = {
                    "running": True,
                    "pin": pin_label,
                    "pin_states": {pin_label: True},
                    "freq_hz": freq_hz,
                    "led_on": True,
                    "toggle_count": 0,
                    "probe": str(session.probe.description),
                    "core": core_name,
                }
                self._notify_locked()

            def _blink_worker() -> None:
                led_on = True
                next_edge = time.perf_counter()
                count = 0
                try:
                    while not stop_evt.is_set():
                        self._write_bsrr_or_pdo(target, is_lks, bsrr_addr, on_mask if led_on else off_mask)
                        # Read back real hardware IDR/PDO bit (also flushes SWD USB write in <1ms)
                        try:
                            idr_val = target.read32(idr_addr)
                            bit_hi = bool((idr_val >> bit) & 1)
                            actual_on = (not bit_hi) if active_level == "low" else bit_hi
                        except Exception:
                            actual_on = led_on
                        count += 1
                        with self._lock:
                            self._active_info["led_on"] = actual_on
                            self._active_info["pin_states"] = {pin_label: actual_on}
                            self._active_info["toggle_count"] = count
                            self._notify_locked()
                        led_on = not led_on
                        next_edge += half_period
                        wait_s = next_edge - time.perf_counter()
                        if wait_s > 0:
                            stop_evt.wait(wait_s)
                        else:
                            next_edge = time.perf_counter()
                    try:
                        self._write_bsrr_or_pdo(target, is_lks, bsrr_addr, off_mask)
                        _ = target.read32(idr_addr)
                        target.resume()
                    except Exception:
                        pass
                except Exception:
                    pass
                finally:
                    with self._lock:
                        self._active_info["running"] = False
                        self._active_info["led_on"] = False
                        self._notify_locked()
                    try:
                        session.close()
                    except Exception:
                        pass

            t = threading.Thread(target=_blink_worker, name="ProbePilot-SWD-Blink", daemon=True)
            with self._lock:
                self._stop_evt = stop_evt
                self._thread = t
            t.start()
            return {
                "ok": True,
                "probe": str(session.probe.description),
                "core": core_name,
                "regs": regs,
                "bsrr_addr": bsrr_addr,
                "on_mask": on_mask,
                "off_mask": off_mask,
            }
        except Exception as exc:
            try:
                session.close()
            except Exception:
                pass
            return {"ok": False, "reason": str(exc)}

    def apply_sequence(
        self,
        mcu_part: str,
        pins: list[dict[str, Any]],
        frames: list[dict[str, Any]],
        repeat: bool = True,
    ) -> dict[str, Any]:
        """Run an atomic multi-pin LED/GPIO pattern (running light, chaser, SOS, binary counter) over one SWD session."""
        self.stop()
        if not pins or not frames:
            return {"ok": False, "reason": "pins 与 frames 不能为空"}
        try:
            from pyocd.core.helpers import ConnectHelper  # type: ignore
        except ImportError:
            return {"ok": False, "reason": "pyocd_not_installed"}

        has_lks = any(_parse_lks32_pin(str(p.get("name") or "")) is not None for p in pins)
        session = ConnectHelper.session_with_chosen_probe(
            blocking=False,
            target_override="cortex_m",
            options={"frequency": 400_000 if has_lks else 1_000_000, "connect_mode": "attach", "resume_on_disconnect": True},
        )
        if session is None:
            return {"ok": False, "reason": "未检测到在线 SWD 烧录器"}

        try:
            session.open()
            target = session.target
            cpuid = target.read32(0xE000ED00)
            core_name = _decode_cortex_cpuid(cpuid)
            eff_part = mcu_part
            if not eff_part and ((cpuid >> 4) & 0xFFF) == 0xC27:
                eff_part = "STM32H743"

            try:
                target.halt()
            except Exception:
                pass

            # Configure all target pins once in this unified SWD session (supports BOTH STM32 & LKS32!)
            pin_meta: dict[str, dict[str, Any]] = {}
            idr_addrs: set[int] = set()
            off_bsrr_by_addr: dict[int, int] = {}
            lks_addrs: set[int] = set()
            for p in pins:
                pname = str(p.get("name") or "").strip().upper()
                parsed_stm = _parse_stm32_pin(pname)
                parsed_lks = _parse_lks32_pin(pname)
                if not parsed_stm and not parsed_lks:
                    continue
                active_level = str(p.get("active_level") or "low").strip().lower()
                if parsed_lks:
                    port_num, bit = parsed_lks
                    regs = _lks32_gpio_regs(port_num)
                    is_lks_pin = True
                else:
                    port_letter, bit = parsed_stm  # type: ignore[misc]
                    regs = _stm32_gpio_regs(eff_part, port_letter)
                    is_lks_pin = False
                self._configure_pin_output(target, regs, bit)
                bsrr_addr = int(regs["bsrr"])
                idr_addr = int(regs["idr"])
                idr_addrs.add(idr_addr)
                if is_lks_pin:
                    lks_addrs.add(bsrr_addr)
                off_mask = (1 << bit) if active_level == "low" else (1 << (bit + 16))
                off_bsrr_by_addr[bsrr_addr] = off_bsrr_by_addr.get(bsrr_addr, 0) | off_mask
                pin_meta[pname] = {
                    "bit": bit,
                    "active_level": active_level,
                    "bsrr_addr": bsrr_addr,
                    "idr_addr": idr_addr,
                    "is_lks": is_lks_pin,
                }

            if not pin_meta:
                session.close()
                return {"ok": False, "reason": "未能识别任何有效的 STM32 / LKS32 引脚"}

            # Precompile each frame into atomic per-port BSRR writes (0us skew between pins on same port!)
            compiled_frames: list[tuple[dict[int, int], float]] = []
            for fr in frames[:64]:
                states = fr.get("states") or {}
                dur_s = max(0.02, min(float(fr.get("duration_ms", 500)) / 1000.0, 30.0))
                per_port: dict[int, int] = {}
                for pname, pm in pin_meta.items():
                    is_on = bool(states.get(pname, False))
                    bit = pm["bit"]
                    if pm["active_level"] == "low":
                        mask = (1 << (bit + 16)) if is_on else (1 << bit)
                    else:
                        mask = (1 << bit) if is_on else (1 << (bit + 16))
                    addr = pm["bsrr_addr"]
                    per_port[addr] = per_port.get(addr, 0) | mask
                compiled_frames.append((per_port, dur_s))

            stop_evt = threading.Event()
            pin_names = list(pin_meta.keys())
            with self._lock:
                self._active_info = {
                    "running": True,
                    "mode": "sequence",
                    "pins": pin_names,
                    "pin": ",".join(pin_names),
                    "frame_count": len(compiled_frames),
                    "frame_index": 0,
                    "pin_states": {k: False for k in pin_names},
                    "led_on": False,
                    "toggle_count": 0,
                    "probe": str(session.probe.description),
                    "core": core_name,
                }
                self._notify_locked()

            def _seq_worker() -> None:
                next_edge = time.perf_counter()
                count = 0
                try:
                    while not stop_evt.is_set():
                        for idx, (per_port, dur_s) in enumerate(compiled_frames):
                            if stop_evt.is_set():
                                break
                            for bsrr_addr, bsrr_val in per_port.items():
                                self._write_bsrr_or_pdo(target, bsrr_addr in lks_addrs, bsrr_addr, bsrr_val)
                            # Read back actual hardware IDR bits (also flushes SWD USB writes in <1ms!)
                            idr_cache: dict[int, int] = {}
                            for ia in idr_addrs:
                                try:
                                    idr_cache[ia] = target.read32(ia)
                                except Exception:
                                    idr_cache[ia] = 0
                            actual_states: dict[str, bool] = {}
                            for pname, pm in pin_meta.items():
                                bit_hi = bool((idr_cache.get(pm["idr_addr"], 0) >> pm["bit"]) & 1)
                                actual_states[pname] = (not bit_hi) if pm["active_level"] == "low" else bit_hi
                            count += 1
                            with self._lock:
                                self._active_info["frame_index"] = idx
                                self._active_info["pin_states"] = actual_states
                                self._active_info["led_on"] = any(actual_states.values())
                                self._active_info["toggle_count"] = count
                                self._notify_locked()

                            next_edge += dur_s
                            wait_s = next_edge - time.perf_counter()
                            if wait_s > 0:
                                stop_evt.wait(wait_s)
                            else:
                                next_edge = time.perf_counter()
                        if not repeat:
                            break
                    try:
                        for bsrr_addr, off_val in off_bsrr_by_addr.items():
                            self._write_bsrr_or_pdo(target, bsrr_addr in lks_addrs, bsrr_addr, off_val)
                        for ia in idr_addrs:
                            _ = target.read32(ia)
                        target.resume()
                    except Exception:
                        pass
                except Exception:
                    pass
                finally:
                    with self._lock:
                        self._active_info["running"] = False
                        self._active_info["led_on"] = False
                        self._active_info["pin_states"] = {k: False for k in pin_names}
                        self._notify_locked()
                    try:
                        session.close()
                    except Exception:
                        pass

            t = threading.Thread(target=_seq_worker, name="ProbePilot-SWD-Sequence", daemon=True)
            with self._lock:
                self._stop_evt = stop_evt
                self._thread = t
            t.start()
            return {
                "ok": True,
                "transport": "swd_live",
                "probe": str(session.probe.description),
                "core": core_name,
                "pins": pin_names,
                "frame_count": len(compiled_frames),
                "message": f"✅ 已启动原子多引脚 SWD 时序（{', '.join(pin_names)}，共 {len(compiled_frames)} 帧，零串相/单时钟同步）！",
            }
        except Exception as exc:
            try:
                session.close()
            except Exception:
                pass
            return {"ok": False, "reason": str(exc)}

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._active_info)

    def wait_event(self, last_seq: int, timeout: float = 1.0) -> tuple[int, dict[str, Any]]:
        with self._cond:
            if self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            return self._seq, dict(self._active_info)


_LIVE_BLINKER = _LiveSwdBlinker()


def get_live_swd_state() -> dict[str, Any]:
    """Return real-time physical LED state read back from STM32 GPIO IDR during active SWD blink."""
    return _LIVE_BLINKER.get_state()


def wait_live_swd_event(last_seq: int, timeout: float = 1.0) -> tuple[int, dict[str, Any]]:
    """Block until the next hardware GPIO edge (sub-millisecond wake-up for SSE streaming)."""
    return _LIVE_BLINKER.wait_event(last_seq, timeout=timeout)


def stop_live_swd_blink() -> None:
    """Stop any running live SWD blink thread and release the debug probe."""
    _LIVE_BLINKER.stop()


def control_mcu_led(
    family: str,
    pin_name: str,
    mode: str = "blink",
    freq_hz: float = 1.0,
    active_level: str = "low",
    port: str | None = None,
    led_color: str = "green",
    allow_replay_fallback: bool = True,
    mcu_part: str = "",
) -> McuControlResult:
    """Trigger an MCU LED action via live pyOCD/SWD or UART when connected, or synchronized Replay mode otherwise."""
    fam = family.lower().strip()
    expected_anim = {
        "mode": mode,
        "freq_hz": freq_hz if mode == "blink" else 0.0,
        "period_ms": int(round(1000.0 / max(freq_hz, 0.2))) if mode == "blink" else 0,
        "active_level": active_level,
        "led_color": led_color,
        "pin_name": pin_name,
    }

    parsed_lks = _parse_lks32_pin(pin_name)
    if fam in ("lks32",) or parsed_lks is not None:
        port_num, bit = parsed_lks if parsed_lks else (0, 11)
        regs = _lks32_gpio_regs(port_num)
        pin_lbl = f"P{port_num}.{bit}"
        wire_cmd = f"SWD::LKS32 {pin_lbl} | GPIO{port_num}_PDO@0x{int(regs['pdo']):08X} mode={mode} freq={freq_hz:g}Hz"
        live = _LIVE_BLINKER.apply(
            mcu_part=mcu_part or "LKS32MC083",
            port_letter="0",
            bit=bit,
            mode=mode,
            freq_hz=freq_hz,
            active_level=active_level,
            lks_port=port_num,
        )
        if live.get("ok"):
            return McuControlResult(
                ok=True,
                family="lks32",
                transport="swd_live",
                pin_name=pin_lbl,
                mode=mode,
                freq_hz=freq_hz,
                active_level=active_level,
                message=f"✅ 已通过真机烧录器 ({live.get('probe')}) SWD 直控 {live.get('core')} {pin_lbl}（{mode} @ {freq_hz:g}Hz）！",
                wire_command=f"SWD_LIVE({live.get('probe')}) | {live.get('core')} {pin_lbl} | PDO@0x{int(regs['pdo']):08X} {mode}@{freq_hz:g}Hz",
                expected_animation=expected_anim,
                hardware_info={"probe": live.get("probe"), "core": live.get("core")},
            )
        if not allow_replay_fallback:
            return McuControlResult(
                ok=False,
                family="lks32",
                transport="swd_live",
                pin_name=pin_lbl,
                mode=mode,
                freq_hz=freq_hz,
                active_level=active_level,
                message=f"LKS32 SWD 控灯失败：{live.get('reason', '未检测到探头')}",
                wire_command=wire_cmd,
                expected_animation=expected_anim,
            )
        return McuControlResult(
            ok=True,
            family="lks32",
            transport="replay_sync",
            pin_name=pin_lbl,
            mode=mode,
            freq_hz=freq_hz,
            active_level=active_level,
            message=f"未检测到在线 SWD 烧录器，已进入 LKS32 {pin_lbl} 预期演示模式。",
            wire_command=wire_cmd,
            expected_animation=expected_anim,
        )

    if fam in ("stm32", "ch32"):
        parsed = _parse_stm32_pin(pin_name)
        port_letter, bit = parsed if parsed else ("C", 13)
        regs = _stm32_gpio_regs(mcu_part, port_letter)
        bsrr_addr = int(regs["bsrr"])
        on_mask = (1 << (bit + 16)) if active_level == "low" else (1 << bit)
        off_mask = (1 << bit) if active_level == "low" else (1 << (bit + 16))
        wire_cmd = (
            f"SWD::STM32({str(regs['series']).upper()}) P{port_letter}{bit} | "
            f"RCC@0x{int(regs['rcc_enr']):08X} BSRR@0x{bsrr_addr:08X} "
            f"ON=0x{on_mask:08X} OFF=0x{off_mask:08X} mode={mode} freq={freq_hz:g}Hz"
        )

        # 1. Try real live pyOCD CMSIS-DAP / WCH-Link / ST-Link register control first!
        live = _LIVE_BLINKER.apply(
            mcu_part=mcu_part,
            port_letter=port_letter,
            bit=bit,
            mode=mode,
            freq_hz=freq_hz,
            active_level=active_level,
        )
        if live.get("ok"):
            real_regs = live.get("regs") or regs
            real_wire = (
                f"SWD_LIVE({live.get('probe')}) | {live.get('core')} P{port_letter}{bit} | "
                f"BSRR@0x{int(real_regs['bsrr']):08X} ON=0x{on_mask:08X} {mode}@{freq_hz:g}Hz"
            )
            return McuControlResult(
                ok=True,
                family=fam,
                transport="swd_live",
                pin_name=f"P{port_letter}{bit}",
                mode=mode,
                freq_hz=freq_hz,
                active_level=active_level,
                message=f"✅ 已通过真机烧录器 ({live.get('probe')}) SWD 直控 {live.get('core')} P{port_letter}{bit}（{mode} @ {freq_hz:g}Hz）！",
                wire_command=real_wire,
                expected_animation=expected_anim,
                hardware_info={"probe": live.get("probe"), "core": live.get("core")},
            )

        # 2. Try STM32_Programmer_CLI if present
        cli = shutil.which("STM32_Programmer_CLI")
        if cli:
            val_hex = f"0x{on_mask:08X}" if mode in ("on", "blink") else f"0x{off_mask:08X}"
            try:
                proc = subprocess.run(
                    [cli, "-c", "port=SWD", "-w32", f"0x{bsrr_addr:08X}", val_hex],
                    capture_output=True,
                    text=True,
                    timeout=8.0,
                )
                if proc.returncode == 0:
                    return McuControlResult(
                        ok=True,
                        family=fam,
                        transport="swd_live",
                        pin_name=f"P{port_letter}{bit}",
                        mode=mode,
                        freq_hz=freq_hz,
                        active_level=active_level,
                        message=f"已通过 ST-Link SWD 写入 P{port_letter}{bit} 寄存器，启动实物同步{mode}控制。",
                        wire_command=wire_cmd,
                        expected_animation=expected_anim,
                    )
            except Exception:
                pass

        if not allow_replay_fallback:
            return McuControlResult(
                ok=False,
                family=fam,
                transport="swd_live",
                pin_name=f"P{port_letter}{bit}",
                mode=mode,
                freq_hz=freq_hz,
                active_level=active_level,
                message=f"SWD 烧录器连接失败：{live.get('reason', '未检测到探头')}",
                wire_command=wire_cmd,
                expected_animation=expected_anim,
            )

        return McuControlResult(
            ok=True,
            family=fam,
            transport="replay_sync",
            pin_name=f"P{port_letter}{bit}",
            mode=mode,
            freq_hz=freq_hz,
            active_level=active_level,
            message=(
                f"未检测到在线 SWD 烧录器，已自动进入【同频预期演示模式】（目标引脚 P{port_letter}{bit}，{freq_hz:g}Hz）。"
                "插上 CMSIS-DAPLink / ST-Link 并给板卡上电后将自动切换为 SWD 真机直控。"
            ),
            wire_command=wire_cmd,
            expected_animation=expected_anim,
        )

    if fam != "esp32":
        wire_cmd = f"SWD::GENERIC({(mcu_part or fam).upper()}) {pin_name} | mode={mode} freq={freq_hz:g}Hz active={active_level}"
        return McuControlResult(
            ok=True,
            family=fam,
            transport="replay_sync",
            pin_name=pin_name,
            mode=mode,
            freq_hz=freq_hz,
            active_level=active_level,
            message=(
                f"已识别外接/通用 MCU 引脚 {pin_name}（{mcu_part or fam.upper()}，{freq_hz:g}Hz 预期比对模式）。"
                "可点击「🔌 读芯片」确认 SWD 握手；若需对该非 STM32 芯片做 SWD 寄存器直控，请告知数据手册中对应 GPIO 基址。"
            ),
            wire_command=wire_cmd,
            expected_animation=expected_anim,
        )

    # ESP32 UART / USB-JTAG path
    gpio_num = _parse_esp32_gpio(pin_name)
    wire_cmd = f"PP:LED:GPIO{gpio_num}:{mode.upper()}:{freq_hz:g}:{active_level.upper()}\n"

    if port:
        try:
            import serial  # type: ignore

            with serial.Serial(port, baudrate=115200, timeout=1.0) as ser:
                ser.write(wire_cmd.encode("ascii"))
                ser.flush()
            return McuControlResult(
                ok=True,
                family="esp32",
                transport="uart_live",
                pin_name=f"GPIO{gpio_num}",
                mode=mode,
                freq_hz=freq_hz,
                active_level=active_level,
                message=f"已通过串口 {port} 向 ESP32 下发 GPIO{gpio_num} {mode} 指令。",
                wire_command=wire_cmd.strip(),
                expected_animation=expected_anim,
            )
        except Exception as exc:
            if not allow_replay_fallback:
                return McuControlResult(
                    ok=False,
                    family="esp32",
                    transport="uart_live",
                    pin_name=f"GPIO{gpio_num}",
                    mode=mode,
                    freq_hz=freq_hz,
                    active_level=active_level,
                    message=f"串口 {port} 下发失败：{exc}",
                    wire_command=wire_cmd.strip(),
                    expected_animation=expected_anim,
                )

    return McuControlResult(
        ok=True,
        family="esp32",
        transport="replay_sync",
        pin_name=f"GPIO{gpio_num}",
        mode=mode,
        freq_hz=freq_hz,
        active_level=active_level,
        message=(
            f"未检测到 ESP32 串口设备，已进入【同频预期演示模式】（目标引脚 GPIO{gpio_num}，{freq_hz:g}Hz）。"
            "插上 ESP32 USB 线并选择 COM 口即可直控实物点灯。"
        ),
        wire_command=wire_cmd.strip(),
        expected_animation=expected_anim,
    )


def read_swd_memory(address: int, count: int = 1) -> dict[str, Any]:
    """Read 1..8 32-bit aligned MCU registers/memory words over SWD (non-invasive)."""
    try:
        from pyocd.core.helpers import ConnectHelper  # type: ignore
    except ImportError:
        return {"ok": False, "error": "未安装 pyocd。"}
    n = max(1, min(int(count), 8))
    addr = int(address) & ~0x3
    _LIVE_BLINKER.stop()
    try:
        session = ConnectHelper.session_with_chosen_probe(
            blocking=False,
            target_override="cortex_m",
            options={"frequency": 400_000, "connect_mode": "attach", "resume_on_disconnect": True},
        )
        if session is None:
            return {"ok": False, "error": "未检测到在线 SWD 烧录器。"}
        with session:
            target = session.target
            words = [
                {"addr": f"0x{addr + i * 4:08X}", "value": f"0x{target.read32(addr + i * 4):08X}"}
                for i in range(n)
            ]
            return {"ok": True, "probe": str(session.probe.description), "words": words}
    except Exception as exc:
        return {"ok": False, "error": f"SWD 读取 0x{addr:08X} 失败：{exc}"}


def write_swd_memory(address: int, value: int) -> dict[str, Any]:
    """Write one 32-bit aligned peripheral/SRAM register over SWD and read back for verification."""
    try:
        from pyocd.core.helpers import ConnectHelper  # type: ignore
    except ImportError:
        return {"ok": False, "error": "未安装 pyocd。"}
    addr = int(address) & ~0x3
    val = int(value) & 0xFFFFFFFF
    # Safety guard: refuse accidental raw writes to Flash/Option-Bytes control registers
    if 0x52002000 <= addr <= 0x52002FFF or 0x40022000 <= addr <= 0x40023FFF:
        return {"ok": False, "error": f"安全拦截：禁止裸写 Flash 控制寄存器 0x{addr:08X}，请使用固件烧录工具。"}
    _LIVE_BLINKER.stop()
    try:
        session = ConnectHelper.session_with_chosen_probe(
            blocking=False,
            target_override="cortex_m",
            options={"frequency": 400_000, "connect_mode": "attach", "resume_on_disconnect": True},
        )
        if session is None:
            return {"ok": False, "error": "未检测到在线 SWD 烧录器。"}
        with session:
            target = session.target
            target.write32(addr, val)
            readback = target.read32(addr)
            return {
                "ok": True,
                "probe": str(session.probe.description),
                "addr": f"0x{addr:08X}",
                "written": f"0x{val:08X}",
                "readback": f"0x{readback:08X}",
            }
    except Exception as exc:
        return {"ok": False, "error": f"SWD 写入 0x{addr:08X} 失败：{exc}"}


def run_swd_gpio_sequence(
    mcu_part: str,
    pins: list[dict[str, Any]],
    frames: list[dict[str, Any]],
    repeat: bool = True,
) -> dict[str, Any]:
    """Run an atomic multi-pin GPIO/LED sequence over live SWD with zero inter-pin skew."""
    return _LIVE_BLINKER.apply_sequence(mcu_part=mcu_part, pins=pins, frames=frames, repeat=repeat)
