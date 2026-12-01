"""Azure Functions handlers: VM delete events (Event Grid) and the daily reconcile (timer)."""
from __future__ import annotations

import logging
import os

from . import core
from .azure import AzureClient, parse_event
from .config import Config, load_config
from .decision import expected_hostname
from .events import TerminationRequest
from .sophos import SophosClient

log = logging.getLogger(__name__)


# Seams for tests.
def _azure() -> AzureClient:
    return AzureClient()


def _sophos(cfg: Config, client: AzureClient) -> SophosClient:
    return SophosClient(cfg, secret_loader=client.get_secret)


def handle_event(event_type: str, data: dict) -> dict:
    parsed = parse_event(event_type, data)
    cfg = load_config(os.environ)
    logging.getLogger().setLevel(cfg.log_level)
    if not parsed:
        return core.finish("event", [])
    client = _azure()
    sophos = _sophos(cfg, client)
    results = []
    for d in parsed:
        req = TerminationRequest(d.name.lower(), d.resource_group, "state_change")
        try:
            result = core.act(req, expected_hostname(req, cfg, None), client.is_terminated(d), cfg, sophos)
        except Exception as e:
            log.exception("failed to process %s", d.name)
            result = core.error_result(req.instance_id, req.source, e, cfg)
        results.append(core.audit(result))
    return core.finish("event", results)


def handle_reconcile() -> dict:
    cfg = load_config(os.environ)
    logging.getLogger().setLevel(cfg.log_level)
    client = _azure()
    sophos = _sophos(cfg, client)
    subscriptions = cfg.reconcile_subscriptions
    deletions: dict = {}

    def termination_time(name: str):
        # One Activity Log pass per run; a failed query means "no evidence" for everyone (nothing is deleted).
        if "times" not in deletions:
            deletions["times"] = client.deletion_times(subscriptions) or {}
        return deletions["times"].get(name)

    return core.finish("reconcile", core.reconcile(
        cfg, sophos, lambda: client.live_vm_names(subscriptions), termination_time))
