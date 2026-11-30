from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.stub import ANY, Stubber

from sophos_deregister import aws
from sophos_deregister.config import load_config
from sophos_deregister.events import LifecycleRef, TerminationRequest

IID = "i-0abc1234def567890"
TOKEN = "87654321-4321-4321-4321-210987654321"
REF = LifecycleRef("sophos-deregister", "asg-web", TOKEN)
LIFECYCLE = TerminationRequest(IID, "us-east-1", "lifecycle", REF)
STATE = TerminationRequest(IID, "us-east-1", "state_change")


def client(service, region="us-east-1"):
    return boto3.client(service, region_name=region, aws_access_key_id="x", aws_secret_access_key="x")


@pytest.fixture
def ec2():
    c = client("ec2")
    with Stubber(c) as s:
        c.stub = s
        yield c
    s.assert_no_pending_responses()


@pytest.fixture
def asg():
    c = client("autoscaling")
    with Stubber(c) as s:
        c.stub = s
        yield c
    s.assert_no_pending_responses()


@pytest.fixture
def ddb():
    c = client("dynamodb")
    with Stubber(c) as s:
        c.stub = s
        yield c
    s.assert_no_pending_responses()


def instances(state, tags=None, iid=IID):
    inst = {"InstanceId": iid, "State": {"Name": state, "Code": 0}}
    if tags:
        inst["Tags"] = [{"Key": k, "Value": v} for k, v in tags.items()]
    return {"Reservations": [{"Instances": [inst]}]}


def asg_instance(state):
    return {"AutoScalingInstances": [{
        "InstanceId": IID, "AutoScalingGroupName": "asg-web", "AvailabilityZone": "us-east-1a",
        "LifecycleState": state, "HealthStatus": "HEALTHY", "ProtectedFromScaleIn": False}]}


@pytest.mark.parametrize("state", ["Terminating", "Terminating:Wait", "Terminating:Proceed", "Terminated"])
def test_lifecycle_terminating_wait_is_terminated(ec2, asg, state):
    asg.stub.add_response("describe_auto_scaling_instances", asg_instance(state), {"InstanceIds": [IID]})
    assert aws.is_terminated(LIFECYCLE, ec2, asg) is True


def test_lifecycle_in_service_is_not_terminated(ec2, asg):
    asg.stub.add_response("describe_auto_scaling_instances", asg_instance("InService"), {"InstanceIds": [IID]})
    assert aws.is_terminated(LIFECYCLE, ec2, asg) is False


def test_lifecycle_not_in_asg_falls_back_to_ec2(ec2, asg):
    # Gone from the ASG could also mean "detached and still running": confirm with EC2.
    asg.stub.add_response("describe_auto_scaling_instances", {"AutoScalingInstances": []}, {"InstanceIds": [IID]})
    ec2.stub.add_response("describe_instances", instances("running"), {"InstanceIds": [IID]})
    assert aws.is_terminated(LIFECYCLE, ec2, asg) is False

    asg.stub.add_response("describe_auto_scaling_instances", {"AutoScalingInstances": []}, {"InstanceIds": [IID]})
    ec2.stub.add_client_error("describe_instances", "InvalidInstanceID.NotFound")
    assert aws.is_terminated(LIFECYCLE, ec2, asg) is True


def test_lifecycle_api_error_is_not_terminated(ec2, asg):
    asg.stub.add_client_error("describe_auto_scaling_instances", "AccessDenied")
    assert aws.is_terminated(LIFECYCLE, ec2, asg) is False


@pytest.mark.parametrize("state", ["pending", "running", "stopping", "stopped"])
def test_running_instance_not_terminated(ec2, asg, state):
    ec2.stub.add_response("describe_instances", instances(state), {"InstanceIds": [IID]})
    assert aws.is_terminated(STATE, ec2, asg) is False


@pytest.mark.parametrize("state", ["shutting-down", "terminated"])
def test_terminated_states(ec2, asg, state):
    ec2.stub.add_response("describe_instances", instances(state), {"InstanceIds": [IID]})
    assert aws.is_terminated(STATE, ec2, asg) is True


def test_instance_not_found_is_terminated(ec2, asg):
    ec2.stub.add_client_error("describe_instances", "InvalidInstanceID.NotFound")
    assert aws.is_terminated(STATE, ec2, asg) is True


@pytest.mark.parametrize("code", ["UnauthorizedOperation", "InvalidInstanceID.Malformed", "RequestLimitExceeded"])
def test_other_ec2_errors_are_not_evidence(ec2, asg, code):
    ec2.stub.add_client_error("describe_instances", code)
    assert aws.is_terminated(STATE, ec2, asg) is False


def test_complete_lifecycle_sends_continue(asg):
    asg.stub.add_response("complete_lifecycle_action", {}, {
        "LifecycleHookName": "sophos-deregister", "AutoScalingGroupName": "asg-web",
        "LifecycleActionToken": TOKEN,"LifecycleActionResult": "CONTINUE", "InstanceId": IID})
    assert aws.complete_lifecycle(REF, IID, asg) is None


def test_complete_lifecycle_swallows_error(asg):
    asg.stub.add_client_error("complete_lifecycle_action", "ValidationError")
    assert aws.complete_lifecycle(REF, IID, asg) is None


def cfg(**extra):
    return load_config({"SOPHOS_SECRET_ARN": "arn", "ALLOWED_GROUP_PREFIXES": "AWS", **extra})


def test_lookup_hostname_from_tag(ec2, ddb):
    ec2.stub.add_response("describe_instances", instances("terminated", {"Name": "x", "SophosHostname": "WEB01"}), {"InstanceIds": [IID]})
    assert aws.lookup_hostname(IID, cfg(MATCH_STRATEGY="tag", HOSTNAME_TAG_KEY="SophosHostname"), ec2, ddb) == "WEB01"


def test_lookup_hostname_tag_missing_or_error_is_none(ec2, ddb):
    c = cfg(MATCH_STRATEGY="tag", HOSTNAME_TAG_KEY="SophosHostname")
    ec2.stub.add_response("describe_instances", instances("terminated", {"Name": "x"}), {"InstanceIds": [IID]})
    assert aws.lookup_hostname(IID, c, ec2, ddb) is None
    ec2.stub.add_client_error("describe_instances", "InvalidInstanceID.NotFound")
    assert aws.lookup_hostname(IID, c, ec2, ddb) is None


def test_lookup_hostname_from_dynamodb(ec2, ddb):
    c = cfg(MATCH_STRATEGY="dynamodb", MAPPING_TABLE="sophos-map")
    ddb.stub.add_response("get_item", {"Item": {"instance_id": {"S": IID}, "hostname": {"S": "WEB01"}}},
                          {"TableName": "sophos-map", "Key": {"instance_id": {"S": IID}}, "ConsistentRead": True})
    assert aws.lookup_hostname(IID, c, ec2, ddb) == "WEB01"
    ddb.stub.add_response("get_item", {}, {"TableName": "sophos-map", "Key": ANY, "ConsistentRead": True})
    assert aws.lookup_hostname(IID, c, ec2, ddb) is None


def test_lookup_hostname_strategy_hostname_is_none(ec2, ddb):
    assert aws.lookup_hostname(IID, cfg(), ec2, ddb) is None


class FakeSession:
    def __init__(self):
        self.clients = {}

    def client(self, service, region_name):
        c = client(service, region_name)
        stub = Stubber(c)
        stub.activate()
        c.stub = stub
        self.clients[region_name] = c
        return c


LIVE_FILTER = {"Filters": [{"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped", "shutting-down"]}]}


def test_live_instances_collects_all_regions_and_pages():
    session = FakeSession()
    orig = session.client

    def client_with_responses(service, region_name):
        c = orig(service, region_name)
        if region_name == "us-east-1":
            c.stub.add_response("describe_instances", {**instances("running", iid="i-01"), "NextToken": "n"}, LIVE_FILTER)
            c.stub.add_response("describe_instances", instances("stopped", iid="i-02"), {**LIVE_FILTER, "NextToken": "n"})
        else:
            c.stub.add_response("describe_instances", {"Reservations": []}, LIVE_FILTER)
        return c

    session.client = client_with_responses
    assert aws.live_instance_ids(("us-east-1", "sa-east-1"), session) == {"i-01", "i-02"}


def test_live_instances_returns_none_on_any_region_error():
    session = FakeSession()
    orig = session.client

    def client_with_responses(service, region_name):
        c = orig(service, region_name)
        if region_name == "us-east-1":
            c.stub.add_response("describe_instances", instances("running", iid="i-01"), LIVE_FILTER)
        else:
            c.stub.add_client_error("describe_instances", "UnauthorizedOperation")
        return c

    session.client = client_with_responses
    assert aws.live_instance_ids(("us-east-1", "sa-east-1"), session) is None


def test_live_instances_without_regions_is_unknown():
    assert aws.live_instance_ids((), FakeSession()) is None


T1 = datetime(2026, 11, 30, 15, 31, 1, tzinfo=timezone.utc)


@pytest.fixture
def trail():
    c = client("cloudtrail")
    with Stubber(c) as s:
        c.stub = s
        yield c
    s.assert_no_pending_responses()


def trail_events(*events):
    return {"Events": [{"EventId": str(i), "EventName": n, "EventTime": t} for i, (n, t) in enumerate(events)]}


TRAIL_QUERY = {"LookupAttributes": [{"AttributeKey": "ResourceName", "AttributeValue": IID}]}


def test_termination_time_from_state_transition_reason(ec2, trail):
    resp = instances("terminated")
    resp["Reservations"][0]["Instances"][0]["StateTransitionReason"] = "User initiated (2026-11-30 15:31:01 GMT)"
    ec2.stub.add_response("describe_instances", resp, {"InstanceIds": [IID]})
    assert aws.termination_time(IID, ec2, trail) == T1


def test_termination_time_unknown_reason_counts_from_now(ec2, trail):
    ec2.stub.add_response("describe_instances", instances("shutting-down"), {"InstanceIds": [IID]})
    assert abs((datetime.now(timezone.utc) - aws.termination_time(IID, ec2, trail)).total_seconds()) < 60


@pytest.mark.parametrize("state", ["running", "stopped", "pending"])
def test_live_instance_has_no_termination_time(ec2, trail, state):
    ec2.stub.add_response("describe_instances", instances(state), {"InstanceIds": [IID]})
    assert aws.termination_time(IID, ec2, trail) is None


def test_not_found_uses_cloudtrail_event_time(ec2, trail):
    # NotFound alone could mean "another region or account": only a recorded termination proves it, and dates it.
    ec2.stub.add_client_error("describe_instances", "InvalidInstanceID.NotFound")
    events = trail_events(("CreateTags", T1 - timedelta(hours=1)), ("TerminateInstances", T1))
    trail.stub.add_response("lookup_events", events, TRAIL_QUERY)
    assert aws.termination_time(IID, ec2, trail) == T1


def test_not_found_without_cloudtrail_termination_is_none(ec2, trail):
    ec2.stub.add_client_error("describe_instances", "InvalidInstanceID.NotFound")
    trail.stub.add_response("lookup_events", trail_events(("RunInstances", T1)), TRAIL_QUERY)
    assert aws.termination_time(IID, ec2, trail) is None


def test_cloudtrail_error_is_none(ec2, trail):
    ec2.stub.add_client_error("describe_instances", "InvalidInstanceID.NotFound")
    trail.stub.add_client_error("lookup_events", "AccessDeniedException")
    assert aws.termination_time(IID, ec2, trail) is None


@pytest.mark.parametrize("code", ["UnauthorizedOperation", "RequestLimitExceeded"])
def test_other_ec2_errors_have_no_termination_time(ec2, trail, code):
    ec2.stub.add_client_error("describe_instances", code)
    assert aws.termination_time(IID, ec2, trail) is None
