from datetime import datetime, timezone

import pytest

from sophos_deregister.config import load_config
from sophos_deregister.decision import Decision, decide, expected_hostname, instance_id_from_hostname
from sophos_deregister.events import TerminationRequest
from sophos_deregister.sophos import SophosEndpoint

SEEN = datetime(2026, 11, 27, tzinfo=timezone.utc)
IID = "4567890123456789012"
HOST = f"gce-{IID}"
REQ = TerminationRequest(IID, "us-central1-a", "state_change")


def cfg(**extra):
    return load_config({"SOPHOS_SECRET": "projects/p/secrets/s/versions/latest", "ALLOWED_GROUP_PREFIXES": "GCP\\", **extra})


def server(id_="e1", hostname=HOST, group=r"GCP\MIG-web"):
    return SophosEndpoint(id_, hostname, group, SEEN)


def test_exact_single_match_in_allowed_group_deletes():
    assert decide(REQ, [server()], HOST, cfg(), terminated=True) == Decision("delete", "exact match", "e1")


def test_partial_hostname_match_is_ignored():
    d = decide(REQ, [server(hostname=HOST + "0"), server("e2", "x" + HOST)], HOST, cfg(), terminated=True)
    assert d == Decision("skip", "not found", None)


def test_case_insensitive_match():
    assert decide(REQ, [server(hostname=HOST.upper())], HOST, cfg(), terminated=True).action == "delete"


def test_two_exact_matches_abort():
    d = decide(REQ, [server("e1"), server("e2", HOST.upper())], HOST, cfg(), terminated=True)
    assert d == Decision("abort", "ambiguous match", None)


def test_group_outside_allowlist_aborts():
    assert decide(REQ, [server(group="Servers")], HOST, cfg(), terminated=True) == Decision("abort", "group not allowed", "e1")
    assert decide(REQ, [server(group=None)], HOST, cfg(), terminated=True).action == "abort"


def test_no_termination_evidence_skips():
    assert decide(REQ, [server()], HOST, cfg(), terminated=False) == Decision("skip", "no termination evidence", None)


def test_expected_hostname_template():
    assert expected_hostname(REQ, cfg(), None) == HOST
    assert expected_hostname(REQ, cfg(HOSTNAME_TEMPLATE="{instance_id}"), None) == IID


@pytest.mark.parametrize(
    "hostname,expected",
    [
        (HOST, IID),
        ("GCE-42", "42"),
        ("gce-i-0abc1234def567890", None),
        ("gce-web-01", None),
        ("gce-123456789012345678901", None),
        ("web-mig-x7k2", None),
    ],
)
def test_instance_id_from_hostname(hostname, expected):
    assert instance_id_from_hostname(hostname, cfg()) == expected
