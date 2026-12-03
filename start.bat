@echo off
chcp 65001 >nul
cd /d %~dp0
echo ============================================
echo   工具工坊 本地服务
echo   本机:   http://127.0.0.1:30461/index.html
echo   手机:   同 WiFi 下访问本机 IP:30461
echo   关闭本窗口即停止服务
echo ============================================
echo.
python serve.py 30461
echo.
echo 服务已停止，按任意键关闭窗口。
pause >nul
