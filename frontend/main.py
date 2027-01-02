from frontend.ui.components.config_helper import get_nested_value
"""
AUTOlive 主入口文件
模块化的WebUI应用程序
"""
import sys
import os
import signal
import socket
import subprocess
import threading
import time
import traceback
from collections import deque
from pathlib import Path

# 添加项目根目录到Python路径
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from nicegui import ui, app
from nicegui import context
from nicegui import core as _nicegui_core

# 导入配置模块
from frontend.config.settings import init_config, get_config
from frontend.config.paths import get_base_path, get_config_path, get_log_dir, get_output_dir

# 导入工具模块
from frontend.utils.helpers import SystemCommand
from frontend.utils.common import textarea_data_change
from utils import alarm_notifier

# 导入UI模块
from frontend.ui.components import (
    ControlButtons,
    LoginForm,
    ThemeManager,
    SearchFilter,
    ExpansionPanel,
    FormField
)

# 导入新的 DrawerLayout
from frontend.ui.layout import DrawerLayout

# 导入标签页模块
from frontend.ui.tabs import (
    common_config,
    llm,
    tts,
    svc,
    visual_body,
    talk,
    integral,
    assistant_anchor,
    translate,
    serial,
    data_analysis,
    audio_play,
    web_captions_printer,
    filter_config,
    filter_forget,
    filter_dedup,
    filter_queue,
    blacklist,
    read_comment,
    thanks,
    schedule,
    idle_time_task,
    trends_copywriting,
    local_qa,
    choose_song,
    key_mapping,
    database_config,
    system_settings,
    platform_config
)

# 导入样式模块
from frontend.styles.themes import init_theme_manager, get_theme_manager

# 导入日志模块
from utils.my_log import logger
from utils.autolive_paths import ensure_config_backup
from utils import resource_paths

import asyncio


def _forward_to_main(config: dict, path: str, *, method: str = "GET",
                     payload=None, timeout: int = 60):
    """转发 HTTP 请求到主系统 API（同步阻塞体——仅供 asyncio.to_thread 调用）。

    2026-11-11 断联根修（用户实报：数字人下级页卡死重载循环）：/send /llm
    /get_sys_info 原在 async def handler 内同步 urlopen(timeout=60)——主 API
    无响应时冻结 webui 事件循环可达 60s，NiceGUI socket.io ping_timeout=2.0s
    （nicegui.py:138-139）必判死 → WS 断联 → 浏览器重连整页重载。urlopen
    收编本模块级同步函数，handler 一律 to_thread 移入工作线程；
    守卫 tests/features/test_webui_routes_off_event_loop.py。"""
    import json as _json
    import urllib.request
    main_api_ip = "127.0.0.1" if config.get("api_ip") == "0.0.0.0" else config.get("api_ip", "127.0.0.1")
    main_api_port = config.get("api_port", 8000)
    url = f'http://{main_api_ip}:{main_api_port}{path}'
    if method == "GET":
        req = urllib.request.Request(url, method='GET')
    else:
        req = urllib.request.Request(
            url, data=_json.dumps(payload if payload is not None else {}).encode('utf-8'),
            headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return _json.loads(response.read().decode('utf-8'))

# D-15（基础功能 2026-10-22 节 #9）：退役配置键面清单（键路径→说明）。
# 首启扫描存量命中→notify+log 一次性告知，防旧配置静默失效无感知；
# 迁移/清理职责归 settings._ensure_defaults 各迁移点（此处只做可见面，
# 不改配置）。visual_body=metahuman_stream 的自动迁移在 _ensure_defaults
# 有独立 log 告知，不在本清单（迁移后键已不存在）。
_RETIRED_CONFIG_KEYS: list = [
    (("metahuman_stream",), "metahuman_stream 配置节已退役（2026-10-22 批次），整节不再读取，可删除"),
    (("game",), "game 配置节已退役（游戏控制实现已移除，chat_type=game 不可用），可删除"),
    (("audio_player", "priority_mapping"), "audio_player.priority_mapping 已收敛至 filter.priority_mapping（运行时自动合并迁移），可删除"),
    (("filter", "priority_mapping", "dynamic_text"), "filter.priority_mapping.dynamic_text 已去重移除（2026-11-14：编排动态文案音频经答谢链 priority_override 插队，此键无消费点；动态文案权重见 trends_copywriting），可删除"),
    (("filter", "lang_filter"), "filter.lang_filter 已退役（语言过滤由顶层 need_lang 键驱动），可删除"),
    (("talk", "show_chat_log"), "talk.show_chat_log 已退役（2026-10-25 批次：聊天记录固定记录弹幕与聊天互动，不再需要开关），可删除"),
    (("talk", "no_recording_during_playback_sleep_interval"), "talk.no_recording_during_playback_sleep_interval 已退役（2026-10-30 聊天审查批次：待播放音频列表为 0 才进行录音检测，不再需要间隔参数），可删除"),
    (("key_mapping", "copywriting_trigger_type"), "key_mapping 文案触发已移除（2026-10-24 精简批次），可删除"),
    (("key_mapping", "copywriting_single_sentence_trigger_once"), "key_mapping 文案触发已移除（2026-10-24 精简批次），可删除"),
    (("key_mapping", "local_audio_trigger_type"), "key_mapping 本地音频触发已移除（2026-10-24 精简批次），可删除"),
    (("key_mapping", "local_audio_single_sentence_trigger_once"), "key_mapping 本地音频触发已移除（2026-10-24 精简批次），可删除"),
    (("key_mapping", "img_path_trigger_type"), "key_mapping 图片触发已移除（2026-10-24 精简批次），可删除"),
    (("key_mapping", "img_path_single_sentence_trigger_once"), "key_mapping 图片触发已移除（2026-10-24 精简批次），可删除"),
    # 报警重构批次（2026-10-26）：旧报警配置整体退役，改为 abnormal_alarm.modules
    # 六模块开关 + abnormal_alarm.webhook 通告（错误计数/自动重启/本地音频不再存在）
    (("abnormal_alarm", "notify_enable"), "abnormal_alarm.notify_enable 已退役（子进程告警弹窗常开），可删除"),
    (("abnormal_alarm", "sound_enable"), "abnormal_alarm.sound_enable 已退役（声音报警通道从未接线），可删除"),
    (("abnormal_alarm", "platform"), "旧六类报警配置已退役（2026-10-26 重构：报警改为 abnormal_alarm.modules 开关 + webhook 通告），可删除"),
    (("abnormal_alarm", "llm"), "旧六类报警配置已退役（2026-10-26 重构：报警改为 abnormal_alarm.modules 开关 + webhook 通告），可删除"),
    (("abnormal_alarm", "tts"), "旧六类报警配置已退役（2026-10-26 重构：报警改为 abnormal_alarm.modules 开关 + webhook 通告），可删除"),
    (("abnormal_alarm", "svc"), "旧六类报警配置已退役（2026-10-26 重构：报警改为 abnormal_alarm.modules 开关 + webhook 通告），可删除"),
    (("abnormal_alarm", "visual_body"), "旧六类报警配置已退役（2026-10-26 重构：报警改为 abnormal_alarm.modules 开关 + webhook 通告），可删除"),
    (("abnormal_alarm", "other"), "旧六类报警配置已退役（2026-10-26 重构：报警改为 abnormal_alarm.modules 开关 + webhook 通告），可删除"),
    # 念弹幕审查批次（2026-10-31）：周期触发退役（即时入队取代定时回放）+ 变声死键
    (("read_comment", "periodic_trigger"), "read_comment.periodic_trigger 已退役（念弹幕审查批次 2026-10-31：系统已有限入/去重/优先级队列，弹幕处理时即时入队，定时回放机制删除），可删除"),
    (("read_comment", "voice_change"), "read_comment.voice_change 已退役（变声随主流程退役 2026-10-22 批次 A-6，此键后端从未消费），可删除"),
    # 答谢审查批次（2026-10-31）：三通道周期触发退役（即时分发+E-2 限流取代定时回放）
    (("thanks", "entrance", "periodic_trigger"), "thanks.entrance.periodic_trigger 已退役（答谢审查批次 2026-10-31：系统已有限入/去重/优先级队列，答谢即时分发+每分钟限流兜底，定时回放机制删除），可删除"),
    (("thanks", "gift", "periodic_trigger"), "thanks.gift.periodic_trigger 已退役（答谢审查批次 2026-10-31：系统已有限入/去重/优先级队列，答谢即时分发+每分钟限流兜底，定时回放机制删除），可删除"),
    (("thanks", "follow", "periodic_trigger"), "thanks.follow.periodic_trigger 已退役（答谢审查批次 2026-10-31：系统已有限入/去重/优先级队列，答谢即时分发+每分钟限流兜底，定时回放机制删除），可删除"),
    # 数字人配置面清理（2026-10-26）：reaction_segment 弹幕触发切段已被
    # choreography 编排规则全面取代（触发类型 gift/keyword/song + 序列编排），
    # 逻辑消费方为零——UI 控件与默认值已删，存量键一次性告知后可手动删除。
    (("realface_realtime", "reaction_segment"), "realface_realtime.reaction_segment 已退役（弹幕触发切段由『动作编排』页的编排规则驱动），可删除"),
    # 控制面收敛为纯本机回环（2026-10-26）：全系统消费方硬编码 127.0.0.1，
    # host 唯一作用=暴露局域网（无场景）；Token 防跨机访问（本机无意义）。
    # 启动映射固定 --host 127.0.0.1，省略 --api-token（服务端默认无鉴权）。
    (("realface_realtime", "host"), "realface_realtime.host 已退役（控制面固定本机回环），可删除"),
    (("realface_realtime", "api_token"), "realface_realtime.api_token 已退役（纯本机回环无鉴权面），可删除"),
    # 运行时量收敛（2026-10-26 第二批）：端口自动择址（占用自动切换，实际端口写
    # data/realface_runtime.json）、解释器自动探测+记忆、段调度并入动作编排页
    # （启动固定 --segments auto）。消费方经 runtime.resolve_api_base 统一解析。
    (("realface_realtime", "port"), "realface_realtime.port 已退役（端口自动择址：被占自动切换，实际端口记录于 data/realface_runtime.json），可删除"),
    (("realface_realtime", "api_ip_port"), "realface_realtime.api_ip_port 已退役（控制面基址由运行时文件自动解析），可删除"),
    (("realface_realtime", "interpreter_path"), "realface_realtime.interpreter_path 已退役（解释器自动探测并记忆上次使用的环境），可删除"),
    (("realface_realtime", "segments"), "realface_realtime.segments 已退役（默认全部素材轮播，画面接管走『动作编排』页），可删除"),
    # 角色素材目录退役（2026-10-31 画面设置批次）：素材增删/清单由『动作编排』页
    # 全面接管，目录本身为内部量（默认 wy，materials.resolve_character_dir 与
    # 启动参数同源兜底）——UI 配置项已删，存量键一次性告知后可手动删除
    (("realface_realtime", "character_dir"), "realface_realtime.character_dir 已退役（素材管理由『动作编排』页接管，目录为内部量默认 wy；删除后未配置时自动用 wy），可删除"),
    # 训练起始阶段键退役（2026-10-31 训练主播审查批次）：流程选择改由训练页
    # 阶段按钮多选承担，该键现版本不被读取（TrainPipeline.start_stage 仅构造
    # 参数默认值，不从 config 读取）
    (("train_streamer", "start_stage"), "train_streamer.start_stage 已退役（流程选择改由训练页阶段按钮多选，该键现版本不读取），可删除"),
    # 提示词前缀/后缀弃用（通用配置精简批次）：LLM 服务需单独设置提示词与回复
    # 规则，前后缀无意义；build_llm_input 不再读取，存量键一次性告知后可手动删除
    (("before_prompt",), "提示词前缀已弃用移除（LLM 服务需单独设置提示词与回复规则），可删除"),
    (("after_prompt",), "提示词后缀已弃用移除（LLM 服务需单独设置提示词与回复规则），可删除"),
    # 过滤审查批次（2026-10-30）：六前缀后缀配置退役（后端零消费点）+
    # 复读触发配置组退役（弹幕关键词触发复读功能整体移除；手动直接复读保留）
    (("filter", "before_must_str"), "弹幕触发前缀已退役（2026-10-30 过滤审查批次：后端零消费点），可删除"),
    (("filter", "after_must_str"), "弹幕触发后缀已退役（2026-10-30 过滤审查批次：后端零消费点），可删除"),
    (("filter", "before_filter_str"), "弹幕过滤前缀已退役（2026-10-30 过滤审查批次：后端零消费点），可删除"),
    (("filter", "after_filter_str"), "弹幕过滤后缀已退役（2026-10-30 过滤审查批次：后端零消费点），可删除"),
    (("filter", "before_must_str_for_llm"), "LLM触发前缀已退役（2026-10-30 过滤审查批次：后端零消费点），可删除"),
    (("filter", "after_must_str_for_llm"), "LLM触发后缀已退役（2026-10-30 过滤审查批次：后端零消费点），可删除"),
    (("reread",), "reread 复读触发配置组已退役（2026-10-30 过滤审查批次：弹幕关键词触发复读移除；聊天页手动直接复读不受影响），可删除"),
    # 限入审查批次（2026-10-31）：聊天/定时任务/闲时任务限流选项退役（系统
    # 交互/系统生成消息不参与弹幕处理流程限流，process_data 三类直通分发）
    (("filter", "talk_forget_duration"), "聊天遗忘间隔已退役（2026-10-31 限入审查批次：聊天消息不走限流窗口），可删除"),
    (("filter", "talk_forget_reserve_num"), "聊天保留数已退役（2026-10-31 限入审查批次：聊天消息不走限流窗口），可删除"),
    (("filter", "schedule_forget_duration"), "定时任务遗忘间隔已退役（2026-10-31 限入审查批次：系统生成消息不走限流窗口），可删除"),
    (("filter", "schedule_forget_reserve_num"), "定时任务保留数已退役（2026-10-31 限入审查批次：系统生成消息不走限流窗口），可删除"),
    (("filter", "idle_time_task_forget_duration"), "闲时任务遗忘间隔已退役（2026-10-31 限入审查批次：系统生成消息不走限流窗口），可删除"),
    # 数据分析审查批次（2026-10-31）：礼物榜单整体移除（用户裁决：与积分统计
    # -金额榜重复展示——integral.total_price 已含礼物价值口径）
    (("data_analysis", "gift"), "data_analysis.gift 已退役（2026-10-31 数据分析审查批次：礼物榜单移除，金额榜在积分统计卡已有），可删除"),
    # 本地问答审查批次（2026-10-31）：周期性触发退役（task_data 缓冲自始零写入点
    # ——回放永远取空列表的死机制，命中即时合成）；问答数据迁移 config 内嵌
    # （前端 textarea 实时保存，本地问答与助播知识库同构）
    (("local_qa", "periodic_trigger"), "local_qa.periodic_trigger 已退役（2026-10-31 本地问答审查批次：缓冲零写入的死机制，本地问答命中即时合成播放），可删除"),
    (("local_qa", "text", "file_path"), "local_qa.text.file_path 已退役（2026-10-31 本地问答审查批次：问答数据迁移 config 内嵌 local_qa.text.data，前端直编实时保存），可删除"),
    (("local_qa", "text", "username_max_len"), "local_qa.text.username_max_len 已退役（2026-10-31 本地问答审查批次：后端零消费死键），可删除"),
    (("assistant_anchor", "local_qa", "text", "file_path"), "assistant_anchor.local_qa.text.file_path 已退役（2026-10-31 本地问答审查批次：助播知识库问答数据迁移 config 内嵌 .text.data，前端直编实时保存），可删除"),
    (("filter", "idle_time_task_forget_reserve_num"), "闲时任务保留数已退役（2026-10-31 限入审查批次：系统生成消息不走限流窗口），可删除"),
    # 闲时任务审查批次（2026-10-31）：「等待播放音频数量阈值+闲时计时减小到」
    # 动态降时机制退役（用户裁决：冗余——后端零消费仅 UI 存在）
    (("idle_time_task", "wait_play_audio_num_threshold"), "等待播放音频数量阈值已退役（2026-10-31 闲时任务审查批次：动态降低闲时等待机制冗余，后端零消费），可删除"),
    (("idle_time_task", "idle_time_reduce_to"), "闲时计时减小到已退役（2026-10-31 闲时任务审查批次：动态降低闲时等待机制冗余，后端零消费），可删除"),
    # 点歌审查批次（2026-10-31）：同歌冷却/回应节流/准备文案退役（系统已有限入/
    # 去重/优先级队列防刷屏；无成品场景=播匹配成功文案后静默入队翻唱，准备文案冗余）
    (("choose_song", "song_cooldown_s"), "choose_song.song_cooldown_s 已退役（2026-10-31 点歌审查批次：系统已有限入/去重/优先级队列，同歌冷却防刷屏机制冗余），可删除"),
    (("choose_song", "reply_cooldown_s"), "choose_song.reply_cooldown_s 已退役（2026-10-31 点歌审查批次：点歌回应即时处理，节流机制冗余），可删除"),
    (("choose_song", "prepare_copy"), "choose_song.prepare_copy 已退役（2026-10-31 点歌审查批次：无成品场景播报匹配成功文案后静默入队翻唱，准备文案冗余），可删除"),
    # 动作编排审查批次（2026-10-31）：计数窗口退役（任务书弃用移除——触发计次
    # 不再随时间衰减，清零仅剩他键触发打断；UI 控件删除，存量键兼容读取一代）
    (("choreography", "reset_after_s"), "choreography.reset_after_s 计数窗口已退役（2026-10-31 动作编排审查批次：触发计次不再随时间衰减，他键触发清零语义保留），可删除"),
]


# ============ native 窗口模式决策与可见性（发行第二阶段 T3/T7，义务 45/53/55） ============

from nicegui.native import native as _nicegui_native_mod

_NATIVE_WINDOW_STATE = {"shown": False, "closed": False, "process": None}
_CLOSE_TO_TRAY_STATE = {"enabled": False}   # 批 3 托盘（4e）：父→窗口子进程语义旗标


class _NativeWindowProcessCapture(_nicegui_native_mod.SPAWN_CONTEXT.Process):
    """窗口子进程句柄捕获（Eng F5）。

    **必须模块级定义**：spawn 子进程 unpickle Process 实例按模块限定名查找——
    闭包内（<locals>）类会被拒绝（Can't get local object ...，冒烟 2026-12-09
    实证=窗口子进程秒死）。模块级类 pickle 名=frontend.main._NativeWindowProcessCapture。"""

    def start(self):
        # 批 3 托盘（4e）：start 在父进程执行、先于 spawn 序列化——把 close_to_tray
        # 语义旗标烙进实例，子进程 run() 据此安装 closing 否决（关窗=隐藏）。
        self._autolive_close_to_tray = _CLOSE_TO_TRAY_STATE["enabled"]
        super().start()
        _NATIVE_WINDOW_STATE["process"] = self

    def run(self):
        if getattr(self, "_autolive_close_to_tray", False):
            self._install_closing_veto()
        super().run()

    @staticmethod
    def _install_closing_veto() -> None:
        """子进程侧 closing 否决（尖刀 spike_tray_close.py 实证口径）：

        包装 native_mode._bind_pywebview_events，在既有事件桥接之后追加
        closing 处理器——`window.native.Hide()` 直调 + return False 否决关闭。
        **禁用 pywebview 包装的 hide 调用**：FormClosing（UI 线程）内嵌套
        Control.Invoke 死锁（尖刀 v1 实证挂死）。隐藏后窗口进程存活，父进程
        check_shutdown 轮询不触发——服务继续运行，托盘「退出」不 destroy 而是
        直接 stop_and_exit（2026-12-30 修正：pywebview 5.x/6.x 的 destroy →
        Form.Close() 同样触发 FormClosing/closing，veto 会把 destroy 一并取消
        ——走 destroy 链=子进程不退、父进程不停的双进程残留）。
        """
        try:
            from nicegui.native import native_mode as _nm
            _orig_bind = _nm._bind_pywebview_events
            if getattr(_orig_bind, "_autolive_tray_veto", False):
                return
            import webview as _webview

            def _bind_with_closing_veto(window, event_sender):
                _orig_bind(window, event_sender)
                logger.info("[tray][child] closing 否决已接线（关窗=隐藏到托盘）")

                def _on_closing():
                    try:
                        window.native.Hide()
                    except Exception as e:
                        logger.warning(f"[tray][child] 隐藏失败: {e}")
                    return False   # 否决关闭

                window.events.closing += _on_closing

            _bind_with_closing_veto._autolive_tray_veto = True
            _nm._bind_pywebview_events = _bind_with_closing_veto
        except Exception as e:
            logger.warning(f"[tray][child] closing 否决安装失败——关窗回退确认退出: {e}")


def _resolve_native_mode(is_frozen: bool, native_window_cfg, webview_stack: tuple) -> tuple:
    """native 窗口决策纯函数（Eng F6 表驱动；预检异常一律 fail-closed 回浏览器）。

    义务 53：预检式回退是唯一可行形态——事后响应式不可行（窗口子进程崩溃→父进程
    check_shutdown 直接 stop_and_exit，nicegui/native/native_mode.py:178-183）。
    返回 (use_native, reason)。"""
    webview_importable, webview2_present, precheck_error = webview_stack
    if not is_frozen:
        return False, "source_mode"
    if native_window_cfg is False:
        return False, "config_disabled"
    if precheck_error:
        return False, f"precheck_error:{precheck_error}"
    if not webview_importable:
        return False, "webview_missing"
    if not webview2_present:
        return False, "webview2_missing"
    return True, "ok"


def _webview2_runtime_present() -> bool:
    """WebView2 Runtime 注册表双查（Eng F4）：HKLM WOW6432Node 与 HKCU 的
    EdgeUpdate Clients{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5} pv 值。
    本机取证：HKLM pv=158.0.4370.61（HKCU 缺属正常，Evergreen 机器级安装）。"""
    try:
        import winreg
    except ImportError:
        return False
    key_path = r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    hkcu_path = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for root, path in ((winreg.HKEY_LOCAL_MACHINE, key_path),
                       (winreg.HKEY_CURRENT_USER, hkcu_path)):
        try:
            with winreg.OpenKey(root, path) as k:
                pv, _ = winreg.QueryValueEx(k, "pv")
                if pv and pv != "0.0.0.0":
                    return True
        except OSError:
            continue
    return False


def _probe_webview_stack() -> tuple:
    """pywebview 可导入性 + WebView2 Runtime 存在性（Eng F4 预检）。

    import webview 同时是构建闭包锚点（静态跟随 → Nuitka 内置 pywebview 包配置收编，
    尖刀 v4 实证：DLL 由配置层收编，webview.lib/runtimes/win-x64/WebView2Loader.dll）。
    CLR 装载失败不是 ImportError（clr_loader 抛 OSError 等）也在此兜住。"""
    try:
        import webview  # noqa: F401
    except Exception as e:  # noqa: BLE001
        return False, False, f"{type(e).__name__}:{e}"
    return True, _webview2_runtime_present(), ""


def _coerce_webui_port(value, default: int = 8086) -> int:
    """webui 端口收敛为 int（装机实测 2026-12-22 根修）。

    config.json 的 webui.port 历史上是字符串（"8086"）——uvicorn bind 接受 str
    正常监听，但 native 窗口子进程 nicegui helpers.is_port_open 里
    socket.connect((host, "8086")) 在 Nuitka frozen 环境抛 TypeError
    （str 不可作整数）→ 窗口子进程永久卡在端口等待循环、窗口永不创建
    （装机表现：8086 可进、无独立窗口、双进程存活、日志无错）。
    源码模式 getaddrinfo 路径容忍 str 端口，故开发期从未暴露。
    """
    try:
        port = int(str(value))
    except (TypeError, ValueError):
        return default
    return port if 0 < port < 65536 else default


def _resolve_favicon_path(is_frozen: bool) -> str | None:
    """logo.ico 两态分流（Eng F10）：frozen=exe 目录（sys.executable），源码=仓库根
    （frontend/main.py 上级）。快捷方式/异 cwd 双击不受影响；缺失返回 None
    （favicon 缺失时 NiceGUI 静默退回默认图标——ui_run.py:249 is_file 语义）。"""
    if is_frozen:
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    logo = os.path.join(base, "logo.ico")
    return logo if os.path.isfile(logo) else None


def _native_fallback_message(reason: str) -> str:
    """预检回退的用户可行动文案（装机实测 2026-12-22：无 WebView2 装机机静默回退，
    用户只看到「没开窗口」——log 里有 reason 但无人看日志）。source_mode/
    config_disabled 是合法态，返回空串不弹窗。"""
    if reason == "webview2_missing":
        return ("AUTOlive 未打开独立窗口：本机缺少 Microsoft Edge WebView2 运行时。\n\n"
                "本次将以浏览器模式运行（已自动打开浏览器，功能不受影响）。\n\n"
                "恢复独立窗口：安装 WebView2 Evergreen Runtime（Evergreen Bootstrapper\n"
                "或 Standalone x64）后重新启动 AUTOlive：\n"
                "https://developer.microsoft.com/microsoft-edge/webview2/\n\n"
                "诊断详见安装目录 log\\webui.log（native 窗口未启用 reason=webview2_missing）。")
    if reason == "webview_missing":
        return ("AUTOlive 未打开独立窗口：窗口组件（webview）缺失或加载失败。\n\n"
                "本次将以浏览器模式运行（已自动打开浏览器）。\n\n"
                "请重装发行包；仍复现请附安装目录 log\\webui.log 反馈。")
    if reason.startswith("precheck_error"):
        return ("AUTOlive 未打开独立窗口：窗口组件预检失败。\n\n"
                "本次将以浏览器模式运行（已自动打开浏览器）。\n\n"
                f"原因：{reason}\n请附安装目录 log\\webui.log 反馈。")
    return ""


def _alert_native_fallback(reason: str) -> None:
    """frozen 回退态唯一用户可见信号（Eng F5 同款纪律：杜绝无声降级）。
    仅 frozen 且非法回退原因时弹一次；任何失败不阻断启动。"""
    message = _native_fallback_message(reason)
    if not message:
        return
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, "AUTOlive", 0x30)  # MB_ICONWARNING
    except Exception:
        pass


def _offer_bundled_webview2_install() -> bool:
    """webview2_missing 时引导运行随包 Evergreen Bootstrapper（④安装器化 4a）。

    返回 True=已拉起安装器（本次仍以浏览器模式运行；安装完成后重启 AUTOlive
    即恢复独立窗口）。包内无引导器/用户拒绝/任何异常 → False 走纯提示弹窗。"""
    exe_dir = Path(sys.executable).parent
    setup_exe = exe_dir / "MicrosoftEdgeWebview2Setup.exe"
    if not setup_exe.is_file():
        return False
    try:
        import ctypes
        rc = ctypes.windll.user32.MessageBoxW(
            None,
            "AUTOlive 未打开独立窗口：本机缺少 Microsoft Edge WebView2 运行时。\n\n"
            "是否立即运行随包安装器（MicrosoftEdgeWebview2Setup.exe，需联网，约 1 分钟）？\n"
            "安装完成后重启 AUTOlive 即恢复独立窗口。\n\n"
            "（选「否」= 本次以浏览器模式运行，可稍后手动安装）",
            "AUTOlive", 0x34)  # MB_ICONWARNING | MB_YESNO
        if rc == 6:  # IDYES
            subprocess.Popen([str(setup_exe), "/install"], cwd=str(exe_dir))
            logger.info("[native] 已拉起随包 WebView2 安装器（/install）——安装完成后请重启 AUTOlive")
            return True
    except Exception:
        pass
    return False


def _alert_native_child_died(exitcode) -> None:
    """窗口子进程未正常 shown 即死亡（Eng F5）：frozen 下 CLR/WebView2 失败的唯一
    用户可见信号——loguru 告警（含退出码，尽力而为）+ MessageBox，杜绝双击后无声消失。"""
    logger.error(f"[native] 窗口子进程未正常显示即退出（exitcode={exitcode}）——"
                 f"诊断见 stdout/stderr 规格文件（启动目录）与 log\\webui.log")
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None,
            "AUTOlive 窗口启动失败：窗口进程异常退出。\n\n"
            "常见原因：WebView2 Runtime 缺失或损坏（可重装 Evergreen Runtime），\n"
            "或显卡驱动不支持硬件加速。\n\n"
            f"退出码：{exitcode}\n"
            "详细诊断见 AUTOlive 目录下 stdout/stderr 规格文件与 log\\webui.log。",
            "AUTOlive", 0x10)
    except Exception:
        pass


def _install_native_window_watchers() -> None:
    """窗口子进程可见性（Eng F5）：native_mode.activate 的窗口子进程句柄是局部量
    （native_mode.py:200），父进程拿不到——patch SPAWN_CONTEXT.Process 为模块级
    捕获子类（闭包类会被 spawn unpickle 拒绝，冒烟实证）；shown/closed 旗标经
    core.app.native.on；≥0.2s 宽限后分类，防 closed 事件与 check_shutdown 0.1s
    轮询竞态误报。"""
    if getattr(_install_native_window_watchers, "_installed", False):
        return
    _install_native_window_watchers._installed = True
    try:
        from nicegui import core as _core
        _nicegui_native_mod.SPAWN_CONTEXT.Process = _NativeWindowProcessCapture

        _core.app.native.on("shown", lambda *a, **k: _NATIVE_WINDOW_STATE.update(shown=True))
        _core.app.native.on("closed", lambda *a, **k: _NATIVE_WINDOW_STATE.update(closed=True))

        def _watch() -> None:
            import time as _t
            proc = _NATIVE_WINDOW_STATE["process"]
            if proc is None:
                return
            deadline = _t.time() + 30
            while _t.time() < deadline:
                if _NATIVE_WINDOW_STATE["shown"]:
                    return
                code = proc.exitcode
                if code is not None:
                    _t.sleep(0.3)  # ≥0.2s 宽限：closed 事件竞态防误报
                    if _NATIVE_WINDOW_STATE["shown"] or _NATIVE_WINDOW_STATE["closed"]:
                        return
                    _alert_native_child_died(code)
                    return
                _t.sleep(0.5)

        threading.Thread(target=_watch, daemon=True, name="native-window-watcher").start()
    except Exception as e:
        logger.warning(f"[native] watcher 安装失败（不阻断）: {e}")


def _start_tray_manager(icon_path: str | None) -> bool:
    """批 3 托盘（4e）：父进程 NotifyIcon 托盘（frontend/tray.py，尖刀 B 实证）。

    同步等待泵就绪（≤5s）——成败先于 ui.run 判定：失败即回退旧关窗语义
    （confirm_close=True），绝不出现「窗口隐藏却无托盘、用户失去退出途径」。
    菜单「显示」→ WindowProxy.show（method_queue 跨进程，尖刀 A 证 show 复现）；
    「退出」→ 中文确认 → WindowProxy.destroy → closed → stop_and_exit 收尸链。
    """
    def _main_window():
        return getattr(getattr(_nicegui_core.app, "native", None), "main_window", None)

    def _on_show():
        mw = _main_window()
        if mw is None:
            logger.warning("[tray] main_window 不存在——无法恢复窗口")
            return
        mw.show()

    def _on_exit():
        mw = _main_window()
        if mw is None:
            logger.warning("[tray] main_window 不存在——退出走兜底停服")
            _nicegui_core.app.shutdown()
            return
        # 2026-12-30 退出残留修复：不再走 WindowProxy.destroy → closed 链。
        # 实证（pywebview 5.x/6.x winforms 源码）：destroy → Form.Close() 会触发
        # FormClosing → closing 事件 → 本进程安装的托盘否决（_install_closing_veto
        # 恒 return False）把 Close 同步取消并只隐藏窗口 → closed 永不触发 →
        # 窗口子进程不退出 → 父进程 check_shutdown 不触发 → 收尸链不执行
        # （用户实测：托盘退出后 webui+窗口两个进程残留、8086 端口占用无法重开）。
        # 直接跑 stop_and_exit（app.stop() 含 on_shutdown 收尸 → tear_down →
        # atexit → os._exit(0)），守护态窗口子进程随父进程一并终结。
        logger.info("[tray] 托盘退出确认——直接 stop_and_exit 收尸链（绕过 veto 的 destroy 死路）")
        _nicegui_core.stop_and_exit()

    try:
        from frontend import tray as _tray
        print("[tray] start_tray enter", file=sys.stderr, flush=True)
        ok = _tray.start_tray(on_show=_on_show, on_exit=_on_exit, icon_path=icon_path)
        print(f"[tray] start_tray returned {ok}", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[tray] start_tray EXC: {e}", file=sys.stderr, flush=True)
        logger.warning(f"[tray] 托盘启动异常——关窗语义回退确认退出: {e}")
        ok = False
    if not ok:
        logger.warning("[tray] 托盘未启用——关窗语义回退：确认后退出（旧行为）")
        _CLOSE_TO_TRAY_STATE["enabled"] = False
        _nicegui_core.app.native.window_args["confirm_close"] = True
    return ok


class AutoliveApp:
    """AUTOlive 应用程序类"""

    # webui 单例注册（2026-11-09 数字人模型管理批）：tab 与本模块同进程，
    # 函数内延迟 `from frontend.main import APP_HOLDER` 取实例——画面设置
    # 切换角色后自动重启 realface 服务等进程操作走此句柄（模块级定义避免循环
    # import：frontend.main → layout → tabs 的 import 链在本模块加载期闭合）。
    APP_HOLDER = {"app": None}

    # script mode 运行态单例（启动链假启动修复 2026-10-12）：每个浏览器连接都会
    # 重跑 __init__（root page 重入，__init__:106 重入判定），实例字段的运行态会被
    # 重置——running_flag 刷新即"假停止"、my_subprocesses 丢失成孤儿进程。
    # 运行态挂类级 property 共享；dark_mode 等每用户状态不受影响。
    _shared_running = False
    _shared_subprocesses = {}

    # fastrag 计划内停服标记（类级：script mode 重入共享）：『应用并重启 fastrag
    # 服务』/『构建索引』按钮主动杀 server 前置位，_monitor_subprocesses 观测到
    # fastrag 退出时据此跳过「外围程序退出」告警（否则计划内停服被误报为异常，
    # 2026-11-19 用户实测反馈）
    _fastrag_planned_stop = False

    # 最近异常环形缓冲（D1 状态条数据源）：类级 deque（script mode 重入共享），
    # 监控（_monitor_subprocesses）与启动编排（run_external_program / D-14）都写入，
    # 消息入缓冲前经 redact_exception 脱敏（DX 义务）。
    _shared_exception_buffer = deque(maxlen=10)

    # UI-16 同期（TODOS 2026-09-23 节竞态条）：UI executor 线程与 /sys_cmd
    # async endpoint 并发启停的 TOCTOU 窗口收口——类级锁串行化运行态写入。
    # 读侧（状态条轮询）不加锁（bool 原子读；GIL 下无撕裂）。
    _running_flag_lock = threading.Lock()

    # 登录会话令牌表（类级共享：script mode 每连接重跑 __init__，不能落实例字段；
    # token -> user_info）。纯内存态：webui 重启即全部失效，浏览器需重新登录。
    # 页面构建阶段读不到 app.storage.tab（tab_id 由 websocket 握手才建立），
    # 故登录态以「内存令牌表 + 会话 cookie」承载（见 _enter_after_login）。
    _shared_sessions: dict = {}
    _AUTH_COOKIE = "autolive_auth"

    @property
    def running_flag(self) -> bool:
        return AutoliveApp._shared_running

    @running_flag.setter
    def running_flag(self, value) -> None:
        with AutoliveApp._running_flag_lock:
            AutoliveApp._shared_running = bool(value)

    @property
    def my_subprocesses(self) -> dict:
        return AutoliveApp._shared_subprocesses

    @my_subprocesses.setter
    def my_subprocesses(self, value: dict) -> None:
        # 测试与重置路径用赋值换新 dict；类级引用替换保持跨重入共享
        AutoliveApp._shared_subprocesses = value if isinstance(value, dict) else {}

    # ============ D1 运行状态条数据源（类级运行态的读取/写入便捷层） ============

    @classmethod
    def push_exception(cls, module: str, message: str, *, fix_hint: str = "") -> dict:
        """异常入环形缓冲（D1）：脱敏后追加，供状态条展示。

        Args:
            module: 模块名（main / realface_realtime / fastrag …）
            message: 异常消息（入缓冲前经 redact_exception 脱敏）
            fix_hint: 修复指引（D-14 三类：重登录/改端口/查路径）

        Returns:
            入缓冲的条目 dict（ts/module/message/fix_hint）
        """
        from frontend.utils.redact import redact_exception
        entry = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "module": module,
            "message": redact_exception(message),
            "fix_hint": str(fix_hint or ""),
        }
        cls._shared_exception_buffer.append(entry)
        return entry

    @classmethod
    def recent_exceptions(cls) -> list:
        """最近异常列表（时间正序，最新在末尾；上限 10 条）。"""
        return list(cls._shared_exception_buffer)

    def subprocess_health(self) -> list:
        """子进程健康快照（D1 状态条数据源）：[(name, alive)]。

        alive: True=存活 / False=已退出 / None=探测失败未知。
        """
        snap = []
        for name, proc in list(self.my_subprocesses.items()):
            try:
                snap.append((name, proc.poll() is None))
            except Exception:
                snap.append((name, None))
        return snap

    def send_chat_message(self, msg_type: str, content: str) -> bool:
        """聊天页按钮统一发送（修复 2026-10-25 实测批次：webui 重构自 webui-bak
        时 AutoliveApp 丢失此方法——layout.py:1686 hasattr 判定 False 致
        chat_send_callback=None，聊天框/直接复读恒报"发送失败——请确认系统已启动"）。

        语义与主进程 main.py send_chat_message 同构：POST core /send（webui
        /send 同构 payload）——reread/reread_top_priority 走 reread_handle
        （手动直通，999 链路），comment 走弹幕链（chat_source=chatbox 进聊天记录）。
        Returns: 是否成功（失败 notify 由调用方 talk 页承接）。
        """
        import json as _json
        import urllib.request as _urllib
        cfg = self.config._config
        main_api_ip = "127.0.0.1" if cfg.get("api_ip") == "0.0.0.0" else cfg.get("api_ip", "127.0.0.1")
        main_api_port = cfg.get("api_port", 8000)
        url = f'http://{main_api_ip}:{main_api_port}/send'
        payload = {"type": msg_type, "data": {
            "username": (cfg.get("talk") or {}).get("username", "主人"),
            "content": content, "chat_source": "chatbox"}}
        try:
            req = _urllib.Request(url, data=_json.dumps(payload).encode('utf-8'),
                                  headers={'Content-Type': 'application/json'})
            with _urllib.urlopen(req, timeout=10) as resp:
                resp_data = _json.loads(resp.read().decode('utf-8'))
            return isinstance(resp_data, dict) and resp_data.get("code") == 200
        except Exception as e:
            logger.error(f"聊天发送失败（{msg_type}）：{e}")
            return False

    def __init__(self):
        """初始化应用程序

        NiceGUI 3.x script mode（整合修复 2026-10-06）：顶层构建 UI 的主脚本被注册为
        root page——每个浏览器连接都会 runpy 重跑本模块与 main()（__name__='__main__'）。
        重入（server 已启动）时跳过 Audio/数据库/目录等重活，仅保留 config 与状态字段
        ——重活每次执行就是"前端不断重启"现象的根因（Audio init 约 12s）。
        """
        # webui 单例注册（script mode 重入幂等：同实例逻辑，覆盖注册无害）
        AutoliveApp.APP_HOLDER["app"] = self
        # 初始化基础路径
        self.base_path = get_base_path()

        # 初始化配置（必须在 _init_directories 之前；webui 进程内单例，重入幂等）
        config_path = get_config_path()
        self.config = init_config(str(config_path))

        # NiceGUI 3.x 重入判定：server 已启动 = 本次为 root page 重跑（非首次启动）
        from nicegui import core as _nicegui_core
        self._reentry = bool(getattr(_nicegui_core.app, "is_started", False))
        if not self._reentry:
            # 恢复出厂基线自维护（/autoplan 批准批次 C6 项，TODOS #8）：bak 缺失时
            # 从当前 config.json 固化一份，factory（:614）不再必炸。幂等，仅首次固化。
            _bak = os.path.join(str(self.base_path), "config.json.bak")
            ensure_config_backup(str(get_config_path()), _bak)
        if self._reentry:
            logger.debug("AutoliveApp 重入（script mode root page）——跳过重活初始化")

        # 初始化目录（重活，仅首次）
        if not self._reentry:
            self._init_directories()
        
        # 初始化主题管理器
        self.theme_manager = init_theme_manager(self.config._config)
        
        # 初始化UI组件
        self.control_buttons = ControlButtons(self.config._config)
        self.login_form = LoginForm(self.config._config)
        self.theme_manager_ui = ThemeManager(self.config._config)

        # 状态变量（运行态挂类级 property——见类头注释；此处不重置）
        self.user_info = None

        # 暗夜模式（任务7/DG-B8：单实例收敛 + 按配置初始化——先于任何 UI 构建
        # 与 check_login，登录页不闪白；缺省 light）
        self.dark_mode = ui.dark_mode()
        self.dark_mode.value = bool(
            get_nested_value(self.config._config, "webui", "dark_mode", default=False)
        )

        # 初始化Audio类（与原文件 webui-bak.py L141 一致；重活，重入跳过）
        if self._reentry:
            self.audio = None
        else:
            try:
                from utils.audio import Audio
                self.audio = Audio(str(get_config_path()), type=2)
                logger.info("Audio初始化完成")
            except Exception as e:
                logger.warning(f"Audio初始化失败: {e}")
                self.audio = None

        # 初始化数据分析模块（与原文件 webui-bak.py L4939-4941 一致；重活，重入跳过）
        if self._reentry:
            self.data_analysis = None
        else:
            try:
                from utils.data_analysis import Data_Analysis
                self.data_analysis = Data_Analysis(str(get_config_path()))
                logger.info("数据分析模块初始化完成")
            except Exception as e:
                logger.warning(f"数据分析模块初始化失败: {e}")
                self.data_analysis = None

        # 变声服务前端托管（C3 懒启动，2026-11-03 终门 uc1c 裁决）：进前端**不再
        # 直接拉起** rvc-vc 子进程（原实现每次重入都有 alive 2s 探测 vs 120s 就绪
        # 窗竞态双拉风险，且 GPU/CPU 常驻）——首次使用变声功能时 ensure_rvc_vc()
        # （svc 页挂点）按 C2 终版单例判定自动拉起，闲置自动休眠
        # （rvc_service.start_idle_monitor）。不注册状态条占位（2026-11-03 用户
        # 实测裁决：不使用变声时常驻胶囊是噪音，服务拉起后胶囊自然出现）。
        if bool(get_nested_value(self.config._config, "rvc_vc", "enabled")):
            logger.info("[rvc-vc] 懒启动模式：进程未拉起，首次使用变声时自动拉起"
                        "（闲置自动休眠；拉起后状态条可查）")

        if self._reentry:
            logger.debug("AUTOlive 应用程序初始化完成（重入）")
        else:
            logger.info("AUTOlive 应用程序初始化完成")
    
    def _init_directories(self):
        """初始化必要的目录"""
        # 日志目录
        log_dir = get_log_dir()
        logger.debug(f"日志目录: {log_dir}")
        
        # 输出目录
        output_dir = get_output_dir()
        logger.debug(f"输出目录: {output_dir}")
        
        logger.debug("项目相关文件夹初始化完成")
    
    def set_config(self, *keys, value):
        """
        设置配置值
        
        Args:
            *keys: 配置键路径
            value: 配置值
        """
        self.config.set(*keys, value=value)
        self.config.save()
    
    def save_config(self):
        """保存配置到文件（与原文件 webui-bak.py L2710-2759 一致）"""
        try:
            # 从UI组件读取配置值
            from frontend.ui.tabs.common_config import save_common_config
            config_data = save_common_config(self.config._config)

            # 更新配置
            self.config._config.update(config_data)

            # 保存到文件
            self.config.save()
            ui.notify(position="top", type="positive", message="配置保存成功")
            logger.info("配置保存成功")
        except Exception as e:
            ui.notify(position="top", type="negative", message=f"配置保存失败: {e}")
            logger.error(f"配置保存失败: {e}")
    
    # 外围模块显示名（D-14 部分启动 notify 文案用）
    _MODULE_LABELS = {
        "main": "主系统",
        "realface_realtime": "RealFace 推理",
        "fastrag": "知识库服务",
    }

    def start_programs(self) -> list:
        """启动外围服务（RealFace 实时推理 + fastrag 知识库），返回启动失败列表。

        coordination_program 配置驱动拉起已随模块退役移除（/autoplan 批准批次
        删除批，任务书"联动程序此功能已弃用，直接移除"）；RealFace/fastrag 的
        拉起均显式 shell=False + list 传参（native H1）。

        Returns:
            [(module, reason, fix_hint), ...]——D-14 外围失败分级：调用方
            （run_external_program）降级继续（拉起主系统），仅告警不中断。
        """
        config_data = self.config._config
        failures = []

        # RealFace 实时推理服务器（计划 §4.2：开关双检 + 端口幂等 + 身份验证）
        ok, reason, fix_hint = self._start_realface_realtime(config_data)
        if not ok:
            failures.append(("realface_realtime", reason, fix_hint))

        # fastrag 知识库服务（计划 §6.2）
        ok, reason, fix_hint = self._start_fastrag(config_data)
        if not ok:
            failures.append(("fastrag", reason, fix_hint))

        return failures

    def _start_main_system(self):
        """拉起主系统 main.py 子进程（编排层，启动链假启动修复 2026-10-12）。

        start_programs 只负责配置驱动的外围程序（coordination/realface/fastrag，
        tests/test_startup_wiring.py 锁定其行为）；main.py 主系统的拉起属启动
        编排。shell=False + list 传参（native H1 规范）。

        Returns:
            (ok, reason, fix_hint)——D-14：关键模块失败 → 调用方复位 running_flag
            并弹 negative 通知（主系统失败=整体失败，不做降级）。
        """
        main_py = os.path.join(str(getattr(self, "base_path", os.getcwd())), "main.py")
        if not os.path.exists(main_py):
            logger.error(f"主系统入口不存在: {main_py}（problem=入口缺失；fix=检查仓库完整性）")
            return False, f"主系统入口不存在: {main_py}", "请检查安装完整性（main.py 缺失）"
        logger.info(f"运行程序: main 主系统 位于: {os.path.dirname(main_py)}")
        try:
            # 发行改造阶段 C3（2026-11-22）：frozen 下 sys.executable 是
            # AUTOlive.exe 本身——主系统必须经注册中心 runtime312 解释器拉起
            # （源码模式解析结果同为 runtime312\python.exe，行为对齐 bat 链）
            interpreter = resource_paths.runtime_python()
            if not interpreter:
                logger.error("runtime312 解释器缺失（problem=解释器链全候选缺失；"
                             "fix=检查发行包 runtime312/ 完整性）")
                return False, "runtime312 解释器缺失", "请检查安装完整性（runtime312/ 缺失）"
            # 窗口标志纪律（Eng E-5）：无控制台 exe 下 CREATE_NO_WINDOW 防子进程黑窗；
            # stdout/stderr 落盘对齐 realface/fastrag 模式（禁控制台后 print 即丢失，无从取证）。
            log_dir = str(get_log_dir())
            os.makedirs(log_dir, exist_ok=True)
            main_log_path = os.path.join(log_dir, "main.log")
            main_log_f = open(main_log_path, "ab", buffering=0)
            main_log_f.write(f"\n===== 启动 {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n".encode("utf-8"))
            process = subprocess.Popen(
                [interpreter, main_py],
                cwd=str(os.path.dirname(main_py)), shell=False,
                stdout=main_log_f, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._main_log_f = main_log_f  # 保引用防 GC 关闭句柄（对齐 realface 模式）
            self.my_subprocesses["main"] = process
            return True, "", ""
        except Exception as e:
            logger.error(f"启动主系统 main 失败: {e}")
            return False, f"启动主系统进程失败: {e}", "请查看完整日志；若提示端口占用请修改端口配置"

    def _start_realface_realtime(self, config_data: dict):
        """拉起 RealFace realtime_serve 服务（计划 §4.2 + Eng 义务⑨⑬）。

        - 开关双检：visual_body == "realface_realtime" 且 realface_realtime.enable
        - 解释器存在性校验（缺失报错附修复动作）
        - 端口幂等探测 + GET /status 身份验证（占用者未必是 realtime_serve）
        - 训练进行中检测（双向显存防护）
        - 显式 shell=False + list 传参（native H1）

        Returns:
            (ok, reason, fix_hint)——D-14：ok=False 时由调用方（start_programs
            → run_external_program）降级继续并汇总告警；开关未启用/训练中/
            已在运行等"主动跳过"不算失败。
        """
        try:
            ed_cfg = config_data.get("realface_realtime", {})
        except Exception:
            ed_cfg = {}
        if config_data.get("visual_body") != "realface_realtime" or not ed_cfg.get("enable"):
            return True, "", ""

        # 解释器自动探测+记忆（2026-10-26 配置面收敛：不再来自用户配置）
        from utils.realface_realtime.runtime import (
            find_free_port, probe_identity, resolve_interpreter, write_runtime)
        interpreter = resolve_interpreter(config_data)  # 外层 config（内部自取 realface_realtime 节）
        if not interpreter or not os.path.exists(interpreter):
            logger.error(
                "RealFace 解释器未找到。problem=runtime312 缺失；"
                "cause=项目根 runtime312 与 RealFace 安装目录均无 python.exe；"
                "fix=检查迁移（python Scripts/migrate_runtime_check.py --dry-run），或安装 RealFace 到 D:\\AI\\RealFace"
            )
            return False, "RealFace 解释器未找到（runtime312 缺失）", "检查迁移：python Scripts/migrate_runtime_check.py --dry-run"

        # 虚拟摄像头启动检测（2026-10-31 画面设置批次，任务书：进入系统后检测
        # 是否安装摄像头——画面输出的基本支持，若没有安装则执行安装）。
        # 未安装→编程化安装（UAC 弹窗用户确认，与『画面设置』页同一共享函数）；
        # 失败不阻断拉起（服务可运行，仅画面输出不可用），告警给出去处。
        from utils.realface_realtime.helpers import install_unity_capture, query_unity_capture
        cam_ok, cam_name = query_unity_capture()
        if not cam_ok:
            ui.notify(position="top", type="warning",
                      message="未检测到虚拟摄像头——正在执行安装（请在弹出的 UAC 窗口确认）……")
            try:
                install_unity_capture("AUTOlive 数字人", str(get_base_path()))
            except Exception as e:
                logger.error(f"虚拟摄像头自动安装失败: {e}")
                ui.notify(position="top", type="negative", timeout=10,
                          message="虚拟摄像头安装失败，数字人画面无法输出：" + str(e))
            else:
                cam_ok, cam_name = query_unity_capture()
                if cam_ok:
                    ui.notify(position="top", type="positive",
                              message="虚拟摄像头 " + cam_name + " 安装完成")
                else:
                    ui.notify(position="top", type="warning", timeout=10,
                              message="虚拟摄像头安装命令已执行但未检测到设备（可能需重启系统）"
                                      "——在此之前数字人画面无法输出；可在『画面设置』页重试")

        # 训练进行中检测（双向显存防护，16GB 卡训练与推理不可并存）
        try:
            from utils.train_streamer import pipeline as _train_pipeline
            if getattr(_train_pipeline, "training_running", False):
                logger.warning(
                    "训练正在进行中，启动实时推理服务器将导致 GPU 显存冲突（16GB 卡）——已跳过拉起，建议错开"
                )
                ui.notify(position="top", type="warning",
                          message="训练进行中，实时推理服务未启动（显存冲突风险），建议错开")
                return True, "", ""
        except ImportError:
            pass

        realface_dir = os.path.join(str(get_base_path()), "realface")
        if not os.path.isdir(realface_dir):
            logger.error(
                f"RealFace 运行副本目录不存在：{realface_dir}。problem=副本缺失；"
                f"cause=尚未执行复制；fix=运行 scripts/copy_realface.py 一键复制脚本"
            )
            return False, f"RealFace 运行副本目录不存在：{realface_dir}", "请运行 scripts/copy_realface.py 一键复制脚本"

        # 角色包权重预检（2026-11-10 用户实报：数据包 checkpoint 被删后服务
        # exit=1 模糊报错）——拉起前确认 checkpoint/new.pt（Generator 权重）
        # 与 audio2lip.pt（口型权重）在位，缺失给可行动指引（重新部署）。
        # 2026-11-10 tuber 角色库改造：数据包=仓库根 tuber/{启用角色}。
        character_name = str(ed_cfg.get("character_dir") or "wy")
        pkg_ckpt = os.path.join(str(resource_paths.tuber_root(character_name)), "checkpoint")
        # 仅角色包目录已存在时查完整性（目录整体缺失=数据包未部署，保持原行为
        # 由服务端报错；测试假环境同理跳过）
        if os.path.isdir(pkg_ckpt):
            missing = [f for f in ("new.pt", "audio2lip.pt")
                       if not os.path.isfile(os.path.join(pkg_ckpt, f))]
            if missing:
                reason = (f"角色包 {character_name} 缺口型权重文件：{', '.join(missing)}"
                          f"（{pkg_ckpt}）")
                fix_hint = ("在『训练主播』页重新部署该角色（训练编排部署步会从"
                            " ckpt_models 权威副本恢复角色包权重），或重新训练")
                logger.error(f"{reason}。problem=角色包权重缺失；cause=数据包 checkpoint 不完整"
                             f"（可能被手动清理/删除）；fix={fix_hint}")
                return False, reason, fix_hint
        # 素材段预检（2027-01-02 悖论根修，选择链已放开素材校验——本处为启动
        # 校验）：orifra 无素材段时服务无法生成画面、拉起即败——提前拦截并给
        # 可行动指引。选择链校验只管权重面（digital_human_models.validate_switch）。
        pkg_root = str(resource_paths.tuber_root(character_name))
        orifra = os.path.join(pkg_root, "orifra")
        segments = ([d for d in os.listdir(orifra)
                     if os.path.isdir(os.path.join(orifra, d))]
                    if os.path.isdir(orifra) else [])
        if os.path.isdir(pkg_root) and not segments:
            reason = (f"启用角色 {character_name} 数据包 orifra 无素材段（{orifra}）"
                      f"——服务无法生成画面")
            fix_hint = ("在『动作编排』页为该角色添加画面素材后重启系统，"
                        "或在『画面设置』选择已有素材的其它角色")
            logger.error(f"{reason}。problem=启用角色素材段缺失；cause=orifra 无段目录；"
                         f"fix={fix_hint}")
            return False, reason, fix_hint

        port = int(ed_cfg.get("port", 8000)) if ed_cfg.get("port") else 8000
        # host/API Token 已退役（2026-10-26）：控制面为纯本机回环（全系统消费方
        # 硬编码 127.0.0.1），省略 --host/--api-token 用服务端默认（回环+无鉴权）。

        # 端口策略（2026-10-26 收敛为内部量）：优先 8000；被 realtime_serve 占用
        # →复用（幂等跳过）；被其他服务占用→自动切换到可用端口（三段式告知，
        # 实际端口写运行时文件，消费方经 resolve_api_base 统一解析）。
        identity = probe_identity(port)
        if identity == "realtime_serve":
            write_runtime(port, interpreter)
            logger.warning(f"RealFace realtime_serve 已在运行（端口 {port}），跳过拉起")
            ui.notify(position="top", type="warning",
                      message=f"RealFace 服务已在运行（端口 {port}），跳过重复拉起")
            return True, "", ""
        if identity == "other":
            switched = find_free_port(port + 1)
            logger.warning(
                f"端口 {port} 被其他 HTTP 服务占用（响应非 realtime_serve），"
                f"已自动切换到 {switched}。problem=端口冲突已自动规避；"
                f"cause={port} 被未知服务占用；fix=无需处理（运行时文件已记录新端口），"
                f"如需固定端口可结束占用 {port} 的进程"
            )
            ui.notify(position="top", type="warning",
                      message=f"端口 {port} 被占用，数字人服务自动切换到 {switched}")
            port = switched
        # identity == "free"（连接失败 = 端口空闲）→ 直接用 preferred

        # 参数映射（config.realface_realtime → RUNBOOK 启动参数表）
        # 帧参数预检（2026-10-31 画面设置批次 F3）：服务端 config.py 对越界值
        # 直接 ValueError（拉起即崩）——启动链先 clamp 到合法域并告知
        # （buffer∈[1,300]，preroll∈[0,buffer]；任务书"预填充帧数需小于缓冲帧数"）。
        def _int_cfg(key, default):
            try:
                return int(str(ed_cfg.get(key, default)).strip())
            except (TypeError, ValueError):
                return default

        def _float_cfg(key, default):
            try:
                return float(str(ed_cfg.get(key, default)).strip())
            except (TypeError, ValueError):
                return default
        raw_buffer = _int_cfg("buffer_frames", 16)
        raw_preroll = _int_cfg("preroll_frames", 8)
        buffer_frames = min(max(raw_buffer, 1), 300)
        preroll_frames = min(max(raw_preroll, 0), buffer_frames)
        if (buffer_frames, preroll_frames) != (raw_buffer, raw_preroll):
            ui.notify(position="top", type="warning",
                      message=f"帧参数越界已自动修正：缓冲={buffer_frames}（1-300），"
                              f"预填充={preroll_frames}（须≤缓冲）；可在『画面设置』页调整")
        from utils.realface_realtime.runtime import (compiled_launch_cmd,
                                                     REALTIME_SERVE_ENTRY)
        # 编译保护面双入口（2026-12-25 C 项：目标=代码保护）：暂存副本内
        # realtime_serve 编译为 .pyd（Nuitka loader 无 get_code，`-m` 必败）→
        # -c 直调入口（真机试验等效：argparse 吃后续 argv）；无 .pyd=源码 -m 回退。
        cmd = compiled_launch_cmd(
            interpreter, realface_dir,
            marker_pyd="realtime_serve.cp312-win_amd64.pyd",
            c_entry=REALTIME_SERVE_ENTRY,
            fallback_cmd=[str(interpreter), "-m", "realtime_serve.main"])
        # character_dir 语义升级（2026-11-10 tuber 角色库改造）：键值=当前启用
        # 角色名，服务加载绝对路径 tuber/{角色}（每角色一个数据包，画面设置
        # 切换=写此键+服务重启加载对应包）。
        cmd += ["--character-dir", str(resource_paths.tuber_root(
            str(ed_cfg.get("character_dir", "wy"))))]
        cmd += ["--target-fps", str(_int_cfg("target_fps", 25))]
        cmd += ["--buffer-frames", str(buffer_frames)]
        cmd += ["--preroll-frames", str(preroll_frames)]
        face_repair = ed_cfg.get("face_repair", "adaptive")
        if face_repair and face_repair != "off":
            cmd += ["--face-repair", face_repair]
        gaze = ed_cfg.get("gaze_correction", "adaptive")
        if gaze and gaze != "off":
            cmd += ["--gaze-correction", gaze]
        cmd += ["--gaze-convergence", str(ed_cfg.get("gaze_convergence", 0.05))]
        # 段播放调度已退役（2026-10-26）：默认全部素材自然排序轮播（--segments auto），
        # 画面接管统一走『动作编排』页（默认画面池/规则序列经 /segment/schedule 下发）
        cmd += ["--segments", "auto"]
        # 统一画布合成层（2026-10-27 画面输出批次，R-ceo9/F-M3）：几何单一来源=
        # AUTOlive 配置键（realface_realtime.canvas_w/h 等），会话启动下发服务端
        cmd += ["--canvas-w", str(ed_cfg.get("canvas_w", 1280))]
        cmd += ["--canvas-h", str(ed_cfg.get("canvas_h", 720))]
        if ed_cfg.get("composite_enabled", True) is False:
            cmd += ["--no-composite"]
        _default_bg = str(ed_cfg.get("composite_default_bg", "") or "")
        if _default_bg:
            cmd += ["--composite-default-bg", _default_bg]
        # 长直播劣化检测器参数注入（2026-12-09 批次 T1/c3：degrade_* 四键 →
        # REALFACE_DEGRADE_* 环境变量，服务进程 os.environ 读取；进程级注入对齐
        # REALFACE_SEAMLESS 先例，子进程自然继承）
        try:
            os.environ["REALFACE_DEGRADE_WINDOW_S"] = str(_float_cfg(
                "degrade_window_s", 600.0))
            os.environ["REALFACE_DEGRADE_GEN_RATIO"] = str(_float_cfg(
                "degrade_gen_ratio", 1.5))
            os.environ["REALFACE_DEGRADE_UNDERRUN_RATIO"] = str(_float_cfg(
                "degrade_underrun_ratio", 0.3))
            os.environ["REALFACE_DEGRADE_COOLDOWN_S"] = str(_float_cfg(
                "degrade_cooldown_s", 1800.0))
        except Exception as e:
            logger.warning(f"劣化检测参数注入失败（服务端用默认值）: {e}")
        # A 层 allocator 配置注入（2026-12-10 不重启四层方案，autoplan rec 批准：
        # F6 实证前批遗漏——expandable_segments 直击变长碎片+WDDM 映射退化；
        # 训练侧 train_fine_tune.py:39 与 materials.py:558 双先例）。
        # 直接赋值 override 非 setdefault（N1：防用户环境已有旧值时静默失效），
        # 子进程 Popen 无 env= 参数即全量继承 os.environ（877 块同款）。
        try:
            os.environ["PYTORCH_CUDA_ALLOC_CONF"] = (
                "expandable_segments:True,garbage_collection_threshold:0.8")
            logger.info(f"[realface] allocator 配置注入（override）: "
                        f"PYTORCH_CUDA_ALLOC_CONF={os.environ['PYTORCH_CUDA_ALLOC_CONF']}")
        except Exception as e:
            logger.warning(f"allocator 配置注入失败（服务端用默认分配器）: {e}")
        # B 层维护间隔键注入（C3：REALFACE_MAINTAIN_INTERVAL_S，仅启动期生效）
        try:
            os.environ["REALFACE_MAINTAIN_INTERVAL_S"] = str(_float_cfg(
                "maintain_interval_s", 1200.0))
        except Exception as e:
            logger.warning(f"维护间隔注入失败（服务端用默认值）: {e}")
        # R2/R3/R6 新键注入（2026-12-12 根修批次：漂移信号/p95 触发/pristine
        # 增速阈值——服务端 from_env 读取并钳制；直接赋值 override 同 N1 先例）
        try:
            os.environ["REALFACE_MAINTAIN_DRIFT_RATIO"] = str(_float_cfg(
                "maintain_drift_ratio", 1.2))
            os.environ["REALFACE_DEGRADE_GEN_P95_RATIO"] = str(_float_cfg(
                "degrade_gen_p95_ratio", 3.5))
            os.environ["REALFACE_PRISTINE_FALLBACK_ALERT_RATE"] = str(_float_cfg(
                "pristine_fallback_alert_rate", 1500.0))
        except Exception as e:
            logger.warning(f"R2/R3/R6 新参数注入失败（服务端用默认值）: {e}")
        cmd += ["--host", "127.0.0.1"]
        cmd += ["--port", str(port)]

        # L3 摄像头守护进程托管（2026-12-13 商用级根治批次，autoplan rec）：
        # 长驻持有 pyvirtualcam 句柄+ring 读端——推理进程 R4 重启零观感（OBS
        # 持续有帧）。先于推理进程启动；推理重启（树杀）不触及本进程（独立
        # ManagedProcess 注册，stop_programs 独立停止）。
        cam_daemon_enabled = str(os.environ.get('REALFACE_CAM_DAEMON',
                                                '1')).strip() not in ('0', 'false', 'False')
        if cam_daemon_enabled and 'realface_cam_daemon' not in self.my_subprocesses:
            try:
                interpreter_rt = interpreter  # :724 resolve_interpreter 已赋值
                from utils.realface_realtime.runtime import (compiled_launch_cmd,
                                                             CAMERA_DAEMON_ENTRY)
                daemon_cmd = compiled_launch_cmd(
                    interpreter_rt, realface_dir,
                    marker_pyd="realtime_serve.cp312-win_amd64.pyd",
                    c_entry=CAMERA_DAEMON_ENTRY,
                    fallback_cmd=[str(interpreter_rt), "-m",
                                  "realtime_serve.camera_daemon"])
                daemon_cmd += ["--ring-name", "autolive_cam_ring"]
                daemon_log = os.path.join(log_dir if 'log_dir' in dir() else str(get_log_dir()),
                                          "realface_cam_daemon.log")
                daemon_f = open(daemon_log, "ab", buffering=0)
                d_stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                daemon_f.write(f"\n===== 启动 {d_stamp} =====\n".encode("utf-8"))
                daemon_env = dict(os.environ)
                daemon_env["PYTHONUNBUFFERED"] = "1"  # print 直落盘（排障实时性）
                daemon_proc = subprocess.Popen(
                    daemon_cmd, cwd=realface_dir, shell=False,
                    stdout=daemon_f, stderr=subprocess.STDOUT,
                    env=daemon_env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.my_subprocesses["realface_cam_daemon"] = daemon_proc
                self._realface_cam_daemon_log_f = daemon_f  # 保引用防 GC
                logger.info(f"运行程序: realface_cam_daemon（PID {daemon_proc.pid}，"
                            "L3 摄像头守护——推理重启零观感）")
            except Exception as e:
                logger.warning(f"camera_daemon 拉起失败（回退内嵌摄像头模式）: {e}")

        try:
            # 显式 shell=False + list 传参（native H1：路径含空格/中文不会被 cmd.exe 打碎）
            # stdout/stderr 落盘（2026-10-16 排障缺口：realtime_serve 全 print 输出
            # 随 webui 控制台丢失，出画失败无从取证）
            log_dir = str(get_log_dir())
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.join(log_dir, "realface_realtime.log")
            log_f = open(log_path, "ab", buffering=0)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            log_f.write(f"\n===== 启动 {stamp} 端口 {port} =====\n".encode("utf-8"))
            process = subprocess.Popen(cmd, cwd=realface_dir, shell=False,
                                       stdout=log_f, stderr=subprocess.STDOUT,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.my_subprocesses["realface_realtime"] = process
            self._realface_log_f = log_f  # 保引用防 GC 关闭句柄
            write_runtime(port, interpreter)  # 实际端口/解释器入运行时文件（消费方统一解析）
            logger.info(f"运行程序: realface_realtime（PID {process.pid}，端口 {port}，日志 {log_path}）")
            return True, "", ""
        except Exception as e:
            logger.error(f"启动 RealFace realtime_serve 失败: {e}")
            return False, f"启动 RealFace realtime_serve 失败: {e}", "请查看完整日志（log/realface_realtime.log）定位原因"

    # -------------------- 长直播空闲自愈重启（2026-12-09 批次 T3/E4） --------------------

    @staticmethod
    def _realface_restart_decision(*, interval_s: float, service_alive: bool,
                                 runtime_s: float, seg_chunk_total,
                                 last_push_age_s, idle_min_s: float = 60.0):
        """空闲自愈重启判定（纯函数，T4 单测面）。

        Returns:
            'restart'——全部条件满足（超时+空闲+无在途推送）；None——不重启。
            fail-safe 原则：任何判定输入缺失（/status 不可达、推送时间未知）
            一律不重启（宁可不重启，不误伤直播）。
        """
        try:
            if interval_s is None or float(interval_s) <= 0:
                return None  # 0/负=禁用路径
            if not service_alive:
                return None  # 服务不在跑：无自愈对象（拉起链/用户负责）
            if runtime_s is None or float(runtime_s) < float(interval_s):
                return None  # 未超时
            # 空闲判定（E2 定案）：无活跃语音段 且 无在途/近期推送
            if seg_chunk_total not in (0, None):
                return None  # 有活跃语音段=句中，重启会断播
            if last_push_age_s is None or float(last_push_age_s) < idle_min_s:
                return None  # 近期有推送（E2：在途 push_full 保护窗）
            return 'restart'
        except (TypeError, ValueError):
            return None

    def _realface_probe_service(self):
        """HTTP 判活 + 空闲面探测（/status；3s 超时）。

        Returns:
            (alive, seg_chunk_total, runtime_s, degrade_state, underruns,
             repair)——前五项不变；repair 为 GPEN CUDA EP 健康 dict
             {capable, provider, available, cuda_available, ep_state}，
             /status 不可达时 repair=None（2026-12-14 autoplan Eng F2：
             空闲挂播零语音时的 EP 事故告警数据源）。
        """
        from utils.realface_realtime.runtime import _runtime_file, read_runtime
        rt = {}
        try:
            rt = read_runtime() or {}
        except Exception:
            pass
        port = int(rt.get('port') or 8000)
        runtime_s = None
        try:
            rt_path = _runtime_file()
            if os.path.exists(rt_path):
                runtime_s = max(0.0, time.time() - os.path.getmtime(rt_path))
        except Exception:
            pass
        alive = False
        seg_chunk_total = None
        degrade_state = None
        underruns = None
        repair = None
        try:
            import requests as _rq
            r = _rq.get(f'http://127.0.0.1:{port}/status', timeout=3)
            if r.status_code == 200:
                data = r.json()
                alive = data.get('state') == 'running'
                seg_chunk_total = data.get('seg_chunk_total')
                degrade_state = data.get('degrade_state')
                underruns = data.get('underruns')
                repair = {
                    'capable': bool(data.get('repair_capable', False)),
                    'provider': data.get('repair_provider'),
                    'available': bool(data.get('repair_available', False)),
                    'cuda_available': bool(data.get('cuda_available', False)),
                    'ep_state': data.get('repair_ep_state', 'off'),
                }
        except Exception:
            pass  # fail-safe：探测失败视为不可判（repair=None 不触发告警）
        return alive, seg_chunk_total, runtime_s, degrade_state, underruns, repair

    def _realface_last_push_age(self):
        """主系统 /realface_status → last_push_time 距今秒数（E2 在途保护窗）。

        Returns:
            秒数；不可达/未知返回 None（fail-safe 不重启）。
        """
        try:
            import requests as _rq
            api_port = int(self.config.get('api_port') or 8000)
            r = _rq.get(f'http://127.0.0.1:{api_port}/realface_status', timeout=3)
            if r.status_code != 200:
                return None
            data = (r.json() or {}).get('data') or {}
            lpt = data.get('last_push_time')
            if not lpt:
                return None
            return max(0.0, time.time() - float(lpt))
        except Exception:
            return None

    def _realface_idle_restart(self) -> bool:
        """空闲窗口重启执行（句柄树杀→_start_realface_realtime 幂等重拉）。

        2026-12-14 T2：句柄在场但进程已死（渲染看门狗自杀/崩溃）→ 跳过
        终止直接重拉（死亡自愈路径）；仅句柄缺失（服务非本 webui 拉起）
        保守放弃返回 False——native F-5（2026-12-12 批次）：保守放弃同步
        升级 alarm_error（旧实现仅 logger.warning 静默失效=R4 验收标准
        「自动恢复生效」的静默落空路径）。
        """
        proc = self.my_subprocesses.get('realface_realtime')
        if proc is None or proc.poll() is not None:
            logger.warning("[realface-restart] 无存活服务句柄（服务可能非本 webui "
                           "拉起）——保守放弃自愈重启，等待用户处理")
            try:
                from utils import alarm_notifier
                alarm_notifier.alarm_error(
                    alarm_notifier.MODULE_DIGITAL_HUMAN,
                    "RealFace 自动重启放弃：无存活服务句柄（服务非本 webui 拉起）",
                    fix_hint="服务可能被外部启动或句柄丢失——自动恢复无法执行，"
                             "请在画面设置页手动重启服务")
            except Exception:
                pass
            return False
        try:
            if proc.poll() is not None:
                # 进程已死（渲染看门狗自杀 os._exit 52/崩溃）——跳过终止直接
                # 重拉（2026-12-14 T2：死亡重拉触发源的执行面；原「保守放弃」
                # 让看门狗自杀后的自动恢复静默落空——句柄在场=本 webui 拉起，
                # 死进程无需终止）
                logger.warning("[realface-restart] 服务进程已死（poll 退出）"
                               "——跳过终止直接重拉（死亡自愈路径）")
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except Exception:
                    subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                                   capture_output=True, timeout=10)
        except Exception as e:
            logger.error(f"[realface-restart] 旧进程终止异常（继续尝试重拉）: {e}")
        # 资源泄漏归属快照（2026-12-17 12H 实拍泄漏主诉：内存 10→18GB/
        # 显存 10→14GB）：每次重拉终止后打显存进程级归属（PDH）+webui 自身
        # RSS——旧进程残留（显存回收延迟/树杀漏网）与 webui 泄漏直接现形。
        try:
            import psutil as _ps
            _me = _ps.Process()
            _rss_mb = _me.memory_info().rss / (1024 * 1024)
            logger.info(f"[realface-restart] 旧进程已终止——webui RSS="
                        f"{_rss_mb:.0f}MB；显存归属：")
            from utils.gpu_probe import gpu_memory_report
            logger.info(gpu_memory_report(top_n=8))
        except Exception as e:
            logger.debug(f"[realface-restart] 资源快照不可用（忽略）: {e}")
        try:
            self.my_subprocesses.pop('realface_realtime', None)
        except Exception:
            pass
        ok, reason, fix = self._start_realface_realtime(self.config._config)
        # runtime 文件 mtime 已被 write_runtime 刷新=计时归零（C1/E4 定案）
        return bool(ok)

    # -------------------- persistent 自动恢复（2026-12-12 根修批次 R4） --------------------

    R4_SUCCESS_COOLDOWN_S = 1800.0   # 成功冷却（对齐 REALFACE_DEGRADE_COOLDOWN_S，native F-2 定案）
    R4_FAIL_COOLDOWN_S = 1800.0      # 失败冷却 ≥1800s
    R4_MAX_FAIL_STREAK = 3           # 连续失败达限 → 停止自动重试转人工

    @staticmethod
    def _realface_persistent_decision(*, enabled, service_alive, degrade_state,
                                      now_s, last_success_at, last_fail_at,
                                      fail_streak, halted,
                                      success_cooldown_s=R4_SUCCESS_COOLDOWN_S,
                                      fail_cooldown_s=R4_FAIL_COOLDOWN_S,
                                      max_fail_streak=R4_MAX_FAIL_STREAK):
        """persistent 自动恢复判定（纯函数，T4 单测面；native F-2/F-11 定案）。

        与 T3 空闲门决策（_realface_restart_decision）的差异：
        - **不带空闲门**——persistent 必在句中（frontend/main.py:955-958 前科
          实证：带空闲门的字面复用永不触发）
        - 触发源=degrade_state=='persistent'（服务端检测器分级，非时间阈值）
        - 决策独立于 restart_interval_s 开关（T3 默认 0 禁用不得短路 R4）

        Returns:
            'restart'——开关启用+服务存活+persistent+冷却外+未达失败上限+未人工 halt；
            None——其余（含输入损坏 fail-safe 不重启）。
        """
        try:
            if halted:
                return None  # 连续失败达限已转人工：停止自动重试
            if not enabled:
                return None  # 禁用四件套之开关（settings/config/内联）
            if not service_alive:
                return None  # 服务不在跑：无自愈对象
            if degrade_state != 'persistent':
                return None  # 仅 persistent 态触发（degraded 走 empty_cache 自愈）
            if fail_streak is not None and int(fail_streak) >= int(max_fail_streak):
                return None  # 失败达限（双保险——halted 为主判）
            if last_success_at is not None and now_s - float(last_success_at) < float(success_cooldown_s):
                return None  # 成功冷却内
            if last_fail_at is not None and now_s - float(last_fail_at) < float(fail_cooldown_s):
                return None  # 失败冷却内（native F-2：防杀/拉风暴）
            return 'restart'
        except (TypeError, ValueError):
            return None

    # -------------------- 死亡重拉+underrun 熔断（2026-12-14 T2 补盲层） --------------------
    # 渲染线程无声挂死于 C 扩展（CUDA/ORT）→ 服务端全部检测（采样/统计/
    # R4'' 增速门）挂在渲染线程上同死 = 检测全盲（degrade 恒 normal）。
    # 前端是唯一幸存观测点：/status 仍可达，underruns 累计持续暴涨。
    UNDERRUN_RATE_RESTART = 1500.0   # 30min 窗增速阈值/h（2026-12-17 12H 实拍校准 500→1500——556/h 形态=重发兜底观众无感的轻微漏损，500 语义过时空转重拉 21 次/12H）
    UNDERRUN_WINDOW_S = 1800.0       # 30min 窗
    UNDERRUN_MIN_SPAN_S = 600.0      # 10min 最小 span（启动期防噪声）
    DEATH_RESTART_COOLDOWN_S = 120.0  # 死亡重拉节流（防秒死循环——T1 豁免 30s+杀 10s+tick 60s ≈ 最快 100s 周期）
    DEATH_MAX_STREAK = 3             # 死亡连击达限 → halted 转人工（防无限拉起循环）
    # 启动超时（2026-12-16 启动期误杀根修）：句柄登记后进程要经历解释器
    # 启动+import torch/ORT+模型加载，实测 ~23s+ 后 /status 才监听——这段
    # 窗口内 HTTP 探测必失败但进程活得好好的，原死亡判据（句柄在场+探测
    # 失败）在启动期必误判（2026-12-16 10:19 实报：点启动 10s 后即误杀
    # 重拉，启动时间翻倍）。进程活着+从未就绪+本超时内 → 等待不算死亡；
    # 超时仍未就绪 = 启动卡死 → 判启动失败重拉（补「起不来」盲区）。
    # 与实测就绪 23s 留 5 倍余量；与死亡节流 120s 同值（超时重拉即入节流）。
    STARTUP_TIMEOUT_S = 120.0

    @staticmethod
    def _realface_circuit_decision(*, enabled, service_alive,
                                   has_handle, underrun_rate_high, now_s,
                                   last_success_at, last_fail_at, fail_streak,
                                   halted, success_cooldown_s, fail_cooldown_s,
                                   max_fail_streak, last_death_restart_at=None,
                                   death_cooldown_s=120.0, death_streak=0,
                                   max_death_streak=3,
                                   proc_dead=None, was_ever_alive=None,
                                   last_start_at=None,
                                   startup_timeout_s=120.0):
        """死亡重拉+underrun 熔断决策（纯函数；T2 单测面）。

        触发源（渲染线程挂死根修批——服务端检测全盲的补盲层）：
        - death_flip：句柄在场+服务已死（看门狗自杀 os._exit 52/崩溃）。
          **句柄在场=本 webui 拉起且预期存活**（2026-12-14 实播修正：原
          was_alive 判据依赖 60s tick 曾观察到 alive——55s 短命进程高概率
          错过整个活窗 → 永不触发=死亡重拉静默失效实锤；用户前端停止走
          stop_program 会终止+清句柄 → has_handle=False 不误拉）。
          **跳过成功冷却**（死亡=硬故障，进程已不存在无杀/拉风暴）——但受
          独立死亡节流（120s，防「拉起成功→秒死」循环）与死亡连击上限
          （3 次→halted 转人工）。
        - underrun_rate_high：30min 窗 underrun 增速 ≥500/h（画面定格的
          显示侧实证——渲染线程死→buffer 空→显示线程 underrun 风暴；
          /status 仍可达，只有前端能看见）。

        2026-12-16 启动期误杀根修：原死亡判据用「HTTP 探测失败」代理「进程
        死亡」，但句柄登记（_start_realface_realtime fire-and-forget）到
        /status 监听之间是模型加载窗口——探测必失败而进程活着，启动期任意
        tick 必误判误杀（terminate 正在启动的服务→重拉，启动时间翻倍）。
        修正=观测面完备时（proc_dead/was_ever_alive 明确传入）先过启动期
        保护门：进程活着（poll None）+从未观测到存活+宽限内 → 等待不算
        死亡；超宽限仍不就绪=启动卡死 → 落入下方死亡翻转重拉（受死亡节流
        约束防拉起风暴）。真死亡（proc_dead=True，poll 事实）不受宽限拦截
        ——poll 立即可判，T2 的 55s 短命进程目标不回归。观测面缺失
        （proc_dead=None，测试/旧调用面）→ 不启用保护门，原判据兜底。

        退避/上限复用 R4 persistent 记账（同一状态池防双链互搏）。
        Returns:
            'restart'——任一触发源成立且冷却外/未达上限/未人工 halt；
            None——其余（fail-safe 不重启）。
        """
        try:
            now_f = float(now_s)  # fail-safe 统一转换（损坏输入→except→None）
            if halted:
                return None
            if not enabled:
                return None
            if fail_streak is not None and int(fail_streak) >= int(max_fail_streak):
                return None
            if int(death_streak) >= int(max_death_streak):
                return None  # 死亡连击达限（拉起成功不进 fail_streak——独立上限）
            if last_fail_at is not None and now_f - float(last_fail_at) < float(fail_cooldown_s):
                return None  # 失败冷却内（native F-2：防杀/拉风暴）
            # 启动期保护门（2026-12-16 根修——观测面完备时先行）：进程明确
            # 活着（proc_dead=False）+从未观测到存活（was_ever_alive=False）
            # = 句柄登记后的模型加载窗口 → 宽限内等待，不判死亡。
            if (proc_dead is False and was_ever_alive is False):
                if (last_start_at is None
                        or now_f - float(last_start_at) < float(startup_timeout_s)):
                    return None  # 启动宽限内：加载中，HTTP 未监听≠死亡
                # 落穿=启动卡死（进程活着但 ≥timeout 从未就绪）→ 下方通用
                # 死亡翻转判据重拉（受死亡节流约束——防「起不来→拉」风暴）
            if (has_handle and not service_alive
                    and (last_death_restart_at is None
                         or now_f - float(last_death_restart_at)
                         >= float(death_cooldown_s))):
                return 'restart'  # 死亡翻转：句柄在场的意外死亡（跳过成功冷却）
            if last_success_at is not None and now_f - float(last_success_at) < float(success_cooldown_s):
                return None  # 成功冷却内（underrun 源专用——死亡源已上方放行）
            if underrun_rate_high and service_alive:
                return 'restart'  # underrun 暴涨：画面定格实证
            return None
        except (TypeError, ValueError):
            return None

    def _realface_check_repair_ep(self, alive, repair, state):
        """GPEN CUDA EP 事故边沿告警（2026-12-14 autoplan Eng F2[High]）。

        常驻 15s tick 调用，覆盖空闲挂播零语音（推送飞行期健康消费的盲区）。
        事故判据唯一：服务活着 & 修复本应可用（repair_capable）& torch 看得到
        CUDA 设备（cuda_available）但 ORT CUDA EP 未激活（not repair_available）。
        - /status 不可达（repair=None）或服务不活：不判定、不清零（防误报）；
        - 首次进入事故边沿：alarm_error 一次并置旗标；
        - 恢复（repair_available=True）：清旗标，允许服务重启后再次报警。
        """
        try:
            if not alive or not repair:
                return  # 不可判，保持原旗标
            accident = bool(
                repair.get('capable') and repair.get('cuda_available')
                and not repair.get('available'))
            flagged = bool(state.get('repair_ep_alarm'))
            if accident and not flagged:
                state['repair_ep_alarm'] = True
                logger.error(
                    "[realface-repair] CUDA 设备可见但 GPEN ORT CUDA EP 未激活"
                    f"（ep_state={repair.get('ep_state')}, "
                    f"provider={repair.get('provider')}）——人脸修复已停用，"
                    "直播不卡但无锐化；常见原因：CPU 版 onnxruntime 覆盖了 "
                    "onnxruntime-gpu，请检查 runtime312 安装")
                try:
                    from utils import alarm_notifier
                    alarm_notifier.alarm_error(
                        alarm_notifier.MODULE_DIGITAL_HUMAN,
                        "RealFace 人脸修复 GPU 未生效：检测到 CUDA 设备但 "
                        "onnxruntime CUDA EP 未激活（可能误装 CPU 版 "
                        "onnxruntime），修复已停用，请检查推理环境")
                except Exception:
                    pass
            elif (not accident) and flagged:
                state['repair_ep_alarm'] = False  # 恢复，允许再报
        except Exception:
            pass  # 告警判定本身永不影响 R4 主链

    def _realface_persistent_tick(self):
        """R4 60s tick：探测 degrade_state→决策→执行→退避记账。全捕获。

        2026-12-14 T2 扩展：同一 tick 挂载死亡重拉+underrun 熔断双触发源
        （渲染线程挂死=服务端检测全盲，前端独立判定）；underrun 30min 窗
        采样+增速判定在此执行；记账共用 R4 state（last_success_at/
        fail_streak/halted 防双链互搏）。

        状态（lazy 实例字段 _realface_r4_state）：last_success_at/last_fail_at/
        fail_streak/halted/was_alive/underrun_samples。成功→冷却+清连击；失败→
        冷却+连击；连续 3 次失败→halted+alarm_error 转人工（native F-2）；
        无句柄放弃由 _realface_idle_restart 内 alarm_error（native F-5）。"""
        state = getattr(self, '_realface_r4_state', None)
        if state is None:
            state = {'last_success_at': None, 'last_fail_at': None,
                     'fail_streak': 0, 'halted': False}
            self._realface_r4_state = state
        state.setdefault('underrun_samples', [])
        state.setdefault('last_death_restart_at', None)
        state.setdefault('death_streak', 0)
        try:
            cfg = {}
            try:
                cfg = self.config._config.get('realface_realtime', {}) or {}
            except Exception:
                pass
            # 禁用四件套之内联回退：键缺失/损坏 → 默认 True（native L-3 默认启用）
            try:
                enabled = bool(cfg.get('persistent_auto_restart', True))
            except Exception:
                enabled = True
            # T2 kill switch：REALFACE_UNDERRUN_RESTART=0 关闭死亡重拉+熔断
            try:
                if os.environ.get('REALFACE_UNDERRUN_RESTART', '1') == '0':
                    enabled = False
            except Exception:
                pass
            alive, _seg, _runtime_s, degrade_state, underruns, repair_health = \
                self._realface_probe_service()
            now_s = time.time()
            # pid 级启动观测（2026-12-16 启动期误杀根修）：句柄登记
            # （_start_realface_realtime fire-and-forget）到 /status 监听之间
            # 是模型加载窗口——HTTP 探测必失败而进程活着，原「探测失败=死亡」
            # 判据在启动期必误杀（terminate 正在启动的服务→重拉，启动翻倍）。
            # 记账三态：pid 变化=新进程→记拉起时刻+就绪观测清零；探测存活→
            # was_ever_alive=True；句柄清除（用户停止）→观测复位。
            try:
                _rf_proc = self.my_subprocesses.get('realface_realtime')
                proc_dead = bool(_rf_proc is not None and _rf_proc.poll() is not None)
                _rf_pid = _rf_proc.pid if _rf_proc is not None else None
                if _rf_pid is not None and _rf_pid != state.get('last_pid'):
                    state['last_pid'] = _rf_pid
                    state['last_start_at'] = now_s
                    state['was_ever_alive'] = False  # 新进程从头观测就绪
                if _rf_proc is None:
                    state['last_pid'] = None  # 用户停止清句柄 → 下次拉起重新计时
                if alive:
                    state['was_ever_alive'] = True
            except Exception:
                proc_dead = None  # 观测面损坏 → 保护门不启用（决策兜底旧语义）
            state.setdefault('was_ever_alive', False)
            state.setdefault('last_start_at', None)
            # GPEN CUDA EP 事故边沿告警（Eng F2[High]）：本 tick 无条件常驻，
            # 覆盖空闲挂播零语音（_consume_service_health 仅在推送飞行期跑的
            # 盲区）。唯一事故判据=服务活着 & 修复本应可用 & torch 看得到 GPU
            # 但 ORT CUDA EP 没激活。/status 不可达（repair=None）不判定，防误报。
            self._realface_check_repair_ep(alive, repair_health, state)
            # underrun 30min 窗采样+增速判定（渲染线程死→underrun 风暴——
            # 前端唯一能看见的画面定格实证）。重启后新进程 underruns 归零，
            # 跨重启样本差为负 → max(0,·) 归零 → 自愈不误触。
            underrun_rate_high = False
            try:
                if isinstance(underruns, (int, float)):
                    dq = state['underrun_samples']
                    dq.append((now_s, int(underruns)))
                    cutoff = now_s - self.UNDERRUN_WINDOW_S
                    while dq and dq[0][0] < cutoff:
                        dq.pop(0)
                    if (len(dq) >= 2
                            and dq[-1][0] - dq[0][0] >= self.UNDERRUN_MIN_SPAN_S):
                        rate = max(0, dq[-1][1] - dq[0][1]) / (
                            dq[-1][0] - dq[0][0]) * 3600.0
                        if rate >= self.UNDERRUN_RATE_RESTART:
                            logger.warning(
                                f"[realface-r4] underrun 增速熔断触发: "
                                f"{rate:.0f}/h ≥ {self.UNDERRUN_RATE_RESTART:.0f}/h"
                                "（30min 窗——渲染线程挂死/显示侧风暴实证）")
                            underrun_rate_high = True
            except Exception:
                pass
            # 触发源 1：persistent（既有——服务端检测器还活着时的主链）
            decision = self._realface_persistent_decision(
                enabled=enabled, service_alive=alive,
                degrade_state=degrade_state, now_s=now_s,
                last_success_at=state['last_success_at'],
                last_fail_at=state['last_fail_at'],
                fail_streak=state['fail_streak'], halted=state['halted'])
            # 触发源 2/3：死亡重拉+underrun 熔断（新增——服务端检测全盲补盲层）
            if decision != 'restart':
                decision = self._realface_circuit_decision(
                    enabled=enabled, service_alive=alive,
                    has_handle=self.my_subprocesses.get('realface_realtime')
                    is not None,
                    underrun_rate_high=underrun_rate_high, now_s=now_s,
                    last_success_at=state['last_success_at'],
                    last_fail_at=state['last_fail_at'],
                    fail_streak=state['fail_streak'], halted=state['halted'],
                    success_cooldown_s=self.R4_SUCCESS_COOLDOWN_S,
                    fail_cooldown_s=self.R4_FAIL_COOLDOWN_S,
                    max_fail_streak=self.R4_MAX_FAIL_STREAK,
                    last_death_restart_at=state['last_death_restart_at'],
                    death_cooldown_s=self.DEATH_RESTART_COOLDOWN_S,
                    death_streak=state['death_streak'],
                    max_death_streak=self.DEATH_MAX_STREAK,
                    proc_dead=proc_dead,
                    was_ever_alive=state.get('was_ever_alive'),
                    last_start_at=state.get('last_start_at'),
                    startup_timeout_s=self.STARTUP_TIMEOUT_S)
            # 死亡连击记账（防「拉起成功→秒死」无限循环——拉起成功不进
            # fail_streak，halted 永不可达）：句柄在场且死亡时递增，
            # 服务恢复存活时清零；达限转人工+告警。
            # 2026-12-16 启动期误杀根修对齐：记账条件收窄为「进程级事实」
            # ——真死亡（poll 退出）或启动卡死（进程活着但超宽限从未就绪）；
            # 启动宽限内的加载期（探测失败但进程活着）不记账（原判据下
            # 启动期每次 tick 都会误 +1，慢机可能误触 halted 转人工）。
            try:
                _startup_exhausted = (
                    _rf_proc is not None and not proc_dead
                    and not state.get('was_ever_alive')
                    and state.get('last_start_at') is not None
                    and now_s - state['last_start_at'] >= self.STARTUP_TIMEOUT_S)
            except Exception:
                _startup_exhausted = False
            if (not alive and self.my_subprocesses.get('realface_realtime') is not None
                    and (proc_dead is True or _startup_exhausted)):
                if (state['last_death_restart_at'] is None
                        or now_s - state['last_death_restart_at']
                        >= self.DEATH_RESTART_COOLDOWN_S):
                    state['death_streak'] = int(state['death_streak']) + 1
                    if (int(state['death_streak'])
                            >= self.DEATH_MAX_STREAK
                            and not state['halted']):
                        state['halted'] = True
                        logger.error(
                            f"[realface-r4] 死亡连击 {state['death_streak']} 次"
                            "达限——停止自动重拉转人工（服务反复秒死，非偶发挂死）")
                        try:
                            from utils import alarm_notifier
                            alarm_notifier.alarm_error(
                                alarm_notifier.MODULE_DIGITAL_HUMAN,
                                f"RealFace 服务反复意外死亡 {state['death_streak']} 次"
                                "——已停止自动重拉，需人工处置",
                                fix_hint="查看 log/realface_realtime.log 尾部"
                                         "（WATCHDOG 段=看门狗自杀含线程栈）；"
                                         "若 1h 内连续触发建议设 REALFACE_"
                                         "FORCE_EAGER=1 验证 graph 挂起")
                        except Exception:
                            pass
            elif alive:
                state['death_streak'] = 0
            if decision != 'restart':
                return
            # 死亡重拉节流锚（所有 circuit 触发统一记录——120s 内不再拉起）
            state['last_death_restart_at'] = now_s
            logger.warning(
                f"[realface-r4] 触发自动恢复重启（persistent/死亡重拉/"
                f"underrun 熔断；失败连击 {state['fail_streak']}/"
                f"{self.R4_MAX_FAIL_STREAK}）")
            ok = self._realface_idle_restart()
            if ok:
                state['last_success_at'] = now_s
                state['fail_streak'] = 0
                state['halted'] = False
                # 2026-12-16 实拍文案修正：ok=Popen 拉起成功（2s 内返回），
                # 服务实际就绪（模型加载/CUDA graph 捕获）需 ~23s——原「重启
                # 完成」在 2s 打出误导排障（12-16 5h 实拍日志实证）。
                logger.info("[realface-r4] 自动恢复拉起已发起（进程重启中，"
                            "预计 ~23s 就绪；输出中断预算 ~30s：实测就绪 23s"
                            "+余量；在途断句音频丢弃已显式接受——RUNBOOK "
                            "persistent 处置节）")
                try:
                    from utils import alarm_notifier
                    alarm_notifier.alarm_notice(
                        alarm_notifier.MODULE_DIGITAL_HUMAN,
                        "RealFace 自动恢复拉起已发起（进程重启中，预计 ~23s "
                        "就绪；输出中断 ~30s 已接受）")
                except Exception:
                    pass
            else:
                state['last_fail_at'] = now_s
                state['fail_streak'] = int(state['fail_streak']) + 1
                logger.error(f"[realface-r4] persistent 自动恢复重启失败"
                             f"（连击 {state['fail_streak']}）")
                if int(state['fail_streak']) >= self.R4_MAX_FAIL_STREAK:
                    state['halted'] = True  # 停止自动重试转人工
                    try:
                        from utils import alarm_notifier
                        alarm_notifier.alarm_error(
                            alarm_notifier.MODULE_DIGITAL_HUMAN,
                            f"RealFace 自动恢复连续 {state['fail_streak']} 次失败"
                            "——已停止自动重试，需人工处置",
                            fix_hint="查看 log/realface_realtime.log 与 webui 日志"
                                     "定位失败原因（端口占用/启动崩溃）；处理后"
                                     "画面设置页手动重启即可复位")
                    except Exception:
                        pass
                else:
                    try:
                        from utils import alarm_notifier
                        alarm_notifier.alarm_error(
                            alarm_notifier.MODULE_DIGITAL_HUMAN,
                            f"RealFace persistent 自动恢复重启失败（第 "
                            f"{state['fail_streak']} 次）",
                            fix_hint=f"失败冷却 {self.R4_FAIL_COOLDOWN_S:.0f}s 后"
                                     "自动重试；连续 3 次失败将停止自动并转人工")
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"[realface-r4] persistent tick 异常（fail-safe 跳过）: {e}")

    def _realface_restart_scheduler_loop(self):
        """调度线程目标：15s tick（2026-12-14 死亡重拉提速——60s 周期下 55s
        短命进程的死亡检出延迟最坏 60s+，用户感知=推送失败告警持续刷屏；
        R4 persistent 恢复先行，独立于 restart_interval_s；T3 空闲自愈判定+
        执行，完成/失败均 alarm_notifier）。"""
        import requests as _rq  # noqa: F401（探测函数内部各自导入）
        _snap_counter = 0
        while True:
            time.sleep(15)
            # 资源快照（2026-12-17 泄漏主诉：内存 10→18GB/显存 10→14GB——
            # 独立于重拉链的定时归属面：webui RSS 每 60s、PDH 显存归属每
            # 5min 落日志——泄漏速率与归属直接可查，无需等重拉触发）。
            _snap_counter += 1
            if _snap_counter % 4 == 0:
                try:
                    import psutil as _ps
                    _rss = _ps.Process().memory_info().rss / (1024 * 1024)
                    logger.info(f"[资源快照] webui RSS={_rss:.0f}MB")
                except Exception:
                    pass
            if _snap_counter % 20 == 0:
                try:
                    from utils.gpu_probe import gpu_memory_report
                    logger.info(f"[资源快照] {gpu_memory_report(top_n=8)}")
                except Exception:
                    pass
            try:
                # R4 persistent 自动恢复（2026-12-12 批次；**先于 T3 禁用路径**
                # ——决策独立于 restart_interval_s，native F-11：T3 默认 0 禁用
                # 不得短路 R4）
                self._realface_persistent_tick()
                cfg = {}
                try:
                    cfg = self.config._config.get('realface_realtime', {}) or {}
                except Exception:
                    pass
                try:
                    interval = float(cfg.get('restart_interval_s', 0) or 0)
                except (TypeError, ValueError):
                    interval = 0.0  # C1：值损坏按禁用处理（fail-safe 与 0=禁用一致）
                if interval <= 0:
                    continue  # 禁用路径（0=禁用；2026-12-10 四层方案 d1a 翻转：F2 忙直播无空闲窗口自愈永不触发+F1 设备独占，T3 退役为手动兜底）
                alive, seg_total, runtime_s, _deg, _und, _repair = \
                    self._realface_probe_service()
                if not alive:
                    continue  # 服务不在跑：无自愈对象
                decision = self._realface_restart_decision(
                    interval_s=interval, service_alive=alive,
                    runtime_s=runtime_s, seg_chunk_total=seg_total,
                    last_push_age_s=self._realface_last_push_age())
                if decision != 'restart':
                    continue
                logger.warning(
                    f"[realface-restart] 服务连续运行 {(runtime_s or 0)/3600:.1f}h "
                    f"超阈值（{interval/3600:.1f}h）且空闲（无活跃语音段+60s 无推送）"
                    "——执行空闲自愈重启")
                from utils import alarm_notifier
                ok = self._realface_idle_restart()
                if ok:
                    logger.info("[realface-restart] 空闲自愈重启完成（计时归零）")
                    try:
                        alarm_notifier.alarm_notice(
                            alarm_notifier.MODULE_DIGITAL_HUMAN,
                            "RealFace 服务空闲自愈重启完成（长直播劣化止血）")
                    except Exception:
                        pass
                else:
                    logger.error("[realface-restart] 空闲自愈重启失败")
                    try:
                        alarm_notifier.alarm_error(
                            alarm_notifier.MODULE_DIGITAL_HUMAN,
                            "RealFace 空闲自愈重启失败",
                            fix_hint="查看 log/realface_realtime.log 与 webui 日志；"
                                     "可画面设置页手动重启服务")
                    except Exception:
                        pass
            except Exception as e:
                logger.error(f"[realface-restart] 调度 tick 异常（fail-safe 跳过）: {e}")

    def _start_fastrag(self, config_data: dict):
        """拉起 fastrag server（python 路线，autoplan main-20261029-102545 终门 rec）。

        2026-10-29 fastrag 内部化批次：启动物=fastrag-python/server.py（完成
        2026-10-15 uc1a 裁决）。rust 线已弃用删除（同日用户裁决：对话与索引
        构建全面应用 python 线；server.exe/src/Config.toml 等已清理）。

        预检四件（索引 faiss+data.json 双存在/解释器/server.py，缺失→ok=False
        +D-14 式 fix 指引）+ 端口预检（占用幂等探测，Eng E4）；端口经
        FASTRAG__SERVER__PORT 环境变量注入（Eng 义务⑬延续，服务端 config.py
        补丁 P4 读入并 fail-fast 解析非法值，DX F2）。

        Returns:
            (ok, reason, fix_hint)——D-14：ok=False 时由调用方（start_programs
            → run_external_program）降级继续并汇总告警；未启用不算失败。
        """
        fastrag_cfg = config_data.get("fastrag", {})
        if not fastrag_cfg.get("enable"):
            return True, "", ""

        base = str(get_base_path())
        fastrag_dir = os.path.join(base, "realface", "fastrag")
        py_dir = os.path.join(fastrag_dir, "fastrag-python")
        server_py = os.path.join(py_dir, "server.py")

        # 预检①：python 索引双件（Eng E2：faiss+data.json 双存在——build_index_native
        # save() 先写 faiss 后写 data.json，两写间崩溃留半成品索引穿透预检→lifespan 抛错）
        faiss_path = os.path.join(fastrag_dir, "kbindex_py", "chunk_index.faiss")
        data_path = os.path.join(fastrag_dir, "kbindex_py", "data.json")
        if not os.path.exists(faiss_path) or not os.path.exists(data_path):
            missing = "chunk_index.faiss" if not os.path.exists(faiss_path) else "data.json"
            miss_abs = faiss_path if missing == "chunk_index.faiss" else data_path
            logger.error(
                f"fastrag python 索引不完整：{missing} 缺失（{miss_abs}）。"
                f"problem=知识库索引缺失或上次构建中断；cause=尚未构建或构建中断；"
                f"fix=WebUI 知识库页点『构建知识库』，完成后重启系统")
            return False, f"fastrag 索引不完整：{missing} 缺失", "点『构建知识库』，完成后重启系统"
        # 预检②：入口脚本（副本区 fresh-install 现实态，DX F3：fix 给完整命令行+实际路径）
        if not os.path.exists(server_py):
            logger.error(
                f"fastrag server.py 不存在：{server_py}。problem=fastrag-python 副本缺失；"
                f"cause=fastrag 未复制；fix=在 AUTOlive 根目录运行 "
                f"python scripts/copy_realface.py 一键复制（含 fastrag-python/）")
            return False, f"fastrag server.py 不存在：{server_py}", "运行 scripts/copy_realface.py 一键复制脚本"
        # 预检③：解释器（Eng A1：resolve_interpreter 四级链，与 _start_realface_realtime 同源；
        # 构建按钮 llm.py 亦已统一切换，消除硬编码默认分叉）
        from utils.realface_realtime.runtime import resolve_interpreter
        interpreter = resolve_interpreter(config_data)
        if not interpreter or not os.path.exists(interpreter):
            logger.error(
                "fastrag 解释器未找到。problem=runtime312 缺失；"
                "cause=仓库副本与 RealFace 安装目录均无 python.exe；"
                "fix=系统设置页配置 realface_realtime 解释器路径，或运行 scripts/copy_realface.py")
            return False, "fastrag 解释器未找到（runtime312 缺失）", "系统设置页配置 realface_realtime 解释器路径"

        # 端口解析（Eng E3：int() 收编 try——非法端口 fail-soft ok=False，
        # 与服务端 config.py P4 fail-fast 呼应）
        try:
            port = int(fastrag_cfg.get("port", 11420))
            if not (1 <= port <= 65535):
                raise ValueError
        except (TypeError, ValueError):
            bad_port = fastrag_cfg.get("port")
            logger.error(
                f"fastrag 端口配置非法：{bad_port!r}。problem=端口不是 1-65535 内整数；"
                f"cause=系统设置页 fastrag『端口』配置异常；fix=改为合法整数后重启系统")
            return False, f"fastrag 端口配置非法：{bad_port!r}", "修改 fastrag『端口』配置项（1-65535）"

        # 端口预检（D-14 connect_ex + Eng E4 幂等探测：fastrag 自身在运行→跳过拉起，
        # 防手动拉起过再点运行系统误报占用失败）
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _probe:
                _probe.settimeout(0.5)
                if _probe.connect_ex(("127.0.0.1", port)) == 0:
                    import urllib.request
                    try:
                        with urllib.request.urlopen(
                                f"http://127.0.0.1:{port}/health", timeout=2) as _resp:
                            if _resp.status == 200:
                                logger.warning(
                                    f"fastrag 服务已在运行（端口 {port}，/health 探测通过），跳过重复拉起")
                                return True, "", ""
                    except Exception:
                        pass
                    logger.error(
                        f"fastrag 端口 {port} 已被其他进程占用。problem=端口冲突；"
                        f"cause=端口被未知服务监听（非 fastrag）；fix=修改系统设置页 "
                        f"fastrag『端口』配置，或停止占用 {port} 的进程")
                    return False, f"fastrag 端口 {port} 已被占用", "修改 fastrag『端口』配置或停旧实例"
        except Exception:
            pass  # 探测失败不阻断拉起（保持宽容，Popen 层兜底）

        env = os.environ.copy()
        # 端口经环境变量注入（tomllib 只读，零 Config.toml 手术——native H2 延续；
        # python 路线由 config.py 补丁 P4 读 FASTRAG__SERVER__PORT）
        env["FASTRAG__SERVER__PORT"] = str(port)
        # 量化三键 + 对话模型 env 注入（config.py P7/P8 域校验 fail-fast；前端值域外回退默认并告警）
        for _key, _default, _domain in (
                ("llm_model", "Qwen2.5-0.5B-Instruct",
                 ("Qwen2.5-0.5B-Instruct", "Qwen2.5-1.5B-Instruct")),
                ("llm_quant_bits", 16, (4, 8, 16)),
                ("reranker_quant_bits", 16, (4, 8, 16)),
                ("embedder_device", "cuda-fp16", ("cpu", "cuda-fp16", "cuda"))):
            _val = fastrag_cfg.get(_key, _default)
            if _val not in _domain:
                logger.warning(
                    f"fastrag {_key}={_val!r} 值域外，回退默认 {_default!r}。"
                    f"problem=配置非法；cause=WebUI 值异常；fix=在知识库页『推理配置』改为 {list(_domain)}")
                _val = _default
            env_key = f"FASTRAG__{_key.upper()}"
            env[env_key] = str(_val)

        try:
            # stdout/stderr 落盘（对齐 _start_realface_realtime：服务全 print 输出
            # 随 webui 控制台丢失则故障无从取证）
            log_dir = str(get_log_dir())
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.join(log_dir, "fastrag_server.log")
            log_f = open(log_path, "ab", buffering=0)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            log_f.write(f"\n===== 启动 {stamp} 端口 {port} 路线 python =====\n".encode("utf-8"))
            from utils.realface_realtime.runtime import (compiled_launch_cmd,
                                                         FASTRAG_SERVER_ENTRY)
            # 编译保护面双入口：fastrag-python 编译为 .pyd → -c 直调 uvicorn.run
            # （server.py 的 uvicorn.run 在 __main__ 守卫内，编译导入不触发；
            # -c 参数与守卫逐字一致，2026-12-25 真机试验 /docs=200）；
            # 无 .pyd=源码脚本路径回退。
            fastrag_cmd = compiled_launch_cmd(
                interpreter, py_dir,
                marker_pyd="server.cp312-win_amd64.pyd",
                c_entry=FASTRAG_SERVER_ENTRY,
                fallback_cmd=[str(interpreter), str(server_py)])
            process = subprocess.Popen(
                fastrag_cmd, cwd=py_dir, shell=False, env=env,
                stdout=log_f, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.my_subprocesses["fastrag"] = process
            self._fastrag_log_f = log_f  # 保引用防 GC 关闭句柄
            logger.info(f"运行程序: fastrag（route=python，PID {process.pid}，端口 {port}，日志 {log_path}）")
            return True, "", ""
        except Exception as e:
            logger.error(f"启动 fastrag 失败: {e}")
            return False, f"启动 fastrag 失败: {e}", "请查看完整日志（log/fastrag_server.log）定位原因"

        # 注意（2026-10-15 RealFace 整合义务修复）：此处曾残留 webui-bak 移植的
        # main.py 拉起代码——fastrag.enable=true 时 main.py 双拉起、首个进程成孤儿
        # （my_subprocesses["main"] 被覆盖，stop_programs 只杀得到第二个）。
        # main.py 的拉起由 run_external_program → _start_main_system 唯一负责，此处不再拉起。

    def stop_fastrag_server():
        """停 fastrag server（模块级：不依赖实例，构建索引/应用重启两处共用）。

        Windows 下 server 持有索引句柄会 PermissionError，wmic 精确按命令行
        特征杀 python server.py（避免误伤其他 python）；wmic 缺失（Win11
        24H2+ 按需功能，DX F7）时回退 PowerShell Get-CimInstance，均失败
        输出可行动日志。
        """
        killed = False
        try:
            out = subprocess.run(
                ["wmic", "process", "where",
                 "name='python.exe' and commandline like '%fastrag-python%server.py%'",
                 "get", "processid"],
                capture_output=True, text=True, timeout=15,
            )
            for line in (out.stdout or "").splitlines():
                pid = line.strip()
                if pid.isdigit():
                    subprocess.run(["taskkill", "/F", "/PID", pid, "/T"],
                                   capture_output=True, timeout=10)
                    killed = True
        except FileNotFoundError:
            logger.warning("wmic 不可用（Win11 24H2+ 按需功能），回退 PowerShell 探测 fastrag server 进程")
        except Exception as e:
            logger.warning(f"wmic 探测 fastrag server 失败（可能未运行）：{e}")
        if not killed:
            # DX F7 备选链：PowerShell Get-CimInstance 按命令行特征精确杀
            try:
                _ps = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                       "Where-Object { $_.CommandLine -like '*fastrag-python*server.py*' } | "
                       "Select-Object -ExpandProperty ProcessId")
                out = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", _ps],
                    capture_output=True, text=True, timeout=20,
                )
                for line in (out.stdout or "").splitlines():
                    pid = line.strip()
                    if pid.isdigit():
                        subprocess.run(["taskkill", "/F", "/PID", pid, "/T"],
                                       capture_output=True, timeout=10)
                        killed = True
            except Exception as e:
                logger.warning(
                    f"停止 fastrag server 失败（可能未运行）：{e}；"
                    f"fix=手动结束 python server.py 进程后重试")

    def restart_fastrag(self):
        """计划内重启 fastrag server（『应用并重启 fastrag 服务』按钮，2026-11-19
        修复：原实现只停不启——server 被杀后监控线程误报「进程退出」，服务也
        不会自动拉起，需整系统重启才恢复）。

        流程：置计划内停服标记（监控屏噪）→ 杀旧 server → 等端口释放
        （避免 _start_fastrag 端口预检把垂死进程误判占用）→ 经 _start_fastrag
        重新拉起（预检/量化 env 注入/日志落盘全同启动链路）。

        Returns:
            (ok, reason, fix_hint)——语义同 _start_fastrag。
        """
        AutoliveApp._fastrag_planned_stop = True
        try:
            AutoliveApp.stop_fastrag_server()
            # 等端口释放（最多 ~8s）：taskkill /F 立即杀但 TIME_WAIT/句柄回收
            # 有毫秒级延迟，立即拉起会撞端口预检误报「已被占用」
            fastrag_cfg = self.config._config.get("fastrag") or {}
            try:
                port = int(fastrag_cfg.get("port", 11420))
            except (TypeError, ValueError):
                port = 11420
            deadline = time.time() + 8
            while time.time() < deadline:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _probe:
                    _probe.settimeout(0.5)
                    if _probe.connect_ex(("127.0.0.1", port)) != 0:
                        break
                time.sleep(0.3)
            ok, reason, fix_hint = self._start_fastrag(self.config._config)
            if not ok:
                # 启动失败且旧进程已被杀：清理死句柄（标记仍在位，监控静默跳过）；
                # 端口占用（旧实例存活）时 poll()=None 不清理，保持托管
                _proc = self.my_subprocesses.get("fastrag")
                if _proc is not None and _proc.poll() is not None:
                    self.my_subprocesses.pop("fastrag", None)
            return ok, reason, fix_hint
        finally:
            AutoliveApp._fastrag_planned_stop = False

    def stop_program(self, name):
        """停止一个正在运行的程序及其所有子进程（与原文件 webui-bak.py L246-269 一致）

        Args:
            name: 要停止的程序的名称
        """
        if name in self.my_subprocesses:
            pid = self.my_subprocesses[name].pid
            logger.info(f"停止程序和它所有的子进程: {name} with PID {pid}")

            try:
                if os.name == 'nt':  # Windows
                    command = ["taskkill", "/F", "/T", "/PID", str(pid)]
                    subprocess.run(command, check=True)
                else:  # POSIX系统，如Linux和macOS
                    os.killpg(os.getpgid(pid), signal.SIGKILL)

                logger.info(f"程序 {name} 和 它所有的子进程都被终止.")
            except Exception as e:
                logger.error(f"终止程序 {name} 失败: {e}")

            del self.my_subprocesses[name]
        else:
            logger.warning(f"程序 {name} 没有在运行.")

    def stop_programs(self):
        """停止一切由 AUTOlive 调度的进程（2026-11-07 进程治理批次，用户诉求：
        前端「停止」=零残留）。四层顺序：
        ①托管服务（ServiceRegistry 全实例 stop——rvc-vc 等 ManagedProcess，
          stop 内含 Windows 树杀，harvest 池/渲染子进程连带）；
        ②外围程序（my_subprocesses 的 realface_realtime/fastrag——原实现只停
          main，此二者有 pid 记录却从不停止=残留直接根源）；
        ③主系统树（taskkill /F /T——main 进程内的 inproc GSV/DanmakuListener
          及 main 拉起的 ManagedProcess 子进程按树连带终止）；
        ④残留收尸兜底（psutil 按命令行特征扫孤儿——registry 丢失/异常路径
          漏网的进程，特征=仓库根路径+模块标记，排除自身；api_v2 用户自备
          不在收尸范围，F11 不拉起不托管语义）；
        ⑤停止后 GPU 显存快照（PDH 路，2026-11-07 显存排查批次）——全停后
          残留显存的进程归属直接现形，为「逐模块激活二分」提供基线。
        重启=本方法+启动链（layout 既有串联），全部重启自动成立。"""
        # ①托管服务全停
        try:
            from utils.service_orchestrator import ServiceRegistry
            for svc in ServiceRegistry.instance().all():
                try:
                    logger.info(f"[stop] 停止托管服务: {svc.name}（state={svc.state}）")
                    svc.stop()
                except Exception as e:
                    logger.error(f"[stop] 托管服务 {svc.name} 停止失败（继续）: {e}")
        except Exception as e:
            logger.warning(f"[stop] ServiceRegistry 不可用（跳过①）: {e}")
        # ②外围程序（realface/fastrag/cam_daemon——原实现漏停 realface 与
        #   cam_daemon 的直接根源）。cam_daemon 2026-12-21 根修加入：设计注释
        #   「独立 ManagedProcess 注册，stop_programs 独立停止」从未接线，其
        #   cmdline 含 realtime_serve 特征+仓库根路径，被下方④收尸按孤儿误杀
        #   （psutil kill 在 Windows=TerminateProcess(SIGTERM) → exit=15），
        #   死句柄滞留 my_subprocesses 被监控报「外围程序退出（exit=15）」——
        #   每次热重启累积一条（用户实测 4 次重启 4 条）。显式停+句柄出表=
        #   计划内停服，监控静默（fastrag 计划内停服同款语义）。
        for name in ("realface_realtime", "realface_cam_daemon", "fastrag"):
            self.stop_program(name)
        # ③主系统树
        self.stop_program("main")
        # ④收尸兜底
        try:
            self._reap_orphan_processes()
        except Exception as e:
            logger.warning(f"[stop] 收尸扫描异常（忽略）: {e}")
        # ⑤停止后 GPU 显存快照（2026-11-07 显存排查批次）：PDH 路落一条
        # 「谁还占着专用显存」——AUTOlive 全停后清零则残留归属本系统
        # （下一步逐模块激活二分定位）；仍高则归属系统侧（OBS/驱动等）。
        try:
            from utils.gpu_probe import gpu_memory_report
            logger.info(f"[stop] 停止后 GPU 显存快照:\n{gpu_memory_report()}")
        except Exception as e:
            logger.debug(f"[stop] GPU 快照不可用（忽略）: {e}")

    def _reap_orphan_processes(self) -> list:
        """残留收尸兜底：psutil 按命令行特征扫孤儿进程。

        特征 = cmdline 同时含【仓库根绝对路径】与【AUTOlive 托管模块标记】
        （rvc_adapter.py / realtime_serve / fastrag）；排除自身进程。
        api_v2.py 不在标记内（backend=api 用户自备，F11 不拉起不托管——杀
        用户自备服务违背预期）。返回被收尸的 pid 列表。"""
        import psutil
        home = str(get_base_path()).lower()
        markers = ("rvc_adapter.py", "realtime_serve", "fastrag")
        me = os.getpid()
        reaped = []
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                if proc.info["pid"] == me:
                    continue
                cmd = " ".join(proc.info["cmdline"] or []).lower()
                if not cmd:
                    continue
                if home in cmd and any(m in cmd for m in markers):
                    proc.kill()
                    reaped.append(proc.info["pid"])
                    logger.warning(f"[stop] 收尸残留进程 PID {proc.info['pid']}: {cmd[:120]}")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if not reaped:
            logger.info("[stop] 无残留进程")
        return reaped

    def _sys_cmd_dispatch(self, cmd_type: str, data_json: dict):
        """/sys_cmd 四命令编排体（同步阻塞——仅供 asyncio.to_thread 调用）。

        2026-11-11 遗留债收编（用户实报页面卡死重载根修同源）：run/stop 编排
        含外围+主系统拉起/进程树收尸（start_programs/stop_programs 秒级）与
        restart 的 os.execl（Windows exec* 实现=spawn 新进程+退出当前进程，
        退出为进程级、线程内执行等价）——原在 async handler 内同步执行冻结
        webui 事件循环。逐行搬运原四分支（type="api" 静默通道语义保持）；
        restart 语义注记（E3 批次）原样保留。UI 通道（layout.py 按钮）经
        to_thread 调用同一编排，见 _execute_start/_do_stop/_do_restart。
        """
        if cmd_type == 'run':
            return self.run_external_program(type="api")
        elif cmd_type == 'stop':
            return self.stop_external_program(type="api")
        elif cmd_type == 'restart':
            # 语义注记（E3 批次 /sys_cmd 语义标注）：此处 restart = 重启 webui
            # 控制台自身（os.execl，见 restart_application），与 WebUI 导航栏
            # 「停止&重启」按钮的系统级重启（stop+run，控制台不重启）不同。
            # 语义统一/废弃待后续裁决（TODOS「/sys_cmd 重启语义统一」条目）。
            api_type = (data_json or {}).get('api_type', 'api')
            return self.restart_application(type=api_type)
        elif cmd_type == 'factory':
            src_path = (data_json or {}).get('data', {}).get('src_path', 'config.json.bak')
            dst_path = (data_json or {}).get('data', {}).get('dst_path', 'config.json')
            return self.factory(src_path, dst_path, type="api")
        else:
            return {"code": -1, "message": f"未知命令类型: {cmd_type}"}

    def run_external_program(self, type="webui"):
        """运行外部程序（与原文件 webui-bak.py L357-382 一致）"""
        if self.running_flag:
            if type == "webui":
                ui.notify(position="top", type="warning", message="运行中，请勿重复运行")
            return

        # 训练中启动主系统拦截（义务块"双向显存互斥拦截"升级：阻止整个启动而非
        # 仅跳过 RealFace 拉起——design D2/D20：弹窗展示训练阶段+ETA+"前往训练页"跳转）
        try:
            from utils.train_streamer import pipeline as _train_pipeline
            if getattr(_train_pipeline, "training_running", False):
                prog = _train_pipeline.TrainPipeline.read_progress(
                    getattr(_train_pipeline, "training_role", "") or "")
                stage = (prog or {}).get("current_stage")
                stage_txt = f"阶段 {stage}/4" if stage else "进行中"
                eta_txt = ""
                if prog and prog.get("eta_s"):
                    eta_txt = f"，预计剩余约 {prog['eta_s'] // 60} 分钟"
                logger.warning("训练进行中，用户尝试启动主系统——已阻止（显存冲突防护）")
                # 通道分派（断联根修 2026-11-11：api 通道经 to_thread 在工作线程
                # 执行——ui.notify 需 NiceGUI client 上下文，线程内必抛）；
                # api 通道语义=logger 即可（原 HTTP 上下文此 notify 本就悬空）
                if type == "webui":
                    ui.notify(
                        position="top", type="warning",
                        message=f"训练进行中（{stage_txt}{eta_txt}），主系统启动已阻止。"
                                f"请先停止训练或等其完成；可先用现有角色体验实时推理。",
                        actions=[{"label": "前往训练页", "type": "route",
                                  "handler": lambda: ui.navigate.to("/train_streamer", new_tab=True)}],
                    )
                return
        except ImportError:
            pass

        try:
            self.running_flag = True

            # 外围程序先行（D-14 分级：外围失败降级继续，不阻断主系统拉起）
            outer_failures = self.start_programs()

            # 启动主系统进程（启动链假启动修复 2026-10-12）：代码拆分后主系统
            # 独立为 main.py（控制面 API 8082 + 主循环），webui 仅前端——但启动链
            # 沿用 webui-bak 内嵌时代的逻辑，从未拉起 main.py（stop_programs 却
            # 一直有 "main" 停止项）→「启动系统」实际只拉外围程序，假启动。
            # sys.executable=webui 进程解释器（runtime312），与手动
            # `python main.py` 等价；stop_programs("main") 原样兼容。
            #
            # D-14 启动失败分支（/autoplan 批准批次切片 2）：主系统=关键模块，
            # 失败 → 复位 running_flag + negative 通知（附修复指引）+ 异常缓冲
            # 记录；外围模块失败 → log warning + 异常缓冲 + 降级继续（notify
            # warning 呈现"部分启动"显式状态）。
            ok, reason, fix_hint = self._start_main_system()
            if not ok:
                self.running_flag = False
                self.push_exception("main", reason, fix_hint=fix_hint)
                if type == "webui":
                    ui.notify(position="top", type="negative",
                              message=f"主系统启动失败：{reason}。修复指引：{fix_hint}")
                return {"code": -1, "msg": f"主系统启动失败！{reason}"}

            if outer_failures:
                labels = "、".join(
                    self._MODULE_LABELS.get(m, m) for m, _, _ in outer_failures)
                for m, r, h in outer_failures:
                    logger.warning(f"外围程序 {m} 启动失败（降级继续）: {r}")
                    self.push_exception(m, r, fix_hint=h)
                if type == "webui":
                    ui.notify(position="top", type="warning",
                              message=f"部分启动：{labels} 未启动（其余正常），详见侧边栏运行状态条")

            # 启动后一次性存活检查（E2）：3 秒后 poll 各子进程。部分失败场景下
            # start_programs 内部只 logger.error（沿用移植自 webui-bak 的行为），
            # 且 Windows shell=True 时命令不存在 Popen 也可能"假成功"——这里把
            # 秒退程序变成用户可见的 negative notify。不复位 running_flag：
            # 持续监控/自动恢复属独立议题（TODOS「main.py 子进程退出监控」条目）。
            # 通道分派（slot 修复 2026-10-12）：ui.timer 需要 NiceGUI slot 上下文，
            # 在 /sys_cmd 等 HTTP 请求上下文调用即抛 slot empty 异常——曾把 api
            # 通道的 run 连带 except 复位 running_flag（子进程成孤儿）。webui 通道
            # （按钮点击，有 slot）走 ui.timer+notify；api 通道走线程定时器+logger。
            def check_processes_alive(use_ui: bool = False):
                for name, proc in list(self.my_subprocesses.items()):
                    try:
                        if proc.poll() is not None:
                            logger.error(f"启动后检查: 程序 {name} 已退出 (code={proc.returncode})")
                            self.push_exception(name, f"程序启动后已退出 (code={proc.returncode})")
                            if use_ui:
                                ui.notify(position="top", type="negative",
                                          message=f"程序 {name} 启动后已退出，请查看日志")
                    except Exception as e:
                        logger.error(f"启动后检查 {name} 失败: {e}")

            if type == "webui":
                ui.timer(3.0, lambda: check_processes_alive(use_ui=True), once=True)
            else:
                threading.Timer(3.0, check_processes_alive).start()

            if type == "webui":
                ui.notify(position="top", type="positive", message="程序开始运行")
            logger.info("程序开始运行")

            return {"code": 200, "msg": "程序开始运行"}
        except Exception as e:
            if type == "webui":
                ui.notify(position="top", type="negative", message=f"错误：{e}")
            logger.error(traceback.format_exc())
            self.running_flag = False

            return {"code": -1, "msg": f"运行失败！{e}"}

    def stop_external_program(self, type="webui"):
        """停止外部程序（与原文件 webui-bak.py L386-403 一致）"""
        if self.running_flag:
            try:
                # 停止协同程序和主程序
                self.stop_programs()

                self.running_flag = False
                if type == "webui":
                    ui.notify(position="top", type="positive", message="程序已停止")
                logger.info("程序已停止")

                return {"code": 200, "msg": "程序已停止"}
            except Exception as e:
                if type == "webui":
                    ui.notify(position="top", type="negative", message=f"停止错误：{e}")
                logger.error(f"停止错误：{e}")

                return {"code": -1, "msg": f"停止失败！{e}"}
        else:
            if type == "webui":
                ui.notify(position="top", type="warning", message="程序未在运行")

            return {"code": 0, "msg": "程序未在运行"}
    
    def change_light_status(self):
        """改变暗夜模式状态"""
        self.dark_mode.value = not self.dark_mode.value
        if self.dark_mode.value:
            ui.notify(position="top", type="info", message="已切换到暗夜模式")
        else:
            ui.notify(position="top", type="info", message="已切换到日间模式")
    
    def restart_application(self, type="webui"):
        """重启应用程序（发行改造阶段 C3，2026-11-22）。

        frozen（Nuitka exe）：DETACHED 新进程拉起 AUTOlive.exe 后优雅退出
        （exe 无法被 os.execl 替换映像）；源码模式保留 execl 原语义。
        Eng F1（窗口模式）：先 Popen 新实例再销毁 native 主窗口——旧实例经
        closed 事件走 stop_and_exit 正常退出链（on_shutdown 收尸挂点触发），
        端口由新实例 bootstrap 的 3s 宽限重试兜住；os._exit 直退仅在浏览器
        回退态（无窗口可销毁）保留，防僵尸窗口+孤儿窗口进程。"""
        try:
            # 先停止运行
            self.stop_external_program(type)

            logger.info(f"重启webui")
            if type == "webui":
                ui.notify(position="top", type="ongoing", message=f"重启中...")
            if "__compiled__" in globals() or getattr(sys, "frozen", False):
                flags = 0x00000008 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
                main_window = getattr(getattr(_nicegui_core.app, "native", None),
                                      "main_window", None)
                if main_window is not None:
                    # native 态：新实例先起（bootstrap 3s 端口宽限兜旧实例退出竞态），
                    # 再关窗——旧实例走正常退出链而非 os._exit（Eng F1）
                    subprocess.Popen([sys.executable] + sys.argv,
                                     cwd=str(get_base_path()),
                                     creationflags=flags, shell=False)
                    try:
                        main_window.destroy()
                    except Exception as e:
                        logger.warning(f"重启关窗异常（窗口将由退出链兜底）: {e}")
                    return {"code": 0, "msg": "重启中..."}
                subprocess.Popen([sys.executable] + sys.argv,
                                 cwd=str(get_base_path()),
                                 creationflags=flags, shell=False)
                ui.timer(1.0, lambda: os._exit(0))
                return {"code": 0, "msg": "重启中..."}
            python = sys.executable
            os.execl(python, python, *sys.argv)  # Start a new instance of the application
        except Exception as e:
            logger.error(f"重启失败: {e}")
            return {"code": -1, "msg": f"重启失败！{e}"}

    def _shutdown_collect_children(self) -> None:
        """native 关窗收尸（义务 55；Eng F3 条件化挂点）：窗口关闭=stop_and_exit
        退出前，stop_programs 同面语义终止 main/RealFace/fastrag 子进程防孤儿。
        仅 frozen+native 决策为真时注册（源码模式 Ctrl+C 行为不变——验收 2），
        守卫测试断言条件注册而非无条件注册。"""
        try:
            logger.info("[shutdown] native 窗口关闭——收尸子进程（stop_programs）")
            self.stop_programs()
        except Exception as e:
            logger.warning(f"[shutdown] 收尸异常: {e}")

    def factory(self, src_path='config.json.bak', dst_path='config.json', type="webui"):
        """恢复出厂配置（与原文件 webui-bak.py L430-451 一致）"""
        try:
            base_path = str(get_base_path())
            src_full = os.path.join(base_path, src_path)
            dst_full = os.path.join(base_path, dst_path)

            with open(src_full, 'r', encoding="utf-8") as source:
                with open(dst_full, 'w', encoding="utf-8") as destination:
                    destination.write(source.read())
            logger.info("恢复出厂配置成功！")
            if type == "webui":
                ui.notify(position="top", type="positive", message=f"恢复出厂配置成功！")

            # 重启
            self.restart_application()

            return {"code": 200, "msg": "恢复出厂配置成功！"}
        except Exception as e:
            logger.error(f"恢复出厂配置失败！\n{e}")
            if type == "webui":
                ui.notify(position="top", type="negative", message=f"恢复出厂配置失败！\n{e}")

            return {"code": -1, "msg": f"恢复出厂配置失败！\n{e}"}
    
    def scroll_to_top(self):
        """滚动到页面顶部"""
        ui.run_javascript('window.scrollTo({top: 0, behavior: "smooth"})')
    
    def goto_func_page(self):
        """跳转到功能页"""
        # 清除登录页面（整体删除：登录页为全屏 fixed 覆盖层，仅 clear 子元素会
        # 残留占满视口的空容器，把主界面顶出可视区）
        if getattr(self, 'login_column', None):
            self.login_column.delete()
            self.login_column = None

        # 创建主界面
        self.create_main_ui()
    
    def check_login(self):
        """检查登录状态"""
        if not get_nested_value(self.config._config, "login", "enable"):
            # 不需要登录，直接进入功能页
            self.goto_func_page()
            return

        # 会话令牌校验（cookie + 内存令牌表）：登录成功后经 JS 写入会话 cookie 并
        # 整页刷新，此处读 cookie 比对内存令牌，在页面构建上下文（slot 栈正常）里
        # 创建主界面。NiceGUI 3.x 事件处理器任务没有 slot 栈（新建元素无 parent
        # 不渲染，布局元素还会触发 require_top_level_layout 异常），不能在 handler
        # 里直接构建主界面。boot 阶段（app 未启动）无请求上下文，视为未登录。
        token = None
        if getattr(_nicegui_core.app, "is_started", False):
            try:
                token = context.client.request.cookies.get(self._AUTH_COOKIE)
            except RuntimeError:
                token = None
        if token is not None and token in AutoliveApp._shared_sessions:
            self.user_info = AutoliveApp._shared_sessions[token]
            logger.info(f"会话令牌校验通过，进入功能页（token={token[:8]}…）")
            if (get_nested_value(self.config._config, "login", "ums_api", default="")
                    and isinstance(self.user_info, dict) and "accessToken" in self.user_info):
                # UMS 登录：启动过期检查定时器
                ui.timer(600.0, lambda: self._check_expiration())
            self.goto_func_page()
            return

        # 显示登录页面
        self.login_column = self.login_form.create_login_form(
            on_login=self.handle_login,
            on_forget_password=self.handle_forget_password
        )

    def _enter_after_login(self):
        """登录成功后进入功能页。

        NiceGUI 3.x 事件处理器上下文没有 slot 栈（Element 无 parent 不渲染），
        不能在 handler 里直接构建主界面；页面构建阶段又读不到 app.storage.tab
        （tab_id 由 websocket 握手才建立）——改为签发随机会话令牌：写入类级内存
        令牌表（webui 重启即失效）+ JS 写会话 cookie，随后整页 reload，由
        check_login 在页面构建上下文里凭 cookie 完成鉴权与主界面构建。

        reload 以令牌为幂等守卫（sessionStorage 记录已消费的令牌）：websocket
        重连的消息重放不会再次触发 reload（否则重放→reload→重连→再重放会
        无限循环卡死页面）。
        """
        import secrets
        token = secrets.token_urlsafe(32)
        AutoliveApp._shared_sessions[token] = self.user_info
        cookie = f"{self._AUTH_COOKIE}={token}; path=/; SameSite=Strict"
        ui.run_javascript(
            f"if (sessionStorage.getItem('autolive_relogin') !== '{token}') {{"
            f"sessionStorage.setItem('autolive_relogin', '{token}');"
            f"document.cookie = '{cookie}';"
            f"location.reload();"
            f"}}"
        )
    
    def handle_login(self):
        """处理登录。

        鉴权顺序：配置了 ums_api 则优先走外部 UMS 服务（/auth/login，含账号到期
        管理）；UMS 未部署/未启动（重启后端口无监听、连接被拒）时兜底本地账号
        校验（login.username/password，即系统设置→账号管理页维护的账号）——
        修复开启登录后重启因 1119 拒绝连接而无法登录的问题。未配置 ums_api
        时直接走本地账号校验。
        """
        if not self.login_form.validate_input():
            return

        username = self.login_form.get_username()
        password = self.login_form.get_password()

        login_cfg = self.config._config.get("login", {})
        ums_api = login_cfg.get("ums_api", "")

        if ums_api:
            import requests
            from urllib.parse import urljoin

            try:
                API_URL = urljoin(ums_api, '/auth/login')

                resp_json = requests.post(API_URL, json={
                    "username": username,
                    "password": password
                }, timeout=5).json()

                if resp_json is None:
                    ui.notify(position="top", type="negative", message="登录失败")
                    return

                if "data" not in resp_json or "success" not in resp_json:
                    ui.notify(position="top", type="negative", message="用户名或密码不正确")
                    return

                if not resp_json["success"]:
                    ui.notify(position="top", type="warning",
                              message=f'账号过期时间：{resp_json["data"].get("expiration_ts", "未知")}，已到期，请联系管理员续费')
                    return

                self.user_info = resp_json["data"]
                expiration_ts = resp_json["data"].get("expiration_ts", "")

                app.storage.tab["login_notify"] = f'登录成功，账号到期时间：{expiration_ts}'
                logger.info(f"用户 {username} 登录成功（UMS）")

                # 写入登录态并整页刷新进入功能页
                self._enter_after_login()
                return

            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                # UMS 服务不可达（本机未部署该服务/重启后未监听）：兜底本地账号校验
                logger.warning(f"UMS 服务不可达（{ums_api}），兜底本地账号校验：{e}")
            except Exception as e:
                logger.error(f"登录失败: {e}")
                ui.notify(position="top", type="negative", message=f"登录失败: {e}")
                return

        # 本地账号校验（与账号管理页配置的 login.username/password 比对；
        # 两者均未配置时保持旧行为直接放行）
        expected_username = str(login_cfg.get("username", "") or "")
        expected_password = str(login_cfg.get("password", "") or "")
        if expected_username or expected_password:
            if username != expected_username or password != expected_password:
                ui.notify(position="top", type="negative", message="用户名或密码不正确")
                return

        self.user_info = {"username": username}
        logger.info(f"用户 {username} 本地登录成功")

        # 写入登录态并整页刷新进入功能页
        self._enter_after_login()

    def handle_forget_password(self):
        """处理忘记密码"""
        ui.notify(position="top", type="info", message="本地账号可在『系统设置 → 账号管理』中查看/修改")
    
    def create_main_ui(self):
        """创建主界面 - 使用新的 drawer 布局"""
        # 使用新的 DrawerLayout，传入保存回调函数与 app 引用（E1：启停按钮经此调用
        # AutoliveApp 函数链；app 为 Optional，None 时按钮降级为禁用态，兼容测试构造）
        self.drawer_layout = DrawerLayout(
            self.config._config,
            save_callback=self.config.save,
            app=self,
            dark_mode=self.dark_mode
        )

        # 创建左侧导航栏
        self.drawer_layout.create_drawer()

        # 创建导航栏功能分组
        self.drawer_layout.create_navigation_groups()

        # 创建内容区
        self.drawer_layout.create_content_area()

        # 默认显示第一个分组的功能列表
        function_groups = self.config._config.get("webui", {}).get("function_groups", [])
        if function_groups:
            first_group = function_groups[0]["name"]
            self.drawer_layout.select_group(first_group)
            self.drawer_layout.show_function_list(first_group)

        # 是否启用自动运行功能（E7：先于控制按钮构建执行——按钮初始态直接反映
        # running_flag，避免 auto_run 场景下按钮先构建出错误初始态、再等 timer 纠正）
        if get_nested_value(self.config._config, "webui", "auto_run"):
            logger.info("自动运行 已启用")
            self.run_external_program(type="api")

        # 创建底部控制按钮
        self._create_control_buttons()

        # 创建回到顶部按钮
        self._create_scroll_top_button()

        # D-15 首启退役键面告知（延迟至客户端连接后 notify 可达；once=True）
        ui.timer(2.5, self._notify_retired_config_keys, once=True)

    def _notify_retired_config_keys(self):
        """D-15 首启退役键面告知（基础功能 2026-10-22 节 #9）：扫描存量退役
        键→notify+log 一次性告知（标志 retired_keys_notice_shown 防重复）。
        只做可见面不改配置；notify 失败（无客户端连接）不设标志，下轮启动再试。
        """
        try:
            if get_nested_value(self.config._config, "webui", "retired_keys_notice_shown"):
                return
            hits = []
            for keys, note in _RETIRED_CONFIG_KEYS:
                node = self.config._config
                for k in keys:
                    if not isinstance(node, dict) or k not in node:
                        node = None
                        break
                    node = node[k]
                if node is not None:
                    hits.append(f"{'.'.join(keys)}：{note}")
            if not hits:
                return
            msg = "检测到已退役配置键面（不影响运行，可删除）：\n" + "\n".join(hits)
            logger.warning(msg)
            ui.notify(position="top", type="warning", message=msg, timeout=10)
            # value 必须关键字传参（Settings.set(*keys, value) 签名，2026-10-24
            # 修复：原位置传参 TypeError 被吞→标志永不落盘→每次启动重复告知）
            self.config.set("webui", "retired_keys_notice_shown", value=True)
            self.config.save()
        except Exception as e:
            logger.debug(f"退役键面告知跳过（下轮启动再试）：{e}")

    def _monitor_subprocesses(self):
        """子进程存活监控：main 死亡→running_flag 复位+告警（auto_run 时自动重拉）。

        仅在 running_flag=True（运行中）时动作——主动停止流程已复位则静默跳过。
        main 重拉仅拉主系统（coordination/realface/fastrag 为独立进程各自存活，
        不经 run_external_program 重拉以免双实例）；重拉前查训练显存互斥
        （与 run_external_program 同判据），训练中跳过并保持告警等人工处理。

        D1（2026-10-19）：退出事件写入异常环形缓冲（状态条呈现）。
        报警重构（2026-10-26）：notify_enable 通道开关退役（弹窗告警常开）；
        realface_realtime/fastrag 退出并入报警模块（数字人服务/LLM服务）经
        WEBHOOK 推送；main 退出不在六模块清单内，维持弹窗+状态条。
        """
        if not self.running_flag:
            return
        for name, proc in list(self.my_subprocesses.items()):
            try:
                code = proc.poll()
            except Exception:
                continue
            if code is None:
                continue  # 存活
            logger.error(f"子进程退出监控：{name} 已退出（exit={code}）")
            self.my_subprocesses.pop(name, None)
            if name == "main":
                self.running_flag = False
                self.push_exception("main", f"主系统进程退出（exit={code}）",
                                    fix_hint="请查看完整日志定位原因后重新启动")
                ui.notify(position="top", type="negative",
                          message=f"主系统进程已退出（exit={code}）——请查看日志；启动按钮已恢复")
                if get_nested_value(self.config._config, "webui", "auto_run"):
                    try:
                        from utils.train_streamer import pipeline as _train_pipeline
                        if getattr(_train_pipeline, "training_running", False):
                            logger.warning("auto_run 自动重拉跳过：训练进行中（显存互斥），请训练完成后手动启动")
                            continue
                    except Exception:
                        pass
                    logger.warning("auto_run 已启用：自动重拉主系统 main")
                    ok, reason, fix_hint = self._start_main_system()
                    if ok and "main" in self.my_subprocesses:
                        self.running_flag = True
                    else:
                        self.push_exception("main", f"auto_run 自动重拉失败：{reason}",
                                            fix_hint=fix_hint)
            else:
                # fastrag 计划内停服（应用重启/构建索引按钮主动杀）：静默清理
                # 不告警（2026-11-19 修复：误报「外围程序退出」挂前端异常条）
                if name == "fastrag" and AutoliveApp._fastrag_planned_stop:
                    logger.info(f"fastrag 进程退出（exit={code}）——计划内重启/停服，跳过告警")
                    continue
                self.push_exception(name, f"外围程序退出（exit={code}）")
                ui.notify(position="top", type="warning",
                          message=f"外围程序 {name} 已退出（exit={code}）——请查看日志")
                if name == "realface_realtime":
                    alarm_notifier.alarm_error(
                        alarm_notifier.MODULE_DIGITAL_HUMAN,
                        f"RealFace 实时推理进程退出（exit={code}）",
                        fix_hint="检查 RealFace 服务日志与显卡占用后重新启动")
                elif name == "fastrag":
                    alarm_notifier.alarm_error(
                        alarm_notifier.MODULE_LLM,
                        f"知识库服务（fastrag）进程退出（exit={code}）",
                        fix_hint="检查 fastrag 服务日志后重新启动")
    
    def _create_control_buttons(self):
        """创建底部控制按钮 - 已移除重启和关灯按钮"""
        # 根据 CR-002 要求，重启和关灯按钮已移除
        # 一键运行/停止运行功能已合并到运行状态分组中
        # 保存配置按钮已移到三级参数设置页面
        pass
    
    def _create_scroll_top_button(self):
        """创建回到顶部按钮"""
        with ui.row().style("position:fixed; bottom: 20px; right: 20px;"):
            self.control_buttons.create_scroll_top_button(on_click=self.scroll_to_top)
    
    def _register_api_endpoints(self):
        """注册API端点（与原文件 webui-bak.py L602-925 一致）"""
        from starlette.requests import Request

        def _http_auth_ok(request) -> bool:
            """HTTP 控制面鉴权门（T2 /set_config 加固交付包，F-sec-1/F-arch-1）。

            login.enable=true 时：会话 cookie（浏览器）或 X-Auth-Token 头（非浏览器
            调用方）须命中内存令牌表，否则 401——登录开启即同时锁 HTTP 控制端。
            login.enable=false（缺省，本地单用户场景）放行，暴露面由绑定默认
            127.0.0.1 + 0.0.0.0 启动告警（run() 内 C6 批）承担。异常 fail-closed。"""
            try:
                if not get_nested_value(self.config._config, "login", "enable"):
                    return True
                token = request.cookies.get(self._AUTH_COOKIE)
                if not token:
                    token = request.headers.get("X-Auth-Token")
                return bool(token) and token in AutoliveApp._shared_sessions
            except Exception:
                return False

        @app.post('/set_config')
        async def api_set_config(request: Request):
            """远程设置配置（T2 加固：路径白名单锚定 config.json + 鉴权门 + 原子写）"""
            try:
                if not _http_auth_ok(request):
                    return {"code": 401, "message": "未登录或会话已失效（login.enable=true 后控制端点须携带登录会话 cookie 或 X-Auth-Token）"}

                data_json = await request.json()
                logger.info(f'set_config接口 收到数据：{data_json}')

                config_path = data_json.get("config_path", "")
                config_data = data_json.get("data", {})

                if not config_path:
                    return {"code": -1, "message": "config_path不能为空"}

                # T2 路径白名单（F-arch-1）：config_path 锚定本 webui 的 config.json——
                # 原实现零校验可篡改任意既有 JSON 文件（关黑名单/改 WEBHOOK 指向）。
                # normcase+normpath 归一（Windows 大小写/分隔符/相对路径全部对齐）。
                import os as _os
                wanted = _os.path.normcase(_os.path.normpath(_os.path.abspath(str(get_config_path()))))
                given = _os.path.normcase(_os.path.normpath(_os.path.abspath(config_path)))
                if given != wanted:
                    logger.warning(f"set_config拒绝越权路径：{config_path}")
                    return {"code": -1, "message": "config_path 仅允许本系统 config.json（安全白名单，T2 批次）"}

                # 读取现有配置
                import json
                try:
                    with open(given, 'r', encoding="utf-8") as config_file:
                        existing_data = json.load(config_file)
                except Exception as e:
                    logger.error(f"无法读取配置文件！{e}")
                    return {"code": -1, "message": f"无法读取配置文件！{e}"}

                # 合并字典
                existing_data.update(config_data)

                # 原子写入（S-1 根修：临时文件+os.replace——中断只留完整旧/新文件）
                try:
                    from utils.config import atomic_write_json
                    atomic_write_json(given, existing_data, indent=2)
                    logger.info("配置数据已成功写入文件！")
                    return {"code": 200, "message": "配置数据已成功写入文件！"}
                except Exception as e:
                    logger.error(f"无法写入配置文件！{str(e)}")
                    return {"code": -1, "message": f"无法写入配置文件！{e}"}
            except Exception as e:
                logger.error(f"set_config处理失败: {e}")
                return {"code": -1, "message": f"set_config执行失败！{e}"}

        @app.post('/sys_cmd')
        async def api_sys_cmd(request: Request):
            """系统命令（run/stop/restart/factory；T2：login.enable=true 时须登录会话）

            2026-11-11 遗留债收编：四命令编排体（进程树拉起/收尸秒级+os.execl）
            抽至 _sys_cmd_dispatch，经 asyncio.to_thread 执行——原在事件循环
            同步运行，启动/停止期间冻结 webui 循环（socket.io ping_timeout
            2.0s 判死面）。auth+载荷解析留在循环上（轻）。"""
            try:
                if not _http_auth_ok(request):
                    return {"code": 401, "message": "未登录或会话已失效（login.enable=true 后控制端点须携带登录会话 cookie 或 X-Auth-Token）"}
                data_json = await request.json()
                logger.info(f'sys_cmd接口 收到数据：{data_json}')
                cmd_type = data_json.get('type', '')
                logger.info(f"开始执行 {cmd_type}命令...")

                resp_json = await asyncio.to_thread(
                    self._sys_cmd_dispatch, cmd_type, data_json)
                return resp_json
            except Exception as e:
                logger.error(f"sys_cmd处理失败: {e}")
                return {"code": -1, "message": f"sys_cmd执行失败！{e}"}

        @app.post('/send')
        async def api_send(request: Request):
            """发送数据到主程序"""
            try:
                data_json = await request.json()
                logger.info(f'WEBUI API send接口收到数据：{data_json}')

                # 2026-11-11 断联根修：urlopen(60s) 移 to_thread——原内联同步
                # 执行，主 API 无响应时冻结事件循环可达 60s（WS 判死页面重载）
                return await asyncio.to_thread(
                    _forward_to_main, self.config._config, '/send',
                    method='POST', payload=data_json)
            except Exception as e:
                logger.error(f"send处理失败: {e}")
                return {"code": -1, "message": f"发送数据失败！{e}"}

        @app.post('/callback')
        async def api_callback(request: Request):
            """数据回调（聊天记录）——UI-16 二轮验收任务 14：TODO 空实现修复，
            core 侧 webui_show_chat_log_callback 的聊天数据入共享缓冲，talk 页签
            ui.timer 轮询渲染（frontend/utils/chat_log_buffer.py）。"""
            try:
                data_json = await request.json()
                logger.info(f'WEBUI API callback接口收到数据：{data_json}')
                payload = (data_json or {}).get("data") or {}
                # 2026-10-25 重构：白名单——聊天记录收聊天功能互动
                # （voice=语音对话/chatbox=聊天框发送/comment=弹幕监听问答），
                # 点歌/积分/本地问答等其余来源（无标记/其它标记）在此丢弃
                # 2026-10-30 聊天审查批次：system=唤醒/睡眠/打断/舍弃系统反馈（D-10）
                if payload and payload.get("chat_source") in ("voice", "chatbox", "comment", "system"):
                    from frontend.utils.chat_log_buffer import append_chat
                    append_chat(payload)
                return {"code": 200, "message": "成功"}
            except Exception as e:
                logger.error(f"callback处理失败: {e}")
                return {"code": -1, "message": f"失败！{e}"}

        @app.post('/tts')
        async def api_tts(request: Request):
            """TTS合成接口"""
            try:
                data_json = await request.json()
                logger.info(f'WEBUI API tts接口收到数据：{data_json}')
                # TODO: 实现TTS合成
                return {"code": 200, "message": "成功", "data": {}}
            except Exception as e:
                logger.error(f"tts处理失败: {e}")
                return {"code": -1, "message": f"失败！{e}"}

        @app.post('/llm')
        async def api_llm(request: Request):
            """LLM推理接口"""
            try:
                data_json = await request.json()
                logger.info(f'WEBUI API llm接口 收到数据：{data_json}')

                # 2026-11-11 断联根修：urlopen(60s) 移 to_thread（同 /send）
                return await asyncio.to_thread(
                    _forward_to_main, self.config._config, '/llm',
                    method='POST', payload=data_json)
            except Exception as e:
                logger.error(f"llm处理失败: {e}")
                return {"code": -1, "message": f"失败！{e}"}

        @app.get('/get_sys_info')
        async def api_get_sys_info():
            """获取系统信息"""
            try:
                # 2026-11-11 断联根修：urlopen(60s) 移 to_thread（同 /send）
                return await asyncio.to_thread(
                    _forward_to_main, self.config._config, '/get_sys_info',
                    method='GET')
            except Exception as e:
                logger.error(f"get_sys_info处理失败: {e}")
                return {"code": -1, "message": f"get_sys_info处理失败！{e}"}

        # 数字人素材管理控制面（2026-10-27 动作编排完善批次：素材管理&创建
        # 迁本进程独立线程——进 webui 即可添加/删除/改类型素材，无需启动主
        # 系统；config 传原始 dict（materials 侧按 dict.get 消费）。
        # 原 main 进程挂载已退役，写者矩阵=本进程单写者，防双写任务状态分裂）
        try:
            from utils.realface_realtime.materials import register_material_routes
            register_material_routes(app, self.config._config)
            logger.info("素材管理路由已挂载至 webui（/realface_materials/*）")
        except Exception:
            logger.error("素材管理路由挂载失败（动作编排页素材区不可用）", exc_info=True)

        # 点歌翻唱控制面（T3/2026-11-02 实测批次根修）：/cover/* 原注册于主进程
        # WebServer.app（uvicorn 8082），webui 单进程工作流不启动 8082——端点不可达
        # （实测 netstat 无监听+Max retries）。同素材路由模式挂本进程 NiceGUI app；
        # config 传 AutoliveApp.config（Config 对象形态，CoverQueue 零适配）。
        # webui 轻量进程无播放链（my_handle=None）→on_done=None=完成仅落盘，
        # 插播依赖点歌主链；webui 选择器前端经同源 8086 访问（_self_base）。
        try:
            from utils.cover_endpoints import register_cover_routes
            register_cover_routes(app, self.config,
                                  get_my_handle=lambda: getattr(self, "my_handle", None))
            logger.info("点歌翻唱路由已挂载至 webui（/cover/*，同源 8086）")
        except Exception:
            logger.error("点歌翻唱路由挂载失败（一键翻唱不可用）", exc_info=True)

    def _check_expiration(self):
        """检查账号过期（与原文件 webui-bak.py L284-333 一致）"""
        try:
            import requests
            from urllib.parse import urljoin

            config_data = self.config._config
            ums_api = config_data.get("login", {}).get("ums_api", "")

            if not ums_api:
                return True

            API_URL = urljoin(ums_api, '/auth/check_expiration')

            if self.user_info is None:
                ui.notify(position="top", type="negative", message=f"账号登录信息失效，请重新登录")
                self.stop_programs()
                return False

            if "accessToken" not in self.user_info:
                ui.notify(position="top", type="negative", message=f"账号登录信息失效，请重新登录")
                self.stop_programs()
                return False

            headers = {
                "Authorization": "Bearer " + self.user_info["accessToken"]
            }

            response = requests.post(API_URL, headers=headers)

            if response.status_code == 200:
                resp_json = response.json()
                if resp_json.get("code") == 0 and resp_json.get("success"):
                    logger.info(f'账号可用，过期时间：{resp_json["data"]["expiration_ts"]}')
                    return True
                else:
                    ui.notify(position="top", type="negative",
                              message=f'账号已过期，请联系管理员续费')
                    self.stop_programs()
                    return False
            else:
                logger.error(f"自检异常！")
                return False
        except Exception as e:
            logger.error(f"检查过期失败: {e}")
            return False

    def _prewarm_tab_modules(self):
        """后台预热全部 tab 模块（断联修复，见 run() 挂点注释）。

        扫描 frontend/ui/tabs 包内全部 .py 逐个 importlib.import_module——
        torch 链等重加载在 daemon 线程完成，进页构建只剩 UI 装配（毫秒级）。
        磁盘扫描类（digital_human_models 清单）实测 ~2ms 无需预热。
        """
        import importlib
        import time as _time
        try:
            from frontend.ui import tabs as _tabs_pkg
            pkg_dir = os.path.dirname(_tabs_pkg.__file__)
            # frozen 下 tab 模块已编译且磁盘无 .py（目录不存在），预热无对象可扫
            if not os.path.isdir(pkg_dir):
                return
            mods = [f"frontend.ui.tabs.{fn[:-3]}"
                    for fn in sorted(os.listdir(pkg_dir))
                    if fn.endswith(".py") and not fn.startswith("_")]
            if not mods:
                return
            t0 = _time.perf_counter()
            loaded = 0
            for m in mods:
                try:
                    importlib.import_module(m)
                    loaded += 1
                except Exception as e:
                    logger.warning(f"[预热] tab 模块加载失败（行为同旧，不阻断）: {m}: {e}")
            logger.info(f"[预热] tab 模块已后台加载 {loaded}/{len(mods)}"
                        f"（{_time.perf_counter() - t0:.1f}s）——进页构建不再阻塞事件循环")
        except Exception as e:
            logger.warning(f"[预热] tab 模块预热失败（行为同旧）: {e}")

    def run(self):
        """运行应用程序"""
        # 注册API端点
        self._register_api_endpoints()

        # 获取WebUI配置
        # 暴露面收敛（TODOS #6 / autoplan C6 批）：默认绑定改 127.0.0.1——旧默认 0.0.0.0
        # 会把无鉴权控制端（含 /sys_cmd run/stop/restart/factory）暴露给局域网。
        # 用户显式配置 0.0.0.0 时启动日志告警（页面常驻横幅由状态条任务 D-1 承载）。
        webui_ip = get_nested_value(self.config._config, "webui", "ip", default="127.0.0.1")
        if str(webui_ip) == "0.0.0.0":
            logger.warning(
                "webui 绑定为 0.0.0.0：控制端（含 /sys_cmd 启停/恢复出厂）将对局域网无鉴权暴露。"
                "确认需要局域网访问请保留；否则请在 webui 配置页把 IP 改回 127.0.0.1。"
                "（token 鉴权已登记 TODOS）"
            )
        webui_port = _coerce_webui_port(
            get_nested_value(self.config._config, "webui", "port", default=8086))
        webui_title = get_nested_value(self.config._config, "webui", "title", default="AUTOlive")

        # 设置页面标题
        ui.page_title(webui_title)

        # 检查登录状态
        self.check_login()

        # 发送心跳包（与原文件 webui-bak.py L5127 一致）
        # 注意：心跳包功能需要common模块支持，暂时用日志替代
        ui.timer(9 * 60, lambda: logger.debug("发送心跳包"))

        # NiceGUI 3.x script mode 重入防护：server 已启动时（root page 重跑），
        # UI 构建已完成（本方法前段），绝不能再 ui.run()——否则端口/事件循环冲突。
        from nicegui import core as _nicegui_core
        if getattr(_nicegui_core.app, "is_started", False):
            logger.debug("AutoliveApp.run() 重入——跳过 ui.run（server 已运行）")
            return

        # tab 模块后台预热（2026-11-09 断联修复，用户实报：进训练主播页重置回
        # 初始页+构建耗时 5.19s 警告）：NiceGUI 3.16 事件循环同步阻塞 >2s
        # （socket.io ping_timeout=2.0s 推导）即 WS 判死→浏览器断联重载。
        # train_streamer 等 tab 模块顶部 import torch 链秒级——首次进页在
        # socketio handler 内同步加载必超时。daemon 线程提前把全部 tab 模块
        # 拉进 sys.modules（进页构建只剩 UI 装配）；单模块失败静默（行为同旧）。
        threading.Thread(target=self._prewarm_tab_modules, daemon=True,
                         name="tab-prewarm").start()

        # 长直播空闲自愈重启调度器（2026-12-09 批次 T3/E4，autoplan rec 批准；
        # restart_interval_s 默认 6h=终门 d1a，0=禁用）。daemon 线程 60s tick，
        # 判定链 fail-safe：任何异常/信息缺失宁可不重启（不误伤直播）。
        threading.Thread(target=self._realface_restart_scheduler_loop, daemon=True,
                         name="realface-restart-scheduler").start()

        # C4-①（2026-11-03 治理批次，ENG-2 挂点修正）：Windows proactor 连接
        # 重置噪音过滤——挂点=on_startup（loop 就绪后恰执行一次；ui.run 之前
        # get_running_loop 首启必抛 RuntimeError）。幂等护栏防重复安装。
        def _install_loop_noise_filter():
            """C4-①：ConnectionResetError(10054) 的 proactor 连接丢失回调异常
            降为 DEBUG 单行（浏览器断开伴生噪音，erro5.log:52-59/91-106 实证）；
            过滤类别外异常链式委托原 handler，原 handler 为 None 时委托
            loop.default_exception_handler（spec CP-3：防非过滤异常静默吞弃）。"""
            import asyncio as _aio

            def _autolive_filter(loop, context):
                exc = context.get("exception")
                msg = str(context.get("message") or "")
                is_reset_noise = (
                    isinstance(exc, (ConnectionResetError, ConnectionAbortedError))
                    or (exc is not None and getattr(exc, "winerror", None) == 10054)
                    or "_call_connection_lost" in msg
                    and isinstance(exc, OSError)
                )
                if is_reset_noise:
                    logger.debug(f"[loop] 连接重置噪音已抑制: {exc or msg}")
                    return
                prev = getattr(_autolive_filter, "_prev_handler", None)
                if prev is not None:
                    prev(loop, context)
                else:
                    loop.default_exception_handler(context)

            def _prev_handler_setter(loop):
                prev = loop.get_exception_handler()
                _autolive_filter._prev_handler = prev

            async def _startup_install():
                loop = _aio.get_running_loop()
                if getattr(_autolive_filter, "_installed", False):
                    return  # 幂等（ENG-2：防重入重复安装成无界嵌套委托链）
                _prev_handler_setter(loop)
                loop.set_exception_handler(_autolive_filter)
                _autolive_filter._installed = True
                logger.info("[loop] proactor 连接重置噪音过滤器已挂载")

            _nicegui_core.app.on_startup(_startup_install)

        _install_loop_noise_filter()

        # NiceGUI 3.16 socket.io 消息超限断联（TODOS 既有问题）：AsyncServer 在
        # nicegui/nicegui.py:52 硬编码初始化，无 buffer 配置通道（默认 1MB，3.x script
        # mode 全量 UI 下发易超限致"连接丢失"）——启动前猴补调大至 10MB。
        # 注意 python-engineio 参数为 snake_case max_http_buffer_size（camelCase 是 JS 版）。
        # 升级 NiceGUI 若官方开放 socket.io 配置透传，移除本补丁改用官方参数。
        import socketio as _socketio
        if getattr(_socketio.AsyncServer.__init__, "_autolive_patched", None) is not True:
            _orig_server_init = _socketio.AsyncServer.__init__

            def _patched_server_init(self, *args, **kwargs):
                kwargs.setdefault("max_http_buffer_size", 10 * 1024 * 1024)
                _orig_server_init(self, *args, **kwargs)

            _patched_server_init._autolive_patched = True
            _socketio.AsyncServer.__init__ = _patched_server_init

        # 启动应用——native 窗口决策（T3，义务 45/53；Eng F4 预检式 fail-closed）
        # favicon/logo.ico 两态分流（Eng F10）：源码态=仓库根、frozen 态=sys.executable
        # 目录（快捷方式/异 cwd 双击不受影响）；is_file 为假会静默丢窗口图标
        # （ui_run.py:249）。旧 ui/ 目录 favicon 死链随本块退役——favicon
        # 统一由 ui.run 单点供给（义务 56，防双写点漂移）。
        _is_frozen = "__compiled__" in globals() or getattr(sys, "frozen", False)
        _favicon = _resolve_favicon_path(_is_frozen)
        use_native, native_reason = _resolve_native_mode(
            is_frozen=_is_frozen,
            native_window_cfg=get_nested_value(self.config._config, "webui", "native_window", default=None),
            webview_stack=_probe_webview_stack())
        if use_native:
            # 关窗语义分流（批 3 托盘 4e）：close_to_tray（默认开）→ 关窗=隐藏进
            # 托盘、无确认弹窗（英文确认挂账按托盘语义消解闭环）；显式关闭该键
            # → 旧语义：关窗=退出，确认弹窗保留（English 确认残余仅存在于关闭
            # 托盘的装机，装机指南注明理由）。
            _close_to_tray = bool(get_nested_value(
                self.config._config, "webui", "close_to_tray", default=True))
            _CLOSE_TO_TRAY_STATE["enabled"] = _close_to_tray
            _nicegui_core.app.native.window_args["confirm_close"] = not _close_to_tray
            # 子进程可见性 watcher（Eng F5）：窗口子进程未 shown 即死亡 → 告警+弹窗
            _install_native_window_watchers()
            if _close_to_tray:
                _start_tray_manager(_favicon)
            # 收尸条件化（Eng F3）：仅 frozen+native 决策为真时注册——源码模式
            # Ctrl+C 行为不变（验收 2）；关窗=stop_and_exit 序列触发本钩子。
            _nicegui_core.app.on_shutdown(self._shutdown_collect_children)
            logger.info(f"native 窗口模式启用（favicon={_favicon}）")
            ui.run(
                host=webui_ip,
                port=webui_port,
                title=webui_title,
                favicon=_favicon,
                language="zh-CN",
                dark=False,
                reload=False,
                native=True,
                window_size=(1280, 800),
            )
        else:
            logger.warning(f"native 窗口未启用（reason={native_reason}）——回退浏览器模式")
            if native_reason == "webview2_missing":
                logger.warning("本机缺 WebView2 Runtime：安装 Evergreen Runtime 后重启可恢复"
                               "独立窗口（https://developer.microsoft.com/microsoft-edge/webview2/）")
            if _is_frozen and native_reason == "webview2_missing" and _offer_bundled_webview2_install():
                pass  # 随包安装器已拉起；本次浏览器模式兜底，装完重启恢复窗口
            elif _is_frozen:
                _alert_native_fallback(native_reason)
            ui.run(
                host=webui_ip,
                port=webui_port,
                title=webui_title,
                favicon=_favicon,
                language="zh-CN",
                dark=False,
                reload=False,
                show=_is_frozen,  # frozen 回退态自动开浏览器（义务 53）；源码模式行为不变
            )


def main():
    """主函数"""
    try:
        app = AutoliveApp()
        app.run()
    except Exception as e:
        logger.error(f"应用程序启动失败: {e}")
        import traceback
        logger.error(traceback.format_exc())
        sys.exit(1)


if __name__ == "__main__":
    main()