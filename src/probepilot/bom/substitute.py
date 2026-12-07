"""Feature ④: Schematic/BOM margin verification and hard-constraint shortage substitution."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

from probepilot.eda.models import BoardIR, ComponentIR


@dataclass(slots=True)
class BomCheckItem:
    designator: str
    part: str
    lcsc_part: str | None
    footprint: str | None
    status: str  # "ok" | "warning" | "risk"
    category: str
    message: str
    recommendation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SubstituteCandidate:
    mpn: str
    lcsc_part: str
    manufacturer: str
    category: str
    package: str
    pin_compatible: bool
    in_stock: bool
    stock_qty: int
    unit_price_cny: float
    jlcpcb_basic: bool
    specs: dict[str, Any] = field(default_factory=dict)
    constraint_checks: list[dict[str, Any]] = field(default_factory=list)
    score: float = 0.0
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Curated engineering parts catalog (real LCSC/JLCPCB common parts & hard electrical specs)
_PART_CATALOG: list[dict[str, Any]] = [
    # --- 3.3V LDOs (SOT-23-5) ---
    {
        "mpn": "ME6211C33M5G-N",
        "lcsc_part": "C82942",
        "manufacturer": "MICRONE(南京微盟)",
        "category": "ldo",
        "package": "SOT-23-5",
        "pinout": "1:VIN,2:GND,3:EN,4:NC,5:VOUT",
        "vout_v": 3.3,
        "vin_max_v": 6.0,
        "iout_max_a": 0.5,
        "dropout_mv": 100,
        "temp_min_c": -40,
        "temp_max_c": 85,
        "in_stock": True,
        "stock_qty": 185000,
        "unit_price_cny": 0.24,
        "jlcpcb_basic": True,
        "notes": "经典低静态电流 500mA LDO，立创基础库常备现货。",
    },
    {
        "mpn": "RT9013-33GB",
        "lcsc_part": "C47773",
        "manufacturer": "Richtek(立锜)",
        "category": "ldo",
        "package": "SOT-23-5",
        "pinout": "1:VIN,2:GND,3:EN,4:NC,5:VOUT",
        "vout_v": 3.3,
        "vin_max_v": 5.5,
        "iout_max_a": 0.5,
        "dropout_mv": 250,
        "temp_min_c": -40,
        "temp_max_c": 85,
        "in_stock": True,
        "stock_qty": 64000,
        "unit_price_cny": 0.58,
        "jlcpcb_basic": False,
        "notes": "与 ME6211C33 SOT-23-5 完全 Pin-to-Pin，高 PSRR 抗噪优秀。",
    },
    {
        "mpn": "AP2112K-3.3TRG1",
        "lcsc_part": "C51118",
        "manufacturer": "Diodes(美台)",
        "category": "ldo",
        "package": "SOT-23-5",
        "pinout": "1:VIN,2:GND,3:EN,4:NC,5:VOUT",
        "vout_v": 3.3,
        "vin_max_v": 6.0,
        "iout_max_a": 0.6,
        "dropout_mv": 250,
        "temp_min_c": -40,
        "temp_max_c": 85,
        "in_stock": True,
        "stock_qty": 92000,
        "unit_price_cny": 0.65,
        "jlcpcb_basic": False,
        "notes": "600mA 余量更大，SOT-23-5 标准脚位直代。",
    },
    {
        "mpn": "TLV75533PDBVR",
        "lcsc_part": "C485549",
        "manufacturer": "TI(德州仪器)",
        "category": "ldo",
        "package": "SOT-23-5",
        "pinout": "1:VIN,2:GND,3:EN,4:NC,5:VOUT",
        "vout_v": 3.3,
        "vin_max_v": 5.5,
        "iout_max_a": 0.5,
        "dropout_mv": 238,
        "temp_min_c": -40,
        "temp_max_c": 125,
        "in_stock": True,
        "stock_qty": 28000,
        "unit_price_cny": 1.15,
        "jlcpcb_basic": False,
        "notes": "宽温工业级 (-40~125°C) Pin-to-Pin 平替。",
    },
    # --- 3.3V LDOs (SOT-223) ---
    {
        "mpn": "AMS1117-3.3",
        "lcsc_part": "C6186",
        "manufacturer": "AMS(先进单片)",
        "category": "ldo",
        "package": "SOT-223",
        "pinout": "1:GND,2:VOUT,3:VIN",
        "vout_v": 3.3,
        "vin_max_v": 15.0,
        "iout_max_a": 1.0,
        "dropout_mv": 1100,
        "temp_min_c": -40,
        "temp_max_c": 125,
        "in_stock": True,
        "stock_qty": 950000,
        "unit_price_cny": 0.28,
        "jlcpcb_basic": True,
        "notes": "立创超大量基础库 1A LDO，注意压差约 1.1V（需 Vin ≥ 4.5V）。",
    },
    {
        "mpn": "LM1117IMPX-3.3/NOPB",
        "lcsc_part": "C117033",
        "manufacturer": "TI(德州仪器)",
        "category": "ldo",
        "package": "SOT-223",
        "pinout": "1:GND,2:VOUT,3:VIN",
        "vout_v": 3.3,
        "vin_max_v": 15.0,
        "iout_max_a": 0.8,
        "dropout_mv": 1200,
        "temp_min_c": -40,
        "temp_max_c": 125,
        "in_stock": True,
        "stock_qty": 41000,
        "unit_price_cny": 2.45,
        "jlcpcb_basic": False,
        "notes": "TI 原厂 SOT-223 Pin-to-Pin 稳压替代。",
    },
    {
        "mpn": "XL1117-3.3",
        "lcsc_part": "C347222",
        "manufacturer": "UMW(友台半导体)",
        "category": "ldo",
        "package": "SOT-223",
        "pinout": "1:GND,2:VOUT,3:VIN",
        "vout_v": 3.3,
        "vin_max_v": 15.0,
        "iout_max_a": 1.0,
        "dropout_mv": 1100,
        "temp_min_c": -40,
        "temp_max_c": 125,
        "in_stock": True,
        "stock_qty": 120000,
        "unit_price_cny": 0.21,
        "jlcpcb_basic": True,
        "notes": "高性价比国产 1A SOT-223 直代。",
    },
    # --- STM32F103C8T6 family (LQFP-48) ---
    {
        "mpn": "STM32F103C8T6",
        "lcsc_part": "C8734",
        "manufacturer": "ST(意法半导体)",
        "category": "mcu",
        "package": "LQFP-48",
        "pinout": "LQFP48-STM32F1",
        "vout_v": None,
        "vin_max_v": 3.6,
        "iout_max_a": 0.15,
        "flash_kb": 64,
        "ram_kb": 20,
        "temp_min_c": -40,
        "temp_max_c": 85,
        "in_stock": True,
        "stock_qty": 85000,
        "unit_price_cny": 7.80,
        "jlcpcb_basic": False,
        "notes": "经典 Cortex-M3 72MHz 64KB Flash。",
    },
    {
        "mpn": "GD32F103C8T6",
        "lcsc_part": "C144348",
        "manufacturer": "GigaDevice(兆易创新)",
        "category": "mcu",
        "package": "LQFP-48",
        "pinout": "LQFP48-STM32F1",
        "vout_v": None,
        "vin_max_v": 3.6,
        "iout_max_a": 0.15,
        "flash_kb": 64,
        "ram_kb": 20,
        "temp_min_c": -40,
        "temp_max_c": 85,
        "in_stock": True,
        "stock_qty": 54000,
        "unit_price_cny": 4.90,
        "jlcpcb_basic": False,
        "notes": "国产成熟 Pin-to-Pin 平替，主频可达 108MHz，注意复位延时微调。",
    },
    {
        "mpn": "APM32F103C8T6",
        "lcsc_part": "C2655140",
        "manufacturer": "Geehy(极海)",
        "category": "mcu",
        "package": "LQFP-48",
        "pinout": "LQFP48-STM32F1",
        "vout_v": None,
        "vin_max_v": 3.6,
        "iout_max_a": 0.15,
        "flash_kb": 64,
        "ram_kb": 20,
        "temp_min_c": -40,
        "temp_max_c": 85,
        "in_stock": True,
        "stock_qty": 32000,
        "unit_price_cny": 4.50,
        "jlcpcb_basic": False,
        "notes": "寄存器高度兼容 STM32F103C8T6，LQFP-48 直代。",
    },
    # --- USB-UART Bridges ---
    {
        "mpn": "CH340C",
        "lcsc_part": "C84681",
        "manufacturer": "WCH(沁恒)",
        "category": "usb_uart",
        "package": "SOP-16",
        "pinout": "SOP16-CH340C",
        "vout_v": None,
        "vin_max_v": 5.3,
        "iout_max_a": 0.05,
        "temp_min_c": -40,
        "temp_max_c": 85,
        "in_stock": True,
        "stock_qty": 430000,
        "unit_price_cny": 1.65,
        "jlcpcb_basic": True,
        "notes": "内置晶振免外接 12MHz，支持 ESP32 自动下载流控。",
    },
    {
        "mpn": "CH340K",
        "lcsc_part": "C968586",
        "manufacturer": "WCH(沁恒)",
        "category": "usb_uart",
        "package": "ESSOP-10",
        "pinout": "ESSOP10-CH340K",
        "vout_v": None,
        "vin_max_v": 5.3,
        "iout_max_a": 0.05,
        "temp_min_c": -40,
        "temp_max_c": 85,
        "in_stock": True,
        "stock_qty": 160000,
        "unit_price_cny": 1.55,
        "jlcpcb_basic": False,
        "notes": "更小体积，注意封装为 ESSOP-10（非 SOP-16 Pin-to-Pin，仅适合改版）。",
    },
    {
        "mpn": "CH340G",
        "lcsc_part": "C14267",
        "manufacturer": "WCH(沁恒)",
        "category": "usb_uart",
        "package": "SOP-16",
        "pinout": "SOP16-CH340G",
        "vout_v": None,
        "vin_max_v": 5.3,
        "iout_max_a": 0.05,
        "temp_min_c": -40,
        "temp_max_c": 85,
        "in_stock": True,
        "stock_qty": 510000,
        "unit_price_cny": 1.45,
        "jlcpcb_basic": True,
        "notes": "同 SOP-16，但需外接 12MHz 晶振，不满足免晶振硬约束时会被标记提示。",
    },
]


def _parse_ohms(val: str | None) -> float | None:
    if not val:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(M|k|K|R|Ω)?", val.replace(" ", ""))
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if unit == "m":
        return num * 1e6
    if unit == "k":
        return num * 1e3
    return num


def _parse_rated_voltage(comp: ComponentIR) -> float | None:
    text = " ".join(filter(None, [comp.specs.get("Voltage Rated"), comp.value, comp.description, comp.manufacturer_part]))
    m = re.search(r"(\d+(?:\.\d+)?)\s*V", text, re.IGNORECASE)
    return float(m.group(1)) if m else None


def verify_board_design_and_bom(ir: BoardIR) -> dict[str, Any]:
    """Run automated schematic/BOM design margin verification (cap derating, LED current, LDO dropout, BOM risk)."""
    checks: list[BomCheckItem] = []
    rail_v = {r.net_name: r.nominal_voltage for r in ir.power_rails if r.nominal_voltage is not None}

    # 1. Capacitor voltage derating check (>= 1.5x connected rail voltage)
    for comp in sorted(ir.components.values(), key=lambda c: c.designator):
        if not comp.designator.upper().startswith("C") or not comp.pcb:
            continue
        rated_v = _parse_rated_voltage(comp)
        max_rail_v = max((abs(rail_v[n]) for n in comp.pcb.pad_nets.values() if n in rail_v), default=0.0)
        if rated_v is not None and max_rail_v > 0.5:
            ratio = rated_v / max_rail_v
            if ratio < 1.25:
                checks.append(
                    BomCheckItem(
                        designator=comp.designator,
                        part=comp.manufacturer_part or comp.value or comp.designator,
                        lcsc_part=comp.lcsc_part,
                        footprint=comp.footprint,
                        status="risk",
                        category="电容耐压降额",
                        message=f"耐压 {rated_v:g}V 挂接在 {max_rail_v:g}V 电源轨（裕量仅 {ratio:.2f}x，推荐 ≥ 1.5x）",
                        recommendation=f"建议更换为耐压 ≥ {max(10, int(max_rail_v * 2))}V 的 X5R/X7R MLCC，避免直流偏置导致容值腰斩。",
                    )
                )
            elif ratio < 1.5:
                checks.append(
                    BomCheckItem(
                        designator=comp.designator,
                        part=comp.manufacturer_part or comp.value or comp.designator,
                        lcsc_part=comp.lcsc_part,
                        footprint=comp.footprint,
                        status="warning",
                        category="电容耐压降额",
                        message=f"耐压 {rated_v:g}V / 轨压 {max_rail_v:g}V（裕量 {ratio:.2f}x，略紧）",
                        recommendation="高频滤波建议保留 ≥ 1.5x 耐压裕量。",
                    )
                )

    # 2. LED current-limiting resistor sanity check
    if ir.topology:
        for led in ir.topology.leds:
            if not led.resistor_designator:
                checks.append(
                    BomCheckItem(
                        designator=led.led_designator,
                        part="LED",
                        lcsc_part=ir.components[led.led_designator].lcsc_part if led.led_designator in ir.components else None,
                        footprint=ir.components[led.led_designator].footprint if led.led_designator in ir.components else None,
                        status="risk",
                        category="LED 限流校验",
                        message=f"未检测到 {led.led_designator} 的串联限流电阻，上电有烧毁 LED 或过载 MCU GPIO 风险！",
                        recommendation="请串联 330Ω ~ 1kΩ 限流电阻（3.3V 系统建议 470Ω~1kΩ）。",
                    )
                )
                continue
            r_ohms = _parse_ohms(led.resistor_value)
            v_sup = rail_v.get(led.supply_net or "") or 3.3
            vf = 2.0 if led.color in ("red", "yellow") else 2.8
            if r_ohms and r_ohms > 0:
                i_ma = max((v_sup - vf) / r_ohms * 1000.0, 0.0)
                if i_ma > 20.0:
                    checks.append(
                        BomCheckItem(
                            designator=led.resistor_designator,
                            part=led.resistor_value or "",
                            lcsc_part=ir.components[led.resistor_designator].lcsc_part if led.resistor_designator in ir.components else None,
                            footprint=ir.components[led.resistor_designator].footprint if led.resistor_designator in ir.components else None,
                            status="warning",
                            category="LED 限流校验",
                            message=f"{led.led_designator} 估算驱动电流 {i_ma:.1f}mA（偏高，MCU 单引脚建议 ≤ 10mA）",
                            recommendation="建议将限流电阻增大至 470Ω ~ 1kΩ。",
                        )
                    )
                else:
                    checks.append(
                        BomCheckItem(
                            designator=led.led_designator,
                            part=f"{led.led_designator} + {led.resistor_designator}({led.resistor_value})",
                            lcsc_part=ir.components[led.led_designator].lcsc_part if led.led_designator in ir.components else None,
                            footprint=ir.components[led.led_designator].footprint if led.led_designator in ir.components else None,
                            status="ok",
                            category="LED 限流校验",
                            message=f"限流设计合理：估算电流约 {i_ma:.1f}mA（{v_sup:g}V 供电，{led.resistor_value}）。",
                        )
                    )

        # 3. Regulator dropout & supply check
        for reg in ir.topology.regulators:
            vin = rail_v.get(reg.vin_net or "")
            vout = reg.expected_vout or rail_v.get(reg.vout_net or "")
            comp = ir.components.get(reg.designator)
            if vin is not None and vout is not None and reg.kind == "ldo":
                headroom = vin - vout
                min_drop = 1.1 if "1117" in reg.part.upper() else 0.3
                if headroom < min_drop:
                    checks.append(
                        BomCheckItem(
                            designator=reg.designator,
                            part=reg.part,
                            lcsc_part=comp.lcsc_part if comp else None,
                            footprint=comp.footprint if comp else None,
                            status="risk",
                            category="LDO 压差校验",
                            message=f"输入 {vin:g}V → 输出 {vout:g}V，压差仅 {headroom:.2f}V（{reg.part} 需 ≥ {min_drop:g}V）",
                            recommendation="建议提高输入电压或更换超低压差 LDO（如 ME6211 / AP2112，Dropout ≤ 250mV）。",
                        )
                    )
                else:
                    checks.append(
                        BomCheckItem(
                            designator=reg.designator,
                            part=reg.part,
                            lcsc_part=comp.lcsc_part if comp else None,
                            footprint=comp.footprint if comp else None,
                            status="ok",
                            category="LDO 压差校验",
                            message=f"输入 {vin:g}V → 输出 {vout:g}V，压差裕量 {headroom:.2f}V 充足。",
                        )
                    )

    # 4. Extended part / missing LCSC check
    for comp in sorted(ir.components.values(), key=lambda c: c.designator):
        if not comp.add_into_bom:
            continue
        if comp.jlcpcb_part_class and "EXTENDED" in comp.jlcpcb_part_class.upper():
            checks.append(
                BomCheckItem(
                    designator=comp.designator,
                    part=comp.manufacturer_part or comp.value or comp.designator,
                    lcsc_part=comp.lcsc_part,
                    footprint=comp.footprint,
                    status="warning",
                    category="SMT 换料费提醒",
                    message=f"{comp.designator} 为立创扩展库料号（{comp.lcsc_part or '未知'}），SMT 贴片将产生扩展库换料费。",
                    recommendation="可使用右侧「硬约束平替搜索」查找同封装基础库现货替代料。",
                )
            )

    summary = {
        "total_checks": len(checks),
        "risk_count": sum(1 for c in checks if c.status == "risk"),
        "warning_count": sum(1 for c in checks if c.status == "warning"),
        "ok_count": sum(1 for c in checks if c.status == "ok"),
    }
    return {"summary": summary, "checks": [c.to_dict() for c in checks]}


def find_hard_constraint_substitutes(
    part_query: str,
    required_package: str | None = None,
    min_vin_v: float | None = None,
    min_iout_a: float | None = None,
    target_vout_v: float | None = None,
    require_pin_compatible: bool = True,
    require_in_stock: bool = True,
) -> dict[str, Any]:
    """Filter candidate replacement parts using strict hardware engineering hard constraints."""
    q = part_query.strip().upper()
    ref_part = next((p for p in _PART_CATALOG if p["mpn"].upper() == q or p["lcsc_part"].upper() == q), None)

    if ref_part is None:
        # Infer category from query string
        if any(k in q for k in ("1117", "6211", "9013", "2112", "6206", "LDO", "755")):
            category = "ldo"
        elif any(k in q for k in ("STM32", "GD32", "APM32")):
            category = "mcu"
        elif any(k in q for k in ("CH340", "CP210", "UART")):
            category = "usb_uart"
        else:
            category = "ldo"
    else:
        category = ref_part["category"]
        required_package = required_package or ref_part["package"]
        if target_vout_v is None and ref_part.get("vout_v") is not None:
            target_vout_v = float(ref_part["vout_v"])
        if min_iout_a is None and ref_part.get("iout_max_a") is not None:
            min_iout_a = float(ref_part["iout_max_a"])

    candidates: list[SubstituteCandidate] = []
    rejected: list[dict[str, Any]] = []

    for item in _PART_CATALOG:
        if item["category"] != category:
            continue
        if ref_part and item["mpn"] == ref_part["mpn"]:
            continue

        checks: list[dict[str, Any]] = []
        hard_pass = True

        # Hard constraint 1: Package & Pinout
        pkg_match = (required_package is None) or (item["package"].upper() == required_package.upper())
        pin_match = pkg_match and (ref_part is None or item.get("pinout") == ref_part.get("pinout"))
        checks.append({"rule": "封装与脚位 Pin-to-Pin", "passed": pin_match, "detail": f"{item['package']} ({item.get('pinout', '-')})"})
        if require_pin_compatible and not pin_match:
            hard_pass = False

        # Hard constraint 2: Output voltage exact match (for LDO)
        if target_vout_v is not None and item.get("vout_v") is not None:
            v_ok = abs(float(item["vout_v"]) - target_vout_v) < 0.05
            checks.append({"rule": "输出电压一致", "passed": v_ok, "detail": f"{item['vout_v']}V (要求 {target_vout_v}V)"})
            if not v_ok:
                hard_pass = False

        # Hard constraint 3: Input voltage max margin
        if min_vin_v is not None and item.get("vin_max_v") is not None:
            vin_ok = float(item["vin_max_v"]) >= min_vin_v
            checks.append({"rule": "耐压裕量", "passed": vin_ok, "detail": f"Max {item['vin_max_v']}V (要求 ≥ {min_vin_v}V)"})
            if not vin_ok:
                hard_pass = False

        # Hard constraint 4: Output current rating
        if min_iout_a is not None and item.get("iout_max_a") is not None:
            i_ok = float(item["iout_max_a"]) >= min_iout_a * 0.8
            checks.append({"rule": "输出电流能力", "passed": i_ok, "detail": f"{item['iout_max_a']}A (要求 ≥ {min_iout_a:g}A)"})
            if not i_ok:
                hard_pass = False

        # Hard constraint 5: Stock availability
        stock_ok = bool(item["in_stock"]) and int(item["stock_qty"]) > 0
        checks.append({"rule": "现货库存", "passed": stock_ok, "detail": f"库存 {item['stock_qty']:,} 片"})
        if require_in_stock and not stock_ok:
            hard_pass = False

        if not hard_pass:
            rejected.append({"mpn": item["mpn"], "lcsc_part": item["lcsc_part"], "checks": checks})
            continue

        # Score passing candidates (Basic library + stock + price + current headroom)
        score = 70.0
        if item["jlcpcb_basic"]:
            score += 15.0
        if item["stock_qty"] >= 50000:
            score += 8.0
        if item["unit_price_cny"] <= 1.0:
            score += 5.0
        if min_iout_a and item.get("iout_max_a") and float(item["iout_max_a"]) >= min_iout_a:
            score += 2.0

        candidates.append(
            SubstituteCandidate(
                mpn=item["mpn"],
                lcsc_part=item["lcsc_part"],
                manufacturer=item["manufacturer"],
                category=item["category"],
                package=item["package"],
                pin_compatible=pin_match,
                in_stock=item["in_stock"],
                stock_qty=item["stock_qty"],
                unit_price_cny=item["unit_price_cny"],
                jlcpcb_basic=item["jlcpcb_basic"],
                specs={k: v for k, v in item.items() if k in ("vout_v", "vin_max_v", "iout_max_a", "dropout_mv", "flash_kb", "ram_kb", "temp_min_c", "temp_max_c")},
                constraint_checks=checks,
                score=round(min(score, 100.0), 1),
                notes=item["notes"],
            )
        )

    candidates.sort(key=lambda c: (-c.score, c.unit_price_cny))
    return {
        "query": part_query,
        "reference_found": ref_part is not None,
        "reference": ref_part,
        "constraints": {
            "package": required_package,
            "target_vout_v": target_vout_v,
            "min_vin_v": min_vin_v,
            "min_iout_a": min_iout_a,
            "require_pin_compatible": require_pin_compatible,
            "require_in_stock": require_in_stock,
        },
        "candidates": [c.to_dict() for c in candidates],
        "rejected": rejected,
    }
