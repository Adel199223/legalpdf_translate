# Scans a directory tree and/or repository for API-key-like strings and privacy leaks.
# Usage:
#   .\scripts\scan_secrets.ps1                               # scans dist\legalpdf_translate + privacy gate if present
#   .\scripts\scan_secrets.ps1 -Path "$env:LOCALAPPDATA\Programs\LegalPDF Translate"
param(
    [string]$Path = "dist\legalpdf_translate",
    [switch]$Outgoing
)

$ErrorActionPreference = "Stop"

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$privacyGate = Join-Path $repoRoot "tooling\privacy_gate.py"
$venvPython = Join-Path $repoRoot ".venv311\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    $gitCommon = (& git -C $repoRoot rev-parse --git-common-dir 2>$null)
    if ($LASTEXITCODE -eq 0 -and $gitCommon) {
        $candidate = Join-Path (Resolve-Path (Join-Path ([string]$gitCommon).Trim() "..")) ".venv311\Scripts\python.exe"
        if (Test-Path $candidate) { $venvPython = $candidate }
    }
}
if ((Test-Path $privacyGate) -and (Test-Path $venvPython)) {
    $pgArgs = @($privacyGate, "--repo-root", $repoRoot)
    if ($Outgoing) { $pgArgs += "--outgoing" }
    & $venvPython @pgArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if (-not (Test-Path -LiteralPath $Path)) {
    if ($Outgoing) { exit 0 }
    Write-Host "ERROR: path not found: $Path"
    exit 2
}

$patterns = @(
    'sk-[A-Za-z0-9]{20,}',
    'Authorization:\s*Bearer',
    'OPENAI_API_KEY\s*=',
    'x-api-key',
    'api[_-]?key\s*[:=]'
)

$found = $false
foreach ($pat in $patterns) {
    $hits = & rg --binary -c $pat $Path 2>$null
    if ($LASTEXITCODE -eq 0 -and $hits) {
        Write-Host "MATCH [$pat]:"
        $hits | ForEach-Object { Write-Host "  $_" }
        $found = $true
    }
}

if ($found) {
    Write-Host "`nFAIL: secret-like strings detected in $Path"
    exit 1
}
Write-Host "PASS: no secret-like strings found in $Path"
exit 0
