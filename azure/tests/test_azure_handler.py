import json
from datetime import timedelta
from pathlib import Path

import pytest

from sophos_deregister import azure_handler, core
from sophos_deregister.azure import AzureClient

from fakes import NOW, OLD, FakeSophos, server

FIX = Path(__file__).parent / "fixtures"
EVENT = json.loads((FIX / "vm_delete_event.json").read_text())
VM = "web_1a2b3c4d"
HOST = f"az-{VM}"


class FakeAzure:
    def __init__(self, terminated=True, live=frozenset(), deleted=None):
        self.terminated, self.live = terminated, live
        self.deleted = {VM: OLD} if deleted is None else deleted
        self.calls = []

    def is_terminated(self, d):
        self.calls.append(("is_terminated", d.name))
        return self.terminated

    def live_vm_names(self, subscriptions):
        self.calls.append(("live", subscriptions))
        return None if self.live is None else set(self.live)

    def deletion_times(self, subscriptions):
        self.calls.append(("activity_log", subscriptions))
        return self.deleted

    def get_secret(self, uri):
        return {"client_id": "c", "client_secret": "s"}


@pytest.fixture
def env(monkeypatch):
    for k, v in {"SOPHOS_SECRET": "https://kv-sdr.vault.azure.net/secrets/sophos-api-credential",
                 "ALLOWED_GROUP_PREFIXES": "AZURE", "RECONCILE_SUBSCRIPTIONS": "sub-a,sub-b"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DRY_RUN", raising=False)


def use(monkeypatch, azure_fake, sophos):
    monkeypatch.setattr(azure_handler, "_azure", lambda: azure_fake)
    monkeypatch.setattr(azure_handler, "_sophos", lambda cfg, client: sophos)
    return azure_fake, sophos


def handle(event=EVENT):
    return azure_handler.handle_event(event["eventType"], event["data"])


def test_event_dry_run(env, monkeypatch):
    _, sophos = use(monkeypatch, FakeAzure(), FakeSophos([server("e1", HOST), server("e2", HOST + "0")]))
    out = handle()
    assert sophos.found == [HOST] and sophos.deleted == []
    assert out == {"mode": "event", "results": [{"instance_id": VM, "source": "state_change", "action": "delete",
                                                 "reason": "exact match", "endpoint_id": "e1", "duplicate_ids": [],
                                                 "dry_run": True}]}


def test_event_real_delete(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    _, sophos = use(monkeypatch, FakeAzure(), FakeSophos([server("e1", HOST)]))
    handle()
    assert sophos.deleted == ["e1"]


def test_vm_name_case_is_normalised(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    event = {**EVENT, "data": {**EVENT["data"], "resourceUri": EVENT["data"]["resourceUri"].replace(VM, "WEB_1A2B3C4D")}}
    _, sophos = use(monkeypatch, FakeAzure(), FakeSophos([server("e1", HOST)]))
    assert handle(event)["results"][0]["instance_id"] == VM and sophos.deleted == ["e1"]


def test_event_without_evidence_skips(env, monkeypatch):
    fake, sophos = use(monkeypatch, FakeAzure(terminated=False), FakeSophos([server("e1", HOST)]))
    assert handle()["results"][0]["reason"] == "no termination evidence" and sophos.found == []
    assert not any(c[0] == "live" for c in fake.calls)  # the inventory is listed only after a 404


def test_event_skips_when_same_name_lives_elsewhere(env, monkeypatch):
    # 404 at this resource group, but a VM with the same name (same Sophos hostname) exists in another one.
    monkeypatch.setenv("DRY_RUN", "false")
    fake, sophos = use(monkeypatch, FakeAzure(live={VM}), FakeSophos([server("e1", HOST)]))
    assert handle()["results"][0]["reason"] == "no termination evidence" and sophos.deleted == []
    assert ("live", ("sub-a", "sub-b")) in fake.calls


def test_event_skips_when_inventory_unknown(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    _, sophos = use(monkeypatch, FakeAzure(live=None), FakeSophos([server("e1", HOST)]))
    assert handle()["results"][0]["reason"] == "no termination evidence" and sophos.deleted == []


def test_event_sophos_failure_raises(env, monkeypatch):
    use(monkeypatch, FakeAzure(), FakeSophos(fail=RuntimeError("boom")))
    with pytest.raises(core.DeregisterError, match="boom"):
        handle()


def test_ignored_event_is_noop(env, monkeypatch):
    fake, _ = use(monkeypatch, FakeAzure(), FakeSophos())
    other = {**EVENT, "data": {**EVENT["data"], "operationName": "Microsoft.Compute/disks/delete"}}
    assert handle(other) == {"mode": "event", "results": []} and fake.calls == []


def test_reconcile_deletes_recorded_deletions_only(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    fake, sophos = use(monkeypatch, FakeAzure(live={"web_live"}, deleted={VM: OLD}),
                       FakeSophos([server("dead", HOST), server("live", "az-web_live"), server("unknown", "az-web_gone")]))
    out = azure_handler.handle_reconcile()
    assert sophos.deleted == ["dead"]
    assert ("live", ("sub-a", "sub-b")) in fake.calls
    assert fake.calls.count(("activity_log", ("sub-a", "sub-b"))) == 1  # one Activity Log pass per run
    assert {r["instance_id"]: r["reason"] for r in out["results"]}["web_gone"] == "no termination evidence"


def test_reconcile_waits_after_recent_deletion(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    _, sophos = use(monkeypatch, FakeAzure(deleted={VM: NOW - timedelta(minutes=10)}), FakeSophos([server("e1", HOST)]))
    assert azure_handler.handle_reconcile()["results"] == [] and sophos.deleted == []


def test_reconcile_aborts_when_inventory_unknown(env, monkeypatch):
    _, sophos = use(monkeypatch, FakeAzure(live=None), FakeSophos([server("e1", HOST)]))
    with pytest.raises(core.DeregisterError, match="inventory unknown"):
        azure_handler.handle_reconcile()
    assert sophos.deleted == []


def test_reconcile_activity_log_failure_means_no_evidence(env, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    _, sophos = use(monkeypatch, FakeAzure(deleted={}), FakeSophos([server("e1", HOST)]))
    out = azure_handler.handle_reconcile()
    assert sophos.deleted == [] and out["results"][0]["reason"] == "no termination evidence"


def test_default_sophos_reads_key_vault(env):
    client = AzureClient(http=lambda req: (500, {}), env={})
    cfg = azure_handler.load_config({"SOPHOS_SECRET": "https://kv-sdr.vault.azure.net/secrets/s", "ALLOWED_GROUP_PREFIXES": "AZURE"})
    assert azure_handler._sophos(cfg, client)._secret_loader == client.get_secret


def test_function_app_declares_both_triggers():
    import function_app

    functions = {f.get_function_name(): f for f in function_app.app.get_functions()}
    assert set(functions) == {"vm_deleted", "reconcile"}
    trigger = lambda name: functions[name].get_trigger()
    assert trigger("vm_deleted").get_binding_name() == "eventGridTrigger"
    assert trigger("reconcile").get_binding_name() == "timerTrigger"
    assert trigger("reconcile").schedule == "0 15 4 * * *"


def test_package_does_not_need_boto3():
    import subprocess
    import sys

    code = "import sys; sys.modules['boto3'] = None; sys.modules['botocore'] = None; import sophos_deregister.azure_handler"
    subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent.parent / "src", check=True)
