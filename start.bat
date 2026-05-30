@echo off
title Elternwahl-Tool
echo.
echo  ==========================================
echo   Elternwahl-Tool wird gestartet...
echo  ==========================================
echo.

cd /d "%~dp0"

:: Python pruefen
python --version >nul 2>&1
if errorlevel 1 (
    echo  [FEHLER] Python nicht gefunden!
    echo  Bitte Python installieren: https://python.org/downloads
    echo  Beim Installer "Add Python to PATH" aktivieren!
    pause
    exit /b
)

:: Abhaengigkeiten installieren (nur wenn noetig)
echo  Pruefe Abhaengigkeiten...
pip show flask >nul 2>&1
if errorlevel 1 (
    echo  Installiere Pakete...
    pip install -q -r requirements.txt
)

:: Flask im Hintergrund starten
echo  Starte Web-App auf Port 5000...
start /B python app.py

:: Kurz warten bis Flask bereit ist
timeout /t 2 /nobreak >nul

:: ngrok pruefen und starten
where ngrok >nul 2>&1
if errorlevel 1 (
    echo.
    echo  [HINWEIS] ngrok nicht gefunden.
    echo  Bitte einmalig installieren:
    echo  https://ngrok.com/download
    echo.
    echo  Die App laeuft lokal auf: http://localhost:5000
    echo  Admin-Panel:              http://localhost:5000/admin
    echo.
) else (
    echo  Starte ngrok-Tunnel...
    echo.
    echo  Den oeffentlichen Link siehst du im ngrok-Fenster (https://xxxx.ngrok-free.app)
    echo  Diesen Link als QR-Code anzeigen oder an Eltern senden.
    echo.
    ngrok http 5000
)

pause
