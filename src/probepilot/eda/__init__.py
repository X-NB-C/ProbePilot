"""EasyEDA Pro CLI bridge and `.eprj3` project parser for ProbePilot."""

from probepilot.eda.client import CliDetection, CliResult, EasyEdaCliClient, detect_lceda_cli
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
from probepilot.eda.parser import parse_eprj3, resolve_eprj3_path

__all__ = [
    "BoardIR",
    "CliDetection",
    "CliResult",
    "ComponentIR",
    "DebugTopologyIR",
    "EasyEdaCliClient",
    "LedChainIR",
    "McuInfoIR",
    "PcbPlacementIR",
    "PowerRailIR",
    "RegulatorIR",
    "TestPointIR",
    "detect_lceda_cli",
    "parse_eprj3",
    "resolve_eprj3_path",
]
