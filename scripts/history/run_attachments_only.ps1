# Windows PowerShell 5.1. Run, watch or request a cooperative pause.
# No history import, reindex, reset, snapshot deletion or DB repair.
[CmdletBinding()]
param(
    [ValidateSet('Run','Watch','Stop','Probe')]
    [string] $Mode = 'Run',
    [string] $ProjectRoot = (Get-Location).Path,
    [string] $VerifiedBackupPath = '',
    [ValidatePattern('^[A-Za-z]$')]
    [string] $DataDrive = 'D',
    [ValidateRange(1,50)]
    [int] $BatchSize = 5,
    [ValidateRange(1,100)]
    [int] $BatchesPerPass = 20,
    [ValidateRange(60,3600)]
    [int] $ParserTimeoutSeconds = 600,
    [ValidateRange(10,10000)]
    [int] $MinFreeDataGB = 100,
    [ValidateRange(5,10000)]
    [int] $MinFreeSystemGB = 20,
    [ValidateRange(100,100000)]
    [int] $IndexCheckEvery = 1000,
    [ValidateRange(10,300)]
    [int] $RefreshSeconds = 30,
    [switch] $Resume
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path -LiteralPath $ProjectRoot).Path
Set-Location -LiteralPath $ProjectRoot
$exeDir = Join-Path $ProjectRoot '.venv\Scripts'
$python = Join-Path $exeDir 'python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Не найдено окружение Python WorkMind.'
}

$env:PYTHONIOENCODING = 'utf-8:backslashreplace'
$env:EMBEDDING_SERVICE_FALLBACK_LOCAL = 'false'
# Windows PowerShell 5.1 strips embedded double quotes in native arguments.
# Python keyword arguments avoid nested quotes in the -c argument.
$settingsCode = 'import json; from packages.common.config import Settings; s=Settings(); print(json.dumps(dict(home=str(s.workmind_home.resolve()),run=str(s.run_dir.resolve()),logs=str(s.logs_dir.resolve()),text=str(s.attachment_text_dir.resolve()),worker_status=str(s.attachment_worker_status_file.resolve()),model=s.embedding_model,embed_url=s.embedding_service_url,embed_enabled=s.embedding_service_enabled)))'
$settingsOutput = & $python -c $settingsCode | Out-String
if ($LASTEXITCODE -ne 0) { throw 'Не удалось прочитать настройки WorkMind.' }
$cfg = $settingsOutput | ConvertFrom-Json
$statePath = Join-Path $cfg.run 'attachments-only-state.json'
$stopPath = Join-Path $cfg.run 'attachments-only-stop.request'
$systemDrive = $env:SystemDrive.TrimEnd(':')
$summaryPath = $null
$state = $null

function Log([string] $Message) {
    $line = (Get-Date -Format 'dd.MM.yyyy HH:mm:ss') + '  ' + $Message
    Write-Host $line
    if ($summaryPath) {
        Add-Content -LiteralPath $summaryPath -Value $line -Encoding UTF8
    }
}

function Test-SharingFailure([System.Exception] $Exception) {
    $current = $Exception
    while ($null -ne $current) {
        if (($current -is [System.IO.IOException] -or
             $current -is [System.UnauthorizedAccessException]) -and
             (($current.HResult -band 0xffff) -in @(5,32,33))) { return $true }
        $current = $current.InnerException
    }
    return $false
}

function Read-Json([string] $Path) {
    $share = [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete
    $stream = $null
    foreach ($delay in @(0,200,500,1000,2000,5000)) {
        if ($delay) { Start-Sleep -Milliseconds $delay }
        try {
            $stream = [System.IO.File]::Open($Path, 'Open', 'Read', $share)
            break
        } catch {
            if (-not (Test-SharingFailure $_.Exception) -or $delay -eq 5000) { throw }
        }
    }
    try {
        $reader = [System.IO.StreamReader]::new($stream, [System.Text.Encoding]::UTF8, $true)
        try { $reader.ReadToEnd() | ConvertFrom-Json }
        finally { $reader.Dispose() }
    } finally { $stream.Dispose() }
}

function Save-State {
    param([switch] $Required)
    $state.updated_utc = [DateTimeOffset]::UtcNow.ToString('o')
    $tempPath = "$statePath.$PID.$([guid]::NewGuid().ToString('N')).tmp"
    $json = $state | ConvertTo-Json -Depth 10
    $created = $false
    try {
        try {
            [System.IO.File]::WriteAllText($tempPath, $json, [System.Text.UTF8Encoding]::new($false))
            $created = $true
        } catch {
            if ($Required -or -not (Test-SharingFailure $_.Exception)) { throw }
            Log ('Предупреждение: временно недоступен служебный статус: ' + $_.Exception.Message)
            return
        }
        foreach ($delay in @(0,200,500,1000,2000,5000)) {
            if ($delay) { Start-Sleep -Milliseconds $delay }
            try {
                if ([System.IO.File]::Exists($statePath)) {
                    [System.IO.File]::Replace($tempPath, $statePath, ($statePath + '.previous'))
                } else {
                    [System.IO.File]::Move($tempPath, $statePath)
                }
                return
            } catch {
                if (-not (Test-SharingFailure $_.Exception)) { throw }
                if ($delay -eq 5000) {
                    if ($Required) { throw }
                    Log ('Предупреждение: мониторинг использует предыдущий снимок состояния: ' + $_.Exception.Message)
                    return
                }
            }
        }
    } finally {
        if ($created -and [System.IO.File]::Exists($tempPath)) {
            try { [System.IO.File]::Delete($tempPath) }
            catch {
                if (-not (Test-SharingFailure $_.Exception)) { throw }
                Log ('Предупреждение: не удален собственный временный статус: ' + $tempPath)
            }
        }
    }
}

function Query-Json([string] $Sql) {
    # All callers issue read-only diagnostics. Retry the read, never a write.
    $failure = ''
    foreach ($delay in @(0,2,5,10,30)) {
        if ($delay) {
            Log ('Повтор диагностического чтения PostgreSQL через ' + $delay + ' с.')
            Start-Sleep -Seconds $delay
        }
        try {
            $result = & docker exec -e 'PGOPTIONS=-c statement_timeout=15000 -c lock_timeout=3000 -c default_transaction_read_only=on' workmind-postgres psql -X -q -t -A -v ON_ERROR_STOP=1 -U workmind -d workmind -c $Sql | Out-String
            if ($LASTEXITCODE -ne 0) { throw ('psql exit ' + $LASTEXITCODE) }
            $value = $result | ConvertFrom-Json
            if ($null -eq $value) { throw 'Пустой диагностический результат.' }
            return $value
        } catch {
            $failure = $_.Exception.Message
        }
    }
    throw ('Ошибка диагностического запроса PostgreSQL: ' + $failure)
}

function Read-Queue {
    $sql = @'
SELECT json_build_object(
    'total', count(*),
    'completed', count(*) FILTER (WHERE status='completed'),
    'pending', count(*) FILTER (WHERE status='pending'),
    'ready', count(*) FILTER (WHERE status='pending' AND available_at<=now()),
    'processing', count(*) FILTER (WHERE status='processing'),
    'error', count(*) FILTER (WHERE status='error'),
    'other', count(*) FILTER (WHERE status IS NULL OR status NOT IN ('completed','pending','processing','error'))
)
FROM processing_jobs
WHERE job_type='index_attachment' AND source_type='attachment';
'@
    Query-Json $sql
}

function Assert-Queue($Queue) {
    if ($Queue.processing -ne 0 -or $Queue.error -ne 0 -or $Queue.other -ne 0) {
        throw ('Очередь требует проверки: ' + ($Queue | ConvertTo-Json -Compress))
    }
}

function Read-AttachmentStates {
    Query-Json "SELECT COALESCE(json_object_agg(status,n),'{}'::json) FROM (SELECT processing_status AS status,count(*) AS n FROM attachments GROUP BY processing_status) q;"
}

function Assert-Idle {
    if (Test-Path -LiteralPath (Join-Path $cfg.run 'attachment-recovery-in-progress.json')) {
        throw 'Обнаружена незавершенная процедура восстановления вложений. Требуется проверка.'
    }
    $writers = @(Get-CimInstance Win32_Process | Where-Object {
        $_.ProcessId -ne $PID -and $_.CommandLine -match 'workmind-(history-import|attachments-worker|attachments-backfill|worker|outlook|sync-now|documents-import|documents-reprocess|knowledge-import|knowledge-extract-now)\.exe|apps\.(history_importer\.(main|inventory)|attachment_processor\.(main|backfill|recover_claimed|parser_host|benchmark_[a-z_]+)|processing_worker\.main|outlook_collector\.main|sync_runner\.main|document_ingestion\.(main|reprocess)|knowledge_extraction_cli\.worker)|_backup_engine\.py|run_mail_first\.ps1'
    })
    if ($writers.Count -gt 0) {
        $writers | Select-Object ProcessId, Name | Out-Host
        throw 'Обнаружены другие процессы записи WorkMind.'
    }
}

function Read-Space {
    $d = Get-PSDrive -Name $DataDrive -ErrorAction Stop
    $c = Get-PSDrive -Name $systemDrive -ErrorAction Stop
    [pscustomobject]@{
        data_gib = [math]::Round($d.Free / 1GB, 2)
        system_gib = [math]::Round($c.Free / 1GB, 2)
        ok = ($d.Free -ge ($MinFreeDataGB * 1GB) -and $c.Free -ge ($MinFreeSystemGB * 1GB))
    }
}

function Assert-Space {
    $space = Read-Space
    if (-not $space.ok) {
        throw ('Недостаточно места: ' + ($space | ConvertTo-Json -Compress))
    }
}

function Read-Embedding {
    Invoke-RestMethod -Uri ($cfg.embed_url.TrimEnd('/') + '/health') -TimeoutSec 10
}

function Test-TransientHttp([System.Exception] $Exception) {
    $current = $Exception
    while ($null -ne $current) {
        if ($current -is [System.Net.WebException]) {
            if ($null -ne $current.Response) {
                return ([int]$current.Response.StatusCode -in @(408,429,502,503,504))
            }
            return ([string]$current.Status -in @('ConnectFailure','Timeout','ConnectionClosed',
                'ReceiveFailure','SendFailure','KeepAliveFailure','NameResolutionFailure'))
        }
        if ($current -is [System.TimeoutException]) { return $true }
        $current = $current.InnerException
    }
    return $false
}

function Assert-Embedding {
    if (-not $cfg.embed_enabled) { throw 'Сервис эмбеддингов выключен.' }
    foreach ($delay in @(0,5,15,30,60,120)) {
        if ($delay) {
            Log ('Ожидание готовности сервиса эмбеддингов: ' + $delay + ' с.')
            Start-Sleep -Seconds $delay
        }
        try { $health = Read-Embedding }
        catch {
            if (-not (Test-TransientHttp $_.Exception) -or $delay -eq 120) { throw }
            continue
        }
        if ($health.status -eq 'ready') {
            if ($health.model -ne $cfg.model -or $health.dimension -le 0) {
                throw 'Сервис эмбеддингов вернул другую модель или размерность.'
            }
            if ($null -ne $health.result_cache) {
                if ($health.result_cache.max_bytes -le 0) { throw 'Кеш модели выключен.' }
                return
            }
        } elseif ($health.status -notin @('starting','loading')) {
            throw ('Неожиданное состояние сервиса эмбеддингов: ' + $health.status)
        }
    }
    throw 'Сервис эмбеддингов не готов после ограниченного ожидания.'
}

# Own the original process handle throughout execution. Do not refresh
# a Process returned by Start-Process after termination: on PS 5.1 its
# ExitCode can be null when the process has already disappeared.
function Invoke-Child {
    param(
        [Parameter(Mandatory=$true)] [string] $Arguments,
        [Parameter(Mandatory=$true)] [string] $StdoutPath,
        [Parameter(Mandatory=$true)] [string] $StderrPath,
        [switch] $TrackPass
    )
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $python
    $info.Arguments = $Arguments
    $info.WorkingDirectory = $ProjectRoot
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $info
    $stdout = $null
    $stderr = $null
    $started = $false
    $monitorFailure = $null
    try {
        $stdout = [System.IO.File]::Open($StdoutPath, 'CreateNew', 'Write', 'Read')
        $stderr = [System.IO.File]::Open($StderrPath, 'CreateNew', 'Write', 'Read')
        $started = $proc.Start()
        if (-not $started) { throw 'Не удалось запустить процесс Python.' }
        # The Process owns this handle; keep it open until ExitCode is read.
        $null = $proc.Handle
        # Drain both pipes concurrently. Copy bytes to preserve UTF-8 logs.
        $outTask = $proc.StandardOutput.BaseStream.CopyToAsync($stdout)
        $errTask = $proc.StandardError.BaseStream.CopyToAsync($stderr)
        if ($TrackPass) {
            $state.worker_pid = $proc.Id
            try { Save-State } catch { $monitorFailure = $_.Exception.Message }
        }
        while (-not $proc.WaitForExit(10000)) {
            if ($TrackPass -and -not $monitorFailure) {
                try {
                    $space = Read-Space
                    if (-not $space.ok -and -not (Test-Path -LiteralPath $stopPath)) {
                        New-Item -ItemType File -Path $stopPath -Force | Out-Null
                        Log 'Запрошена пауза: свободное место ниже порога.'
                    }
                } catch {
                    # Never abort a running writer because monitoring failed.
                    # Fail closed after it finishes.
                    $monitorFailure = $_.Exception.Message
                }
            }
        }
        $proc.WaitForExit()
        $exitCode = $proc.ExitCode
        if ($null -eq $exitCode) { throw 'Не удалось получить код завершения Python.' }
        # PS 5.1 can expose Task<VoidTaskResult> results on the success stream.
        # Suppress them explicitly: this function returns exactly one exit code.
        [void]$outTask.GetAwaiter().GetResult()
        [void]$errTask.GetAwaiter().GetResult()
        if ($monitorFailure) { throw ('Сбой мониторинга в завершившемся проходе: ' + $monitorFailure) }
        return [int]$exitCode
    } finally {
        # The runner must not kill the worker or release its mutex while
        # an already started database writer is still running.
        if ($started) { $proc.WaitForExit() }
        if ($stdout) { $stdout.Dispose() }
        if ($stderr) { $stderr.Dispose() }
        $proc.Dispose()
    }
}

function Probe-Child {
    $probeDir = Join-Path ([System.IO.Path]::GetTempPath()) ('workmind-exit-probe-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $probeDir | Out-Null
    foreach ($expected in @(0,2,7)) {
        $outFile = Join-Path $probeDir ("$expected.stdout.log")
        $errFile = Join-Path $probeDir ("$expected.stderr.log")
        $argsLine = '-u -c "import sys; print(''stdout-ok''); print(''stderr-ok'', file=sys.stderr); sys.exit(' + $expected + ')"'
        $actual = @(Invoke-Child -Arguments $argsLine -StdoutPath $outFile -StderrPath $errFile)
        if ($actual.Count -ne 1 -or $actual[0] -isnot [int] -or $actual[0] -ne $expected -or
            (Get-Content -LiteralPath $outFile -Raw).Trim() -ne 'stdout-ok' -or
            (Get-Content -LiteralPath $errFile -Raw).Trim() -ne 'stderr-ok') {
            throw ('Проверка запуска процесса не пройдена: ожидался код ' + $expected + ', получен ' + $actual)
        }
        Write-Host ('Проверка процесса: код ' + $actual + ', stdout/stderr OK.')
    }
    Write-Host ('PROCESS PROBE: PASS; logs=' + $probeDir)
}

function Check-Index {
    $output = & (Join-Path $exeDir 'workmind-index-admin.exe') check | Out-String
    if ($LASTEXITCODE -ne 0) { throw ('Проверка индекса не пройдена: ' + $output) }
    $result = $output | ConvertFrom-Json
    if (-not $result.ok -or $result.count_delta -ne 0) { throw 'Нарушена согласованность индекса.' }
    Log ('Индекс: ' + $result.database_indexed_chunks + ' векторов, расхождение 0.')
    if (@($result.read_retries).Count -gt 0) { Log ('Восстановленные чтения Qdrant: ' + @($result.read_retries).Count) }
}

function Format-Duration([double] $Seconds) {
    $span = [TimeSpan]::FromSeconds([math]::Max(0,$Seconds))
    '{0} д. {1:00}:{2:00}:{3:00}' -f [math]::Floor($span.TotalDays),$span.Hours,$span.Minutes,$span.Seconds
}

function Watch-Session {
    while ($true) {
        try {
            $queue = Read-Queue
            $space = Read-Space
            $session = $null
            if (Test-Path -LiteralPath $statePath -PathType Leaf) {
                $session = Read-Json $statePath
            }
            $active = $false
            if ($session -and $session.status -eq 'RUNNING') {
                $owner = Get-CimInstance Win32_Process -Filter ('ProcessId=' + [int]$session.runner_pid)
                $active = ($null -ne $owner -and $owner.CommandLine -match 'run_attachments_only\.ps1')
            }
            Clear-Host
            Write-Host '=== WORKMIND: ОБРАБОТКА ВЛОЖЕНИЙ ==='
            Write-Host (Get-Date -Format 'dd.MM.yyyy HH:mm:ss')
            Write-Host ('Всего заданий очереди:            {0:N0}' -f $queue.total)
            Write-Host ('Завершено заданий:                 {0:N0}' -f $queue.completed)
            Write-Host ('Ожидают:                           {0:N0}' -f $queue.pending)
            Write-Host ('В обработке:                       {0:N0}' -f $queue.processing)
            Write-Host ('Ошибочные задания:                 {0:N0}' -f $queue.error)
            Write-Host ('Другие статусы:                    {0:N0}' -f $queue.other)
            if ($queue.total -gt 0) {
                Write-Host ('Прогресс очереди:                  {0:N2}%' -f (100.0*$queue.completed/$queue.total))
            }
            Write-Host 'Завершенное задание не обязательно означает индексирование текста.'
            try {
                $attachmentStates = Read-AttachmentStates
                Write-Host ('Поврежденные вложения без индекса: {0:N0}' -f [long]$attachmentStates.corrupt)
                Write-Host ('Отложено для повторной обработки:   {0:N0}' -f [long]$attachmentStates.deferred)
            } catch {
                Write-Host 'Сводка состояний вложений временно недоступна.'
            }
            if ($session) {
                $statusNames = @{
                    RUNNING='работает'; PAUSED='приостановлено';
                    FAILED='требуется проверка'; QUEUE_DRAINED='очередь завершена, требуется итоговая приемка'
                }
                $label = $statusNames[[string]$session.status]
                if (-not $label) { $label = [string]$session.status }
                if ($session.status -eq 'RUNNING' -and -not $active) {
                    $label = 'нет управляющего процесса, сохраненный статус устарел'
                }
                Write-Host ''
                Write-Host ('Сеанс: ' + $label)
                Write-Host ('Проход: ' + $session.pass)
                if ($null -ne $session.monitoring_warnings) {
                    Write-Host ('Предупреждения мониторинга (завершенные проходы): ' + $session.monitoring_warnings)
                }
                $advanced = [long]$queue.completed - [long]$session.baseline_completed
                if ($advanced -ge 0 -and $queue.total -eq $session.baseline_total) {
                    Write-Host ('Завершено за этот сеанс:           {0:N0}' -f $advanced)
                    $elapsed = ([DateTimeOffset]::UtcNow - [DateTimeOffset]::Parse($session.started_utc)).TotalSeconds
                    if ($active -and $elapsed -ge 900 -and $advanced -ge 200) {
                        $remaining = $queue.pending + $queue.processing
                        $rate = $advanced / $elapsed
                        Write-Host ('Средняя скорость:                 {0:N2} влож./мин.' -f ($rate*60))
                        Write-Host ('Осталось по средней скорости:     ' + (Format-Duration ($remaining/$rate)))
                    } elseif ($active) {
                        Write-Host 'Оценка срока: накапливается статистика (15 минут и 200 заданий).'
                    }
                } else {
                    Write-Host 'Состав очереди изменился; оценка срока недоступна.'
                }
                if ($active -and $session.pass_started_utc -and (Test-Path -LiteralPath $cfg.worker_status)) {
                    $worker = Read-Json $cfg.worker_status
                    if ($worker.started_at -and
                        [DateTimeOffset]::Parse($worker.started_at) -ge [DateTimeOffset]::Parse($session.pass_started_utc).AddSeconds(-1)) {
                        Write-Host ('Текущий проход: завершено ' + $worker.totals.completed + ', чанков ' + $worker.totals.chunks + ', ошибок ' + $worker.totals.failed)
                        Write-Host ('Последний пакет: ' + ([DateTimeOffset]::Parse($worker.updated_at).LocalDateTime.ToString('dd.MM.yyyy HH:mm:ss')))
                    }
                }
                if ($session.message) { Write-Host ('Сообщение: ' + $session.message) }
                Write-Host ('Журнал: ' + $session.logs)
            }
            try {
                $health = Read-Embedding
                $cache = $health.result_cache
                if ($null -ne $cache -and $cache.requested_texts -gt 0) {
                    Write-Host ''
                    Write-Host ('Кеш модели за время работы сервиса: {0:N2}% повторов' -f (100.0*$cache.reused_texts/$cache.requested_texts))
                    Write-Host ('Вычислено: {0:N0}; повторно использовано: {1:N0}; вытеснено: {2:N0}' -f $cache.computed_texts,$cache.reused_texts,$cache.evictions)
                    Write-Host ('Оценка RAM кеша: {0:N1} / {1:N0} МиБ' -f ($cache.estimated_bytes/1MB),($cache.max_bytes/1MB))
                } else {
                    Write-Host 'Кеш: статистика временно недоступна.'
                }
            } catch {
                Write-Host 'Сервис эмбеддингов: не удалось прочитать статистику.'
            }
            Write-Host ''
            Write-Host ('Свободно на {0}: {1:N2} ГиБ; на {2}: {3:N2} ГиБ' -f $DataDrive,$space.data_gib,$systemDrive,$space.system_gib)
            if (Test-Path -LiteralPath $stopPath) { Write-Host 'Запрошена остановка после текущего прохода.' }
        } catch {
            Write-Host ('Не удалось обновить мониторинг: ' + $_.Exception.Message) -ForegroundColor Yellow
        }
        Start-Sleep -Seconds $RefreshSeconds
    }
}

if ($Mode -eq 'Probe') {
    Probe-Child
    return
}

if ($Mode -eq 'Watch') {
    Watch-Session
    return
}
if ($Mode -eq 'Stop') {
    if (-not (Test-Path -LiteralPath $statePath -PathType Leaf)) { throw 'Нет состояния управляющего процесса.' }
    $session = Read-Json $statePath
    $owner = Get-CimInstance Win32_Process -Filter ('ProcessId=' + [int]$session.runner_pid)
    if ($session.status -ne 'RUNNING' -or -not $owner -or $owner.CommandLine -notmatch 'run_attachments_only\.ps1') {
        throw 'Нет активного управляющего процесса.'
    }
    New-Item -ItemType File -Path $stopPath -Force | Out-Null
    Write-Host 'Остановка запрошена. Текущий проход завершится штатно.'
    return
}

$mutex = New-Object System.Threading.Mutex($false, 'Local\WorkMindHistoryAutoRunner')
$locked = $false
try {
    try { $locked = $mutex.WaitOne(0) }
    catch [System.Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw 'Другой управляющий процесс уже запущен.' }
    Assert-Idle

    # Resolve junctions and verify actual destinations before any write.
    foreach ($name in @('home','run','logs','text')) {
        $actual = [string]$cfg.$name
        Write-Host ($name + ': ' + $actual)
        if (-not $actual.StartsWith(($DataDrive + ':\'), [System.StringComparison]::OrdinalIgnoreCase)) {
            throw ('Каталог ' + $name + ' находится не на ожидаемом диске ' + $DataDrive + ':')
        }
    }

    if (-not $VerifiedBackupPath) { throw 'Укажите путь уже проверенной полной резервной копии.' }
    $backup = (Resolve-Path -LiteralPath $VerifiedBackupPath).Path
    $manifest = Read-Json (Join-Path $backup 'manifest.json')
    if ($manifest.qdrant.status -ne 'ok' -or -not $manifest.qdrant.snapshot_file -or
        -not $manifest.qdrant.snapshot_sha256 -or -not $manifest.postgres.dump_file -or
        -not (Test-Path -LiteralPath (Join-Path $backup $manifest.postgres.dump_file) -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $backup 'cas\objects') -PathType Container)) {
        throw 'Манифест не подтверждает наличие всех компонентов полной копии.'
    }
    $snapshot = Get-Item -LiteralPath (Join-Path $backup $manifest.qdrant.snapshot_file)
    if ($snapshot.Length -ne [long]$manifest.qdrant.snapshot_size) { throw 'Размер резервного снимка Qdrant не совпадает.' }

    Assert-Space
    Assert-Embedding
    $queue = Read-Queue
    Assert-Queue $queue
    Check-Index
    Probe-Child
    if (Test-Path -LiteralPath $stopPath) {
        if (-not $Resume) { throw 'Есть запрос остановки. Для осознанного продолжения укажите -Resume.' }
        Remove-Item -LiteralPath $stopPath
    }
    $sessionDir = Join-Path $cfg.logs ('attachments-only-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + $PID)
    New-Item -ItemType Directory -Path $sessionDir | Out-Null
    $summaryPath = Join-Path $sessionDir 'summary.log'
    $state = [ordered]@{
        version=1; status='RUNNING'; runner_pid=$PID; worker_pid=$null;
        started_utc=[DateTimeOffset]::UtcNow.ToString('o'); updated_utc=$null;
        baseline_total=[long]$queue.total; baseline_completed=[long]$queue.completed;
        pass=0; pass_started_utc=$null; logs=$sessionDir; message=''; monitoring_warnings=0; deferred=0;
    }
    Save-State -Required
    Log ('Начата обработка вложений. Ожидают: ' + $queue.pending)
    $lastCheck = [long]$queue.completed
    while ($queue.pending -gt 0) {
        if (Test-Path -LiteralPath $stopPath) { break }
        Assert-Idle
        Assert-Space
        Assert-Embedding
        if ($queue.ready -eq 0) { throw 'Остались только задания, отложенные на будущее.' }
        $before = $queue
        $state.pass = [int]$state.pass + 1
        $passStarted = [DateTimeOffset]::UtcNow
        $state.pass_started_utc = $passStarted.ToString('o')
        $state.worker_pid = $null
        Save-State
        $label = 'pass-' + $state.pass
        Log ('Проход ' + $state.pass + ', осталось ' + $queue.pending)
        $passReport = Join-Path $sessionDir ($label + '.result.json')
        $argsLine = '-u -m apps.attachment_processor.main --batch-size ' + $BatchSize + ' --until-empty --max-batches ' + $BatchesPerPass + ' --parser-timeout-seconds ' + $ParserTimeoutSeconds + ' --pass-report-file "' + $passReport + '"'
        $childResult = @(Invoke-Child -Arguments $argsLine -StdoutPath (Join-Path $sessionDir ($label + '.stdout.log')) -StderrPath (Join-Path $sessionDir ($label + '.stderr.log')) -TrackPass)
        $state.worker_pid = $null
        if ($childResult.Count -ne 1 -or $childResult[0] -isnot [int]) {
            throw 'Нарушен контракт запуска: ожидался единственный целочисленный код завершения.'
        }
        $exitCode = $childResult[0]
        Log ('Код завершения Python: ' + $exitCode)
        if ($exitCode -notin @(0,2)) { throw ('Аварийный код обработчика: ' + $exitCode) }

        # The live monitor is never an authoritative completion receipt.
        $worker = Read-Json $passReport
        if ($null -eq $worker.exit_code -or [int]$worker.exit_code -ne $exitCode -or -not $worker.started_at -or [DateTimeOffset]::Parse($worker.started_at) -lt $passStarted.AddSeconds(-1) -or
            ($exitCode -eq 2 -and $worker.totals.batches -ne $BatchesPerPass) -or
            ($exitCode -eq 0 -and $worker.last_batch.claimed -ne 0)) {
            throw 'Статус обработчика устарел или не соответствует текущему проходу.'
        }
        $queue = Read-Queue
        Assert-Queue $queue
        $advanced = [long]$queue.completed - [long]$before.completed
        if ($worker.totals.failed -ne 0 -or $queue.total -ne $before.total -or
            $null -eq $worker.totals.completed -or $null -eq $worker.totals.failed -or
            $null -eq $worker.totals.claimed -or $null -eq $worker.remaining_jobs -or
            $null -eq $worker.monitoring_warnings -or
            $worker.monitoring_warnings -lt 0 -or $worker.monitoring_warnings -gt $worker.totals.batches -or
            $worker.totals.claimed -ne $worker.totals.completed -or
            $advanced -ne [long]$worker.totals.completed -or
            $queue.pending -ne [long]$worker.remaining_jobs -or
            ($before.pending - $queue.pending) -ne $advanced -or
            ($advanced -le 0 -and $queue.pending -gt 0)) {
            throw 'Ошибки или несогласованный прогресс прохода. Автоматический повтор не выполняется.'
        }
        if ($worker.monitoring_warnings -gt 0) {
            $state.monitoring_warnings = [long]$state.monitoring_warnings + [long]$worker.monitoring_warnings
            Log ('Предупреждения мониторинга за проход: ' + $worker.monitoring_warnings)
            Check-Index
            $lastCheck = [long]$queue.completed
        }
        if ($null -ne $worker.totals.deferred) {
            $state.deferred = [long]$state.deferred + [long]$worker.totals.deferred
        }
        Log ('Завершено за проход: ' + $advanced + ', чанков: ' + $worker.totals.chunks + ', отложено: ' + [long]$worker.totals.deferred + ', осталось: ' + $queue.pending)
        Save-State
        if (($queue.completed - $lastCheck) -ge $IndexCheckEvery) {
            Check-Index
            $lastCheck = [long]$queue.completed
        }
    }

    Check-Index
    $queue = Read-Queue
    Assert-Queue $queue
    if ($queue.pending -eq 0) {
        $state.status = 'QUEUE_DRAINED'
        $state.message = 'Основная очередь заданий пуста. Необходимо разобрать отложенные и поврежденные вложения, проверить поиск и выполнить итоговое резервное копирование.'
        Log ('Статусы вложений: ' + ((Read-AttachmentStates) | ConvertTo-Json -Compress))
    } else {
        $state.status = 'PAUSED'
        $state.message = 'Штатная пауза. Для продолжения после проверки укажите -Resume.'
    }
    Save-State
    Log $state.message
} catch {
    if ($state) {
        $state.status = 'FAILED'
        $state.message = $_.Exception.Message
        try { Save-State } catch { Write-Warning $_.Exception.Message }
    }
    Log ('Остановка: ' + $_.Exception.Message)
    throw
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
