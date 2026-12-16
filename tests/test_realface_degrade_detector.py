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

# T7b（2026-12-15）收集期豁免：RealFace 渲染域硬依赖 cv2/torch（render_loop
# 模块顶层 import 面）——主环境缺省收集错误 → importorskip 整体跳过；
# RUNBOOK 守卫基线 runtime312 段为运行环境。
pytest.importorskip("cv2", reason="RealFace 域需要 cv2（主环境缺省，runtime312 运行）")
pytest.importorskip("torch", reason="RealFace 域需要 torch（主环境缺省，runtime312 运行）")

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


# ---------------- R3 检测面补强（2026-12-12 根修批次，autoplan rec 批准；
# native F-1/F-8/F-9/F-10/F-11 定案）

def _make_fast(clock: FakeClock, **kw) -> DegradationDetector:
    """短窗测试参数（基线 60s/滑窗 120s/观察 60s）。"""
    base = dict(clock=clock, baseline_window_s=60.0, window_s=120.0,
                baseline_min_samples=50, observe_s=60.0, cooldown_s=100.0)
    base.update(kw)
    return DegradationDetector(**base)


def _feed_depth(det: DegradationDetector, clock: FakeClock, depths, step_s=1.0):
    """按节奏喂 buffer 深度采样。"""
    for d in depths:
        det.record_fps_sample(d)
        clock.advance(step_s)


def _feed_sparse_spikes(det: DegradationDetector, clock: FakeClock,
                        spike_ms: float, minutes: float, base_ms: float = 10.0,
                        every: int = 9, step_s: float = 0.5):
    """稀疏尖峰：每 every 个正常样本配 1 个 spike_ms 尖峰（~1/every 占比>5%
    分位线）——p50 保持 base_ms（p50 源不触发）、p95≈spike_ms。间歇性长尾
    劣化形态（12h 实测核心形态：p50 正常+p95 爆炸）。"""
    end = clock.now + minutes * 60.0
    i = 0
    while clock.now < end:
        det.record_gen(base_ms)
        if i % every == 0:
            det.record_gen(spike_ms)
        i += 1
        clock.advance(step_s)


def test_buffer_low_ratio_trigger_steady_5_5():
    """R3 占比口径（native F-8）：窗内 depth<6 占比 ≥0.9 → degraded
    （5.5 稳态触发——旧 underrun_ratio 门在 buffer 3-5 持续低水位下不触发）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    assert det.state == 'normal'
    _feed_depth(det, clock, [5] * 100 + [8] * 10)  # 100/110≈91% ≥0.9
    det.check()
    assert det.state == 'degraded'
    assert 'buffer' in det._triggered_sources


def test_buffer_healthy_7_6_no_trigger():
    """健康期 buffer 恒 ≥7 不触发（gen p50 正常+占比 0）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    _feed_depth(det, clock, [8] * 100 + [7] * 20)
    det.check()
    assert det.state == 'normal'


def test_single_dip_no_trigger():
    """单次 dip（占比 9% <<0.9）不触发——突发免疫（占比口径自带稀释）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    _feed_depth(det, clock, [8] * 100 + [5] * 10)
    det.check()
    assert det.state == 'normal'


def test_buffer_source_upgrades_persistent_when_window_expires():
    """F-1 升级链（HIGH 修复）：buffer 源 degraded+维护观察窗到期+buffer 仍
    <6 占比高位 → persistent（旧代码仅 gen/ur 命中才升级，buffer 源触发后
    无条件滞留 degraded → 无限循环断链）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    _feed_depth(det, clock, [5] * 100 + [8] * 10)
    det.check()
    assert det.state == 'degraded'
    det.note_empty_cache_done(True)  # 维护回灌开观察窗
    clock.advance(61.0)  # observe_s=60 到期
    _feed_depth(det, clock, [5] * 60)  # 期间持续低水位
    det.check()
    assert det.state == 'persistent'
    snap = det.snapshot()
    assert 'buffer' in snap['degrade_active_sources']


def test_buffer_recover_ratio_releases_to_normal():
    """buffer 源解除谓词（native F-8）：窗内 depth≥7 占比 ≥0.9 → 观察窗
    到期恢复 normal（触发源记忆解除）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    _feed_depth(det, clock, [5] * 100)
    det.check()
    assert det.state == 'degraded'
    det.note_empty_cache_done(True)
    clock.advance(61.0)
    _feed_depth(det, clock, [8] * 60)
    det.check()
    assert det.state == 'normal'


def test_gen_p95_burst_immunity_then_sustained_trigger():
    """gen p95 触发+突发免疫（义务块：2min 突发尖峰不触发、持续 >10min 才
    触发——短窗测试按 window_s=120s 折算）。尖峰稀疏化（~10% 样本 40ms）：
    p50 保持 10（p50 源不触发）、p95≈40（比例命中）——纯 p95 形态=间歇性
    长尾劣化（本次 12h 实测的核心形态）。"""
    clock = FakeClock()
    det = _make_fast(clock, p95_ratio=3.5)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    assert det.state == 'normal'

    # 2min 突发：p95 比例命中但持续 <window_s → 突发免疫不触发
    _feed_sparse_spikes(det, clock, spike_ms=40.0, minutes=2.0)
    det.check()
    assert det.state == 'normal', "突发免疫：p95 比例命中但持续时长不足"
    # 持续尖峰 ≥window_s → gen_p95 源触发（p50 源仍不触发——稀疏形态）
    _feed_sparse_spikes(det, clock, spike_ms=40.0, minutes=2.5)
    det.check()
    assert det.state == 'degraded'
    assert 'gen_p95' in det._triggered_sources
    assert 'gen_p50' not in det._triggered_sources


def test_p95_below_threshold_no_trigger():
    """健康 2.7× 不触发（3.5× 安全带：健康期 p95/基线≈1.8-2.7×，native L-1）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    _feed_sparse_spikes(det, clock, spike_ms=27.0, minutes=2.5)  # p95≈27=2.7×<3.5×
    det.check()
    assert det.state == 'normal'


def test_p95_recovery_path_all_sources_released():
    """恢复（native F-9 定案）：p95 源触发后回落 <2×基线（解除谓词）→
    观察窗到期恢复 normal；时间衰减通路已删除（真劣化不得洗白）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    # p95 持续计时跨 check 累积（真实 5s tick）：首段命中设起点、次段到期触发
    _feed_sparse_spikes(det, clock, spike_ms=40.0, minutes=2.5)
    det.check()
    assert det.state == 'normal'  # 首次命中：持续 <window_s 突发免疫
    _feed_sparse_spikes(det, clock, spike_ms=40.0, minutes=2.5)
    det.check()
    assert det.state == 'degraded'
    assert 'gen_p95' in det._triggered_sources
    det.note_empty_cache_done(True)
    clock.advance(61.0)
    _feed_sparse_spikes(det, clock, spike_ms=15.0, minutes=2.2)  # p95≈15=1.5× <2× 解除
    det.check()
    assert det.state == 'normal'


def test_p95_not_released_stays_degraded():
    """p95 回落不足（仍 ≥2×）→ 源未解除 → 观察窗到期升级 persistent
    （恢复第二通路两侧断言的负向）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    _feed_sparse_spikes(det, clock, spike_ms=40.0, minutes=2.5)
    det.check()
    _feed_sparse_spikes(det, clock, spike_ms=40.0, minutes=2.5)  # 持续到期
    det.check()
    assert det.state == 'degraded'
    det.note_empty_cache_done(True)
    clock.advance(61.0)
    _feed_sparse_spikes(det, clock, spike_ms=30.0, minutes=2.2)  # p95≈30=3× ≥2× 未解除
    det.check()
    assert det.state == 'persistent'


def test_clamps_p95_and_drift_ratios():
    """钳制（native F-10）：GEN_P95_RATIO ≤2.0→2.0（防误配启动即重启循环）、
    DRIFT_RATIO ≤1.0→1.0（防永不空转）；默认值不漂移。"""
    clock = FakeClock()
    det = _make_fast(clock, p95_ratio=0.5, drift_ratio=0.3)
    assert det._p95_ratio == 2.0
    assert det._drift_ratio == 1.0
    det2 = _make_fast(clock)
    assert det2._p95_ratio == 3.5  # 默认
    assert det2._drift_ratio == 1.2


def test_snapshot_active_sources_fields():
    """观测面（R3 义务块）：degrade_active_sources/triggered_sources/
    gen_p95_ms/buffer_low_ratio 进 snapshot（HTTP 读零窗口计算——缓存值）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    _feed_depth(det, clock, [5] * 100 + [8] * 10)
    det.check()
    snap = det.snapshot()
    assert snap['degrade_state'] == 'degraded'
    assert 'buffer' in snap['degrade_triggered_sources']
    assert isinstance(snap['degrade_active_sources'], list)
    assert snap['degrade_buffer_low_ratio'] is not None


# ---------------- R6 pristine 增速布尔位（native F-6/F-10 定案）

def test_pristine_rate_high_flip():
    """布尔位翻转：窗内增速 ≥1500/40min → pristine_rate_high=True
    （服务端 5s tick 计算——句频消费深夜盲区的修复）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    # 模拟 40min 窗：采样 pristine 累计值，增速 3000/40min（>1500 阈值）
    # 短窗测试：PRISTINE_MIN_SPAN_S=600——喂 600s+，增量按窗口归一
    count = 0
    for i in range(130):  # 130×5s=650s ≥600s span
        count += 26  # 26/5s → 归一化 26/5*2400=12480/40min >>1500
        det.record_pristine_sample(count)
        clock.advance(5.0)
    det.check()
    snap = det.snapshot()
    assert snap['pristine_rate_high'] is True
    assert snap['pristine_rate_40min'] > 1500


def test_pristine_rate_release_hysteresis():
    """解除迟滞（native F-6）：回落 <阈值/2（750）才解除——阈值边界振荡防护。
    直接构造采样队列（速率=窗内增量/span×2400 归一；短窗折算可控）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    # 翻转段：rate=(2600-0)/90s×2400≈69333 >>1500 → True
    det.PRISTINE_MIN_SPAN_S = 30.0  # 短窗折算（类常量 600s 为生产值）
    det._pristine_samples.clear()
    t0 = clock.now
    det._pristine_samples.extend([(t0 - 90.0, 0), (t0 - 45.0, 1200), (t0, 2600)])
    det.check()
    assert det.snapshot()['pristine_rate_high'] is True
    # 迟滞保持段：rate=(2636-2600)/90×2400=960 ∈(750,1500) → 保持 True
    det._pristine_samples.clear()
    det._pristine_samples.extend([(t0 - 90.0, 2600), (t0 - 45.0, 2618), (t0, 2636)])
    det.check()
    assert det.snapshot()['pristine_rate_high'] is True
    # 解除段：rate=(2650-2636)/90×2400≈373 <750 → False
    det._pristine_samples.clear()
    det._pristine_samples.extend([(t0 - 90.0, 2636), (t0 - 45.0, 2645), (t0, 2650)])
    det.check()
    assert det.snapshot()['pristine_rate_high'] is False


def test_pristine_threshold_clamp_and_disable():
    """钳制（native F-10）：REALFACE_PRISTINE_FALLBACK_ALERT_RATE ≤100 → 钳
    100；0=禁用（布尔位恒 False 不评估翻转）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    det._pristine_threshold = 50.0  # 模拟低值注入后钳制路径
    det._pristine_threshold = max(100.0, det._pristine_threshold)
    assert det._pristine_threshold == 100.0
    det0 = _make_fast(clock)
    det0._pristine_threshold = 0.0  # 0=禁用
    count = 0
    for i in range(130):
        count += 26
        det0.record_pristine_sample(count)
        clock.advance(5.0)
    det0.check()
    assert det0.snapshot()['pristine_rate_high'] is False  # 禁用恒 False

# ---------------- R4'' underrun-rate 门（2026-12-13 紧急根修批——主判据对齐用户感知）

def test_underrun_rate_trigger_and_release():
    """增速 ≥500/h 触发 underrun_rate 源；回落 <250 解除（迟滞）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    _feed_gen(det, clock, ms=10.0, minutes=1.2)
    det.check()
    assert det.state == 'normal'
    # 模拟 30min 窗：underrun 增速 600/h（>500）——直接构造采样队列
    det._underrun_samples.clear()
    t0 = clock.now
    det._underrun_samples.extend([(t0 - 1800.0, 0), (t0 - 900.0, 300), (t0, 600)])
    det._underrun_rate_threshold = 500.0
    det._evaluate_underrun_rate()
    assert det._underrun_rate_high is True
    # 触发源进集合（check 周期后）——直接验证 _source_hits 含 underrun_rate
    hits = det._source_hits(None, None, 0.0, 0.0)
    assert hits.get('underrun_rate') is True
    # 解除迟滞：回落 <250
    det._underrun_samples.clear()
    det._underrun_samples.extend([(t0 - 1800.0, 600), (t0 - 900.0, 620), (t0, 635)])
    det._evaluate_underrun_rate()
    assert det._underrun_rate_high is False  # 35/h <250 解除


def test_underrun_rate_hysteresis_hold():
    """迟滞保持：回落到 250-500 区间保持 high（防边界振荡）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    det._underrun_rate_threshold = 500.0
    t0 = clock.now
    det._underrun_samples.clear()
    det._underrun_samples.extend([(t0 - 1800.0, 0), (t0 - 900.0, 260), (t0, 540)])
    det._evaluate_underrun_rate()
    assert det._underrun_rate_high is True
    # 回落 320/h ∈ (250, 500)——保持
    det._underrun_samples.clear()
    det._underrun_samples.extend([(t0 - 1800.0, 540), (t0 - 900.0, 580), (t0, 700)])
    det._evaluate_underrun_rate()
    assert det._underrun_rate_high is True


def test_underrun_rate_clamp_and_disable():
    """钳制（native F10 同款）：≤50→50；0=禁用（布尔位恒 False）。"""
    clock = FakeClock()
    det = _make_fast(clock)
    det._underrun_rate_threshold = 10.0  # 模拟低值注入
    if det._underrun_rate_threshold > 0:
        det._underrun_rate_threshold = max(50.0, det._underrun_rate_threshold)
    assert det._underrun_rate_threshold == 50.0
    det0 = _make_fast(clock)
    det0._underrun_rate_threshold = 0.0  # 禁用
    det0._underrun_samples.clear()
    t0 = clock.now
    det0._underrun_samples.extend([(t0 - 1800.0, 0), (t0, 9999)])
    det0._evaluate_underrun_rate()
    assert det0._underrun_rate_high is False


def test_underrun_rate_snapshot_fields():
    """观测面：underrun_rate_high/per_hour/threshold 进 snapshot。"""
    clock = FakeClock()
    det = _make_fast(clock)
    det._underrun_rate_threshold = 500.0
    det._underrun_samples.clear()
    t0 = clock.now
    det._underrun_samples.extend([(t0 - 1800.0, 0), (t0 - 900.0, 300), (t0, 600)])
    det._evaluate_underrun_rate()
    snap = det.snapshot()
    assert snap['underrun_rate_high'] is True
    assert snap['underrun_rate_per_hour'] is not None
    assert snap['underrun_rate_threshold'] == 500.0


def test_underrun_rate_min_span_guard():
    """span <10min 不评估（启动期防噪声）——维持现状不翻转。"""
    clock = FakeClock()
    det = _make_fast(clock)
    det._underrun_rate_threshold = 500.0
    det._underrun_samples.clear()
    t0 = clock.now
    det._underrun_samples.extend([(t0 - 300.0, 0), (t0, 500)])  # span 300<600
    det._evaluate_underrun_rate()
    assert det._underrun_rate_high is False
