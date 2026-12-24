# -*- coding: utf-8 -*-
"""显示画面输出预设守卫（2026-12-24 批次，用户定案：横屏/竖屏 × 1080P/2K）。

覆盖：
1. 四预设组合（1920×1080 / 2560×1440 / 1080×1920 / 1440×2560）下合成层
   输出恒画布尺寸（含 2K；旁路语义不含在 apply 中——apply 恒画布尺寸
   既有守卫见 test_canvas_compositor.py）
2. 旁路保底适配：合成层 disabled（初始化失败占位/自动旁路同形态）时
   fit_fallback 仍输出画布尺寸——虚拟摄像头设备分辨率不随素材原生尺寸漂移
   （AUTO-10 调查结论：旁路帧原生直出会让设备漂到素材分辨率=竖屏模糊病灶）
3. pristine：fit_fallback 不修改输入帧（GAZE_TIMING_PLAN T1/X1 纪律）
4. stats() 暴露 fallback 计数（旁路可观测面）
5. 前端源码守卫：预设表四组合+默认项、canvas_w/h 落盘接线、重启生效提示、
   合成层禁用告警
6. 启动链下发守卫：--canvas-w/h 缺省=历史行为 1280×720（存量用户行为不变）
7. ring 槽容量守卫：2K 帧不超 MAX_SLOT_BYTES

环境注记：合成器用 cv2（RealFace runtime 解释器环境）；主环境无 cv2 时
后端用例整类 skip（先例 test_canvas_compositor.py——合成器单元验证在
runtime 环境补跑）。
"""
import os
import sys
from pathlib import Path

import numpy as np
import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_FRONTEND_TAB = _ROOT / "frontend" / "ui" / "tabs" / "visual_body.py"
_FRONTEND_MAIN = _ROOT / "frontend" / "main.py"
_RENDER_LOOP = _ROOT / "realface" / "realtime_serve" / "render_loop.py"
_SERVICE_MAIN = _ROOT / "realface" / "realtime_serve" / "main.py"

cv2 = pytest.importorskip("cv2", reason="合成器依赖 cv2（runtime 解释器环境）")
from realface.realtime_serve.canvas_compositor import CanvasCompositor


# 四预设组合（用户定案：方向横/竖 × 分辨率 1080P/2K）
_COMBOS = [(1920, 1080), (2560, 1440), (1080, 1920), (1440, 2560)]


def _frame(w=640, h=360):
    return (np.random.rand(h, w, 3) * 255).astype(np.uint8)


class TestPresetCanvasOutput:
    """四预设下合成层输出恒画布尺寸（统一画布政策 × 显示画面设定）。"""

    @pytest.mark.parametrize("cw,ch", _COMBOS)
    def test_apply_canvas_sized_for_preset(self, cw, ch):
        comp = CanvasCompositor(cw, ch)
        out = comp.apply(_frame(), "seg")
        assert out.shape == (ch, cw, 3)


class TestBypassFallbackFit:
    """旁路保底：合成层旁路帧仍被适配到画布尺寸（设备分辨率承诺）。"""

    @pytest.mark.parametrize("cw,ch", _COMBOS)
    def test_fallback_fit_canvas_sized(self, cw, ch):
        comp = CanvasCompositor(cw, ch, enabled=False)
        out = comp.fit_fallback(_frame())
        assert out.shape == (ch, cw, 3)

    def test_fallback_centered_contain(self):
        """contain 等比适配：16:9 帧进竖屏画布=居中+深色底填充（等比不拉伸）。"""
        comp = CanvasCompositor(1080, 1920, enabled=False)
        frame = np.full((1080, 1920, 3), 200, dtype=np.uint8)
        out = comp.fit_fallback(frame)
        # 1920×1080 → scale=min(1080/1920,1920/1080)=0.5625 → 1080×607 居中
        assert out[960, 540, 0] > 100      # 中心=源帧
        assert out[10, 540, 0] == 32       # 顶部=深色底 BGR(32,24,24)
        assert out[10, 540, 2] == 24

    def test_fallback_canvas_sized_passthrough(self):
        """已是画布尺寸的旁路帧=直通（零成本，同 apply 豁免语义）。"""
        comp = CanvasCompositor(1280, 720, enabled=False)
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        assert comp.fit_fallback(frame) is frame

    def test_fallback_does_not_mutate_input(self):
        """pristine 纪律：fit_fallback 不得修改输入帧（回绕漂移防复发）。"""
        comp = CanvasCompositor(1440, 2560, enabled=False)
        frame = _frame()
        snapshot = frame.copy()
        for _ in range(3):
            comp.fit_fallback(frame)
        assert np.array_equal(frame, snapshot)

    def test_fallback_count_in_stats(self):
        comp = CanvasCompositor(1280, 720, enabled=False)
        comp.fit_fallback(_frame())
        comp.fit_fallback(_frame())
        assert comp.stats()["fallback"] == 2

    def test_auto_bypassed_comp_fallback_available(self, tmp_path):
        """自动旁路（连续异常熔断）后 fit_fallback 仍可用——渲染层以它保底。"""
        comp = CanvasCompositor(1280, 720, character_dir=str(tmp_path))

        def _boom(frame, seg):
            raise RuntimeError("注入异常")

        comp._seg_config = _boom
        frame = np.zeros((256, 256, 3), dtype=np.uint8)
        for _ in range(comp.MAX_CONSECUTIVE_ERRORS + 1):
            comp.apply(frame, "segX")
        assert comp.enabled is False
        out = comp.fit_fallback(frame)
        assert out.shape == (720, 1280, 3)


class TestRingSlotCapacity:
    """ring 槽容量守卫：2K 帧（2560×1440 / 1440×2560）不超 MAX_SLOT_BYTES。"""

    def test_max_slot_fits_2k(self):
        from realface.realtime_serve.frame_ring import MAX_SLOT_BYTES
        assert MAX_SLOT_BYTES >= 2560 * 1440 * 3


# ================= 前端/启动链源码守卫（先例 test_visual_body_review_1031） =================

class TestFrontendWiring:
    def test_display_presets_table(self):
        """预设表：default+四组合键名与四组分辨率数值齐全。"""
        src = _FRONTEND_TAB.read_text(encoding="utf-8")
        for key in ("default", "landscape_1080p", "landscape_2k",
                    "portrait_1080p", "portrait_2k"):
            assert key in src, f"预设键缺失: {key}"
        for pair in ("1920, 1080", "2560, 1440", "1080, 1920", "1440, 2560"):
            assert pair in src, f"预设分辨率缺失: {pair}"

    def test_display_persist_canvas_keys(self):
        """设定值落 realface_realtime.canvas_w/canvas_h（后端已消费键——单一来源）。"""
        src = _FRONTEND_TAB.read_text(encoding="utf-8")
        assert '"realface_realtime", "canvas_w"' in src
        assert '"realface_realtime", "canvas_h"' in src

    def test_display_restart_effective_hint(self):
        """UI 提示重启生效（canvas 在推理进程启动编排时下发=需重启语义）。"""
        src = _FRONTEND_TAB.read_text(encoding="utf-8")
        assert "重启" in src and "生效" in src

    def test_composite_disabled_warning(self):
        """合成层禁用态（composite_enabled=false）显式告警——设定不生效可解释。"""
        src = _FRONTEND_TAB.read_text(encoding="utf-8")
        assert "composite_enabled" in src

    def test_launch_chain_legacy_default(self):
        """存量缺省=1280×720（行为不突变）；下发接线不回退。"""
        src = _FRONTEND_MAIN.read_text(encoding="utf-8")
        assert 'ed_cfg.get("canvas_w", 1280)' in src
        assert 'ed_cfg.get("canvas_h", 720)' in src


class TestBackendWiring:
    def test_render_loop_bypass_uses_fit_fallback(self):
        """渲染层旁路分支调用 fit_fallback（设备分辨率承诺的实现点）。"""
        src = _RENDER_LOOP.read_text(encoding="utf-8")
        assert "return comp.fit_fallback(frame)" in src

    def test_render_loop_explicit_off_keeps_native(self):
        """显式 --no-composite（comp is None）保持原生直出（上游语义不变）。"""
        src = _RENDER_LOOP.read_text(encoding="utf-8")
        assert "if comp is None:" in src

    def test_main_init_failure_degraded_placeholder(self):
        """合成器构造失败→降级占位（enabled=False）而非 None——旁路仍适配画布。"""
        src = _SERVICE_MAIN.read_text(encoding="utf-8")
        assert "enabled=False" in src
