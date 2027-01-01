@echo off
setlocal
set "PSModulePath="
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-VoiceDesk.ps1" %*
if errorlevel 1 (
    echo VoiceDesk could not start. Please check the message above.
    pause
    exit /b 1
)
