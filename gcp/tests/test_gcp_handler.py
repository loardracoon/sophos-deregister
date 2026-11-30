import json
from types import SimpleNamespace

import pytest

from sophos_deregister import core, gcp_handler
from sophos_deregister.config import load_config
from sophos_deregister.gcp import GcpClient

from test_gcp import IID, audit_entry, pubsub
from fakes import NOW, OLD, FakeSophos, server

SCHEDULED = pubsub({"detail-type": "Scheduled Event"})
HOST = f"gce-{IID}"


class FakeGcp:
    def __init__(self, terminated=True, live=frozenset(), ended=OLD):
        self.terminated, self.live, self.ended = terminated, live, ended
        self.calls = []

    def is_terminated(self, d):
        self.calls.append(("is_terminated", d.instance_id))
        return self.terminated

    def live_instance_ids(self, projects):
        self.calls.append(("live", projects))
        return None if self.live is None else set(self.live)

    def deletion_time(self, iid, projects):
        self.calls.append(("audit", iid, projects))
        return self.ended

    def get_secret(self, name):
        return {"client_id": "c", "client_secret": "s"}


@pytest.fixture
def env(monkeypatch):
    for k, v in {"CLOUD_PROVIDER": "gcp", "SOPHOS_SECRET": "projects/p/secrets/s/versions/latest",
                 "ALLOWED_GROUP_PREFIXES": "GCP", "HOSTNAME_TEMPLATE": "gce-{instance_id}",
                 "RECONCILE_PROJECTS": "proj-a,proj-b"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DRY_RUN", raising=False)


def use(monkeypatch, gcp_fake, sophos):
    monkeypatch.setattr(gcp_handler, "_gcp", lambda: gcp_fake)
    monkeypatch.setattr(gcp_handler, "_sophos", lambda cfg, client: sophos)
    return gcp_fake, sophos


def gserver(id_, iid=IID, **kw):
    return server(id_, f"gce-{iid}", group="GCP\\MIG-web", **kw)


def test_event_dry_run(env, monkeypatch):
    _, sophos = use(monkeypatch, FakeGcp(), FakeSophos([gserver("e1"), gserver("e2", IID + "0")]))
    out = gcp_handler.gcp_entry(SimpleNamespace(data=pubsub(audit_entry())))
    assert sophos.found == [HOST] and sophos.deleted == []
    assert out == {"mode": "event", "results": [{"instance_id": IID, "source": "state_change", "action": "delete",
                                                 "reason": "exact match", "endpoint_id": "e1", "duplicate_ids": [],
                                                 "dry_run": True}]}


def test_event_real_delete(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    _, sophos = use(monkeypatch, FakeGcp(), FakeSophos([gserver("e1")]))
    gcp_handler.gcp_entry(pubsub(audit_entry()))  # a plain dict works too
    assert sophos.deleted == ["e1"]


def test_event_without_evidence_skips(env, monkeypatch):
    _, sophos = use(monkeypatch, FakeGcp(terminated=False), FakeSophos([gserver("e1")]))
    out = gcp_handler.gcp_entry(pubsub(audit_entry()))
    assert out["results"][0]["reason"] == "no termination evidence" and sophos.found == []


def test_event_sophos_failure_raises(env, monkeypatch):
    use(monkeypatch, FakeGcp(), FakeSophos(fail=RuntimeError("boom")))
    with pytest.raises(core.DeregisterError, match="boom"):
        gcp_handler.gcp_entry(pubsub(audit_entry()))


def test_ignored_event_is_noop(env, monkeypatch):
    use(monkeypatch, FakeGcp(), FakeSophos())
    assert gcp_handler.gcp_entry(pubsub({"protoPayload": {"methodName": "v1.compute.instances.stop"}})) == \
        {"mode": "event", "results": []}


def test_reconcile_uses_projects_and_audit_log(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    fake, sophos = use(monkeypatch, FakeGcp(live={"111"}), FakeSophos([gserver("e1"), gserver("live", "111")]))
    out = gcp_handler.gcp_entry(SCHEDULED)
    assert out["mode"] == "reconcile" and sophos.deleted == ["e1"]
    assert ("live", ("proj-a", "proj-b")) in fake.calls and ("audit", IID, ("proj-a", "proj-b")) in fake.calls


def test_reconcile_without_audit_evidence_skips(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    _, sophos = use(monkeypatch, FakeGcp(ended=None), FakeSophos([gserver("e1")]))
    out = gcp_handler.gcp_entry(SCHEDULED)
    assert sophos.deleted == [] and out["results"][0]["reason"] == "no termination evidence"


def test_reconcile_aborts_when_inventory_unknown(env, monkeypatch):
    _, sophos = use(monkeypatch, FakeGcp(live=None), FakeSophos([gserver("e1")]))
    with pytest.raises(core.DeregisterError, match="inventory unknown"):
        gcp_handler.gcp_entry(SCHEDULED)
    assert sophos.deleted == []


def test_audit_lines_are_structured_stdout_logs(env, monkeypatch, capsys):
    # Cloud Run marks every stderr line as ERROR; structured JSON on stdout keeps INFO as INFO.
    use(monkeypatch, FakeGcp(), FakeSophos([gserver("e1")]))
    gcp_handler.gcp_entry(pubsub(audit_entry()))
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    audit = [entry for entry in lines if '"action": "delete"' in entry["message"]]
    assert audit and audit[0]["severity"] == "INFO"


def test_default_sophos_reads_secret_manager(env):
    client = GcpClient(http=lambda req: (500, {}))
    sophos = gcp_handler._sophos(load_config({"CLOUD_PROVIDER": "gcp", "SOPHOS_SECRET": "projects/p/secrets/s/versions/1",
                                              "ALLOWED_GROUP_PREFIXES": "GCP"}), client)
    assert sophos._secret_loader == client.get_secret


def test_cloud_functions_entry_module():
    import main

    assert main.gcp_entry is gcp_handler.gcp_entry


def test_gcp_entry_does_not_need_boto3():
    # The Cloud Functions Python runtime has no boto3/botocore.
    import subprocess
    import sys
    from pathlib import Path

    code = "import sys; sys.modules['boto3'] = None; sys.modules['botocore'] = None; import main"
    src = Path(__file__).parent.parent / "src"
    subprocess.run([sys.executable, "-c", code], cwd=src, check=True)


def test_reconcile_waits_after_recent_deletion(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    _, sophos = use(monkeypatch, FakeGcp(ended=NOW), FakeSophos([gserver("e1")]))
    assert gcp_handler.gcp_entry(SCHEDULED)["results"] == [] and sophos.deleted == []
