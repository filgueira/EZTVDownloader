@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pyinstaller.exe" (
    python -m venv .venv
    .venv\Scripts\pip.exe install pyinstaller
)
.venv\Scripts\pyinstaller.exe --noconfirm --clean --onefile --windowed --distpath . --name EZTVDownloader main.py
if errorlevel 1 (
    echo Erro ao compilar o executavel.
    exit /b 1
)
echo.
echo Executavel criado em: EZTVDownloader.exe
endlocal
