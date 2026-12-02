# AWS: automated option

An AWS Lambda function, deployed with AWS SAM, removes the record minutes after the instance terminates, and reconciles
daily. Costs a little in your account (secret, KMS key, logs, alarms). Prefer nothing in the cloud? Use the
[script option](SCRIPT.md). How the code decides: [HOW-IT-WORKS.md](../HOW-IT-WORKS.md).

> [!IMPORTANT]
> Unofficial example, not a Sophos product and not supported by Sophos. Validate it in a lab before production, and
> read [Known issues, limitations and risks](../KNOWN-ISSUES.md).

## Triggers

| Trigger | Covers |
|---|---|
| ASG lifecycle hook `autoscaling:EC2_INSTANCE_TERMINATING` (via EventBridge) | ASG scale-in, instance refresh, health replacement |
| `EC2 Instance State-change Notification` with `state=terminated` | Manual termination, Spot interruption, instances outside an ASG |
| Daily schedule (EventBridge Scheduler, 04:15 UTC) | Reconciliation: anything the event path missed |

**Termination evidence on AWS.** Lifecycle path: the ASG reports the instance as `Terminating*`. State-change path:
EC2 reports `shutting-down`/`terminated`, or the instance no longer exists in that region. Reconciliation: EC2 reports
`shutting-down`/`terminated`, or CloudTrail holds a `TerminateInstances`/`BidEvictedEvent` record for the instance
(90-day history).

The lifecycle hook is completed with `CONTINUE` as soon as the evidence is read, before any Sophos call, and also when
the configuration is invalid. Async retries are disabled (`MaximumRetryAttempts: 0`); failed events go to the DLQ.

A record whose agent reports a different EC2 instance (`cloud.instanceId`) is never matched. This protects a live
replacement that reuses a static hostname, and clones of an image with the agent baked in. When several records are
left and all of them report the terminated instance (the agent was reinstalled on it), all are deleted together.

## What the template creates

| Resource | Purpose |
|---|---|
| Lambda `python3.12`, arm64, 256 MB, 300 s, reserved concurrency 5 | The function (concurrency protects the Sophos rate limit) |
| EventBridge rules + Scheduler schedule | The three triggers |
| Secrets Manager secret (placeholder value) | Sophos API credential |
| KMS CMK | Encrypts the secret, the DLQ and the alarm topic |
| SQS DLQ | Failed events |
| CloudWatch alarms → SNS topic | `Errors > 0` and DLQ messages visible |
| Log group, 365 days | Audit trail |
| IAM role | Least privilege: `ec2:DescribeInstances`, `autoscaling:DescribeAutoScalingInstances`, `cloudtrail:LookupEvents`, `autoscaling:CompleteLifecycleAction` only on ASGs tagged `sophos-deregister=true`, the secret and the key |
| DynamoDB table (only with `MatchStrategy=dynamodb`) | Instance → hostname mapping |

## Agent install (user data)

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

**Fixed or reused hostnames, and Windows:** use `MatchStrategy=cloud_id`. The agent reports the EC2 instance ID
(`cloud.instanceId`) on every record, so any hostname works, including names an ASG reuses (APP-A101, APP-A102, ...)
and Windows names limited to 15 characters, and `--override-hostname` is not needed. Reusing a name does not reuse the Sophos record: every new instance
registers a new one, and `cloud_id` picks exactly the terminated instance's record among them. It lists all servers on each event,
which costs a few API calls on large tenants. `MatchStrategy=tag` (an EC2 tag holding the registered hostname) and
`MatchStrategy=dynamodb` (a table item `{"instance_id": S, "hostname": S}` written at launch) remain available.

## Deploy

```bash
cd aws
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

**One stack per region.** EventBridge only delivers events from its own region. Reconciliation can inventory several
regions (`ReconcileRegions`), but the event path needs a stack in each region with ASGs. Reconciliation deletes only
with positive evidence from the regions it inventories, so instances in other regions or accounts are skipped. Still,
give each region or account its own group prefix (`AWS\us-east-1\...`, `AWS\<account>\...`) and scope
`AllowedGroupPrefixes` to it. Terminations older than CloudTrail's 90-day history are left to the native
inactive-device rule.

The function runs outside a VPC. If policy requires a VPC, use private subnets with a NAT gateway and allow the Sophos
FQDNs on the egress proxy.

## Configuration

Shared variables are in [HOW-IT-WORKS.md](../HOW-IT-WORKS.md#shared-settings). AWS-specific:

| Stack parameter | Environment variable | Default | Purpose |
|---|---|---|---|
| (created by the stack) | `SOPHOS_SECRET_ARN` | — | Secret with `{"client_id": ..., "client_secret": ...}` |
| `MatchStrategy` | `MATCH_STRATEGY` | `hostname` | `hostname` \| `cloud_id` \| `tag` \| `dynamodb` |
| `HostnameTagKey` | `HOSTNAME_TAG_KEY` | — | EC2 tag with the registered hostname (`tag` strategy) |
| (created when `dynamodb`) | `MAPPING_TABLE` | — | Item `{"instance_id": S, "hostname": S}` |
| `ReconcileRegions` | `RECONCILE_REGIONS` | stack region | CSV of regions to inventory |
| `AutoScalingGroupNames` | — | — | ASGs whose lifecycle events reach the function |
| `AlarmEmail` | — | — | Optional subscriber for the alarm topic |

Stack parameters `AllowedGroupPrefixes`, `DryRun`, `HostnameTemplate`, `MaxDeletesPerRun`,
`ReconcileMinOfflineHours`, `SophosTenantId`, `SophosApiHost` and `LogLevel` set the shared variables.
Reconciliation needs the instance ID from each Sophos record, so it runs with `MatchStrategy=hostname` (from the name)
or `cloud_id` (from `cloud.instanceId`), not with `tag` or `dynamodb`.

## Operations

- **Alarms** (SNS topic): Lambda `Errors > 0` (abort or failure) and DLQ messages visible. For an `ambiguous match`,
  look at the duplicated servers in Fusion and delete the stale one by hand.
- **Undo:** restore a deleted server within 30 days from the Fusion report
  *Restore deleted devices and recover Tamper Protection passwords*.
- **Manual reconciliation:**
  `aws lambda invoke --function-name <fn> --cli-binary-format raw-in-base64-out --payload '{"detail-type":"Scheduled Event"}' out.json`
- Accounts with a Lambda concurrency quota of 10 cannot reserve 5; lower `ReservedConcurrentExecutions` or raise the quota.

## Lab validation runbook

[`lab/lab.ps1`](lab/README.md) automates these steps (PowerShell 7+); this runbook is the manual equivalent.

1. Deploy with `DryRun=true` and a test ASG (min 1, max 3) whose user data installs the agent with
   `--group='AWS\ASG-lab'` and `--override-hostname=<instance-id>`. Check in Fusion that the server shows under
   `AWS > ASG-lab` and that the log's group path reads `AWS\ASG-lab`.
2. Scale 1 → 3 → 1. Expected: two log lines with `"action": "delete", "dry_run": true` and the right `endpoint_id`;
   scale-in finishes in under 2 minutes.
3. Terminate one instance by hand. Expected: a line with `"source": "state_change"`.
4. Register a duplicate (reinstall the agent on the same instance with the same `--override-hostname`), then terminate
   it. Expected: one `delete` line, `duplicate records of the same instance`, with the second record in
   `duplicate_ids`. If a record lacks `cloud.instanceId`: `abort` `ambiguous match` and the error alarm.
5. Set `DryRun=false` and scale in again. Expected: the server disappears from **Servers** in Fusion and shows in
   *Restore deleted devices*.
6. Invoke reconciliation by hand. Expected: 0 deletions in a clean state.
7. Check one server with `GET /endpoint/v1/endpoints?view=full&hostnameContains=<instance-id>`. Expected:
   `cloud.provider` is `aws` and `cloud.instanceId` equals the instance ID.
8. Deploy a second stack in another region with the same `AllowedGroupPrefixes` and run its reconciliation. Expected:
   0 deletions; the first region's servers are skipped with `no termination evidence`.
9. Seed one duplicate and run reconciliation with orphans present. Expected: at most `MaxDeletesPerRun` deletions, the
   error alarm, and no retry.

## Known issues and limitations

- **One stack per region.** EventBridge delivers events only in its own region; reconciliation can inventory several
  regions, but the event path cannot.
- **`cloud_id` lists every server in the tenant on each event**, because the Sophos API has no documented filter on
  `cloud.instanceId`. On large tenants, a burst of scale-ins can hit the Sophos rate limit. There is no per-invocation
  cache yet.
- **Transient errors on the event path are not retried** (`MaximumRetryAttempts: 0`). The event goes to the DLQ, the
  alarm fires, and the next reconciliation deletes the record.
- **The lifecycle hook is completed as soon as the evidence is read.** The function never holds an instance in
  `Terminating:Wait`. That is by design: the Sophos record is cleaned up after the instance is gone, not before.
- **Terminating an ASG instance directly through EC2** can trigger both the hook and the state-change event. The second
  one finds nothing and logs `skip not found` (idempotent).
- **The `tag` and `dynamodb` strategies expect the hostname to be written at launch** (an EC2 tag or a table item). This
  repository does not do that for you. Reconciliation does not run with these strategies.
- **The CloudTrail fallback** (for terminations EC2 no longer shows) is limited to 90 days and to `LookupEvents`' 2 calls
  per second per region. It has unit tests but was not exercised in a lab. It also assumes ASG and manual terminations
  appear as `TerminateInstances` and Spot interruptions as `BidEvictedEvent`.
- **Reserved concurrency of 5** fails the deployment in accounts whose Lambda concurrency quota is 10.
- **Deleting the stack** schedules the KMS key and the secret for deletion, with AWS's waiting windows.

## Risks

- **`autoscaling:CompleteLifecycleAction`** is granted only on ASGs tagged `sophos-deregister=true`. Anyone who can tag
  an ASG can bring it into scope.
- **The function role can read the Sophos credential.** Anyone who can change the Lambda code or its configuration
  can use that credential.
- **`DryRun=false` applies to every path at once:** lifecycle hook, state change and reconciliation.
- **The `EC2 Instance State-change Notification` rule fires for every instance in the region**, not only ASG members.
  Group prefixes and exact matching keep other servers safe, but every termination costs an invocation and Sophos API
  calls.

## Tests

```bash
cd aws
python -m pytest -q        # needs pytest and boto3
```
