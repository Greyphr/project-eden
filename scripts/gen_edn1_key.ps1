# EDN1 License Key Generator for Eden Desktop
# Generates offline EDN1 keys (format: EDN1.xxx.yyy)
# Keys are bound to a specific Install ID (shown in the app's License screen)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Get project root (parent of scripts folder)
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = Split-Path -Parent $scriptDir
Set-Location $projectRoot

function Check-Python {
    try {
        $null = (Get-Command python -ErrorAction Stop)
        return $true
    } catch {
        Write-Host ""
        Write-Host "[ERROR] Python not found in PATH!" -ForegroundColor Red
        Write-Host ""
        Write-Host "Please install Python and ensure it is added to PATH, or run from a terminal where python works."
        Write-Host ""
        Read-Host "Press Enter to exit"
        exit 1
    }
}

function Check-PrivateKey {
    if (-not (Test-Path "license_private.pem")) {
        Write-Host ""
        Write-Host "[ERROR] license_private.pem not found!" -ForegroundColor Red
        Write-Host ""
        Write-Host "You need to run the init command first to generate your keypair:"
        Write-Host ""
        Write-Host "  python scripts/license_tool.py init"
        Write-Host ""
        Write-Host "This creates license_private.pem (KEEP SECRET!) and prints the public key."
        Write-Host "Paste the public key into eden/licensing.py BUNDLED_PUBLIC_KEY and .env LICENSE_PUBLIC_KEY"
        Write-Host ""
        Read-Host "Press Enter to exit"
        exit 1
    }
}

function Show-Menu {
    cls
    Write-Host "============================================================"
    Write-Host "   EDN1 License Key Generator for Eden Desktop"
    Write-Host "============================================================"
    Write-Host ""
    Write-Host "This generates OFFLINE EDN1 keys (format: EDN1.xxx.yyy)"
    Write-Host "These are verified locally by the desktop app - no server needed."
    Write-Host ""
    Write-Host "Keys are bound to a specific Install ID (shown in the app's License screen)."
    Write-Host ""
    Write-Host "Available tiers:"
    Write-Host "  1) basic      - chat, memory"
    Write-Host "  2) standard   - chat, voice, memory, anime, manga"
    Write-Host "  3) premium    - chat, voice, wake, memory, anime, manga, music, ai_providers"
    Write-Host "  4) beta       - chat, voice, memory, anime, manga, music, ai_providers (no code, no wake)"
    Write-Host "  5) developer  - chat, voice, wake, memory, anime, manga, music, ai_providers, code"
    Write-Host "  6) admin      - ALL features (creator key)"
    Write-Host "  7) custom     - pick your own features"
    Write-Host "  8) show-public - display the bundled public key"
    Write-Host "  9) init       - generate NEW keypair (INVALIDATES ALL EXISTING KEYS!)"
    Write-Host "  0) Exit"
    Write-Host ""
    $choice = Read-Host "Select option [0-9]"
    return $choice
}

function Get-CustomFeatures {
    cls
    Write-Host "============================================================"
    Write-Host "   Custom Feature Selection"
    Write-Host "============================================================"
    Write-Host ""
    Write-Host "Available features (comma-separated):"
    Write-Host "  chat, voice, wake, anime, manga, music, memory, ai_providers, code, admin, all"
    Write-Host ""
    Write-Host "Example: chat,voice,anime,manga"
    Write-Host ""
    $features = Read-Host "Enter features"
    if ([string]::IsNullOrWhiteSpace($features)) {
        Write-Host "No features entered."
        Read-Host "Press Enter to continue"
        return $null
    }
    return $features.Trim()
}

function Get-InstallId {
    Write-Host ""
    Write-Host "The tester finds their Install ID in the Eden app:"
    Write-Host "  Settings > Account > Install ID"
    Write-Host "  (or on the License activation screen)"
    Write-Host ""
    $installId = Read-Host "Enter Install ID"
    if ([string]::IsNullOrWhiteSpace($installId)) {
        Write-Host "Install ID is required."
        Read-Host "Press Enter to continue"
        return $null
    }
    return $installId.Trim()
}

function Get-OptionalSettings {
    Write-Host ""
    Write-Host "Optional settings (press Enter for defaults):"
    $days = Read-Host "Expires in days (blank = never expires)"
    $note = Read-Host "Note/description (blank = none)"
    return @{
        Days = if ([string]::IsNullOrWhiteSpace($days)) { $null } else { [int]$days.Trim() }
        Note = if ([string]::IsNullOrWhiteSpace($note)) { "" } else { $note.Trim() }
    }
}

function Run-LicenseTool {
    param([string[]]$ToolArgs)
    try {
        # Capture stdout from Python to ensure it displays in PowerShell
        $result = python -u scripts/license_tool.py @ToolArgs
        if ($result) {
            Write-Host $result
        }
        return $true
    } catch {
        Write-Host ""
        Write-Host "[ERROR] Key generation failed. Check the output above." -ForegroundColor Red
        Write-Host ""
        Read-Host "Press Enter to continue"
        return $false
    }
}

function Generate-Key {
    param($tier, $features, $installId, $days, $note)

    Write-Host ""
    Write-Host "Generating key..."
    Write-Host ""

    $toolArgs = @("issue", "--install-id", $installId, "--tier", $tier)
    if ($features) { $toolArgs += "--features", $features }
    if ($days) { $toolArgs += "--days", $days.ToString() }
    if ($note) { $toolArgs += "--note", $note }

    if (Run-LicenseTool -ToolArgs $toolArgs) {
        Write-Host ""
        Write-Host "============================================================"
        Write-Host "COPY THE KEY ABOVE (starts with EDN1.) and send it to the tester."
        Write-Host "They paste it in the Eden app's License screen."
        Write-Host "============================================================"
        Write-Host ""
        Read-Host "Press Enter to continue"
    }
}

function Confirm-Init {
    cls
    Write-Host "============================================================"
    Write-Host "   WARNING: Generate NEW Keypair"
    Write-Host "============================================================"
    Write-Host ""
    Write-Host "This will CREATE A NEW license_private.pem and INVALIDATE"
    Write-Host "ALL EXISTING KEYS you have issued to testers."
    Write-Host ""
    Write-Host "The public key will change - you must update:"
    Write-Host "  - eden/licensing.py BUNDLED_PUBLIC_KEY"
    Write-Host "  - .env LICENSE_PUBLIC_KEY"
    Write-Host "  - Rebuild: python scripts/build_desktop.py --stage"
    Write-Host ""
    $confirm = Read-Host "Type YES to continue"
    if ($confirm -eq "YES") {
        if (Run-LicenseTool -ToolArgs @("init")) {
            Write-Host ""
            Write-Host "IMPORTANT: Copy the public key above and update:"
            Write-Host "  1) eden/licensing.py BUNDLED_PUBLIC_KEY"
            Write-Host "  2) .env LICENSE_PUBLIC_KEY"
            Write-Host "  3) Rebuild: python scripts/build_desktop.py --stage"
            Write-Host ""
            Read-Host "Press Enter to continue"
        }
    } else {
        Write-Host "Cancelled."
        Read-Host "Press Enter to continue"
    }
}

# Main
Check-Python
Check-PrivateKey

while ($true) {
    $choice = Show-Menu

    switch ($choice) {
        "1" { $tier = "basic"; $installId = Get-InstallId; if ($installId) { $opts = Get-OptionalSettings; Generate-Key -tier $tier -installId $installId -days $opts.Days -note $opts.Note } }
        "2" { $tier = "standard"; $installId = Get-InstallId; if ($installId) { $opts = Get-OptionalSettings; Generate-Key -tier $tier -installId $installId -days $opts.Days -note $opts.Note } }
        "3" { $tier = "premium"; $installId = Get-InstallId; if ($installId) { $opts = Get-OptionalSettings; Generate-Key -tier $tier -installId $installId -days $opts.Days -note $opts.Note } }
        "4" { $tier = "beta"; $installId = Get-InstallId; if ($installId) { $opts = Get-OptionalSettings; Generate-Key -tier $tier -installId $installId -days $opts.Days -note $opts.Note } }
        "5" { $tier = "developer"; $installId = Get-InstallId; if ($installId) { $opts = Get-OptionalSettings; Generate-Key -tier $tier -installId $installId -days $opts.Days -note $opts.Note } }
        "6" { $tier = "admin"; $installId = Get-InstallId; if ($installId) { $opts = Get-OptionalSettings; Generate-Key -tier $tier -installId $installId -days $opts.Days -note $opts.Note } }
        "7" { 
            $features = Get-CustomFeatures
            if ($features) {
                $installId = Get-InstallId
                if ($installId) { 
                    $opts = Get-OptionalSettings
                    Generate-Key -tier "custom" -features $features -installId $installId -days $opts.Days -note $opts.Note 
                }
            }
        }
        "8" { Run-LicenseTool -ToolArgs @("show-public"); Write-Host ""; Read-Host "Press Enter to continue" }
        "9" { Confirm-Init }
        "0" { Write-Host "Goodbye!"; Read-Host "Press Enter to exit"; exit 0 }
        default { Write-Host "Invalid choice."; Read-Host "Press Enter to continue" }
    }
}
