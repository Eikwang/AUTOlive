# -*- coding: utf-8 -*-
"""空闲自愈重启调度单测（2026-12-09 批次 T4/E6，T3 判定面）。

覆盖（T4 义务块）：空闲判定（无活跃语音段 E2 + 无在途推送）、阈值配置、
禁用路径（restart_interval_s=0）、fail-safe（输入缺失宁可不重启）。
计时源/归零语义见决策记录（runtime 文件 mtime，重启自动归零——
属运行时行为，此处锁定判定纯函数的全部分支）。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from frontend.main import AutoliveApp  # noqa: E402  （先例：test_chat_asr_fix）

_decide = AutoliveApp._realface_restart_decision

# 判定通过基线参数：超 6h 阈值 + 服务活 + 空闲 + 无近期推送
_OK = dict(interval_s=21600.0, service_alive=True, runtime_s=21700.0,
           seg_chunk_total=0, last_push_age_s=120.0)


def test_restart_when_all_conditions_met():
    """全部满足（超时+空闲+无在途推送）→ restart。"""
    assert _decide(**_OK) == 'restart'


def test_disabled_when_interval_zero():
    """禁用路径：restart_interval_s=0/负 → 永不重启。"""
    assert _decide(**{**_OK, 'interval_s': 0.0}) is None
    assert _decide(**{**_OK, 'interval_s': -1.0}) is None


def test_not_alive_no_restart():
    """服务不在跑：无自愈对象（拉起链/用户负责）。"""
    assert _decide(**{**_OK, 'service_alive': False}) is None


def test_not_timed_out():
    """运行时长未超阈值 → 不重启。"""
    assert _decide(**{**_OK, 'runtime_s': 21599.0}) is None


def test_active_segment_blocks():
    """E2：有活跃语音段（句中）→ 重启会断播，禁止。"""
    assert _decide(**{**_OK, 'seg_chunk_total': 5}) is None


def test_recent_push_blocks():
    """E2：60s 内有推送（在途 push_full 保护窗）→ 禁止。"""
    assert _decide(**{**_OK, 'last_push_age_s': 30.0}) is None


def test_missing_push_age_blocks():
    """fail-safe：last_push_time 未知（/realface_status 不可达）→ 宁可不重启。"""
    assert _decide(**{**_OK, 'last_push_age_s': None}) is None


def test_missing_runtime_blocks():
    """fail-safe：runtime 未知 → 不重启。"""
    assert _decide(**{**_OK, 'runtime_s': None}) is None


def test_missing_seg_total_allows():
    """seg_chunk_total 缺失（旧服务端/短暂竞态）→ 容忍（0/None 均视为空闲）。"""
    assert _decide(**{**_OK, 'seg_chunk_total': None}) == 'restart'


def test_garbage_interval_failsafe():
    """非法 interval 类型 → fail-safe 不重启。"""
    assert _decide(**{**_OK, 'interval_s': 'abc'}) is None


def test_custom_idle_window():
    """idle_min_s 可调：120s 保护窗下 90s 前推送允许、200s 前禁止。"""
    ok = {**_OK, 'last_push_age_s': 90.0}
    assert _decide(**ok, idle_min_s=60.0) == 'restart'   # 默认 60s 窗：90s 前推送够老
    assert _decide(**ok, idle_min_s=120.0) is None        # 收紧 120s：90s 太新
