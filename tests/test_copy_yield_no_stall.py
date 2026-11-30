# -*- coding: utf-8 -*-
"""动态文案让位（copy_yield）不 stall 的可证伪测试（2026-11-30，病症③）。

用户病症③：唱歌期间进入其它消息，歌毕处理完后，动态文案变成「几分钟处理
一条」。H2 主因（synthesis_manager 等槽计数泄漏，致 _inline_produce_waiters
永久 >0 → 文案让位轮转误判有等待者 → 每段卡 60s）已修；残留疑点是 log21 见
`[copy-yield] 文案让位等待超时（已等 312.1s ≈ 上限 30s）`。

静态审查结论：312s 是【计时口径假象】，非真实 312s 等待——`_copy_yield_t0`
仅在「队列仅剩文案段、即将消费文案」时由 _copy_defer_if_upstream_supply_locked
管理；队列存在非文案条目时该函数不被调用（让位扫描已优先放行非文案），
t0 不复位；队列重新排空到仅剩文案时，陈旧 t0 使 now-t0 远超 timeout →
保险丝【立即】放行一段文案并复位 t0（日志显示「已等 312s」但实际是放行，
不是等了 312s）。本测试用可证伪场景锁住这个结论，证明：
  ① 供给结束时 copy 立即放行（陈旧 t0 被复位，不阻塞）；
  ② 陈旧 t0 + 供给仍活跃 → 保险丝立即放行（防饿死，非真 stall）；
  ③ 供给活跃 + 新鲜 t0（< timeout）→ copy 正确让位（不误放行）；
  ④ 供给活跃时 t0 正确武装。
若这些断言在旧代码上失败 = 真实 stall bug 存在；通过 = 312s 确为假象。
"""
import threading
import time

import pytest

from utils.audio.playback_manager import PlaybackMixin
from utils.audio.queue_manager import QueueMixin


class _QueueCfg:
    def __init__(self, mapping):
        self._m = {"filter": {"priority_mapping": mapping},
                   "play_audio": {"copy_yield_timeout_s": 30.0}}

    def get(self, *keys):
        cur = self._m
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return None
            cur = cur[k]
        return cur


_MAPPING = {"read_comment": 100, "comment": 100, "trends_copywriting": 10,
            "song": 300}


def _make_host():
    class _Impl(PlaybackMixin, QueueMixin):
        pass

    pb = _Impl()
    pb.config = _QueueCfg(dict(_MAPPING))
    pb.voice_tmp_path_queue_lock = threading.RLock()
    return pb


@pytest.fixture(autouse=True)
def _reset_state():
    QueueMixin._reply_gate_active.clear()
    QueueMixin._llm_inflight.clear()
    yield
    QueueMixin._reply_gate_active.clear()
    QueueMixin._llm_inflight.clear()


def _call_defer(pb):
    """忠实调用：持 voice_tmp_path_queue_lock（生产同口径）。"""
    with pb.voice_tmp_path_queue_lock:
        return pb._copy_defer_if_upstream_supply_locked()


def _set_active(pb, link, ts_offset):
    """在 _reply_gate_active 登记一条供给，ts_offset=相对 now 的秒数。"""
    now = time.monotonic()
    with QueueMixin._reply_gate_lock:
        QueueMixin._reply_gate_active[str(link)] = now + ts_offset


def test_no_supply_stale_t0_releases_copy_immediately():
    """① 供给已结束（_reply_gate_active 空、_llm_inflight 空），即便 _copy_yield_t0
    是陈旧值（模拟长时间未调用的间隙）→ copy 立即放行，t0 复位。证明供给结束
    后文案不会被陈旧计时卡住 = 病症③「几分钟一条」的陈旧计时假象不成立。"""
    pb = _make_host()
    pb._copy_yield_t0 = time.monotonic() - 312.0  # 陈旧（模拟 312s 间隙）
    res = _call_defer(pb)
    assert res is None, f"无供给应放行 copy（返回 None），实际={res}"
    assert pb._copy_yield_t0 is None, "无供给应复位 t0"


def test_active_supply_stale_t0_fuse_releases_one_copy():
    """② 供给仍活跃（窗口内），但 t0 陈旧（312s 间隙）→ 保险丝立即放行一段
    copy（防饿死），t0 复位。这是 log21「已等 312.1s」的真实语义：不是等了
    312s，而是间隙后重入时保险丝立即放行。证明无永久/长时 stall。"""
    pb = _make_host()
    _set_active(pb, "X", -10.0)  # 10s 前登记，仍在 60s 窗口内=活跃
    pb._copy_yield_t0 = time.monotonic() - 312.0  # 陈旧（>30s timeout）
    res = _call_defer(pb)
    assert res is None, f"保险丝应放行 copy（返回 None），实际={res}"
    assert pb._copy_yield_t0 is None, "保险丝放行后应复位 t0"


def test_active_supply_fresh_t0_defers_copy():
    """③ 供给活跃 + t0 新鲜（< timeout）→ copy 正确让位（返回 defer 元组），
    不误放行。证明让位语义在正常时序下工作（文案不抢在在途回复前）。"""
    pb = _make_host()
    _set_active(pb, "X", -5.0)
    pb._copy_yield_t0 = time.monotonic() - 5.0  # 新鲜（5s < 30s）
    res = _call_defer(pb)
    assert res is not None, f"供给活跃+新鲜t0应让位（返回 defer），实际={res}"
    assert res[1] > 0, f"defer 元组应有等待秒数，实际={res}"


def test_active_supply_arms_t0_when_unset():
    """④ 供给活跃且 t0 未置位 → 武装 t0 并让位（下一轮以 now 为基准计时）。"""
    pb = _make_host()
    _set_active(pb, "X", -5.0)
    pb._copy_yield_t0 = None
    res = _call_defer(pb)
    assert res is not None, "应让位"
    assert pb._copy_yield_t0 is not None, "应武装 t0"


def test_no_supply_fresh_t0_still_releases_and_resets():
    """⑤ 回归：供给结束时即便 t0 新鲜也放行并复位（让位由供给存在性决定，
    不由 t0 决定）。"""
    pb = _make_host()
    pb._copy_yield_t0 = time.monotonic() - 1.0
    res = _call_defer(pb)
    assert res is None
    assert pb._copy_yield_t0 is None
