"""Safety rules that decide whether a Sophos server may be deleted. Pure functions, no I/O."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .config import Config
from .events import TerminationRequest
from .sophos import SophosEndpoint

# EC2 instance id; GCE numeric instance id (unique and never reused, unlike MIG instance names).
INSTANCE_ID_PATTERNS = {"aws": "(i-[0-9a-f]{8,17})", "gcp": "([0-9]{1,20})"}


@dataclass(frozen=True)
class Decision:
    action: Literal["delete", "skip", "abort"]
    reason: str
    endpoint_id: str | None


def expected_hostname(req: TerminationRequest, cfg: Config, tag_value: str | None) -> str | None:
    """Hostname the instance registered with in Fusion; None when the tag/table has no value."""
    if cfg.match_strategy == "hostname":
        return cfg.hostname_template.format(instance_id=req.instance_id)
    return tag_value.strip() if tag_value and tag_value.strip() else None


def instance_id_from_hostname(hostname: str, cfg: Config) -> str | None:
    """Inverse of HOSTNAME_TEMPLATE, used by reconciliation (hostname strategy only)."""
    pattern = re.escape(cfg.hostname_template).replace(re.escape("{instance_id}"), INSTANCE_ID_PATTERNS[cfg.cloud_provider])
    m = re.fullmatch(pattern, hostname, re.IGNORECASE)
    return m.group(1).lower() if m else None


def decide(req: TerminationRequest, candidates: list[SophosEndpoint], expected: str, cfg: Config, terminated: bool) -> Decision:
    if not terminated:
        return Decision("skip", "no termination evidence", None)
    # hostnameContains is a substring search: keep exact (case-insensitive) matches only, and never a record
    # whose agent reports another EC2 instance (a reused static hostname, e.g. a Windows replacement).
    iid = req.instance_id.casefold()
    matches = [c for c in candidates if c.hostname.casefold() == expected.casefold()
               and (c.cloud_instance_id is None or c.cloud_instance_id.casefold() == iid)]
    if not matches:
        return Decision("skip", "not found", None)
    if len(matches) > 1:
        # Duplicate registration (clone, reinstall): never guess which one to delete.
        return Decision("abort", "ambiguous match", None)
    (match,) = matches
    prefixes = tuple(p.casefold() for p in cfg.allowed_group_prefixes)
    if not (match.group_name and match.group_name.casefold().startswith(prefixes)):
        return Decision("abort", "group not allowed", match.id)
    return Decision("delete", "exact match", match.id)
