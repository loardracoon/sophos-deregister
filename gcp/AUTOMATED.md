# Google Cloud: automated option

A Cloud Function (gen2, Python 3.12), deployed with Terraform, removes the record minutes after the VM is deleted, and
reconciles daily. Costs a little in your project (function, log sink, Pub/Sub, scheduler, secret). Prefer nothing in
the cloud? Use the [script option](SCRIPT.md). How the code decides: [HOW-IT-WORKS.md](../HOW-IT-WORKS.md).

> [!IMPORTANT]
> Unofficial example, not a Sophos product and not supported by Sophos. Validate it in a lab before production, and
> read [Known issues, limitations and risks](../KNOWN-ISSUES.md).

## Triggers

| Trigger | Covers |
|---|---|
| Admin Activity audit log entry for a **completed** `compute.instances.delete`, routed by a Logging sink to Pub/Sub | MIG scale-in, autohealing and `recreate-instances`, manual delete, Spot VMs with the `DELETE` action |
| Daily Cloud Scheduler job → same topic, payload `{"detail-type": "Scheduled Event"}` | Reconciliation: anything the event path missed |

Managed instance groups have no terminate hook, so there is nothing to complete or hold. Spot VMs with the `STOP` action
are stopped, not deleted, and keep their Sophos record.

**Termination evidence on GCP.** Event path: `instances.get` returns 404, or the name now belongs to a VM with another
numeric ID (MIG recreate). Reconciliation: the Admin Activity audit log (400-day retention) holds a completed delete for
that instance ID in a watched project.

## Matching key: the numeric instance ID

MIG autohealing and `recreate-instances` **reuse the instance name**, so the name is never a safe key. Register each VM
with its **numeric instance ID**, which is never reused: `--override-hostname=gce-<id>` (default template
`gce-{instance_id}`).

Matching is by hostname only: when the delete entry arrives the VM is gone, so there are no labels to read. Windows VMs
(15-character NetBIOS names) are not covered by the event path; rely on the native inactive-device rule for them.

## Agent install (startup script)

Instance template metadata `startup-script`:

```bash
#!/bin/bash
set -euo pipefail
# Installer URL kept in Secret Manager (it contains the tenant token); the VM service account needs secretAccessor
URL=$(gcloud secrets versions access latest --secret=sophos-linux-installer-url)
IID=$(curl -s -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/id)
cd /tmp && curl -sSLo SophosSetup.sh "$URL" && chmod +x SophosSetup.sh
./SophosSetup.sh --group='GCP\MIG-web-prod' --products=antivirus,xdr \
                 --override-hostname="gce-$IID"
```

Startup scripts run on every boot. Guard the install (e.g. skip when `/opt/sophos-spl` exists) if the VM keeps its disk
across restarts.

## What Terraform creates

| Resource | AWS equivalent |
|---|---|
| Cloud Functions gen2, 256 MB, 300 s, `max_instance_count = 5`, internal ingress | Lambda with reserved concurrency 5 |
| Logging sink per watched project → Pub/Sub topic → Eventarc trigger | EventBridge rules |
| Cloud Scheduler job → same topic | EventBridge Scheduler |
| Secret Manager secret (no value) | Secrets Manager + KMS |
| Service account + custom role `compute.instances.get/list`, `logging.logEntries.list` in each watched project | IAM role |
| `RETRY_POLICY_DO_NOT_RETRY` | `MaximumRetryAttempts: 0` (no DLQ copy on GCP; failures are logged with the instance ID) |
| Log-based metric (severity ≥ ERROR) + alert policy + optional e-mail channel | CloudWatch alarms + SNS |
| Dedicated log bucket, 365 days | Log group, 365 days |

## Deploy

```bash
cd gcp/terraform
terraform init
terraform apply -var project_id=<project> -var 'allowed_group_prefixes=GCP\'   # dry_run defaults to "true"

# Store the Sophos credential (never as a Terraform variable)
printf '{"client_id":"...","client_secret":"..."}' | \
  gcloud secrets versions add sophos-deregister-api-credential --data-file=- --project <project>
```

`watched_projects` lists other projects whose VM deletions should trigger the function and be reconciled. The module
creates a sink and a reader role binding in each one. Give each set of projects its own Sophos group prefix.

## Configuration

Shared variables are in [HOW-IT-WORKS.md](../HOW-IT-WORKS.md#shared-settings); Terraform sets them from its variables
(`allowed_group_prefixes`, `dry_run`, `hostname_template`, `max_deletes_per_run`, `reconcile_min_offline_hours`,
`sophos_tenant_id`, `sophos_api_host`, `log_level`). GCP-specific:

| Terraform variable | Environment variable | Default | Purpose |
|---|---|---|---|
| `project_id` | — | — (required) | Project hosting the function, topic, scheduler and secret |
| `region` | — | `us-central1` | Function, scheduler and source bucket region |
| (created) | `SOPHOS_SECRET` | `<secret>/versions/latest` | Secret Manager version with `{"client_id": ..., "client_secret": ...}` |
| `watched_projects` | `RECONCILE_PROJECTS` | `[project_id]` | Projects whose VM deletions are handled and inventoried |
| `alarm_email` | — | — | Optional e-mail for the failure alert |

## Operations

- **Alert:** "sophos-deregister failed or aborted" fires on any ERROR in the function's logs. Decision lines are in the
  `sophos-deregister` log bucket.
- **Undo:** restore a deleted server within 30 days from the Fusion report
  *Restore deleted devices and recover Tamper Protection passwords*.
- **Manual reconciliation:**
  `gcloud pubsub topics publish sophos-deregister-events --message '{"detail-type":"Scheduled Event"}'`

## Lab validation runbook

[`lab/lab.ps1`](lab/README.md) automates these steps (PowerShell 7+); this runbook is the manual equivalent.

1. Apply with `dry_run=true` and a test MIG (min 1, max 3) whose startup script installs the agent with
   `--group='GCP\MIG-lab'` and `--override-hostname=gce-<id>`. Check the server's group path in the log.
2. Resize 1 → 3 → 1. Expected: two lines with `"action": "delete", "dry_run": true` and the right `endpoint_id`.
3. Delete one VM by hand. Expected: one decision line for it.
4. Run `gcloud compute instance-groups managed recreate-instances` on one VM. Expected: the old record is the one
   matched, and the **new** VM's record survives.
5. Register a duplicate (reinstall with the same hostname). Expected: `abort` `ambiguous match` and the alert.
6. Set `dry_run=false` and resize down again. Expected: the server disappears from **Servers** in Fusion.
7. Publish the reconcile message. Expected: 0 deletions in a clean state.
8. Confirm events arrive with the function's internal ingress setting (step 2 already proves it).

## Known issues and limitations

- **Not deployed end to end yet.** Only unit tests and `terraform validate` have run. Treat the module as a starting
  point and run the [lab](lab/README.md) first.
- **Deploying needs more than Editor:** IAM bindings, a custom role, logging sinks and a log bucket. The lab script's
  `check` step lists the missing permissions.
- **Hostname strategy only.** Sophos documents `cloud.instanceId` for AWS and Azure, not Google Cloud. Duplicate records
  with the same hostname therefore always abort, and Windows VMs (15-character NetBIOS names) are not covered by the
  event path.
- **Assumption to verify in the lab:** MIG scale-in, autohealing and manual deletes are logged as a completed
  `compute.instances.delete`, with the `instance_id` label set.
- **Unverified setting:** Eventarc delivers Pub/Sub events to a function with internal-only ingress.
- **No DLQ copy.** With `RETRY_POLICY_DO_NOT_RETRY`, a failed event leaves only an error log (and the alert); the next
  reconciliation picks it up.
- **Spot VMs with the `STOP` action are ignored on purpose**, because they are stopped, not deleted. They keep their
  record until they are deleted.
- **Secret Manager uses Google-managed encryption.** The module does not set up a customer-managed key.
- **Startup scripts run on every boot.** Guard the install if a VM keeps its disk across restarts.

## Risks

- **Every watched project gets a sink that captures all VM deletes in that project**, not only MIG members. Group
  prefixes and exact matching keep other servers safe, but scope the prefixes per set of projects.
- **The function's service account** can read VM and audit log data in every watched project, and can read the Sophos
  credential. Anyone who can change the function can use that credential.
- **`dry_run = "false"` applies to the event path and to reconciliation at once.**

## Tests

```bash
cd gcp
python -m pytest -q        # needs pytest only; the GCP code is stdlib-only
```
