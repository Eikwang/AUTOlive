@echo off
rem ============================================================
rem AUTOlive 发版菜单入口（发行线收官批）
rem   双击或命令行运行——薄启动器，编排逻辑在 Scripts\release_menu.py
rem   （复用 build_dist / build_update_pack / build_updater / installer，
rem    不重写业务逻辑；日志落 build_release_logs\<时间戳>\）
rem   编码纪律：与 diagnostic_mode.bat 一致——本文件须存 GB18030+CRLF，
rem   cmd.exe 按控制台码页（zh-CN=936）解码；UTF-8 存储会中文乱码。
rem 用法：
rem   build_release_menu.bat                        交互菜单
rem   build_release_menu.bat --menu 1 --skip-build  非交互直选
rem   build_release_menu.bat --menu 2 --baseline <上一版 dist 树>
rem ============================================================
setlocal
set "SCRIPT_DIR=%~dp0"
set "REPO_ROOT=%SCRIPT_DIR:~0,-1%"
for %%I in ("%REPO_ROOT%") do set "REPO_ROOT=%%~dpI"
set "REPO_ROOT=%REPO_ROOT:~0,-1%"

if exist "%REPO_ROOT%\runtime312\python.exe" (
  set "PYEXE=%REPO_ROOT%\runtime312\python.exe"
) else if exist "D:\AI\AUTOlive\runtime312\python.exe" (
  set "PYEXE=D:\AI\AUTOlive\runtime312\python.exe"
) else (
  echo [FAIL] 未找到 runtime312\python.exe——请确认仓库根或 D:\AI\AUTOlive 布局。
  pause
  exit /b 1
)

"%PYEXE%" "%SCRIPT_DIR%release_menu.py" %*
set "RC=%ERRORLEVEL%"
echo.
echo 发版菜单退出（exit=%RC%）。
pause
exit /b %RC%
