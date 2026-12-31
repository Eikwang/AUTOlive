# -*- coding: UTF-8 -*-
"""训练管线步骤运行日志落盘（2026-12-31 诊断日志批次）。

背景（1.3.2 装机排查实证）：train_voice_pipeline / train_rvc_pipeline 的
步骤子进程 stdout 只累积进内存 log_lines（页面展示用），webui.log 仅一行
截断的"执行: ..."——步骤真实输出（模型加载、报错 traceback、进度）全
不可回溯，训练失败时无法事后取证。本模块把步骤输出逐行落盘到
``log/train/<管线>_<实验名>_<脚本>_<时间戳>.log``，失败时再把尾部摘录
升格 ERROR 进 logger（webui.log / 诊断详细 sink 均可见）。

文件 IO 全程 try/except 静默降级——日志落盘失败绝不阻断训练。
"""

import os
import time
from typing import List, Optional


class StepRunLog:
    """单个训练步骤的运行日志文件（追加写，逐行）。

    用法：_run 拉起子进程前构造，stdout 每行 :meth:`write_line`，
    finally 里 :meth:`close`。文件名携带管线标签/实验名/入口脚本/启动
    时间，同一实验反复重跑不互相覆盖。
    """

    def __init__(self, tag: str, exp_name: str, cmd: list):
        self.path = ""
        self._f = None
        try:
            script = next(
                (os.path.basename(str(c)) for c in cmd if str(c).endswith(".py")),
                "step")
            script = os.path.splitext(script)[0]
            log_dir = os.path.join("log", "train")
            os.makedirs(log_dir, exist_ok=True)
            self.path = os.path.join(
                log_dir, f"{tag}_{exp_name}_{script}_"
                         f"{time.strftime('%Y%m%d_%H%M%S')}.log")
            self._f = open(self.path, "a", encoding="utf-8", errors="replace")
            self._f.write(f"===== {time.strftime('%Y-%m-%d %H:%M:%S')} "
                          f"{' '.join(str(c) for c in cmd)} =====\n")
            self._f.flush()
        except Exception:
            self._f = None
            self.path = ""

    def write_line(self, line: str):
        if not self._f:
            return
        try:
            self._f.write(line.rstrip() + "\n")
            self._f.flush()
        except Exception:
            self._f = None
            self.path = ""

    def close(self):
        try:
            if self._f:
                self._f.close()
        except Exception:
            pass
        self._f = None


def failure_tail(log_lines: List[str], path: str, keep: int = 15) -> str:
    """步骤失败摘要：尾部输出 + 落盘文件路径（供 logger.error 单条记录）。

    ``log_lines`` 是管线内存缓冲（已被 _run 截断到最近 800 行）；为空时
    只回文件路径——落盘文件始终比内存缓冲全。
    """
    tail = [ln for ln in log_lines[-keep:] if ln.strip()]
    parts = [f"（完整输出: {path}）" if path else "（步骤输出未落盘）"]
    if tail:
        parts.append(" | ".join(tail))
    return "\n".join(parts)
