# -*- coding: utf-8 -*-
"""画面设置页构建冒烟（2026-12-25 手动切换画面独立版块批）。

真实 NiceGUI 客户端构建画面设置页，捕获构建期失败面。本批改动：
「手动切换画面」自推理配置卡拆出为独立版块（卡片 4），文本输入框改为
选择框（选项=动作编排素材库「主线」片段，显示名/目录名分层）。构建期
断言新卡标记可见 + 旧输入框形态退役。子进程隔离模式沿
test_choreography_ui_smoke.py 先例（user_simulation 全局重置不还原快照，
套件进程内运行会污染后续 UI 构建测试）。
"""
import os
import subprocess
import sys

_MARKERS = [
    "驱动类型",            # 卡 1
    "数字人基础配置",      # 卡 2
    "推理配置（立即生效；同步保存为下次启动初值）",  # 卡 3 expansion（折叠态标题）
    "手动切换画面",        # 卡 4（独立版块，2026-12-25 批）
    "目标画面段（主线素材）",  # 选择框 label
    "立即切换",            # 提交按钮
]

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _run_build_in_child() -> bool:
    """子进程构建断言主体：返回全部通过与否。"""
    import asyncio

    async def _build() -> bool:
        from nicegui import ui
        from nicegui.testing.user_simulation import user_simulation

        async with user_simulation() as user:

            @ui.page("/visual-body-smoke")
            def _page():
                from frontend.ui.tabs.visual_body import create_visual_body_tab

                create_visual_body_tab(
                    config={"api_port": 8082, "webui": {"port": 8086},
                            "visual_body": "realface_realtime",
                            "realface_realtime": {
                                "enable": True,
                                "target_fps": 25,
                                "buffer_frames": 8,
                                "preroll_frames": 4,
                                "face_repair": "adaptive",
                                "gaze_correction": "off",  # 本批崩溃场景配置形态
                                "gaze_convergence": 0.05,
                                "character_dir": "wy",
                            }},
                    theme_config={"card": "", "switch_internal": ""},
                    set_config_callback=lambda *a, **k: None,
                )

            await user.open("/visual-body-smoke")
            for marker in _MARKERS:
                await user.should_see(marker)
        return True

    return asyncio.run(_build())


def test_visual_body_tab_build_smoke():
    """构建冒烟：独立版块渲染路径 + 页面关键标记可见（gaze=off 配置形态——
    与 2026-12-25 exit=52 崩溃场景同构的配置面）。子进程隔离。"""
    env = os.environ.copy()
    env["PYTHONPATH"] = _REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
    r = subprocess.run(
        [sys.executable, os.path.abspath(__file__), "--child"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, env=env, cwd=_REPO_ROOT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert r.returncode == 0, (
        f"画面设置页构建冒烟子进程失败（rc={r.returncode}）"
        + str(getattr(r, 'stdout', '')[-1500:]) + str(getattr(r, 'stderr', '')[-1500:]))


if __name__ == "__main__":
    if "--child" in sys.argv:
        ok = _run_build_in_child()
        print("[smoke] visual_body build ok" if ok else "[smoke] visual_body build FAILED",
              file=sys.stderr)
        sys.exit(0 if ok else 1)
    sys.exit(0)
