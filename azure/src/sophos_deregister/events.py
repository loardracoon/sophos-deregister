"""Shared request type and the reconcile marker. Azure event parsing lives in azure.py."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

SCHEDULED = "Scheduled Event"


@dataclass(frozen=True)
class TerminationRequest:
    instance_id: str  # Azure VM resource name (lowercase)
    region: str  # resource group
    source: Literal["state_change", "reconcile"]
