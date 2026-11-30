<#
.SYNOPSIS
  Manual end-to-end lab for sophos-deregister on AWS (PowerShell 7+).

.DESCRIPTION
  Deploys the SAM stack with DryRun=true, creates a test Auto Scaling group whose instances install the Sophos agent
  with the instance id as hostname, drives scale-in / manual terminate / reconcile, and prints the function's
  decision lines. Run the steps in order; see README.md next to this script.

.EXAMPLE
  ./lab.ps1 up  -AwsProfile my-profile -Region us-east-2
  ./lab.ps1 asg -AwsProfile my-profile -Region us-east-2
#>
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet("up", "secrets", "asg", "instances", "scale", "terminate-one", "reconcile", "logs", "down")]
    [string]$Step,
    [string]$AwsProfile = "default",
    [Parameter(Mandatory)] [string]$Region,
    [int]$Size = 1,
    [int]$SinceMinutes = 60,
    [string]$DryRun = "true",
    [string]$InstanceType = "t3.small",
    [string]$Aws = "aws",
    [string]$Sam = "sam"
)
$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true

$Here = $PSScriptRoot
$AppDir = Join-Path $Here ".."
$Stack = "sdr-lab"
$Asg = "sdr-lab-asg"
$Template = "sdr-lab-lt"
$Role = "sdr-lab-instance"
$Param = "/sdr-lab/linux-installer-url"
$LogGroup = "/aws/lambda/$Stack-sophos-deregister"

function Invoke-Aws { & $Aws @args --profile $AwsProfile --region $Region }

function Get-StackOutput([string]$Key) {
    Invoke-Aws cloudformation describe-stacks --stack-name $Stack --query "Stacks[0].Outputs[?OutputKey=='$Key'].OutputValue" --output text
}

function Get-AsgInstances {
    $rows = Invoke-Aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names $Asg `
        --query "AutoScalingGroups[0].Instances[].{id:InstanceId,state:LifecycleState}" --output json | ConvertFrom-Json
    foreach ($i in @($rows)) {
        if ($i) { [pscustomobject]@{ instance_id = $i.id; expected_hostname = $i.id; lifecycle = $i.state } }
    }
}

switch ($Step) {
    "up" {
        Push-Location $AppDir
        try {
            & $Sam build
            & $Sam deploy --stack-name $Stack --resolve-s3 --capabilities CAPABILITY_IAM `
                --no-confirm-changeset --no-fail-on-empty-changeset --profile $AwsProfile --region $Region `
                --parameter-overrides "AllowedGroupPrefixes=AWS\sdr-lab" "AutoScalingGroupNames=$Asg" "DryRun=$DryRun"
        } finally { Pop-Location }
        $secret = Get-StackOutput "SecretArn"
        @"

Stack $Stack is up (DryRun=$DryRun). Now add the two secret values yourself:

  aws secretsmanager put-secret-value --secret-id $secret --secret-string '{"client_id":"<id>","client_secret":"<secret>"}' --profile $AwsProfile --region $Region
  aws ssm put-parameter --name $Param --type SecureString --value '<Linux installer URL from Fusion>' --profile $AwsProfile --region $Region

Then run: ./lab.ps1 asg -AwsProfile $AwsProfile -Region $Region
"@
    }
    "secrets" {
        # Hidden prompts + temp files: no shell quoting of JSON, nothing echoed or left in history.
        $secretArn = Get-StackOutput "SecretArn"
        $clientId = Read-Host "Sophos API client_id"
        $clientSecret = ConvertFrom-SecureString (Read-Host "Sophos API client_secret" -AsSecureString) -AsPlainText
        $url = ConvertFrom-SecureString (Read-Host "Linux installer URL from Fusion" -AsSecureString) -AsPlainText
        $credFile, $urlFile = (New-TemporaryFile), (New-TemporaryFile)
        try {
            Set-Content -NoNewline -Encoding utf8NoBOM $credFile (@{ client_id = $clientId.Trim(); client_secret = $clientSecret.Trim() } | ConvertTo-Json -Compress)
            Set-Content -NoNewline -Encoding utf8NoBOM $urlFile $url.Trim()
            Invoke-Aws secretsmanager put-secret-value --secret-id $secretArn --secret-string "file://$credFile" | Out-Null
            Invoke-Aws ssm put-parameter --name $Param --type SecureString --overwrite --value "file://$urlFile" | Out-Null
        } finally {
            Remove-Item $credFile, $urlFile -ErrorAction SilentlyContinue
            $clientSecret = $url = $null
        }
        "Secret and installer URL parameter updated."
    }
    "asg" {
        $account = Invoke-Aws sts get-caller-identity --query Account --output text
        # Instance identity: read the installer URL parameter only.
        if (-not (Invoke-Aws iam list-roles --query "Roles[?RoleName=='$Role'].RoleName" --output text)) {
            $trust = '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
            Invoke-Aws iam create-role --role-name $Role --assume-role-policy-document $trust | Out-Null
            $policy = @{ Version = "2012-10-17"; Statement = @(@{ Effect = "Allow"; Action = "ssm:GetParameter"
                         Resource = "arn:aws:ssm:${Region}:${account}:parameter$Param" }) } | ConvertTo-Json -Depth 5 -Compress
            Invoke-Aws iam put-role-policy --role-name $Role --policy-name read-installer-url --policy-document $policy
            Invoke-Aws iam create-instance-profile --instance-profile-name $Role | Out-Null
            Invoke-Aws iam add-role-to-instance-profile --instance-profile-name $Role --role-name $Role
            Start-Sleep -Seconds 15  # instance profiles take a few seconds to become usable by EC2
        }
        $ami = Invoke-Aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64 `
            --query Parameter.Value --output text
        $userData = [Convert]::ToBase64String([IO.File]::ReadAllBytes((Join-Path $Here "userdata.sh")))
        $lt = @{ ImageId = $ami; InstanceType = $InstanceType; UserData = $userData
                 IamInstanceProfile = @{ Name = $Role }
                 MetadataOptions = @{ HttpTokens = "required"; HttpEndpoint = "enabled" }
                 TagSpecifications = @(@{ ResourceType = "instance"; Tags = @(@{ Key = "Name"; Value = "sdr-lab" }) }) } |
              ConvertTo-Json -Depth 6 -Compress
        $ltFile = Join-Path $Here ".lab-lt.json"
        Set-Content -Encoding utf8NoBOM $ltFile $lt
        if (-not (Invoke-Aws ec2 describe-launch-templates --filters "Name=launch-template-name,Values=$Template" --query "LaunchTemplates[].LaunchTemplateName" --output text)) {
            Invoke-Aws ec2 create-launch-template --launch-template-name $Template --launch-template-data "file://$ltFile" | Out-Null
        }
        # Quoted: an unquoted a,b argument becomes a PowerShell array before it reaches aws.
        $subnets = (Invoke-Aws ec2 describe-subnets --filters "Name=default-for-az,Values=true" --query "Subnets[].SubnetId" --output text) -split "\s+" -join ","
        Invoke-Aws autoscaling create-auto-scaling-group --auto-scaling-group-name $Asg `
            --launch-template "LaunchTemplateName=$Template,Version=`$Latest" --min-size 0 --max-size 3 --desired-capacity 0 `
            --vpc-zone-identifier $subnets --tags "Key=sophos-deregister,Value=true,PropagateAtLaunch=false"
        Invoke-Aws autoscaling put-lifecycle-hook --auto-scaling-group-name $Asg --lifecycle-hook-name sophos-deregister `
            --lifecycle-transition autoscaling:EC2_INSTANCE_TERMINATING --heartbeat-timeout 120 --default-result CONTINUE
        Invoke-Aws autoscaling set-desired-capacity --auto-scaling-group-name $Asg --desired-capacity $Size
        "ASG $Asg created with $Size instance(s). Wait ~5 min, then check Fusion > Servers > AWS > sdr-lab."
    }
    "instances" { Get-AsgInstances | Format-Table }
    "scale" {
        Invoke-Aws autoscaling set-desired-capacity --auto-scaling-group-name $Asg --desired-capacity $Size
        Get-AsgInstances | Format-Table
    }
    "terminate-one" {
        # Terminated through EC2, not the ASG: no lifecycle hook, so this exercises the state-change path.
        $victim = Get-AsgInstances | Where-Object lifecycle -eq "InService" | Select-Object -First 1
        "Terminating $($victim.instance_id) through EC2."
        Invoke-Aws ec2 terminate-instances --instance-ids $victim.instance_id | Out-Null
    }
    "reconcile" {
        $fn = Get-StackOutput "FunctionName"
        $out = Join-Path $Here ".reconcile-out.json"
        Invoke-Aws lambda invoke --function-name $fn --cli-binary-format raw-in-base64-out `
            --payload '{"detail-type":"Scheduled Event"}' $out | Out-Null
        Get-Content $out
    }
    "logs" {
        $start = [DateTimeOffset]::UtcNow.AddMinutes(-$SinceMinutes).ToUnixTimeMilliseconds()
        $events = Invoke-Aws logs filter-log-events --log-group-name $LogGroup --start-time $start --output json | ConvertFrom-Json
        foreach ($e in $events.events) {
            $time = [DateTimeOffset]::FromUnixTimeMilliseconds($e.timestamp).UtcDateTime.ToString("HH:mm:ss")
            $json = [regex]::Match($e.message, '\{.*"action".*\}').Value
            if ($json) {
                $d = $json | ConvertFrom-Json
                [pscustomobject]@{ time = $time; source = $d.source; instance_id = $d.instance_id; action = $d.action
                                   reason = $d.reason; endpoint_id = $d.endpoint_id; dry_run = $d.dry_run }
            } elseif ($e.message -match "ERROR|WARNING|Traceback|Task timed out") {
                [pscustomobject]@{ time = $time; source = "LOG"; instance_id = ""; action = ""
                                   reason = $e.message.Trim().Split("`n")[0]; endpoint_id = ""; dry_run = "" }
            }
        }
    }
    "down" {
        if (Invoke-Aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names $Asg --query "AutoScalingGroups[].AutoScalingGroupName" --output text) {
            Invoke-Aws autoscaling delete-auto-scaling-group --auto-scaling-group-name $Asg --force-delete
            "Waiting for the ASG instances to terminate..."
            while (Invoke-Aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names $Asg --query "AutoScalingGroups[].AutoScalingGroupName" --output text) { Start-Sleep 15 }
        }
        if (Invoke-Aws ec2 describe-launch-templates --filters "Name=launch-template-name,Values=$Template" --query "LaunchTemplates[].LaunchTemplateName" --output text) {
            Invoke-Aws ec2 delete-launch-template --launch-template-name $Template | Out-Null
        }
        if (Invoke-Aws iam list-roles --query "Roles[?RoleName=='$Role'].RoleName" --output text) {
            Invoke-Aws iam remove-role-from-instance-profile --instance-profile-name $Role --role-name $Role
            Invoke-Aws iam delete-instance-profile --instance-profile-name $Role
            Invoke-Aws iam delete-role-policy --role-name $Role --policy-name read-installer-url
            Invoke-Aws iam delete-role --role-name $Role
        }
        if (Invoke-Aws ssm describe-parameters --parameter-filters "Key=Name,Values=$Param" --query "Parameters[].Name" --output text) {
            Invoke-Aws ssm delete-parameter --name $Param
        }
        & $Sam delete --stack-name $Stack --no-prompts --profile $AwsProfile --region $Region
        "Lab removed. The KMS key is scheduled for deletion (7+ days); delete the sdr-lab servers in Fusion if any remain."
    }
}
