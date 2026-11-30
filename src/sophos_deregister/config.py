"""Environment variables -> validated, immutable Config."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

STRATEGIES = ("hostname", "tag", "dynamodb")
PROVIDERS = ("aws", "gcp")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    secret_id: str  # AWS Secrets Manager ARN or GCP Secret Manager version name
    allowed_group_prefixes: tuple[str, ...]
    cloud_provider: str = "aws"
    tenant_id: str | None = None
    api_host: str | None = None
    match_strategy: str = "hostname"
    hostname_template: str = "{instance_id}"
    hostname_tag_key: str | None = None
    mapping_table: str | None = None
    dry_run: bool = True
    max_deletes_per_run: int = 25
    reconcile_min_offline_hours: int = 2
    reconcile_regions: tuple[str, ...] = ()
    reconcile_projects: tuple[str, ...] = ()
    log_level: str = "INFO"


def _csv(value: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in value.split(",") if p.strip())


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    try:
        value = int(env.get(key) or default)
    except ValueError:
        raise ConfigError(f"{key} must be an integer") from None
    if value < 0:
        raise ConfigError(f"{key} must be >= 0")
    return value


def load_config(env: Mapping[str, str]) -> Config:
    provider = env.get("CLOUD_PROVIDER", "aws").strip().lower() or "aws"
    if provider not in PROVIDERS:
        raise ConfigError(f"CLOUD_PROVIDER must be one of {PROVIDERS}")
    if provider == "aws":
        secret_id = env.get("SOPHOS_SECRET_ARN", "").strip()
        if not secret_id:
            raise ConfigError("SOPHOS_SECRET_ARN is required")
    else:
        secret_id = env.get("SOPHOS_SECRET", "").strip()
        if not (secret_id.startswith("projects/") and "/secrets/" in secret_id):
            raise ConfigError("SOPHOS_SECRET must be a Secret Manager name: projects/<p>/secrets/<s>/versions/<v>")

    prefixes = _csv(env.get("ALLOWED_GROUP_PREFIXES", ""))
    if not prefixes:
        # Never delete servers outside a group we control.
        raise ConfigError("ALLOWED_GROUP_PREFIXES must list at least one group prefix")

    strategy = env.get("MATCH_STRATEGY", "hostname").strip() or "hostname"
    if strategy not in STRATEGIES:
        raise ConfigError(f"MATCH_STRATEGY must be one of {STRATEGIES}")
    tag_key = env.get("HOSTNAME_TAG_KEY", "").strip() or None
    table = env.get("MAPPING_TABLE", "").strip() or None
    if strategy == "tag" and not tag_key:
        raise ConfigError("HOSTNAME_TAG_KEY is required when MATCH_STRATEGY=tag")
    if strategy == "dynamodb" and not table:
        raise ConfigError("MAPPING_TABLE is required when MATCH_STRATEGY=dynamodb")
    if provider == "gcp" and strategy != "hostname":
        # The VM is already deleted when its audit entry arrives: no labels or mapping to read.
        raise ConfigError("CLOUD_PROVIDER=gcp supports MATCH_STRATEGY=hostname only")

    template = env.get("HOSTNAME_TEMPLATE", "").strip() or "{instance_id}"
    if "{instance_id}" not in template:
        raise ConfigError("HOSTNAME_TEMPLATE must contain {instance_id}")

    regions = _csv(env.get("RECONCILE_REGIONS", "")) or _csv(env.get("AWS_REGION", ""))

    return Config(
        secret_id=secret_id,
        allowed_group_prefixes=prefixes,
        cloud_provider=provider,
        tenant_id=env.get("SOPHOS_TENANT_ID", "").strip() or None,
        api_host=env.get("SOPHOS_API_HOST", "").strip().rstrip("/") or None,
        match_strategy=strategy,
        hostname_template=template,
        hostname_tag_key=tag_key,
        mapping_table=table,
        # Fail-safe: only an explicit false/0 enables real deletions.
        dry_run=env.get("DRY_RUN", "true").strip() not in ("false", "False", "0"),
        max_deletes_per_run=_int(env, "MAX_DELETES_PER_RUN", 25),
        reconcile_min_offline_hours=_int(env, "RECONCILE_MIN_OFFLINE_HOURS", 2),
        reconcile_regions=regions,
        reconcile_projects=_csv(env.get("RECONCILE_PROJECTS", "")) or _csv(env.get("GOOGLE_CLOUD_PROJECT", "")),
        log_level=env.get("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )
