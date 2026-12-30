# -*- coding: UTF-8 -*-
"""托盘最小化（发行线第二批批 3，4e）——父进程 NotifyIcon 托盘管理器。

pythonnet WinForms NotifyIcon（零新增依赖，AUTO-8 §2.1 方案 B）：专用线程跑
Application.Run 消息泵，主进程不阻塞。菜单「显示 AUTOlive」→ WindowProxy.show
（method_queue 跨进程），「退出 AUTOlive…」→ 中文确认弹窗（关窗确认英文弹窗
挂账按托盘语义闭环：托盘模式关窗=隐藏无确认，确认仅在显式退出时出现且为中文）
→ 直接 stop_and_exit 收尸链（2026-12-30 修正：WindowProxy.destroy 会
被子进程 closing 否决同步取消，destroy 链走不通——见 frontend/main._on_exit）。

尖刀实证（2026-12-23，AUTO-8 §2.3 两不确定点）：
- Scripts/spike_tray_close.py：WebView2 closing 否决——`window.native.Hide()`
  直调 + return False 全链 PASS（否决/隐藏/show 复现/二次否决/destroy）；
  **pywebview 包装的 window.hide() 在 FormClosing 内嵌套 Control.Invoke 死锁，
  禁用**（本模块 Show/Exit 全走托盘线程直调，不触碰该坑）；
- Scripts/spike_tray_notifyicon.py：logo.ico 加载、中文菜单、气泡、专用线程
  消息泵、Application.Exit 干净退出 PASS。

pythonnet/WinForms 全部延迟导入（函数内）——源码模式与守卫测试 import 本模块
零副作用，绝不触碰 CLR。
"""
from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path

from utils.my_log import logger   # loguru——webui.log 持久 sink（stderr spec 会被窗口子进程 truncate）

def _diag(msg):
    # frozen 可见性双通道：loguru → webui.log（持久）+ stderr spec（易被子进程
    # truncate，仅防御性保留）
    print(f"[tray] {msg}", file=sys.stderr, flush=True)
    logger.error(f"[tray] {msg}")

MENU_SHOW = "显示 AUTOlive"
MENU_EXIT = "退出 AUTOlive…"
EXIT_CONFIRM = "确定要退出 AUTOlive 吗？\n\n正在运行的任务将停止，服务一并关闭。"
EXIT_CONFIRM_TITLE = "退出 AUTOlive"
BALLOON_TITLE = "AUTOlive"
BALLOON_TEXT = "AUTOlive 仍在运行——关闭窗口只是最小化到托盘，双击图标或右键可恢复。"

_STATE = {"context": None, "thread": None, "started": False}


def start_tray(on_show, on_exit, icon_path: str | Path | None,
               pump_ready_timeout: float = 5.0) -> bool:
    """启动托盘（在调用线程阻塞等待泵就绪，主流程可同步判定成败）。

    on_show：托盘「显示」回调（恢复主窗口）；on_exit：确认后的退出回调
    （销毁主窗口走退出链）。任一失败返回 False（调用方回退旧关窗语义）。
    幂等：已启动时直接返回 True。
    """
    if _STATE["started"]:
        return True
    if not icon_path or not Path(icon_path).is_file():
        _diag(f"图标缺失（{icon_path}）——托盘不启动")
        return False
    try:
        try:
            import pythonnet
            pythonnet.load("netfx")   # frozen 下显式加载（幂等；已加载则 no-op）
        except Exception as load_err:
            _diag(f"pythonnet.load(netfx) 失败（继续尝试默认加载）: {load_err}")
        import clr  # noqa: F401  延迟导入：只有真要挂托盘才进 CLR
        clr.AddReference("System.Windows.Forms")
        clr.AddReference("System.Drawing")
        import System.Drawing as sd
        import System.Windows.Forms as wf
    except Exception as e:
        _diag(f"pythonnet/WinForms 加载失败——托盘不启动: {e}")
        return False

    ready = threading.Event()
    pump_failed = threading.Event()   # 泵启动/运行失败独立跟踪——与「就绪」分离

    class _TrayContext(wf.ApplicationContext):
        """NotifyIcon + 显示/退出菜单（右键 + 双击恢复）。"""

        def __init__(self):
            super().__init__()
            self.menu = wf.ContextMenuStrip()
            item_show = wf.ToolStripMenuItem(MENU_SHOW)
            item_exit = wf.ToolStripMenuItem(MENU_EXIT)
            item_show.Click += self._on_show
            item_exit.Click += self._on_exit
            self.menu.Items.AddRange([item_show, wf.ToolStripSeparator(), item_exit])
            self.notify = wf.NotifyIcon()
            self.notify.Icon = sd.Icon.ExtractAssociatedIcon(str(icon_path))
            self.notify.Text = "AUTOlive 正在运行"
            self.notify.Visible = True
            self.notify.ContextMenuStrip = self.menu
            self.notify.DoubleClick += self._on_show
            self.notify.ShowBalloonTip(1200, BALLOON_TITLE, BALLOON_TEXT,
                                       wf.ToolTipIcon.Info)
            _STATE["context"] = self

            def _on_pump_idle(sender, args):
                # 泵真正运转（首帧空闲）才算就绪——构造完成 ≠ Application.Run
                # 已开跑（Round-2 竞态：Run 启动即抛时主线程会在此误报成功）
                try:
                    wf.Application.Idle -= _on_pump_idle
                except Exception:
                    pass
                ready.set()

            wf.Application.Idle += _on_pump_idle

        def _on_show(self, sender, args):
            try:
                on_show()
            except Exception as e:
                logger.warning(f"[tray] 显示失败: {e}")

        def _on_exit(self, sender, args):
            try:
                # 中文确认仅在显式退出时出现（批 3 挂账闭环：关窗=隐藏无确认）
                choice = wf.MessageBox.Show(EXIT_CONFIRM, EXIT_CONFIRM_TITLE,
                                            wf.MessageBoxButtons.OKCancel,
                                            wf.MessageBoxIcon.Question,
                                            wf.MessageBoxDefaultButton.Button1)
                if choice != wf.DialogResult.OK:
                    return
            except Exception as e:
                logger.warning(f"[tray] 退出确认弹窗失败（按确认处理）: {e}")
            try:
                self.notify.Visible = False
                self.notify.Dispose()
            except Exception:
                pass
            try:
                on_exit()
            except Exception as e:
                logger.warning(f"[tray] 退出回调失败: {e}")
            finally:
                wf.Application.Exit()

    def _pump():
        try:
            ctx = _TrayContext()
            wf.Application.Run(ctx)
            logger.info("[tray] 托盘消息泵退出")
        except Exception as e:
            _diag(f"消息泵异常退出: {e}")
            pump_failed.set()
            # 失败清理：托盘图标不得残留（否则用户看到一个死托盘）
            try:
                ctx = _STATE.get("context")
                if ctx is not None:
                    ctx.notify.Visible = False
                    ctx.notify.Dispose()
            except Exception:
                pass
            _STATE["context"] = None
        finally:
            ready.set()

    t = threading.Thread(target=_pump, daemon=True, name="autolive-tray")
    t.start()
    if not ready.wait(pump_ready_timeout):
        _diag("托盘泵 5s 未就绪——托盘不启用")
        return False
    if pump_failed.is_set():
        _diag("托盘泵启动失败——托盘不启用")
        return False
    if _STATE["context"] is None:
        _diag("托盘上下文未创建——托盘不启用")
        return False
    # 上下文已就绪但泵线程已死（Application.Run 启动即抛但 pump_failed 未及
    # 置位的窗口）——同样视为失败，绝不误报成功（误报=关窗隐藏却无托盘的孤儿态）
    if not t.is_alive():
        _diag("托盘泵线程已退出（启动后即死）——托盘不启用")
        return False
    _STATE["thread"] = t
    _STATE["started"] = True
    logger.info("[tray] 托盘已启用（显示/退出菜单，双击恢复窗口）")
    print("[tray] enabled", file=sys.stderr, flush=True)
    return True


def stop_tray() -> None:
    """收托盘图标（父进程退出路径兜底；正常退出链经托盘「退出」自会收）。"""
    ctx = _STATE.get("context")
    if ctx is not None:
        try:
            ctx.notify.Visible = False
            ctx.notify.Dispose()
        except Exception:
            pass
        try:
            import System.Windows.Forms as wf
            wf.Application.Exit()
        except Exception:
            pass
    _STATE["context"] = None
    _STATE["started"] = False
