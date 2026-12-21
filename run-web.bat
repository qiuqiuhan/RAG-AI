@echo off
chcp 65001 >nul
rem ============================================================
rem  MyRAG AI · Vue 前台一键启动
rem  同时拉起 API(8600) 和 Vite 前台(5173)，然后打开浏览器。
rem  关掉那两个最小化的窗口即停止服务。
rem ============================================================
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
rem 单机模式必须关掉鉴权：Vue 前台没有登录页，开了 AUTH 会全部 401
set "AUTH_ENABLED=false"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] 没找到 .venv
    echo     python -m venv .venv
    echo     .venv\Scripts\pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

rem ---- 1) API :8600 ----
powershell -NoProfile -Command "try{(Invoke-WebRequest 'http://127.0.0.1:8600/health' -UseBasicParsing -TimeoutSec 1)|Out-Null;exit 0}catch{exit 1}"
if errorlevel 1 (
    echo [1/3] 启动 API  127.0.0.1:8600 ...
    start "MyRAG API" /min cmd /c ".venv\Scripts\python.exe api.py || pause"
) else (
    echo [1/3] API 已在运行，复用
)

rem ---- 2) 前端依赖 ----
cd /d "%~dp0web"
if not exist "node_modules" (
    echo [2/3] 首次运行，安装前端依赖 ...
    call npm install
    if errorlevel 1 (
        echo [ERROR] npm install 失败
        pause
        exit /b 1
    )
) else (
    echo [2/3] 前端依赖已就绪
)

rem ---- 3) Vite 前台 :5173 ----
echo [3/3] 启动 Vue 前台 127.0.0.1:5173 ...
start "MyRAG Web" /min cmd /c "npm run dev"

for /l %%i in (1,1,30) do (
    powershell -NoProfile -Command "try{(Invoke-WebRequest 'http://localhost:5173/' -UseBasicParsing -TimeoutSec 1)|Out-Null;exit 0}catch{exit 1}"
    if not errorlevel 1 goto ready
    timeout /t 1 >nul
)

echo [WARN] 前台 30 秒内没起来，看一眼 "MyRAG Web" 那个窗口的报错。
pause
exit /b 1

:ready
start "" http://localhost:5173/
echo.
echo   前台已就绪： http://localhost:5173/
echo   接口服务：   http://127.0.0.1:8600
echo.
echo   Streamlit 那套（app.py）仍然可用，不影响。
exit /b 0
