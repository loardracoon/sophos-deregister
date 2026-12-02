"""Script-only option for Azure: the reconciliation from your machine, with your Azure CLI login.

Creates no Azure resources. Needs Python 3.10+, the Azure CLI (az login) and Reader on the subscriptions.

    python -m sophos_deregister.cli --subscriptions <id>[,<id>] --groups "AZURE\\" [--apply]
"""
from __future__ import annotations

import shutil
import subprocess
import sys

from . import script
from .azure import AzureApiError, AzureClient
from .azure_handler import _reconcile


class CliAzureClient(AzureClient):
    """Tokens from `az account get-access-token` instead of the Function App's managed identity."""

    def __init__(self, run=subprocess.run):
        super().__init__(env={})
        self._run, self._cli_tokens = run, {}

    def _token(self, resource: str) -> str:
        # shortcut: one token per resource per run (valid for at least 5 min); refresh if runs ever take longer.
        if resource not in self._cli_tokens:
            cmd = [shutil.which("az") or "az", "account", "get-access-token", "--resource", resource,
                   "--query", "accessToken", "-o", "tsv"]
            try:
                self._cli_tokens[resource] = self._run(cmd, capture_output=True, text=True, check=True).stdout.strip()
            except (OSError, subprocess.CalledProcessError) as e:
                raise AzureApiError(f"az account get-access-token failed ({type(e).__name__}); run az login") from None
        return self._cli_tokens[resource]


def main(argv: list[str] | None = None, **kw) -> int:
    args = script.parser("Delete the Sophos server records of deleted Azure VMs (dry run unless --apply).",
                         "--subscriptions", "Subscription IDs to inventory, comma-separated").parse_args(argv)
    env = {**script.common_env(args), "RECONCILE_SUBSCRIPTIONS": args.subscriptions,
           # The credential comes from the environment or a prompt; this only satisfies the Key Vault URI check.
           "SOPHOS_SECRET": "https://cli-prompt.vault.azure.net/secrets/unused"}
    client = CliAzureClient()
    return script.run(args, env, lambda cfg, sophos: _reconcile(cfg, client, sophos), **kw)


if __name__ == "__main__":
    sys.exit(main())
