"""Generic SCPI oscilloscope adapter (PyVISA) supporting Tektronix, Rigol, Siglent, and Keysight."""

from __future__ import annotations

from typing import Any

from probepilot.hil.models import ScopeMetrics


def list_scpi_scopes() -> dict[str, Any]:
    """Scan connected USB/TCPIP VISA instruments."""
    try:
        import pyvisa  # type: ignore
    except ImportError:
        return {"detected": False, "pyvisa_installed": False, "instruments": []}

    instruments: list[dict[str, Any]] = []
    try:
        rm = pyvisa.ResourceManager()
        for res_name in rm.list_resources():
            if not (res_name.startswith("USB") or res_name.startswith("TCPIP")):
                continue
            idn = ""
            try:
                inst = rm.open_resource(res_name, open_timeout=1500)
                inst.timeout = 1500
                idn = str(inst.query("*IDN?")).strip()
                inst.close()
            except Exception:
                idn = "Unknown SCPI Scope"
            instruments.append({"resource": res_name, "idn": idn})
        rm.close()
    except Exception as exc:
        return {"detected": False, "pyvisa_installed": True, "instruments": [], "error": str(exc)}

    return {"detected": len(instruments) > 0, "pyvisa_installed": True, "instruments": instruments}


def capture_tektronix_metrics(resource_name: str, channel: str = "CH1") -> ScopeMetrics:
    """Query Tektronix SCPI immediate Vpp / Mean / Min / Max / Freq metrics."""
    import pyvisa  # type: ignore

    rm = pyvisa.ResourceManager()
    inst = rm.open_resource(resource_name, open_timeout=3000)
    inst.timeout = 4000
    try:
        idn = str(inst.query("*IDN?")).strip()

        def _meas(mtype: str) -> float | None:
            try:
                inst.write(f"MEASU:IMMED:SOURCE1 {channel}")
                inst.write(f"MEASU:IMMED:TYPE {mtype}")
                val = float(str(inst.query("MEASU:IMMED:VALUE?")).strip())
                return None if abs(val) > 1e20 else val
            except Exception:
                return None

        pk2pk = _meas("PK2PK")
        mean_v = _meas("MEAN")
        min_v = _meas("MINI")
        max_v = _meas("MAXI")
        freq_hz = _meas("FREQ")

        return ScopeMetrics(
            instrument=idn,
            channel=channel,
            vpp_mv=round(pk2pk * 1000.0, 2) if pk2pk is not None else None,
            vmean_v=round(mean_v, 4) if mean_v is not None else None,
            vmin_v=round(min_v, 4) if min_v is not None else None,
            vmax_v=round(max_v, 4) if max_v is not None else None,
            freq_hz=round(freq_hz, 2) if freq_hz is not None else None,
            source="live",
        )
    finally:
        inst.close()
        rm.close()
