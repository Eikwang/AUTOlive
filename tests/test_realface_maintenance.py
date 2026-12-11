# -*- coding: utf-8 -*-
"""B 层帧边界周期维护单测（2026-12-10 四层方案 T4'/N5）。

覆盖（accepted 义务块）：间隔门（1200s 默认/0 禁用）、深度门（≥6）、
空转跳过（c1'：reserved+alloc_retries 未变）、gc 每 3 次+超 80ms 护栏自动
停用（C4）、note_empty_cache_done 回灌观察窗（C2 接线——两级告警链存活）、
维护记录字段。torch.cuda 不可用/异常路径走保守执行分支（mock torch）。
"""
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from realface.realtime_serve.render_loop import DegradationDetector  # noqa: E402


class FakeClock:
    def __init__(self, t0: float = 1000.0):
        self.now = t0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make(clock: FakeClock, interval: float = 1200.0, **kw) -> DegradationDetector:
    det = DegradationDetector(clock=clock, **kw)
    det._maintain_interval_s = interval
    return det


def _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024, retries=0,
                fail_empty_cache=False):
    """torch.cuda 系列替身（memory_stats/reserved/synchronize/empty_cache）。"""
    calls = {'empty_cache': 0, 'sync': 0}
    after_reserved = {'v': reserved}

    class _FakeCuda:
        @staticmethod
        def memory_stats():
            return {'reserved_bytes.all.current': after_reserved['v'],
                    'num_alloc_retries': retries}

        @staticmethod
        def memory_reserved():
            return after_reserved['v']

        @staticmethod
        def synchronize():
            calls['sync'] += 1

        @staticmethod
        def empty_cache():
            calls['empty_cache'] += 1
            if fail_empty_cache:
                raise RuntimeError("mock failure")
            # reserved 恒定（空转跳过语义：无可释放时 reserved 不变）

    fake = SimpleNamespace(cuda=_FakeCuda)
    monkeypatch.setattr("realface.realtime_serve.render_loop.torch", fake,
                        raising=True)
    return calls, after_reserved


def test_interval_gate_and_zero_disable(monkeypatch):
    """间隔门：未到间隔不维护；0=禁用永不维护。"""
    clock = FakeClock()
    det = _make(clock, interval=1200.0)
    assert det.maybe_maintain(8) is None  # 初始 _last_maintain_at=0 → now-0=1000<1200
    _fake_torch(monkeypatch)
    clock.advance(1201.0)
    rec = det.maybe_maintain(8)
    assert rec is not None  # 到间隔执行
    assert det.maybe_maintain(8) is None  # 刚维护过 → 间隔门拦
    det0 = _make(FakeClock(), interval=0.0)
    det0._last_maintain_at = 0.0
    assert det0.maybe_maintain(8) is None  # 0=禁用


def test_depth_gate(monkeypatch):
    """深度门：buffer <6 不维护（余量不足保护）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    clock.advance(1201.0)
    assert det.maybe_maintain(5) is None  # 5 < 6（深度门先于执行，不触 torch）
    assert det.maybe_maintain(6) is not None  # 恰好 ≥6 通过


def test_idle_skip_when_nothing_changed(monkeypatch):
    """空转跳过（c1'）：reserved+alloc_retries 均未变 → 跳过且推进间隔。"""
    clock = FakeClock()
    det = _make(clock)
    calls, _ = _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024, retries=0)
    clock.advance(1201.0)
    rec1 = det.maybe_maintain(8)
    assert rec1 is not None and calls['empty_cache'] == 1
    clock.advance(1201.0)
    rec2 = det.maybe_maintain(8)  # reserved/retries 未变（mock 返回同值）
    assert rec2 is None  # 空转跳过
    assert calls['empty_cache'] == 1  # 未重复执行
    assert det._maintain_skips == 1


def test_executes_when_retries_grow(monkeypatch):
    """alloc_retries 增长 → 不再空转，重新执行维护。"""
    clock = FakeClock()
    det = _make(clock)
    calls, _ = _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024, retries=0)
    clock.advance(1201.0)
    assert det.maybe_maintain(8) is not None
    # reserved 变化（模拟分配活动）→ 下轮不空转
    calls, after = _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024 + 1,
                               retries=0)
    clock.advance(1201.0)
    rec = det.maybe_maintain(8)
    assert rec is not None


def test_gc_every_third_and_budget_guard(monkeypatch):
    """gc 每 3 次；实测超 80ms → 本进程停用 gc（C4）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    import gc as real_gc
    monkeypatch.setattr(real_gc, "collect", lambda: None)

    for i in range(1, 4):
        clock.advance(1201.0)
        _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024 + i)  # 每轮变化防空转
        rec = det.maybe_maintain(8)
        assert rec is not None
        if i % 3 == 0:
            assert 'gc_ms' in rec  # 第 3 次含 gc 字段
    assert det._maintain_gc_enabled is True  # gc_ms≈0 未超预算

    # 超预算场景：clock 在 collect 内推进（fake gc 推 clock）
    slow = {'n': 0}

    def slow_collect():
        slow['n'] += 1
        clock.advance(0.1)  # 100ms > 80ms 预算

    monkeypatch.setattr(real_gc, "collect", slow_collect)
    det._maintain_count = 5  # 下次维护 %3==0 → 触发 gc
    _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024 + 99)  # 变化防空转
    clock.advance(1201.0)
    rec = det.maybe_maintain(8)
    assert rec is not None and rec['gc_ms'] is not None
    assert rec['gc_ms'] > 80.0
    assert det._maintain_gc_enabled is False  # C4：本进程停用 gc


def test_feed_back_to_detector_window(monkeypatch):
    """C2 回灌：维护完成 → note_empty_cache_done → 观察窗置位（两级告警链存活）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    clock.advance(1201.0)
    rec = det.maybe_maintain(8)
    assert rec is not None
    assert det._trial_done_at is not None  # 观察窗已登记
    assert det._empty_cache_count == 1
    # degraded 态下回灌 → 观察窗驱动 persistent 升级链可用
    det._state = 'degraded'
    det._trial_done_at = clock.now - det._observe_s - 1.0  # 观察窗已过
    clock.advance(1.0)
    det.check()  # 评估：gen p50 无基线 → 无升级（但链路不崩）
    assert det._state == 'degraded'


def test_maintain_record_fields(monkeypatch):
    """维护记录字段契约（/status maintain_last 数据源）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024, retries=2)
    clock.advance(1201.0)
    rec = det.maybe_maintain(8)
    for key in ('elapsed_ms', 'freed_mb', 'gc_ms', 'ok', 'count',
                'reserved_mb', 'alloc_retries'):
        assert key in rec
    assert rec['ok'] is True
    assert rec['alloc_retries'] == 2
    snap = det.snapshot()
    assert snap['maintain_count'] == 1
    assert snap['maintain_last'] == rec
    assert snap['maintain_gc_enabled'] is True


def test_never_raises_and_fail_empty_cache(monkeypatch):
    """E1 全捕获：empty_cache 异常 → ok=False、观察窗照常登记、不抛。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch, fail_empty_cache=True)
    clock.advance(1201.0)
    rec = det.maybe_maintain(8)  # 不抛
    assert rec is not None and rec['ok'] is False
    assert det._empty_cache_count == 1  # 回灌照常


def test_env_interval(monkeypatch):
    """REALFACE_MAINTAIN_INTERVAL_S 注入（C3 键链）。"""
    monkeypatch.setenv('REALFACE_MAINTAIN_INTERVAL_S', '600')
    det = DegradationDetector.from_env()
    assert det._maintain_interval_s == 600.0
    monkeypatch.setenv('REALFACE_MAINTAIN_INTERVAL_S', '0')
    det0 = DegradationDetector.from_env()
    assert det0._maintain_interval_s == 0.0  # 0=禁用


# ---------------------------------------- T2 空转限定+在途顺延（2026-12-10 本批）

def test_degraded_state_forces_maintenance_despite_stable_allocator(monkeypatch):
    """T2：degraded 态空转跳过停用——reserved/alloc_retries 恒定（稳态推流
    平台期）仍执行维护（S1 实证：此形态下旧实现 4.7h 零维护）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024, retries=0)
    det._state = 'degraded'
    clock.advance(1200.0)  # 越过间隔门（初始 _last_maintain_at=0）
    rec1 = det.maybe_maintain(8)
    assert rec1 is not None and rec1['ok'] is True
    clock.advance(1200.0)
    rec2 = det.maybe_maintain(8)  # reserved/retries 未变（平台期）→ 仍执行
    assert rec2 is not None
    assert det._maintain_skips == 0  # degraded 期不空转跳过
    assert det._maintain_count == 2


def test_persistent_state_forces_maintenance_despite_stable_allocator(monkeypatch):
    """T2（spec F3 对齐）：persistent 态同样强制执行（观察窗回灌持续登记）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    det._state = 'persistent'
    clock.advance(1200.0)  # 越过间隔门
    rec1 = det.maybe_maintain(8)
    assert rec1 is not None
    clock.advance(1200.0)
    assert det.maybe_maintain(8) is not None
    assert det._maintain_skips == 0


def test_inference_busy_defers_with_dedicated_counter(monkeypatch):
    """T2/Eng F2/F4：推理在途 → 顺延一拍（间隔不推进），maintain_defers 独立
    计数不并入 maint_skips；busy 解除后下一 tick 正常执行。门序=间隔→深度→
    在途（深度门挡住的 tick 不消耗顺延判定）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    det._state = 'degraded'
    clock.advance(1200.0)  # 越过间隔门
    # 在途：顺延（深度门之后、执行之前）
    assert det.maybe_maintain(8, inference_busy=True) is None
    assert det._maintain_defers == 1
    assert det._maintain_skips == 0
    assert det._maintain_count == 0
    # 顺延不推进间隔：busy 解除后同刻重试即执行
    rec = det.maybe_maintain(8, inference_busy=False)
    assert rec is not None
    assert det._maintain_defers == 1  # 不重复计数
    # 深度门先于在途门：深度不足的 tick 不消耗顺延判定
    before = det._maintain_defers
    assert det.maybe_maintain(5, inference_busy=True) is None
    assert det._maintain_defers == before


def test_maintain_defers_in_snapshot(monkeypatch):
    """D 层：maintain_defers 进 snapshot（/status 观测位）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    det._state = 'degraded'
    clock.advance(1200.0)
    det.maybe_maintain(8, inference_busy=True)
    snap = det.snapshot()
    assert snap['maintain_defers'] == 1
    assert 'maintain_skips' in snap
