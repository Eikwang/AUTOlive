"""音频条目优先级单一判定（2026-11-05 编排优化批次 T2/e2）。

priority_override 是编排音频通道的显式权重载体（O7 编排插队=500）。
有效权重判定收敛到本模块——playback_manager / queue_manager /
builtin_play_center 三处统一调用（防三份拷贝漂移，eng Section 1 红旗 6
「一事两法」根治点）。

2026-11-15 批次：999 特殊机制（暂停/续播/让位/单实例）已整体退役，
reread_top_priority 改映射 500（保持最高顺位，脱离 999 域）；有效权重
即纯排序权重，barge-in 打断/泛化让位语义见 playback_manager 与
queue_manager。

判定语义：
- 有效权重 = priority_override（可整型化时）优先，否则 filter.priority_mapping
  按条目 type 取值；均不可得 = None（未识别）。
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# 类型策略表（2026-11-30 队列规格对齐批次·义务：权重序与类型策略分层，
# CEO voice 发现 6/8 + Eng A2/S2 表驱动收编）。
#
# 「类型策略」= 该类型在队列域的行为标志，与 filter.priority_mapping（权重
# 序配置，用户可调）分立为两个显式结构——新类型接入只加表行不加 if 特判。
# 首版为代码内静态常量（Eng S2 裁决）；若后续开放配置，仿
# playback_manager._SONG_TIMING_SPECS 范围校验+回退默认+60s 冷却告警。
#
# 字段语义（计数域=message_queue 同型编组 + _inline_groups_inflight 同型
# 并集——编组占位内联化后在产编组不在任何队列，仅数队列会双计/漏计）：
#   replace_exempt   恒定同类型替换豁免（点歌=设计明确豁免保持队列；文案=
#                    特殊队列语义；key_mapping=按键域）——queue_manager.
#                    _replace_exempt_entry 读此标志
#   song_slice       背景流切片（song 切片段/文案分段）分账豁免标记族，
#                    满载/门控/让位三处经 _is_bg_slice_entry 单源判定
#   preemptible      消费中允许段边界插队（文案=唯一 True——规格关键点三）
#
# 未登记类型 = 全 False 默认（普通消息语义：参与替换、占容量、不可插队）。
# ---------------------------------------------------------------------------
TYPE_POLICIES = {
    "song":              {"replace_exempt": True,  "song_slice": True,  "preemptible": False},
    "trends_copywriting": {"replace_exempt": True, "song_slice": True,  "preemptible": True},
    "key_mapping":       {"replace_exempt": True,  "song_slice": False, "preemptible": False},
}


def type_policy(type_name):
    """类型策略读侧（未登记类型返回全 False 默认 dict——不抛，热路径安全）。"""
    return TYPE_POLICIES.get(type_name,
                             {"replace_exempt": False, "song_slice": False,
                              "preemptible": False})


def entry_priority(item, priority_mapping):
    """条目有效权重：priority_override 优先于类型映射表；不可得返回 None。

    与 queue_manager._entry_priority / builtin_play_center._item_priority 的
    既有语义逐点保真：override 存在但不可整型化时回落类型映射；未识别 type
    返回 None（队尾语义由各调用方承担）。
    """
    ov = item.get("priority_override") if isinstance(item, dict) else None
    if ov is not None:
        try:
            return int(ov)
        except (TypeError, ValueError):
            pass
    if not isinstance(priority_mapping, dict):
        return None
    p = priority_mapping.get(item.get("type") if isinstance(item, dict) else None)
    if p is None:
        return None
    try:
        return int(p)
    except (TypeError, ValueError):
        return None


def voice_queue_max_len(config) -> int:
    """voice_tmp_path_queue 普通容量上限的单一防御读侧（2026-12-15 审查批 T6）。

    键缺失/None/非法值一律回退默认 100（对齐 config.example.json）；字符串
    数值按字面解析（config_auto_save 不做类型转换、本仓库存在字符串落盘惯例，
    与 queue_manager._mq_replace_same_priority 同族防御）。历史缺陷：四处读侧
    直接 int(config.get(...))，键缺失（旧版/手写配置、测试 harness _FakeConfig）
    即 int(None) TypeError 崩溃——_abandon_song_overflow_locked 崩溃链隔离实
    证见 docs/三模块底层审查报告-2026-12-15.md F7-1。各调用点的 max(2, ...)等
    本地下限语义保持不变（本函数只负责"取到合法整数"）。
    """
    try:
        v = config.get("filter", "voice_tmp_path_queue_max_len")
    except Exception:
        return 100
    if v is None:
        return 100
    try:
        return int(v)
    except (TypeError, ValueError):
        return 100
