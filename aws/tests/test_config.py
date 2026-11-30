import pytest

from sophos_deregister.config import ConfigError, load_config

BASE = {"SOPHOS_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:1:secret:s", "ALLOWED_GROUP_PREFIXES": "AWS\\"}


def test_defaults():
    cfg = load_config({**BASE, "AWS_REGION": "us-east-1"})
    assert cfg.dry_run is True
    assert cfg.match_strategy == "hostname"
    assert cfg.hostname_template == "{instance_id}"
    assert cfg.max_deletes_per_run == 25
    assert cfg.reconcile_min_offline_hours == 2
    assert cfg.allowed_group_prefixes == ("AWS\\",)
    assert cfg.reconcile_regions == ("us-east-1",)
    assert cfg.tenant_id is None and cfg.api_host is None


def test_csv_lists_are_trimmed():
    cfg = load_config({**BASE, "ALLOWED_GROUP_PREFIXES": r" AWS\ASG-a , AWS\ASG-b ,", "RECONCILE_REGIONS": "us-east-1, sa-east-1"})
    assert cfg.allowed_group_prefixes == (r"AWS\ASG-a", r"AWS\ASG-b")
    assert cfg.reconcile_regions == ("us-east-1", "sa-east-1")


def test_missing_secret_raises():
    with pytest.raises(ConfigError):
        load_config({"ALLOWED_GROUP_PREFIXES": "AWS\\"})


def test_empty_group_allowlist_raises():
    with pytest.raises(ConfigError):
        load_config({**BASE, "ALLOWED_GROUP_PREFIXES": ""})
    with pytest.raises(ConfigError):
        load_config({**BASE, "ALLOWED_GROUP_PREFIXES": " , "})


def test_dynamodb_requires_table():
    with pytest.raises(ConfigError):
        load_config({**BASE, "MATCH_STRATEGY": "dynamodb"})
    assert load_config({**BASE, "MATCH_STRATEGY": "dynamodb", "MAPPING_TABLE": "t"}).mapping_table == "t"


def test_tag_requires_key():
    with pytest.raises(ConfigError):
        load_config({**BASE, "MATCH_STRATEGY": "tag"})
    assert load_config({**BASE, "MATCH_STRATEGY": "tag", "HOSTNAME_TAG_KEY": "Name"}).hostname_tag_key == "Name"


def test_unknown_strategy_raises():
    with pytest.raises(ConfigError):
        load_config({**BASE, "MATCH_STRATEGY": "fuzzy"})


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


def test_cloud_id_strategy_accepted():
    assert load_config({**BASE, "MATCH_STRATEGY": "cloud_id"}).match_strategy == "cloud_id"
