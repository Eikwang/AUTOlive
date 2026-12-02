# -*- coding: UTF-8 -*-
"""定时任务两项细节优化守卫测试（2026-12-02）

1. {time} 播报前瞻 +1 分钟：调用→合成→播报存在延迟，生成时按当前时间
   +1min 对齐真实播报时刻（含分钟进位、整点跨小时、午夜跨天、时段边界）。
2. 唱歌期间跳过定时任务：点歌进入唱歌时间（CopySpecialState.FROZEN）后，
   定时任务报时文案会过时，_emit_copy_task 入口检测冻结态并跳过本轮；
   闲时任务不走该入口，不受影响。
"""

from unittest.mock import MagicMock

import pytest

from utils.audio.copy_special_state import CopySpecialState, CopySpecialStateHolder
from utils.common_original import Common
from utils.task_scheduler import TaskScheduler


def make_ts():
    cfg = MagicMock()
    mh = MagicMock()
    mh.config = cfg
    mh.common = Common()
    ts = TaskScheduler(config=cfg, common=mh.common, my_handle=mh, platform="bilibili")
    return ts, mh


# ---------- ① {time} 播报前瞻 +1 分钟 ----------

class TestBuildTimeLookaheadOneMinute:
    @staticmethod
    def _desc(ts, hour, minute):
        ts.common.get_bj_time = MagicMock(return_value=(hour, minute))
        return ts._build_time_desc()

    def test_plain_plus_one(self):
        ts, _ = make_ts()
        assert self._desc(ts, 15, 32) == "下午3点33分"

    def test_minute_carries_to_next_hour(self):
        ts, _ = make_ts()
        # 15:59 +1 = 16:00 → 下午4点0分
        assert self._desc(ts, 15, 59) == "下午4点0分"

    def test_midnight_rollover(self):
        ts, _ = make_ts()
        # 23:59 +1 = 00:00 → 凌晨0点0分
        assert self._desc(ts, 23, 59) == "凌晨0点0分"

    def test_evening_period_boundary_uses_new_hour(self):
        ts, _ = make_ts()
        # 17:59 +1 = 18:00 → 时段判定用新 hour：18<=18<20 傍晚
        assert self._desc(ts, 17, 59) == "傍晚6点0分"

    def test_morning_period_boundary_uses_new_hour(self):
        ts, _ = make_ts()
        # 8:59 +1 = 9:00 → 9<=9<12 上午
        assert self._desc(ts, 8, 59) == "上午9点0分"

    def test_before_midnight_evening(self):
        ts, _ = make_ts()
        # 22:30 +1 = 22:31 → 晚上10点31分
        assert self._desc(ts, 22, 30) == "晚上10点31分"


# ---------- ② 唱歌期间跳过定时任务 ----------

class TestEmitCopyTaskSingingSkip:
    def test_skips_when_frozen(self):
        ts, mh = make_ts()
        holder = CopySpecialStateHolder()
        holder.transition("song_anchor_set")  # NORMAL → FROZEN
        mh.audio._copy_state_holder = holder

        result = ts._emit_copy_task(["现在是{time}"])

        assert result is None
        mh.process_data.assert_not_called()

    def test_runs_when_normal(self):
        ts, mh = make_ts()
        holder = CopySpecialStateHolder()  # 默认 NORMAL
        mh.audio._copy_state_holder = holder

        result = ts._emit_copy_task(["现在是{time}"])

        assert result is not None
        mh.process_data.assert_called_once()

    def test_runs_when_holder_absent(self):
        """状态机未创建（宿主未初始化）→ 视为不在唱歌，不阻断。"""
        ts, mh = make_ts()
        mh.audio._copy_state_holder = None

        result = ts._emit_copy_task(["现在是{time}"])

        assert result is not None
        mh.process_data.assert_called_once()

    def test_runs_when_audio_absent(self):
        ts, mh = make_ts()
        mh.audio = None

        result = ts._emit_copy_task(["现在是{time}"])

        assert result is not None
        mh.process_data.assert_called_once()

    def test_runs_when_my_handle_none(self):
        """my_handle 未就绪 → 不抛错、不误判唱歌（返回文案但不 process_data）。"""
        ts, mh = make_ts()
        ts.my_handle = None
        # 让 holder 是 FROZEN，但 my_handle 为 None 时取不到 audio
        result = ts._emit_copy_task(["现在是{time}"])
        assert result is not None  # 不唱歌 → 正常生成（只是无 handle 不播报）


class TestIsInSingingDirect:
    """_is_in_singing 读取口径：FROZEN=True，其余/缺失=False。"""

    def test_frozen_true(self):
        ts, mh = make_ts()
        holder = CopySpecialStateHolder()
        holder.transition("song_anchor_set")
        mh.audio._copy_state_holder = holder
        assert ts._is_in_singing() is True

    def test_normal_false(self):
        ts, mh = make_ts()
        mh.audio._copy_state_holder = CopySpecialStateHolder()
        assert ts._is_in_singing() is False

    def test_yield_false(self):
        ts, mh = make_ts()
        holder = CopySpecialStateHolder()
        holder.transition("supply_inflight")  # NORMAL → YIELD（让位，非唱歌）
        mh.audio._copy_state_holder = holder
        assert ts._is_in_singing() is False
        assert holder.state is CopySpecialState.YIELD  # 口径校验

    def test_no_holder_false(self):
        ts, mh = make_ts()
        mh.audio._copy_state_holder = None
        assert ts._is_in_singing() is False
