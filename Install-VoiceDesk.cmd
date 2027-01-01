@echo off
call "%~dp0Start-VoiceDesk.cmd" -Full %*
exit /b %errorlevel%
