@echo off
cd /d "%~dp0"
echo Limpando instancias anteriores (se houver)...
powershell -NoProfile -Command "try { Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8001/shutdown' -TimeoutSec 3 | Out-Null } catch {}; Start-Sleep -Milliseconds 600; Get-CimInstance Win32_Process | Where-Object { ($_.Name -eq 'python.exe' -and $_.CommandLine -like '*app.py*') -or ($_.Name -eq 'node.exe' -and $_.CommandLine -like '*bridge.mjs*') -or ($_.Name -eq 'chrome.exe' -and $_.CommandLine -like '*wwebjs_auth*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo Iniciando Clone Digital do Magno em http://127.0.0.1:8000 ...
start "" http://127.0.0.1:8000
.\.venv\Scripts\python.exe app.py
pause
