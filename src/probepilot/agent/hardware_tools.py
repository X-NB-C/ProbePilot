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
from typing import Any, Callable

from probepilot.eda.models import BoardIR
from probepilot.mcu.controller import (
    control_mcu_led,
    flash_firmware_via_swd,
    monitor_live_gpio_pin,
    probe_swd_target,
    read_swd_memory,
)


HARDWARE_TOOLS_SPEC_TEXT = """【你拥有真实硬件控制工具（AI Agent Tool-Calling）】
当用户要求你控制 LED/引脚、检测芯片或片内程序、测量引脚真实闪烁频率、读取万用表电压/阻值、读取 MCU 寄存器、烧录 .hex 固件，或在原理图/EDA中定位器件时，**不要只给文字教程，直接调用工具执行真实硬件操作！**

调用格式：在回复中输出一个或多个严格的 `<tool_call>` JSON 块（可一次调用多个工具）：
<tool_call>{"name": "工具名", "arguments": {参数JSON}}</tool_call>

可用工具清单：
1. `probe_swd_chip` — 通过 SWD 烧录器握手芯片，读取芯片型号/内核/IDCODE 与片内 Flash 是否已有程序及运行状态。
   参数：`{}`
2. `control_led` — 直接通过 SWD 操控开发板 LED（零固件即可点亮/熄灭/按任意频率同步闪烁；`off` 会释放 CPU 恢复原程序运行）。
   参数：`{"target": "LED1 或 LED2 或 PE9 或 PE10", "mode": "blink" | "on" | "off", "freq_hz": 1.0}`
3. `monitor_gpio_pin` — 不暂停原程序，通过 SWD 实时采样引脚电平，测量片内已有固件驱动该引脚的真实闪烁频率与占空比。
   参数：`{"target": "LED1 或 PE9", "duration_sec": 2.0}`
4. `read_multimeter` — 读取当前已连接的优利德 UT61E+ 实时万用表数值（电压/电阻/通断）。
   参数：`{}`
5. `read_swd_memory` — 非侵入读取 MCU 指定地址的 32 位寄存器值（如 GPIO IDR/ODR、RCC 时钟使能寄存器）。
   参数：`{"address": "0x58021010", "count": 1}`
6. `flash_firmware` — 通过 SWD (pyOCD) 将资料包里发现的 `.hex`/`.bin` 固件烧录进开发板并复位运行（仅在用户明确要求烧录时调用）。
   参数：`{"firmware_name": "led_blink.hex"}`（留空则默认烧录列表中的第一个 .hex）
7. `locate_component` — 在原理图或嘉立创 EDA 中高亮定位指定器件或引脚。
   参数：`{"designator": "LED1", "pad": "1"}`

规则：
- 需要动手查硬件/控灯/测表时，**直接输出 `<tool_call>...</tool_call>`**，不要提前编造执行结果！
- 收到 `<tool_result>` 真实硬件回执后，再基于真实数据向用户简明汇报结果，不要重复调用已经成功的工具。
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

    return {
        "name": tool,
        "arguments": args,
        "ok": False,
        "summary": f"未知硬件工具: {tool}",
        "result": {"ok": False, "error": f"不支持的工具名: {tool}"},
        "ui_sync": None,
    }
