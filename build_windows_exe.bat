@echo off
setlocal
cd /d "%~dp0"
echo ============================================================
echo   FrameForge Windows Executable (.exe) Builder
echo ============================================================
echo.

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [ERROR] Python 3.10+ was not found in PATH.
    echo Download Python from https://www.python.org/downloads/windows/
    echo Make sure to check "Add Python to PATH" during installation.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating isolated build virtual environment...
    python -m venv .venv
    if %errorlevel% neq 0 (
        echo [ERROR] Failed to create Python virtual environment.
        pause
        exit /b 1
    )
)

set "VENV_PY=.venv\Scripts\python.exe"
echo Upgrading pip and installing dependencies inside .venv...
"%VENV_PY%" -m pip install --upgrade pip
"%VENV_PY%" -m pip install --upgrade -r requirements.txt
if %errorlevel% neq 0 (
    echo.
    echo [ERROR] Dependency installation failed. Check the pip output above.
    pause
    exit /b 1
)

echo Verifying bundled modules inside .venv...
"%VENV_PY%" -c "import customtkinter, requests, websocket, PyInstaller; print('Dependencies verified OK')"
if %errorlevel% neq 0 (
    echo.
    echo [ERROR] Required Python packages could not be imported from .venv.
    pause
    exit /b 1
)

if exist "build" rmdir /s /q "build"
if exist "FrameForge.spec" del /f /q "FrameForge.spec"

echo.
echo Building standalone Windows executable dist\FrameForge.exe...
"%VENV_PY%" -m PyInstaller --noconfirm --clean --onefile --windowed --name "FrameForge" --collect-all customtkinter --hidden-import=customtkinter --hidden-import=darkdetect --hidden-import=packaging --add-data "workflow_api.json;." frameforge_app.py
if %errorlevel% neq 0 (
    echo.
    echo [ERROR] PyInstaller build failed. Check the messages above.
    pause
    exit /b 1
)

echo.
echo ============================================================
echo   SUCCESS! Executable created at: dist\FrameForge.exe
echo ============================================================
echo Make sure ffmpeg.exe and ffprobe.exe are in your Windows PATH
echo (or placed right next to FrameForge.exe).
pause
