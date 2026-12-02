@echo off
cd /d "%~dp0"
echo Encerrando Clone Digital do Magno e ponte do WhatsApp...
powershell -NoProfile -Command "try { Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8001/shutdown' -TimeoutSec 2 } catch {}; Get-CimInstance Win32_Process | Where-Object { ($_.Name -eq 'python.exe' -and $_.CommandLine -like '*app.py*') -or ($_.Name -eq 'node.exe' -and $_.CommandLine -like '*bridge.mjs*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo Tudo desligado com sucesso!
pause
