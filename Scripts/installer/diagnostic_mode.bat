@echo off
rem ============================================================
rem AUTOlive 诊断模式启动器（④安装器化批 4a）
rem   源码链回退：runtime312\python.exe webui.py（与主程序共用配置/模型）
rem   供「AUTOlive 诊断模式」快捷方式调用（.lnk WindowStyle=7 最小化本控制台）
rem   环境准备对齐 start_autolive.bat：捆绑 runtime312/ffmpeg 前插进 PATH
rem   （干净装机无全局 ffmpeg——缺此前插，主进程拿不到 ffmpeg，内置播放器
rem   MP3 与 Edge-TTS 转换均会失败）+ KMP 重复运行时开关（start_autolive.bat:23
rem   同款——OpenMP 双载崩溃在 asr_engine 兜底前发生，须在 python 启动前置）
rem   编码说明：cmd.exe 按控制台码页解码批处理（zh-CN=936），本文件存 GB18030
rem   与 start_autolive.bat 一致；勿转存 UTF-8（中文提示会乱码）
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
set "PATH=%RT%;%RT%\Scripts;%RT%\ffmpeg\bin;%RT%\Library\bin;%PATH%"
rem 诊断模式标识：主程序据此加装 DEBUG 详细日志（log/diagnostic/autolive_full.log，
rem 带模块:函数:行号+线程/进程），训练管线步骤输出另落 log/train/ —— webui.log 简洁口径不变
set AUTOLIVE_DIAGNOSTIC=1
SET KMP_DUPLICATE_LIB_OK=TRUE

"%RT%\python.exe" webui.py
