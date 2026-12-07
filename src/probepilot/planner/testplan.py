"""Generate step-by-step safe power-on, probe guidance, and MCU control test plans from `BoardIR`."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from probepilot.eda.models import BoardIR


@dataclass(slots=True)
class DebugStep:
    step_id: str
    order: int
    phase: str  # "cold_check" | "power_check" | "ripple_check" | "mcu_control" | "visual_verify"
    title: str
    instruction: str
    instrument: str  # "ut61eplus_ohm" | "ut61eplus_dcv" | "scpi_scope" | "mcu_swd" | "mcu_uart" | "visual"
    target_designators: list[str] = field(default_factory=list)
    red_probe: dict[str, Any] | None = None
    black_probe: dict[str, Any] | None = None
    net_name: str | None = None
    expected: dict[str, Any] = field(default_factory=dict)
    mcu_action: dict[str, Any] | None = None
    safety_tip: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DebugTestPlan:
    project_name: str
    board_type: str
    summary: str
    steps: list[DebugStep] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "board_type": self.board_type,
            "summary": self.summary,
            "steps": [s.to_dict() for s in self.steps],
            "warnings": self.warnings,
        }


def generate_debug_plan(ir: BoardIR) -> DebugTestPlan:
    """Build a deterministic, safety-first hardware bring-up & debugging plan from `BoardIR`."""
    topo = ir.topology
    if topo is None:
        raise ValueError("BoardIR 缺少 topology 数据，无法生成调试计划。")

    steps: list[DebugStep] = []
    order = 1

    gnd_tp = next((tp for tp in topo.test_points if tp.role == "gnd"), None)
    black_probe = (
        {
            "designator": gnd_tp.designator,
            "pad": gnd_tp.pad_number,
            "net": gnd_tp.net_name,
            "x": gnd_tp.x,
            "y": gnd_tp.y,
        }
        if gnd_tp
        else None
    )

    power_tps = [tp for tp in topo.test_points if tp.role == "power"]
    # Sort power rails from higher input rail (e.g. 5V) to regulated rail (e.g. 3.3V)
    power_tps.sort(key=lambda t: abs(t.expected_voltage or 0.0), reverse=True)

    # Step 1: Cold resistance check before powering on (prevent magic smoke!)
    primary_rail = power_tps[-1] if power_tps else None
    if primary_rail is not None:
        steps.append(
            DebugStep(
                step_id=f"STEP_{order:02d}",
                order=order,
                phase="cold_check",
                title=f"断电冷测：{primary_rail.net_name} 对地阻值防短路",
                instruction=(
                    f"【严禁上电】将万用表拨至电阻/蜂鸣档，黑表笔接 {black_probe['designator'] if black_probe else 'GND'}，"
                    f"红表笔点触 {primary_rail.designator}（{primary_rail.net_name}）。确认对地阻值 > 20Ω 无短路后再上电。"
                ),
                instrument="ut61eplus_ohm",
                target_designators=[primary_rail.designator] + ([gnd_tp.designator] if gnd_tp else []),
                red_probe={
                    "designator": primary_rail.designator,
                    "pad": primary_rail.pad_number,
                    "net": primary_rail.net_name,
                    "x": primary_rail.x,
                    "y": primary_rail.y,
                },
                black_probe=black_probe,
                net_name=primary_rail.net_name,
                expected={"metric": "resistance_ohm", "min": 20.0, "unit": "Ω"},
                safety_tip="若阻值 < 10Ω 切勿通电，优先排查去耦电容焊锡桥连或 LDO/MCU 反焊。",
            )
        )
        order += 1

    # Step 2..N: Powered DC voltage checks on each power rail
    for tp in power_tps:
        nom = tp.expected_voltage
        tol = max(abs(nom) * 0.06, 0.15) if nom is not None else None
        expected = (
            {
                "metric": "dc_voltage_v",
                "nominal": round(nom, 3),
                "min": round(nom - tol, 3),
                "max": round(nom + tol, 3),
                "unit": "V",
            }
            if nom is not None and tol is not None
            else {"metric": "dc_voltage_v", "unit": "V"}
        )
        v_desc = f"{nom:g}V (±6%)" if nom is not None else "标称直流电压"
        steps.append(
            DebugStep(
                step_id=f"STEP_{order:02d}",
                order=order,
                phase="power_check",
                title=f"上电实测：{tp.net_name} 直流供电电压",
                instruction=(
                    f"给板卡上电，万用表拨至 DCV 档。黑表笔接参考地 {black_probe['designator'] if black_probe else 'GND'}，"
                    f"红表笔测量 {tp.designator}（{tp.net_name}），预期读数 {v_desc}。"
                ),
                instrument="ut61eplus_dcv",
                target_designators=[tp.designator] + ([gnd_tp.designator] if gnd_tp else []),
                red_probe={
                    "designator": tp.designator,
                    "pad": tp.pad_number,
                    "net": tp.net_name,
                    "x": tp.x,
                    "y": tp.y,
                },
                black_probe=black_probe,
                net_name=tp.net_name,
                expected=expected,
                safety_tip="如读数呈负值，软件将自动触发【表笔/电源接反】告警。",
            )
        )
        order += 1

    # Step: Ripple check for LDO / Buck regulator outputs
    for reg in topo.regulators:
        if not reg.vout_net:
            continue
        reg_tp = next((tp for tp in topo.test_points if tp.net_name == reg.vout_net), None)
        red_p = (
            {
                "designator": reg_tp.designator,
                "pad": reg_tp.pad_number,
                "net": reg_tp.net_name,
                "x": reg_tp.x,
                "y": reg_tp.y,
            }
            if reg_tp
            else {"designator": reg.designator, "pad": "OUT", "net": reg.vout_net, "x": reg.x or 0.0, "y": reg.y or 0.0}
        )
        steps.append(
            DebugStep(
                step_id=f"STEP_{order:02d}",
                order=order,
                phase="ripple_check",
                title=f"示波器纹波检测：{reg.designator} ({reg.part}) 输出 {reg.vout_net}",
                instruction=(
                    f"将示波器 CH1 设为 AC 耦合 + 20MHz 带宽限制，探头弹簧接地，测量 {red_p['designator']}（{reg.vout_net}）纹波。"
                    f"预期峰峰值 Vpp ≤ {reg.max_ripple_mv:g}mV。"
                ),
                instrument="scpi_scope",
                target_designators=[reg.designator, red_p["designator"]],
                red_probe=red_p,
                black_probe=black_probe,
                net_name=reg.vout_net,
                expected={
                    "metric": "ripple_vpp_mv",
                    "max": reg.max_ripple_mv,
                    "nominal_v": reg.expected_vout,
                    "unit": "mV",
                },
                safety_tip="若纹波明显超标，优先检查输出端 MLCC/电解滤波电容容值、ESR 与接地回路。",
            )
        )
        order += 1

    # Step: MCU GPIO LED blink control + expected animation comparison
    for led in topo.leds:
        if led.control_type != "mcu_gpio" or not led.mcu_designator:
            continue
        mcu = next((m for m in topo.mcus if m.designator == led.mcu_designator), None)
        if not mcu:
            continue
        inst = "mcu_swd" if mcu.family in ("stm32", "ch32") else "mcu_uart"
        iface_label = "ST-Link / DAP-Link (SWD)" if inst == "mcu_swd" else "USB-串口 / USB-JTAG"
        pin_label = led.mcu_pin_name or led.drive_net or "GPIO"
        steps.append(
            DebugStep(
                step_id=f"STEP_{order:02d}",
                order=order,
                phase="mcu_control",
                title=f"烧录口联动点灯：{mcu.designator} 控制 {led.led_designator} ({pin_label})",
                instruction=(
                    f"通过 {iface_label} 连接 {mcu.part}，点击「开始同频闪烁（1Hz）」；"
                    f"观察实物 {led.led_designator} 是否与软件虚拟灯同步闪烁。若常灭或常亮，点击「实物不一致」启动 AI 逐点排查。"
                ),
                instrument=inst,
                target_designators=[x for x in [mcu.designator, led.led_designator, led.resistor_designator] if x],
                red_probe={"designator": led.led_designator, "pad": "1", "net": led.drive_net or pin_label, "x": led.x or 0.0, "y": led.y or 0.0},
                black_probe=black_probe,
                net_name=led.drive_net,
                expected={
                    "metric": "led_blink_hz",
                    "target_hz": 1.0,
                    "active_level": led.active_level,
                    "led_color": led.color,
                },
                mcu_action={
                    "family": mcu.family,
                    "mcu_designator": mcu.designator,
                    "mcu_part": mcu.part,
                    "pin_name": pin_label,
                    "led_designator": led.led_designator,
                    "resistor_designator": led.resistor_designator,
                    "active_level": led.active_level,
                    "mode": "blink",
                    "freq_hz": 1.0,
                },
                safety_tip="如实物与预期动画不一致，切勿反复重烧，先由 AI 引导用万用表测量 LED 阳极与限流电阻两端压差。",
            )
        )
        order += 1

    # Power indicator visual check if no MCU-controlled LEDs exist
    for led in topo.leds:
        if led.control_type == "power_indicator":
            steps.append(
                DebugStep(
                    step_id=f"STEP_{order:02d}",
                    order=order,
                    phase="visual_verify",
                    title=f"电源指示灯核对：{led.led_designator} 常亮检查",
                    instruction=(
                        f"上电后观察电源指示灯 {led.led_designator}（限流电阻 {led.resistor_designator or 'R?'}）是否稳定亮起。"
                        "如不亮，请点击「实物不一致」触发 LED 焊反/限流电阻虚焊排查。"
                    ),
                    instrument="visual",
                    target_designators=[x for x in [led.led_designator, led.resistor_designator] if x],
                    red_probe={"designator": led.led_designator, "pad": "1", "net": led.supply_net or "PWR", "x": led.x or 0.0, "y": led.y or 0.0},
                    black_probe=black_probe,
                    net_name=led.supply_net,
                    expected={"metric": "led_state", "state": "on", "led_color": led.color},
                )
            )
            order += 1

    summary = (
        f"共识别 {len(ir.components)} 个器件、{len(topo.regulators)} 路稳压电源、"
        f"{len(topo.mcus)} 颗 MCU、{len(topo.leds)} 颗指示灯，已自动生成 {len(steps)} 步安全调试计划。"
    )
    return DebugTestPlan(
        project_name=ir.project_name,
        board_type=topo.board_type,
        summary=summary,
        steps=steps,
        warnings=list(ir.warnings),
    )
