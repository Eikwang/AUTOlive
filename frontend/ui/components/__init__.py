"""
UI组件模块
包含可复用的UI组件
"""
from nicegui import ui
from typing import Any, Callable, Dict, List, Optional

# 导入配置辅助工具
from .config_helper import get_nested_value, safe_get_theme_config

# 导入所有组件
from .theme import ThemeManager
from .search import SearchFilter
from .control_buttons import ControlButtons
from .login import LoginForm
from .expansion import ExpansionPanel


class FormField:
    """表单字段组件 - 统一输入框宽度规范：sm=150px / md=250px / lg=400px"""

    # 输入框宽度三档（与 design_tokens.INPUT_WIDTH_* 保持一致）
    WIDTH_SM = "150px"
    WIDTH_MD = "250px"
    WIDTH_LG = "400px"

    @staticmethod
    def _attach_blur_save(component, on_change: Optional[Callable]) -> None:
        """失焦兜底保存（"填完没自动保存"修复 2026-10-20）。

        NiceGUI input/textarea/select 的值上报默认在 blur 时触发——填完直接关页/
        断连（直播场景常见）时 blur 未发、值丢失。失焦时把组件当前值重放一次
        on_change（幂等：值未变时 set_config 的旧值比较/内存写代价可忽略）。
        与 config_auto_save.auto_bind 的 blur 兜底同批引入，覆盖全部 FormField 系输入。
        """
        if on_change is None:
            return

        def _on_blur(_e):
            try:
                current = component.value
            except Exception:
                return
            if current is None:
                return
            try:
                on_change(type("V", (), {"value": current})())
            except Exception:
                pass

        on_registrar = getattr(component, "on", None)
        if callable(on_registrar):
            try:
                on_registrar("blur", _on_blur)
            except Exception:
                pass

    @staticmethod
    def _extract_width(style: Optional[str], default: str = "250px") -> str:
        """
        从 style 字符串中提取宽度值。

        使用负向后顾断言排除 min-width/max-width；
        仅匹配数字+单位（px/%），不匹配 var() 等函数值。

        Args:
            style: 样式字符串
            default: 未匹配时的默认宽度

        Returns:
            宽度值字符串
        """
        if style and "width" in style:
            import re
            w = re.search(r'(?<![-\w])width:\s*([0-9]+(?:\.[0-9]+)?(?:px\b|%))', style)
            if w:
                return w.group(1)
        return default

    @staticmethod
    def create_input(
        label: str,
        value: str = "",
        placeholder: str = "",
        on_change: Optional[Callable] = None,
        width: str = "250px",
        tooltip: Optional[str] = None,
        style: Optional[str] = None,
        **kwargs
    ):
        """
        创建输入框

        Args:
            label: 标签文本
            value: 初始值
            placeholder: 占位符
            on_change: 值变化事件处理函数
            width: 宽度
            tooltip: 提示信息
        """
        # 从 style 参数中提取宽度
        width = FormField._extract_width(style, width)
        input_field = ui.input(
            label=label,
            value=value,
            placeholder=placeholder,
            on_change=on_change
        ).style(f"width:{width};")

        if tooltip:
            input_field.tooltip(tooltip)

        FormField._attach_blur_save(input_field, on_change)

        return input_field

    @staticmethod
    def create_select(
        label: str,
        options: Dict[str, str],
        value: str = "",
        on_change: Optional[Callable] = None,
        width: str = "250px",
        tooltip: Optional[str] = None,
        style: Optional[str] = None,
        use_input: bool = False,
        **kwargs
    ):
        """
        创建下拉选择框

        Args:
            label: 标签文本
            options: 选项字典
            value: 初始值
            on_change: 值变化事件处理函数
            width: 宽度
            tooltip: 提示信息
            use_input: 可搜索下拉（with_input，键入关键字过滤选项；
                       长列表场景应开启，如音色/模型/设备清单）
        """
        # 从 style 参数中提取宽度
        width = FormField._extract_width(style, width)

        # 处理空 options 或 value 不在 options 中的情况
        if not options:
            options = {}
        if value is not None and str(value) not in options:
            # 将 value 添加到 options 中
            options[str(value)] = str(value)

        select_field = ui.select(
            label=label,
            options=options,
            value=value,
            on_change=on_change,
            with_input=use_input,
        ).style(f"width:{width};")

        if tooltip:
            select_field.tooltip(tooltip)

        FormField._attach_blur_save(select_field, on_change)

        return select_field
    

    @staticmethod
    def create_switch(
        label: str,
        value: bool = False,
        on_change: Optional[Callable] = None,
        **kwargs
    ):
        """
        创建开关

        Args:
            label: 标签文本
            value: 初始值
            on_change: 值变化事件处理函数
        """
        switch_field = ui.switch(
            text=label,
            value=value,
            on_change=on_change
        )
        return switch_field

    @staticmethod
    def create_textarea(
        label: str,
        value: str = "",
        placeholder: str = "",
        on_change: Optional[Callable] = None,
        rows: int = 3,
        width: str = "100%",
        style: Optional[str] = None,
        tooltip: Optional[str] = None,
        **kwargs
    ):
        """
        创建文本区域
        
        Args:
            label: 标签文本
            value: 初始值
            placeholder: 占位符
            on_change: 值变化事件处理函数
            rows: 行数
        """
        textarea_field = ui.textarea(
            label=label,
            value=value,
            placeholder=placeholder,
            on_change=on_change
        ).props(f'rows={rows}')
        FormField._attach_blur_save(textarea_field, on_change)
        return textarea_field
    
    @staticmethod
    def create_number(
        label: str,
        value: float = 0,
        min_value: Optional[float] = None,
        max_value: Optional[float] = None,
        step: float = 1,
        on_change: Optional[Callable] = None,
        width: str = "150px",
        tooltip: Optional[str] = None,
        style: Optional[str] = None,
    ):
        """
        创建数字输入框

        Args:
            label: 标签文本
            value: 初始值
            min_value: 最小值
            max_value: 最大值
            step: 步长
            on_change: 值变化事件处理函数
            width: 宽度
            tooltip: 提示信息
            style: 样式串（可携带 width:...）
        """
        # 从 style 参数中提取宽度
        width = FormField._extract_width(style, width)
        props = {}
        if min_value is not None:
            props['min'] = min_value
        if max_value is not None:
            props['max'] = max_value

        def _guarded_change(e):
            # ui.number 清空时 e.value 为 None（数字输入统一改造 2026-12-08）：
            # 跳过落盘，避免 int(None) 异常或把 None 写进 config
            if e.value is None:
                return
            if on_change:
                on_change(e)

        number_field = ui.number(
            label=label,
            value=value,
            step=step,
            on_change=_guarded_change if on_change else None,
            format='%d' if step >= 1 else '%.2f'
        ).style(f"width:{width};")

        if props:
            number_field.props(' '.join(f'{k}={v}' for k, v in props.items()))

        if tooltip:
            number_field.tooltip(tooltip)

        FormField._attach_blur_save(number_field, _guarded_change if on_change else None)

        return number_field


class CardContainer:
    """卡片容器组件"""

    @staticmethod
    def create(
        title: str,
        content_func: Callable,
        css: str = ""
    ):
        """
        创建卡片容器

        Args:
            title: 卡片标题
            content_func: 内容创建函数
            css: CSS样式
        """
        from frontend.styles.design_tokens import title_style
        with ui.card().style(css):
            ui.label(title).style(title_style("card"))
            content_func()


class ButtonGroup:
    """按钮组组件"""
    
    @staticmethod
    def create_horizontal(
        buttons: List[Dict[str, Any]],
        css: str = ""
    ):
        """
        创建水平按钮组
        
        Args:
            buttons: 按钮配置列表
            css: CSS样式
        """
        with ui.row().style(css):
            for btn_config in buttons:
                ui.button(
                    btn_config.get('text', ''),
                    on_click=btn_config.get('on_click')
                ).props(btn_config.get('props', ''))


class NotificationHelper:
    """通知助手"""
    
    @staticmethod
    def success(message: str, position: str = "top"):
        """成功通知"""
        ui.notify(position=position, type="positive", message=message)
    
    @staticmethod
    def error(message: str, position: str = "top"):
        """错误通知"""
        ui.notify(position=position, type="negative", message=message)
    
    @staticmethod
    def warning(message: str, position: str = "top"):
        """警告通知"""
        ui.notify(position=position, type="warning", message=message)
    
    @staticmethod
    def info(message: str, position: str = "top"):
        """信息通知"""
        ui.notify(position=position, type="info", message=message)


# 导出所有组件
__all__ = [
    'FormField',
    'CardContainer',
    'ButtonGroup',
    'NotificationHelper',
    'ThemeManager',
    'SearchFilter',
    'ControlButtons',
    'LoginForm',
    'ExpansionPanel',
    'get_nested_value',
    'safe_get_theme_config',
]