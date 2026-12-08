# -*- coding: UTF-8 -*-
"""
助播标签页模块
从 webui-bak.py 的 assistant_anchor_page 拆分而来

布局规范：
- 设置项用最多 3 列网格排布，组件宽度跟随列宽（width:100%）
- 开关+关联参数 为上下结构单元：开关在上，输入框在下

/autoplan main-20261026-214845 批次 T5/T7：
- 触发类型 v2 十项枚举（AI对话/聊天/念弹幕/礼物/入场/关注/定时任务/闲时任务/
  积分/点歌；复读归拢"聊天"，三项移除）——checkbox 补落盘（修 F2：原实现无
  _auto_save 无 on_value_change，勾选重启即失效）
- "聊天"副标题：含聊天页消息与复读内容（native CEO 3.4）
- 音色下拉对齐主链 audio_synthesis_type 选项集（gpt_sovits/edge_tts 规范值）
- 文本匹配格式下拉退役 json 项（F6 实证两格式同一加载器；存量经 settings
  迁移为 text）——唯一格式=一问一答 TXT（问题|答案）
- 路由观测面板退役（2026-10-31 助播审查批次：纯内存态调试面板且原路决策
  从不记录——观测核心"所配即所行"验证残缺，按用户裁决全链移除）
"""
from nicegui import ui
from typing import Dict, Any, Callable

from frontend.ui.components.config_helper import get_nested_value
from frontend.utils.common import textarea_data_change


def create_assistant_anchor_tab(
    config: Dict[str, Any],
    theme_config: Dict[str, str],
    set_config_callback: Callable
):
    """创建助播标签页"""
    card_css = theme_config.get("card", "")
    switch_internal_css = theme_config.get("switch_internal", "")

    # 导入自动绑定函数
    from frontend.utils.config_auto_save import create_auto_save
    _auto_save = create_auto_save(config, set_config_callback, tab_key="assistant_anchor")

    # 音频合成类型选项（T5：对齐主链 audio_synthesis_type 选项集——tts.py D-19
    # 同一选项族；规范值 gpt_sovits/edge_tts，运行时 E-E1 规范化回落兜底）
    audio_synthesis_type_options = {
        'gpt_sovits': 'GPT-SoVITS',
        'edge_tts': 'edge-tts',
    }

    with ui.grid(columns=3):
        with ui.column().style("width:100%;"):
            _auto_save(ui.input(label='助播名', value=get_nested_value(config, "assistant_anchor", "username"), placeholder='助播的用户名').style("width:100%;"), ("assistant_anchor", "username"))
        _audio_syn_val = get_nested_value(config, "assistant_anchor", "audio_synthesis_type")
        _audio_syn_options = dict(audio_synthesis_type_options)
        if _audio_syn_val and _audio_syn_val not in _audio_syn_options:
            # 存量非法值保留展示（运行时回落主链音色，E-E1），修正后自动落盘
            _audio_syn_options[_audio_syn_val] = f"{_audio_syn_val}（非法值，请改选）"
        _auto_save(ui.select(
            label='语音合成（助播音色）',
            options=_audio_syn_options,
            value=_audio_syn_val
        ).style("width:100%;"), ("assistant_anchor", "audio_synthesis_type"))

    # 触发类型（v2 十项枚举；2026-12-08 用户裁决：布尔按钮五列两行——
    # checkbox+副标题退役，改"文字左对齐+布尔按钮居文字后方"，按钮右缘对齐；
    # 原副标题语义保留为按钮 tooltip；落盘逻辑不变：整表重建写 assistant_anchor.type）
    with ui.card().style(card_css):
        ui.label("触发类型（开启后该类信息走助播流程：助播 TTS 合成并系统消费，与数字人并行）")
        # (config 值, 显示文案, tooltip)——复读归拢"聊天"（D2 终门 uc1a）
        assistant_anchor_type_list = [
            ("ai_chat", "AI对话", "弹幕由助播播报：助播知识库优先，未命中走 LLM"),
            ("chat", "聊天", "含聊天页消息与复读内容（复读不再抢占数字人）"),
            ("read_comment", "念弹幕", "念弹幕功能的播报由助播播出"),
            ("gift", "礼物", "礼物答谢文案由助播播出"),
            ("entrance", "入场", "入场欢迎文案由助播播出"),
            ("follow", "关注", "关注答谢文案由助播播出"),
            ("schedule", "定时任务", "定时任务消息由助播播出"),
            ("idle_time_task", "闲时任务", "闲时任务文本消息由助播播出"),
            ("integral", "积分", "积分查询回复由助播播出"),
            ("song", "点歌", "点歌匹配结果文案由助播播出（歌曲音频走编排）"),
        ]
        _current_types = set(str(t) for t in (get_nested_value(config, "assistant_anchor", "type") or []))
        _type_states: Dict[str, bool] = {t: (t in _current_types) for t, _l, _tip in assistant_anchor_type_list}
        _type_btns: Dict[str, Any] = {}

        def _persist_types():
            """按钮态落盘：整表重建写回 assistant_anchor.type（窄端点链）。"""
            checked = [t for t, v in _type_states.items() if v]
            set_config_callback("assistant_anchor", "type", value=checked)

        def _apply_type_btn(_t: str):
            """按钮视觉态：开启=主色实心+对勾，关闭=灰描边+空心圈。"""
            _b = _type_btns[_t]
            if _type_states[_t]:
                _b.props(remove='outline color=grey-7 icon=radio_button_unchecked')
                _b.props('color=primary icon=check')
            else:
                _b.props(remove='color=primary icon=check')
                _b.props('outline color=grey-7 icon=radio_button_unchecked')

        def _on_type_toggle(_t: str):
            _type_states[_t] = not _type_states[_t]
            _apply_type_btn(_t)
            _persist_types()

        with ui.grid(columns=5):
            # 布局（2026-12-08 用户裁决三轮）：文字并入按钮——外框连同文字整体
            # 包裹；开启=主色实心+对勾+文字高亮（白），关闭=灰描边+文字灰；
            # 功能组之间靠 grid 默认列间隔
            for _t, _label, _tip in assistant_anchor_type_list:
                _b = ui.button(
                    _label,
                    on_click=lambda _t=_t: _on_type_toggle(_t),
                ).props('dense no-caps').style(
                    # 2026-12-08 完工批次：按钮文字 +1 字号并加粗（600），
                    # 与整体按钮设计对齐——开启时白字加粗更醒目
                    'width:100%;'
                    'font-size: calc(var(--font-size-body) + 1px);'
                    'font-weight: var(--font-weight-title);')
                _b.tooltip(_tip)
                _type_btns[_t] = _b
                _apply_type_btn(_t)

    # 文本匹配（唯一格式=一问一答：问题|答案；json 项已退役——F6 实证
    # 两格式历来同一管道行加载器，存量 format=json 经 settings 迁移为 text）
    with ui.grid(columns=3):
        with ui.column().style("width:100%;"):
            _auto_save(ui.switch('启用助播文本知识库', value=get_nested_value(config, "assistant_anchor", "local_qa", "text", "enable")).style(switch_internal_css), ("assistant_anchor", "local_qa", "text", "enable"))
            _auto_save(ui.input(label='文本最低相似度', value=get_nested_value(config, "assistant_anchor", "local_qa", "text", "similarity"), placeholder='最低文本匹配相似度').style("width:100%;"), ("assistant_anchor", "local_qa", "text", "similarity"))

    # 文本问答数据（2026-10-31 本地问答审查批次：file_path 迁移为前端直编
    # +实时保存，与本地问答页同构——每行一条：问题|答案）
    _auto_save(ui.textarea(
        label='文本问答数据',
        value=textarea_data_change(get_nested_value(config, "assistant_anchor", "local_qa", "text", "data")),
        placeholder='一问一答，每行一条：问题|答案'
    ).props('input-style="min-height: 16rem"').style("width:100%;").tooltip(
        '每行一条：问题|答案；同答案多问法写多行'
    ), ("assistant_anchor", "local_qa", "text", "data"), split_lines=True)

    # 音频匹配（匹配问题→目录内音频文件标题，命中直接播放该音频）
    with ui.grid(columns=3):
        with ui.column().style("width:100%;"):
            _auto_save(ui.switch('启用助播音频匹配', value=get_nested_value(config, "assistant_anchor", "local_qa", "audio", "enable")).style(switch_internal_css), ("assistant_anchor", "local_qa", "audio", "enable"))
            _auto_save(ui.select(
                label='匹配档位',
                options={'包含关系': '包含关系（精确+包含）', '相似度匹配': '相似度匹配（精确+包含+相似度）'},
                value=get_nested_value(config, "assistant_anchor", "local_qa", "audio", "type")
            ).style("width:100%;"), ("assistant_anchor", "local_qa", "audio", "type"))
            _auto_save(ui.input(label='音频存储路径', value=get_nested_value(config, "assistant_anchor", "local_qa", "audio", "file_path"), placeholder='本地问答音频文件存储路径').style("width:100%;"), ("assistant_anchor", "local_qa", "audio", "file_path"))
            _auto_save(ui.input(label='音频最低相似度', value=get_nested_value(config, "assistant_anchor", "local_qa", "audio", "similarity"), placeholder='最低音频匹配相似度').style("width:100%;"), ("assistant_anchor", "local_qa", "audio", "similarity"))
