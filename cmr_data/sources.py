"""Source-level gates for CMR commercial data. Not a customer entitlement system."""
from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType


class Use(str, Enum):
    COLLECT = "collect"
    FREE_DISPLAY = "free_display"
    REDISTRIBUTE = "redistribute"


@dataclass(frozen=True)
class SourcePolicy:
    source_id: str
    name: str
    allowed: frozenset[Use]
    evidence: tuple[str, ...]
    note: str


SOURCES = MappingProxyType({
    "bls": SourcePolicy(
        "bls", "U.S. Bureau of Labor Statistics",
        frozenset({Use.COLLECT, Use.FREE_DISPLAY, Use.REDISTRIBUTE}),
        (
            "https://www.bls.gov/opub/copyright-information.htm",
            "https://www.bls.gov/developers/termsOfService.htm",
            "https://www.bls.gov/developers/api_faqs.htm",
        ),
        "Official BLS numeric statistics only; cite source and retrieval date, "
        "include BLS disclaimer; no BLS logo or third-party copyrighted material.",
    ),
    "external_consensus": SourcePolicy(
        "external_consensus", "Third-party consensus",
        frozenset(), (),
        "Not configured. An authorized display-only widget may be added separately; "
        "a display grant is not a storage or redistribution grant.",
    ),
    "cex_market": SourcePolicy(
        "cex_market", "Centralized exchange market data",
        frozenset(), (),
        "Unqualified for redistribution. Do not mix with approved datasets.",
    ),
})


def require_use(source_id: str, use: Use) -> SourcePolicy:
    disabled = {
        item.strip().lower()
        for item in os.environ.get("CMR_DISABLED_SOURCES", "").split(",")
        if item.strip()
    }
    policy = SOURCES.get(source_id)
    if policy is None or source_id in disabled or use not in policy.allowed:
        raise PermissionError(f"Source {source_id!r} is not enabled for {use.value}")
    return policy
