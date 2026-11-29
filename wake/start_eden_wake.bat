@echo off
rem Starts the Eden wake-word program. Put a shortcut to this file in the Startup folder (Win+R, shell:startup)
rem to have it start when you sign in. It expects the virtual environment from wake\README.md in wake\.venv.
cd /d "%~dp0"
".venv\Scripts\python.exe" eden_wake.py %*
pause
