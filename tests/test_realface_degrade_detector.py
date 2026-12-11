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

from realface.realtime_serve.render_loop import DegradationDetector  # noqa: E402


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


def test_trial_slot_retired():
    """c3' 试验位退役：should_empty_cache/mark_trial_pending 已删除——
    执行位由 B 层 maybe_maintain 接管（见 test_realface_maintenance.py）。"""
    clock = FakeClock()
    det = _make_detector(clock)
    assert not hasattr(det, 'should_empty_cache')
    assert not hasattr(det, 'mark_trial_pending')


def test_trial_once_then_observe_window():
    """C2 接线：维护登记（note_empty_cache_done）驱动观察窗——窗内重复登记
    重置基准；窗闭仍劣化 → persistent（升级告警态，两级告警链存活）。"""
    clock = FakeClock()
    det = _make_detector(clock, observe_s=600.0)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)
    det.check()
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    det.check()
    assert det.state == 'degraded'
    det.note_empty_cache_done(ok=True)  # B 层维护回灌（第一次）
    det.note_empty_cache_done(ok=True)  # 20min 后第二次维护回灌（重置基准）
    clock.advance(301.0)
    det.check()
    assert det.state == 'degraded'  # 观察窗内（第二次登记后仅 301s < 600s）
    clock.advance(300.0)
    det.check()  # 观察窗闭：仍劣化（样本仍 16ms）→ persistent
    assert det.state == 'persistent'


def test_recovery_after_effective_trial():
    """试验有效：观察窗闭时 p50 回落基线 ±20% → normal（恢复不告警）。"""
    clock = FakeClock()
    det = _make_detector(clock)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)
    det.check()
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    det.check()
    det.note_empty_cache_done(ok=True)  # 维护回灌登记观察窗
    # "生效"：后续样本回落 11ms（≤ 基线×1.2=12）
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
    det.note_empty_cache_done(ok=True)  # 维护回灌登记观察窗
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    clock.advance(1.0)
    det.check()
    assert det.state == 'persistent'
    # 自行回落 → normal + 冷却
    _feed_gen(det, clock, ms=10.0, minutes=10.5)
    clock.advance(1.0)
    det.check()
    assert det.state == 'normal'
    # 冷却期内再次劣化：允许触发告警（degraded）——执行位已归 B 层维护
    # （间隔门/深度门在 test_realface_maintenance.py），冷却字段语义保留
    _feed_gen(det, clock, ms=16.0, minutes=10.5)
    det.check()
    assert det.state == 'degraded'
    assert det._cooldown_until > clock.now  # 冷却字段仍在位


def test_snapshot_contract_fields():
    """快照契约（/status additive 字段）：键齐全、类型稳定。"""
    clock = FakeClock()
    det = _make_detector(clock)
    snap = det.snapshot()
    assert snap['degrade_state'] == 'normal'
    assert snap['degrade_baseline_ms'] is None
    assert snap['degrade_empty_cache_count'] == 0
    assert 'degrade_reason' in snap and 'degrade_last_error' in snap
    assert snap['maintain_count'] == 0  # B 层维护观测字段（2026-12-10）
    assert snap['maintain_last'] is None
    assert snap['maintain_gc_enabled'] is True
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
    """环境变量注入生效（主进程拉起链 REALFACE_DEGRADE_*）。"""
    monkeypatch.setenv('REALFACE_DEGRADE_WINDOW_S', '300')
    monkeypatch.setenv('REALFACE_DEGRADE_GEN_RATIO', '1.2')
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
    det.note_empty_cache_done(ok=False)
    assert det.state == 'normal'  # 状态机未被垃圾输入破坏


# ---------------------------------------------------- T1 中位数根修（2026-12-10 本批）

def test_window_gen_p50_cross_bucket_true_median():
    """T1 红绿对照：跨桶样本的时间中点桶为尖峰值、全局真中位数为正常值
    ——旧实现（拼接后直接取 snap[len//2]）会返回尖峰单样本（S1 误报形态：
    11:42 报 gen p50=20.3ms 时 FPS 行真值 10.0），修复后必须返回真中位数。"""
    clock = FakeClock()
    det = _make_detector(clock)
    # 桶 1（时间最早）：40 样本 10ms；桶 2（时间中点）：20 样本 25ms 尖峰；
    # 桶 3（时间最晚）：40 样本 10ms。拼接序 flat[50] 落桶 2 → 旧实现取 25；
    # 全局排序后 sorted[50] = 10（真中位数）。
    _feed_gen(det, clock, ms=10.0, minutes=1.2)   # ~144 样本 @0.5s 步进
    _feed_gen(det, clock, ms=25.0, minutes=1.2)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    p50 = det._window_gen_p50()
    assert p50 == pytest.approx(10.0, abs=0.1), (
        f"跨桶中位数必须为全局真中位数 10.0（旧实现取时间中点单样本 25.0），got {p50}")


def test_degraded_still_triggers_on_true_sustained_elevation():
    """Eng F7 正向守卫：T1 修复不得静默真劣化——跨桶均匀高位样本（>600s
    窗、跨 ≥11 个 60s 桶）仍须触发 degraded（两级告警链与 C 层触发的前提）。"""
    clock = FakeClock()
    det = _make_detector(clock)
    _feed_gen(det, clock, ms=10.0, minutes=32.0)  # 基线 10ms
    det.check()
    assert det.state == 'normal'
    _feed_gen(det, clock, ms=20.0, minutes=11.0)  # 均匀高位，跨 11 个桶
    det.check()
    assert det.snapshot()['degrade_state'] == 'degraded'
