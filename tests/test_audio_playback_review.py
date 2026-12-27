# -*- coding: UTF-8 -*-
"""
音频播放审查批次测试（/autoplan main-20261022-143149 批准实施，2026-10-22）

义务覆盖（review-record.md E1-E6/R1-R8）：
- E1：队列溢出四规则（设计四示例+主叙述逐行复现）+ 有界不变量
  （2026-11-15 批次：999 单实例约束随 999 机制退役，约束格移除）
- E1/A2：变速迁移（clamp / pitch 换算公式 / 合成侧随机源边界）
- A6/R6(a)：reread type 透传（最高权重映射保持 500，签名不 TypeError）
- A10：四句一切切分（四句上限 / 无标点 60 字兜底 / 末段平衡）
- A11：门控（idle 本地音频 enable / RealFace 推送链豁免）
- A12：svc 失败不入队
- F-2/F-3/F-5：builtin 暂停-续播状态机（pause 保持/让位挂起/弃置留痕/回退折算）
- A5/F-4：优先级单源（settings 默认表无 priority_mapping + builtin provider 消费）
"""

import asyncio
import json
import threading
import time
import types

import pytest

from utils.audio.queue_manager import QueueMixin
from utils.audio.playback_manager import PlaybackMixin
from utils.audio.synthesis_manager import SynthesisMixin
from utils.audio_handle.tts_params import clamp_speed_factor, speed_to_edge_pitch, speed_to_edge_rate
from utils.common.time_mixin import TimeMixin


# ---------------------------------------------------------------------------
# 公共桩
# ---------------------------------------------------------------------------

class _FakeConfig:
    """queue/synthesis 依赖的 filter/play_audio 配置桩（键元组→值）"""

    def __init__(self, priority_mapping=None, min_start_play=3, max_len=100, extra=None):
        self._data = {
            ("filter", "priority_mapping"): priority_mapping if priority_mapping is not None else {},
            ("filter", "voice_tmp_path_queue_min_start_play"): min_start_play,
            ("filter", "voice_tmp_path_queue_max_len"): max_len,
            ("play_audio", "enable"): True,
            ("play_audio", "text_split_enable"): False,
            ("audio_random_speed", "normal", "enable"): False,
        }
        if extra:
            self._data.update(extra)

    def get(self, *keys):
        return self._data.get(keys)


class _QueueFixture(QueueMixin):
    """手工组装 QueueMixin 依赖（不拉起 Audio 全量依赖）"""

    def __init__(self, config=None):
        self.message_queue = []
        self.message_queue_lock = threading.Lock()
        self.message_queue_not_empty = threading.Condition(lock=self.message_queue_lock)
        self.voice_tmp_path_queue = []
        self.voice_tmp_path_queue_lock = threading.Lock()
        self.voice_tmp_path_queue_not_empty = threading.Condition(lock=self.voice_tmp_path_queue_lock)
        self.voice_tmp_path_queue_not_empty_flag = False
        if config is not None:
            self.config = config


def _item(w, label):
    return {"type": w, "voice_path": f"{w}-{label}.wav"}


# ---------------------------------------------------------------------------
# E1：队列溢出四规则（设计示例逐行复现）
# ---------------------------------------------------------------------------

class TestQueueFourRules:
    """A1 四条权威规则（实现前经四示例+主叙述复推精化：同权重组组首取代+组内 FIFO）"""

    def _fixture(self, max_len):
        mapping = {t: int(t[1:]) for t in
                   ("w999", "w200", "w150", "w80", "w20", "w10", "w50", "w90", "w60", "w120", "w100", "w30", "w40", "w70")}
        return _QueueFixture(config=_FakeConfig(priority_mapping=mapping, max_len=max_len, min_start_play=0))

    def _build(self, fx, weights):
        for i, w in enumerate(weights):
            assert fx.data_priority_insert("待播放音频列表", _item(w, f"old{i}"))["code"] == 200

    def _types(self, fx):
        return [d["type"] for d in fx.voice_tmp_path_queue]

    def test_design_example_1_not_full(self):
        """示例1：未满——按权重序插入，同权重接组尾"""
        fx = self._fixture(10)
        self._build(fx, ["w100", "w80", "w80", "w50"])
        for i, w in enumerate(["w120", "w90", "w30", "w10"]):
            fx.data_priority_insert("待播放音频列表", _item(w, f"new{i}"))
        assert self._types(fx) == ["w120", "w100", "w90", "w80", "w80", "w50", "w30", "w10"]
        # 身份：old 80 双双保留，new 90 插在 100 后 80 前
        labels = [d["voice_path"] for d in fx.voice_tmp_path_queue]
        assert labels == ["w120-new0.wav", "w100-old0.wav", "w90-new1.wav",
                          "w80-old1.wav", "w80-old2.wav", "w50-old3.wav", "w30-new2.wav", "w10-new3.wav"]

    def test_design_example_2_same_weight_replace_tail_group(self):
        """示例2：满+同权重——组首最老被取代，组内 FIFO（末尾保留最新 10）"""
        fx = self._fixture(6)
        self._build(fx, ["w80", "w50", "w50", "w10"])
        for i, w in enumerate(["w90", "w60", "w10", "w10"]):
            fx.data_priority_insert("待播放音频列表", _item(w, f"new{i}"))
        assert self._types(fx) == ["w90", "w80", "w60", "w50", "w50", "w10"]
        assert fx.voice_tmp_path_queue[-1]["voice_path"] == "w10-new3.wav"  # 最新 10 存活

    def test_design_example_3_mixed(self):
        """示例3（2026-11-28 设计对齐批 G4 修订）：满——200/150 同权取代组首、
        70 插入驱逐 20；10 舍弃语义退役（设计原文「播放队列不设遗弃机制」）
        → 超限接队尾（voice_full_bypass，消费回落消化）；150old+150new 双存"""
        fx = self._fixture(6)
        self._build(fx, ["w999", "w200", "w150", "w150", "w80", "w20"])
        for i, w in enumerate(["w200", "w150", "w70", "w10"]):
            fx.data_priority_insert("待播放音频列表", _item(w, f"new{i}"))
        # 200new 取代 200 组首 old1；150new1 取代 150 组首 old2（old3 组尾保留）；
        # 70 驱逐最低优 20；10 无候选 → G4 全量豁免接队尾（超限 1 条合法）
        assert self._types(fx) == ["w999", "w200", "w150", "w150", "w80", "w70", "w10"]
        labels = [d["voice_path"] for d in fx.voice_tmp_path_queue]
        assert labels == ["w999-old0.wav", "w200-new0.wav", "w150-old3.wav",
                          "w150-new1.wav", "w80-old4.wav", "w70-new2.wav",
                          "w10-new3.wav"]

    def test_design_example_4_double_150(self):
        """示例4：满——双 150 连发后组内全为新（组首 FIFO 取代的区分性用例）；
        80new 取代 80old；20old 保留"""
        fx = self._fixture(6)
        self._build(fx, ["w999", "w200", "w150", "w150", "w80", "w20"])
        for i, w in enumerate(["w200", "w150", "w150", "w80"]):
            fx.data_priority_insert("待播放音频列表", _item(w, f"new{i}"))
        assert self._types(fx) == ["w999", "w200", "w150", "w150", "w80", "w20"]
        labels = [d["voice_path"] for d in fx.voice_tmp_path_queue]
        assert labels == ["w999-old0.wav", "w200-new0.wav", "w150-new1.wav",
                          "w150-new2.wav", "w80-new3.wav", "w20-old5.wav"]

    def test_main_narrative_evict_oldest_of_lowest_group(self):
        """主叙述：满后 40 插入驱逐最低优组最老条目（10old 首个），10old2+10new 双存"""
        fx = self._fixture(6)
        self._build(fx, ["w50", "w50", "w20", "w10", "w10"])
        for i, w in enumerate(["w10", "w20", "w40"]):
            fx.data_priority_insert("待播放音频列表", _item(w, f"new{i}"))
        assert self._types(fx) == ["w50", "w50", "w40", "w20", "w10", "w10"]
        labels = [d["voice_path"] for d in fx.voice_tmp_path_queue]
        assert labels == ["w50-old0.wav", "w50-old1.wav", "w40-new2.wav",
                          "w20-new1.wav", "w10-old4.wav", "w10-new0.wav"]

    def test_bounded_invariant_under_high_priority_burst(self):
        """满载高优轰炸（G4 全量豁免+恒定取代语义）：不设遗弃——首轮高优规则3
        驱逐低优，此后高优/低优各走规则2 同权重取代轮换（各保留最新 1 条超限
        存量）；全程权重降序不变量保持，稳态长度 ≤ max_len+2，最低优基组不被蚕食"""
        fx = self._fixture(6)
        self._build(fx, ["w20"] * 6)
        for i in range(30):
            t = "w200" if i % 2 else "w10"
            fx.data_priority_insert("待播放音频列表", _item(t, f"burst{i}"))
            prios = [int(d["type"][1:]) for d in fx.voice_tmp_path_queue
                     if d["type"].startswith("w")]
            assert prios == sorted(prios, reverse=True), f"权重降序被破坏 i={i}"
        # 稳态构成（探针 2026-12-15 实证）：w200 最新×1 + w20 基组×6 + w10 最新×1
        final_types = self._types(fx)
        assert len(final_types) <= 8, f"取代窗失控：{final_types}"
        assert final_types.count("w20") == 6, f"最低优基组被蚕食：{final_types}"
        assert final_types.count("w200") == 1 and final_types.count("w10") == 1

    def test_interrupt_requested_for_higher_priority_insert(self):
        """d12 b 触发（2026-11-15 批次：999 退役）：新音频有效权重严格高于
        在播条目且同声道 → 请求 builtin 让位"""
        fx = self._fixture(6)
        called = []
        # T3/e3（2026-11-05）：让位入口泛化为 request_yield（触发裁决在
        # _maybe_barge_in_for：barge-in 钩子① + d12 b 规则②）
        fx.audio_player = types.SimpleNamespace(
            request_yield=lambda: called.append(1),
            get_playing_weight=lambda: 10)
        fx.data_priority_insert("待播放音频列表", _item("w200", "interruptor"))
        assert called == [1]

    def test_interrupt_ignored_when_idle(self):
        """无在播条目（playing weight None）时不触发让位"""
        fx = self._fixture(6)
        called = []
        fx.audio_player = types.SimpleNamespace(
            request_yield=lambda: called.append(1),
            get_playing_weight=lambda: None)
        fx.data_priority_insert("待播放音频列表", _item("w200", "normal"))
        assert called == []

    def test_interrupt_not_requested_for_assistant_entry(self):
        """2026-11-20 助播插队审查批次：助播条目豁免让位——并行锚点声道
        （ASSISTANT_PLAYBACK_TYPES）不打断在播音频，仅保留排序语义。
        用户实测「开启助播不停插队+在播音频播一小段即挂起」根因。"""
        fx = self._fixture(6)
        called = []
        fx.audio_player = types.SimpleNamespace(
            request_yield=lambda: called.append(1),
            get_playing_weight=lambda: 10)
        fx.data_priority_insert("待播放音频列表", {
            "type": "assistant_anchor_audio", "voice_path": "a.wav",
            "priority_override": 40})
        assert called == []
        # 排序语义保留：仍按权重 40 入队（高于在播未消耗的对比条目）
        assert fx.voice_tmp_path_queue[-1]["type"] == "assistant_anchor_audio"


# ---------------------------------------------------------------------------
# A2：变速迁移（clamp / pitch 换算）
# ---------------------------------------------------------------------------

class TestSpeedClampAndPitch:
    def test_clamp_valid_domain(self):
        assert clamp_speed_factor(1.2) == 1.2
        assert clamp_speed_factor(0.25) == 0.25
        assert clamp_speed_factor(4.0) == 4.0

    def test_clamp_invalid_falls_back_to_1(self):
        assert clamp_speed_factor(None) == 1.0
        assert clamp_speed_factor("abc") == 1.0
        assert clamp_speed_factor(0) == 1.0
        assert clamp_speed_factor(-1.5) == 1.0
        assert clamp_speed_factor(10.0) == 1.0

    def test_pitch_formula_matches_design(self):
        """设计数值：1.2 倍→+10Hz、0.9 倍→-5Hz（R2-A2 公式 pitch=(factor-1)*50）"""
        assert speed_to_edge_pitch(1.2) == "+10Hz"
        assert speed_to_edge_pitch(0.9) == "-5Hz"
        assert speed_to_edge_pitch(1.0) == "+0Hz"

    def test_pitch_clamped_to_50hz(self):
        assert speed_to_edge_pitch(3.0) == "+50Hz"   # (3-1)*50=100 → 截断
        assert speed_to_edge_pitch(0.25) == "-38Hz"  # 原 -37.5Hz（小数）即 edge-tts 崩点形态，整数化后 -38

    def test_rate_roundtrip_unchanged(self):
        """P26 既有映射不回归"""
        assert speed_to_edge_rate(1.2) == "+20%"
        assert speed_to_edge_rate(0.9) == "-10%"


# ---------------------------------------------------------------------------
# A6：reread type 透传（最高权重映射保持 500）
# ---------------------------------------------------------------------------

class _RereadConfig:
    def __init__(self, data):
        self._data = data

    def get(self, *keys):
        result = self._data
        for k in keys:
            if result is None:
                break
            result = result.get(k, None) if isinstance(result, dict) else None
        return result


class TestRereadTypePassthrough:
    """A6：reread type 透传（最高权重映射保持 500。2026-11-15 批次 999 特殊
    机制退役）。2026-10-30 过滤审查批次：
    reread_handle 收口为手动直通——无 enable/词表门控，内容原文直通合成。"""

    def _handler(self, captured):
        from utils.handlers.comment_handler import CommentHandler

        class _MH:
            config = _RereadConfig({
                "audio_synthesis_type": "edge_tts",
                "edge_tts": {"voice": "x"},
                "filter": {},
            })

            def audio_synthesis_handle(self, message):
                captured.append(message)

        return CommentHandler(_MH())

    def test_reread_top_priority_type_preserved(self):
        """R6(a)：reread_top_priority 原样透传（最高权重映射保持 500），不再 TypeError"""
        captured = []
        h = self._handler(captured)
        ok = h.reread_handle({"username": "u", "content": "复读这段"}, type="reread_top_priority")
        assert ok is True
        assert captured[0]["type"] == "reread_top_priority"

    def test_plain_reread_default(self):
        captured = []
        h = self._handler(captured)
        assert h.reread_handle({"username": "u", "content": "复读这段"}) is True
        assert captured[0]["type"] == "reread"

    def test_manual_direct_no_keyword_gate(self):
        """手动直通：词表外的任意内容同样直通（enable/词表门控已退役）。"""
        captured = []
        h = self._handler(captured)
        assert h.reread_handle({"username": "u", "content": "与词表无关"}, type="reread") is True
        assert captured[0]["content"] == "与词表无关"

    def test_missing_content_noop(self):
        """缺 content 字段（异常路径）返回 False 且不进入合成。"""
        captured = []
        h = self._handler(captured)
        assert h.reread_handle({"username": "u"}) is False
        assert captured == []


# ---------------------------------------------------------------------------
# v2：标点句切分（2026-11-17 段间让位优化批次，替代 A10 四句一切）
# ---------------------------------------------------------------------------

class TestPunctuationSplit:
    def _split(self, text):
        from utils.common.text_mixin import TextMixin
        return TextMixin.split_sentences(object.__new__(TextMixin), text)

    def test_comma_level_split(self):
        """逗号/句号/问号/叹号均为切点，一句/小句一段（标点保留段尾）；
        末尾碎段（<4 中文字）回并入上一片段"""
        segs = self._split("大家好呀，欢迎来到直播间。今天聊聊天气？太好了！")
        assert segs == ["大家好呀，", "欢迎来到直播间。", "今天聊聊天气？太好了！"]

    def test_short_fragment_merge_forward(self):
        """碎段（<4 中文字且 <8 英文字符）向前并入下一分段（TTS 极短文本质量差）"""
        segs = self._split("嗯，好的，今天我们聊聊天气吧。")
        assert segs == ["嗯，好的，今天我们聊聊天气吧。"]
        # 英文碎段 "Second," 并入下一段；7 字中文句达标独立成段
        segs = self._split("Second, part! 好的没问题呀。")
        assert segs == ["Second, part!", " 好的没问题呀。"]

    def test_segment_roundtrip_lossless(self):
        """切分无损：片段拼接还原原文，英文标点同语义"""
        text = "第一句内容呀。Second, part! 第三句呢？没问题"
        segs = self._split(text)
        assert "".join(segs) == text
        assert len(segs) == 3

    def test_no_punct_long_runon_fallback(self):
        """无任何标点长文（150 字连排）→ 各片段 ≤61 字兜底"""
        body = "这是一段没有任何标点的超长文本" * 10
        segs = self._split(body)
        assert len(segs) >= 2
        assert all(len(s) <= 61 for s in segs)  # 60 字窗口（含切点标点 ≤61）
        assert "".join(segs) == body

    def test_empty_text(self):
        assert self._split("") == []
        assert self._split(None) == []


# ---------------------------------------------------------------------------
# A11/A12：门控与变声失败（synthesis 链，桩化）
# ---------------------------------------------------------------------------

class _SynthHarness(SynthesisMixin):
    """SynthesisMixin 桩：继承真 Mixin（my_play_voice 真逻辑），仅桩掉外设依赖"""

    def __init__(self, config, realface_active=False):
        import utils.audio.synthesis_manager as sm
        self.config = config
        self.captured = []
        self._realface_active = realface_active
        self._orig_realface = sm.is_realface_active
        sm.is_realface_active = lambda cfg: self._realface_active
        self._sm_module = sm
        # D′ 入队保序闸桩（2026-12-17）：闸方法真实现依赖 QueueMixin 类级
        # 状态与 asyncio 轮询——夹具内直通（保序逻辑由专项守卫覆盖）
        self._synth_order_wait = self._noop
        self._synth_order_done = self._noop

        class _Common:
            def remove_extra_words(_s, content, max_len, max_char_len):
                return content

            def convert_digits_to_chinese(_s, u):
                return u

        self.common = _Common()

    async def _noop(self, *args, **kwargs):
        return None

    def close(self):
        self._sm_module.is_realface_active = self._orig_realface

    def data_priority_insert(self, type, data_json=None):
        self.captured.append((type, data_json))
        return {"code": 200, "msg": "ok"}

    async def _fake_tts(self, message):
        message["result"] = {"code": 200, "msg": "合成成功", "audio_path": "fake.wav"}
        return message



def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class TestGatingAndSvcFail:
    def _harness(self, enable=True, realface=False):
        cfg = _FakeConfig(extra={
            ("play_audio", "enable"): enable,
        })
        return _SynthHarness(cfg, realface_active=realface)

    def test_realface_exempts_enable_for_tts_chain(self):
        """A11/R2-A11：RealFace 激活时 TTS 链豁免 enable（数字人音频不受影响）"""
        h = self._harness(enable=False, realface=True)
        try:
            msg = {"type": "comment", "tts_type": "edge_tts", "content": "hi",
                   "config": {"max_len": 100, "max_char_len": 100}}
            h.tts_handle = h._fake_tts
            _run(h.my_play_voice(msg))
            assert len(h.captured) == 1
        finally:
            h.close()

    def test_enable_false_blocks_local_playback_insert(self):
        """enable=false 且非 RealFace：TTS 产物不入本地播放队列"""
        h = self._harness(enable=False, realface=False)
        try:
            msg = {"type": "comment", "tts_type": "edge_tts", "content": "hi",
                   "config": {"max_len": 100, "max_char_len": 100}}
            h.tts_handle = h._fake_tts
            _run(h.my_play_voice(msg))
            assert h.captured == []
        finally:
            h.close()

    def test_enable_true_inserts(self):
        h = self._harness(enable=True, realface=False)
        try:
            msg = {"type": "comment", "tts_type": "edge_tts", "content": "hi",
                   "config": {"max_len": 100, "max_char_len": 100}}
            h.tts_handle = h._fake_tts
            _run(h.my_play_voice(msg))
            assert len(h.captured) == 1
            assert h.captured[0][0] == "待播放音频列表"
        finally:
            h.close()

    def test_direct_enqueue_after_voice_change_retirement(self):
        """A-6 退役直通断言：变声环节退役后 TTS 产物直接入队（无 svc 失败丢弃路径）。

        Value: protects=退役后 reply/read_comment/comment 音频正常入队播放；
        fails_when=直通路径误删或队列漏入；why_new=A12 语义反转（旧测试断言
        失败不入队已随 voice_change 退役失效）；seam=none;
        no_claim=真实音频内容（mock 队列；单元级）
        """
        h = self._harness(enable=True, realface=False)
        try:
            assert not hasattr(h, "voice_change"), "voice_change 已退役，不得残留"
            msg = {"type": "read_comment", "tts_type": "edge_tts", "content": "hi",
                   "config": {"max_len": 100, "max_char_len": 100}}
            h.tts_handle = h._fake_tts
            _run(h.my_play_voice(msg))
            assert len(h.captured) == 1
            assert h.captured[0][0] == "待播放音频列表"
        finally:
            h.close()


# ---------------------------------------------------------------------------
# F-2/F-3/F-5：builtin 暂停-续播状态机（不经 PyAudio）
# ---------------------------------------------------------------------------

class _FakeStream:
    def __init__(self):
        self.stopped = False
        self.started = False
        self._active_calls = 0
        self._active = True

    def stop_stream(self):
        self.stopped = True
        self._active = False

    def start_stream(self):
        self.started = True
        self._active = True

    def is_active(self):
        self._active_calls += 1
        return self._active

    def close(self):
        pass


class _FakeWf:
    def __init__(self, pos=100000):
        self._pos = pos
        self.setpos_calls = []

    def tell(self):
        return self._pos

    def setpos(self, pos):
        self.setpos_calls.append(pos)
        self._pos = pos

    def close(self):
        pass


def _bare_player():
    from utils.audio.builtin_play_center import AUDIO_PLAY_CENTER
    p = AUDIO_PLAY_CENTER.__new__(AUDIO_PLAY_CENTER)
    p.config_data = {}
    p.config_path = "config.json"
    p.stream = None
    p.pause_event = threading.Event()
    p.audio_data_event = threading.Event()
    p._done_event = threading.Event()
    p._skip_event = threading.Event()
    p._stop_flag = threading.Event()
    p.audio_json_list = []
    p.list_lock = threading.Lock()
    p._current = None
    p.last_error = None
    p._error_seq = 0
    p._suspended_999 = None
    p._suspended_play = None
    p._playing_weight = None
    p._current_output_rate = 0
    p._interrupt_999_event = threading.Event()
    p._priority_provider = None
    p._completion_cb = None
    return p


class TestBuiltinPauseResume:
    def test_pause_holds_loop_not_completed(self):
        """F-2：手动暂停（pause_event 置位）保持等待，不误报完成"""
        p = _bare_player()
        stream = _FakeStream()
        p.stream = stream
        p.pause_event.set()
        status_holder = {}

        def _hold_then_complete():
            # 暂停两个轮询周期后解除暂停并排空流 → completed
            import time as _t
            _t.sleep(0.15)
            p.pause_event.clear()
            stream._active = False

        threading.Thread(target=_hold_then_complete, daemon=True).start()
        status_holder["status"] = p._wait_loop()
        assert status_holder["status"] == "completed"
        assert stream.stopped is False  # 未被 wait_loop 主动停流

    def test_yield_interrupt_suspends(self):
        """d12 泛化让位（2026-11-15 批次：999 退役）：在播条目让位事件 →
        返回 suspended + 停流"""
        p = _bare_player()
        stream = _FakeStream()
        p.stream = stream
        p._interrupt_999_event.set()
        status = p._wait_loop()
        assert status == "suspended"
        assert stream.stopped is True
        assert p._interrupt_999_event.is_set() is False

    def test_skip_returns_skipped(self):
        p = _bare_player()
        p.stream = _FakeStream()
        p._skip_event.set()
        assert p._wait_loop() == "skipped"

    def test_resume_rewinds_one_second_output_rate(self):
        """F-5/E2：回退 1 秒 = 输出采样率帧数（speed≠1 用输出速率折算）"""
        p = _bare_player()
        wf = _FakeWf(pos=100000)
        p.stream = _FakeStream()
        p._current_output_rate = 44100 * 2  # speed=2 的输出采样率
        p._suspended_999 = {"type": "reread_top_priority", "voice_path": "x.wav"}
        p._suspended_play = {"wf": wf, "tmp_audio_path": ""}

        # 让 wait_loop 立即完成：续播后保持流 inactive（start_stream 覆写为 no-op）
        p.stream._active = False
        p.stream.start_stream = lambda: None
        p._resume_suspended_999()
        assert wf.setpos_calls == [max(0, 100000 - 88200)]
        assert p._suspended_999 is None and p._suspended_play is None

    def test_discard_suspended_releases_and_cleans(self):
        """F-3：skip/clear/stop_all 弃置挂起条目（现场清理+日志留痕，不静默）"""
        p = _bare_player()
        wf = _FakeWf()
        p._suspended_999 = {"type": "reread_top_priority", "voice_path": "x.wav"}
        p._suspended_play = {"wf": wf, "tmp_audio_path": ""}
        p._discard_suspended("清空队列")
        assert p._suspended_999 is None
        assert wf.setpos_calls == []  # 未续播

    def test_suspension_syncs_pause_event_for_captions(self):
        """E-4 交界缝隙（字幕批次 Eng E1）：让位挂起同置 pause_event（字幕挂起同步），
        续播解除；挂起期手动续播守卫（防双出声）"""
        p = _bare_player()
        stream = _FakeStream()
        p.stream = stream
        p._interrupt_999_event.set()
        assert p._wait_loop() == "suspended"
        assert p.pause_event.is_set() is True, "挂起必须同置 pause_event（get_status().paused → E-4 字幕挂起）"

        # 续播：回退→清 pause_event→start_stream
        wf = _FakeWf(pos=50000)
        p._suspended_999 = {"type": "reread_top_priority", "voice_path": "x.wav"}
        p._suspended_play = {"wf": wf, "tmp_audio_path": ""}
        p._current_output_rate = 16000
        p.stream.start_stream = lambda: None  # 保持 inactive 供 wait_loop 立即完成
        p.stream._active = False
        p._resume_suspended_999()
        assert p.pause_event.is_set() is False, "续播必须解除 pause_event（字幕恢复）"

        # 挂起期手动续播守卫
        p2 = _bare_player()
        p2.pause_event.set()
        p2._suspended_999 = {"type": "reread_top_priority"}
        p2.resume_stream()
        assert p2.pause_event.is_set() is True, "挂起期手动续播不得解除 pause_event"

    def test_request_yield_gated_on_playing(self):
        """让位请求仅在播放中且未挂起时生效（2026-11-15 批次：999 退役，
        判定面=_playing_weight）"""
        p = _bare_player()
        p.request_yield()
        assert p._interrupt_999_event.is_set() is False  # 空闲（无在播条目）
        p._playing_weight = 500
        p.request_yield()
        assert p._interrupt_999_event.is_set() is True
        p._interrupt_999_event.clear()
        p._suspended_999 = {"type": "reread_top_priority"}
        p.request_yield()
        assert p._interrupt_999_event.is_set() is False  # 已挂起 → 忽略（情况c）


# ---------------------------------------------------------------------------
# A5/F-4：优先级单源
# ---------------------------------------------------------------------------

class TestPrioritySingleSource:
    def test_settings_defaults_no_priority_mapping(self):
        from frontend.config import settings as settings_mod
        assert "priority_mapping" not in settings_mod._AUDIO_PLAYER_DEFAULTS

    def test_builtin_provider_wins_over_file(self, tmp_path):
        from utils.audio.builtin_play_center import AUDIO_PLAY_CENTER
        import json as _json
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(_json.dumps({"filter": {"priority_mapping": {"comment": 20}}}), encoding="utf-8")
        p = AUDIO_PLAY_CENTER.__new__(AUDIO_PLAY_CENTER)
        p.config_data = {"priority_mapping": {"comment": 30}}  # 存量旧表
        p.config_path = str(cfg_file)
        p._priority_provider = None
        assert p._item_priority({"type": "comment"}) == 20  # 文件 filter 表胜过旧表

        p._priority_provider = lambda: {"comment": 25}  # 内存合并视图最优先
        assert p._item_priority({"type": "comment"}) == 25

    def test_merge_legacy_moves_unique_and_conflicts(self):
        """F-4/F-6：独有键（thanks）迁入 + 冲突键 audio_player 值胜 + 告警非静默"""
        from utils.audio.audio_core import Audio
        a = object.__new__(Audio)

        class _Cfg:
            def __init__(self, data):
                self.config = data

            def get(self, *keys):
                result = self.config
                for k in keys:
                    if result is None:
                        break
                    result = result.get(k, None) if isinstance(result, dict) else None
                return result

        a.config = _Cfg({
            "filter": {"priority_mapping": {"comment": 20, "gift": 20}},
            "audio_player": {"priority_mapping": {"comment": 30, "thanks": 20}},
        })
        a._merge_legacy_priority_mapping()
        fm = a.config.get("filter", "priority_mapping")
        assert fm["comment"] == 30   # 冲突 → audio_player 值胜
        assert fm["thanks"] == 20    # 独有键迁入
        assert fm["gift"] == 20      # 原有不动


# ---------------------------------------------------------------------------
# 播放间隔读侧归一化
# ---------------------------------------------------------------------------

# 2026-10-30 审查批次：TestPlayIntervalResolve 整类退役——「播放间隔min/max」
# 配置随消费回传机制退役移除（播放完成回执驱动下一条取用，无间隔等待），
# _resolve_play_interval/_coerce_interval helper 已从 playback_manager 删除，
# 归一化测试对象不复存在。间隔职责由 builtin 播放器可选
# audio_player.random_audio_interval 承接（_post_play_interval，默认 0）。


# ---------------------------------------------------------------------------
# edge-tts rate/pitch 整数化 + reload 真读盘（2026-10-24 实测修复）
# ---------------------------------------------------------------------------

class TestEdgeTtsIntegerEmission:
    """edge-tts 7.3.1 校验 ^[+-]\\d+%$ / Hz（实证 +7.88% REJECT、+8% OK；
    "+7.88Hz" REJECT）——随机语速因子的小数必须整数化，否则弹幕链合成全灭
    （"Invalid rate '+7.88%'"）。pitch 联动同源（speed_to_edge_pitch），一并锁定。
    """

    def test_random_speed_factor_emits_integer_rate(self):
        assert speed_to_edge_rate(1.0788) == "+8%"
        assert speed_to_edge_rate(0.938) == "-6%"

    def test_pitch_emits_integer_hz(self):
        assert speed_to_edge_pitch(1.0788) == "+4Hz"   # (1.0788-1)*50=3.94 → 4

    def test_pitch_clamp_boundary_still_integer(self):
        assert speed_to_edge_pitch(0.25) == "-38Hz"    # 原 -37.5Hz 即崩点形态
        assert speed_to_edge_pitch(4.0) == "+50Hz"


class TestUtilsMixinReloadReadsDisk:
    """2026-10-24 实测修复：reload_config 必须真读盘。

    缺陷现场：utils/config.py Config 构造在类级缓存非 None 时 no-op——
    UI 改 edge_tts.rate 落盘后，页面测试链的"重载配置"仍读启动快照，
    语速恒为默认 +0%（无论用户怎么设置都无效的根因）。
    """

    def test_reload_config_sees_disk_changes(self, tmp_path, monkeypatch):
        import utils.audio.utils_manager as um
        # MY_TTS 换轻量替身（避免拖起 SSL/Common 全量构造；真 Config 参与断言）
        monkeypatch.setattr(um, "MY_TTS", lambda path: types.SimpleNamespace(config=um.Config(path)))
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps({"edge_tts": {"rate": "+10%"}}), encoding="utf-8")
        u = object.__new__(um.UtilsMixin)
        try:
            u.reload_config(str(cfg_file))
            assert u.config.get("edge_tts", "rate") == "+10%"
            assert u.my_tts.config.get("edge_tts", "rate") == "+10%"
            # 磁盘变更后再 reload——必须看到新值（修复前恒旧快照）
            cfg_file.write_text(json.dumps({"edge_tts": {"rate": "+30%"}}), encoding="utf-8")
            u.reload_config(str(cfg_file))
            assert u.config.get("edge_tts", "rate") == "+30%"
        finally:
            # 类级缓存进程全局——复位防污染后续测试（同 test_config setup_method 口径）
            um.Config.config = None
            um.Config._config_path = None
            um.Config._is_multi_file = False
            um.Config._config_files = []


# ---------------------------------------------------------------------------
# v2.2 流程优化（2026-10-26 批次，flowchartTD |助播流程| 边）：助播条目绕过数字人
# ---------------------------------------------------------------------------

class TestAssistantPlaybackRouting:
    """routes_to_realface 路由判定：助播条目（assistant_anchor_text/audio）在
    RealFace 激活时也走本地外放（无口型语义），普通条目仍按 RealFace 激活态分流。"""

    @staticmethod
    def _config(visual_body="realface_realtime", enable=True):
        class _Cfg:
            def get(self, *keys):
                if keys == ("visual_body",):
                    return visual_body
                if keys == ("realface_realtime", "enable"):
                    return enable
                return None
        return _Cfg()

    def test_assistant_entry_bypasses_realface_even_when_active(self):
        from utils.audio.playback_manager import routes_to_realface
        cfg = self._config(visual_body="realface_realtime", enable=True)
        for t in ("assistant_anchor_text", "assistant_anchor_audio"):
            assert routes_to_realface({"type": t, "content": "助播台词"}, cfg) is False

    def test_normal_entry_routes_to_realface_when_active(self):
        from utils.audio.playback_manager import routes_to_realface
        cfg = self._config(visual_body="realface_realtime", enable=True)
        assert routes_to_realface({"type": "comment", "content": "普通回复"}, cfg) is True

    def test_normal_entry_local_when_realface_inactive(self):
        from utils.audio.playback_manager import routes_to_realface
        cfg = self._config(visual_body="realface_realtime", enable=False)
        assert routes_to_realface({"type": "comment", "content": "普通回复"}, cfg) is False

    def test_assistant_types_match_producer_side(self):
        """助播类型字面量与产出/优先级映射侧同名（防两处漂移）。"""
        import inspect
        from utils.audio import queue_manager
        from utils.audio.playback_manager import ASSISTANT_PLAYBACK_TYPES
        src = inspect.getsource(queue_manager)
        for t in ASSISTANT_PLAYBACK_TYPES:
            assert t in src, f"playback_manager 助播类型 {t} 在 queue_manager 侧无同名产出"


class TestConsumptionReceipt:
    """G2（2026-10-28 消费回传批次）：Sort 侧显式消费回执 API
    （report_consumed/get_consumption_stats——图 v2.6 回传子图的 Sort 侧落点）。"""

    def _host(self):
        from utils.audio.queue_manager import QueueMixin
        # 回执计数是 QueueMixin 类属性（跨实例共享）——每例重置防测试间污染
        QueueMixin._consumed_receipts = []
        QueueMixin._consumed_total = 0
        QueueMixin._consumed_by_type = {}
        return _QueueFixture()

    def test_receipt_ring_and_stats(self):
        host = self._host()
        host.report_consumed("song", "music/a.mp3")
        host.report_consumed("comment", "你好世界")
        stats = host.get_consumption_stats()
        assert stats["total_consumed"] == 2
        assert stats["by_type"] == {"song": 1, "comment": 1}
        assert stats["recent"][-1]["content"] == "你好世界"
        assert stats["recent"][-1]["type"] == "comment"

    def test_receipt_content_truncated(self):
        host = self._host()
        host.report_consumed("comment", "x" * 200)
        assert len(host.get_consumption_stats()["recent"][-1]["content"]) == 80

    def test_receipt_ring_window_capacity(self):
        from utils.audio.queue_manager import _CONSUMED_RECEIPT_MAX
        host = self._host()
        for i in range(_CONSUMED_RECEIPT_MAX + 10):
            host.report_consumed("comment", f"c{i}")
        stats = host.get_consumption_stats()
        assert stats["total_consumed"] == _CONSUMED_RECEIPT_MAX + 10
        assert len(stats["recent"]) == 10  # 快照只透出最近 10 条
        assert stats["recent"][-1]["content"] == f"c{_CONSUMED_RECEIPT_MAX + 9}"

    def test_get_audio_info_aggregates_builtin_backlog(self):
        """TODOS 2026-10-28 审查 #4：wait_play_audio_num 叠加 builtin 内部队列
        深度（play() 提前移交的条目脱离 voice_tmp_path_queue，观测面防低估）。"""
        host = self._host()

        class _FakeBuiltin:
            def internal_queue_len(self):
                return 7

        host.audio_player = _FakeBuiltin()
        host.voice_tmp_path_queue = [{"a": 1}, {"b": 2}]
        host.message_queue = []
        info = host.get_audio_info()
        assert info["wait_play_audio_num"] == 9  # 队列 2 + builtin 内部 7
        assert info["wait_synthesis_msg_num"] == 0

    def test_get_audio_info_without_builtin_player(self):
        """未挂播放器（pygame 模式/未构造）不叠加——保持原语义。"""
        host = self._host()
        host.voice_tmp_path_queue = [{"a": 1}]
        host.message_queue = []
        assert host.get_audio_info()["wait_play_audio_num"] == 1


# ---------------------------------------------------------------------------
# O7（2026-10-28 消费批次）：编排音轨插队（priority_override）双队列识别
# ---------------------------------------------------------------------------

class TestOverridePriority:
    """O7：条目显式 priority_override 优先于类型映射表（编排固定 500）。

    插队权重必须同时作用于两队列的排序/取代/驱逐判定——否则 500 条目被
    误按映射权重（如 gift=30）参与比较，插队失效或被误驱逐。
    """

    def _fixture(self, max_len=100):
        mapping = {t: int(t[1:]) for t in
                   ("w999", "w200", "w150", "w80", "w20", "w10", "w50", "w90", "w60", "w120", "w100", "w30", "w40", "w70")}
        return _QueueFixture(config=_FakeConfig(
            priority_mapping=mapping, max_len=max_len, min_start_play=0,
            extra={("filter", "message_queue_max_len"): 100}))

    def _override_item(self, label):
        return {"type": "w10", "voice_path": f"w10-{label}.wav", "priority_override": 500}

    def test_audio_queue_inserts_head(self):
        """音频队列：override 条目插到队首（高于全部映射权重）。"""
        fx = self._fixture()
        self._build_like(fx)
        r = fx.data_priority_insert("待播放音频列表", self._override_item("choreo"))
        assert r["code"] == 200
        assert fx.voice_tmp_path_queue[0]["voice_path"] == "w10-choreo.wav"
        assert fx.voice_tmp_path_queue[0]["priority_override"] == 500

    def _build_like(self, fx):
        for i, w in enumerate(("w120", "w90", "w80", "w50", "w30", "w10")):
            assert fx.data_priority_insert("待播放音频列表", _item(w, f"old{i}"))["code"] == 200

    def test_audio_queue_eviction_keeps_override(self):
        """音频队列满载：override 入队驱逐最低优映射条目，不驱逐既有 override。"""
        fx = self._fixture(max_len=4)
        for i, w in enumerate(("w80", "w50", "w30", "w10")):
            fx.data_priority_insert("待播放音频列表", _item(w, f"old{i}"))
        fx.data_priority_insert("待播放音频列表", self._override_item("keep"))
        assert fx.voice_tmp_path_queue[0]["voice_path"] == "w10-keep.wav"
        # 再来一个 override：同权（500）组取代组首（keep 让位），满载驱逐最低优 w10-old3
        fx.data_priority_insert("待播放音频列表", self._override_item("next"))
        labels = [d["voice_path"] for d in fx.voice_tmp_path_queue]
        assert labels == ["w10-next.wav", "w80-old0.wav", "w50-old1.wav", "w30-old2.wav"]

    def test_message_queue_inserts_head(self):
        """消息队列：override 条目插到队首。"""
        fx = self._fixture()
        for i, w in enumerate(("w120", "w90", "w50")):
            fx.data_priority_insert("等待合成消息", {"type": w, "content": f"old{i}"})
        fx.data_priority_insert("等待合成消息",
                                {"type": "w10", "content": "choreo", "priority_override": 500})
        assert fx.message_queue[0]["content"] == "choreo"
        assert [d["type"] for d in fx.message_queue] == ["w10", "w120", "w90", "w50"]

    def test_override_unparseable_falls_back(self):
        """非法 override 值回退类型映射权重（不崩溃、不插队）。"""
        fx = self._fixture()
        for w in ("w90", "w50"):
            fx.data_priority_insert("待播放音频列表", _item(w, "old"))
        bad = {"type": "w10", "voice_path": "w10-bad.wav", "priority_override": "abc"}
        assert fx.data_priority_insert("待播放音频列表", bad)["code"] == 200
        labels = [d["voice_path"] for d in fx.voice_tmp_path_queue]
        assert labels == ["w90-old.wav", "w50-old.wav", "w10-bad.wav"]


class TestMessageQueueOverflowEvict:
    """M1/M2（消费批次）：消息队列满载高优插入=插队+驱逐队尾（净长度不变）。
    F1（2026-11-21 队列优化批次）：队满同权重堆积 → 顶替同权重组组首最老条目
    （对齐设计预期与待播放队列规则2，开关 filter.
    message_queue_replace_same_priority 缺省开启）；无同权重组的低优/未识别
    类型队满仍丢弃。扫描/判定/插入锁内化（M2 竞态根修）。
    2026-11-28 设计对齐批（恒定替换 G4 修订）：恒定同类型替换先于满载判定
    （同 type 未处理消息只保留一条，不受队满限制）——满载场景必须用异 type
    同权重条目构造（type 仅作权重载体，互不触发替换）。"""

    def _fixture(self, max_len=3, replace_same=None):
        # w10a/w10b/w10c：异 type 同权重 10——构造满载同权重堆积（恒定替换按
        # type 聚类不触发）；w50a/w50b：异 type 同权重 50（高优插队驱逐构造）；
        # w5：严格低于队内全部且无同权重组的低优载体
        mapping = {"w90": 90, "w50": 50, "w10": 10, "w5": 5,
                   "w10a": 10, "w10b": 10, "w10c": 10,
                   "w50a": 50, "w50b": 50}
        extra = {("filter", "message_queue_max_len"): max_len}
        if replace_same is not None:
            extra[("filter", "message_queue_replace_same_priority")] = replace_same
        return _QueueFixture(config=_FakeConfig(
            priority_mapping=mapping, max_len=max_len, min_start_play=0,
            extra=extra))

    def _msg(self, t, content):
        return {"type": t, "content": content}

    def test_full_same_weight_replaces_oldest(self):
        """F1：队满+同权重堆积（异 type 同权重，恒定替换不触发）→ 顶替同权重
        组首（最老）条目，新条目接组尾（净长度不变，组内 FIFO 保序）。"""
        fx = self._fixture()
        for i, w in enumerate(("w50", "w10a", "w10b")):
            fx.data_priority_insert("等待合成消息", self._msg(w, f"old{i}"))
        r = fx.data_priority_insert("等待合成消息", self._msg("w10c", "new"))
        assert r["code"] == 200
        assert len(fx.message_queue) == 3  # 净长度不变
        # 被顶替的是权重 10 组组首（old1，最老）；新条目接组尾
        assert [d["content"] for d in fx.message_queue] == ["old0", "old2", "new"]

    def test_full_lower_priority_still_dropped(self):
        """F1：队满+新权重严格低于队内全部条目且无同权重组 → 丢弃（规则4）。"""
        fx = self._fixture()
        for i, w in enumerate(("w90", "w50", "w10")):
            fx.data_priority_insert("等待合成消息", self._msg(w, f"old{i}"))
        r = fx.data_priority_insert("等待合成消息", self._msg("w5", "new"))
        assert r["code"] == 1
        assert [d["content"] for d in fx.message_queue] == ["old0", "old1", "old2"]

    def test_full_low_priority_dropped_when_replace_disabled(self):
        """F1 开关关闭 → 回退 drop-only 旧语义：队满+异 type 同权重堆积
        （恒定替换不触发）→ 丢弃新条目（开关只控制满载顶替兜底路径）。"""
        fx = self._fixture(replace_same=False)
        for i, w in enumerate(("w90", "w50", "w10")):
            fx.data_priority_insert("等待合成消息", self._msg(w, f"old{i}"))
        r = fx.data_priority_insert("等待合成消息", self._msg("w10b", "new"))
        assert r["code"] == 1
        assert [d["content"] for d in fx.message_queue] == ["old0", "old1", "old2"]

    def test_full_high_priority_evicts_tail(self):
        """M1：队满+高优插入（无同权重组）→ 插队并驱逐队尾（最低优），净长度不变。
        有同权重组时走 F1 顶替（见 test_full_same_weight_replaces_oldest）。"""
        fx = self._fixture()
        for i, w in enumerate(("w50a", "w50b", "w10")):
            fx.data_priority_insert("等待合成消息", self._msg(w, f"old{i}"))
        r = fx.data_priority_insert("等待合成消息", self._msg("w90", "new"))
        assert r["code"] == 200
        assert len(fx.message_queue) == 3  # 净长度不变（无界超长根修）
        # w90 最高优插队首；被驱逐的是队尾 w10-old2（最低优组 FIFO 尾）
        assert [d["content"] for d in fx.message_queue] == ["new", "old0", "old1"]

    def test_full_unknown_type_dropped(self):
        """队满+未识别类型（插入末尾）→ 丢弃。"""
        fx = self._fixture()
        for i, w in enumerate(("w90", "w50", "w10")):
            fx.data_priority_insert("等待合成消息", self._msg(w, f"old{i}"))
        r = fx.data_priority_insert("等待合成消息", {"content": "no-type"})
        assert r["code"] == 1

    def test_cancel_choreo_audio(self):
        """O8：cancel_choreo_audio 从两队列移除匹配 step_id 条目，其余保留。"""
        fx = self._fixture(max_len=100)
        fx.message_queue.extend([
            {"type": "gift", "content": "a", "choreo_step_id": "s1"},
            {"type": "gift", "content": "b"},
        ])
        fx.voice_tmp_path_queue.extend([
            {"type": "song", "voice_path": "c.wav", "choreo_step_id": "s1"},
            {"type": "song", "voice_path": "d.wav", "choreo_step_id": "s2"},
        ])
        removed = fx.cancel_choreo_audio("s1")
        assert removed == 2
        assert [d["content"] for d in fx.message_queue] == ["b"]
        assert [d["voice_path"] for d in fx.voice_tmp_path_queue] == ["d.wav"]
        assert fx.cancel_choreo_audio("") == 0  # 空步防呆


class TestReplyGroupAbandonProtection:
    """S1（2026-11-21 队列优化批次）：弹幕问答编组遗弃保护——组进入消费流程
    （念白出队 pending / 组活跃 TTL 内）后，其切分段在两队列满载时不丢不驱逐、
    不参与同权重顶替候选；未进入消费流程的组维持可顶替/可丢语义（设计预期
    前半段）。"""

    def _fixture(self, max_len=3):
        mapping = {"w90": 90, "w50": 50, "w10": 10, "comment": 50}
        return _QueueFixture(config=_FakeConfig(
            priority_mapping=mapping, max_len=max_len, min_start_play=0,
            extra={("filter", "message_queue_max_len"): max_len,
                   ("filter", "voice_tmp_path_queue_max_len"): max_len}))

    def _seg(self, link, seq=0, content="reply"):
        return {"type": "comment", "content": content, "reply_link": link,
                "voice_path": f"seg-{seq}.wav",
                "split_group": {"id": f"g-{link}", "seq": seq, "total": 4}}

    def setup_method(self):
        QueueMixin._reply_gate_active.clear()
        QueueMixin._reply_gate_pending.clear()
        QueueMixin._reply_gate_abandoned.clear()

    def teardown_method(self):
        QueueMixin._reply_gate_active.clear()
        QueueMixin._reply_gate_pending.clear()
        QueueMixin._reply_gate_abandoned.clear()

    def test_mark_active_protects_and_abandon_clears(self):
        """mark_reply_group_active 登记即保护；abandon_reply_link 解除保护。"""
        fx = self._fixture()
        fx.mark_reply_group_active("rc-D")
        assert fx._reply_group_protected(self._seg("rc-D"))
        fx.abandon_reply_link("rc-D")
        assert not fx._reply_group_protected(self._seg("rc-D"))

    def test_unprotected_group_segment_still_droppable(self):
        """组未进入消费流程 → 分段维持普通条目语义：队满低优且无同权重组
        （顶替无候选）→ 丢弃（F1 不豁免未激活组）。
        填充用 priority_override（编排音轨豁免恒定替换）构造稳定满载。"""
        fx = self._fixture()
        for _ in range(3):
            fx.data_priority_insert("等待合成消息", {"type": "w90", "content": "old",
                                                     "priority_override": 90})
        r = fx.data_priority_insert("等待合成消息", self._seg("rc-idle"))
        assert r["code"] == 1
        assert all(d.get("reply_link") != "rc-idle" for d in fx.message_queue)

    def test_active_group_segment_exempt_from_message_queue_full(self):
        """组活跃（念白出队）时回复分段满载豁免接队尾（不丢，队列暂时超限）。"""
        fx = self._fixture()
        for _ in range(3):  # 队满 3 条（分段权重 50 更低 → 插入位次在末尾）
            fx.data_priority_insert("等待合成消息", {"type": "w90", "content": "old",
                                                     "priority_override": 90})
        QueueMixin._reply_gate_active["rc-A"] = time.monotonic()
        r = fx.data_priority_insert("等待合成消息", self._seg("rc-A"))
        assert r["code"] == 200
        assert len(fx.message_queue) == 4

    def test_active_group_segment_not_evicted_in_message_queue(self):
        """组活跃时队列内受保护分段不被驱逐：满载高优插队驱逐跳过它。
        a/b 用 priority_override（豁免恒定替换+编组候选排除外），保证满载成立。"""
        fx = self._fixture()
        fx.data_priority_insert("等待合成消息", {"type": "w90", "content": "a",
                                                 "priority_override": 90})
        QueueMixin._reply_gate_active["rc-A"] = time.monotonic()
        fx.data_priority_insert("等待合成消息", self._seg("rc-A", content="prot"))
        fx.data_priority_insert("等待合成消息", {"type": "w10", "content": "tail"})
        # 队满（w90/受保护 w50 段/w10）+ 新 w90 插队 → 驱逐最低优 w10，保护段保留
        r = fx.data_priority_insert("等待合成消息", {"type": "w90", "content": "b",
                                                     "priority_override": 90})
        assert r["code"] == 200
        assert [d["content"] for d in fx.message_queue] == ["a", "b", "prot"]

    def test_active_group_segment_exempt_in_voice_queue(self):
        """待播放队列：组活跃分段满载豁免接组尾（序列保真）。"""
        fx = self._fixture()
        fx.voice_tmp_path_queue_not_empty_flag = True
        for i, w in enumerate(("w90", "w50", "w10")):
            fx.data_priority_insert("待播放音频", {"type": w, "voice_path": f"{w}-{i}.wav"})
        QueueMixin._reply_gate_active["rc-B"] = time.monotonic()
        r = fx.data_priority_insert("待播放音频", self._seg("rc-B"))
        assert r["code"] == 200
        assert len(fx.voice_tmp_path_queue) == 4

    def test_voice_queue_rule2_excludes_protected(self):
        """待播放队列规则2：同权重候选排除受保护段 → 落规则3 驱逐最低优普通条目。"""
        fx = self._fixture()
        fx.voice_tmp_path_queue_not_empty_flag = True
        fx.data_priority_insert("待播放音频", {"type": "w90", "voice_path": "a.wav"})
        QueueMixin._reply_gate_active["rc-C"] = time.monotonic()
        fx.data_priority_insert("待播放音频", self._seg("rc-C"))
        fx.data_priority_insert("待播放音频", {"type": "w10", "voice_path": "c.wav"})
        r = fx.data_priority_insert("待播放音频", {"type": "w50", "voice_path": "new.wav"})
        assert r["code"] == 200
        paths = [d["voice_path"] for d in fx.voice_tmp_path_queue]
        assert len(paths) == 3
        assert "c.wav" not in paths           # 最低优普通条目被驱逐
        assert paths == ["a.wav", "seg-0.wav", "new.wav"]  # 受保护段保留、新条目接组尾


class TestPlaybackConsumptionHooks:
    """M3（消费批次）：播放路径消费回传（report_consumed+编排回调），
    RealFace/builtin 两路共用 _notify_choreo_complete 提取。

    2026-10-30 审查批次：本地播放统一 builtin——原 外部/pygame 路径随
    「音频播放器」配置退役删除，三路收敛为两路；builtin 真实完成点经
    audio_core 注册的完成回调二次回执（G1，互斥不双报由回调注册点保证）。
    2026-11-15 批次：999 剩余重推随 999 机制退役，重推回执点移除——
    playback_manager 内调用点=1（RealFace 主路径）。
    """

    def test_source_wiring(self):
        import inspect
        from utils.audio import playback_manager
        src = inspect.getsource(playback_manager)
        # 2026-12-26 D2 批次：调用点=2——RealFace 主路径 1（真实消费完成）
        # + 起唱强切记账 1（_song_force_cut_account「视为消费完成」，条目被
        # 丢弃未到达推送回执点=互斥路径不双报）
        assert src.count("report_consumed(") == 2, \
            "playback_manager 调用点应恰 2（RealFace 主路径 + D2 强切记账互斥路径）"
        assert "_notify_choreo_complete" in src
        # 完成回传统一走 helper；其余合法调用点（2026-11-27 编排 B 批次）：
        # mute 守卫、song 直通、B2 孤儿步门 _choreo_step_orphan、
        # C3 preempt 令牌门 _choreo_token_alive、组回执结构化事件；
        # 2026-12-26 D2 强切记账（choreo_link 取消回执经 on_message_cancelled）
        assert src.count("get_choreographer()") <= 6


# ---------------------------------------------------------------------------
# T1-批（2026-11-06 协作机制流程审查，W1 根修）：音频队列锁内化并发守卫
# ---------------------------------------------------------------------------

class TestT1ConcurrentInsert:
    """音频队列 A1 四规则判定锁内化（对齐 message_queue 分支 M1/M2 模式）——
    多生产者竞态关闭后的确定性守卫：满载并发驱逐净长度不变且权重序保持。
    （2026-11-15 批次：999 单实例约束随 999 机制退役，并发格移除。）"""

    def _fixture(self, max_len, min_start_play=1):
        mapping = {t: int(t[1:]) for t in ("w999", "w500", "w200", "w150", "w100", "w80", "w50", "w30", "w20")}
        mapping["talk"] = 60
        cfg = _FakeConfig(priority_mapping=mapping, min_start_play=min_start_play, max_len=max_len)
        return _QueueFixture(config=cfg)

    def test_concurrent_full_queue_eviction_invariant(self):
        """满载并发混权重插入（G4 全量豁免语义）——权重降序不变量在任意交错下
        保持；长度受豁免窗封顶：高优走规则3 驱逐净不变，低优（w30/w20 无同权重）
        G4 豁免接队尾至多各 +1（同权重互顶替净不变）→ [max_len+2, max_len+4]。
        修复前：规则 2/3 组定位在锁外计算，并发下驱逐索引漂移可破坏序/错删。"""
        max_len = 12
        host = self._fixture(max_len=max_len)
        for i in range(max_len):
            host.data_priority_insert("待播放音频列表", _item("w50", f"seed{i}"))
        weights = ["w100", "w30", "w200", "w20", "w150", "w80", "w100", "w30", "w200", "w20", "w150", "w80"]
        barrier = threading.Barrier(len(weights))

        def producer(i):
            barrier.wait()
            host.data_priority_insert("待播放音频列表", _item(weights[i], f"c{i}"))

        threads = [threading.Thread(target=producer, args=(i,)) for i in range(len(weights))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        from utils.audio.audio_priority import entry_priority
        mapping = host.config.get("filter", "priority_mapping")
        prios = [entry_priority(it, mapping) for it in host.voice_tmp_path_queue]
        # G4 豁免窗封顶（不再要求净长度不变——低优超限接队尾不遗弃）
        assert max_len + 2 <= len(host.voice_tmp_path_queue) <= max_len + 4, \
            "并发插入后长度必须落在高优驱逐/低优豁免的净增长界内"
        defined = [p for p in prios if p is not None]
        assert defined == sorted(defined, reverse=True), "权重降序不变量被并发破坏"

    def test_discard_and_interrupt_fire_only_on_insert(self):
        """锁外收尾语义：插入被拒（未识别类型满载丢弃——G4 全量豁免后 voice 队
        唯一保留的拒绝载体）时不触发 D-22 舍弃通知与 barge-in/让位裁决；
        成功插入（含 G4 豁免接队尾）时触发（插入成功才触发的触发集合不变量）。
        2026-11-15 批次：999 单实例拒绝格退役。"""
        mapping = {"w200": 200, "w50": 50, "w10": 10}
        mapping["talk"] = 60
        cfg = _FakeConfig(priority_mapping=mapping, min_start_play=1, max_len=3,
                          extra={("talk", "continuous_talk"): True})
        host = _QueueFixture(config=cfg)
        calls = {"discard": [], "interrupt": []}
        host._continuous_talk_discard_notify = lambda count: calls["discard"].append(count)
        host._maybe_priority_yield_for = lambda dj: calls["interrupt"].append(dj.get("type"))

        # 1) w200 成功插入 → interrupt 触发、discard 不触发（非 talk）
        r1 = host.data_priority_insert("待播放音频列表", _item("w200", "first"))
        assert r1["code"] == 200
        assert calls["interrupt"] == ["w200"] and calls["discard"] == []

        # 2) 满载后拒绝路径（未识别类型满载丢弃）→ 两者都不触发
        host.voice_tmp_path_queue.append(_item("w50", "seed-low1"))
        host.voice_tmp_path_queue.append(_item("w50", "seed-low2"))
        r2 = host.data_priority_insert("待播放音频列表", {"type": "unknown_type", "voice_path": "lower.wav"})
        assert r2["code"] == 1
        assert calls["interrupt"] == ["w200"] and calls["discard"] == []

        # 2b) 满载低优无同权重 → G4 豁免接队尾=插入成功 → interrupt 触发
        r2b = host.data_priority_insert("待播放音频列表", _item("w10", "low-bypass"))
        assert r2b["code"] == 200
        assert calls["interrupt"] == ["w200", "w10"] and calls["discard"] == []

        # 3) talk 条目成功插入且待播 ≥2 → discard 触发（连续对话语义保留）
        r3 = host.data_priority_insert("待播放音频列表", {"type": "talk", "voice_path": "talk.wav"})
        assert r3["code"] == 200
        assert len(calls["discard"]) == 1 and calls["interrupt"][-1] == "talk"


# ---------------------------------------------------------------------------
# T2-批（2026-11-06 协作机制流程审查，W2 根修；2026-11-15 批次改写）：
# only_play_audio RealFace 在飞条目登记（_realface_current_entry）finally 化——
# 异常逃逸不再悬挂在飞登记（barge-in 钩子与闲时门按此判定「RealFace 在飞」）
# ---------------------------------------------------------------------------

class _RealfaceConfig:
    """only_play_audio 依赖的最小配置桩（RealFace 激活态）"""

    def __init__(self, max_len=100):
        self._data = {
            ("filter", "priority_mapping"): {"reread_top_priority": 500, "comment": 20},
            ("filter", "voice_tmp_path_queue_max_len"): max_len,
            ("filter", "voice_tmp_path_queue_min_start_play"): 1,
            ("filter", "message_queue_max_len"): 100,
            ("play_audio", "enable"): True,
            ("play_audio", "song_segment_seconds"): 0,
            ("visual_body"): "realface_realtime",
            ("realface_realtime", "enable"): True,
            ("talk", "continuous_talk"): False,
            ("webui", "ip"): "127.0.0.1",
            ("webui", "port"): 8086,
        }

    def get(self, *keys):
        if len(keys) == 1:
            return self._data.get(keys[0])
        return self._data.get(keys)


class _RealfaceClientStub:
    """realface_client 桩：push_full 受理成功；get_output_frames 恒 0"""

    def __init__(self):
        self.push_fired = threading.Event()
        self.flag_during_push = []

    async def push_full(self, pcm_path, content="", wait_flight=True):
        import time as _t
        self.push_fired.set()
        _t.sleep(0.05)
        return True

    def get_output_frames(self):
        return 0

    def pause_output(self):
        return {"ok": True}

    def resume_output(self):
        return {"ok": True}


class _PlaybackHost(QueueMixin, PlaybackMixin):
    """only_play_audio 最小宿主（QueueMixin+PlaybackMixin 手工组装）"""

    def __init__(self, config):
        self.message_queue = []
        self.message_queue_lock = threading.Lock()
        self.message_queue_not_empty = threading.Condition(lock=self.message_queue_lock)
        self.voice_tmp_path_queue = []
        self.voice_tmp_path_queue_lock = threading.Lock()
        self.voice_tmp_path_queue_not_empty = threading.Condition(lock=self.voice_tmp_path_queue_lock)
        self.voice_tmp_path_queue_not_empty_flag = False
        self.config = config
        self.realface_client = _RealfaceClientStub()


class TestFlightEntryLifecycle:
    """驱动拓扑对齐生产：only_play_audio 在专用线程的自有事件循环中运行
    （其空队列等待=threading.Condition.wait 阻塞调用，与 scenario 同线程
    会冻结整个循环）；主线程以阻塞轮询断言，结束时依赖 daemon 线程退场。"""

    def _wait_until(self, cond, timeout=5.0):
        import time as _t
        deadline = _t.time() + timeout
        while _t.time() < deadline:
            if cond():
                return True
            _t.sleep(0.01)
        return False

    def _start_worker(self, host):
        def _run():
            asyncio.new_event_loop().run_until_complete(host.only_play_audio())
        t = threading.Thread(target=_run, daemon=True, name="t2-playback-worker")
        t.start()
        return t

    def test_exception_escape_clears_flight_entry(self):
        """W2（2026-11-15 批次改写）：RealFace 分支异常逃逸（push 成功后字幕推送
        注入失败）→ 在飞登记 _realface_current_entry 必须清理（finally）。修复前：
        清理点仅在正常完成路径，逃逸即悬挂——barge-in 钩子与闲时门会把死引用
        当作「RealFace 在飞」误判。"""
        host = _PlaybackHost(_RealfaceConfig())

        async def _boom(_data):
            raise RuntimeError("injected failure after push")
        host._captions_push = _boom

        self._start_worker(host)
        # 先入队（worker 已起，condition notify 正常唤醒）
        r = host.data_priority_insert("待播放音频列表", {"type": "reread_top_priority", "voice_path": "x.wav", "content": "复读取词"})
        assert r["code"] == 200
        assert host.realface_client.push_fired.wait(5), "push_full 未被受理"
        assert self._wait_until(lambda: getattr(host, "_realface_current_entry", None) is None), \
            "异常逃逸后在飞登记未清理（finally 缺失）"
        # 逃逸后可直接再入队同类型条目（闲时门/barge-in 判定面恢复正常）
        r2 = host.data_priority_insert("待播放音频列表", {"type": "reread_top_priority", "voice_path": "y.wav", "content": "复读取词-again"})
        assert r2["code"] == 200
        assert self._wait_until(lambda: getattr(host, "_realface_current_entry", None) is None and host.realface_client.push_fired.is_set())

    def test_normal_path_clears_after_complete(self):
        """正常路径回归：push 时在飞登记持有本条目、完成后清理（原语义不变）。"""
        host = _PlaybackHost(_RealfaceConfig())
        flight_seen = {}

        orig_push = host.realface_client.push_full

        async def push_full(pcm_path, content="", wait_flight=True):
            flight_seen["during"] = getattr(host, "_realface_current_entry", None)
            return await orig_push(pcm_path, content, wait_flight)
        host.realface_client.push_full = push_full

        self._start_worker(host)
        r = host.data_priority_insert("待播放音频列表", {"type": "reread_top_priority", "voice_path": "x.wav", "content": "复读取词"})
        assert r["code"] == 200
        assert host.realface_client.push_fired.wait(5)
        assert self._wait_until(lambda: getattr(host, "_realface_current_entry", None) is None)
        assert isinstance(flight_seen.get("during"), dict), \
            "push 受理时刻在飞登记应已置位（barge-in 钩子/闲时门判定面）"
        assert flight_seen["during"].get("voice_path") == "x.wav"


# ---------------------------------------------------------------------------
# T3-批（2026-11-06 协作机制流程审查，W3 根修+uc1b 裁决落地）：消费回执单源
# ---------------------------------------------------------------------------

class TestT3ReceiptSingleSource:
    """本地（builtin）路径观测回执收敛至真实完成点单点——移交点不再双报。
    源级断言钉死调用点面：playback_manager 仅 RealFace 主路径一处、
    audio_core 完成回调一处。（2026-11-15 批次：999 重推回执点随 999 机制退役。）"""

    def test_local_branch_has_no_observation_receipt(self):
        import inspect
        from utils.audio import playback_manager
        src = inspect.getsource(playback_manager)
        # 模块内 report_consumed 调用点=2（2026-12-26 D2 批次）：
        # ①RealFace 主路径（R5b 本地外放回滚后借位走 RealFace 主路径，无独立
        # 回执点；本地 builtin 移交分支必须为零——W3 双计根修。2026-11-15 批次：
        # 999 剩余重推随 999 机制退役，原重推回执点移除）
        # ②起唱强切记账 _song_force_cut_account（条目级丢弃未到达推送回执点，
        # 「视为消费完成」Sort 台账——与①互斥不双报）
        count = src.count("self.report_consumed(")
        assert count == 2, f"playback_manager report_consumed 调用点应恰 2（RealFace 主路径+D2 强切记账），实为 {count}"
        # 本地分支无观测回执（移交点仅编排实例匹配）
        local_src = src[src.index("本地整轨（用户优化）"):]
        assert "self.report_consumed(" not in local_src, "本地分支残留观测回执（双计复现）"

    def test_audio_core_completion_receipt_single_point(self):
        import inspect
        from utils.audio import audio_core
        src = inspect.getsource(audio_core)
        # audio_core 完成回调一处（G2 完成点②）——builtin 真实完成回执单点
        count = src.count("self.report_consumed(")
        assert count == 1, f"audio_core report_consumed 调用点应恰 1（完成回调），实为 {count}"

    def test_choreo_step_id_passthrough_on_rebuild(self):
        """Q-1：本地分支条目重建透传 choreo_step_id（编排实例精确匹配不再退化）。"""
        import inspect
        from utils.audio import playback_manager
        src = inspect.getsource(playback_manager)
        assert src.count('"choreo_step_id": data_json.get("choreo_step_id", "")') == 2, \
            "insert_index/常规两条重建分支均须透传 choreo_step_id"

    def test_flowchart_v211_receipt_semantics(self):
        """uc1b 裁决落图：v2.11 图头在位+回传边语义=观测回执。"""
        from tests.test_flowchart_alignment import _graph_text
        text = _graph_text()
        assert "v2.11" in text and "不驱动下一消费" in text, "图头 v2.11 回传语义注记缺失"


# ---------------------------------------------------------------------------
# T6-批（2026-11-06 协作机制流程审查，F-ENG-3 根修）：CancelAudio×合成完成
# 竞态拦截——撤销登记表 + 迟到入队丢弃
# ---------------------------------------------------------------------------

class TestT6CancelLateEnqueue:
    """撤销登记语义：cancel 后（无论扫描是否命中）TTL 内同 step_id 入队一律拦截——
    撤旧扫描与合成完成入队之间的竞态窗口孤儿音轨在任意交错下被拦截。"""

    def setup_method(self):
        QueueMixin._cancelled_choreo_steps.clear()

    def teardown_method(self):
        QueueMixin._cancelled_choreo_steps.clear()

    def _fixture(self, max_len=100):
        mapping = {"comment": 20, "reread_top_priority": 500}
        cfg = _FakeConfig(priority_mapping=mapping, min_start_play=1, max_len=max_len,
                          extra={("filter", "message_queue_max_len"): max_len})
        return _QueueFixture(config=cfg)

    def test_cancelled_step_blocks_late_enqueue_both_queues(self):
        """撤旧登记后迟到入队（音频面+消息面）一律丢弃（竞态窗口孤儿拦截）。"""
        host = self._fixture()
        removed = host.cancel_choreo_audio("s1")  # 队列为空也登记（竞态面本体）
        assert removed == 0
        r_audio = host.data_priority_insert("待播放音频列表", {
            "type": "comment", "voice_path": "late.wav", "choreo_step_id": "s1"})
        assert r_audio["code"] == 1 and "已撤销" in r_audio["msg"]
        r_msg = host.data_priority_insert("等待合成消息", {
            "type": "comment", "content": "迟到答谢", "choreo_step_id": "s1"})
        assert r_msg["code"] == 1 and "已撤销" in r_msg["msg"]

    def test_unrelated_step_and_no_step_unaffected(self):
        host = self._fixture()
        host.cancel_choreo_audio("s1")
        r_other = host.data_priority_insert("待播放音频列表", {
            "type": "comment", "voice_path": "other.wav", "choreo_step_id": "s2"})
        assert r_other["code"] == 200
        r_plain = host.data_priority_insert("待播放音频列表", {
            "type": "comment", "voice_path": "plain.wav"})
        assert r_plain["code"] == 200

    def test_ttl_expiry_allows_reuse(self):
        """TTL 过期后登记失效（同 step_id 复用不误拦——序列序号防跨序列撞车，
        TTL 兜底防御登记表无界）。"""
        import time as _t
        host = self._fixture()
        host.cancel_choreo_audio("s1")
        QueueMixin._cancelled_choreo_steps["s1"] = _t.monotonic() - QueueMixin._CANCELLED_STEP_TTL_S - 1
        r = host.data_priority_insert("待播放音频列表", {
            "type": "comment", "voice_path": "after-ttl.wav", "choreo_step_id": "s1"})
        assert r["code"] == 200

    def test_scan_still_removes_queued_entries(self):
        """既有 O8 扫描语义回归：队列内匹配条目仍被同步移除+登记。"""
        host = self._fixture()
        host.data_priority_insert("待播放音频列表", {
            "type": "comment", "voice_path": "inflight.wav", "choreo_step_id": "s1"})
        host.data_priority_insert("等待合成消息", {
            "type": "comment", "content": "queued", "choreo_step_id": "s1"})
        removed = host.cancel_choreo_audio("s1")
        assert removed == 2
        assert all(d.get("choreo_step_id") != "s1" for d in host.voice_tmp_path_queue)
        assert all(d.get("choreo_step_id") != "s1" for d in host.message_queue)


# ---------------------------------------------------------------------------
# 分账编组（2026-11-21 动态文案审查批次）：动态文案分段=背景流——满载豁免
# 不丢弃、容量分账不挤占、队尾追加 seq 保序、普通消息可插队、驱逐不碰切片
# ---------------------------------------------------------------------------

def _trends_slice(label, seq=0, total=1):
    return {"type": "trends_copywriting",
            "split_group": {"id": f"tg_{label}", "seq": seq, "total": total},
            "content": label, "voice_path": f"trends-{label}.wav"}


class TestTrendsSliceAccounting:
    """动态文案分段分账编组（对齐 song 切片段豁免语义，R4f/R4g/R4h 同构）"""

    def _fixture(self, max_len):
        cfg = _FakeConfig(priority_mapping={"comment": 30, "idle_time_task": 10,
                                            "trends_copywriting": 10},
                          max_len=max_len, min_start_play=0,
                          extra={("filter", "message_queue_max_len"): max_len})
        return _QueueFixture(config=cfg)

    def test_message_queue_slice_exempt_from_full_drop(self):
        """待合成队列普通容量满载：动态文案分段豁免丢弃，队尾追加 seq 保序
        （旧语义=第 1 段起整组丢弃——百段长文案不可消费）。
        填充普通条目用异 type（同 type 双条触发恒定替换破坏满载前提）。"""
        fx = self._fixture(2)
        assert fx.data_priority_insert("等待合成消息", {
            "type": "comment", "content": "普通0"})["code"] == 200
        assert fx.data_priority_insert("等待合成消息", {
            "type": "idle_time_task", "content": "普通1"})["code"] == 200
        for seq in range(5):
            r = fx.data_priority_insert("等待合成消息", _trends_slice(f"s{seq}", seq, 5))
            assert r["code"] == 200, f"分段满载豁免失败 seq={seq}"
        assert len(fx.message_queue) == 7
        assert [e["split_group"]["seq"] for e in fx.message_queue
                if e["type"] == "trends_copywriting"] == [0, 1, 2, 3, 4]

    def test_message_queue_normal_insert_cuts_before_slices(self):
        """普通消息在切片在场时可正常插队（更高权重插到文案段之前），
        满载插队驱逐跳过切片。"""
        fx = self._fixture(1)
        fx.data_priority_insert("等待合成消息", _trends_slice("a", 0, 2))
        fx.data_priority_insert("等待合成消息", _trends_slice("b", 1, 2))
        # comment(30) > trends(10)：满载插队，驱逐跳过切片（普通容量 0<1 未满，
        # 直接规则1 权重序插入队首）
        assert fx.data_priority_insert("等待合成消息", {
            "type": "comment", "content": "插队"})["code"] == 200
        assert [e["type"] for e in fx.message_queue] == [
            "comment", "trends_copywriting", "trends_copywriting"]
        assert [e["split_group"]["seq"] for e in fx.message_queue
                if e["type"] == "trends_copywriting"] == [0, 1]

    def test_message_queue_evict_skips_slices(self):
        """满载插队驱逐：队尾驱逐跳过背景流切片（普通条目被驱逐）。"""
        fx = self._fixture(1)
        fx.data_priority_insert("等待合成消息", {
            "type": "comment", "content": "旧普通"})
        fx.data_priority_insert("等待合成消息", _trends_slice("a", 0, 2))
        fx.data_priority_insert("等待合成消息", _trends_slice("b", 1, 2))
        # 普通容量 1 已满，comment(30) 插队 → 驱逐普通旧条目（非切片）
        assert fx.data_priority_insert("等待合成消息", {
            "type": "comment", "content": "新普通"})["code"] == 200
        types = [e["type"] for e in fx.message_queue]
        assert types.count("comment") == 1
        assert types.count("trends_copywriting") == 2

    def test_voice_queue_slice_exempt_full_and_no_evict(self):
        """待播放队列普通容量满载：分段满载豁免接组尾；同权重取代不碰切片。"""
        fx = self._fixture(2)
        for i in range(2):
            assert fx.data_priority_insert("待播放音频列表", _item("idle_time_task", f"old{i}"))["code"] == 200
        for seq in range(3):
            r = fx.data_priority_insert("待播放音频列表", _trends_slice(f"s{seq}", seq, 3))
            assert r["code"] == 200, f"分段满载豁免失败 seq={seq}"
        # 同权重普通条目（idle_time_task=10）满载取代组首：候选排除切片
        assert fx.data_priority_insert("待播放音频列表", _item("idle_time_task", "new"))["code"] == 200
        assert sum(1 for e in fx.voice_tmp_path_queue
                   if e["type"] == "trends_copywriting") == 3
        assert sum(1 for e in fx.voice_tmp_path_queue
                   if e["type"] == "idle_time_task") == 2
        # 分段 seq 保序（组尾追加）
        assert [e["split_group"]["seq"] for e in fx.voice_tmp_path_queue
                if e["type"] == "trends_copywriting"] == [0, 1, 2]

    def test_voice_queue_normal_insert_cuts_before_slices(self):
        """待播放队列：更高权重普通条目插到文案段之前（段间让位入口）。"""
        fx = self._fixture(1)
        fx.data_priority_insert("待播放音频列表", _trends_slice("a", 0, 2))
        fx.data_priority_insert("待播放音频列表", _trends_slice("b", 1, 2))
        assert fx.data_priority_insert("待播放音频列表", _item("comment", "插队"))["code"] == 200
        assert [e["type"] for e in fx.voice_tmp_path_queue] == [
            "comment", "trends_copywriting", "trends_copywriting"]
