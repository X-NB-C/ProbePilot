"""Universal PDF schematic & vendor dev-board folder parser -> `BoardIR`.

Allows ProbePilot to debug ANY third-party development board (STM32, ESP32, CH32,
power boards, etc.) that has only vendor PDF schematics and example code, with no
EasyEDA Pro `.eprj3` / `.epro` project required.
"""

from __future__ import annotations

import base64
import math
import re
import zipfile
from pathlib import Path
from typing import Any

from probepilot.eda.models import (
    BoardIR,
    ComponentIR,
    DebugTopologyIR,
    LedChainIR,
    McuInfoIR,
    PcbPlacementIR,
    PowerRailIR,
    RegulatorIR,
    TestPointIR,
)

# --- Universal hardware recognition patterns (no vendor-specific hardcoding) ---
_MCU_PART_RE = re.compile(
    r"(?<![A-Z0-9])(STM32[FGHLMUW]\d[0-9A-Z]{2,8}|GD32[A-Z0-9]{4,10}|ESP32(?:-[A-Z0-9]+)?|"
    r"CH32[A-Z0-9]{4,10}|RP2040|NRF52\d{3}|ATMEGA\d+[A-Z0-9]*)(?![A-Z0-9])",
    re.IGNORECASE,
)
_REGULATOR_PATTERNS: list[tuple[re.Pattern[str], str, float | None]] = [
    (re.compile(r"(?<![A-Z0-9])(AMS1117|LM1117|AZ1117|LD1117)[-\s]?3\.?3(?![A-Z0-9])", re.IGNORECASE), "ldo", 3.3),
    (re.compile(r"(?<![A-Z0-9])(AMS1117|LM1117|AZ1117)[-\s]?5\.?0?(?![A-Z0-9])", re.IGNORECASE), "ldo", 5.0),
    (re.compile(r"(?<![A-Z0-9])(ME6211|RT9013|XC6206|AP2112|SPX3819|HT7333|TLV755)[A-Z0-9-]*(?![A-Z0-9])", re.IGNORECASE), "ldo", 3.3),
    (re.compile(r"(?<![A-Z0-9])(MP1584|MP2315|TPS54\d+|LM2596|SY8089|SY8303|XL4015)[A-Z0-9-]*(?![A-Z0-9])", re.IGNORECASE), "buck", None),
]
_PERIPHERAL_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    ("ethernet", "百兆以太网 (ETH RMII)", re.compile(r"(?<![A-Z0-9])(LAN8720[A-Z0-9-]*|DP83848[A-Z0-9-]*|W5500|YT8512|HR601680|HR911105A|RJ45)(?![A-Z0-9])", re.IGNORECASE)),
    ("can", "CAN / CAN-FD 总线", re.compile(r"(?<![A-Z0-9])(TJA1042[A-Z0-9/-]*|TJA1051[A-Z0-9/-]*|TJA1050|SN65HVD230|CANFD|FDCAN)(?![A-Z0-9])", re.IGNORECASE)),
    ("rs485", "RS-485 工业总线", re.compile(r"(?<![A-Z0-9])(MAX13487[A-Z0-9+-]*|SP3485[A-Z0-9-]*|MAX485[A-Z0-9-]*|MAX3485)(?![A-Z0-9])", re.IGNORECASE)),
    ("rs232", "RS-232 串口", re.compile(r"(?<![A-Z0-9])(MAX3232[A-Z0-9-]*|SP3232[A-Z0-9-]*|MAX232)(?![A-Z0-9])", re.IGNORECASE)),
    ("wifi", "WiFi / 无线模组", re.compile(r"(?<![A-Z0-9])(ESP-?12[EF]?|ESP8266[A-Z0-9]*|ESP32-?WROOM|NRF24L01)(?![A-Z0-9])", re.IGNORECASE)),
    ("flash", "QSPI / SPI NOR-Flash", re.compile(r"(?<![A-Z0-9])(W25Q\d+[A-Z0-9]*|GD25Q\d+|QSPI[-_ ]?NOR|QSPI[-_ ]?CLK)(?![A-Z0-9])", re.IGNORECASE)),
    ("sdcard", "TF / SD 卡存储", re.compile(r"(?<![A-Z0-9])(SDMMC|TF-\d+[A-Z0-9-]*|SD[-_ ]?CARD|CARD1)(?![A-Z0-9])", re.IGNORECASE)),
    ("eeprom", "I2C EEPROM", re.compile(r"(?<![A-Z0-9])(AT24C\d+|BL24C\d+|24C02|24C04|24C64)(?![A-Z0-9])", re.IGNORECASE)),
    ("camera", "DCMI 摄像头接口", re.compile(r"(DCMI_VSYNC|DCMI_PCLK|OV2640|OV5640|FPC0\.5-18P)", re.IGNORECASE)),
    ("lcd", "SPI / RGB 液晶屏接口", re.compile(r"(SPI\d?_MOSI|SPI\d?_DC|SPI\s*LCD|ST7789|ILI9341|HC-FPC-0\.5-10P)", re.IGNORECASE)),
    ("usb", "USB Host / Slave 接口", re.compile(r"(USBSLAVE|USBHost|USB_DP|USBU-DP|CH340[A-Z]?|CP2102)", re.IGNORECASE)),
]
_DESIGNATOR_RE = re.compile(r"^(U|IC|R|C|L|D|LED|Q|J|CN|P|SW|KEY|K|X|Y|F|FB|BAT|HR|CARD|FPC|ESP|USB|RJ)\d+(?:\.\d+)?$", re.IGNORECASE)
_GPIO_LED_NET_RE = re.compile(r"\b(P[A-I]\d{1,2})[-_ ]?(LED\d*)\b", re.IGNORECASE)
_ESP_LED_NET_RE = re.compile(r"\b(GPIO\d{1,2})[-_ ]?(LED\d*)\b", re.IGNORECASE)
_HAL_LED_WRITE_RE = re.compile(
    r"HAL_GPIO_WritePin\s*\(\s*GPIO([A-I])\s*,\s*GPIO_PIN_(\d{1,2})\s*,\s*GPIO_PIN_(RESET|SET)\s*\)",
    re.IGNORECASE,
)


def _require_fitz() -> Any:
    try:
        import fitz  # type: ignore

        return fitz
    except ImportError as exc:
        raise RuntimeError(
            "解析 PDF 原理图需要 PyMuPDF (`fitz`)，请运行 `pip install pymupdf` 后重试。"
        ) from exc


def discover_schematic_pdf(path: str | Path) -> Path | None:
    """Locate the primary vector schematic PDF inside a vendor folder (or return `path` if it is a `.pdf`)."""
    p = Path(path).resolve()
    if p.is_file() and p.suffix.lower() == ".pdf":
        return p
    if not p.is_dir():
        return None

    fitz = _require_fitz()
    candidates: list[tuple[int, str, Path]] = []
    # Scan top-level and immediate subdirectories (skip huge datasheet folders unless no top-level match)
    pdf_files: list[Path] = []
    for f in p.iterdir():
        if f.is_file() and f.suffix.lower() == ".pdf":
            pdf_files.append(f)
    for sub in p.iterdir():
        if sub.is_dir() and not sub.name.startswith("."):
            for f in sub.iterdir():
                if f.is_file() and f.suffix.lower() == ".pdf":
                    pdf_files.append(f)

    for pdf_path in pdf_files:
        low = pdf_path.name.lower()
        score = 0
        if any(k in low for k in ("sch", "schematic", "原理图", "电路图")):
            score += 60
        if any(k in low for k in ("数据手册", "datasheet", "参考手册", "入门书", "技术", "协议", "驱动")):
            score -= 80
        try:
            doc = fitz.open(str(pdf_path))
            page_cnt = len(doc)
            if page_cnt == 0 or page_cnt > 25:
                doc.close()
                continue
            sample_text = "\n".join(doc[i].get_text("text")[:4000] for i in range(min(page_cnt, 4)))
            doc.close()
        except Exception:
            continue

        # Check schematic density signals
        hits = sum(
            1
            for tok in ("GND", "VCC", "3V3", "NRST", "SWD", "U1", "R1", "C1", "LED", "AMS1117", "STM32", "ESP")
            if tok in sample_text.upper()
        )
        score += hits * 6
        if hits < 3 and score < 40:
            continue
        # Prefer newer revision string (e.g. V76 > V71) as tiebreaker
        candidates.append((score, pdf_path.name, pdf_path))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def _scan_sibling_firmware_hints(root_dir: Path) -> dict[str, Any]:
    """Scan vendor folder / example ZIPs for LED GPIO pin definitions and ready-to-flash `.hex`/`.bin` files."""
    hints: dict[str, Any] = {"led_gpios": [], "firmware_files": []}
    if not root_dir.is_dir():
        return hints

    seen_pins: set[str] = set()
    # 1. Discover loose .hex / .bin firmware files in folder (skip .venv / build junk)
    for fw_ext in ("*.hex", "*.bin"):
        for f in sorted(root_dir.rglob(fw_ext)):
            parts_low = [pt.lower() for pt in f.relative_to(root_dir).parts]
            if any(skip in parts_low for skip in (".venv", "venv", "node_modules", "__pycache__")):
                continue
            if len(parts_low) <= 3 and len(hints["firmware_files"]) < 16:
                hints["firmware_files"].append(
                    {
                        "path": str(f),
                        "archive": None,
                        "archive_name": f.parent.name + "/" + f.name if f.parent != root_dir else f.name,
                        "member": None,
                        "kind": f.suffix.lstrip(".").lower(),
                    }
                )

    zip_candidates: list[Path] = []
    for f in root_dir.rglob("*.zip"):
        if len(f.relative_to(root_dir).parts) <= 3:
            zip_candidates.append(f)
    # Prioritize LED / basic test zips first
    zip_candidates.sort(key=lambda z: (0 if any(k in z.name.lower() for k in ("led", "blink", "基础")) else 1, z.name))

    for zp in zip_candidates[:18]:
        try:
            with zipfile.ZipFile(zp) as zf:
                for name in zf.namelist():
                    low = name.lower()
                    if low.endswith((".hex", ".bin")) and len(hints["firmware_files"]) < 12:
                        hints["firmware_files"].append(
                            {
                                "archive": str(zp),
                                "archive_name": zp.name,
                                "member": name,
                                "kind": "hex" if low.endswith(".hex") else "bin",
                            }
                        )
                    if (low.endswith(("led.c", "led.h", "main.c")) or "led" in low) and low.endswith((".c", ".h")):
                        try:
                            raw = zf.read(name).decode("gbk", errors="ignore")
                        except Exception:
                            continue
                        for m in _HAL_LED_WRITE_RE.finditer(raw):
                            port, pin_num, state = m.group(1).upper(), m.group(2), m.group(3).upper()
                            pin_name = f"P{port}{pin_num}"
                            if pin_name in seen_pins:
                                continue
                            # In LED_Init(), writing GPIO_PIN_SET turns off an active-low LED; writing RESET in loop turns it on
                            is_init_file = low.endswith("led.c")
                            active_level = "low" if (is_init_file and state == "SET") or (not is_init_file and state == "RESET") else "high"
                            seen_pins.add(pin_name)
                            hints["led_gpios"].append(
                                {
                                    "pin": pin_name,
                                    "active_level": active_level,
                                    "source": f"{zp.name}::{Path(name).name}",
                                }
                            )
        except Exception:
            continue
    return hints


def _dist2(a: tuple[float, float], b: tuple[float, float]) -> float:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2


def parse_pdf_board(path: str | Path) -> BoardIR:
    """Parse a PDF schematic (or vendor dev-board folder) into a full `BoardIR` with page renders & highlight boxes."""
    fitz = _require_fitz()
    raw_path = Path(path).resolve()
    root_dir = raw_path if raw_path.is_dir() else raw_path.parent
    pdf_path = discover_schematic_pdf(raw_path)
    if pdf_path is None:
        raise FileNotFoundError(f"在 {raw_path} 中未找到可解析的原理图 PDF 文件。")

    doc = fitz.open(str(pdf_path))
    if len(doc) == 0:
        doc.close()
        raise ValueError(f"PDF 文件为空: {pdf_path}")

    # Normalize every page to a 1000-unit X width and proportional Y (origin bottom-left for BoardIR compatibility!)
    pages_meta: list[dict[str, Any]] = []
    # All words across all pages: {page, text, cx, cy, x0, y0, x1, y1} in top-left normalized [0..1000] coords
    all_words: list[dict[str, Any]] = []
    page_texts: list[str] = []

    for p_idx in range(len(doc)):
        page = doc[p_idx]
        rect = page.rect
        pw = max(float(rect.width), 1.0)
        ph = max(float(rect.height), 1.0)

        # Render crisp PNG (~1500px wide) for interactive schematic canvas
        zoom = min(2.2, max(1.2, 1500.0 / pw))
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")

        txt = page.get_text("text") or ""
        page_texts.append(txt)

        # Extract word bounding boxes normalized to 0..1000 width, 0..(1000*ph/pw) height (origin top-left)
        norm_h = 1000.0 * (ph / pw)
        for w in page.get_text("words"):
            wx0, wy0, wx1, wy1, word = w[0], w[1], w[2], w[3], str(w[4]).strip()
            if not word:
                continue
            nx0 = (wx0 / pw) * 1000.0
            nx1 = (wx1 / pw) * 1000.0
            ny0 = (wy0 / ph) * norm_h
            ny1 = (wy1 / ph) * norm_h
            all_words.append(
                {
                    "page": p_idx,
                    "text": word,
                    "cx": (nx0 + nx1) / 2.0,
                    "cy": (ny0 + ny1) / 2.0,
                    "x0": nx0,
                    "y0": ny0,
                    "x1": nx1,
                    "y1": ny1,
                    "norm_h": norm_h,
                }
            )

        # Detect major module keywords on this page for clean page tab title
        page_tags: list[str] = []
        upper_txt = txt.upper()
        if any(k in upper_txt for k in ("NRST", "BOOT0", "VCAP", "SWD", "PA13")):
            page_tags.append("MCU/供电")
        for _k, label, pat in _PERIPHERAL_RULES:
            if pat.search(txt):
                short = label.split(" ")[0]
                if short not in page_tags:
                    page_tags.append(short)
        if re.search(r"\bLED\d+\b", upper_txt) and "LED" not in page_tags:
            page_tags.append("LED")
        page_title = f"第{p_idx + 1}页: " + (" / ".join(page_tags[:4]) if page_tags else "原理图")
        pages_meta.append(
            {
                "page": p_idx,
                "title": page_title,
                "width": round(1000.0, 1),
                "height": round(norm_h, 1),
                "data_url": f"data:image/png;base64,{b64}",
            }
        )

    doc.close()

    full_text = "\n".join(page_texts)
    context_hint_text = f"{root_dir.name} {pdf_path.stem}\n{full_text}"
    fw_hints = _scan_sibling_firmware_hints(root_dir)

    project_name = root_dir.name if raw_path.is_dir() else pdf_path.stem
    ir = BoardIR(
        project_name=project_name,
        project_root=str(root_dir),
        eprj3_file=str(pdf_path),
        description=f"从第三方开发板资料 / PDF 原理图 ({pdf_path.name}, 共 {len(pages_meta)} 页) 自动解析",
        schematic_files=[str(pdf_path)],
        pcb_files=[],
    )

    # Helper to convert normalized top-left PDF coord -> BoardIR bottom-left (x, y) & store highlight bbox
    pdf_highlights: dict[str, dict[str, Any]] = {}

    def _record_highlight(key: str, w: dict[str, Any], pad_x: float = 24.0, pad_y: float = 18.0) -> tuple[float, float]:
        norm_h = w["norm_h"]
        # BoardIR y is bottom-up, while PDF page canvas y is top-down -> store top-down in pdf_highlights, bottom-up in PcbPlacementIR
        if key not in pdf_highlights:
            pdf_highlights[key] = {
                "page": w["page"],
                "cx": round(w["cx"], 1),
                "cy": round(w["cy"], 1),
                "x0": round(max(0.0, w["x0"] - pad_x), 1),
                "y0": round(max(0.0, w["y0"] - pad_y), 1),
                "x1": round(min(1000.0, w["x1"] + pad_x), 1),
                "y1": round(min(norm_h, w["y1"] + pad_y), 1),
            }
        return round(w["cx"], 1), round(norm_h - w["cy"], 1)

    def _find_word(pattern: str | re.Pattern[str], page: int | None = None) -> dict[str, Any] | None:
        for w in all_words:
            if page is not None and w["page"] != page:
                continue
            if isinstance(pattern, str):
                if w["text"].upper() == pattern.upper():
                    return w
            elif pattern.search(w["text"]):
                return w
        return None

    def _find_nearest_designator(anchor: dict[str, Any], prefixes: tuple[str, ...], max_dist: float = 160.0) -> dict[str, Any] | None:
        best: tuple[float, dict[str, Any]] | None = None
        for w in all_words:
            if w["page"] != anchor["page"]:
                continue
            txt = w["text"].strip()
            if not _DESIGNATOR_RE.match(txt):
                continue
            up = txt.upper()
            if not any(up.startswith(p) and (len(up) > len(p) and up[len(p)].isdigit()) for p in prefixes):
                continue
            d2 = _dist2((w["cx"], w["cy"]), (anchor["cx"], anchor["cy"]))
            if d2 <= max_dist * max_dist and (best is None or d2 < best[0]):
                best = (d2, w)
        return best[1] if best else None

    def _add_comp(
        designator: str,
        value: str,
        mpn: str,
        word_anchor: dict[str, Any],
        pad_nets: dict[str, str],
        desc: str = "",
        pad_x: float = 36.0,
        pad_y: float = 28.0,
    ) -> ComponentIR:
        base_des = designator.split(".")[0].upper()
        bx, by = _record_highlight(base_des, word_anchor, pad_x=pad_x, pad_y=pad_y)
        if base_des in ir.components:
            comp = ir.components[base_des]
            comp.pcb.pad_nets.update(pad_nets)  # type: ignore[union-attr]
            for pnum in pad_nets:
                comp.pcb.pad_coords.setdefault(pnum, (bx, by))  # type: ignore[union-attr]
        else:
            comp = ComponentIR(
                designator=base_des,
                value=value,
                manufacturer_part=mpn,
                description=desc,
                sch_x=bx,
                sch_y=by,
                pcb=PcbPlacementIR(
                    pcb_file=f"pdf_page_{word_anchor['page'] + 1}",
                    pcb_id=f"pdf_{base_des}",
                    x=bx,
                    y=by,
                    angle=0.0,
                    layer_id=word_anchor["page"] + 1,  # Stores 1-based PDF page index!
                    pad_nets=dict(pad_nets),
                    pad_coords={pnum: (bx, by) for pnum in pad_nets},
                ),
            )
            ir.components[base_des] = comp
        for pnum, net in pad_nets.items():
            pin_ref = f"{base_des}.{pnum}"
            if pin_ref not in ir.nets.setdefault(net, []):
                ir.nets[net].append(pin_ref)
        return comp

    # --- 1. Detect Primary MCU(s) ---
    mcus: list[McuInfoIR] = []
    mcu_matches = sorted(
        dict.fromkeys(m.group(1).upper() for m in _MCU_PART_RE.finditer(context_hint_text)),
        key=lambda s: -len(s),
    )
    # Prefer STM32/GD32/CH32/RP2040/ESP32 as primary host MCU over secondary WiFi ESP8266
    primary_mcu_part = None
    for cand in mcu_matches:
        if any(cand.startswith(p) for p in ("STM32", "GD32", "CH32", "RP2040", "NRF52")):
            primary_mcu_part = cand
            break
    if primary_mcu_part is None and mcu_matches:
        primary_mcu_part = mcu_matches[0]

    # Locate MCU on schematic (by part text, or by U1.2 / U1 / NRST + BOOT0 anchor)
    mcu_word = (
        (_find_word(re.compile(re.escape(primary_mcu_part), re.IGNORECASE)) if primary_mcu_part else None)
        or _find_word("U1.2")
        or _find_word("U1")
        or _find_word("NRST")
        or all_words[0]
    )
    mcu_des_word = _find_nearest_designator(mcu_word, ("U", "IC"), max_dist=260.0) or mcu_word
    mcu_des = mcu_des_word["text"].split(".")[0].upper() if _DESIGNATOR_RE.match(mcu_des_word["text"]) else "U1"

    debug_pins: dict[str, str] = {}
    if re.search(r"\b(PA13|SWDIO|PA13_TMS)\b", full_text, re.IGNORECASE):
        debug_pins["SWDIO"] = "PA13"
    if re.search(r"\b(PA14|SWCLK|PA14_TCK)\b", full_text, re.IGNORECASE):
        debug_pins["SWCLK"] = "PA14"
    if re.search(r"\bNRST\b", full_text, re.IGNORECASE):
        debug_pins["NRST"] = "NRST"
    if re.search(r"\b(PA9_U1_TX|USART1_TX|U1_TX)\b", full_text, re.IGNORECASE):
        debug_pins["UART_TX"] = "PA9"
    if re.search(r"\b(PA10_U1_RX|USART1_RX|U1_RX)\b", full_text, re.IGNORECASE):
        debug_pins["UART_RX"] = "PA10"

    if primary_mcu_part:
        fam = "stm32" if any(primary_mcu_part.startswith(p) for p in ("STM32", "GD32", "APM32")) else (
            "esp32" if primary_mcu_part.startswith("ESP") else ("ch32" if primary_mcu_part.startswith("CH32") else "generic")
        )
        iface = "swd" if ("SWDIO" in debug_pins or fam in ("stm32", "ch32")) else "uart_usb"
        mcu_pad_nets = {"VDD": "VCC_3V3", "GND": "GND"}
        for k, v in debug_pins.items():
            mcu_pad_nets[v] = k
        mcu_comp = _add_comp(
            mcu_des,
            primary_mcu_part,
            primary_mcu_part,
            mcu_word,
            mcu_pad_nets,
            desc="主控 MCU (PDF 原理图自动识别)",
            pad_x=95.0,
            pad_y=90.0,
        )
        mcus.append(
            McuInfoIR(
                designator=mcu_comp.designator,
                part=primary_mcu_part,
                family=fam,
                interface=iface,
                vdd_nets=["VCC_3V3"],
                debug_pins=debug_pins,
                x=mcu_comp.pcb.x if mcu_comp.pcb else None,
                y=mcu_comp.pcb.y if mcu_comp.pcb else None,
            )
        )

    # Also detect dedicated SWD / Debug header (e.g. U9 10P header near PA13_TMS / PA14_TCK)
    swd_anchor = _find_word(re.compile(r"SWD|PA13_TMS|SWDIO", re.IGNORECASE))
    if swd_anchor:
        swd_hdr = _find_nearest_designator(swd_anchor, ("U", "J", "CN", "P"), max_dist=130.0)
        if swd_hdr and swd_hdr["text"].split(".")[0].upper() != mcu_des:
            _add_comp(
                swd_hdr["text"],
                "SWD & UART Debug Header",
                "SWD_HEADER",
                swd_hdr,
                {"1": "VCC_3V3", "2": "PA13_SWDIO", "3": "PA14_SWCLK", "4": "GND", "5": "NRST", "6": "+5V"},
                desc="SWD 烧录与调试串口排针",
                pad_x=52.0,
                pad_y=45.0,
            )

    # --- 2. Detect Voltage Regulators & Power Rails ---
    regulators: list[RegulatorIR] = []
    power_rails: list[PowerRailIR] = []
    test_points: list[TestPointIR] = []
    seen_rails: set[str] = set()

    def _register_rail(net_name: str, kind: str, voltage: float | None, tp_des: str, tp_pad: str, anchor: dict[str, Any], label: str) -> None:
        bx, by = _record_highlight(net_name, anchor, pad_x=42.0, pad_y=32.0)
        if net_name not in seen_rails:
            seen_rails.add(net_name)
            power_rails.append(PowerRailIR(net_name=net_name, kind=kind, nominal_voltage=voltage, connected_components=[tp_des]))
        if kind == "power" or (kind == "ground" and not any(tp.role == "gnd" for tp in test_points)):
            test_points.append(
                TestPointIR(
                    id=f"TP_{len(test_points) + 1:02d}",
                    label=label,
                    net_name=net_name,
                    designator=tp_des,
                    pad_number=tp_pad,
                    expected_voltage=voltage,
                    x=bx,
                    y=by,
                    layer_id=anchor["page"] + 1,
                    role="gnd" if kind == "ground" else "power",
                )
            )

    # Ground anchor (prefer near regulator or MCU)
    gnd_anchor = _find_word("GND", page=mcu_word["page"]) or _find_word("GND") or all_words[0]
    _register_rail("GND", "ground", 0.0, mcu_des, "GND", gnd_anchor, "板卡参考地 (GND)")

    # Detect regulators
    for reg_re, reg_kind, default_vout in _REGULATOR_PATTERNS:
        for w in all_words:
            m = reg_re.search(w["text"])
            if not m:
                continue
            part_str = m.group(0).upper()
            des_w = _find_nearest_designator(w, ("U", "IC"), max_dist=110.0)
            reg_des = des_w["text"].split(".")[0].upper() if des_w else f"U_REG{len(regulators) + 1}"
            if any(r.designator == reg_des for r in regulators):
                continue
            vout = default_vout or (3.3 if "3.3" in part_str or "33" in part_str else 5.0)
            vout_net = "VCC_3V3" if abs(vout - 3.3) < 0.2 else f"{vout:g}V"
            reg_comp = _add_comp(
                reg_des,
                part_str,
                part_str,
                des_w or w,
                {"1": "GND", "2": vout_net, "3": "+5V"},
                desc=f"板载稳压芯片 ({reg_kind.upper()} -> {vout:g}V)",
                pad_x=58.0,
                pad_y=45.0,
            )
            regulators.append(
                RegulatorIR(
                    designator=reg_comp.designator,
                    part=part_str,
                    kind=reg_kind,
                    vin_net="+5V",
                    vout_net=vout_net,
                    gnd_net="GND",
                    expected_vout=vout,
                    max_ripple_mv=40.0 if reg_kind == "ldo" else 60.0,
                    probe_component=reg_comp.designator,
                    x=reg_comp.pcb.x if reg_comp.pcb else None,
                    y=reg_comp.pcb.y if reg_comp.pcb else None,
                )
            )
            _register_rail(vout_net, "power", vout, reg_comp.designator, "2", des_w or w, f"{reg_comp.designator} 输出 {vout:g}V ({vout_net})")
            # Also register +5V input on pin 3 of the regulator
            _register_rail("+5V", "power", 5.0, reg_comp.designator, "3", des_w or w, f"{reg_comp.designator} 输入 +5V")

    # Detect VCAP (STM32H7/F4/F7 internal 1.2V core LDO capacitor — critical hardware bring-up test point!)
    vcap_anchor = _find_word(re.compile(r"^VCAP(_?[12])?$", re.IGNORECASE))
    if vcap_anchor:
        c_near = _find_nearest_designator(vcap_anchor, ("C",), max_dist=110.0)
        c_des = c_near["text"].split(".")[0].upper() if c_near else "C_VCAP"
        _add_comp(
            c_des,
            "2.2uF",
            "2.2uF VCAP",
            c_near or vcap_anchor,
            {"1": "VCAP_1V2", "2": "GND"},
            desc="STM32 内核 VCAP 稳压滤波电容 (正常约 1.2V)",
            pad_x=45.0,
            pad_y=36.0,
        )
        _register_rail("VCAP_1V2", "power", 1.2, c_des, "1", c_near or vcap_anchor, f"{c_des} 内核核心电压 VCAP (1.2V)")

    # Fallback +5V / 3V3 rails if board had no recognized regulator text
    if "+5V" not in seen_rails:
        w5 = _find_word(re.compile(r"^(\+?5V|VBUS)$", re.IGNORECASE))
        if w5:
            _register_rail("+5V", "power", 5.0, mcu_des, "5V", w5, "+5V / VBUS 输入供电")
    if "VCC_3V3" not in seen_rails:
        w33 = _find_word(re.compile(r"^(3V3|3V3_VDD|\+3\.3V|VDD3V3)$", re.IGNORECASE))
        if w33:
            _register_rail("VCC_3V3", "power", 3.3, mcu_des, "VDD", w33, "3.3V 主供电轨")

    # --- 3. Detect LEDs (MCU GPIO-Controlled LEDs vs Power Indicator LEDs) ---
    leds: list[LedChainIR] = []
    seen_leds: set[str] = set()
    fw_led_map = {h["pin"].upper(): h for h in fw_hints.get("led_gpios", [])}

    # First match explicit GPIO+LED net labels like PE9_LED1, PE10_LED2, PC13_LED, GPIO2_LED
    for w in all_words:
        m = _GPIO_LED_NET_RE.search(w["text"]) or _ESP_LED_NET_RE.search(w["text"])
        if not m:
            continue
        pin_name = m.group(1).upper()
        led_des = m.group(2).upper()
        if led_des == "LED":
            near_led = _find_nearest_designator(w, ("LED", "D"), max_dist=140.0)
            led_des = near_led["text"].upper() if near_led else f"LED_{pin_name}"
        if led_des in seen_leds:
            continue
        seen_leds.add(led_des)
        led_anchor = _find_word(led_des, page=w["page"]) or w
        r_near = _find_nearest_designator(led_anchor, ("R",), max_dist=110.0)
        r_des = r_near["text"].upper() if r_near else None
        # Check active level: if firmware hint exists use it, else if VCC is right beside LED it's active-low!
        if pin_name in fw_led_map:
            active_lvl = fw_led_map[pin_name]["active_level"]
        else:
            has_vcc_near = any(
                ww["page"] == led_anchor["page"]
                and ww["text"].upper() in ("VCC", "3V3", "3V3_VDD", "+3V3")
                and _dist2((ww["cx"], ww["cy"]), (led_anchor["cx"], led_anchor["cy"])) < 140**2
                for ww in all_words
            )
            active_lvl = "low" if has_vcc_near else "high"
        led_comp = _add_comp(
            led_des,
            "LED",
            "LED_0603",
            led_anchor,
            {"1": "VCC_3V3" if active_lvl == "low" else w["text"], "2": w["text"] if active_lvl == "low" else "GND"},
            desc=f"MCU 受控指示灯 ({pin_name}, {'低电平亮' if active_lvl == 'low' else '高电平亮'})",
            pad_x=52.0,
            pad_y=36.0,
        )
        leds.append(
            LedChainIR(
                led_designator=led_comp.designator,
                color="red" if led_des.endswith("1") else "green",
                resistor_designator=r_des,
                resistor_value="1k",
                control_type="mcu_gpio",
                mcu_designator=mcus[0].designator if mcus else None,
                mcu_pin_name=pin_name,
                drive_net=w["text"],
                active_level=active_lvl,
                supply_net="VCC_3V3",
                x=led_comp.pcb.x if led_comp.pcb else None,
                y=led_comp.pcb.y if led_comp.pcb else None,
            )
        )
        if mcus:
            mcus[0].controlled_leds.append(led_comp.designator)

    # Also detect remaining LED designators (e.g. LED3 power indicator)
    for w in all_words:
        if re.fullmatch(r"LED\d+", w["text"], re.IGNORECASE):
            led_des = w["text"].upper()
            if led_des in seen_leds:
                continue
            seen_leds.add(led_des)
            r_near = _find_nearest_designator(w, ("R",), max_dist=110.0)
            led_comp = _add_comp(
                led_des,
                "PWR_LED",
                "LED_0603",
                w,
                {"1": "VCC_3V3", "2": "GND"},
                desc="上电常亮电源指示灯",
                pad_x=52.0,
                pad_y=36.0,
            )
            leds.append(
                LedChainIR(
                    led_designator=led_comp.designator,
                    color="green",
                    resistor_designator=r_near["text"].upper() if r_near else None,
                    resistor_value="1k",
                    control_type="power_indicator",
                    supply_net="VCC_3V3",
                    x=led_comp.pcb.x if led_comp.pcb else None,
                    y=led_comp.pcb.y if led_comp.pcb else None,
                )
            )

    # --- 4. Detect Onboard Peripheral Modules (Ethernet, CAN-FD, RS485, RS232, WiFi, Flash, SD, EEPROM, Camera, LCD, USB) ---
    pdf_modules: list[dict[str, Any]] = []
    for mod_key, mod_title, pat in _PERIPHERAL_RULES:
        matched_chips: list[str] = []
        first_anchor: dict[str, Any] | None = None
        for w in all_words:
            m = pat.search(w["text"])
            if not m:
                continue
            if first_anchor is None:
                first_anchor = w
            chip_txt = m.group(0)
            des_w = _find_nearest_designator(w, ("U", "IC", "HR", "CARD", "FPC", "ESP", "RJ", "USB"), max_dist=120.0)
            if des_w:
                d_name = des_w["text"].split(".")[0].upper()
                if d_name != mcu_des:
                    _add_comp(
                        d_name,
                        chip_txt,
                        chip_txt,
                        des_w,
                        {"VCC": "VCC_3V3", "GND": "GND"},
                        desc=mod_title,
                        pad_x=64.0,
                        pad_y=48.0,
                    )
                    lbl = f"{d_name} ({chip_txt})"
                    if lbl not in matched_chips:
                        matched_chips.append(lbl)
            elif chip_txt not in matched_chips:
                matched_chips.append(chip_txt)
        if first_anchor is not None:
            pdf_modules.append(
                {
                    "key": mod_key,
                    "title": mod_title,
                    "page": first_anchor["page"],
                    "chips": matched_chips[:4],
                }
            )

    # Determine board_type
    board_type = "mixed_board"
    if mcus:
        if mcus[0].family == "stm32":
            board_type = "stm32_board"
        elif mcus[0].family == "esp32":
            board_type = "esp32_board"
    elif regulators:
        board_type = "ldo_power_board"

    max_h = max((p["height"] for p in pages_meta), default=700.0)
    ir.power_rails = power_rails
    ir.topology = DebugTopologyIR(
        board_type=board_type,
        regulators=regulators,
        mcus=mcus,
        leds=leds,
        test_points=test_points,
        board_bounds={"min_x": 0.0, "max_x": 1000.0, "min_y": 0.0, "max_y": round(max_h, 1)},
    )
    ir.pcb_geometry = {
        "source_kind": "pdf_schematic",
        "pdf_file": str(pdf_path),
        "pdf_name": pdf_path.name,
        "pdf_pages": pages_meta,
        "pdf_highlights": pdf_highlights,
        "pdf_modules": pdf_modules,
        "firmware_hints": fw_hints,
        "outlines": [],
        "tracks": [],
        "vias": [],
        "comp_sizes": {},
    }
    return ir
