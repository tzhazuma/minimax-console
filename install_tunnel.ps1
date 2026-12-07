# Persist the on-demand SSH tunnel for the MiniMax console.
#
#   .\install_tunnel.ps1              # install / refresh scheduled task + Run key
#   .\install_tunnel.ps1 -Uninstall   # remove both
#
# The scheduled task runs tunnel_daemon.py at logon and keeps it alive:
#   - works on battery, does not stop when idling, no 72 h execution cap;
#   - restarts 999 times at 1 minute intervals if it crashes;
#   - MultipleInstances=IgnoreNew, plus the daemon's status port (13099) is a
#     single-instance guard.
#
# NOTE: registering an AtStartup trigger needs an elevated prompt and fails
# with 0x80070005 for this account (same as the qwen4 install script).  Only
# AtLogOn is used; the HKCU Run key is a second independent logon hook.

[CmdletBinding()]
param([switch]$Uninstall)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$TaskName = 'MiniMaxConsole-AutoTunnel'
$RunName = 'MiniMaxConsoleAutoTunnel'
$ScriptPath = Join-Path $Root 'tunnel_daemon.py'
$ConfigPath = Join-Path $Root 'config.json'

$Venv = Join-Path $Root '.venv'
$VenvPython = Join-Path $Venv 'Scripts\python.exe'
$VenvPythonW = Join-Path $Venv 'Scripts\pythonw.exe'

if ($Uninstall) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Remove-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' `
        -Name $RunName -ErrorAction SilentlyContinue
    Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" |
        Where-Object { $_.CommandLine -like '*13010:127.0.0.1:30010*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Write-Host "已卸载计划任务 $TaskName 与 Run 键 $RunName"
    exit 0
}

if (-not (Test-Path $VenvPython)) {
    $basePython = 'C:\Program Files\Python315\python.exe'
    if (-not (Test-Path $basePython)) {
        $found = Get-Command python -ErrorAction SilentlyContinue
        if (-not $found) { throw '找不到 Python；请先运行 start_console.ps1 创建 .venv' }
        $basePython = $found.Source
    }
    & $basePython -m venv $Venv
}
& $VenvPython -c 'import fastapi, uvicorn' 2>$null
if ($LASTEXITCODE -ne 0) {
    & $VenvPython -m pip install --timeout 60 --retries 5 -r (Join-Path $Root 'requirements.txt')
}
if (-not (Test-Path $VenvPythonW)) { $VenvPythonW = $VenvPython }

Write-Host "安装计划任务 $TaskName"
Write-Host "  script : $ScriptPath"
Write-Host "  config : $ConfigPath"
Write-Host "  python : $VenvPythonW"

$action = New-ScheduledTaskAction `
    -Execute $VenvPythonW `
    -Argument "`"$ScriptPath`" --config `"$ConfigPath`"" `
    -WorkingDirectory $Root

$principal = New-ScheduledTaskPrincipal `
    -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive `
    -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

$settings.IdleSettings.StopOnIdleEnd = $false
$settings.IdleSettings.RestartOnIdle = $false
$settings.DisallowStartIfOnBatteries = $false
$settings.StopIfGoingOnBatteries = $false

$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$logon.Delay = 'PT10S'

Register-ScheduledTask -TaskName $TaskName `
    -Action $action -Principal $principal -Settings $settings `
    -Trigger @($logon) `
    -Description 'MiniMax console SSH tunnel daemon: lazy multi-forward tunnel to 10.19.138.148 (30010/30020/30030) with watchdog.' `
    -Force | Out-Null

$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$runCommand = "`"$VenvPythonW`" `"$ScriptPath`" --config `"$ConfigPath`""
New-ItemProperty -Path $runKey -Name $RunName -Value $runCommand `
    -PropertyType String -Force | Out-Null
Write-Host "  registered Run key: $RunName"

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 4

$taskState = (Get-ScheduledTask -TaskName $TaskName).State
Write-Host "task state: $taskState"

$statusPort = 13099
try {
    $response = Invoke-WebRequest -Uri "http://127.0.0.1:$statusPort/status" -TimeoutSec 10 -UseBasicParsing
    Write-Host "daemon status http: $($response.StatusCode)"
} catch {
    Write-Host "daemon status http: FAILED ($($_.Exception.Message))"
    Write-Host '若 VPN 未连接，这属正常：VPN 恢复后 watchdog 会自动建立隧道。'
}
