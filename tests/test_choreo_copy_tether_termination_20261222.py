# -*- coding: UTF-8 -*-
"""文案源触发序列 copy_done 终结与规则类型解耦（2026-12-22 用户实测根修批次）。

用户实测根修（log 实证 2026-12-22 10:25-10:35）：
- keyword 型规则（new_rule）被闲时文案「关键词|文案」直投触发 → 序列非
  resident → copy_done 终结机制完全不生效 → 主线按素材全时长（实测 491.64s）
  播放并阻塞一切触发（同规则 in_progress / 他规则 preempt_pending）。
- 闲时文案回执 qtype="idle_time_task" 不被 copy_done 识别链认（各判定点
  硬编码 trends_copywriting）——dynamic_text 型规则被闲时文案触发也只能
  靠 60s 保险丝收尾。

修复语义：文案源触发（dynamic_text）启动的序列挂 copy_tether——
「文案播完 → 主线终结 → 离场回默认」与规则类型解耦；回执识别按单源表
COPY_SOURCE_QTYPES 收编。本文件红→绿守卫以上缺口。

对齐测试基建：tests/test_choreo_b1_structural_copy_done_20261127.py。
"""
import threading
from unittest.mock import MagicMock

import pytest

from utils.orchestration.choreographer import ChoreoEngine, COPY_SOURCE_QTYPES
from utils.orchestration.config_model import load_choreography_config

NOW = [1000.0]
COPY = "第4句闲时任务测试一文案模式"


def _kw_rule(rid="kw", main_dur=300, **over):
    """keyword 型规则（用户 new_rule 同型：main 长素材 + segment_end 无缝主线）。"""
    seq = {"enter": {"segment": "E_" + rid, "duration_s": 1},
           "exit": {"segment": "X_" + rid, "duration_s": 2}}
    main = {"segment": "M_" + rid, "switch_at": "segment_end", "duration_s": main_dur}
    seq["main"] = main
    r = {"rule_id": rid, "trigger_type": "keyword", "match": "闲时测一",
         "interrupt": "standard", "sequence": seq}
    r.update(over)
    return r


def _dt_rule(rid="dt", main_dur=300, **over):
    seq = {"enter": {"segment": "E_" + rid, "duration_s": 1},
           "exit": {"segment": "X_" + rid, "duration_s": 2}}
    main = {"segment": "M_" + rid, "switch_at": "segment_end", "duration_s": main_dur}
    seq["main"] = main
    r = {"rule_id": rid, "trigger_type": "dynamic_text", "match": "测试四",
         "interrupt": "standard", "sequence": seq}
    r.update(over)
    return r


def _engine(rules, **over):
    node = {"enable": True, "rules": list(rules), "step_timeout_s": 60,
            "default_segments": ["D_1"]}
    node.update(over)
    cfg = load_choreography_config({"choreography": node})
    return ChoreoEngine(cfg, clock=lambda: NOW[0], priority_mapping={})


def _start_tethered(eng, text=COPY, match="闲时测一"):
    """文案源触发启动序列并推进到主线（enter 完成、main 切换被受理）。"""
    d = eng.decide_trigger("dynamic_text", match, {}, completion_text=text)
    assert d["accepted"] is True
    step = eng.seq["steps"][eng.seq["idx"]]
    eng.on_switch_result(step["step_id"], True, NOW[0])
    NOW[0] = eng.seq["current_deadline"] + 0.01
    eng.on_tick(NOW[0])
    step = eng.seq["steps"][eng.seq["idx"]]
    if step["name"] == "main":
        eng.on_switch_result(step["step_id"], True, NOW[0])
    return d


# ==================== copy_tether 挂锚与规则类型解耦 ====================


class TestCopyTetherEngagement:
    """文案源触发的序列挂 copy_tether（无论规则类型），中枢路径不受影响。"""

    def test_keyword_rule_triggered_by_copy_gets_tether(self):
        """keyword 型规则被 dynamic_text 触发 → copy_tether 落位（根修主场景）。"""
        NOW[0] = 1000.0
        eng = _engine([_kw_rule()])
        _start_tethered(eng)
        assert eng.seq.get("copy_tether") is True
        assert eng.seq.get("resident") is False  # keyword 规则序列仍非 resident（让位/抢占语义不变）

    def test_keyword_hub_trigger_keeps_no_tether(self):
        """旧路径 keyword 中枢触发（on_keyword）→ 不挂锚（行为零变化）。"""
        NOW[0] = 1000.0
        eng = _engine([_kw_rule()])
        d = eng.decide_trigger("keyword", "闲时测一", {})
        assert d["accepted"] is True
        assert eng.seq.get("copy_tether") is False

    def test_dynamic_text_rule_triggered_by_copy_gets_tether(self):
        NOW[0] = 1000.0
        eng = _engine([_dt_rule()])
        _start_tethered(eng, match="测试四")
        assert eng.seq.get("copy_tether") is True
        assert eng.seq.get("resident") is True  # dynamic_text 规则序列照旧 resident


# ==================== 闲时回执识别（COPY_SOURCE_QTYPES 单源） ====================


class TestIdleReceiptRecognition:
    """qtype=idle_time_task 的文案回执进入 copy_done 判定（单源表收编）。"""

    def test_idle_receipt_registers_copy_done_and_terminates_main(self):
        """根修主场景：keyword 规则 + 闲时文案回执 → copy_done 落位且主线
        立即终结进离场（素材 300s 主线不再全时长阻塞）。"""
        NOW[0] = 1000.0
        eng = _engine([_kw_rule()])
        _start_tethered(eng)
        assert eng.seq["steps"][eng.seq["idx"]]["name"] == "main"
        cmds = eng.on_audio_complete("idle_time_task", COPY, NOW[0], None,
                                     group_pending=0, copy_groups_pending=0)
        assert eng.seq["copy_done"] is True
        # 主线终结：推进到离场（exit）或已无步（requeue/收尾由后续事件处理）
        assert eng.seq["steps"][eng.seq["idx"]]["name"] == "exit"

    def test_trends_receipt_still_terminates(self):
        """动态文案回执（trends_copywriting）终结语义保持（零回归）。"""
        NOW[0] = 1000.0
        eng = _engine([_dt_rule()])
        _start_tethered(eng, match="测试四")
        cmds = eng.on_audio_complete("trends_copywriting", COPY, NOW[0], None,
                                     group_pending=0, copy_groups_pending=0)
        assert eng.seq["copy_done"] is True
        assert eng.seq["steps"][eng.seq["idx"]]["name"] == "exit"

    def test_group_pending_blocks_early_receipt(self):
        """B1 结构条件保持：本组未消费完（group_pending>0）→ 不判完成。"""
        NOW[0] = 1000.0
        eng = _engine([_kw_rule()])
        _start_tethered(eng)
        eng.on_audio_complete("idle_time_task", COPY, NOW[0], None,
                              group_pending=2, copy_groups_pending=0)
        assert eng.seq.get("copy_done") is not True

    def test_content_mismatch_blocked(self):
        """一致性防线保持：回执内容与锚不含关系 → 不判完成。"""
        NOW[0] = 1000.0
        eng = _engine([_kw_rule()])
        _start_tethered(eng)
        eng.on_audio_complete("idle_time_task", "完全无关的另一条文案", NOW[0],
                              None, group_pending=0, copy_groups_pending=0)
        assert eng.seq.get("copy_done") is not True

    def test_copy_source_qtypes_single_source(self):
        """单源守卫：COPY_SOURCE_QTYPES 覆盖两类文案源（新增文案源登记点）。"""
        assert COPY_SOURCE_QTYPES == ("trends_copywriting", "idle_time_task")


# ==================== 主线循环扩展（长文案 > 主线素材时长场景） ====================


class TestTetheredLoopExtension:
    """copy_tether 序列主线循环：文案未消费完时主线循环续存（保险丝语义同 resident）。"""

    def test_loop_continues_until_copy_done(self):
        """主线一轮播完而文案未消费完 → 循环续存（不提前离场）；回执到达后终结。"""
        NOW[0] = 1000.0
        eng = _engine([_kw_rule(main_dur=2)])
        _start_tethered(eng)
        # 主线 deadline 到点（文案未消费完）→ 循环续存不推进
        NOW[0] = eng.seq["current_deadline"] + 0.01
        cmds = eng.on_tick(NOW[0])
        assert eng.seq["steps"][eng.seq["idx"]]["name"] == "main"
        assert eng.seq["main_done"] is False
        # 文案消费完成回执 → 主线终结进离场
        cmds = eng.on_audio_complete("idle_time_task", COPY, NOW[0], None,
                                     group_pending=0, copy_groups_pending=0)
        assert eng.seq["copy_done"] is True
        assert eng.seq["steps"][eng.seq["idx"]]["name"] == "exit"

    def test_fuse_fires_when_pipeline_dead(self):
        """保险丝语义保持：回执停止（管线死亡）→ 保险丝收尾回默认，不永循环。"""
        NOW[0] = 1000.0
        eng = _engine([_kw_rule(main_dur=2)])
        eng.copy_pipeline_alive_provider = lambda: False  # 管线死亡
        _start_tethered(eng)
        # loop_deadline 保险丝过点 + 管线死亡 → 落出循环分支正常推进离场
        NOW[0] = eng.seq["current_deadline"] + 0.01
        NOW[0] = max(NOW[0], float(eng.seq.get("loop_deadline") or 0.0) + 0.01)
        eng.on_tick(NOW[0])
        assert eng.seq["main_done"] is True
        assert eng.seq["steps"][eng.seq["idx"]]["name"] == "exit"


# ==================== copy_pipeline_alive / copy_groups_pending 单源收编 ====================


class _QueueStub:
    """copy_pipeline_alive/_notify_choreo_complete 最小宿主（只供锁外快照路径）。"""

    def __init__(self, message_queue=(), voice_queue=()):
        self.message_queue = list(message_queue)
        self.voice_tmp_path_queue = list(voice_queue)
        self.message_queue_lock = threading.Lock()
        self.voice_tmp_path_queue_lock = threading.Lock()


class TestPipelineAliveSingleSource:
    """copy_pipeline_alive 按单源表识别文案源（闲时文案在播=管线活跃）。"""

    def _alive(self, entries):
        from utils.audio.playback_manager import PlaybackMixin
        stub = _QueueStub()
        stub.message_queue = list(entries)
        return PlaybackMixin.copy_pipeline_alive(stub)

    def test_idle_copy_entries_count_alive(self):
        assert self._alive([{"type": "idle_time_task", "content": COPY}]) is True

    def test_trends_copy_entries_still_count(self):
        assert self._alive([{"type": "trends_copywriting", "content": COPY}]) is True

    def test_non_copy_entry_not_alive(self):
        assert self._alive([{"type": "comment", "content": COPY}]) is False

    def test_empty_queues_not_alive(self):
        assert self._alive([]) is False


class TestOtherGroupPendingSingleSource:
    """copy_groups_pending 按单源表统计其它文案组（闲时文案异组残留段计入）。"""

    def _other_groups(self, queued):
        """复刻 _notify_choreo_complete 的组计数路径（真身直调，桩宿主）。"""
        from utils.audio.playback_manager import PlaybackMixin
        stub = _QueueStub()
        stub.message_queue = [q for q in queued if q.get("_q") == "m"]
        stub.voice_tmp_path_queue = [q for q in queued if q.get("_q") == "v"]
        fake_choreo = MagicMock()
        captured = {}

        def _capture(qtype, content, step_id, group_pending=0, copy_groups_pending=0,
                     reply_link="", choreo_link=""):
            captured["copy_groups_pending"] = copy_groups_pending
            captured["group_pending"] = group_pending

        fake_choreo.on_audio_complete = MagicMock(side_effect=_capture)
        import utils.orchestration as orch_mod
        orig = orch_mod.get_choreographer
        orch_mod.get_choreographer = lambda: fake_choreo
        try:
            PlaybackMixin._notify_choreo_complete(stub, {
                "type": "idle_time_task", "content": COPY,
                "split_group": {"id": "idle_time_task_1"}})
        finally:
            orch_mod.get_choreographer = orig
        return captured

    def test_other_idle_group_counts(self):
        """其它闲时文案组在两队列残留 → copy_groups_pending>0（B1 全局条件正确）。"""
        other = {"_q": "v", "type": "idle_time_task", "content": "另一条",
                 "split_group": {"id": "idle_time_task_2"}}
        captured = self._other_groups([other])
        assert captured["copy_groups_pending"] == 1

    def test_self_group_excluded(self):
        """自身组不计数（排除自身组 id 口径保持）。"""
        own = {"_q": "v", "type": "idle_time_task", "content": COPY,
               "split_group": {"id": "idle_time_task_1"}}
        captured = self._other_groups([own])
        assert captured["copy_groups_pending"] == 0

    def test_other_trends_group_counts(self):
        other = {"_q": "m", "type": "trends_copywriting", "content": "另一条",
                 "split_group": {"id": "trends_copywriting_9"}}
        captured = self._other_groups([other])
        assert captured["copy_groups_pending"] == 1
