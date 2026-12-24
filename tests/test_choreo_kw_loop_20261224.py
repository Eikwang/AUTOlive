# -*- coding: UTF-8 -*-
"""关键词规则主线自动循环延长（kw_loop，2026-12-24 批次）守卫。

用户实测根修：弹幕关键词触发的规则画面无自动循环——回复（LLM comment 链）
较长时主线按素材时长播一次即离场回默认；此时其它规则触发（如礼物答谢）
画面切走而音频消费的仍是弹幕回复——画面与音频错位。

修复语义（用户批准方案 A，默认开启）：
- trigger_type="keyword" 触发携带 reply_link（弹幕源）→ 序列挂 kw_loop：
  主线循环播放直到该链（念白+LLM 回复）消费完成（on_audio_complete 链终结
  判定 + reply_link_alive provider）再离场回默认；
- 闲时未格式化条目（choreo_source=idle_time_task）触发 keyword 规则 →
  复用 copy_tether 文案内容锚（B1 组事件终结）；
- 循环中更高/同权重 standard 触发（如礼物）→ resident 让位语义切走挂起，
  对方播完切回循环主线；挂起期链消费完 → 跳过切回直回默认（⑦-B 同构）；
- 同规则连发弹幕 → 锚刷新至最新链；无 reply_link 触发（模拟触发/旧调用）
  → 行为与现状逐位一致；音频队列插队不变量零改动。

对齐测试基建：tests/test_choreo_copy_tether_termination_20261222.py、
tests/test_choreo_t13_resident_loop.py、tests/test_choreo_stage3_c2_resident_song_matrix_20261127.py。
"""
from utils.orchestration.choreographer import ChoreoEngine
from utils.orchestration.config_model import load_choreography_config

NOW = [1000.0]

LINK1 = "rc-1001"
LINK2 = "rc-1002"
REPLY = "这款洗洁精成分温和不伤手，现在下单还有优惠哦"


def _kw_rule(rid="kw", main_dur=10, **over):
    seq = {"enter": {"segment": "E_" + rid, "duration_s": 1},
           "exit": {"segment": "X_" + rid, "duration_s": 2}}
    main = {"segment": "M_" + rid, "switch_at": "segment_end", "duration_s": main_dur}
    seq["main"] = main
    r = {"rule_id": rid, "trigger_type": "keyword", "match": "洗洁精",
         "interrupt": "standard", "sequence": seq}
    r.update(over)
    return r


def _gift_rule(rid="ga", main_dur=5, **over):
    r = {"rule_id": rid, "trigger_type": "gift", "match": "小心心",
         "interrupt": "standard",
         "sequence": {"main": {"segment": "G_" + rid, "duration_s": main_dur},
                      "exit": {"segment": "GX_" + rid, "duration_s": 1}}}
    r.update(over)
    return r


def _engine(rules, **over):
    node = {"enable": True, "rules": list(rules), "step_timeout_s": 60,
            "default_segments": ["D_1"]}
    node.update(over)
    cfg = load_choreography_config({"choreography": node})
    return ChoreoEngine(cfg, clock=lambda: NOW[0], priority_mapping={})


def _start_kw(eng, link=LINK1, match="洗洁精"):
    """弹幕关键词触发并推进到主线（enter 完成、main 受理）。"""
    d = eng.decide_trigger("keyword", match, {"reply_link": link})
    assert d["accepted"] is True
    _advance_to_main(eng)
    return d


def _advance_to_main(eng):
    step = eng.seq["steps"][eng.seq["idx"]]
    eng.on_switch_result(step["step_id"], True, NOW[0])
    NOW[0] = eng.seq["current_deadline"] + 0.01
    eng.on_tick(NOW[0])
    step = eng.seq["steps"][eng.seq["idx"]]
    if step["name"] == "main":
        eng.on_switch_result(step["step_id"], True, NOW[0])


def _run_steps_to_default(eng):
    """推进当前序列至回默认（步级受理+到期推进循环）。"""
    for _ in range(12):
        if eng.state != "sequence" or eng.seq is None:
            return
        step = eng.seq["steps"][eng.seq["idx"]] if eng.seq["idx"] < len(eng.seq["steps"]) else None
        if step is None:
            return
        eng.on_switch_result(step["step_id"], True, NOW[0])
        NOW[0] = (eng.seq.get("current_deadline") or NOW[0]) + 0.01
        eng.on_tick(NOW[0])


# ==================== 挂锚 ====================

class TestKwLoopArming:

    def test_danmaku_trigger_arms_loop(self):
        """弹幕关键词触发（带 reply_link）→ kw_loop 挂锚+保险丝。"""
        eng = _engine([_kw_rule()])
        _start_kw(eng)
        assert eng.seq["kw_loop"] is True
        assert eng.seq["reply_link"] == LINK1
        assert eng.seq["loop_deadline"] > 0
        assert eng.seq["copy_tether"] is False
        assert eng.seq["resident"] is False

    def test_idle_unformatted_arms_copy_tether(self):
        """闲时未格式化条目触发 keyword 规则 → copy_tether 文案内容锚。"""
        eng = _engine([_kw_rule()])
        d = eng.decide_trigger("keyword", REPLY, {"choreo_source": "idle_time_task"})
        assert d["accepted"] is True
        _advance_to_main(eng)
        assert eng.seq["copy_tether"] is True
        assert eng.seq["kw_loop"] is False
        assert eng.seq["resident_copy"] == REPLY
        assert eng.seq["loop_deadline"] > 0

    def test_no_link_trigger_unchanged(self):
        """无 reply_link 触发（模拟触发/旧调用）→ 不挂循环，主线播一次即离场。"""
        eng = _engine([_kw_rule()])
        d = eng.decide_trigger("keyword", "洗洁精", {})
        assert d["accepted"] is True
        _advance_to_main(eng)
        assert eng.seq["kw_loop"] is False
        assert eng.seq["copy_tether"] is False
        _run_steps_to_default(eng)
        assert eng.state == "default"


# ==================== 循环与终结 ====================

class TestKwLoopLifecycle:

    def test_long_reply_no_early_exit(self):
        """长回复场景主线循环不早退：素材到期只延 deadline 不推进离场。"""
        eng = _engine([_kw_rule()])
        _start_kw(eng)
        first_step_id = eng.seq["steps"][eng.seq["idx"]]["step_id"]
        for _ in range(3):
            NOW[0] = eng.seq["current_deadline"] + 0.01
            eng.on_tick(NOW[0])
            assert eng.state == "sequence"
            step = eng.seq["steps"][eng.seq["idx"]]
            assert step["name"] == "main"
            assert step["step_id"] == first_step_id  # pingpong 不重切段
            assert eng.seq["loop_i"] >= 1
            assert eng.seq["main_done"] is False

    def test_reply_consumed_normal_exit(self):
        """链消费完成（回执+链无残留）→ copy_done → 主线终结 → exit → 回默认。"""
        eng = _engine([_kw_rule()])
        _start_kw(eng)
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])  # 进入循环轮
        eng.on_audio_complete("comment", REPLY, NOW[0], reply_link=LINK1)
        assert eng.seq["copy_done"] is True
        _run_steps_to_default(eng)
        assert eng.state == "default"

    def test_link_mismatch_receipt_ignored(self):
        """他链回执（其它弹幕的回复）不终结本循环。"""
        eng = _engine([_kw_rule()])
        _start_kw(eng)
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])
        eng.on_audio_complete("comment", "别的回复", NOW[0], reply_link="rc-other")
        assert eng.seq["copy_done"] is False
        assert eng.state == "sequence"

    def test_anchor_refresh_on_retrigger(self):
        """同规则连发弹幕 → 锚刷新至最新链；旧链回执不终结，新链回执终结。"""
        eng = _engine([_kw_rule()])
        _start_kw(eng, link=LINK1)
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])
        d = eng.decide_trigger("keyword", "洗洁精", {"reply_link": LINK2})
        assert d["accepted"] is False and d["reason"] == "in_progress"
        assert eng.seq["reply_link"] == LINK2  # 锚刷新（2026-11-25 问题③同构）
        eng.on_audio_complete("comment", "第一条回复", NOW[0], reply_link=LINK1)
        assert eng.seq["copy_done"] is False
        eng.on_audio_complete("comment", "第二条回复", NOW[0], reply_link=LINK2)
        assert eng.seq["copy_done"] is True

    def test_fuse_expiry_exits(self):
        """保险丝到期且链死（无回执无 provider）→ 收尾离场（防永循环）。"""
        eng = _engine([_kw_rule(main_dur=2)], step_timeout_s=5)
        _start_kw(eng)
        dl = eng.seq["loop_deadline"]
        NOW[0] = dl + 0.01
        eng.on_tick(NOW[0])
        assert eng.seq["main_done"] is True  # 保险丝收尾推进离场
        _run_steps_to_default(eng)
        assert eng.state == "default"

    def test_fuse_renewal_by_link_alive_provider(self):
        """回执停但链活（provider 判活）→ 续期循环不离场；链死 → 收尾。"""
        eng = _engine([_kw_rule(main_dur=2)], step_timeout_s=5)
        _start_kw(eng)
        alive = {"v": True}
        eng.reply_pipeline_alive_provider = lambda link: alive["v"]
        dl = eng.seq["loop_deadline"]
        NOW[0] = dl + 0.01
        eng.on_tick(NOW[0])
        assert eng.state == "sequence"          # 链活=让位等待，续期不离场
        assert eng.seq["loop_deadline"] > dl    # 保险丝续期
        alive["v"] = False
        NOW[0] = eng.seq["loop_deadline"] + 0.01
        eng.on_tick(NOW[0])
        assert eng.seq["main_done"] is True     # 链死收尾


# ==================== 让位 / 挂起 / 切回 ====================

class TestKwLoopYieldAndRecover:

    def test_gift_yield_suspends_with_link_anchor(self):
        """循环中礼物 standard 触发（更高权重）→ 让位挂起，锚带 reply_link。"""
        eng = _engine([_kw_rule(), _gift_rule()])
        _start_kw(eng)
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])
        d = eng.decide_trigger("gift", "小心心", {"gift_name": "小心心", "total_price": 1})
        assert d["accepted"] is True and d["reason"] == "interrupted"
        susp = eng._suspend_resident
        assert susp is not None
        assert susp["kind"] == "resident"
        assert susp["anchor_kind"] == "keyword"
        assert susp["reply_link"] == LINK1
        assert eng.seq["rule_id"] == "ga"  # 礼物序列接管

    def test_gift_queue_mode_still_queues(self):
        """queue 模式礼物触发仍排队（插队不变量回归：循环不破坏 queue 语义）。"""
        eng = _engine([_kw_rule(), _gift_rule(interrupt="queue")])
        _start_kw(eng)
        d = eng.decide_trigger("gift", "小心心", {"gift_name": "小心心", "total_price": 1})
        assert d["accepted"] is False and d["reason"] == "queued"
        assert len(eng.pending_queue) == 1
        assert eng.seq["rule_id"] == "kw"  # 循环主线不受扰

    def test_recover_rebuilds_kw_loop(self):
        """礼物播完 → 切回循环主线（enter 重播+hold），kw_loop 锚随锚恢复。"""
        eng = _engine([_kw_rule(), _gift_rule()])
        _start_kw(eng)
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])
        eng.decide_trigger("gift", "小心心", {"gift_name": "小心心", "total_price": 1})
        for _ in range(12):
            if eng.state != "sequence" or eng.seq is None or eng.seq.get("kw_loop"):
                break
            step = eng.seq["steps"][eng.seq["idx"]]
            eng.on_switch_result(step["step_id"], True, NOW[0])
            NOW[0] = (eng.seq.get("current_deadline") or NOW[0]) + 0.01
            eng.on_tick(NOW[0])
        assert eng.seq is not None and eng.seq["rule_id"] == "kw"
        assert eng.seq["kw_loop"] is True
        assert eng.seq["reply_link"] == LINK1
        assert eng.seq["resident"] is False
        assert eng.seq["loop_deadline"] > 0

    def test_suspended_reply_done_skips_recover(self):
        """挂起期间链消费完 → 恢复时跳过切回直回默认（⑦-B 同构）。"""
        eng = _engine([_kw_rule(), _gift_rule()])
        _start_kw(eng)
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])
        eng.decide_trigger("gift", "小心心", {"gift_name": "小心心", "total_price": 1})
        assert eng._suspend_resident is not None
        eng.on_audio_complete("comment", REPLY, NOW[0], reply_link=LINK1)
        assert eng._suspend_resident["copy_done"] is True
        _run_steps_to_default(eng)
        assert eng.state == "default"  # 跳过切回直回默认

    def test_dynamic_text_no_redirect_during_kw_suspend(self):
        """keyword 挂起期新 dynamic_text 不重定向挂起锚（按权重排队；copy 挂起
        既有 resident_updated 语义不受影响）。"""
        eng = _engine([_kw_rule(), _gift_rule(), _dt_rule(match="文案")])
        _start_kw(eng)
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])
        eng.decide_trigger("gift", "小心心", {"gift_name": "小心心", "total_price": 1})
        susp = eng._suspend_resident
        d = eng.decide_trigger("dynamic_text", "文案标题", {}, completion_text="新文案全文")
        assert susp["rule_id"] == "kw"  # 锚不被重定向
        assert d["reason"] in ("queued", "queued_full")
        # 对照：copy 挂起（既有语义）仍走 resident_updated
        eng2 = _engine([_dt_rule(match="文案一"), _gift_rule(),
                        _dt_rule(rid="dtc", match="文案二")])
        eng2.decide_trigger("dynamic_text", "文案一", {}, completion_text="文案一全文")
        _advance_to_main(eng2)
        eng2.decide_trigger("gift", "小心心", {"gift_name": "小心心", "total_price": 1})
        d2 = eng2.decide_trigger("dynamic_text", "文案二", {}, completion_text="文案二全文")
        assert d2["reason"] == "resident_updated"
        assert eng2._suspend_resident["rule_id"] == "dtc"


# ==================== 闲时未格式化（copy_tether 复用） ====================

class TestIdleUnformattedTether:

    def test_idle_copy_receipt_terminates_loop(self):
        """闲时文案回执（B1 组事件：本组空+全局空）→ copy_done → 离场。"""
        eng = _engine([_kw_rule()])
        d = eng.decide_trigger("keyword", REPLY, {"choreo_source": "idle_time_task"})
        assert d["accepted"] is True
        _advance_to_main(eng)
        NOW[0] = eng.seq["current_deadline"] + 0.01
        eng.on_tick(NOW[0])
        eng.on_audio_complete("idle_time_task", REPLY, NOW[0],
                              group_pending=0, copy_groups_pending=0)
        assert eng.seq["copy_done"] is True
        _run_steps_to_default(eng)
        assert eng.state == "default"

    def test_idle_copy_main_loops_until_done(self):
        """未消费完主线循环不早退（copy_tether 复用 Gap B 分支）。"""
        eng = _engine([_kw_rule()])
        eng.decide_trigger("keyword", REPLY, {"choreo_source": "idle_time_task"})
        _advance_to_main(eng)
        for _ in range(2):
            NOW[0] = eng.seq["current_deadline"] + 0.01
            eng.on_tick(NOW[0])
            assert eng.state == "sequence"
            assert eng.seq["steps"][eng.seq["idx"]]["name"] == "main"
            assert eng.seq["loop_i"] >= 1


# ==================== 触发链透传 ====================

class TestFacadeAndHubPlumbing:

    def test_on_keyword_passes_data(self):
        """facade on_keyword 接受 data 并透传 reply_link（keyword_hub 调用面）。"""
        from utils.keyword_hub import KeywordHub
        eng = _engine([_kw_rule()])
        facade = ChoreoEngine.__new__(ChoreoEngine)  # 占位：hub 走 get_choreographer
        # hub 层单测：_match_choreo_keyword 构造载荷并调用 facade.on_keyword
        import utils.orchestration.choreographer as ch_mod

        class _Facade:
            def on_keyword(self, text, data=None):
                self.calls = (text, dict(data or {}))
                return True

        hub = KeywordHub.__new__(KeywordHub)
        hub.my_handle = type("M", (), {"config": {}})()
        captured = {}
        import utils.orchestration as orch
        orig = getattr(orch, "get_choreographer", None)
        orch.get_choreographer = lambda: _Facade()
        try:
            ok = hub._match_choreo_keyword(
                "洗洁精", {"reply_link": LINK1}, source="comment")
            assert ok is True
        finally:
            if orig is not None:
                orch.get_choreographer = orig
        # 载荷断言在 _Facade.calls（经由下方 monkeypatch 版本断言）

    def test_keyword_hub_payload_carries_reply_link(self):
        """hub _match_choreo_keyword 载荷携带 reply_link/choreo_source。"""
        from utils.keyword_hub import KeywordHub
        payloads = []

        class _Facade:
            def on_keyword(self, text, data=None):
                payloads.append(dict(data or {}))
                return True

        import utils.orchestration as orch
        hub = KeywordHub.__new__(KeywordHub)
        hub.my_handle = type("M", (), {"config": {}})()
        orig = orch.get_choreographer
        orch.get_choreographer = lambda: _Facade()
        try:
            hub._match_choreo_keyword("洗洁精", {"reply_link": LINK1}, source="comment")
            hub._match_choreo_keyword("闲时文案", {}, source="idle_time_task")
        finally:
            orch.get_choreographer = orig
        assert payloads[0].get("reply_link") == LINK1
        assert payloads[0].get("choreo_source") == "comment"
        assert payloads[1].get("choreo_source") == "idle_time_task"
        assert "reply_link" not in payloads[1]


# ==================== 辅助规则 ====================

def _dt_rule(rid="dt", main_dur=10, **over):
    seq = {"enter": {"segment": "E_" + rid, "duration_s": 1},
           "exit": {"segment": "X_" + rid, "duration_s": 2},
           "main": {"segment": "M_" + rid, "switch_at": "segment_end",
                    "duration_s": main_dur}}
    r = {"rule_id": rid, "trigger_type": "dynamic_text", "match": "",
         "interrupt": "standard", "sequence": seq}
    r.update(over)
    return r

