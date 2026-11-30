variable "project_id" {
  description = "Project that hosts the function, topic, scheduler and secret."
  type        = string
}

variable "region" {
  description = "Region for the function, scheduler and source bucket."
  type        = string
  default     = "us-central1"
}

variable "allowed_group_prefixes" {
  description = "CSV of Sophos server group path prefixes the function may delete from (e.g. GCP\\). Required."
  type        = string
  validation {
    condition     = length(trimspace(var.allowed_group_prefixes)) > 0
    error_message = "allowed_group_prefixes is required."
  }
}

variable "watched_projects" {
  description = "Projects whose VM deletions trigger the function and that reconciliation inventories. Default: project_id."
  type        = list(string)
  default     = []
}

variable "dry_run" {
  description = "Log decisions without deleting. Set to \"false\" only after lab validation."
  type        = string
  default     = "true"
  validation {
    condition     = contains(["true", "false"], var.dry_run)
    error_message = "dry_run must be \"true\" or \"false\"."
  }
}

variable "hostname_template" {
  description = "Registered hostname format; {instance_id} is the numeric GCE instance id."
  type        = string
  default     = "gce-{instance_id}"
  validation {
    condition     = strcontains(var.hostname_template, "{instance_id}")
    error_message = "hostname_template must contain {instance_id}."
  }
}

variable "sophos_tenant_id" {
  description = "Required for partner/organization credentials."
  type        = string
  default     = ""
}

variable "sophos_api_host" {
  description = "Tenant data region host override, e.g. https://api-us03.central.sophos.com"
  type        = string
  default     = ""
}

variable "max_deletes_per_run" {
  type    = number
  default = 25
}

variable "reconcile_min_offline_hours" {
  type    = number
  default = 2
}

variable "log_level" {
  type    = string
  default = "INFO"
}

variable "alarm_email" {
  description = "Optional e-mail for the failure alert."
  type        = string
  default     = ""
}
