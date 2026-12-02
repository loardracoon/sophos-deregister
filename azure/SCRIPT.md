# Azure: script option

A command you run from your machine. It lists your VMs and the Activity Log with **your own `az login`**, finds the
Sophos server records of VMs that were deleted, and deletes them after you confirm. **It creates nothing in Azure**,
so it adds nothing to your Azure bill. Records go away at the next run, at least 2 hours after the VM. For removal within
seconds, use the [automated option](AUTOMATED.md).

## 1. Prerequisites

- **Python 3.10+** and the **Azure CLI**, logged in (`az login`). No Python packages to install.
- **Reader** on each subscription to check (it covers listing VMs and reading the Activity Log).
- A **Sophos API credential** (client ID and secret) with a role that can delete devices. See
  [Common requirements](../HOW-IT-WORKS.md#common-requirements).
- This repository, downloaded or cloned. Only the `azure/` folder is used.

## 2. Register the VMs with a predictable name

The script recognises a Sophos record by its hostname: `az-<VM resource name>`. Install the agent at boot with
`--override-hostname` and a dedicated group, for example in the scale set's custom data:

```bash
#!/bin/bash
set -euo pipefail
[ -d /opt/sophos-spl ] && exit 0
IMDS=http://169.254.169.254/metadata
NAME=$(curl -s -H Metadata:true "$IMDS/instance/compute/name?api-version=2021-02-01&format=text")
# The installer URL contains your tenant's registration token: keep it in Key Vault, not in plain custom data.
# The VM's managed identity needs "Key Vault Secrets User" on that secret.
TOKEN=$(curl -s -H Metadata:true "$IMDS/identity/oauth2/token?api-version=2018-02-01&resource=https%3A%2F%2Fvault.azure.net" \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
URL=$(curl -s -H "Authorization: Bearer $TOKEN" "https://<vault>.vault.azure.net/secrets/sophos-linux-installer-url?api-version=7.4" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["value"])')
cd /tmp && curl -sSLo SophosSetup.sh "$URL" && chmod +x SophosSetup.sh
./SophosSetup.sh --group='AZURE\VMSS-web-prod' --products=antivirus,xdr --override-hostname="az-$NAME"
```

You need this step with either option. VMs that registered under another name are never touched (`skip not found`).

## 3. First run: dry run

```powershell
cd azure/src
python -m sophos_deregister.cli --subscriptions <subscription-id> --groups "AZURE\"
```

It asks for the Sophos client ID and secret (hidden). To skip the prompt, set `SOPHOS_CLIENT_ID` and
`SOPHOS_CLIENT_SECRET` in the session first. Several subscriptions: `--subscriptions <id1>,<id2>`.

Example output:

```
DRY RUN  delete  sdrlab_a4afa3ed                          exact match  0f6c2c1e-…
DRY RUN  skip    web01                                    not found
```

| Action | Meaning | What to do |
|---|---|---|
| `delete` | The VM is gone (Activity Log) and exactly one record in an allowed group matches | Nothing: this is what `--apply` deletes |
| `skip` | `not found`: no record with that name. `no termination evidence`: no delete in the Activity Log (yet: it lags ~90 s, and keeps 90 days) | Nothing |
| `abort` | `group not allowed`, `ambiguous match` or `inventory unknown` (a subscription could not be listed) | Check before applying; the exit code is 1 |

VMs deleted less than 2 hours ago are not listed yet (`--verbose` shows them waiting). Every run appends its decisions
to `sophos-deregister-audit.jsonl` in the current folder (`--audit-file` to change).

## 4. Delete for real

```powershell
python -m sophos_deregister.cli --subscriptions <subscription-id> --groups "AZURE\" --apply
```

It shows the dry-run result, asks you to type `yes`, then runs the same checks again and deletes. At most 25 records
per run (`--max-deletes`).

## 5. Run it on a schedule (optional)

Run it at least every 80 days, or the Activity Log no longer holds the deletes; weekly or daily is typical. Unattended
runs need `--yes`, a non-interactive Azure login (a service principal or the managed identity of the VM that runs it,
with Reader) and the Sophos credential in `SOPHOS_CLIENT_ID` / `SOPHOS_CLIENT_SECRET` from a file only that account can
read, or from your secret store.

- **Linux (cron):** `0 5 * * * cd /opt/sophos-deregister/azure/src && . /etc/sophos-deregister.env && python3 -m sophos_deregister.cli --subscriptions <id> --groups 'AZURE\' --apply --yes`
- **Windows:** a Task Scheduler task that runs `pwsh -File run.ps1`, where `run.ps1` sets the variables and runs the
  same command.

## 6. Undo

Restore a deleted server within 30 days from the Fusion report *Restore deleted devices and recover Tamper Protection
passwords*. The script leaves nothing in Azure to remove.

## Options

`python -m sophos_deregister.cli --help` lists them: `--hostname-template` (default `az-{instance_id}`),
`--min-hours` (default 2), `--max-deletes` (default 25), `--tenant-id` / `--api-host` (partner or organization
credentials), `--audit-file`, `--verbose`. Details in [HOW-IT-WORKS.md](../HOW-IT-WORKS.md#shared-settings); limits
and risks in [KNOWN-ISSUES.md](../KNOWN-ISSUES.md) and the Azure-specific ones in
[AUTOMATED.md](AUTOMATED.md#known-issues-and-limitations) (reused VM names, Uniform scale sets, Windows).
