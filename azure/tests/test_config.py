import pytest

from sophos_deregister.config import ConfigError, load_config

SECRET = "https://kv-sdr.vault.azure.net/secrets/sophos-api-credential"
BASE = {"SOPHOS_SECRET": SECRET, "ALLOWED_GROUP_PREFIXES": "AZURE\\"}


def test_defaults():
    cfg = load_config({**BASE, "RECONCILE_SUBSCRIPTIONS": "sub-a"})
    assert cfg.secret_id == SECRET
    assert cfg.dry_run is True
    assert cfg.match_strategy == "hostname"
    assert cfg.hostname_template == "az-{instance_id}"
    assert cfg.max_deletes_per_run == 25 and cfg.reconcile_min_offline_hours == 2
    assert cfg.allowed_group_prefixes == ("AZURE\\",)
    assert cfg.reconcile_subscriptions == ("sub-a",)


def test_csv_lists_are_trimmed():
    cfg = load_config({**BASE, "RECONCILE_SUBSCRIPTIONS": " sub-a , sub-b ,"})
    assert cfg.reconcile_subscriptions == ("sub-a", "sub-b")


@pytest.mark.parametrize("secret", [
    "", "projects/p/secrets/s/versions/latest", "arn:aws:secretsmanager:us-east-1:1:secret:s",
    "http://kv.vault.azure.net/secrets/s", "https://evil.example.com/secrets/s",
])
def test_secret_must_be_key_vault_secret_uri(secret):
    with pytest.raises(ConfigError):
        load_config({**BASE, "SOPHOS_SECRET": secret})


def test_key_vault_secret_version_accepted():
    assert load_config({**BASE, "SOPHOS_SECRET": SECRET + "/0123abcd"}).secret_id == SECRET + "/0123abcd"


def test_empty_group_allowlist_raises():
    with pytest.raises(ConfigError):
        load_config({**BASE, "ALLOWED_GROUP_PREFIXES": " , "})


def test_template_must_contain_instance_id():
    with pytest.raises(ConfigError):
        load_config({**BASE, "HOSTNAME_TEMPLATE": "web-server"})


@pytest.mark.parametrize("raw", ["false", "False", "0"])
def test_dry_run_disabled_only_explicitly(raw):
    assert load_config({**BASE, "DRY_RUN": raw}).dry_run is False


@pytest.mark.parametrize("raw", ["true", "no", "", "flase"])
def test_dry_run_other_values_fail_safe(raw):
    assert load_config({**BASE, "DRY_RUN": raw}).dry_run is True
