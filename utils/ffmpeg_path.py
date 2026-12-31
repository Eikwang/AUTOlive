# -*- coding: UTF-8 -*-
"""ffmpeg 可执行文件统一解析（2026-12-31 收敛批次）。

全项目唯一规范位置：仓库根 ``runtime312\\ffmpeg\\bin``（所有启动器
start_autolive.bat / 启动程序.bat / diagnostic_mode.bat / webui.py 的 PATH
前插目录；其余 ffmpeg 副本——runtime312\\Library\\bin、apps\\rvc——已删除）。

职责边界：
- 代码内显式 subprocess 调用 ffmpeg 的第一方代码，一律经 :func:`ffmpeg_exe`
  解析（train_process_utils、realface_realtime 链等）；
- 依赖 PATH 隐式解析的库内调用（pydub 解码、ffmpeg-python、上游 vendored
  apps：GPT-SoVITS/RVC/AICoverGen），由启动器把规范目录排在 PATH 前列保证
  命中同一份二进制。
"""

import os
import shutil

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# 规范 ffmpeg 目录（与启动器 PATH 注入的 FFMPEG_PATH 同源）
FFMPEG_BIN_DIR = os.path.join(_REPO_ROOT, "runtime312", "ffmpeg", "bin")


def ffmpeg_exe() -> str:
    """返回 ffmpeg 可执行文件绝对路径。

    候选链：仓库规范位置 → shutil.which（外部环境兜底）。全缺失时返回裸名
    "ffmpeg"，让 subprocess 报出系统级的"找不到命令"而非本模块误报。
    """
    name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    cand = os.path.join(FFMPEG_BIN_DIR, name)
    if os.path.isfile(cand):
        return cand
    found = shutil.which(name)
    return found or name
