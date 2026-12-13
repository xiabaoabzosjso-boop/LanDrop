@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "PY_CMD="
where python >nul 2>nul
if not errorlevel 1 (
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY_CMD=python"
)

if not defined PY_CMD (
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
        if not errorlevel 1 set "PY_CMD=py -3"
    )
)

if not defined PY_CMD (
    echo [错误] 未检测到 Python 3.10 或更高版本。
    echo 请先安装 Python 3.10+ 并勾选 "Add Python to PATH"，然后重试。
    pause
    exit /b 1
)

%PY_CMD% -m landrop --open %*
set "EXIT_CODE=%errorlevel%"
if %EXIT_CODE% neq 0 (
    echo.
    echo [提示] LanDrop 已退出，错误码: %EXIT_CODE%
)
pause
exit /b %EXIT_CODE%
