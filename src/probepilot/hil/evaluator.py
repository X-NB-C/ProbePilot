"""Intelligent measurement evaluator with anti-reverse polarity, short-circuit, and ripple rules."""

from __future__ import annotations

from typing import Any

from probepilot.hil.models import DmmReading, MeasurementCheck, ScopeMetrics


def _to_ohms(value: float, unit: str) -> float:
    u = unit.strip().lower()
    if u.startswith("m"):
        return value * 1e6
    if u.startswith("k"):
        return value * 1e3
    return value


def _to_volts(value: float, unit: str) -> float:
    u = unit.strip().lower()
    if u == "mv":
        return value / 1000.0
    return value


def evaluate_dmm_reading(
    reading: DmmReading,
    expected: dict[str, Any],
    step_id: str = "STEP_DMM",
) -> MeasurementCheck:
    """Compare a DMM reading against a step expectation with automatic anti-reverse & short detection."""
    metric = str(expected.get("metric") or "dc_voltage_v")
    measured = reading.to_dict()

    # 1. Cold resistance check
    if metric == "resistance_ohm":
        if reading.mode not in ("OHM", "CONT"):
            return MeasurementCheck(
                step_id=step_id,
                verdict="mode_mismatch",
                passed=False,
                severity="warning",
                headline=f"万用表档位不匹配（当前为 {reading.mode}，请切换至电阻 Ω / 蜂鸣档）",
                detail="冷测短路排查必须先将万用表拨至电阻档，并确保板卡完全断电。",
                measured=measured,
                expected=expected,
                next_actions=["断电后将万用表旋钮拨至 Ω 档重新采样。"],
            )
        min_ohm = float(expected.get("min", 20.0))
        if reading.overload:
            return MeasurementCheck(
                step_id=step_id,
                verdict="pass",
                passed=True,
                severity="info",
                headline="冷测安全通过：对地阻值 OL（高阻无短路），可以安全上电",
                detail="未检测到电源对地短路，允许进入下一步上电电压测试。",
                measured=measured,
                expected=expected,
            )
        if reading.value is None:
            return MeasurementCheck(
                step_id=step_id,
                verdict="warning",
                passed=False,
                severity="warning",
                headline="未获取到有效阻值读数，请确认表笔接触良好",
                detail=f"原始显示：{reading.display_raw}",
                measured=measured,
                expected=expected,
            )
        ohms = _to_ohms(reading.value, reading.unit)
        if ohms < min_ohm:
            return MeasurementCheck(
                step_id=step_id,
                verdict="short_circuit",
                passed=False,
                severity="critical",
                headline=f"⚠️ 严重短路告警：实测对地仅 {reading.display_raw} {reading.unit}（低于安全下限 {min_ohm:g}Ω）",
                detail="严禁直接上电！电源轨存在直接对地短路或极低阻桥连。",
                measured=measured,
                expected=expected,
                next_actions=[
                    "立即停止上电，检查电源输入接口与滤波电容是否存在锡珠桥连。",
                    "检查 LDO/稳压芯片与 ESD/TVS 二极管是否焊反或击穿。",
                    "可点击「AI 故障排查」按网表定位该电源轨上所有并联器件。",
                ],
            )
        return MeasurementCheck(
            step_id=step_id,
            verdict="pass",
            passed=True,
            severity="info",
            headline=f"冷测安全通过：对地阻值 {reading.display_raw} {reading.unit}（无短路）",
            detail="对地阻抗处于安全范围，可以放心上电。",
            measured=measured,
            expected=expected,
        )

    # 2. Powered DC voltage check (with anti-reverse protection!)
    if reading.mode not in ("DCV", "DCmV"):
        return MeasurementCheck(
            step_id=step_id,
            verdict="mode_mismatch",
            passed=False,
            severity="warning",
            headline=f"万用表档位不匹配（当前为 {reading.mode}，请切换至 DCV 直流电压档）",
            detail="测量直流供电轨请切换至 DCV 档，避免误用电阻/电流档损坏板卡或仪表。",
            measured=measured,
            expected=expected,
            next_actions=["立即将万用表切换至 DCV 直流电压档后再测。"],
        )

    if reading.value is None:
        return MeasurementCheck(
            step_id=step_id,
            verdict="warning",
            passed=False,
            severity="warning",
            headline="未读取到稳定电压值，请检查表笔接触",
            detail=f"原始读数：{reading.display_raw}",
            measured=measured,
            expected=expected,
        )

    volts = _to_volts(reading.value, reading.unit)
    nominal = expected.get("nominal")
    vmin = expected.get("min")
    vmax = expected.get("max")

    # Anti-reverse polarity detection!
    if nominal is not None:
        nom_f = float(nominal)
        if nom_f > 0.5 and volts < -0.3:
            return MeasurementCheck(
                step_id=step_id,
                verdict="reverse_polarity",
                passed=False,
                severity="critical",
                headline=f"⚠️ 防接反告警：预期 +{nom_f:g}V，实测 {volts:+.3f}V（极性相反！）",
                detail="检测到明显负电压！极可能是红/黑表笔接反，或外部直流电源正负极反接。",
                measured=measured,
                expected=expected,
                next_actions=[
                    "先确认黑表笔确实接在 GND、红表笔接在待测正电源测试点。",
                    "若表笔方向无误，请立即断电核查输入电源正负极及防反接二极管方向！",
                ],
            )
        if nom_f < -0.5 and volts > 0.3:
            return MeasurementCheck(
                step_id=step_id,
                verdict="reverse_polarity",
                passed=False,
                severity="critical",
                headline=f"⚠️ 防接反告警：预期 {nom_f:g}V（负压轨），实测 +{volts:.3f}V（极性相反！）",
                detail="检测到极性与负压轨设计相反，请核对表笔方向或负压芯片输出。",
                measured=measured,
                expected=expected,
                next_actions=["核对黑表笔是否接在参考地 GND，再检查负压电路极性。"],
            )

    if vmin is not None and volts < float(vmin):
        if abs(volts) < 0.25 and (nominal is None or float(nominal) >= 1.5):
            return MeasurementCheck(
                step_id=step_id,
                verdict="under_voltage",
                passed=False,
                severity="critical",
                headline=f"❌ 电压跌落/无输出：实测 {volts:.3f}V（预期 {nominal}V，下限 {vmin}V）",
                detail="目标电源轨几乎无输出，可能未通电、保险丝/防反接开路、LDO 使能脚未拉高或后级过流保护。",
                measured=measured,
                expected=expected,
                next_actions=[
                    "向上游排查输入供电轨（如 5V / VBUS）是否正常到达 LDO 输入引脚。",
                    "断电复测该电源轨对地阻值，排查后级是否存在虚焊短路。",
                ],
            )
        return MeasurementCheck(
            step_id=step_id,
            verdict="under_voltage",
            passed=False,
            severity="warning",
            headline=f"⚠️ 输出偏低：实测 {volts:.3f}V（低于预期下限 {vmin}V）",
            detail="供电电压偏低，可能存在 LDO 压差不足、限流保护、反馈电阻焊接偏值或负载过重。",
            measured=measured,
            expected=expected,
            next_actions=["检查上游输入电压是否满足 LDO 最小压差（Dropout），并触摸稳压芯片是否异常发烫。"],
        )

    if vmax is not None and volts > float(vmax):
        return MeasurementCheck(
            step_id=step_id,
            verdict="over_voltage",
            passed=False,
            severity="critical",
            headline=f"⚠️ 过压危险：实测 {volts:.3f}V（超过上限 {vmax}V！）",
            detail="实测电压高于安全上限，继续通电可能击穿下游 MCU 或外设！",
            measured=measured,
            expected=expected,
            next_actions=[
                "立即断电！核对稳压芯片丝印型号（例如是否误贴 5V 型号而非 3.3V）。",
                "若为可调稳压器，检查 FB 反馈分压下电阻是否虚焊开路。",
            ],
        )

    if nominal is None and vmin is None and vmax is None:
        return MeasurementCheck(
            step_id=step_id,
            verdict="warning",
            passed=False,
            severity="warning",
            headline=f"⚠️ 未识别该网络标称电压（实测 {volts:+.3f}V），请人工核对或点击「🤖 问AI」确认预期值",
            detail="缺少标称电压上下限边界时，严禁盲目判定通过，避免漏报欠压或极性反接风险。",
            measured=measured,
            expected=expected,
            next_actions=["核对该网络原理图标称电压，或点击「🤖 问AI」结合器件手册核验实测值是否正常。"],
        )

    return MeasurementCheck(
        step_id=step_id,
        verdict="pass",
        passed=True,
        severity="info",
        headline=f"✅ 供电电压正常：实测 {volts:.3f}V（符合预期 {nominal if nominal is not None else ''}V）",
        detail="实测直流电压在设计允许误差带内，可继续下一步调试。",
        measured=measured,
        expected=expected,
    )


def evaluate_scope_metrics(
    metrics: ScopeMetrics,
    expected: dict[str, Any],
    step_id: str = "STEP_SCOPE",
) -> MeasurementCheck:
    """Evaluate oscilloscope ripple Vpp and mean voltage against step bounds."""
    max_vpp = float(expected.get("max", 50.0))
    measured = metrics.to_dict()

    if metrics.vpp_mv is None:
        return MeasurementCheck(
            step_id=step_id,
            verdict="warning",
            passed=False,
            severity="warning",
            headline="未读取到示波器纹波峰峰值 Vpp",
            detail="请确认示波器 CH1 已触发并接入待测输出电容两端。",
            measured=measured,
            expected=expected,
        )

    if metrics.vpp_mv > max_vpp:
        return MeasurementCheck(
            step_id=step_id,
            verdict="ripple_excessive",
            passed=False,
            severity="warning",
            headline=f"⚠️ 电源纹波超标：实测 Vpp = {metrics.vpp_mv:.1f}mV（上限 ≤ {max_vpp:g}mV）",
            detail="输出纹波超出设计目标，可能导致 ADC 采样抖动或 MCU 偶发复位。",
            measured=measured,
            expected=expected,
            next_actions=[
                "确认示波器探头使用短接地弹簧而非长鳄鱼夹，并打开 20MHz 带宽限制。",
                "检查输出端 10uF/100nF 低 ESR 陶瓷电容是否漏焊、虚焊或耐压降额过度。",
            ],
        )

    return MeasurementCheck(
        step_id=step_id,
        verdict="pass",
        passed=True,
        severity="info",
        headline=f"✅ 示波器纹波达标：实测 Vpp = {metrics.vpp_mv:.1f}mV（≤ {max_vpp:g}mV）",
        detail="电源输出干净稳定，满足硬件调试要求。",
        measured=measured,
        expected=expected,
    )
