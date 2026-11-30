import pytest

from sophos_deregister.config import ConfigError, load_config

SECRET = "projects/p/secrets/sophos/versions/latest"
BASE = {"SOPHOS_SECRET": SECRET, "ALLOWED_GROUP_PREFIXES": "GCP\\"}


def test_defaults():
    cfg = load_config({**BASE, "GOOGLE_CLOUD_PROJECT": "proj-a"})
    assert cfg.secret_id == SECRET
    assert cfg.dry_run is True
    assert cfg.match_strategy == "hostname"
    assert cfg.hostname_template == "gce-{instance_id}"
    assert cfg.max_deletes_per_run == 25 and cfg.reconcile_min_offline_hours == 2
    assert cfg.allowed_group_prefixes == ("GCP\\",)
    assert cfg.reconcile_projects == ("proj-a",)
    assert cfg.tenant_id is None and cfg.api_host is None


def test_csv_lists_are_trimmed():
    cfg = load_config({**BASE, "ALLOWED_GROUP_PREFIXES": r" GCP\MIG-a , GCP\MIG-b ,", "RECONCILE_PROJECTS": "proj-a, proj-b"})
    assert cfg.allowed_group_prefixes == (r"GCP\MIG-a", r"GCP\MIG-b")
    assert cfg.reconcile_projects == ("proj-a", "proj-b")


@pytest.mark.parametrize("secret", ["", "arn:aws:secretsmanager:us-east-1:1:secret:s", "sophos"])
def test_secret_must_be_secret_manager_name(secret):
    with pytest.raises(ConfigError):
        load_config({**BASE, "SOPHOS_SECRET": secret})


def test_empty_group_allowlist_raises():
    with pytest.raises(ConfigError):
        load_config({**BASE, "ALLOWED_GROUP_PREFIXES": " , "})


def test_template_must_contain_instance_id():
    with pytest.raises(ConfigError):
        load_config({**BASE, "HOSTNAME_TEMPLATE": "web-server"})


def test_bad_int_raises():
    with pytest.raises(ConfigError):
        load_config({**BASE, "MAX_DELETES_PER_RUN": "lots"})


@pytest.mark.parametrize("raw", ["false", "False", "0"])
def test_dry_run_disabled_only_explicitly(raw):
    assert load_config({**BASE, "DRY_RUN": raw}).dry_run is False


@pytest.mark.parametrize("raw", ["true", "no", "off", "", "flase"])
def test_dry_run_other_values_fail_safe(raw):
    assert load_config({**BASE, "DRY_RUN": raw}).dry_run is True
