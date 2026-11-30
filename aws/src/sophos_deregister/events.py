"""EventBridge event -> termination requests (or the reconcile marker)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

LIFECYCLE = "EC2 Instance-terminate Lifecycle Action"
STATE_CHANGE = "EC2 Instance State-change Notification"
SCHEDULED = "Scheduled Event"


@dataclass(frozen=True)
class LifecycleRef:
    hook_name: str
    asg_name: str
    action_token: str


@dataclass(frozen=True)
class TerminationRequest:
    instance_id: str
    region: str
    source: Literal["lifecycle", "state_change", "reconcile"]
    lifecycle: LifecycleRef | None = None


def parse_event(event: dict) -> list[TerminationRequest] | Literal["reconcile"]:
    if not isinstance(event, dict):
        return []
    kind = event.get("detail-type")
    if kind == SCHEDULED:
        return "reconcile"
    detail = event.get("detail") or {}
    region = event.get("region", "")

    if kind == LIFECYCLE:
        if detail.get("LifecycleTransition", "autoscaling:EC2_INSTANCE_TERMINATING") != "autoscaling:EC2_INSTANCE_TERMINATING":
            return []
        if detail.get("Destination", "EC2") != "EC2":
            return []  # returning to a warm pool (stopped), not terminating
        iid, hook, asg, token = (detail.get(k) for k in ("EC2InstanceId", "LifecycleHookName", "AutoScalingGroupName", "LifecycleActionToken"))
        if not (iid and hook and asg and token):
            return []
        return [TerminationRequest(iid, region, "lifecycle", LifecycleRef(hook, asg, token))]

    if kind == STATE_CHANGE and detail.get("state") == "terminated" and detail.get("instance-id"):
        return [TerminationRequest(detail["instance-id"], region, "state_change")]

    return []
