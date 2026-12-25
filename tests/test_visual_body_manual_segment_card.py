# -*- coding: utf-8 -*-
"""手动切换画面独立版块守卫（2026-12-25 用户需求批）。

用户原话：调整「数字人-画面设置-推理配置」中的「手动切换画面」选项——
独立为一个配置版块；原片段名称输入框改为选择框，可选内容=动作编排素材库
的「主线」片段。

锁定面（源码级——UI 页无法 headless 实例化，沿
test_digital_human_integration.TestFrontendIntegration 先例）：
- 独立版块：手动切换画面卡在推理配置 expansion 之外（自有卡片节锚）
- 选择框：文本输入框退役，create_select 承载；选项源=webui /realface_materials
  类型过滤 main；显示名/目录名分层（显示显示名、提交目录名，#3 约定）
- F7 编排互锁确认弹窗与 /segment/switch 提交链保留
"""
import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _src(rel_path: str) -> str:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with io.open(os.path.join(root, rel_path), 'r', encoding='utf-8') as f:
        return f.read()


def _visual_body_src() -> str:
    return _src("frontend/ui/tabs/visual_body.py")


def test_manual_switch_is_own_card():
    """独立版块：手动切换画面自成一卡（卡片 4 节锚），不再寄居推理配置
    expansion 内；旧文本输入框退役。"""
    src = _visual_body_src()
    assert "卡片 4：手动切换画面" in src
    # 旧形态退役：文本输入框变量与其行内布局不再存在
    assert "segment_switch_input" not in src
    assert "手动切换画面段（段名" not in src
    # 新选择框控件在场
    assert "segment_switch_select" in src


def test_manual_switch_outside_inference_expansion():
    """版块独立性：手动切换画面卡位于推理配置 expansion 节之后（同文件后文）
    ——源码顺序守卫（expansion 内不再有切换控件）。"""
    src = _visual_body_src()
    expansion_pos = src.find('ui.expansion(\n            "推理配置')
    assert expansion_pos != -1
    card4_pos = src.find("卡片 4：手动切换画面")
    assert card4_pos > expansion_pos
    # expansion 源码段（至下一个卡片节锚）内不含切换控件
    next_card = src.find("卡片 4：手动切换画面")
    expansion_block = src[expansion_pos:next_card]
    assert "segment_switch" not in expansion_block


def test_manual_switch_select_from_main_materials():
    """输入框 → 选择框：选项=素材库主线片段（type 严格过滤 + 显示名映射 +
    画外音标注）。"""
    src = _visual_body_src()
    # 选择框承载（FormField.create_select）且开启键入过滤
    select_pos = src.find("segment_switch_select = FormField.create_select")
    assert select_pos != -1
    assert "use_input=True" in src[select_pos:select_pos + 400]
    # 选项数据源：webui 素材清单端点 + 严格主线类型过滤
    assert "/realface_materials" in src
    assert 'it.get("type")' in src
    assert '"main"' in src
    # 显示名/目录名分层：label 用 display（空回退目录名），value=segment 目录名
    assert 'it.get("display")' in src
    assert 'it.get("segment")' in src
    # 心跳刷新 + 签名比对（清单未变不重写 options）
    assert "_refresh_manual_segment_options" in src
    assert "_manual_seg_opts_sig" in src


def test_manual_switch_submit_chain_preserved():
    """提交链与 F7 互锁保留：/segment/switch + 编排 active 确认弹窗。"""
    src = _visual_body_src()
    assert "/segment/switch" in src
    assert "_choreo_status_cache" in src
    assert "仍要切换" in src
