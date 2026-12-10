# -*- coding: UTF-8 -*-
"""尖刀验证（T1）v2：frozen 特有 ImportError 定位取证版。

v1 结论：stdout 规格文件探针成立（frozen 禁控制台下 print 落盘）；同链路源码态全绿；
frozen 态在 core.app.native 链抛空消息 ImportError。v2 全 traceback 取证。
"""
import multiprocessing
import sys
import traceback
from pathlib import Path

multiprocessing.freeze_support()  # 义务：启动入口最前

IS_FROZEN = "__compiled__" in globals() or getattr(sys, "frozen", False)
BASE = Path(sys.executable).parent.resolve() if IS_FROZEN else Path(__file__).parent.resolve()
MARK = BASE / "spike_markers"
MARK.mkdir(exist_ok=True)


def mark(name: str, text: str = "1") -> None:
    try:
        (MARK / name).write_text(text, encoding="utf-8")
    except Exception:
        pass


def step(name: str, fn):
    """分步执行：失败写全 traceback 标记后继续（不中断取证）。"""
    try:
        fn()
        mark(f"ok_{name}")
    except Exception:
        mark(f"err_{name}", traceback.format_exc())


print("[spike] stdout 规格文件探针 v3", flush=True)
mark(f"entry_{__name__}")  # 取证：主模块与 spawn 子进程各自的 __name__（义务 47 机制定死）


def _import_core():
    import nicegui
    mark("nicegui_version", str(getattr(nicegui, "__version__", "?")))
    from nicegui import core
    return core


_core_holder = {}


def _native_attr():
    core = _core_holder["core"]
    n = core.app.native
    mark("native_type", type(n).__name__)


def _window_args():
    _core_holder["native"].window_args["confirm_close"] = True


def _on_shown():
    _core_holder["native"].on("shown", lambda *a, **k: mark("shown"))


def _bind():
    from nicegui import core
    _core_holder["core"] = core
    _core_holder["native"] = core.app.native


step("import_core", _bind)
step("native_attr", _native_attr)
step("window_args", _window_args)
step("on_shown", _on_shown)

try:
    from nicegui import ui

    ui.label("尖刀验证 spike_native v3——窗口可出现即 pywebview frozen 链成立")
    mark("ui_ok")


    def _on_startup() -> None:
        mark("server_up")


    _core_holder["core"].app.on_startup(_on_startup)

    if __name__ == "__main__":  # 拦 spawn 子进程 __mp_main__ 重入（义务 47 配套）
        ui.run(
            host="127.0.0.1",
            port=8123,
            title="尖刀验证",
            window_size=(800, 600),
            reload=False,
            show=False,
            favicon=str(BASE / "logo.ico"),
        )
    else:
        mark("skipped_run_not_main", __name__)
except Exception:
    mark("main_error", traceback.format_exc())
    # 兜底弹窗（无控制台下可见）
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, traceback.format_exc()[-1500:], "尖刀失败", 0x10)
    except Exception:
        pass
    sys.exit(1)
