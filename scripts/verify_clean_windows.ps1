<#
.SYNOPSIS
    Exercise the frozen Eden server the way a clean Windows machine would.

.DESCRIPTION
    Run this inside a fresh Windows VM that has no Python, Docker, or build tools, with
    dist\eden.exe copied over. It checks the Electron handshake (piped stdio), first-run
    setup, panel serving, security headers, body limits, path traversal, the parent-pid
    watchdog, and the no-pipe (double-click) startup path. Exit code 0 means every check
    passed.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\verify_clean_windows.ps1 -ExePath C:\Eden\eden.exe -StrictClean
#>
[CmdletBinding()]
param(
    [string]$ExePath = (Join-Path $PSScriptRoot '..\dist\eden.exe'),
    [switch]$StrictClean,
    [switch]$SkipParentWatchdog,
    [switch]$OpenBrowser
)

$ErrorActionPreference = 'Stop'
$script:Failures = New-Object System.Collections.Generic.List[string]

function Pass([string]$message) { Write-Host "PASS  $message" -ForegroundColor Green }
function Fail([string]$message) { Write-Host "FAIL  $message" -ForegroundColor Red; $script:Failures.Add($message) }
function Info([string]$message) { Write-Host "INFO  $message" -ForegroundColor Cyan }

function Stop-Tree($process) {
    if (-not $process) { return }
    try {
        if (-not $process.HasExited) { & taskkill.exe /PID $process.Id /T /F 2>$null | Out-Null }
    } catch { }
    try { [void]$process.WaitForExit(5000) } catch { }
    try { if (-not $process.HasExited) { $process.Kill() } } catch { }
}

function Start-Eden([string]$exe, [string]$dataDir, [int]$parentPid, [int]$Port = 0, [switch]$Piped) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = (Resolve-Path -LiteralPath $exe).Path
    $psi.Arguments = '--data-dir "{0}" --port {1} --parent-pid {2}' -f $dataDir, $Port, $parentPid
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.WorkingDirectory = Split-Path -Parent $psi.FileName
    if ($Piped) {
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
    }
    $psi.EnvironmentVariables['PATH'] = "$env:SystemRoot\System32;$env:SystemRoot"
    foreach ($name in @('PYTHONHOME', 'PYTHONPATH', 'PYTHONSTARTUP', 'MASTER_KEY', 'DATA_DIR', 'EDEN_DATA_DIR')) {
        if ($psi.EnvironmentVariables.ContainsKey($name)) { $psi.EnvironmentVariables.Remove($name) }
    }
    return [System.Diagnostics.Process]::Start($psi)
}

function Read-ReadyLine($process, [int]$timeoutMs = 60000) {
    try {
        $task = $process.StandardOutput.ReadLineAsync()
        if (-not $task.Wait($timeoutMs)) { return $null }
        return $task.Result
    } catch { return $null }
}

function Get-ChildError($process) {
    try {
        if (-not $process.HasExited) { Stop-Tree $process }
        return $process.StandardError.ReadToEnd()
    } catch { return '' }
}

function Invoke-Get([string]$url, [int]$attempts = 20) {
    for ($i = 0; $i -lt $attempts; $i++) {
        try { return Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5 } catch { Start-Sleep -Milliseconds 500 }
    }
    return $null
}

function Get-Header($response, [string]$name) {
    if (-not $response) { return '' }
    $value = $response.Headers[$name]
    if ($null -eq $value) { return '' }
    return [string]::Join('; ', @($value))
}

function New-FreePort {
    $listener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $port = ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port
    $listener.Stop()
    return $port
}

$root = Join-Path $env:TEMP ('eden-clean-vm-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $root -Force | Out-Null
$curl = (Get-Command curl.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source

try {
    Write-Host ''
    Write-Host 'Eden clean-Windows verification' -ForegroundColor White
    Write-Host "  exe: $ExePath"
    Write-Host "  tmp: $root"
    Write-Host ''

    if (-not (Test-Path -LiteralPath $ExePath)) { Fail "The exe was not found at $ExePath"; exit 1 }
    $sizeMb = [math]::Round((Get-Item -LiteralPath $ExePath).Length / 1MB, 1)
    if ($sizeMb -lt 5) { Fail "The exe is only $sizeMb MB; the build looks incomplete." } else { Pass "Frozen exe present ($sizeMb MB)" }

    $found = @()
    foreach ($name in @('python', 'python3', 'py', 'docker', 'node')) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if ($command) { $found += "$name -> $($command.Source)" }
    }
    if ($found.Count -gt 0) {
        $text = 'This machine still has: ' + ($found -join '; ')
        if ($StrictClean) { Fail $text } else { Info $text + ' (use -StrictClean on the real VM to require none)' }
    } else {
        Pass 'No Python, Docker, or Node on PATH (clean-machine requirement)'
    }

    $dataMain = Join-Path $root 'data-main'
    $process = Start-Eden -exe $ExePath -dataDir $dataMain -parentPid $PID -Piped
    try {
        $line = Read-ReadyLine $process
        if (-not $line) {
            Fail 'No ready line on stdout (windowed build may not be restoring stdio).'
            $stderr = Get-ChildError $process
            if ($stderr) { Info ("stderr: " + $stderr.Trim()) }
        } else {
            $info = $null
            try { $info = $line | ConvertFrom-Json } catch { $info = $null }
            if (-not $info -or $info.event -ne 'eden-desktop-ready' -or -not $info.port) {
                Fail "Unexpected ready line: $line"
            } else {
                $origin = [string]$info.origin
                Pass "Ready line received: $origin"

                $health = Invoke-Get "$origin/api/health"
                if ($health -and $health.StatusCode -eq 200 -and $health.Content -match 'ok') {
                    Pass 'GET /api/health returned 200 ok'
                } else {
                    Fail 'GET /api/health did not return 200 ok'
                }

                $page = Invoke-Get "$origin/"
                if ($page -and $page.Content -match 'Welcome to Eden') {
                    Pass 'First-run setup page is served'
                } else {
                    Fail 'The setup page was not served on a fresh data directory'
                }

                if ($page) {
                    $csp = Get-Header $page 'Content-Security-Policy'
                    if ($csp) { Pass 'Content-Security-Policy header present' } else { Fail 'Content-Security-Policy header missing' }
                    if ((Get-Header $page 'X-Content-Type-Options') -eq 'nosniff') { Pass 'X-Content-Type-Options: nosniff' } else { Fail 'X-Content-Type-Options header missing' }
                    if (Get-Header $page 'Referrer-Policy') { Pass 'Referrer-Policy header present' } else { Fail 'Referrer-Policy header missing' }
                    if (Get-Header $page 'Permissions-Policy') { Pass 'Permissions-Policy header present' } else { Fail 'Permissions-Policy header missing' }
                }

                if ($curl) {
                    $traversal = & $curl -s -o NUL -w '%{http_code}' --path-as-is "$origin/../eden/config.py"
                    if ($traversal -eq '404') { Pass 'Path traversal is rejected (404)' } else { Fail "Path traversal returned $traversal (expected 404)" }

                    $big = Join-Path $root 'big.bin'
                    [System.IO.File]::WriteAllBytes($big, [byte[]]::new(1100000))
                    $limited = & $curl -s -o NUL -w '%{http_code}' -X POST -H 'Content-Type: application/json' --data-binary "@$big" "$origin/api/health"
                    if ($limited -eq '413') { Pass 'Oversized API body is rejected (413)' } else { Fail "Oversized body returned $limited (expected 413)" }

                    $passphrase = 'clean vm passphrase 123'
                    $setup = & $curl -s -o NUL -w '%{http_code}' -X POST -H "Origin: $origin" --data-urlencode 'name=Owner' --data-urlencode 'display_name=Owner' --data-urlencode "passphrase=$passphrase" --data-urlencode "confirm=$passphrase" "$origin/setup"
                    if ($setup -eq '303') { Pass 'First-run setup created the owner (argon2 works in the frozen build)' } else { Fail "Setup POST returned $setup (expected 303)" }

                    $panel = Invoke-Get "$origin/"
                    if ($panel -and $panel.Content -match '<title>Eden</title>' -and $panel.Content -match 'id="app"') {
                        Pass 'Panel HTML is served after setup'
                    } else {
                        Fail 'Panel HTML was not served after setup'
                    }
                } else {
                    Info 'curl.exe not found; skipping traversal, body-limit, and setup checks'
                }

                $process.Refresh()
                if ($process.MainWindowHandle -eq [IntPtr]::Zero) { Pass 'No console window is attached' } else { Info 'A window handle is present (server should be windowless)' }
            }
        }
    } finally {
        Stop-Tree $process
    }

    $key = Join-Path $dataMain 'master_key'
    $db = Join-Path $dataMain 'eden.sqlite3'
    if ((Test-Path -LiteralPath $key) -and (Get-Item -LiteralPath $key).Length -ge 32) { Pass 'Master key was generated in the data directory' } else { Fail 'master_key is missing or too short' }
    if (Test-Path -LiteralPath $db) { Pass 'Database was created in the data directory' } else { Fail 'eden.db was not created' }

    if (-not $SkipParentWatchdog) {
        $dataWatch = Join-Path $root 'data-watchdog'
        $dummy = Start-Process -FilePath "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -ArgumentList '-NoProfile', '-NonInteractive', '-Command', 'Start-Sleep -Seconds 300' -PassThru -WindowStyle Hidden
        $watched = $null
        try {
            $watched = Start-Eden -exe $ExePath -dataDir $dataWatch -parentPid $dummy.Id -Piped
            $watchLine = Read-ReadyLine $watched
            if (-not $watchLine) {
                Fail 'The server did not become ready for the parent-pid watchdog test'
            } else {
                Stop-Tree $dummy
                $exited = $watched.WaitForExit(15000)
                if ($exited) { Pass 'Server exits within 15s after its parent process dies' } else { Fail 'Server kept running after its parent process died' }
            }
        } finally {
            Stop-Tree $dummy
            Stop-Tree $watched
        }
    }

    $dataNoPipe = Join-Path $root 'data-no-pipe'
    $port = New-FreePort
    $noPipe = Start-Eden -exe $ExePath -dataDir $dataNoPipe -parentPid $PID -Port $port
    try {
        $base = "http://127.0.0.1:$port"
        $psiNote = 'No-pipe startup uses a fixed port because there is no ready line to read.'
        Info $psiNote
        $health = $null
        for ($i = 0; $i -lt 60; $i++) {
            Start-Sleep -Milliseconds 500
            try { $health = Invoke-WebRequest -Uri "$base/api/health" -UseBasicParsing -TimeoutSec 2; break } catch { }
            if ($noPipe.HasExited) { break }
        }
        if ($health -and $health.StatusCode -eq 200) {
            Pass 'Double-click-style startup (no stdio pipes) still serves /api/health'
            if ($OpenBrowser -and (Get-Command msedge.exe -ErrorAction SilentlyContinue)) {
                Start-Process msedge.exe $base
                Info "Opened $base in Edge for a manual pass."
            } else {
                Info "Manual pass: open $base in a browser on the VM."
            }
        } else {
            Fail 'The exe did not serve /api/health without piped stdio'
            if ($noPipe.HasExited) { Info ("exit code: " + $noPipe.ExitCode) }
        }
    } finally {
        Stop-Tree $noPipe
    }
} finally {
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host ''
if ($script:Failures.Count -gt 0) {
    Write-Host ("RESULT: {0} check(s) failed." -f $script:Failures.Count) -ForegroundColor Red
    foreach ($failure in $script:Failures) { Write-Host "  - $failure" -ForegroundColor Red }
    exit 1
}
Write-Host 'RESULT: all checks passed.' -ForegroundColor Green
exit 0
