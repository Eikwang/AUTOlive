# -*- coding: UTF-8 -*-
"""
动作编排（Action Choreography）P1 回归测试（/autoplan 2026-10-21 批次 T7）

覆盖义务块验证条款：
- 配置模型：结构校验表逐项拒绝 + 合法装载 + keyword 规范化 + FB-2 静默跳段拦截
- 引擎：条件1/2/3 状态机、hold 窗口（F5）、超时看门狗（F1）、计数器语义（D-4）、
  档位选择（CP-4 超档兜底/缺省单档）、段名校验+资产缺口报告（F2）、DEFAULT 初始化（CP-5）、
  恢复重试（S1-1）、开关关闭零行为、切换失败降级
- 接线：gift_handle 接管短路、完成回调关联（CL-2 (type,content)+时间窗）
- 客户端：schedule 方法（mock HTTP）

时间敏感断言全部用显式 now 参数驱动（无 sleep，无 flake）。
"""

import threading
from unittest.mock import MagicMock, patch

import pytest

from utils.orchestration.choreographer import (ActionChoreographer,
                                               ChoreoEngine, CancelAudio, EnqueueFile,
                                               LogCmd, RestoreDefault,
                                               CHOREO_AUDIO_PRIORITY,
                                               SwitchSegment, TtsThanks,
                                               _DottedNode, _normalize_text,
                                               build_steps, select_tier)
from utils.orchestration.config_model import (load_choreography_config,
                                              validate_rule_segments)


# ---------- 工具 ----------

class DottedConfig:
    """点式 get(*keys) 配置桩（沿 tests/test_t7_blacklist.py 模式）。"""

    def __init__(self, cfg):
        self._cfg = cfg

    def get(self, *keys):
        cur = self._cfg
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return None
            cur = cur[k]
        return cur


def make_rule(**over):
    rule = {
        "rule_id": "girl_A",
        "trigger_type": "gift",
        "match": "小心心",
        "min_price": 0,
        "sequence": {
            "enter": {"segment": "A_入场", "switch_at": "segment_end", "duration_s": 4},
            "main": {"segment": "A_跳舞", "switch_at": "segment_end", "duration_s": 30},
            "exit": {"segment": "A_离场", "switch_at": "segment_end", "duration_s": 4},
        },
    }
    rule.update(over)
    return rule


def make_cfg(rules=None, **over):
    node = {"enable": True, "default_mode": "rotate",
            "default_segments": ["1", "55"],
            "rules": rules if rules is not None else [make_rule()]}
    node.update(over)
    return DottedConfig({"choreography": node})


def gift_data(name="小心心", price=1, num=1):
    return {"username": "观众A", "gift_name": name, "gift_num": num,
            "num": num, "total_price": price, "unit_price": price / max(num, 1)}


AVAILABLE = {"A_入场", "A_跳舞", "A_离场", "A_生气入场", "A_崩溃跳舞",
             "1", "55", "B_入场", "B_跳舞", "B_离场"}


def switch_cmd(cmds):
    """从命令列表中取段切换命令（触发命令列表 = [LogCmd, SwitchSegment, ...]）。"""
    return next(c for c in cmds if isinstance(c, SwitchSegment))


class EngineHarness:
    """显式 now 驱动的引擎测试台（无线程无 sleep）。

    时序约定：deadline 到达当刻 on_tick 即完成（now < deadline 为严格小于），
    边界测试用 advance(周期 - 0.01) 后断言不推进，再 advance(0.02) 断言推进。
    """

    def __init__(self, rules=None, ready=True, priority_mapping=None, **over):
        self.cfg = load_choreography_config(make_cfg(rules=rules, **over))
        self.now = 1000.0
        self.engine = ChoreoEngine(self.cfg, clock=lambda: self.now,
                                   priority_mapping=priority_mapping)
        if ready:
            self.engine.on_realface_ready(AVAILABLE)

    def trigger_gift(self, name="小心心", price=1, **data_over):
        d = gift_data(name, price, **data_over)
        return self.engine.decide_trigger("gift", name, d)

    def advance(self, dt):
        self.now += dt

    def run_full_sequence(self):
        """推完 enter→main→exit 三步（none 步计时驱动），返回 RestoreDefault 命令列表。"""
        d = self.trigger_gift()
        cmds = self.engine.on_switch_result(switch_cmd(d["commands"]).step_id, True, self.now)
        self.advance(3.99)
        assert self.engine.on_tick(self.now) == []
        self.advance(0.02)
        cmds = self.engine.on_tick(self.now)
        main_cmd = cmds[0]
        cmds = self.engine.on_switch_result(main_cmd.step_id, True, self.now)
        self.advance(29.99)
        assert self.engine.on_tick(self.now) == []
        self.advance(0.02)
        cmds = self.engine.on_tick(self.now)
        exit_cmd = cmds[0]
        cmds = self.engine.on_switch_result(exit_cmd.step_id, True, self.now)
        # 2026-11-27 边界等待：segment_end 离场受理≠执行，回填边界执行事件
        # （离场计时锚定实际显示起点）后再推进计时
        self.engine.on_switch_executed(exit_cmd.step_id, self.now)
        self.advance(3.99)
        assert self.engine.on_tick(self.now) == []
        self.advance(0.02)
        return self.engine.on_tick(self.now)


# ---------- 配置模型 ----------

class TestConfigModel:
    def test_legal_load(self):
        cfg = load_choreography_config(make_cfg())
        assert cfg.enable is True
        assert len(cfg.rules) == 1
        r = cfg.rules[0]
        assert (r.enter.segment, r.main.segment, r.exit.segment) == ("A_入场", "A_跳舞", "A_离场")
        assert r.enter.duration_s == 4

    def test_missing_section_disabled(self):
        cfg = load_choreography_config(DottedConfig({}))
        assert cfg.enable is False and cfg.rules == []

    def test_entrance_trigger_type_now_valid(self):
        """T4（2026-11-01 批次）：entrance/follow 合法化（原预留拒绝语义退役），
        match 可空=任意事件、打断模式按规则配置（2026-11-06 三强制拆除——原强制
        interrupt=queue 退役）。"""
        cfg = load_choreography_config(make_cfg(rules=[make_rule(trigger_type="entrance",
                                                                 sequence={"main": {"segment": "A_入场", "switch_at": "segment_end", "duration_s": 5}})]))
        assert len(cfg.rules) == 1 and cfg.rules[0].interrupt == "standard"
        # 值域外类型仍拒绝
        cfg2 = load_choreography_config(make_cfg(rules=[make_rule(trigger_type="bogus",
                                                                  sequence={"main": {"segment": "A_入场", "switch_at": "segment_end", "duration_s": 5}})]))
        assert cfg2.rules == []

    def test_reject_unknown_switch_at(self):
        rules = [make_rule(sequence={"enter": {"segment": "A", "switch_at": "fade", "duration_s": 1},
                                     "main": {"segment": "B", "duration_s": 5},
                                     "exit": {"segment": "C", "duration_s": 1}})]
        assert load_choreography_config(make_cfg(rules=rules)).rules == []

    def test_optional_steps_skipped_when_absent(self):
        """可选过渡片段（2026-10-27 动作编排完善批次）：enter/exit 未配置=合法跳过，
        物化仅主线；配置了但非法仍拒整规则（fail-fast 防静默降级）。"""
        # 未配置 enter/exit → 规则生效，物化仅 main
        rules = [make_rule(sequence={"main": {"segment": "B", "duration_s": 5}})]
        cfg = load_choreography_config(make_cfg(rules=rules))
        assert len(cfg.rules) == 1 and cfg.rules[0].enter is None and cfg.rules[0].exit is None
        steps = build_steps(cfg.rules[0], count=1, seq_counter=0)
        assert [s["name"] for s in steps] == ["main"]

    def test_optional_step_invalid_still_rejects(self):
        """enter 配置了但 switch_at 非法 → 整规则拒绝（不允许静默丢步）。"""
        rules = [make_rule(sequence={"enter": {"segment": "A", "switch_at": "fade", "duration_s": 1},
                                     "main": {"segment": "B", "duration_s": 5}})]
        assert load_choreography_config(make_cfg(rules=rules)).rules == []

    def test_main_required_rejects(self):
        """主线必选：main 未配置 → 规则拒绝。"""
        rules = [make_rule(sequence={"enter": {"segment": "A", "duration_s": 1},
                                     "exit": {"segment": "C", "duration_s": 1}})]
        assert load_choreography_config(make_cfg(rules=rules)).rules == []

    def test_enter_exit_switch_at_forced_segment_end(self):
        """过渡片段不设切换方式：enter/exit 配置 immediate → 忽略并强制 segment_end。"""
        rules = [make_rule(sequence={"enter": {"segment": "A", "duration_s": 1, "switch_at": "immediate"},
                                     "main": {"segment": "B", "duration_s": 5},
                                     "exit": {"segment": "C", "duration_s": 1, "switch_at": "immediate"}})]
        cfg = load_choreography_config(make_cfg(rules=rules))
        assert len(cfg.rules) == 1
        assert cfg.rules[0].enter.switch_at == "segment_end"
        assert cfg.rules[0].exit.switch_at == "segment_end"
        assert cfg.rules[0].main.switch_at == "segment_end"

    def test_reject_bad_audio_mode(self):
        rules = [make_rule(sequence={"enter": {"segment": "A", "duration_s": 1},
                                     "main": {"segment": "B", "duration_s": 5,
                                              "audio": {"mode": "mp3", "path": "x.mp3"}},
                                     "exit": {"segment": "C", "duration_s": 1}})]
        assert load_choreography_config(make_cfg(rules=rules)).rules == []

    def test_reject_none_without_duration_fb2(self):
        # FB-2：无 audio 步骤必须 duration_s>0（拦截单槽 pending 静默跳段）
        rules = [make_rule(sequence={"enter": {"segment": "A"},
                                     "main": {"segment": "B", "duration_s": 5},
                                     "exit": {"segment": "C", "duration_s": 1}})]
        assert load_choreography_config(make_cfg(rules=rules)).rules == []

    def test_file_requires_path(self):
        rules = [make_rule(sequence={"enter": {"segment": "A", "duration_s": 1},
                                     "main": {"segment": "B", "duration_s": 5,
                                              "audio": {"mode": "file"}},
                                     "exit": {"segment": "C", "duration_s": 1}})]
        assert load_choreography_config(make_cfg(rules=rules)).rules == []

    def test_reject_interrupt_unknown(self):
        assert load_choreography_config(make_cfg(rules=[make_rule(interrupt="aggressive")])).rules == []

    def test_reject_tiers_not_ascending(self):
        tiers = [{"min_count": 6, "mood": "angry"}, {"min_count": 3, "mood": "happy"}]
        assert load_choreography_config(make_cfg(rules=[make_rule(emotion_tiers=tiers)])).rules == []

    def test_min_retrigger_invalid_falls_back(self):
        # R-ceo5 退役（2026-10-27 批次/终门 P6）：字段保留但恒 0.0（引擎不消费）；
        # 旧键读取仅退役告警（值不再回退生效）
        cfg = load_choreography_config(make_cfg(min_retrigger_s=-1))
        assert cfg.min_retrigger_s == 0.0

    def test_song_match_optional(self):
        rules = [make_rule(rule_id="any_song", trigger_type="song", match="")]
        cfg = load_choreography_config(make_cfg(rules=rules))
        assert len(cfg.rules) == 1 and cfg.rules[0].match == ""

    def test_keyword_normalization_semantics(self):
        # 规范化（NFKC+去空白+casefold）：全角/空白/大小写绕过失效（CL-3）
        assert _normalize_text("ＢＥＳＴ 歌") == _normalize_text("best歌")
        assert _normalize_text("介绍一下") in _normalize_text("ＩＮＴＲＯ 介绍一下吧")


# ---------- 引擎：触发与状态机 ----------

class TestTriggerAndState:
    def test_trigger_starts_sequence(self):
        h = EngineHarness()
        d = h.trigger_gift()
        assert d["accepted"] is True
        assert d["takeover"] is False  # 无 tts 音轨 → 不接管答谢（原生答谢照常）
        assert h.engine.state == "sequence"
        cmd = switch_cmd(d["commands"])
        assert cmd.segment == "A_入场"
        assert h.engine.counters["girl_A"] == 1

    def test_takeover_only_with_tts_audio(self):
        rules = [make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                     "main": {"segment": "A_跳舞", "duration_s": 30,
                                              "audio": {"mode": "tts"}},
                                     "exit": {"segment": "A_离场", "duration_s": 4}})]
        assert EngineHarness(rules=rules).trigger_gift()["takeover"] is True
        assert EngineHarness().trigger_gift()["takeover"] is False

    def test_condition2_main_playing_ignored_not_counted(self):
        h = EngineHarness()
        h.trigger_gift()
        d = h.trigger_gift()  # main 未完成：忽略且不计数（WP-6）
        assert d["accepted"] is False
        assert h.engine.counters["girl_A"] == 1
        assert h.engine.state == "sequence"

    def test_condition2_main_done_requeues_full_three(self):
        # 窗口禁用（d7 语义由 test_choreo_t3_arbitration 专测）——本测推进时序
        # 约 34s，窗口激活态会窗外清零干扰 WP-9 重排机制断言
        h = EngineHarness(continuous_trigger_window_s=0)
        d = h.trigger_gift()
        cmds = h.engine.on_switch_result(switch_cmd(d["commands"]).step_id, True, h.now)
        h.advance(4.01)
        cmds = h.engine.on_tick(self_now(h))  # enter 完成 → main
        assert cmds[0].segment == "A_跳舞"
        cmds = h.engine.on_switch_result(cmds[0].step_id, True, h.now)
        h.advance(30.01)
        cmds = h.engine.on_tick(self_now(h))  # main 完成 → exit
        assert cmds[0].segment == "A_离场"
        assert h.engine.seq["main_done"] is True
        # 同键再触发（处 exit 步）→ 重排完整三步（WP-9）
        d = h.trigger_gift()
        assert d["accepted"] is True and h.engine.counters["girl_A"] == 2
        assert [s["name"] for s in h.engine.seq["pending_requeue"]] == ["enter", "main", "exit"]
        # 当前 exit 播完 → 重排 enter（不重复 exit）
        cmds = h.engine.on_switch_result(h.engine.seq["steps"][h.engine.seq["idx"]]["step_id"], True, h.now)
        h.engine.on_switch_executed(h.engine.seq["steps"][h.engine.seq["idx"]]["step_id"], h.now)
        h.advance(4.01)
        cmds = h.engine.on_tick(self_now(h))
        assert switch_cmd(cmds).segment == "A_入场"

    def test_condition3_interrupt_replaces_queue_and_resets_counter(self):
        # 2026-11-24 Gap A 批次：girl_A 主线改 immediate（无无缝保护）——
        # segment_end 主线的延迟抢占语义归 test_choreo_t12_segment_end_preempt 专测
        rules = [make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                    "main": {"segment": "A_跳舞", "switch_at": "immediate",
                                             "duration_s": 30},
                                    "exit": {"segment": "A_离场", "duration_s": 4}}),
                 make_rule(rule_id="girl_B", match="玫瑰",
                           sequence={"enter": {"segment": "B_入场", "duration_s": 4},
                                     "main": {"segment": "B_跳舞", "duration_s": 30},
                                     "exit": {"segment": "B_离场", "duration_s": 4}})]
        h = EngineHarness(rules=rules)
        h.trigger_gift()
        h.engine.counters["girl_A"] = 5  # 旧键已有计数
        h.advance(6)  # 出 hold 窗口
        d = h.engine.decide_trigger("gift", "玫瑰", gift_data("玫瑰"))
        assert d["accepted"] is True
        assert h.engine.counters["girl_A"] == 0     # 他键触发清零（D-4）
        assert h.engine.counters["girl_B"] == 1
        # 队列 = [旧 exit, 新 enter, 新 main, 新 exit]（用户示例3：A 离场→C 入场）
        names = [s["name"] for s in h.engine.seq["steps"]]
        assert names == ["exit", "enter", "main", "exit"]
        assert h.engine.seq["steps"][0]["segment"] == "A_离场"

    def test_condition3_exit_displayed_not_reinserted(self):
        rules = [make_rule(),
                 make_rule(rule_id="girl_B", match="玫瑰",
                           sequence={"enter": {"segment": "B_入场", "duration_s": 4},
                                     "main": {"segment": "B_跳舞", "duration_s": 30},
                                     "exit": {"segment": "B_离场", "duration_s": 4}})]
        h = EngineHarness(rules=rules)
        h.trigger_gift()
        cmds = h.engine.on_switch_result(h.engine.seq["steps"][0]["step_id"], True, h.now)
        h.advance(4.01)
        cmds = h.engine.on_tick(self_now(h))
        cmds = h.engine.on_switch_result(cmds[0].step_id, True, h.now)
        h.advance(30.01)
        cmds = h.engine.on_tick(self_now(h))
        assert cmds[0].segment == "A_离场" and h.engine.seq["exit_started"] is True
        h.advance(6)
        h.engine.decide_trigger("gift", "玫瑰", gift_data("玫瑰"))
        names = [s["name"] for s in h.engine.seq["steps"]]
        assert names == ["enter", "main", "exit"]  # 旧 exit 已显示：不重插（CP-3）

    def test_hold_window_ignores_other_key(self):
        # R-ceo5/终门 uc2a 退役（2026-10-27 批次）：保护窗移除=他键触发立即打断
        # （旧断言「hold 内忽略」随参数退役；R-dsg7 文案+模拟连打验收对冲）。
        # 2026-11-24 Gap A 批次：girl_A 主线改 immediate——segment_end 主线的
        # 延迟抢占语义归 test_choreo_t12_segment_end_preempt 专测
        rules = [make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                    "main": {"segment": "A_跳舞", "switch_at": "immediate",
                                             "duration_s": 30},
                                    "exit": {"segment": "A_离场", "duration_s": 4}}),
                 make_rule(rule_id="girl_B", match="玫瑰",
                           sequence={"enter": {"segment": "B_入场", "duration_s": 4},
                                     "main": {"segment": "B_跳舞", "duration_s": 30},
                                     "exit": {"segment": "B_离场", "duration_s": 4}})]
        h = EngineHarness(rules=rules, min_sequence_hold_s=5)
        h.trigger_gift()
        d = h.engine.decide_trigger("gift", "玫瑰", gift_data("玫瑰"))
        assert d["accepted"] is True  # 立即打断（无保护窗）
        assert h.engine.counters.get("girl_B", 0) == 1
        assert h.engine.seq["rule_id"] == "girl_B"  # 新序列接管

    def test_throttle_ignored_not_counted(self):
        # R-ceo5/终门 P6 退役（2026-10-27 批次）：引擎级节流移除（弹幕层去重
        # ac90fe60 承担）——同键重入走条件2 计数+重排（触发次数轮换语义）
        h = EngineHarness(min_retrigger_s=2)
        h.trigger_gift()
        h.engine.state = "default"
        h.engine.seq = None
        d = h.trigger_gift()  # 2s 内再触发：不再节流，正常接受计数
        assert d["accepted"] is True
        assert h.engine.counters["girl_A"] == 2

    def test_min_price_gate(self):
        assert EngineHarness().trigger_gift(price=0)["accepted"] is True
        h2 = EngineHarness(rules=[make_rule(min_price=10)])
        assert h2.trigger_gift(price=1)["accepted"] is False

    def test_keyword_rule_normalized_match(self):
        rules = [make_rule(rule_id="kw_rule", trigger_type="keyword", match="介绍一下")]
        h = EngineHarness(rules=rules)
        d = h.engine.decide_trigger("keyword", "ＩＮＴＲＯ 介绍一下吧", {})
        assert d["accepted"] is True  # 全角+大小写规范化后子串命中（CL-3）

    def test_song_rule_empty_match_hits_any(self):
        rules = [make_rule(rule_id="song_rule", trigger_type="song", match="")]
        h = EngineHarness(rules=rules)
        assert h.engine.decide_trigger("song", "任意歌名", {})["accepted"] is True


def self_now(h):
    """on_tick 的显式 now（测试可读性别名）。"""
    return h.now


# ---------- 引擎：完成判定与看门狗 ----------

class TestCompletionPredicate:
    def test_none_step_deadline_from_switch_accepted(self):
        # CL-1：计时起点 = 切换被 RealFace 接受时刻
        h = EngineHarness()
        d = h.trigger_gift()
        cmds = h.engine.on_switch_result(switch_cmd(d["commands"]).step_id, True, h.now)
        assert cmds == []
        h.advance(3.99)
        assert h.engine.on_tick(h.now) == []  # 界前不推进
        h.advance(0.02)
        cmds = h.engine.on_tick(h.now)
        assert isinstance(cmds[0], SwitchSegment) and cmds[0].segment == "A_跳舞"

    def test_timeout_watchdog_audio_step_degrades(self):
        # F1：audio 步完成回调丢失 → duration_s 上限强制推进 + 降级计数
        rules = [make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                     "main": {"segment": "A_跳舞", "duration_s": 10,
                                              "audio": {"mode": "file", "path": "music/a.mp3"}},
                                     "exit": {"segment": "A_离场", "duration_s": 4}})]
        h = EngineHarness(rules=rules)
        d = h.trigger_gift()
        h.engine.on_switch_result(switch_cmd(d["commands"]).step_id, True, h.now)
        h.advance(4.01)
        main_cmd = h.engine.on_tick(h.now)[0]
        h.engine.on_switch_result(main_cmd.step_id, True, h.now)
        h.engine.on_audio_enqueued(main_cmd.step_id, "song", "music/a.mp3", True, h.now)
        h.advance(10.01)
        cmds = h.engine.on_tick(h.now)  # 超时兜底（回调未到）
        assert isinstance(cmds[0], SwitchSegment) and cmds[0].segment == "A_离场"
        assert h.engine.degrade_total == 1  # 降级计数（F1）

    def test_audio_complete_matching_correlates(self):
        # CL-2：(type,content) 关联 + 晚于入队时间；他链路同 content 不误触
        rules = [make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                     "main": {"segment": "A_跳舞", "duration_s": 60,
                                              "audio": {"mode": "file", "path": "music/a.mp3"}},
                                     "exit": {"segment": "A_离场", "duration_s": 4}})]
        h = EngineHarness(rules=rules)
        d = h.trigger_gift()
        h.engine.on_switch_result(switch_cmd(d["commands"]).step_id, True, h.now)
        h.advance(4.01)
        main_cmd = h.engine.on_tick(h.now)[0]
        h.engine.on_switch_result(main_cmd.step_id, True, h.now)
        h.engine.on_audio_enqueued(main_cmd.step_id, "song", "music/a.mp3", True, h.now)
        # 早于入队时间的回调 → 忽略（时间窗）
        assert h.engine.on_audio_complete("song", "music/a.mp3", h.now - 1) == []
        # 他 content → 忽略
        assert h.engine.on_audio_complete("song", "music/other.mp3", h.now + 5) == []
        # 正常完成回调 → 步完成（不降级）
        cmds = h.engine.on_audio_complete("song", "music/a.mp3", h.now + 1)
        assert isinstance(cmds[0], SwitchSegment) and cmds[0].segment == "A_离场"
        assert h.engine.degrade_total == 0

    def test_switch_failure_degrades_and_advances(self):
        h = EngineHarness()
        d = h.trigger_gift()
        cmds = h.engine.on_switch_result(switch_cmd(d["commands"]).step_id, False, h.now)
        assert isinstance(cmds[0], SwitchSegment) and cmds[0].segment == "A_跳舞"
        assert h.engine.degrade_total == 1

    def test_condition1_restore_default_and_counter_retained(self):
        h = EngineHarness()
        restore = h.run_full_sequence()
        restores = [c for c in restore if isinstance(c, RestoreDefault)]
        assert restores and restores[0].sequence == ["1", "55"]  # rotate 原序
        assert h.engine.state == "default"
        assert h.engine.counters["girl_A"] == 1  # 切回默认不清零（D-4）

    def test_random_mode_pool_valid(self):
        h = EngineHarness(default_mode="random")
        p1, l1 = h.engine._default_pool()
        p2, l2 = h.engine._default_pool()
        assert sorted(p1) == ["1", "55"] and sorted(p2) == ["1", "55"]
        assert l1 == "forward" and l2 == "forward"  # random=顺序循环（每次打乱）

    def test_single_mode_pingpong_pool(self):
        """单段模式（2026-10-27 动作编排完善批次）：循环段=指定片段（空=列表首），
        loop=pingpong 首尾循环。"""
        h = EngineHarness(default_mode="single")
        pool, loop = h.engine._default_pool()
        assert pool == ["1"] and loop == "pingpong"
        h2 = EngineHarness(default_mode="single", default_single_segment="55")
        pool2, loop2 = h2.engine._default_pool()
        assert pool2 == ["55"] and loop2 == "pingpong"

    def test_restore_retry_then_exhaust(self):
        h = EngineHarness()
        cmds = h.engine.on_restore_result(False, h.now)
        assert len(cmds) == 1 and isinstance(cmds[0], RestoreDefault)  # 重试 1
        assert h.engine.on_restore_result(False, h.now)  # 重试 2
        assert h.engine.on_restore_result(False, h.now)  # 重试 3
        assert h.engine.on_restore_result(False, h.now) == []  # 耗尽：CRITICAL 日志
        assert h.engine._restore_attempts == 0

    def test_tier_selection_and_overflow(self):
        """计次进档（2026-10-27 用户裁决：「从第 N 次起」下界语义）。

        档位一 3 次/档位二 6 次/档位三 9 次 → 第 1~2 次基础档、第 3~5 次档一
        （happy 无覆盖=基础素材）、第 6~8 次档二、第 9 次起档三。
        """
        tiers = [{"min_count": 3, "mood": "happy"},
                 {"min_count": 6, "mood": "angry", "segment_overrides": {"enter": "A_生气入场"}},
                 {"min_count": 9, "mood": "breakdown", "segment_overrides": {"main": "A_崩溃跳舞"}}]
        h = EngineHarness(rules=[make_rule(emotion_tiers=tiers)])
        h.trigger_gift()
        assert h.engine.seq["steps"][0]["segment"] == "A_入场"  # 第1次：未达档一（3）→ 基础素材
        # 跨档触发：置频次栈 5 个窗口内事件 → 本次第 6 次 → angry 档（从第 6 次
        # 起）。A1（2026-11-27 档位与打断解耦）：档位改吃 tier_events 滑动窗口
        # 频次——counters 仅剩画面上下文语义（D-4 清零），不再驱动档位。
        h.engine.state = "default"
        h.engine.seq = None
        h.engine.key_last["girl_A"] = h.now - 10
        h.engine.counters["girl_A"] = 5
        h.engine.tier_events["girl_A"] = [h.now - i for i in range(5, 0, -1)]
        h.engine.decide_trigger("gift", "小心心", gift_data())
        assert h.engine.seq["steps"][0]["segment"] == "A_生气入场"
        # 超档（频次 100 → 第 100 次）：末档兜底（从第 9 次起恒档三）
        h.engine.state = "default"
        h.engine.seq = None
        h.engine.key_last["girl_A"] = h.now - 10
        h.engine.counters["girl_A"] = 99
        h.engine.tier_events["girl_A"] = [h.now - 1.0] * 100
        h.engine.decide_trigger("gift", "小心心", gift_data())
        assert h.engine.seq["steps"][1]["segment"] == "A_崩溃跳舞"
        assert h.engine.seq["tier_mood"] == "breakdown"

    def test_tier_user_example_bounds(self):
        """用户示例（2026-10-27）：档位 1次/4次/7次 → 第 1~3 次档一、第 4~6 次
        档二、第 7 次起档三（select_tier 纯函数直测）。"""
        rule = make_rule(emotion_tiers=[{"min_count": 1, "mood": "t1"},
                                        {"min_count": 4, "mood": "t2"},
                                        {"min_count": 7, "mood": "t3"}])
        cfg = load_choreography_config(make_cfg(rules=[rule]))
        r = cfg.rules[0]
        assert [select_tier(r, c).mood for c in (1, 2, 3)] == ["t1", "t1", "t1"]
        assert [select_tier(r, c).mood for c in (4, 5, 6)] == ["t2", "t2", "t2"]
        assert all(select_tier(r, c).mood == "t3" for c in (7, 8, 99))

    def test_legacy_max_count_migration(self):
        """存量 max_count（上界）load 迁移：首档 min=1、后续档 min=前档 max+1
        （上界 [3,6] → 下界 [1,4]，覆盖次数语义等价）。"""
        rule = make_rule(emotion_tiers=[{"max_count": 3, "mood": "happy"},
                                        {"max_count": 6, "mood": "angry"}])
        cfg = load_choreography_config(make_cfg(rules=[rule]))
        t1, t2 = cfg.rules[0].tiers
        assert (t1.min_count, t2.min_count) == (1, 4)

    def test_overrides_cover_main(self):
        tiers = [{"min_count": 1, "mood": "breakdown", "segment_overrides": {"main": "A_崩溃跳舞"}}]
        h = EngineHarness(rules=[make_rule(emotion_tiers=tiers)])
        h.trigger_gift()
        assert h.engine.seq["steps"][1]["segment"] == "A_崩溃跳舞"
        assert h.engine.seq["steps"][0]["segment"] == "A_入场"  # 未覆盖步不变（min_count=1 首次即进档）

    def test_no_tiers_default_single_tier(self):
        h = EngineHarness()  # emotion_tiers 缺省=单档恒用基础素材（WP-10）
        h.trigger_gift()
        assert h.engine.seq["tier_mood"] == ""

    def test_queue_interrupt_defers_then_dequeues(self):
        """queue 打断模式（2026-10-27 批次：优先级排序联动）——低权重触发排队：
        序列执行中触发 queue 规则 → 不打断、入队；当前序列 exit 完成 → 自动
        出队重放（decide_trigger 正常路径启动新序列）。"""
        queued_rule = make_rule(rule_id="song_q", match="", trigger_type="song",
                                sequence={"main": {"segment": "B_跳舞", "duration_s": 8}})
        queued_rule["interrupt"] = "queue"
        h = EngineHarness(rules=[make_rule(), queued_rule])
        h.trigger_gift()  # girl_A 序列执行中
        res = h.engine.decide_trigger("song", "", {"user": "u1"})
        assert res["reason"] == "queued" and res["accepted"] is False
        assert [p["rule_id"] for p in h.engine.pending_queue] == ["song_q"]
        assert h.engine.state == "sequence"  # 未打断
        # 走完 enter→main→exit 完成链（deadline 完成路径）→ 回默认 + 出队重放
        h.engine.seq["current_deadline"] = h.now - 1  # enter 超时降级推进
        h.engine.on_tick(h.now)
        h.engine.seq["current_deadline"] = h.now - 1  # main
        h.engine.on_tick(h.now)
        h.engine.seq["current_deadline"] = h.now - 1  # exit → 回默认+出队
        h.engine.on_tick(h.now)
        assert h.engine.state == "sequence"
        assert h.engine.seq["rule_id"] == "song_q"
        assert h.engine.pending_queue == []

    def test_queue_fifo_multiple_slots(self):
        """多槽 FIFO（2026-10-28 G3）：多规则密集触发依次保留，先到先出。"""
        q = make_rule(rule_id="q", match="", trigger_type="song",
                      sequence={"main": {"segment": "B_跳舞", "duration_s": 5}})
        q["interrupt"] = "queue"
        h = EngineHarness(rules=[make_rule(), q])
        h.trigger_gift()
        h.engine.decide_trigger("song", "", {"user": "u1"})
        h.engine.decide_trigger("song", "", {"user": "u2"})
        assert [p["data"]["user"] for p in h.engine.pending_queue] == ["u1", "u2"]
        assert h.engine.get_state()["pending_depth"] == 2

    def test_queue_overflow_evicts_lowest(self):
        """多槽上限（G3+O2 消费批次）：满额挤最低优；新触发权重不高于最低优则舍弃。
        T3/d10（2026-11-05）：编排表 keyword=10 < song=20（原 song 10/keyword 20
        方向对调——低权 keyword 填满队列，高权 song 触发挤最低优）。"""
        q = make_rule(rule_id="q", match="魔法词", trigger_type="keyword",
                      sequence={"main": {"segment": "B_跳舞", "duration_s": 5}})
        q["interrupt"] = "queue"
        s = make_rule(rule_id="s", match="", trigger_type="song",
                      sequence={"main": {"segment": "B_跳舞", "duration_s": 5}})
        s["interrupt"] = "queue"
        h = EngineHarness(rules=[make_rule(), q, s],
                          priority_mapping={"song": 10, "comment": 20, "gift": 30})
        h.trigger_gift()
        for i in range(ChoreoEngine.PENDING_QUEUE_MAX):
            h.engine.decide_trigger("keyword", "魔法词", {"user": f"u{i}"})
        assert [p["data"]["user"] for p in h.engine.pending_queue] == \
            [f"u{i}" for i in range(ChoreoEngine.PENDING_QUEUE_MAX)]
        # 同权重再触发：不高于最低优 → 舍弃（对齐音频队列规则4）
        res = h.engine.decide_trigger("keyword", "魔法词", {"user": "ulow"})
        assert res["reason"] == "queued_full"
        assert [p["data"]["user"] for p in h.engine.pending_queue] == \
            [f"u{i}" for i in range(ChoreoEngine.PENDING_QUEUE_MAX)]
        # 更高权重触发：挤掉最低优组最旧条目 u0，新条目插队首
        h.engine.decide_trigger("song", "", {"user": "uHigh"})
        assert [p["data"].get("user") for p in h.engine.pending_queue] == \
            ["uHigh"] + [f"u{i}" for i in range(1, ChoreoEngine.PENDING_QUEUE_MAX)]

    def test_queue_mode_default_state_starts_directly(self):
        """DEFAULT 态 queue 规则照常直接启动（排队仅作用于序列执行中）。"""
        q = make_rule(rule_id="q", match="", trigger_type="song",
                      sequence={"main": {"segment": "B_跳舞", "duration_s": 5}})
        q["interrupt"] = "queue"
        h = EngineHarness(rules=[q])
        res = h.engine.decide_trigger("song", "", {"user": "u1"})
        assert res["reason"] == "accepted" and h.engine.seq["rule_id"] == "q"


# ---------- 就绪校验与初始化 ----------

class TestReadiness:
    def test_gap_report_disables_rules_with_missing_segments(self):
        # F2：段名校验升格资产清单缺口报告
        rules = [make_rule(),
                 make_rule(rule_id="missing_rule", match="玫瑰",
                           sequence={"enter": {"segment": "不存在_入场", "duration_s": 4},
                                     "main": {"segment": "不存在_跳舞", "duration_s": 5},
                                     "exit": {"segment": "不存在_离场", "duration_s": 4}})]
        h = EngineHarness(rules=rules, ready=False)
        result = h.engine.on_realface_ready(AVAILABLE)
        assert result["enabled_rules"] == ["girl_A"]
        assert ("missing_rule", ["不存在_入场", "不存在_离场", "不存在_跳舞"]) in result["disabled_rules"]
        assert [r.rule_id for r in h.engine.enabled_rules] == ["girl_A"]  # 缺失规则 disabled

    def test_default_init_commands(self):
        h = EngineHarness()
        h.engine.on_realface_ready(AVAILABLE)
        cmds = h.engine.default_init_commands()
        assert any(isinstance(c, RestoreDefault) and c.sequence == ["1", "55"] for c in cmds)

    def test_default_init_zero_when_disabled(self):
        cfg = load_choreography_config(make_cfg(enable=False))
        eng = ChoreoEngine(cfg)
        eng.on_realface_ready(AVAILABLE)
        assert eng.default_init_commands() == []  # enable=false 零动作（权属线 CP-5）

    def test_default_pool_prunes_missing(self):
        h = EngineHarness(default_segments=["1", "幽灵段"])
        h.engine.on_realface_ready(AVAILABLE)
        assert h.engine.cfg.default_segments == ["1"]

    def test_validate_rule_segments_direct(self):
        rules = load_choreography_config(make_cfg(rules=[make_rule()])).rules
        result = validate_rule_segments(rules, {"A_入场", "A_跳舞"})  # exit 缺失
        assert result["enabled_rules"] == []
        assert result["disabled_rules"][0][1] == ["A_离场"]


# ---------- 门面与接线 ----------

class TestChoreographerFacade:
    def _facade(self, rules=None, **over):
        """门面测试台：worker 停在就绪探测（get_status 返回空），事件同步驱动。

        可变时钟：deadline 完成靠显式 tick（tick_to）驱动，无 sleep 无 flake。
        """
        self.clock = [1000.0]
        client = MagicMock()
        client.switch_segment.return_value = {"ok": True}
        client.schedule.return_value = {"ok": True}
        client.get_status.return_value = {}  # 永不就绪 → worker 停在探测循环，不消费队列
        ch = ActionChoreographer(make_cfg(rules=rules, **over), client,
                                 audio_enqueue=MagicMock(),
                                 thanks_generate=MagicMock(return_value=None),
                                 clock=lambda: self.clock[0])
        ch.engine.on_realface_ready(AVAILABLE)
        return ch, client

    def tick_to(self, ch, dt):
        """推进可变时钟并驱动 tick + 排空队列（完成判定全链）。"""
        self.clock[0] += dt
        ch._handle_event(("tick",))
        self._drain(ch)

    def _drain(self, ch):
        """同步驱动：排空队列（命令对象→执行，结果事件→引擎；链式直到排空）。"""
        for _ in range(200):
            try:
                item = ch._events.get_nowait()
            except Exception:
                break
            if isinstance(item, (SwitchSegment, TtsThanks, EnqueueFile, RestoreDefault, LogCmd)):
                ch._execute([item])
            else:
                ch._handle_event(item)

    def test_disabled_zero_behavior(self):
        ch, client = self._facade(enable=False)
        assert ch.on_gift(gift_data()) is False
        assert ch.engine.decide_trigger("gift", "小心心", gift_data())["accepted"] is False
        assert client.switch_segment.call_count == 0  # 关闭=全链零行为（总开关义务）

    def test_avatar_aux_flags_three_way_linkage(self):
        """数字人三路热开关联动（2026-10-27 动作编排完善批次，用户裁决）。

        不需口型（画外音步）→ lip/repair/gaze 全 off；需口型（lip_flag=True
        步）→ lip=on + repair/gaze 恢复 webui 配置初值。409（capable=false）
        降级 debug 不阻塞。
        """
        ch, client = self._facade()
        # 画外音方向（need_on=False）：三开关全 off
        ch._apply_lip_linkage(False, "t1")
        client.set_lip_params.assert_called_with("off")
        client.set_repair_params.assert_called_with("off")
        client.set_gaze_params.assert_called_with("off")
        # 需口型方向（need_on=True）：lip=on，repair/gaze 恢复配置初值
        client.set_lip_params.return_value = {"ok": True}
        client.set_repair_params.return_value = {"ok": True}
        client.set_gaze_params.return_value = {"ok": True}
        client.get_status.return_value = {"lip_mode": "on"}
        ch._config = _DottedNode({"realface_realtime": {"face_repair": "adaptive",
                                                      "gaze_correction": "on"}})
        ch._apply_lip_linkage(True, "t2")
        client.set_lip_params.assert_called_with("on")
        client.set_repair_params.assert_called_with("adaptive")
        client.set_gaze_params.assert_called_with("on")
        # 去抖：同值重复调用不再下发
        calls_before = client.set_repair_params.call_count
        ch._apply_lip_linkage(True, "t3")
        assert client.set_repair_params.call_count == calls_before
        # 409（未构造）降级：不抛异常、缓存不置位
        client.set_gaze_params.return_value = {"ok": False, "status": 409}
        ch._gaze_mode_cache = None
        ch._apply_lip_linkage(False, "t4")  # off 方向 409 → debug，无异常
        assert ch._gaze_mode_cache is None

    def test_on_gift_full_loop_switch_called(self):
        ch, client = self._facade()
        assert ch.on_gift(gift_data()) is False  # none 音轨：不接管答谢
        self._drain(ch)
        assert client.switch_segment.call_count == 1
        assert client.switch_segment.call_args[0][0] == "A_入场"

    def test_on_gift_tts_takeover_and_native_reuse(self):
        rules = [make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                     "main": {"segment": "A_跳舞", "duration_s": 30,
                                              "audio": {"mode": "tts"}},
                                     "exit": {"segment": "A_离场", "duration_s": 4}})]
        ch, client = self._facade(rules=rules)
        assert ch.on_gift(gift_data()) is True  # 接管：gift_handle 跳过原生答谢
        self._drain(ch)  # enter 切段
        assert client.switch_segment.call_count == 1
        self.tick_to(ch, 4.01)  # enter 完成 → main 切段 → tts 指令（经注入引用复用原生链，WP-3/WP-4）
        # 生成失败（桩返回 None）→ main 立即完成 → exit 也切：共 3 次
        assert client.switch_segment.call_count == 3
        assert ch._thanks_generate.call_count == 1
        assert ch._thanks_generate.call_args[0][0] == "gift"

    def test_file_enqueue_via_song_channel(self):
        rules = [make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                     "main": {"segment": "A_跳舞", "duration_s": 60,
                                              "audio": {"mode": "file", "path": "music/a.mp3"}},
                                     "exit": {"segment": "A_离场", "duration_s": 4}})]
        ch, client = self._facade(rules=rules)
        ch.on_gift(gift_data())
        self._drain(ch)
        assert client.switch_segment.call_count == 1  # enter 已切
        self.tick_to(ch, 4.01)  # enter 完成 → main 切段 + file 入队
        ch._audio_enqueue.assert_called_once_with(
            {"type": "song", "content": "music/a.mp3",
             "choreo_step_id": "girl_A:main#1",
             "priority_override": CHOREO_AUDIO_PRIORITY})
        assert client.switch_segment.call_count == 2  # main 等待完成回调，不推进
        # 完成回调（playback 路径）→ main 完成 → exit 切换
        ch.on_audio_complete("song", "music/a.mp3")
        self._drain(ch)
        assert client.switch_segment.call_count == 3

    def test_worker_loop_body_guard_survives_exception(self):
        # S1-1：循环体异常记日志继续（线程死亡=永久静默的防护）
        client = MagicMock()
        client.get_status.return_value = {"available_segments": sorted(AVAILABLE)}
        client.switch_segment.return_value = {"ok": True}
        client.schedule.return_value = {"ok": True}
        ch = ActionChoreographer(make_cfg(), client, audio_enqueue=MagicMock(),
                                 thanks_generate=MagicMock(return_value=None),
                                 clock=lambda: 1000.0)
        assert ch._worker is not None and ch._worker.is_alive()
        ch._events.put(("audio_complete",))  # 缺字段 → 解包异常 → 循环体防护
        ch.shutdown()
        ch._worker.join(timeout=5)
        assert not ch._worker.is_alive()  # 防护未吞掉 stop 标志，正常退出

    def test_concurrent_triggers_serialized(self):
        # 并发触发经 RLock 串行化，状态机无竞态（义务 D-1 并发串行化断言）
        rules = [make_rule(),
                 make_rule(rule_id="girl_B", match="玫瑰",
                           sequence={"enter": {"segment": "B_入场", "duration_s": 4},
                                     "main": {"segment": "B_跳舞", "duration_s": 30},
                                     "exit": {"segment": "B_离场", "duration_s": 4}})]
        ch, client = self._facade(rules=rules)
        threads = [threading.Thread(target=ch.on_gift, args=(gift_data(n),))
                   for n in ("小心心", "玫瑰", "小心心", "玫瑰")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self._drain(ch)  # 判定线程投递的命令全部执行
        state = ch.engine.get_state()
        assert state["state"] in ("sequence", "default")
        assert client.switch_segment.call_count >= 1
        # 计数器守恒：全部触发会计入某键或被忽略，无负数/无丢失崩溃
        assert all(v >= 0 for v in state["counters"].values())


class TestClientSchedule:
    def test_schedule_method_posts(self):
        from utils.realface_realtime.realface_client import RealFaceClient
        client = RealFaceClient({"api_ip_port": "http://127.0.0.1:8000"})
        with patch("requests.post") as post:
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"ok": True}
            post.return_value = resp
            assert client.schedule(["1", "55"], align=True) == {"ok": True}
            _, kwargs = post.call_args
            assert kwargs["json"] == {"sequence": ["1", "55"], "align": True,
                                      "loop": "forward"}

    def test_schedule_pingpong_loop(self):
        """单段默认画面（2026-10-27 动作编排完善批次）：loop=pingpong 透传 /segment/schedule。"""
        from utils.realface_realtime.realface_client import RealFaceClient
        client = RealFaceClient({"api_ip_port": "http://127.0.0.1:8000"})
        with patch("requests.post") as post:
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"ok": True}
            post.return_value = resp
            client.schedule(["1"], align=True, loop="pingpong")
            _, kwargs = post.call_args
            assert kwargs["json"] == {"sequence": ["1"], "align": True,
                                      "loop": "pingpong"}

    def test_schedule_degrades_on_error(self):
        from utils.realface_realtime.realface_client import RealFaceClient
        client = RealFaceClient({"api_ip_port": "http://127.0.0.1:8000"})
        with patch("requests.post", side_effect=ConnectionError("down")):
            assert client.schedule(["1"], align=True).get("ok") is False  # 降级不抛


class TestBuiltinCompletionForward:
    """G1（2026-10-28 消费回传补齐）：builtin 播放器完成回调→编排转发注册点守卫。

    A3 死链清理时移除了 audio_core 的完成回调注册，外放/助播（SystemPlay）
    场景编排步推进退化为 F1 看门狗 60s 超时兜底；本次在 audio_core 重新注册
    （_fire_completion 载荷携带 item_type/item_content，转发 on_audio_complete
    匹配 inflight，CL-2）。镜像断言防再退役（沿 TestChoreoTopology 惯例）。
    """

    def test_audio_core_registers_completion_forward(self):
        import inspect
        from utils.audio import audio_core
        src = inspect.getsource(audio_core)
        assert "set_completion_callback(_choreo_completion_cb)" in src, \
            "audio_core 必须注册 builtin 完成回调（G1 消费回传，A3 后重新注册）"
        assert "get_choreographer" in src, \
            "完成回调必须转发编排 on_audio_complete（外放/助播真实消费驱动）"
        assert "item_type" in src and "item_content" in src, \
            "转发必须取载荷 item_type/item_content"

    def test_completion_payload_carries_step_id(self):
        import inspect
        from utils.audio import builtin_play_center
        src = inspect.getsource(builtin_play_center)
        assert "item_step_id" in src, \
            "builtin 完成回调载荷必须携带 item_step_id（O6 实例序号精确匹配）"


# ---------- 消费批次 O1/O3/O6（2026-10-28 权重联动 + 实例匹配） ----------

class TestPriorityLinkage:
    """O1/O3：编排排队位次与 standard 打断接入 filter.priority_mapping 权重。"""

    def test_queue_priority_order(self):
        # 序列执行中：先排低权 keyword（d10 表=10），再排高权 song（20）→ 高权插队首
        # （T3/d10：编排面权重源=独立仲裁表，keyword 10 < song 20——与 legacy
        # 映射 keyword→comment=20 方向相反）
        rule_low = make_rule(rule_id="rB", match="魔法词", trigger_type="keyword",
                             sequence={"main": {"segment": "B_跳舞", "duration_s": 5}})
        rule_high = make_rule(rule_id="rA", match="", trigger_type="song",
                              sequence={"main": {"segment": "B_跳舞", "duration_s": 5}})
        rule_low["interrupt"] = rule_high["interrupt"] = "queue"
        h = EngineHarness(rules=[make_rule(), rule_low, rule_high],
                          priority_mapping={"gift": 30, "song": 10, "comment": 20})
        h.trigger_gift()
        d1 = h.engine.decide_trigger("keyword", "魔法词", {"user": "u1"})
        d2 = h.engine.decide_trigger("song", "", {"user": "u2"})
        assert d1["reason"] == "queued" and d2["reason"] == "queued"
        assert [e["priority"] for e in h.engine.pending_queue] == [20, 10]
        assert [e["rule_id"] for e in h.engine.pending_queue] == ["rA", "rB"]
        # 同权重保持 FIFO（keyword 组尾追加）
        h.engine.decide_trigger("keyword", "魔法词", {"user": "u3"})
        assert [e["rule_id"] for e in h.engine.pending_queue] == ["rA", "rB", "rB"]

    def test_standard_interrupt_weight_gate(self):
        # O3：低权 standard 触发不得打断高权序列（改排队）；同权保持抢占。
        # 权重按 d10 编排仲裁表（T3/d10）——活动序列 song(20)，低权 keyword(10)
        # 让位排队，同权 song(20) 保持抢占。
        # 2026-11-24 Gap A 批次：主线均改 immediate（无无缝保护），本测专注 O3 权重语义
        act_s = make_rule(rule_id="act_s", match="歌一", trigger_type="song",
                          sequence={"main": {"segment": "B_跳舞", "switch_at": "immediate",
                                             "duration_s": 5}})
        low_k = make_rule(rule_id="low_k", match="低权词", trigger_type="keyword",
                          sequence={"main": {"segment": "B_跳舞", "duration_s": 5}})
        eq_s = make_rule(rule_id="eq_s", match="歌二", trigger_type="song",
                         sequence={"main": {"segment": "B_跳舞", "switch_at": "immediate",
                                            "duration_s": 5}})
        h = EngineHarness(rules=[act_s, low_k, eq_s],
                          priority_mapping={"gift": 30, "song": 10, "comment": 20})
        d = h.engine.decide_trigger("song", "歌一", {})
        assert d["reason"] == "accepted" and h.engine.seq["rule_id"] == "act_s"
        res = h.engine.decide_trigger("keyword", "低权词", {})
        assert res["reason"] == "queued"
        assert h.engine.seq["rule_id"] == "act_s"  # 序列未被打断
        # 同权重 standard 触发仍抢占（既有语义保持）
        res2 = h.engine.decide_trigger("song", "歌二", {})
        assert res2["reason"] == "interrupted"
        assert h.engine.seq["rule_id"] == "eq_s"


class TestCompletionStepIdMatching:
    """O6：完成回调按 choreo_step_id 实例序号精确匹配；未携带时退回 (type,content)。"""

    def _tts_inflight(self, h):
        """推进到 main tts 步并注册 inflight（编排音轨入队等价物）。

        时序：切换接受→enter 计时→on_tick 完成 enter 返回 main 切段→
        切换接受后 tts 指令才发出（义务：音频在切换被接受后入队）。"""
        d = h.trigger_gift()
        h.engine.on_switch_result(switch_cmd(d["commands"]).step_id, True, h.now)
        h.advance(4.02)
        cmds = h.engine.on_tick(h.now)
        tts_cmds = h.engine.on_switch_result(switch_cmd(cmds).step_id, True, h.now)
        tts = next(c for c in tts_cmds if isinstance(c, TtsThanks))
        h.engine.on_audio_enqueued(tts.step_id, "gift", "谢谢", True, h.now)
        return tts

    def _harness(self):
        """gift 规则 main tts 步 + exit 步（main 完成回调后返回 exit 切段命令）。"""
        gift = make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                   "main": {"segment": "A_跳舞", "duration_s": 30,
                                            "audio": {"mode": "tts"}},
                                   "exit": {"segment": "A_离场", "duration_s": 3}})
        return EngineHarness(rules=[gift])

    def test_wrong_step_id_ignored(self):
        h = self._harness()
        tts = self._tts_inflight(h)
        # 同内容旧实例完成回调（stale step_id）→ 不推进（O6 根修的错配场景）
        assert h.engine.on_audio_complete("gift", "谢谢", h.now,
                                          step_id="girl_A:main#0") == []
        # 当前实例完成 → 推进（exit 切换命令）
        out = h.engine.on_audio_complete("gift", "谢谢", h.now, step_id=tts.step_id)
        assert any(isinstance(c, SwitchSegment) for c in out)

    def test_legacy_content_match_fallback(self):
        h = self._harness()
        self._tts_inflight(h)
        # 未携带 step_id（未透传路径）→ 退回 (type,content)+晚于入队时间 匹配
        out = h.engine.on_audio_complete("gift", "谢谢", h.now + 1)
        assert any(isinstance(c, SwitchSegment) for c in out)

    def test_legacy_content_match_normalized(self):
        """O9（消费批次）：回退路径 content 归一化比较——下游改写（换行→句号、
        首尾空白、点缀词裁剪变短）不再误失配。"""
        h = self._harness()
        self._tts_inflight(h)
        # 改写形态1：换行替换为句号+首尾空白（synthesis_manager \n→。）
        out = h.engine.on_audio_complete("gift", " 谢谢。 ", h.now + 1)
        assert any(isinstance(c, SwitchSegment) for c in out)

    def test_empty_normalized_key_not_matched(self):
        """O9 空键守卫（P3 审查批次）：纯标点/空白内容归一化为空串不匹配——
        空串是任意字符串的子串，放行=任意空内容回调无条件误配。"""
        h = self._harness()
        self._tts_inflight(h)
        assert h.engine.on_audio_complete("gift", "。。。，、 ！", h.now + 1) == []
        assert h.engine.seq["inflight"] is not None  # 未被误推进

    def test_interrupt_cancels_old_inflight(self):
        """O8（消费批次）：standard 打断旧序列时撤销未消费 inflight（CancelAudio）。
        T3/d10（2026-11-05）：打断方向取编排仲裁表——本测以覆盖表令 keyword(30)>
        gift(10) 保持「keyword 打断 gift」场景（默认表下 gift 30>keyword 10 会改排队，
        打断方向语义见 test_standard_interrupt_weight_gate）。"""
        gift = make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                   "main": {"segment": "A_跳舞", "switch_at": "immediate",
                                            "duration_s": 30,
                                            "audio": {"mode": "tts"}},
                                   "exit": {"segment": "A_离场", "duration_s": 3}})
        kw = make_rule(rule_id="girl_B", match="抢词", trigger_type="keyword",
                       sequence={"main": {"segment": "B_跳舞", "duration_s": 5}})
        h = EngineHarness(rules=[gift, kw],
                          arbitration_weights={"gift": 10, "keyword": 30})
        self._tts_inflight(h)
        d = h.engine.decide_trigger("keyword", "抢词", {"user": "u"})
        cancels = [c for c in d["commands"] if isinstance(c, CancelAudio)]
        assert len(cancels) == 1
        assert cancels[0].step_id == "girl_A:main#1"
        # 旧音频完成回调到达：inflight 已重置 → 不推进新序列（O8 与 O6 联动）
        out = h.engine.on_audio_complete("gift", "谢谢", h.now + 1)
        assert out == []
        assert h.engine.seq["rule_id"] == "girl_B"

    def test_interrupt_before_tts_no_cancel_but_orphan_gate(self):
        """O8 收口（P3 审查批次）：打断发生在旧 TtsThanks 尚未执行完时（inflight
        为空）→ 无先行 CancelAudio；旧步骤音频入队回执迟到由 is_active_step
        门判定为孤儿（门面层撤销）。"""
        gift = make_rule(sequence={"enter": {"segment": "A_入场", "duration_s": 4},
                                   "main": {"segment": "A_跳舞", "switch_at": "immediate",
                                            "duration_s": 30,
                                            "audio": {"mode": "tts"}},
                                   "exit": {"segment": "A_离场", "duration_s": 3}})
        kw = make_rule(rule_id="girl_B", match="抢词", trigger_type="keyword",
                       sequence={"main": {"segment": "B_跳舞", "duration_s": 5}})
        h = EngineHarness(rules=[gift, kw],
                          arbitration_weights={"gift": 10, "keyword": 30})
        d = h.trigger_gift()
        h.engine.on_switch_result(switch_cmd(d["commands"]).step_id, True, h.now)
        h.advance(4.02)
        h.engine.on_tick(h.now)  # main 切段命令（未接受——TtsThanks 尚未发出）
        # 此刻打断：inflight 为空 → 不产生 CancelAudio（无可撤）
        d2 = h.engine.decide_trigger("keyword", "抢词", {"user": "u"})
        assert not [c for c in d2["commands"] if isinstance(c, CancelAudio)]
        # 旧 main 步骤已不属于新序列（is_active_step 门判定）→ 迟到回执将被门面撤销
        assert not h.engine.is_active_step("girl_A:main#1")
        assert h.engine.is_active_step(switch_cmd(d2["commands"]).step_id)

    def test_stale_orphan_audio_cancelled(self):
        """O8 收口（门面层）：非当前序列步骤的 audio_enqueued 回执 → 撤销该
        step_id 队列条目；活动步骤回执正常注册不撤。"""
        client = MagicMock()
        client.get_status.return_value = {}
        cancel = MagicMock()
        ch = ActionChoreographer(make_cfg(), client, audio_enqueue=MagicMock(),
                                 thanks_generate=MagicMock(return_value=None),
                                 audio_cancel=cancel, clock=lambda: 1000.0)
        ch.engine.on_realface_ready(AVAILABLE)
        d = ch.engine.decide_trigger("gift", "小心心", gift_data())
        active_id = switch_cmd(d["commands"]).step_id
        # 活动步骤回执：正常注册 inflight，不撤
        ch._handle_event(("audio_enqueued", active_id, "gift", "谢谢", True))
        cancel.assert_not_called()
        assert ch.engine.seq["inflight"]["step_id"] == active_id
        # 旧/孤儿步骤回执（打断滞留 TtsThanks 迟到入队）：撤销队列条目
        ch._handle_event(("audio_enqueued", "girl_A:main#999", "gift", "旧答谢", True))
        cancel.assert_called_once_with("girl_A:main#999")
        assert ch.engine.seq["inflight"]["step_id"] == active_id  # 不误注册
        ch.shutdown()

    def test_builtin_play_center_payload_contract(self):
        import inspect
        from utils.audio import builtin_play_center
        src = inspect.getsource(builtin_play_center)
        assert "def _fire_completion(self, data_json=None)" in src, \
            "_fire_completion 必须接收被播条目（载荷 item_type/item_content 来源）"
        assert '"item_type"' in src and '"item_content"' in src, \
            "完成载荷必须携带被播条目 (type,content)（CL-2 匹配键）"
