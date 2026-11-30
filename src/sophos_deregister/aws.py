"""AWS side: termination evidence, lifecycle completion, hostname lookup, live inventory."""
from __future__ import annotations

import logging

from botocore.exceptions import BotoCoreError, ClientError

from .config import Config
from .events import LifecycleRef, TerminationRequest

log = logging.getLogger(__name__)

ASG_TERMINATING = {"Terminating", "Terminating:Wait", "Terminating:Proceed", "Terminated"}
EC2_TERMINATED = {"shutting-down", "terminated"}
# ASG scale-in and manual terminations log TerminateInstances; Spot interruptions log BidEvictedEvent.
TERMINATION_EVENTS = {"TerminateInstances", "BidEvictedEvent"}
# Everything except "terminated": a stopped instance is still alive and still owns its Sophos record.
LIVE_STATES = ["pending", "running", "stopping", "stopped", "shutting-down"]


def _cloudtrail_terminated(instance_id: str, cloudtrail) -> bool:
    """A TerminateInstances (or Spot eviction) record for the instance in this region's 90-day event history."""
    try:
        pages = cloudtrail.get_paginator("lookup_events").paginate(
            LookupAttributes=[{"AttributeKey": "ResourceName", "AttributeValue": instance_id}])
        return any(e.get("EventName") in TERMINATION_EVENTS for page in pages for e in page.get("Events", []))
    except (ClientError, BotoCoreError) as e:
        log.warning("cloudtrail lookup failed for %s: %s", instance_id, type(e).__name__)
        return False


def _ec2_terminated(instance_id: str, ec2, cloudtrail=None) -> bool:
    try:
        resp = ec2.describe_instances(InstanceIds=[instance_id])
    except ClientError as e:
        if e.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
            # Event paths come from this account and region, so NotFound there means "gone". For reconcile it may
            # mean "another region or account": require a recorded termination instead.
            return True if cloudtrail is None else _cloudtrail_terminated(instance_id, cloudtrail)
        log.warning("describe_instances failed for %s: %s", instance_id, e.response["Error"]["Code"])
        return False
    except BotoCoreError as e:
        log.warning("describe_instances failed for %s: %s", instance_id, type(e).__name__)
        return False
    states = [i["State"]["Name"] for r in resp.get("Reservations", []) for i in r.get("Instances", [])]
    return bool(states) and all(s in EC2_TERMINATED for s in states)


def is_terminated(req: TerminationRequest, ec2, autoscaling, cloudtrail=None) -> bool:
    """True only with positive evidence that the instance is being or has been terminated.

    Reconcile requests must pass `cloudtrail`: there, NotFound alone is not evidence.
    """
    if req.source == "reconcile":
        if cloudtrail is None:
            raise ValueError("reconcile requests need a CloudTrail client")
        return _ec2_terminated(req.instance_id, ec2, cloudtrail)
    if req.lifecycle is None:
        return _ec2_terminated(req.instance_id, ec2)
    try:
        found = autoscaling.describe_auto_scaling_instances(InstanceIds=[req.instance_id])["AutoScalingInstances"]
    except (ClientError, BotoCoreError) as e:
        log.warning("describe_auto_scaling_instances failed for %s: %s", req.instance_id, type(e).__name__)
        return False
    if not found:
        # Not in the ASG any more: could be terminated or detached-and-running, so ask EC2.
        return _ec2_terminated(req.instance_id, ec2)
    return found[0]["LifecycleState"] in ASG_TERMINATING


def complete_lifecycle(ref: LifecycleRef, instance_id: str, autoscaling) -> None:
    """Always CONTINUE; never raise, so the Lambda can never block a scale-in."""
    try:
        autoscaling.complete_lifecycle_action(
            LifecycleHookName=ref.hook_name,
            AutoScalingGroupName=ref.asg_name,
            LifecycleActionToken=ref.action_token,
            LifecycleActionResult="CONTINUE",
            InstanceId=instance_id,
        )
        log.info("completed lifecycle action for %s (CONTINUE)", instance_id)
    except (ClientError, BotoCoreError) as e:
        log.error("complete_lifecycle_action failed for %s: %s", instance_id, e)


def lookup_hostname(instance_id: str, cfg: Config, ec2, ddb) -> str | None:
    """Registered hostname from the EC2 tag or the DynamoDB mapping table; None for the hostname strategy."""
    try:
        if cfg.match_strategy == "tag":
            resp = ec2.describe_instances(InstanceIds=[instance_id])
            for r in resp.get("Reservations", []):
                for i in r.get("Instances", []):
                    for t in i.get("Tags", []):
                        if t["Key"] == cfg.hostname_tag_key:
                            return t["Value"]
        elif cfg.match_strategy == "dynamodb":
            item = ddb.get_item(TableName=cfg.mapping_table, Key={"instance_id": {"S": instance_id}}, ConsistentRead=True).get("Item")
            if item and "hostname" in item:
                return item["hostname"]["S"]
    except (ClientError, BotoCoreError) as e:
        log.warning("hostname lookup (%s) failed for %s: %s", cfg.match_strategy, instance_id, type(e).__name__)
    return None


def live_instance_ids(regions: tuple[str, ...], session) -> set[str] | None:
    """All non-terminated instance IDs in the regions; None if inventory is incomplete for any reason."""
    if not regions:
        return None
    live: set[str] = set()
    for region in regions:
        try:
            pages = session.client("ec2", region_name=region).get_paginator("describe_instances").paginate(
                Filters=[{"Name": "instance-state-name", "Values": LIVE_STATES}])
            for page in pages:
                for r in page.get("Reservations", []):
                    live.update(i["InstanceId"] for i in r.get("Instances", []))
        except Exception as e:  # any failure means "inventory unknown": never treat absence as proof
            log.error("inventory failed in %s: %s", region, type(e).__name__)
            return None
    return live
