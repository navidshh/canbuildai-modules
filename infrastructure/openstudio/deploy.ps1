<#
.SYNOPSIS
  Deploys the OpenStudio agent module to the Bedrock AWS account from this machine (Docker + AWS CLI).

.DESCRIPTION
  1. Verifies the CLI is signed in to the expected account (AccountId in deploy.config.json).
  2. Creates/updates the app stack (template.yaml) in the existing VPC; on first run with DesiredCount 0 so ECR exists.
  3. Builds Dockerfile.openstudio, pushes to ECR, rolls the service to the new tag, waits until stable.
  4. Smoke-tests <ApiEndpoint>/health and prints the URL for frontend/osm-assistant.js.

.EXAMPLE
  .\deploy.ps1                 # full deploy
  .\deploy.ps1 -SkipBuild -ImageTag 20260101120000   # re-deploy infra with an existing image
  .\deploy.ps1 -DesiredCount 0 -SkipBuild            # scale to zero (stop paying for Fargate)
#>
param(
    [string]$ConfigPath = (Join-Path $PSScriptRoot 'deploy.config.json'),
    [string]$ImageTag = (Get-Date -Format 'yyyyMMddHHmmss'),
    [switch]$SkipBuild,
    [ValidateSet(0, 1)][int]$DesiredCount = 1
)

$ErrorActionPreference = 'Stop'
$repoRoot = Resolve-Path (Join-Path $PSScriptRoot '..\..')

function Invoke-Native {
    param([string]$Exe, [string[]]$Arguments, [switch]$Quiet)
    if (-not $Quiet) { Write-Host "> $Exe $($Arguments -join ' ')" -ForegroundColor DarkGray }
    $out = & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Exe failed (exit $LASTEXITCODE)" }
    return $out
}

function Get-StackOutputs([string]$Name) {
    $json = Invoke-Native aws @('cloudformation', 'describe-stacks', '--stack-name', $Name, '--query', 'Stacks[0].Outputs', '--output', 'json') -Quiet
    $map = @{}
    foreach ($o in ($json | Out-String | ConvertFrom-Json)) { $map[$o.OutputKey] = $o.OutputValue }
    return $map
}

function Test-StackExists([string]$Name) {
    & aws cloudformation describe-stacks --stack-name $Name --query 'Stacks[0].StackStatus' --output text 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
}

function Deploy-Stack([string]$Name, [string]$Template, [string[]]$Overrides) {
    $cfnArgs = @('cloudformation', 'deploy', '--stack-name', $Name, '--template-file', $Template,
        '--capabilities', 'CAPABILITY_IAM', '--no-fail-on-empty-changeset')
    if ($Overrides) { $cfnArgs += '--parameter-overrides'; $cfnArgs += $Overrides }
    Invoke-Native aws $cfnArgs | Write-Host
}

# --- config / identity ----------------------------------------------------------------------------
if (-not (Test-Path $ConfigPath)) {
    throw "Missing $ConfigPath. Copy deploy.config.example.json to deploy.config.json and fill it in."
}
$cfg = Get-Content $ConfigPath -Raw | ConvertFrom-Json
if ($cfg.AwsCredentialsFile) { $env:AWS_SHARED_CREDENTIALS_FILE = $cfg.AwsCredentialsFile }
if ($cfg.AwsProfile) { $env:AWS_PROFILE = $cfg.AwsProfile }
$env:AWS_REGION = $cfg.Region
$env:AWS_DEFAULT_REGION = $cfg.Region
$env:AWS_PAGER = ''

$account = (Invoke-Native aws @('sts', 'get-caller-identity', '--query', 'Account', '--output', 'text') -Quiet | Out-String).Trim()
Write-Host "Signed in to account $account, region $($cfg.Region)" -ForegroundColor Cyan
if (-not $cfg.AccountId) { throw "Set AccountId in deploy.config.json (guards against deploying to the wrong account)." }
if ($account -ne $cfg.AccountId) { throw "CLI is signed in to $account but deploy.config.json expects $($cfg.AccountId)." }

# --- network --------------------------------------------------------------------------------------
$vpcId = $cfg.VpcId
$albSubnets = @($cfg.AlbSubnetIds)
$taskSubnets = @($cfg.TaskSubnetIds)
if (-not $vpcId) { throw 'Set VpcId, AlbSubnetIds and TaskSubnetIds in deploy.config.json.' }
if ($albSubnets.Count -lt 2 -or $taskSubnets.Count -ne 2) {
    throw 'Need >=2 AlbSubnetIds (private) and exactly 2 TaskSubnetIds.'
}

function Get-AppOverrides([string]$Tag, [int]$Count) {
    return @(
        "VpcId=$vpcId",
        "AlbSubnetIds=$($albSubnets -join ',')",
        "TaskSubnetIds=$($taskSubnets -join ',')",
        "AssignPublicIp=$($cfg.AssignPublicIp)",
        "ImageTag=$Tag",
        "DesiredCount=$Count",
        "CognitoRegion=$($cfg.CognitoRegion)",
        "CognitoUserPoolId=$($cfg.CognitoUserPoolId)",
        "CognitoAppClientId=$($cfg.CognitoAppClientId)",
        "AllowedGroups=$($cfg.AllowedGroups)",
        "AllowedEmails=$($cfg.AllowedEmails)",
        "BedrockRegion=$($cfg.BedrockRegion)",
        "ModelFast=$($cfg.ModelFast)",
        "ModelMain=$($cfg.ModelMain)",
        "ModelComplex=$($cfg.ModelComplex)",
        "CorsOrigins=$($cfg.CorsOrigins)"
    )
}

$template = Join-Path $PSScriptRoot 'template.yaml'

# --- first run: create the stack with no tasks so the ECR repository exists ----------------------
if (-not (Test-StackExists $cfg.StackName)) {
    Write-Host "Creating stack $($cfg.StackName) with DesiredCount=0" -ForegroundColor Cyan
    Deploy-Stack $cfg.StackName $template (Get-AppOverrides 'latest' 0)
}
$outputs = Get-StackOutputs $cfg.StackName
$repoUri = $outputs.RepositoryUri

# --- build + push ---------------------------------------------------------------------------------
if (-not $SkipBuild) {
    $registry = $repoUri.Split('/')[0]
    Write-Host "Logging in to $registry" -ForegroundColor Cyan
    # The Windows credential helper rejects long ECR tokens ("The stub received bad data"), so write the
    # registry auth into a private, short-lived Docker config instead of running `docker login`.
    $pw = (Invoke-Native aws @('ecr', 'get-login-password') -Quiet | Out-String).Trim()
    $dockerCfg = Join-Path $env:TEMP 'osm-docker-config'
    New-Item -ItemType Directory -Force $dockerCfg | Out-Null
    $auth = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes("AWS:$pw"))
    @{ auths = @{ $registry = @{ auth = $auth } } } | ConvertTo-Json -Depth 4 |
        Set-Content (Join-Path $dockerCfg 'config.json') -Encoding ascii
    $env:DOCKER_CONFIG = $dockerCfg

    if ($cfg.CaBundleS3) {
        Invoke-Native aws @('s3', 'cp', $cfg.CaBundleS3, (Join-Path $repoRoot 'OpenStudio-Module\certs\nrcan-ca-certificates.crt')) -Quiet | Out-Null
    }
    docker build --platform linux/amd64 -f (Join-Path $repoRoot 'Dockerfile.openstudio') -t "${repoUri}:$ImageTag" $repoRoot
    if ($LASTEXITCODE -ne 0) { throw 'docker build failed' }
    docker push "${repoUri}:$ImageTag"
    $pushExit = $LASTEXITCODE
    Remove-Item -Recurse -Force $dockerCfg -ErrorAction SilentlyContinue
    Remove-Item Env:\DOCKER_CONFIG
    if ($pushExit -ne 0) { throw 'docker push failed' }
}

# --- roll the service -----------------------------------------------------------------------------
Write-Host "Deploying image tag $ImageTag with DesiredCount=$DesiredCount" -ForegroundColor Cyan
Deploy-Stack $cfg.StackName $template (Get-AppOverrides $ImageTag $DesiredCount)
$outputs = Get-StackOutputs $cfg.StackName

if ($DesiredCount -gt 0) {
    Invoke-Native aws @('ecs', 'wait', 'services-stable', '--cluster', $outputs.ClusterName, '--services', $outputs.ServiceName)
    $health = "$($outputs.ApiEndpoint)/health"
    Write-Host "Smoke test $health" -ForegroundColor Cyan
    try {
        $r = Invoke-WebRequest -Uri $health -UseBasicParsing -TimeoutSec 30
        Write-Host "HTTP $($r.StatusCode): $($r.Content)" -ForegroundColor Green
    }
    catch {
        Write-Warning "Health check failed: $($_.Exception.Message)"
    }
}

Write-Host ''
Write-Host "API endpoint : $($outputs.ApiEndpoint)" -ForegroundColor Green
Write-Host "Set OSM_API in frontend/osm-assistant.js (or window.OSM_API_URL) to the endpoint above."
