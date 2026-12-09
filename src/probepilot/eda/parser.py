"""Zero-dependency `.eprj3` parser with automatic hardware debug topology recognition."""

from __future__ import annotations

import json
import math
import re
import zipfile
from pathlib import Path
from typing import Any, Iterator

from probepilot.eda.models import (
    BoardIR,
    ComponentIR,
    DebugTopologyIR,
    LedChainIR,
    McuInfoIR,
    PcbPlacementIR,
    PowerRailIR,
    RawRecord,
    RegulatorIR,
    TestPointIR,
)

_SPEC_KEYS = {
    "Voltage - Supply",
    "Output Voltage",
    "Output Current",
    "Voltage Dropout",
    "Operating Temperature",
    "Interface",
    "CPU Core",
    "CPU Maximum Speed",
    "Power Supply Rejection Ratio (PSRR)",
    "Resistance",
    "Capacitance",
    "Voltage Rated",
    "Inductance",
    "Current Rating",
    "Tolerance",
    "Power(Watts)",
    "Switching Frequency",
    "Reference Voltage",
}

_GROUND_PATTERNS = re.compile(r"^(A?D?P?GND\d*|VSS\d*|PGND\d*|AGND\d*|DGND\d*|COM|0V)$", re.IGNORECASE)
_PWR_PREFIX = r"(?:^|[^A-Z0-9]|(?:V(?:IN|CC|DD|DDA|OUT|BUS|BAT|SYS|REG)|PWR|POS|NEG|IN|OUT))"
_POWER_VOLTAGE_PATTERNS = [
    (re.compile(_PWR_PREFIX + r"(\d+)V(\d+)(?:[^A-Z0-9]|$)", re.IGNORECASE), lambda m: float(f"{m.group(1)}.{m.group(2)}")),
    (re.compile(_PWR_PREFIX + r"(\d+(?:\.\d+)?)V(?:[^A-Z0-9]|$)", re.IGNORECASE), lambda m: float(m.group(1))),
]
_POWER_KEYWORDS = re.compile(r"^(VBUS|VIN|VCC|VDD|VDDA|VBAT|VSYS|VOUT|VREG|PWR|\+\d|-\d)", re.IGNORECASE)

_LDO_RE = re.compile(r"(AMS1117|LM1117|LM317|LM78\d\d|LM79\d\d|ME6211|RT9013|XC6206|AP2112|SPX3819|HT7333|TLV755|LDO)", re.IGNORECASE)
_BUCK_RE = re.compile(r"(SY8089|SY8303|TPS54|MP2315|MP1584|LM2596|XL4015|RY9121|BUCK|DC-DC)", re.IGNORECASE)
_STM32_RE = re.compile(r"(STM32|GD32|APM32)", re.IGNORECASE)
_ESP32_RE = re.compile(r"(ESP32|ESP8266)", re.IGNORECASE)
_MCU_TAG_RE = re.compile(r"(单片机|微控制器|\bMCU\b|\bMPU\b|MICROCONTROLLER|CORTEX-M|RISC-V|\bDSP\b|\bFPGA\b)", re.IGNORECASE)
_DEBUG_PIN_RE = re.compile(r"(SWDIO|SWCLK|SWD_IO|SWD_CLK|JTMS|JTCK|JTDO|JTDI|NRST|BOOT0|UPDI|SBWTDIO)", re.IGNORECASE)
_DIGITAL_PERIPH_NET_RE = re.compile(
    r"(TXD\d*|RXD\d*|UART|USART|SPI|MOSI|MISO|SCLK|I2C|SCL|SDA|CAN[HL_]?|PWM|ADC|DAC|GPIO|LED\d+|RELAY|KEY\d*|BTN|^P[A-K]\d{1,2}(?:_|$)|^P\d+_\d+)",
    re.IGNORECASE,
)
_LED_NET_RE = re.compile(
    r"(?:^|[^A-Z0-9])(LED\d*|STATUS_LED|RUN_LED|ERR_LED|FAULT_LED|ALARM_LED|IND_LED)(?:[^A-Z0-9]|$)",
    re.IGNORECASE,
)
_GPIO_TOKEN_RE = re.compile(r"\b(P\d+\.\d+|P[A-K]\d{1,2}|GPIO\d+|P\d+_\d+)\b", re.IGNORECASE)
_CRYSTAL_RE = re.compile(r"(晶振|谐振器|XTAL|OSC|\d+(?:\.\d+)?\s*(?:MHZ|KHZ))", re.IGNORECASE)


def iter_records(file_path: Path) -> Iterator[RawRecord]:
    """Stream pipe-delimited EasyEDA Pro `.esch2` / `.epcb2` records."""
    cur_doc: str | None = None
    cur_uuid: str | None = None
    text = file_path.read_text(encoding="utf-8", errors="replace")
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("||", 1)
        try:
            head = json.loads(parts[0])
        except json.JSONDecodeError:
            continue

        payload_raw = parts[1].rstrip("|") if len(parts) > 1 else ""
        is_tombstone = payload_raw == ""
        payload: dict[str, Any] | None = None
        if not is_tombstone:
            try:
                parsed = json.loads(payload_raw)
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                continue

        rec_type = str(head.get("type", ""))
        if rec_type == "DOCHEAD" and payload:
            cur_doc = payload.get("docType")
            cur_uuid = payload.get("uuid")

        yield RawRecord(
            line_no=line_no,
            doc_type=cur_doc,
            doc_uuid=cur_uuid,
            record_type=rec_type,
            record_id=head.get("id"),
            ticket=head.get("ticket"),
            payload=payload,
            is_tombstone=is_tombstone,
        )


def resolve_eprj3_path(path: str | Path) -> tuple[Path, Path]:
    """Return `(project_root, eprj3_file)` from a folder or `.eprj3` file, stripping accidental quotes."""
    raw = str(path).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        raw = raw[1:-1].strip()
    p = Path(raw).resolve()
    if p.is_file() and p.suffix.lower() == ".eprj3":
        return p.parent, p
    if p.is_dir():
        matches = sorted(p.glob("*.eprj3"))
        if not matches:
            raise FileNotFoundError(f"目录中未找到 `.eprj3` 工程索引文件: {p}")
        return p, matches[0]
    raise FileNotFoundError(f"无效的 `.eprj3` 工程路径: {p}")


def parse_eprj3(path: str | Path) -> BoardIR:
    """Parse an `.eprj3` folder, `.epro`/`.epro2` archive, `.pdf` schematic, or vendor dev-board folder into `BoardIR`."""
    raw = str(path).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        raw = raw[1:-1].strip()
    p = Path(raw).resolve()
    if p.is_file() and p.suffix.lower() in (".epro", ".epro2"):
        return parse_epro(p)
    if p.is_file() and p.suffix.lower() == ".epru":
        ir = BoardIR(
            project_name=p.stem,
            project_root=str(p.parent),
            eprj3_file=str(p),
            description="Parsed directly from EasyEDA Pro V4 .epru unified document",
            pcb_files=[p.name],
        )
        _parse_epru_text(p.read_text(encoding="utf-8", errors="replace"), ir, source_label=p.name)
        ir.power_rails = _detect_power_rails(ir.nets)
        ir.topology = _extract_debug_topology(ir)
        return ir
    if p.is_file() and p.suffix.lower() == ".pdf":
        from probepilot.eda.pdf_parser import parse_pdf_board

        return parse_pdf_board(p)
    if p.is_dir() and not list(p.glob("*.eprj3")):
        from probepilot.eda.pdf_parser import discover_schematic_pdf, parse_pdf_board

        if discover_schematic_pdf(p) is not None:
            return parse_pdf_board(p)

    project_root, eprj3_file = resolve_eprj3_path(p)
    meta = json.loads(eprj3_file.read_text(encoding="utf-8"))

    sch_files = sorted(str(f) for f in (project_root / "sch").rglob("*.esch2")) if (project_root / "sch").exists() else []
    pcb_files = sorted(str(f) for f in (project_root / "pcb").rglob("*.epcb2")) if (project_root / "pcb").exists() else []

    ir = BoardIR(
        project_name=str(meta.get("name") or project_root.name),
        project_root=str(project_root),
        eprj3_file=str(eprj3_file),
        description=str(meta.get("content") or ""),
        schematic_files=sch_files,
        pcb_files=pcb_files,
    )

    if not str(project_root).isascii() or " " in str(project_root):
        ir.warnings.append(
            f"工程路径包含中文或空格（{project_root}），本地解析与坐标引导完全可用；如需原生 CLI 写操作建议移至纯英文路径。"
        )

    by_unique_id: dict[str, ComponentIR] = {}
    symbol_pins: dict[str, dict[str, str]] = {}
    device_meta: dict[str, dict[str, Any]] = {}

    for sf in sch_files:
        _parse_schematic_file(Path(sf), ir, by_unique_id, symbol_pins, device_meta)

    for pf in pcb_files:
        _parse_pcb_file(Path(pf), ir, by_unique_id, symbol_pins, device_meta)

    for comp in ir.components.values():
        if comp.symbol_uuid and comp.symbol_uuid in symbol_pins and not comp.pin_names:
            comp.pin_names = dict(symbol_pins[comp.symbol_uuid])

    ir.power_rails = _detect_power_rails(ir.nets)
    ir.topology = _extract_debug_topology(ir)
    return ir


def parse_epro(path: str | Path) -> BoardIR:
    """Parse an EasyEDA Pro `.epro` / `.epro2` ZIP archive directly without needing `.eprj3` conversion."""
    epro_path = Path(path).resolve()
    if not epro_path.is_file() or not zipfile.is_zipfile(epro_path):
        raise FileNotFoundError(f"无效的 `.epro`/`.epro2` 工程包: {epro_path}")

    with zipfile.ZipFile(epro_path, "r") as zf:
        names = zf.namelist()
        proj_name = epro_path.stem
        proj_meta: dict[str, Any] = {}
        if "project.json" in names:
            try:
                proj_meta = json.loads(zf.read("project.json").decode("utf-8", errors="replace"))
                pcbs_map = proj_meta.get("pcbs") or {}
                if isinstance(pcbs_map, dict) and pcbs_map:
                    proj_name = str(next(iter(pcbs_map.values())) or proj_name)
            except Exception:
                pass
        elif "project2.json" in names:
            try:
                proj_meta = json.loads(zf.read("project2.json").decode("utf-8", errors="replace"))
                if proj_meta.get("title"):
                    proj_name = str(proj_meta["title"])
            except Exception:
                pass

        epru_files = sorted(n for n in names if n.lower().endswith(".epru"))
        esch_files = sorted(n for n in names if n.lower().endswith(".esch"))
        epcb_files = sorted(n for n in names if n.lower().endswith(".epcb"))
        esym_files = sorted(n for n in names if n.lower().endswith(".esym"))
        efoo_files = sorted(n for n in names if n.lower().endswith(".efoo"))

        if epru_files and not (esch_files or epcb_files):
            ir = BoardIR(
                project_name=proj_name,
                project_root=str(epro_path.parent),
                eprj3_file=str(epro_path),
                description="Parsed directly from EasyEDA Pro V4 .epro2 (.epru) archive",
                pcb_files=epru_files,
            )
            for epru_name in epru_files:
                raw_text = zf.read(epru_name).decode("utf-8", errors="replace")
                _parse_epru_text(raw_text, ir, source_label=epru_name)
            ir.power_rails = _detect_power_rails(ir.nets)
            ir.topology = _extract_debug_topology(ir)
            return ir

        ir = BoardIR(
            project_name=proj_name,
            project_root=str(epro_path.parent),
            eprj3_file=str(epro_path),
            description="Parsed directly from EasyEDA Pro .epro/.epro2 archive",
            schematic_files=esch_files,
            pcb_files=epcb_files,
        )

        # 1. Collect symbol pin names from SYMBOL/*.esym
        symbol_pins: dict[str, dict[str, str]] = {}
        for sn in esym_files:
            sym_uuid = Path(sn).stem
            pin_kv: dict[str, dict[str, str]] = {}
            for line in zf.read(sn).decode("utf-8", errors="replace").splitlines():
                if not line.startswith('["ATTR"'):
                    continue
                try:
                    arr = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if len(arr) >= 5 and arr[3] in ("Pin Name", "Pin Number") and arr[4] is not None:
                    pin_kv.setdefault(str(arr[2]), {})[str(arr[3])] = str(arr[4]).strip()
            for kv in pin_kv.values():
                if kv.get("Pin Number") and kv.get("Pin Name"):
                    symbol_pins.setdefault(sym_uuid, {})[kv["Pin Number"]] = kv["Pin Name"]

        # 2. Collect footprint pad geometries from FOOTPRINT/*.efoo
        fp_bboxes: dict[str, tuple[float, float]] = {}
        fp_pads: dict[str, dict[str, tuple[float, float]]] = {}
        for fn in efoo_files:
            fp_uuid = Path(fn).stem
            pts: list[tuple[float, float]] = []
            for line in zf.read(fn).decode("utf-8", errors="replace").splitlines():
                if not line.startswith('["PAD"'):
                    continue
                try:
                    arr = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if len(arr) >= 11:
                    pnum = _clean_str(arr[5])
                    cx, cy = _to_float(arr[6]), _to_float(arr[7])
                    shape = arr[10] if isinstance(arr[10], list) else []
                    pw = _to_float(shape[1]) if len(shape) >= 3 else 20.0
                    ph = _to_float(shape[2]) if len(shape) >= 3 else 20.0
                    if cx is not None and cy is not None:
                        pts.append((cx - (pw or 20.0) / 2.0, cy - (ph or 20.0) / 2.0))
                        pts.append((cx + (pw or 20.0) / 2.0, cy + (ph or 20.0) / 2.0))
                        if pnum:
                            fp_pads.setdefault(fp_uuid, {})[pnum] = (cx, cy)
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                fp_bboxes[fp_uuid] = (max(max(xs) - min(xs), 18.0), max(max(ys) - min(ys), 14.0))

        # 3. Parse schematic pages (SHEET/*/*.esch)
        by_unique_id: dict[str, ComponentIR] = {}
        devices_meta = proj_meta.get("devices") if isinstance(proj_meta.get("devices"), dict) else {}

        for sn in esch_files:
            raw_comps: dict[str, list[Any]] = {}
            comp_attrs: dict[str, dict[str, Any]] = {}
            for line in zf.read(sn).decode("utf-8", errors="replace").splitlines():
                if not line.startswith("["):
                    continue
                try:
                    arr = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not arr:
                    continue
                tag = arr[0]
                if tag == "COMPONENT" and len(arr) >= 6:
                    raw_comps[str(arr[1])] = arr
                elif tag == "ATTR" and len(arr) >= 5:
                    comp_attrs.setdefault(str(arr[2]), {})[str(arr[3])] = arr[4]

            for cid, arr in raw_comps.items():
                page_attrs = comp_attrs.get(cid, {})
                attrs: dict[str, Any] = {}
                dev_uuid = _clean_str(page_attrs.get("Device"))
                if dev_uuid and dev_uuid in devices_meta and isinstance(devices_meta[dev_uuid], dict):
                    attrs.update(devices_meta[dev_uuid].get("attributes") or {})
                for k, v in page_attrs.items():
                    if v is not None and v != "":
                        attrs[k] = v

                designator = str(attrs.get("Designator") or "").strip()
                if not designator or designator.startswith("Drawing"):
                    continue
                sym_uuid = _clean_str(attrs.get("Symbol"))
                specs = {k: str(v) for k, v in attrs.items() if k in _SPEC_KEYS and v not in (None, "", "-")}
                comp = ComponentIR(
                    designator=designator,
                    sch_id=cid,
                    symbol_uuid=sym_uuid,
                    unique_id=_clean_str(attrs.get("Unique ID")),
                    sheet_file=sn,
                    sch_x=_to_float(arr[3]) if len(arr) > 3 else None,
                    sch_y=_to_float(arr[4]) if len(arr) > 4 else None,
                    sch_rotation=_to_float(arr[5]) if len(arr) > 5 else None,
                    value=_clean_str(attrs.get("Value")) or _clean_str(attrs.get("Resistance")) or _clean_str(attrs.get("Capacitance")),
                    manufacturer=_clean_str(attrs.get("Manufacturer")),
                    manufacturer_part=_clean_str(attrs.get("Manufacturer Part")) or _clean_str(attrs.get("Name")),
                    lcsc_part=_clean_str(attrs.get("Supplier Part")),
                    jlcpcb_part_class=_clean_str(attrs.get("JLCPCB Part Class")),
                    footprint=_clean_str(attrs.get("Supplier Footprint")) or _clean_str(attrs.get("Footprint Name")) or _clean_str(attrs.get("Footprint")),
                    datasheet=_clean_str(attrs.get("Datasheet")),
                    description=_clean_str(attrs.get("LCSC Part Name")) or _clean_str(attrs.get("Description")),
                    add_into_bom=str(attrs.get("Add into BOM") or "yes").lower() != "no",
                    specs=specs,
                    pin_names=dict(symbol_pins.get(sym_uuid, {})) if sym_uuid else {},
                )
                if designator not in ir.components:
                    ir.components[designator] = comp
                    if comp.unique_id:
                        by_unique_id[comp.unique_id] = comp

        # 4. Parse PCB documents (PCB/*.epcb)
        outlines: list[list[list[float]]] = []
        tracks: list[list[float]] = []
        vias: list[list[float]] = []
        comp_sizes: dict[str, list[float]] = {}

        for pn in epcb_files:
            pcb_comps: dict[str, list[Any]] = {}
            pcb_attrs: dict[str, dict[str, Any]] = {}
            pad_nets: dict[str, dict[str, str]] = {}

            for line in zf.read(pn).decode("utf-8", errors="replace").splitlines():
                if not line.startswith("["):
                    continue
                try:
                    arr = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not arr:
                    continue
                tag = arr[0]
                if tag == "COMPONENT" and len(arr) >= 7:
                    pcb_comps[str(arr[1])] = arr
                elif tag == "ATTR" and len(arr) >= 9:
                    pcb_attrs.setdefault(str(arr[3]), {})[str(arr[7])] = arr[8]
                elif tag == "PAD_NET" and len(arr) >= 4:
                    net_name = str(arr[3] or "").strip()
                    if net_name:
                        pad_nets.setdefault(str(arr[1]), {})[str(arr[2])] = net_name
                elif tag == "POLY" and len(arr) >= 7 and arr[4] == 11 and isinstance(arr[6], list):
                    pts = _extract_poly_points(arr[6])
                    if len(pts) >= 2:
                        outlines.append(pts)
                elif tag == "LINE" and len(arr) >= 10:
                    lid = arr[4]
                    sx, sy, ex, ey = _to_float(arr[5]), _to_float(arr[6]), _to_float(arr[7]), _to_float(arr[8])
                    if sx is not None and sy is not None and ex is not None and ey is not None:
                        if lid == 11:
                            outlines.append([[round(sx, 2), round(sy, 2)], [round(ex, 2), round(ey, 2)]])
                        elif lid in (1, 2) and len(tracks) < 1800:
                            w = _to_float(arr[9]) or 8.0
                            tracks.append([round(sx, 2), round(sy, 2), round(ex, 2), round(ey, 2), int(lid), round(w, 2)])
                elif tag == "VIA" and len(arr) >= 9 and len(vias) < 600:
                    vx, vy, vd = _to_float(arr[5]), _to_float(arr[6]), _to_float(arr[8]) or 24.0
                    if vx is not None and vy is not None:
                        vias.append([round(vx, 2), round(vy, 2), round(vd, 2)])

            for pcb_id, arr in pcb_comps.items():
                attrs = pcb_attrs.get(pcb_id, {})
                inline_attrs = arr[7] if len(arr) > 7 and isinstance(arr[7], dict) else {}
                designator = _clean_str(attrs.get("Designator"))
                unique_id = _clean_str(inline_attrs.get("Unique ID"))
                fp_uuid = _clean_str(attrs.get("Footprint"))

                comp = (by_unique_id.get(unique_id) if unique_id else None) or (
                    ir.components.get(designator) if designator else None
                )
                if comp is None:
                    if not designator:
                        continue
                    comp = ComponentIR(
                        designator=designator,
                        unique_id=unique_id,
                        value=_clean_str(attrs.get("Value")) or _clean_str(inline_attrs.get("Value")),
                        manufacturer_part=_clean_str(attrs.get("Manufacturer Part")) or _clean_str(inline_attrs.get("Manufacturer Part")),
                        lcsc_part=_clean_str(attrs.get("Supplier Part")) or _clean_str(inline_attrs.get("Supplier Part")),
                        footprint=_clean_str(attrs.get("Supplier Footprint")) or _clean_str(inline_attrs.get("Origin Footprint")),
                        add_into_bom=True,
                    )
                    ir.components[designator] = comp

                comp_pad_nets = pad_nets.get(pcb_id, {})
                layer_id = int(arr[3] or 1)
                comp_x = _to_float(arr[4]) or 0.0
                comp_y = _to_float(arr[5]) or 0.0
                angle = _to_float(arr[6]) or 0.0

                world_pads: dict[str, tuple[float, float]] = {}
                if fp_uuid and fp_uuid in fp_pads:
                    rad = math.radians(angle)
                    cos_a, sin_a = math.cos(rad), math.sin(rad)
                    for pnum, (lx, ly) in fp_pads[fp_uuid].items():
                        mx = -lx if layer_id == 2 else lx
                        wx = comp_x + mx * cos_a - ly * sin_a
                        wy = comp_y + mx * sin_a + ly * cos_a
                        world_pads[pnum] = (round(wx, 2), round(wy, 2))
                if fp_uuid and fp_uuid in fp_bboxes:
                    bw, bh = fp_bboxes[fp_uuid]
                    if int(round(abs(angle))) % 180 == 90:
                        bw, bh = bh, bw
                    comp_sizes[comp.designator] = [round(bw, 1), round(bh, 1)]

                comp.pcb = PcbPlacementIR(
                    pcb_file=pn,
                    pcb_id=pcb_id,
                    x=comp_x,
                    y=comp_y,
                    angle=angle,
                    layer_id=layer_id,
                    pad_nets=comp_pad_nets,
                    pad_coords=world_pads,
                )
                for pnum, net_name in comp_pad_nets.items():
                    pin_ref = f"{comp.designator}.{pnum}"
                    net_list = ir.nets.setdefault(net_name, [])
                    if pin_ref not in net_list:
                        net_list.append(pin_ref)

        if outlines or tracks or vias or comp_sizes:
            ir.pcb_geometry = {"outlines": outlines, "tracks": tracks, "vias": vias, "comp_sizes": comp_sizes}

    ir.power_rails = _detect_power_rails(ir.nets)
    ir.topology = _extract_debug_topology(ir)
    return ir


def _parse_epru_text(raw_text: str, ir: BoardIR, source_label: str = "board.epru") -> None:
    """Parse EasyEDA Pro V4 `.epru` unified document (`header_json||body_json|` lines) into `BoardIR`."""
    doc_type = ""
    doc_uuid = ""

    device_attrs: dict[str, dict[str, Any]] = {}
    device_titles: dict[str, str] = {}
    fp_pads: dict[str, dict[str, tuple[float, float]]] = {}
    fp_pts: dict[str, list[tuple[float, float]]] = {}
    symbol_pin_kv: dict[str, dict[str, dict[str, str]]] = {}

    pcb_comps: dict[str, dict[str, Any]] = {}
    pcb_attrs: dict[str, dict[str, Any]] = {}
    pad_nets: dict[str, dict[str, str]] = {}
    pcb_uuid: str | None = None
    outlines: list[list[list[float]]] = []
    tracks: list[list[float]] = []
    vias: list[list[float]] = []

    for line in raw_text.splitlines():
        s = line.strip()
        if not s or "||" not in s:
            continue
        if s.endswith("|"):
            s = s[:-1]
        h_str, b_str = s.split("||", 1)
        try:
            h = json.loads(h_str)
            b = json.loads(b_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(h, dict) or not isinstance(b, dict):
            continue

        rec_type = str(h.get("type") or "")
        if rec_type == "DOCHEAD":
            doc_type = str(b.get("docType") or "")
            doc_uuid = str(b.get("uuid") or "")
            if doc_type == "PCB" and doc_uuid:
                pcb_uuid = doc_uuid
            continue

        if doc_type == "DEVICE" and rec_type == "META" and doc_uuid:
            if b.get("title"):
                device_titles[doc_uuid] = str(b["title"])
            attrs_d = dict(b.get("attributes") or {}) if isinstance(b.get("attributes"), dict) else {}
            if isinstance(b.get("tags"), list) and b["tags"]:
                attrs_d["_tags"] = " ".join(str(x) for x in b["tags"])
            if attrs_d:
                device_attrs[doc_uuid] = attrs_d
            continue

        if doc_type == "FOOTPRINT" and rec_type == "PAD" and doc_uuid:
            pnum = _clean_str(b.get("num"))
            cx = _to_float(b.get("centerX"))
            cy = _to_float(b.get("centerY"))
            dp = b.get("defaultPad") if isinstance(b.get("defaultPad"), dict) else {}
            pw = _to_float(dp.get("width")) or 20.0
            ph = _to_float(dp.get("height")) or 20.0
            if cx is not None and cy is not None:
                pts = fp_pts.setdefault(doc_uuid, [])
                pts.append((cx - pw / 2.0, cy - ph / 2.0))
                pts.append((cx + pw / 2.0, cy + ph / 2.0))
                if pnum:
                    fp_pads.setdefault(doc_uuid, {})[pnum] = (cx, cy)
            continue

        if doc_type == "SYMBOL" and rec_type == "ATTR" and doc_uuid:
            k = str(b.get("key") or "")
            pid = str(b.get("parentId") or "")
            if pid and k in ("Pin Name", "Pin Number") and b.get("value") is not None:
                symbol_pin_kv.setdefault(doc_uuid, {}).setdefault(pid, {})[k] = str(b["value"]).strip()
            continue

        if doc_type == "PCB":
            if rec_type == "COMPONENT":
                cid = str(h.get("id") or "")
                if cid:
                    pcb_comps[cid] = b
            elif rec_type == "ATTR":
                pid = str(b.get("parentId") or "")
                k = str(b.get("key") or "")
                if pid and k and b.get("value") is not None:
                    pcb_attrs.setdefault(pid, {})[k] = b["value"]
            elif rec_type == "PAD_NET":
                net_name = str(b.get("padNet") or "").strip()
                hid = str(h.get("id") or "")
                if net_name and hid.startswith("["):
                    try:
                        id_arr = json.loads(hid)
                        if isinstance(id_arr, list) and len(id_arr) >= 3:
                            cid = str(id_arr[1])
                            pnum = str(id_arr[2])
                            pad_nets.setdefault(cid, {})[pnum] = net_name
                    except json.JSONDecodeError:
                        pass
            elif rec_type == "POLY" and b.get("layerId") == 11 and isinstance(b.get("path"), list):
                pts = _extract_poly_points(b["path"])
                if len(pts) >= 2:
                    outlines.append(pts)
            elif rec_type == "LINE":
                lid = b.get("layerId")
                sx, sy = _to_float(b.get("startX")), _to_float(b.get("startY"))
                ex, ey = _to_float(b.get("endX")), _to_float(b.get("endY"))
                if sx is not None and sy is not None and ex is not None and ey is not None:
                    if lid == 11:
                        outlines.append([[round(sx, 2), round(sy, 2)], [round(ex, 2), round(ey, 2)]])
                    elif lid in (1, 2, 15, 16) and len(tracks) < 2200:
                        w = _to_float(b.get("width")) or 8.0
                        tracks.append([round(sx, 2), round(sy, 2), round(ex, 2), round(ey, 2), int(lid), round(w, 2)])
            elif rec_type == "VIA" and len(vias) < 700:
                vx = _to_float(b.get("x") if "x" in b else b.get("centerX"))
                vy = _to_float(b.get("y") if "y" in b else b.get("centerY"))
                vd = _to_float(b.get("diameter") or b.get("outerDiameter")) or 24.0
                if vx is not None and vy is not None:
                    vias.append([round(vx, 2), round(vy, 2), round(vd, 2)])

    # Build footprint bounding boxes
    fp_bboxes: dict[str, tuple[float, float]] = {}
    for fuid, pts in fp_pts.items():
        if pts:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            fp_bboxes[fuid] = (max(max(xs) - min(xs), 18.0), max(max(ys) - min(ys), 14.0))

    symbol_pins: dict[str, dict[str, str]] = {}
    for suid, kv_map in symbol_pin_kv.items():
        for kv in kv_map.values():
            if kv.get("Pin Number") and kv.get("Pin Name"):
                symbol_pins.setdefault(suid, {})[kv["Pin Number"]] = kv["Pin Name"]

    comp_sizes: dict[str, list[float]] = {}
    for pcb_id, comp_body in pcb_comps.items():
        pattrs = pcb_attrs.get(pcb_id, {})
        inline_attrs = comp_body.get("attrs") if isinstance(comp_body.get("attrs"), dict) else {}
        dev_uuid = _clean_str(pattrs.get("Device"))
        fp_uuid = _clean_str(pattrs.get("Footprint"))

        merged: dict[str, Any] = {}
        if dev_uuid and dev_uuid in device_attrs:
            merged.update(device_attrs[dev_uuid])
        for k, v in pattrs.items():
            if v not in (None, ""):
                merged[k] = v

        designator = _clean_str(pattrs.get("Designator")) or _clean_str(merged.get("Designator"))
        if not designator or designator.startswith("Drawing"):
            continue

        val = _clean_str(merged.get("Value")) or _clean_str(merged.get("Resistance")) or _clean_str(merged.get("Capacitance"))
        mpn = _clean_str(merged.get("Manufacturer Part")) or (device_titles.get(dev_uuid) if dev_uuid else None) or _clean_str(merged.get("Name"))
        if mpn and mpn.startswith("={"):
            mpn = val or (device_titles.get(dev_uuid) if dev_uuid else None)
        sym_uuid = _clean_str(merged.get("Symbol"))
        specs = {k: str(v) for k, v in merged.items() if k in _SPEC_KEYS and v not in (None, "", "-")}
        if merged.get("_tags"):
            specs["Tags"] = str(merged["_tags"])

        comp_x = _to_float(comp_body.get("x")) or 0.0
        comp_y = _to_float(comp_body.get("y")) or 0.0
        angle = _to_float(comp_body.get("angle")) or 0.0
        layer_id = int(comp_body.get("layerId") or 1)
        comp_pad_nets = pad_nets.get(pcb_id, {})

        # Resolve footprint pad coordinates (match exact fp_uuid or device's Footprint uuid)
        eff_fp = fp_uuid if (fp_uuid and fp_uuid in fp_pads) else _clean_str(merged.get("Footprint"))
        world_pads: dict[str, tuple[float, float]] = {}
        if eff_fp and eff_fp in fp_pads:
            rad = math.radians(angle)
            cos_a, sin_a = math.cos(rad), math.sin(rad)
            for pnum, (lx, ly) in fp_pads[eff_fp].items():
                mx = -lx if layer_id == 2 else lx
                wx = comp_x + mx * cos_a - ly * sin_a
                wy = comp_y + mx * sin_a + ly * cos_a
                world_pads[pnum] = (round(wx, 2), round(wy, 2))
        if eff_fp and eff_fp in fp_bboxes:
            bw, bh = fp_bboxes[eff_fp]
            if int(round(abs(angle))) % 180 == 90:
                bw, bh = bh, bw
            comp_sizes[designator] = [round(bw, 1), round(bh, 1)]

        comp = ComponentIR(
            designator=designator,
            symbol_uuid=sym_uuid,
            unique_id=_clean_str(inline_attrs.get("Unique ID")),
            value=val,
            manufacturer=_clean_str(merged.get("Manufacturer")),
            manufacturer_part=mpn,
            lcsc_part=_clean_str(merged.get("Supplier Part")),
            jlcpcb_part_class=_clean_str(merged.get("JLCPCB Part Class")),
            footprint=_clean_str(merged.get("Supplier Footprint")) or _clean_str(merged.get("3D Model Title")) or eff_fp,
            datasheet=_clean_str(merged.get("Datasheet")),
            description=_clean_str(merged.get("LCSC Part Name")) or _clean_str(merged.get("Description")),
            add_into_bom=str(merged.get("Add into BOM", "yes")).lower() != "no",
            specs=specs,
            pin_names=dict(symbol_pins.get(sym_uuid, {})) if sym_uuid else {},
            pcb=PcbPlacementIR(
                pcb_file=source_label,
                pcb_id=pcb_id,
                x=comp_x,
                y=comp_y,
                angle=angle,
                layer_id=layer_id,
                pad_nets=comp_pad_nets,
                pad_coords=world_pads,
            ),
        )
        ir.components[designator] = comp
        for pnum, net_name in comp_pad_nets.items():
            pin_ref = f"{designator}.{pnum}"
            net_list = ir.nets.setdefault(net_name, [])
            if pin_ref not in net_list:
                net_list.append(pin_ref)

    if outlines or tracks or vias or comp_sizes or pcb_uuid:
        ir.pcb_geometry = {"outlines": outlines, "tracks": tracks, "vias": vias, "comp_sizes": comp_sizes}
        if pcb_uuid:
            ir.pcb_geometry["pcb_uuid"] = pcb_uuid


def build_board_ir_from_live_dump(dump: dict[str, Any], session_id: str, project_path: str = "") -> BoardIR:
    """Build a complete `BoardIR` directly from live EasyEDA Pro memory (supports Cloud Online, .epro, .epro2, .eprj3)."""
    ir = BoardIR(
        project_name=str(dump.get("project_name") or "EasyEDA Live Project"),
        project_root=str(Path(project_path).parent) if project_path else "",
        eprj3_file=project_path or f"live://{session_id}",
        description="Synchronized directly from live EasyEDA Pro session",
        live_session_id=session_id,
    )

    comp_sizes: dict[str, list[float]] = {}
    for item in dump.get("components") or []:
        des = _clean_str(item.get("designator"))
        if not des:
            continue
        other = item.get("other") if isinstance(item.get("other"), dict) else {}
        specs = {k: str(v) for k, v in other.items() if k in _SPEC_KEYS and v not in (None, "", "-")}

        pad_nets: dict[str, str] = {}
        pad_coords: dict[str, tuple[float, float]] = {}
        pxs: list[float] = []
        pys: list[float] = []
        for p in item.get("pins") or []:
            pnum = _clean_str(p.get("padNumber"))
            if not pnum:
                continue
            net = _clean_str(p.get("net"))
            px, py = _to_float(p.get("x")), _to_float(p.get("y"))
            if net:
                pad_nets[pnum] = net
                pin_ref = f"{des}.{pnum}"
                net_list = ir.nets.setdefault(net, [])
                if pin_ref not in net_list:
                    net_list.append(pin_ref)
            if px is not None and py is not None:
                pad_coords[pnum] = (round(px, 2), round(py, 2))
                pxs.append(px)
                pys.append(py)

        if pxs and pys:
            comp_sizes[des] = [round(max(max(pxs) - min(pxs) + 28.0, 26.0), 1), round(max(max(pys) - min(pys) + 28.0, 20.0), 1)]

        comp = ComponentIR(
            designator=des,
            unique_id=_clean_str(item.get("uniqueId")),
            value=_clean_str(other.get("Value")) or _clean_str(other.get("Resistance")) or _clean_str(other.get("Capacitance")),
            manufacturer=_clean_str(item.get("manufacturer")) or _clean_str(other.get("Manufacturer")),
            manufacturer_part=_clean_str(item.get("mpn")) or _clean_str(other.get("Manufacturer Part")),
            lcsc_part=_clean_str(item.get("lcsc")) or _clean_str(other.get("Supplier Part")),
            jlcpcb_part_class=_clean_str(other.get("JLCPCB Part Class")),
            footprint=_clean_str(other.get("Supplier Footprint")) or _clean_str(other.get("Footprint")) or _clean_str(other.get("Origin Footprint")),
            datasheet=_clean_str(other.get("Datasheet")),
            description=_clean_str(other.get("LCSC Part Name")) or _clean_str(other.get("Description")),
            add_into_bom=bool(item.get("addIntoBom", True)),
            specs=specs,
            pcb=PcbPlacementIR(
                pcb_file="live_eda",
                pcb_id=str(item.get("pid") or ""),
                x=_to_float(item.get("x")) or 0.0,
                y=_to_float(item.get("y")) or 0.0,
                angle=_to_float(item.get("angle")) or 0.0,
                layer_id=int(item.get("layer") or 1),
                pad_nets=pad_nets,
                pad_coords=pad_coords,
            ),
        )
        ir.components[des] = comp

    if comp_sizes or dump.get("pcb_uuid"):
        ir.pcb_geometry = {"outlines": [], "tracks": [], "vias": [], "comp_sizes": comp_sizes}
        if dump.get("pcb_uuid"):
            ir.pcb_geometry["pcb_uuid"] = str(dump["pcb_uuid"])

    ir.power_rails = _detect_power_rails(ir.nets)
    ir.topology = _extract_debug_topology(ir)
    return ir


def _collect_device_meta(records: list[RawRecord], device_meta: dict[str, dict[str, Any]]) -> None:
    for rec in records:
        if rec.doc_type != "DEVICE" or not rec.doc_uuid or rec.is_tombstone or not rec.payload:
            continue
        if rec.record_type == "META":
            attrs = dict(rec.payload.get("attributes") or {})
            if rec.payload.get("title") and "DeviceTitle" not in attrs:
                attrs["DeviceTitle"] = rec.payload.get("title")
            if rec.payload.get("description") and not attrs.get("Description"):
                attrs["Description"] = rec.payload.get("description")
            device_meta[rec.doc_uuid] = attrs


def _collect_symbol_pins(records: list[RawRecord], symbol_pins: dict[str, dict[str, str]]) -> None:
    pin_attrs: dict[tuple[str, str], dict[str, str]] = {}
    for rec in records:
        if rec.doc_type != "SYMBOL" or not rec.doc_uuid or rec.is_tombstone or not rec.payload:
            continue
        if rec.record_type == "ATTR":
            pid = rec.payload.get("parentId")
            key = rec.payload.get("key")
            val = rec.payload.get("value")
            if pid and key in ("Pin Name", "Pin Number") and val is not None:
                pin_attrs.setdefault((rec.doc_uuid, str(pid)), {})[str(key)] = str(val).strip()

    for (sym_uuid, _pin_id), kv in pin_attrs.items():
        pnum = kv.get("Pin Number")
        pname = kv.get("Pin Name")
        if pnum and pname:
            symbol_pins.setdefault(sym_uuid, {})[pnum] = pname


def _parse_schematic_file(
    esch_path: Path,
    ir: BoardIR,
    by_unique_id: dict[str, ComponentIR],
    symbol_pins: dict[str, dict[str, str]],
    device_meta: dict[str, dict[str, Any]],
) -> None:
    records = list(iter_records(esch_path))
    _collect_symbol_pins(records, symbol_pins)
    _collect_device_meta(records, device_meta)

    raw_comps: dict[str, dict[str, Any]] = {}
    comp_attrs: dict[str, dict[str, Any]] = {}

    for rec in records:
        if rec.doc_type != "SCH_PAGE" or rec.is_tombstone or not rec.payload:
            continue
        if rec.record_type == "COMPONENT" and rec.record_id:
            raw_comps[rec.record_id] = rec.payload
        elif rec.record_type == "ATTR":
            pid = rec.payload.get("parentId")
            key = rec.payload.get("key")
            if pid and key:
                comp_attrs.setdefault(str(pid), {})[str(key)] = rec.payload.get("value")

    for cid, payload in raw_comps.items():
        page_attrs = comp_attrs.get(cid, {})
        dev_uuid = _clean_str(page_attrs.get("Device"))
        attrs: dict[str, Any] = {}
        if dev_uuid and dev_uuid in device_meta:
            attrs.update(device_meta[dev_uuid])
        for k, v in page_attrs.items():
            if v is not None and v != "":
                attrs[k] = v

        designator = str(attrs.get("Designator") or "").strip()
        if not designator:
            continue
        dev_name_raw = str((payload.get("attrs") or {}).get("DeviceName") or "")
        if "Drawing-Symbol" in dev_name_raw or designator.startswith("Drawing"):
            continue

        add_bom = str(attrs.get("Add into BOM") or "yes").lower() != "no"
        specs = {k: str(v) for k, v in attrs.items() if k in _SPEC_KEYS and v not in (None, "", "-")}
        sym_uuid = _clean_str(attrs.get("Symbol"))

        value = (
            _clean_str(attrs.get("Value"))
            or _clean_str(attrs.get("Resistance"))
            or _clean_str(attrs.get("Capacitance"))
            or _clean_str(attrs.get("Inductance"))
        )
        mpn = _clean_str(attrs.get("Manufacturer Part")) or _clean_str(attrs.get("DeviceTitle"))
        comp = ComponentIR(
            designator=designator,
            sch_id=cid,
            symbol_uuid=sym_uuid,
            unique_id=_clean_str(attrs.get("Unique ID")),
            sheet_file=str(esch_path),
            sch_x=_to_float(payload.get("x")),
            sch_y=_to_float(payload.get("y")),
            sch_rotation=_to_float(payload.get("rotation")),
            value=value,
            manufacturer=_clean_str(attrs.get("Manufacturer")),
            manufacturer_part=mpn,
            lcsc_part=_clean_str(attrs.get("Supplier Part")),
            jlcpcb_part_class=_clean_str(attrs.get("JLCPCB Part Class")),
            footprint=_clean_str(attrs.get("Supplier Footprint")) or _clean_str(attrs.get("Footprint Name")) or _clean_str(attrs.get("Footprint")),
            datasheet=_clean_str(attrs.get("Datasheet")),
            description=_clean_str(attrs.get("LCSC Part Name")) or _clean_str(attrs.get("Description")),
            add_into_bom=add_bom,
            specs=specs,
            pin_names=dict(symbol_pins.get(sym_uuid, {})) if sym_uuid else {},
        )

        if designator in ir.components:
            existing = ir.components[designator]
            if not existing.lcsc_part and comp.lcsc_part:
                existing.lcsc_part = comp.lcsc_part
            if not existing.symbol_uuid and comp.symbol_uuid:
                existing.symbol_uuid = comp.symbol_uuid
            existing.specs.update(comp.specs)
            existing.pin_names.update(comp.pin_names)
        else:
            ir.components[designator] = comp
            if comp.unique_id:
                by_unique_id[comp.unique_id] = comp


def _parse_pcb_file(
    epcb_path: Path,
    ir: BoardIR,
    by_unique_id: dict[str, ComponentIR],
    symbol_pins: dict[str, dict[str, str]],
    device_meta: dict[str, dict[str, Any]],
) -> None:
    records = list(iter_records(epcb_path))
    _collect_symbol_pins(records, symbol_pins)
    _collect_device_meta(records, device_meta)

    pcb_comps: dict[str, dict[str, Any]] = {}
    pcb_attrs: dict[str, dict[str, Any]] = {}
    pad_nets: dict[str, dict[str, str]] = {}
    fp_bboxes: dict[str, tuple[float, float]] = {}
    fp_pts: dict[str, list[tuple[float, float]]] = {}
    fp_pads: dict[str, dict[str, tuple[float, float]]] = {}

    outlines: list[list[list[float]]] = []
    tracks: list[list[float]] = []
    vias: list[list[float]] = []

    for rec in records:
        if rec.is_tombstone or not rec.payload:
            continue
        if rec.doc_type == "FOOTPRINT" and rec.doc_uuid and rec.record_type == "PAD":
            cx = _to_float(rec.payload.get("centerX"))
            cy = _to_float(rec.payload.get("centerY"))
            pnum = _clean_str(rec.payload.get("num"))
            dp = rec.payload.get("defaultPad") or {}
            pw = _to_float(dp.get("width")) or 20.0
            ph = _to_float(dp.get("height")) or 20.0
            if cx is not None and cy is not None:
                pts = fp_pts.setdefault(rec.doc_uuid, [])
                pts.append((cx - pw / 2.0, cy - ph / 2.0))
                pts.append((cx + pw / 2.0, cy + ph / 2.0))
                if pnum:
                    fp_pads.setdefault(rec.doc_uuid, {})[pnum] = (cx, cy)
            continue

        if rec.doc_type != "PCB":
            continue
        if rec.record_type == "COMPONENT" and rec.record_id:
            pcb_comps[rec.record_id] = rec.payload
        elif rec.record_type == "ATTR":
            pid = rec.payload.get("parentId")
            key = rec.payload.get("key")
            if pid and key:
                pcb_attrs.setdefault(str(pid), {})[str(key)] = rec.payload.get("value")
        elif rec.record_type == "PAD_NET" and rec.record_id:
            try:
                key_arr = json.loads(rec.record_id)
            except json.JSONDecodeError:
                continue
            if isinstance(key_arr, list) and len(key_arr) >= 3:
                comp_pcb_id = str(key_arr[1])
                pad_num = str(key_arr[2])
                net_name = str(rec.payload.get("padNet") or "").strip()
                if net_name:
                    pad_nets.setdefault(comp_pcb_id, {})[pad_num] = net_name
        elif rec.record_type == "POLY" and (rec.payload.get("layerId") == 11 or rec.payload.get("polyType") == "BOARD_OUTLINE"):
            raw_path = rec.payload.get("path") or []
            poly_pts = _extract_poly_points(raw_path)
            if len(poly_pts) >= 2:
                outlines.append(poly_pts)
        elif rec.record_type == "LINE":
            lid = rec.payload.get("layerId")
            sx, sy = _to_float(rec.payload.get("startX")), _to_float(rec.payload.get("startY"))
            ex, ey = _to_float(rec.payload.get("endX")), _to_float(rec.payload.get("endY"))
            if sx is not None and sy is not None and ex is not None and ey is not None:
                if lid == 11:
                    outlines.append([[round(sx, 2), round(sy, 2)], [round(ex, 2), round(ey, 2)]])
                elif lid in (1, 2) and len(tracks) < 1800:
                    w = _to_float(rec.payload.get("width")) or 8.0
                    tracks.append([round(sx, 2), round(sy, 2), round(ex, 2), round(ey, 2), int(lid), round(w, 2)])
        elif rec.record_type == "VIA" and len(vias) < 600:
            vx, vy = _to_float(rec.payload.get("centerX")), _to_float(rec.payload.get("centerY"))
            vd = _to_float(rec.payload.get("viaDiameter")) or 24.0
            if vx is not None and vy is not None:
                vias.append([round(vx, 2), round(vy, 2), round(vd, 2)])

    for fp_uuid, pts in fp_pts.items():
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        fp_bboxes[fp_uuid] = (max(max(xs) - min(xs), 18.0), max(max(ys) - min(ys), 14.0))

    comp_sizes: dict[str, list[float]] = {}
    for pcb_id, payload in pcb_comps.items():
        attrs = pcb_attrs.get(pcb_id, {})
        inline_attrs = payload.get("attrs") or {}
        designator = _clean_str(attrs.get("Designator"))
        unique_id = _clean_str(inline_attrs.get("Unique ID"))
        fp_uuid = _clean_str(attrs.get("Footprint"))

        comp = (by_unique_id.get(unique_id) if unique_id else None) or (
            ir.components.get(designator) if designator else None
        )
        if comp is None:
            if not designator:
                continue
            comp = ComponentIR(designator=designator, unique_id=unique_id, add_into_bom=False)
            ir.components[designator] = comp

        comp_pad_nets = pad_nets.get(pcb_id, {})
        angle = _to_float(payload.get("angle")) or 0.0
        comp_x = _to_float(payload.get("x")) or 0.0
        comp_y = _to_float(payload.get("y")) or 0.0
        layer_id = int(payload.get("layerId") or 1)

        # Compute exact world (x, y) for every pad from embedded FOOTPRINT geometry
        world_pads: dict[str, tuple[float, float]] = {}
        if fp_uuid and fp_uuid in fp_pads:
            rad = math.radians(angle)
            cos_a, sin_a = math.cos(rad), math.sin(rad)
            for pnum, (lx, ly) in fp_pads[fp_uuid].items():
                mx = -lx if layer_id == 2 else lx
                wx = comp_x + mx * cos_a - ly * sin_a
                wy = comp_y + mx * sin_a + ly * cos_a
                world_pads[pnum] = (round(wx, 2), round(wy, 2))

        comp.pcb = PcbPlacementIR(
            pcb_file=str(epcb_path),
            pcb_id=pcb_id,
            x=comp_x,
            y=comp_y,
            angle=angle,
            layer_id=layer_id,
            pad_nets=comp_pad_nets,
            pad_coords=world_pads,
        )
        if fp_uuid and fp_uuid in fp_bboxes:
            bw, bh = fp_bboxes[fp_uuid]
            if int(round(abs(angle))) % 180 == 90:
                bw, bh = bh, bw
            comp_sizes[comp.designator] = [round(bw, 1), round(bh, 1)]

        for pad_num, net_name in comp_pad_nets.items():
            pin_ref = f"{comp.designator}.{pad_num}"
            net_list = ir.nets.setdefault(net_name, [])
            if pin_ref not in net_list:
                net_list.append(pin_ref)

    if outlines or tracks or vias or comp_sizes:
        ir.pcb_geometry = {
            "outlines": outlines,
            "tracks": tracks,
            "vias": vias,
            "comp_sizes": comp_sizes,
        }


def _detect_power_rails(nets: dict[str, list[str]]) -> list[PowerRailIR]:
    rails: list[PowerRailIR] = []
    for net_name, pins in sorted(nets.items()):
        comps = sorted({p.split(".", 1)[0] for p in pins})
        if _GROUND_PATTERNS.match(net_name):
            rails.append(PowerRailIR(net_name=net_name, kind="ground", nominal_voltage=0.0, connected_components=comps))
            continue

        voltage = _extract_voltage(net_name)
        if voltage is not None or _POWER_KEYWORDS.match(net_name):
            rails.append(
                PowerRailIR(net_name=net_name, kind="power", nominal_voltage=voltage, connected_components=comps)
            )
    return rails


def _extract_debug_topology(ir: BoardIR) -> DebugTopologyIR:
    """Automatically extract MCUs, LDO/Buck regulators, LED chains, and probeable test points."""
    rail_voltage = {r.net_name: r.nominal_voltage for r in ir.power_rails}
    gnd_nets = {r.net_name for r in ir.power_rails if r.kind == "ground"}
    power_nets = {r.net_name for r in ir.power_rails if r.kind == "power"}

    regulators: list[RegulatorIR] = []
    mcus: list[McuInfoIR] = []
    leds: list[LedChainIR] = []
    test_points: list[TestPointIR] = []

    # Precompute crystal/oscillator nets so ANY IC clocked by an external crystal is detected structurally
    crystal_nets: set[str] = set()
    for comp in ir.components.values():
        ctext = " ".join(filter(None, [comp.value, comp.manufacturer_part, comp.description, comp.specs.get("Tags")]))
        du = comp.designator.upper()
        if (du.startswith(("Y", "X")) and not du.startswith("X_")) or _CRYSTAL_RE.search(ctext):
            if comp.pcb:
                for n in comp.pcb.pad_nets.values():
                    if n and n not in gnd_nets and n not in power_nets:
                        crystal_nets.add(n)

    # 1. Identify MCUs (part-number-agnostic circuit topology scoring!) and Regulators
    mcu_by_des: dict[str, McuInfoIR] = {}
    for comp in sorted(ir.components.values(), key=lambda c: c.designator):
        text = " ".join(
            filter(None, [comp.manufacturer_part, comp.value, comp.description, comp.specs.get("Tags"), comp.designator])
        )
        pad_nets = comp.pcb.pad_nets if comp.pcb else {}
        px = comp.pcb.x if comp.pcb else (comp.sch_x or 0.0)
        py = comp.pcb.y if comp.pcb else (comp.sch_y or 0.0)
        is_ic = comp.designator.upper().startswith(("U", "IC"))
        pad_count = max(len(comp.pcb.pad_coords) if comp.pcb else 0, len(pad_nets), len(comp.pin_names))
        all_signal_names = [str(n) for n in list(pad_nets.values()) + list(comp.pin_names.values()) if n]

        # Structural MCU evidence score (works on ANY brand/part number without hardcoding!)
        mcu_score = 0
        if is_ic:
            if any(_DEBUG_PIN_RE.search(n) for n in all_signal_names):
                mcu_score += 55  # SWDIO/SWCLK/JTAG/NRST/BOOT0 debug port
            if crystal_nets and any(n in crystal_nets for n in pad_nets.values()):
                mcu_score += 35  # Directly clocked by an external crystal/oscillator
            if "CPU Core" in comp.specs or "CPU Maximum Speed" in comp.specs or _MCU_TAG_RE.search(text):
                mcu_score += 45  # EDA library category/spec declares MCU/CPU Core
            digital_hits = len({n.upper() for n in all_signal_names if _DIGITAL_PERIPH_NET_RE.search(n)})
            if pad_count >= 16 and digital_hits >= 3:
                mcu_score += 30  # Multi-pin digital controller driving UART/SPI/I2C/ADC/DAC/LED/GPIO nets
            elif pad_count >= 24 and digital_hits >= 2:
                mcu_score += 20
            # Small bonus if well-known family name appears, purely for family/interface hinting
            if _STM32_RE.search(text) or _ESP32_RE.search(text):
                mcu_score += 45

        if is_ic and mcu_score >= 45 and not _CRYSTAL_RE.search(text):
            if _STM32_RE.search(text):
                family, iface = "stm32", "swd"
            elif _ESP32_RE.search(text):
                family, iface = "esp32", "uart_usb"
            else:
                # Infer family prefix cleanly from real part number (e.g. LKS32MC083 -> lks32, CH32V307 -> ch32)
                m_fam = re.match(r"([A-Za-z]{2,6}\d{1,3})", (comp.manufacturer_part or "").strip())
                family = m_fam.group(1).lower() if m_fam else "mcu"
                iface = "swd" if any(_DEBUG_PIN_RE.search(n) for n in all_signal_names) else "swd_or_uart"

            debug_pins: dict[str, str] = {}
            vdd_nets: list[str] = []
            for pnum, net in pad_nets.items():
                pname = comp.pin_names.get(pnum, pnum)
                if net in power_nets and net not in vdd_nets:
                    vdd_nets.append(net)
                for key in ("SWDIO", "SWCLK", "NRST", "RESET", "TX", "RX", "U0TXD", "U0RXD", "BOOT0", "EN"):
                    if key in pname.upper() or key in net.upper():
                        debug_pins[key] = f"{pname} ({net})"

            mcu = McuInfoIR(
                designator=comp.designator,
                part=comp.manufacturer_part or comp.value or comp.designator,
                family=family,
                interface=iface,
                vdd_nets=vdd_nets,
                debug_pins=debug_pins,
                x=px,
                y=py,
            )
            mcus.append(mcu)
            mcu_by_des[comp.designator] = mcu
            continue

        if _LDO_RE.search(text) or _BUCK_RE.search(text):
            kind = "ldo" if _LDO_RE.search(text) else "buck"
            vin_net = None
            vout_net = None
            gnd_net = None
            for pnum, net in pad_nets.items():
                pname = comp.pin_names.get(pnum, "").upper()
                if net in gnd_nets or "GND" in pname:
                    gnd_net = net
                elif any(k in pname for k in ("VIN", "IN")) or net.upper() in ("VBUS", "5V", "+5V", "VIN", "12V"):
                    vin_net = net
                elif any(k in pname for k in ("VOUT", "OUT", "SW", "VO")) or (net in power_nets and net != vin_net):
                    vout_net = net
            # Fallback if pin names weren't explicit: pick higher voltage as VIN, lower positive as VOUT
            if (not vin_net or not vout_net) and pad_nets:
                cand_power = [n for n in pad_nets.values() if n in power_nets]
                cand_power = list(dict.fromkeys(cand_power))
                cand_power.sort(key=lambda n: rail_voltage.get(n) or 0.0, reverse=True)
                if len(cand_power) >= 2:
                    vin_net = vin_net or cand_power[0]
                    vout_net = vout_net or cand_power[-1]
                elif len(cand_power) == 1 and not vout_net:
                    vout_net = cand_power[0]

            expected_vout = rail_voltage.get(vout_net) if vout_net else _parse_spec_voltage(comp.specs.get("Output Voltage"))
            if expected_vout is None and "3.3" in text or "33" in (comp.manufacturer_part or ""):
                expected_vout = 3.3

            regulators.append(
                RegulatorIR(
                    designator=comp.designator,
                    part=comp.manufacturer_part or comp.value or comp.designator,
                    kind=kind,
                    vin_net=vin_net,
                    vout_net=vout_net,
                    gnd_net=gnd_net,
                    expected_vout=expected_vout,
                    max_ripple_mv=30.0 if kind == "ldo" else 50.0,
                    probe_component=comp.designator,
                    x=px,
                    y=py,
                )
            )

    # 2. Trace LED chains (LED + current-limiting resistor -> MCU GPIO or Power rail)
    for comp in sorted(ir.components.values(), key=lambda c: c.designator):
        text = " ".join(filter(None, [comp.designator, comp.value, comp.manufacturer_part, comp.description])).upper()
        is_led = comp.designator.upper().startswith("LED") or (
            comp.designator.upper().startswith("D") and "LED" in text
        )
        if not is_led:
            continue

        pad_nets = comp.pcb.pad_nets if comp.pcb else {}
        px = comp.pcb.x if comp.pcb else (comp.sch_x or 0.0)
        py = comp.pcb.y if comp.pcb else (comp.sch_y or 0.0)
        color = _infer_led_color(text)

        led_nets = list(dict.fromkeys(pad_nets.values()))
        res_comp: ComponentIR | None = None
        drive_net: str | None = None
        supply_net: str | None = None
        active_level = "high"

        for net in led_nets:
            if net in gnd_nets:
                active_level = "high"
            elif net in power_nets:
                supply_net = net
                active_level = "low"
            else:
                # Check if a series resistor sits on this net
                peers = ir.nets.get(net, [])
                for pin_ref in peers:
                    peer_des = pin_ref.split(".", 1)[0]
                    if peer_des == comp.designator:
                        continue
                    peer_comp = ir.components.get(peer_des)
                    if peer_comp and peer_des.upper().startswith("R"):
                        res_comp = peer_comp
                        # Follow the other side of the resistor
                        if peer_comp.pcb:
                            for r_net in peer_comp.pcb.pad_nets.values():
                                if r_net != net:
                                    if r_net in gnd_nets:
                                        active_level = "high"
                                    elif r_net in power_nets:
                                        supply_net = r_net
                                        active_level = "low"
                                    else:
                                        drive_net = r_net
                    elif peer_des in mcu_by_des:
                        drive_net = net

        if not drive_net:
            for net in led_nets:
                if net not in gnd_nets and net not in power_nets:
                    drive_net = net

        # Resolve if drive_net connects to an MCU pin
        mcu_des = None
        mcu_pin_num = None
        mcu_pin_name = None
        if drive_net:
            for pin_ref in ir.nets.get(drive_net, []):
                p_des, p_num = pin_ref.split(".", 1)
                if p_des in mcu_by_des:
                    mcu_des = p_des
                    mcu_pin_num = p_num
                    mcu_comp = ir.components[p_des]
                    mcu_pin_name = mcu_comp.pin_names.get(p_num, drive_net)
                    if comp.designator not in mcu_by_des[p_des].controlled_leds:
                        mcu_by_des[p_des].controlled_leds.append(comp.designator)
                    break

        leds.append(
            LedChainIR(
                led_designator=comp.designator,
                color=color,
                resistor_designator=res_comp.designator if res_comp else None,
                resistor_value=res_comp.value if res_comp else None,
                control_type="mcu_gpio" if mcu_des else "power_indicator",
                mcu_designator=mcu_des,
                mcu_pin_number=mcu_pin_num,
                mcu_pin_name=mcu_pin_name,
                drive_net=drive_net,
                active_level=active_level,
                supply_net=supply_net,
                x=px,
                y=py,
            )
        )

    # 2b. Also detect off-board / connector-routed LED drive channels directly on MCU pins!
    # (e.g. main board routes `LED1 / LED2 / LED3` from MCU pins out through header `H6` to a front-panel LED board)
    existing_led_nets = {l.drive_net.upper() for l in leds if l.drive_net}
    existing_led_des = {l.led_designator.upper() for l in leds}
    for mcu_des, mcu_info in sorted(mcu_by_des.items()):
        mcu_comp = ir.components.get(mcu_des)
        if not mcu_comp or not mcu_comp.pcb:
            continue
        for pnum, net_name in sorted(
            mcu_comp.pcb.pad_nets.items(),
            key=lambda kv: (int(kv[0]) if str(kv[0]).isdigit() else 9999, str(kv[0])),
        ):
            if not net_name or net_name in gnd_nets or net_name in power_nets:
                continue
            if not _LED_NET_RE.search(net_name):
                continue
            if net_name.upper() in existing_led_nets or net_name.upper() in existing_led_des:
                continue
            # Extract clean GPIO name from symbol pin name (e.g. `HALL_IN0/.../P0.11` -> `P0.11`)
            raw_pname = mcu_comp.pin_names.get(pnum, "")
            gm = _GPIO_TOKEN_RE.search(raw_pname)
            gpio_name = gm.group(1).upper() if gm else (raw_pname or f"PIN{pnum}")

            # Check if this LED net leaves the board via an external header/connector (H*/J*/CN*/P*) or resistor
            ext_ref = None
            ext_x, ext_y = mcu_comp.pcb.pad_coords.get(pnum, (mcu_comp.pcb.x, mcu_comp.pcb.y))
            for peer_ref in ir.nets.get(net_name, []):
                p_d, p_p = peer_ref.split(".", 1)
                if p_d == mcu_des:
                    continue
                if p_d.upper().startswith(("H", "J", "CN", "P", "TP", "CON")):
                    ext_ref = peer_ref
                    pcomp = ir.components.get(p_d)
                    if pcomp and pcomp.pcb:
                        ext_x, ext_y = pcomp.pcb.pad_coords.get(p_p, (pcomp.pcb.x, pcomp.pcb.y))
                    break

            leds.append(
                LedChainIR(
                    led_designator=net_name,
                    color=_infer_led_color(net_name.upper()),
                    resistor_designator=f"外接引出 {ext_ref}" if ext_ref else "外接飞线",
                    resistor_value=None,
                    control_type="mcu_gpio",
                    mcu_designator=mcu_des,
                    mcu_pin_number=pnum,
                    mcu_pin_name=gpio_name,
                    drive_net=net_name,
                    active_level="low",
                    supply_net=None,
                    x=ext_x,
                    y=ext_y,
                )
            )
            existing_led_nets.add(net_name.upper())
            existing_led_des.add(net_name.upper())
            if net_name not in mcu_info.controlled_leds:
                mcu_info.controlled_leds.append(net_name)

    # 3. Build probeable TestPoints (explicit TP* + key power rails + GND reference + LEDs)
    added_keys: set[tuple[str, str]] = set()
    tp_idx = 1

    def _add_tp(label: str, net_name: str, comp: ComponentIR, pad_num: str | None, role: str) -> None:
        nonlocal tp_idx
        key = (comp.designator, net_name)
        if key in added_keys:
            return
        added_keys.add(key)
        if comp.pcb and pad_num and pad_num in comp.pcb.pad_coords:
            px, py = comp.pcb.pad_coords[pad_num]
        else:
            px = comp.pcb.x if comp.pcb else (comp.sch_x or 0.0)
            py = comp.pcb.y if comp.pcb else (comp.sch_y or 0.0)
        layer = comp.pcb.layer_id if comp.pcb else 1
        test_points.append(
            TestPointIR(
                id=f"TP{tp_idx}",
                label=label,
                net_name=net_name,
                designator=comp.designator,
                pad_number=pad_num,
                expected_voltage=rail_voltage.get(net_name),
                x=px,
                y=py,
                layer_id=layer,
                role=role,
            )
        )
        tp_idx += 1

    # Explicit TP* pads first
    for comp in sorted(ir.components.values(), key=lambda c: c.designator):
        if comp.designator.upper().startswith("TP") and comp.pcb and comp.pcb.pad_nets:
            pnum, net = next(iter(comp.pcb.pad_nets.items()))
            role = "gnd" if net in gnd_nets else ("power" if net in power_nets else "signal")
            _add_tp(f"测试点 {comp.designator} ({net})", net, comp, pnum, role)

    # Ensure at least one GND reference probe point
    if not any(tp.role == "gnd" for tp in test_points):
        for gnet in sorted(gnd_nets):
            for pin_ref in ir.nets.get(gnet, []):
                des, pnum = pin_ref.split(".", 1)
                comp = ir.components.get(des)
                if comp and (des.upper().startswith(("TP", "J", "H", "C")) or comp.pcb):
                    _add_tp(f"参考地 {gnet} ({des}.{pnum})", gnet, comp, pnum, "gnd")
                    break
            if any(tp.role == "gnd" for tp in test_points):
                break

    # Key power rail probe points (prefer regulators / output caps / headers)
    for rail in ir.power_rails:
        if rail.kind != "power":
            continue
        if any(tp.net_name == rail.net_name for tp in test_points):
            continue
        chosen = _pick_best_probe_pin(ir, rail.net_name)
        if chosen:
            comp, pnum = chosen
            v_str = f" {rail.nominal_voltage:g}V" if rail.nominal_voltage is not None else ""
            _add_tp(f"电源轨 {rail.net_name}{v_str} ({comp.designator}.{pnum})", rail.net_name, comp, pnum, "power")

    # LED anode/drive probe points
    for led in leds:
        comp = ir.components.get(led.led_designator)
        if comp and led.drive_net:
            pnum = next((k for k, v in (comp.pcb.pad_nets if comp.pcb else {}).items() if v == led.drive_net), "1")
            _add_tp(f"指示灯 {led.led_designator} ({led.mcu_pin_name or led.drive_net})", led.drive_net, comp, pnum, "led")

    # 4. Compute PCB bounding box (prefer real board outline if present)
    xs: list[float] = []
    ys: list[float] = []
    for poly in (ir.pcb_geometry.get("outlines") or []):
        for pt in poly:
            xs.append(float(pt[0]))
            ys.append(float(pt[1]))
    if not xs:
        xs = [c.pcb.x for c in ir.components.values() if c.pcb is not None]
        ys = [c.pcb.y for c in ir.components.values() if c.pcb is not None]
    if not xs:
        xs = [c.sch_x for c in ir.components.values() if c.sch_x is not None]
        ys = [c.sch_y for c in ir.components.values() if c.sch_y is not None]
    if xs and ys:
        pad_x = max((max(xs) - min(xs)) * 0.15, 20.0)
        pad_y = max((max(ys) - min(ys)) * 0.15, 20.0)
        bounds = {
            "min_x": round(min(xs) - pad_x, 2),
            "max_x": round(max(xs) + pad_x, 2),
            "min_y": round(min(ys) - pad_y, 2),
            "max_y": round(max(ys) + pad_y, 2),
        }
    else:
        bounds = {"min_x": 0.0, "max_x": 100.0, "min_y": 0.0, "max_y": 80.0}

    # 5. Classify board type
    families = {m.family for m in mcus}
    if "stm32" in families:
        board_type = "stm32_board"
    elif "esp32" in families:
        board_type = "esp32_board"
    elif not mcus and regulators:
        board_type = "ldo_power_board"
    else:
        board_type = "mixed_board"

    return DebugTopologyIR(
        board_type=board_type,
        regulators=regulators,
        mcus=mcus,
        leds=leds,
        test_points=test_points,
        board_bounds=bounds,
    )


def _pick_best_probe_pin(ir: BoardIR, net_name: str) -> tuple[ComponentIR, str] | None:
    pins = ir.nets.get(net_name, [])
    scored: list[tuple[int, ComponentIR, str]] = []
    for pin_ref in pins:
        des, pnum = pin_ref.split(".", 1)
        comp = ir.components.get(des)
        if not comp:
            continue
        du = des.upper()
        score = 10
        if du.startswith("TP"):
            score = 100
        elif du.startswith(("J", "P", "H")):
            score = 80
        elif du.startswith("C"):
            score = 60
        elif du.startswith("U"):
            score = 40
        if comp.pcb is not None:
            score += 20
        scored.append((score, comp, pnum))
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1].designator))
    return scored[0][1], scored[0][2]


def _infer_led_color(text: str) -> str:
    if "RED" in text or "红" in text:
        return "red"
    if "BLUE" in text or "蓝" in text:
        return "blue"
    if "YELLOW" in text or "黄" in text:
        return "yellow"
    return "green"


def _parse_spec_voltage(spec: str | None) -> float | None:
    if not spec:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*V", spec, re.IGNORECASE)
    return float(m.group(1)) if m else None


def _extract_voltage(net_name: str) -> float | None:
    up = net_name.strip().upper()
    sign = -1.0 if up.startswith("-") or up.startswith("NEG") or re.search(r"_-?\d", up) and "- " in up else 1.0
    if up.startswith("-") or up.startswith("NEG"):
        sign = -1.0
    for pattern, parser in _POWER_VOLTAGE_PATTERNS:
        match = pattern.search(net_name)
        if match:
            try:
                return sign * parser(match)
            except ValueError:
                continue
    if net_name.upper() in {"VBUS", "USB_5V"}:
        return 5.0
    return None


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s and s != "-" else None


def _extract_poly_points(raw_path: list[Any]) -> list[list[float]]:
    """Extract numeric (x, y) vertices from EasyEDA Pro POLY path (`[x0,y0,'L',x1,y1,'ARC',sweep,x2,y2,...]`)."""
    pts: list[list[float]] = []
    i = 0
    n = len(raw_path)
    while i < n:
        cur = raw_path[i]
        if isinstance(cur, str):
            cmd = cur.strip().upper()
            if cmd == "ARC":
                # EasyEDA Pro ARC format: ['ARC', sweep_angle_deg, endX, endY]
                if i + 3 < n and isinstance(raw_path[i + 2], (int, float)) and isinstance(raw_path[i + 3], (int, float)):
                    pts.append([round(float(raw_path[i + 2]), 2), round(float(raw_path[i + 3]), 2)])
                    i += 4
                    continue
                i += 1
                continue
            if cmd in ("CARC", "R"):
                # Center-arc or radius token: skip non-endpoint parameters safely
                if i + 3 < n and isinstance(raw_path[i + 2], (int, float)) and isinstance(raw_path[i + 3], (int, float)):
                    pts.append([round(float(raw_path[i + 2]), 2), round(float(raw_path[i + 3]), 2)])
                    i += 4
                    continue
                i += 1
                continue
            i += 1
            continue
        if isinstance(cur, (int, float)) and i + 1 < n and isinstance(raw_path[i + 1], (int, float)):
            pts.append([round(float(cur), 2), round(float(raw_path[i + 1]), 2)])
            i += 2
        else:
            i += 1
    return pts


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None
