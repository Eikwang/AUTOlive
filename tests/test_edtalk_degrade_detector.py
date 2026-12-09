# -*- coding: utf-8 -*-
"""DegradationDetector 单测（2026-12-09 劣化探针批次 T4/E6）。

覆盖（T4 义务块）：滑窗超阈值触发（gen_ratio/underrun_ratio 双通道）、
回滞防抖（冷却/试验观察窗不重试）、启动基线口径确定性（固定不滚动）、
基线样本不足延迟固定（C-1）、empty_cache 执行位（空闲窗口才允许 F1）、
两级告警状态机（normal→degraded→persistent→normal，S1）、快照字段、
E1 全捕获（异常输入不抛）。

语义口径对照 autoplan 批准计划：基线=首个 gen 样本后 30min 窗 p50 固定；
触发=滑窗 gen p50 ≥ 基线×1.5 或 buffer:0 占比>0.3（ENG2 服务端 5s 采样
口径）；观察窗 10min 复用同一检测器；恢复设 30min 冷却。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from edtalk.realtime_serve.render_loop import DegradationDetector  # noqa: E402


class FakeClock:
    """可推进的单调时钟（time.monotonic 替身）。"""

    def __init__(self, t0: float = 1000.0):
        self.now = t0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _feed_gen(det: DegradationDetector, clock: FakeClock, ms: float,
              minutes: float, step_s: float = 0.5):
    """按节奏喂 gen 样本（模拟渲染线程每帧计时；25fps 抽样为 step_s 间隔）。"""
    end = clock.now + minutes * 60.0
    while clock.now < end:
        det.record_gen(ms)
        clock.advance(step_s)


def _make_detector(clock: FakeClock, **kw) -> DegradationDetector:
    base = dict(clock=clock, baseline_window_s=1800.0, window_s=600.0,
                baseline_min_samples=3000, observe_s=600.0, cooldown_s=1800.0)
    base.update(kw)
    return DegradationDetector(**base)


def test_baseline_calibrated_after_full_window():
    """基线校准：首样本后 30min 窗闭+样本足 → p50 固定（K1 口径）。"""
    clock = FakeClock()
    det = _make_detector(clock)
    _feed_gen(det, clock, ms=10.0, minutes=31.0)  # 30min 稳定 10ms
    det.check()
    assert det.snapshot()['degrade_baseline_ms'] == pytest.approx(10.0, abs=0.5)


def test_baseline_deferred_when_samples_insufficient():
    """C-1：30min 窗闭但活跃样本不足（开播前重启后长空闲）→ 基线延迟固定。"""
    clock = FakeClock()
    det = _make_detector(clock, baseline_min_samples=3000)
    det.record_gen(10.0)
    clock.advance(3600.0)  # 60min 空闲（无样本）
    det.check()
    assert det.snapshot()['degrade_baseline_ms'] is None  # 未固定
    # 活跃样本累计满窗后（再喂 31min）→ 固定
    _feed_gen(det, clock, ms=10.0, minutes=31.0)
    det.check()
    assert det.snapshot()['degrade_baseline_ms'] == pytest.approx(10.0, abs=0.5)


def test_gen_ratio_trigger():
    """gen 触发：滑窗 p50 ≥ 基线×1.5 → degraded（S1 触发点状态）。"""
    clock = FakeClock()
    det = _make_detector(clock)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)  # 基线 10ms
    det.check()
    assert det.state == 'normal'
    _feed_gen(det, clock, ms=16.0, minutes=10.5)  # 劣化 16ms ≥ 15ms
    det.check()
    snap = det.snapshot()
    assert snap['degrade_state'] == 'degraded'
    assert 'gen p50' in snap['degrade_reason']


def test_gen_below_threshold_no_trigger():
    """健康态不误触发：p50 在基线×1.5 之下保持 normal。"""
    clock = FakeClock()
    det = _make_detector(clock)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)
    det.check()
    _feed_gen(det, clock, ms=14.0, minutes=10.5)  # 14 < 15
    det.check()
    assert det.state == 'normal'


def test_underrun_ratio_trigger():
    """underrun 触发（ENG2 口径）：窗内 buffer:0 采样占比 > 0.3。"""
    clock = FakeClock()
    det = _make_detector(clock)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)
    det.check()
    # 喂 101 个采样：70 正常深度 + 31 个 buffer:0
    for d in ([8] * 70 + [0] * 29):
        det.record_fps_sample(d)
        clock.advance(1.0)
    det.check()
    assert det.state == 'normal'  # 29/99≈29% < 30%
    det.record_fps_sample(0)   # 第 30 个 zero：30/100=30% 恰好=阈值
    clock.advance(1.0)
    det.check()
    assert det.state == 'normal'  # 严格大于边界：恰好 30% 不触发
    det.record_fps_sample(0)   # 第 31 个：31/101≈30.7% > 30%
    clock.advance(1.0)
    det.check()
    assert det.state == 'degraded'


def test_trial_requires_idle_window():
    """F1 执行位：degraded 态但活跃语音段（seg_active=True）→ 不允许试验。"""
    clock = FakeClock()
    det = _make_detector(clock)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)
    det.check()
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    det.check()
    assert det.state == 'degraded'
    assert det.should_empty_cache(seg_active=True) is False   # 句中禁止
    assert det.should_empty_cache(seg_active=False) is True   # 空闲允许


def test_trial_once_then_observe_window():
    """观察窗协议：试验登记后观察窗内不再允许第二次试验（F1 防抖）。"""
    clock = FakeClock()
    det = _make_detector(clock, observe_s=600.0)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)
    det.check()
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    det.check()
    assert det.should_empty_cache(seg_active=False) is True
    det.mark_trial_pending()
    assert det.should_empty_cache(seg_active=False) is False  # 观察窗内
    det.note_empty_cache_done(ok=True)
    assert det.should_empty_cache(seg_active=False) is False  # 观察未满
    clock.advance(601.0)
    det.check()  # 观察窗闭：仍劣化（样本仍 16ms）→ persistent（升级告警态）
    assert det.state == 'persistent'


def test_recovery_after_effective_trial():
    """试验有效：观察窗闭时 p50 回落基线 ±20% → normal（恢复不告警）。"""
    clock = FakeClock()
    det = _make_detector(clock)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)
    det.check()
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    det.check()
    det.mark_trial_pending()
    det.note_empty_cache_done(ok=True)
    # 试验"生效"：后续样本回落 11ms（≤ 基线×1.2=12）
    _feed_gen(det, clock, ms=11.0, minutes=10.5)
    clock.advance(1.0)
    det.check()
    assert det.state == 'normal'


def test_cooldown_after_recovery_blocks_trial():
    """冷却（F1）：persistent→normal 恢复设 30min 冷却；期间再劣化不允许试验。"""
    clock = FakeClock()
    det = _make_detector(clock, cooldown_s=1800.0)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)
    det.check()
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    det.check()
    det.mark_trial_pending()
    det.note_empty_cache_done(ok=True)
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    clock.advance(1.0)
    det.check()
    assert det.state == 'persistent'
    # 自行回落 → normal + 冷却
    _feed_gen(det, clock, ms=10.0, minutes=10.5)
    clock.advance(1.0)
    det.check()
    assert det.state == 'normal'
    # 冷却期内再次劣化：允许触发告警（degraded）但不允许立即试验
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    det.check()
    assert det.state == 'degraded'
    assert det.should_empty_cache(seg_active=False) is False  # 冷却期内
    clock.advance(1801.0)
    assert det.should_empty_cache(seg_active=False) is True   # 冷却过期


def test_snapshot_contract_fields():
    """快照契约（/status additive 字段）：键齐全、类型稳定。"""
    clock = FakeClock()
    det = _make_detector(clock)
    snap = det.snapshot()
    assert snap['degrade_state'] == 'normal'
    assert snap['degrade_baseline_ms'] is None
    assert snap['degrade_empty_cache_count'] == 0
    assert 'degrade_reason' in snap and 'degrade_last_error' in snap
    det.record_gen('oops')  # 非法输入
    snap2 = det.snapshot()
    assert snap2['degrade_state'] == 'normal'  # E1：异常不改变状态
    assert snap2['degrade_last_error']         # 已记录


def test_env_defaults():
    """from_env：缺省环境=批准默认值（600/1.5/0.3/1800）。"""
    det = DegradationDetector.from_env()
    assert det._window_s == 600.0
    assert det._gen_ratio == 1.5
    assert det._underrun_ratio == 0.3
    assert det._cooldown_s == 1800.0


def test_env_override(monkeypatch):
    """环境变量注入生效（主进程拉起链 EDTALK_DEGRADE_*）。"""
    monkeypatch.setenv('EDTALK_DEGRADE_WINDOW_S', '300')
    monkeypatch.setenv('EDTALK_DEGRADE_GEN_RATIO', '1.2')
    det = DegradationDetector.from_env()
    assert det._window_s == 300.0
    assert det._gen_ratio == 1.2


def test_never_raises_on_garbage():
    """E1 全捕获：record/check 全路径对垃圾输入不抛。"""
    clock = FakeClock()
    det = _make_detector(clock)
    det.record_gen(float('nan'))
    det.record_gen(-5.0)
    det.record_fps_sample(None)  # int(None) 会抛 → 捕获记 error
    det.check()
    det.should_empty_cache(seg_active=False)
    det.note_empty_cache_done(ok=False)
    assert det.state == 'normal'  # 状态机未被垃圾输入破坏
