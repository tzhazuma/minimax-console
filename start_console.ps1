# One-click start for the local MiniMax console.
#
#   .\start_console.ps1              # hidden uvicorn + tunnel daemon + browser
#   .\start_console.ps1 -Foreground  # run uvicorn in this window
#   .\start_console.ps1 -NoBrowser   # do not open the browser
#
# Order: create/check venv -> install deps -> start tunnel daemon if missing ->
# ensure SSH forwards -> start uvicorn on 127.0.0.1:8765 -> open the browser.
# The console starts even when the VPN or the remote services are down; the
# status panel then reports the reason instead of pretending to be online.

[CmdletBinding()]
param(
    [switch]$Foreground,
    [switch]$NoBrowser,
    [int]$Port = 8765
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

function Write-Step([string]$Message) {
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Find-BasePython {
    $candidates = @(
        'C:\Program Files\Python315\python.exe',
        'C:\Program Files\Python314\python.exe',
        'C:\Program Files\Python313\python.exe'
    )
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) { return $candidate }
    }
    $found = Get-Command python -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    throw '找不到 Python 解释器（期望 C:\Program Files\Python315\python.exe）'
}

$BasePython = Find-BasePython
$Venv = Join-Path $Root '.venv'
$VenvPython = Join-Path $Venv 'Scripts\python.exe'

if (-not (Test-Path $VenvPython)) {
    Write-Step "创建虚拟环境 $Venv"
    & $BasePython -m venv $Venv
    if ($LASTEXITCODE -ne 0) { throw 'venv 创建失败' }
}

& $VenvPython -c 'import fastapi, uvicorn' 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Step '安装依赖（fastapi / uvicorn）'
    & $VenvPython -m pip install --timeout 60 --retries 5 -r (Join-Path $Root 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'pip install 失败，请检查网络或代理' }
}

New-Item -ItemType Directory -Force -Path (Join-Path $Root 'logs') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $Root 'output') | Out-Null

# ---------------------------------------------------------------- tunnel ----
$statusPort = 13099
$daemonStatusUrl = "http://127.0.0.1:$statusPort/status"
$daemonUp = $false
try {
    $response = Invoke-WebRequest -Uri $daemonStatusUrl -TimeoutSec 2 -UseBasicParsing
    $daemonUp = ($response.StatusCode -eq 200)
} catch { }

if (-not $daemonUp) {
    Write-Step '启动隧道守护进程 tunnel_daemon.py'
    $daemonArgs = "`"$(Join-Path $Root 'tunnel_daemon.py')`" --config `"$(Join-Path $Root 'config.json')`""
    Start-Process -FilePath $VenvPython -ArgumentList $daemonArgs `
        -WorkingDirectory $Root -WindowStyle Hidden | Out-Null
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $response = Invoke-WebRequest -Uri $daemonStatusUrl -TimeoutSec 2 -UseBasicParsing
            if ($response.StatusCode -eq 200) { $daemonUp = $true; break }
        } catch { }
    }
}

Write-Step '检查 SSH 隧道（VPN 掉线时隧道无法建立，控制台仍会启动）'
$tunnelReady = $false
if ($daemonUp) {
    try {
        $ensure = Invoke-WebRequest -Uri "http://127.0.0.1:$statusPort/ensure" -Method Post -TimeoutSec 40 -UseBasicParsing
        $tunnelReady = ($ensure.StatusCode -eq 200)
    } catch {
        Write-Host "  隧道尚未就绪：$($_.Exception.Message)" -ForegroundColor Yellow
    }
}
if (-not $tunnelReady) {
    & $VenvPython (Join-Path $Root 'tunnel_daemon.py') --ensure-once --config (Join-Path $Root 'config.json') | Out-Null
    if ($LASTEXITCODE -eq 0) { $tunnelReady = $true }
}
if ($tunnelReady) {
    Write-Host '  隧道就绪：148 → 13010/13020/13030，149 → 13110/13120/13130'
} else {
    Write-Host '  隧道未建立（界面会显示“隧道未建立/服务未启动”，提交任务会返回明确错误）' -ForegroundColor Yellow
}

# --------------------------------------------------------------- console ----
$consoleUrl = "http://127.0.0.1:$Port"
$consoleReady = $false
try {
    $health = Invoke-RestMethod -Uri "$consoleUrl/api/health" -TimeoutSec 2
    if ($health.ok) { $consoleReady = $true }
} catch { }

if ($consoleReady) {
    Write-Step "控制台已在运行：$consoleUrl"
} elseif ($Foreground) {
    Write-Step "前台启动 uvicorn：$consoleUrl"
    if (-not $NoBrowser) {
        Write-Host "  前台模式请手动打开浏览器（按 Ctrl+C 结束）。"
    }
    & $VenvPython -m uvicorn server:app --host 127.0.0.1 --port $Port
    exit $LASTEXITCODE
} else {
    Write-Step "后台启动 uvicorn：$consoleUrl"
    $outLog = Join-Path $Root 'logs\console.out.log'
    $errLog = Join-Path $Root 'logs\console.err.log'
    $process = Start-Process -FilePath $VenvPython `
        -ArgumentList "-m uvicorn server:app --host 127.0.0.1 --port $Port" `
        -WorkingDirectory $Root -WindowStyle Hidden `
        -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
    Set-Content -Path (Join-Path $Root 'logs\console.pid') -Value $process.Id

    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $health = Invoke-RestMethod -Uri "$consoleUrl/api/health" -TimeoutSec 2
            if ($health.ok) { $consoleReady = $true; break }
        } catch { }
    }
    if (-not $consoleReady) {
        Write-Host '控制台启动失败，最近错误日志：' -ForegroundColor Red
        if (Test-Path $errLog) { Get-Content $errLog -Tail 30 }
        exit 1
    }
}

if (-not $NoBrowser) {
    Write-Step "打开浏览器 $consoleUrl/"
    Start-Process $consoleUrl
}

Write-Host ''
Write-Host "控制台：$consoleUrl/"
Write-Host "输出目录：$(Join-Path $Root 'output')"
Write-Host "日志：$(Join-Path $Root 'logs')"
