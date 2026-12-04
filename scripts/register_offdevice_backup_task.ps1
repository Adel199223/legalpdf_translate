[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Destination,

    [string]$StartTime = "20:45",

    [int]$WaitForLocalSeconds = 900,

    [double]$MaxLocalAgeHours = 24,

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
$DestDrive = Split-Path -Qualifier $ResolvedDest
if ($DestDrive -and -not (Test-Path -LiteralPath "$DestDrive\")) {
    throw "Off-device destination drive $DestDrive\ is unavailable or not mounted."
}

Write-Output "[offdevice-sync] Verifying sync-offdevice --dry-run against $ResolvedDest"
$DryArgs = @(
    $BackupScript,
    "sync-offdevice",
    "--dest", $ResolvedDest,
    "--require-local-ok",
    "--wait-for-local-seconds", "$WaitForLocalSeconds",
    "--max-local-age-hours", "$MaxLocalAgeHours",
    "--dry-run"
)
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

$PyArgs = "`"$BackupScript`" sync-offdevice --dest `"$ResolvedDest`" --require-local-ok --wait-for-local-seconds $WaitForLocalSeconds --max-local-age-hours $MaxLocalAgeHours"
if ($NoPrune) {
    $PyArgs += " --no-prune"
}

Write-Output "[offdevice-sync] Registering Windows Scheduled Task \LegalPDFDailyOffDeviceBackup at $StartTime"
$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument $PyArgs -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -Daily -At $StartTime
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "LegalPDFDailyOffDeviceBackup" -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null

Get-ScheduledTask -TaskName "LegalPDFDailyOffDeviceBackup" | Select-Object TaskName, State, @{Name='StartBoundary';Expression={$_.Triggers[0].StartBoundary}}, @{Name='Execute';Expression={$_.Actions[0].Execute}}, @{Name='Arguments';Expression={$_.Actions[0].Arguments}} | Format-List
