"""Hardware-in-the-Loop (HIL) measurement layer for ProbePilot."""

from probepilot.hil.evaluator import evaluate_dmm_reading, evaluate_scope_metrics
from probepilot.hil.models import DmmReading, MeasurementCheck, ScopeMetrics
from probepilot.hil.replay import list_replay_fixtures, load_replay_fixture
from probepilot.hil.scpi_scope import capture_tektronix_metrics, list_scpi_scopes
from probepilot.hil.ut61eplus import Ut61ePlusDevice, decode_ut61e_packet, find_ut61e_hid_paths

__all__ = [
    "DmmReading",
    "MeasurementCheck",
    "ScopeMetrics",
    "Ut61ePlusDevice",
    "capture_tektronix_metrics",
    "decode_ut61e_packet",
    "evaluate_dmm_reading",
    "evaluate_scope_metrics",
    "find_ut61e_hid_paths",
    "list_replay_fixtures",
    "list_scpi_scopes",
    "load_replay_fixture",
]
