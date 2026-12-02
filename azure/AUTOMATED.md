# Azure: automated option

An Azure Function (Python 3.12, Flex Consumption plan), deployed with Terraform, removes the record seconds after the
VM is deleted, and reconciles daily. Costs a little in your subscription (function, storage, Key Vault, Application
Insights). Prefer nothing in the cloud? Use the [script option](SCRIPT.md). How the code decides:
[HOW-IT-WORKS.md](../HOW-IT-WORKS.md).

> [!IMPORTANT]
> Unofficial example, not a Sophos product and not supported by Sophos. Validate it in a lab before production, and
> read [Known issues, limitations and risks](../KNOWN-ISSUES.md). The Azure version was validated in one lab
> subscription only; see [Known issues](#known-issues-and-limitations).

## Triggers

| Trigger | Covers |
|---|---|
| Event Grid system topic on each watched subscription: `Microsoft.Resources.ResourceDeleteSuccess`, filtered to `Microsoft.Compute/virtualMachines/delete` | VM Scale Set (Flexible orchestration) scale-in and autoscale, deletes of instances and of standalone VMs |
| Timer trigger, daily at 04:15 UTC | Reconciliation: anything the event path missed |

Scale sets have no hook the function could complete. The scale set's *terminate notification* is delivered only inside
the VM, through Scheduled Events. So the function reacts **after** the VM is deleted.

**Termination evidence on Azure:**
- **Event path:** Azure Resource Manager (ARM) returns 404 for the VM, and no VM with the same name exists in any
  watched subscription. VM names are unique only per resource group, so a 404 alone could remove the record of a
  live VM with the same name elsewhere. If the inventory fails, nothing is deleted.
- **Reconciliation:** the Activity Log (90-day retention) holds a successful `Microsoft.Compute/virtualMachines/delete`
  for that VM name in a watched subscription.

## Matching key: the VM resource name

Register each VM with its **resource name**, read from the Instance Metadata Service (IMDS) at boot:
`--override-hostname=az-<name>` (default template `az-{instance_id}`, where `{instance_id}` is the VM name).
Instances of a Flexible scale set get generated, unique names (`<scaleset>_<8 hex>`).

Matching is by hostname only. Sophos documents `cloud.instanceId` for Azure, but the delete event does not carry the VM's
`vmId`, so the function cannot use it. Windows VMs (15-character NetBIOS names) are not covered by the event path; rely
on the native inactive-device rule for them.

## Agent install (custom data / cloud-init)

```bash
#!/bin/bash
set -euo pipefail
[ -d /opt/sophos-spl ] && exit 0
IMDS=http://169.254.169.254/metadata
NAME=$(curl -s -H Metadata:true "$IMDS/instance/compute/name?api-version=2021-02-01&format=text")
# Installer URL kept in Key Vault (it contains the tenant token); the VM's managed identity needs "Key Vault Secrets User"
TOKEN=$(curl -s -H Metadata:true "$IMDS/identity/oauth2/token?api-version=2018-02-01&resource=https%3A%2F%2Fvault.azure.net" \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
URL=$(curl -s -H "Authorization: Bearer $TOKEN" "https://<vault>.vault.azure.net/secrets/sophos-linux-installer-url?api-version=7.4" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["value"])')
cd /tmp && curl -sSLo SophosSetup.sh "$URL" && chmod +x SophosSetup.sh
./SophosSetup.sh --group='AZURE\VMSS-web-prod' --products=antivirus,xdr \
                 --override-hostname="az-$NAME"
```

## What Terraform creates

| Resource | AWS equivalent |
|---|---|
| Function App on Flex Consumption (`FC1`), Python 3.12, `maximum_instance_count = 5`, 512 MB, 5 min timeout; code published with `az functionapp deployment source config-zip` | Lambda with reserved concurrency 5 |
| Event Grid system topic per watched subscription + event subscription to the `vm_deleted` function | EventBridge rules |
| Timer trigger in the app (`0 15 4 * * *`) | EventBridge Scheduler |
| Key Vault (RBAC) for the Sophos credential (no value) | Secrets Manager + KMS |
| System-assigned identity + custom role (`virtualMachines/read`, Activity Log read) in each watched subscription, `Key Vault Secrets User` on the vault | IAM role |
| Event Grid `max_delivery_attempts = 1` + dead-letter blob container | `MaximumRetryAttempts: 0` + SQS DLQ |
| Application Insights + Log Analytics workspace (365 days) + scheduled query alert + action group | Log group 365 days + CloudWatch alarms + SNS |

## Deploy

```bash
cd azure/terraform
terraform init
terraform apply -var subscription_id=<subscription> -var 'allowed_group_prefixes=AZURE\'   # dry_run defaults to "true"

# Store the Sophos credential (never as a Terraform variable). With RBAC on the vault you need
# "Key Vault Secrets Officer" on it first.
az keyvault secret set --vault-name <key_vault_name output> --name sophos-api-credential --file credential.json
```

- **`watched_subscriptions`** lists other subscriptions whose VM deletions should trigger the function and be
  reconciled. The module creates a system topic and a reader role assignment in each one. Give each set of subscriptions
  its own Sophos group prefix.
- **`apply` needs the Azure CLI, logged in.** The provider's `zip_deploy_file` fails on Flex Consumption, so the code
  is published by a `local-exec` running `az functionapp deployment source config-zip`. The Event Grid subscription
  is created after it, because Event Grid checks that the `vm_deleted` function exists.
- **No build step.** The code uses only the standard library; the Python worker provides `azure.functions`.
- **`destroy` deletes the whole resource group**, including the Smart Detection alert rule and action group that
  Application Insights creates outside Terraform. Keep nothing else in `rg-sophos-deregister`.

## Configuration

Shared variables are in [HOW-IT-WORKS.md](../HOW-IT-WORKS.md#shared-settings); Terraform sets them from its variables. Azure-specific:

| Terraform variable | Environment variable | Default | Purpose |
|---|---|---|---|
| `subscription_id` | — | — (required) | Subscription hosting the function, vault and topics |
| `location` | — | `eastus2` | Region of the resource group |
| (created) | `SOPHOS_SECRET` | `https://<vault>.vault.azure.net/secrets/sophos-api-credential` | Key Vault secret with `{"client_id": ..., "client_secret": ...}` |
| `watched_subscriptions` | `RECONCILE_SUBSCRIPTIONS` | `[subscription_id]` | Subscriptions whose VM deletions are handled and inventoried |
| `alarm_email` | — | — | Optional e-mail on the action group |

## Operations

- **Alert:** "sophos-deregister failed or aborted" fires on exceptions or error traces from the app. Decision lines are
  in Application Insights `traces` (and in the Log Analytics workspace).
- **Dead letters:** events Event Grid could not deliver land in the `eventgrid-deadletter` container of the app's
  storage account.
- **Manual reconciliation** (non-HTTP functions are started through the admin API with the master key):
  `az rest --method post --uri https://<app>.azurewebsites.net/admin/functions/reconcile --headers x-functions-key=<master key> --body "{}"`
- **Undo:** restore a deleted server within 30 days from the Fusion report
  *Restore deleted devices and recover Tamper Protection passwords*.

## Lab validation runbook

[`lab/lab.ps1`](lab/README.md) deploys the module, creates a Flexible scale set whose VMs install the agent as
`az-<VM name>`, drives scale-in, a direct VM delete and reconciliation, and prints the decision lines.

## Known issues and limitations

- **Validated in one lab subscription** (see [lab/README.md](lab/README.md)). Not exercised: duplicate records,
  reconciliation deletes, watched subscriptions other than the function's own, Windows.
- **New subscriptions may have no quota for the legacy Linux Consumption (`Y1`) plan**, which is why the module uses
  Flex Consumption. B-series VM sizes may also have no capacity; the lab uses `Standard_D2als_v6`.
- **The Activity Log lags.** Delete entries appeared about 90 s after the delete in the lab. A reconciliation that
  runs in that window finds no evidence and skips; the next one catches up.
- **Only scale sets in Flexible orchestration and standalone VMs are covered.** Instances of a *Uniform* scale set are
  not `Microsoft.Compute/virtualMachines` resources. Scaling them in produces no VM delete event, and the inventory does
  not list them.
- **Reused VM names.** If a VM with the same name exists in any watched subscription when the event is handled, the
  event path skips it. Reconciliation also treats the name as live, so the old record is left to the native
  inactive-device rule. Without the deleted VM's `vmId`, the function cannot tell the two apart. VMs in subscriptions
  that are not watched are invisible: keep their Sophos groups outside the allowed prefixes.
- **Each delete event lists the VMs of every watched subscription** (only after the 404), to rule out a live VM with
  the same name. That costs a few ARM calls per event; on very large estates, consider Azure Resource Graph.
- **Hostname strategy only.** Duplicate records with the same hostname always abort.
- **One Event Grid system topic per subscription.** If a subscription already has one, `apply` fails. Adapt the module
  to reuse the existing topic.
- **One Activity Log pass per reconciliation:** it reads 90 days of Compute events in every watched subscription.
  That's slow on busy subscriptions.
- **No retries** (`max_delivery_attempts = 1`). A failed event raises the alert and is dead-lettered; the next
  reconciliation picks it up.
- **Flex Consumption:** cold starts add a few seconds; in the lab, decisions landed 20–30 s after the VM delete.
- **Key Vault:** soft delete is set to 7 days and purge protection is off, which suits a lab. Turn purge protection on
  for production.

## Risks

- **Every watched subscription's system topic sees all resource deletes.** The subscription filter keeps only VM
  deletes, but every VM delete in the subscription invokes the function. Scope the group prefixes per set of
  subscriptions.
- **The function's managed identity can read VMs and the Activity Log** in every watched subscription, and can read the
  Sophos credential. Anyone who can change the Function App (code or app settings) can use that credential.
- **The Function App uses the storage account key** (the platform default). Consider identity-based storage
  connections in production.
- **`dry_run = "false"` applies to the event path and to reconciliation at once.**

## Tests

```bash
cd azure
python -m pytest -q        # needs pytest and azure-functions (the platform package); the logic is stdlib-only
```
