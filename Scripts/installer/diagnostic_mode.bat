@echo off
rem ============================================================
rem AUTOlive 诊断模式启动器（④安装器化 4a）
rem   源码链回退：runtime312\python.exe webui.py（与主程序共用配置/模型）
rem   供「AUTOlive 诊断模式」快捷方式调用（.lnk WindowStyle=7 最小化本控制台）
rem   环境准备对齐 start_autolive.bat：把捆绑 runtime312/ffmpeg 前插进 PATH
rem   （干净装机无全局 ffmpeg——缺此前插，主进程拿不到 ffmpeg，内置播放器
rem   MP3 与 Edge-TTS 转换均会失败）
rem ============================================================
setlocal
set "AUTOLIVE_HOME=%~dp0"
cd /d "%AUTOLIVE_HOME%"

set "RT=%~dp0runtime312"
if not exist "%RT%\python.exe" (
    echo [FAIL] 未找到捆绑运行时 %RT%\python.exe——请在标准解压布局的安装根运行。
    pause
    exit /b 1
)
set "PATH=%RT%;%RT%\Scripts;%RT%\Library\bin;%RT%\ffmpeg\bin;%PATH%"

"%RT%\python.exe" webui.py
