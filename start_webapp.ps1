$ErrorActionPreference = "Stop"

$projectDir = $PSScriptRoot
$port = if ($env:STOCKNEWS_PORT) { [int]$env:STOCKNEWS_PORT } else { 8688 }
$baseUrl = "http://127.0.0.1:$port"
$healthUrl = "$baseUrl/api/health"
$pidFile = Join-Path $projectDir "webapp.pid"
$stdoutLog = Join-Path $projectDir "webapp.current.stdout.log"
$stderrLog = Join-Path $projectDir "webapp.current.stderr.log"
$webappFile = Join-Path $projectDir "webapp.py"

function Confirm-StockNewsFeed {
    try {
        $snapshot = Invoke-RestMethod -Uri "$baseUrl/api/watchlist" -TimeoutSec 18
    } catch {
        throw "StockNews HTTP is up but quotes failed. Check network access and $stderrLog. $_"
    }
    if (!$snapshot.items.Count -or ($snapshot.live_session -and !$snapshot.current_n)) {
        throw "No usable watchlist quotes at $baseUrl. Check feed timestamps and network access."
    }
}

$health = $null
try {
    $health = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 2
}
catch {
    # Not running; continue with startup.
}
if ($health.ok) {
    Confirm-StockNewsFeed
    Write-Host "webapp is already running (PID $($health.pid)): $baseUrl"
    exit 0
}

$python = Get-Command python -ErrorAction Stop
Push-Location -LiteralPath $projectDir
try {
    # Check outbound access before occupying the port. Previous close is OK out of session.
    & $python.Source -X utf8 -c "import webapp as w, sys; sys.exit(0 if w.realtime_quotes([w.MARKET_INDEX, '300475']) else 1)"
    if ($LASTEXITCODE -ne 0) {
        throw "Quote preflight failed. Start StockNews with network access. No server started."
    }
} finally {
    Pop-Location
}
$process = Start-Process `
    -FilePath $python.Source `
    -ArgumentList @("-X", "utf8", "-u", ('"' + $webappFile + '"')) `
    -WorkingDirectory $projectDir `
    -RedirectStandardOutput $stdoutLog `
    -RedirectStandardError $stderrLog `
    -WindowStyle Hidden `
    -PassThru

for ($attempt = 0; $attempt -lt 20; $attempt++) {
    Start-Sleep -Milliseconds 500
    if ($process.HasExited) {
        throw "webapp failed with exit code $($process.ExitCode). See $stderrLog"
    }
    try {
        $health = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 2
    }
    catch {
        continue
    }
    if ($health.ok) {
        $health.pid | Set-Content -LiteralPath $pidFile -Encoding ascii
        Confirm-StockNewsFeed
        Write-Host "webapp started (PID $($health.pid)): $baseUrl"
        Write-Host "Logs: $stdoutLog / $stderrLog"
        exit 0
    }
}

throw "webapp startup timed out. See $stderrLog"
