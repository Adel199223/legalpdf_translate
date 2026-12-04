[CmdletBinding()]
param(
    [ValidatePattern('^\.venv[0-9A-Za-z_-]*$')]
    [string]$VenvName = ".venv311",
    [switch]$Recreate,
    [string]$PythonExecutable = ""
)

$ErrorActionPreference = "Stop"
if (Test-Path Variable:PSNativeCommandUseErrorActionPreference) {
    $PSNativeCommandUseErrorActionPreference = $false
}

function Write-Step {
    param([string]$Message)
    Write-Host "[setup-python311] $Message"
}

function Invoke-CheckedCommand {
    param([string]$Executable, [string[]]$Arguments, [string]$Description)
    Write-Step $Description
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Description failed (exit $LASTEXITCODE). Setup did not complete."
    }
}

function Test-CompletePython311Stdlib {
    param([string]$ExePath)
    if ([string]::IsNullOrWhiteSpace($ExePath) -or -not (Test-Path -LiteralPath $ExePath -PathType Leaf)) {
        return $false
    }
    $exeDir = Split-Path -Parent $ExePath
    $baseDir = $exeDir
    $venvRoot = Split-Path -Parent $exeDir
    $pyvenvCfg = if ($venvRoot) { Join-Path $venvRoot "pyvenv.cfg" } else { $null }
    if ($pyvenvCfg -and (Test-Path -LiteralPath $pyvenvCfg -PathType Leaf)) {
        foreach ($cfgLine in @(Get-Content -LiteralPath $pyvenvCfg)) {
            if ($cfgLine -match '^\s*home\s*=\s*(.+)$') {
                $baseDir = $Matches[1].Trim()
                break
            }
        }
    }
    $xmlDomDir = Join-Path $baseDir "Lib\xml\dom"
    if ((Test-Path -LiteralPath $xmlDomDir -PathType Container) -and -not (Test-Path -LiteralPath (Join-Path $xmlDomDir "minidom.py") -PathType Leaf)) {
        return $false
    }
    return $true
}

function Find-CompletePython311Fallback {
    param([string]$ProjectRoot)
    $candidates = New-Object System.Collections.Generic.List[string]
    if (-not [string]::IsNullOrWhiteSpace($env:LEGALPDF_PYTHON311_EXE)) {
        $candidates.Add($env:LEGALPDF_PYTHON311_EXE.Trim())
    }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $candidates.Add((Join-Path $env:USERPROFILE "Documents\Codex\2026-05-02\gmail-plugin-gmail-openai-curated-do\.venv-python311-psf\tools\python.exe"))
    }
    try {
        $wtLines = & git -C $ProjectRoot worktree list --porcelain 2>$null
        foreach ($line in @($wtLines)) {
            $text = [string]$line
            if ($text.StartsWith("worktree ")) {
                $wtRoot = $text.Substring(9).Trim()
                $cfgPath = Join-Path $wtRoot ".venv311\pyvenv.cfg"
                if (Test-Path -LiteralPath $cfgPath -PathType Leaf) {
                    foreach ($cfgLine in @(Get-Content -LiteralPath $cfgPath)) {
                        if ($cfgLine -match '^\s*home\s*=\s*(.+)$') {
                            $candidates.Add((Join-Path $Matches[1].Trim() "python.exe"))
                            break
                        }
                    }
                }
            }
        }
    }
    catch {}
    foreach ($candidate in $candidates) {
        if (Test-CompletePython311Stdlib -ExePath $candidate) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    return $null
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$venvPath = [IO.Path]::GetFullPath((Join-Path $projectRoot $VenvName))
if ([IO.Path]::GetDirectoryName($venvPath) -ne $projectRoot) {
    throw "The environment must be a direct child of the project root."
}
if (Test-Path -LiteralPath $venvPath) {
    $venvItem = Get-Item -LiteralPath $venvPath -Force
    if (-not $venvItem.PSIsContainer -or ($venvItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "The environment must be a regular directory, not a file or linked directory."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $venvPath "pyvenv.cfg"))) {
        throw "Existing directory is not a Python virtual environment: $VenvName"
    }
}

$uvCommand = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $uvCommand) {
    throw "uv is required. Install it with: winget install --id astral-sh.uv --exact --scope user"
}
$uvExe = $uvCommand.Source
$pythonPinPath = Join-Path $projectRoot ".python-version"
if (-not (Test-Path -LiteralPath $pythonPinPath) -or -not (Test-Path -LiteralPath (Join-Path $projectRoot "uv.lock"))) {
    throw "The tracked .python-version and uv.lock files are required."
}
$pythonPin = (Get-Content -LiteralPath $pythonPinPath -Raw).Trim()
if ($pythonPin -notmatch '^3\.11\.\d+$') {
    throw "Expected an exact Python 3.11 patch version in .python-version."
}

Push-Location $projectRoot
$oldProjectEnvironment = [Environment]::GetEnvironmentVariable("UV_PROJECT_ENVIRONMENT", "Process")
$backupPath = $null
try {
    Write-Step "Project root: $projectRoot"
    $pyprojectPath = Join-Path $projectRoot "pyproject.toml"
    $hasHonorariosExtra = $false
    if (Test-Path -LiteralPath $pyprojectPath -PathType Leaf) {
        $pyprojectText = Get-Content -LiteralPath $pyprojectPath -Raw
        if ($pyprojectText -match '(?m)^\s*honorarios\s*=') {
            $hasHonorariosExtra = $true
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($PythonExecutable)) {
        $pythonExe = $PythonExecutable.Trim()
        if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
            throw "Explicit Python executable was not found: $pythonExe"
        }
        if (-not (Test-CompletePython311Stdlib -ExePath $pythonExe)) {
            throw "Explicit Python executable is missing stdlib xml/dom/minidom.py: $pythonExe"
        }
    }
    else {
        $pythonOutput = @(Invoke-CheckedCommand -Executable $uvExe -Arguments @(
            "python", "find", $pythonPin, "--no-project", "--no-python-downloads"
        ) -Description "Locate Python $pythonPin (no automatic downloads)")
        $pythonExe = ($pythonOutput | Select-Object -Last 1).ToString().Trim()
        if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
            throw "Pinned Python was not found. Install Python $pythonPin and run setup again."
        }
        if (-not (Test-CompletePython311Stdlib -ExePath $pythonExe)) {
            Write-Step "Discovered Python $pythonPin lacks xml/dom/minidom.py ($pythonExe); searching complete PSF Python 3.11 fallback..."
            $fallbackExe = Find-CompletePython311Fallback -ProjectRoot $projectRoot
            if (-not $fallbackExe) {
                throw "Python $pythonPin at $pythonExe is missing stdlib xml/dom/minidom.py and no complete PSF Python 3.11 fallback was found."
            }
            $pythonExe = $fallbackExe
            Write-Step "Using complete Python $pythonPin at: $pythonExe"
        }
    }
    $null = Invoke-CheckedCommand -Executable $uvExe -Arguments @(
        "lock", "--check", "--python", $pythonExe, "--no-python-downloads"
    ) -Description "Verify the tracked dependency lock"

    if (-not $Recreate -and (Test-Path -LiteralPath $venvPath)) {
        $existingPython = Join-Path $venvPath "Scripts\python.exe"
        if (-not (Test-Path -LiteralPath $existingPython -PathType Leaf)) {
            throw "Existing environment has no Python interpreter. Use -Recreate to rebuild with a backup."
        }
        $existingVersion = @(Invoke-CheckedCommand -Executable $uvExe -Arguments @(
            "run", "--no-project", "--no-env-file", "--offline", "--no-python-downloads",
            "--python", $existingPython, "python", "-c", "import sys; print(sys.version.split()[0])"
        ) -Description "Check existing environment Python")
        if (($existingVersion | Select-Object -Last 1) -ne $pythonPin) {
            throw "Existing environment does not use Python $pythonPin. Use -Recreate to preserve it before replacement."
        }
        if ($hasHonorariosExtra) {
            $existingCfg = Join-Path $venvPath "pyvenv.cfg"
            if (Test-Path -LiteralPath $existingCfg -PathType Leaf) {
                foreach ($cfgLine in @(Get-Content -LiteralPath $existingCfg)) {
                    if ($cfgLine -match '^\s*home\s*=\s*(.+)$') {
                        $basePy = Join-Path $Matches[1].Trim() "python.exe"
                        if ((Test-Path -LiteralPath $basePy -PathType Leaf) -and -not (Test-CompletePython311Stdlib -ExePath $basePy)) {
                            throw "Existing environment base Python lacks xml/dom/minidom.py. Use -Recreate to preserve it and rebuild on complete PSF Python $pythonPin."
                        }
                        break
                    }
                }
            }
        }
    }

    if ($Recreate -and (Test-Path -LiteralPath $venvPath)) {
        $backupPath = $venvPath + ".backup-" + [guid]::NewGuid().ToString("N")
        if ([IO.Path]::GetDirectoryName($backupPath) -ne $projectRoot) {
            throw "Invalid environment backup path."
        }
        Move-Item -LiteralPath $venvPath -Destination $backupPath
        Write-Step "Previous environment preserved at $backupPath"
    }
    [Environment]::SetEnvironmentVariable("UV_PROJECT_ENVIRONMENT", $venvPath, "Process")
    $syncArgs = @("sync", "--locked", "--extra", "dev")
    if ($hasHonorariosExtra) {
        $syncArgs += @("--extra", "honorarios")
    }
    $syncArgs += @("--inexact", "--python", $pythonExe, "--no-python-downloads")
    $null = Invoke-CheckedCommand -Executable $uvExe -Arguments $syncArgs -Description "Install locked project and development dependencies"

    $venvPython = Join-Path $venvPath "Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        throw "Environment Python was not created: $venvPython"
    }
    $null = Invoke-CheckedCommand -Executable $uvExe -Arguments @(
        "pip", "check", "--python", $venvPython, "--offline", "--no-python-downloads"
    ) -Description "Check installed dependency compatibility"
    $healthCode = if ($hasHonorariosExtra) {
        "import sys, xml.dom.minidom, html.entities, idna, pip, openai, google.genai, fitz, docx, PySide6, fastapi, reportlab, pypdf, tzdata; assert sys.version.split()[0] == '$pythonPin'; print('python and package health check: ok')"
    } else {
        "import sys, html.entities, idna, pip, openai, google.genai, fitz, docx, PySide6, fastapi; assert sys.version.split()[0] == '$pythonPin'; print('python and package health check: ok')"
    }
    $null = Invoke-CheckedCommand -Executable $uvExe -Arguments @(
        "run", "--no-project", "--no-env-file", "--offline", "--no-python-downloads",
        "--python", $venvPython, "python", "-c", $healthCode
    ) -Description "Verify pinned Python and application imports"
    Write-Step "Done. Activate with:"
    Write-Host ". .\$VenvName\Scripts\Activate.ps1"
}
catch {
    if ($backupPath -and (Test-Path -LiteralPath $backupPath)) {
        if (Test-Path -LiteralPath $venvPath) {
            $failedPath = $venvPath + ".failed-" + [guid]::NewGuid().ToString("N")
            if ([IO.Path]::GetDirectoryName($failedPath) -ne $projectRoot) {
                throw "Invalid failed-environment path; original remains at $backupPath."
            }
            Move-Item -LiteralPath $venvPath -Destination $failedPath
            Write-Step "Incomplete replacement preserved at $failedPath"
        }
        Move-Item -LiteralPath $backupPath -Destination $venvPath
        Write-Step "Previous environment restored."
    }
    throw
}
finally {
    [Environment]::SetEnvironmentVariable("UV_PROJECT_ENVIRONMENT", $oldProjectEnvironment, "Process")
    Pop-Location
}
