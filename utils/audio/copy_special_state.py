# -*- coding: utf-8 -*-
"""文案特殊态状态子机（2026-11-30 队列规格对齐批次 T2，义务：门控收敛）。

把散落三处实现的文案特殊态（出队侧唱歌冻结 skip、copy_yield 供给暂缓、
编排 resident 挂起）收敛为**单一状态所有者**——状态判定从此有唯一事实源，
消除「同一语义多分支各自实现」的 H5/H6/H7 复发模式（登记侧与检查侧分离）。

状态枚举（即 TODOS X6 调度内核状态机草案，本模块设计为可平移独立组件）：

  NORMAL —— 文案段正常轮转消费
  YIELD  —— 让位暂停（上游消息合成在飞：S1 活跃回复组 / LLM 在途登记），
            插队者消费完后回 NORMAL；用户场景三「（冻结）」在唱歌开始前段
            = 此态（不得与 FROZEN 共用「冻结」标签——义务块显式两态）
  FROZEN —— 唱歌冻结（song 锚存续期=人声进行中），歌曲结束（锚清除或
            垃圾时间）回 NORMAL；用户场景三进入唱歌后「（冻结）」= 此态

显式转移边（含既有四枚保险丝收编——义务：不再新增独立保险丝，旧保险丝
登记为本表转移边逐一收编）：

  NORMAL → YIELD    事件 supply_inflight（S1 活跃组/LLM 在途）
  YIELD  → NORMAL   事件 supply_clear；或 yield_timeout_release
                    （copy_yield_timeout_s=30s 保险丝，观测键
                    copy_yield_timeout——原「文案让位等待超时」收编）
  NORMAL → FROZEN   事件 song_anchor_set（song 锚建立/新歌重开）
  YIELD  → FROZEN   事件 song_anchor_set（让位中被点歌打断——冻结优先）
  FROZEN → NORMAL   事件 song_anchor_cleared（锚清除回 IDLE）或
                    garbage_time_start（末段受理 wrapping=True 垃圾时间
                    ——伴奏未完不属于唱歌时间，文案恢复消费，差距#3 语义）；
                    anchor_stuck_alarm 为告警转移边：FROZEN 持续超
                    _ANCHOR_STUCK_ALARM_S（600s，观测键 song_anchor_stuck）
                    ——E12 锚残留检测告警（解除仍由锚清除事件驱动，
                    单一状态所有者不抢锚生命周期）
  （组域保险丝 group_supply_wait_s=60s 属组原子域而非文案态，邻接登记：
    组供给超时宣告组完成=T2d 迟到段拦截的触发点，见
    playback_manager._group_supply_wait_or_complete_locked；文案消费
    600s 触发门保险丝属触发门域 task_scheduler._trends_copy_consumed，
    两者不进本表——登记于此防遗漏，语义为「本子机范围外的姊妹保险丝」。）

锁契约（义务：状态子机为被动数据持有者，Eng A1 并发契约）：
  本模块**不得实例化 threading.Lock/Condition**（AST 守卫
  tests/test_queue_spec_scenarios.py::test_state_module_no_locks 强制）；
  所有读写由调用方在既有队列锁（voice_tmp_path_queue_lock / 锁序铁律
  方向：队列锁→登记锁）临界区内完成。转移均为幂等设计（重复 set 同态
  无害），无锁读下的撕裂风险由消费循环单协程+转移只进不退的枚举单调性
  兜底（状态回退仅由显式清除事件驱动）。
"""
from enum import Enum


class CopySpecialState(Enum):
    """文案特殊态枚举（两态显式分立，不得共用「冻结」标签）。"""
    NORMAL = "normal"
    YIELD = "yield_paused"      # 让位暂停（上游在飞）
    FROZEN = "song_frozen"      # 唱歌冻结（song 锚存续期）


# 显式转移表：{当前态: {事件: 下一态}}——新事件必须先登记此表再加调用点
# （禁止散落 if 特判，义务：类型策略/状态策略表驱动）。
TRANSITIONS = {
    CopySpecialState.NORMAL: {
        "supply_inflight": CopySpecialState.YIELD,
        "song_anchor_set": CopySpecialState.FROZEN,
    },
    CopySpecialState.YIELD: {
        "supply_clear": CopySpecialState.NORMAL,
        "yield_timeout_release": CopySpecialState.NORMAL,   # 30s 保险丝收编
        "song_anchor_set": CopySpecialState.FROZEN,
    },
    CopySpecialState.FROZEN: {
        "song_anchor_cleared": CopySpecialState.NORMAL,
        "garbage_time_start": CopySpecialState.NORMAL,      # 差距#3 语义
        # 告警转移边：仅打观测不改变锚生命周期（状态仍 FROZEN 直到清除事件）
        "anchor_stuck_alarm": CopySpecialState.FROZEN,
    },
}

# E12 锚残留告警阈值（song 锚 FROZEN 存续上限：最长歌曲 + 伴奏余量；
# 超时即伴奏感知异常的强信号，60s 冷却防逐轮刷屏）。
ANCHOR_STUCK_ALARM_S = 600.0
ANCHOR_STUCK_ALARM_COOLDOWN_S = 60.0


class CopySpecialStateHolder:
    """被动状态持有者（宿主实例属性；读写须在既有锁内或消费单协程内）。

    _frozen_since/_yield_since 为各特殊态的进入时刻（monotonic 基准），
    供残留告警（E12）与 copy_yield 超时保险丝读侧使用——状态与计时同源，
    消灭「计时器与状态判定两套并行」的口径漂移。
    """

    def __init__(self):
        self._state = CopySpecialState.NORMAL
        self._frozen_since = None
        self._yield_since = None
        self._stuck_alarm_last = 0.0

    @property
    def state(self) -> CopySpecialState:
        return self._state

    @property
    def frozen_since(self):
        return self._frozen_since

    @property
    def yield_since(self):
        return self._yield_since

    def transition(self, event: str, now=None):
        """按转移表驱动状态（未登记事件=无操作，不抛——调用方多为热路径）。
        返回（旧态, 新态）；无转移返回 (当前态, 当前态)。now 为调用方传入
        的 time.monotonic() 快照（锁内取时钟，避免子机自取）。"""
        nxt = TRANSITIONS.get(self._state, {}).get(event)
        old = self._state
        if nxt is None or nxt is old:
            return old, self._state
        self._state = nxt
        if nxt is CopySpecialState.FROZEN:
            self._frozen_since = now if now is not None else self._frozen_since
        else:
            self._frozen_since = None
        if nxt is CopySpecialState.YIELD:
            self._yield_since = now if now is not None else self._yield_since
        else:
            self._yield_since = None
        return old, nxt

    def anchor_stuck_due(self, now: float) -> bool:
        """E12：FROZEN 持续超阈值且告警冷却已过 → 应告警（60s 冷却自管理）。"""
        if self._state is not CopySpecialState.FROZEN or self._frozen_since is None:
            return False
        if now - self._frozen_since < ANCHOR_STUCK_ALARM_S:
            return False
        if now - self._stuck_alarm_last < ANCHOR_STUCK_ALARM_COOLDOWN_S:
            return False
        self._stuck_alarm_last = now
        return True
