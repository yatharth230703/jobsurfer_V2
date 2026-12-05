# Install or update jobsurfer on Windows, then run its setup. Paste into PowerShell:
#   irm https://raw.githubusercontent.com/yatharth230703/jobsurfer_V2/main/install.ps1 | iex
$ErrorActionPreference = "Stop"
$pkg = "jobsurfer @ https://github.com/yatharth230703/jobsurfer_V2/archive/refs/heads/main.zip"

$chrome = "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
          "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
          "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
if (-not ($chrome | Where-Object { Test-Path $_ })) {
    Write-Host "Installing Google Chrome..."
    winget install -e --id Google.Chrome --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE) { throw "Chrome didn't install. Install it from https://www.google.com/chrome/ and run this again." }
}
# uv brings its own Python, so nothing else needs installing
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
}
$env:Path = "$HOME\.local\bin;$env:Path"
uv tool install --quiet --python 3.12 --force --reinstall $pkg
if ($LASTEXITCODE) { throw "jobsurfer didn't install (see the error above)." }
try { uv tool update-shell *> $null } catch {}  # puts `jobsurfer` on PATH in new PowerShell windows
Write-Host "jobsurfer installed. Starting setup..."
jobsurfer init
