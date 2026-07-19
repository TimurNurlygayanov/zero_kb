# ZeroKB dev setup for Windows (development host; production target is macOS).
# Creates a venv and installs zerokb + dev deps. Ollama is optional on the dev host.
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { Write-Error "Python 3.11+ not found in PATH" }

if (-not (Test-Path ".venv")) { python -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install --quiet --upgrade pip
& .\.venv\Scripts\python.exe -m pip install --quiet -e ".[dev]"

New-Item -ItemType Directory -Force workspace\repos | Out-Null
New-Item -ItemType Directory -Force workspace\docs | Out-Null

Write-Host "Done. Activate with: .\.venv\Scripts\Activate.ps1"
Write-Host "Run tests with:     python -m pytest"
