"""Google Cloud Functions (gen2) entry point: VM delete audit entries and daily reconcile, via Pub/Sub."""
from __future__ import annotations

import json
import logging
import os
import sys

from . import core
from .config import Config, load_config
from .decision import expected_hostname
from .events import TerminationRequest
from .gcp import GcpClient, parse_event
from .sophos import SophosClient

log = logging.getLogger(__name__)


class _StructuredStdout(logging.Handler):
    """JSON lines on stdout: Cloud Logging reads `severity`; plain stderr lines would all be ERROR."""

    def emit(self, record: logging.LogRecord) -> None:
        entry = {"severity": record.levelname, "message": self.format(record), "logger": record.name}
        print(json.dumps(entry), file=sys.stdout, flush=True)


def _setup_logging(level: str) -> None:
    root = logging.getLogger()
    if not any(isinstance(h, _StructuredStdout) for h in root.handlers):
        root.addHandler(_StructuredStdout())
    root.setLevel(level)


# Seams for tests.
def _gcp() -> GcpClient:
    return GcpClient()


def _sophos(cfg: Config, client: GcpClient) -> SophosClient:
    return SophosClient(cfg, secret_loader=client.get_secret)


def gcp_entry(cloud_event) -> dict:
    parsed = parse_event(getattr(cloud_event, "data", cloud_event))
    cfg = load_config(os.environ)
    _setup_logging(cfg.log_level)
    client = _gcp()
    sophos = _sophos(cfg, client)
    if parsed == "reconcile":
        return core.finish("reconcile", _reconcile(cfg, client, sophos))

    results = []
    for d in parsed:
        req = TerminationRequest(d.instance_id, d.zone, "state_change")
        try:
            result = core.act(req, expected_hostname(req, cfg, None), client.is_terminated(d), cfg, sophos)
        except Exception as e:
            log.exception("failed to process %s", d.instance_id)
            result = core.error_result(d.instance_id, req.source, e, cfg)
        results.append(core.audit(result))
    return core.finish("event", results)


def _reconcile(cfg: Config, client: GcpClient, sophos) -> list[dict]:
    """Shared by the scheduled function and the command-line script."""
    projects = cfg.reconcile_projects
    return core.reconcile(cfg, sophos, lambda: client.live_instance_ids(projects),
                          lambda iid: client.deletion_time(iid, projects))
