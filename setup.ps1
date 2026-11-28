# Fetchling setup for Windows (PowerShell 5.1+)
#
# Run:  powershell -ExecutionPolicy Bypass -File setup.ps1
#
# Idempotent: safe to run again. Each step is skipped when its result already exists.
#  - Python 3.13 (or 3.12) via the py launcher; installs 3.13 with winget if missing
#  - .venv with requirements.txt installed (pip -U)
#  - bin\ffmpeg.exe, bin\ffprobe.exe, bin\deno.exe, bin\aria2c.exe
#  - bin\bgutil-pot.exe (optional PO token HTTP server)
#  - .env created from .env.example (opened in Notepad when newly created)

#requires -Version 5.1
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# PowerShell 5.1 defaults to older TLS versions; GitHub needs TLS 1.2.
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch { }

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $Root

$Bin       = Join-Path $Root 'bin'
$Venv      = Join-Path $Root '.venv'
$VenvPy    = Join-Path $Root '.venv\Scripts\python.exe'
$ReqFile   = Join-Path $Root 'requirements.txt'
$EnvFile   = Join-Path $Root '.env'
$EnvExample = Join-Path $Root '.env.example'
$PyVersion = $null
$Failed    = New-Object System.Collections.ArrayList

function Write-Step([string]$Text) { Write-Host ''; Write-Host ('==> ' + $Text) -ForegroundColor Cyan }
function Write-Ok([string]$Text)   { Write-Host ('    OK: ' + $Text) -ForegroundColor Green }
function Write-Info([string]$Text) { Write-Host ('    ' + $Text) }
function Write-Warn([string]$Text) { Write-Host ('    WARNING: ' + $Text) -ForegroundColor Yellow }

# Run a native command and fail loudly on a non-zero exit code.
function Invoke-Native([string]$What, [scriptblock]$Command) {
    & $Command
    if ($LASTEXITCODE -ne 0) { throw ($What + ' failed with exit code ' + $LASTEXITCODE) }
}

# True if the py launcher can start the given Python version (e.g. '3.13').
function Test-PyLauncher([string]$Version) {
    if (-not (Get-Command py -ErrorAction SilentlyContinue)) { return $false }
    $oldPref = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & py ('-' + $Version) -c 'import sys' 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $oldPref
    }
}

function Refresh-Path {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user    = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = $machine + ';' + $user
}

# Download a URL to a file.
function Save-Url([string]$Url, [string]$Dest) {
    Write-Info ('downloading ' + $Url)
    Invoke-WebRequest -Uri $Url -OutFile $Dest -UseBasicParsing
}

# Return the browser_download_url of the first asset of the latest GitHub release
# whose name matches the wildcard pattern.
function Get-LatestAssetUrl([string]$Repo, [string]$Pattern) {
    $api = 'https://api.github.com/repos/' + $Repo + '/releases/latest'
    $release = Invoke-RestMethod -Uri $api -UseBasicParsing
    $asset = $release.assets | Where-Object { $_.name -like $Pattern } | Select-Object -First 1
    if (-not $asset) { throw ('no asset matching ' + $Pattern + ' in the latest release of ' + $Repo) }
    return $asset.browser_download_url
}

# Find a file by name anywhere under a folder (archives have nested folders).
function Find-InTree([string]$Dir, [string]$Name) {
    return (Get-ChildItem -LiteralPath $Dir -Recurse -File -Filter $Name | Select-Object -First 1)
}

# Fresh, empty scratch folder for one download.
function New-ScratchDir([string]$Name) {
    $dir = Join-Path ([IO.Path]::GetTempPath()) ('fetchling-setup-' + $Name + '-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $dir | Out-Null
    return $dir
}

# Run one optional/required step; record failure instead of stopping the whole setup.
function Invoke-Step([string]$Name, [scriptblock]$Body) {
    try {
        & $Body
    } catch {
        Write-Warn ($Name + ' failed: ' + $_.Exception.Message)
        [void]$Failed.Add($Name)
    }
}

# ---------------------------------------------------------------------------
Write-Host 'Fetchling setup' -ForegroundColor White
Write-Info ('Folder: ' + $Root)

foreach ($dir in @('bin', 'cookies', 'data', 'data\logs', 'downloads')) {
    New-Item -ItemType Directory -Force -Path (Join-Path $Root $dir) | Out-Null
}

# ---------------------------------------------------------------------------
Write-Step 'Python 3.13 or 3.12'

foreach ($v in @('3.13', '3.12')) {
    if (Test-PyLauncher $v) { $PyVersion = $v; break }
}

if (-not $PyVersion) {
    Write-Info 'Python 3.12/3.13 not found. Installing Python 3.13 with winget (current user only)...'
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw 'winget is not available. Install Python 3.13 manually from https://www.python.org/downloads/ (tick "Add python.exe to PATH" and the py launcher), then run setup.ps1 again.'
    }
    $oldPref = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & winget install -e --id Python.Python.3.13 --scope user --accept-package-agreements --accept-source-agreements
        $wingetCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $oldPref
    }
    Write-Info ('winget exit code: ' + $wingetCode + ' (non-zero is fine if Python was already installed)')
    Refresh-Path
    foreach ($v in @('3.13', '3.12')) {
        if (Test-PyLauncher $v) { $PyVersion = $v; break }
    }
    if (-not $PyVersion) {
        Write-Host ''
        Write-Warn 'Python was installed, but this window cannot see it yet (PATH is not refreshed).'
        Write-Info 'Close this PowerShell window, open a NEW one, and run setup.ps1 again.'
        exit 1
    }
}
Write-Ok ('using Python ' + $PyVersion + ' via py -' + $PyVersion)

# ---------------------------------------------------------------------------
Write-Step 'Virtual environment (.venv)'

if (Test-Path -LiteralPath $VenvPy) {
    Write-Ok '.venv already exists'
} else {
    Invoke-Native 'creating .venv' { & py ('-' + $PyVersion) -m venv $Venv }
    Write-Ok ('created .venv with Python ' + $PyVersion)
}

# ---------------------------------------------------------------------------
Write-Step 'Python packages (pip install -U -r requirements.txt)'

Invoke-Native 'pip upgrade' { & $VenvPy -m pip install --upgrade pip }
Invoke-Native 'pip install' { & $VenvPy -m pip install -U -r $ReqFile }
Write-Ok 'packages installed'

# ---------------------------------------------------------------------------
Write-Step 'Helper binaries in bin\'

Invoke-Step 'ffmpeg/ffprobe' {
    if ((Test-Path -LiteralPath (Join-Path $Bin 'ffmpeg.exe')) -and (Test-Path -LiteralPath (Join-Path $Bin 'ffprobe.exe'))) {
        Write-Ok 'ffmpeg.exe and ffprobe.exe present'
        return
    }
    $work = New-ScratchDir 'ffmpeg'
    try {
        $zip = Join-Path $work 'ffmpeg.zip'
        $out = Join-Path $work 'extract'
        Save-Url 'https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip' $zip
        Expand-Archive -LiteralPath $zip -DestinationPath $out -Force
        $ff = Find-InTree $out 'ffmpeg.exe'
        $fp = Find-InTree $out 'ffprobe.exe'
        if (-not $ff -or -not $fp) { throw 'ffmpeg.exe / ffprobe.exe not found in the archive' }
        Copy-Item -LiteralPath $ff.FullName -Destination $Bin -Force
        Copy-Item -LiteralPath $fp.FullName -Destination $Bin -Force
        Write-Ok 'ffmpeg.exe and ffprobe.exe installed'
    } finally {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Invoke-Step 'deno' {
    if (Test-Path -LiteralPath (Join-Path $Bin 'deno.exe')) {
        Write-Ok 'deno.exe present'
        return
    }
    $work = New-ScratchDir 'deno'
    try {
        $zip = Join-Path $work 'deno.zip'
        $out = Join-Path $work 'extract'
        Save-Url 'https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip' $zip
        Expand-Archive -LiteralPath $zip -DestinationPath $out -Force
        $dn = Find-InTree $out 'deno.exe'
        if (-not $dn) { throw 'deno.exe not found in the archive' }
        Copy-Item -LiteralPath $dn.FullName -Destination $Bin -Force
        Write-Ok 'deno.exe installed (YouTube JS challenge solver)'
    } finally {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Invoke-Step 'aria2c' {
    if (Test-Path -LiteralPath (Join-Path $Bin 'aria2c.exe')) {
        Write-Ok 'aria2c.exe present'
        return
    }
    $url = Get-LatestAssetUrl 'aria2/aria2' '*win-64bit*.zip'
    $work = New-ScratchDir 'aria2'
    try {
        $zip = Join-Path $work 'aria2.zip'
        $out = Join-Path $work 'extract'
        Save-Url $url $zip
        Expand-Archive -LiteralPath $zip -DestinationPath $out -Force
        $a2 = Find-InTree $out 'aria2c.exe'
        if (-not $a2) { throw 'aria2c.exe not found in the archive' }
        Copy-Item -LiteralPath $a2.FullName -Destination $Bin -Force
        Write-Ok 'aria2c.exe installed'
    } finally {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Invoke-Step 'PO token server (optional)' {
    $dest = Join-Path $Bin 'bgutil-pot.exe'
    if (Test-Path -LiteralPath $dest) {
        Write-Ok 'bgutil-pot.exe present'
        return
    }
    $url = Get-LatestAssetUrl 'jim60105/bgutil-ytdlp-pot-provider-rs' 'bgutil-pot-windows-x86_64.exe'
    Save-Url $url $dest
    Write-Ok 'bgutil-pot.exe installed (run.bat starts it automatically)'
}

# ---------------------------------------------------------------------------
Write-Step '.env'

if (Test-Path -LiteralPath $EnvFile) {
    Write-Ok '.env already exists (left unchanged)'
} else {
    if (-not (Test-Path -LiteralPath $EnvExample)) { throw '.env.example is missing' }
    Copy-Item -LiteralPath $EnvExample -Destination $EnvFile
    Write-Ok 'created .env from .env.example'
    Start-Process -FilePath 'notepad.exe' -ArgumentList ('"' + $EnvFile + '"')
}

# ---------------------------------------------------------------------------
Write-Host ''
if ($Failed.Count -gt 0) {
    Write-Host ('Setup finished with problems: ' + ($Failed -join ', ')) -ForegroundColor Yellow
    Write-Info 'Fix the cause shown above (usually network or a proxy/firewall) and run setup.ps1 again.'
    Write-Info 'The bot can run without the optional PO token server, but YouTube will be blocked more often.'
} else {
    Write-Host 'Setup finished.' -ForegroundColor Green
}

Write-Host ''
Write-Host 'Next steps' -ForegroundColor White
Write-Info '1. In Notepad, fill in .env: BOT_TOKEN, API_ID, API_HASH, OWNER_ID (required). Save and close.'
Write-Info '2. If sites start blocking downloads, add YOUR OWN cookies (see cookies\README.txt).'
Write-Info '3. Start the bot: double-click run.bat (it restarts itself if it crashes).'
Write-Info '4. Keep yt-dlp current: run update.bat every week or two. YouTube changes often.'
Write-Info 'Logs: data\logs\bot.log'
Write-Host ''

if ($Failed.Count -gt 0) { exit 1 } else { exit 0 }
