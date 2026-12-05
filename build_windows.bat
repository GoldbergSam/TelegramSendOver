@echo off
setlocal
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed --name TelegramChannelRelay --collect-all telethon --collect-all aiohttp --collect-all pystray --collect-all PIL --hidden-import=aiosignal --hidden-import=frozenlist --hidden-import=multidict --hidden-import=yarl app.py
if errorlevel 1 exit /b 1
echo.
echo Build complete: dist\TelegramChannelRelay.exe
pause
