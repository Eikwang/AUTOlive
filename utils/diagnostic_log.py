# -*- coding: UTF-8 -*-
"""诊断模式日志支持（2026-12-31 诊断日志批次）。

两件事：
1. :func:`is_diagnostic_mode` —— 诊断模式判定：Scripts/installer/
   diagnostic_mode.bat 源码链启动时置 ``AUTOLIVE_DIAGNOSTIC=1``；主程序
   bootstrap_shared 据此加装 DEBUG 级详细 sink（log/diagnostic/autolive_full.log）。
2. :func:`install_diagnostic_sink` —— 详细文件 sink：比 webui.log 多模块:
   函数:行号 + 线程/进程 ID，DEBUG 全量。供排查 BUG 时对照时间线
   （webui.log 仍为简洁口径不动）。

本模块不依赖 config/NiceGUI，可独立单测（无副作用导入）。
"""

import os

from loguru import logger

# 诊断模式环境变量（diagnostic_mode.bat 置位；主程序只读）
DIAGNOSTIC_ENV_KEY = "AUTOLIVE_DIAGNOSTIC"

# 诊断详细日志目录（webui.log 同级：log/diagnostic/）
DIAGNOSTIC_LOG_SUBDIR = "diagnostic"

# 防重复安装标记（loguru 同进程单例；NiceGUI script-mode 重入时翻倍=日志风暴）
_SINK_MARKER = "_autolive_diagnostic_sink_installed"

# 详细格式：模块:函数:行号 + 线程/进程，DEBUG 全量（webui.log 默认格式不带
# 定位信息，排查跨模块时序问题时不够用）
_DIAG_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | "
    "{name}:{function}:{line} | T{thread.id}/P{process} | {message}"
)


def is_diagnostic_mode() -> bool:
    """诊断模式判定（诊断启动器置 AUTOLIVE_DIAGNOSTIC=1）。"""
    return os.environ.get(DIAGNOSTIC_ENV_KEY, "").strip() == "1"


def install_diagnostic_sink(log_dir) -> str:
    """加装诊断 DEBUG 详细文件 sink。返回日志文件绝对路径；重复调用幂等。

    失败（磁盘/权限等）返回空串——诊断日志属增强件，绝不阻断启动。
    """
    if getattr(logger, _SINK_MARKER, False):
        return ""
    try:
        log_dir = os.path.abspath(str(log_dir))
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, DIAGNOSTIC_LOG_SUBDIR, "autolive_full.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        logger.add(
            path,
            level="DEBUG",
            format=_DIAG_FORMAT,
            rotation="50 MB", retention=30, encoding="utf-8",
            enqueue=True, backtrace=True, diagnose=False,
        )
        setattr(logger, _SINK_MARKER, True)
        return path
    except Exception:
        return ""
