@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul 2>&1
cd /d "%~dp0"

:: Tu dong xin quyen Administrator (1 lan duy nhat, khong loop neu tu choi)
if /i "%~1"=="--no-elevate" (
    shift
    goto :after_uac
)
net session >nul 2>&1
if %errorlevel% neq 0 (
    set "WD_SELF=%~f0"
    powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $p = Start-Process -FilePath $env:WD_SELF -ArgumentList '--no-elevate' -Verb RunAs -PassThru -ErrorAction Stop; if ($p) { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
    if !errorlevel! equ 0 exit /b 0
    echo [!] Khong xin duoc quyen Administrator, tiep tuc chay o che do thuong...
)
:after_uac

set "PY_EXE="

:: 1. Uu tien .venv neu da tao san trong thu muc nay
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "import sys" >nul 2>&1
    if !errorlevel! equ 0 set "PY_EXE=%~dp0.venv\Scripts\python.exe"
)

:: 2. Thu Python Launcher (py -3)
if not defined PY_EXE (
    where py >nul 2>&1
    if !errorlevel! equ 0 (
        for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
            if not defined PY_EXE if exist "%%I" (
                "%%I" -c "import sys; assert sys.version_info >= (3, 9)" >nul 2>&1
                if !errorlevel! equ 0 set "PY_EXE=%%I"
            )
        )
    )
)

:: 3. Thu python trong PATH (ho tro ca python.org va Microsoft Store Python)
if not defined PY_EXE (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        if not defined PY_EXE (
            "%%I" -c "import sys; assert sys.version_info >= (3, 9)" >nul 2>&1
            if !errorlevel! equ 0 set "PY_EXE=%%I"
        )
    )
)

:: 4. Quet cac thu muc cai Python pho bien (huu ich khi PATH chua cap nhat hoac sau UAC)
if not defined PY_EXE (
    for %%D in ("%LocalAppData%\Programs\Python" "%ProgramFiles%" "%ProgramFiles(x86)%" "C:\") do (
        if not defined PY_EXE if exist "%%~D" (
            for /d %%P in ("%%~D\Python3*") do (
                if not defined PY_EXE if exist "%%~P\python.exe" (
                    "%%~P\python.exe" -c "import sys" >nul 2>&1
                    if !errorlevel! equ 0 set "PY_EXE=%%~P\python.exe"
                )
            )
        )
    )
)

if not defined PY_EXE (
    echo.
    echo [LOI] Khong tim thay Python 3 tren may tinh nay!
    echo Vui long tai va cai dat Python 3.10+ tai: https://www.python.org/downloads/
    echo Luu y: Tick chon "Add python.exe to PATH" khi cai dat, hoac chay lenh sau trong PowerShell:
    echo     winget install Python.Python.3.12
    echo.
    pause
    exit /b 1
)

:: Kiem tra tkinter
"%PY_EXE%" -c "import tkinter" >nul 2>&1
if %errorlevel% neq 0 (
    echo.
    echo [LOI] Ban Python nay thieu thu vien giao dien 'tkinter'.
    echo Vui long cai lai Python va tick chon muc "tcl/tk and IDLE".
    echo.
    pause
    exit /b 1
)

:: Kiem tra cac thu vien ben thu 3; neu thieu thi tu dong tao .venv / pip install
"%PY_EXE%" -c "import customtkinter, discord, PIL, numpy, pystray" >nul 2>&1
if %errorlevel% neq 0 (
    echo.
    echo [*] Phat hien thieu thu vien can thiet. Dang tu dong cai dat...
    if /i not "%PY_EXE%"=="%~dp0.venv\Scripts\python.exe" (
        if not exist "%~dp0.venv\Scripts\python.exe" (
            "%PY_EXE%" -m venv "%~dp0.venv" >nul 2>&1
        )
        if exist "%~dp0.venv\Scripts\python.exe" (
            set "PY_EXE=%~dp0.venv\Scripts\python.exe"
        )
    )
    "%PY_EXE%" -m pip install --disable-pip-version-check -r "%~dp0requirements.txt"
    if !errorlevel! neq 0 (
        echo.
        echo [LOI] Cai dat thu vien that bai. Kiem tra ket noi mang hoac chay thu cong:
        echo     "%PY_EXE%" -m pip install -r requirements.txt
        echo.
        pause
        exit /b 1
    )
    "%PY_EXE%" -c "import customtkinter, discord, PIL, numpy, pystray" >nul 2>&1
    if !errorlevel! neq 0 (
        echo.
        echo [LOI] Van thieu module sau khi cai dat. Chi tiet loi:
        "%PY_EXE%" -c "import customtkinter, discord, PIL, numpy, pystray"
        echo.
        pause
        exit /b 1
    )
)

:: Kiem tra nhanh xem code co import duoc khong truoc khi chay an bang pythonw
"%PY_EXE%" -c "import watchdog, discord_bot, i18n, roblox_updater, gui" >nul 2> "%TEMP%\watchdog_preflight.log"
if %errorlevel% neq 0 (
    echo.
    echo [LOI] Khong the nap ung dung Roblox Watchdog:
    type "%TEMP%\watchdog_preflight.log"
    echo.
    pause
    exit /b 1
)

set "GUI_ARGS="
:collect_args
if "%~1"=="" goto :args_done
if /i not "%~1"=="--no-elevate" set "GUI_ARGS=!GUI_ARGS! "%~1""
shift
goto :collect_args
:args_done

for %%F in ("%PY_EXE%") do set "PYW_EXE=%%~dpFpythonw.exe"
if exist "%PYW_EXE%" (
    start "Roblox Watchdog" /D "%~dp0" "%PYW_EXE%" gui.py !GUI_ARGS!
) else (
    start "Roblox Watchdog" /D "%~dp0" "%PY_EXE%" gui.py !GUI_ARGS!
)
exit /b 0
