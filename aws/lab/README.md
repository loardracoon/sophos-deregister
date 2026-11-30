# Manual lab test on AWS

> [!WARNING]
> For lab accounts and test tenants only. This script creates billable resources, installs the Sophos agent on test
> VMs and, in its real-deletion step, deletes Sophos records. It is part of an unofficial example, not a Sophos tool.

End-to-end check in a real account: Auto Scaling scale-in, manual termination and reconciliation reach the Lambda,
which finds the right Sophos server and decides to delete it. Starts in dry run; an optional last run deletes for real.
Takes about an hour and costs cents (free-tier eligible `t3.small` instances).
Requires PowerShell 7+, the AWS CLI v2 logged in, the AWS SAM CLI, and a Sophos test tenant.

All commands take `-AwsProfile <profile> -Region <region>`; add `-Aws <path>` / `-Sam <path>` if they are not on `PATH`.

## Steps

| # | Command | Expected |
|---|---|---|
| 1 | `./lab.ps1 up` | Stack `sdr-lab` deployed with `DryRun=true` |
| 2 | `./lab.ps1 secrets` | Hidden prompts for client_id, client_secret and the Linux installer URL; written to the stack's secret and to `/sdr-lab/linux-installer-url` |
| 3 | `./lab.ps1 reconcile` | `{"mode": "reconcile", "results": []}`; the log shows "obtained Sophos access token" and the tenant's API host |
| 4 | `./lab.ps1 asg -Size 1` | ASG `sdr-lab-asg` with lifecycle hook; after ~2 min the instance shows in Fusion under `AWS > sdr-lab`, named after its instance ID |
| 5 | `./lab.ps1 scale -Size 3`, wait until the new instances register | 3 servers in Fusion |
| 6 | `./lab.ps1 scale -Size 1`, then `./lab.ps1 logs -SinceMinutes 10` | For each removed instance: `lifecycle` and `state_change` lines with `delete`, `exact match`, its `endpoint_id`, `dry_run=True`; scale-in in under 2 min |
| 7 | `./lab.ps1 terminate-one`, then `logs` | A `state_change` line (EC2 termination, no hook) with `delete` |
| 8 | `./lab.ps1 reconcile`, then `logs` | 0 deletions; the orphans from steps 6–7 wait because they were terminated less than 2 h ago |
| 9 | `./lab.ps1 up -DryRun false`, then terminate the remaining instance through the ASG and `logs` | `lifecycle` line `exact match; deleted`, `dry_run=False`, then `state_change` `skip not found`; the server moves to *Restore deleted devices* in Fusion |
| 10 | `./lab.ps1 down` | ASG, launch template, instance role, parameter and stack removed |

`./lab.ps1 instances` lists the ASG instances and the hostname each one should have in Sophos.

Use `./lab.ps1 secrets` rather than typing JSON on the command line: Windows shells mangle the quotes, and the
function then fails with `JSONDecodeError` on the secret.

After `down`, delete the remaining `sdr-lab` servers in Fusion by hand (dry-run decisions never delete them), and
revoke the test API credential if you no longer need it. The KMS key is scheduled for deletion and the secret enters
its recovery window. The `aws-sam-cli-managed-default` stack (SAM's artifact bucket) stays for future deploys.

## What a failure looks like

- **No lines after a scale-in:** check the EventBridge rules in the stack and that `AutoScalingGroupNames` includes
  `sdr-lab-asg`.
- **`error ... JSONDecodeError`:** the secret is not valid JSON; run `./lab.ps1 secrets` again.
- **`skip not found`:** the instance never registered (read `aws ec2 get-console-output --instance-id <id>`; look for
  "Successfully registered with Sophos Central"), or it registered under another name.
- **`abort group not allowed`:** the server's group path in Fusion is not `AWS\sdr-lab`.
- **`skip no termination evidence`:** EC2 still reports the instance as running, or the ID is not a real instance.
