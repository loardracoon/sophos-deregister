import copy
import json
from pathlib import Path

import pytest

from sophos_deregister.events import LifecycleRef, TerminationRequest, parse_event

FIX = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIX / name).read_text())


def test_lifecycle_event():
    assert parse_event(load("lifecycle_terminate.json")) == [
        TerminationRequest(
            instance_id="i-0abc1234def567890",
            region="us-east-1",
            source="lifecycle",
            lifecycle=LifecycleRef(
                hook_name="sophos-deregister",
                asg_name="asg-web-prod",
                action_token="87654321-4321-4321-4321-210987654321",
            ),
        )
    ]


def test_lifecycle_launch_transition_ignored():
    event = load("lifecycle_terminate.json")
    event["detail"]["LifecycleTransition"] = "autoscaling:EC2_INSTANCE_LAUNCHING"
    assert parse_event(event) == []


def test_state_change_terminated():
    assert parse_event(load("state_change_terminated.json")) == [
        TerminationRequest("i-0abc1234def567890", "sa-east-1", "state_change", None)
    ]


def test_state_change_other_state_ignored():
    event = load("state_change_terminated.json")
    event["detail"]["state"] = "stopped"
    assert parse_event(event) == []


def test_scheduled_event():
    assert parse_event(load("scheduled.json")) == "reconcile"


@pytest.mark.parametrize(
    "event",
    [{}, {"detail-type": "Something"}, {"detail-type": "EC2 Instance State-change Notification"}, "not-a-dict", None],
)
def test_unknown_event_returns_empty(event):
    assert parse_event(event) == []


def test_missing_instance_id_returns_empty():
    event = load("state_change_terminated.json")
    del event["detail"]["instance-id"]
    assert parse_event(event) == []


def test_lifecycle_to_warm_pool_ignored():
    # ReuseOnScaleIn: the instance goes back to the warm pool (stopped), it is not terminated.
    event = load("lifecycle_terminate.json")
    event["detail"]["Destination"] = "WarmPool"
    assert parse_event(event) == []
