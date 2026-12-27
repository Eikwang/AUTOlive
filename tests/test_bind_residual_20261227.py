# -*- coding: UTF-8 -*-
"""bind 锚残余缺口①④(a)③ 守卫（2026-12-27 用户批准处置方案批次）。

缺口①：取消事件再挂 voice 层驱逐/顶替落点——消息已从待处理消息队列 pop
（开始事件已发起=画面已在播）后，其音频条目在待播放队列被规则 2/3 驱逐或
唱歌期被 song_reply_replace 顶替=静默尾巴（AUTO-14 残余缺口①）。补挂
on_message_cancelled（pending 移除+判死+清延迟抢占，模式同恒定替换取消
事件）+消费台账回执（视为消费完成，与 D2 强切记账互斥路径同型——被逐
条目永不到达推送回执点）；reply_link abandon 由驱逐方既有逻辑承担不重复。

缺口④(a)：助播路由答谢条目排除出 bind 盖章面——本地外放条目不再驱动
画面/口型（bind 开始事件不发起，消除口型空转）；choreo_link 不随助播
消息透传，编排触发回归引擎时序出队重放（既有语义）；C3 preempt 令牌
保留（音频随画面取消与路由无关）。④(b)（音频改走数字人通道）不做。

缺口③：SONG_HOLD 态 bind 条目出队行为守卫固化——song hold 画面保持
（hold_for_song 不变、不切画面），开始事件按 SEQUENCE 态语义队首提升重排
pending（画面次序跟随消息处理次序=§6.6 语义延伸；AUTO-14 预期「不被提升
改写」经实测否决，用户裁决 2026-12-27 固化现状——幽灵画面由 D2 取消回执
兜底）。

对齐测试基建：tests/test_choreo_bind_link_20261226.py（引擎形态）/
tests/test_song_d1d3_guards_20261226.py（队列双 mixin 形态）。
"""
import threading
import time

import pytest

from utils.audio.queue_manager import QueueMixin
from utils.audio.playback_manager import PlaybackMixin


class _Cfg:
    """最小 config 替身（play_audio/filter/assistant_anchor/thanks 载荷）。"""

    def __init__(self, d=None):
        self._d = dict(d or {})
        self._d.setdefault("filter", {})
        self._d["filter"].setdefault("priority_mapping",
                                     {"comment": 50, "gift": 20})

    def get(self, *keys):
        v = self._d
        for k in keys:
            if not isinstance(v, dict) or k not in v:
                return None
            v = v[k]
        return v


def _pb(entries=None, anchor=None, cfg=None):
    class _Impl(QueueMixin, PlaybackMixin):
        pass

    pb = _Impl()
    pb.config = cfg or _Cfg({
        "filter": {"priority_mapping": {"comment": 50, "gift": 20}},
        "filter2": None,
    })
    pb.voice_tmp_path_queue = list(entries or [])
    pb.voice_tmp_path_queue_lock = threading.RLock()
    pb.voice_tmp_path_queue_not_empty = threading.Condition(
        pb.voice_tmp_path_queue_lock)
    pb.voice_tmp_path_queue_not_empty_flag = True
    pb.message_queue = []
    pb.message_queue_lock = threading.RLock()
    pb.message_queue_not_empty = threading.Condition(pb.message_queue_lock)
    pb._cancelled_choreo = set()
    if anchor is not None:
        pb._song_anchor = anchor
    return pb


def _normal(content="c", type_="comment", **extra):
    e = {"type": type_, "voice_path": "nonexistent.wav", "content": content}
    e.update(extra)
    return e


class _ChoreoSpy:
    def __init__(self):
        self.cancelled = []

    def on_message_cancelled(self, link, now):
        self.cancelled.append(str(link))
        return []


def _spy(monkeypatch):
    import utils.orchestration.choreographer as ch_mod
    spy = _ChoreoSpy()
    monkeypatch.setattr(ch_mod, "get_choreographer", lambda: spy)
    return spy


def _full_cfg(max_len):
    return _Cfg({
        "filter": {"priority_mapping": {"comment": 50, "gift": 20}},
        "filter": {"priority_mapping": {"comment": 50, "gift": 20},
                   "voice_tmp_path_queue_max_len": max_len,
                   "voice_tmp_path_queue_min_start_play": 0},
    })


# ==================== 缺口① voice 层驱逐/顶替台账 ====================

class TestGap1VoiceEvictReceipt:

    def test_rule2_evict_accounts_bind_link(self, monkeypatch):
        """规则 2（同权取代）：被逐 bind 条目补取消回执+台账（画面已在播、
        音频被删=静默尾巴收口）。"""
        spy = _spy(monkeypatch)
        pb = _pb(entries=[_normal("old1", choreo_link="cl-1"), _normal("old2")],
                 cfg=_full_cfg(2))
        before = QueueMixin._consumed_total
        r = pb.data_priority_insert("待播放音频列表", _normal("new"))
        assert r["code"] == 200
        links = [e.get("choreo_link") for e in pb.voice_tmp_path_queue]
        assert "cl-1" not in links  # 被逐
        assert spy.cancelled == ["cl-1"]  # 取消回执（判死防幽灵序列）
        assert QueueMixin._consumed_total - before == 1  # 台账视为消费完成

    def test_rule3_evict_accounts_bind_link(self, monkeypatch):
        """规则 3（插入驱逐最低优组）：被逐 bind 条目同收口。"""
        spy = _spy(monkeypatch)
        pb = _pb(entries=[_normal("low", type_="gift", choreo_link="cl-2")],
                 cfg=_full_cfg(1))
        before = QueueMixin._consumed_total
        r = pb.data_priority_insert("待播放音频列表", _normal("new"))
        assert r["code"] == 200
        assert pb.voice_tmp_path_queue[0]["content"] == "new"
        assert spy.cancelled == ["cl-2"]
        assert QueueMixin._consumed_total - before == 1

    def test_evict_without_bind_link_no_accounting(self, monkeypatch):
        """无 choreo_link 被逐条目不进对账面（不重复记账、无幽灵面）。"""
        spy = _spy(monkeypatch)
        pb = _pb(entries=[_normal("old")], cfg=_full_cfg(1))
        before = QueueMixin._consumed_total
        pb.data_priority_insert("待播放音频列表", _normal("new"))
        assert spy.cancelled == []
        assert QueueMixin._consumed_total - before == 0

    def test_song_reply_replace_accounts_bind_link(self, monkeypatch):
        """唱歌期顶替（song_reply_replace）：被舍弃旧回复组 bind 条目收口；
        reply_link abandon（既有）保留。"""
        spy = _spy(monkeypatch)
        old = _normal("old-reply", reply_link="rl-a", choreo_link="cl-a")
        pb = _pb(entries=[old],
                 anchor={"t0": time.monotonic(), "last_end": 0.0},
                 cfg=_full_cfg(10))
        r = pb.data_priority_insert("待播放音频列表",
                                    _normal("new-reply", reply_link="rl-new"))
        assert r["code"] == 200
        assert all(e.get("reply_link") != "rl-a"
                   for e in pb.voice_tmp_path_queue)  # 旧组被顶替舍弃
        assert "rl-a" in QueueMixin._reply_gate_abandoned  # abandon（既有）
        assert spy.cancelled == ["cl-a"]  # 缺口①：bind 台账收口

    def test_song_reply_replace_without_bind_no_cancel(self, monkeypatch):
        """被舍弃旧组无 choreo_link → 只走既有 abandon（无取消回执）。"""
        spy = _spy(monkeypatch)
        pb = _pb(entries=[_normal("old-reply", reply_link="rl-a")],
                 anchor={"t0": time.monotonic(), "last_end": 0.0},
                 cfg=_full_cfg(10))
        pb.data_priority_insert("待播放音频列表",
                                _normal("new-reply", reply_link="rl-new"))
        assert spy.cancelled == []
        assert "rl-a" in QueueMixin._reply_gate_abandoned


# ==================== 缺口④(a) 助播路由排除 bind 盖章面 ====================

class TestGap4aAssistantStampExclusion:

    @staticmethod
    def _handler(cfg, dispatched):
        from utils.handlers.event_handler import EventHandler

        class _H(EventHandler):
            def _thanks_copy(self, type2):
                return "谢谢{username}"

            def _thanks_username(self, username):
                return username or "观众"

            def _thanks_dispatch(self, type2, message, username):
                dispatched.append(message)

        class _Common:
            def brackets_text_randomize(self, s):
                return s

            def dynamic_variable_replacement(self, s, v):
                return s

        class _MH:
            def __init__(self, config):
                self.config = config
                self.common = _Common()

        return _H(_MH(cfg))

    def test_assistant_routed_thanks_strips_bind_link(self):
        """助播路由答谢：choreo_link 剥离（开始事件不发起=不驱动画面/口型）；
        C3 preempt 令牌保留（音频随画面取消与路由无关）。"""
        dispatched = []
        h = self._handler(_Cfg({
            "thanks": {"gift_enable": True},
            "assistant_anchor": {"enable": True, "type": ["gift"]},
        }), dispatched)
        msg = h._thanks_generate("gift", {"username": "u1",
                                          "choreo_link": "cl-1",
                                          "choreo_preempt_token": "tok-1"},
                                 {"gift_name": "礼物", "gift_num": 1,
                                  "unit_price": 1, "total_price": 1},
                                 extra_fields={"choreo_link": "cl-1",
                                               "choreo_preempt_token": "tok-1"})
        assert msg is not None
        assert str(msg.get("type", "")).startswith("assistant_anchor")
        assert "choreo_link" not in msg  # 排除出 bind 盖章面
        assert msg.get("choreo_preempt_token") == "tok-1"  # C3 令牌保留

    def test_normal_routed_thanks_keeps_bind_link(self):
        """非助播（原路）答谢：choreo_link 照常透传（bind 面零变化）。"""
        dispatched = []
        h = self._handler(_Cfg({
            "thanks": {"gift_enable": True},
            "assistant_anchor": {"enable": True, "type": ["entrance"]},
            "edge": {"url": "x"},
            "audio_synthesis_type": "edge",
        }), dispatched)
        msg = h._thanks_generate("gift", {"username": "u1",
                                          "choreo_link": "cl-1",
                                          "choreo_preempt_token": "tok-1"},
                                 {"gift_name": "礼物", "gift_num": 1,
                                  "unit_price": 1, "total_price": 1},
                                 extra_fields={"choreo_link": "cl-1",
                                               "choreo_preempt_token": "tok-1"})
        assert msg is not None and msg.get("type") == "gift"
        assert msg.get("choreo_link") == "cl-1"
        assert msg.get("choreo_preempt_token") == "tok-1"


# ==================== 缺口③ SONG_HOLD 态 bind 出队行为 ====================

from utils.orchestration.choreographer import ChoreoEngine  # noqa: E402
from utils.orchestration.config_model import load_choreography_config  # noqa: E402

NOW = [1000.0]


def _rule(rid, tt, match, interrupt):
    return {"rule_id": rid, "trigger_type": tt, "match": match,
            "interrupt": interrupt,
            "sequence": {"main": {"segment": "M_" + rid,
                                  "switch_at": "immediate", "duration_s": 5},
                         "exit": {"segment": "X_" + rid,
                                  "switch_at": "immediate", "duration_s": 1}}}


def _song_rule():
    return {"rule_id": "song_a", "trigger_type": "song", "match": "晴天",
            "interrupt": "standard", "pred_version": "new",
            "sequence": {"main": {"segment": "S_主", "switch_at": "immediate",
                                  "duration_s": 30}}}


def _engine(rules):
    node = {"enable": True, "rules": list(rules), "step_timeout_s": 60,
            "default_segments": ["D_1"]}
    cfg = load_choreography_config({"choreography": node})
    eng = ChoreoEngine(cfg, clock=lambda: NOW[0],
                       priority_mapping={"comment": 100, "read_comment": 100,
                                         "gift": 20, "entrance": 20,
                                         "follow": 20, "song": 20})
    for r in eng.cfg.rules:
        if r.trigger_type == "song" and r.main is not None:
            r.main.hold_for_song = True
    return eng


def _accept(eng):
    step = eng.seq["steps"][eng.seq["idx"]]
    return eng.on_switch_result(step["step_id"], True, NOW[0])


def _enter_song_hold(eng, already_running=False):
    """前置流：entrance 标准序列 → song 触发 RC2 挂起 → song main hold 受理
    （hold_for_song=True）。already_running=True 时 entrance 已在播（调用方
    自行启动，如先排队 bind 触发的场景）。"""
    if not already_running:
        d = eng.decide_trigger("entrance", "", {"username": "u1"})
        assert d["accepted"] is True
        _accept(eng)                                # entrance main
    r = eng.decide_trigger("song", "晴天", {})
    assert r["reason"] == "interrupted"
    _accept(eng)                                # 旧 exit 插播
    NOW[0] += 1.01
    eng.on_tick(NOW[0])                         # exit 播完 → song main hold
    assert eng.seq["steps"][eng.seq["idx"]]["name"] == "main"
    _accept(eng)                                # hold 受理
    assert eng.seq.get("hold_for_song") is True


class TestGap3SongHoldBindDequeue:

    def test_trigger_during_hold_abandoned_start_noop(self):
        """唱歌 hold 期间 bind 触发走放弃语义（不入 pending）；其消息出队的
        开始事件无排队条目=无操作——点歌画面保持。"""
        NOW[0] = 1000.0
        eng = _engine([_rule("e", "entrance", "", "standard"),
                       _rule("g", "gift", "礼物A", "queue"),
                       _song_rule()])
        _enter_song_hold(eng)
        data = {"gift_name": "礼物A"}
        eng.decide_trigger("gift", "礼物A", data)   # hold 期间：放弃语义
        assert eng.pending_queue == []              # 不入排队
        cmds = eng.on_message_started(
            str(data.get("choreo_link") or "cl-x"), NOW[0])
        assert eng.state == "sequence"
        assert eng.seq.get("hold_for_song") is True  # 点歌画面保持
        assert eng.pending_queue == []
        assert not [c for c in cmds if type(c).__name__ == "SwitchSegment"]

    def test_start_event_during_hold_promotes_without_visual_switch(self):
        """hold 期间已排队 bind 条目的消息出队：song hold 画面保持（hold_for_song
        不变、不切画面），开始事件按 SEQUENCE 态语义队首提升重排 pending
        （画面次序跟随消息处理次序=§6.6 用户知情接受语义的延伸；用户裁决
        2026-12-27 固化现状——残余缺口③守卫，AUTO-14 预期「不被提升改写」
        经实测否决）。幽灵画面由 D2 取消回执兜底：音频被强切的条目经
        on_message_cancelled 同步移除 pending+判死。"""
        NOW[0] = 1000.0
        eng = _engine([_rule("e", "entrance", "", "standard"),
                       _rule("gb", "gift", "礼物B", "queue"),
                       _rule("ga", "gift", "礼物A", "queue"),
                       _song_rule()])
        eng.decide_trigger("entrance", "", {"username": "u1"})
        _accept(eng)
        data_b = {"gift_name": "礼物B"}
        assert eng.decide_trigger("gift", "礼物B", data_b)["reason"] == "queued"
        data_a = {"gift_name": "礼物A"}
        assert eng.decide_trigger("gift", "礼物A", data_a)["reason"] == "queued"
        order0 = [e["data"]["gift_name"] for e in eng.pending_queue]
        assert order0 == ["礼物B", "礼物A"]  # 同权重 FIFO
        _enter_song_hold(eng, already_running=True)
        # 礼物A 的消息先于 B 出队处理（合成 pop 点）→ 开始事件
        cmds = eng.on_message_started(str(data_a["choreo_link"]), NOW[0])
        assert eng.state == "sequence"
        assert eng.seq.get("hold_for_song") is True  # 点歌画面保持
        assert not [c for c in cmds if type(c).__name__ == "SwitchSegment"]
        # 队首提升（不切画面）：次序改写=消息处理次序（裁决 A 固化）
        order1 = [e["data"]["gift_name"] for e in eng.pending_queue]
        assert order1 == ["礼物A", "礼物B"], \
            f"song hold 态开始事件应队首提升（不切画面）：{order0} → {order1}"
