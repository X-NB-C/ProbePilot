"""Typed data contracts for ProbePilot benchtop measurements and safety checks."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass(slots=True)
class DmmReading:
    instrument: str
    mode: str
    value: float | None
    unit: str
    display_raw: str
    range_label: str = ""
    overload: bool = False
    source: str = "live"  # "live" | "replay"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    raw_hex: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ScopeMetrics:
    instrument: str
    channel: str
    vpp_mv: float | None = None
    vmean_v: float | None = None
    vmin_v: float | None = None
    vmax_v: float | None = None
    freq_hz: float | None = None
    waveform_preview: list[float] = field(default_factory=list)
    source: str = "live"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class MeasurementCheck:
    step_id: str
    verdict: str  # "pass" | "reverse_polarity" | "short_circuit" | "under_voltage" | "over_voltage" | "ripple_excessive" | "mode_mismatch" | "warning"
    passed: bool
    severity: str  # "info" | "warning" | "critical"
    headline: str
    detail: str
    measured: dict[str, Any] = field(default_factory=dict)
    expected: dict[str, Any] = field(default_factory=dict)
    next_actions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
