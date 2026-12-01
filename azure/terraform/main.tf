# sophos-deregister on Azure: removes the Sophos Fusion server record of deleted VMs (VM Scale Sets in Flexible
# orchestration, standalone VMs) plus a daily reconciliation. Unofficial example; see the README.

terraform {
  required_version = ">= 1.5"
  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.0, < 5.0" }
    archive = { source = "hashicorp/archive", version = ">= 2.4" }
  }
}

provider "azurerm" {
  features {
    # Application Insights adds Smart Detection resources outside Terraform; without this, destroy fails on the
    # resource group. The group is created by this module and holds nothing else.
    resource_group {
      prevent_deletion_if_contains_resources = false
    }
  }
  subscription_id = var.subscription_id
}

data "azurerm_client_config" "current" {}

locals {
  name          = "sophos-deregister"
  suffix        = substr(md5("${var.subscription_id}/${var.location}"), 0, 6)
  subscriptions = distinct(concat([var.subscription_id], var.watched_subscriptions))
  secret_name   = "sophos-api-credential"
}

resource "azurerm_resource_group" "rg" {
  name     = "rg-${local.name}"
  location = var.location
}

# --- Audit trail and monitoring ----------------------------------------------------------

resource "azurerm_log_analytics_workspace" "logs" {
  name                = "log-${local.name}-${local.suffix}"
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location
  sku                 = "PerGB2018"
  retention_in_days   = 365 # decision lines (instance -> endpoint) kept for a year
}

resource "azurerm_application_insights" "ai" {
  name                = "appi-${local.name}-${local.suffix}"
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location
  workspace_id        = azurerm_log_analytics_workspace.logs.id
  application_type    = "other"
}

# --- Secret: the value is added outside Terraform, never through a variable ------------------

resource "azurerm_key_vault" "kv" {
  name                       = "kv-sdr-${local.suffix}"
  resource_group_name        = azurerm_resource_group.rg.name
  location                   = azurerm_resource_group.rg.location
  tenant_id                  = data.azurerm_client_config.current.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true
  soft_delete_retention_days = 7
}

# --- Function App ------------------------------------------------------------------------------

resource "azurerm_storage_account" "fn" {
  name                            = "stsdr${local.suffix}"
  resource_group_name             = azurerm_resource_group.rg.name
  location                        = azurerm_resource_group.rg.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  min_tls_version                 = "TLS1_2"
  allow_nested_items_to_be_public = false
}

resource "azurerm_storage_container" "deadletter" {
  name                  = "eventgrid-deadletter"
  storage_account_id    = azurerm_storage_account.fn.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "package" {
  name                  = "app-package"
  storage_account_id    = azurerm_storage_account.fn.id
  container_access_type = "private"
}

# Flex Consumption: new subscriptions get no quota for the legacy Linux Consumption (Y1) plan.
resource "azurerm_service_plan" "plan" {
  name                = "asp-${local.name}-${local.suffix}"
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location
  os_type             = "Linux"
  sku_name            = "FC1"
}

data "archive_file" "source" {
  type        = "zip"
  source_dir  = "${path.module}/../src"
  output_path = "${path.module}/.build/source.zip"
  excludes    = ["sophos_deregister/__pycache__", "__pycache__"]
}

resource "azurerm_function_app_flex_consumption" "fn" {
  name                        = "func-${local.name}-${local.suffix}"
  resource_group_name         = azurerm_resource_group.rg.name
  location                    = azurerm_resource_group.rg.location
  service_plan_id             = azurerm_service_plan.plan.id
  storage_container_type      = "blobContainer"
  storage_container_endpoint  = "${azurerm_storage_account.fn.primary_blob_endpoint}${azurerm_storage_container.package.name}"
  storage_authentication_type = "StorageAccountConnectionString"
  storage_access_key          = azurerm_storage_account.fn.primary_access_key
  runtime_name                = "python"
  runtime_version             = "3.12"
  maximum_instance_count      = 5 # protects the Sophos API rate limit (Lambda reserved concurrency equivalent)
  instance_memory_in_mb       = 512
  https_only                  = true

  identity {
    type = "SystemAssigned"
  }

  site_config {
    application_insights_connection_string = azurerm_application_insights.ai.connection_string
  }

  app_settings = {
    SOPHOS_SECRET               = "${azurerm_key_vault.kv.vault_uri}secrets/${local.secret_name}"
    SOPHOS_TENANT_ID            = var.sophos_tenant_id
    SOPHOS_API_HOST             = var.sophos_api_host
    HOSTNAME_TEMPLATE           = var.hostname_template
    ALLOWED_GROUP_PREFIXES      = var.allowed_group_prefixes
    DRY_RUN                     = var.dry_run
    MAX_DELETES_PER_RUN         = tostring(var.max_deletes_per_run)
    RECONCILE_MIN_OFFLINE_HOURS = tostring(var.reconcile_min_offline_hours)
    RECONCILE_SUBSCRIPTIONS     = join(",", local.subscriptions)
    LOG_LEVEL                   = var.log_level
  }
}

# The provider's zip_deploy_file fails on Flex Consumption (deployment service 404), so the code goes through the
# Azure CLI (OneDeploy). No build step: the code is stdlib-only and the Python worker provides azure.functions.
resource "terraform_data" "code" {
  triggers_replace = [data.archive_file.source.output_sha256, azurerm_function_app_flex_consumption.fn.id]
  provisioner "local-exec" {
    command = "az functionapp deployment source config-zip --subscription ${var.subscription_id} -g ${azurerm_resource_group.rg.name} -n ${azurerm_function_app_flex_consumption.fn.name} --src ${data.archive_file.source.output_path}"
  }
}

# --- Least privilege -----------------------------------------------------------------------------

resource "azurerm_role_assignment" "secret_reader" {
  scope                = azurerm_key_vault.kv.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_function_app_flex_consumption.fn.identity[0].principal_id
}

# Read-only: list/get VMs and read the Activity Log, in every watched subscription.
resource "azurerm_role_definition" "reader" {
  name              = "sophos-deregister reader ${local.suffix}"
  scope             = "/subscriptions/${var.subscription_id}"
  assignable_scopes = [for s in local.subscriptions : "/subscriptions/${s}"]
  permissions {
    actions = ["Microsoft.Compute/virtualMachines/read", "Microsoft.Insights/eventtypes/values/read"]
  }
}

resource "azurerm_role_assignment" "reader" {
  for_each           = toset(local.subscriptions)
  scope              = "/subscriptions/${each.key}"
  role_definition_id = azurerm_role_definition.reader.role_definition_resource_id
  principal_id       = azurerm_function_app_flex_consumption.fn.identity[0].principal_id
}

# --- Events: successful VM deletes in each watched subscription -> Event Grid -> function ------

resource "azurerm_eventgrid_system_topic" "subscription" {
  for_each            = toset(local.subscriptions)
  name                = "evgt-sdr-${substr(each.key, 0, 8)}"
  resource_group_name = azurerm_resource_group.rg.name
  location            = "global"
  source_resource_id  = "/subscriptions/${each.key}"
  topic_type          = "Microsoft.Resources.Subscriptions"
}

resource "azurerm_eventgrid_system_topic_event_subscription" "vm_deletes" {
  for_each             = azurerm_eventgrid_system_topic.subscription
  name                 = "sdr-vm-deletes"
  system_topic         = each.value.name
  resource_group_name  = azurerm_resource_group.rg.name
  included_event_types = ["Microsoft.Resources.ResourceDeleteSuccess"]
  depends_on           = [terraform_data.code] # Event Grid validates that the vm_deleted function exists

  advanced_filter {
    string_in {
      key    = "data.operationName"
      values = ["Microsoft.Compute/virtualMachines/delete"]
    }
  }

  azure_function_endpoint {
    function_id                       = "${azurerm_function_app_flex_consumption.fn.id}/functions/vm_deleted"
    max_events_per_batch              = 1
    preferred_batch_size_in_kilobytes = 64 # the service default; unset, every plan shows a change
  }

  # No retries: the next reconciliation catches misses. Undeliverable events land in the dead-letter container.
  retry_policy {
    max_delivery_attempts = 1
    event_time_to_live    = 1440
  }

  storage_blob_dead_letter_destination {
    storage_account_id          = azurerm_storage_account.fn.id
    storage_blob_container_name = azurerm_storage_container.deadletter.name
  }
}

# --- Alerting ----------------------------------------------------------------------------------

resource "azurerm_monitor_action_group" "alerts" {
  name                = "ag-${local.name}"
  resource_group_name = azurerm_resource_group.rg.name
  short_name          = "sdr"

  dynamic "email_receiver" {
    for_each = var.alarm_email == "" ? [] : [var.alarm_email]
    content {
      name          = "operator"
      email_address = email_receiver.value
    }
  }
}

resource "azurerm_monitor_scheduled_query_rules_alert_v2" "failures" {
  name                 = "sophos-deregister failed or aborted"
  resource_group_name  = azurerm_resource_group.rg.name
  location             = azurerm_resource_group.rg.location
  scopes               = [azurerm_application_insights.ai.id]
  evaluation_frequency = "PT5M"
  window_duration      = "PT5M"
  severity             = 2
  description          = "Abort (ambiguous match, group not allowed, inventory unknown) or API failure. Check the decision lines in Application Insights traces."

  criteria {
    query                   = <<-KQL
      union exceptions, (traces | where severityLevel >= 3)
      | where cloud_RoleName =~ "${azurerm_function_app_flex_consumption.fn.name}"
    KQL
    time_aggregation_method = "Count"
    operator                = "GreaterThan"
    threshold               = 0
  }

  action {
    action_groups = [azurerm_monitor_action_group.alerts.id]
  }
}

output "function_app_name" {
  value = azurerm_function_app_flex_consumption.fn.name
}

output "key_vault_name" {
  description = "Add the Sophos API credential as secret sophos-api-credential in this vault."
  value       = azurerm_key_vault.kv.name
}

output "dead_letter_container" {
  value = "${azurerm_storage_account.fn.name}/${azurerm_storage_container.deadletter.name}"
}
