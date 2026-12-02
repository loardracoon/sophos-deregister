import json
import subprocess

import pytest

from sophos_deregister import cli, script
from sophos_deregister.azure import AzureApiError

from fakes import OLD, FakeSophos, server

VM = "web_1a2b3c4d"
HOST = f"az-{VM}"
CREDENTIAL = {"SOPHOS_CLIENT_ID": "id", "SOPHOS_CLIENT_SECRET": "secret"}


class FakeAzure:
    """Inventory and Activity Log only: what the reconciliation reads."""

    def __init__(self, live, deleted):
        self.live, self.deleted = live, deleted

    def live_vm_names(self, subscriptions):
        return None if self.live is None else set(self.live)

    def deletion_times(self, subscriptions):
        return self.deleted


@pytest.fixture
def lab(monkeypatch, tmp_path):
    state = {"loader": None}

    def make(servers=(), live=frozenset(), deleted=None):
        sophos = FakeSophos(servers or [server("e1", HOST)])
        monkeypatch.setattr(cli, "CliAzureClient", lambda: FakeAzure(live, {VM: OLD} if deleted is None else deleted))

        def fake_client(cfg, secret_loader):
            state["loader"] = secret_loader
            return sophos

        monkeypatch.setattr(script, "SophosClient", fake_client)
        return sophos

    def run(*extra, confirm=lambda _: pytest.fail("asked to confirm"), ask=lambda _: pytest.fail("prompted"),
            environ=CREDENTIAL, groups="AZURE"):
        argv = ["--subscriptions", "sub-a", "--groups", groups, "--audit-file", str(tmp_path / "audit.jsonl"), *extra]
        return cli.main(argv, environ=environ, ask=ask, confirm=confirm)

    def audit():
        path = tmp_path / "audit.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    lab_ = type("Lab", (), {})()
    lab_.make, lab_.run, lab_.audit, lab_.state = make, run, audit, state
    return lab_


def test_dry_run_by_default(lab, capsys):
    sophos = lab.make()
    assert lab.run() == 0
    assert sophos.deleted == []
    [line] = lab.audit()
    assert (line["instance_id"], line["action"], line["dry_run"]) == (VM, "delete", True) and "time" in line
    assert "DRY RUN" in capsys.readouterr().out


def test_apply_deletes_after_confirmation(lab):
    sophos = lab.make()
    assert lab.run("--apply", confirm=lambda _: "yes") == 0
    assert sophos.deleted == ["e1"]
    assert lab.audit()[-1]["dry_run"] is False


def test_apply_without_confirmation_deletes_nothing(lab, capsys):
    sophos = lab.make()
    assert lab.run("--apply", confirm=lambda _: "no") == 0
    assert sophos.deleted == [] and lab.audit()[-1]["dry_run"] is True
    assert "Nothing deleted" in capsys.readouterr().out


def test_apply_with_closed_stdin_deletes_nothing(lab):
    sophos = lab.make()

    def eof(_):
        raise EOFError

    assert lab.run("--apply", confirm=eof) == 0 and sophos.deleted == []


def test_yes_skips_the_confirmation(lab):
    sophos = lab.make()
    assert lab.run("--apply", "--yes") == 0 and sophos.deleted == ["e1"]


def test_apply_with_nothing_to_delete_does_not_ask(lab):
    sophos = lab.make(live={VM})
    assert lab.run("--apply") == 0 and sophos.deleted == [] and lab.audit() == []


def test_credential_is_prompted_when_not_in_environment(lab):
    lab.make()
    answers = iter(["id-typed", " secret-typed "])
    assert lab.run(environ={}, ask=lambda _: next(answers)) == 0
    assert lab.state["loader"]("ignored") == {"client_id": "id-typed", "client_secret": "secret-typed"}


def test_unknown_inventory_exits_1(lab):
    sophos = lab.make(live=None)
    assert lab.run("--apply", "--yes") == 1 and sophos.deleted == []
    assert lab.audit()[0]["reason"] == "inventory unknown"


def test_config_error_exits_2(lab, capsys):
    lab.make()
    assert lab.run(groups=" ") == 2
    assert "ALLOWED_GROUP_PREFIXES" in capsys.readouterr().err


def test_sophos_failure_exits_1(lab, monkeypatch, capsys):
    sophos = lab.make()
    monkeypatch.setattr(sophos, "list_servers", lambda prefixes: (_ for _ in ()).throw(RuntimeError("boom")))
    assert lab.run() == 1
    assert "boom" in capsys.readouterr().err


def test_cli_client_takes_tokens_from_az():
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="tok-123\n")

    client = cli.CliAzureClient(run=run)
    assert client._token("https://management.azure.com/") == "tok-123"
    assert client._token("https://management.azure.com/") == "tok-123"
    assert len(calls) == 1 and calls[0][1:5] == ["account", "get-access-token", "--resource", "https://management.azure.com/"]


def test_cli_client_without_login_means_unknown_inventory():
    def run(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    client = cli.CliAzureClient(run=run)
    with pytest.raises(AzureApiError, match="az login"):
        client._token("https://management.azure.com/")
    assert client.live_vm_names(("sub-a",)) is None
