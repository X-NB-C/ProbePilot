"""Real-Hardware Agent Tool Registry for ProbePilot AI Copilot.

Gives the built-in LLM (DeepSeek / Qwen / GLM / Gemini / Claude / OpenAI / Ollama)
autonomous, safe access to physical lab instruments & debug probes:
  - SWD chip probe & Flash firmware detection (`probe_swd_chip`)
  - SWD direct LED/GPIO control (`control_led` -> on / off / blink @ any Hz)
  - Non-invasive live GPIO frequency monitor (`monitor_gpio_pin`)
  - SWD 32-bit peripheral register read (`read_swd_memory`)
  - SWD `.hex`/`.bin` firmware flashing (`flash_firmware`)
  - Live UT61E+ USB-HID multimeter read (`read_multimeter`)
  - Schematic / EasyEDA Pro component & pad focus (`locate_component`)
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tempfile
from typing import Any, Callable

from probepilot.eda.models import BoardIR
from probepilot.mcu.controller import (
    control_mcu_led,
    flash_firmware_via_swd,
    monitor_live_gpio_pin,
    probe_swd_target,
    read_swd_memory,
    run_swd_gpio_sequence,
    write_swd_memory,
)
from probepilot.mcu.firmware_gen import compile_stm32_sequence_firmware


HARDWARE_TOOLS_SPEC_TEXT = """【你拥有真实硬件 Harness 控制工具（AI Agent Tool-Calling）】
你不仅能读写硬件，还能直接执行**原子多引脚同步时序（真流水灯/警灯/SOS）**，甚至**免 Keil/GCC 直接在纯 Python 中编译 ARM Cortex-M 裸机机器码 `.hex` 并经 SWD 烧录进 STM32 Flash 永久运行**！
当用户要求你做流水灯、控灯、检测芯片、测频、读写寄存器、读万用表、编译烧录固件或定位器件时，**不要推脱也不要只给教程，直接调用工具动手执行！**

调用格式：在回复中输出一个或多个严格的 `<tool_call>` JSON 块（可一次调用多个工具）：
<tool_call>{"name": "工具名", "arguments": {参数JSON}}</tool_call>

可用工具清单（10个真实硬件工具）：
1. `probe_swd_chip` — SWD 握手芯片，读取型号/内核/IDCODE 与片内 Flash 是否已有程序及运行状态。参数：`{}`
2. `control_led` — SWD 单灯直控（`on` 常亮 / `off` 停止并恢复原程序 / `blink` 单灯闪烁）。
   参数：`{"target": "LED1 或 PE9", "mode": "blink" | "on" | "off", "freq_hz": 1.0}`
3. `run_gpio_sequence` — **原子多引脚 SWD 真同步时序引擎（单时钟源、同端口一次 BSRR 原子写入、零错频零重叠！）**。用于立刻演示真流水灯、交替闪、爆闪、SOS、二进制计数或任意自定义多灯帧序列（不写 Flash，不损耗芯片，`control_led(mode="off")` 可随时停下恢复原程序）。
   参数：`{"preset": "running_light" | "alternate" | "police_strobe" | "sos" | "binary_counter", "step_ms": 350}`
   或自定义帧：`{"frames": [{"states": {"LED1": true, "LED2": false}, "duration_ms": 500}, {"states": {"LED1": false, "LED2": true}, "duration_ms": 500}], "repeat": true}`
4. `build_and_flash_led_firmware` — **免 Keil / 免 GCC 裸机 ARM Cortex-M SysTick 固件编译器 + SWD 一键烧录器！**当用户明确要求“写/烧一个真流水灯固件（断电/拔线也能自己跑）”时直接调用：会在本地编译真正的 ARM Thumb-1 机器码 `.hex`（用硬件 SysTick 精确 1ms 定时），通过 pyOCD 烧进 STM32 Flash 并复位运行！
   参数：`{"name": "led_chaser", "preset": "running_light", "step_ms": 350}`（同样支持自定义 `frames`！）
5. `monitor_gpio_pin` — 不暂停原程序，通过 SWD 采样引脚电平，实测片内固件的真实闪烁频率与占空比。
   参数：`{"target": "LED1 或 PE9", "duration_sec": 2.0}`
6. `read_multimeter` — 读取当前连接的 UT61E+ 实时万用表数值。参数：`{}`
7. `read_swd_memory` — 读取 MCU 32 位寄存器值。参数：`{"address": "0x58021010", "count": 1}`
8. `write_swd_memory` — 写入 MCU 32 位外设寄存器并回读校验（自动拦截 Flash 控制寄存器）。参数：`{"address": "0x58021018", "value": "0x02000000"}`
9. `flash_firmware` — 通过 SWD 烧录资料包里已有的 `.hex`/`.bin` 文件（如 `led_blink.hex`）。参数：`{"firmware_name": "led_blink.hex"}`
10. `locate_component` — 在原理图或嘉立创 EDA 中高亮定位指定器件或引脚。参数：`{"designator": "LED1", "pad": "1"}`

规则：
- 做流水灯/交替灯时：**默认优先用 `run_gpio_sequence` 立刻在真机跑出 0 错频真流水灯**（并告知用户如需拔线永久运行可说“烧进 Flash”，即可调用 `build_and_flash_led_firmware` 编译烧录）；若用户直接说“烧一个流水灯固件”，则直接调用 `build_and_flash_led_firmware`！
- **重要防抢占规则**：`run_gpio_sequence` 或 `control_led(mode="blink")` 启动成功后，**立刻直接汇总回复用户，不要再调用 `monitor_gpio_pin` 或 `probe_swd_chip`**（它们会抢占 SWD 并打断正在运行的灯光时序）；只有 `build_and_flash_led_firmware` / `flash_firmware` 烧录进 Flash 后，才可调用 `monitor_gpio_pin` 做脱机校验。
- 收到 `<tool_result>` 真实硬件回执后，基于真实数据简明汇报结果，不要重复调用已成功的工具。
"""


@dataclass
class HardwareToolContext:
    """Live runtime context injected by DesktopState into hardware tools."""

    ir: BoardIR
    poll_dmm_fn: Callable[[], dict[str, Any]] | None = None
    highlight_eda_fn: Callable[[str, str | None], dict[str, Any]] | None = None
    serial_port: str | None = None


def _resolve_led_target(ir: BoardIR, target: str | None) -> dict[str, str]:
    """Resolve user/LLM target like 'LED1', 'LED2', 'PE9', '红灯' to concrete MCU pin + polarity."""
    mcus = (ir.topology.mcus if ir.topology else []) or []
    leds = [l for l in ((ir.topology.leds if ir.topology else []) or []) if l.control_type == "mcu_gpio"]
    leds.sort(key=lambda l: (l.led_designator or ""))

    mcu_part = mcus[0].part if mcus else ""
    family = mcus[0].family if mcus else "stm32"

    raw = (target or "").strip().upper()
    chosen = None
    if raw:
        for l in leds:
            if raw in (
                (l.led_designator or "").upper(),
                (l.mcu_pin_name or "").upper(),
                (l.drive_net or "").upper(),
            ):
                chosen = l
                break
        if chosen is None:
            for l in leds:
                if raw in (l.drive_net or "").upper() or (l.led_designator or "").upper() in raw:
                    chosen = l
                    break

    if chosen is None and leds:
        # If user passed a raw STM32 pin like PE10 / PC13 that isn't matched above, respect it
        import re

        m_pin = re.fullmatch(r"P[A-K]\d{1,2}", raw)
        if m_pin:
            return {
                "family": family,
                "mcu_part": mcu_part,
                "led_designator": raw,
                "pin_name": raw,
                "active_level": "low",
                "color": "green",
            }
        chosen = leds[0]

    if chosen is not None:
        return {
            "family": family,
            "mcu_part": mcu_part,
            "led_designator": chosen.led_designator,
            "pin_name": chosen.mcu_pin_name or "PC13",
            "active_level": chosen.active_level or "low",
            "color": chosen.color or "green",
        }

    return {
        "family": family,
        "mcu_part": mcu_part,
        "led_designator": raw or "LED1",
        "pin_name": raw or "PC13",
        "active_level": "low",
        "color": "green",
    }


def execute_hardware_tool(name: str, arguments: dict[str, Any], ctx: HardwareToolContext) -> dict[str, Any]:
    """Execute one validated ProbePilot hardware tool and return structured JSON + optional UI sync directive."""
    tool = (name or "").strip().lower()
    args = arguments if isinstance(arguments, dict) else {}
    mcus = (ctx.ir.topology.mcus if ctx.ir.topology else []) or []
    mcu_part = mcus[0].part if mcus else ""

    if tool == "probe_swd_chip":
        res = probe_swd_target(mcu_part=mcu_part)
        summary = (
            f"{res.get('chip_detected', 'MCU')} · {res.get('firmware_summary', '')}"
            if res.get("ok")
            else str(res.get("error", "SWD 探测失败"))
        )
        return {
            "name": tool,
            "arguments": args,
            "ok": bool(res.get("ok")),
            "summary": summary,
            "result": res,
            "ui_sync": {"action": "swd_probe", "data": res} if res.get("ok") else None,
        }

    if tool == "control_led":
        target_str = str(args.get("target") or args.get("pin") or args.get("pin_name") or args.get("led") or "")
        info = _resolve_led_target(ctx.ir, target_str)
        mode = str(args.get("mode") or "blink").strip().lower()
        if mode not in ("on", "off", "blink", "toggle"):
            mode = "blink"
        try:
            freq_hz = float(args.get("freq_hz", 1.0))
        except (TypeError, ValueError):
            freq_hz = 1.0
        freq_hz = max(0.2, min(freq_hz, 10.0))
        active_level = str(args.get("active_level") or info["active_level"]).strip().lower()
        if active_level not in ("low", "high"):
            active_level = info["active_level"]

        ctrl = control_mcu_led(
            family=info["family"],
            pin_name=info["pin_name"],
            mode=mode,
            freq_hz=freq_hz,
            active_level=active_level,
            mcu_part=info["mcu_part"],
            port=ctx.serial_port,
            led_color=info["color"],
            allow_replay_fallback=True,
        )
        payload = ctrl.to_dict()
        summary = f"{info['led_designator']} ({ctrl.pin_name}) -> {mode}" + (f" @ {freq_hz:g}Hz" if mode == "blink" else "") + f" [{ctrl.transport}]"
        return {
            "name": tool,
            "arguments": {"target": info["led_designator"], "pin_name": ctrl.pin_name, "mode": mode, "freq_hz": freq_hz},
            "ok": bool(ctrl.ok),
            "summary": summary,
            "result": payload,
            "ui_sync": {
                "action": "mcu_led",
                "led_designator": info["led_designator"],
                "pin_name": ctrl.pin_name,
                "mode": mode,
                "freq_hz": freq_hz,
                "color": info["color"],
                "transport": ctrl.transport,
                "wire_command": ctrl.wire_command,
                "message": ctrl.message,
            },
        }

    if tool == "monitor_gpio_pin":
        target_str = str(args.get("target") or args.get("pin") or args.get("pin_name") or "")
        info = _resolve_led_target(ctx.ir, target_str)
        try:
            dur = float(args.get("duration_sec", 2.2))
        except (TypeError, ValueError):
            dur = 2.2
        dur = max(0.8, min(dur, 4.0))
        res = monitor_live_gpio_pin(
            mcu_part=info["mcu_part"],
            pin_name=info["pin_name"],
            active_level=info["active_level"],
            duration_sec=dur,
        )
        return {
            "name": tool,
            "arguments": {"target": info["led_designator"], "pin_name": info["pin_name"], "duration_sec": dur},
            "ok": bool(res.get("ok")),
            "summary": res.get("summary") or res.get("error", "采样失败"),
            "result": res,
            "ui_sync": {"action": "mcu_monitor", "data": res} if res.get("ok") else None,
        }

    if tool == "read_multimeter":
        if ctx.poll_dmm_fn is None:
            return {
                "name": tool,
                "arguments": args,
                "ok": False,
                "summary": "万用表轮询未接入",
                "result": {"ok": False, "error": "万用表接口不可用"},
                "ui_sync": None,
            }
        res = ctx.poll_dmm_fn()
        reading = res.get("reading") if isinstance(res, dict) else None
        if res.get("connected") and reading:
            summary = f"UT61E+ {reading.get('mode', '')} {reading.get('display_raw', '')} {reading.get('unit', '')}".strip()
            return {"name": tool, "arguments": args, "ok": True, "summary": summary, "result": res, "ui_sync": None}
        return {
            "name": tool,
            "arguments": args,
            "ok": False,
            "summary": "未检测到在线 UT61E+ 万用表",
            "result": res,
            "ui_sync": None,
        }

    if tool == "read_swd_memory":
        raw_addr = args.get("address", "0xE000ED00")
        try:
            addr = int(str(raw_addr), 0)
        except Exception:
            return {"name": tool, "arguments": args, "ok": False, "summary": f"非法地址: {raw_addr}", "result": {"ok": False, "error": "地址必须为十六进制或整数"}, "ui_sync": None}
        try:
            cnt = int(args.get("count", 1))
        except Exception:
            cnt = 1
        res = read_swd_memory(addr, cnt)
        if res.get("ok"):
            words = res.get("words") or []
            preview = ", ".join(f"{w['addr']}={w['value']}" for w in words[:4])
            return {"name": tool, "arguments": {"address": f"0x{addr:08X}", "count": cnt}, "ok": True, "summary": preview, "result": res, "ui_sync": None}
        return {"name": tool, "arguments": args, "ok": False, "summary": str(res.get("error", "读取失败")), "result": res, "ui_sync": None}

    if tool == "flash_firmware":
        fw_hints = (ctx.ir.pcb_geometry.get("firmware_hints") or {}) if ctx.ir.pcb_geometry else {}
        fw_files = fw_hints.get("firmware_files") or []
        req_name = str(args.get("firmware_name") or args.get("name") or "").strip().lower()
        chosen_fw = None
        if req_name:
            for f in fw_files:
                cand = f"{f.get('archive_name', '')} {f.get('member', '')}".lower()
                if req_name in cand:
                    chosen_fw = f
                    break
        if chosen_fw is None and fw_files:
            chosen_fw = fw_files[0]
        if chosen_fw is None:
            return {
                "name": tool,
                "arguments": args,
                "ok": False,
                "summary": "当前工程未扫描到可烧录的 .hex/.bin 固件文件",
                "result": {"ok": False, "error": "未发现可烧录的 .hex/.bin 文件"},
                "ui_sync": None,
            }
        res = flash_firmware_via_swd(
            firmware_path=chosen_fw.get("path") or chosen_fw.get("archive"),
            archive_member=chosen_fw.get("member"),
            mcu_part=mcu_part,
        )
        return {
            "name": tool,
            "arguments": {"firmware_name": chosen_fw.get("archive_name")},
            "ok": bool(res.get("ok")),
            "summary": res.get("message") or res.get("error", "烧录失败"),
            "result": res,
            "ui_sync": {"action": "mcu_flash", "data": res} if res.get("ok") else None,
        }

    if tool == "locate_component":
        des = str(args.get("designator") or "").strip().upper()
        pad = str(args.get("pad") or "").strip() or None
        if not des:
            return {"name": tool, "arguments": args, "ok": False, "summary": "缺少器件位号", "result": {"ok": False, "error": "请提供 designator"}, "ui_sync": None}
        eda_res = None
        if ctx.highlight_eda_fn is not None:
            try:
                eda_res = ctx.highlight_eda_fn(des, pad)
            except Exception as exc:
                eda_res = {"ok": False, "error": str(exc)}
        label = f"{des}.{pad}" if pad else des
        return {
            "name": tool,
            "arguments": {"designator": des, "pad": pad},
            "ok": True,
            "summary": f"已定位器件 {label}",
            "result": {"ok": True, "designator": des, "pad": pad, "eda": eda_res},
            "ui_sync": {"action": "locate", "designator": des, "pad": pad},
        }

    if tool == "write_swd_memory":
        try:
            addr = int(str(args.get("address", "0")), 0)
            val = int(str(args.get("value", "0")), 0)
        except Exception:
            return {"name": tool, "arguments": args, "ok": False, "summary": "非法地址或数值", "result": {"ok": False, "error": "address/value 必须为十六进制或整数"}, "ui_sync": None}
        res = write_swd_memory(addr, val)
        summary = f"{res.get('addr')} <- {res.get('written')} (回读 {res.get('readback')})" if res.get("ok") else str(res.get("error", "写入失败"))
        return {"name": tool, "arguments": {"address": f"0x{addr:08X}", "value": f"0x{val:08X}"}, "ok": bool(res.get("ok")), "summary": summary, "result": res, "ui_sync": None}

    if tool in ("run_gpio_sequence", "build_and_flash_led_firmware"):
        spec = _build_sequence_spec(ctx.ir, args)
        if not spec["ok"]:
            return {"name": tool, "arguments": args, "ok": False, "summary": spec["error"], "result": spec, "ui_sync": None}
        pins = spec["pins"]
        frames = spec["frames"]
        preset_name = spec["preset"]

        if tool == "run_gpio_sequence":
            repeat = bool(args.get("repeat", True))
            res = run_swd_gpio_sequence(mcu_part=mcu_part, pins=pins, frames=frames, repeat=repeat)
            ok = bool(res.get("ok"))
            pin_labels = ", ".join(f"{p['led']}({p['name']})" for p in pins)
            summary = (
                f"原子真流水 [{preset_name}] {pin_labels} · {len(frames)}帧单时钟同步运行中"
                if ok
                else str(res.get("reason") or res.get("error") or "SWD 时序启动失败")
            )
            return {
                "name": tool,
                "arguments": {"preset": preset_name, "pins": [p["name"] for p in pins], "frame_count": len(frames)},
                "ok": ok,
                "summary": summary,
                "result": res,
                "ui_sync": {
                    "action": "mcu_sequence",
                    "preset": preset_name,
                    "pins": pins,
                    "frame_count": len(frames),
                    "transport": res.get("transport", "swd_live"),
                    "message": res.get("message", summary),
                }
                if ok
                else None,
            }

        # build_and_flash_led_firmware: Pure-Python Cortex-M Thumb-1 SysTick compiler + SWD flash!
        fw_name = re.sub(r"[^a-zA-Z0-9_\-]+", "_", str(args.get("name") or f"ai_{preset_name}")).strip("_") or "ai_led_seq"
        tmp_dir = Path(tempfile.gettempdir()) / "probepilot_generated_fw"
        hex_out = tmp_dir / f"{fw_name}.hex"
        try:
            comp = compile_stm32_sequence_firmware(
                mcu_part=mcu_part,
                pins=pins,
                frames=frames,
                output_hex_path=hex_out,
            )
        except Exception as exc:
            return {"name": tool, "arguments": args, "ok": False, "summary": f"裸机编译失败: {exc}", "result": {"ok": False, "error": str(exc)}, "ui_sync": None}

        flash_res = flash_firmware_via_swd(
            firmware_path=hex_out,
            archive_member=None,
            mcu_part=mcu_part,
        )
        ok = bool(flash_res.get("ok"))
        summary = (
            f"✅ 免Keil编译 {comp['binary_bytes']}B ARM机器码 ({fw_name}.hex) 并烧录成功！芯片已复位独立运行"
            if ok
            else f"已生成 {comp['binary_bytes']}B 固件，但烧录失败: {flash_res.get('error', '')}"
        )
        return {
            "name": tool,
            "arguments": {"name": f"{fw_name}.hex", "preset": preset_name, "frame_count": len(frames)},
            "ok": ok,
            "summary": summary,
            "result": {
                "ok": ok,
                "compile": {k: v for k, v in comp.items() if k != "hex_text"},
                "flash": flash_res,
            },
            "ui_sync": {"action": "mcu_flash", "data": flash_res} if ok else None,
        }

    return {
        "name": tool,
        "arguments": args,
        "ok": False,
        "summary": f"未知硬件工具: {tool}",
        "result": {"ok": False, "error": f"不支持的工具名: {tool}"},
        "ui_sync": None,
    }


import re


def _build_sequence_spec(ir: BoardIR, args: dict[str, Any]) -> dict[str, Any]:
    """Normalize LLM `preset` or custom `frames` into concrete STM32 pins + frame list."""
    leds = [l for l in ((ir.topology.leds if ir.topology else []) or []) if l.control_type == "mcu_gpio"]
    leds.sort(key=lambda l: (l.led_designator or ""))
    if not leds:
        return {"ok": False, "error": "当前电路板未识别到 MCU 控制的 LED 引脚"}

    pins = [
        {
            "led": l.led_designator,
            "name": (l.mcu_pin_name or "").upper(),
            "active_level": l.active_level or "low",
            "color": l.color or "green",
        }
        for l in leds
        if l.mcu_pin_name
    ]
    if not pins:
        return {"ok": False, "error": "板卡 LED 缺少有效 MCU 引脚名"}

    alias_to_pin: dict[str, str] = {}
    for p in pins:
        alias_to_pin[p["name"]] = p["name"]
        alias_to_pin[p["led"].upper()] = p["name"]

    raw_frames = args.get("frames")
    if isinstance(raw_frames, list) and raw_frames:
        norm_frames: list[dict[str, Any]] = []
        for fr in raw_frames[:64]:
            if not isinstance(fr, dict):
                continue
            raw_st = fr.get("states") or {}
            mapped: dict[str, bool] = {p["name"]: False for p in pins}
            if isinstance(raw_st, dict):
                for k, v in raw_st.items():
                    ku = str(k).strip().upper()
                    pn = alias_to_pin.get(ku)
                    if pn:
                        mapped[pn] = bool(v)
            dur = max(30, min(int(fr.get("duration_ms", 400)), 30_000))
            norm_frames.append({"states": mapped, "duration_ms": dur})
        if norm_frames:
            return {"ok": True, "preset": str(args.get("preset") or "custom"), "pins": pins, "frames": norm_frames}

    preset = str(args.get("preset") or "running_light").strip().lower()
    try:
        step_ms = max(40, min(int(args.get("step_ms", 400)), 10_000))
    except (TypeError, ValueError):
        step_ms = 400

    pnames = [p["name"] for p in pins]
    frames: list[dict[str, Any]] = []

    if preset in ("police_strobe", "strobe", "警灯"):
        p0 = pnames[0]
        p1 = pnames[1] if len(pnames) > 1 else pnames[0]
        for target_p in (p0, p1):
            for _ in range(3):
                frames.append({"states": {k: (k == target_p) for k in pnames}, "duration_ms": 75})
                frames.append({"states": {k: False for k in pnames}, "duration_ms": 75})
    elif preset == "sos":
        # Morse SOS: ... --- ...
        for d in (150, 150, 150, 450, 450, 450, 150, 150, 150):
            frames.append({"states": {k: True for k in pnames}, "duration_ms": d})
            frames.append({"states": {k: False for k in pnames}, "duration_ms": 150})
        frames.append({"states": {k: False for k in pnames}, "duration_ms": 600})
    elif preset in ("binary_counter", "counter"):
        total = min(1 << len(pnames), 16)
        for val in range(total):
            frames.append({"states": {pnames[i]: bool((val >> i) & 1) for i in range(len(pnames))}, "duration_ms": step_ms})
    elif preset in ("alternate", "pingpong", "交替"):
        for target_p in pnames:
            frames.append({"states": {k: (k == target_p) for k in pnames}, "duration_ms": step_ms})
    else:
        # Clean running_light (真流水灯): A亮 -> 全灭间隙 -> B亮 -> 全灭间隙 (or clean chasing across N LEDs)
        for target_p in pnames:
            frames.append({"states": {k: (k == target_p) for k in pnames}, "duration_ms": step_ms})
        if len(pnames) >= 2:
            # Add a crisp all-on sweep & all-off pause only if >2 LEDs; for 2 LEDs keep ultra-clean A->B->A->B!
            pass

    return {"ok": True, "preset": preset, "pins": pins, "frames": frames}
