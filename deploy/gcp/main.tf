# sophos-deregister on Google Cloud: removes the Sophos Fusion server record of deleted GCE VMs
# (MIG scale-in, autohealing/recreate, manual delete, Spot with DELETE action) plus a daily reconciliation.

terraform {
  required_version = ">= 1.5"
  required_providers {
    google  = { source = "hashicorp/google", version = ">= 5.0" }
    archive = { source = "hashicorp/archive", version = ">= 2.4" }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  name     = "sophos-deregister"
  projects = distinct(concat([var.project_id], var.watched_projects))
  fn_sa    = "serviceAccount:${google_service_account.fn.email}"
}

resource "google_project_service" "apis" {
  for_each = toset([
    "artifactregistry.googleapis.com", "cloudbuild.googleapis.com", "cloudfunctions.googleapis.com",
    "cloudscheduler.googleapis.com", "compute.googleapis.com", "eventarc.googleapis.com",
    "logging.googleapis.com", "monitoring.googleapis.com", "pubsub.googleapis.com", "run.googleapis.com",
    "secretmanager.googleapis.com",
  ])
  service            = each.key
  disable_on_destroy = false
}

# --- Identity and least privilege ------------------------------------------------

resource "google_service_account" "fn" {
  account_id   = local.name
  display_name = "sophos-deregister function"
}

# Read-only: get/list VMs and read Admin Activity audit logs, in every watched project.
resource "google_project_iam_custom_role" "reader" {
  for_each    = toset(local.projects)
  project     = each.key
  role_id     = "sophosDeregisterReader"
  title       = "sophos-deregister reader"
  permissions = ["compute.instances.get", "compute.instances.list", "logging.logEntries.list"]
}

resource "google_project_iam_member" "reader" {
  for_each = toset(local.projects)
  project  = each.key
  role     = google_project_iam_custom_role.reader[each.key].id
  member   = local.fn_sa
}

# --- Secret: the value is added outside Terraform, never through a variable --------

resource "google_secret_manager_secret" "sophos" {
  secret_id = "${local.name}-api-credential"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "fn" {
  secret_id = google_secret_manager_secret.sophos.id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.fn_sa
}

# --- Events: completed VM deletes from the Admin Activity audit log -> Pub/Sub ------

resource "google_pubsub_topic" "events" {
  name       = "${local.name}-events"
  depends_on = [google_project_service.apis]
}

resource "google_logging_project_sink" "vm_deletes" {
  for_each               = toset(local.projects)
  project                = each.key
  name                   = "${local.name}-vm-deletes"
  destination            = "pubsub.googleapis.com/${google_pubsub_topic.events.id}"
  unique_writer_identity = true
  filter                 = <<-EOT
    logName="projects/${each.key}/logs/cloudaudit.googleapis.com%2Factivity"
    resource.type="gce_instance"
    protoPayload.methodName=("v1.compute.instances.delete" OR "beta.compute.instances.delete")
    operation.last=true
  EOT
}

resource "google_pubsub_topic_iam_member" "sink_writer" {
  for_each = google_logging_project_sink.vm_deletes
  topic    = google_pubsub_topic.events.id
  role     = "roles/pubsub.publisher"
  member   = each.value.writer_identity
}

# Daily reconciliation: the handler keys reconcile mode on this payload.
resource "google_cloud_scheduler_job" "reconcile" {
  name      = "${local.name}-reconcile"
  region    = var.region
  schedule  = "15 4 * * *"
  time_zone = "Etc/UTC"
  pubsub_target {
    topic_name = google_pubsub_topic.events.id
    data       = base64encode(jsonencode({ "detail-type" = "Scheduled Event" }))
  }
  depends_on = [google_project_service.apis]
}

# --- Function ---------------------------------------------------------------------

data "archive_file" "source" {
  type        = "zip"
  source_dir  = "${path.module}/../../src"
  output_path = "${path.module}/.build/source.zip"
}

resource "google_storage_bucket" "source" {
  name                        = "${var.project_id}-${local.name}-src"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
}

resource "google_storage_bucket_object" "source" {
  name   = "source-${data.archive_file.source.output_md5}.zip"
  bucket = google_storage_bucket.source.name
  source = data.archive_file.source.output_path
}

resource "google_cloudfunctions2_function" "fn" {
  name     = local.name
  location = var.region

  build_config {
    runtime     = "python312"
    entry_point = "gcp_entry"
    source {
      storage_source {
        bucket = google_storage_bucket.source.name
        object = google_storage_bucket_object.source.name
      }
    }
  }

  service_config {
    available_memory      = "256M"
    timeout_seconds       = 300
    max_instance_count    = 5 # protects the Sophos API rate limit (Lambda reserved concurrency equivalent)
    ingress_settings      = "ALLOW_INTERNAL_ONLY"
    service_account_email = google_service_account.fn.email
    environment_variables = {
      CLOUD_PROVIDER              = "gcp"
      SOPHOS_SECRET               = "${google_secret_manager_secret.sophos.id}/versions/latest"
      SOPHOS_TENANT_ID            = var.sophos_tenant_id
      SOPHOS_API_HOST             = var.sophos_api_host
      MATCH_STRATEGY              = "hostname"
      HOSTNAME_TEMPLATE           = var.hostname_template
      ALLOWED_GROUP_PREFIXES      = var.allowed_group_prefixes
      DRY_RUN                     = var.dry_run
      MAX_DELETES_PER_RUN         = tostring(var.max_deletes_per_run)
      RECONCILE_MIN_OFFLINE_HOURS = tostring(var.reconcile_min_offline_hours)
      RECONCILE_PROJECTS          = join(",", local.projects)
      LOG_LEVEL                   = var.log_level
    }
  }

  event_trigger {
    trigger_region        = var.region
    event_type            = "google.cloud.pubsub.topic.v1.messagePublished"
    pubsub_topic          = google_pubsub_topic.events.id
    service_account_email = google_service_account.fn.email
    # No retries: a retried reconcile would delete another MAX_DELETES_PER_RUN batch; the next run catches misses.
    retry_policy = "RETRY_POLICY_DO_NOT_RETRY"
  }

  depends_on = [google_project_service.apis, google_secret_manager_secret_iam_member.fn]
}

# The Eventarc trigger identity must be allowed to invoke the function's Cloud Run service.
resource "google_cloud_run_v2_service_iam_member" "invoker" {
  name     = google_cloudfunctions2_function.fn.name
  location = var.region
  role     = "roles/run.invoker"
  member   = local.fn_sa
}

# --- Audit trail and alerting -------------------------------------------------------

# Decision lines (instance_id -> endpoint_id) kept for 365 days instead of the _Default bucket's 30.
resource "google_logging_project_bucket_config" "audit" {
  project        = var.project_id
  location       = "global"
  bucket_id      = local.name
  retention_days = 365
}

resource "google_logging_project_sink" "fn_logs" {
  name                   = "${local.name}-logs"
  destination            = "logging.googleapis.com/${google_logging_project_bucket_config.audit.id}"
  unique_writer_identity = true
  filter                 = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${local.name}\""
}

resource "google_logging_metric" "failures" {
  name   = "sophos_deregister_failures"
  filter = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${local.name}\" AND severity>=ERROR"
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
}

resource "google_monitoring_notification_channel" "email" {
  count        = var.alarm_email == "" ? 0 : 1
  display_name = "sophos-deregister alerts"
  type         = "email"
  labels       = { email_address = var.alarm_email }
}

resource "google_monitoring_alert_policy" "failures" {
  display_name = "sophos-deregister failed or aborted"
  combiner     = "OR"
  conditions {
    display_name = "Errors in sophos-deregister logs"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.failures.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  documentation {
    content = "Abort (ambiguous match, group not allowed, inventory unknown) or API failure. Check the decision lines in the sophos-deregister log bucket."
  }
  notification_channels = google_monitoring_notification_channel.email[*].id
}

output "function_name" {
  value = google_cloudfunctions2_function.fn.name
}

output "secret_id" {
  description = "Add the Sophos API credential as a version of this secret."
  value       = google_secret_manager_secret.sophos.id
}

output "events_topic" {
  value = google_pubsub_topic.events.id
}
