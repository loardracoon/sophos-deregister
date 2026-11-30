"""AWS Lambda entry point: event mode (lifecycle hook / state change) and daily reconcile mode."""
from __future__ import annotations

import logging
import os

import boto3

from . import aws, core
from .config import Config, ConfigError, load_config
from .core import DeregisterError  # noqa: F401  (re-exported for callers and tests)
from .decision import expected_hostname
from .events import TerminationRequest, parse_event
from .sophos import SophosClient

log = logging.getLogger(__name__)


# Seams for tests.
def _session():
    return boto3.session.Session()


def _sophos(cfg: Config):
    return SophosClient(cfg)


def _handle_event(req: TerminationRequest, cfg: Config, session, sophos) -> dict:
    ec2 = session.client("ec2", region_name=req.region)
    asg = session.client("autoscaling", region_name=req.region)
    try:
        try:
            terminated = aws.is_terminated(req, ec2, asg)
        finally:
            # Evidence is captured: release the ASG now, before the slow Sophos calls (a timeout skips finally).
            if req.lifecycle:
                aws.complete_lifecycle(req.lifecycle, req.instance_id, asg)
        tag_value = None
        if cfg.match_strategy in ("tag", "dynamodb"):
            ddb = session.client("dynamodb") if cfg.match_strategy == "dynamodb" else None
            tag_value = aws.lookup_hostname(req.instance_id, cfg, ec2, ddb)
        result = core.act(req, expected_hostname(req, cfg, tag_value), terminated, cfg, sophos)
    except Exception as e:
        log.exception("failed to process %s", req.instance_id)
        result = core.error_result(req.instance_id, req.source, e, cfg)
    return core.audit(result)


def _reconcile(cfg: Config, session, sophos) -> list[dict]:
    ec2 = {r: session.client("ec2", region_name=r) for r in cfg.reconcile_regions}
    trail = {r: session.client("cloudtrail", region_name=r) for r in cfg.reconcile_regions}

    def termination_time(iid: str):
        # The region is unknown from a Sophos record. Evidence is positive (terminated state or a CloudTrail
        # record, never bare NotFound) and instance ids are unique, so the first region with evidence answers.
        for r in cfg.reconcile_regions:
            ended = aws.termination_time(iid, ec2[r], trail[r])
            if ended is not None:
                return ended
        return None

    return core.reconcile(cfg, sophos, lambda: aws.live_instance_ids(cfg.reconcile_regions, session), termination_time)


def lambda_handler(event: dict, context) -> dict:
    parsed = parse_event(event)
    try:
        cfg = load_config(os.environ)
    except ConfigError:
        # Never leave a scale-in waiting for the heartbeat timeout, even when misconfigured.
        if parsed != "reconcile":
            session = _session()
            for r in parsed:
                if r.lifecycle:
                    aws.complete_lifecycle(r.lifecycle, r.instance_id, session.client("autoscaling", region_name=r.region))
        raise
    logging.getLogger().setLevel(cfg.log_level)
    session, sophos = _session(), _sophos(cfg)
    if parsed == "reconcile":
        return core.finish("reconcile", _reconcile(cfg, session, sophos))
    return core.finish("event", [_handle_event(r, cfg, session, sophos) for r in parsed])
