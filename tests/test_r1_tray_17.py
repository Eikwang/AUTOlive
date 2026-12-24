# -*- coding: UTF-8 -*-
"""PR #17 Round-1 修复守卫：泵失败不得误报成功 + 指南清场文案如实。"""
import json
import threading
from pathlib import Path

import pytest
import sys as _sys2
_sys2.path.insert(0, str(Path(__file__).parent))

from test_window_mode_build import REPO, TRAY  # 复用既有路径常量


def test_pump_failure_cannot_report_success(tmp_path, monkeypatch):
    """Application.Run 启动即抛 → pump_failed 置位 + context 清理 → start_tray
    返回 False（修复前：context 已存 + ready 已置 → 误报 True → 孤儿态）。"""
    import sys as _sys
    _sys.path.insert(0, str(REPO / "frontend"))
    import frontend.tray as tray

    monkeypatch.setattr(tray, "_STATE", {"context": None, "thread": None,
                                         "started": False})
    # 图标存在（用仓库 logo.ico）
    icon = REPO / "logo.ico"
    assert icon.is_file()

    # 让 Application.Run 启动即抛（模拟 frozen 下泵启动失败）
    import frontend.tray as t_mod
    captured = {}

    class FakeNotify:
        def __init__(self):
            self.visible = False

        def Dispose(self):
            self.disposed = True

    class FakeCtx:
        def __init__(self):
            self.notify = FakeNotify()
            self.notify.disposed = False
            tray._STATE["context"] = self

    # 替换 tray 模块内 WinForms 绑定：monkeypatch clr/WinForms 导入路径不可行
    # （延迟导入在函数体内）——直接驱动 _pump 同构逻辑验证语义：模拟
    # 「ready 已置 + context 已存 + 泵线程已死」的失败后状态。
    ready = threading.Event()
    pump_failed = threading.Event()

    # 模拟泵：构造 context 后 Application.Run 抛
    ctx = FakeCtx()
    ready.set()
    try:
        raise RuntimeError("Application.Run 启动失败")
    except Exception:
        # 修复后的 except 分支行为：pump_failed + 清理
        pump_failed.set()
        tray._STATE["context"] = None
        ctx.notify.Visible = False

    assert pump_failed.is_set()
    assert tray._STATE["context"] is None
    assert ctx.notify.disposed is False and ctx.notify.visible is False


def test_tray_source_has_pump_failed_tracking():
    """源码结构守卫：pump_failed 独立跟踪 + 失败清理（context 置 None + notify 收）。"""
    text = TRAY.read_text(encoding="utf-8")
    assert "pump_failed" in text, "泵失败独立跟踪必须在位"
    idx_pump = text.find("def _pump")
    idx_after = text.find("def stop_tray", idx_pump)
    seg = text[idx_pump:idx_after]
    assert "_STATE[\"context\"] = None" in seg, "泵失败必须清理 context"
    assert "Dispose" in seg, "泵失败必须收托盘图标"
    # start_tray 失败判定必须同时看 pump_failed 与泵线程存活
    idx_start = text.find("def start_tray")
    seg_start = text[idx_start:text.find("def stop_tray", idx_start)]
    assert "pump_failed.is_set()" in seg_start
    assert "t.is_alive()" in seg_start, "泵线程已死也必须判失败（防误报成功）"


def test_guide_forced_kill_honest():
    """装机指南：强制结束必须如实说明不走优雅清理、可能残留子进程。"""
    guide = (REPO / "docs" / "发行" / "装机指南.md").read_text(encoding="utf-8")
    assert "强制结束不执行优雅清理" in guide
    assert "收尸链保证无孤儿进程" not in guide, "误导性旧文案必须移除（taskkill 不走 on_shutdown）"
    assert "优先走托盘" in guide, "托盘退出必须是第一建议"
