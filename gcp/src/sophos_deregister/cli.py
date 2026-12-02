"""Script-only option for Google Cloud: the reconciliation from your machine, with your gcloud login.

Creates no Google Cloud resources. Needs Python 3.10+, the gcloud CLI (gcloud auth login) and, on each project,
compute.instances.list and logging.logEntries.list (roles/compute.viewer + roles/logging.viewer).

    python -m sophos_deregister.cli --projects <id>[,<id>] --groups "GCP\\" [--apply]
"""
from __future__ import annotations

import shutil
import subprocess
import sys

from . import script
from .gcp import GcpApiError, GcpClient
from .gcp_handler import _reconcile


class CliGcpClient(GcpClient):
    """Token from `gcloud auth print-access-token` instead of the metadata server."""

    def __init__(self, run=subprocess.run):
        super().__init__()
        self._run, self._cli_token = run, None

    def _access_token(self) -> str:
        # shortcut: one token per run (valid for about an hour); refresh if runs ever take longer.
        if self._cli_token is None:
            cmd = [shutil.which("gcloud") or "gcloud", "auth", "print-access-token"]
            try:
                self._cli_token = self._run(cmd, capture_output=True, text=True, check=True).stdout.strip()
            except (OSError, subprocess.CalledProcessError) as e:
                raise GcpApiError(f"gcloud auth print-access-token failed ({type(e).__name__}); run gcloud auth login") from None
        return self._cli_token


def main(argv: list[str] | None = None, **kw) -> int:
    args = script.parser("Delete the Sophos server records of deleted Compute Engine VMs (dry run unless --apply).",
                         "--projects", "Project IDs to inventory, comma-separated").parse_args(argv)
    env = {**script.common_env(args), "RECONCILE_PROJECTS": args.projects,
           # The credential comes from the environment or a prompt; this only satisfies the Secret Manager name check.
           "SOPHOS_SECRET": "projects/cli-prompt/secrets/unused/versions/latest"}
    client = CliGcpClient()
    return script.run(args, env, lambda cfg, sophos: _reconcile(cfg, client, sophos), **kw)


if __name__ == "__main__":
    sys.exit(main())
