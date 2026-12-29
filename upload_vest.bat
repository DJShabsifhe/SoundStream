@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "PIO=%USERPROFILE%\.platformio\penv\Scripts\pio.exe"
if not exist "%PIO%" (
    echo [ERROR] PlatformIO not found at "%PIO%"
    pause
    exit /b 1
)

if not exist "include\receiver_config.h" (
    echo [ERROR] Missing include\receiver_config.h
    pause
    exit /b 1
)

set "PORT="
set "ENV=esp32s3box"
for %%a in (%*) do (
    if /i "%%~a"=="test" (
        set "ENV=esp32s3_test"
    ) else if /i "%%~a"=="3amp" (
        set "ENV=esp32s3box_3amp"
    ) else (
        set "PORT=%%~a"
    )
)

if "%PORT%"=="" (
    set "PORTS="
    for /f "usebackq delims=" %%p in (`powershell -NoProfile -Command "$p=[System.IO.Ports.SerialPort]::GetPortNames(); if($p){$p -join ','}"`) do set "PORTS=%%p"
    if "!PORTS!"=="" (
        echo [ERROR] No serial port found.
        echo Connect the ESP32-S3 over a USB data cable and check Device Manager for a COM port.
        pause
        exit /b 1
    )
    echo !PORTS! | findstr /c:"," >nul
    if not errorlevel 1 (
        echo [ERROR] Multiple serial ports found: !PORTS!
        echo Specify one, e.g.: upload_vest.bat COM5
        pause
        exit /b 1
    )
    set "PORT=!PORTS!"
)

if /i "%ENV%"=="esp32s3_test" (
    echo ========================================
    echo   Uploading VIBRATION TEST firmware
    echo   Port: %PORT%    Env: %ENV%
    echo ========================================
) else if /i "%ENV%"=="esp32s3box_3amp" (
    echo ========================================
    echo   Uploading 3-AMP DUAL-I2S firmware
    echo   Port: %PORT%    Env: %ENV%
    echo ========================================
) else (
    echo ========================================
    echo   Uploading main vest firmware
    echo   Port: %PORT%    Env: %ENV%
    echo ========================================
)

"%PIO%" run -e %ENV% -t upload --upload-port %PORT%
if errorlevel 1 (
    echo.
    echo [ERROR] Build or upload failed. Check the error log above, USB cable and COM port usage.
    pause
    exit /b 1
)

echo.
echo [OK] Firmware uploaded to the vest.
echo Monitor: "%PIO%" device monitor -p %PORT% -b 115200
pause
