from datetime import datetime, timezone

import pytest

from sophos_deregister.config import load_config
from sophos_deregister.decision import Decision, decide, expected_hostname, instance_id_from_hostname
from sophos_deregister.events import TerminationRequest
from sophos_deregister.sophos import SophosEndpoint

SEEN = datetime(2026, 11, 27, tzinfo=timezone.utc)
VM = "web_1a2b3c4d"
HOST = f"az-{VM}"
REQ = TerminationRequest(VM, "rg-web", "state_change")


def cfg(**extra):
    return load_config({"SOPHOS_SECRET": "https://kv-sdr.vault.azure.net/secrets/s", "ALLOWED_GROUP_PREFIXES": "AZURE\\", **extra})


def server(id_="e1", hostname=HOST, group=r"AZURE\VMSS-web"):
    return SophosEndpoint(id_, hostname, group, SEEN)


def test_exact_single_match_in_allowed_group_deletes():
    assert decide(REQ, [server()], HOST, cfg(), terminated=True) == Decision("delete", "exact match", "e1")


def test_partial_hostname_match_is_ignored():
    d = decide(REQ, [server(hostname=HOST + "0"), server("e2", "x" + HOST)], HOST, cfg(), terminated=True)
    assert d == Decision("skip", "not found", None)


def test_two_exact_matches_abort():
    d = decide(REQ, [server("e1"), server("e2", HOST.upper())], HOST, cfg(), terminated=True)
    assert d == Decision("abort", "ambiguous match", None)


def test_group_outside_allowlist_aborts():
    assert decide(REQ, [server(group="Servers")], HOST, cfg(), terminated=True) == Decision("abort", "group not allowed", "e1")


def test_no_termination_evidence_skips():
    assert decide(REQ, [server()], HOST, cfg(), terminated=False) == Decision("skip", "no termination evidence", None)


def test_expected_hostname_template():
    assert expected_hostname(REQ, cfg(), None) == HOST


@pytest.mark.parametrize(
    "hostname,expected",
    [
        (HOST, VM),
        ("AZ-Web-01", "web-01"),
        ("az-vm.prod-7", "vm.prod-7"),
        ("az-", None),
        ("az-has space", None),
        ("az-" + "a" * 65, None),
        ("web-01", None),
    ],
)
def test_instance_id_from_hostname(hostname, expected):
    assert instance_id_from_hostname(hostname, cfg()) == expected
