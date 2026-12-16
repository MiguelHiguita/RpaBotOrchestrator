# Registra (o actualiza) la tarea programada "Orquestador bots" para el usuario actual.
# Ejecutar en PowerShell normal (no administrador):
#   powershell -ExecutionPolicy Bypass -File ".\instalar_tarea.ps1"

param([string]$Pythonw)

$TaskName = "Orquestador bots"
$Orquestador = Join-Path $PSScriptRoot "orquestador.py"

if (-not $Pythonw) {
    $Pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike "*WindowsApps*" } | Select-Object -First 1).Source
}
if (-not $Pythonw) {
    $Python = (Get-Command python.exe -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike "*WindowsApps*" } | Select-Object -First 1).Source
    if ($Python) { $Pythonw = Join-Path (Split-Path $Python) "pythonw.exe" }
}
if (-not $Pythonw -and (Get-Command py.exe -ErrorAction SilentlyContinue)) {
    $Python = (& py.exe -3 -c "import sys; print(sys.executable)" 2>$null)
    if ($Python) { $Pythonw = Join-Path (Split-Path $Python.Trim()) "pythonw.exe" }
}
if (-not $Pythonw) {
    $Pythonw = (Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "$env:ProgramFiles\Python3*\pythonw.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1).FullName
}
if (-not $Pythonw -or -not (Test-Path $Pythonw)) {
    Write-Host "No se encontró pythonw.exe. Indica la ruta: .\instalar_tarea.ps1 -Pythonw 'C:\ruta\pythonw.exe'" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path $Orquestador)) {
    Write-Host "No se encontró el orquestador en: $Orquestador" -ForegroundColor Red
    exit 1
}

$Action = New-ScheduledTaskAction -Execute $Pythonw -Argument "`"$Orquestador`""
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -Priority 4 -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Description "Revisa cada 5 minutos la carpeta de órdenes y ejecuta una orden a la vez con los bots permitidos en orquestador_config.json. Sin límite de tiempo de la tarea: cada paso tiene su propio timeout." -Force | Out-Null

Write-Host "Tarea '$TaskName' registrada." -ForegroundColor Green
Write-Host "Python: $Pythonw"
Write-Host "Equipo: $env:COMPUTERNAME (debe estar en 'equipos_autorizados' de orquestador_config.json)"
