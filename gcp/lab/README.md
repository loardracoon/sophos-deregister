# Manual lab test on Google Cloud

> [!WARNING]
> For lab accounts and test tenants only. This script creates billable resources, installs the Sophos agent on test
> VMs and, in its real-deletion step, deletes Sophos records. It is part of an unofficial example, not a Sophos tool.

End-to-end check that VM deletions in a real project reach the function, and that the function finds the right Sophos
server and decides to delete it (`dry_run=true`, so nothing is deleted in Fusion). Takes about an hour and costs cents.
Requires PowerShell 7+, the gcloud CLI logged in, Terraform 1.5+, and a Sophos test tenant.

## Permissions

Run `./lab.ps1 check -Project <project>` first. Editor is **not** enough: the module also creates IAM bindings, a
custom role, logging sinks and a log bucket. You need Owner on the lab project, or Editor plus:
Project IAM Admin (`roles/resourcemanager.projectIamAdmin`), Role Administrator (`roles/iam.roleAdmin`),
Logs Configuration Writer (`roles/logging.configWriter`), Secret Manager Admin (`roles/secretmanager.admin`),
Pub/Sub Admin (`roles/pubsub.admin`) and Cloud Run Admin (`roles/run.admin`).

## Steps

| # | Command | Expected |
|---|---|---|
| 1 | `./lab.ps1 check -Project <p>` | "All required permissions present." |
| 2 | `./lab.ps1 up -Project <p>` | Terraform applies; the script prints how to add the two secrets |
| 3 | Add the API credential and installer URL secrets (commands printed by step 2) | — |
| 4 | `./lab.ps1 mig -Project <p>` | MIG `sdr-lab-mig` with 1 VM; after ~5 min it shows in Fusion as `gce-<id>` under `GCP > sdr-lab` |
| 5 | `./lab.ps1 scale -Project <p> -Size 3`, wait for both new VMs in Fusion | 3 servers in Fusion |
| 6 | `./lab.ps1 scale -Project <p> -Size 1`, then `./lab.ps1 logs -Project <p> -Since 15m` | 2 lines `action=delete`, `reason=exact match`, `dry_run=True`, with the deleted VMs' ids and their `endpoint_id` |
| 7 | `./lab.ps1 recreate -Project <p>`, then `logs` | 1 `delete` line for the **old** id; the new VM registers with a new `gce-<id>` |
| 8 | `./lab.ps1 delete-one -Project <p>`, then `logs` | 1 `delete` line for that id |
| 9 | `./lab.ps1 reconcile -Project <p>`, then `logs -Since 10m` | No `delete` lines for running VMs. Servers left by steps 6–8 (dry run) show as `delete` once their deletion is more than 2 h old |
| 10 | `./lab.ps1 down -Project <p>` | Everything removed; delete the `sdr-lab` servers in Fusion by hand |

Use `./lab.ps1 instances -Project <p>` at any time to see the VMs and their expected Sophos hostnames.
Pass `-Gcloud <path>` / `-Terraform <path>` if they are not on `PATH`, and `-Region` / `-Zone` to move away from
`us-east1` / `us-east1-b`.

To try a real deletion, change `dry_run` to `"false"` in `.lab.tfvars.json`, run `up` again and repeat step 6:
the servers must disappear from Fusion and show in *Restore deleted devices*.

## What a failure looks like

- **No lines at all after a delete:** the sink → Pub/Sub → function chain is broken. Check the sink's writer identity
  can publish to the topic, and that the Eventarc trigger is delivering (internal ingress).
- **`error ... secret access failed`:** the credential secret has no version, or the function's service account
  cannot read it.
- **`skip not found`:** the VM never registered in Fusion, or registered under another name (check the agent log on the
  VM: `sudo journalctl -u google-startup-scripts`).
- **`abort group not allowed`:** the group path in Fusion is not `GCP\sdr-lab`; compare it with the Sophos API's
  `groupHierarchy`.
