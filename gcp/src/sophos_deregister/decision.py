"""Safety rules that decide whether a Sophos server may be deleted. Pure functions, no I/O."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .config import Config
from .events import TerminationRequest
from .sophos import SophosEndpoint

INSTANCE_ID_PATTERN = "([0-9]{1,20})"  # numeric GCE instance id: unique and never reused, unlike MIG names


@dataclass(frozen=True)
class Decision:
    action: Literal["delete", "skip", "abort"]
    reason: str
    endpoint_id: str | None
    duplicate_ids: tuple[str, ...] = ()  # further stale records of the same instance, deleted with endpoint_id


def expected_hostname(req: TerminationRequest, cfg: Config, tag_value: str | None) -> str | None:
    """Hostname the instance registered with in Fusion; None when the tag/table has no value."""
    if cfg.match_strategy == "hostname":
        return cfg.hostname_template.format(instance_id=req.instance_id)
    return tag_value.strip() if tag_value and tag_value.strip() else None


def instance_id_from_hostname(hostname: str, cfg: Config) -> str | None:
    """Inverse of HOSTNAME_TEMPLATE, used by reconciliation (hostname strategy only)."""
    pattern = re.escape(cfg.hostname_template).replace(re.escape("{instance_id}"), INSTANCE_ID_PATTERN)
    m = re.fullmatch(pattern, hostname, re.IGNORECASE)
    return m.group(1).lower() if m else None


def decide(req: TerminationRequest, candidates: list[SophosEndpoint], expected: str, cfg: Config, terminated: bool) -> Decision:
    if not terminated:
        return Decision("skip", "no termination evidence", None)
    # hostnameContains is a substring search: keep exact (case-insensitive) matches only, and never a record
    # whose agent reports another EC2 instance (a reused static hostname, e.g. a Windows replacement).
    iid = req.instance_id.casefold()
    if cfg.match_strategy == "cloud_id":
        # Any hostname (fixed names like APP-A101 are reused): the agent-reported instance id is the key.
        matches = [c for c in candidates if (c.cloud_instance_id or "").casefold() == iid]
    else:
        matches = [c for c in candidates if c.hostname.casefold() == expected.casefold()
                   and (c.cloud_instance_id is None or c.cloud_instance_id.casefold() == iid)]
    if not matches:
        return Decision("skip", "not found", None)
    if len(matches) > 1 and not all(c.cloud_instance_id for c in matches):
        # Duplicate registration (clone, reinstall) and nothing proves whose each record is: never guess.
        return Decision("abort", "ambiguous match", None)
    # Several records left all report the terminated instance itself (reinstall): every one of them is stale.
    prefixes = tuple(p.casefold() for p in cfg.allowed_group_prefixes)
    for match in matches:
        if not (match.group_name and match.group_name.casefold().startswith(prefixes)):
            return Decision("abort", "group not allowed", match.id)
    first, *rest = matches
    if rest:
        return Decision("delete", "duplicate records of the same instance", first.id, tuple(m.id for m in rest))
    return Decision("delete", "exact match", first.id)
