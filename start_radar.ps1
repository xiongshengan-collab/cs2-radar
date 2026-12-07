param([switch]$Background)

$ErrorActionPreference = 'Stop'
$RadarRoot = $PSScriptRoot
$RadarPython = Join-Path $RadarRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $RadarPython)) {
    throw 'Install the project virtual environment before starting CS2 Radar.'
}

function Start-RadarWeb([string]$RadarAddress, [int]$RadarPort, [string]$RadarLogName) {
    if (Get-NetTCPConnection -LocalAddress $RadarAddress -LocalPort $RadarPort -State Listen -ErrorAction SilentlyContinue) {
        return
    }
    $priorLogin = [Environment]::GetEnvironmentVariable('CS2_RADAR_DESKTOP_LOGIN', 'Process')
    try {
        $env:CS2_RADAR_DESKTOP_LOGIN = if ($RadarAddress -eq '127.0.0.1' -and $RadarPort -eq 8501) {
            [Environment]::GetEnvironmentVariable('CS2_RADAR_DESKTOP_LOGIN', 'User')
        } else { '0' }
        Start-Process -FilePath $RadarPython -WorkingDirectory $RadarRoot -WindowStyle Hidden -ArgumentList @(
            '-m', 'streamlit', 'run', 'app.py', '--server.headless', 'true', '--server.runOnSave', 'true',
            '--server.address', $RadarAddress, '--server.port', [string]$RadarPort
        ) -RedirectStandardError (Join-Path $env:TEMP $RadarLogName)
    } finally {
        [Environment]::SetEnvironmentVariable('CS2_RADAR_DESKTOP_LOGIN', $priorLogin, 'Process')
    }
}

Start-RadarWeb '127.0.0.1' 8501 'cs2-radar-desktop.log'

# The phone listener is opt-in and binds only to the selected physical LAN address.
$RadarMobileInterface = [Environment]::GetEnvironmentVariable('CS2_RADAR_MOBILE_INTERFACE', 'User')
if ($RadarMobileInterface) {
    $RadarMobileIP = Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias $RadarMobileInterface -ErrorAction SilentlyContinue |
        Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -match '^(10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.)' } |
        Select-Object -First 1 -ExpandProperty IPAddress
    if ($RadarMobileIP) {
        $RadarMobileLog = 'cs2-radar-mobile-' + $RadarMobileIP.Replace('.','-') + '.log'
        Start-RadarWeb $RadarMobileIP 8502 $RadarMobileLog
    }
}

$RadarWorker = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -match 'market_scan\.py\s+YOUPIN\s+--serve(?:\s|$)' }
if (-not $RadarWorker) {
    Start-Process -FilePath $RadarPython -WorkingDirectory $RadarRoot -WindowStyle Hidden -ArgumentList @(
        'market_scan.py', 'YOUPIN', '--serve', '--fee', '2.5'
    ) -RedirectStandardError (Join-Path $env:TEMP 'cs2-radar-worker.log')
}
if (-not $Background) {
    for ($RadarAttempt = 0; $RadarAttempt -lt 18; $RadarAttempt++) {
        try {
            $RadarHealth = Invoke-WebRequest -Uri 'http://127.0.0.1:8501/_stcore/health' -UseBasicParsing -TimeoutSec 1
            if ($RadarHealth.Content -eq 'ok') {
                break
            }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    Start-Process 'http://127.0.0.1:8501/?view=market'
}
