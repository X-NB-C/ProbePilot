"""Offline Replay fixture loader for 100% reproducible benchtop testing without physical instruments."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from probepilot.hil.models import DmmReading, ScopeMetrics


def load_replay_fixture(fixture_path: str | Path) -> dict[str, Any]:
    """Load a recorded Replay JSON packet (DMM + optional Scope + expected symptom)."""
    p = Path(fixture_path).resolve()
    data = json.loads(p.read_text(encoding="utf-8"))

    dmm_list = []
    for item in data.get("dmm_readings", []):
        dmm_list.append(
            DmmReading(
                instrument=str(item.get("instrument") or "UNI-T UT61E+ (Replay)"),
                mode=str(item.get("mode") or "DCV"),
                value=float(item["value"]) if item.get("value") is not None else None,
                unit=str(item.get("unit") or "V"),
                display_raw=str(item.get("display_raw") or str(item.get("value"))),
                range_label=str(item.get("range_label") or ""),
                overload=bool(item.get("overload", False)),
                source="replay",
            )
        )

    scope_list = []
    for item in data.get("scope_metrics", []):
        scope_list.append(
            ScopeMetrics(
                instrument=str(item.get("instrument") or "Tektronix SCPI (Replay)"),
                channel=str(item.get("channel") or "CH1"),
                vpp_mv=float(item["vpp_mv"]) if item.get("vpp_mv") is not None else None,
                vmean_v=float(item["vmean_v"]) if item.get("vmean_v") is not None else None,
                vmin_v=float(item["vmin_v"]) if item.get("vmin_v") is not None else None,
                vmax_v=float(item["vmax_v"]) if item.get("vmax_v") is not None else None,
                freq_hz=float(item["freq_hz"]) if item.get("freq_hz") is not None else None,
                waveform_preview=[float(v) for v in item.get("waveform_preview", [])],
                source="replay",
            )
        )

    return {
        "fixture_file": str(p),
        "scenario": str(data.get("scenario") or p.stem),
        "title": str(data.get("title") or p.stem),
        "description": str(data.get("description") or ""),
        "step_id": data.get("step_id"),
        "expected_verdict": data.get("expected_verdict"),
        "dmm_readings": dmm_list,
        "scope_metrics": scope_list,
        "mcu_symptom": data.get("mcu_symptom"),
    }


def list_replay_fixtures(cases_dir: str | Path) -> list[dict[str, Any]]:
    """Discover all Replay JSON fixtures under `cases/`."""
    root = Path(cases_dir)
    if not root.exists():
        return []
    found: list[dict[str, Any]] = []
    for fp in sorted(root.rglob("replay_*.json")):
        try:
            meta = json.loads(fp.read_text(encoding="utf-8"))
            found.append(
                {
                    "path": str(fp),
                    "case": fp.parent.name,
                    "scenario": str(meta.get("scenario") or fp.stem),
                    "title": str(meta.get("title") or fp.stem),
                    "description": str(meta.get("description") or ""),
                    "expected_verdict": meta.get("expected_verdict"),
                }
            )
        except Exception:
            continue
    return found
