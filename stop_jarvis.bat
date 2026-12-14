@echo off
setlocal
cd /d "%~dp0"
title Stopping J.A.R.V.I.S. AI System...
color 0E

echo [*] Terminating JARVIS processes and services...
taskkill /F /IM python.exe /FI "WINDOWTITLE eq *JARVIS*" >nul 2>&1
taskkill /F /IM pythonw.exe /FI "WINDOWTITLE eq *JARVIS*" >nul 2>&1

:: Also trigger the clean python shutdown helper if venv is present
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" stop_jarvis.py >nul 2>&1
)

echo [OK] All JARVIS background services have been stopped.
ping 127.0.0.1 -n 3 >nul
exit
