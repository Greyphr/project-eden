@echo off
REM EDN1 License Key Generator for Eden Desktop
REM Generates offline EDN1 keys (not Authenticator EDN-XXX keys)
REM
REM Usage: gen_edn1_key.bat
REM
REM Keys are tied to a specific install ID and only work on that machine.
REM Run "python scripts/license_tool.py init" once first to create the keypair.

cd /d "%~dp0.."

REM Ensure Python is available
where python >nul 2>&1
if errorlevel 1 (
    echo.
    echo [ERROR] Python not found in PATH!
    echo.
    echo Please install Python and ensure it is added to PATH, or run from a terminal where python works.
    echo.
    pause
    exit /b 1
)

:CHECK_PRIVATE_KEY
if not exist "license_private.pem" (
    echo.
    echo [ERROR] license_private.pem not found!
    echo.
    echo You need to run the init command first to generate your keypair:
    echo.
    echo   python scripts/license_tool.py init
    echo.
    echo This creates license_private.pem (KEEP SECRET!) and prints the public key.
    echo Paste the public key into eden/licensing.py BUNDLED_PUBLIC_KEY and .env LICENSE_PUBLIC_KEY
    echo.
    pause
    exit /b 1
)

:MENU
cls
echo ============================================================
echo   EDN1 License Key Generator for Eden Desktop
echo ============================================================
echo.
echo This generates OFFLINE EDN1 keys (format: EDN1.xxx.yyy)
echo These are verified locally by the desktop app - no server needed.
echo.
echo Keys are bound to a specific Install ID (shown in the app"s License screen).
echo.
echo Available tiers:
echo   1) basic      - chat, memory
echo   2) standard   - chat, voice, memory, anime, manga
echo   3) premium    - chat, voice, wake, memory, anime, manga, music, ai_providers
echo   4) beta       - chat, voice, memory, anime, manga, music, ai_providers (no code, no wake)
echo   5) developer  - chat, voice, wake, memory, anime, manga, music, ai_providers, code
echo   6) admin      - ALL features (creator key)
echo   7) custom     - pick your own features
echo   8) show-public - display the bundled public key
echo   9) init       - generate NEW keypair (INVALIDATES ALL EXISTING KEYS!)
echo   0) Exit
echo.
set /p CHOICE=Select option [0-9]: 

if "%CHOICE%"=="1" set TIER=basic && goto GET_INSTALL_ID
if "%CHOICE%"=="2" set TIER=standard && goto GET_INSTALL_ID
if "%CHOICE%"=="3" set TIER=premium && goto GET_INSTALL_ID
if "%CHOICE%"=="4" set TIER=beta && goto GET_INSTALL_ID
if "%CHOICE%"=="5" set TIER=developer && goto GET_INSTALL_ID
if "%CHOICE%"=="6" set TIER=admin && goto GET_INSTALL_ID
if "%CHOICE%"=="7" goto CUSTOM_FEATURES
if "%CHOICE%"=="8" python scripts/license_tool.py show-public && echo. && pause && goto MENU
if "%CHOICE%"=="9" goto CONFIRM_INIT
if "%CHOICE%"=="0" goto EXIT_SCRIPT

echo Invalid choice.
pause
goto MENU

:CUSTOM_FEATURES
cls
echo ============================================================
echo   Custom Feature Selection
echo ============================================================
echo.
echo Available features (comma-separated):
echo   chat, voice, wake, anime, manga, music, memory, ai_providers, code, admin, all
echo.
echo Example: chat,voice,anime,manga
echo.
set /p FEATURES=Enter features: 
if "%FEATURES%"=="" (
    echo No features entered.
    pause
    goto MENU
)
set TIER=custom
goto GET_INSTALL_ID

:GET_INSTALL_ID
echo.
echo The tester finds their Install ID in the Eden app:
echo   Settings ^> Account ^> Install ID
echo   (or on the License activation screen)
echo.
set /p INSTALL_ID=Enter Install ID: 
if "%INSTALL_ID%"=="" (
    echo Install ID is required.
    pause
    goto MENU
)

echo.
echo Optional settings (press Enter for defaults):
set /p DAYS=Expires in days (blank = never expires): 
set /p NOTE=Note/description (blank = none): 

echo.
echo Generating key...
echo.

if "%TIER%"=="custom" (
    if "%DAYS%"=="" (
        python scripts/license_tool.py issue --install-id "%INSTALL_ID%" --tier custom --features "%FEATURES%" --note "%NOTE%"
    ) else (
        python scripts/license_tool.py issue --install-id "%INSTALL_ID%" --tier custom --features "%FEATURES%" --days %DAYS% --note "%NOTE%"
    )
) else (
    if "%DAYS%"=="" (
        python scripts/license_tool.py issue --install-id "%INSTALL_ID%" --tier %TIER% --note "%NOTE%"
    ) else (
        python scripts/license_tool.py issue --install-id "%INSTALL_ID%" --tier %TIER% --days %DAYS% --note "%NOTE%"
    )
)

if errorlevel 1 (
    echo.
    echo [ERROR] Key generation failed. Check the output above.
    echo.
    pause
    goto MENU
)

echo.
echo ============================================================
echo COPY THE KEY ABOVE (starts with EDN1.) and send it to the tester.
echo They paste it in the Eden app"s License screen.
echo ============================================================
echo.
pause
goto MENU

:CONFIRM_INIT
cls
echo ============================================================
echo   WARNING: Generate NEW Keypair
echo ============================================================
echo.
echo This will CREATE A NEW license_private.pem and INVALIDATE
echo ALL EXISTING KEYS you have issued to testers.
echo.
echo The public key will change - you must update:
echo   - eden/licensing.py BUNDLED_PUBLIC_KEY
echo   - .env LICENSE_PUBLIC_KEY
echo   - Rebuild: python scripts/build_desktop.py --stage
echo.
set /p CONFIRM=Type YES to continue: 
if "%CONFIRM%"=="YES" (
    python scripts/license_tool.py init
    if errorlevel 1 (
        echo.
        echo [ERROR] Key generation failed.
        echo.
        pause
        goto MENU
    )
    echo.
    echo IMPORTANT: Copy the public key above and update:
    echo   1) eden/licensing.py BUNDLED_PUBLIC_KEY
    echo   2) .env LICENSE_PUBLIC_KEY
    echo   3) Rebuild: python scripts/build_desktop.py --stage
    echo.
    pause
) else (
    echo Cancelled.
    pause
)
goto MENU

:EXIT_SCRIPT
echo Goodbye!
pause
