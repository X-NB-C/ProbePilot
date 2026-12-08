"""Build and validate the official EasyEDA Pro `.eext` bridge package for ProbePilot.

Zero external dependencies: generates a clean 128x128 PNG logo, validates `extension.json`
and the IIFE `edaEsbuildExportName` entry bundle, and packs `extension/dist/probepilot-bridge.eext`.
"""

from __future__ import annotations

import json
import re
import struct
import zipfile
import zlib
from pathlib import Path


def _write_png_rgba(path: Path, width: int, height: int, pixels: bytearray) -> None:
    """Write an uncompressed-filter RGBA PNG using Python stdlib only."""
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)  # Filter type 0 (None)
        raw.extend(pixels[y * stride : (y + 1) * stride])

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + _chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def generate_logo_png(out_path: Path) -> None:
    """Generate a crisp 128x128 ProbePilot extension icon (cyan/green PCB + red/blue probe tips)."""
    w, h = 128, 128
    buf = bytearray(w * h * 4)
    for y in range(h):
        for x in range(w):
            # Rounded square mask
            dx = max(0, abs(x - 63.5) - 42)
            dy = max(0, abs(y - 63.5) - 42)
            dist = (dx * dx + dy * dy) ** 0.5
            idx = (y * w + x) * 4
            if dist > 20:
                buf[idx : idx + 4] = bytes((0, 0, 0, 0))
                continue
            # Dark emerald/navy PCB gradient background
            r = int(8 + (x / w) * 14)
            g = int(28 + (y / h) * 44)
            b = int(42 + ((w - x) / w) * 32)
            # Subtle glowing border
            if dist > 16.5:
                r, g, b = 56, 189, 248
            # Red probe ring (right pad)
            dr = ((x - 84) ** 2 + (y - 78) ** 2) ** 0.5
            if 10 <= dr <= 15:
                r, g, b = 239, 68, 68
            elif dr < 6:
                r, g, b = 254, 226, 226
            # Cyan GND probe ring (left pad)
            db = ((x - 44) ** 2 + (y - 78) ** 2) ** 0.5
            if 10 <= db <= 15:
                r, g, b = 56, 189, 248
            elif db < 6:
                r, g, b = 15, 23, 42
            # Red probe handle diagonal (top-right to right pad)
            if 22 <= y <= 72:
                target_x = 84 + (72 - y) * 0.42
                if abs(x - target_x) <= 5.5:
                    r, g, b = (239, 68, 68) if y < 56 else (226, 232, 240)
            # Black/slate probe handle diagonal (top-left to left pad)
            if 22 <= y <= 72:
                target_x = 44 - (72 - y) * 0.42
                if abs(x - target_x) <= 5.5:
                    r, g, b = (51, 65, 85) if y < 56 else (203, 213, 225)
            buf[idx : idx + 4] = bytes((r, g, b, 255))
    _write_png_rgba(out_path, w, h, buf)


def build_eext() -> Path:
    ext_dir = Path(__file__).resolve().parent
    manifest_path = ext_dir / "extension.json"
    entry_js_path = ext_dir / "dist" / "index.js"
    panel_html_path = ext_dir / "iframe" / "panel.html"
    logo_path = ext_dir / "images" / "logo.png"

    generate_logo_png(logo_path)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    uuid = str(manifest.get("uuid") or "")
    if not re.fullmatch(r"[0-9a-f]{32}", uuid):
        raise ValueError(f"Invalid EasyEDA Pro extension uuid (must be 32 lowercase hex chars): {uuid!r}")

    js_src = entry_js_path.read_text(encoding="utf-8")
    if "edaEsbuildExportName" not in js_src:
        raise ValueError("dist/index.js must export via `var edaEsbuildExportName = ...` for EasyEDA Pro loader")

    out_dir = ext_dir.parent / "dist"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_eext = out_dir / f"{manifest['name']}_v{manifest['version']}.eext"
    latest_eext = out_dir / f"{manifest['name']}.eext"

    files_to_pack = [
        (manifest_path, "extension.json"),
        (entry_js_path, "dist/index.js"),
        (panel_html_path, "iframe/panel.html"),
        (logo_path, "images/logo.png"),
    ]
    for target in (out_eext, latest_eext):
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for src, arcname in files_to_pack:
                if not src.exists():
                    raise FileNotFoundError(f"Missing extension asset: {src}")
                zf.write(src, arcname=arcname)

    print(f"Built EasyEDA Pro extension: {out_eext} ({out_eext.stat().st_size} bytes)")
    print(f"Alias package: {latest_eext}")
    return out_eext


if __name__ == "__main__":
    build_eext()
