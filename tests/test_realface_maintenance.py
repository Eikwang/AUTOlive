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

# T7b（2026-12-15）收集期豁免：RealFace 渲染域硬依赖 cv2/torch（render_loop
# 模块顶层 import 面）——主环境缺省收集错误 → importorskip 整体跳过；
# RUNBOOK 守卫基线 runtime312 段为运行环境。
pytest.importorskip("cv2", reason="RealFace 域需要 cv2（主环境缺省，runtime312 运行）")
pytest.importorskip("torch", reason="RealFace 域需要 torch（主环境缺省，runtime312 运行）")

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


# ---------------- R1 分档门+gc 分档+预算门（2026-12-12 根修批次，
# autoplan main-autoplan-20261212-092432 rec 批准；native F-12/F-7/F-11 定案）

def _fake_torch_slow_sync(monkeypatch, clock, slow_s: float = 0.1):
    """synchronize 内推 clock 的 torch 替身（慢维护场景：elapsed>80ms 预算）。"""
    after_reserved = {'v': 8 * 1024 * 1024 * 1024}

    class _FakeCuda:
        @staticmethod
        def memory_stats():
            return {'reserved_bytes.all.current': after_reserved['v'],
                    'num_alloc_retries': 0}

        @staticmethod
        def memory_reserved():
            return after_reserved['v']

        @staticmethod
        def synchronize():
            clock.advance(slow_s)

        @staticmethod
        def empty_cache():
            pass  # reserved 恒定（慢但无释放）

    fake = SimpleNamespace(cuda=_FakeCuda)
    monkeypatch.setattr("realface.realtime_serve.render_loop.torch", fake,
                        raising=True)


def test_shallow_gate_degraded_depth3_5_executes(monkeypatch):
    """R1：degraded 态 depth=3-5（浅门 ≥3）执行维护——死亡螺旋根修
    （旧门 ≥6 在 buffer 恒 3-5.5 的劣化期让维护零执行，12h 实测 21 次）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    det._state = 'degraded'
    clock.advance(1200.0)
    rec = det.maybe_maintain(3)
    assert rec is not None and rec['shallow_run'] is True
    clock.advance(1200.0)
    rec2 = det.maybe_maintain(5)
    assert rec2 is not None and rec2['shallow_run'] is True


def test_zero_to_two_never_maintains(monkeypatch):
    """R1：buffer 0-2（underrun 进行时）任何状态都不维护（80ms 级维护不得
    挤占已枯竭跑道）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    for state in ('normal', 'degraded', 'persistent'):
        det._state = state
        det._last_maintain_at = 0.0
        clock.now = 1000.0 + 1200.0
        assert det.maybe_maintain(2) is None
        assert det.maybe_maintain(0) is None
        assert det._maintain_count == 0


def test_normal_state_keeps_deep_gate(monkeypatch):
    """R1：normal 态 depth 3-5 仍不维护（≥6 深门保持，native F-12）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    clock.now = 1000.0 + 1200.0
    assert det.maybe_maintain(5) is None
    assert det.maybe_maintain(3) is None
    assert det._maintain_count == 0


def test_shallow_run_skips_gc(monkeypatch):
    """R1 gc 分档：浅门运行（degraded+depth<6）跳过 gc 分支——浅门单次
    ≤80ms 贴线可承受，叠加 gc 最坏 160ms 会抽干 2-3 帧跑道（native F-12）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    import gc as real_gc
    gc_calls = {'n': 0}
    monkeypatch.setattr(real_gc, "collect",
                        lambda: gc_calls.__setitem__('n', gc_calls['n'] + 1))
    det._state = 'degraded'
    det._maintain_count = 2  # 下次维护 %3==0 → 若非浅门会触发 gc
    clock.advance(1200.0)
    rec = det.maybe_maintain(3)  # 浅门
    assert rec is not None and rec['shallow_run'] is True
    assert rec['gc_ms'] is None  # 浅门跳 gc
    assert gc_calls['n'] == 0


def test_budget_gate_rearm_cycle(monkeypatch):
    """R1 预算门（native F-7）：慢维护（elapsed>80ms）→ rearm=False 浅门
    回退（depth 3-5 不再执行，等效 ≥6）；深门快执行（≤80ms）→ 重开浅门
    （双向）。"""
    clock = FakeClock()
    det = _make(clock)
    det._state = 'degraded'
    clock.advance(1200.0)
    _fake_torch_slow_sync(monkeypatch, clock, slow_s=0.1)  # 慢维护 100ms
    rec = det.maybe_maintain(3)
    assert rec is not None and rec['elapsed_ms'] > 80.0
    assert det._shallow_rearm is False  # 回退浅门
    clock.advance(1200.0)
    assert det.maybe_maintain(5) is None  # 5<6：浅门回退期不执行
    # 深门执行（快 torch，elapsed≈0 ≤80ms）→ 重开
    _fake_torch(monkeypatch)
    clock.advance(1200.0)
    rec2 = det.maybe_maintain(6)
    assert rec2 is not None and rec2['shallow_run'] is False
    assert det._shallow_rearm is True  # 重开
    clock.advance(1200.0)
    rec3 = det.maybe_maintain(5)
    assert rec3 is not None and rec3['shallow_run'] is True  # 浅门恢复


def test_slow_streak_disables_shallow(monkeypatch):
    """R1 预算门（native F-7）：degraded 态连续 2 次慢维护 → 本进程停用
    浅门（等效回 ≥6）+观测字段；深门维护照常（无冻结死区）。"""
    clock = FakeClock()
    det = _make(clock)
    det._state = 'degraded'
    clock.advance(1200.0)
    _fake_torch_slow_sync(monkeypatch, clock, slow_s=0.1)
    rec1 = det.maybe_maintain(3)  # 慢 #1（streak=1）
    assert rec1 is not None
    clock.advance(1200.0)
    rec2 = det.maybe_maintain(6)  # 深门慢 #2（streak=2）→ 停用
    assert rec2 is not None
    assert det._shallow_maintain_disabled is True
    clock.advance(1200.0)
    assert det.maybe_maintain(5) is None  # 停用后 5<6 永不执行
    clock.advance(1200.0)
    assert det.maybe_maintain(8) is not None  # 深门照常（无死区）
    snap = det.snapshot()
    assert snap['maintain_shallow_disabled'] is True


def test_inference_busy_gate_order_under_shallow(monkeypatch):
    """R1 门序不变（native F-11）：浅门下在途门仍优先顺延；0-2 深度门先拦
    （不消耗顺延判定）。"""
    clock = FakeClock()
    det = _make(clock)
    _fake_torch(monkeypatch)
    det._state = 'degraded'
    clock.advance(1200.0)
    assert det.maybe_maintain(3, inference_busy=True) is None
    assert det._maintain_defers == 1  # 浅门放行 → 在途门顺延
    assert det._maintain_count == 0
    before = det._maintain_defers
    assert det.maybe_maintain(2, inference_busy=True) is None
    assert det._maintain_defers == before  # 0-2 深度门先拦（门序不变）


# ---------------- R2 空转跳过漂移信号（native P3/F-10 定案）

def _make_with_baseline(clock: FakeClock, baseline_ms: float = 10.0):
    """构造已固定基线的检测器（短窗测试参数）。"""
    det = _make(clock, baseline_window_s=60.0, window_s=600.0,
                baseline_min_samples=50)
    for _ in range(60):
        det.record_gen(baseline_ms)
        clock.advance(0.5)
    clock.advance(61.0)
    det.check()  # 基线固定
    assert det._baseline is not None
    return det


def test_drift_signal_executes_despite_stable_allocator(monkeypatch):
    """R2：reserved/alloc_retries 恒定（旧空转跳过条件成立）但 gen p50 漂移
    ≥1.2×基线 → 不空转、执行维护（防碎片在 expandable 段内被误判空闲）。"""
    clock = FakeClock()
    det = _make_with_baseline(clock, baseline_ms=10.0)
    _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024, retries=0)
    clock.advance(1201.0)
    rec1 = det.maybe_maintain(8)
    assert rec1 is not None
    # 窗内喂 15ms 样本（漂移 1.5× ≥1.2×）→ 下轮不空转
    for _ in range(60):
        det.record_gen(15.0)
        clock.advance(0.5)
    clock.advance(1201.0)
    rec2 = det.maybe_maintain(8)  # reserved/retries 恒定但漂移活跃
    assert rec2 is not None  # 漂移信号覆盖空转跳过
    assert det._maintain_skips == 0


def test_drift_below_ratio_still_skips(monkeypatch):
    """R2：p50 漂移 <1.2×基线 → 空转跳过保持（现状语义）。"""
    clock = FakeClock()
    det = _make_with_baseline(clock, baseline_ms=10.0)
    _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024, retries=0)
    clock.advance(1201.0)
    assert det.maybe_maintain(8) is not None
    for _ in range(60):
        det.record_gen(11.0)  # 1.1× <1.2×
        clock.advance(0.5)
    clock.advance(1201.0)
    assert det.maybe_maintain(8) is None  # 空转跳过
    assert det._maintain_skips == 1


def test_drift_baseline_not_fixed_skips_conservatively(monkeypatch):
    """R2：基线未固定期（前 30min）漂移信号不激活 → 保守跳过（现状语义，
    native O-5）。"""
    clock = FakeClock()
    det = _make(clock)  # 默认 30min 基线窗——不固定
    _fake_torch(monkeypatch, reserved=8 * 1024 * 1024 * 1024, retries=0)
    for _ in range(60):
        det.record_gen(50.0)  # 无基线可比
        clock.advance(0.5)
    clock.advance(1201.0)
    assert det.maybe_maintain(8) is not None  # 首次执行
    clock.advance(1201.0)
    assert det.maybe_maintain(8) is None  # 空转跳过（基线 None → 保守跳过）
    assert det._maintain_skips == 1


def test_drift_ratio_clamp(monkeypatch):
    """R2 钳制（native F-10）：DRIFT_RATIO ≤1.0 → 钳 1.0（防误配永不空转）。"""
    clock = FakeClock()
    det = _make(clock, drift_ratio=0.3)
    assert det._drift_ratio == 1.0
