@echo off
cd /d "%~dp0"
echo Installing Python dependencies...
pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo Failed to install dependencies.
    pause
    exit /b %errorlevel%
)
echo Starting Dashboard Server...
start http://localhost:5000
python app.py
pause
