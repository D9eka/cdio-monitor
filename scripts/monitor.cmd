@echo off
rem Монитор: сайт и автообновление. Закрыть окно = остановить.
chcp 65001 >nul
cd /d "%~dp0.."
title Monitor
where uv >nul 2>nul
if %errorlevel%==0 (
  uv run monitor web
) else (
  "%USERPROFILE%\.local\bin\uv.exe" run monitor web
)
if errorlevel 1 pause
