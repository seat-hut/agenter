@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PORT=8090"
set "PY=C:\Users\19881\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"

echo ============================================
echo   行知 TripOS 本地网站
echo   行是知之始，知是行之成
echo ============================================
echo.

netstat -ano | findstr ":%PORT%" | findstr "LISTENING" >nul
if %errorlevel%==0 (
  echo 检测到 %PORT% 端口已在运行，直接打开浏览器。
  start "" "http://127.0.0.1:%PORT%/"
  timeout /t 2 >nul
  exit /b
)

if not exist "%PY%" set "PY=python"

echo 正在启动本地服务（网站 + 真实数据接口）...
start "TripOS Server" /min "%PY%" "%~dp0server.py" --port %PORT% --host 0.0.0.0
timeout /t 3 >nul
start "" "http://127.0.0.1:%PORT%/"

echo.
echo 电脑版：http://127.0.0.1:%PORT%/
echo 手机版：http://本机局域网IP:%PORT%/m（扫描页面「手机版/二维码」）
echo 关闭本窗口不会停止服务器；如需停止，请在任务管理器结束 python 进程。
echo.
pause
