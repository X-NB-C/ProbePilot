"""Design margin verification and hard-constraint BOM shortage substitution engine."""

from probepilot.bom.substitute import (
    BomCheckItem,
    SubstituteCandidate,
    find_hard_constraint_substitutes,
    verify_board_design_and_bom,
)

__all__ = [
    "BomCheckItem",
    "SubstituteCandidate",
    "find_hard_constraint_substitutes",
    "verify_board_design_and_bom",
]
