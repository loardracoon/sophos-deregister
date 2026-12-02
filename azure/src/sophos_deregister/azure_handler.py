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


def _gone_everywhere(client: AzureClient, d, cfg: Config) -> bool:
    """404 for this VM and no VM of the same name (same Sophos hostname) in any watched subscription.

    VM names are unique only per resource group: without the second check, deleting web01 in one group would remove
    the Sophos record of a live web01 in another. An unknown inventory counts as "still live".
    """
    if not client.is_terminated(d):
        return False
    live = client.live_vm_names(cfg.reconcile_subscriptions)
    if live is None or d.name.lower() in live:
        log.info("VM name %s still exists in a watched subscription, or the inventory failed: not deleting", d.name)
        return False
    return True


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
            result = core.act(req, expected_hostname(req, cfg, None), _gone_everywhere(client, d, cfg), cfg, sophos)
        except Exception as e:
            log.exception("failed to process %s", d.name)
            result = core.error_result(req.instance_id, req.source, e, cfg)
        results.append(core.audit(result))
    return core.finish("event", results)


def handle_reconcile() -> dict:
    cfg = load_config(os.environ)
    logging.getLogger().setLevel(cfg.log_level)
    client = _azure()
    return core.finish("reconcile", _reconcile(cfg, client, _sophos(cfg, client)))


def _reconcile(cfg: Config, client: AzureClient, sophos) -> list[dict]:
    """Shared by the timer function and the command-line script."""
    subscriptions = cfg.reconcile_subscriptions
    deletions: dict = {}

    def termination_time(name: str):
        # One Activity Log pass per run; a failed query means "no evidence" for everyone (nothing is deleted).
        if "times" not in deletions:
            deletions["times"] = client.deletion_times(subscriptions) or {}
        return deletions["times"].get(name)

    return core.reconcile(cfg, sophos, lambda: client.live_vm_names(subscriptions), termination_time)
