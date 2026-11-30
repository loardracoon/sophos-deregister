<#
.SYNOPSIS
  Manual end-to-end lab for sophos-deregister on Google Cloud (PowerShell 7+).

.DESCRIPTION
  Deploys the Terraform module with dry_run=true, creates a test MIG whose VMs install the Sophos agent as
  gce-<instance id>, drives scale-in / recreate / delete / reconcile, and prints the function's decision lines.
  Run the steps in order; see README.md next to this script.

.EXAMPLE
  ./lab.ps1 check -Project my-lab-project
  ./lab.ps1 up    -Project my-lab-project -Terraform C:\tools\terraform.exe
#>
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet("check", "up", "mig", "instances", "scale", "recreate", "delete-one", "reconcile", "logs", "down")]
    [string]$Step,
    [Parameter(Mandatory)] [string]$Project,
    [string]$Region = "us-east1",
    [string]$Zone = "us-east1-b",
    [int]$Size = 1,
    [string]$Since = "1h",
    [string]$Terraform = "terraform",
    [string]$Gcloud = "gcloud"
)
$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true

$Here = $PSScriptRoot
$TfDir = Join-Path $Here "..\terraform"
$VarFile = Join-Path $Here ".lab.tfvars.json"
$Mig = "sdr-lab-mig"
$Template = "sdr-lab-template"
$VmSa = "sdr-lab-vm@$Project.iam.gserviceaccount.com"
$InstallerSecret = "sdr-lab-installer-url"
$ApiSecret = "sophos-deregister-api-credential"
$Topic = "sophos-deregister-events"

function Invoke-Gcp { & $Gcloud @args --project $Project }

function Invoke-Terraform([string[]]$TfArgs) {
    # Terraform reuses gcloud's login through a short-lived access token (no application-default login needed).
    $env:GOOGLE_OAUTH_ACCESS_TOKEN = (& $Gcloud auth print-access-token)
    try { & $Terraform "-chdir=$TfDir" @TfArgs } finally { Remove-Item Env:GOOGLE_OAUTH_ACCESS_TOKEN -ErrorAction SilentlyContinue }
}

function Write-VarFile {
    @{
        project_id             = $Project
        region                 = $Region
        allowed_group_prefixes = "GCP\sdr-lab"
        dry_run                = "true"
    } | ConvertTo-Json | Set-Content -Encoding utf8NoBOM $VarFile
}

function Get-MigInstances {
    $rows = Invoke-Gcp compute instance-groups managed list-instances $Mig --zone $Zone --format=json | ConvertFrom-Json
    foreach ($r in $rows) {
        $name = $r.instance.Split("/")[-1]
        $id = Invoke-Gcp compute instances describe $name --zone $Zone --format="value(id)"
        [pscustomobject]@{ name = $name; id = $id; expected_hostname = "gce-$id"; status = $r.instanceStatus }
    }
}

switch ($Step) {
    "check" {
        # Permissions the Terraform module needs beyond Editor: IAM bindings, custom role, sinks, log bucket.
        $perms = "resourcemanager.projects.setIamPolicy", "iam.roles.create", "iam.serviceAccounts.create",
                 "secretmanager.secrets.setIamPolicy", "pubsub.topics.setIamPolicy", "run.services.setIamPolicy",
                 "logging.sinks.create", "logging.buckets.create", "cloudfunctions.functions.create",
                 "cloudscheduler.jobs.create", "compute.instanceGroupManagers.create"
        $token = & $Gcloud auth print-access-token
        try {
            $resp = Invoke-RestMethod -Method Post -ContentType "application/json" `
                -Uri "https://cloudresourcemanager.googleapis.com/v1/projects/${Project}:testIamPermissions" `
                -Headers @{ Authorization = "Bearer $token"; "X-Goog-User-Project" = $Project } `
                -Body (@{ permissions = $perms } | ConvertTo-Json)
        } finally { $token = $null }
        $missing = $perms | Where-Object { $_ -notin @($resp.permissions) }
        if ($missing) { "MISSING permissions:"; $missing | ForEach-Object { "  $_" }; exit 1 }
        "All required permissions present."
    }
    "up" {
        Write-VarFile
        Invoke-Terraform @("init", "-input=false")
        Invoke-Terraform @("apply", "-input=false", "-auto-approve", "-var-file=$VarFile")
        # Lab-only pieces: VM identity and the installer URL secret it reads.
        if (-not (Invoke-Gcp iam service-accounts list --filter="email:$VmSa" --format="value(email)")) {
            Invoke-Gcp iam service-accounts create sdr-lab-vm --display-name "sophos-deregister lab VMs"
        }
        if (-not (Invoke-Gcp secrets list --filter="name~/$InstallerSecret$" --format="value(name)")) {
            Invoke-Gcp secrets create $InstallerSecret --replication-policy automatic
        }
        Invoke-Gcp secrets add-iam-policy-binding $InstallerSecret --member "serviceAccount:$VmSa" `
            --role roles/secretmanager.secretAccessor --condition None | Out-Null
        @"

Infrastructure is up (dry_run=true). Now add the two secret values yourself, in PowerShell:

  '{"client_id":"<id>","client_secret":"<secret>"}' | gcloud secrets versions add $ApiSecret --data-file=- --project $Project
  '<Linux installer URL from Fusion>'                 | gcloud secrets versions add $InstallerSecret --data-file=- --project $Project

Then run: ./lab.ps1 mig -Project $Project
"@
    }
    "mig" {
        if (-not (Invoke-Gcp compute instance-templates list --filter="name=$Template" --format="value(name)")) {
            Invoke-Gcp compute instance-templates create $Template --machine-type e2-small `
                --image-family debian-12 --image-project debian-cloud `
                --service-account $VmSa --scopes cloud-platform `
                --metadata-from-file "startup-script=$(Join-Path $Here 'startup.sh')"
        }
        Invoke-Gcp compute instance-groups managed create $Mig --zone $Zone --template $Template --size $Size
        "MIG created. Wait ~5 min, then check that each VM shows in Fusion > Servers under GCP > sdr-lab:"
        Get-MigInstances | Format-Table
    }
    "instances" { Get-MigInstances | Format-Table }
    "scale" {
        Invoke-Gcp compute instance-groups managed resize $Mig --zone $Zone --size $Size
        Get-MigInstances | Format-Table
    }
    "recreate" {
        $victim = Get-MigInstances | Select-Object -First 1
        "Recreating $($victim.name) (old id $($victim.id)): the decision must target gce-$($victim.id), not the new VM."
        Invoke-Gcp compute instance-groups managed recreate-instances $Mig --zone $Zone --instances $victim.name
    }
    "delete-one" {
        $victim = Get-MigInstances | Select-Object -First 1
        "Deleting $($victim.name) (id $($victim.id))."
        Invoke-Gcp compute instance-groups managed delete-instances $Mig --zone $Zone --instances $victim.name
    }
    "reconcile" {
        Invoke-Gcp pubsub topics publish $Topic --message '{"detail-type":"Scheduled Event"}'
        "Reconcile requested. Run: ./lab.ps1 logs -Project $Project -Since 10m"
    }
    "logs" {
        $filter = 'resource.type="cloud_run_revision" AND resource.labels.service_name="sophos-deregister"' +
                  ' AND (jsonPayload.message:"\"action\"" OR severity>=ERROR)'
        $entries = Invoke-Gcp logging read $filter --freshness $Since --order asc --format=json | ConvertFrom-Json
        foreach ($e in $entries) {
            $msg = $e.jsonPayload.message
            $d = $null
            if ($msg -and $msg.StartsWith("{")) { try { $d = $msg | ConvertFrom-Json } catch { } }
            if ($d -and $d.action) {
                [pscustomobject]@{ time = $e.timestamp; source = $d.source; instance_id = $d.instance_id
                                   action = $d.action; reason = $d.reason; endpoint_id = $d.endpoint_id; dry_run = $d.dry_run }
            } else {
                [pscustomobject]@{ time = $e.timestamp; source = "LOG"; instance_id = ""; action = $e.severity
                                   reason = ($(if ($msg) { $msg } else { $e.textPayload }) -split "`n")[0]; endpoint_id = ""; dry_run = "" }
            }
        }
    }
    "down" {
        if (Invoke-Gcp compute instance-groups managed list --filter="name=$Mig" --format="value(name)") {
            Invoke-Gcp compute instance-groups managed delete $Mig --zone $Zone --quiet
        }
        if (Invoke-Gcp compute instance-templates list --filter="name=$Template" --format="value(name)") {
            Invoke-Gcp compute instance-templates delete $Template --quiet
        }
        if (Invoke-Gcp secrets list --filter="name~/$InstallerSecret$" --format="value(name)") { Invoke-Gcp secrets delete $InstallerSecret --quiet }
        if (Invoke-Gcp iam service-accounts list --filter="email:$VmSa" --format="value(email)") { Invoke-Gcp iam service-accounts delete $VmSa --quiet }
        Write-VarFile
        Invoke-Terraform @("destroy", "-input=false", "-auto-approve", "-var-file=$VarFile")
        "Lab removed. Delete the sdr-lab servers in Fusion if any remain (dry run never deletes them)."
    }
}
