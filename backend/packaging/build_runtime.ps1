[CmdletBinding()]
param(
    [string]$StageId
)

$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$desktopRoot = Join-Path $repoRoot 'desktop'
$toolsRoot = Join-Path $desktopRoot '.build-tools'
$buildPython = Join-Path $repoRoot '.venv\Scripts\python.exe'
$runtimeSitePackages = Join-Path $repoRoot '.venv\Lib\site-packages'
$pythonConfig = Join-Path $repoRoot '.venv\pyvenv.cfg'
$writer = Join-Path $PSScriptRoot 'write_runtime_manifest.py'
$specFile = Join-Path $PSScriptRoot 'trip-backend.spec'
$buildRequirements = Join-Path $repoRoot 'backend\requirements-desktop-build.txt'

if (-not (Test-Path -LiteralPath $pythonConfig -PathType Leaf)) {
    throw 'The configured repository venv metadata is missing.'
}
if (-not (Test-Path -LiteralPath $buildPython -PathType Leaf)) {
    throw 'The configured repository venv Python launcher is missing.'
}
if (-not (Test-Path -LiteralPath $runtimeSitePackages -PathType Container)) {
    throw 'The configured repository venv site-packages directory is missing.'
}

$pythonConfigLine = Get-Content -LiteralPath $pythonConfig -Encoding UTF8 |
    Where-Object { $_ -match '^\s*executable\s*=' } |
    Select-Object -First 1
if (-not $pythonConfigLine) {
    throw 'pyvenv.cfg does not declare the base CPython executable.'
}
$basePython = ($pythonConfigLine -split '=', 2)[1].Trim()
if (-not (Test-Path -LiteralPath $basePython -PathType Leaf)) {
    throw 'The base CPython executable declared by pyvenv.cfg is missing.'
}
if (-not [Environment]::Is64BitOperatingSystem) {
    throw 'The frozen backend build is supported only on Windows x64.'
}

if (-not $StageId) {
    $StageId = (Get-Date -Format 'yyyyMMddHHmmss') + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
}
if ($StageId -notmatch '^[A-Za-z0-9-]{1,48}$') {
    throw 'StageId may contain only ASCII letters, digits, and hyphens.'
}

$buildRoot = Join-Path $desktopRoot 'build'
$stageRoot = Join-Path $buildRoot ('runtime-' + $StageId)
$runtimeRoot = Join-Path $stageRoot 'backend-runtime'
$workRoot = Join-Path $stageRoot 'pyinstaller-work'
$snapshot = Join-Path $stageRoot 'source-provenance.json'
if (Test-Path -LiteralPath $stageRoot) {
    throw 'Refusing to overwrite an existing runtime build stage.'
}
New-Item -ItemType Directory -Path $stageRoot -Force | Out-Null

$windowsRoot = [Environment]::GetEnvironmentVariable('SystemRoot', 'Process')
if (-not $windowsRoot) {
    $windowsRoot = [Environment]::GetEnvironmentVariable('WINDIR', 'Process')
}
if (-not $windowsRoot) {
    throw 'SystemRoot is unavailable.'
}
$gitCommand = Get-Command git.exe -ErrorAction Stop
$gitDirectory = Split-Path -Parent $gitCommand.Source
$basePythonDirectory = Split-Path -Parent $basePython
$safePath = @(
    (Join-Path $windowsRoot 'System32'),
    $windowsRoot,
    $basePythonDirectory,
    $gitDirectory
) -join ';'

$tempRoot = Join-Path ([IO.Path]::GetTempPath()) ('trip-desktop-build-' + [Guid]::NewGuid().ToString('N'))
$fallbackData = Join-Path $tempRoot 'fallback-data'
$fallbackFrontend = Join-Path $tempRoot 'frontend-dist'
$nonexistentEnv = Join-Path $tempRoot 'never-created.env'
New-Item -ItemType Directory -Path $fallbackData -Force | Out-Null
New-Item -ItemType Directory -Path $fallbackFrontend -Force | Out-Null
Set-Content -LiteralPath (Join-Path $fallbackFrontend 'index.html') -Value '<!doctype html><title>build-only</title>' -Encoding UTF8
if (Test-Path -LiteralPath $nonexistentEnv) {
    throw 'The isolated build dotenv path unexpectedly exists.'
}

function Invoke-CleanPython {
    param(
        [Parameter(Mandatory = $true)][string]$PythonExecutable,
        [Parameter(Mandatory = $true)][string[]]$PythonArguments,
        [Parameter(Mandatory = $true)][hashtable]$ChildEnvironment,
        [Parameter(Mandatory = $true)][string]$LogPath
    )

    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $PythonExecutable
    $startInfo.WorkingDirectory = $repoRoot
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $startInfo.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    foreach ($argument in $PythonArguments) {
        [void]$startInfo.ArgumentList.Add($argument)
    }

    # Construct the child environment directly instead of temporarily
    # mutating this PowerShell process. This keeps unrelated user secrets and
    # Python settings out of every installer/snapshot/freeze subprocess.
    $startInfo.Environment.Clear()
    $savedEnvironment = [Environment]::GetEnvironmentVariables('Process')
    $safeEnvironmentNames = @('SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT', 'TEMP', 'TMP', 'USERPROFILE')
    foreach ($name in $safeEnvironmentNames) {
        $value = $savedEnvironment[$name]
        if ($value) {
            $startInfo.Environment[$name] = [string]$value
        }
    }
    $startInfo.Environment['PATH'] = $safePath
    foreach ($entry in $ChildEnvironment.GetEnumerator()) {
        $startInfo.Environment[[string]$entry.Key] = [string]$entry.Value
    }

    # PyInstaller writes progress and import diagnostics to both streams for
    # minutes. Drain both streams asynchronously from this PowerShell runspace
    # and flush each line; .NET event callbacks execute on a thread-pool thread
    # without a PowerShell runspace and must not invoke PowerShell scriptblocks.
    $logWriter = [System.IO.StreamWriter]::new($LogPath, $false, [System.Text.UTF8Encoding]::new($false))
    $logWriter.AutoFlush = $true
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    $exitCode = 1
    $started = $false
    try {
        $logWriter.WriteLine("$([DateTime]::UtcNow.ToString('O')) [build] starting isolated Python step")
        if (-not $process.Start()) {
            throw 'The isolated Python build process did not start.'
        }
        $started = $true
        $stdoutClosed = $false
        $stderrClosed = $false
        $stdoutTask = $process.StandardOutput.ReadLineAsync()
        $stderrTask = $process.StandardError.ReadLineAsync()
        while (-not $stdoutClosed -or -not $stderrClosed) {
            $pending = [System.Collections.Generic.List[System.Threading.Tasks.Task]]::new()
            if (-not $stdoutClosed) { $pending.Add($stdoutTask) }
            if (-not $stderrClosed) { $pending.Add($stderrTask) }
            [void][System.Threading.Tasks.Task]::WaitAny($pending.ToArray())

            if (-not $stdoutClosed -and $stdoutTask.IsCompleted) {
                $line = $stdoutTask.GetAwaiter().GetResult()
                if ($null -eq $line) {
                    $stdoutClosed = $true
                }
                else {
                    $logWriter.WriteLine("$([DateTime]::UtcNow.ToString('O')) [stdout] $line")
                    $stdoutTask = $process.StandardOutput.ReadLineAsync()
                }
            }
            if (-not $stderrClosed -and $stderrTask.IsCompleted) {
                $line = $stderrTask.GetAwaiter().GetResult()
                if ($null -eq $line) {
                    $stderrClosed = $true
                }
                else {
                    $logWriter.WriteLine("$([DateTime]::UtcNow.ToString('O')) [stderr] $line")
                    $stderrTask = $process.StandardError.ReadLineAsync()
                }
            }
        }
        $process.WaitForExit()
        $exitCode = $process.ExitCode
    }
    finally {
        if ($started -and -not $process.HasExited) {
            $process.Kill()
            $process.WaitForExit()
        }
        $process.Dispose()
        $logWriter.Dispose()
    }

    if ($exitCode -ne 0) {
        throw "Python build step exited $exitCode; inspect the stage log: $LogPath"
    }
}

function Get-BuildEnvironment {
    param([switch]$IncludeRuntimePackages)

    $environment = @{
        PYTHONNOUSERSITE = '1'
        PYTHONUTF8 = '1'
        PYTHONIOENCODING = 'utf-8'
        PIP_CONFIG_FILE = 'NUL'
        PIP_NO_INPUT = '1'
        TRIP_PLANNER_ENV_FILE = $nonexistentEnv
        APP_ENV = 'test'
        APP_ACCESS_PASSWORD = 'build-only-placeholder'
        APP_DATA_DIR = $fallbackData
        APP_FRONTEND_DIST = $fallbackFrontend
        HOST = '127.0.0.1'
        PORT = '18791'
        MOBILE_ENABLED = 'false'
        JOB_WORKER_ENABLED = 'false'
        KNOWLEDGE_WORKER_ENABLED = 'false'
        AUDIT_ENABLED = 'false'
        READINESS_ENABLED = 'false'
        RESTAURANT_ENABLED = 'false'
        TICKET_ENABLED = 'false'
        HOTEL_ENABLED = 'false'
        HOTEL_LIST_ENABLED = 'false'
        HOTEL_THIN_FLOW_ENABLED = 'false'
        TRIP_BUILD_REPO_ROOT = $repoRoot
    }
    if ($IncludeRuntimePackages) {
        $environment['PYTHONPATH'] = $runtimeSitePackages + ';' + $toolsRoot
    }
    return $environment
}

# Freeze analysis and runtime metadata must resolve from the repository venv,
# not from any packages a developer has in the base Python installation.
$venvRoot = Join-Path $repoRoot '.venv'
$baseSitePackages = Join-Path (Split-Path -Parent $basePython) 'Lib\site-packages'
$venvCheckCode = 'import pathlib,sys; expected=pathlib.Path(sys.argv[1]).resolve(); base=pathlib.Path(sys.argv[2]).resolve(); paths=[pathlib.Path(p).resolve() for p in sys.path if p]; assert pathlib.Path(sys.prefix).resolve()==expected, f"unexpected sys.prefix: {sys.prefix}"; assert not any(p==base or base in p.parents for p in paths), "base Python site-packages leaked into the build interpreter"; print(f"python={sys.version.split()[0]} prefix={sys.prefix} base_site_excluded=true")'
Invoke-CleanPython `
    -PythonExecutable $buildPython `
    -PythonArguments @('-c', $venvCheckCode, $venvRoot, $baseSitePackages) `
    -ChildEnvironment (Get-BuildEnvironment) `
    -LogPath (Join-Path $stageRoot 'python-environment.log')

if (-not (Test-Path -LiteralPath $toolsRoot -PathType Container)) {
    New-Item -ItemType Directory -Path $toolsRoot | Out-Null
}
$toolContents = @(Get-ChildItem -LiteralPath $toolsRoot -Force)
$pyinstallerModule = Join-Path $toolsRoot 'PyInstaller'
if (-not (Test-Path -LiteralPath $pyinstallerModule -PathType Container)) {
    $partialToolNames = @($toolContents | ForEach-Object { $_.Name })
    $expectedPartialNames = @('altgraph')
    if (@($partialToolNames | Where-Object { $expectedPartialNames -notcontains $_ }).Count -gt 0) {
        throw 'desktop/.build-tools contains files outside the known partial PyInstaller install; refusing to overwrite.'
    }
    Invoke-CleanPython `
        -PythonExecutable $buildPython `
        -PythonArguments @(
            '-m', 'pip', 'install', '--target', $toolsRoot, '--upgrade', '--no-cache-dir',
            '--disable-pip-version-check', '--no-warn-script-location',
            '--index-url', 'https://pypi.org/simple', '-r', $buildRequirements
        ) `
        -ChildEnvironment (Get-BuildEnvironment) `
        -LogPath (Join-Path $stageRoot 'tool-install.log')
}

Invoke-CleanPython `
    -PythonExecutable $basePython `
    -PythonArguments @(
        '-I', $writer, 'snapshot', '--repo-root', $repoRoot, '--output', $snapshot
    ) `
    -ChildEnvironment (Get-BuildEnvironment) `
    -LogPath (Join-Path $stageRoot 'source-snapshot.log')

$pyinstallerEnvironment = Get-BuildEnvironment -IncludeRuntimePackages
$pyinstallerEnvironment['PYTHONPATH'] = $toolsRoot + ';' + $runtimeSitePackages
Invoke-CleanPython `
    -PythonExecutable $buildPython `
    -PythonArguments @(
        '-m', 'PyInstaller', '--noconfirm', '--clean',
        '--distpath', $stageRoot,
        '--workpath', $workRoot,
        $specFile
    ) `
    -ChildEnvironment $pyinstallerEnvironment `
    -LogPath (Join-Path $stageRoot 'pyinstaller-build.log')

if (-not (Test-Path -LiteralPath (Join-Path $runtimeRoot 'trip-backend.exe') -PathType Leaf)) {
    throw 'PyInstaller returned success but trip-backend.exe is absent from the expected onedir root.'
}

$manifestEnvironment = Get-BuildEnvironment -IncludeRuntimePackages
$manifestEnvironment['PYTHONPATH'] = $runtimeSitePackages + ';' + $toolsRoot
Invoke-CleanPython `
    -PythonExecutable $buildPython `
    -PythonArguments @(
        $writer, 'manifest', '--repo-root', $repoRoot, '--runtime-root', $runtimeRoot, '--snapshot', $snapshot
    ) `
    -ChildEnvironment $manifestEnvironment `
    -LogPath (Join-Path $stageRoot 'runtime-manifest.log')

if (Test-Path -LiteralPath (Join-Path $fallbackData 'trip_planner.sqlite3')) {
    throw 'The build-time app import unexpectedly created a SQLite database in the isolated fallback directory.'
}
if (Test-Path -LiteralPath $nonexistentEnv) {
    throw 'The build-time app import unexpectedly created its isolated dotenv file.'
}

Write-Output "Frozen backend stage: $runtimeRoot"
Write-Output "Build logs and provenance: $stageRoot"
