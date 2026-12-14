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


# ---------------- R4 persistent 自动恢复（2026-12-12 根修批次，autoplan rec
# 批准；native F-2/F-3/F-5/F-11 定案）——决策纯函数全分支+独立于 T3 开关

_decide_r4 = AutoliveApp._realface_persistent_decision

# 判定通过基线：开关启用+服务活+persistent+无冷却+无失败+未 halt
_R4_OK = dict(enabled=True, service_alive=True, degrade_state='persistent',
              now_s=1000.0, last_success_at=None, last_fail_at=None,
              fail_streak=0, halted=False)


def test_r4_restart_when_persistent():
    """R4：persistent+启用+冷却外 → restart（**不带空闲门**——persistent 必在
    句中，frontend/main.py:955-958 空闲门字面复用永不触发的前科形态）。"""
    assert _decide_r4(**_R4_OK) == 'restart'


def test_r4_only_persistent_triggers():
    """R4 仅 persistent 触发：degraded/normal 不触发（degraded 走 empty_cache
    自愈层）。"""
    assert _decide_r4(**{**_R4_OK, 'degrade_state': 'degraded'}) is None
    assert _decide_r4(**{**_R4_OK, 'degrade_state': 'normal'}) is None
    assert _decide_r4(**{**_R4_OK, 'degrade_state': None}) is None


def test_r4_disabled_switch_blocks():
    """禁用四件套之开关：persistent_auto_restart=False → 永不触发。"""
    assert _decide_r4(**{**_R4_OK, 'enabled': False}) is None


def test_r4_not_alive_blocks():
    """服务不在跑：无自愈对象。"""
    assert _decide_r4(**{**_R4_OK, 'service_alive': False}) is None


def test_r4_success_cooldown_blocks():
    """成功冷却（1800s，对齐 REALFACE_DEGRADE_COOLDOWN_S）：冷却内不重启。"""
    assert _decide_r4(**{**_R4_OK, 'last_success_at': 900.0}) is None  # 100s 内
    assert _decide_r4(**{**_R4_OK, 'last_success_at': -1000.0}) == 'restart'  # 2000s 外


def test_r4_fail_cooldown_blocks():
    """失败冷却（≥1800s，native F-2）：失败后冷却内不重试（防杀/拉风暴）。"""
    assert _decide_r4(**{**_R4_OK, 'last_fail_at': 990.0,
                         'fail_streak': 1}) is None  # 10s 内
    assert _decide_r4(**{**_R4_OK, 'last_fail_at': -900.0,
                         'fail_streak': 1}) == 'restart'  # 1900s 外


def test_r4_fail_streak_limit_halts():
    """失败达限（连续 3 次，native F-2）：halted=True 停止自动重试（转人工）；
    fail_streak 双保险。"""
    assert _decide_r4(**{**_R4_OK, 'halted': True}) is None
    assert _decide_r4(**{**_R4_OK, 'fail_streak': 3}) is None
    assert _decide_r4(**{**_R4_OK, 'fail_streak': 2}) == 'restart'  # 未达限


def test_r4_independent_of_t3_switch():
    """native F-11：R4 决策**独立于 restart_interval_s**——T3 默认 0 禁用不得
    短路 R4 路径（决策函数签名无 interval_s 参数=结构保证）。"""
    assert 'interval_s' not in _decide_r4.__code__.co_varnames
    # T3 禁用形态下 R4 仍 restart（模拟调度循环的真实输入）
    assert _decide_r4(**_R4_OK) == 'restart'


def test_r4_garbage_inputs_failsafe():
    """fail-safe：输入损坏 → 不重启（宁可不重启不误伤直播）。"""
    assert _decide_r4(**{**_R4_OK, 'degrade_state': object()}) is None
    assert _decide_r4(**{**_R4_OK, 'now_s': 'garbage',
                         'last_success_at': 500.0}) is None  # 冷却比较路径触发 float 失败


# ---------------- 死亡重拉+underrun 熔断（2026-12-14 实播五连败根修批 T2）——
# 渲染线程无声挂死于 C 扩展（CUDA/ORT）→ 服务端检测全盲（degrade 恒 normal）
# → 前端独立判定双触发源（死亡翻转+underrun 增速）；退避复用 R4 记账

_decide_circuit = AutoliveApp._realface_circuit_decision

# 判定通过基线：曾活+已死+句柄在场+未 halt+无冷却
_CIR_OK = dict(enabled=True, was_alive=True, service_alive=False,
               has_handle=True, underrun_rate_high=False,
               now_s=1000.0, last_success_at=None, last_fail_at=None,
               fail_streak=0, halted=False,
               success_cooldown_s=1800.0, fail_cooldown_s=1800.0,
               max_fail_streak=3)


def test_circuit_death_flip_triggers():
    """死亡翻转触发：曾活→死+句柄在场（本 webui 拉起的意外死亡——看门狗
    自杀 os._exit 52/崩溃形态）。"""
    assert _decide_circuit(**_CIR_OK) == 'restart'


def test_circuit_never_alive_no_trigger():
    """从未活过（用户未开数字人）→ 不触发（was_alive=False——启动以来从未
    探测到 alive，不存在「意外死亡」语义）。"""
    assert _decide_circuit(**{**_CIR_OK, 'was_alive': False}) is None


def test_circuit_no_handle_no_trigger():
    """句柄缺失（用户前端停止——stop_program 终止+清句柄）→ 不触发
    （防误拉）。"""
    assert _decide_circuit(**{**_CIR_OK, 'has_handle': False}) is None


def test_circuit_still_alive_death_source_idle():
    """服务仍活 → 死亡翻转源不成立（只有 underrun 源可触发）。"""
    assert _decide_circuit(**{**_CIR_OK, 'service_alive': True}) is None
    # 但 underrun 源独立成立
    assert _decide_circuit(**{**_CIR_OK, 'service_alive': True,
                              'underrun_rate_high': True}) == 'restart'


def test_circuit_underrun_triggers_when_alive():
    """underrun 熔断触发：增速超阈+服务活（画面定格实证——渲染线程死时
    /status 仍可达、underruns 暴涨，前端唯一能看见）。"""
    assert _decide_circuit(**{**_CIR_OK, 'service_alive': True,
                              'underrun_rate_high': True}) == 'restart'


def test_circuit_underrun_requires_alive():
    """underrun 源要求服务活（死亡场景 underruns 无新数据源——死亡交给
    death_flip 源）。"""
    assert _decide_circuit(**{**_CIR_OK, 'service_alive': False,
                              'underrun_rate_high': True}) == 'restart'  # death_flip 兜底


def test_circuit_halted_and_limit_block():
    """halted（连续失败转人工）/失败达限 → 永不触发（复用 R4 记账）。"""
    assert _decide_circuit(**{**_CIR_OK, 'halted': True}) is None
    assert _decide_circuit(**{**_CIR_OK, 'fail_streak': 3}) is None
    assert _decide_circuit(**{**_CIR_OK, 'fail_streak': 2}) == 'restart'


def test_circuit_cooldowns_block():
    """成功冷却约束 underrun 源（死亡源跳过——见 test_circuit_death_bypasses_
    success_cooldown）；失败冷却两源都约束（native F-2 防杀/拉风暴）。"""
    assert _decide_circuit(**{**_CIR_OK, 'service_alive': True,
                              'underrun_rate_high': True,
                              'last_success_at': 900.0}) is None  # underrun 源被成功冷却挡
    assert _decide_circuit(**{**_CIR_OK, 'service_alive': True,
                              'underrun_rate_high': True,
                              'last_success_at': -1000.0}) == 'restart'  # 2000s 外
    assert _decide_circuit(**{**_CIR_OK, 'last_fail_at': 990.0,
                              'fail_streak': 1}) is None  # 失败冷却 10s 内（死亡源也被挡）
    assert _decide_circuit(**{**_CIR_OK, 'last_fail_at': -900.0,
                              'fail_streak': 1}) == 'restart'  # 1900s 外放行


def test_circuit_disabled_switch_blocks():
    """kill switch（REALFACE_UNDERRUN_RESTART=0 → enabled=False）→ 永不触发。"""
    assert _decide_circuit(**{**_CIR_OK, 'enabled': False}) is None


def test_circuit_garbage_inputs_failsafe():
    """fail-safe：输入损坏 → 不重启。"""
    assert _decide_circuit(**{**_CIR_OK, 'now_s': 'garbage',
                              'last_success_at': 500.0}) is None
    assert _decide_circuit(**{**_CIR_OK, 'fail_streak': 'abc'}) is None


def test_circuit_rate_threshold_constant():
    """熔断阈值 500/h 与服务端 R4'' 同语义（30min 窗——复用增速口径）。"""
    assert AutoliveApp.UNDERRUN_RATE_RESTART == 500.0
    assert AutoliveApp.UNDERRUN_WINDOW_S == 1800.0
    assert AutoliveApp.UNDERRUN_MIN_SPAN_S == 600.0


def test_circuit_death_bypasses_success_cooldown():
    """死亡翻转跳过成功冷却（硬故障=进程已不存在无杀/拉风暴；成功冷却只
    约束 underrun 源）——成功冷却内死亡仍立即重拉。"""
    assert _decide_circuit(**{**_CIR_OK, 'last_success_at': 900.0}) == 'restart'


def test_circuit_death_cooldown_throttles():
    """死亡节流 120s：上次死亡重拉 100s 内不重复拉（防秒死循环——T1 豁免
    30s+杀 10s+tick 60s ≈ 最快 100s 周期）。"""
    assert _decide_circuit(**{**_CIR_OK, 'last_death_restart_at': 940.0,
                              'death_streak': 1}) is None  # 60s 内
    assert _decide_circuit(**{**_CIR_OK, 'last_death_restart_at': 700.0,
                              'death_streak': 1}) == 'restart'  # 300s 外


def test_circuit_death_streak_limit():
    """死亡连击达限 3 次 → 不再拉（防无限拉起循环——拉起成功不进
    fail_streak，halted 永不可达的独立上限）。"""
    assert _decide_circuit(**{**_CIR_OK, 'death_streak': 3}) is None
    assert _decide_circuit(**{**_CIR_OK, 'death_streak': 2}) == 'restart'
