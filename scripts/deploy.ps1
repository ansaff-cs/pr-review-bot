# Deploys the PR review bot to Cloud Run.
#
#   .\scripts\deploy.ps1 -ProjectId my-project -AppId 123456 -PrivateKeyPath .\my-app.private-key.pem
#
# The GitHub App's private key and a generated webhook secret are stored in
# Secret Manager. Later deploys can leave out -PrivateKeyPath to keep the stored
# key, or pass it again to rotate it. Works from Windows PowerShell,
# PowerShell 7 and Cloud Shell (pwsh).
param(
    [Parameter(Mandatory = $true)][string]$ProjectId,
    [Parameter(Mandatory = $true)][string]$AppId,
    [string]$PrivateKeyPath,
    [string]$Region = "us-central1",
    [string]$Model = "gemini-3.5-flash",
    [string]$Service = "pr-review-bot"
)
# gcloud writes progress to stderr, which "Stop" would treat as fatal in
# Windows PowerShell, so check exit codes instead.
$ErrorActionPreference = "Continue"
Set-Location (Split-Path $PSScriptRoot -Parent)

function Invoke-Gcloud {
    gcloud @args
    if ($LASTEXITCODE -ne 0) { throw "gcloud $($args -join ' ') failed ($LASTEXITCODE)" }
}

function Test-Secret([string]$Name) {
    return [bool](gcloud secrets list --filter "name~/$Name$" --format "value(name)")
}

$keySecret = "$Service-private-key"
$hookSecret = "$Service-webhook-secret"
if ($PrivateKeyPath -and -not (Test-Path $PrivateKeyPath)) { throw "No file at $PrivateKeyPath" }

Invoke-Gcloud config set project $ProjectId
Invoke-Gcloud services enable run.googleapis.com cloudbuild.googleapis.com `
    artifactregistry.googleapis.com secretmanager.googleapis.com aiplatform.googleapis.com

# Runtime identity: may call Gemini on Vertex AI and read its two secrets.
$saName = "$Service-runner"
$sa = "$saName@$ProjectId.iam.gserviceaccount.com"
$existing = gcloud iam service-accounts list --filter "email:$sa" --format "value(email)"
if (-not $existing) {
    Invoke-Gcloud iam service-accounts create $saName --display-name "PR review bot"
}
Invoke-Gcloud projects add-iam-policy-binding $ProjectId --member "serviceAccount:$sa" `
    --role roles/aiplatform.user --condition None --quiet --format none

# Source deploys build with the default compute service account.
$projectNumber = gcloud projects describe $ProjectId --format "value(projectNumber)"
Invoke-Gcloud projects add-iam-policy-binding $ProjectId `
    --member "serviceAccount:$projectNumber-compute@developer.gserviceaccount.com" `
    --role roles/run.builder --condition None --quiet --format none

# GitHub App private key.
if ($PrivateKeyPath) {
    if (Test-Secret $keySecret) {
        Invoke-Gcloud secrets versions add $keySecret --data-file $PrivateKeyPath
    } else {
        Invoke-Gcloud secrets create $keySecret --data-file $PrivateKeyPath --replication-policy automatic
    }
} elseif (-not (Test-Secret $keySecret)) {
    throw "First deploy needs -PrivateKeyPath <the .pem file downloaded from your GitHub App>."
}

# Webhook secret: generated once, then kept.
if (-not (Test-Secret $hookSecret)) {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $tmp = New-TemporaryFile
    [IO.File]::WriteAllText($tmp.FullName, (-join ($bytes | ForEach-Object { $_.ToString("x2") })))
    try { Invoke-Gcloud secrets create $hookSecret --data-file $tmp.FullName --replication-policy automatic }
    finally { Remove-Item $tmp.FullName -Force }
}
foreach ($s in $keySecret, $hookSecret) {
    Invoke-Gcloud secrets add-iam-policy-binding $s --member "serviceAccount:$sa" `
        --role roles/secretmanager.secretAccessor --condition None --quiet --format none
}

# Public so GitHub can deliver webhooks; every request is checked against the
# webhook secret. CPU stays allocated so reviews finish after the 202 reply.
Invoke-Gcloud run deploy $Service --source . --region $Region --quiet `
    --service-account $sa --allow-unauthenticated --no-cpu-throttling `
    --memory 512Mi --cpu 1 --concurrency 20 --max-instances 3 --timeout 300 `
    --set-env-vars "GOOGLE_GENAI_USE_ENTERPRISE=1,GOOGLE_CLOUD_PROJECT=$ProjectId,GOOGLE_CLOUD_LOCATION=global,REVIEW_MODEL=$Model,GITHUB_APP_ID=$AppId" `
    --set-secrets "GITHUB_PRIVATE_KEY=${keySecret}:latest,GITHUB_WEBHOOK_SECRET=${hookSecret}:latest"

$url = gcloud run services describe $Service --region $Region --format "value(status.url)"
Write-Host "`nIn your GitHub App settings (General > Webhook):"
Write-Host "  Webhook URL:    $url/webhook"
Write-Host "  Webhook secret: run  gcloud secrets versions access latest --secret $hookSecret"
