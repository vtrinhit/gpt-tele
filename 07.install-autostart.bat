@echo off
rem Tu chay GPTTele (an) moi khi dang nhap Windows. Go bo: 07.install-autostart.bat remove
cd /d "%~dp0"
if /i "%~1"=="remove" (
  schtasks /delete /tn "GPTTele" /f
  pause
  exit /b
)
schtasks /create /tn "GPTTele" /tr "wscript.exe \"%~dp004.start-hidden.vbs\"" /sc onlogon /rl limited /f
echo Da cai tu khoi dong. Log: %~dp0data\gpttele.log
pause
