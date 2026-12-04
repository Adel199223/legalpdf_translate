[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Destination,

    [string]$StartTime = "20:45",

    [switch]$DryRun,

    [switch]$NoPrune
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $RepoRoot ".venv311\Scripts\python.exe"
$BackupScript = Join-Path $RepoRoot "tooling\legalpdf_backup.py"

if (-not (Test-Path -LiteralPath $PythonExe)) {
    throw "Expected venv interpreter not found at $PythonExe"
}
if (-not (Test-Path -LiteralPath $BackupScript)) {
    throw "Backup script not found at $BackupScript"
}

$ResolvedDest = [System.IO.Path]::GetFullPath($Destination)
$VaultRoot = [System.IO.Path]::GetFullPath("C:\Users\FA507\LegalPDF-Backups")
$KeyRoot = [System.IO.Path]::GetFullPath("C:\Users\FA507\LegalPDF-Recovery-Key")

if ($ResolvedDest.StartsWith($VaultRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to register off-device sync inside $VaultRoot"
}
if ($ResolvedDest.StartsWith($KeyRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to register off-device sync inside $KeyRoot"
}

Write-Output "[offdevice-sync] Verifying sync-offdevice --dry-run against $ResolvedDest"
$DryArgs = @($BackupScript, "sync-offdevice", "--dest", $ResolvedDest, "--dry-run")
if ($NoPrune) {
    $DryArgs += "--no-prune"
}
& $PythonExe @DryArgs
if ($LASTEXITCODE -ne 0) {
    throw "Dry-run sync-offdevice check failed (exit $LASTEXITCODE)."
}

if ($DryRun) {
    Write-Output "[offdevice-sync] DryRun requested; skipping scheduled task registration."
    exit 0
}

$CmdLine = "`"$PythonExe`" `"$BackupScript`" sync-offdevice --dest `"$ResolvedDest`""
if ($NoPrune) {
    $CmdLine += " --no-prune"
}

Write-Output "[offdevice-sync] Registering Windows Scheduled Task \LegalPDFDailyOffDeviceBackup at $StartTime"
schtasks /Create /TN "LegalPDFDailyOffDeviceBackup" /TR $CmdLine /SC DAILY /ST $StartTime /F
if ($LASTEXITCODE -ne 0) {
    throw "Failed to register \LegalPDFDailyOffDeviceBackup (exit $LASTEXITCODE)."
}

schtasks /Query /TN "LegalPDFDailyOffDeviceBackup" /V /FO LIST | Select-String -Pattern 'TaskName|Status|Schedule Type|Start Time|Task To Run'
