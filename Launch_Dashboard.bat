@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -m gta6_shorts.desktop_app
) else (
    ".venv\Scripts\gta6-shorts.exe" desktop
)
