# sophos-deregister for Azure

Deletes the Sophos server record of a deleted Azure VM (standalone, or in a Flexible scale set). Pick one:

| | [Script](SCRIPT.md) | [Automated](AUTOMATED.md) |
|---|---|---|
| Runs | From your machine, with `az login` | As an Azure Function (Flex Consumption), deployed with Terraform |
| Record removed | At the next run, at least 2 h after the VM | Seconds after the VM |
| Creates in Azure | Nothing | Function App, storage, Key Vault, Event Grid, Application Insights |
| You need | Python, the Azure CLI, Reader | Owner (or equivalent) on the subscription, Terraform |

Both start with the same step: VMs install the Sophos agent at boot with `--override-hostname=az-<VM name>`.

Also here: [`lab/`](lab/README.md), an end-to-end test of the automated option in a lab subscription. Background:
[How it works](../HOW-IT-WORKS.md), [Known issues, limitations and risks](../KNOWN-ISSUES.md).
