# How sophos-deregister works

Reference for both options and all clouds. To install, start from the [README](README.md).

## The problem

Autoscaled servers come and go every day, but their Sophos records do not:

| Situation | Effect on license usage |
|---|---|
| Device **deleted** in Fusion | Stops counting **immediately** |
| VM terminated but **not deleted** | Keeps counting until it has been **offline for more than 30 days** |

A group that replaces 50 VMs a day can show hundreds of phantom servers. Reusing the same hostnames does not help: each
new VM registers a **new** record. The native **Removal of inactive devices** rule helps, but its minimum is 14 days
and it reacts to inactivity, not termination. Deleting a record does not uninstall anything, and a deleted device can
be restored for 30 days. The one thing that must never happen is deleting the record of a VM that is still alive.

## Two modes, two options

```
                 VM terminated                                 schedule / script run
                       │                                              │
   cloud termination event (hook / state change / audit log)        │
                       │                                              │
                       ▼                                              ▼
         ┌────────────────────────────┐            ┌────────────────────────────────┐
         │ event mode                 │            │ reconcile mode                 │
         │ 1. termination evidence    │            │ 1. list servers in allowed     │
         │ 2. find the server: by     │            │    Sophos groups               │
         │    hostname or (AWS) by    │            │ 2. list live VMs (inventory)   │
         │    cloud.instanceId        │            │ 3. orphans: not live, ended    │
         │ 3. safety rules → decision │            │    > N hours, with recorded    │
         │ 4. DELETE (unless dry run) │            │    termination → same steps    │
         └────────────────────────────┘            └────────────────────────────────┘
          Automated option only                      Automated (daily) and Script option
```

- **Automated option:** a function in your cloud runs both modes. Records go away minutes after the VM.
- **Script option:** you run reconcile mode from your machine (`python -m sophos_deregister.cli`) with your own cloud
  CLI login. Nothing is created in the cloud. Records go away at the next run, at least 2 hours after the VM.

1. **Registration.** Each VM installs the Sophos agent at boot into a dedicated server group (`--group`). The code
   then needs a way to tie a Sophos record to a VM:
   - **hostname** (all clouds): the VM registers under a name built from its instance ID or, on Azure, its VM name
     (`--override-hostname`);
   - **`cloud_id`** (AWS): the agent reports the EC2 instance ID itself (`cloud.instanceId`), so any hostname works,
     including fixed names that the group reuses;
   - **tag / table** (AWS, automated option only): the registered hostname is stored at launch in an EC2 tag or a
     DynamoDB item.
2. **Event mode.** When the cloud reports a termination, the function confirms it independently with the cloud API,
   finds the matching record in Sophos, runs the safety rules and deletes the record.
3. **Reconcile mode.** It lists the Sophos servers in the allowed groups and the live VMs. A server whose VM is no
   longer live is deleted only if the cloud records the termination, and only after a waiting period.

Every decision is one JSON line, for audit:
`{"instance_id", "source", "action", "reason", "endpoint_id", "duplicate_ids", "dry_run"}`. `action` is `delete`,
`skip`, `abort` or `error`. The function logs them to the cloud's log service, where aborts and errors raise an alert.
The script prints them and appends them, with a timestamp, to `sophos-deregister-audit.jsonl`, and exits with code 1
on an abort or error.

## Safety rules

A server is deleted only when **all** of these hold. Otherwise the decision is logged and nothing happens.

1. **Termination evidence from the cloud**, never inferred from Sophos. "Not found" is not proof during reconciliation
   (the VM may live in another region, account, project or subscription), and neither is `lastSeenAt` (see
   [Known issues](KNOWN-ISSUES.md#known-issues)).
2. **Exact match.** With the hostname strategy, the name must match exactly, case-insensitive: the Sophos
   `hostnameContains` filter is a substring search, so `i-0abc` never matches `i-0abcd`. With `cloud_id`, the record's
   `cloud.instanceId` must equal the terminated instance. A record whose agent reports another instance is never matched.
3. **No guessing between duplicates.** Several matching records are deleted together only when the agent of **every**
   one reports the terminated instance itself (`cloud.instanceId`): that is a reinstall on the same VM, so all of them
   are stale (`duplicate_ids` in the audit line). Otherwise → `abort "ambiguous match"`.
4. **Allowed group.** The server's group path (e.g. `AWS\ASG-web-prod`) must start with one of the allowed prefixes.
   Servers outside your autoscaling groups are never touched.
5. **Dry run by default.** The function deletes only with `DRY_RUN=false`; the script only with `--apply` and a
   confirmation (or `--yes`).
6. **Reconciliation limits.** The whole inventory must load (any error → no deletions), the recorded termination must be
   older than the waiting period, and at most `MAX_DELETES_PER_RUN` records are deleted per run. No automatic
   retries, so a failed run never deletes a second batch.

A 404 on delete counts as success. The function never blocks a scale-in.

## Common requirements

- **A Sophos API credential** with the least-privileged role that can delete devices (Service Principal Management is
  the expected candidate, not Super Admin; confirm in a lab). Rotate it every 90 days.
  - Automated option: store it as JSON `{"client_id": ..., "client_secret": ...}` in the cloud's secret manager, never
    in a parameter or variable.
  - Script option: type them at the hidden prompt, or set `SOPHOS_CLIENT_ID` and `SOPHOS_CLIENT_SECRET` for the run.
    Scheduled runs read them from a file only the scheduled account can read, or from your secret store.

  Tenant credentials resolve the tenant and data region automatically through `whoami`. Partner and organization
  credentials also need the tenant ID and API host.
- **Outbound HTTPS** to `id.sophos.com`, `api.central.sophos.com` and the tenant's data region host
  (`api-*.central.sophos.com`).
- **Agent install at boot** with the group flag (and the hostname flag for the hostname strategy). Each cloud guide has
  a boot script.
- Keep the native **Removal of inactive devices** rule enabled on the autoscaling groups as the last safety net.

Sophos API calls used: `POST https://id.sophos.com/api/v2/oauth2/token`, `GET /whoami/v1`,
`GET /endpoint/v1/endpoints?type=server&view=full` (with `hostnameContains=…` for the hostname strategy),
`DELETE /endpoint/v1/endpoints/{id}`. 401 refreshes the token once; 429 and 5xx back off for up to 3 attempts.

## Shared settings

| Function (environment variable) | Script (option) | Default | Purpose |
|---|---|---|---|
| `ALLOWED_GROUP_PREFIXES` | `--groups` | — (required) | CSV of Sophos group path prefixes that may be deleted from |
| `HOSTNAME_TEMPLATE` | `--hostname-template` | AWS `{instance_id}`, GCP `gce-{instance_id}`, Azure `az-{instance_id}` | Registered hostname format (hostname strategy) |
| `DRY_RUN` | `--apply` | dry run | Function: only `false`/`False`/`0` enable deletions |
| `MAX_DELETES_PER_RUN` | `--max-deletes` | `25` | Reconciliation blast radius |
| `RECONCILE_MIN_OFFLINE_HOURS` | `--min-hours` | `2` | Wait after the recorded termination (not `lastSeenAt`) |
| `SOPHOS_TENANT_ID` / `SOPHOS_API_HOST` | `--tenant-id` / `--api-host` | from `whoami` | Needed for partner/organization credentials |
| `LOG_LEVEL` | `--verbose` | `INFO` / warnings only | |

Each cloud adds its scope: regions (AWS), projects (GCP) or subscriptions (Azure).

## Repository layout

```
README.md          choose an option and a cloud
HOW-IT-WORKS.md    this file
KNOWN-ISSUES.md    validation status, known issues, limitations, risks
aws/ gcp/ azure/   README.md (choose), SCRIPT.md, AUTOMATED.md, src/, tests/, template or Terraform, lab/
```

In each cloud's `src/sophos_deregister/`, `cli.py` is the script option and the handler modules are the automated
option; both call the same reconciliation. `sophos.py` (API client), `core.py` (orchestration) and `script.py`
(command line) are identical in all folders, and `decision.py` differs by one line (the instance ID pattern). If you
change one copy, change the others.

## Development

Python 3.10+ for the script, 3.12 for the functions, with no third-party runtime dependencies except boto3 on AWS. Run
the tests per folder:

```bash
python -m venv .venv
.venv/bin/pip install pytest boto3        # Windows: .venv\Scripts\pip
cd aws && ../.venv/bin/python -m pytest -q
cd ../gcp && ../.venv/bin/python -m pytest -q
cd ../azure && ../.venv/bin/pip install azure-functions && ../.venv/bin/python -m pytest -q
```
