# LTFS Survey Agent - Windows launcher (single terminal, PowerShell 5.1+)
# Usage:
#   .\start.ps1
#   .\start.ps1 -Tunnel

param(
    [switch]$Tunnel
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot
$env:PYTHONUNBUFFERED = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"
$LogDir = Join-Path $ProjectRoot ".logs"

Write-Host "============================================" -ForegroundColor Cyan
Write-Host "  LTFS Survey Agent - Full Stack Launcher   " -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan

if (-not (Test-Path "$ProjectRoot\.env")) {
    Write-Host "ERROR: .env file not found. Copy .env.sample to .env and fill in values." -ForegroundColor Red
    exit 1
}

function Resolve-Python {
    $candidates = @(
        "$ProjectRoot\.venv\Scripts\python.exe",
        "$ProjectRoot\venv\Scripts\python.exe",
        (Join-Path (Split-Path $ProjectRoot -Parent) ".venv\Scripts\python.exe")
    )
    if ($env:VIRTUAL_ENV) {
        $fromEnv = Join-Path $env:VIRTUAL_ENV "Scripts\python.exe"
        $candidates = @($fromEnv) + $candidates
    }
    foreach ($path in $candidates) {
        if ($path -and (Test-Path $path)) {
            return (Resolve-Path $path).Path
        }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "python not found. Create a venv and install requirements.txt first."
}

function Invoke-Npm {
    param([string[]]$NpmArgs)
    $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if (-not $npm) { $npm = Get-Command npm -ErrorAction Stop }
    & $npm.Source @NpmArgs
    if ($LASTEXITCODE -ne 0) {
        throw "npm $($NpmArgs -join ' ') failed (exit $LASTEXITCODE)."
    }
}

function Start-LoggedProcess {
    param(
        [string]$Name,
        [string]$Label,
        [string]$Python,
        [string[]]$PyArguments
    )
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
    $outLog = Join-Path $LogDir "$Name.out.log"
    $errLog = Join-Path $LogDir "$Name.err.log"
    if (Test-Path $outLog) { Remove-Item $outLog -Force }
    if (Test-Path $errLog) { Remove-Item $errLog -Force }

    $argString = ($PyArguments | ForEach-Object {
        if ($_ -match '\s') { "`"$_`"" } else { $_ }
    }) -join " "

    $proc = Start-Process -FilePath $Python `
        -ArgumentList $PyArguments `
        -WorkingDirectory $ProjectRoot `
        -PassThru -NoNewWindow `
        -RedirectStandardOutput $outLog `
        -RedirectStandardError $errLog

    return [PSCustomObject]@{
        Name   = $Name
        Label  = $Label
        Proc   = $proc
        OutLog = $outLog
        ErrLog = $errLog
        OutPos = 0
        ErrPos = 0
    }
}

function Write-NewLogLines {
    param($Service)
    foreach ($pair in @(
        @{ Path = $Service.OutLog; Pos = "OutPos" },
        @{ Path = $Service.ErrLog; Pos = "ErrPos" }
    )) {
        $path = $pair.Path
        if (-not (Test-Path $path)) { continue }
        $content = Get-Content -Path $path -Raw -ErrorAction SilentlyContinue
        if (-not $content) { continue }
        $pos = $Service.($pair.Pos)
        if ($content.Length -le $pos) { continue }
        $newText = $content.Substring($pos)
        $Service.($pair.Pos) = $content.Length
        foreach ($line in ($newText -split "`r?`n")) {
            if ($line.Trim()) {
                Write-Host "[$($Service.Label)] $line"
            }
        }
    }
}

function Stop-AllServices {
    param(
        [array]$Services,
        [System.Diagnostics.Process]$TunnelProc
    )
    Write-Host "`nShutting down all services..." -ForegroundColor Yellow
    foreach ($svc in $Services) {
        if (-not $svc) { continue }
        $proc = $svc.Proc
        if ($proc -and -not $proc.HasExited) {
            cmd /c "taskkill /PID $($proc.Id) /T /F >nul 2>nul"
        }
    }
    if ($TunnelProc -and -not $TunnelProc.HasExited) {
        Stop-Process -Id $TunnelProc.Id -Force -ErrorAction SilentlyContinue
    }
    Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Write-Host "All services stopped." -ForegroundColor Green
}

function Get-PortOwnerPid {
    param([int]$ListenPort)
    $line = netstat -ano | Select-String ":\s*$ListenPort\s+.*LISTENING" | Select-Object -First 1
    if (-not $line) { return 0 }
    $parts = ($line -replace '\s+', ' ').ToString().Trim().Split(' ')
    return [int]$parts[-1]
}

function Stop-StaleServices {
    param([int]$Port)
    Write-Host "`nChecking for stale processes on port $Port..." -ForegroundColor DarkGray
    $owner = Get-PortOwnerPid -ListenPort $Port
    if ($owner -gt 0) {
        Write-Host "Stopping old process on port $Port (PID $owner)..." -ForegroundColor Yellow
        cmd /c "taskkill /PID $owner /T /F >nul 2>nul"
        Start-Sleep -Seconds 1
    }
    Get-Process cloudflared -ErrorAction SilentlyContinue | ForEach-Object {
        Write-Host "Stopping old cloudflared (PID $($_.Id))..." -ForegroundColor Yellow
        Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 500
}

function Test-PortListening {
    param([int]$ListenPort)
    return (Get-PortOwnerPid -ListenPort $ListenPort) -gt 0
}

function Test-ApiHealthy {
    param([int]$ListenPort)
    try {
        $r = Invoke-WebRequest -Uri "http://localhost:$ListenPort/health" -TimeoutSec 3 -UseBasicParsing
        return $r.StatusCode -eq 200
    } catch {
        return $false
    }
}

function Resolve-Cloudflared {
    $candidates = @(
        "C:\Program Files (x86)\cloudflared\cloudflared.exe",
        "C:\Program Files\cloudflared\cloudflared.exe"
    )
    foreach ($path in $candidates) {
        if (Test-Path $path) { return $path }
    }
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Get-TunnelUrlFromLog {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return $null }
    $match = Select-String -Path $Path -Pattern 'https://[a-z0-9-]+\.trycloudflare\.com' -AllMatches | Select-Object -Last 1
    if ($match) { return $match.Matches[0].Value }
    return $null
}

$services = @()
$tunnelProc = $null
$tunnelLog = Join-Path $ProjectRoot ".cloudflared-tunnel.log"

try {
    Write-Host "`n[1/4] Building React frontend..." -ForegroundColor Green
    Push-Location "$ProjectRoot\frontend"
    if (-not (Test-Path "node_modules\vite")) {
        Write-Host "Installing frontend dependencies..."
        Invoke-Npm @("install")
    }
    if (Test-Path "build") { Remove-Item -Recurse -Force "build" }
    Invoke-Npm @("run", "build")
    Pop-Location
    Write-Host "Frontend built successfully." -ForegroundColor Green

    Write-Host "`n[2/4] Resolving Python..." -ForegroundColor Green
    $Python = Resolve-Python
    Write-Host "Python: $Python"

    Write-Host "`nDownloading LiveKit plugin assets (turn detector) if missing..." -ForegroundColor Cyan
    & $Python agent/web_rtc_server.py download-files
    if ($LASTEXITCODE -ne 0) { throw "download-files failed (exit $LASTEXITCODE)." }

    $port = 8000
    $portLine = Select-String -Path "$ProjectRoot\.env" -Pattern '^\s*PORT\s*=\s*(\d+)' | Select-Object -First 1
    if ($portLine) { $port = [int]$portLine.Matches[0].Groups[1].Value }

    Stop-StaleServices -Port $port

    Write-Host "`n[3/4] Starting LiveKit Agent..." -ForegroundColor Green
    $agentSvc = Start-LoggedProcess -Name "agent" -Label "AGENT" -Python $Python `
        -PyArguments @("agent/web_rtc_server.py", "dev")
    $services += $agentSvc

    Write-Host "`n[4/4] Starting API Server..." -ForegroundColor Green
    $apiSvc = Start-LoggedProcess -Name "api" -Label "API" -Python $Python `
        -PyArguments @("api/main.py")
    $services += $apiSvc

    Write-Host "`nWaiting for API on port $port (DB migrations may take up to 2 min)..." -ForegroundColor DarkGray
    $readyDeadline = (Get-Date).AddSeconds(120)
    $apiUp = $false
    while ((Get-Date) -lt $readyDeadline) {
        foreach ($svc in $services) { Write-NewLogLines -Service $svc }
        if ($apiSvc.Proc.HasExited) {
            Write-NewLogLines -Service $apiSvc
            throw "API process exited (code $($apiSvc.Proc.ExitCode)). See .logs\api.err.log"
        }
        if ((Test-PortListening -ListenPort $port) -and (Test-ApiHealthy -ListenPort $port)) {
            $apiUp = $true
            break
        }
        Start-Sleep -Milliseconds 500
    }

    if (-not $apiUp) {
        foreach ($svc in $services) { Write-NewLogLines -Service $svc }
        throw "API did not open port $port within 120s. Check .logs\api.err.log (often DB connection)."
    }

    Write-Host "`n============================================" -ForegroundColor Cyan
    Write-Host "  All services running in this terminal!" -ForegroundColor Green
    Write-Host "============================================" -ForegroundColor Cyan
    Write-Host "  Local URL:  http://localhost:$port" -ForegroundColor Green

    if ($Tunnel) {
        $cf = Resolve-Cloudflared
        if (-not $cf) { throw "cloudflared not found. Install: winget install Cloudflare.cloudflared" }
        Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 500
        if (Test-Path $tunnelLog) {
            Remove-Item $tunnelLog -Force -ErrorAction SilentlyContinue
        }
        Write-Host "`nStarting Cloudflare tunnel..." -ForegroundColor Green
        $tunnelProc = Start-Process -FilePath $cf `
            -ArgumentList @("tunnel", "--url", "http://localhost:$port", "--logfile", $tunnelLog) `
            -PassThru -WindowStyle Hidden
        $tunnelUrl = $null
        $tunnelDeadline = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $tunnelDeadline) {
            $tunnelUrl = Get-TunnelUrlFromLog -Path $tunnelLog
            if ($tunnelUrl) { break }
            Start-Sleep -Milliseconds 500
        }
        if ($tunnelUrl) {
            $ws = $tunnelUrl -replace "^https", "wss"
            Write-Host "  Public URL:         $tunnelUrl" -ForegroundColor Green
            Write-Host "  SmartFlo WebSocket:  $ws/smartflo/stream" -ForegroundColor Cyan
            Write-Host "  SmartFlo Webhook:    $tunnelUrl/smartflo/webhook" -ForegroundColor Cyan
        } else {
            Write-Host "  Tunnel started; URL not ready yet. See $tunnelLog" -ForegroundColor Yellow
        }
    }

    Write-Host "`nLogs stream below with [AGENT] / [API] prefixes." -ForegroundColor DarkGray
    Write-Host "Press Ctrl+C to stop all services.`n" -ForegroundColor Yellow

    while ($true) {
        foreach ($svc in $services) {
            Write-NewLogLines -Service $svc
            if ($svc.Name -eq "api" -and $svc.Proc.HasExited) {
                throw "API server stopped (code $($svc.Proc.ExitCode))."
            }
        }
        if (-not (Test-PortListening -ListenPort $port) -or -not (Test-ApiHealthy -ListenPort $port)) {
            throw "API is no longer healthy on port $port."
        }
        Start-Sleep -Milliseconds 400
    }
}
catch [System.Management.Automation.PipelineStoppedException] {
    Write-Host "`nStopped." -ForegroundColor Yellow
}
catch {
    Write-Host "`nERROR: $($_.Exception.Message)" -ForegroundColor Red
}
finally {
    Stop-AllServices -Services $services -TunnelProc $tunnelProc
}
