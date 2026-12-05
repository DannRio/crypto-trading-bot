@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Create the environment first: py -3.12 -m venv .venv
  echo Then install: .venv\Scripts\python.exe -m pip install -r requirements.txt -e .
  exit /b 1
)
".venv\Scripts\python.exe" -m kucoin_bot serve --open-browser
endlocal
