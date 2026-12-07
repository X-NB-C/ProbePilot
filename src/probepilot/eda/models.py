"""Typed Intermediate Representation (BoardIR) for `.eprj3` hardware debugging."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class RawRecord:
    line_no: int
    doc_type: str | None
    doc_uuid: str | None
    record_type: str
    record_id: str | None
    ticket: Any
    payload: dict[str, Any] | None
    is_tombstone: bool


@dataclass(slots=True)
class PcbPlacementIR:
    pcb_file: str
    pcb_id: str
    x: float
    y: float
    angle: float
    layer_id: int
    pad_nets: dict[str, str] = field(default_factory=dict)
    pad_coords: dict[str, tuple[float, float]] = field(default_factory=dict)


@dataclass(slots=True)
class ComponentIR:
    designator: str
    sch_id: str | None = None
    symbol_uuid: str | None = None
    unique_id: str | None = None
    sheet_file: str | None = None
    sch_x: float | None = None
    sch_y: float | None = None
    sch_rotation: float | None = None
    value: str | None = None
    manufacturer: str | None = None
    manufacturer_part: str | None = None
    lcsc_part: str | None = None
    jlcpcb_part_class: str | None = None
    footprint: str | None = None
    datasheet: str | None = None
    description: str | None = None
    add_into_bom: bool = True
    specs: dict[str, str] = field(default_factory=dict)
    pin_names: dict[str, str] = field(default_factory=dict)
    pcb: PcbPlacementIR | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PowerRailIR:
    net_name: str
    kind: str  # "ground" | "power"
    nominal_voltage: float | None = None
    connected_components: list[str] = field(default_factory=list)


@dataclass(slots=True)
class RegulatorIR:
    designator: str
    part: str
    kind: str  # "ldo" | "buck" | "boost"
    vin_net: str | None = None
    vout_net: str | None = None
    gnd_net: str | None = None
    expected_vout: float | None = None
    max_ripple_mv: float = 50.0
    probe_component: str | None = None
    x: float | None = None
    y: float | None = None


@dataclass(slots=True)
class LedChainIR:
    led_designator: str
    color: str
    resistor_designator: str | None = None
    resistor_value: str | None = None
    control_type: str = "power_indicator"  # "mcu_gpio" | "power_indicator"
    mcu_designator: str | None = None
    mcu_pin_number: str | None = None
    mcu_pin_name: str | None = None
    drive_net: str | None = None
    active_level: str = "high"  # "high" | "low"
    supply_net: str | None = None
    x: float | None = None
    y: float | None = None


@dataclass(slots=True)
class McuInfoIR:
    designator: str
    part: str
    family: str  # "stm32" | "esp32" | "ch32" | "generic"
    interface: str  # "swd" | "uart_usb" | "unknown"
    vdd_nets: list[str] = field(default_factory=list)
    debug_pins: dict[str, str] = field(default_factory=dict)  # e.g. {"SWDIO": "PA13", "TX": "U0TXD"}
    controlled_leds: list[str] = field(default_factory=list)
    x: float | None = None
    y: float | None = None


@dataclass(slots=True)
class TestPointIR:
    id: str
    label: str
    net_name: str
    designator: str
    pad_number: str | None
    expected_voltage: float | None
    x: float
    y: float
    layer_id: int = 1
    role: str = "signal"  # "gnd" | "power" | "led" | "mcu_debug" | "signal"


@dataclass(slots=True)
class DebugTopologyIR:
    board_type: str  # "stm32_board" | "esp32_board" | "ldo_power_board" | "mixed_board"
    regulators: list[RegulatorIR] = field(default_factory=list)
    mcus: list[McuInfoIR] = field(default_factory=list)
    leds: list[LedChainIR] = field(default_factory=list)
    test_points: list[TestPointIR] = field(default_factory=list)
    board_bounds: dict[str, float] = field(default_factory=dict)


@dataclass(slots=True)
class BoardIR:
    project_name: str
    project_root: str
    eprj3_file: str
    description: str = ""
    schematic_files: list[str] = field(default_factory=list)
    pcb_files: list[str] = field(default_factory=list)
    components: dict[str, ComponentIR] = field(default_factory=dict)
    nets: dict[str, list[str]] = field(default_factory=dict)
    power_rails: list[PowerRailIR] = field(default_factory=list)
    topology: DebugTopologyIR | None = None
    pcb_geometry: dict[str, Any] = field(default_factory=dict)
    live_session_id: str | None = None
    warnings: list[str] = field(default_factory=list)

    def to_summary(self) -> dict[str, Any]:
        topo = self.topology
        return {
            "project_name": self.project_name,
            "project_root": self.project_root,
            "eprj3_file": self.eprj3_file,
            "board_type": topo.board_type if topo else "unknown",
            "schematic_count": len(self.schematic_files),
            "pcb_count": len(self.pcb_files),
            "component_count": len(self.components),
            "bom_component_count": sum(1 for c in self.components.values() if c.add_into_bom),
            "pcb_placed_count": sum(1 for c in self.components.values() if c.pcb is not None),
            "net_count": len(self.nets),
            "power_rails": [asdict(r) for r in self.power_rails],
            "regulators": [asdict(r) for r in topo.regulators] if topo else [],
            "mcus": [asdict(m) for m in topo.mcus] if topo else [],
            "leds": [asdict(l) for l in topo.leds] if topo else [],
            "test_points": [asdict(tp) for tp in topo.test_points] if topo else [],
            "board_bounds": topo.board_bounds if topo else {},
            "warnings": self.warnings,
        }

    def to_full_dict(self) -> dict[str, Any]:
        return {
            "summary": self.to_summary(),
            "components": [c.to_dict() for c in sorted(self.components.values(), key=lambda x: x.designator)],
            "nets": self.nets,
        }
