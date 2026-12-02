# sophos-deregister for Google Cloud

Deletes the Sophos server record of a deleted Compute Engine VM (managed instance groups or standalone). Pick one:

| | [Script](SCRIPT.md) | [Automated](AUTOMATED.md) |
|---|---|---|
| Runs | From your machine, with `gcloud auth login` | As a Cloud Function (gen2), deployed with Terraform |
| Record removed | At the next run, at least 2 h after the VM | Minutes after the VM |
| Creates in Google Cloud | Nothing | Function, log sinks, Pub/Sub, Cloud Scheduler, Secret Manager, alert policy |
| You need | Python, gcloud, Compute Viewer + Logs Viewer | Owner (or equivalent) on the project, Terraform |

Both start with the same step: VMs install the Sophos agent at boot with `--override-hostname=gce-<instance ID>`.

Also here: [`lab/`](lab/README.md), an end-to-end test of the automated option in a lab project. Background:
[How it works](../HOW-IT-WORKS.md), [Known issues, limitations and risks](../KNOWN-ISSUES.md).
