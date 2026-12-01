@echo off
setlocal
set "PROJ=%~dp0"
if "%PROJ:~-1%"=="\" set "PROJ=%PROJ:~0,-1%"
cd /d "%PROJ%"

title CodexFrostByte - 1-Click Installer

echo ==================================================
echo  CodexFrostByte (codex-frostbyte) Installer
echo ==================================================
echo.

echo [1/4] Checking/installing codex-frostbyte package (editable mode)...
python -m pip show codex-frostbyte >nul 2>&1
if errorlevel 1 (
    python -m pip install -e "%PROJ%"
    if errorlevel 1 (
        echo       Retrying with trusted-host for proxy/SSL environments...
        set "PIP_TRUSTED_HOST=pypi.org files.pythonhosted.org"
        python -m pip install -e "%PROJ%"
        if errorlevel 1 (
            echo       Retrying offline with --no-build-isolation...
            python -m pip install --no-build-isolation -e "%PROJ%"
            if errorlevel 1 (
                echo.
                echo [ERROR] Failed to install codex-frostbyte. Make sure Python 3.11+ and pip are on PATH.
                echo         If offline, ensure 'setuptools>=68' and 'wheel' are installed.
                pause
                exit /b 1
            )
        )
    )
) else (
    echo       codex-frostbyte package is already installed.
)

echo.
echo [2/4] Checking/installing mitmproxy (mitmdump)...
where mitmdump >nul 2>&1
if errorlevel 1 (
    echo       mitmdump not found on PATH. Installing mitmproxy...
    python -m pip install mitmproxy
    if errorlevel 1 (
        echo       Retrying mitmproxy with trusted-host...
        set "PIP_TRUSTED_HOST=pypi.org files.pythonhosted.org"
        python -m pip install mitmproxy
        if errorlevel 1 (
            echo.
            echo [WARNING] Failed to install mitmproxy automatically.
            echo           Layer 2 MITM proxy will be skipped unless mitmdump is installed.
        )
    )
) else (
    echo       mitmdump is already available on PATH.
)

echo.
echo [3/4] Installing hooks and AGENTS.md to %%USERPROFILE%%\.codex...
python -m codex_frostbyte install
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to install CodexFrostByte hooks.
    pause
    exit /b 1
)

echo.
echo [4/4] Running codex-frostbyte doctor...
python -m codex_frostbyte doctor
if errorlevel 1 (
    echo.
    echo [WARNING] codex-frostbyte doctor reported issues. Check the output above.
    pause
    exit /b 1
)

echo.
echo ==================================================
echo  Done! Reload VS Code / Codex App / Codex CLI.
echo  If prompted in Codex, approve the new hook once via /hooks.
echo ==================================================
pause
