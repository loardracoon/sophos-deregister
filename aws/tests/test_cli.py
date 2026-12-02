import json
from datetime import datetime, timedelta, timezone

import pytest

from sophos_deregister import aws, cli, script
from sophos_deregister.sophos import SophosEndpoint

IID = "i-0abc1234def567890"
OLD = datetime.now(timezone.utc) - timedelta(hours=5)
CREDENTIAL = {"SOPHOS_CLIENT_ID": "id", "SOPHOS_CLIENT_SECRET": "secret"}


class FakeSophos:
    def __init__(self, servers):
        self.servers, self.deleted = list(servers), []

    def find_servers(self, hostname):
        return [s for s in self.servers if hostname.lower() in s.hostname.lower()]

    def list_servers(self, prefixes):
        return [s for s in self.servers if s.group_name.lower().startswith(tuple(p.lower() for p in prefixes))]

    def list_all_servers(self):
        return list(self.servers)

    def delete(self, endpoint_id):
        self.deleted.append(endpoint_id)
        return "deleted"


class FakeSession:
    def __init__(self, profile_name=None):
        self.profile = profile_name

    def client(self, service, region_name=None):
        return (service, region_name)


@pytest.fixture
def lab(monkeypatch, tmp_path):
    seen = {}

    def inventory(regions, session):
        seen["regions"], seen["profile"] = regions, session.profile
        return set()

    monkeypatch.setattr(aws, "live_instance_ids", inventory)
    monkeypatch.setattr(aws, "termination_time", lambda iid, ec2, trail: OLD)
    monkeypatch.setattr(cli, "_session", FakeSession)

    def run(*extra, servers=None, confirm=lambda _: pytest.fail("asked to confirm")):
        sophos = FakeSophos(servers or [SophosEndpoint("e1", IID, "AWS\\ASG-web", OLD)])
        monkeypatch.setattr(script, "SophosClient", lambda cfg, secret_loader: sophos)
        argv = ["--regions", "us-east-1,sa-east-1", "--groups", "AWS\\", "--audit-file", str(tmp_path / "a.jsonl"), *extra]
        code = cli.main(argv, environ=CREDENTIAL, ask=lambda _: pytest.fail("prompted"), confirm=confirm)
        audit = (tmp_path / "a.jsonl").read_text().splitlines() if (tmp_path / "a.jsonl").exists() else []
        return code, sophos, [json.loads(line) for line in audit]

    run.seen = seen
    return run


def test_dry_run_uses_regions_and_profile(lab):
    code, sophos, audit = lab("--profile", "lab")
    assert code == 0 and sophos.deleted == []
    assert lab.seen == {"regions": ("us-east-1", "sa-east-1"), "profile": "lab"}
    assert (audit[0]["instance_id"], audit[0]["action"], audit[0]["dry_run"]) == (IID, "delete", True)


def test_apply_with_yes_deletes(lab):
    code, sophos, audit = lab("--apply", "--yes")
    assert code == 0 and sophos.deleted == ["e1"] and audit[-1]["dry_run"] is False


def test_apply_needs_confirmation(lab):
    code, sophos, _ = lab("--apply", confirm=lambda _: "no")
    assert code == 0 and sophos.deleted == []


def test_cloud_id_strategy(lab):
    record = SophosEndpoint("e2", "APP-A101", "AWS\\ASG-web", OLD, cloud_instance_id=IID)
    code, sophos, audit = lab("--match-strategy", "cloud_id", "--apply", "--yes", servers=[record])
    assert code == 0 and sophos.deleted == ["e2"]


def test_tag_strategies_are_not_offered(lab):
    # Reconciliation cannot derive an instance id from tag or table mappings.
    with pytest.raises(SystemExit):
        lab("--match-strategy", "tag")
