# -*- coding: UTF-8 -*-
"""唱歌模式 D1-D3 补齐守卫（2026-12-26 用户 8 点设计裁决批次）。

D1 窗口边界预锁：人声起唱前/间奏结束前 song_prelock_s（缺省 3s）硬锁——
停止起新借位插播 + 收在飞等待（在飞音频播完后不再起新条目，不打断在播）。
区别于 interlude_min_consume_s 软兜底（积压自适应可下调至 1s）：时间轴硬锁
不随积压放宽、不适用高优豁免（≥80 借位豁免被预锁压制）。

D2 起唱强切 + 视为消费完成记账：到期 song 段推送时，对其前未消费完的借位/
插播条目条目级丢弃并记账（report_consumed + choreo_link 取消回执判死 +
reply_link abandon 六表联动）——不再滞留队列照播（2026-11-30 §14.5 旧语义
退役）。帧锁定播放无打断原语：强切只作用于未出队条目，不引入音频中断。
丢弃面保护集镜像 _abandon_song_overflow_locked：歌段序列不可丢/文案分段
留队（2026-11-24 裁决）/S1 消费中回复组保护。

D3 合成侧人声门：_synth_worker 第二门——人声段不出队合成、待处理消息队列
只更新；前奏/间奏/尾奏静音段恢复出队。豁免复用 synth_gate_exempt 单源
（song 切片段/权重≥500/念白配对 pending）；积压上限
song_synth_gate_backlog_max 开闸防饿死（0=严格门）。

对齐测试基建：tests/test_song_interlude_sync.py（_gate_pb 形态）/
tests/test_choreo_bind_link_20261226.py（choreo_link 台账模式）。
"""
import asyncio
import threading
import time

import pytest

from utils.audio.queue_manager import QueueMixin
from utils.audio.playback_manager import PlaybackMixin


class _Cfg:
    """最小 config 替身：play_audio 键缺省走代码默认（None→default）；
    filter.priority_mapping/message_queue_max_len 给最小可用值（插队路径
    int 化需要）。"""

    _MAPPING = {"comment": 50, "song": 80, "talk": 30}

    def __init__(self, play_audio=None):
        self._pa = dict(play_audio or {})

    def get(self, *keys):
        if keys[0] == "play_audio":
            return self._pa.get(keys[1])
        if keys == ("filter", "priority_mapping"):
            return dict(self._MAPPING)
        if keys == ("filter", "message_queue_max_len"):
            return 50
        return None


def _pb(entries=None, anchor=None, play_audio=None, message_queue=None):
    """构造 QueueMixin+PlaybackMixin 双 mixin 实例（D2 记账/D3 门需 QueueMixin
    的 report_consumed/abandon_reply_link/synth_gate_exempt 单源）。"""
    class _Impl(QueueMixin, PlaybackMixin):
        pass

    pb = _Impl()
    pb.config = _Cfg(play_audio)
    pb.voice_tmp_path_queue = list(entries or [])
    pb.voice_tmp_path_queue_lock = threading.RLock()
    pb.voice_tmp_path_queue_not_empty = threading.Condition(
        pb.voice_tmp_path_queue_lock)
    pb.voice_tmp_path_queue_not_empty_flag = True
    pb.message_queue = list(message_queue or [])
    pb.message_queue_lock = threading.RLock()
    pb.message_queue_not_empty = threading.Condition(pb.message_queue_lock)
    pb._cancelled_choreo = set()
    if anchor is not None:
        pb._song_anchor = anchor
    return pb


def _seg(seq=1, total=3, start_s=10.0):
    return {"type": "song", "voice_path": "s1", "content": "s",
            "song_segment": {"seq": seq, "total": total, "seg_dir": "",
                             "start_s": start_s}}


def _normal(content="thanks", **extra):
    e = {"type": "comment", "voice_path": "nonexistent.wav",
         "content": content}
    e.update(extra)
    return e


# ==================== D1 窗口边界预锁 ====================

class TestD1Prelock:

    def test_prelock_intro_blocks_borrow_near_due(self):
        """前奏窗口：人声起唱前 <song_prelock_s（缺省 3s）→ 停止起新借位
        （条目留队），在飞等待照收（无在飞=纯等待到 due）。预算本可通过
        （est 1.0 ≤ remain 2.0−0.5）——拦截只能来自预锁（红/绿单变量）。"""
        pb = _pb(entries=[_normal("hi")],
                 anchor={"t0": time.monotonic(), "last_end": 0.0})
        # start_s=2.0 → remain≈2.0s < 3s 预锁 → 不起新借位
        asyncio.run(pb._run_intro_borrow_window(
            pb._song_anchor["t0"], 2.0))
        assert len(pb.voice_tmp_path_queue) == 1  # 条目留队（预锁）

    def test_prelock_intro_allows_borrow_above_window(self, monkeypatch):
        """前奏窗口：remain > song_prelock_s → 借位照常（预锁只在边界内收口）。"""
        async def _hang(self, entry):
            await asyncio.sleep(30)

        monkeypatch.setattr(PlaybackMixin, "_intro_borrow_consume", _hang)
        pb = _pb(entries=[_normal("hi")],
                 anchor={"t0": time.monotonic(), "last_end": 0.0},
                 play_audio={"song_prelock_s": 0.5})
        # start_s=3.0 → remain≈3.0s > 0.5s 预锁且预算通过（est 1.0 ≤ 3−0.5）
        # → 借位发起（条目出队）
        asyncio.run(pb._run_intro_borrow_window(
            pb._song_anchor["t0"], 3.0))
        assert len(pb.voice_tmp_path_queue) == 0  # 借位条目已出队

    def test_prelock_interlude_blocks_head_insert_near_end(self):
        """间奏窗口（队首=插播条目 ②b）：剩余 < 3s → 硬锁不起插播；
        高优豁免（≥80）不适用预锁。"""
        # due=t0+10−0.5；t0=now−7 → 剩余 2.5s < 3s 预锁
        anchor = {"t0": time.monotonic() - 7.0,
                  "last_end": time.monotonic()}
        pb = _pb(entries=[_normal("thanks", priority_override=90), _seg()],
                 anchor=anchor)
        with pb.voice_tmp_path_queue_lock:
            data, gw, borrowed = pb._pop_next_entry_locked()
        assert data is None and gw > 0  # 预锁：不起插播（高优也不豁免）
        assert pb.voice_tmp_path_queue[0]["content"] == "thanks"  # 留队

    def test_prelock_interlude_boundary_allows_insert(self):
        """预锁边界：剩余恰 = song_prelock_s → 不锁（「前 3 秒」=开区间外）。"""
        # due=t0+10−0.5；t0=now−6.5 → 剩余 3.0s = 预锁值 → 放行（预算通过）
        anchor = {"t0": time.monotonic() - 6.5,
                  "last_end": time.monotonic()}
        pb = _pb(entries=[_normal("hi"), _seg()], anchor=anchor)
        with pb.voice_tmp_path_queue_lock:
            data, gw, borrowed = pb._pop_next_entry_locked()
        assert data is not None and borrowed is True  # 边界外照常借位

    def test_prelock_interlude_blocks_borrow_scan(self):
        """间奏窗口（队首=song 段未到期 ②c 借位扫描）：剩余 < 3s → 全队列
        不起新借位（旧语义会按预算逐条扫描放行）。"""
        # due=t0+10−0.5；t0=now−7 → gate_wait≈2.5s（<3s 预锁窗）
        anchor = {"t0": time.monotonic() - 7.0, "last_end": 0.0}
        pb = _pb(entries=[_seg(), _normal("thanks")], anchor=anchor)
        with pb.voice_tmp_path_queue_lock:
            data, gw, borrowed = pb._pop_next_entry_locked()
        assert data is None and gw > 0  # 预锁：借位扫描不发起
        assert len(pb.voice_tmp_path_queue) == 2  # 两条目均留队

    def test_prelock_interlude_borrow_scan_outside_window(self):
        """回归面：窗口充足（剩余 > 3s）→ ②c 借位扫描照常工作（预锁不扩大）。"""
        anchor = {"t0": time.monotonic() + 10.0, "last_end": 0.0}
        pb = _pb(entries=[_seg(start_s=60.0), _normal("thanks")],
                 anchor=anchor)
        with pb.voice_tmp_path_queue_lock:
            data, gw, borrowed = pb._pop_next_entry_locked()
        assert data is not None and borrowed is True  # 窗口外借位不回归


# ==================== D2 起唱强切 + 记账 ====================

class _ChoreoSpy:
    """on_message_cancelled 台账间谍（bind 锚取消回执=PR #35 模式）。"""

    def __init__(self):
        self.cancelled = []

    def on_message_cancelled(self, link, now):
        self.cancelled.append((str(link), float(now)))
        return []


class TestD2ForceCut:

    def test_force_cut_drops_queued_borrows_with_receipts(self, monkeypatch):
        """起唱强切主链：到期 song 段推送时其前未消费插播条目丢弃+记账——
        report_consumed 视为消费完成 + choreo_link 取消回执（判死防幽灵
        序列）+ reply_link abandon（六表联动）。"""
        import utils.orchestration.choreographer as ch_mod
        spy = _ChoreoSpy()
        monkeypatch.setattr(ch_mod, "get_choreographer", lambda: spy)
        pb = _pb(entries=[
            _normal("thanks1", choreo_link="cl-1", reply_link="rl-1"),
            _normal("thanks2"),
            _seg(),
        ], anchor={"t0": time.monotonic() - 100.0, "last_end": 0.0})
        before = QueueMixin._consumed_total
        with pb.voice_tmp_path_queue_lock:
            data, gw, borrowed = pb._pop_next_entry_locked()
        assert data is not None and data["type"] == "song"  # 人声照推
        assert pb.voice_tmp_path_queue == []  # 强切：不再滞留队列照播
        assert spy.cancelled == [("cl-1", spy.cancelled[0][1])]  # 取消回执
        assert "rl-1" in QueueMixin._reply_gate_abandoned  # 链判死
        assert QueueMixin._consumed_total - before == 2  # 视为消费完成×2

    def test_force_cut_preserves_copy_protected_and_later_entries(self, monkeypatch):
        """丢弃面保护集：文案分段留队（2026-11-24 裁决）/S1 消费中回复组
        保护/到期段之后的条目不动——只丢弃借位候选口径的未消费插播。"""
        import utils.orchestration.choreographer as ch_mod
        monkeypatch.setattr(ch_mod, "get_choreographer", lambda: _ChoreoSpy())
        copy_seg = {"type": "trends_copywriting", "voice_path": "c",
                    "content": "copy", "split_group": {"id": "g1", "seq": 0,
                                                       "total": 2}}
        protected = _normal("reply", _guard_link_active=True,
                            reply_link="rl-p")
        later = _normal("later")
        pb = _pb(entries=[copy_seg, protected, _normal("thanks"), _seg(),
                          later],
                 anchor={"t0": time.monotonic() - 100.0, "last_end": 0.0})
        with pb.voice_tmp_path_queue_lock:
            data, gw, borrowed = pb._pop_next_entry_locked()
        assert data["type"] == "song"
        remain = pb.voice_tmp_path_queue
        assert remain[0] is copy_seg  # 文案分段留队
        assert remain[1] is protected  # S1 保护不丢
        assert remain[2] is later  # 到期段之后条目属后续窗口，不动
        assert len(remain) == 3

    def test_force_cut_not_fired_when_song_at_head(self):
        """队首即 song 段（i=0 无跳过）→ 无丢弃路径（记账零副作用）。"""
        pb = _pb(entries=[_seg()],
                 anchor={"t0": time.monotonic() - 100.0, "last_end": 0.0})
        with pb.voice_tmp_path_queue_lock:
            data, gw, borrowed = pb._pop_next_entry_locked()
        assert data["type"] == "song" and pb.voice_tmp_path_queue == []

    def test_force_cut_wrapping_free_consume_unaffected(self):
        """垃圾时间（wrapping）自由消费不触发强切（非唱歌时间轴）。"""
        e1, e2 = _normal("free1"), _normal("free2")
        pb = _pb(entries=[e1, e2],
                 anchor={"t0": time.monotonic() - 100.0, "last_end": 0.0,
                         "wrapping": True})
        with pb.voice_tmp_path_queue_lock:
            data, gw, borrowed = pb._pop_next_entry_locked()
        assert data is e1 and pb.voice_tmp_path_queue == [e2]  # 直通不丢


# ==================== D3 合成侧人声门 ====================

class TestD3SynthVocalGate:

    def test_vocal_active_truth_table(self):
        """人声进行中判定：锚在位∧非 wrapping∧now<last_end（播完保底内）；
        前奏（last_end=0）/间奏（last_end 已过）/尾奏 wrapping/无锚 → False。"""
        pb = _pb()
        assert pb.song_vocal_active() is False  # 无锚
        pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0}
        assert pb.song_vocal_active() is False  # 前奏（无人声）
        pb._song_anchor = {"t0": time.monotonic() - 5.0,
                           "last_end": time.monotonic() + 10.0}
        assert pb.song_vocal_active() is True  # 人声中
        pb._song_anchor = {"t0": time.monotonic() - 50.0,
                           "last_end": time.monotonic() - 1.0}
        assert pb.song_vocal_active() is False  # 间奏（人声已过）
        pb._song_anchor = {"t0": time.monotonic() - 5.0,
                           "last_end": time.monotonic() + 10.0,
                           "wrapping": True}
        assert pb.song_vocal_active() is False  # 尾奏垃圾时间

    def test_vocal_gate_blocks_normal_releases_silent_periods(self):
        """门开合状态迁移：人声段普通条目门控等待（不出队）；前奏/间奏/
        尾奏静音段恒 0 放行；song 切片段人声段照常豁免（时间轴领先）。"""
        anchor = {"t0": time.monotonic() - 5.0,
                  "last_end": time.monotonic() + 10.0}
        pb = _pb(message_queue=[_normal("m1")], anchor=anchor)
        assert pb.song_vocal_gate_wait_s(pb.message_queue[0]) > 0  # 人声：门控
        # song 切片段豁免（synth_gate_exempt 单源复用）
        assert pb.song_vocal_gate_wait_s(_seg()) == 0.0
        # 间奏（last_end 已过）：恢复出队
        pb._song_anchor["last_end"] = time.monotonic() - 1.0
        assert pb.song_vocal_gate_wait_s(pb.message_queue[0]) == 0.0
        # 前奏（锚清回 last_end=0）：恢复出队
        pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0}
        assert pb.song_vocal_gate_wait_s(pb.message_queue[0]) == 0.0
        # 尾奏 wrapping：恢复出队
        pb._song_anchor = {"t0": time.monotonic() - 5.0,
                           "last_end": time.monotonic() + 10.0,
                           "wrapping": True}
        assert pb.song_vocal_gate_wait_s(pb.message_queue[0]) == 0.0

    def test_vocal_gate_exemptions(self):
        """豁免面（守卫既有覆盖不回归）：权重≥500 插队保真/念白配对 pending
        回复——人声段照常出队（配对门不得退化为超时驱动）。"""
        anchor = {"t0": time.monotonic() - 5.0,
                  "last_end": time.monotonic() + 10.0}
        high = _normal("choreo", priority_override=500)
        pb = _pb(message_queue=[high], anchor=anchor)
        assert pb.song_vocal_gate_wait_s(high) == 0.0
        # 配对 pending 豁免：念白已消费、回复等合成
        reply = _normal("reply", reply_link="rl-1")
        QueueMixin._reply_gate_pending["rl-1"] = time.monotonic()
        try:
            pb2 = _pb(message_queue=[reply], anchor=anchor)
            assert pb2.song_vocal_gate_wait_s(reply) == 0.0
        finally:
            QueueMixin._reply_gate_pending.pop("rl-1", None)

    def test_vocal_gate_backlog_cap_opens_gate(self):
        """积压上限策略：待处理队列普通条目积压 > song_synth_gate_backlog_max
        → 开闸防饿死；0=严格门（不设上限）。"""
        anchor = {"t0": time.monotonic() - 5.0,
                  "last_end": time.monotonic() + 10.0}
        msgs = [_normal(f"m{i}") for i in range(3)]
        # 严格门（cap=0）：积压再大也锁
        pb = _pb(message_queue=msgs, anchor=anchor,
                 play_audio={"song_synth_gate_backlog_max": 0})
        assert pb.song_vocal_gate_wait_s(msgs[0]) > 0
        # cap=2：积压 3 > 2 → 开闸
        pb2 = _pb(message_queue=msgs, anchor=anchor,
                  play_audio={"song_synth_gate_backlog_max": 2})
        assert pb2.song_vocal_gate_wait_s(msgs[0]) == 0.0

    def test_vocal_period_queue_updates_only(self):
        """人声期待处理消息队列只更新不处理：门控期间插队/入队/同权重顶替
        照常工作（插队不变量零改动）。"""
        anchor = {"t0": time.monotonic() - 5.0,
                  "last_end": time.monotonic() + 10.0}
        pb = _pb(message_queue=[_normal("m1")], anchor=anchor)
        assert pb.song_vocal_gate_wait_s(pb.message_queue[0]) > 0
        # 队列更新（高优插队）在门控期照常
        pb.data_priority_insert("等待合成消息", _normal("high", priority_override=90))
        assert [e["content"] for e in pb.message_queue] == ["high", "m1"]

    def test_worker_gated_during_vocal_then_pops_on_silence(self, monkeypatch):
        """worker 级集成：人声段 _synth_worker 不出队（消息留在待处理队列）；
        静音段（wrapping 尾奏）恢复出队合成。worker 跑独立线程事件循环
        （生产形态：门控等待=threading 条件阻塞，仅跨线程 notify 可唤醒）。"""
        from utils.audio.synthesis_manager import SynthesisMixin

        class _Impl(QueueMixin, PlaybackMixin, SynthesisMixin):
            pass

        pb = _Impl()
        pb.config = _Cfg()
        pb.message_queue = [_normal("m1")]
        pb.message_queue_lock = threading.RLock()
        pb.message_queue_not_empty = threading.Condition(pb.message_queue_lock)
        pb._cancelled_choreo = set()
        pb.voice_tmp_path_queue = []
        pb.voice_tmp_path_queue_lock = threading.RLock()
        pb.voice_tmp_path_queue_not_empty = threading.Condition(
            pb.voice_tmp_path_queue_lock)
        pb.voice_tmp_path_queue_not_empty_flag = True
        # 人声中（last_end 远在未来，测试窗内不自然到期）
        pb._song_anchor = {"t0": time.monotonic() - 5.0,
                           "last_end": time.monotonic() + 60.0}
        popped = []
        done = threading.Event()

        async def _rec(self, message):
            popped.append(message)
            done.set()

        monkeypatch.setattr(_Impl, "my_play_voice", _rec)
        started = threading.Event()

        def _run_worker():
            loop = asyncio.new_event_loop()
            try:
                asyncio.set_event_loop(loop)
                task = loop.create_task(pb._synth_worker(0))
                started.set()
                loop.run_until_complete(task)
            except Exception:
                pass
            finally:
                loop.close()

        worker = threading.Thread(target=_run_worker, daemon=True)
        worker.start()
        try:
            assert started.wait(5.0), "worker 线程未启动"
            # 人声段：门控期内（1s 轮询×2 周期）不得出队
            time.sleep(2.2)
            assert popped == [] and len(pb.message_queue) == 1  # 只更新不处理
            # 尾奏静音段：恢复出队（notify 跨线程唤醒门控等待）
            pb._song_anchor["wrapping"] = True
            pb.notify_synth_gate()
            assert done.wait(5.0), "静音段未恢复出队（合成门未开）"
            assert len(popped) == 1 and pb.message_queue == []
        finally:
            # 收尾：清空门控状态让 worker 循环空转退出（daemon 线程随用例终止）
            pb._song_anchor = None
            pb.notify_synth_gate()
