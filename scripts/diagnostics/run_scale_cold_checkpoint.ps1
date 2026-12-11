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
    [Parameter(Mandatory = $true)]
    [string] $RecoverySha256,
    [Parameter(Mandatory = $true)]
    [string] $DiskReport,
    [Parameter(Mandatory = $true)]
    [string] $ContinuationSha256,
    [Parameter(Mandatory = $true)]
    [string] $TriggerSha256,
    [Parameter(Mandatory = $true)]
    [string] $RefinementSha256,
    [Parameter(Mandatory = $true)]
    [string] $AcceptanceSha256,
    [Parameter(Mandatory = $true)]
    [string] $DiagnosisSha256,
    [Parameter(Mandatory = $true)]
    [string] $NormalSha256,
    [switch] $Apply
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$stage = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$reportRoot = (Resolve-Path -LiteralPath $ReportDirectory).Path
$report = (Resolve-Path -LiteralPath $DiskReport).Path
if ((Split-Path -Parent $report) -ne $reportRoot) {
    throw 'Disk report must be in the existing journal directory'
}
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
            $_.CommandLine -match 'apps\.(attachment_processor|history_importer|processing_worker|outlook_collector|document_ingestion|sync_runner)\.|workmind-(attachments-worker|history-import|worker|outlook|sync-now|documents-import|documents-reprocess)\.exe|_backup_engine\.py|_restore_engine\.py|quantization_pilot\.py|scale_migration_rehearsal|scale_migration_apply|scale_migration_resume|scale_migration_low_memory|scale_migration_disk_rehearsal|scale_migration_disk_source_id|scale_migration_disk_quantization|scale_migration_disk_continue|scale_search_acceptance|scale_search_diagnosis|scale_search_normal_start|scale_cold_checkpoint'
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
        & $python -m pytest -q tests/test_quantization_pilot.py tests/test_scale_migration_rehearsal.py tests/test_scale_migration_apply.py tests/test_scale_migration_resume.py tests/test_scale_migration_low_memory.py tests/test_scale_migration_bounded.py tests/test_scale_migration_disk_rehearsal.py tests/test_scale_migration_disk_source_id.py tests/test_scale_migration_disk_quantization.py tests/test_scale_migration_disk_continue.py tests/test_scale_migration_launch_memory.py tests/test_scale_search_acceptance_core.py tests/test_scale_search_refinement_core.py tests/test_scale_search_diagnosis.py tests/test_scale_search_normal_core.py tests/test_scale_cold_checkpoint_core.py
        if ($LASTEXITCODE -ne 0) {
            throw 'Migration tests failed'
        }
        $pilotArgs = @(
            '-u', '-m', 'scripts.diagnostics.scale_cold_checkpoint',
            '--project-root', $ProjectRoot,
            '--vhdx', $Vhdx,
            '--checkpoint', $Checkpoint,
            '--expected-points', "$ExpectedPoints",
            '--report', $report,
            '--rehearsal-report', $RehearsalReport,
            '--recovery-sha256', $RecoverySha256,
            '--continuation-sha256', $ContinuationSha256,
            '--trigger-sha256', $TriggerSha256,
            '--acceptance-sha256', $AcceptanceSha256,
            '--refinement-sha256', $RefinementSha256,
            '--diagnosis-sha256', $DiagnosisSha256,
            '--normal-sha256', $NormalSha256
        )
        if ($Apply) { $pilotArgs += '--apply' }
        & $python @pilotArgs
        if ($LASTEXITCODE -ne 0) {
            throw 'Cold checkpoint stopped; inspect journal before any retry'
        }
        Write-Host "COLD CHECKPOINT CONTROLLER FINISHED" -ForegroundColor Green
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
