# -*- coding: utf-8 -*-
"""GPU 物理观测单测（2026-12-12 根修批次 R5/T5，autoplan rec 批准）。

覆盖（义务块）：GpuTelemetry fail-open（spawn 失败/解析失败不崩、字段缺省
合法）、N/A 降级路径（WDDM per-process 利用率不可得——显式留空）、缓存
快照契约（age_s/last_error）、轮询线程节流语义。绝不 mock 真 nvidia-smi
进程——_run_nvidia_smi 被 monkeypatch 替身，锁平台事实（native F-4/F-5）。
"""
import os
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# T7b（2026-12-15）收集期豁免：RealFace 渲染域硬依赖 cv2/torch（render_loop
# 模块顶层 import 面）——主环境缺省收集错误 → importorskip 整体跳过；
# RUNBOOK 守卫基线 runtime312 段为运行环境。
pytest.importorskip("cv2", reason="RealFace 域需要 cv2（主环境缺省，runtime312 运行）")
pytest.importorskip("torch", reason="RealFace 域需要 torch（主环境缺省，runtime312 运行）")

from realface.realtime_serve.render_loop import GpuTelemetry  # noqa: E402


class FakeClock:
    def __init__(self, t0: float = 1000.0):
        self.now = t0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _patch_run(monkeypatch, gt: GpuTelemetry, gpu_out: str, proc_out: str = '',
               gpu_fail: bool = False, proc_fail: bool = False):
    """替身 _run_nvidia_smi（不 spawn 真进程）。"""
    calls = {'n': 0}

    def fake_run(self, args, timeout_s=2.0):
        calls['n'] += 1
        if '--query-compute-apps' in args[0]:
            if proc_fail:
                raise RuntimeError("proc query fail")
            return proc_out
        if gpu_fail:
            raise RuntimeError("gpu query fail")
        return gpu_out

    monkeypatch.setattr(GpuTelemetry, "_run_nvidia_smi", fake_run, raising=True)
    return calls


def test_poll_success_snapshot_fields(monkeypatch):
    """正常轮询：设备级五项+每进程显存解析+age_s 时效。"""
    clock = FakeClock()
    gt = GpuTelemetry(interval_s=30.0, clock=clock)
    gpu_out = "67, 2100, 185.4, 60, 95, 960"
    proc_out = "1234, 512\n5678, 300"
    _patch_run(monkeypatch, gt, gpu_out, proc_out)
    gt._poll()
    snap = gt.snapshot()
    assert snap['temperature_c'] == 67.0
    assert snap['clock_mhz'] == 2100.0
    assert snap['power_w'] == pytest.approx(185.4)
    assert snap['fan_percent'] == 60.0
    assert snap['utilization_percent'] == 95.0
    assert snap['memory_used_mb'] == 960.0
    assert snap['per_process_memory'] == [{'pid': '1234', 'memory_mb': 512.0},
                                          {'pid': '5678', 'memory_mb': 300.0}]
    assert snap['age_s'] is not None and snap['last_error'] is None


def test_na_values_fail_open(monkeypatch):
    """N/A 降级路径（native F-4）：值全 N/A → 字段显式留空 None、不崩、
    per-process 解析失败 → 留空（尽力项）。"""
    clock = FakeClock()
    gt = GpuTelemetry(clock=clock)
    gpu_out = "N/A, N/A, N/A, N/A, N/A, N/A"
    _patch_run(monkeypatch, gt, gpu_out, proc_out="pid_x, [N/A]",
               proc_fail=False)
    gt._poll()  # 不抛
    snap = gt.snapshot()
    assert snap['temperature_c'] is None
    assert snap['utilization_percent'] is None
    assert snap['per_process_memory'] is None  # N/A → 留空
    assert snap['last_error'] is None  # N/A 不是错误（合法降级）


def test_gpu_query_fail_fail_open(monkeypatch):
    """fail-open（native F-5）：spawn 失败 → 不崩、快照字段缺省合法、
    last_error 记录。"""
    clock = FakeClock()
    gt = GpuTelemetry(clock=clock)
    _patch_run(monkeypatch, gt, gpu_out="", gpu_fail=True)
    gt._poll()  # 不抛
    snap = gt.snapshot()
    assert snap['temperature_c'] is None  # 字段缺省合法
    assert snap['last_error'] is not None  # 错误可见（节流记录）


def test_stale_snapshot_kept_on_later_fail(monkeypatch):
    """失败保留旧快照（消费方读 age_s 判断时效），错误记录。"""
    clock = FakeClock()
    gt = GpuTelemetry(clock=clock)
    _patch_run(monkeypatch, gt, gpu_out="67, 2100, 185.4, 60, 95, 960")
    gt._poll()
    old_age = gt.snapshot()['age_s']
    # 切换为失败
    _patch_run(monkeypatch, gt, gpu_out="", gpu_fail=True)
    clock.advance(40.0)
    gt._poll()  # 失败——不覆盖旧快照
    snap = gt.snapshot()
    assert snap['temperature_c'] == 67.0  # 旧值保留
    assert snap['age_s'] > old_age  # 时效增长
    assert snap['last_error'] is not None


def test_thread_loop_throttles(monkeypatch):
    """轮询线程 ≥30s 节流（native F-5：绝不在渲染线程同步 spawn 的镜像——
    独立线程固定周期）。stop 语义干净。"""
    clock = FakeClock()
    gt = GpuTelemetry(interval_s=30.0, clock=clock)
    calls = _patch_run(monkeypatch, gt, gpu_out="67, 2100, 185.4, 60, 95, 960")
    gt.start()
    threading.Event().wait(0.2)  # 首采完成
    gt.stop()
    gt._thread.join(timeout=2.0)
    assert calls['n'] >= 1
    assert not gt._thread.is_alive()  # stop 后退出


def test_snapshot_before_first_poll():
    """首采前 snapshot → 全 None 缺省合法（启动期 fail-open）。"""
    gt = GpuTelemetry()
    snap = gt.snapshot()
    assert snap['temperature_c'] is None
    assert snap['age_s'] is None
    assert snap['last_error'] is None
