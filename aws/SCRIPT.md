# AWS: script option

A command you run from your machine. It lists your EC2 instances and their termination records with **your own AWS
CLI credentials**, finds the Sophos server records of terminated instances, and deletes them after you confirm. **It
creates nothing in AWS**, so it adds nothing to your AWS bill. Records go away at the next run, at least 2 hours after
the instance. For removal within minutes, use the [automated option](AUTOMATED.md).

## 1. Prerequisites

- **Python 3.10+** with **boto3** (`pip install boto3`), and AWS credentials: a profile (`aws configure` or
  `aws sso login`) or the standard environment variables.
- Permissions in each region to check: `ec2:DescribeInstances` and `cloudtrail:LookupEvents` (the managed
  `ReadOnlyAccess` policy covers both).
- A **Sophos API credential** (client ID and secret) with a role that can delete devices. See
  [Common requirements](../HOW-IT-WORKS.md#common-requirements).
- This repository, downloaded or cloned. Only the `aws/` folder is used.

## 2. Register the instances so they can be recognised

Pick one way, and install the agent at boot into a dedicated group:

- **Hostname = instance ID** (default). User data:

  ```bash
  #!/bin/bash
  set -euo pipefail
  # The installer URL contains your tenant's registration token: keep it in SSM Parameter Store (SecureString).
  URL=$(aws ssm get-parameter --name /sophos/linux-installer-url --with-decryption --query Parameter.Value --output text)
  TOKEN=$(curl -sX PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')
  IID=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/instance-id)
  cd /tmp && curl -sSLo SophosSetup.sh "$URL" && chmod +x SophosSetup.sh
  ./SophosSetup.sh --group='AWS\ASG-web-prod' --products=antivirus,xdr --override-hostname="$IID"
  ```

- **Any hostname** (fixed or reused names, Windows): skip `--override-hostname` and run the script with
  `--match-strategy cloud_id`. The agent reports the instance ID itself. This lists every server in the tenant on each
  run.

You need this step with either option. Instances registered any other way are never touched (`skip not found`).

## 3. First run: dry run

```powershell
cd aws/src
python -m sophos_deregister.cli --regions us-east-1 --groups "AWS\" --profile <profile>
```

It asks for the Sophos client ID and secret (hidden). To skip the prompt, set `SOPHOS_CLIENT_ID` and
`SOPHOS_CLIENT_SECRET` in the session first. Several regions: `--regions us-east-1,sa-east-1`.

Example output:

```
DRY RUN  delete  i-0abc1234def567890                      exact match  0f6c2c1e-…
DRY RUN  skip    i-0123456789abcdef0                      no termination evidence
```

| Action | Meaning | What to do |
|---|---|---|
| `delete` | The instance is terminated and exactly one record in an allowed group matches | Nothing: this is what `--apply` deletes |
| `skip` | `not found`: no matching record. `no termination evidence`: the instance is not live in the listed regions, but its termination is not recorded there (another region or account?) | Add the region, or nothing |
| `abort` | `group not allowed`, `ambiguous match` or `inventory unknown` (a region could not be listed) | Check before applying; the exit code is 1 |

Instances terminated less than 2 hours ago are not listed yet (`--verbose` shows them waiting). Every run appends its
decisions to `sophos-deregister-audit.jsonl` in the current folder (`--audit-file` to change).

## 4. Delete for real

```powershell
python -m sophos_deregister.cli --regions us-east-1 --groups "AWS\" --profile <profile> --apply
```

It shows the dry-run result, asks you to type `yes`, then runs the same checks again and deletes. At most 25 records
per run (`--max-deletes`).

## 5. Run it on a schedule (optional)

Run it at least every 80 days, or CloudTrail no longer holds the terminations; weekly or daily is typical. Unattended
runs need `--yes`, AWS credentials that need no prompt (an instance role, or a profile with long-lived access) and the
Sophos credential in `SOPHOS_CLIENT_ID` / `SOPHOS_CLIENT_SECRET` from a file only that account can read, or from your
secret store.

- **Linux (cron):** `0 5 * * * cd /opt/sophos-deregister/aws/src && . /etc/sophos-deregister.env && python3 -m sophos_deregister.cli --regions us-east-1 --groups 'AWS\' --apply --yes`
- **Windows:** a Task Scheduler task that runs `pwsh -File run.ps1`, where `run.ps1` sets the variables and runs the
  same command.

## 6. Undo

Restore a deleted server within 30 days from the Fusion report *Restore deleted devices and recover Tamper Protection
passwords*. The script leaves nothing in AWS to remove.

## Options

`python -m sophos_deregister.cli --help` lists them: `--match-strategy` (`hostname` or `cloud_id`),
`--hostname-template` (default `{instance_id}`), `--min-hours` (default 2), `--max-deletes` (default 25),
`--tenant-id` / `--api-host` (partner or organization credentials), `--audit-file`, `--verbose`. Details in
[HOW-IT-WORKS.md](../HOW-IT-WORKS.md#shared-settings); limits and risks in [KNOWN-ISSUES.md](../KNOWN-ISSUES.md) and the
AWS-specific ones in [AUTOMATED.md](AUTOMATED.md#known-issues-and-limitations).
