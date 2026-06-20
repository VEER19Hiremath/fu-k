# Open Windows Firewall for LTFS API (port 8001).
# Right-click PowerShell -> Run as administrator, then:
#   Set-ExecutionPolicy -Scope Process Bypass
#   .\open-port-8001.ps1

$RuleName = "LTFS API 8001"
$Port = 8001

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    Write-Host "ERROR: Run this script as Administrator." -ForegroundColor Red
    Write-Host "Right-click PowerShell -> Run as administrator" -ForegroundColor Yellow
    exit 1
}

$existing = netsh advfirewall firewall show rule name="$RuleName" 2>$null
if ($LASTEXITCODE -eq 0) {
    Write-Host "Firewall rule '$RuleName' already exists." -ForegroundColor Green
} else {
    netsh advfirewall firewall add rule name="$RuleName" dir=in action=allow protocol=TCP localport=$Port profile=any
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Failed to add firewall rule." -ForegroundColor Red
        exit 1
    }
    Write-Host "Added inbound firewall rule for TCP port $Port" -ForegroundColor Green
}

# Read PORT from .env if present
$envFile = Join-Path $PSScriptRoot ".env"
if (Test-Path $envFile) {
    $m = Select-String -Path $envFile -Pattern '^\s*PORT\s*=\s*(\d+)' | Select-Object -First 1
    if ($m) { $Port = [int]$m.Matches[0].Groups[1].Value }
}

$localIp = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $_.IPAddress -notlike "127.*" -and $_.PrefixOrigin -ne "WellKnown"
} | Select-Object -First 1).IPAddress

Write-Host ""
Write-Host "API is configured to listen on 0.0.0.0 (all interfaces)." -ForegroundColor Cyan
Write-Host "  Local:   http://localhost:$Port" -ForegroundColor White
if ($localIp) {
    Write-Host "  LAN:     http://${localIp}:$Port" -ForegroundColor White
}
Write-Host ""
Write-Host "For internet access you also need ONE of:" -ForegroundColor Yellow
Write-Host "  - Cloudflare tunnel:  .\start.ps1 -Tunnel  (recommended, no router config)" -ForegroundColor DarkGray
Write-Host "  - Router port-forward: external 8001 -> this PC's LAN IP on port $Port" -ForegroundColor DarkGray
