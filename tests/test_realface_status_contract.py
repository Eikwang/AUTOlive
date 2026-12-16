# -*- coding: utf-8 -*-
"""/status 契约测试（2026-12-09 劣化探针批次 T4/E6）。

锁定 T1 新增字段的 additive-only 契约（EMBEDDING.md：GET /status 只增不改）：
- runtime_s：服务运行秒数（数值）
- degrade_state：∈ normal|off（无检测器=off）+ degrade_* 快照字段
- 既有字段保持：underruns/buffer_depth/seg_chunk_total/seg_id 等
  旧键语义不变（旧客户端向后兼容）
"""
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "realface"))

# cv2/torch=render_loop 模块顶层硬依赖（2026-12-09 劣化探针批次起 import 面）——
# 主环境缺省 → 环境面整体跳过（T7b 定案：本文件 2026-12-05 世代「单跑绿」
# 记录系 render_loop 尚无 cv2 依赖的旧状态，非顺序污染）；RUNBOOK 守卫基线
# runtime312 段为运行环境（312 实测 9 passed 全绿）。
pytest.importorskip("cv2", reason="render_loop 需要 cv2（主环境缺省，runtime312 运行）")
pytest.importorskip("torch", reason="render_loop 需要 torch（主环境缺省，runtime312 运行）")

from realface.realtime_serve.service import RealtimeService  # noqa: E402

# 既有契约键（2026-11-21 起的客户端依赖面）——本批不得移除或改语义
LEGACY_KEYS = ('state', 'fps', 'production_fps', 'output_fps', 'buffer_depth',
               'buffer_ms', 'underruns', 'preroll_state', 'buffer_full_warn',
               'current_segment', 'frame_index', 'resolution',
               'available_segments', 'seg_chunk_total', 'seg_chunk_produced',
               'seg_chunk_displayed', 'seg_id', 'pending_supported')


class _FakeOutputStreamer:
    """最小流器替身：stats() 契约与 OutputStreamer.stats() 对齐。"""

    def __init__(self, underruns=7):
        self._underruns = underruns

    def stats(self):
        return {'target_fps': 25, 'underruns': self._underruns,
                'preroll_state': 'ready', 'seg_displayed': 3}


def _make_service(render_loop=None):
    """注入式构造（assemble=False 测试通道；render_loop 缺省=真 RenderLoop
    空构造——无模型加载，仅统计/检测器装配）。frame_buffer/audio_buffer
    传最小假件（assemble 校验要求 4 键非 None；get_status 对其属性访问
    走 stats()/buffer_duration_ms() 契约）。"""
    from realface.realtime_serve.render_loop import RenderLoop
    rl = render_loop if render_loop is not None else RenderLoop()
    svc = RealtimeService(
        config=SimpleNamespace(), assemble=False,
        components={'model_manager': None, 'render_loop': rl,
                    'output_streamer': _FakeOutputStreamer(),
                    'frame_buffer': SimpleNamespace(
                        stats=lambda: {'depth': 2, 'capacity': 8}),
                    'unity_capture': None,
                    'audio_buffer': SimpleNamespace(
                        buffer_duration_ms=lambda: 120.0),
                    'audio_processor': None,
                    'compositor': None, 'face_repair': None,
                    'audio_player': None, 'character_data': None,
                    'gaze_corrector': None})
    return svc, rl


def test_runtime_s_present_and_numeric():
    """runtime_s 新字段：存在、非负数值（additive 契约）。"""
    svc, rl = _make_service()
    status = svc.get_status()
    assert isinstance(status.get('runtime_s'), (int, float))
    assert status['runtime_s'] >= 0.0


def test_degrade_fields_present_normal_by_default():
    """degrade_* 新字段：默认 normal + 基线未定 None。"""
    svc, rl = _make_service()
    status = svc.get_status()
    assert status.get('degrade_state') == 'normal'
    assert 'degrade_baseline_ms' in status
    assert 'degrade_reason' in status


def test_degrade_state_reflects_detector():
    """检测器状态透传：degraded 快照 → /status 同值。"""
    svc, rl = _make_service()
    det = rl.degrade_detector
    det._state = 'degraded'
    det._last_reason = '单测注入'
    status = svc.get_status()
    assert status['degrade_state'] == 'degraded'
    assert status['degrade_reason'] == '单测注入'


def test_degrade_off_when_detector_disabled():
    """检测器禁用（None）→ degrade_state=off（客户端容忍分支）。"""
    svc, rl = _make_service()
    rl.degrade_detector = None
    status = svc.get_status()
    assert status.get('degrade_state') == 'off'


def test_legacy_keys_preserved():
    """additive-only 红线：既有契约键全部保持且原语义（旧客户端兼容）。"""
    svc, _ = _make_service()
    status = svc.get_status()
    for key in LEGACY_KEYS:
        assert key in status, f"既有契约键缺失: {key}"
    # 语义抽查：underruns 来自流器 stats（非本批新语义）
    assert status['underruns'] == 7
    assert status['output_fps'] == 25


def test_render_loop_missing_graceful():
    """render_loop 缺失（None）→ 不抛、runtime_s 兜底 0.0、degrade=off。"""
    svc, _ = _make_service()
    svc.render_loop = None  # 构造后置空（assemble 校验要求构造期非 None）
    status = svc.get_status()
    assert status.get('runtime_s') == 0.0
    assert status.get('degrade_state') == 'off'


def test_repair_ep_fields_present_and_typed():
    """GPEN CUDA EP 健康字段 additive + 类型契约（2026-12-14 autoplan Eng F7）。"""
    svc, _ = _make_service()  # face_repair=None
    status = svc.get_status()
    for key in ('repair_mode', 'repair_capable', 'repair_provider',
                'repair_available', 'gpu_inline_ready', 'cuda_available',
                'repair_ep_state', 'gpu_inline_failed'):
        assert key in status, f"repair 契约键缺失: {key}"
    assert isinstance(status['repair_capable'], bool)
    assert isinstance(status['repair_available'], bool)
    assert isinstance(status['gpu_inline_ready'], bool)
    assert isinstance(status['cuda_available'], bool)
    assert isinstance(status['gpu_inline_failed'], int)
    assert status['repair_provider'] is None  # str | None


def test_repair_ep_fields_fixed_shape_when_face_repair_none():
    """face_repair=None（修复关闭）时固定 None/False/False/False（报警判据无
    缺席分支——主进程不会因缺键误判）。"""
    svc, _ = _make_service()
    status = svc.get_status()
    assert status['repair_capable'] is False
    assert status['repair_provider'] is None
    assert status['repair_available'] is False
    assert status['gpu_inline_ready'] is False
    assert status['cuda_available'] is False
    assert status['repair_ep_state'] == 'off'


def test_fps_line_extends_not_rewrites():
    """FPS 统计行扩展为追加式（buffer 后插 underruns/cuda/degrade，
    原有 FPS/frame/mode/buffer 字段与 timing 尾部保持）——源码级契约。"""
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = open(os.path.join(base, 'realface', 'realtime_serve', 'render_loop.py'),
               encoding='utf-8').read()
    assert 'underruns:{underrun_n}' in src
    assert 'degrade:{self.degrade_detector.state}' in src
    # 原字段保持（2026-12-14 watchdog 批：frame 计数源从局部 frame_count
    # 迁移到实例字段 _produced_cycles——同值同位置，字段契约不变）
    assert 'frame:{self._produced_cycles}  mode:{mode}  buffer:{depth}' in src
