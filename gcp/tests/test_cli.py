import json
import subprocess

import pytest

from sophos_deregister import cli, gcp, script
from sophos_deregister.gcp import GcpApiError

from fakes import OLD, FakeSophos, server

IID = "1234567890123456789"
HOST = f"gce-{IID}"
CREDENTIAL = {"SOPHOS_CLIENT_ID": "id", "SOPHOS_CLIENT_SECRET": "secret"}


class FakeGcp:
    def __init__(self, live):
        self.live, self.calls = live, []

    def live_instance_ids(self, projects):
        self.calls.append(("live", projects))
        return None if self.live is None else set(self.live)

    def deletion_time(self, iid, projects):
        self.calls.append(("audit", iid, projects))
        return OLD


@pytest.fixture
def lab(monkeypatch, tmp_path):
    def run(*extra, live=frozenset(), confirm=lambda _: pytest.fail("asked to confirm")):
        sophos, fake = FakeSophos([server("e1", HOST)]), FakeGcp(live)
        monkeypatch.setattr(cli, "CliGcpClient", lambda: fake)
        monkeypatch.setattr(script, "SophosClient", lambda cfg, secret_loader: sophos)
        argv = ["--projects", "proj-a,proj-b", "--groups", "GCP", "--audit-file", str(tmp_path / "audit.jsonl"), *extra]
        code = cli.main(argv, environ=CREDENTIAL, ask=lambda _: pytest.fail("prompted"), confirm=confirm)
        lines = (tmp_path / "audit.jsonl").read_text().splitlines() if (tmp_path / "audit.jsonl").exists() else []
        return code, sophos, fake, [json.loads(line) for line in lines]

    return run


def test_dry_run_reads_projects_and_audit_log(lab):
    code, sophos, fake, audit = lab()
    assert code == 0 and sophos.deleted == []
    assert ("live", ("proj-a", "proj-b")) in fake.calls and ("audit", IID, ("proj-a", "proj-b")) in fake.calls
    assert (audit[0]["instance_id"], audit[0]["action"], audit[0]["dry_run"]) == (IID, "delete", True)


def test_apply_with_yes_deletes(lab):
    code, sophos, _, audit = lab("--apply", "--yes")
    assert code == 0 and sophos.deleted == ["e1"] and audit[-1]["dry_run"] is False


def test_apply_needs_confirmation(lab):
    code, sophos, _, _ = lab("--apply", confirm=lambda _: "no")
    assert code == 0 and sophos.deleted == []


def test_unknown_inventory_exits_1(lab):
    code, sophos, _, audit = lab("--apply", "--yes", live=None)
    assert code == 1 and sophos.deleted == [] and audit[0]["reason"] == "inventory unknown"


def test_cli_client_takes_the_token_from_gcloud(monkeypatch):
    monkeypatch.setattr(gcp, "_token", {})
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ya29.tok\n")

    client = cli.CliGcpClient(run=run)
    assert client._access_token() == "ya29.tok" and client._access_token() == "ya29.tok"
    assert len(calls) == 1 and calls[0][1:] == ["auth", "print-access-token"]


def test_cli_client_without_login_means_unknown_inventory():
    def run(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    client = cli.CliGcpClient(run=run)
    with pytest.raises(GcpApiError, match="gcloud auth login"):
        client._access_token()
    assert client.live_instance_ids(("proj-a",)) is None
