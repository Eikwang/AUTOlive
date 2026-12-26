# -*- coding: UTF-8 -*-
"""编排队列 × 待处理消息队列协同绑定（bind 锚，2026-12-26 批次）守卫。

用户需求（原话承载，定义纠正=「开始处理」指消息从待处理消息队列出队进入
处理流程，非音频进播放队列）+ 三项裁决（2026-12-26）：
a) gift/entrance/follow 主线**不**按消息延长画面（不挂 bind 循环锚，固定
   enter/main/exit 时长）；结束回执仅作消费对账台账；
b) 编排满额舍弃的触发不复活画面；
c) kw_loop 死链短路同批纳入。

守卫面：
- choreo_link 盖章与透传（触发↔消息↔播放条目↔完成回执）；
- 开始事件：DEFAULT 出队即启动 / SEQUENCE 队首提升 / 幂等与舍弃不复活；
- 取消事件：pending 同步移除（幽灵序列根治）/ 活动序列判死 / 清延迟抢占；
- 出队对账短路（bind 已消费 + kw_loop 死链，AUTO-14 候选②④）；
- song_deadline_floor 抢占路径补武装（AUTO-14 候选③）；
- 插队不变量零改动面（bind 条目不豁免恒定替换、权重插入语义不变）。

对齐测试基建：tests/test_choreo_kw_loop_20261224.py。
"""
from utils.orchestration.choreographer import ChoreoEngine
from utils.orchestration.config_model import load_choreography_config

NOW = [1000.0]


def _rule(rid, tt, match, interrupt="queue", main_dur=5, **over):
    r = {"rule_id": rid, "trigger_type": tt, "match": match,
         "interrupt": interrupt,
         "sequence": {"enter": {"segment": "E_" + rid, "duration_s": 1},
                      "main": {"segment": "M_" + rid, "switch_at": "segment_end",
                               "duration_s": main_dur},
                      "exit": {"segment": "X_" + rid, "duration_s": 1}}}
    r.update(over)
    return r


def _engine(rules, **over):
    node = {"enable": True, "rules": list(rules), "step_timeout_s": 60,
            "default_segments": ["D_1"]}
    node.update(over)
    cfg = load_choreography_config({"choreography": node})
    return ChoreoEngine(cfg, clock=lambda: NOW[0],
                        priority_mapping={"comment": 100, "read_comment": 100,
                                          "gift": 20, "entrance": 20,
                                          "follow": 20, "song": 20})


def _advance_to_main(eng):
    step = eng.seq["steps"][eng.seq["idx"]]
    eng.on_switch_result(step["step_id"], True, NOW[0])
    NOW[0] = eng.seq["current_deadline"] + 0.01
    eng.on_tick(NOW[0])
    step = eng.seq["steps"][eng.seq["idx"]]
    if step["name"] == "main":
        eng.on_switch_result(step["step_id"], True, NOW[0])


def _run_steps_to_default(eng):
    for _ in range(12):
        if eng.state != "sequence" or eng.seq is None:
            return
        step = eng.seq["steps"][eng.seq["idx"]] if eng.seq["idx"] < len(eng.seq["steps"]) else None
        if step is None:
            return
        eng.on_switch_result(step["step_id"], True, NOW[0])
        NOW[0] = (eng.seq.get("current_deadline") or NOW[0]) + 0.01
        eng.on_tick(NOW[0])


def _queue_behind_running(eng, trigger_type, match_value, data):
    """让 trigger_type=interrupt=queue 的规则入 pending：先起一个 standard
    序列（entrance/keyword 由调用方保证），再触发 queue 规则。"""
    d = eng.decide_trigger(trigger_type, match_value, data)
    assert d["reason"] == "queued", f"期望排队，实际 reason={d['reason']}"
    return d


# ==================== 盖章与透传 ====================

class TestBindStamping:

    def test_queue_trigger_stamps_link(self):
        """queue 模式触发 → data 盖章 choreo_link，pending 条目同键留痕。"""
        eng = _engine([_rule("g", "gift", "礼物A"),
                       _rule("e", "entrance", "", interrupt="standard")])
        eng.decide_trigger("entrance", "", {"username": "u1"})  # 当前序列
        data = {"gift_name": "礼物A"}
        _queue_behind_running(eng, "gift", "礼物A", data)
        link = data.get("choreo_link")
        assert link and link.startswith("cl-")
        assert len(eng.pending_queue) == 1
        assert eng.pending_queue[0]["choreo_link"] == link
        assert eng.pending_queue[0]["data"]["choreo_link"] == link

    def test_immediate_trigger_stamps_link_on_seq(self):
        """standard 触发（interrupt）→ seq 同键留痕（取消事件判死匹配面）。"""
        eng = _engine([_rule("g", "gift", "礼物", interrupt="standard")])
        data = {"gift_name": "礼物"}
        eng.decide_trigger("gift", "礼物", data)
        assert eng.seq is not None
        assert eng.seq["choreo_link"] == data["choreo_link"]

    def test_replay_keeps_same_link(self):
        """重放（出队重放 decide_trigger）不重盖键——绑定键跨重放稳定。"""
        eng = _engine([_rule("g", "gift", "礼物A"),
                       _rule("e", "entrance", "", interrupt="standard")])
        eng.decide_trigger("entrance", "", {"username": "u1"})
        data = {"gift_name": "礼物A"}
        _queue_behind_running(eng, "gift", "礼物A", data)
        link = data["choreo_link"]
        # 重放发生在序列收尾回默认之后（state 已 default、seq 已 None）
        eng.state = "default"
        eng.seq = None
        cmds, _skipped = eng._replay_pending_entry(eng.pending_queue[0])
        assert eng.state == "sequence"
        assert eng.seq["choreo_link"] == link
        assert cmds  # 重放产出启动命令（enter 切换）

    def test_keyword_dynamic_not_stamped(self):
        """keyword/dynamic_text 不盖章（既有锚保留，用户已确认语义）。"""
        eng = _engine([_rule("k", "keyword", "洗洁精", interrupt="standard"),
                       _rule("d", "dynamic_text", "", interrupt="standard")])
        kd = {}
        eng.decide_trigger("keyword", "洗洁精", kd)
        assert "choreo_link" not in kd
        dd = {}
        eng.decide_trigger("dynamic_text", "文案", dd)
        assert "choreo_link" not in dd

    def test_no_match_not_stamped(self):
        """未命中规则不盖章（无画面任务=无绑定面）。"""
        eng = _engine([_rule("g", "gift", "礼物A")])
        data = {"gift_name": "礼物B"}
        eng.decide_trigger("gift", "礼物B", data)
        assert "choreo_link" not in data
        assert eng.pending_queue == []


# ==================== 开始事件 ====================

class TestBindStart:

    def _queue_gift(self, eng, match="礼物A", link_holder=None):
        data = {"gift_name": match}
        _queue_behind_running(eng, "gift", match, data)
        if link_holder is not None:
            link_holder["link"] = data["choreo_link"]
        return data

    def _running_entrance(self, eng):
        eng.decide_trigger("entrance", "", {"username": "u1"})
        _advance_to_main(eng)

    def test_start_default_replays_immediately(self):
        """DEFAULT 态收开始事件 → 条目出队即启动（画面在消息处理开始时上屏）。

        DEFAULT+pending 非空是序列收尾 pop(0) 重放前后的瞬态（开始事件在
        该窗口到达=本分支语义面）；测试以引擎直接置位构造该瞬态。"""
        eng = _engine([_rule("g", "gift", "礼物A"),
                       _rule("e", "entrance", "", interrupt="standard")])
        self._running_entrance(eng)
        h = {}
        self._queue_gift(eng, link_holder=h)
        eng.state = "default"  # 模拟瞬态（收尾回默认、pop(0) 未发生）
        eng.seq = None
        cmds = eng.on_message_started(h["link"], NOW[0])
        assert eng.state == "sequence"
        assert eng.seq["choreo_link"] == h["link"]
        assert eng.pending_queue == []
        assert cmds
        assert eng.metrics["bind_started_replayed"] == 1

    def test_start_sequence_promotes_to_head(self):
        """SEQUENCE 态收开始事件 → 条目提升至 pending 队首（次序=消息处理次序，
        不打断当前序列）。"""
        eng = _engine([_rule("g", "gift", "礼物A"),
                       _rule("e", "entrance", "", interrupt="standard", main_dur=3)])
        self._running_entrance(eng)
        h1, h2 = {}, {}
        self._queue_gift(eng, link_holder=h1)
        self._queue_gift(eng, link_holder=h2)
        assert [e["choreo_link"] for e in eng.pending_queue] == [h1["link"], h2["link"]]
        eng.on_message_started(h2["link"], NOW[0])  # 第二条消息先开始处理
        assert eng.pending_queue[0]["choreo_link"] == h2["link"]
        assert eng.metrics["bind_started_promoted"] == 1
        # 当前序列播完 → 队首（被提升条目）先出队上屏（逐轮推进观察首个命中）
        for _ in range(8):
            if eng.seq is not None and eng.seq.get("choreo_link") == h2["link"]:
                break
            if eng.state != "sequence" or eng.seq is None:
                break
            step = eng.seq["steps"][eng.seq["idx"]]
            eng.on_switch_result(step["step_id"], True, NOW[0])
            NOW[0] = (eng.seq.get("current_deadline") or NOW[0]) + 0.01
            eng.on_tick(NOW[0])
        assert eng.seq is not None and eng.seq["choreo_link"] == h2["link"]

    def test_start_idempotent_when_seq_same_link(self):
        """活动序列同键 → 幂等无副作用（不重复启动、不动 pending）。"""
        eng = _engine([_rule("g", "gift", "礼物", interrupt="standard")])
        data = {"gift_name": "礼物"}
        eng.decide_trigger("gift", "礼物", data)
        _advance_to_main(eng)
        eng.on_message_started(data["choreo_link"], NOW[0])
        assert eng.pending_queue == []
        assert eng.metrics["bind_started_replayed"] == 0
        assert eng.metrics["bind_started_promoted"] == 0

    def test_start_no_entry_no_revive(self):
        """裁决 b：条目不在 pending（编排满额舍弃/已取消）→ 不复活，仅日志。"""
        eng = _engine([_rule("g", "gift", "礼物A")])
        cmds = eng.on_message_started("cl-404", NOW[0])
        assert cmds == []
        assert eng.state == "default"
        assert eng.pending_queue == []


# ==================== 取消事件 ====================

class TestBindCancel:

    def _running_entrance(self, eng):
        eng.decide_trigger("entrance", "", {"username": "u1"})
        _advance_to_main(eng)

    def test_cancel_removes_pending(self):
        """恒定替换 → pending 同键条目同步移除（幽灵序列根治，W1/F-A 类窗口）。"""
        eng = _engine([_rule("g", "gift", "礼物A"),
                       _rule("e", "entrance", "", interrupt="standard")])
        self._running_entrance(eng)
        data = {"gift_name": "礼物A"}
        _queue_behind_running(eng, "gift", "礼物A", data)
        assert len(eng.pending_queue) == 1
        cmds = eng.on_message_cancelled(data["choreo_link"], NOW[0])
        assert eng.pending_queue == []
        assert cmds
        assert eng.metrics["bind_cancel_removed"] == 1

    def test_cancel_kills_active_main(self):
        """活动序列同键且主线在播 → 判死提前收场（abandon_reply_link 同构镜像）。"""
        eng = _engine([_rule("g", "gift", "礼物", interrupt="standard", main_dur=8)])
        data = {"gift_name": "礼物"}
        eng.decide_trigger("gift", "礼物", data)
        _advance_to_main(eng)
        assert eng.seq["steps"][eng.seq["idx"]]["name"] == "main"
        eng.on_message_cancelled(data["choreo_link"], NOW[0])
        # 主线判死 → 推进至离场步（exit）
        assert eng.seq["steps"][eng.seq["idx"]]["name"] == "exit"
        _run_steps_to_default(eng)
        assert eng.state == "default"

    def test_cancel_clears_preempt_request(self):
        """取消事件清同键延迟抢占登记（被覆盖触发不再延迟抢占）。

        preempt 门=SEQ 态（entrance 同权重 20 gift standard，主线 segment_end
        未完）——登记条目 data 携带盖章键。"""
        eng = _engine([_rule("e", "entrance", "", interrupt="standard"),
                       _rule("g", "gift", "礼物", interrupt="standard")])
        eng.decide_trigger("entrance", "", {"username": "u1"})
        _advance_to_main(eng)
        data = {"gift_name": "礼物"}
        eng.decide_trigger("gift", "礼物", data)  # 同权重 20≥20 → Gap A 登记延迟抢占
        assert eng.seq["preempt_request"] is not None
        eng.on_message_cancelled(data["choreo_link"], NOW[0])
        assert eng.seq["preempt_request"] is None

    def test_cancel_unknown_link_noop(self):
        """未知键取消 → 无副作用。"""
        eng = _engine([_rule("g", "gift", "礼物A"),
                       _rule("e", "entrance", "", interrupt="standard")])
        self._running_entrance(eng)
        _queue_behind_running(eng, "gift", "礼物A", {"gift_name": "礼物A"})
        cmds = eng.on_message_cancelled("cl-404", NOW[0])
        assert cmds == []
        assert len(eng.pending_queue) == 1


# ==================== 出队对账短路 ====================

class TestBindReplayShortCircuit:

    def test_consumed_link_skips_replay(self):
        """绑定消息画面受理前已消费完成 → 跳过重放（静默画面窗口消除）。"""
        eng = _engine([_rule("g", "gift", "礼物A"),
                       _rule("e", "entrance", "", interrupt="standard", main_dur=2)])
        eng.decide_trigger("entrance", "", {"username": "u1"})
        _advance_to_main(eng)
        data = {"gift_name": "礼物A"}
        _queue_behind_running(eng, "gift", "礼物A", data)
        # 消息在 entrance 序列播放期间已消费完成（结束回执台账）
        eng.on_audio_complete("gift", "感谢礼物", NOW[0], choreo_link=data["choreo_link"])
        _run_steps_to_default(eng)
        assert eng.state == "default"
        # 收尾出队：台账命中 → 跳过重放（pending 清空、无新序列）
        assert eng.pending_queue == []
        assert eng.metrics["bind_replay_skipped"] == 1

    def test_not_consumed_replays_normally(self):
        """未消费的绑定条目 → 正常重放（画面与音频对齐路径不受影响）。"""
        eng = _engine([_rule("g", "gift", "礼物A"),
                       _rule("e", "entrance", "", interrupt="standard", main_dur=2)])
        eng.decide_trigger("entrance", "", {"username": "u1"})
        _advance_to_main(eng)
        data = {"gift_name": "礼物A"}
        _queue_behind_running(eng, "gift", "礼物A", data)
        # entrance 播完 → pop(0) 重放 gift（无台账命中=正常启动）
        for _ in range(8):
            if eng.seq is not None and eng.seq.get("choreo_link") == data["choreo_link"]:
                break
            if eng.state != "sequence" or eng.seq is None:
                break
            step = eng.seq["steps"][eng.seq["idx"]]
            eng.on_switch_result(step["step_id"], True, NOW[0])
            NOW[0] = (eng.seq.get("current_deadline") or NOW[0]) + 0.01
            eng.on_tick(NOW[0])
        assert eng.seq is not None and eng.seq["choreo_link"] == data["choreo_link"]

    def test_ledger_bounded(self):
        """台账深度有界（64）防增长。"""
        eng = _engine([_rule("g", "gift", "礼物A")])
        for i in range(80):
            eng.on_audio_complete("gift", f"c{i}", NOW[0], choreo_link=f"cl-{i}")
        assert len(eng._bind_consumed) <= 64

    def test_dead_entries_drain_at_seq_end(self):
        """死条目连续清仓：收尾出队遇到短路条目继续出队下一条，防死条目卡住
        出队位（否则 DEFAULT 态 pending 永久滞留——重放只发生在序列收尾）。"""
        eng = _engine([_rule("g", "gift", "礼物A"),
                       _rule("k", "keyword", "洗洁精", interrupt="queue"),
                       _rule("f", "follow", "", interrupt="queue"),
                       _rule("e", "entrance", "", interrupt="standard", main_dur=2)])
        eng.reply_pipeline_alive_provider = lambda link: link == "rc-alive"
        eng.decide_trigger("entrance", "", {"username": "u1"})
        _advance_to_main(eng)
        # 依次排队：死 bind 条目（已消费完）→ 死 kw 条目（链已尽）→ 活 bind 条目
        _d1 = {"gift_name": "礼物A"}
        _queue_behind_running(eng, "gift", "礼物A", _d1)
        eng.on_audio_complete("gift", "感谢礼物", NOW[0], choreo_link=_d1["choreo_link"])
        _queue_behind_running(eng, "keyword", "洗洁精", {"reply_link": "rc-dead"})
        _d3 = {"username": "u3"}
        _queue_behind_running(eng, "follow", "", _d3)
        assert len(eng.pending_queue) == 3
        _run_steps_to_default(eng)
        # 清仓：两条死条目丢弃，活条目重放启动（并在推进循环内跑完离场）
        assert eng.metrics["bind_replay_skipped"] == 1
        assert eng.metrics["kw_dead_link_skipped"] == 1
        assert eng.pending_queue == []
        assert eng.counters.get("f", 0) >= 1  # 活条目序列已启动（follow 计数+1）


# ==================== kw_loop 死链短路（裁决 c，AUTO-14 候选④） ====================

class TestKwDeadLinkShortCircuit:

    def _kw_rule(self, rid="kw"):
        return _rule(rid, "keyword", "洗洁精", interrupt="queue", main_dur=6)

    def _running_entrance(self, eng):
        eng.decide_trigger("entrance", "", {"username": "u1"})
        _advance_to_main(eng)

    def test_dead_link_skips_replay(self):
        """provider 判死（链已消费完/废弃）→ kw 排队条目跳过重放，不进 60s 空转。"""
        eng = _engine([self._kw_rule(),
                       _rule("e", "entrance", "", interrupt="standard", main_dur=2)])
        eng.reply_pipeline_alive_provider = lambda link: link == "rc-alive"
        self._running_entrance(eng)
        data = {"reply_link": "rc-dead"}
        _queue_behind_running(eng, "keyword", "洗洁精", data)
        _run_steps_to_default(eng)
        assert eng.pending_queue == []
        assert eng.metrics["kw_dead_link_skipped"] == 1

    def test_alive_link_replays(self):
        """链仍活 → 正常重放挂锚（kw_loop 语义零变化）。"""
        eng = _engine([self._kw_rule(),
                       _rule("e", "entrance", "", interrupt="standard", main_dur=2)])
        eng.reply_pipeline_alive_provider = lambda link: True
        self._running_entrance(eng)
        data = {"reply_link": "rc-alive"}
        _queue_behind_running(eng, "keyword", "洗洁精", data)
        _run_steps_to_default(eng)
        assert eng.state == "sequence"
        assert eng.seq["kw_loop"] is True
        assert eng.seq["reply_link"] == data["reply_link"]

    def test_unregistered_provider_keeps_existing(self):
        """provider 未注册（测试/降级）→ 不短路，行为与既有语义一致。"""
        eng = _engine([self._kw_rule(),
                       _rule("e", "entrance", "", interrupt="standard", main_dur=2)])
        self._running_entrance(eng)
        data = {"reply_link": "rc-any"}
        _queue_behind_running(eng, "keyword", "洗洁精", data)
        _run_steps_to_default(eng)
        assert eng.state == "sequence"
        assert eng.seq["kw_loop"] is True


# ==================== song_deadline_floor（AUTO-14 候选③） ====================

class TestPreemptSongFloor:

    def _running_entrance(self, eng):
        eng.decide_trigger("entrance", "", {"username": "u1"})
        _advance_to_main(eng)

    def test_preempt_exec_arms_song_floor(self):
        """Gap A 抢占执行路径 seq 补武装 song_deadline_floor（AUTO-14 时间线
        步骤 16 根修：song 抢占序列 hold 保险丝无歌曲时长下限 → 提前离场再切回）。"""
        eng = _engine([_rule("e", "entrance", "", interrupt="standard"),
                       _rule("s", "song", "歌名", interrupt="standard")])
        self._running_entrance(eng)
        data = {"song_total_s": 190.0}
        eng.decide_trigger("song", "歌名", data)  # 同权重 20≥20 → 延迟抢占登记
        assert eng.seq["preempt_request"] is not None
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])  # 主线播完 → 抢占执行
        assert eng.seq is not None and eng.seq["rule_id"] == "s"
        floor = eng.seq.get("song_deadline_floor")
        assert floor is not None
        assert abs(floor - (NOW[0] + 190.0)) < 1e-6

    def test_preempt_floor_key_present_without_song(self):
        """非 song 抢占执行 → floor 键面存在（None=缺席，与三启动点同口径）。"""
        eng = _engine([_rule("e", "entrance", "", interrupt="standard"),
                       _rule("g", "gift", "礼物", interrupt="standard")])
        self._running_entrance(eng)
        eng.decide_trigger("gift", "礼物", {"gift_name": "礼物"})
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])
        assert eng.seq is not None and eng.seq["rule_id"] == "g"
        assert "song_deadline_floor" in eng.seq
        assert eng.seq["song_deadline_floor"] is None


# ==================== 插队不变量零改动面 ====================

class TestInvariantsUnchanged:

    def test_bind_link_not_replace_exempt(self):
        """bind 条目不豁免恒定替换（覆盖语义保持——取消事件由此驱动）。"""
        from utils.audio.audio_priority import type_policy
        pol = type_policy("gift")
        assert not pol.get("replace_exempt")

    def test_bind_no_loop_anchor(self):
        """裁决 a：bind 序列不挂循环锚（无 kw_loop/copy_tether/resident/
        loop_deadline）——画面时长保持规则配置。"""
        eng = _engine([_rule("g", "gift", "礼物", interrupt="standard")])
        data = {"gift_name": "礼物"}
        d = eng.decide_trigger("gift", "礼物", data)
        assert d["accepted"] is True
        _advance_to_main(eng)
        assert eng.seq["kw_loop"] is False
        assert eng.seq["copy_tether"] is False
        assert eng.seq["resident"] is False
        assert eng.seq["loop_deadline"] == 0.0
