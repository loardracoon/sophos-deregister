# Manual lab test on Azure

> [!WARNING]
> For lab subscriptions and test tenants only. This script creates billable resources, installs the Sophos agent on test
> VMs and, in its real-deletion step, deletes Sophos records. It is part of an unofficial example, not a Sophos tool.

End-to-end check in a real subscription: Flexible scale set scale-in, manual VM delete and reconciliation reach the
function, which finds the right Sophos server and decides to delete it. Starts in dry run; an optional last run deletes
for real. Takes about an hour and costs cents (`Standard_D2als_v6` instances; change with `-VmSku`, and use
`-VmLocation` when the function's region has no capacity for that size).
Requires PowerShell 7+, the Azure CLI logged in as Owner of the subscription, Terraform, and a Sophos test tenant.

All commands take `-Subscription <id>`; add `-Location <region>` (default `eastus2`) and `-Terraform <path>` if it is
not on `PATH`.

## Steps

| # | Command | Expected |
|---|---|---|
| 1 | `./lab.ps1 up` | Terraform module applied with `dry_run=true`; you get *Key Vault Secrets Officer* on the vault |
| 2 | `./lab.ps1 secrets` | Hidden prompts for client_id, client_secret and the Linux installer URL; written to `sophos-api-credential` and `sophos-linux-installer-url` |
| 3 | `./lab.ps1 reconcile`, then `logs` after ~3 min | No decision lines and no errors; the traces show "obtained Sophos access token" and the tenant's API host |
| 4 | `./lab.ps1 vmss -Size 1` | Flexible scale set `sdrlab` in `rg-sdr-lab`; after ~5 min the VM shows in Fusion under `AZURE > sdr-lab` as `az-sdrlab_<hex>` |
| 5 | `./lab.ps1 scale -Size 3`, wait until the new VMs register | 3 servers in Fusion |
| 6 | `./lab.ps1 scale -Size 1`, then `./lab.ps1 logs -SinceMinutes 15` | For each removed VM: a `state_change` line with `delete`, `exact match`, its `endpoint_id`, `dry_run=true` |
| 7 | `./lab.ps1 delete-one`, then `logs` | A `state_change` line for that VM with `delete` |
| 8 | Wait ~2 min, then `./lab.ps1 reconcile` and `logs` | 0 deletions; the traces show "terminated at …, waiting until it is 2 h old" for the orphans from steps 6–7. A VM deleted in the last ~90 s shows `skip no termination evidence` (the Activity Log lags) |
| 9 | `./lab.ps1 up -DryRun false`, `./lab.ps1 scale -Size 1`, wait for the VM to register, `scale -Size 0`, `logs` | `exact match; deleted`, `dry_run=false`; the server moves to *Restore deleted devices* in Fusion |
| 10 | `./lab.ps1 down` | `rg-sdr-lab` and the Terraform resources removed |

`./lab.ps1 instances` lists the scale set VMs and the hostname each one should have in Sophos.

Decision lines reach Application Insights with a delay of 2–5 minutes. After `down`, delete the remaining `sdr-lab`
servers in Fusion by hand (dry-run decisions never delete them), and revoke the test API credential if you no longer
need it. The Key Vault stays soft-deleted for 7 days.

## What a failure looks like

- **No lines after a scale-in:** check the Event Grid system topic `evgt-sdr-*` and its subscription `sdr-vm-deletes`
  (metrics *Delivered* / *Dead lettered*), and the `eventgrid-deadletter` container.
- **`error ... JSONDecodeError`:** the secret is not valid JSON; run `./lab.ps1 secrets` again.
- **`skip not found`:** the VM never registered (read its boot diagnostics or `/var/log/cloud-init-output.log`; look
  for "Successfully registered with Sophos Central"), or it registered under another name.
- **`abort group not allowed`:** the server's group path in Fusion is not `AZURE\sdr-lab`.
- **`skip no termination evidence`:** ARM still returns the VM, or the function identity lacks the reader role.
