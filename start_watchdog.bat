@echo off
:: Tự động xin quyền Administrator để mở ứng dụng phụ không bị hỏi UAC
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
cd /d "%~dp0"
start "" pythonw gui.py
