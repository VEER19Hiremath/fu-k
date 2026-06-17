# Expose local API via Cloudflare quick tunnel (trycloudflare.com).
# Usage:
#   .\tunnel.ps1
#   .\tunnel.ps1 -Port 8001

param(
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$StateFile = Join-Path $ProjectRoot ".cloudflared-tunnel.json"
$LogFile = Join-Path $ProjectRoot ".cloudflared-tunnel.log"

function Show-TunnelInfo {
    param([string]$BaseUrl, [int]$ListenPort)
    $ws = $BaseUrl -replace "^https", "wss"
    Write-Host ""
    Write-Host "============================================" -ForegroundColor Green
    Write-Host "  Cloudflare tunnel active (port $ListenPort)" -ForegroundColor Green
    Write-Host "============================================" -ForegroundColor Green
    Write-Host "  Public URL:         $BaseUrl"
    Write-Host "  SmartFlo WebSocket:  $ws/smartflo/stream" -ForegroundColor Cyan
    Write-Host "  SmartFlo Webhook:    $BaseUrl/smartflo/webhook" -ForegroundColor Cyan
    Write-Host ""
    Write-Host "  Paste into SmartFlo dashboard:" -ForegroundColor Yellow
    Write-Host "    WebSocket URL -> $ws/smartflo/stream"
    Write-Host "    Webhook URL   -> $BaseUrl/smartflo/webhook"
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
    throw "cloudflared not found. Install: winget install Cloudflare.cloudflared"
}

function Get-TunnelUrlFromLog {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return $null }
    $match = Select-String -Path $Path -Pattern 'https://[a-z0-9-]+\.trycloudflare\.com' -AllMatches |
        Select-Object -Last 1
    if ($match) { return $match.Matches[0].Value }
    return $null
}

function Test-ProcessAlive {
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return $false }
    return $null -ne (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)
}

if ($Port -le 0) {
    $Port = 8000
    $envFile = Join-Path $ProjectRoot ".env"
    if (Test-Path $envFile) {
        $portLine = Select-String -Path $envFile -Pattern '^\s*PORT\s*=\s*(\d+)' | Select-Object -First 1
        if ($portLine) { $Port = [int]$portLine.Matches[0].Groups[1].Value }
    }
}

$cloudflared = Resolve-Cloudflared

# Reuse existing tunnel if still running.
if (Test-Path $StateFile) {
    try {
        $state = Get-Content $StateFile -Raw | ConvertFrom-Json
        if ($state.port -eq $Port -and (Test-ProcessAlive -ProcessId $state.pid)) {
            $url = $state.url
            if (-not $url) { $url = Get-TunnelUrlFromLog -Path $LogFile }
            if ($url) {
                Show-TunnelInfo -BaseUrl $url -ListenPort $Port
                Write-Host "`nTunnel already running (PID $($state.pid))." -ForegroundColor DarkGray
                Write-Host "Stop: taskkill /PID $($state.pid) /F" -ForegroundColor DarkGray
                exit 0
            }
        }
    } catch {
        # stale state file
    }
}

# Stop orphaned cloudflared from a previous run of this script.
if (Test-Path $StateFile) {
    try {
        $old = Get-Content $StateFile -Raw | ConvertFrom-Json
        if (Test-ProcessAlive -ProcessId $old.pid) {
            Stop-Process -Id $old.pid -Force -ErrorAction SilentlyContinue
        }
    } catch { }
}

if (Test-Path $LogFile) { Remove-Item $LogFile -Force }

Write-Host "Starting Cloudflare tunnel -> http://localhost:$Port ..." -ForegroundColor Cyan
$proc = Start-Process -FilePath $cloudflared `
    -ArgumentList @("tunnel", "--url", "http://localhost:$Port", "--logfile", $LogFile) `
    -PassThru -WindowStyle Hidden

$deadline = (Get-Date).AddSeconds(30)
$url = $null
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 500
    $url = Get-TunnelUrlFromLog -Path $LogFile
    if ($url) { break }
    if ($proc.HasExited) {
        throw "cloudflared exited early (code $($proc.ExitCode)). See $LogFile"
    }
}

if (-not $url) {
    Write-Host "Tunnel started but URL not ready. Check log: $LogFile" -ForegroundColor Yellow
    exit 1
}

@{
    pid  = $proc.Id
    port = $Port
    url  = $url
    started_at = (Get-Date).ToString("o")
} | ConvertTo-Json | Set-Content $StateFile -Encoding UTF8

Show-TunnelInfo -BaseUrl $url -ListenPort $Port
Write-Host "`nLog file: $LogFile" -ForegroundColor DarkGray
Write-Host "Leave this tunnel running while testing calls." -ForegroundColor DarkGray
Write-Host "Stop: taskkill /PID $($proc.Id) /F" -ForegroundColor DarkGray
