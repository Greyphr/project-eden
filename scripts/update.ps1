# Host-side Eden updater for Windows PowerShell. Eden has no Docker socket, so it only writes a request
# to /data/update/request.json; run this on the machine that owns the repository.
#
#   .\scripts\update.ps1                 # install the tag queued from the panel
#   .\scripts\update.ps1 -Tag v1.2.0     # or name a tag explicitly
#   .\scripts\update.ps1 -Check          # show what is available
#   .\scripts\update.ps1 -AllowDirty -Tag v1.2.0   # only for local testing
param(
  [string]$Tag = "",
  [switch]$Check,
  [switch]$AllowDirty
)

$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

function Say([string]$text) { Write-Host $text }
function Die([string]$text) { Write-Error "Update failed: $text"; exit 1 }

function Write-Result([bool]$ok, [string]$message) {
  $current = (git rev-parse --short HEAD) 2>$null
  $payload = @{ ok = $ok; tag = $Tag; previous = $script:oldCommit; current = $current;
                at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); message = $message } | ConvertTo-Json -Compress
  try {
    $payload | & docker compose exec -T eden python -c "import pathlib,sys; pathlib.Path('/data/update/result.json').write_text(sys.stdin.read())" 2>$null | Out-Null
    & docker compose exec -T eden rm -f /data/update/request.json 2>$null | Out-Null
  } catch { }
}

if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Die "git is required." }
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Die "docker is required." }

if (-not $Tag) {
  try {
    $raw = & docker compose exec -T eden cat /data/update/request.json 2>$null
    if ($LASTEXITCODE -eq 0 -and $raw) { $Tag = ($raw | ConvertFrom-Json).tag }
  } catch { }
}
if (-not $Tag -and $Check) {
  & git fetch --tags origin | Out-Null
  Say "Current: $(git describe --tags --always --dirty 2>$null)"
  Say "Latest tags:"
  & git tag --sort=-v:refname | Select-Object -First 8
  exit 0
}
if (-not $Tag) { Die "No tag queued. Pass -Tag v0.2.0." }
if ($Tag -notmatch '^[A-Za-z0-9._-]{1,80}$') { Die "Tag may only contain letters, numbers, dot, dash and underscore." }

if (-not $AllowDirty) {
  $dirty = & git status --porcelain
  if ($dirty) { Die "The working tree has uncommitted changes. Commit/stash them first, or use -AllowDirty for a test." }
}

$script:oldCommit = (git rev-parse HEAD)
Say "Fetching tags from origin..."
& git fetch --tags origin
if ($LASTEXITCODE -ne 0) { Die "git fetch failed." }

& git rev-parse -q --verify "refs/tags/$Tag^{commit}" | Out-Null
if ($LASTEXITCODE -ne 0) { Die "Tag $Tag does not exist in this repository." }
if ($Check) {
  Say "Current: $($script:oldCommit.Substring(0,7))  Requested: $Tag"
  exit 0
}

function Restore([string]$why) {
  Say "Restoring $($script:oldCommit.Substring(0,7)): $why"
  & git checkout --detach $script:oldCommit | Out-Null
  & docker compose build eden 2>$null | Out-Null
  & docker compose build panel 2>$null | Out-Null
  & docker compose up -d --no-build eden panel 2>$null | Out-Null
  Write-Result $false $why
}

Say "Checking out $Tag..."
& git checkout --detach $Tag
if ($LASTEXITCODE -ne 0) { Die "Could not check out $Tag." }

Say "Building eden and panel..."
& docker compose build --build-arg "EDEN_VERSION=$Tag" eden
if ($LASTEXITCODE -ne 0) { Restore "Build failed"; exit 1 }
& docker compose build panel
if ($LASTEXITCODE -ne 0) { Restore "Build failed"; exit 1 }

Say "Starting containers..."
& docker compose up -d --no-build eden panel
if ($LASTEXITCODE -ne 0) { Restore "Start failed"; exit 1 }

Say "Waiting for Eden to report healthy..."
$healthy = $false
foreach ($i in 1..40) {
  & docker compose exec -T eden python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" 2>$null | Out-Null
  if ($LASTEXITCODE -eq 0) { $healthy = $true; break }
  Start-Sleep -Seconds 3
}

if (-not $healthy) {
  Restore "Health check failed; rolled back"
  exit 1
}

foreach ($candidate in @("main", "master")) {
  & git rev-parse -q --verify "refs/heads/$candidate" | Out-Null
  if ($LASTEXITCODE -eq 0) {
    & git merge-base --is-ancestor "refs/heads/$candidate" $Tag 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
      & git checkout $candidate 2>$null | Out-Null
      & git merge --ff-only $Tag 2>$null | Out-Null
    }
    break
  }
}

Write-Result $true "Updated to $Tag"
Say "Eden is healthy on $Tag (was $($script:oldCommit.Substring(0,7)))."
