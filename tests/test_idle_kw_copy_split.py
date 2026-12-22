# -*- coding: UTF-8 -*-
"""
闲时任务-文案模式「关键词|文案」接入回归测试（2026-12-22 批次）

对齐动态文案 T3 语义（tests/test_t9_dynamic_copy.py 先例），覆盖：
1. 解析单源：split_kw_copy 模块级单源，动态文案与闲时文案模式共用（防两处漂移）
2. 闲时文案派发（do_task）：格式化条目只保留指定关键词+文案部分入链；
   无竖线=整条文案照旧（向后兼容存量配置）；brackets 随机段的"|"不误拆
3. 消费链（idle_time_task_handle）：格式化条目关键词直投编排（on_dynamic_text，
   未命中回退整段文案），不再进关键词识别中枢——文案内其它关键词不识别；
   未格式化条目走既有中枢识别；编排拒绝/异常不影响文案播放（正交声明）
"""

import inspect
from unittest.mock import MagicMock

import pytest

import utils.my_global as my_global
from utils.task_scheduler import TaskScheduler, split_kw_copy


# ==================== 解析单源（与动态文案同源同语义） ====================


class TestSharedParser:
    """split_kw_copy 单源解析：动态文案与闲时文案模式共用同一实现。"""

    def test_no_pipe_returns_none(self):
        assert split_kw_copy("普通文案没有分隔符") is None

    def test_halfwidth_split(self):
        assert split_kw_copy("水杯|这款水杯的容量是550ml.比水壶还大") == (
            "水杯", "这款水杯的容量是550ml.比水壶还大")

    def test_fullwidth_separator_split(self):
        """全角"｜"(U+FF5C) 同样拆分（Eng E2 先例）。"""
        assert split_kw_copy("一号链接｜给大家介绍洗洁精") == ("一号链接", "给大家介绍洗洁精")

    def test_multiple_separators_first_wins(self):
        assert split_kw_copy("关键词|第一段|第二段") == ("关键词", "第一段|第二段")

    def test_keyword_nfkc_normalized(self):
        assert split_kw_copy("１号链接｜文案内容") == ("1号链接", "文案内容")

    def test_empty_keyword_returns_none(self):
        assert split_kw_copy("|只有文案没有关键词") is None

    def test_empty_copy_returns_none(self):
        assert split_kw_copy("关键词|") is None

    def test_whitespace_stripped(self):
        assert split_kw_copy(" 关键词 | 文案内容 ") == ("关键词", "文案内容")

    def test_dynamic_copy_chain_uses_shared_parser(self):
        """单源守卫：动态文案消费链调用模块级 split_kw_copy（闭包退役防漂移）。"""
        from utils import task_scheduler as ts_mod
        src = inspect.getsource(ts_mod)
        assert "def _split_kw_copy" not in src, (
            "动态文案闭包版 _split_kw_copy 仍存在——解析逻辑两处漂移（本仓库键集漂移先例教训）")
        run_src = src[src.index("def start_trends_copywriting"):]
        assert "split_kw_copy(" in run_src, "动态文案消费链未调用单源 split_kw_copy"

    def test_idle_chain_uses_shared_parser(self):
        """单源守卫：闲时文案模式 do_task 调用同一 split_kw_copy。"""
        from utils import task_scheduler as ts_mod
        src = inspect.getsource(ts_mod)
        do_src = src[src.index("def do_task"):src.index("def _pop_from_list")]
        assert "split_kw_copy(" in do_src, "闲时文案模式未调用单源 split_kw_copy"


# ==================== 闲时文案派发（do_task） ====================


def _get(node, keys):
    cur = node
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def make_config():
    base = {
        "schedule": [],
        "idle_time_task": {
            "enable": True,
            "type": "直播间无消息更新闲时",
            "idle_time_min": 1,
            "idle_time_max": 2,
            "min_msg_queue_len_to_trigger": 1,
            "copywriting": {"enable": True, "random": True, "copy": []},
            "comment": {"enable": False, "random": True, "copy": ["你是谁"]},
            "local_audio": {"enable": False, "random": True, "path": []},
        },
    }
    cfg = MagicMock()
    cfg._cfg = base
    cfg.get = MagicMock(side_effect=lambda *keys: _get(base, keys))
    return cfg


@pytest.fixture
def scheduler():
    config = make_config()
    from utils.common_original import Common
    common = Common()
    my_handle = MagicMock()
    my_handle.is_handleing = 0
    my_handle.chat_type_list = ["custom_llm"]
    ts = TaskScheduler(config=config, common=common, my_handle=my_handle, platform="douyin")
    return ts, my_handle


class TestDoTaskDispatch:
    """闲时文案模式派发：格式化条目拆分、无竖线兼容、brackets 段不误拆。"""

    def test_formatted_entry_splits_keyword_and_copy(self, scheduler):
        """「水杯|文案」：指定关键词随 data 下发，文案部分（不含前缀）入链。"""
        ts, mh = scheduler
        ts.do_task(0, ["水杯|这款水杯的容量是550ml.比水壶还大"], [], [])
        args = mh.process_data.call_args[0]
        assert args[1] == "idle_time_task"
        data = args[0]
        assert data["username"] == "闲时任务"
        assert data["content"] == "这款水杯的容量是550ml.比水壶还大"
        assert data["choreo_keyword"] == "水杯"

    def test_plain_entry_backward_compat(self, scheduler):
        """无竖线=整条文案照旧入链（不携带 choreo_keyword，向后兼容存量配置）。"""
        ts, mh = scheduler
        ts.do_task(0, ["普通闲时文案没有分隔符"], [], [])
        args = mh.process_data.call_args[0]
        assert args[1] == "idle_time_task"
        data = args[0]
        assert data["content"] == "普通闲时文案没有分隔符"
        assert "choreo_keyword" not in data

    def test_bracket_random_segment_not_split(self, scheduler):
        """brackets 随机段 [上午|下午] 的"|"不误拆为关键词分隔符——
        闲时文案模板语法向后兼容（拆分先于随机段生效）。"""
        ts, mh = scheduler
        ts.do_task(0, ["现在[上午|下午]好"], [], [])
        args = mh.process_data.call_args[0]
        data = args[0]
        assert data["content"] in ("现在上午好", "现在下午好")
        assert "choreo_keyword" not in data

    def test_formatted_entry_with_bracket_in_copy_part(self, scheduler):
        """格式化条目文案部分含 brackets 随机段：先随机化再拆分，关键词不受影响。"""
        ts, mh = scheduler
        ts.do_task(0, ["水杯|这是[大|小]水杯"], [], [])
        args = mh.process_data.call_args[0]
        data = args[0]
        assert data["choreo_keyword"] == "水杯"
        assert data["content"] in ("这是大水杯", "这是小水杯")

    def test_variable_replacement_applies_to_copy_part(self, scheduler):
        """{time} 等变量替换作用于文案部分（拆分不改变既有模板接线）。"""
        ts, mh = scheduler
        ts.do_task(0, ["水杯|现在{time}了"], [], [])
        args = mh.process_data.call_args[0]
        data = args[0]
        assert data["choreo_keyword"] == "水杯"
        assert data["content"].startswith("现在") and data["content"].endswith("了")
        assert "{time}" not in data["content"]

    def test_empty_keyword_entry_falls_back_whole(self, scheduler):
        """关键词为空（"|只有文案"）=向下兼容：整条原文入链走既有全链。"""
        ts, mh = scheduler
        ts.do_task(0, ["|只有文案没有关键词"], [], [])
        args = mh.process_data.call_args[0]
        data = args[0]
        assert data["content"] == "|只有文案没有关键词"
        assert "choreo_keyword" not in data


# ==================== 消费链（idle_time_task_handle） ====================


@pytest.fixture
def handler(monkeypatch):
    """EventHandler + 魔法 my_handle；助播路由关闭（本批次正交隔离）。"""
    from utils.handlers.event_handler import EventHandler
    import utils.handlers.assistant_router as router_mod

    mh = MagicMock()
    mh.config.get = MagicMock(side_effect=lambda *keys: _get(make_config()._cfg, keys))
    monkeypatch.setattr(router_mod, "assistant_route", lambda config, producer: False)
    return EventHandler(mh), mh


def _fake_choreo(accepted=False, raises=False, reason=None):
    """编排桩（2026-12-22 用户实测根修批次）：消费点改用判定细分版
    on_dynamic_text_reason（回退收紧为仅 no_match），桩返回 (accepted, reason)。"""
    ch = MagicMock()
    if raises:
        ch.on_dynamic_text_reason = MagicMock(side_effect=Exception("编排器异常"))
    else:
        ch.on_dynamic_text_reason = MagicMock(return_value=(
            accepted, reason or ("accepted" if accepted else "no_match")))
    ch.on_dynamic_text = MagicMock(return_value=accepted)
    return ch


class TestHandlerConsumption:
    """消费链：格式化条目只触发指定关键词，未格式化条目走既有中枢识别。"""

    def test_formatted_entry_skips_hub_and_triggers_keyword_only(self, handler, monkeypatch):
        """格式化条目：不进关键词识别中枢（文案内其它关键词不识别——防误触发）；
        指定关键词直投编排（on_dynamic_text，completion_text=文案全文）。"""
        eh, mh = handler
        import utils.orchestration as orch_mod
        fake = _fake_choreo(True)
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: fake)
        data = {"platform": "douyin", "username": "闲时任务",
                "content": "这款水杯的容量是550ml.比水壶还大", "choreo_keyword": "水杯"}
        eh.idle_time_task_handle(data)
        mh.keyword_recognize.assert_not_called()
        fake.on_dynamic_text_reason.assert_called_once_with(
            "水杯", completion_text="这款水杯的容量是550ml.比水壶还大")
        mh.audio_synthesis_handle.assert_called_once()
        sent = mh.audio_synthesis_handle.call_args[0][0]
        assert sent["content"] == "这款水杯的容量是550ml.比水壶还大"

    def test_no_match_falls_back_to_full_copy(self, handler, monkeypatch):
        """关键词未命中 → 回退整段文案匹配（d4 内容规则兼容，与动态文案同语义）；
        关键词命中即返回，不重复派发。"""
        eh, mh = handler
        import utils.orchestration as orch_mod
        fake = _fake_choreo(False)  # no_match
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: fake)
        data = {"platform": "douyin", "username": "闲时任务",
                "content": "照常播放的文案", "choreo_keyword": "未命中词"}
        eh.idle_time_task_handle(data)
        assert [c.args[0] for c in fake.on_dynamic_text_reason.call_args_list] == [
            "未命中词", "照常播放的文案"]
        mh.keyword_recognize.assert_not_called()
        mh.audio_synthesis_handle.assert_called_once()

    def test_keyword_hit_no_double_dispatch(self, handler, monkeypatch):
        """关键词命中即返回：不追加整段文案二次派发（与动态文案同语义）。"""
        eh, mh = handler
        import utils.orchestration as orch_mod
        fake = _fake_choreo(True)
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: fake)
        data = {"platform": "douyin", "username": "闲时任务",
                "content": "文案部分", "choreo_keyword": "命中词"}
        eh.idle_time_task_handle(data)
        assert fake.on_dynamic_text_reason.call_count == 1

    def test_in_progress_does_not_fall_back(self, handler, monkeypatch):
        """2026-12-22 用户实测根修批次：关键词命中但 main 未完成（in_progress）
        不回退整段文案——整段文案含其它关键词，回退会误触发他规则
        （log 实证 2026-12-22 10:27:02：关键词命中 new_rule in_progress 后
        回退误匹配「测试一」登记抢占）。"""
        eh, mh = handler
        import utils.orchestration as orch_mod
        fake = _fake_choreo(False, reason="in_progress")
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: fake)
        data = {"platform": "douyin", "username": "闲时任务",
                "content": "第4句闲时任务测试一文案模式", "choreo_keyword": "闲时测一"}
        eh.idle_time_task_handle(data)
        # 仅关键词一次派发，无整段文案回退
        assert [c.args[0] for c in fake.on_dynamic_text_reason.call_args_list] == [
            "闲时测一"]
        mh.audio_synthesis_handle.assert_called_once()

    def test_preempt_pending_does_not_fall_back(self, handler, monkeypatch):
        """无缝保护登记（preempt_pending）同样不回退整段文案。"""
        eh, mh = handler
        import utils.orchestration as orch_mod
        fake = _fake_choreo(False, reason="preempt_pending")
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: fake)
        data = {"platform": "douyin", "username": "闲时任务",
                "content": "第4句闲时任务测试一文案模式", "choreo_keyword": "闲时测一"}
        eh.idle_time_task_handle(data)
        assert [c.args[0] for c in fake.on_dynamic_text_reason.call_args_list] == [
            "闲时测一"]
        mh.audio_synthesis_handle.assert_called_once()

    def test_choreo_exception_does_not_block_playback(self, handler, monkeypatch):
        """正交声明：编排异常只影响画面，文案照常入播放链。"""
        eh, mh = handler
        import utils.orchestration as orch_mod
        fake = _fake_choreo(raises=True)
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: fake)
        data = {"platform": "douyin", "username": "闲时任务",
                "content": "照常播放的文案", "choreo_keyword": "水杯"}
        eh.idle_time_task_handle(data)  # 不抛异常
        mh.audio_synthesis_handle.assert_called_once()

    def test_choreo_not_assembled_no_crash(self, handler, monkeypatch):
        """编排器未装配（get_choreographer=None）：跳过画面触发，文案照常。"""
        eh, mh = handler
        import utils.orchestration as orch_mod
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: None)
        data = {"platform": "douyin", "username": "闲时任务",
                "content": "照常播放的文案", "choreo_keyword": "水杯"}
        eh.idle_time_task_handle(data)
        mh.keyword_recognize.assert_not_called()
        mh.audio_synthesis_handle.assert_called_once()

    def test_plain_entry_keeps_hub_recognition(self, handler, monkeypatch):
        """未格式化条目（无竖线）：既有中枢识别照旧（idle_time_task 源），
        编排直投不被调用。"""
        eh, mh = handler
        import utils.orchestration as orch_mod
        fake = _fake_choreo(True)
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: fake)
        data = {"platform": "douyin", "username": "闲时任务",
                "content": "普通闲时文案没有分隔符"}
        eh.idle_time_task_handle(data)
        mh.keyword_recognize.assert_called_once_with(data, "idle_time_task")
        fake.on_dynamic_text.assert_not_called()
        mh.audio_synthesis_handle.assert_called_once()


# ==================== 端到端（do_task → idle_time_task_handle） ====================


class TestEndToEnd:
    """派发→消费全链：do_task 产出的格式化 data 在消费点只触发指定关键词。"""

    def test_dispatch_to_handler_keyword_only(self, scheduler, handler, monkeypatch):
        ts, mh = scheduler
        eh, handler_mh = handler
        import utils.orchestration as orch_mod
        fake = _fake_choreo(True)
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: fake)

        # 捕获 do_task 派发的 data，直送消费点（真实 process_data 管线为线程
        # 直通分发，单测以内联传递等价——extra 键经 data dict 原样到达 handler）
        captured = {}
        def _capture(data, flag):
            captured["data"] = data
            captured["flag"] = flag
        mh.process_data = MagicMock(side_effect=_capture)
        ts.do_task(0, ["水杯|这款水杯的容量是550ml.比水壶还大"], [], [])
        assert captured["flag"] == "idle_time_task"

        eh.idle_time_task_handle(captured["data"])
        handler_mh.keyword_recognize.assert_not_called()
        fake.on_dynamic_text_reason.assert_called_once_with(
            "水杯", completion_text="这款水杯的容量是550ml.比水壶还大")
        handler_mh.audio_synthesis_handle.assert_called_once()
        sent = handler_mh.audio_synthesis_handle.call_args[0][0]
        assert sent["content"] == "这款水杯的容量是550ml.比水壶还大"

    def test_dispatch_to_handler_plain_entry_uses_hub(self, scheduler, handler, monkeypatch):
        ts, mh = scheduler
        eh, handler_mh = handler
        import utils.orchestration as orch_mod
        fake = _fake_choreo(True)
        monkeypatch.setattr(orch_mod, "get_choreographer", lambda: fake)

        captured = {}
        def _capture(data, flag):
            captured["data"] = data
            captured["flag"] = flag
        mh.process_data = MagicMock(side_effect=_capture)
        ts.do_task(0, ["普通闲时文案没有分隔符"], [], [])
        eh.idle_time_task_handle(captured["data"])
        handler_mh.keyword_recognize.assert_called_once()
        fake.on_dynamic_text.assert_not_called()
