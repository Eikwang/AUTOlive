from frontend.ui.components.config_helper import get_nested_value
"""
UI布局模块
负责创建主界面布局
"""
import asyncio
import json
from pathlib import Path

from nicegui import app, ui
from typing import Dict, Any, Optional

from frontend.config.enable_paths import ENABLE_PATHS
from frontend.ui.components.service_status import ServiceStatusStrip
from utils.my_log import logger

# ============ 品牌 LOGO 静态资源（2026-12-08 分发批次） ============
# 侧边栏横幅由文字「AUTOlive」换为品牌 LOGO 图像：frontend/ui/ 下
# BUNNER-B.png（暗色模式版）与 BUNNER-W.png（亮色模式版）。两图经 /brand
# 前缀一次性注册为 app 级静态路由——布局可按客户端重建，重复注册会被
# 本进程级守卫挡下；亮/暗切换由 Quasar body--dark/body--light class 驱动
# CSS 显隐（见 _create_banner 样式注入），无需 JS 监听 dark_mode。
_BRAND_STATIC_REGISTERED = False


def _register_brand_static():
    """注册 /brand 静态路由（进程级一次）。源码态取本模块目录 frontend/ui；
    frozen 态 layout.py 被编译、数据文件由 build_frontend 显式收编至 dist
    frontend/ui，__file__ 目录即产物落点，兜底回退 get_base_path()。"""
    global _BRAND_STATIC_REGISTERED
    if _BRAND_STATIC_REGISTERED:
        return
    from frontend.config.paths import get_base_path
    brand_dir = Path(__file__).resolve().parent
    if not (brand_dir / 'BUNNER-B.png').exists():
        alt = get_base_path() / 'frontend' / 'ui'
        if (alt / 'BUNNER-B.png').exists():
            brand_dir = alt
    app.add_static_files('/brand', str(brand_dir))
    _BRAND_STATIC_REGISTERED = True


# 亮/暗 LOGO 切换样式（注入 <head>，Quasar 根元素 class 驱动显隐）。
# 两处关键：1) 必须用 .body--dark 类选择器——无前导点的 body--dark 会被
# CSS 解析为自定义标签名（连字符即合法），规则永不命中（浏览器实测双图
# 同显的根因）；2) !important 压过 ui.image 内联样式的潜在冲突。
BRAND_BANNER_CSS = (
    '<style>'
    '.body--light .banner-logo-dark{display:none !important}'
    '.body--dark .banner-logo-light{display:none !important}'
    '</style>'
)


# UI-16 批次 R3/D-7/EV-1h：per-path 关闭确认注册表——命中路径的「关闭」动作须经
# 确认对话框（persistent：ESC/点遮罩不可关闭，仅两个按钮可离开=全关闭路径覆盖，
# 取消/非确认一律回弹，防「开关显示关、配置实际开」静默分叉）。D-24 防呆语义
# 从 filter_config.py 参数页开关迁移至此，随二级菜单开关长期保留。
CONFIRM_CLOSE_PATHS: Dict[tuple, Dict[str, str]] = {
    ("filter", "filter_master_enable"): {
        "title": "确认关闭过滤总开关",
        "message": "关闭后违禁词过滤同时失效——直播中可能播出违禁内容",
    },
    # 2026-11-17 热切机制批次：弹幕监听关闭升级为运行面即时停监听（此前=重启
    # 生效无即时风险），与过滤总开关同入 D-24 防呆语义——防直播中误点一下
    # 即全平台停听
    ("danmaku_listener", "enabled"): {
        "title": "确认关闭弹幕监听",
        "message": "运行中关闭将立即停止全部平台监听（弹幕/礼物事件中断），重启系统前不再恢复",
    },
}


# ============ 二级菜单开关热切（2026-11-17 热切机制批次） ============
# 开关此前=纯配置意图（单键窄写落盘，重启系统后生效——enable_paths.py 注记）。
# 本批次升级：写盘成功后旁路调用 main 运行面切换端点，运行中即时生效；main
# 不可达（webui 与 main 分离/未启动，连接拒绝）时静默回退「重启生效」语义，
# 现有 toast 不变。分流先例：platform_config.py _write_rooms/_write_keywords
# （running 走窄端点、离线直写 config）与 choreography/integral 开关迁移批次。

# 热切路径注册表：config 路径 → 运行面切换说明（仅注册已具备运行面切换端点的
# 路径；未注册路径维持「重启生效」语义不变）
HOT_APPLY_PATHS: Dict[tuple, str] = {
    # 弹幕监听总开关 → /danmaku/service/toggle（main 端启停监听线程/在线重建）
    ("danmaku_listener", "enabled"): "danmaku_service_toggle",
    # 编排总开关 → /choreography/rules（整节=磁盘权威节点校验+热换装+持久化，
    # 管理页「应用」同链路；choreography.enable 快照消费——不经换装不生效）
    ("choreography", "enable"): "choreography_rules_apply",
}

_HOT_SESSION: Optional[Any] = None    # 本机控制面直连 Session（惰性创建）


def _hot_api_session():
    """本机控制面专用 Session（trust_env=False——platform_config._LOCAL_SESSION
    同款根因：系统代理环境下 127.0.0.1 请求会被代理吞掉）。"""
    global _HOT_SESSION
    if _HOT_SESSION is None:
        import requests as _requests
        _HOT_SESSION = _requests.Session()
        _HOT_SESSION.trust_env = False
        _HOT_SESSION.proxies = {"http": None, "https": None}
    return _HOT_SESSION


def _hot_api_post(path: str, body: dict, timeout: float = 30.0) -> Optional[dict]:
    """本机控制面 POST（仅热切旁路使用）。

    Returns:
        dict: HTTP 200 → 响应 JSON；非 200 → {"_status": code, **响应 JSON}
        （编排端点把 409/503 语义内嵌在 200 body，_status 兜底真实 HTTP 态）。
        None = main 不可达（连接拒绝/超时）——调用方回退「重启生效」语义。
    """
    try:
        resp = _hot_api_session().post(f"{_main_api_base_static()}{path}",
                                       json=body, timeout=timeout)
        data = resp.json() if resp.content else {}
        if resp.status_code == 200:
            return data if isinstance(data, dict) else {}
        return {"_status": resp.status_code, **(data if isinstance(data, dict) else {})}
    except Exception:
        return None


def _main_api_base_static() -> str:
    """main 控制面 API 基址（config.json api_port 为真相源；platform_config
    _api_base 先例：回落值须为出货控制面端口 8082——回落 8000 曾致运行面
    轮询全部打错端口）。webui 与 main 同机（模块级函数取不到 self.config，
    直接读磁盘——platform_config._disk_danmaku_section 同款磁盘真相口径）。"""
    try:
        with open("config.json", "r", encoding="utf-8") as f:
            port = int((json.load(f).get("api_port")) or 8082)
    except Exception:
        port = 8082
    return f"http://127.0.0.1:{port}"


def _disk_choreography_node() -> Optional[dict]:
    """磁盘 config.json 的 choreography 节（编排热应用整节载荷——写者矩阵
    磁盘权威，此刻 enable 已由窄写更新）。读失败返回 None（跳过热切回退）。"""
    try:
        with open("config.json", "r", encoding="utf-8") as f:
            node = json.load(f).get("choreography")
        return node if isinstance(node, dict) else {}
    except Exception:
        logger.warning("[layout] 磁盘 choreography 节读取失败（跳过运行面热切）",
                       exc_info=True)
        return None


class RuntimeStatusStrip:
    """D1 运行状态条（侧边栏底部常驻区，2026-10-19 批次切片 2）。

    内容：running_flag 状态灯 + 各子进程健康度 + 最近一条异常（时间戳+模块名）
    + "最近 10 条"展开列表 + 完整日志路径固定行。

    数据源：AutoliveApp 类级运行态（_shared_running/_shared_subprocesses/
    _shared_exception_buffer，script mode 重入共享）——经 app 实例读取，本组件
    不持状态副本；app 引用缺失时降级为"未连接"只读显示。ui.timer(5) 全量刷新
    （条目少，重建开销可忽略——同 ServiceStatusStrip 模式）；异常列表由写入方
    （监控/启动编排）事件驱动追加，无需额外通道。
    """

    def __init__(self, app=None):
        self._app = app
        self._body = None
        self._expansion_open = False  # 展开态跨刷新记忆（重建保位）

    def mount(self, container):
        """在给定容器内构建骨架并启动 5s 定时刷新（须在 NiceGUI slot 上下文调用）。"""
        with container:
            self._body = ui.column().style("width:100%;gap:4px;")
        self.refresh()
        ui.timer(5.0, self.refresh)

    # ---------- 渲染 ----------

    def refresh(self):
        """定时刷新：重建状态条主体（running_flag/健康度 5s 轮询）。"""
        if self._body is None:
            return
        try:
            self._body.clear()
            with self._body:
                self._render_flag()
                self._render_processes()
                self._render_exceptions()
                self._render_log_path()
        except Exception:
            logger.error("[runtime-strip] 刷新异常", exc_info=True)

    def _render_flag(self):
        """running_flag 状态灯：绿=运行中 / 灰=已停止 / 灰=未连接。"""
        app = self._app
        if app is None:
            color, text = "var(--text-hint)", "未连接应用实例"
        else:
            running = bool(getattr(app, "running_flag", False))
            color = "var(--color-success)" if running else "var(--text-hint)"
            text = "运行中" if running else "已停止"
        with ui.row().style("width:100%;align-items:center;gap:6px;"):
            ui.element("span").style(
                f"width:8px;height:8px;border-radius:50%;background:{color};flex-shrink:0;"
            )
            ui.label(f"系统：{text}").style(
                "font-size:12px;color:var(--text-primary);font-weight:var(--font-weight-emphasis);"
            )

    def _render_processes(self):
        """各子进程健康度（my_subprocesses 遍历：存活绿 / 退出红 / 未知灰）。"""
        app = self._app
        health = []
        if app is not None:
            try:
                health = app.subprocess_health()
            except Exception:
                health = []
        if not health:
            ui.label("子进程：无已登记进程").style(
                "font-size:11px;color:var(--text-secondary);"
            )
            return
        with ui.row().style("width:100%;align-items:center;gap:8px;flex-wrap:wrap;"):
            for name, alive in health:
                if alive is None:
                    color, tag = "var(--border-color)", "未知"
                elif alive:
                    color, tag = "var(--color-success)", "运行中"
                else:
                    color, tag = "var(--color-danger)", "已退出"
                with ui.row().style("align-items:center;gap:3px;"):
                    ui.element("span").style(
                        f"width:6px;height:6px;border-radius:50%;background:{color};flex-shrink:0;"
                    )
                    ui.label(f"{name} {tag}").style(
                        "font-size:11px;color:var(--text-secondary);"
                    )

    def _render_exceptions(self):
        """最近异常：最新一条常显（时间戳+模块名+脱敏消息+修复指引），展开看 10 条。"""
        app = self._app
        entries = []
        if app is not None:
            try:
                entries = app.recent_exceptions()
            except Exception:
                entries = []
        if not entries:
            ui.label("最近异常：无").style(
                "font-size:11px;color:var(--text-secondary);"
            )
            return
        latest = entries[-1]
        hint = f"（{latest['fix_hint']}）" if latest.get("fix_hint") else ""
        with ui.row().style("width:100%;align-items:center;gap:6px;"):
            ui.icon("warning", size="xs").style("color:var(--color-warning);flex-shrink:0;")
            ui.label(f"[{latest['ts']}] {latest['module']}：{latest['message']}{hint}").style(
                "font-size:11px;color:var(--text-secondary);"
                "white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1;min-width:0;"
            )
        exp = ui.expansion(f"最近异常（{len(entries)} 条）", value=self._expansion_open).style(
            "width:100%;border:1px solid var(--border-color);border-radius:6px;"
            "padding:0;font-size:11px;background:var(--bg-card);"
        )
        exp.on("value-change", lambda e: setattr(self, "_expansion_open", bool(e.args)))
        with exp:
            for entry in reversed(entries):  # 最新在最上
                hint = f"（{entry['fix_hint']}）" if entry.get("fix_hint") else ""
                ui.label(f"[{entry['ts']}] {entry['module']}：{entry['message']}{hint}").style(
                    "font-size:11px;color:var(--text-secondary);word-break:break-all;"
                )

    def _render_log_path(self):
        """完整日志路径固定行（webui loguru 未配置文件输出，落盘点=log/ 目录，
        含 realface_realtime.log 等子进程落盘日志）。"""
        try:
            from frontend.config.paths import get_log_dir
            log_dir = str(get_log_dir())
        except Exception:
            return
        ui.label(f"完整日志：{log_dir}").tooltip(
            "webui 控制台日志输出至终端；RealFace 推理日志为该目录下 realface_realtime.log"
        ).style(
            "font-size:10px;color:var(--text-hint);word-break:break-all;"
        )


class UILayout:
    """UI布局管理器"""

    def __init__(self, config: Dict[str, Any]):
        """
        初始化UI布局

        Args:
            config: 配置字典
        """
        self.config = config
        self.tabs = {}
        self.tab_panels = {}

        # 注入全局样式
        self.inject_global_styles()

        # 获取主题配置 - 使用简化的浅色/深色模式
        from frontend.styles.themes import get_theme_manager
        theme_manager = get_theme_manager()
        self.theme_config = theme_manager.get_theme_config()

        # CSS样式
        self.tab_panel_css = self.theme_config.get("tab_panel", "")
        self.card_css = self.theme_config.get("card", "")
        self.button_bottom_css = self.theme_config.get("button_bottom", "")
        self.button_bottom_color = self.theme_config.get("button_bottom_color", "")
        self.button_internal_css = self.theme_config.get("button_internal", "")
        self.button_internal_color = self.theme_config.get("button_internal_color", "")
        self.switch_internal_css = self.theme_config.get("switch_internal", "")
        self.echart_css = self.theme_config.get("echart", "")
    
    def create_tabs(self) -> Dict[str, Any]:
        """
        创建标签页
        
        Returns:
            标签页字典
        """
        with ui.tabs().classes('w-full') as tabs:
            self.tabs = {
                'common_config': ui.tab('通用配置'),
                'llm': ui.tab('大语言模型'),
                'tts': ui.tab('文本转语音'),
                'svc': ui.tab('变声'),
                'visual_body': ui.tab('虚拟身体'),
                'talk': ui.tab('聊天'),
                'integral': ui.tab('积分'),
                'assistant_anchor': ui.tab('助播'),
                'translate': ui.tab('翻译'),
                'serial': ui.tab('串口'),
                'data_analysis': ui.tab('数据分析'),
                'web': ui.tab('页面配置'),
            }
        return self.tabs
    
    def create_tab_panels(self) -> Dict[str, Any]:
        """
        创建标签页面板
        
        Returns:
            标签页面板字典
        """
        with ui.tab_panels(self.tabs, value=self.tabs['common_config']).classes('w-full'):
            for key, tab in self.tabs.items():
                with ui.tab_panel(tab).style(self.tab_panel_css):
                    self.tab_panels[key] = ui.column()
        
        return self.tab_panels
    
    def get_theme_css(self, element: str) -> str:
        """
        获取主题CSS
        
        Args:
            element: 元素名称
            
        Returns:
            CSS样式字符串
        """
        return self.theme_config.get(element, "")
    
    def create_card(self, title: str, content_func=None):
        """
        创建卡片
        
        Args:
            title: 卡片标题
            content_func: 内容创建函数
        """
        with ui.card().style(self.card_css):
            ui.label(title)
            if content_func:
                content_func()
    
    def create_button(self, text: str, on_click=None, style: str = "bottom"):
        """
        创建按钮
        
        Args:
            text: 按钮文本
            on_click: 点击事件处理函数
            style: 按钮样式（bottom/internal）
        """
        if style == "bottom":
            css = self.button_bottom_css
            color = self.button_bottom_color
        else:
            css = self.button_internal_css
            color = self.button_internal_color
        
        button = ui.button(text, on_click=on_click).style(css)
        if color:
            button.props(f'color={color}')
        return button
    
    def create_switch(self, label: str, value: bool = False, on_change=None):
        """
        创建开关

        Args:
            label: 标签文本
            value: 初始值
            on_change: 值变化事件处理函数
        """
        switch = ui.switch(label, value=value, on_change=on_change).style(self.switch_internal_css)
        return switch


class DrawerLayout:
    """Drawer 布局管理器 - 左侧导航栏 + 三级页面布局"""

    # 设计令牌统一定义在 frontend/styles/design_tokens.py（CSS 变量形式注入）

    def inject_global_styles(self):
        """注入全局 CSS 样式 - 设计令牌 + 统一基础元素样式"""
        # 设计令牌（CSS 变量：颜色/字体/间距/圆角/阴影，含深色模式覆盖）
        from frontend.styles.design_tokens import inject_design_tokens
        # 全局组件层（阶段 B：按钮/输入框/下拉/开关/表格等统一质感，令牌驱动）
        from frontend.styles.components import inject_component_styles
        css = f"""
        {inject_design_tokens()}

        /* ============ 全局基础 ============ */
        body {{
            font-family: var(--font-family);
            font-size: var(--font-size-body);
            color: var(--text-body);
            line-height: 1.5;
            overflow: hidden;
        }}

        /* 隐藏滚动条但保留滚动功能 */
        .hide-scrollbar::-webkit-scrollbar {{
            display: none;
        }}
        .hide-scrollbar {{
            -ms-overflow-style: none;
            scrollbar-width: none;
        }}

        /* ============ 表单组件统一行为（2026-10-23 TODOS 批次） ============ */
        /* 设计节#2：长值输入框截断带省略号（统一 text-overflow 行为） */
        .q-field__native, .q-field__prefix, .q-field__suffix {{
            text-overflow: ellipsis;
        }}
        /* 设计节#1：ui.upload 空列表黑色死区收敛（NiceGUI 空态渲染为实心黑块） */
        .q-uploader__list:not(:has(.q-uploader__file)) {{
            min-height: 0;
            height: auto;
            background: transparent;
        }}
        .q-uploader__list:empty {{
            display: none;
        }}

        /* ============ 提示横幅组件类（UI-16 批次 DV-1d 组件类级全修） ============ */
        /* 页内提示/hint 组件统一走本类：令牌驱动，暗色模式自动适配（body--dark
           覆盖令牌），替代硬编码 Tailwind 调色类（bg-blue-100 等）——根因根治，
           所有引用点自动痊愈。 */
        .hint-callout {{
            background: var(--color-primary-soft);
            border-left: 3px solid var(--color-primary);
            border-radius: var(--radius-sm);
            color: var(--text-body);
            padding: var(--spacing-sm) var(--spacing-md);
            line-height: 1.6;
            white-space: pre-line;
        }}

        /* ============ 训练阶段选择按钮两态（UI-16 批次 R9/DV-1g） ============ */
        /* 选中/未选为成对令牌类切换（禁散配）；类切换替代 style 字符串累积——
           NiceGUI .style() 多次调用会追加，两份 color 声明 CSS 取第一个，
           这是「选中态字发灰」的根因。 */
        .stage-btn-selected {{
            background: var(--color-primary) !important;
            color: var(--text-on-primary) !important;
            opacity: 1;
        }}
        .stage-btn-unselected {{
            background: var(--bg-hover) !important;
            color: var(--text-secondary) !important;
            opacity: 0.55;
        }}

        /* ============ 统一标题层级 ============ */
        /* 页面标题（三级页面顶部） */
        .page-title {{
            font-size: var(--font-size-page-title);
            font-weight: var(--font-weight-title);
            color: var(--text-title);
        }}
        /* 卡片标题 */
        .card-title {{
            font-size: var(--font-size-card-title);
            font-weight: var(--font-weight-title);
            color: var(--text-title);
            margin-bottom: var(--spacing-sm);
        }}
        /* 分组标题 */
        .section-title {{
            font-size: var(--font-size-section-title);
            font-weight: var(--font-weight-title);
            color: var(--text-title);
        }}
        /* 卡片内首个裸 label 视为卡片标题（ui.label 渲染为无类 div，
           row/column/field 等均带类名被 :not([class]) 排除） */
        .q-card > div:first-child:not([class]) {{
            font-size: var(--font-size-card-title);
            font-weight: var(--font-weight-title);
            color: var(--text-title);
            margin-bottom: var(--spacing-sm);
        }}
        /* 参数标题（表单 label） */
        .q-field .q-field__label {{
            font-size: var(--font-size-field-label);
            font-weight: var(--font-weight-normal);
            color: var(--text-secondary);
        }}

        /* ============ 配置区布局约束 ============ */
        /* 配置内容区内：row 允许换行 + 统一间距，避免输入框挤爆显示不完整 */
        .config-content .row {{
            flex-wrap: wrap;
            gap: var(--spacing-sm) var(--spacing-md);
        }}
        .config-content .row > * {{
            min-width: 0;
        }}
        /* 网格占满配置区宽度（config-content 为 flex column，子项默认内容宽） */
        .config-content .nicegui-grid {{
            width: 100%;
        }}
        /* 网格内纵向单元：设置项内部上下结构紧凑排列 */
        .config-content .nicegui-column {{
            gap: var(--spacing-xs);
        }}

        /* ============ 统一卡片 ============ */
        .q-card {{
            background: var(--bg-card);
            border-radius: var(--radius-lg);
            box-shadow: var(--shadow-sm);
            transition: box-shadow var(--transition-normal);
        }}
        /* 配置区卡片统一撑满内容列宽（design 审查 FINDING-006：q-card 在
           flex 列默认 fit-content，短内容卡片（如折叠条标题）比同页邻居窄，
           同页卡片宽窄不一） */
        .config-content .q-card {{
            width: 100%;
        }}
        .q-card:hover {{
            box-shadow: var(--shadow-md);
        }}

        /* ============ 统一按钮 ============ */
        .q-btn {{
            border-radius: var(--radius-md);
            font-weight: var(--font-weight-emphasis);
            transition: all var(--transition-fast);
        }}

        /* ============ 系统启停控制（任务1/DG-2/DG-4/任务2.3）============ */
        /* 禁用 Quasar 默认中心涟漪与悬停浮层——悬停统一为整个按钮表面变化 */
        .sys-btn .q-ripple,
        .theme-btn .q-ripple {{
            display: none;
        }}
        .sys-btn::before, .sys-btn::after,
        .theme-btn::before, .theme-btn::after {{
            display: none !important;
        }}
        /* 彩色启停按钮：悬停 = 全表面亮度变化（免新增色值令牌，双主题安全） */
        .sys-btn-start:hover, .sys-btn-stop:hover, .sys-btn-restart:hover {{
            filter: brightness(0.88);
        }}
        /* 中性按钮（主题切换）：悬停 = 整按钮 --bg-hover 背景 */
        .theme-btn:hover {{
            background: var(--bg-hover) !important;
        }}
        /* 禁用态（DG-4）：Quasar 1.x 禁用类名为 .disabled（非 .q-btn--disabled）
           + 统一降透明度 + not-allowed */
        .sys-btn.disabled, .sys-btn.q-btn--disabled {{
            opacity: 0.45 !important;
            cursor: not-allowed;
        }}
        /* 复合按钮容器 */
        .sys-composite .q-btn {{
            min-width: 0;
        }}

        /* ============ 统一输入框 ============ */
        .q-field--standard .q-field__control {{
            border-radius: var(--radius-md);
        }}
        .q-field--outlined .q-field__control:before {{
            border-color: var(--border-color);
        }}

        /* ============ 响应式 ============ */
        @media (max-width: 768px) {{
            body {{
                font-size: 13px;
            }}
        }}

        /* ============ 全局组件层（阶段 B，追加于基础规则之后） ============ */
        {inject_component_styles()}
        """
        ui.add_head_html(f"<style>{css}</style>")

    def __init__(self, config: Dict[str, Any], save_callback=None, app=None, dark_mode=None):
        """
        初始化 Drawer 布局

        Args:
            config: 配置字典
            save_callback: 保存配置的回调函数
            app: AutoliveApp 实例（Optional，E1：None 时启停按钮降级为禁用态，
                 兼容测试构造点；生产装配处传入 self）
            dark_mode: 主进程的单例 ui.dark_mode() 实例（E-F4：禁再 new，
                 None 时 toggle_theme 内惰性创建兜底）
        """
        self.config = config
        self.save_callback = save_callback
        self.app = app
        self.dark_mode = dark_mode
        self.tabs = {}
        self.tab_panels = {}
        self.drawer = None
        self.content_area = None
        self.function_list = None
        self.config_page = None
        self.drawer_mini = config.get("webui", {}).get("drawer_mini", False)
        # self.dark_mode 已在签名块按注入实例赋值（E-F4 单实例，禁覆盖为 None）
        self.current_group = None
        self.current_function = None  # 当前选中的功能名称
        self.function_list_container = None
        self.function_items = {}
        self.group_nav_container = None  # 缺省态防御（门禁A批2观察项）：create_navigation_groups 之前调用 select_group 时 None 早退而非 AttributeError
        self.config_page_container = None
        self.config_values = {}
        self.save_notification = None
        self.save_button_text = "保存"
        self.search_results = []
        self.search_keyword = ""
        self.search_results_container = None
        self.tabs_mapping = {}
        self.theme_button = None

        # 系统启停控制（任务1：running_flag 为唯一状态源，本类不保存状态副本）
        self.pending_flag = False       # E5：操作进行中标志（pending 窗口内全部禁用）
        self.pending_label = ""         # pending 期间状态条文案（停止中…/重启中…）
        self.control_section = None     # E9：折叠态隐藏的按钮簇容器（状态条+启停按钮）
        self.status_dot = None
        self.status_label = None
        self.start_button = None
        self.stop_button = None
        self.restart_button = None
        # 任务6/DG-B1：配置页关闭态状态条引用（实时同步用）
        self.config_status_label = None
        self._current_page_enable_path = None

        # 注入全局样式
        self.inject_global_styles()

    def create_drawer(self):
        """
        创建左侧导航栏

        Returns:
            ui.drawer 对象
        """
        self.drawer = ui.left_drawer(value=True, bordered=True)
        # 使用 style 设置宽度 - 简化样式，添加过渡动画
        self.drawer.style('''
            width: 300px;
            background: var(--bg-card);
            border-right: 1px solid var(--border-color);
            transition: width 0.3s ease;
            overflow-x: hidden;
        ''')
        return self.drawer

    def toggle_drawer(self):
        """切换导航栏折叠状态"""
        self.drawer_mini = not self.drawer_mini
        # 更新 drawer 宽度和样式
        if self.drawer is not None:
            width = self.get_drawer_width()
            self.drawer.style(f'''
                width: {width};
                background: var(--bg-card);
                border-right: 1px solid var(--border-color);
            ''')
        # E9：折叠态隐藏启停控制区（60px 下复合按钮与 44px 点击目标数学不成立）
        if self.control_section is not None:
            self.control_section.visible = not self.drawer_mini
        # 保存状态到配置
        if "webui" not in self.config:
            self.config["webui"] = {}
        self.config["webui"]["drawer_mini"] = self.drawer_mini
        # 保存配置到文件（E-F1：save_config 已透传异常，此处兜底可见反馈）
        try:
            self.save_config()
        except Exception as e:
            logger.error(f"折叠状态保存失败: {e}")
            ui.notify(position="top", type="negative", message="折叠状态保存失败")

    def get_drawer_width(self) -> str:
        """获取导航栏宽度"""
        return '60px' if self.drawer_mini else '300px'

    def save_config(self) -> bool:
        """保存配置到文件（E-F1：透传异常，不吞——调用方决定失败反馈）"""
        if self.save_callback:
            self.save_callback()
            return True
        return False

    def toggle_theme(self):
        """切换深色/浅色主题（任务7/DG-B8：切换即写 webui.dark_mode 持久化）"""
        if self.dark_mode is None:
            self.dark_mode = ui.dark_mode()

        # NiceGUI 的 dark_mode 是一个布尔值
        self.dark_mode.value = not self.dark_mode.value

        # 更新按钮文本与图标（随态切换；设计节#3：动作语义——文本=点击后进入的模式）
        if hasattr(self, 'theme_button') and self.theme_button:
            self.theme_button.text = "切换到浅色模式" if self.dark_mode.value else "切换到深色模式"
            self.theme_button.props(
                f'icon={"light_mode" if self.dark_mode.value else "dark_mode"}'
            )

        # 任务7/DG-B8：持久化到 webui.dark_mode（写内存 + save_config 落盘；
        # 勿触 legacy webui.theme 段）；失败可见（负反馈），主题本身已切换
        try:
            if "webui" not in self.config:
                self.config["webui"] = {}
            self.config["webui"]["dark_mode"] = bool(self.dark_mode.value)
            self.save_config()
        except Exception as e:
            logger.error(f"主题偏好保存失败: {e}")
            ui.notify(position="top", type="negative", message="主题保存失败，重启后将恢复原主题")

        # 显示切换通知
        ui.notify(
            position="top",
            type="info",
            message=f"已切换到{'深色' if self.dark_mode.value else '浅色'}模式"
        )

    # save_theme_preference/load_theme_preference 已删除（任务7：持久化内联进
    # toggle_theme 写 webui.dark_mode；旧实现为 pass 空壳）


    # ============ 系统启停控制（任务1：接回 AutoliveApp 函数链）============
    # 空壳处置（R2 C-2）：原 update_system_status/toggle_system/start_system/
    # stop_system/show_running_status_page 仅翻转状态字符串、不调用后端，已删除。
    # running_flag（app 层）为唯一状态源；本类只持 pending_flag（E5）。

    def is_system_running(self) -> bool:
        """检查系统是否运行（直读 app.running_flag）"""
        return bool(self.app is not None and getattr(self.app, "running_flag", False))

    def _guard_app(self) -> bool:
        """app 引用守卫（注入缺失时给出可见反馈，不抛裸异常）"""
        if self.app is None:
            ui.notify(position="top", type="warning", message="系统控制不可用（未连接应用实例）")
            return False
        return True

    def _set_pending(self, pending: bool, label: str = ""):
        """pending 标志 + 即时 UI 刷新（E5：pending 期间 timer 跳过，状态由这里独占）"""
        self.pending_flag = pending
        self.pending_label = label
        self._update_control_ui()

    def _update_control_ui(self):
        """按钮/状态条唯一来源 = f(running_flag, pending_flag)（E5/DG-4/C1）"""
        running = self.is_system_running()
        pending = self.pending_flag

        # 状态条（DG-6/D4/DG-10：圆点+文字双通道，色盲安全；文案语义如实）
        if self.status_dot is not None and self.status_label is not None:
            if pending:
                dot_color = "var(--color-warning)"
                text = self.pending_label or "处理中…"
            elif running:
                dot_color = "var(--color-success)"
                text = "运行中"
            else:
                dot_color = "var(--text-hint)"
                text = "已停止"
            self.status_dot.style(
                f"width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; background: {dot_color};"
            )
            self.status_label.style(
                f"font-size: var(--font-size-body); color: {'var(--text-body)' if (running or pending) else 'var(--text-hint)'};"
            )
            self.status_label.text = text

        # 按钮可用态：pending 窗口全部禁用；running 决定启动 vs 停止/重启
        if self.start_button is not None:
            if not running and not pending:
                self.start_button.enable()
            else:
                self.start_button.disable()
        if self.stop_button is not None:
            if running and not pending:
                self.stop_button.enable()
            else:
                self.stop_button.disable()
        if self.restart_button is not None:
            if running and not pending:
                self.restart_button.enable()
            else:
                self.restart_button.disable()

    def _sync_from_flag(self):
        """ui.timer 回调（C1）：同步 running_flag 外部变化；pending 期间跳过（E5）"""
        try:
            if self.pending_flag:
                return
            self._update_control_ui()
        except Exception as e:
            logger.error(f"启停状态同步失败: {e}")

    async def _execute_start(self):
        """启动系统（免确认；api 静默通道 + UI 单条结果 notify——F12）

        断联根修 2026-11-11：启动编排（外围+主系统拉起，秒级）原同步在
        on_click 内执行阻塞事件循环（socket.io ping_timeout 2.0s 判死面）——
        经 to_thread 移工作线程；notify/pending UI 更新留在循环上。"""
        if not self._guard_app():
            return
        self._set_pending(True, "启动中…")
        try:
            result = await asyncio.to_thread(
                self.app.run_external_program, type="api") or {}
            if result.get("code") == 200:
                ui.notify(position="top", type="positive", message="程序开始运行")
            else:
                ui.notify(position="top", type="negative",
                          message=result.get("msg", "运行失败"))
        except Exception as e:
            logger.error(f"启动系统失败: {e}")
            ui.notify(position="top", type="negative", message=f"启动失败：{e}")
        finally:
            self._set_pending(False)
            self._update_control_ui()

    def _confirm_stop(self):
        """停止确认对话框（C2/DG-5：文案区分后果，确认键用 --color-danger）"""
        if not self._guard_app():
            return
        with ui.dialog() as dialog, ui.card().style("min-width: 320px;"):
            ui.label("确认停止").style(
                "font-size: var(--font-size-card-title); font-weight: var(--font-weight-title); color: var(--text-title); margin-bottom: 4px;")
            ui.label("将结束当前运行，直播中断").style("color: var(--text-body);")
            with ui.row().style("justify-content: flex-end; width: 100%; gap: 8px; margin-top: 8px;"):
                ui.button("取消", on_click=dialog.close, color=None).props("flat no-caps").style(
                    "color: var(--text-body);")
                ui.button("确认停止", on_click=lambda: self._do_stop(dialog), color=None).props(
                    "unelevated no-caps").style(
                    "background: var(--color-danger); color: var(--text-on-primary);")
        dialog.open()

    async def _do_stop(self, dialog):
        """停止（断联根修 2026-11-11：进程树收尸秒级，to_thread 移工作线程）"""
        dialog.close()
        self._set_pending(True, "停止中…")
        try:
            result = await asyncio.to_thread(
                self.app.stop_external_program, type="api") or {}
            code = result.get("code")
            if code == 200:
                ui.notify(position="top", type="positive", message="程序已停止")
            elif code == 0:
                ui.notify(position="top", type="warning", message="程序未在运行")
            else:
                ui.notify(position="top", type="negative",
                          message=result.get("msg", "停止失败"))
        except Exception as e:
            logger.error(f"停止系统失败: {e}")
            ui.notify(position="top", type="negative", message=f"停止失败：{e}")
        finally:
            self._set_pending(False)
            self._update_control_ui()

    def _confirm_restart(self):
        """重启确认对话框（C2/DG-5）"""
        if not self._guard_app():
            return
        with ui.dialog() as dialog, ui.card().style("min-width: 320px;"):
            ui.label("确认重启").style(
                "font-size: var(--font-size-card-title); font-weight: var(--font-weight-title); color: var(--text-title); margin-bottom: 4px;")
            ui.label("将先停止再拉起，短暂中断").style("color: var(--text-body);")
            with ui.row().style("justify-content: flex-end; width: 100%; gap: 8px; margin-top: 8px;"):
                ui.button("取消", on_click=dialog.close, color=None).props("flat no-caps").style(
                    "color: var(--text-body);")
                ui.button("确认重启", on_click=lambda: self._do_restart(dialog), color=None).props(
                    "unelevated no-caps").style(
                    "background: var(--color-success); color: var(--text-on-primary);")
        dialog.open()

    async def _do_restart(self, dialog):
        """系统级重启（D-02：stop + 间隔 + run，控制台 webui 自身不重启）

        断联根修 2026-11-11：stop/run 编排原在 async handler 内同步执行
        （同样阻塞循环）——两段均经 to_thread 移工作线程；E4 的 1.5s 间隔
        保持 await asyncio.sleep（循环友好）。"""
        dialog.close()
        self._set_pending(True, "重启中…")
        try:
            stop_result = await asyncio.to_thread(
                self.app.stop_external_program, type="api") or {}
            if stop_result.get("code") == -1:
                ui.notify(position="top", type="negative",
                          message=stop_result.get("msg", "停止失败"))
                return
            # E4：停止与拉起之间留 1.5s——声卡/串口/弹幕连接释放存在滞后，
            # 背靠背 stop+run 会让新进程抢不到设备（且失败被静默）。
            await asyncio.sleep(1.5)
            run_result = await asyncio.to_thread(
                self.app.run_external_program, type="api") or {}
            if run_result.get("code") == 200:
                ui.notify(position="top", type="positive", message="已重启")
            else:
                ui.notify(position="top", type="negative",
                          message=run_result.get("msg", "重启失败"))
        except Exception as e:
            logger.error(f"重启系统失败: {e}")
            ui.notify(position="top", type="negative", message=f"重启失败：{e}")
        finally:
            self._set_pending(False)
            self._update_control_ui()

    def _create_control_section(self):
        """构建启停控制区（任务1：状态条 + 启动系统 + 停止&重启复合按钮）

        E1：app 为 None 时按钮全部禁用（降级绑定，兼容测试构造点）。
        """
        self.control_section = ui.column().style("width: 100%; padding: 0; gap: 8px;")
        with self.control_section:
            # 状态条（DG-6：按钮簇正上方独立全宽）
            with ui.row().style("width: 100%; align-items: center; gap: 8px; padding: 0 2px;"):
                self.status_dot = ui.element("div").style(
                    "width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; background: var(--text-hint);")
                self.status_label = ui.label("已停止").style(
                    "font-size: var(--font-size-body); color: var(--text-hint);")
                with self.status_label:
                    ui.tooltip("进程已拉起，无退出监控（v1 语义）")

            # 启动系统（绿色主按钮；DG-11：min-height 44px）
            # remove bg-primary：NiceGUI 默认色类带 !important，会压过 inline 背景
            self.start_button = ui.button("启动系统", on_click=self._execute_start, color=None).props(
                "unelevated no-caps").classes("sys-btn sys-btn-start").style(
                """width: 100%; min-height: 44px;
                   background: var(--color-success); color: var(--text-on-primary);
                   border-radius: var(--radius-md);
                   font-weight: var(--font-weight-emphasis);""")

            # 停止&重启复合按钮（DG-2：一体圆角容器 + 1px 中缝，两半独立 hover）
            with ui.row().classes("sys-composite").style(
                "width: 100%; gap: 0; padding: 0; flex-wrap: nowrap; align-items: stretch; "
                "border-radius: var(--radius-md); overflow: hidden;"):
                self.stop_button = ui.button("停止", on_click=self._confirm_stop, color=None).props(
                    "unelevated no-caps").classes("sys-btn sys-btn-stop").style(
                    """flex: 1; min-height: 44px; border-radius: 0;
                       background: var(--color-danger); color: var(--text-on-primary);
                       font-weight: var(--font-weight-emphasis);""")
                ui.element("div").style(
                    "width: 1px; background: var(--divider-color); flex-shrink: 0; align-self: stretch;")
                self.restart_button = ui.button("重启", on_click=self._confirm_restart, color=None).props(
                    "unelevated no-caps").classes("sys-btn sys-btn-restart").style(
                    """flex: 1; min-height: 44px; border-radius: 0;
                       background: var(--color-success); color: var(--text-on-primary);
                       font-weight: var(--font-weight-emphasis);""")

        # E9：折叠态隐藏（60px 下复合按钮与 44px 点击目标数学不成立）
        self.control_section.visible = not self.drawer_mini
        self._update_control_ui()

    def migrate_tabs(self):
        """迁移现有 tabs 功能到新布局"""
        # 清空现有数据
        self.function_items = {}
        self.tabs_mapping = {}

        # 遍历所有功能分组
        function_groups = self.config.get("webui", {}).get("function_groups", [])
        for group in function_groups:
            for func in group.get("functions", []):
                func_name = func["name"]
                tab_key = func.get("tab_key", "")

                # 添加到 function_items（任务6/0923节#10：enabled 僵尸字段退役——
                # 下游仅读 tab_key，enabled 写入零消费）
                self.function_items[func_name] = {
                    "tab_key": tab_key
                }

                # 添加到 tabs_mapping
                if tab_key:
                    self.tabs_mapping[tab_key] = func_name

    def validate_integration(self) -> bool:
        """验证集成是否有效"""
        # 检查必需的配置项
        function_groups = self.config.get("webui", {}).get("function_groups", [])
        config_items = self.config.get("webui", {}).get("config_items", {})

        # 功能分组不能为空
        if not function_groups:
            return False

        # 配置项不能为空
        if not config_items:
            return False

        return True

    def get_integration_status(self) -> dict:
        """获取集成状态"""
        function_groups = self.config.get("webui", {}).get("function_groups", [])
        config_items = self.config.get("webui", {}).get("config_items", {})

        # 计算功能数量
        functions_count = sum(len(group.get("functions", [])) for group in function_groups)

        return {
            "valid": self.validate_integration(),
            "function_groups_count": len(function_groups),
            "config_items_count": len(config_items),
            "functions_count": functions_count
        }

    def create_navigation_groups(self):
        """创建导航栏功能分组"""
        function_groups = self.config.get("webui", {}).get("function_groups", [])

        # 添加标题
        with self.drawer:
            # 标题区域（2026-12-08 分发批次：文字 LOGO → 品牌 LOGO 图像；
            # 双图常驻由 CSS 按 body--dark/body--light 显隐，主题热切即时生效。
            # 2026-12-08 用户反馈优化：去 padding 与 primary 底色——原 primary
            # 背景在图片四周透出成"蓝边框"，改为图片全宽撑满 + 默认背景填充）
            _register_brand_static()
            ui.add_head_html(BRAND_BANNER_CSS)
            with ui.row().style('''
                width: 100%;
                padding: 0;
                border-bottom: 1px solid var(--border-color);
                align-items: center;
                background: transparent;
            '''):
                ui.image('/brand/BUNNER-B.png').classes('banner-logo-dark').style('''
                    width: 100%;
                    height: auto;
                    object-fit: contain;
                    display: block;
                ''')
                ui.image('/brand/BUNNER-W.png').classes('banner-logo-light').style('''
                    width: 100%;
                    height: auto;
                    object-fit: contain;
                    display: block;
                ''')

            # 全局搜索框
            self.global_search_input = ui.input(
                placeholder="搜索功能...",
                on_change=lambda e: self._on_global_search(e.value)
            ).props('outlined dense clearable').style('''
                width: calc(100% - 24px);
                margin: 12px 12px 8px 12px;
            ''')

            # 分组导航容器（2026-12-08 用户裁决：上下内边距归零——选中项高亮
            # 需覆盖整个菜单栏行，首/尾项选中时上下不留深色边；
            # gap:0 覆盖 .nicegui-column 默认 gap——默认 1rem 间隙在行与行之间
            # 透出深底色，是高亮块与上下线条之间出现黑边/文字偏离线条居中的根因）
            self.group_nav_container = ui.column().classes('hide-scrollbar').style('''
                width: 100%;
                flex: 1;
                overflow-y: auto;
                overflow-x: hidden;
                padding: 0;
                gap: 0;
            ''')

            # 渲染分组导航
            self._render_group_navigation(function_groups)

            # 底部工具栏（任务1：启停控制区置于主题按钮上方；border-top = DG-3 与列表分隔）
            with ui.column().style('''
                width: 100%;
                padding: var(--spacing-md);
                margin-top: auto;
                border-top: 1px solid var(--border-color);
                background: var(--bg-page);
                gap: 8px;
            '''):
                # 服务状态常驻条（P1-3：托管服务胶囊区，D3 侧边栏底部固定，
                # 异常优先排序+置红顶部横幅；数据源 ServiceRegistry，启动后自动出现）
                self.service_strip_container = ui.column().style('width:100%;gap:4px;')
                self._service_strip = ServiceStatusStrip()
                self._service_strip.mount(self.service_strip_container)

                # D1 运行状态条（2026-10-19 批次切片 2）：running_flag 灯 + 子进程
                # 健康度 + 最近异常环形缓冲视图 + 完整日志路径；数据源 AutoliveApp
                # 类级运行态（app 引用缺失时降级只读）
                self._runtime_strip_container = ui.column().style('width:100%;gap:4px;')
                self._runtime_strip = RuntimeStatusStrip(app=self.app)
                self._runtime_strip.mount(self._runtime_strip_container)

                # DanmakuListener 扫码登录入口 + system 事件通知（整合计划 G4/G5：
                # NEEDS_LOGIN 队列呈现/QR 安全渲染/恢复自动关闭；事件环 → ui.notify）
                try:
                    from frontend.ui.components.danmaku_login import DanmakuLoginDialog, DanmakuEventNotifier
                    self._danmaku_login_container = ui.column().style('width:100%;gap:4px;')
                    self._danmaku_login = DanmakuLoginDialog()
                    self._danmaku_login.mount(self._danmaku_login_container)
                    self._danmaku_notifier = DanmakuEventNotifier()
                    self._danmaku_notifier.mount(self._danmaku_login_container)
                except Exception:
                    from utils.my_log import logger
                    logger.error("DanmakuListener 登录/通知组件挂载失败（不阻断）", exc_info=True)

                # 启停控制区（状态条 + 启动系统 + 停止&重启复合按钮）
                self._create_control_section()

                # 主题切换按钮（任务2.3：flat 改 unelevated，悬停高亮整个按钮）
                self.theme_button = ui.button(
                    "切换到浅色模式" if self.dark_mode and self.dark_mode.value else "切换到深色模式",
                    on_click=self.toggle_theme, color=None
                ).props('icon=dark_mode unelevated no-caps').classes('theme-btn').style('''
                    width: 100%;
                    justify-content: flex-start;
                    text-transform: none;
                    font-weight: var(--font-weight-emphasis);
                    margin: 2px 0;
                    border-radius: var(--radius-md);
                    transition: all var(--transition-fast);
                    color: var(--text-body);
                    background: transparent;
                    min-height: 40px;
                ''')

        # 启停状态定时同步（C1/E5：2s 轮询 running_flag 外部变化，pending 期间跳过）
        ui.timer(2.0, self._sync_from_flag)

        # T10 同期（子进程退出监控接线补全）：D1 批次实现了 _monitor_subprocesses
        # 但零调用点（wiring 缺口）——在此 5s 挂载（app 方法，slot 内 notify 安全）；
        # running_flag=False 时方法内静默跳过，停止流程不受影响
        if self.app is not None and hasattr(self.app, "_monitor_subprocesses"):
            def _monitor_safe():
                try:
                    self.app._monitor_subprocesses()
                except Exception as _e:
                    logger.warning(f"子进程监控轮询异常（下轮重试）: {_e}")
            ui.timer(5.0, _monitor_safe)

    def _render_group_navigation(self, function_groups: list):
        """渲染分组导航"""
        if self.group_nav_container is None:
            return

        self.group_nav_container.clear()

        with self.group_nav_container:
            for group in function_groups:
                group_name = group["name"]
                icon = group.get("icon", "folder")
                functions = group.get("functions", [])
                is_selected = (self.current_group == group_name)

                # 分组按钮 - 选中状态样式（2026-12-08 用户裁决：与二级菜单完全统一
                # ——bg-selected + 3px 主色左条；分割线由行自身 border-bottom 承载，
                # 原独立 ui.separator 的 4px 垂直外边距是选中项上下黑边的根因）
                bg_color = 'var(--bg-selected)' if is_selected else 'transparent'
                border_left = '3px solid var(--color-primary)' if is_selected else '3px solid transparent'
                icon_color = 'var(--color-primary)' if is_selected else 'var(--text-hint)'
                text_color = 'var(--text-title)' if is_selected else 'var(--text-body)'
                # 导航字体批次：两级菜单统一 +2px 并加粗（600），选中态靠颜色区分
                text_weight = 'var(--font-weight-title)'

                group_row = ui.row().style(f'''
                    width: 100%;
                    position: relative;
                    cursor: pointer;
                    margin: 0;
                    gap: 0;
                    height: 44px;
                    padding: 0 16px;
                    align-items: center;
                    background: {bg_color};
                    border-left: {border_left};
                    border-bottom: 1px solid var(--divider-color);
                    transition: all var(--transition-fast);
                ''')
                group_row.on('click', lambda e, g=group_name: self.select_group(g))
                # 任务3：一级菜单补 hover 并与二级统一（--bg-hover，仅未选中项生效）
                def make_group_hover(selected):
                    def on_enter(e):
                        if not selected:
                            e.sender.style('background-color: var(--bg-hover)')
                    def on_leave(e):
                        if not selected:
                            e.sender.style('background-color: transparent')
                    return on_enter, on_leave
                enter_h, leave_h = make_group_hover(is_selected)
                group_row.on('mouseenter', enter_h)
                group_row.on('mouseleave', leave_h)
                with group_row:
                    ui.icon(icon).style(f'''
                        margin-right: 8px;
                        color: {icon_color};
                        font-size: 20px;
                        transition: color var(--transition-fast);
                    ''')
                    ui.label(group_name).style(f'''
                        font-size: calc(var(--font-size-body) + 2px);
                        font-weight: {text_weight};
                        color: {text_color};
                        flex: 1;
                        white-space: nowrap;
                        overflow: hidden;
                        text-overflow: ellipsis;
                        transition: all var(--transition-fast);
                    ''')
                    # 功能数量
                    if functions:
                        badge_color = 'primary' if is_selected else 'grey-5'
                        ui.badge(str(len(functions))).props(f'color={badge_color} rounded dense').style('''
                            font-size: var(--font-size-tiny);
                            min-width: 20px;
                            height: 18px;
                        ''')

    def _on_global_search(self, keyword: str):
        """全局搜索处理"""
        if not keyword:
            # 搜索为空时，恢复显示当前分组的功能列表
            if self.current_group:
                self.show_function_list(self.current_group)
            return

        # 搜索所有分组中的功能
        keyword_lower = keyword.lower()
        all_results = []

        function_groups = self.config.get("webui", {}).get("function_groups", [])
        for group in function_groups:
            for func in group.get("functions", []):
                if keyword_lower in func["name"].lower():
                    all_results.append({
                        "name": func["name"],
                        "group": group["name"],
                        "tab_key": func.get("tab_key", ""),
                        "type": "function"
                    })

        # 搜索配置项注册表
        try:
            from frontend.utils.config_registry import get_config_registry
            registry = get_config_registry()
            config_results = registry.search(keyword)

            # 获取 tab_key 到功能名称的映射
            tab_key_to_name = {}
            tab_key_to_group = {}
            for group in function_groups:
                for func in group.get("functions", []):
                    tab_key_to_name[func.get("tab_key", "")] = func["name"]
                    tab_key_to_group[func.get("tab_key", "")] = group["name"]

            for item in config_results:
                tab_key = item["tab_key"]
                func_name = tab_key_to_name.get(tab_key, tab_key)
                group_name = tab_key_to_group.get(tab_key, "未知")

                # 避免重复（如果功能名称已经在结果中）
                if not any(r["tab_key"] == tab_key and r["type"] == "function" for r in all_results):
                    all_results.append({
                        "name": item["label"],
                        "group": group_name,
                        "tab_key": tab_key,
                        "enabled": True,
                        "type": "config",
                        "parent_func": func_name,
                        "tooltip": item.get("tooltip", ""),
                        "config_keys": item.get("config_keys", ())
                    })
        except Exception:
            pass

        # 显示搜索结果
        self._show_search_results(all_results, keyword)

    def _show_search_results(self, results: list, keyword: str):
        """显示搜索结果"""
        if self.function_list is None:
            return

        self.function_list.clear()
        self.function_items = {}

        with self.function_list:
            # 搜索标题
            with ui.row().style('''
                width: 100%;
                padding: var(--spacing-md);
                border-bottom: 1px solid var(--border-color);
                align-items: center;
            '''):
                ui.icon('search').style('margin-right: 8px; color: var(--color-primary);')
                ui.label(f'搜索结果: "{keyword}"').style('''
                    font-size: var(--font-size-card-title);
                    font-weight: var(--font-weight-title);
                    color: var(--text-title);
                ''')

            # 搜索结果列表
            if not results:
                ui.label("未找到匹配的功能或配置项").style('''
                    text-align: center;
                    color: var(--text-hint);
                    padding: 40px;
                    font-size: var(--font-size-body);
                ''')
            else:
                # 分离功能项和配置项
                function_results = [r for r in results if r.get("type") == "function"]
                config_results = [r for r in results if r.get("type") == "config"]

                # 显示功能项
                if function_results:
                    with ui.row().style('''
                        width: 100%;
                        padding: 8px 16px;
                        background: var(--bg-page);
                        border-bottom: 1px solid var(--border-color);
                    '''):
                        ui.label('功能模块').style('font-size: var(--font-size-small); color: var(--text-secondary); font-weight: var(--font-weight-title);')

                    for result in function_results:
                        func_name = result["name"]
                        group_name = result["group"]

                        # 存储功能信息（任务6：enabled 僵尸写入退役，仅存 tab_key）
                        self.function_items[func_name] = {
                            "tab_key": result.get("tab_key", "")
                        }

                        # 结果项
                        with ui.column().style('''
                            width: 100%;
                            cursor: pointer;
                            padding: 12px 16px;
                            border-bottom: 1px solid var(--divider-color);
                        ''').on('click', lambda e, name=func_name, group=group_name: self._on_search_result_click(name, group)):
                            with ui.row().style('align-items: center; gap: 8px;'):
                                ui.icon('folder').style('color: var(--color-primary); font-size: 18px;')
                                ui.label(func_name).style('''
                                    font-size: var(--font-size-body);
                                    font-weight: var(--font-weight-emphasis);
                                    color: var(--text-body);
                                ''')
                            ui.label(f'{group_name}').style('''
                                font-size: var(--font-size-small);
                                color: var(--text-hint);
                                margin-top: 4px;
                                margin-left: 26px;
                            ''')

                # 显示配置项
                if config_results:
                    with ui.row().style('''
                        width: 100%;
                        padding: 8px 16px;
                        background: var(--bg-page);
                        border-bottom: 1px solid var(--border-color);
                    '''):
                        ui.label('配置参数').style('font-size: var(--font-size-small); color: var(--text-secondary); font-weight: var(--font-weight-title);')

                    for result in config_results:
                        label = result["name"]
                        group_name = result["group"]
                        parent_func = result.get("parent_func", "")
                        tooltip = result.get("tooltip", "")
                        tab_key = result.get("tab_key", "")

                        # 结果项
                        with ui.column().style('''
                            width: 100%;
                            cursor: pointer;
                            padding: 10px 16px;
                            border-bottom: 1px solid var(--divider-color);
                        ''').on('click', lambda e, name=parent_func, group=group_name: self._on_search_result_click(name, group)):
                            with ui.row().style('align-items: center; gap: 8px;'):
                                ui.icon('settings').style('color: var(--text-hint); font-size: 16px;')
                                ui.label(label).style('''
                                    font-size: var(--font-size-small);
                                    font-weight: var(--font-weight-emphasis);
                                    color: var(--text-body);
                                ''')
                            with ui.row().style('margin-left: 24px; margin-top: 2px; gap: 4px;'):
                                ui.label(f'所在模块: {parent_func}').style('font-size: var(--font-size-tiny); color: var(--color-primary);')
                                ui.label(f'· {group_name}').style('font-size: var(--font-size-tiny); color: var(--text-hint);')
                            if tooltip:
                                ui.label(tooltip[:60] + ('...' if len(tooltip) > 60 else '')).style('''
                                    font-size: var(--font-size-tiny);
                                    color: var(--text-hint);
                                    margin-left: 24px;
                                    margin-top: 2px;
                                ''')

    def _on_search_result_click(self, function_name: str, group_name: str):
        """点击搜索结果"""
        # 先选择分组
        self.current_group = group_name
        # 显示功能列表
        self.show_function_list(group_name)
        # 显示配置页面
        self.show_config_page(function_name)

    def select_group(self, group_name: str):
        """选择功能分组"""
        self.current_group = group_name
        self.current_function = None  # 重置当前选中的功能

        # 重新渲染分组导航以更新选中状态
        function_groups = self.config.get("webui", {}).get("function_groups", [])
        self._render_group_navigation(function_groups)

        # 显示加载状态
        if self.function_list is not None:
            self.function_list.clear()
            with self.function_list:
                ui.spinner(size='lg', color='primary').style('''
                    position: absolute;
                    top: 50%;
                    left: 50%;
                    transform: translate(-50%, -50%);
                ''')
                ui.label("加载中...").style('''
                    position: absolute;
                    top: 60%;
                    left: 50%;
                    transform: translate(-50%, -50%);
                    color: var(--text-secondary);
                    font-size: var(--font-size-small);
                ''')

        # 模拟加载延迟后显示功能列表
        ui.timer(0.3, lambda: self._show_function_list_deferred(group_name), once=True)

    def _show_function_list_deferred(self, group_name: str):
        """延迟显示功能列表"""
        self.show_function_list(group_name)

    def get_group_functions(self, group_name: str) -> list:
        """获取分组下的功能列表"""
        function_groups = self.config.get("webui", {}).get("function_groups", [])
        for group in function_groups:
            if group["name"] == group_name:
                return group.get("functions", [])
        return []

    def show_function_list(self, group_name: str):
        """显示功能列表 - 单列列表布局"""
        # 获取功能列表
        functions = self.get_group_functions(group_name)

        # 清空功能项
        self.function_items = {}

        # 将容器放置到 splitter.before 中
        if self.function_list is not None:
            self.function_list.clear()
            with self.function_list:
                # 分组标题
                with ui.row().style('''
                    width: 100%;
                    padding: 12px 16px;
                    border-bottom: 1px solid var(--border-color);
                    align-items: center;
                    background: var(--bg-page);
                '''):
                    ui.label(group_name).style('''
                        font-size: var(--font-size-section-title);
                        font-weight: var(--font-weight-title);
                        color: var(--text-title);
                    ''')

                # 功能列表容器（单列列表；gap:0 同分组导航——消除 .nicegui-column
                # 默认 1rem 行间隙，保证选中高亮与上下线条之间零深色缝）
                self.function_list_container = ui.column().classes('hide-scrollbar').style('''
                    width: 100%;
                    flex: 1;
                    overflow-y: auto;
                    gap: 0;
                ''')

                # 渲染功能列表
                self._render_function_list(group_name, functions)

        # 默认显示第一个功能的配置页面（DG-B9：拦截移除——关闭的功能同样可达）
        if functions:
            first_func = functions[0]
            self.current_function = first_func["name"]
            self._render_function_list(group_name, functions)
            self.show_config_page(first_func["name"])

    def _render_function_list(self, group_name: str, functions: list, filter_keyword: str = ""):
        """渲染功能列表 - 单列列表布局"""
        if self.function_list_container is None:
            return

        self.function_list_container.clear()

        with self.function_list_container:
            # 过滤功能列表
            filtered_functions = functions
            if filter_keyword:
                keyword_lower = filter_keyword.lower()
                filtered_functions = [
                    f for f in functions
                    if keyword_lower in f["name"].lower()
                ]

            if not filtered_functions:
                ui.label("未找到匹配的功能").style('''
                    text-align: center;
                    color: var(--text-hint);
                    padding: 32px;
                    font-size: var(--font-size-body);
                ''')
                return

            # 当前选中的功能名称（用于高亮）
            current_selected = self.current_group

            # 渲染功能列表项
            for idx, func in enumerate(filtered_functions):
                # 存储功能信息（任务6：enabled 随迁移退役，仅存 tab_key）
                self.function_items[func["name"]] = {
                    "tab_key": func.get("tab_key", "")
                }

                # 功能列表项
                func_name = func["name"]
                is_selected = (self.current_function == func_name)

                # 选中状态样式（2026-12-08 用户裁决：与一级菜单完全统一）
                item_bg = 'var(--bg-selected)' if is_selected else 'transparent'
                item_border_left = '3px solid var(--color-primary)' if is_selected else '3px solid transparent'
                name_color = 'var(--text-title)' if is_selected else 'var(--text-body)'
                # 导航字体批次：与一级菜单统一 +2px 加粗（600），选中态靠颜色区分
                name_weight = 'var(--font-weight-title)'

                # 列表项容器（2026-12-08 用户裁决：定高 44px 与一级菜单行高一致，
                # 内容垂直居中——文字严格处于上下线条正中）
                with ui.column().style(f'''
                    width: 100%;
                    gap: 0;
                    cursor: pointer;
                    height: 44px;
                    justify-content: center;
                    padding: 0 16px;
                    margin: 0;
                    border-bottom: 1px solid var(--divider-color);
                    border-left: {item_border_left};
                    background: {item_bg};
                    transition: all var(--transition-fast);
                ''') as list_item:
                    # 悬停效果 - 只对未选中项生效
                    def make_hover_handler(selected):
                        def on_mouse_enter(e):
                            if not selected:
                                e.sender.style('background-color: var(--bg-hover)')
                        def on_mouse_leave(e):
                            if not selected:
                                e.sender.style('background-color: transparent')
                        return on_mouse_enter, on_mouse_leave
                    enter_handler, leave_handler = make_hover_handler(is_selected)
                    list_item.on('mouseenter', enter_handler)
                    list_item.on('mouseleave', leave_handler)
                    # 任务5：点击热区上移到整个列表项容器（原实现只绑在功能名 label 上，
                    # 点 padding 空白区/描述行不生效）。启用开关经 js_handler stop 冒泡，
                    # 避免开关点击误触发行选中（保护 toggle_function 语义）。
                    list_item.on('click', lambda e, name=func_name: self._on_function_click(name))

                    # 第一行：功能名称和启用开关（任务6：仅"有启用"功能渲染开关，
                    # 直绑业务路径；无启用功能不渲染——D-B1；
                    # 2026-12-08 二级菜单定高 44px 批次：外层容器已垂直居中，
                    # 行不再设 min-height，避免双重高度基准）
                    with ui.row().style('''
                        width: 100%;
                        display: flex;
                        align-items: center;
                        justify-content: space-between;
                    '''):
                        # 功能名称（点击行为已上移到容器，跟随容器热区）
                        ui.label(func_name).style(f'''
                            font-size: calc(var(--font-size-body) + 2px);
                            font-weight: {name_weight};
                            color: {name_color};
                            flex: 1;
                            line-height: 1.2;
                            transition: all var(--transition-fast);
                        ''')

                        # 启用开关（D-B1/E-B2/DG-B7：绑业务路径，初值逐字一致，
                        # toast 替换式，aria-label，scale 0.85；stop 冒泡保留）
                        enable_path = ENABLE_PATHS.get(func.get("tab_key", ""))
                        if enable_path:
                            ui.switch(
                                value=bool(get_nested_value(self.config, *enable_path)),
                                on_change=lambda e, name=func_name, path=enable_path: self._on_enable_switch(name, path, e)
                            ).props('dense').props(f'aria-label={func_name}').style(
                                'transform: scale(0.85);'
                            ).on('click', js_handler='(e) => e.stopPropagation()')

                    # 第二行：功能描述（可选）
                    if func.get("description"):
                        ui.label(func["description"]).style('''
                            font-size: var(--font-size-small);
                            color: var(--text-hint);
                            margin-top: 4px;
                        ''')

    def _on_function_click(self, function_name: str):
        """点击功能项时的处理"""
        # 设置当前选中的功能
        self.current_function = function_name

        # 重新渲染功能列表以更新选中状态
        if self.current_group:
            functions = self.get_group_functions(self.current_group)
            self._render_function_list(self.current_group, functions)

        # 显示配置页面
        self.show_config_page(function_name)

    def filter_functions(self, group_name: str, keyword: str):
        """过滤功能列表"""
        functions = self.get_group_functions(group_name)
        self._render_function_list(group_name, functions, keyword)

    def _on_enable_switch(self, func_name: str, path: tuple, e):
        """二级菜单启用开关（任务6/D-B1）：写业务路径，失败双回滚（F1/F2）。

        幂等护栏：e.value == config 当前值时直接返回——回滚赋值会再触发本
        处理器，此时两者相等，自然终止，无循环无重复 toast。
        """
        current = get_nested_value(self.config, *path)
        if bool(e.value) == bool(current):
            return

        # per-path 关闭确认（R3/D-7/EV-1h）：命中注册表的「关闭」动作先弹确认，
        # 确认/取消在对话框闭包内完成落库或回弹；本处理器在此直接返回。
        confirm_spec = CONFIRM_CLOSE_PATHS.get(tuple(path))
        if not e.value and confirm_spec:
            self._open_close_confirm(func_name, path, e, confirm_spec)
            return

        set_cb = self._create_set_config_callback()
        ok = set_cb(*path, value=bool(e.value), _notify=False)
        if ok:
            ui.notify(position="top", type="positive",
                      message=f"已{'开启' if e.value else '关闭'} {func_name}")
            # 热切（2026-11-17 热切机制批次）：注册路径写盘成功后旁路调用运行面
            # 切换端点（运行中即时生效；main 不可达=静默回退重启生效语义）
            self._schedule_hot_apply(path, bool(e.value))
            # DG-B1：当前配置页状态条实时同步
            if (self.config_status_label is not None
                    and self._current_page_enable_path == path):
                self.config_status_label.set_visibility(not bool(e.value))
        else:
            # UI 回滚（内存字典已由 set_config 恢复旧值）；回滚赋值若再触发
            # 本处理器，命中幂等护栏自然返回
            e.sender.value = bool(current)

    def _open_close_confirm(self, func_name: str, path: tuple, e, spec: Dict[str, str]):
        """per-path 关闭确认对话框（R3/D-7/EV-1h）：persistent 全关闭路径覆盖。"""
        current = bool(get_nested_value(self.config, *path))
        set_cb = self._create_set_config_callback()

        def _apply_close():
            dialog.close()
            ok = set_cb(*path, value=False, _notify=False)
            if ok:
                ui.notify(position="top", type="positive", message=f"已关闭 {func_name}")
                # 热切（2026-11-17 热切机制批次）：注册路径关闭落盘后同样旁路
                # 调用运行面切换（弹幕监听=立即停听）
                self._schedule_hot_apply(path, False)
                if (self.config_status_label is not None
                        and self._current_page_enable_path == path):
                    self.config_status_label.set_visibility(True)
            else:
                e.sender.value = current

        def _cancel():
            dialog.close()
            e.sender.value = current  # 回弹；命中幂等护栏自然终止，无循环无重复 toast

        with ui.dialog().props('persistent') as dialog, ui.card().style('min-width: 320px;'):
            ui.label(spec["title"]).style(
                'font-size: var(--font-size-card-title); font-weight: var(--font-weight-title); '
                'color: var(--text-title); margin-bottom: 4px;')
            ui.label(spec["message"]).style('color: var(--text-body);')
            with ui.row().style('justify-content: flex-end; width: 100%; gap: 8px; margin-top: 8px;'):
                ui.button("取消", on_click=_cancel).props("flat no-caps")
                ui.button("确认关闭", on_click=_apply_close).props("unelevated no-caps").style(
                    "background: var(--color-danger); color: var(--text-on-primary);")
        dialog.open()

    # ---------- 二级菜单开关热切（2026-11-17 热切机制批次） ----------

    def _schedule_hot_apply(self, path: tuple, value: bool) -> None:
        """开关写盘成功后调度运行面热切（async 旁路任务）。

        设计约束：开关 handler 是同步体，禁止内联阻塞 HTTP（卡 UI 事件循环）
        ——经事件循环任务后台执行；无运行循环（测试/非 NiceGUI 上下文）静默
        跳过=回退重启生效语义。未注册路径（HOT_APPLY_PATHS）直接跳过。
        """
        if tuple(path) not in HOT_APPLY_PATHS:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._hot_apply_enable(tuple(path), bool(value)))

    async def _hot_apply_enable(self, path: tuple, value: bool) -> None:
        """运行面热切执行体（事件循环任务；呈现语义见分支注记）。

        热切成功=追加一条 positive 运行态 toast（配置 toast 已表达写盘成功）；
        main 不可达（None）=静默回退「重启生效」——现有开关 toast 语义不变；
        显式失败/未生效=warning 带原因与 fix_hint。
        """
        key = tuple(path)
        if key == ("danmaku_listener", "enabled"):
            # 端点自落盘 enabled（与窄写幂等）+服务启停/在线重建（svc None 且
            # target=true 在线 build+start；target=false 停监听线程）
            result = await asyncio.to_thread(
                _hot_api_post, "/danmaku/service/toggle", {"enabled": value}, 45.0)
            if result is None:
                logger.info("[layout] 弹幕监听运行面不可达（回退重启生效语义）")
                return
            if result.get("success"):
                ui.notify(position="top", type="positive",
                          message=("弹幕监听已即时开启" if value else "弹幕监听已即时停止")
                          + "（运行中生效）")
            else:
                msg = str(result.get("error") or "弹幕监听运行面切换失败")
                if result.get("fix_hint"):
                    msg += f"｜{result['fix_hint']}"
                ui.notify(position="top", type="warning", duration=8, message=msg)
            return
        if key == ("choreography", "enable"):
            node = _disk_choreography_node()
            if node is None:
                return
            result = await asyncio.to_thread(
                _hot_api_post, "/choreography/rules", node, 30.0)
            if result is None:
                logger.info("[layout] 编排运行面不可达（回退重启生效语义）")
                return
            if result.get("applied"):
                ui.notify(position="top", type="positive",
                          message=f"编排总开关已即时{'启用' if value else '停用'}（运行中生效）")
            elif result.get("reason") == "realface_unreachable":
                ui.notify(position="top", type="warning", duration=8,
                          message="编排总开关已保存、暂未生效（RealFace 不可达，就绪后重试「应用」）")
            elif result.get("status") == 409 or result.get("_status") == 409:
                ui.notify(position="top", type="warning", duration=8,
                          message="编排序列执行中，总开关已保存、暂未生效（序列结束可重试「应用」）")
            else:
                detail = result.get("message") or result.get("error") or "未知原因"
                ui.notify(position="top", type="warning", duration=8,
                          message=f"编排运行面切换未生效：{detail}")

    def _clear_config_page(self):
        """清除配置页内容（先取消页内 Timer，防旧页定时器操作已删元素）。

        2026-10-26 修复：render_config_page 每次导航 clear() 重建整页，但本环境
        NiceGUI 的 Timer 循环仅以 _is_canceled/app 停止为退出条件（_should_stop
        不检查元素删除）——直接 clear 的话旧页定时器全部泄漏：继续按周期打
        main API 并操作已删元素，刷 "An element has been deleted but is still
        being used" 警告（编排页 2s/8s/5s 三轮询首报）。导航重建前统一取消。
        """
        if self.config_page is None:
            return
        from nicegui.timer import Timer
        for el in self.config_page.descendants():
            if isinstance(el, Timer):
                el.cancel()
        self.config_page.clear()

    def show_config_page(self, function_name: str):
        """显示配置页面"""

        # 直接渲染配置页面
        self.render_config_page(function_name)

    def _render_config_page_deferred(self, function_name: str):
        """延迟渲染配置页面"""
        try:
            self.render_config_page(function_name)
        except Exception as e:
            # 显示错误状态
            if self.config_page is not None:
                self._clear_config_page()
                with self.config_page:
                    ui.icon('error', color='red').style('''
                        font-size: 48px;
                        margin-bottom: 16px;
                    ''')
                    ui.label("加载配置失败").style('''
                        font-size: var(--font-size-card-title);
                        font-weight: var(--font-weight-title);
                        color: var(--color-danger);
                        margin-bottom: 8px;
                    ''')
                    ui.label(str(e)).style('''
                        font-size: var(--font-size-body);
                        color: var(--text-secondary);
                        margin-bottom: 16px;
                    ''')
                    ui.button(
                        "重试",
                        on_click=lambda: self.show_config_page(function_name)
                    ).style('''
                        background-color: var(--color-primary);
                        color: var(--text-on-primary);
                    ''')

    def render_config_page(self, function_name: str):
        """渲染配置页面 - 调用实际的tab模块函数"""
        import time as _time
        _t0 = _time.perf_counter()
        # 清除之前的内容（含页内 Timer 取消，见 _clear_config_page）
        if self.config_page is not None:
            self._clear_config_page()

        # 获取 tab_key
        tab_key = self.function_items.get(function_name, {}).get("tab_key", function_name)

        # 将配置页面放置到 config_page 中
        if self.config_page is not None:
            self._clear_config_page()
            with self.config_page:
                # 页面标题（统一层级：页面标题）
                with ui.row().style('''
                    width: 100%;
                    padding: var(--spacing-md) 20px;
                    border-bottom: 1px solid var(--border-color);
                    align-items: center;
                    background: var(--bg-card);
                '''):
                    ui.label(function_name).style('''
                        font-size: var(--font-size-page-title);
                        font-weight: var(--font-weight-title);
                        color: var(--text-title);
                    ''')

                # DG-B1 关闭态状态条（仅"有启用开关"的功能渲染；实时同步引用
                # self.config_status_label，由 _on_enable_switch 定点更新）
                enable_path = ENABLE_PATHS.get(tab_key)
                self._current_page_enable_path = enable_path
                self.config_status_label = None
                if enable_path:
                    is_on = bool(get_nested_value(self.config, *enable_path))
                    with ui.row().style('''
                        width: 100%;
                        padding: 8px 20px;
                        align-items: center;
                        gap: 8px;
                        background: var(--bg-page);
                        border-bottom: 1px solid var(--divider-color);
                    ''') as status_row:
                        ui.icon('info').style(
                            'font-size: 16px; color: var(--color-warning);')
                        self.config_status_label = ui.label(
                            "该功能当前已关闭（左侧列表开关），参数修改保存但暂不生效"
                        ).style('font-size: var(--font-size-small); color: var(--color-warning);')
                    status_row.set_visibility(not is_on)

                # 内容区域
                with ui.column().classes('config-content').style('''
                    width: 100%;
                    padding: 20px;
                    overflow-y: auto;
                    flex: 1;
                '''):
                    # 根据 tab_key 调用对应的 tab 模块函数
                    self._render_tab_content(tab_key)
        # 构建耗时观测（2026-11-04 实测三批：用户报「进入编排页卡死」——干净
        # 环境未复现，埋点取证：构建在 socketio handler 内同步执行，超时即阻塞
        # 事件循环=全页面无响应；>2s 必须定位该 tab 构建内的重活）
        _elapsed = _time.perf_counter() - _t0
        if _elapsed > 2.0:
            logger.warning(
                f"[页面构建] {function_name}（{tab_key}）耗时 {_elapsed:.2f}s"
                "（>2s——同步构建阻塞事件循环，需定位该页重活）")
        else:
            logger.debug(f"[页面构建] {function_name}（{tab_key}）{_elapsed:.2f}s")

    def _render_tab_content(self, tab_key: str):
        """根据 tab_key 渲染对应的 tab 内容"""
        # 导入 tab 模块
        from frontend.ui.tabs import (
            common_config, llm, tts, svc, visual_body,
            talk, integral, assistant_anchor,
            translate, serial, data_analysis,
            audio_play, web_captions_printer,
            filter_config, filter_forget, filter_dedup, filter_queue,
            blacklist, read_comment, thanks, schedule, idle_time_task,
            trends_copywriting, local_qa,
            choose_song, key_mapping, database_config,
            system_settings, platform_config, train_streamer,
            train_voice, choreography
        )

        # 获取主题配置 - 使用简化的浅色/深色模式
        from frontend.styles.themes import get_theme_manager
        theme_manager = get_theme_manager()
        theme_config = theme_manager.get_theme_config()

        set_cb = self._create_set_config_callback()

        # 定义 tab_key 到模块函数的映射
        tab_mapping = {
            # 基础功能
            'common_config': lambda: common_config.create_common_config_tab(self.config, theme_config, set_cb),
            'platform_config': lambda: platform_config.create_platform_config_tab(self.config, theme_config, set_cb),
            'audio_play': lambda: audio_play.create_audio_play_tab(self.config, theme_config, set_cb),
            'web_captions_printer': lambda: web_captions_printer.create_web_captions_printer_tab(self.config, theme_config, set_cb),
            # AI对话
            'llm': lambda: llm.create_llm_tab(self.config, theme_config, set_cb),
            'tts': lambda: tts.create_tts_tab(self.config, theme_config, set_cb),
            'svc': lambda: svc.create_svc_tab(self.config, theme_config, set_cb),
            'talk': lambda: talk.create_talk_tab(
                self.config, theme_config, set_cb,
                chat_send_callback=(lambda msg_type, content: self.app.send_chat_message(msg_type, content))
                if self.app is not None and hasattr(self.app, "send_chat_message") else None),
            'trends_copywriting': lambda: trends_copywriting.create_trends_copywriting_tab(self.config, theme_config, set_cb),
            # 互动设置
            'integral': lambda: integral.create_integral_tab(self.config, theme_config, set_cb),
            'assistant_anchor': lambda: assistant_anchor.create_assistant_anchor_tab(self.config, theme_config, set_cb),
            'translate': lambda: translate.create_translate_tab(self.config, theme_config, set_cb),
            'serial': lambda: serial.create_serial_tab(self.config, theme_config, set_cb),
            'filter_config': lambda: filter_config.create_filter_config_tab(self.config, theme_config, set_cb),
            'filter_forget': lambda: filter_forget.create_filter_forget_tab(self.config, theme_config, set_cb),
            'filter_dedup': lambda: filter_dedup.create_filter_dedup_tab(self.config, theme_config, set_cb),
            'filter_queue': lambda: filter_queue.create_filter_queue_tab(self.config, theme_config, set_cb),
            'blacklist': lambda: blacklist.create_blacklist_tab(self.config, theme_config, set_cb),
            'read_comment': lambda: read_comment.create_read_comment_tab(self.config, theme_config, set_cb),
            'thanks': lambda: thanks.create_thanks_tab(self.config, theme_config, set_cb),
            'schedule': lambda: schedule.create_schedule_tab(self.config, theme_config, set_cb),
            'idle_time_task': lambda: idle_time_task.create_idle_time_task_tab(self.config, theme_config, set_cb),
            # 高级功能
            'visual_body': lambda: visual_body.create_visual_body_tab(self.config, theme_config, set_cb),
            'choreography': lambda: choreography.create_choreography_tab(self.config, theme_config, set_cb),
            'train_streamer': lambda: train_streamer.create_train_streamer_tab(self.config, theme_config, set_cb),
            'train_voice': lambda: train_voice.create_train_voice_tab(self.config, theme_config, set_cb),
            'data_analysis': lambda: data_analysis.create_data_analysis_tab(self.config, theme_config, set_cb),
            'local_qa': lambda: local_qa.create_local_qa_tab(self.config, theme_config, set_cb),
            'choose_song': lambda: choose_song.create_choose_song_tab(self.config, theme_config, set_cb),
            'key_mapping': lambda: key_mapping.create_key_mapping_tab(self.config, theme_config, set_cb),
            'database_config': lambda: database_config.create_database_tab(self.config, theme_config, set_cb),
            # 系统设置
            'webui_config': lambda: system_settings.create_webui_config_tab(self.config, theme_config, set_cb),
            'account_manage': lambda: system_settings.create_account_manage_tab(self.config, theme_config, set_cb),
            'abnormal_alarm': lambda: system_settings.create_abnormal_alarm_tab(self.config, theme_config, set_cb),
        }

        # 渲染对应的 tab 内容
        if tab_key in tab_mapping:
            try:
                tab_mapping[tab_key]()
            except Exception as e:
                ui.label(f"加载配置失败: {str(e)}").style('''
                    color: var(--color-danger);
                    padding: 20px;
                    text-align: center;
                ''')
                ui.button(
                    "重试",
                    on_click=lambda: self._render_tab_content(tab_key)
                ).classes('q-mt-md')
        else:
            # 没有对应的 tab 模块，显示提示信息
            ui.label(f"功能 {tab_key} 暂无配置页面").style('''
                text-align: center;
                color: var(--text-hint);
                padding: 40px;
                font-size: var(--font-size-card-title);
            ''')

    def _create_set_config_callback(self):
        """创建配置回调函数"""
        def set_config(*keys, value, _notify=True):
            """设置配置值并落盘。

            E-F1/F6：save 失败时回滚内存字典旧值并返回 False（异常不再吞掉）；
            成功时默认弹「配置已保存」，开关类调用方传 _notify=False 自定义文案。
            支持 list 下标键（"0"/"1"/...，2026-10-24 按键映射/串口配置组字段级
            落盘依赖）。
            """
            from frontend.utils.config_auto_save import descend_container, _container_get, _container_write

            config = descend_container(self.config, keys[:-1])
            old_value = _container_get(config, keys[-1])
            _container_write(config, keys[-1], value)
            try:
                if tuple(keys) == ("choreography", "enable"):
                    # choreography.enable 窄写特判（2026-11-04 实测三批）：该节
                    # 磁盘权威（main 端点/降级窄写为整节写者），Settings.save 全量
                    # dump 已整节回读保护——本节走全量 save 会被磁盘回读吞掉开关
                    # 新值，单键变更须窄写直接落盘（内存已同步写入）。
                    from frontend.config.settings import get_config
                    get_config().narrow_write_choreography_enable(bool(value))
                elif tuple(keys) == ("danmaku_listener", "enabled"):
                    # danmaku_listener.enabled 窄写特判（2026-11-17 前端布局全面
                    # 调整批次）：弹幕监听总开关迁二级菜单后经此落盘——main 可达时
                    # Settings.save 全量 dump 对该节整节磁盘回读，直写新值会被吞
                    # （假保存）。单键窄写直接落盘（内存已同步写入），先例同上。
                    from frontend.config.settings import get_config
                    get_config().narrow_write_danmaku_enabled(bool(value))
                else:
                    self.save_config()
            except Exception as e:
                # 双回滚之一：内存字典恢复旧值（UI 回滚由调用方负责）
                _container_write(config, keys[-1], old_value)
                logger.error(f"配置保存失败 ({'->'.join(keys)}): {e}")
                ui.notify(position="top", type="negative", message="配置保存失败，请查看日志")
                return False

            if _notify:
                ui.notify(
                    position="top",
                    type="positive",
                    message="配置已保存"
                )
            return True

        return set_config

    def create_content_area(self):
        """
        创建内容区

        Returns:
            ui.row 对象
        """
        # 0.0.0.0 局域网暴露横幅（D-1 补充，2026-10-19 批次切片 2）：webui.ip
        # 显式配置为 0.0.0.0 时页面顶部常驻 warning 横幅——控制端（含 /sys_cmd
        # 启停/恢复出厂）对局域网无鉴权暴露，引导改回 127.0.0.1。
        webui_ip = str(get_nested_value(self.config, "webui", "ip", default="127.0.0.1"))
        if webui_ip == "0.0.0.0":
            with ui.row().style('''
                width: 100%;
                padding: 6px 16px;
                align-items: center;
                gap: 8px;
                background: var(--color-warning);
                color: var(--text-on-primary);
            '''):
                ui.icon('warning', size='xs')
                ui.label("控制端对局域网暴露（webui.ip=0.0.0.0），请在 webui 配置页把 IP 改回 127.0.0.1").style(
                    'font-size: var(--font-size-small); font-weight: var(--font-weight-emphasis);'
                )

        with ui.row().style('''
            width: 100%;
            height: calc(100vh - 60px);
            overflow: hidden;
        ''') as content_row:
            # 二级菜单（功能列表）——240px（2027-01-02 缩 20%，为参数配置区让位）
            self.function_list = ui.column().classes('hide-scrollbar').style('''
                background: var(--bg-card);
                border-right: 1px solid var(--border-color);
                overflow-y: auto;
                overflow-x: hidden;
                width: 240px;
                min-width: 240px;
                max-width: 240px;
                flex-shrink: 0;
                height: 100%;
            ''')

            # 三级菜单（配置页面）
            self.config_page = ui.column().classes('hide-scrollbar').style('''
                background: var(--bg-page);
                overflow-y: auto;
                flex: 1;
                min-width: 0;
                height: 100%;
            ''')

        self.content_area = content_row
        return content_row

    def create_function_list(self, functions: list = None):
        """
        创建功能列表

        Args:
            functions: 功能列表

        Returns:
            ui.column 对象
        """
        if self.function_list is None:
            self.function_list = ui.column()

        return self.function_list

    def create_config_page(self, config_items: list = None):
        """
        创建配置页面

        Args:
            config_items: 配置项列表

        Returns:
            ui.column 对象
        """
        if self.config_page is None:
            self.config_page = ui.column()

        return self.config_page