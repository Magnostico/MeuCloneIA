@echo off
cd /d "%~dp0"
echo Iniciando Clone Digital do Magno em http://127.0.0.1:8000 ...
start "" http://127.0.0.1:8000
.\.venv\Scripts\python.exe app.py
pause
