# -*- coding: UTF-8 -*-
"""
过滤标签页模块
从 common_config.py 拆分而来

布局规范：
- 设置项用最多 3 列网格排布，组件宽度跟随列宽（width:100%）
- 开关+关联参数 为上下结构单元：开关在上，输入框在下
"""
from nicegui import ui
from typing import Dict, Any, Callable
from frontend.ui.components.config_helper import get_nested_value


def create_filter_config_tab(
    config: Dict[str, Any],
    theme_config: Dict[str, str],
    set_config_callback: Callable
):
    """创建过滤标签页"""
    card_css = theme_config.get("card", "")
    switch_internal_css = theme_config.get("switch_internal", "")

    # 导入自动绑定函数
    from frontend.utils.config_auto_save import create_auto_save
    _auto_save = create_auto_save(config, set_config_callback, tab_key="filter_config")

    with ui.card().style(card_css):
        ui.label('过滤')

        # ---------- 过滤总开关（UI-16 批次 R3：参数页开关已移除） ----------
        # 总开关迁至二级菜单（enable_paths.py 注册 filter_config →
        # filter.filter_master_enable）；D-24 关闭二次确认由 layout.py
        # per-path 确认注册表（CONFIRM_CLOSE_PATHS）承接，防呆语义不变。
        # 键名与消费语义（关闭后本页全部过滤逻辑失效含违禁词过滤）保持不变。

        ui.separator()
        # 长度限制（UI-16 二轮验收任务 16：两个独立开关移至下方违禁词组同排；
        # 2026-10-30 过滤审查批次：六前缀后缀配置（弹幕/LLM 触发与过滤前后缀）
        # 退役移除——后端零消费点，语义由词表/违禁/语言过滤承担）
        with ui.grid(columns=3):
            _auto_save(ui.input(label='最大单词数', placeholder='最长阅读的英文单词数（空格分隔）', value=get_nested_value(config, "filter", "max_len")).style("width:100%;").tooltip('最长阅读的英文单词数（空格分隔），超限自动截断只保留设定值'), keys=("filter", "max_len"))
            _auto_save(ui.input(label='最大字符数', placeholder='最长阅读的字符数，双重过滤，避免溢出', value=get_nested_value(config, "filter", "max_char_len")).style("width:100%;").tooltip('最长阅读的字符数，超限自动截断只保留设定值，双重过滤避免溢出'), keys=("filter", "max_char_len"))
            # 违禁词替换（2026-12-08 用户裁决：移至长度限制同排并列）
            _auto_save(ui.input(label='违禁词替换', value=get_nested_value(config, "filter", "badwords", "replace"), placeholder='在不丢弃违禁语句的前提下，将违禁词替换成此项的文本').style("width:100%;").tooltip('在不丢弃违禁语句的前提下，将违禁词替换成此项的文本'), keys=("filter", "badwords", "replace"))

        # 违禁词过滤组（四开关同一行并列——违禁词过滤/违禁语句丢弃/用户名数字
        # 转文字/弹幕表情过滤；关联参数在开关行下方）
        with ui.row().style("align-items:center; gap:16px; flex-wrap:wrap;"):
            _auto_save(ui.switch('违禁词过滤', value=get_nested_value(config, "filter", "badwords", "enable")).style(switch_internal_css), keys=("filter", "badwords", "enable"))
            _auto_save(ui.switch('违禁语句丢弃', value=get_nested_value(config, "filter", "badwords", "discard")).style(switch_internal_css), keys=("filter", "badwords", "discard"))
            _auto_save(ui.switch('用户名数字转文字', value=get_nested_value(config, "filter", "username_convert_digits_to_chinese")).style(switch_internal_css).tooltip('开启后先过滤用户名中的表情、特殊字符和非回复语言文字（保留集按「通用配置-回复语言」，中文恒保留；如回复语言=中文时仅保留中文字符），再将数字转为文字（如"爱国*122"→"爱国一二二"）；全部被过滤时以"观众"替代'), keys=("filter", "username_convert_digits_to_chinese"))
            _auto_save(ui.switch('弹幕表情过滤', value=get_nested_value(config, "filter", "emoji")).style(switch_internal_css).tooltip('过滤弹幕中的表情（[爱心]、emoji）、特殊字符及非中英日韩文字，只保留可念文字'), keys=("filter", "emoji"))
        # 违禁词/违禁拼音直编（2026-12-08 用户裁决：对齐 TTS 页念法纠正模式——
        # textarea 直读直写词表文件，不再展示路径输入；目标文件沿用 config
        # path/bad_pinyin_path 现有键值，后端零改动，mtime 缓存热加载即时生效）
        # 保存可靠性（同念法纠正批次）：失焦保存 + 空内容防误清空 + 原子写
        def _read_word_file(path: str) -> str:
            try:
                with open(path, encoding="utf-8") as f:
                    return f.read()
            except OSError:
                return ""

        def _save_word_file(path_key: str, box, label: str):
            path = str(get_nested_value(config, "filter", "badwords", path_key) or "").strip()
            if not path:
                ui.notify(position="top", type="warning", timeout=8,
                          message=f"{label}：config 未配置词表文件路径（filter.badwords.{path_key}），未保存")
                return
            content = box.value or ""
            if not content.strip():
                ui.notify(position="top", type="warning", timeout=8,
                          message=f"{label}：编辑区为空未保存（防误清空词表）；如确需清空请手动编辑词表文件")
                return
            import os as _os
            import tempfile
            _dir = _os.path.dirname(_os.path.abspath(path)) or "."
            fd, tmp = tempfile.mkstemp(dir=_dir, suffix=".tmp")
            with _os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            _os.replace(tmp, path)
            ui.notify(position="top", type="positive", timeout=6,
                      message=f"{label}已保存（{len([ln for ln in content.splitlines() if ln.strip()])} 行）——运行中下一条弹幕即生效")

        # 大词表不全量载入网页编辑器（>20 万字符时初始显示置空+提示，
        # 直接粘贴新词表保存即整体覆盖原文件；原文件在首次保存前保持不动）
        _BADWORDS_INLINE_LIMIT = 200_000
        _badwords_path = str(get_nested_value(config, "filter", "badwords", "path") or "")
        _pinyin_path = str(get_nested_value(config, "filter", "badwords", "bad_pinyin_path") or "")
        _badwords_initial = _read_word_file(_badwords_path) if _badwords_path else ""
        _badwords_truncated = len(_badwords_initial) > _BADWORDS_INLINE_LIMIT
        if _badwords_truncated:
            _badwords_initial = ""

        with ui.grid(columns=2):
            _badwords_box = ui.textarea(
                label='违禁词表（每行一个，直接编辑保存）',
                value=_badwords_initial,
                placeholder='每行一个违禁词；粘贴你的词表后失焦即保存（整体覆盖词表文件）',
            ).props('input-style="min-height: 10rem"').style("width:100%;").tooltip(
                '直读直写 config 词表文件（filter.badwords.path，默认 data/badwords.txt），'
                '无需填写路径；失焦即保存，运行中下一条弹幕即生效（mtime 缓存热加载）。' +
                ('当前词表较大（>20 万字符）未载入网页编辑器，粘贴新词表保存即整体覆盖；' if _badwords_truncated else '') +
                '空内容不落盘（防误清空）')
            _pinyin_box = ui.textarea(
                label='违禁拼音表（每行一个，同音变体检测）',
                value=_read_word_file(_pinyin_path) if _pinyin_path else "",
                placeholder='每行一个违禁词的拼音词；仅「违禁语句丢弃」开启时生效',
            ).props('input-style="min-height: 10rem"').style("width:100%;").tooltip(
                '直读直写 config 拼音词表文件（filter.badwords.bad_pinyin_path，默认 data/违禁拼音.txt），'
                '无需填写路径；失焦即保存，运行中下一条弹幕即生效；空内容不落盘（防误清空）')

        _badwords_box.on('blur', lambda: _save_word_file("path", _badwords_box, "违禁词表"))
        _pinyin_box.on('blur', lambda: _save_word_file("bad_pinyin_path", _pinyin_box, "违禁拼音表"))
