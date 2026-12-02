"""Cloud-neutral command-line run of the reconciliation: the script-only option (no cloud SDK imports).

Dry run first; with --apply, the same reconciliation runs again for real after a confirmation. The Sophos
credential comes from SOPHOS_CLIENT_ID / SOPHOS_CLIENT_SECRET or a hidden prompt, never from a file.
"""
from __future__ import annotations

import argparse
import dataclasses
import getpass
import json
import logging
import os
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, timezone

from .config import Config, ConfigError, load_config
from .sophos import SophosClient

AUDIT_FILE = "sophos-deregister-audit.jsonl"

Reconcile = Callable[[Config, SophosClient], list[dict]]


def parser(description: str, scope_flag: str, scope_help: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=description)
    p.add_argument(scope_flag, required=True, help=scope_help)
    p.add_argument("--groups", required=True, help="Sophos group prefixes whose servers may be deleted, comma-separated")
    p.add_argument("--hostname-template", help="Hostname the VMs registered with; must contain {instance_id}")
    p.add_argument("--max-deletes", type=int, default=25, help="Deletions per run (default 25)")
    p.add_argument("--min-hours", type=int, default=2, help="Hours to wait after a VM delete (default 2)")
    p.add_argument("--tenant-id", help="Sophos tenant ID (only for partner or organization credentials)")
    p.add_argument("--api-host", help="Sophos tenant API host (only for partner or organization credentials)")
    p.add_argument("--apply", action="store_true", help="Delete for real, after the dry run and a confirmation")
    p.add_argument("--yes", action="store_true", help="With --apply: skip the confirmation (scheduled runs)")
    p.add_argument("--audit-file", default=AUDIT_FILE, help=f"Decision lines are appended here (default {AUDIT_FILE})")
    p.add_argument("--verbose", action="store_true", help="Show progress and the records still waiting")
    return p


def common_env(args: argparse.Namespace) -> dict[str, str]:
    """The options as the environment variables load_config validates (always a dry run)."""
    env = {"ALLOWED_GROUP_PREFIXES": args.groups, "MAX_DELETES_PER_RUN": str(args.max_deletes),
           "RECONCILE_MIN_OFFLINE_HOURS": str(args.min_hours), "DRY_RUN": "true"}
    for key, value in (("HOSTNAME_TEMPLATE", args.hostname_template), ("SOPHOS_TENANT_ID", args.tenant_id),
                       ("SOPHOS_API_HOST", args.api_host)):
        if value:
            env[key] = value
    return env


def _credential(environ: Mapping[str, str], ask: Callable[[str], str]) -> dict:
    client_id = environ.get("SOPHOS_CLIENT_ID") or ask("Sophos API client ID: ")
    client_secret = environ.get("SOPHOS_CLIENT_SECRET") or ask("Sophos API client secret: ")
    return {"client_id": client_id.strip(), "client_secret": client_secret.strip()}


def _print(results: list[dict]) -> None:
    if not results:
        print("No orphaned server records found.")
    for r in results:
        mode = "DRY RUN" if r["dry_run"] else "APPLIED"
        print(f"{mode:8} {r['action']:7} {r['instance_id'] or '-':40} {r['reason']}  {r['endpoint_id'] or ''}".rstrip())


def _confirmed(deletes: int, confirm: Callable[[str], str]) -> bool:
    try:
        return confirm(f"Delete {deletes} server record(s) from Sophos Central? Type 'yes' to confirm: ").strip() == "yes"
    except EOFError:
        return False


def run(args: argparse.Namespace, env: Mapping[str, str], reconcile: Reconcile, *, environ: Mapping[str, str] = os.environ,
        ask: Callable[[str], str] = getpass.getpass, confirm: Callable[[str], str] = input) -> int:
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(message)s")
    try:
        cfg = load_config(env)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    credential = _credential(environ, ask)
    sophos = SophosClient(cfg, secret_loader=lambda _: credential)
    shown = False
    try:
        results = reconcile(cfg, sophos)
        deletes = sum(r["action"] == "delete" for r in results)
        if args.apply and deletes:
            if not args.yes:
                _print(results)
                shown = True
            if args.yes or _confirmed(deletes, confirm):
                # Same rules again, for real: anything that changed since the dry run is decided afresh.
                results, shown = reconcile(dataclasses.replace(cfg, dry_run=False), sophos), False
            else:
                print("Nothing deleted.")
    except Exception as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if not shown:
        _print(results)
    if results:
        now = datetime.now(timezone.utc).isoformat()
        with open(args.audit_file, "a", encoding="utf-8") as f:
            f.writelines(json.dumps({"time": now, **r}) + "\n" for r in results)
    return 1 if any(r["action"] in ("abort", "error") for r in results) else 0
