# -*- coding: utf-8 -*-
"""图-码对齐断言（/autoplan main-20261026-153911 T3，终门批准实施）。

防四类回归（义务块：tests/test_flowchart_alignment.py，Eng SC-1/native F2/F3/F4；
2026-11-13 对齐批次 T4 增第四类）：
1. 播放分流拓扑歧义（AudioList 双出边 / SystemPlay 双入边 = 双声误读，C1）；
2. 图锚点失效（图内引用的代码符号已不存在 = 识别中枢式重构后图失去追踪力，spec R1 I-6）；
3. 图头元数据丢失（autoplan restore 回滚曾静默丢掉图头纪律行，native Eng F2）；
4. 图-码语义漂移（批次落码未落图——聚合退役/黑名单前置类语义更新未同步图面，
   TestGraphSemanticDrift）。

口径（ceo 义务块统一约定）：符号名为主、行号为辅——本文件只按符号名/文本片段
断言，禁止按行号断言（行号随重构过期）。
"""
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FLOWCHART = REPO / "docs" / "flowchartTD.md"


def _graph_text() -> str:
    return FLOWCHART.read_text(encoding="utf-8")


def _mermaid_text() -> str:
    """图内文本（```mermaid 代码块）——锚点/结构断言的扫描范围。

    Review record 义务块与审计账里的 file:line 引用属审查记录，不在图锚点校验范围。
    """
    m = re.search(r"```mermaid\n(.*?)```", _graph_text(), re.S)
    assert m, "flowchartTD.md 中找不到 mermaid 代码块"
    return m.group(1)


class TestPlaybackTopology:
    """播放分流结构断言（v2.2 语义：条目级带标签双路——系统流程/助播流程；
    v2.1 的互斥三分支仍由 playback_manager.routes_to_realface 行为守卫）。"""

    def test_audio_list_labeled_dual_route(self):
        """AudioList 出边恰 2 条且均带语义标签（|系统流程|/|助播流程|）——
        无标签歧义直连边不得回归。"""
        # 播放分流边=指向播放节点的带标签边（字幕数据边→Subtitle 不属分流）
        route_edges = re.findall(
            r"^\s*AudioList\s*-->\s*\|([^|]+)\|\s*(AvatarAI|SystemPlay)",
            _mermaid_text(), re.M)
        assert len(route_edges) == 2, (
            f"AudioList 播放分流出边应为 2 条（|系统流程|→AvatarAI + |助播流程|→SystemPlay），"
            f"实际 {len(route_edges)} 条：{route_edges}——疑似歧义直连边回归"
        )
        labels = {label.split("<br>")[0].strip() for label, _ in route_edges}
        assert labels == {"系统流程", "助播流程"}, (
            f"分流边标签应为 系统流程/助播流程 两路，实际 {labels}——语义标签缺失或漂移"
        )

    def test_audio_list_no_unlabeled_route_edges(self):
        """AudioList 出边中指向播放节点（AvatarAI/SystemPlay）的边必须带语义标签——
        无标签歧义直连边（v2.1 C1 病灶）不得以任何形态回归。"""
        all_edges = re.findall(
            r"^\s*AudioList\s*-->\s*(?:\|([^|]*)\|)?\s*(\S+)", _mermaid_text(), re.M)
        assert all_edges, "图中找不到 AudioList 出边"
        for label, target in all_edges:
            if target.startswith(("AvatarAI", "SystemPlay")):
                assert label and label.strip(), (
                    f"AudioList→{target} 无语义标签——歧义直连边（无标签双路）回归"
                )

    def test_system_play_incoming_sources(self):
        """SystemPlay 入边恰 2 条：AvatarAI 关闭分支 + |助播流程| 直连。"""
        edges = re.findall(
            r"^\s*\S+\s*-->\s*(?:\|([^|]*)\|)?\s*SystemPlay", _mermaid_text(), re.M
        )
        assert len(edges) == 2, (
            f"SystemPlay 入边应为 2 条（AvatarAI 关闭 + 助播流程直连），实际 {len(edges)} 条：{edges}"
        )


class TestGraphAnchors:
    """锚点 lint：图内引用的每个 .py 文件必须在登记表中，且其关键符号在源码存在。

    新增图锚点时同步扩展 ANCHOR_REGISTRY——未登记锚点一律红（防未验证引用混入）。
    """

    # 图内文件名（basename）-> (仓库相对路径, [必须存在的符号])
    ANCHOR_REGISTRY = {
        "playback_manager.py": (
            "utils/audio/playback_manager.py",
            ["is_realface_active", "_captions_push",
             "_play_backing_local", "backing_path", "push_full",
             "_CHOREO_MUTE_MAX_WAIT"],
        ),
        "keyword_hub.py": (
            "utils/keyword_hub.py",
            ["on_keyword", "on_gift"],
        ),
        "feature_handler.py": (
            "utils/handlers/feature_handler.py",
            ["on_song"],
        ),
        "choreographer.py": (
            "utils/orchestration/choreographer.py",
            ["_audio_enqueue"],
        ),
        "flowchart-detail.md": None,  # 文档引用，非代码锚点
    }

    def test_all_py_anchors_registered(self):
        """图内每个 `xxx.py:行号` 引用都必须在登记表中。"""
        refs = set(re.findall(r"([\w\-]+\.py):\d+", _mermaid_text()))
        unknown = refs - set(self.ANCHOR_REGISTRY)
        assert not unknown, (
            f"图内存在未登记的代码锚点 {sorted(unknown)}——"
            f"新增锚点须先经批次审查并扩展 TestGraphAnchors.ANCHOR_REGISTRY"
        )

    def test_anchor_symbols_exist(self):
        """登记表内每个代码锚点的关键符号必须仍在源码中。"""
        for basename, entry in self.ANCHOR_REGISTRY.items():
            if entry is None:
                continue
            relpath, symbols = entry
            src_path = REPO / relpath
            assert src_path.is_file(), f"图锚点文件不存在：{relpath}"
            src = src_path.read_text(encoding="utf-8", errors="replace")
            missing = [s for s in symbols if s not in src]
            assert not missing, (
                f"图锚点失效：{relpath} 中找不到符号 {missing}"
                f"——图注记已无法按符号追踪代码（识别中枢式重构后须同步修图）"
            )


class TestChoreoTopology:
    """v2.7 终版拓扑断言（2026-10-28 用户终版手改图定稿）。

    图语义：所有信息源（Capture/Idle/Timed/DynamicCopy/Filter）→ Keyword 中枢；
    Keyword → |关键词| Compile{动作编排}（识别即触发，与消息处理并行）；
    Sort → |权重&队列信息| Compile（优先级排序联动：多规则触发按权重定序，
    低权重触发经 queue 打断模式排队等待当前序列播完）；Compile 双出边——
    |需要口型|→AvatarAI（数字人服务，口型/面部修复/眼神修正热开关联动）、
    |不需口型|→Frame（纯画面序列直出，音频作画外音由系统播放流程消费）；
    已消费信息回传：Frame→lineout→|回传|AudioList（消费完成信息回传待播放
    音频列表——代码侧=QueueMixin report_consumed 消费回执落账+播放循环完成
    点后串行取下一条，2026-10-28 用户改定：回传目标由 Sort 改指 AudioList）。"""

    EDGES = (
        ("Keyword --> |关键词|Compile", "编排触发上级必须为关键词触发中枢"),
        ("Sort --> |权重&队列信息|Compile", "优先级排序必须向编排提供权重&队列信息（v2.6 用户终版边）"),
        ("Compile --> |需要口型|AvatarAI", "编排口型音频必须直达数字人服务（AvatarAI）"),
        ("Compile --> |不需口型|Frame", "编排纯画面必须直出画面帧（Frame，不经口型）"),
        ("lineout --> |回传|AudioList", "已消费信息必须回传音频队列（v2.7 用户终版回传子图；uc1b 语义澄清：回传=观测回执落账，不驱动下一消费——消费由播放循环自身串行推进）"),
        ("DynamicCopy --> |关键词直投·格式化条目|Compile", "T3 动态文案格式化条目关键词直投编排（跳过中枢子串识别，v2.10）"),
        # EventEF 入场/关注订阅边：用户 2026-11-05 手改图移除（图面简化——
        # 代码侧订阅不变，由 test_t4_entrance_follow_implemented 代码镜像承担）
    )

    # Compile 不允许的歧义形态：旧 Sort→Compile 裸边 / 标签漂移
    FORBIDDEN = (
        (r"^\s*Sort\s*-->\s*Compile\b", "Sort→Compile 无标签直连边——权重联动必须带 |权重&队列信息| 标签"),
        (r"^\s*Sort\s*-->\s*\|(?!权重&队列信息)[^|]+\|\s*Compile", "Sort→Compile 语义标签漂移（应为 权重&队列信息）"),
    )

    def test_choreo_edges(self):
        text = _graph_text()
        for needle, why in self.EDGES:
            assert needle in text, f"流程图缺失编排拓扑边「{needle}」——{why}"

    def test_choreo_no_ambiguous_edges(self):
        for pattern, why in self.FORBIDDEN:
            assert not re.search(pattern, _graph_text(), re.M), f"编排拓扑歧义边回归——{why}"

    def test_keyword_hub_trigger_chain(self):
        """代码侧镜像断言：中枢识别即触发编排，talk 源纳入编排订阅。

        （2026-10-30 过滤审查批次更新镜像：旧功能门控死结构 _TEXT_FEATURES
        "talk": (False, True) 随复读字段退役一并移除——2026-10-27 起 talk 与
        comment 同走 _recognize_text 无条件编排订阅，运行时行为由
        test_keyword_hub.py::test_talk_choreo_enabled 锁定。）"""
        hub = (REPO / "utils" / "keyword_hub.py").read_text(encoding="utf-8")
        assert "_match_choreo_keyword" in hub, "关键词中枢缺少编排匹配器"
        # talk 源（TEXT_SOURCES 含 talk）路由到 _recognize_text，其编排订阅无门控
        assert 'TEXT_SOURCES = ("comment", "talk")' in hub, "talk 源不在全量识别源"
        assert "_recognize_text(data, source)" in hub, "文本源未统一路由 _recognize_text"
        rt = hub[hub.index("def _recognize_text"):hub.index("def _recognize_gift")]
        # 2026-12-24 kw_loop 批次：调用带 data/source 透传（链锚载荷）
        assert "self._match_choreo_keyword(content, data, source)" in rt and "(False, True)" not in rt, (
            "talk 源功能集编排订阅被关闭——违背 v2.5 终版 Capture→Keyword→Compile 统一识别语义")

    def test_choreo_queue_mode_implemented(self):
        """代码侧镜像断言（v2.6）：queue 打断模式（低权重触发排队，序列播完出队）。"""
        engine_src = (REPO / "utils" / "orchestration" / "choreographer.py").read_text(
            encoding="utf-8")
        assert "pending_queue" in engine_src, "编排引擎缺少排队多槽 FIFO（Sort 权重联动落点）"
        cfg_src = (REPO / "utils" / "orchestration" / "config_model.py").read_text(
            encoding="utf-8")
        assert '"standard", "queue"' in cfg_src, "打断模式值域缺少 queue（排序联动语义）"

    def test_t4_entrance_follow_implemented(self):
        """代码侧镜像断言（v2.10 T4 实装 + 2026-11-06 三强制拆除批次反向）：
        entrance/follow 订阅点在位；三强制常量/节流退役（退役守卫形式，沿
        throttled/hold 退役断言先例——防复活）。"""
        cfg_src = (REPO / "utils" / "orchestration" / "config_model.py").read_text(
            encoding="utf-8")
        assert 'VALID_TRIGGER_TYPES = ("gift", "keyword", "song", "entrance", "follow", "dynamic_text")' in cfg_src, (
            "触发类型值域缺少 entrance/follow（T4 案例二）或 dynamic_text（2026-11-05 批次 d4）")
        assert "强制改判 queue" not in cfg_src, "强制 queue 残留——三强制拆除批次退役守卫"
        engine_src = (REPO / "utils" / "orchestration" / "choreographer.py").read_text(
            encoding="utf-8")
        assert "on_entrance" in (REPO / "utils" / "handlers" / "event_handler.py").read_text(
            encoding="utf-8"), "入场事件缺编排订阅点（感谢链同源）"
        assert "_CLAMPED_PRIORITY_TYPES" not in engine_src, "权重钳制常量复活——三强制拆除批次退役守卫"
        assert "ENTRANCE_FOLLOW_MIN_INTERVAL_S" not in engine_src, "类型节流常量复活——三强制拆除批次退役守卫"
        assert "两态取值路径" in engine_src or "priority_mapping" in engine_src, (
            "两态权重路径缺失（2026-11-06 拆除批次核心机制）")


class TestGraphHeader:
    """C7 图头断言：元数据两行在位（restore 回滚曾静默丢失图头，native Eng F2；
    2026-10-28 消费批次 P3（O8 撤音频/M3 回传补齐/M1 满载驱逐/O9 容差匹配）
    落码后随批次重落盘，版本升至 v2.9）。"""

    def test_version_line_present(self):
        """v2.12（2026-11-06 三强制拆除批次）；v2.11/v2.10/v2.9 历史行保留。"""
        assert "v2.12" in _graph_text(), "图头版本行（v2.12）缺失——疑 restore 回滚，须随批次重落盘"
        assert "v2.11" in _graph_text(), "图头 v2.11 历史行缺失——版本链断裂"
        assert "v2.10" in _graph_text(), "图头 v2.10 历史行缺失——版本链断裂"
        assert "v2.9" in _graph_text(), "图头 v2.9 历史行缺失——版本链断裂"

    def test_discipline_line_present(self):
        assert "改链必改图" in _graph_text(), "图头纪律行（改链必改图）缺失——疑 restore 回滚，须随批次重落盘"


class TestGraphSemanticDrift:
    """v2.13 图-码语义漂移守卫（2026-11-13 对齐批次 T4，Eng E1）。

    第四类回归断言面：批次落码未落图。断言形式=符号名/关键词（本文件口径
    「符号名为主、行号为辅」），节点扫描限 mermaid 块（_mermaid_text），
    不用整行精确匹配。
    """

    def test_d1_aggregation_retired(self):
        """D1 弹幕窗口聚合退役（ca5408e1）：代码侧 _DanmuAggregator 类定义不复存在
        （退役守卫形式，防复活）；图头 v2.13 行记录该语义。"""
        src = (REPO / "utils" / "danmaku_consumer.py").read_text(encoding="utf-8")
        assert "class _DanmuAggregator" not in src, (
            "弹幕窗口聚合器复活——聚合退役守卫红（退役决策 ca5408e1，用户实播验收）"
        )
        mermaid = _mermaid_text()
        assert "v2.13" in mermaid and "聚合退役" in mermaid, (
            "图头 v2.13 行缺少聚合退役语义注记——批次落码未落图"
        )

    def test_d2_blacklist_precedes_dedup(self):
        """D2 黑名单统一拦截先于限入/去重：代码镜像顺序断言（符号名定位
        process_data 源切片内 blacklist_handle 调用先于 is_data_repeat_in_limited_time，
        禁行号）+图面 Door/Filter 关键词断言（Door 行含黑名单、Filter 行不含）。"""
        src = (REPO / "utils" / "handlers" / "timer_handler.py").read_text(encoding="utf-8")
        block = src[src.index("def process_data"):src.index("def process_last_data")]
        assert "blacklist_handle" in block and "is_data_repeat_in_limited_time" in block, (
            "process_data 切片缺少黑名单/去重调用点——代码镜像断言前提失效，须重审本守卫"
        )
        assert block.index("blacklist_handle") < block.index("is_data_repeat_in_limited_time"), (
            "黑名单拦截不再先于限入去重——黑名单前置顺序漂移（图面 Door 表述随之失效）"
        )
        door_lines = [ln for ln in _mermaid_text().splitlines()
                      if "Door(" in ln]
        assert door_lines and "黑名单" in door_lines[0], (
            "Door 节点缺少黑名单前置表述（应含 黑名单拦截）——D2 图面漂移"
        )
        filter_lines = [ln for ln in _mermaid_text().splitlines()
                        if "Filter[" in ln]
        assert filter_lines, "图中找不到 Filter 节点"
        assert "黑名单" not in filter_lines[0], (
            "Filter 节点不应再承担黑名单表述（黑名单已前移 Door）——职责重划回退"
        )
