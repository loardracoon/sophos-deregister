<#
.SYNOPSIS
  Manual end-to-end lab for sophos-deregister on Azure (PowerShell 7+, Azure CLI, Terraform).

.DESCRIPTION
  Applies the Terraform module with dry_run=true, creates a Flexible VM scale set whose instances install the Sophos
  agent as az-<VM name>, drives scale-in / manual delete / reconcile, and prints the function's decision lines.
  Run the steps in order; see README.md next to this script.

.EXAMPLE
  ./lab.ps1 up   -Subscription <subscription id>
  ./lab.ps1 vmss -Subscription <subscription id>
#>
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet("up", "secrets", "vmss", "instances", "scale", "delete-one", "reconcile", "logs", "down")]
    [string]$Step,
    [Parameter(Mandatory)] [string]$Subscription,
    [string]$Location = "eastus2",
    [string]$VmLocation = "",  # scale set region, when the function region has no capacity for the VM size
    [int]$Size = 1,
    [int]$SinceMinutes = 60,
    [string]$DryRun = "true",
    [string]$VmSku = "Standard_D2als_v6",  # B-series often has no capacity for new subscriptions
    [string]$Terraform = "terraform"
)
$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true

$Here = $PSScriptRoot
$TfDir = Join-Path $Here ".." "terraform"
$AppRg = "rg-sophos-deregister"
$LabRg = "rg-sdr-lab"
$Vmss = "sdrlab"
$Identity = "id-sdr-lab"
$Group = "AZURE\sdr-lab"
$KeyFile = Join-Path $Here ".lab-key"

function Invoke-Tf { & $Terraform "-chdir=$TfDir" @args }
function Get-TfOutput([string]$Key) { Invoke-Tf output -raw $Key }
function Get-VaultId { az keyvault show -n (Get-TfOutput key_vault_name) --subscription $Subscription --query id -o tsv }

function Get-LabVms {
    $rows = az vm list -g $LabRg --subscription $Subscription -d --query "[].{name:name,state:powerState}" -o json | ConvertFrom-Json
    foreach ($v in @($rows)) {
        if ($v) { [pscustomobject]@{ vm = $v.name; expected_hostname = "az-$($v.name)"; state = $v.state } }
    }
}

switch ($Step) {
    "up" {
        $tfVars = @("-var", "subscription_id=$Subscription", "-var", "location=$Location",
                    "-var", "allowed_group_prefixes=$Group", "-var", "dry_run=$DryRun")
        Invoke-Tf init -input=false | Out-Null
        Invoke-Tf apply -input=false -auto-approve @tfVars
        # Lets the signed-in user write the two lab secrets into the RBAC vault.
        $me = az ad signed-in-user show --query id -o tsv
        $vault = Get-VaultId
        if (-not (az role assignment list --assignee $me --scope $vault --role "Key Vault Secrets Officer" --query "[].id" -o tsv)) {
            az role assignment create --assignee-object-id $me --assignee-principal-type User --role "Key Vault Secrets Officer" --scope $vault | Out-Null
        }
        "Deployed (dry_run=$DryRun). Wait ~1 min for the role to propagate, then run: ./lab.ps1 secrets -Subscription $Subscription"
    }
    "secrets" {
        # Hidden prompts + temp files: no shell quoting of JSON, nothing echoed or left in history.
        $vaultName = Get-TfOutput key_vault_name
        $clientId = Read-Host "Sophos API client_id"
        $clientSecret = ConvertFrom-SecureString (Read-Host "Sophos API client_secret" -AsSecureString) -AsPlainText
        $url = ConvertFrom-SecureString (Read-Host "Linux installer URL from Fusion" -AsSecureString) -AsPlainText
        $credFile, $urlFile = (New-TemporaryFile), (New-TemporaryFile)
        try {
            Set-Content -NoNewline -Encoding utf8NoBOM $credFile (@{ client_id = $clientId.Trim(); client_secret = $clientSecret.Trim() } | ConvertTo-Json -Compress)
            Set-Content -NoNewline -Encoding utf8NoBOM $urlFile $url.Trim()
            az keyvault secret set --vault-name $vaultName --name sophos-api-credential --file $credFile --subscription $Subscription --query id -o none
            az keyvault secret set --vault-name $vaultName --name sophos-linux-installer-url --file $urlFile --subscription $Subscription --query id -o none
        } finally {
            Remove-Item $credFile, $urlFile -ErrorAction SilentlyContinue
            $clientSecret = $url = $null
        }
        "Secrets sophos-api-credential and sophos-linux-installer-url updated in $vaultName."
    }
    "vmss" {
        $vaultName = Get-TfOutput key_vault_name
        az group create -n $LabRg -l $Location --subscription $Subscription -o none
        # Instance identity: read the installer URL secret only.
        $idJson = az identity create -g $LabRg -n $Identity --subscription $Subscription -o json | ConvertFrom-Json
        $secretScope = "$(Get-VaultId)/secrets/sophos-linux-installer-url"
        if (-not (az role assignment list --assignee $idJson.principalId --scope $secretScope --query "[].id" -o tsv)) {
            az role assignment create --assignee-object-id $idJson.principalId --assignee-principal-type ServicePrincipal `
                --role "Key Vault Secrets User" --scope $secretScope -o none
        }
        if (-not (Test-Path $KeyFile)) { ssh-keygen -q -t ed25519 -N "" -f $KeyFile }
        $customData = Join-Path $Here ".lab-userdata.sh"
        (Get-Content -Raw (Join-Path $Here "userdata.sh")).Replace("__VAULT__", $vaultName).Replace("__GROUP__", $Group).Replace("`r`n", "`n") |
            Set-Content -NoNewline -Encoding utf8NoBOM $customData
        # No inbound rules; a public IP per VM gives outbound access for the installer (new VNets have no default outbound).
        $vmLoc = if ($VmLocation) { $VmLocation } else { $Location }
        az network nsg create -g $LabRg -n "nsg-$Vmss" -l $vmLoc --subscription $Subscription -o none
        az vmss create -g $LabRg -n $Vmss -l $vmLoc --subscription $Subscription --orchestration-mode Flexible `
            --image Ubuntu2204 --vm-sku $VmSku --instance-count $Size --platform-fault-domain-count 1 `
            --admin-username azureuser --ssh-key-values "$KeyFile.pub" --assign-identity $idJson.id `
            --custom-data $customData --public-ip-per-vm --nsg "nsg-$Vmss" --lb '""' -o none  # literal "": PowerShell drops a bare empty argument to az.cmd
        "Scale set $Vmss created with $Size instance(s). Wait ~5 min, then check Fusion > Servers > $Group."
        Get-LabVms | Format-Table
    }
    "instances" { Get-LabVms | Format-Table }
    "scale" {
        az vmss scale -g $LabRg -n $Vmss --new-capacity $Size --subscription $Subscription -o none
        Get-LabVms | Format-Table
    }
    "delete-one" {
        # Deleted as a VM, not through the scale set capacity: same event type, different caller.
        $victim = Get-LabVms | Select-Object -First 1
        "Deleting $($victim.vm)."
        az vm delete -g $LabRg -n $victim.vm --subscription $Subscription --yes
    }
    "reconcile" {
        # Timer functions run on demand through the admin API with the master key (kept out of the output).
        $app = Get-TfOutput function_app_name
        $key = az functionapp keys list -g $AppRg -n $app --subscription $Subscription --query masterKey -o tsv
        Invoke-WebRequest -Method Post -Uri "https://$app.azurewebsites.net/admin/functions/reconcile" `
            -Headers @{ "x-functions-key" = $key } -ContentType "application/json" -Body "{}" | Select-Object StatusCode
        "Reconcile started; its decision lines show in ./lab.ps1 logs after a few minutes."
    }
    "logs" {
        $ws = az monitor log-analytics workspace list -g $AppRg --subscription $Subscription --query "[0].customerId" -o tsv
        $kql = "union AppTraces, AppExceptions | where TimeGenerated > ago($($SinceMinutes)m) " +
               "| where Message has '`"action`"' or SeverityLevel >= 3 or isnotempty(OuterMessage) " +
               "| project TimeGenerated, Message = coalesce(Message, OuterMessage), SeverityLevel | order by TimeGenerated asc"
        # Query API through az rest: "az monitor log-analytics query" needs a preview extension.
        $body = New-TemporaryFile
        Set-Content -Encoding utf8NoBOM $body (@{ query = $kql } | ConvertTo-Json -Compress)
        try {
            $res = az rest --method post --url "https://api.loganalytics.io/v1/workspaces/$ws/query" --resource "https://api.loganalytics.io" `
                --body "@$body" -o json | ConvertFrom-Json
        } finally { Remove-Item $body -ErrorAction SilentlyContinue }
        foreach ($row in @($res.tables[0].rows)) {
            if (-not $row) { continue }
            $r = [pscustomobject]@{ TimeGenerated = $row[0]; Message = [string]$row[1] }
            $time = ([datetime]$r.TimeGenerated).ToUniversalTime().ToString("HH:mm:ss")
            $json = [regex]::Match($r.Message, '\{.*"action".*\}').Value
            if ($json) {
                $d = $json | ConvertFrom-Json
                [pscustomobject]@{ time = $time; source = $d.source; instance_id = $d.instance_id; action = $d.action
                                   reason = $d.reason; endpoint_id = $d.endpoint_id; dry_run = $d.dry_run }
            } else {
                [pscustomobject]@{ time = $time; source = "LOG"; instance_id = ""; action = ""
                                   reason = $r.Message.Trim().Split("`n")[0]; endpoint_id = ""; dry_run = "" }
            }
        }
    }
    "down" {
        if ((az group exists -n $LabRg --subscription $Subscription) -eq "true") {
            "Deleting $LabRg (scale set, identity, network)..."
            az group delete -n $LabRg --subscription $Subscription --yes
        }
        Invoke-Tf destroy -input=false -auto-approve -var "subscription_id=$Subscription" -var "location=$Location" `
            -var "allowed_group_prefixes=$Group"
        Remove-Item $KeyFile, "$KeyFile.pub", (Join-Path $Here ".lab-userdata.sh") -ErrorAction SilentlyContinue
        "Lab removed. The Key Vault stays soft-deleted for 7 days; delete the sdr-lab servers in Fusion if any remain."
    }
}
