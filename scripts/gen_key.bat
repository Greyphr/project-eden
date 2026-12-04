@echo off
REM Eden Serial Key Generator - Windows wrapper
REM Usage: gen_key.bat [options]
REM
REM Examples:
REM   gen_key.bat --tier beta --max-activations 5 --expires-days 365
REM   gen_key.bat --tier premium --max-activations 3 --notes "Tester key for John"
REM   gen_key.bat --list
REM   gen_key.bat --revoke EDN-BET-ABC123...
REM   gen_key.bat --validate EDN-BET-ABC123... --device-id MY-PC-001
REM
REM Tiers: basic, standard, premium, beta, developer, admin, custom
REM
REM Beta tier grants all features EXCEPT code and wake (always listening)

cd /d "%~dp0.."

python scripts/gen_serial_key.py %*