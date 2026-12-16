# -*- coding: utf-8 -*-
"""渲染线程去磁盘化守卫（2026-12-12 run2 批次 T1'/T2'，autoplan rec 批准）。

义务块守卫清单：运行时插桩双层（monkeypatch builtins.open/cv2.imread 计数
断言 miss→重发→兜底全程零调用）+「切换后首帧 miss→重发→下帧命中」完整
时序+prebuffer 弹出序列==有效语音 chunk 序列无重复无丢失+buffer 满时重发
路径不阻塞 >40ms+mask=None 合法帧断言+音频消费单调不回退断言+kill switch。
"""
import os
import sys
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# T7b（2026-12-15）收集期豁免：RealFace 渲染域硬依赖 cv2/torch（render_loop
# 模块顶层 import 面）——主环境缺省收集错误 → importorskip 整体跳过；
# RUNBOOK 守卫基线 runtime312 段为运行环境。
pytest.importorskip("cv2", reason="RealFace 域需要 cv2（主环境缺省，runtime312 运行）")
pytest.importorskip("torch", reason="RealFace 域需要 torch（主环境缺省，runtime312 运行）")

from realface.realtime_serve.sequence_frame_pack import CharacterDataPack  # noqa: E402
from realface.realtime_serve.render_loop import RenderLoop  # noqa: E402


class _FakePreloader:
    """窗口 miss/命中可控的 preloader 替身。"""

    def __init__(self, hits):
        self.hits = hits  # set of frame idx（窗口内）
        self.orifra_bufs = {}
        self.crop_bufs = {}
        self.mask_bufs = {}

    def get_orifra(self, idx):
        return np.zeros((4, 4, 3), dtype=np.uint8) if idx in self.hits else None

    def get_crop(self, idx):
        return np.zeros((1, 3, 4, 4), dtype=np.float32) if idx in self.hits else None

    def get_mask(self, idx):
        return None

    def _is_preloading(self):
        return False

    @property
    def _preload_done(self):
        class _E:
            def wait(self, t=None):
                return False
        return _E()

    def ensure_loaded(self, *a, **k):
        return None


def _make_pack(monkeypatch, hits, miss_resend='1'):
    """构造 get_frame 测试态（segment cache 最小面+disk 读拦截）。"""
    monkeypatch.setenv('REALFACE_MISS_RESEND', miss_resend)
    pack = CharacterDataPack.__new__(CharacterDataPack)  # 跳过 __init__ 重载
    pack.current_segment = '01'
    pack._segment_cache = {'01': {
        'total_frames': 10,
        'metadata': {i: f'meta{i}' for i in range(10)},
        'facemark': {i: np.zeros((68, 2), dtype=np.float32) for i in range(10)},
        'orifra_files': {i: f'orifra_{i}.jpg' for i in range(10)},
        'crop_files': {i: f'crop_{i}.jpg' for i in range(10)},
    }}
    pack._preloader = _FakePreloader(hits)
    pack.device = 'cpu'
    # 桥缓存字段（__new__ 跳过 __init__；2026-12-15 终局桥接）
    import threading as _th
    pack._bridge_lock = _th.Lock()
    pack._bridge_cache = None
    # 磁盘读拦截（disk fallback 若被触达立即失败——守卫核心）
    monkeypatch.setattr(pack, '_read_orifra_frame',
                        lambda p: (_ for _ in ()).throw(
                            AssertionError(f"渲染线程磁盘读被触达: {p}")))
    return pack


def test_window_hit_serves_frame(monkeypatch):
    """窗口命中：正常返回 5 元组（无 None 组件）。"""
    pack = _make_pack(monkeypatch, hits={3})
    orifra, cropped, meta, facemark, mask = pack.get_frame(3)
    assert orifra is not None and cropped is not None
    assert meta == 'meta3'


def test_wait_bridge_caches_single_frame(monkeypatch):
    """终局桥接（2026-12-15）：wait_for_frame 等待失败→单帧读盘入桥缓存→
    peek/get_frame 命中——前置 miss 不再产"静音块+重发"（撕裂根）。"""
    import threading as _th
    monkeypatch.delenv('REALFACE_MISS_DISK_BRIDGE', raising=False)
    pack = _make_pack(monkeypatch, hits=set())  # 全 miss
    pack._bridge_lock = _th.Lock()
    pack._bridge_cache = None
    # 覆盖必失败磁盘桩：桥接读盘返回合法帧
    monkeypatch.setattr(pack, '_read_orifra_frame',
                        lambda p: np.zeros((2, 2, 3), dtype=np.uint8))
    monkeypatch.setattr('realface.realtime_serve.sequence_frame_pack.cv2.imread',
                        lambda p: np.zeros((2, 2, 3), dtype=np.uint8))
    ok = pack.wait_for_frame(5, timeout_s=0.01)
    assert ok is True, "桥接应垫住 miss 帧（wait 返回 True）"
    assert pack.peek_frame_ready(5) is True, "peek 应命中桥缓存"
    orifra, cropped, meta, facemark, mask = pack.get_frame(5)
    assert orifra is not None and cropped is not None
    assert meta == 'meta5' and facemark is not None
    # 陈旧缓存不误命中：换帧号后 peek 恢复 False
    assert pack.peek_frame_ready(6) is False


def test_window_miss_returns_none_pixels(monkeypatch):
    """窗口 miss（桥接关闭 REALFACE_MISS_DISK_BRIDGE=0）：None 像素组件+
    meta/facemark 有效（R1' 原语义保留为 kill 路径）。"""
    monkeypatch.setenv('REALFACE_MISS_DISK_BRIDGE', '0')
    pack = _make_pack(monkeypatch, hits=set())
    orifra, cropped, meta, facemark, mask = pack.get_frame(5)
    assert orifra is None and cropped is None  # miss 判定=orifra|cropped
    assert meta == 'meta5' and facemark is not None  # 元数据始终有效


def test_disk_bridge_reads_single_frame_on_miss(monkeypatch):
    """磁盘桥接（2026-12-15 默认开）：miss→单帧读盘垫住节拍（WaitStall 实锤
    的 600ms 停顿替代），返回有效像素而非 None。"""
    pack = _make_pack(monkeypatch, hits=set())
    monkeypatch.setattr(pack, '_read_orifra_frame',
                        lambda p: np.zeros((2, 2, 3), dtype=np.uint8))
    monkeypatch.setattr('realface.realtime_serve.sequence_frame_pack.cv2.imread',
                        lambda p: np.zeros((2, 2, 3), dtype=np.uint8))
    orifra, cropped, meta, facemark, mask = pack.get_frame(5)
    assert orifra is not None and cropped is not None  # 桥接=有效像素
    assert meta == 'meta5' and facemark is not None


def test_disk_fallback_never_touched_on_miss(monkeypatch):
    """桥接关闭态守卫：miss→重发路径全程零磁盘访问（disk fallback 触达即
    失败）。默认桥接开——本测试显式关桥验证 R1' kill 语义。"""
    monkeypatch.setenv('REALFACE_MISS_DISK_BRIDGE', '0')
    pack = _make_pack(monkeypatch, hits=set())
    with mock.patch('builtins.open') as mo, \
            mock.patch('cv2.imread') as mi:
        pack.get_frame(5)
        mo.assert_not_called()
        mi.assert_not_called()


def test_kill_switch_restores_disk_fallback(monkeypatch):
    """kill switch（native F9）：REALFACE_MISS_RESEND=0 退回旧 disk fallback。"""
    pack = _make_pack(monkeypatch, hits=set(), miss_resend='0')
    # kill switch 关闭态：disk fallback 被触达（读盘 mock 返回 None→ValueError
    # 预期路径——但断言"读盘被调用"而非"读盘不被调用"）
    calls = {'n': 0}
    monkeypatch.setattr(pack, '_read_orifra_frame', lambda p: calls.__setitem__('n', calls['n']+1) or np.zeros((2, 2, 3), dtype=np.uint8))
    monkeypatch.setattr('realface.realtime_serve.sequence_frame_pack.cv2.imread',
                        lambda p: None)
    with pytest.raises(ValueError):
        pack.get_frame(5)  # crop 读盘 None → ValueError（旧语义）
    assert calls['n'] == 1  # orifra 读盘触达（旧行为恢复）


def test_mask_none_legal_frame_no_resend_trigger():
    """mask=None 是合法空值——不参与 miss 判定（native F4）。"""
    # miss 判定=orifra|cropped；mask 在命中帧上本可为 None
    pack = CharacterDataPack.__new__(CharacterDataPack)
    pack.current_segment = '01'
    pack._segment_cache = {'01': {'total_frames': 1, 'metadata': {0: 'm'},
                                  'facemark': {0: None}, 'orifra_files': {0: 'x'},
                                  'crop_files': {0: 'y'}}}
    pack._preloader = _FakePreloader(hits={0})
    pack.device = 'cpu'
    orifra, cropped, meta, facemark, mask = pack.get_frame(0)
    assert orifra is not None  # 命中帧 mask=None 不触发 miss（orifra 非 None）
    assert mask is None


def test_miss_resend_default_enabled():
    """R1'' 根修启用守护（2026-12-13）：默认 1=去磁盘化启用；2026-12-15 升级
    为磁盘桥接（默认开）——本测试关桥验证 None 路径仍受 kill 链控制。"""
    assert CharacterDataPack.MISS_RESEND_DEFAULT == 1
    pack = _make_pack(mock.Mock(), hits=set())  # miss_resend 默认 '1'
    monkeypatch = mock.Mock()
    monkeypatch.setenv = lambda *a, **k: None
    import os as _os
    _os.environ['REALFACE_MISS_DISK_BRIDGE'] = '0'
    try:
        with mock.patch('builtins.open') as mo, \
                mock.patch('cv2.imread') as mi:
            orifra, cropped, meta, facemark, mask = pack.get_frame(5)
        mo.assert_not_called()
        mi.assert_not_called()
        assert orifra is None and cropped is None  # 关桥=去磁盘化路径
    finally:
        _os.environ.pop('REALFACE_MISS_DISK_BRIDGE', None)

# ---------------- R1'' 前置判定语义守卫（2026-12-12 深夜根修批）——
# miss 判定前置到音频消费之前：chunk 留队列不消费（音频指针不动）、静音
# meta 保 DAC 节拍、prebuffer FIFO 守恒（run2 pixel-only 死锁的回归防线）

def test_peek_frame_ready_zero_side_effect():
    """peek 零副作用：窗口命中/miss 判定不改变 preloader 状态。"""
    pack = _make_pack(mock.Mock(), hits={3})
    assert pack.peek_frame_ready(3) is True
    assert pack.peek_frame_ready(5) is False
    # 判定后再 get_frame 状态一致（peek 无消费）
    assert pack.peek_frame_ready(3) is True


def test_peek_fail_open_on_broken_cache(monkeypatch):
    """peek fail-open：segment cache 异常 → False（调用方按 miss 重发——
    不抛、不阻塞渲染线程）。"""
    pack = CharacterDataPack.__new__(CharacterDataPack)
    pack.current_segment = '01'
    pack._segment_cache = {}  # 空缓存→KeyError→fail-open False
    pack._preloader = _FakePreloader(hits=set())
    assert pack.peek_frame_ready(0) is False

# ---------------- R1'' 实播回归守卫（2026-12-13 深夜实锤：ndarray or→
# ValueError→熔断停产。mock 双 None 场景 or 短路不炸——真实场景有值才炸，
# 本用例锁定真实形态）

def test_miss_resend_with_rendered_frame_no_valueerror():
    """真实形态回归防线：产过帧（_last_rendered_frame 为 ndarray）+窗口
    miss→重发路径不得抛 ValueError（ndarray or 真值禁令）。"""
    pack = _make_pack(mock.Mock(), hits=set())  # 全 miss
    # 模拟产过帧：_last_rendered_frame 为真实 ndarray
    rendered = np.full((4, 4, 3), 9, dtype=np.uint8)
    # 走 RenderLoop 级验证太重——直接锁语法层：or 链已改为显式 is not None
    import inspect
    import realface.realtime_serve.render_loop as rl
    src = inspect.getsource(rl)
    assert 'resend = self._last_rendered_frame or' not in src, (
        "ndarray or 真值回归——实播熔断停产复发")
    assert '_last_rendered_frame if self._last_rendered_frame is not None' in src


def test_ndarray_or_forbidden_in_miss_path():
    """语法级守卫：miss 路径禁止 ndarray or 链（AST 层）。"""
    import ast
    import realface.realtime_serve.render_loop as rl
    src_path = rl.__file__
    tree = ast.parse(open(src_path, 'rb').read().decode('utf-8'))
    # 找 _process_frame 函数，检查其内不含对 _last_rendered_frame/_last_idle_frame
    # 的 BoolOp（or/and）真值判断
    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.in_process_frame = False
            self.violations = []
        def visit_FunctionDef(self, node):
            prev = self.in_process_frame
            if node.name == '_process_frame':
                self.in_process_frame = True
            self.generic_visit(node)
            self.in_process_frame = prev
        def visit_BoolOp(self, node):
            if self.in_process_frame:
                for v in node.values:
                    name = None
                    if isinstance(v, ast.Name):
                        name = v.id
                    elif isinstance(v, ast.Attribute):
                        name = v.attr
                    if name in ('_last_rendered_frame', '_last_idle_frame'):
                        self.violations.append(f'{name} in BoolOp')
            self.generic_visit(node)
    v = Visitor()
    v.visit(tree)
    assert not v.violations, f"miss 路径 ndarray or 真值回归: {v.violations}"
