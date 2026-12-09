[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string] $ProjectRoot,
    [Parameter(Mandatory = $true)]
    [string] $ReportDirectory,
    [Parameter(Mandatory = $true)]
    [string] $Vhdx,
    [Parameter(Mandatory = $true)]
    [string] $Checkpoint,
    [Parameter(Mandatory = $true)]
    [int] $ExpectedPoints,
    [Parameter(Mandatory = $true)]
    [string] $RehearsalReport,
    [switch] $Smoke,
    [switch] $Apply,
    [switch] $BoundedRetry
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($Smoke -and $Apply) { throw "Choose Smoke or Apply, not both" }
$stage = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$reportRoot = (Resolve-Path -LiteralPath $ReportDirectory).Path
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Existing WorkMind Python environment not found'
}
$mutex = New-Object System.Threading.Mutex(
    $false, 'Local\WorkMindHistoryAutoRunner'
)
$locked = $false
try {
    try {
        $locked = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $locked = $true
    }
    if (-not $locked) {
        throw 'WorkMind runner is active'
    }
    $busy = @(Get-CimInstance Win32_Process |
        Where-Object {
            $_.ProcessId -ne $PID -and
            $_.CommandLine -match 'apps\.(attachment_processor|history_importer|processing_worker|outlook_collector|document_ingestion|sync_runner)\.|workmind-(attachments-worker|history-import|worker|outlook|sync-now|documents-import|documents-reprocess)\.exe|_backup_engine\.py|_restore_engine\.py|quantization_pilot\.py|scale_migration_rehearsal|scale_migration_apply|scale_migration_resume|scale_migration_low_memory'
        })
    if ($busy.Count -gt 0) {
        throw 'Active WorkMind writer or pilot found'
    }
    $tasks = @(Get-ScheduledTask | Where-Object {
        $_.TaskName -match 'WorkMind' -and $_.State -ne 'Disabled'
    })
    if ($tasks.Count -gt 0) {
        throw 'Enabled WorkMind scheduled tasks found'
    }
    $existing = @(docker ps -a --filter 'label=workmind.scale-pilot' --format '{{.ID}}')
    if ($LASTEXITCODE -ne 0) {
        throw 'Docker inventory failed'
    }
    if ($existing.Count -gt 0) {
        throw 'Prior test container exists; inspect ownership before manual cleanup'
    }
    Push-Location $stage
    $oldEncoding = $env:PYTHONIOENCODING
    try {
        $env:PYTHONIOENCODING = 'utf-8:backslashreplace'
        & $python -m pytest -q tests/test_quantization_pilot.py tests/test_scale_migration_rehearsal.py tests/test_scale_migration_apply.py tests/test_scale_migration_resume.py tests/test_scale_migration_low_memory.py tests/test_scale_migration_bounded.py
        if ($LASTEXITCODE -ne 0) {
            throw 'Migration tests failed'
        }
        $pilotArgs = @(
            '-u', '-m', 'scripts.diagnostics.scale_migration_low_memory',
            '--project-root', $ProjectRoot,
            '--vhdx', $Vhdx,
            '--checkpoint', $Checkpoint,
            '--expected-points', "$ExpectedPoints",
            '--rehearsal-report', $RehearsalReport,
            '--journal-directory', $reportRoot
        )
        if ($BoundedRetry) { $pilotArgs += "--bounded-retry" }
        if ($Smoke) { $pilotArgs += "--smoke" }
        if ($Apply) { $pilotArgs += "--apply" }
        & $python @pilotArgs
        if ($LASTEXITCODE -ne 0) {
            throw 'Migration controller failed. Inspect journal before any restart or retry.'
        }
        if ($Apply) {
            $journalName = 'search-scale-live-migration-low-memory-recovery.jsonl'
            if ($BoundedRetry) { $journalName = 'search-scale-live-migration-wsl12-recovery.jsonl' }
            Write-Host "JOURNAL: $(Join-Path $reportRoot $journalName)" -ForegroundColor Green
        }
    } finally {
        $env:PYTHONIOENCODING = $oldEncoding
        Pop-Location
    }
} finally {
    if ($locked) {
        $mutex.ReleaseMutex()
    }
    $mutex.Dispose()
}
