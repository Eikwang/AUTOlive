# -*- coding: UTF-8 -*-
"""
聊天处理器模块

处理聊天和LLM相关功能
"""

import os
import re
import threading
import traceback
from datetime import datetime
from ..error_handler import handle_error, safe_execute
from ..base import logger
from ..gpt_model.gpt import GPT_MODEL
from .. import alarm_notifier

# T2b H-2（/autoplan main-20261031-201249 终门批准批次）：LLM 全局并发上限
# （信号量容量；常量起步，实播反馈排队常态后再配置化）——与 llm_breaker 故障
# 隔离互补（熔断只计失败不节流，弹幕风暴 10+ 分发线程并发直发 API 会触发平台
# 限流反噬，v1 审查 H-2）。
_LLM_MAX_CONCURRENCY = 3
_LLM_ACQUIRE_TIMEOUT_S = 30  # 槽位等待上限：超时=并发饱和降级走托底

# ① 流式分句句末标点（2026-10-27 主链延迟优化批次）
_STREAM_SENT_END = re.compile(r"[\n。！？；!?;]")


def split_stream_sentences(deltas):
    """增量分句器：累积流式 delta，遇句末标点即吐出完整句子；流结束吐余量。

    供 LLM 流式回复→逐句 TTS 流水线使用（llm_stream_reply）：首句音频延迟
    从「全文生成完」缩短为「首句生成完」。

    Args:
        deltas (Iterable[str]): LLM 流式增量文本

    Yields:
        str: 完整句子（去首尾空白，空句跳过）
    """
    buf = ""
    for delta in deltas:
        if not delta:
            continue
        buf += delta
        while True:
            m = _STREAM_SENT_END.search(buf)
            if not m:
                break
            sentence, buf = buf[: m.end()], buf[m.end():]
            sentence = sentence.strip()
            if sentence:
                yield sentence
    tail = buf.strip()
    if tail:
        yield tail


class ChatHandler:
    """聊天处理器"""
    
    def __init__(self, my_handle):
        """
        初始化聊天处理器

        Args:
            my_handle: My_handle 实例
        """
        self.my_handle = my_handle
        # LLM 熔断器（per-channel，ENG E-3：通道间不互扰）
        self._llm_breakers = {}
        # T2b H-2：LLM 并发信号量经 _get_llm_semaphore 惰性创建（对齐 _get_breaker
        # 模式——兼容部分构造宿主，如测试 __new__ 式替身）

    def get_chat_model(self, chat_type, config):
        """
        获取聊天模型

        Args:
            chat_type (str): 聊天类型
            config (dict): 配置
        """
        # 2026-11-17 热切机制批次：注入共享 Config 实例——LLM 通道每请求现读节配置
        GPT_MODEL.set_model_config(chat_type, config.get(chat_type),
                                   config_obj=self.my_handle.config)
        self.my_handle.__dict__[chat_type] = GPT_MODEL.get(chat_type)

    def handle_chat_type(self):
        """处理聊天类型"""
        chat_type = self.my_handle.config.get("chat_type")
        self.get_chat_model(chat_type, self.my_handle.config)

    def _get_breaker(self, channel):
        """取通道熔断器（惰性创建，per-channel 隔离）。"""
        if channel not in self._llm_breakers:
            from utils.llm_breaker import LLMBreaker
            self._llm_breakers[channel] = LLMBreaker(channel)
        return self._llm_breakers[channel]

    def _get_llm_semaphore(self):
        """取 LLM 全局并发信号量（T2b H-2；惰性创建——对齐 _get_breaker 模式，
        兼容 __new__ 式部分构造宿主：test_common_config_wiring 回归发现
        __init__ 依赖在替身构造下 AttributeError）。"""
        sem = getattr(self, "_llm_semaphore", None)
        if sem is None:
            sem = threading.BoundedSemaphore(_LLM_MAX_CONCURRENCY)
            self._llm_semaphore = sem
        return sem

    def _try_local_qa_fallback(self, chat_type, data_json, fail_reason):
        """本地问答托底（基础功能 2026-10-22，spec A2）。

        custom_llm/fastrag 失败（异常/None/空）后调用；local_qa.enable=false 时
        托底禁用→统一"无回复原因"出口（ENG E-6：终结全静默）。

        Args:
            chat_type (str): 失败的 LLM 通道名
            data_json (dict): 弹幕数据（含 username/content）
            fail_reason (str): LLM 失败原因链（入 log）

        Returns:
            str | None: 托底命中返回渲染后回答；未命中/禁用返回 None（log 已记原因）
        """
        # 报警重构（2026-10-26）：本函数是 LLM 通道失败四路径（熔断开路/模型未初始化/
        # 返回空/异常）唯一汇入口——LLM服务 报警单点挂载（webhook 推送，60s 模块级
        # 冷却防故障期每条弹幕刷屏）
        alarm_notifier.alarm_error(
            alarm_notifier.MODULE_LLM,
            f"LLM 通道 {chat_type} 失败：{fail_reason}",
            fix_hint="检查对应 LLM 服务/密钥/网络，详见主系统日志")
        username = (data_json or {}).get("username", "")
        content = (data_json or {}).get("content", "")
        if not self.my_handle.config.get("local_qa", "enable"):
            logger.info(
                f"无回复原因：LLM 通道 {chat_type} 失败（{fail_reason}）→ "
                f"本地问答托底禁用（local_qa.enable=false）→ 无回复；"
                f"fix=启用 WebUI 本地问答开关或修复 LLM 服务")
            return None
        answer = self.my_handle.feature_handler.local_qa_match(content, username=username)
        if answer:
            logger.info(f"本地问答托底命中：LLM 通道 {chat_type} 失败（{fail_reason}）→ 词库回答")
            return answer
        logger.info(
            f"无回复原因：LLM 通道 {chat_type} 失败（{fail_reason}）→ "
            f"本地问答托底未命中 → 无回复")
        return None

    def llm_handle(self, chat_type, data_json):
        """
        LLM处理（共享层：弹幕路径 comment_handle 与语音路径 talk_handle 共用，
        ENG E-1——失败→托底→熔断在此单点实现，双路径行为天然一致）

        Args:
            chat_type (str): 聊天类型（custom_llm/fastrag/local_qa）
            data_json (dict): 数据JSON

        Returns:
            str: LLM回复内容
        """
        # chat_type=local_qa：纯词库直答（不经 prompt/HTTP）
        if chat_type == "local_qa":
            username = (data_json or {}).get("username", "")
            content = (data_json or {}).get("content", "")
            if not self.my_handle.config.get("local_qa", "enable"):
                logger.info(
                    "无回复原因：chat_type=local_qa 但 local_qa.enable=false → 无回复；"
                    "fix=启用 WebUI 本地问答开关或改 chat_type")
                return None
            answer = self.my_handle.feature_handler.local_qa_match(content, username=username)
            if answer:
                return answer
            logger.info("无回复原因：本地问答词库未命中 → 无回复")
            return None

        try:
            # 熔断检查：开路期直接走托底（native F3，防故障期每条 60s 级联停顿）
            breaker = self._get_breaker(chat_type)
            if not breaker.allow_request():
                return self._try_local_qa_fallback(
                    chat_type, data_json, f"熔断开路中（连续失败）")

            # T2b H-2：并发槽位准入（在熔断之后获取——开路状态不占槽位；超时=并发
            # 饱和降级走托底，不让分发线程无限堆积）。local_qa 直答分支不经过此处。
            if not self._get_llm_semaphore().acquire(timeout=_LLM_ACQUIRE_TIMEOUT_S):
                return self._try_local_qa_fallback(
                    chat_type, data_json,
                    f"LLM 并发饱和（>{_LLM_ACQUIRE_TIMEOUT_S}s 等待 {_LLM_MAX_CONCURRENCY} 槽位全占用）")

            # 获取模型
            model = self.my_handle.__dict__.get(chat_type)
            if model is None:
                # 2026-11-17 热切机制批次：chat_type 运行中切换生效——config_load
                # 已注册全部通道（custom_llm/fastrag），此处惰性取当前通道模型，
                # 改 chat_type 后新通道即用（原要求"重启系统"）
                model = GPT_MODEL.get(chat_type)
                if model is not None:
                    self.my_handle.__dict__[chat_type] = model
            if model is None:
                logger.error(
                    f"模型 {chat_type} 未初始化；fix=检查 config chat_type 与对应配置节"
                    f"（custom_llm/fastrag），重启系统")
                breaker.record_failure()
                self._get_llm_semaphore().release()
                return self._try_local_qa_fallback(chat_type, data_json, "模型未初始化")

            # 调用模型（使用 get_resp_sync 保持向后兼容）
            # 优先使用 get_resp_sync 方法（异步化改造后的方法）
            try:
                if hasattr(model, 'get_resp_sync'):
                    resp_content = model.get_resp_sync(data_json)
                else:
                    resp_content = model.chat(data_json)
            finally:
                self._get_llm_semaphore().release()

            if resp_content:
                breaker.record_success()
                return resp_content

            # 返回 None/空：通道失败→托底（DX CAP6-4/5：失败原因+通道名入 log）
            breaker.record_failure()
            return self._try_local_qa_fallback(chat_type, data_json, "通道返回空（None/空串）")
        except Exception as e:
            handle_error(e, {'module': 'handler', 'function': 'llm_handle'})
            logger.error(
                f"LLM_FALLBACK LLM 处理异常：通道 {chat_type}，"
                f"{type(e).__name__}: {e}；fix=查看下方 traceback 定位"
                f"（非预期异常附紧凑栈）")
            logger.error(traceback.format_exc(limit=8))
            try:
                self._get_breaker(chat_type).record_failure()
            except Exception:
                pass
            return self._try_local_qa_fallback(chat_type, data_json, f"异常 {type(e).__name__}: {e}")
    
    def stream_reply_gate(self, chat_type):
        """流式回复链路适用性判定（① 2026-10-27；2026-10-29 fastrag 批次放行 fastrag）：
        全部满足才走流式分句合成。

        保守门（任一不满足回退全文链路，回复语义零变化）：
        - chat_type ∈ {custom_llm, fastrag}（声明流式能力的通道白名单）；
        - 流式开关 per-channel：custom_llm 读 custom_llm.stream_reply，
          fastrag 读 fastrag.stream_reply（2026-10-29 用户裁决：fastrag 独立
          开关，取代此前跨通道复用；均缺省开启，WebUI fastrag 生成参数页）；
        - 翻译未启用「回复/弹幕+回复」（翻译吃全文，逐句翻译语义不兼容）；
        - 回复模板未启用（模板 {data} 包裹全文，逐句套用会重复模板）；
        - 按键映射非「回复/弹幕+回复」型（其触发吃全文内容）。

        Returns:
            bool: True=走流式链路
        """
        if chat_type not in ("custom_llm", "fastrag"):
            return False
        # 流式开关 per-channel（fastrag 独立键=2026-10-29 用户裁决）
        if self.my_handle.config.get(chat_type, "stream_reply") is False:
            return False
        if (self.my_handle.config.get("translate", "enable")
                and self.my_handle.config.get("translate", "trans_type") in ("回复", "弹幕+回复")):
            return False
        if self.my_handle.config.get("reply_template", "enable"):
            return False
        if self.my_handle.config.get("key_mapping", "type") in ("回复", "弹幕+回复"):
            return False
        return True

    def llm_stream_reply(self, chat_type, data_json, build_message):
        """流式 LLM 回复→逐句 TTS 合成（① 2026-10-27 主链延迟优化）。

        增量拉取 LLM 输出按句切分：每句过违禁过滤后立即交 build_message(content)
        构建消息并 audio_synthesis_handle 合成——首句音频延迟从「全文生成完」
        缩短为「首句生成完」。熔断与 llm_handle 同源（per-channel breaker）。
        违禁语义差异（登记）：全文链路任一违禁词丢整段，本链路仅丢违禁句
        （更细粒度，其余句子照常）。

        Args:
            chat_type (str): 通道名（gate 已保证为白名单内声明流式能力的通道）
            data_json (dict): LLM 输入数据
            build_message (Callable[[str], dict]): 单句消息构建器（调用方闭包，
                封装 assistant_route 路由差异——comment/talk 两链复用）

        Returns:
            str | None: 已播句拼接全文（含流式中断的部分保留）；None=不可流式/
                熔断开路/流式失败零产出/空输出（调用方回退 llm_handle 全文链路）
        """
        model = self.my_handle.__dict__.get(chat_type)
        if model is None:
            # 2026-11-17 热切机制批次：chat_type 运行中切换生效（与 llm_handle 同源
            # 惰性解析——config_load 已注册全部通道）
            model = GPT_MODEL.get(chat_type)
            if model is not None:
                self.my_handle.__dict__[chat_type] = model
        if model is None or not hasattr(model, "stream_resp_sync"):
            return None
        breaker = self._get_breaker(chat_type)
        if not breaker.allow_request():
            # 熔断开路：交回调用方走 llm_handle 托底链（其内置同源熔断检查+托底）
            return None
        spoken = []
        try:
            for sentence in split_stream_sentences(model.stream_resp_sync(data_json)):
                sentence = self.my_handle.prohibitions_handle(sentence)
                if sentence is None:
                    logger.info(f"[流式回复] 违禁句丢弃：{sentence!r}")
                    continue
                spoken.append(sentence)
                self.my_handle.audio_synthesis_handle(build_message(sentence))
            if not spoken:
                # 空流按通道失败（对齐 llm_handle 返回空语义）——托底在调用方全文链路
                breaker.record_failure()
                return None
            breaker.record_success()
            return "".join(spoken)
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"LLM 流式回复失败（已播 {len(spoken)} 句，部分保留）：{e}")
            try:
                breaker.record_failure()
            except Exception:
                pass
            if spoken:
                return "".join(spoken)
            alarm_notifier.alarm_error(
                alarm_notifier.MODULE_LLM,
                f"LLM 流式回复失败（通道 {chat_type}）：{type(e).__name__}: {e}",
                fix_hint="检查 LLM 服务/密钥/网络；流式不可用将自动回退全文链路")
            return None
    
    def split_by_chinese_punctuation(self, text):
        """
        按中文标点分割文本
        
        Args:
            text (str): 文本
            
        Returns:
            list: 分割后的文本列表
        """
        import re
        # 按中文标点分割
        result = re.split(r'([。！？；])', text)
        # 合并标点到前面的句子
        merged = []
        for i in range(0, len(result) - 1, 2):
            if i + 1 < len(result):
                merged.append(result[i] + result[i + 1])
        if len(result) % 2 == 1:
            merged.append(result[-1])
        return merged
    
    def talk_handle(self, data):
        """
        聊天处理（语音输入）
        
        Args:
            data (dict): 包含用户名,弹幕内容
            
        Returns:
            dict: 传递给音频合成的JSON数据
        """
        try:
            username = data["username"]
            content = data["content"]

            # 黑名单拦截（T7 接线：丢弃黑名单用户的一切信息，置于写库前）
            if self.my_handle.blacklist_handle(data):
                return

            # 输出当前用户发送的弹幕消息
            logger.debug(f"[{username}]: {content}")

            """
            用户名也得过滤一下，防止炸弹人
            """
            # 用户名以及弹幕违禁判断（UC-2 写库/过滤顺序：过滤上移至写库前——
            # /autoplan 2026-10-22 流程图批次终门 uc2a，2026-10-23 TODOS 批次双链同改）
            username = self.my_handle.prohibitions_handle(username)
            if username is None:
                return

            content = self.my_handle.prohibitions_handle(content)
            if content is None:
                return

            # 弹幕格式检查和特殊字符替换和指定语言过滤
            content = self.my_handle.comment_check_and_replace(content)
            if content is None:
                return

            # 弹幕翻译（2026-10-31 翻译审查批次：comment/talk 双链共用语义——
            # trans_type=弹幕/弹幕+回复 时外语弹幕翻译为回复语言再处理，
            # 位于语言过滤前，译文自然放行 lang_filter）
            if self.my_handle.config.get("translate", "enable") and (self.my_handle.config.get("translate", "trans_type") == "弹幕" or \
                self.my_handle.config.get("translate", "trans_type") == "弹幕+回复"):
                content = self.my_handle.my_translate.trans_comment(content)

            # 回复语言过滤（G3，基础功能 2026-10-22：need_lang≠none 时检测弹幕语言）
            if not self.my_handle.lang_filter_pass(content):
                return

            # 判断字符串是否全为标点符号，是的话就过滤
            if self.my_handle.common.is_punctuation_string(content):
                logger.debug(f"用户:{username}]，发送纯符号的弹幕，已过滤")
                return

            # 聊天记录（2026-10-25 重构：talk.show_chat_log 开关退役，固定记录）
            # 本链=语音对话（talk），输入侧发送 type 字面「语音对话」，chat_source
            # 透传（webui /callback 白名单：voice/chatbox/comment 进聊天记录）
            if "ori_username" not in data:
                data["ori_username"] = data["username"]
            if "ori_content" not in data:
                data["ori_content"] = data["content"]
            if "user_face" not in data:
                data["user_face"] = 'https://robohash.org/ui'
            return_webui_json = {
                "type": "llm",
                "data": {
                    "type": "语音对话",
                    "chat_source": data.get("chat_source", "voice"),
                    "username": data["ori_username"],
                    "user_face": data["user_face"],
                    "content_type": "question",
                    "content": data["ori_content"],
                    "timestamp": self.my_handle.common.get_bj_time(0)
                }
            }
            webui_ip = "127.0.0.1" if self.my_handle.config.get("webui", "ip") == "0.0.0.0" else self.my_handle.config.get("webui", "ip")
            tmp_json = self.my_handle.common.send_request(f'http://{webui_ip}:{self.my_handle.config.get("webui", "port")}/callback', "POST", return_webui_json, timeout=10)


            # 记录数据库（窄 try 隔离：DB 异常仅丢日志，不中断回复链——T4/ENG H-1，
            # 此前 datetime NameError 被外层 try 吞掉导致其后整条回复链静默跳过）
            # UC-2 写库/过滤顺序：过滤已上移（违禁弹幕不入库，写库内容=过滤后弹幕）
            if self.my_handle.config.get("database", "comment_enable"):
                try:
                    insert_data_sql = '''
                    INSERT INTO danmu (username, content, ts) VALUES (?, ?, ?)
                    '''
                    self.my_handle.db.execute(insert_data_sql, (username, content, datetime.now()))
                except Exception as db_e:
                    logger.error(f"弹幕日志写库失败（不影响回复链）：{db_e}")

            # ===== 关键词识别中枢（2026-10-25 核心架构调整，flowchartTD Capture→Keyword）=====
            # 语音源经过滤后单次识别全部功能的关键词命中，后续各模块凭结果分发、
            # 零重复匹配（原实现与弹幕链各自独立扫描同一套词表）。talk 源功能集
            # （2026-10-27 对齐流程图终版 v2.5）：积分签到/查询、按键映射弹幕型、
            # 本地问答、点歌意图、动作编排（Capture→Keyword→Compile 统一识别语义；
            # 复读保持不开——语音链复读自身无意义，需开时改 KeywordHub._TEXT_FEATURES）。
            # 审查修复（发布批次）：回写过滤后文本（同 comment 链，原文留存 ori_content）
            if "ori_content" not in data:
                data["ori_content"] = data["content"]
            data["content"] = content
            rec = self.my_handle.keyword_recognize(data, "talk")

            # 0、积分机制运转（2026-11-19 积分记录前移批次：语音签到记分已在消息
            # 入口（talk 直通分发前）异步完成并挂 IntegralScoreContext——此处消费
            # ctx：等写库落定 → broadcast 开播报 → 终结判定（计分成功或限频拦截=
            # 积分链消费 return；写库失败/积分手关=未消费照旧走 LLM 链）。查询链
            # （crud）不涉及记分，保持原 integral_handle 同步回复不动。
            if rec.integral_sign and self.my_handle.feature_handler.integral_sign_consume(data):
                return
            if rec.integral_query and self.my_handle.integral_handle("crud", data, hub_result=rec):
                return

            # 判断按键映射触发类型（弹幕型：中枢已匹配命中组直接分派；type 显式门卫
            # 与原实现等价——中枢侧 ktype 路由为第一道闸，此处保留链侧显式闸）
            if self.my_handle.config.get("key_mapping", "type") == "弹幕" or self.my_handle.config.get("key_mapping", "type") == "弹幕+回复":
                if self.my_handle.key_mapping_handle("弹幕", data, hub_result=rec):
                    return

            # 1、本地问答库匹配（spec C1：前置抢答仅 chat_type=local_qa 时生效——
            # 中枢已判定命中；chat_type≠local_qa 或未启用时 rec.local_qa_answer 恒空，
            # custom_llm/fastrag 模式词库改由 llm_handle 内托底调用）
            if rec.local_qa_answer and self.my_handle.local_qa_handle(data, hub_result=rec):
                return

            # 2、点歌模式（中枢已判定意图：None=未触发静默交回语音链）
            if self.my_handle.choose_song_handle(data, hub_result=rec):
                return

            # 5、LLM处理
            chat_type = self.my_handle.config.get("chat_type")
            if chat_type in self.my_handle.chat_type_list:
                # 构建数据（prompt 走共享构建器：弹幕模板→语言指令，ENG E-1）
                data_json = {
                    "username": username,
                    "content": content,
                    "prompt": self.my_handle.build_llm_input(username, content),
                    "ori_username": data.get("ori_username", username),
                    "ori_content": data.get("ori_content", content)
                }

                # LLM 在途供给登记（2026-11-27 二期·残留收口）：chatbox/voice
                # 无 reply_link——一期 S1 在飞窗口不覆盖本链路（消息被合成
                # 取件后至回复入队前 message_queue 不可见，文案可趁隙）。
                # 窗口=LLM 调用起止，键自动生成（不参与念白配对语义）
                _llm_key = self.my_handle.mark_llm_inflight()

                # ① 流式回复链路（2026-10-27，与 comment 链同构）：保守门通过时
                # 增量分句合成；返回 None 自动回退下方全文链路
                if self.stream_reply_gate(chat_type):
                    def _build_stream_message(_c, _u=username):
                        from .assistant_router import assistant_route as _ar, assistant_copy_message as _acm
                        if _ar(self.my_handle.config, "llm_reply", "voice"):
                            # voice 源经 ROUTE_TABLE 恒不路由（uc2a）——本分支现
                            # 实不可达；origin_type="talk" 为语义归位（若未来放开
                            # voice 改判，保留原产线 talk 权重，2026-11-19 助播权重保留批次归类）
                            return _acm(self.my_handle.config, _c, username=_u,
                                        producer_type="llm_reply", source="voice",
                                        hit_layer="llm", origin_type="talk")
                        return {
                            "type": "talk",
                            # talk_stream 标记（D-22）：流式回复分句豁免连续对话
                            # 待播舍弃——同一次回复的分句必须完整排队
                            "talk_stream": True,
                            "tts_type": self.my_handle.config.get("audio_synthesis_type"),
                            "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
                            "config": self.my_handle.config.get("filter"),
                            "username": _u,
                            "content": _c
                        }
                    _streamed = self.llm_stream_reply(chat_type, data_json, _build_stream_message)
                    if _streamed is not None:
                        logger.info(f"[AI回复{username}]：{_streamed}")
                        self.my_handle.webui_show_chat_log_callback(
                            "语音对话", dict(data, chat_source=data.get("chat_source", "voice")),
                            _streamed, content_type="answer")
                        # 流式分句已在生成期间入队（队列扫描可见供给）——
                        # 登记使命完成，解除（2026-11-27 二期）
                        self.my_handle.clear_llm_inflight(_llm_key)
                        return None

                # LLM处理（失败→托底→熔断在 llm_handle 单点实现）
                resp_content = self.llm_handle(chat_type, data_json)

                if resp_content:
                    logger.info(f"[AI回复{username}]：{resp_content}")
                else:
                    resp_content = ""
                # LLM 在途解除（2026-11-27 二期）：全文/托底产出即将入队，
                # 登记使命完成（异常路径由 120s TTL 兜底）
                self.my_handle.clear_llm_inflight(_llm_key)
            elif chat_type == "game":
                # 游戏控制实现已随拆分移除（GameControl 不在现行代码）——明示不可用而非
                # None.parse_keys AttributeError（T4）
                if self.my_handle.config.get("game", "enable"):
                    logger.warning("chat_type=game 已启用但游戏控制实现不存在（GameControl 已移除），忽略本次按键模拟请求")
                return
            elif chat_type == "none":
                return
            else:
                resp_content = content

            # 空数据结束
            if resp_content == "" or resp_content is None:
                return

            """
            双重过滤，为您保驾护航
            """
            resp_content = resp_content.strip()

            resp_content = resp_content.replace('\n', '。')
            
            # LLM回复的内容进行违禁判断
            # S4 合规核查（D-20 矩阵登记点）：LLM 回复（含 RAG/知识库内容
            # 进 LLM 后的回复）在 TTS 合成（下方 audio_synthesis_handle）前
            # 经过此处 prohibitions_handle 违禁词过滤（丢弃式）——回复侧
            # 过滤已有实现，本批仅标注位置，不另加过滤链。
            resp_content = self.my_handle.prohibitions_handle(resp_content)
            if resp_content is None:
                return

            # logger.info("resp_content=" + resp_content)

            # 回复内容是否进行翻译（④ 2026-10-27：目标语言一致跳过 API 往返，
            # comment/talk 双链共用 trans_reply 单点）
            if self.my_handle.config.get("translate", "enable") and (self.my_handle.config.get("translate", "trans_type") == "回复" or \
                self.my_handle.config.get("translate", "trans_type") == "弹幕+回复"):
                resp_content = self.my_handle.my_translate.trans_reply(resp_content)

            # 回复模板应用（G6，基础功能 2026-10-22：违禁→翻译→模板→TTS，
            # ENG Section 4 顺序裁决——模板 {data} 吃翻译后文本；写日志环节已随
            # 日志功能全链退役移除，2026-10-22）
            resp_content = self.my_handle.apply_reply_template(resp_content, username)

            # 判断按键映射触发类型
            if self.my_handle.config.get("key_mapping", "type") == "回复" or self.my_handle.config.get("key_mapping", "type") == "弹幕+回复":
                # 替换内容
                data["content"] = resp_content
                # 按键映射 触发后不执行后面的其他功能
                if self.my_handle.key_mapping_handle("回复", data):
                    pass

            # 音频合成时需要用到的重要数据
            message = {
                "type": "talk",
                "tts_type": self.my_handle.config.get("audio_synthesis_type"),
                "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
                "config": self.my_handle.config.get("filter"),
                "username": username,
                "content": resp_content
            }

            self.my_handle.audio_synthesis_handle(message)

            # 聊天记录（2026-10-25）：语音对话的回复侧 answer（开关已退役，固定记录）
            self.my_handle.webui_show_chat_log_callback(
                "语音对话", dict(data, chat_source=data.get("chat_source", "voice")),
                resp_content, content_type="answer")

            return message
        except Exception as e:
            logger.error(traceback.format_exc())
            return None