"""Shared request type and the reconcile marker. GCP event parsing lives in gcp.py."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

SCHEDULED = "Scheduled Event"


@dataclass(frozen=True)
class TerminationRequest:
    instance_id: str  # numeric GCE instance id
    region: str  # zone
    source: Literal["state_change", "reconcile"]
