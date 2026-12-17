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

# 判定通过基线：句柄在场+已死+未 halt+无冷却
_CIR_OK = dict(enabled=True, service_alive=False,
               has_handle=True, underrun_rate_high=False,
               now_s=1000.0, last_success_at=None, last_fail_at=None,
               fail_streak=0, halted=False,
               success_cooldown_s=1800.0, fail_cooldown_s=1800.0,
               max_fail_streak=3)


def test_circuit_death_flip_triggers():
    """死亡翻转触发：句柄在场+服务已死（本 webui 拉起的意外死亡——看门狗
    自杀 os._exit 52/崩溃形态）。"""
    assert _decide_circuit(**_CIR_OK) == 'restart'


def test_circuit_no_handle_no_trigger():
    """句柄缺失（用户前端停止——stop_program 终止+清句柄）→ 不触发
    （防误拉）。2026-12-14 实播修正：判据=句柄在场（was_alive 观察历史判据
    已退役——60s tick 在 55s 短命进程的活窗内可能零观察=死亡重拉静默失效
    实锤）。"""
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
    """熔断阈值 1500/h（2026-12-17 12H 实拍校准 500→1500——556/h 形态=
    重发兜底观众无感的轻微漏损，500 语义过时空转重拉 21 次/12H）；
    30min 窗/10min 最小 span 语义不变。"""
    assert AutoliveApp.UNDERRUN_RATE_RESTART == 1500.0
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


# ---------------- 启动期误杀根修（2026-12-16，用户实报：点启动 10s 后即
# 触发自动恢复重启——句柄登记到 /status 监听之间是模型加载窗口，探测必
# 失败而进程活着，原「探测失败=死亡」判据在启动期必误判误杀）。观测面
# 三参数 proc_dead/was_ever_alive/last_start_at；缺省 None=未知态走旧
# 语义兜底（上方既有测试即兼容证明）。 ----------------


def test_circuit_startup_grace_waits():
    """启动宽限内等待：进程活着（poll None）+从未观测到存活+拉起 30s
    （<120s 超时）→ 不判死亡（本 bug 修复的直接场景——原判据在此必
    误触发重拉）。"""
    assert _decide_circuit(**{**_CIR_OK, 'proc_dead': False,
                              'was_ever_alive': False,
                              'last_start_at': 970.0,
                              'startup_timeout_s': 120.0}) is None  # 1000-970=30s


def test_circuit_startup_exhausted_restarts():
    """启动卡死：进程活着但拉起 200s 从未就绪（≥120s 超时）→ 落穿启动
    保护门，死亡翻转判据重拉（补「起不来」盲区）。"""
    assert _decide_circuit(**{**_CIR_OK, 'proc_dead': False,
                              'was_ever_alive': False,
                              'last_start_at': 800.0,
                              'startup_timeout_s': 120.0}) == 'restart'


def test_circuit_startup_exhausted_respects_death_cooldown():
    """启动卡死落穿后仍受死亡节流约束（120s 内不重复拉——防「起不来→
    拉」风暴）。"""
    assert _decide_circuit(**{**_CIR_OK, 'proc_dead': False,
                              'was_ever_alive': False,
                              'last_start_at': 800.0,
                              'startup_timeout_s': 120.0,
                              'last_death_restart_at': 940.0,
                              'death_streak': 1}) is None  # 60s 内


def test_circuit_proc_dead_immediate_despite_grace_inputs():
    """真死亡（poll 退出事实）不被启动宽限拦截：进程已退出即判，拉起
    时刻再新/就绪观测再缺都不等——T2 的 55s 短命进程死亡检出目标不回归。"""
    assert _decide_circuit(**{**_CIR_OK, 'proc_dead': True,
                              'was_ever_alive': False,
                              'last_start_at': 998.0,
                              'startup_timeout_s': 120.0}) == 'restart'  # 拉起 2s 即死


def test_circuit_ever_alive_not_in_grace():
    """曾观测到存活后探测失败（运行期 HTTP 失败/句柄仍在）→ 不受启动
    宽限保护（T2 既有死亡翻转语义保留）。"""
    assert _decide_circuit(**{**_CIR_OK, 'proc_dead': False,
                              'was_ever_alive': True,
                              'last_start_at': 970.0,
                              'startup_timeout_s': 120.0}) == 'restart'


def test_circuit_grace_needs_observability():
    """观测面缺失（proc_dead 未传=None——测试/旧调用面）→ 保护门不启用，
    原判据兜底触发（兼容性 spec：缺省输入行为与 2026-12-14 版一致）。"""
    assert _decide_circuit(**_CIR_OK) == 'restart'


def test_circuit_startup_timeout_constant():
    """启动超时 120s：与实测就绪 ~23s 留 5 倍余量；与死亡节流同值。"""
    assert AutoliveApp.STARTUP_TIMEOUT_S == 120.0
