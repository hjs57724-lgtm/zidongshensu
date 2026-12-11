@echo off
chcp 65001 >nul
setlocal
set "ROOT=%~dp0.."
set "PLAYWRIGHT_BROWSERS_PATH=%ROOT%\ms-playwright"
set "TEMP=%ROOT%\_tmp"
set "TMP=%ROOT%\_tmp"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
echo === 货款申诉自检(演练, 不提交) ===
"%ROOT%\python\python.exe" "%ROOT%\app\selftest_appeal.py"
echo.
pause
endlocal
