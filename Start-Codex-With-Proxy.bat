@echo off
setlocal
set "PROJ=%~dp0"
if "%PROJ:~-1%"=="\" set "PROJ=%PROJ:~0,-1%"
set "PYTHONPATH=%PROJ%\src"

set "CA_CERT=%LOCALAPPDATA%\codex-frostbyte\mitm\mitmproxy-ca-cert.pem"
set "HTTPS_PROXY=http://127.0.0.1:8083"
set "HTTP_PROXY=http://127.0.0.1:8083"
set "NO_PROXY=localhost,127.0.0.1"
set "NODE_EXTRA_CA_CERTS=%CA_CERT%"
set "SSL_CERT_FILE=%CA_CERT%"

title CodexFrostByte Proxy Launcher

echo ==================================================
echo  CodexFrostByte MITM Proxy Launcher (:8083)
echo ==================================================
echo  HTTPS_PROXY=%HTTPS_PROXY%
echo  NO_PROXY   =%NO_PROXY%
echo  CA Cert    =%CA_CERT%
echo.

python -c "import socket,sys; s=socket.socket(); s.settimeout(0.3); sys.exit(0 if s.connect_ex(('127.0.0.1',8083))==0 else 1)"
if not errorlevel 1 goto mitm_ready
echo [INFO] MITM Proxy (:8083) is OFFLINE. Starting Start-CodexFrostByte.bat automatically...
start "CodexFrostByte Monitor and MITM Proxy" "%PROJ%\Start-CodexFrostByte.bat"
python -c "import os,socket,time,pathlib; cert=pathlib.Path(os.environ['CA_CERT']); deadline=time.time()+10.0; [(time.sleep(0.25) if not ((lambda: (s:=socket.socket(), s.settimeout(0.25), rc:=s.connect_ex(('127.0.0.1',8083)), s.close(), rc==0)[-1])() and cert.is_file()) else None) for _ in range(40) if time.time()<deadline]"
echo.
:mitm_ready

if not exist "%CA_CERT%" goto show_status
python -m codex_frostbyte trust-cert --check >nul 2>&1
if not errorlevel 1 goto show_status
echo [WARNING] CodexFrostByte MITM CA cert is NOT trusted in Windows CurrentUser\Root.
echo           VS Code / Electron apps reject MITM HTTPS (ERR_CERT_AUTHORITY_INVALID / fetch failed) until trusted.
set /p TRUST_CHOICE="Trust CodexFrostByte MITM CA cert in Windows CurrentUser\Root now? [Y/n]: "
if /I "%TRUST_CHOICE%"=="n" goto show_status
python -m codex_frostbyte trust-cert
echo.
:show_status

echo === Live Status ===
python -m codex_frostbyte status --port 8788 --mitm-port 8083
echo.

echo Choose launch mode:
echo   [1] Open VS Code (with Codex Extension routed via MITM)
echo   [2] Open Codex Desktop App (routed via MITM)
echo   [3] Open PowerShell shell (for Codex CLI routed via MITM)
echo   [4] Open Web Monitor Dashboard only (http://127.0.0.1:8788/)
echo   [5] Generate Handoff Summary from latest Codex session (copy to clipboard)
echo.
set /p CHOICE="Select [1/2/3/4/5] (default 1): "
if "%CHOICE%"=="2" goto launch_desktop
if "%CHOICE%"=="3" goto launch_powershell
if "%CHOICE%"=="4" goto launch_dashboard
if "%CHOICE%"=="5" goto launch_handoff

:launch_vscode
tasklist /FI "IMAGENAME eq Code.exe" 2>nul | find /I "Code.exe" >nul
if errorlevel 1 goto do_launch_vscode
echo [WARNING] VS Code ^(Code.exe^) is already running.
echo           Because it is single-instance, an existing window will not pick up the new proxy env vars.
set /p RELAUNCH_CODE="Close existing VS Code windows and relaunch with MITM? [y/N]: "
if /I "%RELAUNCH_CODE%"=="y" goto kill_launch_vscode
echo [INFO] Kept existing VS Code instance ^(it will NOT pick up the new proxy env vars until relaunched^).
goto post_launch_status

:kill_launch_vscode
taskkill /IM Code.exe /F >nul 2>&1
timeout /t 2 /nobreak >nul

:do_launch_vscode
echo Launching VS Code with MITM proxy env...
start "" code
goto post_launch_status

:launch_powershell
powershell -NoExit -Command "Write-Host 'CodexFrostByte MITM env active (:8083). Run: codex' -ForegroundColor Cyan; python -m codex_frostbyte status --port 8788 --mitm-port 8083"
goto :eof

:launch_dashboard
start "" "http://127.0.0.1:8788/"
echo.
echo === Post-Launch Status ===
python -m codex_frostbyte status --port 8788 --mitm-port 8083
echo Monitor live at: http://127.0.0.1:8788/
goto :eof

:launch_handoff
echo.
echo === Session Handoff Summary ===
python -m codex_frostbyte handoff --copy
echo.
pause
goto :eof

:launch_desktop
set "CODEX_APP="
if exist "%LOCALAPPDATA%\Microsoft\WindowsApps\chatgpt-desktop.exe" set "CODEX_APP=%LOCALAPPDATA%\Microsoft\WindowsApps\chatgpt-desktop.exe"
if not defined CODEX_APP if exist "%LOCALAPPDATA%\Microsoft\WindowsApps\OpenAI.Codex_2p2nqsd0c76g0\chatgpt-desktop.exe" set "CODEX_APP=%LOCALAPPDATA%\Microsoft\WindowsApps\OpenAI.Codex_2p2nqsd0c76g0\chatgpt-desktop.exe"
if not defined CODEX_APP if exist "%LOCALAPPDATA%\Programs\Codex\Codex.exe" set "CODEX_APP=%LOCALAPPDATA%\Programs\Codex\Codex.exe"
if not defined CODEX_APP if exist "%LOCALAPPDATA%\Programs\OpenAI Codex\Codex.exe" set "CODEX_APP=%LOCALAPPDATA%\Programs\OpenAI Codex\Codex.exe"
if not defined CODEX_APP (
    for /f "usebackq delims=" %%I in (`powershell -NoProfile -Command "$p = Get-AppxPackage OpenAI.Codex | Select-Object -First 1; if ($p) { Join-Path $p.InstallLocation 'app\ChatGPT.exe' }"`) do (
        if exist "%%I" set "CODEX_APP=%%I"
    )
)
if not defined CODEX_APP (
    echo [ERROR] Codex Desktop App executable not found.
    echo         Checked WindowsApps ^(chatgpt-desktop.exe^), LocalAppData\Programs, and AppxPackage OpenAI.Codex.
    pause
    exit /b 1
)

tasklist /FI "IMAGENAME eq ChatGPT.exe" 2>nul | find /I "ChatGPT.exe" >nul
if not errorlevel 1 (
    echo [WARNING] Codex Desktop App ^(ChatGPT.exe^) is already running.
    echo           Because it is single-instance, an existing instance will not pick up the new proxy env vars.
    set /p RELAUNCH="Close existing Codex Desktop App and relaunch with MITM? [y/N]: "
    if /I not "%RELAUNCH%"=="y" (
        echo [INFO] Kept existing Codex Desktop App instance ^(it will NOT pick up the new proxy env vars until relaunched^).
        goto post_launch_status
    )
    taskkill /IM ChatGPT.exe /F >nul 2>&1
    timeout /t 2 /nobreak >nul
)

echo Launching %CODEX_APP% ...
start "" "%CODEX_APP%"

:post_launch_status
timeout /t 2 /nobreak >nul
echo.
echo === Post-Launch Status ===
python -m codex_frostbyte status --port 8788 --mitm-port 8083
echo Monitor live at: http://127.0.0.1:8788/
goto :eof
