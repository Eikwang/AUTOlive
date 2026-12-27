# -*- coding: UTF-8 -*-
"""
事件处理器模块

处理各种事件
"""

import os
import random
import time
import traceback
from collections import deque
from ..error_handler import handle_error, safe_execute
from ..base import logger


class EventHandler:
    """事件处理器"""

    def __init__(self, my_handle):
        """
        初始化事件处理器

        Args:
            my_handle: My_handle 实例
        """
        self.my_handle = my_handle
        # 即时答谢滑动窗口（ENG E-2 限流：每分钟上限，超限转周期缓存或丢弃）
        self._instant_thanks_window = deque()
        # 顺序文案游标（thanks.<type>_random=false 时按顺序取用）
        self._copy_cursors = {"gift": 0, "entrance": 0, "follow": 0}
    
    # ---------------- 答谢生产端（T6 恢复：消费端 timer_handler.py:102-202 在位） ----------------

    def _thanks_username(self, raw_username: str) -> str:
        """答谢用用户名清洗：星号合并 + 特殊字符剔除 + 回复语言白名单 + 截断
        （保留 backup 旧逻辑核心步；2026-11-13 补语言白名单过滤步）。

        2026-11-13 GSV 空段崩批：原黑名单制清洗（显式字符清单）放行装饰符号
        ——实证：用户名"冲冲冲冲冲･･"（U+FF65 半角片假名中点不在清单）随答谢
        文案进 GSV 被分语器判独立 ja 段、清洗剥光成空段（torch.cat 空列表崩，
        fork 源码守卫已兜底）。此处补一步与弹幕链同原语的语言白名单过滤
        （_filter_lang_chars + reply_keep_languages，11-12 过滤优化批次原语，
        保留集由通用配置 need_lang 决定）；白名单全剥为空时回退原清洗结果
        （用户名不可为空，合成不崩由 fork 守卫保证，念播含符号可接受）。
        """
        common = self.my_handle.common
        username = common.merge_consecutive_asterisks(str(raw_username))
        username = common.replace_special_characters(username, "！!@#￥$%^&*_-+/——=()（）【】}|{:;<>~`\\")
        filtered = common._filter_lang_chars(
            username,
            common.reply_keep_languages(self.my_handle.config.get("need_lang")))
        if filtered.strip():
            username = filtered
        try:
            max_len = int(self.my_handle.config.get("thanks", "username_max_len"))
            if max_len > 0:
                username = username[:max_len]
        except (TypeError, ValueError):
            pass
        # 用户名数字转文字（2026-11-14 助播听感修复）：答谢文案在 _thanks_generate
        # 把 username 变量替换进 content——合成侧关口只转 message["username"]
        # （助播消息该键是助播名，转不到 content 内嵌的数字），"9527" 被念成
        # "九千五百二十七"。与弹幕链同开关（filter.username_convert_digits_
        # to_chinese）、幂等，主播/助播/编排答谢三路同修。
        try:
            if self.my_handle.config.get("filter", "username_convert_digits_to_chinese"):
                username = common.convert_digits_to_chinese(username) or username
        except Exception:
            pass
        return username

    def _thanks_copy(self, type2: str) -> str:
        """按随机/顺序取答谢文案（thanks.<type2>_copy + <type2>_random）。"""
        copy_list = self.my_handle.config.get("thanks", f"{type2}_copy") or []
        # UI-16 二轮验收：str/list 双形态兼容（G7 先例）——存量 config 为 str 时
        # random.choice/索引按字符迭代（播报单字符），先按行拆成列表
        if isinstance(copy_list, str):
            copy_list = [line for line in copy_list.split("\n") if line.strip()]
        if not copy_list:
            return ""
        if self.my_handle.config.get("thanks", f"{type2}_random"):
            return random.choice(copy_list)
        idx = self._copy_cursors.get(type2, 0) % len(copy_list)
        self._copy_cursors[type2] = (idx + 1) % len(copy_list)
        return copy_list[idx]

    def _thanks_dispatch(self, type2: str, message: dict, username: str):
        """答谢即时分发 + 每分钟限流（ENG E-2）。

        周期触发已退役（2026-10-31 答谢审查批次：系统已有限入/去重/优先级
        队列，缓冲定时回放删除）——答谢消息直通合成，答谢风暴由限流兜底：
        超限时丢弃本条并告警——答谢是可丢弃的锦上添花，不能在答谢风暴中
        压垮播放队列（百连入场场景）。
        """
        now = time.time()
        bucket = self._instant_thanks_window
        bucket.append(now)
        while bucket and now - bucket[0] > 60:
            bucket.popleft()
        try:
            limit = int(self.my_handle.config.get("thanks", "rate_limit_per_min") or 10)
        except (TypeError, ValueError):
            limit = 10
        if len(bucket) > limit:
            logger.warning(f"答谢即时通道超每分钟 {limit} 条上限，丢弃本条：type={type2} user={username}（E-2 限流）")
            return
        self.my_handle.audio_synthesis_handle(message)

    def _thanks_generate(self, type2: str, data: dict, variables: dict,
                         extra_fields: dict = None):
        """通用答谢文案生成与分发。开关 thanks.<type2>_enable，返回 message 或 None。

        extra_fields（O6/O7，2026-10-28 消费批次）：动作编排注入的附加键
        （choreo_step_id 实例序号 / priority_override 插队权重），在即时与周期
        双通道分发前合并进 message，随合成链透传到播放条目——编排完成回调
        精确匹配与音轨插队的数据源。即时通道直传同一 dict；周期通道缓存回放
        的 message 已含附加键（同键覆盖，幂等）。
        """
        try:
            if not self.my_handle.config.get("thanks", f"{type2}_enable"):
                return None
            resp_content = self._thanks_copy(type2)
            if not resp_content:
                logger.warning(f"thanks.{type2}_copy 为空但开关已启用，跳过答谢")
                return None
            username = self._thanks_username(data.get("username", ""))
            variables["username"] = username
            resp_content = self.my_handle.common.brackets_text_randomize(resp_content)
            resp_content = self.my_handle.common.dynamic_variable_replacement(resp_content, variables)

            # 答谢助播路由（十生产端接线之答谢三件 gift/entrance/follow）：勾选对应
            # 类型→助播消息（即时与周期双通道一并覆盖——消息 type 在生成时定死，
            # 周期缓存回放的即助播消息）；未勾选维持原路。
            from .assistant_router import assistant_route, assistant_copy_message
            _routed_assistant = assistant_route(self.my_handle.config, type2)
            if _routed_assistant:
                message = assistant_copy_message(
                    self.my_handle.config, resp_content,
                    username=username, producer_type=type2, hit_layer="direct",
                    # 答谢非 KB 产线：改判助播保留原产线权重（gift/entrance/follow
                    # 各自映射值，2026-11-19 助播权重保留批次）
                    origin_type=type2)
            else:
                message = {
                    "type": type2,
                    "tts_type": self.my_handle.config.get("audio_synthesis_type"),
                    "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
                    "config": self.my_handle.config.get("filter"),
                    "username": username,
                    "content": resp_content,
                }
            if isinstance(extra_fields, dict) and extra_fields:
                # 缺口④(a)（2026-12-27 用户批准处置方案）：助播路由答谢条目
                # 排除出 bind 盖章面——本地外放条目不再驱动画面/口型（bind
                # 开始事件不发起，消除口型空转）；choreo_link 不随助播消息
                # 透传，编排触发回归引擎时序出队重放（既有语义）。C3 preempt
                # 令牌保留（音频随画面取消与路由无关）。④(b)（音频改走数字人
                # 通道）经用户裁决不做。
                if _routed_assistant and extra_fields.get("choreo_link"):
                    logger.info(
                        f"[bind] 助播路由答谢剥离 choreo_link（残余缺口④a，"
                        f"本地外放不驱动画面）：type={type2} "
                        f"link={extra_fields['choreo_link']}")
                    extra_fields = {k: v for k, v in extra_fields.items()
                                    if k != "choreo_link"}
                message.update(extra_fields)
            self._thanks_dispatch(type2, message, username)
            return message
        except Exception as e:
            logger.error(f"答谢文案生成失败（{type2}，不中断主流程）：{e}")
            return None

    # _integral_gate_suppress 已移除（2026-11-19 积分记录前移批次）：答谢抑制
    # 判定收敛为挂载点播报返回值——积分记分已在消息入口（限入/去重/遗忘窗口之前）
    # 异步完成并挂 IntegralScoreContext，gift/entrance/follow 链经
    # feature_handler.integral_announce_if_scored(data, module) 消费 ctx：
    # ctx 存在且记分成功 → 按 broadcast 开关播报（播报发生=抑制答谢，积分播报
    # 优先）；未记分/未播报（积分手关/模块关/限频拦截/写库失败/广播关）→ 答谢照旧。
    # 原「enable 三检查 + integral_broadcast_fired() 标志」语义由 ctx 存在性与
    # 播报返回值等价承载（ctx 仅在积分与模块 enable 全开且写库成功时挂播报上下文）。

    def gift_handle(self, data):
        """
        礼物处理

        Args:
            data (dict): 数据
        """
        try:
            username = data["username"]
            gift_name = data["gift_name"]
            # 弹幕链路（danmaku_consumer）礼物载荷键为 num（webui 侧为 gift_num），
            # 兼容取值避免 KeyError 使礼物积分计分与礼物表记录双双失效
            gift_num = data.get("gift_num", data.get("num", 1))
            total_price = data.get("total_price", 0)

            logger.info(f"[{username}]送出了 {gift_num} 个 {gift_name}")

            # 0、积分播报挂载（2026-11-19 积分记录前移批次）：积分记分已在消息入口
            # （限入/去重/遗忘窗口之前）异步完成——此处消费 ctx 播报（防重：不再
            # 重复记分）。broadcast 开且记分成功 → 播报积分获得文案（档位文案优先/
            # 内置默认文案兜底——2026-11-19 播报文案收敛批次）+ 答谢抑制（积分播报优先）；未记分/未播报（广播关/
            # 限频/写库失败/积分手关）→ 答谢照旧、零积分播报。挂载异常不中断礼物主流程。
            _integral_announced = False
            try:
                _integral_announced = self.my_handle.feature_handler.integral_announce_if_scored(data, "gift")
            except Exception:
                logger.error(traceback.format_exc())
                logger.error("[积分播报] 礼物挂载点播报异常（答谢照旧，不影响主流程）")

            # 记录数据库
            if self.my_handle.config.get("database", "gift_enable"):
                from datetime import datetime
                insert_data_sql = '''
                INSERT INTO gift (username, gift_name, gift_num, unit_price, total_price, ts) VALUES (?, ?, ?, ?, ?, ?)
                '''
                self.my_handle.db.execute(insert_data_sql, (username, gift_name, gift_num, data.get("unit_price", 0), total_price, datetime.now()))

            # 1、礼物答谢（T6 恢复：最低价格门槛 + 变量替换，即时/周期双通道 + E-2 限流）
            # 动作编排订阅点（/autoplan 2026-10-21 批次）：在答谢门槛之前——接管判定
            # 先于答谢生成；接管=true 跳过 _thanks_generate（短路在通道分流前，周期+
            # 即时双通道一并覆盖）。编排 tts 音轨经注入引用复用原生 _thanks_generate，
            # E-2 限流窗口共享不绕过（义务 CS-1/WP-3/WP-4）。
            # ===== 关键词识别中枢（2026-10-25 核心架构调整，flowchartTD Keyword 节点）=====
            # 礼物源单次识别：按键映射礼物组 + 礼物点歌映射 + 编排接管判定，
            # 产出 rec 分发消费（原实现编排 on_gift 与点歌映射各自独立匹配）。
            rec = self.my_handle.keyword_recognize(data, "gift")

            if rec.choreo_takeover:
                logger.info(f"[{username}] 礼物 {gift_name} 由动作编排接管（画面序列含 tts 答谢）")
            # 按键映射礼物触发（2026-10-25 中枢接线：原生产链缺失——key_mapping_handle
            # 礼物分支仅有测试直调，现中枢命中组直接分派执行；降级未执行不影响答谢）
            if rec.keymap_gift_groups:
                try:
                    self.my_handle.key_mapping_handle("礼物", data, hub_result=rec)
                except Exception as _km_err:
                    logger.warning(f"按键映射礼物触发异常（降级忽略）：{_km_err}")
            # 点歌触发（/autoplan 2026-10-23 批次 R2/R5）：编排之后、答谢之前——
            # 命中=点歌播报+播放（答谢照旧在下方走），未命中=仅答谢（语义不变）。
            # 异常已在 choose_song_gift_trigger 内降级，不中断礼物主流程。
            if rec.gift_song:
                try:
                    self.my_handle.choose_song_gift_trigger(data, hub_result=rec)
                except Exception as _song_err:
                    logger.warning(f"礼物点歌触发异常（降级仅答谢）：{_song_err}")
            try:
                lowest_price = float(self.my_handle.config.get("thanks", "lowest_price") or 0)
            except (TypeError, ValueError):
                lowest_price = 0
            if not rec.choreo_takeover and float(total_price or 0) >= lowest_price \
                    and not _integral_announced:
                # C3 令牌透传（2026-11-27「音频随画面取消」裁决）：编排无缝门
                # 登记延迟抢占时向载荷盖章 choreo_preempt_token——答谢条目携带
                # 令牌入队，请求被覆盖/执行/失效后由播放侧出队门丢弃（P1-7
                # 「有声音无画面」错配消除）。无令牌=零附加（既有语义零变化）。
                # bind 锚透传（2026-12-26 队列协同批次）：编排触发盖章的
                # choreo_link 随答谢条目入队（消息出队开始事件/恒定替换取消
                # 事件的对账键）。无键=零附加（既有语义零变化）。
                _tok = data.get("choreo_preempt_token")
                _blink = data.get("choreo_link")
                _extra = {}
                if _tok:
                    _extra["choreo_preempt_token"] = _tok
                if _blink:
                    _extra["choreo_link"] = _blink
                self._thanks_generate("gift", data, {
                    "gift_name": gift_name,
                    "gift_num": gift_num,
                    "unit_price": data.get("unit_price", 0),
                    "total_price": total_price,
                }, extra_fields=(_extra or None))
        except Exception as e:
            handle_error(e, {'module': 'handler', 'function': 'unknown'})
            logger.error(f"礼物处理失败：{e}")

    def entrance_handle(self, data):
        """
        入场处理

        Args:
            data (dict): 数据
        """
        try:
            username = data["username"]

            logger.info(f"[{username}]进入了直播间")

            # 动作编排订阅（T4，2026-11-01 批次：设计文档案例二答谢三类型）：
            # 入场触发编排画面——权重=系统优先级/打断模式=规则配置（2026-11-06
            # 三强制拆除）；编排拒绝/未启用不影响入场主流程（正交，异常全兜底）。
            try:
                from utils.orchestration import get_choreographer
                _choreo = get_choreographer()
                if _choreo is not None:
                    _choreo.on_entrance(data)
            except Exception as _choreo_err:
                logger.debug(f"入场编排触发异常（忽略）：{_choreo_err}")

            # 0、积分播报挂载（2026-11-19 积分记录前移批次）：记分已在消息入口
            # （限入前）异步完成——此处消费 ctx 播报（防重：不再重复记分），
            # 播报实际发生时抑制欢迎语（积分播报优先），未发生则答谢照旧
            _integral_announced = False
            try:
                _integral_announced = self.my_handle.feature_handler.integral_announce_if_scored(data, "entrance")
            except Exception:
                logger.error(traceback.format_exc())
                logger.error("[积分播报] 入场挂载点播报异常（答谢照旧，不影响主流程）")

            # 记录数据库
            if self.my_handle.config.get("database", "entrance_enable"):
                from datetime import datetime
                insert_data_sql = '''
                INSERT INTO entrance (username, ts) VALUES (?, ?)
                '''
                self.my_handle.db.execute(insert_data_sql, (username, datetime.now()))

            # 1、入场答谢（T6 恢复：即时/周期双通道 + E-2 限流；2026-11-19 积分播报
            # 门控批次：积分播报实际发生时抑制欢迎语——积分播报优先，未发生则答谢照旧）
            if not _integral_announced:
                # bind 锚透传（2026-12-26 队列协同批次）：编排触发盖章的
                # choreo_link 随答谢条目入队（消息出队开始事件/恒定替换取消
                # 事件的对账键）。无键=零附加（既有语义零变化）。
                _blink = data.get("choreo_link")
                self._thanks_generate(
                    "entrance", data, {},
                    extra_fields=({"choreo_link": _blink} if _blink else None))
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"入场处理失败：{e}")

    def follow_handle(self, data):
        """
        关注处理

        Args:
            data (dict): 数据
        """
        try:
            username = data["username"]

            logger.info(f"[{username}]关注了直播间")

            # 动作编排订阅（T4：关注触发编排画面，语义同入场——权重/打断模式按配置，2026-11-06 三强制拆除）
            try:
                from utils.orchestration import get_choreographer
                _choreo = get_choreographer()
                if _choreo is not None:
                    _choreo.on_follow(data)
            except Exception as _choreo_err:
                logger.debug(f"关注编排触发异常（忽略）：{_choreo_err}")

            # 0、积分播报挂载（2026-11-19 积分记录前移批次）：记分已在消息入口
            # （限入前）异步完成——此处消费 ctx 播报（防重：不再重复记分），
            # 播报实际发生时抑制关注答谢（积分播报优先），未发生则答谢照旧
            _integral_announced = False
            try:
                _integral_announced = self.my_handle.feature_handler.integral_announce_if_scored(data, "follow")
            except Exception:
                logger.error(traceback.format_exc())
                logger.error("[积分播报] 关注挂载点播报异常（答谢照旧，不影响主流程）")

            # 1、关注答谢（T6 恢复：即时/周期双通道 + E-2 限流；2026-11-19 积分播报
            # 门控批次：积分播报实际发生时抑制关注答谢——积分播报优先，未发生则答谢照旧）
            if not _integral_announced:
                # bind 锚透传（2026-12-26 队列协同批次）：语义同入场（对账键）
                _blink = data.get("choreo_link")
                self._thanks_generate(
                    "follow", data, {},
                    extra_fields=({"choreo_link": _blink} if _blink else None))
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"关注处理失败：{e}")

    def like_handle(self, data):
        """
        点赞处理（2026-10-24 审查批次：仅计数不播报）

        经 like 遗忘定时器限流后到达；不生成语音、不走 LLM。
        数据经 data_analysis 的点赞趋势观察由日志承载（无 like 表，不入库）。

        Args:
            data (dict): 数据（platform/username/count/content）
        """
        try:
            logger.info(f"[{data.get('username', '有人')}]点赞了直播 x{data.get('count', 1)}")
        except Exception as e:
            logger.error(f"点赞处理失败：{e}")

    def room_stats_handle(self, data):
        """
        房间信息处理（2026-10-24 审查批次：更新内部人气数据，不播报）

        经 room_stats 遗忘定时器限流后到达；更新 my_global.last_liveroom_data
        供定时任务变量替换（{user_num} 等）等内部消费。不写库、不合成音频。

        Args:
            data (dict): 数据（platform/room_id/stats——stats 为去掉 type 的统计键值）
        """
        try:
            from utils import my_global
            stats = data.get("stats") or {}
            snapshot = dict(stats) if isinstance(stats, dict) else {}
            snapshot.setdefault("platform", data.get("platform", ""))
            my_global.last_liveroom_data = snapshot
            logger.debug(f"[房间信息] {snapshot}")
        except Exception as e:
            logger.error(f"房间信息处理失败：{e}")

    def schedule_handle(self, data):
        """
        定时任务处理
        
        Args:
            data (dict): 数据
        """
        try:
            username = data.get("username", "系统")
            content = data.get("content", "")

            logger.info(f"[定时任务] {content}")

            # 关键词识别中枢（2026-10-25 核心架构调整，flowchartTD Timed→Keyword→Queue）：
            # 入队前统一识别（编排关键词订阅，中枢内部全兜底）
            self.my_handle.keyword_recognize(data, "schedule")

            # 定时任务助播路由（十生产端接线之定时任务）：勾选 schedule→助播消息
            from .assistant_router import assistant_route, assistant_copy_message
            if assistant_route(self.my_handle.config, "schedule"):
                message = assistant_copy_message(
                    self.my_handle.config, content,
                    username=username, producer_type="schedule", hit_layer="direct",
                    # 定时任务非 KB 产线：改判助播保留原产线权重（2026-11-19 助播权重保留批次）
                    origin_type="schedule")
            else:
                # 构建消息
                message = {
                    "type": "schedule",
                    "tts_type": self.my_handle.config.get("audio_synthesis_type"),
                    "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
                    "config": self.my_handle.config.get("filter"),
                    "username": username,
                    "content": content
                }

            # 音频合成
            self.my_handle.audio_synthesis_handle(message)
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"定时任务处理失败：{e}")
    
    def idle_time_task_handle(self, data):
        """
        闲时任务处理
        
        Args:
            data (dict): 数据
        """
        try:
            username = data.get("username", "系统")
            content = data.get("content", "")
            type = data.get("type", "text")

            logger.info(f"[闲时任务] {content}")

            # 「关键词|文案」格式化条目（2026-12-22 批次，与动态文案 T3 同消费
            # 语义）：关键词优先直投编排（on_dynamic_text，触发匹配用关键词、
            # 完成对齐用文案全文），**仅 no_match** 回退整段文案（d4 内容匹配
            # 规则兼容）；关键词命中但 main 未完成/无缝保护（in_progress/
            # preempt_pending）不回退——整段文案含其它关键词，回退会重新引入
            # 多关键词误触发（log 实证 2026-12-22 10:27:02：关键词命中 new_rule
            # in_progress 后回退误匹配「测试一」登记抢占）。不进关键词识别
            # 中枢——文案内其它关键词不识别。正交声明：no_match/未启用/异常
            # 只影响画面，文案照常入播放链。
            # 未格式化条目（无竖线，不携带 choreo_keyword）=向下兼容：整条文案
            # 照旧进关键词识别中枢（idle_time_task 源，识别即触发编排）。
            choreo_keyword = str(data.get("choreo_keyword") or "")
            if choreo_keyword:
                try:
                    from utils.orchestration import get_choreographer
                    _choreo = get_choreographer()
                    if _choreo is not None:
                        _accepted, _reason = _choreo.on_dynamic_text_reason(
                            choreo_keyword,
                            completion_text=content)
                        if not _accepted and _reason == "no_match":
                            _accepted, _reason = _choreo.on_dynamic_text_reason(
                                content,
                                completion_text=content)
                        if _accepted:
                            logger.info(f"[闲时任务] 已触发动作编排（关键词={choreo_keyword}）")
                        else:
                            logger.debug(f"[闲时任务] 未触发编排（reason={_reason}）")
                    else:
                        logger.debug("[闲时任务] 编排器未装配（跳过画面触发）")
                except Exception as _choreo_err:
                    logger.debug(f"[闲时任务] 编排触发异常（忽略，文案照常播放）：{_choreo_err}")
            else:
                # 关键词识别中枢（2026-10-25 核心架构调整，flowchartTD Idle→Keyword→Queue）：
                # 入队前统一识别（编排关键词订阅，中枢内部全兜底）
                self.my_handle.keyword_recognize(data, "idle_time_task")

            if type == "text":
                # 闲时任务助播路由（十生产端接线之闲时任务 text 类；local_audio 类
                # 维持原路——走 synthesis_manager 本地音频分支）
                from .assistant_router import assistant_route, assistant_copy_message
                if assistant_route(self.my_handle.config, "idle_time_task"):
                    message = assistant_copy_message(
                        self.my_handle.config, content,
                        username=username, producer_type="idle_time_task",
                        hit_layer="direct",
                        # 闲时任务非 KB 产线：改判助播保留原产线权重（2026-11-19 助播权重保留批次）
                        origin_type="idle_time_task")
                else:
                    # 构建消息
                    message = {
                        "type": "idle_time_task",
                        "tts_type": self.my_handle.config.get("audio_synthesis_type"),
                        "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
                        "config": self.my_handle.config.get("filter"),
                        "username": username,
                        "content": content
                    }

                # 音频合成
                self.my_handle.audio_synthesis_handle(message)
            elif type == "local_audio":
                logger.info(f'[闲时任务-音频] {data["file_path"]}')
                
                message = {
                    "type": "idle_time_task",
                    "tts_type": self.my_handle.config.get("audio_synthesis_type"),
                    "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
                    "config": self.my_handle.config.get("filter"),
                    "username": username,
                    "content": content,
                    "content_type": type,
                    "file_path": os.path.abspath(data["file_path"])
                }
                
                self.my_handle.audio_synthesis_handle(message)
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"闲时任务处理失败：{e}")