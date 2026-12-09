"""AI Hardware Copilot: netlist-aware chat with clickable EDA pad links + AI circuit test-plan generation."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from probepilot.agent.hardware_tools import (
    HARDWARE_TOOLS_SPEC_TEXT,
    HardwareToolContext,
    execute_hardware_tool,
)
from probepilot.agent.keystore import resolve_vendor_credentials
from probepilot.agent.providers import LlmProviderClient
from probepilot.eda.models import BoardIR
from probepilot.planner.testplan import DebugStep, DebugTestPlan, _find_nearest_gnd_probe, generate_debug_plan


def build_compact_board_context(
    ir: BoardIR,
    active_step: dict[str, Any] | None = None,
    latest_dmm: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compress a potentially 200+ part `BoardIR` into a clean <4KB engineering context for LLMs."""
    active_ics: list[dict[str, Any]] = []
    connectors_and_tps: list[dict[str, Any]] = []
    passives_sample: list[dict[str, Any]] = []

    for c in sorted(ir.components.values(), key=lambda x: x.designator):
        du = c.designator.upper()
        pad_nets = c.pcb.pad_nets if c.pcb else {}
        compact = {
            "des": c.designator,
            "mpn": c.manufacturer_part or c.value or "",
            "fp": c.footprint or "",
            "pins": dict(list(pad_nets.items())[:12]),
        }
        if du.startswith(("U", "IC", "Q", "VR", "LED", "D", "T", "Y")):
            active_ics.append(compact)
        elif du.startswith(("J", "H", "P", "TP", "SW", "K")):
            connectors_and_tps.append(compact)
        elif len(passives_sample) < 35 and any(
            n in {r.net_name for r in ir.power_rails} for n in pad_nets.values()
        ):
            passives_sample.append(compact)

    topo = ir.topology
    ctx: dict[str, Any] = {
        "project_name": ir.project_name,
        "board_type": topo.board_type if topo else "unknown",
        "total_components": len(ir.components),
        "total_nets": len(ir.nets),
        "power_rails": [
            {"net": r.net_name, "kind": r.kind, "nominal_v": r.nominal_voltage, "parts": r.connected_components[:8]}
            for r in ir.power_rails[:16]
        ],
        "active_ics": active_ics[:35],
        "connectors_and_tps": connectors_and_tps[:20],
        "key_power_passives": passives_sample[:25],
    }
    if topo:
        if topo.regulators:
            ctx["regulators"] = [
                {"des": r.designator, "part": r.part, "vin": r.vin_net, "vout": r.vout_net, "v": r.expected_vout}
                for r in topo.regulators
            ]
        if topo.mcus:
            ctx["mcus"] = [
                {
                    "des": m.designator,
                    "part": m.part,
                    "family": m.family,
                    "interface": m.interface,
                    "debug_pins": m.debug_pins,
                    "leds": m.controlled_leds,
                }
                for m in topo.mcus
            ]
        if topo.leds:
            ctx["leds"] = [
                {"led": l.led_designator, "r": l.resistor_designator, "mcu": l.mcu_designator, "pin": l.mcu_pin_name, "active": l.active_level}
                for l in topo.leds
            ]
    if ir.pcb_geometry.get("source_kind") == "pdf_schematic":
        ctx["source_kind"] = "pdf_schematic"
        ctx["pdf_name"] = ir.pcb_geometry.get("pdf_name")
        mods = ir.pcb_geometry.get("pdf_modules") or []
        if mods:
            ctx["onboard_peripherals"] = [
                {"module": m.get("title"), "page": int(m.get("page", 0)) + 1, "chips": m.get("chips", [])}
                for m in mods
            ]
        fw = ir.pcb_geometry.get("firmware_hints") or {}
        if fw.get("firmware_files"):
            ctx["ready_firmwares"] = [f.get("archive_name") for f in fw["firmware_files"][:8]]
    if active_step:
        ctx["current_step"] = {
            "step_id": active_step.get("step_id"),
            "title": active_step.get("title"),
            "net_name": active_step.get("net_name"),
            "red_probe": active_step.get("red_probe"),
            "black_probe": active_step.get("black_probe"),
            "expected": active_step.get("expected"),
        }
    if latest_dmm:
        ctx["live_multimeter"] = {
            "instrument": latest_dmm.get("instrument"),
            "mode": latest_dmm.get("mode"),
            "value": latest_dmm.get("value"),
            "unit": latest_dmm.get("unit"),
            "display_raw": latest_dmm.get("display_raw"),
            "range_label": latest_dmm.get("range_label"),
        }
    return ctx


def extract_locate_targets(reply_text: str, ir: BoardIR) -> list[dict[str, Any]]:
    """Extract real components & exact pin refs mentioned in AI reply so users can click to locate in EasyEDA Pro."""
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    gnd_nets = {r.net_name for r in ir.power_rails if r.kind == "ground"}
    fallback_gnd = next((tp for tp in (ir.topology.test_points if ir.topology else []) if tp.role == "gnd"), None)
    fb_blk = (
        {"designator": fallback_gnd.designator, "pad": fallback_gnd.pad_number, "net": fallback_gnd.net_name, "x": fallback_gnd.x, "y": fallback_gnd.y}
        if fallback_gnd
        else None
    )

    # Pattern 1: explicit pin refs like C12.2, U8.4, U8-4, C12第2脚, U8 的 4 脚
    pin_pat = re.compile(r"\b([A-Za-z]{1,4}\d{1,4})(?:\s*[.\-_]\s*(\d{1,3})|\s*(?:的)?第?\s*(\d{1,3})\s*(?:脚|引脚|焊盘))\b")
    for m in pin_pat.finditer(reply_text):
        des = m.group(1).upper()
        pnum = m.group(2) or m.group(3)
        comp = _lookup_component_ci(ir, des)
        if not comp or not pnum:
            continue
        key = (comp.designator, pnum)
        if key in seen:
            continue
        seen.add(key)
        px, py = (comp.pcb.pad_coords.get(pnum, (comp.pcb.x, comp.pcb.y)) if comp.pcb else (comp.sch_x or 0.0, comp.sch_y or 0.0))
        net = (comp.pcb.pad_nets.get(pnum) if comp.pcb else None) or ""
        blk = _find_nearest_gnd_probe(ir, comp.designator, px, py, fb_blk)
        found.append(
            {
                "label": f"{comp.designator}.{pnum}" + (f" ({net})" if net else ""),
                "designator": comp.designator,
                "pad": pnum,
                "net": net,
                "red_probe": {"designator": comp.designator, "pad": pnum, "net": net, "x": px, "y": py},
                "black_probe": blk,
            }
        )

    # Pattern 2: standalone designators like U8, C12, R23, LED1
    des_pat = re.compile(r"\b([A-Za-z]{1,4}\d{1,4})\b")
    for m in des_pat.finditer(reply_text):
        des = m.group(1).upper()
        comp = _lookup_component_ci(ir, des)
        if not comp:
            continue
        if any(k[0] == comp.designator for k in seen):
            continue
        # Pick best non-GND pad if available
        pad_nets = comp.pcb.pad_nets if comp.pcb else {}
        chosen_pad = next((p for p, n in pad_nets.items() if n not in gnd_nets), next(iter(pad_nets), "1"))
        net = pad_nets.get(chosen_pad, "")
        px, py = (comp.pcb.pad_coords.get(chosen_pad, (comp.pcb.x, comp.pcb.y)) if comp.pcb else (comp.sch_x or 0.0, comp.sch_y or 0.0))
        blk = _find_nearest_gnd_probe(ir, comp.designator, px, py, fb_blk)
        seen.add((comp.designator, chosen_pad))
        found.append(
            {
                "label": f"{comp.designator}" + (f".{chosen_pad} ({net})" if net else ""),
                "designator": comp.designator,
                "pad": chosen_pad,
                "net": net,
                "red_probe": {"designator": comp.designator, "pad": chosen_pad, "net": net, "x": px, "y": py},
                "black_probe": blk,
            }
        )
        if len(found) >= 32:
            break

    return found[:32]


def _lookup_component_ci(ir: BoardIR, des_upper: str):
    if des_upper in ir.components:
        return ir.components[des_upper]
    for k, v in ir.components.items():
        if k.upper() == des_upper:
            return v
    return None


_COPILOT_SYSTEM_PROMPT = (
    """你是 ProbePilot（智测领航）的资深硬件调试 AI Agent（硬件副驾），正在协助硬件工程师实测一块真实的电路板。
工作原则：
1. 严格基于提供的【真实电路板上下文（器件、引脚网表、电源轨、MCU/LED引脚、万用表实时读数）】作答，严禁编造不存在的位号或引脚！
2. 当建议用户用万用表/示波器测量或排查某个器件时，请使用标准的 `位号.脚号` 写法（例如 `C12.2`、`U8.4`、`R1.1`），界面会自动将其渲染为可点击的红圈定位按钮！
3. 回答要像一线资深硬件老兵：精炼、直接、有条理，先给结论与安全提示，再给具体测点与预期值。

"""
    + HARDWARE_TOOLS_SPEC_TEXT
)

_TOOL_CALL_PAT = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", flags=re.DOTALL | re.IGNORECASE)
_DSML_SEP = r"[\s|｜│丨]*"
_DSML_BLOCK_PAT = re.compile(
    rf"<{_DSML_SEP}DSML{_DSML_SEP}(?:function_)?calls\s*>.*?</{_DSML_SEP}DSML{_DSML_SEP}(?:function_)?calls\s*>",
    flags=re.DOTALL | re.IGNORECASE,
)
_DSML_INVOKE_PAT = re.compile(
    rf"<{_DSML_SEP}DSML{_DSML_SEP}invoke\s+name=[\"']([^\"']+)[\"']\s*>(.*?)</{_DSML_SEP}DSML{_DSML_SEP}invoke\s*>",
    flags=re.DOTALL | re.IGNORECASE,
)
_DSML_PARAM_PAT = re.compile(
    rf"<{_DSML_SEP}DSML{_DSML_SEP}parameter\s+name=[\"']([^\"']+)[\"'][^>]*>(.*?)</{_DSML_SEP}DSML{_DSML_SEP}parameter\s*>",
    flags=re.DOTALL | re.IGNORECASE,
)


def _coerce_param_value(raw_val: str) -> Any:
    s = raw_val.strip()
    if not s:
        return ""
    if s[0] in "{[\"" or s in ("true", "false", "null") or re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            pass
    return s


def _extract_tool_calls(text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse both standard `<tool_call>` JSON blocks and DeepSeek native DSML `<｜DSML｜invoke>` blocks."""
    calls: list[tuple[str, dict[str, Any]]] = []
    src = text or ""

    for m in _TOOL_CALL_PAT.finditer(src):
        raw = m.group(1).strip()
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("name"):
            args = obj.get("arguments")
            calls.append((str(obj["name"]).strip(), args if isinstance(args, dict) else {}))

    # Also parse DeepSeek native DSML `< | | DSML | | invoke name="...">` syntax!
    for m in _DSML_INVOKE_PAT.finditer(src):
        tname = m.group(1).strip()
        body = m.group(2)
        params: dict[str, Any] = {}
        for pm in _DSML_PARAM_PAT.finditer(body):
            pname = pm.group(1).strip()
            pval = _coerce_param_value(pm.group(2))
            if pname == "arguments" and isinstance(pval, dict):
                params.update(pval)
            else:
                params[pname] = pval
        if tname:
            calls.append((tname, params))

    return calls


def _strip_tool_calls(text: str) -> str:
    s = _TOOL_CALL_PAT.sub("", text or "")
    s = _DSML_BLOCK_PAT.sub("", s)
    s = _DSML_INVOKE_PAT.sub("", s)
    return s.strip()


def _try_offline_hardware_intent(question: str, tool_ctx: HardwareToolContext | None) -> list[dict[str, Any]]:
    """Allow direct natural-language hardware commands even in zero-cost offline mode."""
    if tool_ctx is None:
        return []
    q = question.strip()
    qu = q.upper()
    executed: list[dict[str, Any]] = []

    if any(k in q for k in ("读芯片", "探测芯片", "查芯片", "有没有程序", "片内程序")):
        executed.append(execute_hardware_tool("probe_swd_chip", {}, tool_ctx))
    if any(k in q for k in ("测原程序", "原程序频率", "测频", "闪得对不对")):
        m_t = re.search(r"(LED\d+|P[A-K]\d{1,2})", qu)
        executed.append(execute_hardware_tool("monitor_gpio_pin", {"target": m_t.group(1) if m_t else ""}, tool_ctx))
    if any(k in q for k in ("万用表", "量电压", "读电压", "测电压")):
        executed.append(execute_hardware_tool("read_multimeter", {}, tool_ctx))
    if any(k in q for k in ("停", "关灯", "熄灭", "恢复运行")) and any(k in q for k in ("灯", "LED", "闪", "运行")):
        m_t = re.search(r"(LED\d+|P[A-K]\d{1,2})", qu)
        executed.append(execute_hardware_tool("control_led", {"target": m_t.group(1) if m_t else "", "mode": "off"}, tool_ctx))
    elif any(k in q for k in ("流水灯", "跑马灯", "交替", "警灯", "SOS", "二进制")):
        preset = "police_strobe" if "警灯" in q else ("sos" if "SOS" in qu else ("binary_counter" if "二进制" in q else "running_light"))
        m_ms = re.search(r"(\d+)\s*MS", qu)
        step_ms = int(m_ms.group(1)) if m_ms else 350
        tool_name = "build_and_flash_led_firmware" if any(k in q for k in ("烧录", "烧进", "固件")) else "run_gpio_sequence"
        executed.append(execute_hardware_tool(tool_name, {"preset": preset, "step_ms": step_ms}, tool_ctx))
    elif any(k in q for k in ("闪", "控灯", "点灯", "点亮", "常亮", "亮起来")):
        m_t = re.search(r"(LED\d+|P[A-K]\d{1,2})", qu)
        m_f = re.search(r"(\d+(?:\.\d+)?)\s*HZ", qu)
        mode = "on" if ("常亮" in q or ("点亮" in q and "闪" not in q)) else "blink"
        freq = float(m_f.group(1)) if m_f else 1.0
        executed.append(
            execute_hardware_tool(
                "control_led",
                {"target": m_t.group(1) if m_t else "", "mode": mode, "freq_hz": freq},
                tool_ctx,
            )
        )
    return executed


def _build_cache_friendly_messages(
    ir: BoardIR,
    question: str,
    history: list[dict[str, str]] | None,
    active_step: dict[str, Any] | None,
    latest_dmm: dict[str, Any] | None,
) -> tuple[list[dict[str, str]], str]:
    """Separate immutable static board JSON prefix from dynamic live step/DMM state for 80-95% KV cache hits."""
    static_ctx = build_compact_board_context(ir, active_step=None, latest_dmm=None)
    static_prefix = "【当前真实电路板静态结构 JSON】\n" + json.dumps(
        static_ctx, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    msgs: list[dict[str, str]] = [
        {"role": "user", "content": static_prefix},
        {"role": "assistant", "content": "已缓存电路板静态网表与器件结构，请继续。"},
    ]
    # Preserve up to 24 messages (12 full Q&A turns) strictly append-only so KV prefix cache stays warm!
    for turn in (history or [])[-24:]:
        role = "assistant" if turn.get("role") == "assistant" else "user"
        content = str(turn.get("content") or "").strip()
        if content:
            msgs.append({"role": role, "content": content})

    live_bits: list[str] = []
    if active_step:
        red = active_step.get("red_probe") or {}
        live_bits.append(
            f"当前步骤={active_step.get('step_id', '')}:{active_step.get('title', '')} "
            f"网络={active_step.get('net_name', '')} 红笔={red.get('designator', '')}.{red.get('pad', '')}"
        )
    if latest_dmm:
        live_bits.append(
            f"万用表={latest_dmm.get('mode', '')} {latest_dmm.get('display_raw', '')} {latest_dmm.get('unit', '')}"
        )
    user_turn = question if not live_bits else f"{question}\n[实时台面: {' | '.join(live_bits)}]"
    msgs.append({"role": "user", "content": user_turn})
    return msgs, user_turn


def _merge_usage(acc: dict[str, int], u: dict[str, int]) -> None:
    if not u:
        return
    for k in ("prompt_tokens", "completion_tokens", "total_tokens", "cache_hit_tokens", "cache_miss_tokens"):
        acc[k] = acc.get(k, 0) + int(u.get(k, 0))


def _finalize_usage(acc: dict[str, int]) -> dict[str, Any]:
    pt = acc.get("prompt_tokens", 0)
    hit = acc.get("cache_hit_tokens", 0)
    pct = round((hit / pt) * 100.0, 1) if pt > 0 else 0.0
    return {
        "prompt_tokens": pt,
        "completion_tokens": acc.get("completion_tokens", 0),
        "total_tokens": acc.get("total_tokens", 0),
        "cache_hit_tokens": hit,
        "cache_miss_tokens": acc.get("cache_miss_tokens", max(pt - hit, 0)),
        "cache_hit_pct": pct,
    }


class _ToolTagStreamFilter:
    """Suppress `<tool_call>` and DeepSeek `<｜DSML｜...>` blocks from visible live stream while forwarding prose."""

    _TOOL_OPEN = re.compile(r"<tool_call>", flags=re.IGNORECASE)
    _TOOL_CLOSE = re.compile(r"</tool_call>", flags=re.IGNORECASE)
    _DSML_OPEN = re.compile(rf"<{_DSML_SEP}DSML{_DSML_SEP}(?:function_)?calls\s*>", flags=re.IGNORECASE)
    _DSML_CLOSE = re.compile(rf"</{_DSML_SEP}DSML{_DSML_SEP}(?:function_)?calls\s*>", flags=re.IGNORECASE)
    _DSML_INV_OPEN = re.compile(rf"<{_DSML_SEP}DSML{_DSML_SEP}invoke\b[^>]*>", flags=re.IGNORECASE)
    _DSML_INV_CLOSE = re.compile(rf"</{_DSML_SEP}DSML{_DSML_SEP}invoke\s*>", flags=re.IGNORECASE)
    _PARTIAL_TAIL = re.compile(r"<(?:t(?:o(?:o(?:l(?:_(?:c(?:a(?:l(?:l)?)?)?)?)?)?)?)?|[\s|｜│丨]+(?:D(?:S(?:M(?:L(?:[\s|｜│丨]*(?:f(?:u(?:n(?:c(?:t(?:i(?:o(?:n(?:_)?)?)?)?)?)?)?)?|c(?:a(?:l(?:l(?:s)?)?)?)?|i(?:n(?:v(?:o(?:k(?:e)?)?)?)?)?)?)?)?)?)?)?)$", flags=re.IGNORECASE)

    def __init__(self) -> None:
        self._buf = ""
        self._mode: str | None = None  # None | "tool" | "dsml_calls" | "dsml_invoke"

    def feed(self, chunk: str) -> str:
        self._buf += chunk
        out: list[str] = []
        while self._buf:
            if self._mode == "tool":
                m = self._TOOL_CLOSE.search(self._buf)
                if not m:
                    if len(self._buf) > 32:
                        self._buf = self._buf[-32:]
                    break
                self._buf = self._buf[m.end() :]
                self._mode = None
            elif self._mode == "dsml_calls":
                m = self._DSML_CLOSE.search(self._buf)
                if not m:
                    if len(self._buf) > 48:
                        self._buf = self._buf[-48:]
                    break
                self._buf = self._buf[m.end() :]
                self._mode = None
            elif self._mode == "dsml_invoke":
                m = self._DSML_INV_CLOSE.search(self._buf)
                if not m:
                    if len(self._buf) > 48:
                        self._buf = self._buf[-48:]
                    break
                self._buf = self._buf[m.end() :]
                self._mode = None
            else:
                # Find earliest complete opening tag among <tool_call>, DSML calls, DSML invoke
                candidates: list[tuple[int, int, str]] = []
                for pat, mode in (
                    (self._TOOL_OPEN, "tool"),
                    (self._DSML_OPEN, "dsml_calls"),
                    (self._DSML_INV_OPEN, "dsml_invoke"),
                ):
                    m = pat.search(self._buf)
                    if m:
                        candidates.append((m.start(), m.end(), mode))
                if candidates:
                    candidates.sort(key=lambda x: x[0])
                    st, en, mode = candidates[0]
                    if st > 0:
                        out.append(self._buf[:st])
                    self._buf = self._buf[en:]
                    self._mode = mode
                else:
                    # Keep possible partial `<tool_call>` or `< | | DSML | | calls>` prefix at tail
                    pm = self._PARTIAL_TAIL.search(self._buf)
                    if pm:
                        if pm.start() > 0:
                            out.append(self._buf[: pm.start()])
                        self._buf = self._buf[pm.start() :]
                    else:
                        out.append(self._buf)
                        self._buf = ""
                    break
        return "".join(out)

    def flush(self) -> str:
        if self._mode is not None:
            self._buf = ""
            return ""
        rem = self._buf
        self._buf = ""
        return rem


def stream_hardware_copilot(
    ir: BoardIR,
    question: str,
    history: list[dict[str, str]] | None = None,
    active_step: dict[str, Any] | None = None,
    latest_dmm: dict[str, Any] | None = None,
    vendor_id: str | None = None,
    workspace_root: Path | None = None,
    tool_ctx: HardwareToolContext | None = None,
    cancel_event: threading.Event | None = None,
) -> Iterator[dict[str, Any]]:
    """Real-time SSE event generator: reasoning + streaming content + hardware tool calls + KV cache stats."""
    t0 = time.perf_counter()
    vid, api_key, model, base_url = resolve_vendor_credentials(vendor_id, workspace_root)
    eff_tool_ctx = tool_ctx or HardwareToolContext(ir=ir)

    if vid == "offline" or (not api_key and vid != "ollama"):
        res = ask_hardware_copilot(
            ir=ir,
            question=question,
            history=history,
            active_step=active_step,
            latest_dmm=latest_dmm,
            vendor_id=vendor_id,
            workspace_root=workspace_root,
            tool_ctx=eff_tool_ctx,
        )
        for tc in res.get("tool_calls") or []:
            yield {"type": "tool_result", "tool": tc}
        for act in res.get("ui_actions") or []:
            yield {"type": "ui_action", "action": act}
        yield {"type": "content", "delta": res.get("reply") or ""}
        yield {
            "type": "done",
            "ok": True,
            "reply": res.get("reply") or "",
            "reasoning": "",
            "stored_user_content": question,
            "stored_assistant_content": res.get("reply") or "",
            "locate_targets": res.get("locate_targets") or [],
            "tool_calls": res.get("tool_calls") or [],
            "ui_actions": res.get("ui_actions") or [],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cache_hit_tokens": 0, "cache_miss_tokens": 0, "cache_hit_pct": 0.0},
            "engine": res.get("engine") or "offline_local",
            "model": res.get("model") or "deterministic",
            "latency_ms": res.get("latency_ms") or 2,
            "stopped": False,
        }
        return

    client = LlmProviderClient(vendor_id=vid, api_key=api_key, model=model, base_url=base_url, timeout_sec=90.0)
    msgs, stored_user_turn = _build_cache_friendly_messages(ir, question, history, active_step, latest_dmm)

    executed_tools: list[dict[str, Any]] = []
    usage_acc: dict[str, int] = {}
    all_reasoning_parts: list[str] = []
    visible_reply_parts: list[str] = []
    stopped = False
    max_rounds = 4

    for round_idx in range(max_rounds):
        if cancel_event is not None and cancel_event.is_set():
            stopped = True
            break

        if round_idx > 0 and all_reasoning_parts:
            sep = f"\n\n--- 第 {round_idx + 1} 轮思考（基于真实硬件回执）---\n"
            all_reasoning_parts.append(sep)
            yield {"type": "reasoning", "delta": sep}

        raw_round_chunks: list[str] = []
        tag_filter = _ToolTagStreamFilter()
        round_usage: dict[str, int] = {}

        for ev in client.chat_stream(_COPILOT_SYSTEM_PROMPT, msgs, cancel_event=cancel_event):
            if cancel_event is not None and cancel_event.is_set():
                stopped = True
                break
            etype = ev.get("type")
            if etype == "reasoning":
                delta = str(ev.get("delta") or "")
                if delta:
                    all_reasoning_parts.append(delta)
                    yield {"type": "reasoning", "delta": delta}
            elif etype == "content":
                delta = str(ev.get("delta") or "")
                if delta:
                    raw_round_chunks.append(delta)
                    vis = tag_filter.feed(delta)
                    if vis:
                        visible_reply_parts.append(vis)
                        yield {"type": "content", "delta": vis}
            elif etype == "usage":
                round_usage = ev.get("usage") or {}

        rem = tag_filter.flush()
        if rem:
            visible_reply_parts.append(rem)
            yield {"type": "content", "delta": rem}
        _merge_usage(usage_acc, round_usage)
        if round_usage:
            yield {"type": "usage", "usage": _finalize_usage(usage_acc)}

        if stopped:
            break

        raw_reply = "".join(raw_round_chunks)
        calls = _extract_tool_calls(raw_reply)
        if not calls:
            break

        tool_result_blocks: list[str] = []
        for tool_name, tool_args in calls[:4]:
            if cancel_event is not None and cancel_event.is_set():
                stopped = True
                break
            yield {"type": "tool_start", "name": tool_name, "arguments": tool_args}
            res = execute_hardware_tool(tool_name, tool_args, eff_tool_ctx)
            executed_tools.append(res)
            tc_pub = {"name": res["name"], "arguments": res["arguments"], "ok": res["ok"], "summary": res["summary"]}
            yield {"type": "tool_result", "tool": tc_pub}
            if res.get("ui_sync"):
                yield {"type": "ui_action", "action": res["ui_sync"]}
            compact_res = {"ok": res["ok"], "summary": res["summary"], "result": res["result"]}
            tool_result_blocks.append(
                f"<tool_result name=\"{tool_name}\">\n{json.dumps(compact_res, ensure_ascii=False)}\n</tool_result>"
            )

        if stopped:
            break

        msgs.append({"role": "assistant", "content": raw_reply})
        msgs.append(
            {
                "role": "user",
                "content": (
                    "\n".join(tool_result_blocks)
                    + "\n以上是真实硬件执行返回结果。如果还需要继续执行下一步工具可再输出 `<tool_call>`；"
                    "如果已经完成用户要求，请直接用精炼中文汇总结果，不要重复调用同一工具。"
                ),
            }
        )

    final_reply = "".join(visible_reply_parts).strip()
    if not final_reply and executed_tools and not stopped:
        final_reply = "\n".join(
            f"{'✅' if t['ok'] else '❌'} `{t['name']}`：{t['summary']}" for t in executed_tools
        )
        yield {"type": "content", "delta": final_reply}

    # Include compact tool summary in stored assistant history so multi-turn memory remembers executed hardware actions
    tool_mem = ""
    if executed_tools:
        tool_mem = "[已执行硬件工具: " + "; ".join(f"{t['name']}->{t['summary']}" for t in executed_tools) + "]\n"
    stored_asst = (tool_mem + final_reply).strip()
    ms = int((time.perf_counter() - t0) * 1000)
    yield {
        "type": "done",
        "ok": True,
        "reply": final_reply,
        "reasoning": "".join(all_reasoning_parts).strip(),
        "stored_user_content": stored_user_turn,
        "stored_assistant_content": stored_asst,
        "locate_targets": extract_locate_targets(final_reply, ir),
        "tool_calls": [
            {"name": t["name"], "arguments": t["arguments"], "ok": t["ok"], "summary": t["summary"]}
            for t in executed_tools
        ],
        "ui_actions": [t["ui_sync"] for t in executed_tools if t.get("ui_sync")],
        "usage": _finalize_usage(usage_acc),
        "engine": f"llm:{vid}",
        "model": client.model,
        "latency_ms": ms,
        "stopped": stopped,
    }


def ask_hardware_copilot(
    ir: BoardIR,
    question: str,
    history: list[dict[str, str]] | None = None,
    active_step: dict[str, Any] | None = None,
    latest_dmm: dict[str, Any] | None = None,
    vendor_id: str | None = None,
    workspace_root: Path | None = None,
    tool_ctx: HardwareToolContext | None = None,
) -> dict[str, Any]:
    """Chat with the configured LLM (e.g. DeepSeek) with real-hardware ReAct tool-calling."""
    vid, api_key, model, base_url = resolve_vendor_credentials(vendor_id, workspace_root)
    ctx = build_compact_board_context(ir, active_step=active_step, latest_dmm=latest_dmm)
    eff_tool_ctx = tool_ctx or HardwareToolContext(ir=ir)

    if vid == "offline" or (not api_key and vid != "ollama"):
        executed = _try_offline_hardware_intent(question, eff_tool_ctx)
        if executed:
            lines = ["✅ 【本地硬件 Agent 已直接执行】"]
            for t in executed:
                icon = "✅" if t["ok"] else "❌"
                lines.append(f"- {icon} `{t['name']}`：{t['summary']}")
            reply = "\n".join(lines)
            return {
                "ok": True,
                "reply": reply,
                "locate_targets": extract_locate_targets(reply, ir),
                "tool_calls": [
                    {"name": t["name"], "arguments": t["arguments"], "ok": t["ok"], "summary": t["summary"]}
                    for t in executed
                ],
                "ui_actions": [t["ui_sync"] for t in executed if t.get("ui_sync")],
                "usage": _finalize_usage({}),
                "engine": "offline_agent",
                "model": "deterministic",
                "latency_ms": 5,
            }

        # Helpful offline engineering response using real BoardIR
        ic_list = ", ".join(f"{x['des']}({x['mpn']})" for x in ctx["active_ics"][:8] if x["mpn"]) or "无显著有源芯片"
        rail_list = ", ".join(
            f"{r['net']}({r['nominal_v']}V)" if r["nominal_v"] is not None else r["net"]
            for r in ctx["power_rails"]
            if r["kind"] == "power"
        ) or "未识别电源轨"
        dmm_str = (
            f"当前万用表实时读数：{latest_dmm.get('mode')} {latest_dmm.get('display_raw')} {latest_dmm.get('unit')}"
            if latest_dmm
            else "当前万用表暂无实时读数"
        )
        reply = (
            f"【离线本地引擎回复】（如需 DeepSeek 深度电路推理，请点击顶部「🤖 AI 模型」填入 DeepSeek API Key 并设为默认）\n\n"
            f"• 当前板卡：**{ir.project_name}**（共 {len(ir.components)} 个器件，{len(ir.nets)} 条网络）\n"
            f"• 关键电源轨：{rail_list}\n"
            f"• 核心芯片/有源器件：{ic_list}\n"
            f"• {dmm_str}\n\n"
            f"💡 你也可以直接对我下指令，例如：「读芯片」「让 LED1 以 2Hz 闪烁」「常亮 LED2」「停止闪灯」「测原程序频率」。"
        )
        return {
            "ok": True,
            "reply": reply,
            "locate_targets": extract_locate_targets(reply, ir),
            "tool_calls": [],
            "ui_actions": [],
            "usage": _finalize_usage({}),
            "engine": "offline_local",
            "model": "deterministic",
            "latency_ms": 2,
        }

    t0 = time.perf_counter()
    client = LlmProviderClient(vendor_id=vid, api_key=api_key, model=model, base_url=base_url, timeout_sec=60.0)
    msgs, _ = _build_cache_friendly_messages(ir, question, history, active_step, latest_dmm)

    executed_tools: list[dict[str, Any]] = []
    usage_acc: dict[str, int] = {}
    final_reply = ""
    max_rounds = 4

    for _round in range(max_rounds):
        raw_reply = client.chat_text(_COPILOT_SYSTEM_PROMPT, msgs)
        _merge_usage(usage_acc, client.last_usage)
        calls = _extract_tool_calls(raw_reply)
        if not calls:
            final_reply = raw_reply.strip()
            break

        tool_result_blocks: list[str] = []
        for tool_name, tool_args in calls[:4]:
            res = execute_hardware_tool(tool_name, tool_args, eff_tool_ctx)
            executed_tools.append(res)
            compact_res = {"ok": res["ok"], "summary": res["summary"], "result": res["result"]}
            tool_result_blocks.append(
                f"<tool_result name=\"{tool_name}\">\n{json.dumps(compact_res, ensure_ascii=False)}\n</tool_result>"
            )

        msgs.append({"role": "assistant", "content": raw_reply})
        msgs.append(
            {
                "role": "user",
                "content": (
                    "\n".join(tool_result_blocks)
                    + "\n以上是真实硬件执行返回结果。如果还需要继续执行下一步工具可再输出 `<tool_call>`；"
                    "如果已经完成用户要求，请直接用精炼中文汇总结果，不要重复调用同一工具。"
                ),
            }
        )
        final_reply = _strip_tool_calls(raw_reply)
    else:
        if not final_reply and executed_tools:
            final_reply = "\n".join(
                f"{'✅' if t['ok'] else '❌'} `{t['name']}`：{t['summary']}" for t in executed_tools
            )

    if not final_reply and executed_tools:
        final_reply = "\n".join(
            f"{'✅' if t['ok'] else '❌'} `{t['name']}`：{t['summary']}" for t in executed_tools
        )

    ms = int((time.perf_counter() - t0) * 1000)
    return {
        "ok": True,
        "reply": final_reply,
        "locate_targets": extract_locate_targets(final_reply, ir),
        "tool_calls": [
            {"name": t["name"], "arguments": t["arguments"], "ok": t["ok"], "summary": t["summary"]}
            for t in executed_tools
        ],
        "ui_actions": [t["ui_sync"] for t in executed_tools if t.get("ui_sync")],
        "usage": _finalize_usage(usage_acc),
        "engine": f"llm:{vid}",
        "model": client.model,
        "latency_ms": ms,
    }


_AI_PLAN_SYSTEM_PROMPT = """你是资深硬件测试架构师。根据提供的真实电路板网表 JSON，深入分析整块板子的电路原理、功能模块与上电调试风险，返回一个严格合法的 JSON 对象（不要 Markdown 代码块），字段格式如下：
{
  "board_overview": "2~3句中文电路原理总览（说明这是什么板子、核心信号流与供电架构）",
  "functional_blocks": [
    {"name": "模块名", "components": ["U1", "C1"], "role": "简明作用"}
  ],
  "steps": [
    {
      "phase": "cold_check|power_check|ripple_check|mcu_control|visual_verify",
      "title": "步骤标题",
      "instruction": "具体表笔操作说明（必须使用真实存在的位号和脚号）",
      "red_designator": "真实存在的位号，例如 C12 或 U8",
      "red_pad": "该器件上真实存在的脚号字符串，例如 2",
      "net_name": "该脚对应的网络名",
      "expected_voltage": 3.3,
      "safety_tip": "一句话防烧板提示"
    }
  ]
}
注意：steps 生成 5~8 步，必须遵循先断电冷测防短路、再逐级上电测关键电源轨/基准源/运放偏置或 MCU 调试口的专业顺序；所有位号和脚号必须严格来自输入 JSON！
"""


def generate_ai_enhanced_plan(
    ir: BoardIR,
    vendor_id: str | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Ask DeepSeek/LLM to deeply understand the circuit and produce a real-pad-grounded debug plan."""
    vid, api_key, model, base_url = resolve_vendor_credentials(vendor_id, workspace_root)
    if vid == "offline" or (not api_key and vid != "ollama"):
        raise RuntimeError("请先在「🤖 多模型 AI 引擎」中填入 DeepSeek（或任意大模型）的 API Key 并设为默认，再使用 AI 深度电路分析。")

    t0 = time.perf_counter()
    client = LlmProviderClient(vendor_id=vid, api_key=api_key, model=model, base_url=base_url, timeout_sec=75.0)
    ctx = build_compact_board_context(ir)
    raw = client.chat_json(_AI_PLAN_SYSTEM_PROMPT, json.dumps(ctx, ensure_ascii=False))
    ms = int((time.perf_counter() - t0) * 1000)

    fallback_plan = generate_debug_plan(ir)
    gnd_tp = next((tp for tp in (ir.topology.test_points if ir.topology else []) if tp.role == "gnd"), None)
    default_black = (
        {"designator": gnd_tp.designator, "pad": gnd_tp.pad_number, "net": gnd_tp.net_name, "x": gnd_tp.x, "y": gnd_tp.y}
        if gnd_tp
        else None
    )

    grounded_steps: list[DebugStep] = []
    for idx, item in enumerate(raw.get("steps") or [], start=1):
        if not isinstance(item, dict):
            continue
        des_raw = str(item.get("red_designator") or "").strip().upper()
        comp = _lookup_component_ci(ir, des_raw) if des_raw else None
        pad_num = str(item.get("red_pad") or "").strip()
        net_name = str(item.get("net_name") or "").strip()

        red_probe = None
        black_probe = default_black
        target_des: list[str] = []

        if comp:
            pad_nets = comp.pcb.pad_nets if comp.pcb else {}
            if not pad_num or pad_num not in pad_nets:
                if net_name:
                    pad_num = next((p for p, n in pad_nets.items() if n == net_name), pad_num or next(iter(pad_nets), "1"))
                else:
                    pad_num = next(iter(pad_nets), "1")
            actual_net = pad_nets.get(pad_num, net_name)
            px, py = (comp.pcb.pad_coords.get(pad_num, (comp.pcb.x, comp.pcb.y)) if comp.pcb else (comp.sch_x or 0.0, comp.sch_y or 0.0))
            red_probe = {"designator": comp.designator, "pad": pad_num, "net": actual_net, "x": px, "y": py}
            black_probe = _find_nearest_gnd_probe(ir, comp.designator, px, py, default_black)
            target_des = list(dict.fromkeys([comp.designator] + ([black_probe["designator"]] if black_probe else [])))
            net_name = actual_net or net_name

        phase = str(item.get("phase") or "power_check")
        inst_map = {
            "cold_check": "ut61eplus_ohm",
            "power_check": "ut61eplus_dcv",
            "ripple_check": "scpi_scope",
            "mcu_control": "mcu_swd",
            "visual_verify": "visual",
        }
        exp_v = item.get("expected_voltage")
        if phase == "cold_check":
            expected: dict[str, Any] = {"metric": "resistance_ohm", "min": 20.0, "unit": "Ω"}
        elif phase == "ripple_check":
            expected = {"metric": "ripple_vpp_mv", "max": 40.0, "unit": "mV"}
        elif isinstance(exp_v, (int, float)):
            nom = float(exp_v)
            tol = max(abs(nom) * 0.08, 0.15)
            expected = {"metric": "dc_voltage_v", "nominal": round(nom, 3), "min": round(nom - tol, 3), "max": round(nom + tol, 3), "unit": "V"}
        else:
            expected = {"metric": "dc_voltage_v", "unit": "V"}

        grounded_steps.append(
            DebugStep(
                step_id=f"AI_{idx:02d}",
                order=idx,
                phase=phase,
                title=str(item.get("title") or f"AI 调试步骤 {idx}"),
                instruction=str(item.get("instruction") or ""),
                instrument=inst_map.get(phase, "ut61eplus_dcv"),
                target_designators=target_des,
                red_probe=red_probe,
                black_probe=black_probe,
                net_name=net_name or None,
                expected=expected,
                safety_tip=str(item.get("safety_tip") or "确认表笔尖不短接相邻焊盘。"),
            )
        )

    plan = DebugTestPlan(
        project_name=ir.project_name,
        board_type=ir.topology.board_type if ir.topology else "unknown",
        summary=str(raw.get("board_overview") or fallback_plan.summary),
        steps=grounded_steps or fallback_plan.steps,
        warnings=list(ir.warnings),
    )
    return {
        "ok": True,
        "engine": f"llm:{vid}",
        "model": client.model,
        "latency_ms": ms,
        "board_overview": str(raw.get("board_overview") or ""),
        "functional_blocks": list(raw.get("functional_blocks") or []),
        "plan": plan.to_dict(),
    }
