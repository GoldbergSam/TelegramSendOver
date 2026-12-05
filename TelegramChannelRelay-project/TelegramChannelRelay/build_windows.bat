@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 (
  echo Python is required only to BUILD the EXE. The finished EXE does not need Python installed.
  echo Install Python 3.12 from https://www.python.org/downloads/windows/ and rerun this file.
  pause
  exit /b 1
)

py -3.12 -m venv .build_venv
if errorlevel 1 goto failed
call .build_venv\Scripts\activate.bat
python -m pip install --upgrade pip
if errorlevel 1 goto failed
pip install -r requirements.txt pyinstaller
if errorlevel 1 goto failed
pyinstaller --noconfirm --clean --onefile --windowed --name TelegramChannelRelay ^
  --collect-all telethon --collect-all aiohttp ^
  --hidden-import=aiosignal --hidden-import=frozenlist --hidden-import=multidict --hidden-import=yarl ^
  app.py
if errorlevel 1 goto failed

echo.
echo Build complete: dist\TelegramChannelRelay.exe
echo Copy the EXE to a folder and run it. No separate Python installation is needed to run it.
pause
exit /b 0

:failed
echo.
echo Build failed. Check the error shown above.
pause
exit /b 1
