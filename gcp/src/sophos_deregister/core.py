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


def act(req: TerminationRequest, expected: str | None, terminated: bool, cfg: Config, sophos) -> dict:
    if terminated and expected is None:
        decision = Decision("skip", "no hostname mapping", None)
    else:
        candidates = sophos.find_servers(expected) if terminated else []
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


def reconcile(cfg: Config, sophos, inventory: Callable[[], set[str] | None], evidence: Callable[[str], bool]) -> list[dict]:
    """Delete servers of instances missing from `inventory` that `evidence` proves terminated."""
    if cfg.match_strategy != "hostname":
        # shortcut: instance ids can only be derived from hostnames; tag/dynamodb rely on the native inactive-device rule.
        log.warning("reconcile skipped: only supported with MATCH_STRATEGY=hostname")
        return []
    servers = sophos.list_servers(cfg.allowed_group_prefixes)
    live = inventory()
    if live is None:
        return [audit({"instance_id": None, "source": "reconcile", "action": "abort",
                       "reason": "inventory unknown", "endpoint_id": None, "duplicate_ids": [], "dry_run": cfg.dry_run})]

    cutoff = datetime.now(timezone.utc) - timedelta(hours=cfg.reconcile_min_offline_hours)
    results, seen, deletes = [], set(), 0
    for s in servers:
        iid = instance_id_from_hostname(s.hostname, cfg)
        if not iid or iid in live or iid in seen:
            continue
        seen.add(iid)
        if s.last_seen_at is None or s.last_seen_at > cutoff:
            log.info("reconcile: %s (%s) seen recently or never, skipping", iid, s.id)
            continue
        if deletes >= cfg.max_deletes_per_run:
            log.warning("delete limit reached (%d); remaining orphans wait for the next run", cfg.max_deletes_per_run)
            break
        try:
            req = TerminationRequest(iid, "", "reconcile")
            # find_servers again so a homonym outside the allowed groups still makes the match ambiguous.
            result = act(req, expected_hostname(req, cfg, None), evidence(iid), cfg, sophos)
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
