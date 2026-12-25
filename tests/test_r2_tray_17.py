# -*- coding: UTF-8 -*-
"""PR #17 Round-2 守卫重写：真驱 start_tray 泵失败/就绪路径（非同义反复）。"""
import sys
import threading
import types
from pathlib import Path

import pytest

import sys as _sys2
_sys2.path.insert(0, str(Path(__file__).parent))

from test_window_mode_build import REPO, TRAY  # noqa: E402


class FakeEvent:
    def __init__(self):
        self._handlers = []

    def __iadd__(self, h):
        self._handlers.append(h)
        return self

    def __isub__(self, h):
        try:
            self._handlers.remove(h)
        except ValueError:
            pass
        return self

    def fire(self, *a):
        for h in list(self._handlers):
            h(None, None)


def _build_fake_wf(idle=None, run=None, exit_fn=None):
    wfmod = types.ModuleType("System.Windows.Forms")
    wfmod.Application = types.SimpleNamespace(
        Idle=idle if idle is not None else FakeEvent(),
        Run=run or (lambda ctx: None),
        Exit=exit_fn or (lambda: None),
    )
    menu_items = types.SimpleNamespace(AddRange=lambda items: None)
    wfmod.ContextMenuStrip = lambda *a, **k: types.SimpleNamespace(Items=menu_items)
    wfmod.ToolStripMenuItem = lambda *a, **k: types.SimpleNamespace(
        Click=FakeEvent(), Text="")
    wfmod.ToolStripSeparator = object

    class _Notify:
        throw_in_ctor = False

        def __init__(self):
            self.Icon = None
            self.Text = ""
            self.Visible = False
            self.disposed = False
            self.DoubleClick = FakeEvent()
            if _Notify.throw_in_ctor:
                raise RuntimeError("气泡构造失败")

        def ShowBalloonTip(self, *a, **k):
            pass

        def Dispose(self):
            self.disposed = True

    wfmod.NotifyIcon = _Notify
    wfmod.ApplicationContext = object
    wfmod.ToolTipIcon = types.SimpleNamespace(Info=0)
    wfmod.MessageBox = types.SimpleNamespace(Show=lambda *a, **k: 1)
    wfmod.DialogResult = types.SimpleNamespace(OK=1)
    wfmod.MessageBoxButtons = types.SimpleNamespace(OKCancel=0)
    wfmod.MessageBoxIcon = types.SimpleNamespace(Question=0)
    wfmod.MessageBoxDefaultButton = types.SimpleNamespace(Button1=0)
    return wfmod


def _build_fake_sd():
    sd = types.ModuleType("System.Drawing")
    sd.Icon = types.SimpleNamespace(
        ExtractAssociatedIcon=lambda p: types.SimpleNamespace())
    return sd


def _register_fake_modules(wfmod, sd):
    sys.modules["System.Windows.Forms"] = wfmod
    win = types.ModuleType("System.Windows")
    win.Forms = wfmod
    sys.modules["System.Windows"] = win
    sys.modules["System.Drawing"] = sd
    syst = types.ModuleType("System")
    syst.Windows = win
    syst.Drawing = sd
    sys.modules["System"] = syst
    clr = types.ModuleType("clr")
    clr.AddReference = lambda name: None
    sys.modules["clr"] = clr
    pn = types.ModuleType("pythonnet")
    pn.load = lambda name: None
    sys.modules["pythonnet"] = pn


def _run_start_tray(monkeypatch, *, run=None, exit_fn=None, fire_idle_after=None,
                    pump_timeout=2.0, notify_ctor_raises=False):
    idle = FakeEvent()
    wfmod = _build_fake_wf(idle=idle, run=run, exit_fn=exit_fn)
    if notify_ctor_raises:
        wfmod.NotifyIcon.throw_in_ctor = True
    sd = _build_fake_sd()
    _register_fake_modules(wfmod, sd)
    # T7b 污染纪律（2026-12-25 批补刀）：frontend* 模块键快照恢复 + sys.path
    # 还原——此处裸 del sys.modules['frontend*']（fresh import 需求）会把
    # frontend.main 换成新副本且不还原，后续测试对 "frontend.main.<attr>" 的
    # monkeypatch 全部落在新副本上，而既有类对象（AutoliveApp 等）仍解析原
    # 模块全局——test_status_bar 报警桩脱靶全量红即此（幽灵模块=幽灵类同构
    # 教训，2026-10-29 gsv 崩穿先例）。REPO/frontend 的 sys.path 插入同理，
    # 不移除会让裸名导入链分叉。
    _saved_front = {k: v for k, v in sys.modules.items() if k.startswith("frontend")}
    _path_entry = str(REPO / "frontend")
    _had_path = _path_entry in sys.path
    try:
        for m in _saved_front:
            del sys.modules[m]
        if not _had_path:
            sys.path.insert(0, _path_entry)
        import frontend.tray as tray
        monkeypatch.setattr(tray, "_STATE",
                            {"context": None, "thread": None, "started": False})
        diags = []
        monkeypatch.setattr(tray, "_diag", lambda m: diags.append(m))
        if fire_idle_after is not None:

            def fire_later():
                threading.Event().wait(fire_idle_after)
                idle.fire()
                if exit_fn:
                    exit_fn()

            threading.Thread(target=fire_later, daemon=True).start()
        ok = tray.start_tray(on_show=lambda: None, on_exit=lambda: None,
                             icon_path=REPO / "logo.ico", pump_ready_timeout=pump_timeout)
        print("DIAGS:", diags, "ok:", ok)
        return ok, dict(tray._STATE), diags, wfmod
    finally:
        for m in ("System.Windows.Forms", "System.Windows", "System.Drawing",
                  "System", "clr", "pythonnet"):
            sys.modules.pop(m, None)
        if not _had_path and _path_entry in sys.path:
            sys.path.remove(_path_entry)
        # 原模块对象身份还原（fresh import 期间产生的新副本键一并覆盖回快照）
        for k, v in _saved_front.items():
            sys.modules[k] = v


def test_run_failure_after_context_returns_false(monkeypatch):
    def run_raises(ctx):
        raise RuntimeError("Application.Run 启动失败")

    ok, state, diags, wf = _run_start_tray(monkeypatch, run=run_raises)
    assert ok is False, "泵启动失败必须 False（不得误报成功）"
    assert state["started"] is False
    assert state["context"] is None, "泵失败必须清理 context"
    assert any("失败" in d for d in diags)


def test_context_build_failure_returns_false(monkeypatch):
    ok, state, diags, wf = _run_start_tray(monkeypatch, notify_ctor_raises=True)
    assert ok is False
    assert state["started"] is False


def test_idle_never_fired_times_out_false(monkeypatch):
    run_block = threading.Event()

    def run_pump(ctx):
        run_block.wait(10)

    def exit_fn():
        run_block.set()

    ok, state, diags, wf = _run_start_tray(
        monkeypatch, run=run_pump, exit_fn=exit_fn, pump_timeout=0.4)
    assert ok is False, "Idle 未触发不得判就绪"
    assert state["started"] is False


def test_idle_fired_pump_alive_returns_true(monkeypatch):
    run_block = threading.Event()

    def run_pump(ctx):
        run_block.wait(15)

    def exit_fn():
        run_block.set()

    ok, state, diags, wf = _run_start_tray(
        monkeypatch, run=run_pump, exit_fn=exit_fn, fire_idle_after=0.4,
        pump_timeout=5.0)
    assert ok is True, "泵正常+Idle 触发必须成功（正路）"
    assert state["started"] is True


def test_idle_signal_gates_readiness_source():
    text = TRAY.read_text(encoding="utf-8")
    idx_ctor = text.find('_STATE["context"] = self')
    idx_idle = text.find("def _on_pump_idle")
    assert idx_idle > idx_ctor > 0
    seg_ctor = text[idx_ctor:idx_idle]
    assert "ready.set()" not in seg_ctor, "构造尾部不得置就绪（竞态防线）"
    assert "wf.Application.Idle += _on_pump_idle" in text, "Idle 门控注册在位"


def test_pump_failure_cleanup_source():
    text = TRAY.read_text(encoding="utf-8")
    idx_pump = text.find("def _pump")
    seg = text[idx_pump:text.find("t = threading.Thread", idx_pump)]
    assert "pump_failed.set()" in seg
    assert '_STATE["context"] = None' in seg
    assert "Dispose" in seg
