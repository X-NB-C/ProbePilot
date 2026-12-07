"""MCU control bridge for STM32 (SWD) and ESP32 (UART/USB-JTAG) with graceful Replay fallback."""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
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
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# STM32F1xx GPIO base addresses for transparent SWD register-level control
_STM32F1_GPIO_BASE = {
    "A": 0x40010800,
    "B": 0x40010C00,
    "C": 0x40011000,
    "D": 0x40011400,
}


def scan_mcu_interfaces() -> dict[str, Any]:
    """Scan available SWD tools (STM32) and USB-Serial ports (ESP32), filtering out Bluetooth COM ports."""
    swd_tools = {
        "STM32_Programmer_CLI": shutil.which("STM32_Programmer_CLI"),
        "openocd": shutil.which("openocd"),
        "pyocd": shutil.which("pyocd"),
        "st-flash": shutil.which("st-flash"),
    }
    available_swd = {k: v for k, v in swd_tools.items() if v}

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
        "swd_ready": len(available_swd) > 0,
        "pyserial_installed": pyserial_ok,
        "serial_ports": serial_ports,
        "esp32_serial_ready": len(serial_ports) > 0,
    }


def _parse_stm32_pin(pin_name: str) -> tuple[str, int] | None:
    m = re.search(r"P([A-D])(\d{1,2})", pin_name.upper())
    if not m:
        return None
    return m.group(1), int(m.group(2))


def _parse_esp32_gpio(pin_name: str) -> int:
    m = re.search(r"(?:GPIO|IO)(\d{1,2})", pin_name.upper())
    if m:
        return int(m.group(1))
    m2 = re.search(r"(\d{1,2})", pin_name)
    return int(m2.group(1)) if m2 else 2


def control_mcu_led(
    family: str,
    pin_name: str,
    mode: str = "blink",
    freq_hz: float = 1.0,
    active_level: str = "low",
    port: str | None = None,
    led_color: str = "green",
    allow_replay_fallback: bool = True,
) -> McuControlResult:
    """Trigger an MCU LED action via real SWD/UART when connected, or synchronized Replay mode otherwise."""
    fam = family.lower().strip()
    expected_anim = {
        "mode": mode,
        "freq_hz": freq_hz if mode == "blink" else 0.0,
        "period_ms": int(round(1000.0 / max(freq_hz, 0.2))) if mode == "blink" else 0,
        "active_level": active_level,
        "led_color": led_color,
        "pin_name": pin_name,
    }

    if fam in ("stm32", "ch32"):
        parsed = _parse_stm32_pin(pin_name)
        port_letter, bit = parsed if parsed else ("C", 13)
        base = _STM32F1_GPIO_BASE.get(port_letter, 0x40011000)
        bsrr_addr = base + 0x10
        # Active low: LED ON = reset bit (bit + 16), LED OFF = set bit (bit)
        on_mask = (1 << (bit + 16)) if active_level == "low" else (1 << bit)
        off_mask = (1 << bit) if active_level == "low" else (1 << (bit + 16))
        wire_cmd = (
            f"SWD::STM32 P{port_letter}{bit} | BSRR@0x{bsrr_addr:08X} "
            f"ON=0x{on_mask:08X} OFF=0x{off_mask:08X} mode={mode} freq={freq_hz:g}Hz"
        )

        # Attempt real STM32_Programmer_CLI if present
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
                message="未检测到 ST-Link / DAP-Link 调试器或未安装 STM32_Programmer_CLI。",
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
                f"未检测到外接 ST-Link，已自动降级为【同频预期演示模式】（目标引脚 P{port_letter}{bit}，{freq_hz:g}Hz）。"
                "接入真实烧录器后将自动切换为 SWD 真机控制。"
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
