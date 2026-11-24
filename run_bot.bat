@echo off
cd /d C:\Users\tshei\chens_sword

:loop
echo [%date% %time%] Starting Chen's Sword...
"C:\Users\tshei\AppData\Local\Python\pythoncore-3.15-64\python.exe" -u main.py
echo [%date% %time%] Bot exited (code %errorlevel%). Restarting in 10 seconds...
timeout /t 10 /nobreak >nul
goto loop
