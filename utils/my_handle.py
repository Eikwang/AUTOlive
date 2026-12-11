# -*- coding: UTF-8 -*-
"""
My_handle 主类

重构后使用各个 handler 模块
"""

import os
import sys
import threading
import json
import random
import difflib
from datetime import datetime, timedelta
import traceback
from .error_handler import handle_error, safe_execute
import importlib
import asyncio

import copy
import re
from functools import partial


from .config import Config
from .common import Common
from .audio import Audio
from .gpt_model.gpt import GPT_MODEL
from .base import logger
from .db import SQLiteDB, ensure_integral_unique_index, ensure_integral_entrance_ts_column, ensure_integral_follow_ts_column
from .my_translate import My_Translate

# 导入 handler 模块
from .handlers.audio_handler import AudioHandler
from .handlers.chat_handler import ChatHandler
from .handlers.comment_handler import CommentHandler
from .handlers.timer_handler import TimerHandler
from .handlers.feature_handler import FeatureHandler
from .handlers.event_handler import EventHandler
from .handlers.utils_handler import UtilsHandler
from .keyword_hub import KeywordHub


"""
	___ _                       
	|_ _| | ____ _ _ __ ___  ___ 
	 | || |/ / _` | '__/ _ \/ __|
	 | ||   < (_| | | | (_) \__ \
	|___|_|\_\\__,_|_|  \___/|___/

"""
class SingletonMeta(type):
    _instances = {}
    _lock = threading.Lock()

    def __call__(cls, *args, **kwargs):
        with cls._lock:
            if cls not in cls._instances:
                cls._instances[cls] = super(SingletonMeta, cls).__call__(*args, **kwargs)
            return cls._instances[cls]


class My_handle(metaclass=SingletonMeta):
    common = None
    config = None
    audio = None
    my_translate = None
    
    # 是否在数据处理中
    is_handleing = 0

    # 直播消息存储(入场、礼物、弹幕、点赞、关注、房间信息)，用于限定时间内的去重
    live_data = {
        "comment": [],
        "gift": [],
        "entrance": [],
        "follow": [],
        "like": [],
        "room_stats": [],
    }

    # ~~task_data 各任务运行数据缓存~~（2026-10-31 本地问答审查批次移除：
    # 仅存的 local_qa 条目服务周期性触发回放，而该缓冲自始零写入点——最后
    # 一只消费者 periodic_trigger_data_handle 已随周期性触发一并退役；
    # read_comment/thanks 缓冲先行退役，见各审查批次注释）

    # 答谢板块文案数据临时存储
    thanks_entrance_copy = []
    thanks_gift_copy = []
    thanks_follow_copy = []

    def __init__(self, config_path):
        logger.info("初始化My_handle...")

        try:
            if My_handle.common is None:
                My_handle.common = Common()
            if My_handle.config is None:
                My_handle.config = Config(config_path)
            if My_handle.audio is None:
                My_handle.audio = Audio(config_path)
            if My_handle.my_translate is None:
                My_handle.my_translate = My_Translate(config_path)

            self.proxy = None
            
            # 数据丢弃部分相关的实现
            self.data_lock = threading.Lock()
            self.timers = {}

            self.db = None

            # 设置会话初始值
            self.session_config = None
            self.sessions = {}
            self.current_key_index = 0

            # 点歌模块
            self.choose_song_song_lists = None

            self.custom_llm = None

            self.chat_type_list = ["custom_llm", "fastrag", "local_qa"]

            # 初始化 handler 模块
            self.audio_handler = AudioHandler(self)
            self.chat_handler = ChatHandler(self)
            self.comment_handler = CommentHandler(self)
            self.timer_handler = TimerHandler(self)
            self.feature_handler = FeatureHandler(self)
            self.event_handler = EventHandler(self)
            self.utils_handler = UtilsHandler(self)
            # 关键词识别中枢（2026-10-25 核心架构调整，flowchartTD Keyword 节点）：
            # 各信息源（弹幕/语音/礼物/系统任务）统一单次识别，产出 KeywordResult
            # 分发到各模块消费，消除多模块重复关键词匹配的叠加延时
            self.keyword_hub = KeywordHub(self)

            # 配置加载
            self.config_load()

            # 违禁词表启动预热（2026-11-26 log10 空白根修）：加载+拼音转换投
            # 后台线程——首条弹幕到达前缓存即就绪，消息链零冷加载（原实现冷
            # 加载同步阻塞 comment 串行分发链 12.3s）
            self.comment_handler.preheat_badwords()

            # 动作编排器（/autoplan 2026-10-21 批次 T1）：全部依赖就绪后装配
            # （config/event_handler/audio.realface_client 均已在位）。enable=false
            # 或 RealFace 客户端缺失时 worker 不启动，订阅点短路直通——
            # 关闭=全链零行为变化（义务"总开关"）。
            try:
                from utils.orchestration import ActionChoreographer, register_choreographer
                self.choreographer = ActionChoreographer(
                    config=My_handle.config,
                    realface_client=getattr(My_handle.audio, "realface_client", None),
                    audio_enqueue=self.audio_synthesis_handle,
                    thanks_generate=self.event_handler._thanks_generate,
                    # O8：打断撤旧音轨——cancel_choreo_audio 定义于 QueueMixin
                    # （Audio 混入），宿主是 My_handle.audio 而非 My_handle 自身
                    # （2026-11-03 修复：原写法 AttributeError 致编排器装配整体失败）
                    audio_cancel=self.audio.cancel_choreo_audio,
                )
                register_choreographer(self.choreographer)
            except Exception as e:
                logger.error(
                    f"动作编排器装配失败（功能关闭，主链不受影响）：problem=编排器未启用；"
                    f"cause={type(e).__name__}: {e}；fix=检查 config choreography 节与依赖后重启"
                )

            logger.info(f"配置数据加载成功。")

            # 启动定时器
            self.start_timers()
        except Exception as e:
            handle_error(e, {'module': 'my_handle', 'function': 'config_load'})     

    # 配置加载
    def config_load(self):
        # 设置GPT_Model全局模型列表（基础功能 2026-10-22：三通道按配置初始化）
        # 2026-11-17 热切机制批次：注入共享 Config 实例——custom_llm/fastrag 节
        # 参数（model/api_key/base_url/host/port 等）每请求现读，修改运行中生效
        GPT_MODEL.set_model_config("custom_llm", My_handle.config.get("custom_llm"),
                                   config_obj=My_handle.config)
        GPT_MODEL.set_model_config("fastrag", My_handle.config.get("fastrag"),
                                   config_obj=My_handle.config)

        # 启动警告（spec R2-1/DX CAP6-8：通道可用性与配置开关错配时明示+fix 指引）
        _chat_type = My_handle.config.get("chat_type")
        if _chat_type == "fastrag" and not (My_handle.config.get("fastrag") or {}).get("enable"):
            logger.warning(
                "chat_type=fastrag 但 fastrag.enable=false——知识库服务不会随系统启动，"
                "运行期 /query 将失败并走本地问答托底；fix=启用 WebUI 知识库页开关或改 chat_type")
        if _chat_type == "local_qa" and not My_handle.config.get("local_qa", "enable"):
            logger.warning(
                "chat_type=local_qa 但 local_qa.enable=false——本地问答词库不会匹配，"
                "每条弹幕将无回复；fix=启用 WebUI 本地问答开关或改 chat_type")

        # uc2/LLM 翻译接线（切片 3 收尾）：GPT 通道就绪后注入翻译回调——
        # 2026-10-31 翻译审查批次修复：此前闭包固化读 baidu.to_lang（且热重载
        # 不更新），argos/google 通道目标语言错跟百度配置；现运行期动态读当前
        # 翻译通道的 to_lang（My_Translate.raw_target_lang 单点）
        if My_handle.my_translate is not None:
            def _llm_translate(text):
                _type = My_handle.config.get("translate", "type") or "argos"
                _to = My_handle.my_translate.raw_target_lang(_type)
                from utils.gpt_model.custom_llm import Custom_LLM
                llm = Custom_LLM(My_handle.config.get("custom_llm"))
                prompt = (f"将以下文本翻译为{_to}，只输出译文，不要任何解释：\n{text}")
                return llm.get_resp_sync({"prompt": prompt})

            My_handle.my_translate.set_llm_translator(_llm_translate)
            logger.info("自定义LLM翻译回调已注入（uc2 默认首选）")

        # 聊天相关类实例化
        self.handle_chat_type()

        # 日志文件路径
        self.log_file_path = "./log/log-" + My_handle.common.get_bj_time(1) + ".txt"
        if os.path.isfile(self.log_file_path):
            logger.info(f'{self.log_file_path} 日志文件已存在，跳过')
        else:
            with open(self.log_file_path, 'w') as f:
                f.write('')
                logger.info(f'{self.log_file_path} 日志文件已创建')

        # 挂载 loguru 文件 sink（2026-11-30 调试可观测性根修）：
        # 此前应用不写持久化客户端日志——utils/my_log.configure_logger 从未被调用，
        # 队列决策/飞行时序/编组让位等关键日志（含 [debug-point flight]、
        # [reply-gate]、[copy-yield] 插桩）只输出到控制台窗口，进程结束即丢失，
        # 导致每轮调查无证据可查。这里在创建文件后追加 loguru 文件 sink（只用
        # add、不 remove 现有 handler，避免影响其它模块已挂的 sink），使
        # log/log-YYYY-MM-DD.txt 真实写入。仅挂载一次防重复行。
        if not getattr(My_handle, "_log_file_sink_attached", False):
            try:
                from loguru import logger as _loguru_logger
                _lvl = "INFO"
                try:
                    if My_handle.config:
                        _lvl = My_handle.config.get("system", "log_level") or _lvl
                except Exception:
                    pass
                _loguru_logger.add(
                    self.log_file_path, level=str(_lvl).upper(),
                    rotation="200 MB", encoding="utf-8")
                My_handle._log_file_sink_attached = True
                _loguru_logger.info(
                    f"[log] 文件日志 sink 已挂载 → {self.log_file_path}（level={_lvl}）")
            except Exception as _e:
                logger.warning(f"[log] 文件日志 sink 挂载失败（不影响运行）：{_e}")

        try:
            # 数据库
            self.db = SQLiteDB(My_handle.config.get("database", "path"))
            logger.info(f'创建数据库:{My_handle.config.get("database", "path")}')

            # 创建弹幕表
            create_table_sql = '''
            CREATE TABLE IF NOT EXISTS danmu (
                username TEXT NOT NULL,
                content TEXT NOT NULL,
                ts DATETIME NOT NULL
            )
            '''
            self.db.execute(create_table_sql)
            logger.debug('创建danmu（弹幕）表')

            create_table_sql = '''
            CREATE TABLE IF NOT EXISTS entrance (
                username TEXT NOT NULL,
                ts DATETIME NOT NULL
            )
            '''
            self.db.execute(create_table_sql)
            logger.debug('创建entrance（入场）表')

            create_table_sql = '''
            CREATE TABLE IF NOT EXISTS gift (
                username TEXT NOT NULL,
                gift_name TEXT NOT NULL,
                gift_num INT NOT NULL,
                unit_price REAL NOT NULL,
                total_price REAL NOT NULL,
                ts DATETIME NOT NULL
            )
            '''
            self.db.execute(create_table_sql)
            logger.debug('创建gift（礼物）表')

            create_table_sql = '''
            CREATE TABLE IF NOT EXISTS integral (
                platform TEXT NOT NULL,
                username TEXT NOT NULL,
                uid TEXT NOT NULL,
                integral INT NOT NULL,
                view_num INT NOT NULL,
                sign_num INT NOT NULL,
                last_sign_ts DATETIME NOT NULL,
                total_price INT NOT NULL,
                last_ts DATETIME NOT NULL,
                last_entrance_ts DATETIME,
                last_follow_ts DATETIME,
                UNIQUE(platform, username, uid)
            )
            '''
            self.db.execute(create_table_sql)
            logger.debug('创建integral（积分）表')

            # A1（/autoplan 放行前置）：integral 表幂等迁移——补 UNIQUE(platform, username, uid)
            # 唯一索引（UPSERT 计分写入依赖该索引，见 utils/db.ensure_integral_unique_index）
            ensure_integral_unique_index(self.db)
            # 2026-10-31 积分审查批次：存量库幂等补 last_entrance_ts 列
            # （入场 24h 限频依赖，见 utils/db.ensure_integral_entrance_ts_column）
            ensure_integral_entrance_ts_column(self.db)
            # 2026-11-16 积分限频批次：存量库幂等补 last_follow_ts 列
            # （关注 24h 限频依赖，见 utils/db.ensure_integral_follow_ts_column）
            ensure_integral_follow_ts_column(self.db)

            # entrance 表保留期治理（2026-11-16 审查批次⑤B）：入场表只写不删
            # 长期直播持续膨胀——启动时按保留天数裁剪一次 + 每 6h 周期裁剪
            self._entrance_retention_start()
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f'数据库 {My_handle.config.get("database", "path")} 创建失败，请查看日志排查问题！！！')

    # entrance 表保留期治理（2026-11-16 审查批次⑤B）
    _ENTRANCE_RETENTION_INTERVAL_S = 6 * 3600   # 周期裁剪间隔：6 小时

    def _entrance_retention_days(self):
        """读取 database.entrance_retention_days 语义：
        >0 —— 保留最近 N 天；0 —— 关闭清理（保留全量历史）；
        缺省/非法值 —— 默认 30 天（存量用户 config 缺新键也生效）。"""
        try:
            days = int(My_handle.config.get("database", "entrance_retention_days"))
        except (TypeError, ValueError):
            days = 30
        return days

    def entrance_retention_cleanup(self):
        """按保留天数裁剪 entrance 表（参数化 SQL；失败只记日志不中断）。

        ts 由 event_handler.entrance_handle 以 datetime.now() 写入
        （sqlite3 适配 ISO 字符串，字符串比较即时间比较语义正确）。"""
        days = self._entrance_retention_days()
        if days <= 0 or self.db is None:
            return
        try:
            cutoff = datetime.now() - timedelta(days=days)
            ok = self.db.execute('DELETE FROM entrance WHERE ts < ?', (cutoff,))
            if ok:
                logger.info(f"entrance 表保留期裁剪完成：保留最近 {days} 天（早于 {cutoff:%Y-%m-%d %H:%M:%S} 的记录已删除）")
        except Exception:
            logger.error(f"entrance 表保留期裁剪失败：{traceback.format_exc()}")

    def _entrance_retention_start(self):
        """启动时裁剪一次 + 每 6h 自重排 daemon Timer 周期裁剪。"""
        if self._entrance_retention_days() <= 0:
            logger.info("entrance 表保留期裁剪已关闭（database.entrance_retention_days=0）")
            return
        self.entrance_retention_cleanup()
        t = threading.Timer(self._ENTRANCE_RETENTION_INTERVAL_S, self._entrance_retention_periodic)
        t.daemon = True
        t.start()

    def _entrance_retention_periodic(self):
        self.entrance_retention_cleanup()
        t = threading.Timer(self._ENTRANCE_RETENTION_INTERVAL_S, self._entrance_retention_periodic)
        t.daemon = True
        t.start()


    # 重载config
    def reload_config(self, config_path):
        # 2026-10-24 实测修复：Config(path) 构造在类级缓存非 None 时 no-op——
        # 真读盘必须走 Config.reload（刷新类缓存，audio/my_translate 等子组件
        # 全部可见）；否则 UI 改键落盘后本进程永远读启动快照。
        Config.reload(config_path)
        My_handle.config = Config(config_path)
        My_handle.audio.reload_config(config_path)
        My_handle.my_translate.reload_config(config_path)
        self.config_load()


    # 委托给 handler 模块的方法
    
    # 音频相关
    def clear_queue(self, type: str = "message_queue"):
        return self.audio_handler.clear_queue(type)
    
    def stop_current_audio(self):
        return self.audio_handler.stop_current_audio()
    
    def audio_synthesis_handle(self, data_json):
        return self.audio_handler.audio_synthesis_handle(data_json)

    def abandon_reply_link(self, link):
        """生产端放弃念白↔回复配对（2026-11-16 弹幕↔回复配对批次）。定义于
        QueueMixin（宿主=Audio 实例），此代理供 handlers 调用；Audio 未就绪/
        异常时静默忽略（登记失败退消费门 15s 超时兜底语义）。"""
        try:
            audio = getattr(self, "audio", None)
            if audio is not None:
                audio.abandon_reply_link(link)
        except Exception:
            pass

    def mark_llm_inflight(self, link=None):
        """LLM 在途供给登记（2026-11-27 二期）。定义于 QueueMixin（宿主=
        Audio 实例），此代理供 handlers 调用；Audio 未就绪/异常时返回 None
        （登记失败退一期 S1 借道语义，不阻塞 LLM 调用）。"""
        try:
            audio = getattr(self, "audio", None)
            if audio is not None:
                return audio.mark_llm_inflight(link)
        except Exception:
            pass
        return None

    def clear_llm_inflight(self, link):
        """LLM 在途解除（2026-11-27 二期）。定义于 QueueMixin（宿主=Audio
        实例），此代理供 handlers 调用；Audio 未就绪/异常时静默忽略（解除
        失败由 QueueMixin._LLM_INFLIGHT_TTL_S 120s 兜底自愈）。"""
        try:
            audio = getattr(self, "audio", None)
            if audio is not None:
                audio.clear_llm_inflight(link)
        except Exception:
            pass
    
    def get_audio_info(self):
        return self.audio_handler.get_audio_info()
    
    def is_audio_queue_empty(self):
        return self.audio_handler.is_audio_queue_empty()

    # 聊天相关
    def get_chat_model(self, chat_type, config):
        return self.chat_handler.get_chat_model(chat_type, config)

    def handle_chat_type(self):
        return self.chat_handler.handle_chat_type()

    def llm_handle(self, chat_type, data_json):
        return self.chat_handler.llm_handle(chat_type, data_json)

    def llm_stream_reply(self, chat_type, data_json, build_message):
        """① 流式回复→逐句 TTS（2026-10-27）：委托 chat_handler，见其 docstring。"""
        return self.chat_handler.llm_stream_reply(chat_type, data_json, build_message)

    # ==================== 基础功能共享层（2026-10-22 批次，ENG E-1） ====================
    # 弹幕主路径（comment_handle）与语音路径（talk_handle）共用的 LLM 输入构建、
    # 语言过滤与回复模板——单点实现防双路径行为分裂（dual-code-path 教训）。

    def build_llm_input(self, username, content):
        """共享 LLM 输入构建器：弹幕模板→语言回复指令统一拼装。
        （提示词前缀/后缀已弃用移除——LLM 服务需单独设置提示词与回复规则）

        调用点：comment_handle 与 talk_handle 两处 data_json 构建同调（ENG E-1）。
        各环节异常均降级原文（DX CAP6-9：warning 含异常+原模板串+占位符对照）。

        Args:
            username (str): 弹幕用户名
            content (str): 违禁/格式检查后的弹幕内容

        Returns:
            str: 发送给 LLM 的最终 prompt
        """
        templated = content
        try:
            # 弹幕模板（G5）
            if self.config.get("comment_template", "enable"):
                template = self.config.get("comment_template", "copywriting")
                if template:
                    try:
                        templated = template.format(username=username, comment=content)
                    except (KeyError, IndexError, ValueError) as e:
                        logger.warning(
                            f"弹幕模板 format 失败（降级原文）：{e}；原模板={template!r}；"
                            f"占位符对照：合法变量为 {{username}}/{{comment}}")
                        templated = content
        except Exception as e:
            logger.warning(f"弹幕模板处理异常（降级原文）：{e}")
            templated = content

        # 语言回复指令（native F2：yue/ko 需显式指令，防普通话文本经 auto_yue/ko 合成失真）
        need_lang = self.config.get("need_lang") or "none"
        lang_instruction = {"yue": "请用粤语回复。", "ko": "请用韩语回复。"}.get(need_lang)
        if lang_instruction:
            prompt = templated + lang_instruction
        else:
            prompt = templated
        return prompt

    def apply_reply_template(self, resp_content, username):
        """回复模板应用（G6/G7）：多条模板随机选一条套用，异常降级原文。

        调用点：两路径在违禁过滤+翻译之后、写评论日志之前（ENG Section 4 顺序裁决）。

        Args:
            resp_content (str): LLM 回复原文（已过违禁/翻译）
            username (str): 弹幕用户名（超 username_max_len 截断）

        Returns:
            str: 套模板后的回复文本
        """
        try:
            if not self.config.get("reply_template", "enable"):
                return resp_content
            copywriting = self.config.get("reply_template", "copywriting")
            if not copywriting:
                return resp_content
            # str 与 list 双形态兼容（G7：存量 config 为 str，前端按数组转换）
            if isinstance(copywriting, str):
                templates = [t for t in copywriting.split("\n") if t.strip()]
            elif isinstance(copywriting, list):
                templates = [str(t) for t in copywriting if str(t).strip()]
            else:
                return resp_content
            if not templates:
                return resp_content

            import random
            template = random.choice(templates)

            # username_max_len 截断（超长加省略号）
            max_len = self.config.get("reply_template", "username_max_len")
            try:
                max_len = int(max_len) if max_len not in (None, "") else None
            except (TypeError, ValueError):
                max_len = None
            display_username = username or ""
            if max_len and max_len > 0 and len(display_username) > max_len:
                display_username = display_username[:max_len] + "…"

            try:
                return template.format(username=display_username, data=resp_content)
            except (KeyError, IndexError, ValueError) as e:
                logger.warning(
                    f"回复模板 format 失败（降级原文）：{e}；原模板={template!r}；"
                    f"占位符对照：合法变量为 {{username}}/{{data}}")
                return resp_content
        except Exception as e:
            logger.warning(f"回复模板处理异常（降级原文）：{e}")
            return resp_content

    def lang_filter_pass(self, content):
        """回复语言过滤（G3，双路径共用）：need_lang≠none 时检测弹幕语言。

        粤语以粤字特征集判定（粤先于中文，spec C5）；不匹配丢弃+debug log；
        每 50 条一次 info 级分类计数汇总（DX medium：默认日志级别下盲区可观测）。

        Args:
            content (str): 弹幕内容

        Returns:
            bool: True=放行（need_lang=none 或语言匹配）；False=丢弃
        """
        need_lang = self.config.get("need_lang") or "none"
        if need_lang == "none":
            return True
        detected = self.common.lang_check(content)
        allowed = {"zh": "zh", "en": "en", "jp": "ja", "ko": "ko", "yue": "yue"}.get(need_lang)
        if allowed is None:
            return True
        if detected != allowed:
            logger.debug(f"语言过滤丢弃：need_lang={need_lang} 检测={detected} 弹幕={content[:50]!r}")
            return False
        self._lang_filter_count = getattr(self, "_lang_filter_count", 0) + 1
        if self._lang_filter_count % 50 == 0:
            logger.info(f"语言过滤汇总（每50条）：{self.common.lang_detect_stats_summary()}")
        return True

    def split_by_chinese_punctuation(self, text):
        return self.chat_handler.split_by_chinese_punctuation(text)
    
    def talk_handle(self, data):
        return self.chat_handler.talk_handle(data)
    
    # 弹幕相关
    def comment_check_and_replace(self, content):
        return self.comment_handler.comment_check_and_replace(content)
    
    def prohibitions_handle(self, content):
        return self.comment_handler.prohibitions_handle(content)
    
    def reread_handle(self, data, type=None):
        # 2026-10-30 过滤审查批次：弹幕触发复读退役，收口手动直通（聊天页按钮/
        # HTTP /send）；透传 type（reread_top_priority→最高权重映射保持，
        # 2026-11-15 批次 999 特殊机制退役后映射 500）
        return self.comment_handler.reread_handle(data, type=type)
    
    def tuning_handle(self, data):
        return self.comment_handler.tuning_handle(data)

    def comment_handle(self, data):
        return self.comment_handler.comment_handle(data)
    
    # 定时器相关（periodic_trigger_data_handle 已随周期性触发退役移除，
    # 2026-10-31 本地问答审查批次）
    def start_timers(self):
        return self.timer_handler.start_timers()
    
    def clear_live_data(self, type: str = ""):
        return self.timer_handler.clear_live_data(type)
    
    def process_data(self, data, timer_flag):
        return self.timer_handler.process_data(data, timer_flag)

    def keyword_recognize(self, data, source):
        """关键词识别中枢便捷入口（2026-10-25 核心架构调整，flowchartTD Keyword 节点）：
        各信息源统一调用，单次识别产出 KeywordResult 分发到各模块消费。
        中枢内部全兜底，永不抛异常（识别异常降级空结果，消息链继续）。"""
        return self.keyword_hub.recognize(data, source)
    
    def process_last_data(self, timer_flag):
        return self.timer_handler.process_last_data(timer_flag)
    
    def get_interval(self, timer_flag):
        return self.timer_handler.get_interval(timer_flag)
    
    # 功能相关
    def find_answer(self, question, file_path, similarity=0.6):
        return self.feature_handler.find_answer(question, file_path, similarity)
    
    def find_similar_answer(self, question, file_path, similarity=0.6):
        return self.feature_handler.find_similar_answer(question, file_path, similarity)
    
    def load_data_from_file(self, file_path):
        return self.feature_handler.load_data_from_file(file_path)
    
    def local_qa_handle(self, data, hub_result=None):
        return self.feature_handler.local_qa_handle(data, hub_result=hub_result)

    def choose_song_handle(self, data, hub_result=None):
        return self.feature_handler.choose_song_handle(data, hub_result=hub_result)

    def choose_song_gift_trigger(self, data, hub_result=None):
        return self.feature_handler.choose_song_gift_trigger(data, hub_result=hub_result)

    def integral_handle(self, type, data, hub_result=None):
        return self.feature_handler.integral_handle(type, data, hub_result=hub_result)

    def key_mapping_handle(self, type, data, hub_result=None):
        return self.feature_handler.key_mapping_handle(type, data, hub_result=hub_result)

    def blacklist_handle(self, data):
        return self.feature_handler.blacklist_handle(data)
    
    
    # 事件相关
    def gift_handle(self, data):
        return self.event_handler.gift_handle(data)
    
    def entrance_handle(self, data):
        return self.event_handler.entrance_handle(data)
    
    def follow_handle(self, data):
        return self.event_handler.follow_handle(data)

    def like_handle(self, data):
        return self.event_handler.like_handle(data)

    def room_stats_handle(self, data):
        return self.event_handler.room_stats_handle(data)

    def schedule_handle(self, data):
        return self.event_handler.schedule_handle(data)
    
    def idle_time_task_handle(self, data):
        return self.event_handler.idle_time_task_handle(data)

    def send_live_danmu(self, content: str):
        """调度「发送弹幕」功能（2026-10-27 架构调整，flowchartTD 系统任务模块：
        闲时任务-弹幕触发LLM模式 对接发送弹幕——原发送虚拟弹幕触发 LLM 对话，
        现将文本以真实弹幕发送进当前监听中的直播间）。

        Returns:
            dict | None: 提交/回执 dict；弹幕监听服务未运行或异常返回 None
                （调用方降级处理，不中断主链）
        """
        try:
            from .danmaku_consumer import get_service_instance
            svc = get_service_instance()
            if svc is None:
                return None
            return svc.send_danmu_idle(content)
        except Exception:
            logger.error("发送弹幕调度异常（降级处理）", exc_info=True)
            return None

    # 工具相关
    def webui_show_chat_log_callback(self, data_type: str, data: dict, resp_content: str, content_type: str = "answer"):
        # content_type 透传（2026-10-25 修复：answer/question 语义由调用方决定，
        # 委托签名缺失致 talk/comment 链 answer 侧 TypeError 被外层 try 吞掉——
        # 聊天记录只显示问不显示答的根因）
        return self.utils_handler.webui_show_chat_log_callback(data_type, data, resp_content, content_type)
    
    def get_room_id(self):
        return self.utils_handler.get_room_id()

    def get_a_local_audio_and_audio_play(self, type, data):
        return self.utils_handler.get_a_local_audio_and_audio_play(type, data)
    
    def get_a_serial_send_data_and_send(self, type, data):
        return self.utils_handler.get_a_serial_send_data_and_send(type, data)
    
    def connect_serial_and_send_data(self, data):
        return self.utils_handler.connect_serial_and_send_data(data)
    
    def get_serial_config(self):
        return self.utils_handler.get_serial_config()
    
    def get_a_img_path_and_send(self, type, data):
        return self.utils_handler.get_a_img_path_and_send(type, data)
    
    def keyword_handle_trigger(self, type, data):
        return self.utils_handler.keyword_handle_trigger(type, data)
    
    def gift_handle_trigger(self, type, data):
        return self.utils_handler.gift_handle_trigger(type, data)
    
    def is_data_repeat_in_limited_time(self, data, type):
        return self.utils_handler.is_data_repeat_in_limited_time(data, type)