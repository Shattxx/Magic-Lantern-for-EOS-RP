@echo off
rem CRX MLV viewer / Lecteur CRX MLV
py -3 "%~dp0lecteur_crx.py" %*
if errorlevel 1 pause
