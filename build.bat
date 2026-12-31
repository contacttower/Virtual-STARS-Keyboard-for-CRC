cd /d "%~dp0"
py -m pip install pyinstaller
py -m PyInstaller --onefile --noconsole --name STARS-Keyboard stars_keyboard.pyw
pause
