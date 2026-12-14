@echo off
setlocal
cd /d "%~dp0"
title Starting J.A.R.V.I.S. AI System...
color 0B

echo ===============================================================================
echo                     LAUNCHING J.A.R.V.I.S. VOICE ASSISTANT
echo ===============================================================================
echo.

if not exist ".env" (
    color 0C
    echo [ERROR] .env file not found!
    echo Please run install_setup.bat first and configure your GEMINI_API_KEY.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\pythonw.exe" (
    color 0C
    echo [ERROR] Python environment not installed!
    echo Please run install_setup.bat first.
    pause
    exit /b 1
)

echo [*] Starting JARVIS Master Process Launcher in background...
start "" ".venv\Scripts\pythonw.exe" launcher.pyw

ping 127.0.0.1 -n 4 >nul

echo [*] Opening JARVIS Desktop Web Command Centre...
start "" ".venv\Scripts\pythonw.exe" open_jarvis_dashboard.pyw

echo.
echo [OK] JARVIS is now online and active!
echo Check your desktop for the animated Cyber-Robot Companion.
echo The Command Centre dashboard has been opened in your browser.
echo.
ping 127.0.0.1 -n 4 >nul
exit
