"""Environment variables -> validated, immutable Config (Google Cloud)."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    secret_id: str  # Secret Manager version name: projects/<p>/secrets/<s>/versions/<v>
    allowed_group_prefixes: tuple[str, ...]
    tenant_id: str | None = None
    api_host: str | None = None
    # Fixed: the VM is already deleted when its audit entry arrives, so there are no labels or mapping to read.
    match_strategy: str = "hostname"
    hostname_template: str = "gce-{instance_id}"
    dry_run: bool = True
    max_deletes_per_run: int = 25
    reconcile_min_offline_hours: int = 2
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
    secret_id = env.get("SOPHOS_SECRET", "").strip()
    if not (secret_id.startswith("projects/") and "/secrets/" in secret_id):
        raise ConfigError("SOPHOS_SECRET must be a Secret Manager name: projects/<p>/secrets/<s>/versions/<v>")

    prefixes = _csv(env.get("ALLOWED_GROUP_PREFIXES", ""))
    if not prefixes:
        # Never delete servers outside a group we control.
        raise ConfigError("ALLOWED_GROUP_PREFIXES must list at least one group prefix")

    template = env.get("HOSTNAME_TEMPLATE", "").strip() or "gce-{instance_id}"
    if "{instance_id}" not in template:
        raise ConfigError("HOSTNAME_TEMPLATE must contain {instance_id}")

    return Config(
        secret_id=secret_id,
        allowed_group_prefixes=prefixes,
        tenant_id=env.get("SOPHOS_TENANT_ID", "").strip() or None,
        api_host=env.get("SOPHOS_API_HOST", "").strip().rstrip("/") or None,
        hostname_template=template,
        # Fail-safe: only an explicit false/0 enables real deletions.
        dry_run=env.get("DRY_RUN", "true").strip() not in ("false", "False", "0"),
        max_deletes_per_run=_int(env, "MAX_DELETES_PER_RUN", 25),
        reconcile_min_offline_hours=_int(env, "RECONCILE_MIN_OFFLINE_HOURS", 2),
        reconcile_projects=_csv(env.get("RECONCILE_PROJECTS", "")) or _csv(env.get("GOOGLE_CLOUD_PROJECT", "")),
        log_level=env.get("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )
