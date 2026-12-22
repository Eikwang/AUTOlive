# -*- coding: UTF-8 -*-
"""
闲时任务标签页模块
从 common_config.py 拆分而来

布局规范：
- 设置项用网格排布，组件宽度跟随列宽（width:100%）
- 开关+关联参数 为上下结构单元：开关在上，输入框在下
"""
from nicegui import ui
from typing import Dict, Any, Callable
from frontend.ui.components.config_helper import get_nested_value
from frontend.utils.common import textarea_data_change


def create_idle_time_task_tab(
    config: Dict[str, Any],
    theme_config: Dict[str, str],
    set_config_callback: Callable
):
    """创建闲时任务标签页"""
    card_css = theme_config.get("card", "")
    switch_internal_css = theme_config.get("switch_internal", "")

    # 导入自动绑定函数
    from frontend.utils.config_auto_save import create_auto_save
    _auto_save = create_auto_save(config, set_config_callback, tab_key="idle_time_task")

    with ui.card().style(card_css):
        ui.label('闲时任务')
        # 2026-12-02 布局调整：机制类型 / 触发长度 / 最小间隔 / 最大间隔
        # 四个参数一行并列（grid columns=4）
        with ui.grid(columns=4):
            with ui.column().style("width:100%;"):
                _auto_save(ui.select(
                    label='机制类型',
                    options={
                        '待合成消息队列更新闲时': '待合成消息队列更新闲时',
                        '待播放音频队列更新闲时': '待播放音频队列更新闲时',
                        '直播间无消息更新闲时': '直播间无消息更新闲时',
                    },
                    value=get_nested_value(config, "idle_time_task", "type")
                ).style("width:100%;").tooltip('闲时任务执行的逻辑'), ("idle_time_task", "type"))
            # 2026-11-17 前端布局全面调整批次（任务五：闲时触发参数合并）：
            # 原「待合成消息队列个数小于此值时触发」更名「触发闲时最小队列长度」
            # （config 键不变）；原「待播放音频队列个数小于此值时触发」
            # （min_audio_queue_len_to_trigger）UI 移除——后端两处读取点统一读
            # 本键（utils/task_scheduler.py），按机制类型约束对应队列
            # 2026-12-02：UI 显示名精简为「触发长度」（config 键不变）
            _auto_save(ui.input(label='触发长度',
                                value=get_nested_value(config, "idle_time_task", "min_msg_queue_len_to_trigger"),
                                placeholder='触发长度').style("width:100%;").tooltip(
                '队列长度小于等于该值视为空闲：机制类型为「待合成消息队列更新闲时」时约束待合成消息队列，'
                '为「待播放音频队列更新闲时」时约束待播放音频队列'),
                ("idle_time_task", "min_msg_queue_len_to_trigger"))
            _auto_save(ui.input(label='最小间隔', value=get_nested_value(config, "idle_time_task", "idle_time_min"), placeholder='最小间隔（秒）').style("width:100%;"), ("idle_time_task", "idle_time_min"))
            _auto_save(ui.input(label='最大间隔', value=get_nested_value(config, "idle_time_task", "idle_time_max"), placeholder='最大间隔（秒）').style("width:100%;"), ("idle_time_task", "idle_time_max"))
        with ui.grid(columns=3):
            with ui.column().style("width:100%;"):
                _auto_save(ui.switch('文案模式', value=get_nested_value(config, "idle_time_task", "copywriting", "enable")).style(switch_internal_css), ("idle_time_task", "copywriting", "enable"))
                _auto_save(ui.switch('随机文案', value=get_nested_value(config, "idle_time_task", "copywriting", "random")).style(switch_internal_css), ("idle_time_task", "copywriting", "random"))
                # 2026-12-22 批次：「关键词|文案」格式语义的用户可见提示——
                # 与动态文案同格式同语义（对齐 trends_copywriting T3/C2 提示先例）
                _auto_save(ui.textarea(label='文案列表', value=textarea_data_change(get_nested_value(config, "idle_time_task", "copywriting", "copy")), placeholder='文案列表，换行分隔').props('input-style="min-height: 16rem"').style("width:100%;").tooltip('每行一条文案，换行分隔；保存后即时生效。\n支持「关键词|文案」格式（与动态文案一致）：| 前关键词仅用于触发动作编排画面，| 后文案照常播报，文案内其它关键词不再识别（防多关键词误触发）；不带 | 的行走原有全链（[1|2] 随机段不受影响）。'), ("idle_time_task", "copywriting", "copy"), split_lines=True)
            with ui.column().style("width:100%;"):
                _auto_save(ui.switch('弹幕触发LLM模式', value=get_nested_value(config, "idle_time_task", "comment", "enable")).style(switch_internal_css), ("idle_time_task", "comment", "enable"))
                _auto_save(ui.switch('随机弹幕', value=get_nested_value(config, "idle_time_task", "comment", "random")).style(switch_internal_css), ("idle_time_task", "comment", "random"))
                _auto_save(ui.textarea(label='弹幕列表', value=textarea_data_change(get_nested_value(config, "idle_time_task", "comment", "copy")), placeholder='弹幕列表，换行分隔').props('input-style="min-height: 16rem"').style("width:100%;"), ("idle_time_task", "comment", "copy"), split_lines=True)
            with ui.column().style("width:100%;"):
                _auto_save(ui.switch('本地音频模式', value=get_nested_value(config, "idle_time_task", "local_audio", "enable")).style(switch_internal_css), ("idle_time_task", "local_audio", "enable"))
                _auto_save(ui.switch('随机本地音频', value=get_nested_value(config, "idle_time_task", "local_audio", "random")).style(switch_internal_css), ("idle_time_task", "local_audio", "random"))
                _auto_save(ui.textarea(label='本地音频路径列表', value=textarea_data_change(get_nested_value(config, "idle_time_task", "local_audio", "path")), placeholder='本地音频路径列表，换行分隔').props('input-style="min-height: 16rem"').style("width:100%;"), ("idle_time_task", "local_audio", "path"), split_lines=True)

    # 2026-12-02 布局调整：「刷新闲时计时的消息类型」拆为独立分块（独立 card）
    with ui.card().style(card_css):
        ui.label('刷新闲时计时的消息类型')
        with ui.row().style("align-items:center;gap:8px;flex-wrap:wrap"):
            idle_time_task_trigger_type_mapping = {"comment": "弹幕", "gift": "礼物", "entrance": "入场", "follow": "关注"}
            # 2026-10-31 闲时任务审查批次：四复选框此前后端零保存（纯展示）——
            # 聚合勾选状态落盘 idle_time_task.trigger_type 数组，消费方为
            # my_global.idle_time_auto_clear（process_data 消息到达重置闲时计时）
            trigger_checkboxes = {}

            def _sync_trigger_types():
                selected = [t for t, cb in trigger_checkboxes.items() if cb.value]
                if isinstance(config, dict):
                    config.setdefault("idle_time_task", {})["trigger_type"] = selected
                try:
                    set_config_callback("idle_time_task", "trigger_type", value=selected)
                except Exception as ex:
                    print(f"保存配置失败: {ex}")

            for trigger_type, trigger_label in idle_time_task_trigger_type_mapping.items():
                cb = ui.checkbox(text=trigger_label, value=trigger_type in (get_nested_value(config, "idle_time_task", "trigger_type") or []))
                trigger_checkboxes[trigger_type] = cb
                cb.on_value_change(lambda e: _sync_trigger_types())
