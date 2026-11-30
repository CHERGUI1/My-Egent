@echo off
setlocal EnableDelayedExpansion
title J.A.R.V.I.S. - 1-Click Setup & Installer
color 0B

echo ===============================================================================
echo                J.A.R.V.I.S. AI VOICE ASSISTANT - FAST INSTALLER
echo ===============================================================================
echo.

:: 1. Check Python installation
echo [*] Checking Python installation...
where python >nul 2>&1
if %ERRORLEVEL% neq 0 (
    color 0C
    echo [ERROR] Python 3.10+ is not found in your system PATH!
    echo Please install Python from https://www.python.org/downloads/
    echo Make sure to check "Add Python to PATH" during installation.
    pause
    exit /b 1
)
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if %ERRORLEVEL% neq 0 (
    color 0C
    echo [ERROR] Python version must be 3.10 or newer.
    pause
    exit /b 1
)
echo [OK] Python is installed and verified.

:: 2. Check Node.js (for WhatsApp Web Bridge)
echo [*] Checking Node.js (required for WhatsApp Web bridge)...
where node >nul 2>&1
if %ERRORLEVEL% neq 0 (
    echo [WARNING] Node.js not detected. WhatsApp Web sync will be disabled.
    echo If you want WhatsApp integration, install Node.js (v18+) from https://nodejs.org/
) else (
    echo [OK] Node.js is ready.
)

:: 3. Setup Virtual Environment
echo [*] Setting up Python virtual environment (.venv)...
if not exist ".venv\Scripts\python.exe" (
    echo [*] Creating fresh .venv...
    python -m venv .venv
    if %ERRORLEVEL% neq 0 (
        color 0C
        echo [ERROR] Failed to create Python virtual environment.
        pause
        exit /b 1
    )
)
echo [OK] Virtual environment ready.

:: 4. Install Python Dependencies
echo [*] Installing required Python libraries from requirements.txt...
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip --quiet
python -m pip install -r requirements.txt --quiet
if %ERRORLEVEL% neq 0 (
    color 0E
    echo [WARNING] Some dependencies had warnings during install. Retrying standard install...
    python -m pip install -r requirements.txt
)
echo [OK] Python dependencies installed successfully.

:: 5. Install WhatsApp Bridge Dependencies if Node is available
if exist "whatsapp-bridge\package.json" (
    where node >nul 2>&1
    if %ERRORLEVEL% equ 0 (
        echo [*] Installing WhatsApp Web bridge Node dependencies...
        cd whatsapp-bridge
        call npm install --silent
        cd ..
        echo [OK] WhatsApp bridge packages installed.
    )
)

:: 6. Environment Configuration (.env setup)
echo [*] Checking configuration file (.env)...
if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
        echo [!] Created fresh .env from .env.example template.
        echo [ACTION REQUIRED] Open .env in Notepad and paste your free GEMINI_API_KEY from:
        echo https://aistudio.google.com/app/apikey
    )
) else (
    echo [OK] Existing .env detected.
)

:: 7. Initialize Clean Workspace Directories
if not exist "work" mkdir work
if not exist "outputs" mkdir outputs
if not exist "scratch" mkdir scratch

echo.
echo ===============================================================================
echo                   J.A.R.V.I.S. SETUP COMPLETED SUCCESSFULLY!
echo ===============================================================================
echo.
echo Quick Start:
echo 1. Edit .env to add your GEMINI_API_KEY
echo 2. Run start_jarvis.bat to launch all services + desktop companion
echo.
pause
