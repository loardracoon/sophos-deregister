# sophos-deregister

Function that deletes the Sophos Fusion (formerly Sophos Central) **server** record of a cloud VM once the VM is
terminated, so the license is released immediately instead of after 30 days offline. It replaces the cloud sync that
ended with Cloud Optix's end of life.

It runs on **AWS** (Lambda, deployed with SAM; this section and the next ones) and on **Google Cloud** (Cloud
Functions gen2, deployed with Terraform; see [Google Cloud](#google-cloud)). Both share the same code, safety rules
and configuration variables.

On AWS it runs on three triggers:

| Trigger | Covers |
|---|---|
| ASG lifecycle hook `autoscaling:EC2_INSTANCE_TERMINATING` (via EventBridge) | ASG scale-in, instance refresh, health replacement |
| `EC2 Instance State-change Notification` with `state=terminated` | Manual termination, Spot interruption, instances outside an ASG |
| Daily schedule (04:15 UTC) | Reconciliation: anything the event path missed |

The native **Removal of inactive devices** rule (14 days minimum, per server group) remains the last safety net.

## Safety rules

A server is deleted only when **all** of these hold. Otherwise the function logs the decision and does nothing.

1. **Termination evidence.** Lifecycle path: the ASG reports the instance as `Terminating*`. State-change path: EC2
   reports `shutting-down`/`terminated`, or the instance no longer exists in that region. Reconciliation: EC2 reports
   `shutting-down`/`terminated`, or CloudTrail holds a `TerminateInstances`/`BidEvictedEvent` record for the instance
   (90-day history). There, "not found" alone is never proof, because the instance may live in another region or account.
   A stale "last seen" is never proof either.
2. **Exact hostname match**, case-insensitive. `hostnameContains` is a substring search; `i-0abc` never matches `i-0abcd`.
   A record whose agent reports a different EC2 instance (`cloud.instanceId`) is never matched. This protects a live
   replacement that reuses a static hostname.
3. **Exactly one match.** Two servers with the same hostname (clone, reinstall) → `abort "ambiguous match"` + alarm.
4. **Allowed group.** The server's group path (e.g. `AWS\ASG-web-prod`) must start with one of `ALLOWED_GROUP_PREFIXES`.
5. **Dry run is the default.** Real deletions need `DryRun=false`.
6. **Reconciliation:** the AWS inventory must load in every listed region (any error → no deletions), the server must
   be offline longer than `RECONCILE_MIN_OFFLINE_HOURS`, and at most `MAX_DELETES_PER_RUN` deletions happen per run.

The lifecycle hook is completed with `CONTINUE` as soon as the termination evidence is read, before any Sophos call,
and also when the configuration is invalid. The function never blocks a scale-in.
A 404 on delete counts as success. Aborts and errors make the invocation fail, which triggers the error alarm and
sends the event to the DLQ. Async retries are disabled (`MaximumRetryAttempts: 0`), so a failed reconciliation never
runs a second batch of deletions in the same day; the next run picks up anything a failed event missed.

## Prerequisites

### 1. Instances register with a predictable hostname

Install the agent with the ASG's server group and the instance ID as hostname (see the deployment guide,
section 3.2). Linux user data:

```bash
#!/bin/bash
set -euo pipefail
# Installer URL kept in SSM Parameter Store (SecureString): it contains the tenant token
URL=$(aws ssm get-parameter --name /sophos/linux-installer-url --with-decryption \
      --query Parameter.Value --output text)
TOKEN=$(curl -sX PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')
IID=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/instance-id)
cd /tmp && curl -sSLo SophosSetup.sh "$URL" && chmod +x SophosSetup.sh
./SophosSetup.sh --group='AWS\ASG-web-prod' --products=antivirus,xdr \
                 --override-hostname="$IID"
```

**Windows:** the NetBIOS name is limited to 15 characters, so an instance ID (19 characters) cannot be the hostname.
Use `MatchStrategy=tag` (an EC2 tag holding the registered hostname) or `MatchStrategy=dynamodb` (a table item
written at launch) instead.

### 2. A Sophos API credential

Create it in Fusion with the **least-privileged role that can delete devices**. Service Principal Management is the
expected candidate, not Super Admin. ⚠️ Confirm in the lab that the role allows `DELETE /endpoint/v1/endpoints/{id}`.
Tenant credentials resolve the tenant and data region automatically through `whoami`. Partner and organization
credentials need `SophosTenantId` **and** `SophosApiHost`.

## Deploy

```bash
sam build
sam deploy --guided          # keep DryRun=true for the first deployment
```

Then:

```bash
# 1. Store the Sophos credential (never pass it as a stack parameter)
aws secretsmanager put-secret-value --secret-id <SecretArn output> \
  --secret-string '{"client_id":"...","client_secret":"..."}'

# 2. Tag every ASG the function may complete hooks for
aws autoscaling create-or-update-tags --tags \
  ResourceId=<asg>,ResourceType=auto-scaling-group,Key=sophos-deregister,Value=true,PropagateAtLaunch=false

# 3. Add the terminate lifecycle hook (CONTINUE default: a failed Lambda never blocks the ASG)
aws autoscaling put-lifecycle-hook --auto-scaling-group-name <asg> \
  --lifecycle-hook-name sophos-deregister \
  --lifecycle-transition autoscaling:EC2_INSTANCE_TERMINATING \
  --heartbeat-timeout 120 --default-result CONTINUE
```

Rotate the credential every 90 days (create a new one in Fusion, `put-secret-value`, delete the old one).

**One stack per region.** EventBridge only delivers events from its own region. Reconciliation can inventory several
regions (`ReconcileRegions`), but the event path needs a stack in each region with ASGs.

Reconciliation only deletes with positive evidence from the regions it inventories, so servers of instances in other
regions or accounts are skipped, not deleted. Still, scope each stack to what it owns, to keep reconciliation fast
and its logs clean: either list **all** regions that use those groups in `ReconcileRegions`, or give each region its
own group prefix (`AWS\us-east-1\...`) and set `AllowedGroupPrefixes` to it. Instances whose termination is older
than CloudTrail's 90-day history are left to the native inactive-device rule.

**One Sophos tenant shared by several AWS accounts:** give each account its own group prefix
(`AWS\<account>\...`) and set `AllowedGroupPrefixes` to that prefix only. Otherwise reconciliation in account A
sees account B's instances as missing from its inventory.

## Configuration

| Stack parameter | Environment variable | Default | Purpose |
|---|---|---|---|
| — | `CLOUD_PROVIDER` | `aws` | `aws` \| `gcp` (set by the Terraform module on GCP) |
| (created by the stack) | `SOPHOS_SECRET_ARN` | — | AWS: secret JSON `{"client_id": ..., "client_secret": ...}` |
| (GCP only) | `SOPHOS_SECRET` | — | GCP: Secret Manager version `projects/<p>/secrets/<s>/versions/latest`, same JSON |
| (GCP only) | `RECONCILE_PROJECTS` | function project | GCP: CSV of projects to inventory |
| `SophosTenantId` | `SOPHOS_TENANT_ID` | from whoami | Required for partner/organization credentials |
| `SophosApiHost` | `SOPHOS_API_HOST` | from whoami | Data region host, e.g. `https://api-us03.central.sophos.com` |
| `MatchStrategy` | `MATCH_STRATEGY` | `hostname` | `hostname` \| `tag` \| `dynamodb` |
| `HostnameTemplate` | `HOSTNAME_TEMPLATE` | `{instance_id}` | Registered hostname format (must contain `{instance_id}`) |
| `HostnameTagKey` | `HOSTNAME_TAG_KEY` | — | EC2 tag with the registered hostname (`tag` strategy) |
| (created when `dynamodb`) | `MAPPING_TABLE` | — | Item `{"instance_id": S, "hostname": S}` written at launch |
| `AllowedGroupPrefixes` | `ALLOWED_GROUP_PREFIXES` | — (required) | CSV of group path prefixes, e.g. `AWS\` |
| `DryRun` | `DRY_RUN` | `true` | Only `false`/`False`/`0` enable deletions |
| `MaxDeletesPerRun` | `MAX_DELETES_PER_RUN` | `25` | Reconciliation blast radius |
| `ReconcileMinOfflineHours` | `RECONCILE_MIN_OFFLINE_HOURS` | `2` | Reconciliation ignores servers seen more recently |
| `ReconcileRegions` | `RECONCILE_REGIONS` | stack region | CSV of regions to inventory |
| `LogLevel` | `LOG_LEVEL` | `INFO` | |
| `AutoScalingGroupNames` | — | — | ASGs whose lifecycle events reach the function |
| `AlarmEmail` | — | — | Optional subscriber for the alarm topic |

Reconciliation derives the instance ID from the hostname, so it only runs with `MatchStrategy=hostname`. With
`tag`/`dynamodb` it logs a warning and does nothing; the native inactive-device rule covers that gap.

## Network

The function runs outside a VPC and needs outbound HTTPS to `id.sophos.com`, `api.central.sophos.com` and the
tenant's data region host (`api-*.central.sophos.com`). If policy requires a VPC, attach it to private subnets with a
NAT gateway and allow those FQDNs on the egress proxy/firewall.

## Operations

- **Audit trail:** each decision is one JSON log line:
  `{"instance_id", "source", "action", "reason", "endpoint_id", "dry_run"}`. `action` is `delete`, `skip`, `abort` or `error`.
- **Alarms** (SNS topic): Lambda `Errors > 0` (abort or failure) and DLQ messages visible. For an
  `ambiguous match`, look at the duplicated servers in Fusion and delete the stale one by hand.
- **Undo:** a deleted server can be restored for 30 days from the Fusion report
  *Restore deleted devices and recover Tamper Protection passwords*.
- **Manual reconciliation:**
  `aws lambda invoke --function-name <fn> --cli-binary-format raw-in-base64-out --payload '{"detail-type":"Scheduled Event"}' out.json`

## Lab validation runbook

Run this in a lab account before production.

1. Deploy with `DryRun=true` and a test ASG (min 1, max 3) whose user data installs the agent with
   `--group='AWS\ASG-lab'` and `--override-hostname=<instance-id>`. Check in Fusion that the server shows under the
   `AWS > ASG-lab` group and that the log's group path reads `AWS\ASG-lab`.
2. Scale 1 → 3 → 1. Expected: two log lines with `"action": "delete", "dry_run": true` and the right `endpoint_id`;
   scale-in finishes in under 2 minutes.
3. Terminate one instance by hand. Expected: a line with `"source": "state_change"`.
4. Register a duplicate (reinstall with the same `--override-hostname`). Expected: `abort` `ambiguous match` and the
   error alarm.
5. Set `DryRun=false` and scale in again. Expected: the server disappears from **Servers** in Fusion and shows in
   *Restore deleted devices*.
6. Invoke reconciliation by hand (command above). Expected: 0 deletions in a clean state.
7. Check one server with the API (`GET /endpoint/v1/endpoints?view=full&hostnameContains=<instance-id>`). Expected:
   `cloud.provider` is `aws` and `cloud.instanceId` equals the instance ID. If the field is missing, the
   static-hostname guard does not apply; keep hostnames unique per instance.
8. Deploy a second stack in another region with the same `AllowedGroupPrefixes` and run its reconciliation. Expected:
   0 deletions; the first region's servers are skipped with `no termination evidence`.
9. Seed one duplicate (step 4) and run reconciliation with orphans present. Expected: one run per day, at most
   `MaxDeletesPerRun` deletions, the error alarm, and no retry.

## Google Cloud

Same safety rules and variables; the cloud-specific parts map like this:

| AWS | Google Cloud |
|---|---|
| Auto Scaling group | Managed instance group (MIG) |
| Lifecycle hook `EC2_INSTANCE_TERMINATING` + `EC2 Instance State-change Notification` | Admin Activity audit log entry for a **completed** `compute.instances.delete` (MIG scale-in, autohealing/recreate, manual delete, Spot with `DELETE` action), routed by a Logging sink to Pub/Sub. MIGs have no terminate hook, so there is nothing to complete. |
| EventBridge rule → Lambda | Logging sink → Pub/Sub topic → Cloud Functions gen2 (Eventarc trigger) |
| EventBridge Scheduler | Cloud Scheduler → same Pub/Sub topic, payload `{"detail-type": "Scheduled Event"}` |
| Lambda (`ReservedConcurrentExecutions: 5`, 300 s) | Cloud Functions gen2, Python 3.12 (`max_instance_count = 5`, 300 s, internal ingress) |
| Secrets Manager + KMS CMK | Secret Manager (Google-managed encryption) |
| IAM role | Dedicated service account + custom role `compute.instances.get/list`, `logging.logEntries.list` in each watched project |
| `DescribeInstances` / `DescribeAutoScalingInstances` | `instances.get` (404, or the name now belongs to a VM with another id) / `instances.aggregatedList` |
| CloudTrail `LookupEvents` (90 days) as reconcile evidence | Logging `entries:list` on the Admin Activity audit log (400 days) |
| `MaximumRetryAttempts: 0` + SQS DLQ | `RETRY_POLICY_DO_NOT_RETRY`; failures are logged with the instance id and alerted (no DLQ copy) |
| CloudWatch alarms + SNS | Log-based metric (severity ≥ ERROR) + Monitoring alert policy + e-mail channel |
| LogGroup, 365 days | Dedicated log bucket, 365 days, fed by a sink |
| SAM `template.yaml` | Terraform module [`deploy/gcp`](deploy/gcp/main.tf) |

### Matching key on GCP

MIG autohealing and `recreate-instances` **reuse the instance name**, so the name is never a safe key. Register each
VM with its **numeric instance id**, which is never reused: `--override-hostname=gce-<id>` (default template
`gce-{instance_id}`). Only `MATCH_STRATEGY=hostname` is supported on GCP: when the delete entry arrives the VM is gone,
so there are no labels to read. Windows VMs (15-character NetBIOS names) are not covered by the event path; rely on the
native inactive-device rule for them. Sophos documents `cloud.instanceId` for AWS and Azure only, so the
"record of another instance" guard does not apply on GCP; the numeric-id hostname does that job.

Linux startup script (instance template metadata `startup-script`):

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

Startup scripts run on every boot; guard the install (e.g. skip when `/opt/sophos-spl` exists) if the image keeps
its disk across restarts.

### Deploy

```bash
cd deploy/gcp
terraform init
terraform apply -var project_id=<project> -var 'allowed_group_prefixes=GCP\'   # dry_run defaults to "true"

# Store the Sophos credential (never as a Terraform variable)
printf '{"client_id":"...","client_secret":"..."}' | \
  gcloud secrets versions add sophos-deregister-api-credential --data-file=- --project <project>
```

- `watched_projects`: other projects whose VM deletions should trigger the function and be reconciled. The module
  creates a sink and a reader role binding in each one.
- Reconciliation deletes only with a completed delete in the audit log of the watched projects, so VMs in other
  projects sharing the Sophos tenant are skipped. Still, give each set of projects its own group prefix.
- Lab: run the same runbook as on AWS (scale a MIG 1 → 3 → 1, delete one VM by hand, recreate one VM with
  `gcloud compute instance-groups managed recreate-instances` and check the **new** VM's record survives, seed a
  duplicate, then `dry_run=false`). Manual reconciliation:
  `gcloud pubsub topics publish sophos-deregister-events --message '{"detail-type":"Scheduled Event"}'`.

## Development

```bash
python -m venv .venv && .venv/Scripts/pip install pytest boto3   # Windows; use .venv/bin on Linux/macOS
.venv/Scripts/python -m pytest -q
```

No third-party runtime dependencies: the package uses the standard library and the boto3 bundled with the Lambda
runtime.

## License

MIT. See [LICENSE](LICENSE).
