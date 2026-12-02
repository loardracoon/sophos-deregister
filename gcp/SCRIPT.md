# Google Cloud: script option

A command you run from your machine. It lists your Compute Engine VMs and the Admin Activity audit log with **your own
`gcloud` login**, finds the Sophos server records of VMs that were deleted, and deletes them after you confirm. **It
creates nothing in Google Cloud**, so it adds nothing to your bill. Records go away at the next run, at least 2 hours
after the VM. For removal within minutes, use the [automated option](AUTOMATED.md).

## 1. Prerequisites

- **Python 3.10+** and the **gcloud CLI**, logged in (`gcloud auth login`). No Python packages to install.
- On each project to check: `compute.instances.list` and `logging.logEntries.list` (the `roles/compute.viewer` and
  `roles/logging.viewer` roles cover them).
- A **Sophos API credential** (client ID and secret) with a role that can delete devices. See
  [Common requirements](../HOW-IT-WORKS.md#common-requirements).
- This repository, downloaded or cloned. Only the `gcp/` folder is used.

## 2. Register the VMs with a predictable name

The script recognises a Sophos record by its hostname: `gce-<numeric instance ID>`. The ID is never reused, unlike VM
names (managed instance groups recreate VMs under the same name). Install the agent at boot with
`--override-hostname` and a dedicated group, for example in the instance template's `startup-script`:

```bash
#!/bin/bash
set -euo pipefail
[ -d /opt/sophos-spl ] && exit 0
# The installer URL contains your tenant's registration token: keep it in Secret Manager, not in plain metadata.
# The VM's service account needs roles/secretmanager.secretAccessor on that secret.
URL=$(gcloud secrets versions access latest --secret=sophos-linux-installer-url)
IID=$(curl -s -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/id)
cd /tmp && curl -sSLo SophosSetup.sh "$URL" && chmod +x SophosSetup.sh
./SophosSetup.sh --group='GCP\MIG-web-prod' --products=antivirus,xdr --override-hostname="gce-$IID"
```

You need this step with either option. VMs that registered under another name are never touched (`skip not found`).

## 3. First run: dry run

```powershell
cd gcp/src
python -m sophos_deregister.cli --projects <project-id> --groups "GCP\"
```

It asks for the Sophos client ID and secret (hidden). To skip the prompt, set `SOPHOS_CLIENT_ID` and
`SOPHOS_CLIENT_SECRET` in the session first. Several projects: `--projects <id1>,<id2>`.

Example output:

```
DRY RUN  delete  1234567890123456789                      exact match  0f6c2c1e-…
DRY RUN  skip    9876543210987654321                      no termination evidence
```

| Action | Meaning | What to do |
|---|---|---|
| `delete` | The VM is gone (audit log) and exactly one record in an allowed group matches | Nothing: this is what `--apply` deletes |
| `skip` | `not found`: no matching record. `no termination evidence`: the VM is not live in the listed projects, but its delete is not in their audit log (another project?) | Add the project, or nothing |
| `abort` | `group not allowed`, `ambiguous match` or `inventory unknown` (a project could not be listed) | Check before applying; the exit code is 1 |

VMs deleted less than 2 hours ago are not listed yet (`--verbose` shows them waiting). Every run appends its decisions
to `sophos-deregister-audit.jsonl` in the current folder (`--audit-file` to change).

## 4. Delete for real

```powershell
python -m sophos_deregister.cli --projects <project-id> --groups "GCP\" --apply
```

It shows the dry-run result, asks you to type `yes`, then runs the same checks again and deletes. At most 25 records
per run (`--max-deletes`).

## 5. Run it on a schedule (optional)

The audit log keeps deletes for 400 days; weekly or daily runs are typical. Unattended runs need `--yes`, a gcloud
login that needs no prompt (a service account, or the attached service account of the VM that runs it) and the Sophos
credential in `SOPHOS_CLIENT_ID` / `SOPHOS_CLIENT_SECRET` from a file only that account can read, or from your secret
store.

- **Linux (cron):** `0 5 * * * cd /opt/sophos-deregister/gcp/src && . /etc/sophos-deregister.env && python3 -m sophos_deregister.cli --projects <id> --groups 'GCP\' --apply --yes`
- **Windows:** a Task Scheduler task that runs `pwsh -File run.ps1`, where `run.ps1` sets the variables and runs the
  same command.

## 6. Undo

Restore a deleted server within 30 days from the Fusion report *Restore deleted devices and recover Tamper Protection
passwords*. The script leaves nothing in Google Cloud to remove.

## Options

`python -m sophos_deregister.cli --help` lists them: `--hostname-template` (default `gce-{instance_id}`),
`--min-hours` (default 2), `--max-deletes` (default 25), `--tenant-id` / `--api-host` (partner or organization
credentials), `--audit-file`, `--verbose`. Details in [HOW-IT-WORKS.md](../HOW-IT-WORKS.md#shared-settings); limits
and risks in [KNOWN-ISSUES.md](../KNOWN-ISSUES.md) and the Google Cloud-specific ones in
[AUTOMATED.md](AUTOMATED.md#known-issues-and-limitations).
