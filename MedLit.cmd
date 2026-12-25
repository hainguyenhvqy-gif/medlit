@echo off
chcp 65001 >nul
setlocal
set "ROOT=%~dp0"
set "EXE=%ROOT%.venv\Scripts\medlit.exe"

if not exist "%EXE%" (
  echo [MedLit] Khong tim thay %EXE%. Dang dong bo moi truong uv...
  uv --directory "%ROOT%" sync --python 3.12
)

if /i "%~1"=="--install-skill" (
  "%EXE%" skill install --targets agents_open_standard,antigravity_global
  exit /b
)
if "%~1"=="" (
  "%EXE%" ui
) else (
  "%EXE%" ui --workspace "%~1"
)
endlocal
