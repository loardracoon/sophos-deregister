from datetime import datetime, timezone

import pytest

from sophos_deregister.config import load_config
from sophos_deregister.decision import Decision, decide, expected_hostname, instance_id_from_hostname
from sophos_deregister.events import LifecycleRef, TerminationRequest
from sophos_deregister.sophos import SophosEndpoint

SEEN = datetime(2026, 11, 27, tzinfo=timezone.utc)


def cfg(**extra):
    return load_config({"SOPHOS_SECRET_ARN": "arn", "ALLOWED_GROUP_PREFIXES": "AWS\\", **extra})


REQ = TerminationRequest("i-0abc", "us-east-1", "state_change")
LIFECYCLE_REQ = TerminationRequest("i-0abc", "us-east-1", "lifecycle", LifecycleRef("h", "asg", "tok"))


def server(id_="e1", hostname="i-0abc", group=r"AWS\ASG-web"):
    return SophosEndpoint(id_, hostname, group, SEEN)


def test_exact_single_match_in_allowed_group_deletes():
    assert decide(REQ, [server()], "i-0abc", cfg(), terminated=True) == Decision("delete", "exact match", "e1")


def test_partial_hostname_match_is_ignored():
    d = decide(REQ, [server(hostname="i-0abcd"), server("e2", "web-i-0abc")], "i-0abc", cfg(), terminated=True)
    assert d.action == "skip" and d.reason == "not found" and d.endpoint_id is None


def test_case_insensitive_match():
    assert decide(REQ, [server(hostname="I-0ABC")], "i-0abc", cfg(), terminated=True).action == "delete"


def test_two_exact_matches_abort():
    d = decide(REQ, [server("e1"), server("e2", hostname="I-0abc")], "i-0abc", cfg(), terminated=True)
    assert d.action == "abort" and d.reason == "ambiguous match" and d.endpoint_id is None


def test_group_outside_allowlist_aborts():
    d = decide(REQ, [server(group="Domain Controllers")], "i-0abc", cfg(), terminated=True)
    assert d == Decision("abort", "group not allowed", "e1")


def test_group_prefix_is_case_insensitive_and_none_is_rejected():
    assert decide(REQ, [server(group=r"aws\asg-web")], "i-0abc", cfg(), terminated=True).action == "delete"
    assert decide(REQ, [server(group=None)], "i-0abc", cfg(), terminated=True).action == "abort"


def test_no_termination_evidence_skips():
    d = decide(REQ, [server()], "i-0abc", cfg(), terminated=False)
    assert d == Decision("skip", "no termination evidence", None)


def test_lifecycle_request_counts_as_evidence():
    assert decide(LIFECYCLE_REQ, [server()], "i-0abc", cfg(), terminated=True).action == "delete"


def test_dry_run_does_not_change_decision():
    assert decide(REQ, [server()], "i-0abc", cfg(DRY_RUN="true"), terminated=True).action == "delete"


def test_expected_hostname_template():
    assert expected_hostname(REQ, cfg(HOSTNAME_TEMPLATE="web-{instance_id}"), None) == "web-i-0abc"
    assert expected_hostname(REQ, cfg(), None) == "i-0abc"


def test_expected_hostname_from_tag_or_table_value():
    c = cfg(MATCH_STRATEGY="tag", HOSTNAME_TAG_KEY="Name")
    assert expected_hostname(REQ, c, "WEB01") == "WEB01"
    assert expected_hostname(REQ, c, None) is None
    assert expected_hostname(REQ, c, "  ") is None


@pytest.mark.parametrize(
    "template,hostname,expected",
    [
        ("{instance_id}", "i-0abc1234def567890", "i-0abc1234def567890"),
        ("{instance_id}", "I-0ABC1234DEF567890", "i-0abc1234def567890"),
        ("web-{instance_id}", "web-i-0abc1234", "i-0abc1234"),
        ("web-{instance_id}", "i-0abc1234", None),
        ("{instance_id}", "i-0abc1234.corp", None),
        ("{instance_id}", "dc01", None),
        ("a.b-{instance_id}", "axb-i-0abc1234", None),
    ],
)
def test_instance_id_from_hostname(template, hostname, expected):
    assert instance_id_from_hostname(hostname, cfg(HOSTNAME_TEMPLATE=template)) == expected


def cloud_server(id_, cloud_id, hostname="i-0abc"):
    return SophosEndpoint(id_, hostname, r"AWS\ASG-web", SEEN, cloud_id)


def test_record_of_another_instance_is_never_matched():
    # Static hostnames (Windows WEB01) get reused: the live replacement carries its own cloud.instanceId.
    d = decide(REQ, [cloud_server("new", "i-0fff")], "i-0abc", cfg(), terminated=True)
    assert d == Decision("skip", "not found", None)


def test_cloud_instance_id_must_equal_request_instance():
    d = decide(REQ, [cloud_server("old", "I-0ABC"), cloud_server("new", "i-0fff")], "i-0abc", cfg(), terminated=True)
    assert d == Decision("delete", "exact match", "old")


def test_duplicates_of_the_terminated_instance_are_all_deleted():
    # Reinstall on the same instance: every record reports the terminated instance id, so all of them are stale.
    d = decide(REQ, [cloud_server("a", "i-0abc"), cloud_server("b", "I-0ABC")], "i-0abc", cfg(), terminated=True)
    assert d == Decision("delete", "duplicate records of the same instance", "a", ("b",))


def test_duplicate_without_cloud_instance_id_aborts():
    # Nothing proves whose the record without cloud.instanceId is (e.g. a clone of an image with the agent baked in).
    d = decide(REQ, [cloud_server("a", "i-0abc"), server("b")], "i-0abc", cfg(), terminated=True)
    assert d == Decision("abort", "ambiguous match", None)


def test_duplicate_outside_allowed_group_aborts():
    other = SophosEndpoint("b", "i-0abc", "Servers", SEEN, "i-0abc")
    d = decide(REQ, [cloud_server("a", "i-0abc"), other], "i-0abc", cfg(), terminated=True)
    assert d == Decision("abort", "group not allowed", "b")


def test_pattern_rejects_non_ec2_ids():
    assert instance_id_from_hostname("1234567890123456789", cfg()) is None


def test_cloud_id_strategy_ignores_hostname():
    c = cfg(MATCH_STRATEGY="cloud_id")
    records = [cloud_server("a", "i-0abc", hostname="APP-A101"), cloud_server("b", "i-0fff", hostname="APP-A101")]
    assert decide(REQ, records, "", c, terminated=True) == Decision("delete", "exact match", "a")


def test_cloud_id_strategy_never_matches_records_without_cloud_id():
    d = decide(REQ, [server("a", hostname="i-0abc")], "", cfg(MATCH_STRATEGY="cloud_id"), terminated=True)
    assert d == Decision("skip", "not found", None)
