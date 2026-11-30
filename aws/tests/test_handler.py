import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sophos_deregister import aws, handler
from sophos_deregister.sophos import SophosApiError, SophosEndpoint

FIX = Path(__file__).parent / "fixtures"
LIFECYCLE_EVENT = json.loads((FIX / "lifecycle_terminate.json").read_text())
STATE_EVENT = json.loads((FIX / "state_change_terminated.json").read_text())
SCHEDULED = {"detail-type": "Scheduled Event"}
IID = "i-0abc1234def567890"
NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(hours=5)


def server(id_, hostname, group=r"AWS\ASG-web", seen=OLD):
    return SophosEndpoint(id_, hostname, group, seen)


class FakeSophos:
    def __init__(self, servers=(), fail=None):
        self.servers = list(servers)
        self.fail = fail
        self.deleted = []
        self.found = []

    def find_servers(self, hostname):
        if self.fail:
            raise self.fail
        self.found.append(hostname)
        return [s for s in self.servers if hostname.lower() in s.hostname.lower()]

    def list_servers(self, prefixes):
        return [s for s in self.servers if s.group_name.lower().startswith(tuple(p.lower() for p in prefixes))]

    def list_all_servers(self):
        return list(self.servers)

    def find_by_cloud_instance(self, instance_id):
        if self.fail:
            raise self.fail
        self.found.append(instance_id)
        return [s for s in self.servers if (s.cloud_instance_id or "").lower() == instance_id.lower()]

    def delete(self, endpoint_id):
        self.deleted.append(endpoint_id)
        return "deleted"


class FakeSession:
    def client(self, service, region_name=None):
        return (service, region_name)


@pytest.fixture
def env(monkeypatch):
    for k, v in {"SOPHOS_SECRET_ARN": "arn", "ALLOWED_GROUP_PREFIXES": "AWS\\", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.setattr(handler, "_session", FakeSession)
    completed = []
    monkeypatch.setattr(aws, "complete_lifecycle", lambda ref, iid, asg: completed.append((ref.hook_name, iid, asg)))
    monkeypatch.setattr(aws, "is_terminated", lambda req, *a: True)
    monkeypatch.setattr(aws, "live_instance_ids", lambda regions, session: set())
    monkeypatch.setattr(aws, "termination_time", lambda iid, ec2, trail: OLD)
    return completed


def use(monkeypatch, sophos):
    monkeypatch.setattr(handler, "_sophos", lambda cfg: sophos)
    return sophos


def test_dry_run_never_calls_delete(env, monkeypatch):
    sophos = use(monkeypatch, FakeSophos([server("e1", IID)]))
    out = handler.lambda_handler(STATE_EVENT, None)
    assert sophos.deleted == []
    assert out == {"mode": "event", "results": [{
        "instance_id": IID, "source": "state_change", "action": "delete", "reason": "exact match",
        "endpoint_id": "e1", "duplicate_ids": [], "dry_run": True}]}


def test_real_delete_when_dry_run_false(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    sophos = use(monkeypatch, FakeSophos([server("e1", IID), server("e2", IID + "0")]))
    out = handler.lambda_handler(LIFECYCLE_EVENT, None)
    assert sophos.deleted == ["e1"]
    assert out["results"][0]["reason"] == "exact match; deleted"
    assert env == [("sophos-deregister", IID, ("autoscaling", "us-east-1"))]


def test_lifecycle_completed_even_when_sophos_fails(env, monkeypatch):
    use(monkeypatch, FakeSophos(fail=SophosApiError("boom")))
    with pytest.raises(handler.DeregisterError):
        handler.lambda_handler(LIFECYCLE_EVENT, None)
    assert [c[1] for c in env] == [IID]


def test_abort_raises_after_completing_hook(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    sophos = use(monkeypatch, FakeSophos([server("e1", IID), server("e2", IID.upper())]))
    with pytest.raises(handler.DeregisterError, match="ambiguous match"):
        handler.lambda_handler(LIFECYCLE_EVENT, None)
    assert sophos.deleted == [] and len(env) == 1


def test_no_termination_evidence_skips_without_calling_sophos(env, monkeypatch):
    monkeypatch.setattr(aws, "is_terminated", lambda req, *a: False)
    sophos = use(monkeypatch, FakeSophos([server("e1", IID)]))
    out = handler.lambda_handler(LIFECYCLE_EVENT, None)
    assert out["results"][0]["action"] == "skip" and sophos.found == [] and len(env) == 1


def test_missing_tag_mapping_skips(env, monkeypatch):
    monkeypatch.setenv("MATCH_STRATEGY", "tag")
    monkeypatch.setenv("HOSTNAME_TAG_KEY", "SophosHostname")
    monkeypatch.setattr(aws, "lookup_hostname", lambda iid, cfg, ec2, ddb: None)
    sophos = use(monkeypatch, FakeSophos([server("e1", IID)]))
    out = handler.lambda_handler(STATE_EVENT, None)
    assert out["results"][0]["reason"] == "no hostname mapping" and sophos.found == []


def test_tag_mapping_used_as_expected_hostname(env, monkeypatch):
    monkeypatch.setenv("MATCH_STRATEGY", "tag")
    monkeypatch.setenv("HOSTNAME_TAG_KEY", "SophosHostname")
    monkeypatch.setattr(aws, "lookup_hostname", lambda iid, cfg, ec2, ddb: "WEB01")
    sophos = use(monkeypatch, FakeSophos([server("e9", "web01")]))
    out = handler.lambda_handler(STATE_EVENT, None)
    assert sophos.found == ["WEB01"] and out["results"][0]["endpoint_id"] == "e9"


def test_unknown_event_is_noop(env, monkeypatch):
    use(monkeypatch, FakeSophos())
    assert handler.lambda_handler({"detail-type": "Other"}, None) == {"mode": "event", "results": []}


def orphans(n):
    return [server(f"e{i}", f"i-{i:017x}") for i in range(n)]


def test_reconcile_deletes_orphans(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(aws, "live_instance_ids", lambda regions, session: {"i-00000000000000001"})
    sophos = use(monkeypatch, FakeSophos(orphans(2) + [server("dc", "dc01")]))
    out = handler.lambda_handler(SCHEDULED, None)
    assert out["mode"] == "reconcile"
    assert sophos.deleted == ["e0"]


def test_reconcile_respects_max_deletes(env, monkeypatch, caplog):
    monkeypatch.setenv("DRY_RUN", "false")
    sophos = use(monkeypatch, FakeSophos(orphans(30)))
    handler.lambda_handler(SCHEDULED, None)
    assert len(sophos.deleted) == 25
    assert "delete limit reached" in caplog.text


def test_reconcile_aborts_when_inventory_unknown(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(aws, "live_instance_ids", lambda regions, session: None)
    sophos = use(monkeypatch, FakeSophos(orphans(3)))
    with pytest.raises(handler.DeregisterError, match="inventory unknown"):
        handler.lambda_handler(SCHEDULED, None)
    assert sophos.deleted == []


def test_reconcile_waits_after_termination_not_last_seen(env, monkeypatch):
    # Central can refresh lastSeenAt on records whose instance is gone: the wait counts from the recorded termination.
    monkeypatch.setenv("DRY_RUN", "false")
    ended = {"i-00000000000000001": OLD, "i-00000000000000002": NOW - timedelta(minutes=30)}
    monkeypatch.setattr(aws, "termination_time", lambda iid, ec2, trail: ended[iid])
    sophos = use(monkeypatch, FakeSophos([
        server("seen-recently", "i-00000000000000001", seen=NOW - timedelta(minutes=5)),
        server("just-ended", "i-00000000000000002"),
    ]))
    handler.lambda_handler(SCHEDULED, None)
    assert sophos.deleted == ["seen-recently"]


def test_reconcile_positive_evidence_in_one_region_suffices(env, monkeypatch):
    # Evidence is positive (terminated state or CloudTrail record), and instance ids are unique across regions.
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("RECONCILE_REGIONS", "us-east-1,sa-east-1")
    calls = []

    def ended(iid, ec2, trail):
        calls.append((ec2, trail))
        return OLD if ec2 == ("ec2", "sa-east-1") else None

    monkeypatch.setattr(aws, "termination_time", ended)
    sophos = use(monkeypatch, FakeSophos(orphans(1)))
    handler.lambda_handler(SCHEDULED, None)
    assert sophos.deleted == ["e0"]
    assert (("ec2", "us-east-1"), ("cloudtrail", "us-east-1")) in calls


def test_reconcile_without_evidence_in_any_region_skips(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("RECONCILE_REGIONS", "us-east-1,sa-east-1")
    monkeypatch.setattr(aws, "termination_time", lambda iid, ec2, trail: None)
    sophos = use(monkeypatch, FakeSophos(orphans(1)))
    out = handler.lambda_handler(SCHEDULED, None)
    assert sophos.deleted == [] and out["results"][0]["reason"] == "no termination evidence"


def test_hook_completed_before_sophos_calls(env, monkeypatch):
    # A Lambda timeout during slow Sophos calls must not leave the hook waiting for its heartbeat.
    class OrderCheckingSophos(FakeSophos):
        def find_servers(self, hostname):
            assert env, "lifecycle hook must be completed before calling Sophos"
            return super().find_servers(hostname)

    use(monkeypatch, OrderCheckingSophos([server("e1", IID)]))
    handler.lambda_handler(LIFECYCLE_EVENT, None)
    assert len(env) == 1


def test_config_error_still_completes_hook(env, monkeypatch):
    monkeypatch.delenv("ALLOWED_GROUP_PREFIXES")
    use(monkeypatch, FakeSophos())
    with pytest.raises(handler.ConfigError):
        handler.lambda_handler(LIFECYCLE_EVENT, None)
    assert env == [("sophos-deregister", IID, ("autoscaling", "us-east-1"))]


def test_reconcile_aborts_on_homonym_outside_listed_groups(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    sophos = use(monkeypatch, FakeSophos([server("e0", "i-00000000000000000"),
                                          server("x", "I-00000000000000000", group="Other")]))
    with pytest.raises(handler.DeregisterError, match="ambiguous match"):
        handler.lambda_handler(SCHEDULED, None)
    assert sophos.deleted == []


def test_reconcile_skipped_for_non_hostname_strategy(env, monkeypatch):
    monkeypatch.setenv("MATCH_STRATEGY", "dynamodb")
    monkeypatch.setenv("MAPPING_TABLE", "t")
    sophos = use(monkeypatch, FakeSophos(orphans(2)))
    assert handler.lambda_handler(SCHEDULED, None) == {"mode": "reconcile", "results": []}
    assert sophos.deleted == []


def same_instance(id_, iid=IID, seen=OLD):
    return SophosEndpoint(id_, iid, r"AWS\ASG-web", seen, iid)


def test_duplicates_of_same_instance_all_deleted(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    sophos = use(monkeypatch, FakeSophos([same_instance("e1"), same_instance("e2")]))
    (result,) = handler.lambda_handler(STATE_EVENT, None)["results"]
    assert sophos.deleted == ["e1", "e2"]
    assert result["endpoint_id"] == "e1" and result["duplicate_ids"] == ["e2"]
    assert result["reason"] == "duplicate records of the same instance; deleted, deleted"


def test_reconcile_counts_duplicates_toward_limit(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("MAX_DELETES_PER_RUN", "2")
    a, b = "i-00000000000000000", "i-00000000000000001"
    sophos = use(monkeypatch, FakeSophos([same_instance("a1", a), same_instance("a2", a), same_instance("b1", b)]))
    handler.lambda_handler(SCHEDULED, None)
    assert sophos.deleted == ["a1", "a2"]


def cloud(id_, iid, hostname="APP-A101", group="AWS\\ASG-web"):
    return SophosEndpoint(id_, hostname, group, OLD, iid)


def test_cloud_id_strategy_matches_fixed_names(env, monkeypatch):
    # Fixed names (APP-A101) are reused by every new instance; the agent's cloud.instanceId tells records apart.
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("MATCH_STRATEGY", "cloud_id")
    sophos = use(monkeypatch, FakeSophos([cloud("old", IID), cloud("live", "i-0fffffffffffffff0"),
                                          cloud("other", "i-0eeeeeeeeeeeeeee0", "APP-A102")]))
    (result,) = handler.lambda_handler(STATE_EVENT, None)["results"]
    assert sophos.deleted == ["old"] and result["reason"] == "exact match; deleted"
    assert sophos.found == [IID]


def test_cloud_id_strategy_reconcile_uses_one_listing(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("MATCH_STRATEGY", "cloud_id")
    live = "i-0fffffffffffffff0"
    monkeypatch.setattr(aws, "live_instance_ids", lambda regions, session: {live})
    sophos = use(monkeypatch, FakeSophos([cloud("dead", IID), cloud("live", live), cloud("no-id", None),
                                          cloud("elsewhere", "i-0ddddddddddddddd0", group="Other")]))
    out = handler.lambda_handler(SCHEDULED, None)
    assert sophos.deleted == ["dead"] and sophos.found == []
    assert [r["instance_id"] for r in out["results"]] == [IID]
