"""Script-only option for AWS: the reconciliation from your machine, with your AWS CLI credentials.

Creates no AWS resources. Needs Python 3.10+, boto3 (pip install boto3), a profile or credentials that allow
ec2:DescribeInstances and cloudtrail:LookupEvents in each region.

    python -m sophos_deregister.cli --regions us-east-1[,<region>] --groups "AWS\\" [--profile <p>] [--apply]
"""
from __future__ import annotations

import sys

import boto3

from . import script
from .handler import _reconcile


def _session(profile_name: str | None):
    return boto3.session.Session(profile_name=profile_name)


def main(argv: list[str] | None = None, **kw) -> int:
    p = script.parser("Delete the Sophos server records of terminated EC2 instances (dry run unless --apply).",
                      "--regions", "Regions to inventory, comma-separated")
    p.add_argument("--profile", help="AWS CLI profile (default: the standard credential chain)")
    # tag/dynamodb mappings give no instance id from a Sophos record, so reconciliation cannot use them.
    p.add_argument("--match-strategy", choices=("hostname", "cloud_id"), default="hostname",
                   help="hostname: registered as the instance id (default); cloud_id: any hostname, matched by the "
                        "instance id the agent reports")
    args = p.parse_args(argv)
    env = {**script.common_env(args), "RECONCILE_REGIONS": args.regions, "MATCH_STRATEGY": args.match_strategy,
           # The credential comes from the environment or a prompt, not Secrets Manager.
           "SOPHOS_SECRET_ARN": "cli-prompt"}
    session = _session(args.profile)
    return script.run(args, env, lambda cfg, sophos: _reconcile(cfg, session, sophos), **kw)


if __name__ == "__main__":
    sys.exit(main())
