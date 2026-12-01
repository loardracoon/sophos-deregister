# sophos-deregister

> [!IMPORTANT]
> **Unofficial example. This is not a Sophos product.** This repository shows one way to approach auto-scaling in
> public clouds with Sophos XDR (Sophos Fusion, formerly Sophos Central). It is not developed, endorsed or supported by
> Sophos, and it comes with no warranty (see [LICENSE](LICENSE)). Treat it as a reference to review, adapt and validate
> in a lab account and a test tenant before you point it at production. Read [Known issues](#known-issues),
> [Limitations](#limitations) and [Risks](#risks) first.

Removes the Sophos Fusion **server** record of a cloud VM as soon as the VM is terminated, so its license is released
immediately. It replaces the cloud sync that ended with Cloud Optix's end of life.

| Cloud | Folder | Runtime | Deployment |
|---|---|---|---|
| AWS (EC2, Auto Scaling groups) | [`aws/`](aws/README.md) | Lambda, Python 3.12 | AWS SAM |
| Google Cloud (Compute Engine, managed instance groups) | [`gcp/`](gcp/README.md) | Cloud Functions gen2, Python 3.12 | Terraform |
| Azure (VM Scale Sets in Flexible orchestration, VMs) | [`azure/`](azure/README.md) | Azure Functions, Python 3.12 | Terraform |

Each folder is **self-contained**: its own code, tests, template and README. Deploy only the one you need.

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

## How it works

```
                 VM terminated                                 daily schedule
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
```

1. **Registration.** Each VM installs the Sophos agent at boot into a dedicated server group (`--group`). The function
   then needs a way to tie a Sophos record to a VM:
   - **hostname** (all clouds): the VM registers under a name built from its instance ID or, on Azure, its VM name
     (`--override-hostname`);
   - **`cloud_id`** (AWS): the agent reports the EC2 instance ID itself (`cloud.instanceId`), so any hostname works,
     including fixed names that the group reuses;
   - **tag / table** (AWS): the registered hostname is stored at launch in an EC2 tag or a DynamoDB item.
2. **Event mode.** When the cloud reports a termination, the function confirms it independently with the cloud API,
   finds the matching record in Sophos, runs the safety rules and deletes the record.
3. **Reconcile mode.** Once a day it lists the Sophos servers in the allowed groups and the live VMs. A server whose VM is
   no longer live is deleted only if the cloud records the termination, and only after a waiting period. This catches
   anything the event path missed.

Every decision is logged as one JSON line, for audit:
`{"instance_id", "source", "action", "reason", "endpoint_id", "duplicate_ids", "dry_run"}`. `action` is `delete`,
`skip`, `abort` or `error`. Aborts and errors fail the invocation and raise an alert.

## Safety rules

A server is deleted only when **all** of these hold. Otherwise the function logs the decision and does nothing.

1. **Termination evidence from the cloud**, never inferred from Sophos. "Not found" is not proof during reconciliation
   (the VM may live in another region, account, project or subscription), and neither is `lastSeenAt` (see [Known issues](#known-issues)).
2. **Exact match.** With the hostname strategy, the name must match exactly, case-insensitive: the Sophos
   `hostnameContains` filter is a substring search, so `i-0abc` never matches `i-0abcd`. With `cloud_id`, the record's
   `cloud.instanceId` must equal the terminated instance. A record whose agent reports another instance is never matched.
3. **No guessing between duplicates.** Several matching records are deleted together only when the agent of **every**
   one reports the terminated instance itself (`cloud.instanceId`): that is a reinstall on the same VM, so all of them
   are stale (`duplicate_ids` in the audit line). Otherwise → `abort "ambiguous match"` + alert.
4. **Allowed group.** The server's group path (e.g. `AWS\ASG-web-prod`) must start with one of
   `ALLOWED_GROUP_PREFIXES`. Servers outside your autoscaling groups are never touched.
5. **Dry run by default.** Real deletions need `DRY_RUN=false`, set explicitly after a lab run.
6. **Reconciliation limits.** The whole inventory must load (any error → no deletions), the recorded termination must be
   older than `RECONCILE_MIN_OFFLINE_HOURS`, and at most `MAX_DELETES_PER_RUN` records are deleted per day. No automatic
   retries, so a failed run never deletes a second batch.

A 404 on delete counts as success. The function never blocks a scale-in.

## Common requirements

- **A Sophos API credential** with the least-privileged role that can delete devices (Service Principal Management is
  the expected candidate, not Super Admin; confirm in a lab). Store it as JSON `{"client_id": ..., "client_secret": ...}`
  in the cloud's secret manager, never in a parameter or variable. Rotate it every 90 days.
  Tenant credentials resolve the tenant and data region automatically through `whoami`. Partner and organization
  credentials also need `SOPHOS_TENANT_ID` and `SOPHOS_API_HOST`.
- **Outbound HTTPS** from the function to `id.sophos.com`, `api.central.sophos.com` and the tenant's data region host
  (`api-*.central.sophos.com`).
- **Agent install at boot** with the group flag (and the hostname flag for the hostname strategy). Each cloud README has
  a boot script.
- Keep the native **Removal of inactive devices** rule enabled on the autoscaling groups as the last safety net.

Sophos API calls used: `POST https://id.sophos.com/api/v2/oauth2/token`, `GET /whoami/v1`,
`GET /endpoint/v1/endpoints?type=server&view=full` (with `hostnameContains=…` for the hostname strategy),
`DELETE /endpoint/v1/endpoints/{id}`. 401 refreshes the token once; 429 and 5xx back off for up to 3 attempts.

## Shared settings

All clouds read these environment variables (each folder adds its own):

| Variable | Default | Purpose |
|---|---|---|
| `ALLOWED_GROUP_PREFIXES` | — (required) | CSV of Sophos group path prefixes the function may delete from |
| `HOSTNAME_TEMPLATE` | AWS `{instance_id}`, GCP `gce-{instance_id}`, Azure `az-{instance_id}` | Registered hostname format (hostname strategy) |
| `DRY_RUN` | `true` | Only `false`/`False`/`0` enable deletions |
| `MAX_DELETES_PER_RUN` | `25` | Reconciliation blast radius |
| `RECONCILE_MIN_OFFLINE_HOURS` | `2` | Reconciliation waits this long after the recorded termination (not `lastSeenAt`) |
| `SOPHOS_TENANT_ID` / `SOPHOS_API_HOST` | from `whoami` | Needed for partner/organization credentials |
| `LOG_LEVEL` | `INFO` | |

## Validation status

| Cloud | What has been checked |
|---|---|
| AWS | Unit tests. Deployed in a lab account with Amazon Linux 2023 instances: lifecycle-hook, state-change and reconcile paths, dry run and real deletion, hostname and `cloud_id` strategies, fixed reused names, idempotent second events. Windows instances and the CloudTrail fallback (terminations older than EC2's retention) were not exercised. |
| Google Cloud | Unit tests and `terraform validate` only. **Not yet deployed end to end.** |
| Azure | Unit tests. Deployed in a lab subscription (Flex Consumption) with an Ubuntu 22.04 Flexible scale set: scale-out and scale-in, direct VM delete, reconcile (Activity Log evidence and the 2 h wait), dry run and real deletion. Duplicate records, reconciliation deletes, watched subscriptions other than the function's own, and Windows were not exercised. |

## Known issues

Behaviors observed in tests or not stated in the Sophos API documentation. The code is written around them, but they can
change without notice.

- **Reusing a hostname does not reuse the Sophos record.** Every new VM registers a new record, even with the same name,
  so groups with fixed names accumulate records with the same hostname. Use `cloud_id` on AWS for that case.
- **`lastSeenAt` and `health` are not liveness signals.** Records of instances that were already terminated have shown a
  `lastSeenAt` later than the termination and `health=good`. The function never uses them as evidence.
- **Undocumented API details the code relies on:**
  - The group path is built from `groupHierarchy`, because the docs do not say whether `group.name` is a full path.
  - `cloud.instanceId` is documented for AWS and Azure only.
  - The case sensitivity of `hostnameContains` is not documented, so exact matching is done client-side.
  - A 404 on `DELETE` is not documented; it is treated as "already deleted".
- **The termination time on AWS comes from parsing EC2's `StateTransitionReason` text.** If its format changes,
  reconciliation counts the wait from "now" and later falls back to CloudTrail. Deletions get delayed; they never happen
  early.
- **License usage lags.** The Sophos Licensing API reflected changes within minutes in tests, but the refresh schedule is
  not documented. Check usage in Fusion rather than assuming it is real time.

## Limitations

- **One Sophos tenant per deployment, server records only** (`type=server`). Workstations and other device types are
  out of scope.
- **The agent must be installed at boot.** Images with the agent already registered (gold images that keep the agent
  identity, or a baked `--override-hostname`) produce clones that this function cannot tell apart. It aborts instead of
  deleting.
- **Reconciliation needs an instance ID it can read from the Sophos record:** the hostname strategy (all clouds) or
  `cloud_id` (AWS). With the AWS tag or DynamoDB strategies, reconciliation is skipped.
- **Evidence has a retention window:** CloudTrail keeps 90 days (AWS), the Admin Activity audit log 400 days (GCP)
  and the Activity Log 90 days (Azure).
  Older terminations are left to the native inactive-device rule.
- **No automatic retries.** A failed event raises an alert (and lands in a DLQ on AWS); the next daily reconciliation
  picks it up.
- **API rate limits.** Sophos enforces 100 calls per minute per credential. Listing all servers (`cloud_id`,
  reconciliation) costs pages in proportion to tenant size, so large tenants with big scale-in bursts may hit 429s,
  which are retried at most 3 times.
- **Windows is not validated.** Neither the Windows installer flags (they vary between versions) nor the Windows agent
  reporting `cloud.instanceId` have been tested.
- Cloud-specific limits are in [aws/README.md](aws/README.md#known-issues-and-limitations),
  [gcp/README.md](gcp/README.md#known-issues-and-limitations) and [azure/README.md](azure/README.md#known-issues-and-limitations).

## Risks

- **Deleting the record of a live VM.** On Windows, deleting a device also turns off its protection (the agent stays
  installed). A deleted record can be restored for 30 days. The safety rules make this unlikely, so the remaining risk
  comes mostly from **configuration**:
  - an `ALLOWED_GROUP_PREFIXES` that is too broad: `AWS` also matches `AWSLegacy\…`, so end prefixes with `\`;
  - several accounts, regions, projects or subscriptions sharing one tenant and one group prefix;
  - a hostname template that also matches non-autoscaled servers.
- **The API credential can delete any device in the tenant.** The group allow-list is enforced by this code, not by
  Sophos. Use the least-privileged role, keep the credential in the secret manager, rotate it, and restrict who can
  change the function's code or configuration.
- **The installer URL contains the tenant's registration token.** Keep it in a parameter or secret store, never in
  plain user data or startup scripts.
- **License and billing assumptions.** This function lowers the counted usage. It does not change how your contract
  measures ephemeral servers (peak vs average), so confirm that with Sophos or your partner.
- **Provider changes.** Changes in the Sophos API or in cloud event formats can break matching or evidence. Most such
  failures are fail-safe (`skip` or `abort`), but re-run the lab after platform updates; unit tests cannot catch
  them.
- **Cost.** Small but not zero: functions, logs, alarms, secrets, KMS (AWS) and schedulers.

## Repository layout

```
aws/     Lambda + SAM template, tests, lab script     → aws/README.md
gcp/     Cloud Function + Terraform, tests, lab script → gcp/README.md
azure/   Azure Functions + Terraform, tests, lab script → azure/README.md
```

`sophos.py` (API client) and `core.py` (orchestration) are identical in all folders, and `decision.py` differs by one
line (the instance ID pattern). If you change one copy, change the others.

## Development

Python 3.12+, with no third-party runtime dependencies (AWS uses the boto3 bundled with Lambda). Run the tests per folder:

```bash
python -m venv .venv
.venv/bin/pip install pytest boto3        # Windows: .venv\Scripts\pip
cd aws && ../.venv/bin/python -m pytest -q
cd ../gcp && ../.venv/bin/python -m pytest -q
cd ../azure && ../.venv/bin/pip install azure-functions && ../.venv/bin/python -m pytest -q
```

## License

MIT. See [LICENSE](LICENSE). Provided as is, without warranty or support. Sophos, Sophos Central, Sophos Fusion and
Sophos XDR are trademarks of Sophos Ltd; AWS, Google Cloud and Microsoft Azure are trademarks of their owners. This project is not
affiliated with them.
