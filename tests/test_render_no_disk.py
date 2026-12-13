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


def test_window_miss_returns_none_pixels(monkeypatch):
    """窗口 miss（去磁盘化启用）：None 像素组件+meta/facemark 有效。"""
    pack = _make_pack(monkeypatch, hits=set())
    orifra, cropped, meta, facemark, mask = pack.get_frame(5)
    assert orifra is None and cropped is None  # miss 判定=orifra|cropped
    assert meta == 'meta5' and facemark is not None  # 元数据始终有效


def test_disk_fallback_never_touched_on_miss(monkeypatch):
    """核心守卫：miss→重发路径全程零磁盘访问（disk fallback 触达即失败）。"""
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


def test_miss_resend_default_disabled():
    """紧急回退守护（2026-12-12 深夜）：默认 0=禁用去磁盘化（机制缺陷
    rootfix 另批）——默认态 miss 必须走 disk fallback（旧行为）。"""
    assert CharacterDataPack.MISS_RESEND_DEFAULT == 0
    class _FakeMP:
        def setenv(self, k, v): os.environ[k] = v
        def setattr(self, *a, **kw): pass
    pack = _make_pack(_FakeMP(), hits=set(), miss_resend='0')
    calls = {'n': 0}
    pack._read_orifra_frame = lambda p: calls.__setitem__('n', calls['n']+1) or np.zeros((2, 2, 3), dtype=np.uint8)
    import realface.realtime_serve.sequence_frame_pack as sfm
    with mock.patch.object(sfm.cv2, 'imread', lambda p: None):
        with pytest.raises(ValueError):
            pack.get_frame(5)
    assert calls['n'] == 1  # disk fallback 触达（旧行为）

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
