@echo off
chcp 65001 >nul
setlocal
rem 检查申诉页面：拼多多后台改版后，看自动申诉/举报要找的按钮还在不在（只读，不提交，订单号手机号打码）
rem 控制台开着的时候请在控制台「设置」里点「检查申诉页面」，不要用这个（两边会抢同一个浏览器登录）
set "ROOT=%~dp0.."
set "PLAYWRIGHT_BROWSERS_PATH=%ROOT%\ms-playwright"
set "TEMP=%ROOT%\_tmp"
set "TMP=%ROOT%\_tmp"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
"%ROOT%\python\python.exe" "%ROOT%\app\pdd_ops.py" pagecheck
echo.
echo 结果在安装目录的「导出」文件夹里，文件名是 申诉页结构_日期.txt，把它发回来就行。
pause
endlocal
