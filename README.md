# sophos-deregister

Removes the Sophos Fusion (formerly Sophos Central) **server** record of a cloud VM as soon as the VM is terminated,
so its license is released immediately. It replaces the cloud sync that ended with Cloud Optix's end of life.

| Cloud | Folder | Runtime | Deployment |
|---|---|---|---|
| AWS (EC2, Auto Scaling groups) | [`aws/`](aws/README.md) | Lambda, Python 3.12 | AWS SAM |
| Google Cloud (Compute Engine, managed instance groups) | [`gcp/`](gcp/README.md) | Cloud Functions gen2, Python 3.12 | Terraform |

Each folder is **self-contained**: its own code, tests, template and README. Deploy only the one you need.

## The problem

Autoscaled servers come and go every day, but their Sophos records do not:

| Situation | Effect on license usage |
|---|---|
| Device **deleted** in Fusion | Stops counting **immediately** |
| VM terminated but **not deleted** | Keeps counting until it has been **offline for more than 30 days** |

A group that replaces 50 VMs a day can show hundreds of phantom servers. The native
**Removal of inactive devices** rule helps, but its minimum is 14 days and it reacts to inactivity, not termination.
Deleting a record does not uninstall anything, and a deleted device can be restored for 30 days. The one thing that must
never happen is deleting the record of a VM that is still alive.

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
         │ 2. expected hostname       │            │    Sophos groups               │
         │ 3. find server in Sophos   │            │ 2. list live VMs (inventory)   │
         │ 4. safety rules → decision │            │ 3. orphans: not live, ended    │
         │ 5. DELETE (unless dry run) │            │    > N hours, with recorded    │
         └────────────────────────────┘            │    termination → same steps    │
                                                   └────────────────────────────────┘
```

1. **Registration.** Each VM installs the Sophos agent at boot into a dedicated server group (`--group`) and registers
   under a hostname built from its **cloud instance ID** (`--override-hostname`). That makes the cloud ↔ Sophos mapping
   exact and predictable.
2. **Event mode.** When the cloud reports a termination, the function confirms it independently with the cloud API,
   looks the server up in Sophos by hostname, runs the safety rules and deletes the record.
3. **Reconcile mode.** Once a day it lists the Sophos servers in the allowed groups and the live VMs. A server whose VM is
   no longer live is deleted only if the cloud audit trail records the termination. This catches anything the event
   path missed.

Every decision is logged as one JSON line, for audit:
`{"instance_id", "source", "action", "reason", "endpoint_id", "duplicate_ids", "dry_run"}`. `action` is `delete`, `skip`, `abort` or
`error`. Aborts and errors fail the invocation and raise an alert.

## Safety rules

A server is deleted only when **all** of these hold. Otherwise the function logs the decision and does nothing.

1. **Termination evidence from the cloud**, never inferred from Sophos. "Not found" is not proof during reconciliation
   (the VM may live in another region, account or project), and neither is `lastSeenAt`: Central can refresh it, and
   keep `health=good`, on records whose instance is already terminated.
2. **Exact hostname match**, case-insensitive. The Sophos `hostnameContains` filter is a substring search, so
   `i-0abc` never matches `i-0abcd`.
3. **No guessing between duplicates.** Several servers with the same hostname are deleted together only when the
   agent of **every** one reports the terminated instance itself (`cloud.instanceId`): that is a reinstall on the same
   VM, so all of them are stale (`duplicate_ids` in the audit line). Otherwise (a clone of an image with the agent baked
   in, a reused static name, or a record without `cloud.instanceId`) → `abort "ambiguous match"` + alert.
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
- **Agent install with group and hostname flags**. Each cloud README has a boot script.
- Keep the native **Removal of inactive devices** rule enabled on the autoscaling groups as the last safety net.

Sophos API calls used: `POST https://id.sophos.com/api/v2/oauth2/token`, `GET /whoami/v1`,
`GET /endpoint/v1/endpoints?type=server&hostnameContains=…&view=full`, `DELETE /endpoint/v1/endpoints/{id}`.
401 refreshes the token once; 429 and 5xx back off for up to 3 attempts.

## Shared settings

Both clouds read these environment variables (each folder adds its own):

| Variable | Default | Purpose |
|---|---|---|
| `ALLOWED_GROUP_PREFIXES` | — (required) | CSV of Sophos group path prefixes the function may delete from |
| `HOSTNAME_TEMPLATE` | AWS `{instance_id}`, GCP `gce-{instance_id}` | Registered hostname format |
| `DRY_RUN` | `true` | Only `false`/`False`/`0` enable deletions |
| `MAX_DELETES_PER_RUN` | `25` | Reconciliation blast radius |
| `RECONCILE_MIN_OFFLINE_HOURS` | `2` | Reconciliation waits this long after the recorded termination (not `lastSeenAt`) |
| `SOPHOS_TENANT_ID` / `SOPHOS_API_HOST` | from `whoami` | Needed for partner/organization credentials |
| `LOG_LEVEL` | `INFO` | |

## Repository layout

```
aws/   Lambda + SAM template, tests          → aws/README.md
gcp/   Cloud Function + Terraform, tests     → gcp/README.md
```

`sophos.py` (API client) and `core.py` (orchestration) are identical in both folders, and `decision.py` differs by one
line (the instance ID pattern). If you change one copy, change the other.

## Development

Python 3.12+, with no third-party runtime dependencies (AWS uses the boto3 bundled with Lambda). Run the tests per folder:

```bash
python -m venv .venv
.venv/bin/pip install pytest boto3        # Windows: .venv\Scripts\pip
cd aws && ../.venv/bin/python -m pytest -q
cd ../gcp && ../.venv/bin/python -m pytest -q
```

## License

MIT. See [LICENSE](LICENSE).
