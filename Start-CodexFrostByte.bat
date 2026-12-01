@echo off
setlocal
set "PROJ=%~dp0"
if "%PROJ:~-1%"=="\" set "PROJ=%PROJ:~0,-1%"
set "PYTHONPATH=%PROJ%\src"

title CodexFrostByte Monitor ^& MITM Proxy
python -m codex_frostbyte serve --port 8788 --mitm-port 8083
