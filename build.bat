@echo off
setlocal EnableExtensions
REM Build script for deutschmark's Alert! Alert!
REM Creates a standalone EXE using PyInstaller

set "EXE_PATH=dist\alert-alert\alert-alert.exe"
set "EXE_NAME=alert-alert.exe"
set "ZIP_PATH=dist\alert-alert-windows-x64.zip"

echo ========================================
echo deutschmark's Alert! Alert! - Build EXE
echo ========================================
echo.

REM Check if PyInstaller is installed
pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo Installing PyInstaller...
    pip install pyinstaller
    if errorlevel 1 (
        echo ERROR: Failed to install PyInstaller.
        pause
        exit /b 1
    )
)

REM Check if PySide6 is installed (desktop shell runtime)
pip show pyside6 >nul 2>&1
if errorlevel 1 (
    echo Installing PySide6 for desktop build...
    pip install PySide6
    if errorlevel 1 (
        echo ERROR: Failed to install PySide6.
        pause
        exit /b 1
    )
)

REM Resolve common WinError 5 by ensuring previous EXE is not running/locked.
if exist "%EXE_PATH%" (
    echo Existing EXE detected. Attempting to release file lock...
    taskkill /F /IM "%EXE_NAME%" >nul 2>&1

    for /L %%I in (1,1,10) do (
        attrib -r -s -h "%EXE_PATH%" >nul 2>&1
        del /F /Q "%EXE_PATH%" >nul 2>&1
        if not exist "%EXE_PATH%" goto :exe_unlocked
        echo Waiting for EXE lock to release... ^(%%I/10^)
        timeout /t 1 /nobreak >nul
    )

    echo.
    echo ERROR: Could not remove "%EXE_PATH%".
    echo Close the running app and any Explorer window previewing the EXE, then retry.
    echo If antivirus is scanning the file, wait a few seconds and run again.
    pause
    exit /b 1
) else (
    echo No existing EXE found - starting a fresh build.
)

:exe_unlocked
echo.
echo Building portable app from AlertNative.spec...
echo.

REM Build with PyInstaller using the Spec file
REM --clean ensures cache is cleared
python -m PyInstaller --clean --noconfirm AlertNative.spec
if errorlevel 1 (
    echo.
    echo ========================================
    echo Build failed.
    echo See: build\AlertCreator\warn-AlertCreator.txt
    echo ========================================
    pause
    exit /b 1
)

if exist "%ZIP_PATH%" del /F /Q "%ZIP_PATH%"
powershell -NoProfile -Command "Compress-Archive -LiteralPath 'dist\alert-alert' -DestinationPath '%ZIP_PATH%' -CompressionLevel Optimal"
if errorlevel 1 (
    echo ERROR: Could not create the portable release archive.
    pause
    exit /b 1
)

echo.
echo ========================================
echo Build complete!
echo.
echo App location: dist\alert-alert\alert-alert.exe
echo Release archive: %ZIP_PATH%
echo.
echo NOTE: Distribute the ZIP, not a standalone EXE. The portable folder avoids
echo       the self-extracting layout that Microsoft Defender misclassified.
echo.
echo NOTE: EXE now auto-installs missing FFmpeg/yt-dlp at runtime.
echo Manual fallback (if needed):
echo   - FFmpeg: winget install Gyan.FFmpeg
echo   - yt-dlp: pip install -U yt-dlp
echo ========================================

pause
