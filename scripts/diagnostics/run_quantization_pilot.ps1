[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string] $ProjectRoot,
    [Parameter(Mandatory = $true)]
    [string] $ReportDirectory,
    [Parameter(Mandatory = $true)]
    [int] $ExpectedPoints,
    [ValidateRange(10000, 50000)]
    [int] $SampleSize = 50000,
    [switch] $Refine
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$stage = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$reportRoot = (Resolve-Path -LiteralPath $ReportDirectory).Path
$report = Join-Path $reportRoot (
    'search-scale-pilot-' + (Get-Date -Format 'yyyyMMdd-HHmmss') +
    '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8) + '.json'
)
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Existing WorkMind Python environment not found'
}
if ($SampleSize % 10 -ne 0) {
    throw 'Sample size must be divisible by 10'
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
            $_.CommandLine -match 'apps\.(attachment_processor|history_importer|processing_worker|outlook_collector|document_ingestion|sync_runner)\.|workmind-(attachments-worker|history-import|worker|outlook|sync-now|documents-import|documents-reprocess)\.exe|_backup_engine\.py|_restore_engine\.py|quantization_pilot\.py'
        })
    if ($busy.Count -gt 0) {
        throw 'Active WorkMind writer or pilot found'
    }
    $tasks = @(Get-ScheduledTask | Where-Object {
        $_.TaskName -match 'WorkMind' -and $_.State -ne 'Disabled'
    })
    if ($tasks.Count -gt 0) {
        throw 'Enabled WorkMind scheduled tasks found; pilot requires idle ingestion'
    }
    $existing = @(docker ps -a --filter 'label=workmind.scale-pilot' --format '{{.ID}}')
    if ($LASTEXITCODE -ne 0) {
        throw 'Docker inventory failed'
    }
    if ($existing.Count -gt 0) {
        throw 'A prior pilot container exists; inspect ownership before manual cleanup'
    }
    Push-Location $stage
    $oldEncoding = $env:PYTHONIOENCODING
    try {
        $env:PYTHONIOENCODING = 'utf-8:backslashreplace'
        & $python -m pytest -q tests/test_quantization_pilot.py
        if ($LASTEXITCODE -ne 0) {
            throw 'Pilot unit tests failed'
        }
        $pilotArgs = @(
            '-u', 'scripts/diagnostics/quantization_pilot.py',
            '--expected-points', "$ExpectedPoints",
            '--sample-size', "$SampleSize",
            '--report', $report
        )
        if ($Refine) {
            $pilotArgs += '--refine'
        }
        & $python @pilotArgs
        if ($LASTEXITCODE -ne 0) {
            throw 'Pilot failed'
        }
        Write-Host "REPORT: $report" -ForegroundColor Green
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
