"""Multi-vendor AI Agent layer, hardware copilot, and fault diagnoser for ProbePilot."""

from probepilot.agent.copilot import ask_hardware_copilot, build_compact_board_context, extract_locate_targets, generate_ai_enhanced_plan
from probepilot.agent.diagnoser import DiagnosisResult, diagnose_hardware_issue
from probepilot.agent.keystore import get_public_llm_status, resolve_vendor_credentials, save_vendor_config
from probepilot.agent.providers import VENDOR_PRESETS, LlmProviderClient, list_supported_vendors

__all__ = [
    "DiagnosisResult",
    "LlmProviderClient",
    "VENDOR_PRESETS",
    "ask_hardware_copilot",
    "build_compact_board_context",
    "diagnose_hardware_issue",
    "extract_locate_targets",
    "generate_ai_enhanced_plan",
    "get_public_llm_status",
    "list_supported_vendors",
    "resolve_vendor_credentials",
    "save_vendor_config",
]
