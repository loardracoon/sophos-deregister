"""Cloud-neutral orchestration: act on a decision, audit line, reconciliation loop (no cloud SDK imports)."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from .config import Config
from .decision import Decision, decide, expected_hostname, instance_id_from_hostname
from .events import TerminationRequest

log = logging.getLogger(__name__)


class DeregisterError(RuntimeError):
    """Raised after all work is done so the platform reports an error (DLQ/alert)."""


def act(req: TerminationRequest, expected: str | None, terminated: bool, cfg: Config, sophos,
        candidates: list | None = None) -> dict:
    by_cloud_id = cfg.match_strategy == "cloud_id"
    if terminated and expected is None and not by_cloud_id:
        decision = Decision("skip", "no hostname mapping", None)
    else:
        if not terminated:
            candidates = []
        elif candidates is None:
            candidates = sophos.find_by_cloud_instance(req.instance_id) if by_cloud_id else sophos.find_servers(expected)
        decision = decide(req, candidates, expected or "", cfg, terminated)
    reason = decision.reason
    if decision.action == "delete" and not cfg.dry_run:
        reason += "; " + ", ".join(sophos.delete(e) for e in (decision.endpoint_id, *decision.duplicate_ids))
    return {"instance_id": req.instance_id, "source": req.source, "action": decision.action, "reason": reason,
            "endpoint_id": decision.endpoint_id, "duplicate_ids": list(decision.duplicate_ids), "dry_run": cfg.dry_run}


def error_result(instance_id: str | None, source: str, e: Exception, cfg: Config, endpoint_id: str | None = None) -> dict:
    return {"instance_id": instance_id, "source": source, "action": "error",
            "reason": f"{type(e).__name__}: {e}", "endpoint_id": endpoint_id, "duplicate_ids": [], "dry_run": cfg.dry_run}


def audit(result: dict) -> dict:
    # One JSON line per decision: the instance_id -> endpoint_id audit trail.
    log.info(json.dumps(result))
    return result


def reconcile(cfg: Config, sophos, inventory: Callable[[], set[str] | None],
              termination_time: Callable[[str], datetime | None]) -> list[dict]:
    """Delete servers of instances missing from `inventory` whose termination is recorded and old enough."""
    by_cloud_id = cfg.match_strategy == "cloud_id"
    if cfg.match_strategy not in ("hostname", "cloud_id"):
        # shortcut: tag/dynamodb give no instance id from a Sophos record; they rely on the native inactive-device rule.
        log.warning("reconcile skipped: only supported with MATCH_STRATEGY=hostname or cloud_id")
        return []
    everything = sophos.list_all_servers() if by_cloud_id else None
    if by_cloud_id:
        prefixes = tuple(p.casefold() for p in cfg.allowed_group_prefixes)
        servers = [e for e in everything if e.group_name and e.group_name.casefold().startswith(prefixes)]
    else:
        servers = sophos.list_servers(cfg.allowed_group_prefixes)
    live = inventory()
    if live is None:
        return [audit({"instance_id": None, "source": "reconcile", "action": "abort",
                       "reason": "inventory unknown", "endpoint_id": None, "duplicate_ids": [], "dry_run": cfg.dry_run})]

    cutoff = datetime.now(timezone.utc) - timedelta(hours=cfg.reconcile_min_offline_hours)
    results, seen, deletes = [], set(), 0
    for s in servers:
        iid = (s.cloud_instance_id or "").lower() if by_cloud_id else instance_id_from_hostname(s.hostname, cfg)
        if not iid or iid in live or iid in seen:
            continue
        seen.add(iid)
        if deletes >= cfg.max_deletes_per_run:
            log.warning("delete limit reached (%d); remaining orphans wait for the next run", cfg.max_deletes_per_run)
            break
        try:
            # lastSeenAt is not used: Central can refresh it on records whose instance is already gone.
            ended = termination_time(iid)
            if ended is not None and ended > cutoff:
                log.info("reconcile: %s (%s) terminated at %s, waiting until it is %d h old",
                         iid, s.id, ended.isoformat(), cfg.reconcile_min_offline_hours)
                continue
            req = TerminationRequest(iid, "", "reconcile")
            # Search all groups again (by name, or the one full listing by cloud id) so a record of the same
            # instance outside the allowed groups still stops the deletion.
            candidates = [e for e in everything if (e.cloud_instance_id or "").lower() == iid] if by_cloud_id else None
            result = act(req, expected_hostname(req, cfg, None), ended is not None, cfg, sophos, candidates)
        except Exception as e:
            log.exception("reconcile failed for %s", iid)
            result = error_result(iid, "reconcile", e, cfg, s.id)
        if result["action"] == "delete":
            deletes += 1 + len(result["duplicate_ids"])
        results.append(audit(result))
    return results


def finish(mode: str, results: list[dict]) -> dict:
    failed = [r for r in results if r["action"] in ("abort", "error")]
    if failed:
        raise DeregisterError("; ".join(f"{r['instance_id']}: {r['action']} {r['reason']}" for r in failed))
    return {"mode": mode, "results": results}
