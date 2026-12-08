"""Feature ③: Expected-vs-actual visual/instrument fault diagnoser (Deterministic + Multi-Vendor LLM)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from probepilot.agent.providers import LlmProviderClient
from probepilot.eda.models import BoardIR


@dataclass(slots=True)
class DiagnosisResult:
    fault_class: str  # "reverse_polarity" | "short_circuit" | "led_wiring_or_solder" | "power_rail_fault" | "ripple_fault" | "mcu_not_running" | "normal"
    title: str
    root_cause_candidates: list[dict[str, Any]] = field(default_factory=list)
    probe_checklist: list[dict[str, Any]] = field(default_factory=list)
    highlight_designators: list[str] = field(default_factory=list)
    engine: str = "deterministic_fault_tree"
    model_used: str | None = None
    confidence: float = 0.92

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_SYSTEM_PROMPT = (
    "你是 ProbePilot 资深硬件调试 AI Agent。根据紧凑的板卡网表切片与实测/实物表现异常，"
    "给出严格 JSON 格式的排障方案。必须返回 JSON 对象，字段包括："
    'fault_class(字符串), title(简明中文结论), highlight_designators(位号字符串列表), '
    'root_cause_candidates(数组，每项含 cause, probability_pct, reason), '
    'probe_checklist(数组，每项含 step, probe_point, expected_hint, if_abnormal)。'
)


def diagnose_hardware_issue(
    ir: BoardIR,
    symptom: str,
    target_net: str | None = None,
    target_designator: str | None = None,
    measured: dict[str, Any] | None = None,
    vendor_id: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
) -> DiagnosisResult:
    """Run deterministic netlist-based fault diagnosis, optionally enhanced by any configured LLM vendor."""
    base = _deterministic_diagnose(ir, symptom, target_net, target_designator, measured)

    if vendor_id and vendor_id != "offline":
        try:
            client = LlmProviderClient(vendor_id=vendor_id, api_key=api_key, model=model, base_url=base_url)
            compact_context = {
                "project": ir.project_name,
                "board_type": ir.topology.board_type if ir.topology else "unknown",
                "symptom": symptom,
                "target_net": target_net,
                "target_designator": target_designator,
                "measured": measured or {},
                "power_rails": [{"net": r.net_name, "v": r.nominal_voltage} for r in ir.power_rails[:8]],
                "leds": [
                    {
                        "led": l.led_designator,
                        "r": l.resistor_designator,
                        "r_val": l.resistor_value,
                        "mcu": l.mcu_designator,
                        "pin": l.mcu_pin_name,
                        "active": l.active_level,
                    }
                    for l in (ir.topology.leds if ir.topology else [])
                ],
                "base_candidates": base.highlight_designators,
            }
            llm_out = client.chat_json(_SYSTEM_PROMPT, json.dumps(compact_context, ensure_ascii=False))
            return DiagnosisResult(
                fault_class=str(llm_out.get("fault_class") or base.fault_class),
                title=str(llm_out.get("title") or base.title),
                root_cause_candidates=list(llm_out.get("root_cause_candidates") or base.root_cause_candidates),
                probe_checklist=list(llm_out.get("probe_checklist") or base.probe_checklist),
                highlight_designators=list(llm_out.get("highlight_designators") or base.highlight_designators),
                engine=f"llm:{vendor_id}",
                model_used=client.model,
                confidence=0.95,
            )
        except Exception:
            # Graceful fallback to deterministic engine if API call fails or key missing
            base.engine = f"deterministic_fallback({vendor_id}_unavailable)"
            return base

    return base


def _deterministic_diagnose(
    ir: BoardIR,
    symptom: str,
    target_net: str | None,
    target_designator: str | None,
    measured: dict[str, Any] | None,
) -> DiagnosisResult:
    sym = symptom.lower().strip()
    topo = ir.topology

    # 1. Anti-reverse polarity
    if sym in ("reverse_polarity", "polarity_reversed"):
        hl = [target_designator] if target_designator else [r.designator for r in (topo.regulators if topo else [])]
        return DiagnosisResult(
            fault_class="reverse_polarity",
            title="检测到电压极性相反：表笔接反或外部供电正负极反接",
            highlight_designators=[x for x in hl if x],
            root_cause_candidates=[
                {"cause": "红/黑表笔测量方向接反", "probability_pct": 70, "reason": "黑表笔未接在板卡 GND 或红黑互换导致读出等幅负压。"},
                {"cause": "外部直流输入正负极反接", "probability_pct": 30, "reason": "若表笔无误，说明输入端口正负极接反，必须立即断电。"},
            ],
            probe_checklist=[
                {"step": 1, "probe_point": "确认黑表笔稳固接触参考地 GND 焊盘", "expected_hint": "与电源负极导通", "if_abnormal": "重新定位至标明的 GND 测试点"},
                {"step": 2, "probe_point": f"红表笔接触 {target_designator or target_net or '电源输入端'}", "expected_hint": "读数应恢复正值", "if_abnormal": "立即断开外部电源，检查防反接二极管方向与供电线极性"},
            ],
        )

    # 2. Short circuit
    if sym in ("short_circuit", "rail_short"):
        rail_comps = sorted({p.split(".", 1)[0] for p in ir.nets.get(target_net or "", [])})
        # Prioritize capacitors and regulators
        ranked = sorted(rail_comps, key=lambda d: (0 if d.startswith("C") else (1 if d.startswith("U") else 2), d))
        return DiagnosisResult(
            fault_class="short_circuit",
            title=f"电源轨 {target_net or '主供电'} 对地短路，已定位 {len(ranked)} 个高危并联器件",
            highlight_designators=ranked[:6],
            root_cause_candidates=[
                {"cause": "贴片去耦电容焊锡桥连或陶瓷电容击穿", "probability_pct": 55, "reason": f"该网络共并联 {sum(1 for d in ranked if d.startswith('C'))} 颗滤波电容，是最常见冷测短路源。"},
                {"cause": "LDO/稳压芯片或 MCU 焊反/连锡", "probability_pct": 35, "reason": "检查芯片 1 脚丝印方向与密脚引脚桥连。"},
                {"cause": "TVS / 防反接二极管反焊", "probability_pct": 10, "reason": "二极管阴极丝印方向接反会直接将电源钳位到地。"},
            ],
            probe_checklist=[
                {"step": 1, "probe_point": "目视放大检查高亮电容与芯片引脚有无连锡", "expected_hint": "焊点光亮无桥连", "if_abnormal": "使用吸锡带/助焊剂拖焊清除锡桥"},
                {"step": 2, "probe_point": f"按顺序排查高亮器件：{', '.join(ranked[:4])}", "expected_hint": "阻值恢复 > 1kΩ", "if_abnormal": "使用限流电源（1V / 0.3A）或热成像快速定位发热点"},
            ],
        )

    # 3. LED mismatch with expected animation (always_off / always_on / wrong_freq)
    if sym in ("led_always_off", "led_always_on", "led_wrong_freq", "visual_mismatch"):
        led = None
        if topo and topo.leds:
            led = next((l for l in topo.leds if target_designator and l.led_designator == target_designator), topo.leds[0])
        led_des = led.led_designator if led else (target_designator or "LED1")
        r_des = led.resistor_designator if led else "R?"
        mcu_des = led.mcu_designator if led else None
        pin_name = led.mcu_pin_name if led else "GPIO"
        hl = [x for x in [led_des, r_des, mcu_des] if x]

        if sym == "led_always_off":
            return DiagnosisResult(
                fault_class="led_wiring_or_solder",
                title=f"实物 {led_des} 常灭（与预期闪烁不一致）：按网表 {mcu_des or 'PWR'} → {r_des} → {led_des} 逐点排障",
                highlight_designators=hl,
                root_cause_candidates=[
                    {"cause": f"{led_des} 贴片 LED 极性焊反", "probability_pct": 45, "reason": "0603/0805 LED 背面绿色 T 字/箭头标记极易看反，焊反后测量两端有压差但完全不亮。"},
                    {"cause": f"限流电阻 {r_des} 虚焊或贴错成高阻值（如 100kΩ）", "probability_pct": 30, "reason": "电阻开路或阻值过大导致电流不足无法点亮 LED。"},
                    {"cause": f"{mcu_des or 'MCU'} 引脚 {pin_name} 未翻转或芯片未供电/未起振", "probability_pct": 25, "reason": "若引脚电平一直不变，需回查 3.3V 供电与烧录口连接。"},
                ],
                probe_checklist=[
                    {"step": 1, "probe_point": f"万用表 DCV 档测 {mcu_des or '驱动端'} 的 {pin_name} 引脚对地电压", "expected_hint": "随预期动画在 0V 与 3.3V 之间周期跳变", "if_abnormal": "引脚恒定不变 → 检查 MCU 供电、NRST 复位脚及烧录连接"},
                    {"step": 2, "probe_point": f"测限流电阻 {r_des} 远离 LED 一端与靠近 LED 一端电压", "expected_hint": "若 LED 导通，电阻两端应有约 0.5~1.5V 压降", "if_abnormal": "电阻一端跳变另一端无电压 → 限流电阻虚焊或阻值贴错"},
                    {"step": 3, "probe_point": f"测 {led_des} 两端压差（或断电用二极管档点测 {led_des}）", "expected_hint": "二极管档正测应微亮且显示 1.8~2.8V", "if_abnormal": "反测才亮 → 确认 LED 焊反，用风枪/烙铁调转 180° 即可！"},
                ],
            )

        if sym == "led_always_on":
            return DiagnosisResult(
                fault_class="led_wiring_or_solder",
                title=f"实物 {led_des} 常亮不闪烁：检查有效电平极性或引脚对地粘连",
                highlight_designators=hl,
                root_cause_candidates=[
                    {"cause": f"{pin_name} 引脚对地/电源短路粘连", "probability_pct": 50, "reason": "IO 被外部锡桥拉死在有效电平导致 LED 一直导通。"},
                    {"cause": "固件未进入主循环或看门狗卡死", "probability_pct": 50, "reason": "程序停在初始化状态，引脚停留在默认有效电平。"},
                ],
                probe_checklist=[
                    {"step": 1, "probe_point": f"测 {pin_name} 对地电压观察是否跳变", "expected_hint": "应在 0V / 3.3V 之间切换", "if_abnormal": "一直卡死在固定电平 → 断电测该引脚对地/对 3.3V 阻值排查连锡"},
                ],
            )

    # 4. Ripple excessive
    if sym in ("ripple_excessive", "high_ripple"):
        reg = topo.regulators[0] if topo and topo.regulators else None
        hl = [reg.designator] if reg else ([target_designator] if target_designator else [])
        out_caps = [
            p.split(".", 1)[0]
            for p in ir.nets.get((reg.vout_net if reg else target_net) or "", [])
            if p.split(".", 1)[0].startswith("C")
        ]
        hl.extend(out_caps[:3])
        return DiagnosisResult(
            fault_class="ripple_fault",
            title=f"电源纹波超标：重点排查 {reg.designator if reg else '稳压器'} 输出去耦电容与探头接地",
            highlight_designators=list(dict.fromkeys(hl)),
            root_cause_candidates=[
                {"cause": "输出滤波电容漏焊/虚焊或容值不足", "probability_pct": 55, "reason": "LDO/Buck 输出端缺少低 ESR 10uF+100nF 并联滤波会引起明显纹波。"},
                {"cause": "示波器长鳄鱼夹接地引入共模开关噪声", "probability_pct": 30, "reason": "长地线环路极易耦合 50~100mV 虚假尖峰。"},
                {"cause": "输入压差不足导致 LDO 退出稳压区", "probability_pct": 15, "reason": "VIN 接近 VOUT + Dropout 时 PSRR 急剧下降。"},
            ],
            probe_checklist=[
                {"step": 1, "probe_point": "示波器探头改用短接地弹簧，开启 20MHz 带宽限制复测", "expected_hint": "真实纹波 Vpp 应 ≤ 30~50mV", "if_abnormal": "仍超标 → 确认板卡硬件滤波不足"},
                {"step": 2, "probe_point": f"检查输出电容 {', '.join(out_caps[:3]) or 'COUT'} 焊接与容值", "expected_hint": "建议 10uF(X5R/X7R) + 100nF 并联紧贴输出脚", "if_abnormal": "补焊或并联一颗低 ESR 10uF 陶瓷电容后复测"},
            ],
        )

    # 5. Default power rail fault (under_voltage / over_voltage)
    hl = [target_designator] if target_designator else [r.designator for r in (topo.regulators if topo else [])]
    return DiagnosisResult(
        fault_class="power_rail_fault",
        title=f"供电轨 {target_net or ''} 电压异常（{symptom}），建议沿电源树由上游向下游排查",
        highlight_designators=[x for x in hl if x],
        root_cause_candidates=[
            {"cause": "上游输入电压异常或未到达稳压芯片 VIN", "probability_pct": 45, "reason": "USB 供电跌落、防反接二极管压降过大或保险丝开路。"},
            {"cause": "稳压芯片型号贴错或热保护限流", "probability_pct": 35, "reason": "过压常见于贴错 5V/3.3V 版本；欠压常见于后级过流触发保护。"},
            {"cause": "使能脚 EN 浮空未拉高", "probability_pct": 20, "reason": "部分 LDO/Buck 的 EN 脚必须接高电平才会开启输出。"},
        ],
        probe_checklist=[
            {"step": 1, "probe_point": "先测量稳压器输入端 VIN 对地电压", "expected_hint": "应满足 VIN ≥ VOUT + 压差", "if_abnormal": "向上游排查供电口与输入保险/防反接元件"},
            {"step": 2, "probe_point": "测量稳压器 EN 使能脚与输出端 VOUT", "expected_hint": "EN 为高电平且 VOUT 稳定在标称值 ±5%", "if_abnormal": "若芯片发烫请立即断电排查后级短路"},
        ],
    )
