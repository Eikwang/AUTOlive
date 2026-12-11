# -*- coding: UTF-8 -*-
"""
功能处理器模块

处理各种功能模块
"""

import os
import random
import threading
import time
import traceback
from collections import deque
from datetime import datetime
from typing import Any

from ..error_handler import handle_error, safe_execute
from ..base import logger


# ============ 积分链路（C1 链路补全，/autoplan 批准切片 2） ============

# 积分 UPSERT（A1）：依赖 integral 表 UNIQUE(platform, username, uid) 唯一索引
# （迁移见 utils/db.ensure_integral_unique_index，索引缺失时本语句报错）。
# 逐列累加语义：
#   integral     累加（excluded.integral = 本次行为得分）
#   view_num     累加——字段语义=计分入场次数（2026-10-31 积分审查批次起：24h 限频
#                窗口内的重复入场不计分不写库，view_num 即「总获得积分的进场次数」，
#                与 {entrance_num} 变量语义一致），入场事件传 1、其余行为传 0
#   sign_num     条件自增——签到事件传 1、其余行为传 0，即仅计分签到时 +1
#                （语义=计分签到次数，与 {sign_num} 变量一致）
#   last_sign_ts 仅签到时覆盖（excluded.sign_num > 0），其余行为保留原值；
#                非签到事件传 now 占位（存量表 last_sign_ts NOT NULL，fresh INSERT
#                不可为 None）——签到限频判定以 sign_num>0 为门卫排除占位值
#   total_price  累加（excluded.total_price = 本次礼物总价，非礼物行为传 0）
#   last_ts      每次行为覆盖
#   last_entrance_ts 仅入场时覆盖（excluded.view_num > 0），非入场事件传 None
#                （列可空）——入场限频判定以 view_num>0 为门卫
#   last_follow_ts 仅关注时覆盖（excluded.last_follow_ts IS NOT NULL），非关注事件
#                传 None（列可空）——关注限频判定直接看该列（NULL=迁移前存量/
#                从未计分，fail-open 放行；2026-11-16 积分限频批次：关注补 24h
#                滚动限频，与签到/入场同口径）
INTEGRAL_UPSERT_SQL = '''
INSERT INTO integral (platform, username, uid, integral, view_num, sign_num, last_sign_ts, total_price, last_ts, last_entrance_ts, last_follow_ts)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(platform, username, uid) DO UPDATE SET
    integral = integral + excluded.integral,
    view_num = view_num + excluded.view_num,
    sign_num = sign_num + excluded.sign_num,
    last_sign_ts = CASE WHEN excluded.sign_num > 0 THEN excluded.last_sign_ts ELSE last_sign_ts END,
    total_price = total_price + excluded.total_price,
    last_ts = excluded.last_ts,
    last_entrance_ts = CASE WHEN excluded.view_num > 0 THEN excluded.last_entrance_ts ELSE last_entrance_ts END,
    last_follow_ts = CASE WHEN excluded.last_follow_ts IS NOT NULL THEN excluded.last_follow_ts ELSE last_follow_ts END
'''

# 积分写库重试退避（E3/CAP6）：失败按 0.1*2^k 秒退避，最多 3 次尝试；
# WAL 与 busy_timeout 已在 utils/db.py 连接初始化处统一设置。
INTEGRAL_DB_MAX_ATTEMPTS = 3

# ~~签到/入场/关注 24h 滚动限频~~（2026-10-31 积分审查批次引入 12h，2026-11-16
# 批次 12h→24h 并扩展到关注；2026-11-19 积分窗口语义批次退役）：窗口语义按用户
# 裁决收敛——签到/入场改固定时间窗口（自然日，见 same_day_active），关注改一生
# 一次（last_follow_ts 非 NULL 即拦截）。本常量仅剩遗留引用（cooldown_active，
# 保留防误伤），运行链路不再消费。
INTEGRAL_COOLDOWN_HOURS = 24


# ============ 积分记录前移批次（2026-11-19） ============
#
# 用户裁决的目标设计：积分记分原挂在限入（重复弹幕过滤/遗忘窗口）之后——限入
# 时间较长时，被过滤的入场/关注/礼物/签到事件漏记积分。修复：
#   记分：直接与弹幕监听对接（timer_handler.process_data 黑名单之后、限入去重/
#        遗忘窗口之前）——监听到事件即记分（写库），不受限入/去重/遗忘窗口影响；
#   播报：仍在限入去重之后、与答谢/念弹幕同层级——只有通过限入（会被正常答谢/
#        念弹幕处理）的事件才播报积分获得文案，避免每条积分记录都播报。

# 参与入口记分的分发类型（2026-11-19 积分记录前移批次）：comment（签到，需预
# 匹配签到命令词）/gift/entrance/follow 四类弹幕事件 + talk（语音对话——语音
# 签到词原语义经 chat_handler 积分链记分+终结，记分前移后统一入口挂 ctx，
# chat_handler 消费点消费，语义不变）。like/room_stats/schedule/idle_time_task
# 不涉及积分记分，不挂 ctx。
INTEGRAL_ENTRY_TYPES = frozenset({"comment", "gift", "entrance", "follow", "talk"})

# 入口异步记分 → 限入后挂载点播报 的等待上限（秒）：记分 worker 含写库重试
# 退避（0.1s+0.2s）+ SQLite 写耗时，正常毫秒级完成；5s 上限 fail-open——超时
# 按未记分处理（零播报+答谢照旧），不挂死主链。
INTEGRAL_CTX_WAIT_S = 5.0


class IntegralScoreContext:
    """积分记分上下文（2026-11-19 积分记录前移批次）：消息入口异步记分与限入后
    播报挂载点之间的结果容器，挂在 data["integral_gain_ctx"] 随事件传递。

    异步方案与竞态权衡：记分以 daemon 线程执行（写库重试退避最长 ~0.3s 不阻塞
    监听 worker），ctx 容器在监听线程内同步挂上 data（dict 键写入 GIL 原子），
    worker 完成后置 ready Event；限入后挂载点（comment/chat 链签到消费点、
    event_handler 答谢链）以 wait() 同步等写库完成再播报——保证播报侧必然在
    写库后执行（_integral_broadcast 的 {integral}=累计后总积分查询、答谢抑制
    判定无竞态）。若改纯异步 fire-and-forget，挂载点可能读到未就绪 ctx（误判
    失败→答谢双重播报）或写库前查询总分（{integral} 错值）；同步等待代价仅
    毫秒级（上限 5s fail-open），对时序最稳妥。
    """

    __slots__ = ("module", "ready", "scored", "blocked", "blocks",
                 "interval_key", "metric_value", "variables", "copy_list")

    def __init__(self, module):
        self.module = module            # 积分模块名（sign/gift/entrance/follow）
        self.ready = threading.Event()  # 记分段（含写库）是否已完成
        self.scored = False             # True=写库成功（可播报）
        self.blocked = False            # True=窗口/资格拦截（自然日窗口或关注一生一次；不计分不写库，静默）
        # 播报上下文（scored=True 时填充）：档位表/区间键/档位 metric/文案变量
        self.blocks = None
        self.interval_key = None
        self.metric_value = None
        self.variables = {}
        # 平铺文案兜底（follow 无档位路径：档位文案优先语义下作为统一门首选
        # 兜底；sign/gift/entrance 走 blocks 档位选择，此字段为 None）
        self.copy_list = None

    def wait(self, timeout=INTEGRAL_CTX_WAIT_S):
        """等待记分段完成（写库落定）；超时返回 False（调用方按未记分 fail-open）。"""
        return self.ready.wait(timeout)


def parse_db_ts(value):
    """解析库中时间戳（datetime 或 ISO 字符串）为 datetime；空值/非法返回 None。"""
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def cooldown_active(last_ts, now):
    """~~行为是否处于 24 小时限频窗口内~~（遗留保留，2026-11-19 积分窗口语义批次
    标注：原 sign/entrance/follow 三个调用方已全部改造——sign/entrance 改自然日
    固定窗口（same_day_active）、follow 改一生一次（last_follow_ts 非 NULL 即
    拦截），本函数运行链路已无调用方，保留仅为避免外部引用误伤）。

    Args:
        last_ts: 库中上次计分时间（datetime 或 ISO 字符串；None/解析失败=从未计分）
        now (datetime): 当前时间

    Returns:
        bool: True=窗口内（应拦截本次计分）
    """
    ts = parse_db_ts(last_ts)
    if ts is None:
        return False
    return (now - ts).total_seconds() < INTEGRAL_COOLDOWN_HOURS * 3600


def same_day_active(last_ts, now):
    """行为是否与当前时刻同属一个自然日（2026-11-19 积分窗口语义批次，用户裁决）。

    固定时间窗口语义（替代原 24h 滚动窗口）：last_ts 与 now 的本地时区日期
    （date()）相同=当日已计分（拦截）；跨日（次日 0 点起）重新可计。row 值可能为
    datetime 或 sqlite 存储的 ISO 字符串，统一经 parse_db_ts 解析（NULL/解析失败
    =从未计分，fail-open 放行，与原 cooldown_active 容错口径一致）。

    Args:
        last_ts: 库中上次计分时间（datetime 或 ISO 字符串；None/解析失败=从未计分）
        now (datetime): 当前时间

    Returns:
        bool: True=同自然日已计分（应拦截本次计分）
    """
    ts = parse_db_ts(last_ts)
    if ts is None:
        return False
    return ts.date() == now.date()


def as_str_list(value):
    """str/list 双形态归一（UI 存量字符串污染容错，与答谢 _copy 同款兼容）。

    str 按行拆为 list（去除空行/首尾空白）；list/tuple 原样转 list；
    空值/其它类型返回 None。

    根因：integral 页 textarea 曾未传 split_lines=True，UI 保存把文案列表
    污染成整串字符串——后端 random.choice 按字符迭代、cmd 匹配退化为子串
    语义（「签」也命中签到）。UI 侧已修（split_lines=True），此处兜底存量。
    """
    if isinstance(value, str):
        lines = [line.strip() for line in value.split("\n") if line.strip()]
        return lines or None
    if isinstance(value, (list, tuple)):
        return list(value) if value else None
    return None

# 内置默认档位表（D-17：阈值+文案，至少 2 档）。仅当 config 缺少
# integral.<behavior>.copywriting 时启用；config 中的 copywriting 块本身即档位表
# （<metric>_interval=阈值区间，copywriting=该档文案列表），块内可选
# "get_integral"（签到/入场/关注，绝对分）或 "get_integral_proportion"（礼物，
# 比例×礼物价值后取整）覆盖该档积分；块内不配则回退平铺规则键。
_DEFAULT_TIERS = {
    "sign": [
        {"sign_num_interval": "0-30", "get_integral": 1,
         "copywriting": ["{username}打卡成功，获得{get_integral}点积分，您已打卡{sign_num}天"]},
        {"sign_num_interval": "31-999999999", "get_integral": 2,
         "copywriting": ["{username}打卡成功喵，获得{get_integral}点积分，感谢您{sign_num}天的陪伴"]},
    ],
    "gift": [
        # 礼物积分默认按 get_integral_proportion×礼物总价 取整（不随档位变化），
        # 档位内可配 get_integral（绝对分）或 get_integral_proportion（比例）覆盖
        {"gift_price_interval": "0-10",
         "copywriting": ["感谢{username}的{gift_name}，获得{get_integral}点积分"]},
        {"gift_price_interval": "10.01-999999999",
         "copywriting": ["感谢{username}的{gift_name}，老板大气，获得{get_integral}点积分"]},
    ],
    "entrance": [
        {"entrance_num_interval": "0-30", "get_integral": 1,
         "copywriting": ["欢迎{username}，获得{get_integral}点积分"]},
        {"entrance_num_interval": "31-999999999", "get_integral": 2,
         "copywriting": ["非常感谢{username}的陪伴，获得{get_integral}点积分"]},
    ],
}

# D-12：积分查询对无记录用户的分支文案（不静默）；config 可用
# integral.crud.query.no_record_copywriting（列表）覆盖
_DEFAULT_QUERY_NO_RECORD_COPY = "{username}，您暂无积分，签到、互动都可以赚取积分哦"

# 查询库不可达时的通用失败文案（DX CAP6：查询失败不静默）
_DEFAULT_QUERY_ERROR_COPY = "积分查询失败，请稍后再试"

# 积分累计播报默认文案（2026-11-17 积分播报批次引入；2026-11-19 播报文案收敛
# 批次起为统一门唯一兜底文案源——档位文案/平铺文案缺失时回退使用）。
# 变量 {username}=展示名（数字转中文口径同回复文案）、{integral}=本次累计后
# 的当前总积分
_INTEGRAL_BROADCAST_DEFAULT_COPY = {
    "sign": "感谢 {username} 签到，积分+1",
    "gift": "{username} 的礼物已记入积分，当前 {integral} 分",
    "entrance": "欢迎 {username} 回来，积分+1",
    "follow": "感谢 {username} 关注，积分+1",
}


def parse_interval(interval_str):
    """解析 "lo-hi" 区间字符串为 (lo, hi) 浮点闭区间；格式非法返回 None。"""
    try:
        lo_str, hi_str = str(interval_str).split("-", 1)
        lo, hi = float(lo_str), float(hi_str)
        if lo > hi:
            return None
        return (lo, hi)
    except (ValueError, AttributeError):
        return None


def interval_contains(interval_str, value):
    """值是否落在 "lo-hi" 闭区间内；区间非法视为不命中。"""
    bounds = parse_interval(interval_str)
    if bounds is None:
        return False
    lo, hi = bounds
    return lo <= float(value) <= hi


def match_tier_block(blocks, interval_key, value):
    """档位匹配（D-17）：返回第一个 interval_key 区间包含 value 的档位块，无则 None。

    区间空洞容忍：无命中块返回 None，由调用方回退平铺积分/首个含文案的档位。
    """
    if not blocks:
        return None
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if interval_contains(block.get(interval_key), value):
            return block
    return None


def resolve_gift_points(block, proportion, total_price):
    """礼物积分解析：档位块 get_integral（绝对分）> get_integral_proportion（比例）> 平铺比例。

    比例计分显式取整规则 = int() 向下取整（非负价值域内 int() 即向下取整；
    D-20 矩阵登记项：浮点比例×礼物价值 → 整数积分列）。
    """
    if block is not None:
        if block.get("get_integral") is not None:
            return int(block["get_integral"])
        if block.get("get_integral_proportion") is not None:
            return int(float(block["get_integral_proportion"]) * float(total_price))
    return int(float(proportion) * float(total_price))


class FeatureHandler:
    """功能处理器"""

    # 按键映射分派触发器（2026-10-24 精简：仅剩按键+串口两路；2026-10-25 中枢批次
    # 礼物/弹幕型自匹配与中枢命中组四处分派循环共用此常量）
    _KEYMAP_TRIGGERS = ["key_trigger_type", "serial_trigger_type"]

    # 黑名单规范化集合缓存（2026-11-17 热切机制批次）：签名比对+变更才重建——
    # 名单每弹幕实时读语义不变，仅 NFKC/casefold 全表重算降为签名命中零开销。
    # 类级缓存（CommentHandler._BADWORDS_CACHE 同款）：多实例共享，签名失配自愈
    _BLACKLIST_SIG: Any = None       # 上次构建签名（原始条目元组）
    _BLACKLIST_SET: Any = None       # 上次构建的规范化条目集合

    def __init__(self, my_handle):
        """
        初始化功能处理器

        Args:
            my_handle: My_handle 实例
        """
        self.my_handle = my_handle
        # 积分缺键告警去重（每个键仅警告一次，避免直播期间刷屏）
        self._integral_warned_keys = set()
    
    def _qa_entries(self, source):
        """问答数据源解析（2026-10-31 本地问答审查批次）：config 内嵌行列表
        （新生产配置面，前端 textarea 实时保存）或 TXT 文件路径（既有别名
        find_answer/load_data_from_file 语义与测试锚点保留）。

        Args:
            source (list | tuple | str | None): 问答行列表或词库文件路径

        Returns:
            list[tuple]: (question, answer, question_tokens|None) 三元组列表
        """
        if isinstance(source, (list, tuple)):
            from .assistant_router import load_qa_entries_from_config
            return load_qa_entries_from_config(source, "本地问答词库")
        return self.load_data_from_file(source)

    def _qa_best_match(self, question, source, similarity=0.6):
        """一问一答匹配统一实现（F6 收敛：原 find_answer/find_similar_answer
        函数体完全相同——两种格式历来共用同一管道行加载器；F5 修复：原实现调用
        不存在的 Common.calculate_similarity→AttributeError 被吞→主知识库匹配
        运行时 100% 失败（/autoplan main-20261026-214845，运行时探证实锤））。

        匹配顺序（D4）：精确短路（归一化全等，含全半角/空白/大小写）→ 相似度最优命中。

        Args:
            question (str): 问题
            source (list | tuple | str | None): 问答行列表（config 内嵌）或词库文件路径
            similarity (float): 相似度阈值

        Returns:
            str | None: 答案；未命中/词库不可读返回 None
        """
        try:
            data = self._qa_entries(source)
            if not data:
                return None
            from ..common.text_mixin import normalize_for_match, tokenize_for_match
            q_norm = normalize_for_match(question)
            q_tokens = tokenize_for_match(question)
            # 词条词元随 load_qa_library 加载缓存（item[2]），运行时仅对查询分词一次
            best_answer = None
            best_similarity = 0.0
            for item in data:
                q, a = item[0], item[1]
                # 精确短路：归一化全等直接返回（不依赖阈值）
                if q_norm and normalize_for_match(q) == q_norm:
                    return a
                sim = self.my_handle.common.calculate_similarity(
                    question, q, b_tokens=item[2] if len(item) > 2 else None)
                if sim > best_similarity and sim >= similarity:
                    best_similarity = sim
                    best_answer = a
            return best_answer
        except Exception as e:
            handle_error(e, {'module': 'handler', 'function': '_qa_best_match'})
            logger.error(f"词库匹配失败：{e}")
            return None

    def find_answer(self, question, file_path, similarity=0.6):
        """查找答案（F6 收敛别名：与 find_similar_answer 同体，见 _qa_best_match）

        Args:
            question (str): 问题
            file_path (str): 词库文件路径
            similarity (float): 相似度阈值

        Returns:
            str | None: 答案，None表示未找到
        """
        return self._qa_best_match(question, file_path, similarity)

    def find_similar_answer(self, question, file_path, similarity=0.6):
        """查找相似答案（F6 收敛别名：与 find_answer 同体，见 _qa_best_match）

        Args:
            question (str): 问题
            file_path (str): 词库文件路径
            similarity (float): 相似度阈值

        Returns:
            str | None: 答案，None表示未找到
        """
        return self._qa_best_match(question, file_path, similarity)
    
    # 词库缓存已随加载器委托 assistant_router.load_qa_library 迁移（2026-10-27
    # 主 local_qa 收敛项）；以下类属性仅作退役占位——保留防未知外部引用
    # AttributeError，勿再读写。
    _qa_file_cache = {}
    _qa_token_cache = {}

    def load_data_from_file(self, file_path):
        """从文件加载数据（/autoplan main-20261026-214845 主 local_qa 收敛项：
        委托 assistant_router.load_qa_library 单一实现——E-E3 增强语义（脏行
        跳过计数/括号兼容切分/errors='replace'/删除文件缓存失效）+词条预分词
        随 mtime 缓存，与助播知识库同构）。

        Args:
            file_path (str): 文件路径

        Returns:
            list[tuple]: (question, answer, question_tokens|None) 三元组列表；
                文件缺失/不可读返回空列表（原 None 语义由调用方 falsy 判断兼容）
        """
        try:
            from .assistant_router import load_qa_library
            return load_qa_library(file_path)
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"加载数据失败：{e}")
            return []
    
    def local_qa_match(self, content, username=None):
        """本地问答词库纯查询（基础功能 2026-10-22 批次抽取，DRY：三消费点共用）。

        仅做匹配与渲染（变量替换+随机括号），不含 enable 检查、不播音频——
        enable 检查统一在调用点（spec R2-1）；local_qa_handle/LLM 托底/
        chat_type=local_qa 通道三消费点统一调用（ENG E-2）。

        主 local_qa 收敛（/autoplan main-20261026-214845 终门 rec 后续项，
        TODOS 主侧格式收敛落地）：键面统一到 UI 子节 local_qa.text.*（原实现
        读顶层 local_qa.file_path/similarity 与 UI 写入的 text.* 分裂——路径恒
        None 的第二层断裂，与 F5 同族）；格式单一路径（原 json/text 分支两函数
        体本相同，F6）。

        Args:
            content (str): 弹幕内容（查询文本）
            username (str | None): 弹幕用户名（供词库 {username} 变量渲染）

        Returns:
            str | None: 渲染后的回答文本；未匹配返回 None
        """
        try:
            # 文本级开关（主 local_qa 收敛项：UI"启用文本匹配"local_qa.text.enable
            # 此前零消费——死开关；显式 False 关闭，缺键/None 视为启用保兼容）
            if self.my_handle.config.get("local_qa", "text", "enable") is False:
                return None
            _src = self.my_handle.config.get("local_qa", "text", "data")
            if _src is None:
                # 存量迁移桥：file_path 已退役（前端保存时清除），未重存旧配置回退文件词库
                _src = self.my_handle.config.get("local_qa", "text", "file_path")
            tmp = self._qa_best_match(
                content,
                _src,
                self.my_handle.config.get("local_qa", "text", "similarity"))
            if tmp is None:
                return None
            return self.local_qa_render(tmp, content_username=username)
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"本地问答匹配失败：{e}")
            return None

    def local_qa_render(self, text, content_username=None):
        """词库回答共享渲染（ENG E-2：变量替换 + [1|2] 随机括号语法）。

        Args:
            text (str): 词库原始回答文本
            content_username (str | None): 弹幕用户名（托底/local_qa 通道传入；
                local_qa_handle 传实际 username）

        Returns:
            str: 渲染后的回答文本
        """
        try:
            # 将问答库中设定的参数替换为指定内容，开发者可以自定义替换内容
            # 假设有多个未知变量，用户可以在此处定义动态变量
            # F11 修复（2026-10-27）：渲染逻辑委托 assistant_router.render_answer
            # 单一实现——原实现调用不存在的 random_bracket_value（实际方法为
            # brackets_text_randomize），[1|2] 随机语法自始静默失效。
            from .assistant_router import render_answer
            return render_answer(text, username=content_username)
        except Exception as e:
            logger.error(f"本地问答渲染失败（降级原文）：{e}")
            return text

    def local_qa_handle(self, data, hub_result=None):
        """
        本地问答处理（前置抢答路径——仅 chat_type=local_qa 时由调用方进入，
        spec C1：custom_llm/fastrag 模式跳过前置拦截，词库只作托底）

        2026-10-25 识别中枢改造：hub_result 非 None = 关键词识别中枢已判定
        （信任 hub_result.local_qa_answer，空串=未命中直接返回）；None=自行匹配
        （直调/既有测试兼容）。

        Args:
            data (dict): 数据
            hub_result (KeywordResult | None): 识别中枢结果

        Returns:
            bool: 是否触发并处理
        """
        try:
            username = data["username"]
            content = data["content"]

            # 总开关前置（主 local_qa 收敛项）：音频级同样受 local_qa.enable 管辖
            if not self.my_handle.config.get("local_qa", "enable"):
                return False

            # 主知识库音频级（主 local_qa 收敛项，镜像助播 D5 链序=音频→文本）：
            # local_qa.audio.enable 时先做标题三级匹配（共用引擎），命中直接播
            # 音频（type=local_qa_audio，synthesis_manager 分支既有）；未命中落
            # 文本匹配。音频配置此前零消费（死链，与助播接线前同病）。
            if self.my_handle.config.get("local_qa", "audio", "enable"):
                from .assistant_router import match_audio_titles
                try:
                    _tier = self.my_handle.config.get("local_qa", "audio", "type") or "相似度匹配"
                except Exception:
                    _tier = "相似度匹配"
                _audio_path = match_audio_titles(
                    self.my_handle.config.get("local_qa", "audio", "file_path"),
                    content, tier=_tier,
                    threshold=self.my_handle.config.get("local_qa", "audio", "similarity") or 0.5)
                if _audio_path:
                    logger.info(f'触发本地问答音频库 [{username}]: {content} → {_audio_path}')
                    self.my_handle.audio_synthesis_handle({
                        "type": "local_qa_audio",
                        "tts_type": "none",
                        "voice_path": _audio_path,
                        "file_path": _audio_path,
                        "content": content,
                        "config": self.my_handle.config.get("filter"),
                        "username": username,
                    })
                    self.my_handle.webui_show_chat_log_callback(
                        "本地问答-音频", dict(data, type="local_qa_audio"), _audio_path)
                    return True

            if hub_result is not None:
                # 中枢已判定：命中才回复，未命中（空串）静默交回弹幕链
                resp_content = hub_result.local_qa_answer
                if not resp_content:
                    return False
            else:
                # 匹配+渲染走共享函数（DRY，ENG E-2）
                resp_content = self.local_qa_match(content, username=username)
                if resp_content is None:
                    return False

            logger.info(f'触发本地问答库 [{username}]: {content}')

            # 主 KB 命中改判门控（D6/E-H1，十生产端接线之主KB命中产线）：
            # 消息来源勾选对应选项（comment 源→AI对话、chatbox 源→聊天）时改判
            # 助播路由——主 KB 命中响应"均使用助播TTS"的"均"字；voice 源/未勾选
            # 维持原路（uc2a）。来源取 data.chat_source（comment_handle 侧标记）。
            from .assistant_router import assistant_route, assistant_copy_message
            _src = (data or {}).get("chat_source") or "comment"
            if assistant_route(self.my_handle.config, "main_kb_hit", _src):
                # 主 KB 直答=助播键语义（2026-11-19 助播权重保留批次）：
                # assistant_anchor_text 类型映射即 KB 命中产线的排序身份，
                # 不传 origin_type（不写 priority_override）
                message = assistant_copy_message(
                    self.my_handle.config, resp_content,
                    username=username, producer_type="main_kb_hit", source=_src,
                    hit_layer="main_kb")
            else:
                message = {
                    "type": "local_qa_text",
                    "tts_type": self.my_handle.config.get("audio_synthesis_type"),
                    "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
                    "config": self.my_handle.config.get("filter"),
                    "username": username,
                    "content": resp_content
                }

            self.my_handle.audio_synthesis_handle(message)

            return True
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"本地问答处理失败：{e}")
            return False
    
    # ---------- 点歌模式（/autoplan 2026-10-23 批次：礼物驱动重构 R1-R5/R7/R12）----------
    # 架构：双触发（弹幕意图/礼物映射）→ 纯函数匹配引擎（text_mixin.match_song_intent /
    # match_gift_to_song_entry）→ 三输出（文案播报 / 翻唱入队 / SongMode 播放）。
    # 编排订阅 on_song（WP-10）与 C-5 插播回调保留。
    # 2026-10-31 点歌审查批次：同歌冷却/回应节流退役（系统已有限入/去重/优先级
    # 队列防刷屏）；关键词直点歌与礼物点歌统一走 _song_announce_and_play。

    # 2026-10-31 点歌审查批次：礼物点歌开关语义（choose_song.gift_song_enable）
    # - 开启：关键词点歌命中→仅回应引导文案（打赏即唱），礼物命中映射→播报+播放；
    # - 关闭：关键词点歌命中→播报匹配成功文案并直接进入播放流程（免费点歌），
    #   礼物映射不触发点歌（礼物仅答谢）。缺键=关闭（存量行为=关键词直点歌）。

    def _song_copy_message(self, username, copy_text):
        """R4 助播路由（T1 收编为中央助手调用方）：assistant_anchor.type 含 "song"
        → 文案走助播通道（type=assistant_anchor_text + 助播名）；未开启走默认
        TTS（type=comment 原路）。返回可直接 audio_synthesis_handle 的消息。
        2026-11-19 助播权重保留批次：点歌答复非 KB 产线，改判后经 origin_type
        保留 song 产线原权重（仅换出口不改排序身份）。"""
        from .assistant_router import assistant_route, assistant_copy_message
        if assistant_route(self.my_handle.config, "song"):
            return assistant_copy_message(
                self.my_handle.config, copy_text,
                username=username, producer_type="song", hit_layer="direct",
                origin_type="song")
        return {
            "type": "comment",
            "tts_type": self.my_handle.config.get("audio_synthesis_type"),
            "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
            "config": self.my_handle.config.get("filter"),
            "username": username,
            "content": copy_text,
        }

    def _render_song_copy(self, template, user="", content="", gift=""):
        """R3 四文案渲染：统一变量池 {user}/{content}/{gift}，缺变量渲染为空串
        不抛异常（str.format_map + SafeDict——模板含未提供变量时静默留空）。"""
        if not template:
            return ""
        class _SafeDict(dict):
            def __missing__(self, key):
                return ""
        try:
            return template.format_map(_SafeDict(user=user or "", content=content or "", gift=gift or ""))
        except Exception:
            # 模板自身格式错误（如孤立 { ）不中断直播，退回原文
            return template

    def _song_song_names(self):
        """歌曲列表（2026-10-31 点歌审查批次扩展）：映射表歌名 ∪ covers/ 翻唱
        成品名（<song>__<profile>.wav 剥离档案后缀）∪ song/ 根目录曲源音频名——
        翻唱功能产物自动进入点歌列表（任务书：翻唱制作的歌曲自动可点）。"""
        names = set()
        mapping = self.my_handle.config.get("choose_song", "gift_song_map") or {}
        if isinstance(mapping, dict):
            names.update(str(v).strip() for v in mapping.values() if str(v).strip())
        try:
            from utils.autolive_paths import song_audio_root
            root = song_audio_root(self.my_handle.config)
            if os.path.isdir(root):
                for fn in os.listdir(root):
                    stem, ext = os.path.splitext(fn)
                    if ext.lower() in (".mp3", ".wav", ".flac") and stem:
                        names.add(stem)
                covers_dir = os.path.join(root, "covers")
                if os.path.isdir(covers_dir):
                    for fn in os.listdir(covers_dir):
                        stem, ext = os.path.splitext(fn)
                        low = ext.lower()
                        if low not in (".wav", ".mp3") or stem.endswith("_vocal") or stem.endswith("_inst"):
                            continue
                        base = stem.split("__")[0].strip()
                        if base:
                            names.add(base)
        except Exception:
            logger.warning("[点歌] 歌曲列表磁盘扫描异常（回落映射表歌名）", exc_info=True)
        return sorted(names)

    def _song_find_audio(self, song_name):
        """R2 song 字段→音频文件解析：内部根目录及 covers/ 内按归一歌名匹配
        wav/mp3（复用 CoverQueue.normalize_song 口径）。返回 (audio_path, backing_path)，
        backing_path=分轨伴奏（R6 主方案：covers/<song>__<profile>_inst.wav），无分轨为 None。"""
        from utils.autolive_paths import song_audio_root
        from utils.cover_worker import CoverQueue
        root = song_audio_root(self.my_handle.config)
        target = CoverQueue.normalize_song(song_name)
        if not target or not os.path.isdir(root):
            return None
        main_hit = backing = None
        for fn in os.listdir(root):
            base, ext = os.path.splitext(fn)
            low = ext.lower()
            if low not in (".mp3", ".wav", ".flac"):
                continue
            if CoverQueue.normalize_song(base) == target:
                main_hit = os.path.join(root, fn)
                break
        if main_hit is None:
            return None
        # 分轨伴奏：covers/ 下 <成品名>_inst.wav（T5 翻唱分轨保留，R6 主方案）
        covers_dir = os.path.join(root, "covers")
        if os.path.isdir(covers_dir):
            stem = os.path.splitext(os.path.basename(main_hit))[0]
            for fn in sorted(os.listdir(covers_dir), reverse=True):
                b, e = os.path.splitext(fn)
                if e.lower() == ".wav" and b.endswith("_inst") and CoverQueue.normalize_song(b[:-5]).startswith(target):
                    backing = os.path.join(covers_dir, fn)
                    break
        return (main_hit, backing)

    def _song_covers_hit(self, song_name):
        """covers/ 翻唱成品查找（P3-2 语义）：返回 (成品路径, 分轨伴奏或 None, base) 或 None。
        成品名=<song>__<profile>.wav；分轨=<song>__<profile>_vocal.wav/_inst.wav（R6）。"""
        from utils.autolive_paths import song_audio_root
        from utils.cover_worker import CoverQueue
        covers_dir = os.path.join(song_audio_root(self.my_handle.config), "covers")
        if not os.path.isdir(covers_dir):
            return None
        target = CoverQueue.normalize_song(song_name)
        if not target:
            return None
        for fn in sorted(os.listdir(covers_dir), reverse=True):
            base, ext = os.path.splitext(fn)
            if ext.lower() not in (".wav", ".mp3") or base.endswith("_vocal") or base.endswith("_inst"):
                continue
            # 伴奏两阶段切片残留守卫（2026-11-04 用户实测：人声不播根因）——
            # ".backing.tmp.wav" 为播放中间产物（正常流程播完清理，中断则残留），
            # 倒序扫描先于主成品命中且其 _vocal/_inst 探测必失败 →「分轨=无」
            # → 伴奏 tmp 被当整轨播出（纯伴奏无人声）。残留非成品，跳过。
            if ".backing.tmp" in base or base.endswith(".tmp"):
                continue
            if CoverQueue.normalize_song(base.split("__")[0]) == target:
                vocal = os.path.join(covers_dir, base + "_vocal.wav")
                inst = os.path.join(covers_dir, base + "_inst.wav")
                full = os.path.abspath(os.path.join(covers_dir, fn))
                if os.path.isfile(vocal) and os.path.isfile(inst):
                    return (full, vocal, inst)
                return (full, None, None)
        return None

    def _song_play_message(self, username, audio_path, backing_path, song_name, full_path=""):
        """SongMode 播放入队（R6/R12：song 消息扩展 backing_path 伴奏轨；
        编排订阅 on_song 保留 WP-10——画面序列接管，音频走 SongMode 原路）。

        2026-11-04 本地整轨：full_path=完整混音成品（<song>__<profile>.wav，
        前端预览同源）随消息透传——RealFace 未激活时播放侧本地分支播整轨而非
        清唱人声轨（用户优化：一键翻唱三产物=伴奏/人声/完整歌曲，本地无数字人
        口型需求，直接播完整歌曲）。仅分轨齐全时传值；整轨降级场景 audio_path
        本身已是完整成品，留空（避免 builtin 收到 full 后仍混入伴奏双声）。"""
        try:
            from utils.orchestration import get_choreographer
            _choreo = get_choreographer()
            if _choreo is not None:
                _choreo.on_song(song_name)
        except Exception:
            pass
        message = {
            "type": "song",
            "tts_type": self.my_handle.config.get("audio_synthesis_type"),
            "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
            "config": self.my_handle.config.get("filter"),
            "username": username,
            "content": audio_path,
            "voice_path": audio_path,
            "backing_path": backing_path or "",
            "backing_volume": self.my_handle.config.get("choose_song", "backing_volume") or 0.8,
            "full_path": full_path or "",
        }
        self.my_handle.audio_synthesis_handle(message)

    def _song_announce_and_play(self, username, song_name, gift_name):
        """礼物/点歌命中后的播报+播放主路径（R2/R5/R7；2026-10-31 点歌审查批次）：
        ① 先播匹配成功文案（match_success_copy——关键词直点歌与礼物点歌共用，
        准备文案已退役，无成品场景播报后静默入队）；
        ② covers 成品命中→播放（分轨双轨或整轨降级）；
        ③ 无成品→异步入队翻唱（C-5 产出后自动插播）。
        返回 True=已处理（礼物触发场景答谢照旧由调用方保证）。
        2026-11-04 erro3 批次 T2（R2）：song 类型编排规则的触发挂点——点歌
        命中即调 choreo.on_song（decide_trigger("song", song_name)），命中
        规则=画面序列接管（主线 hold 至歌终，由 on_song_started/playback
        受理点承接）；未命中/编排未启用=原路播放零变化（on_song 内部全兜底）。"""
        # B 预武装（2026-11-26 画面来回跳根修）：接管前先探测成品时长——
        # 人声轨时长=歌曲时间轴全长（含前奏/间奏，与切片 start_s 坐标同源），
        # 供编排把 hold 保险丝下限抬升到「接管锚+歌曲总时长」（首个切片 push
        # 受理被消费积压/前奏推迟超保险丝时序列不再提前走完）。探测失败=None
        # （保险丝原语义+收尾防线兜底）。
        hit = self._song_covers_hit(song_name)
        _song_total_s = None
        if hit is not None:
            _probe = hit[1] or hit[0]
            try:
                import soundfile as _sf
                _song_total_s = float(_sf.info(_probe).duration)
            except Exception:
                _song_total_s = None
        try:
            from utils.orchestration import get_choreographer
            _choreo = get_choreographer()
            if _choreo is not None:
                _accepted = bool(_choreo.on_song(song_name, total_s=_song_total_s))
                if _accepted:
                    logger.info(f"[点歌] song 编排规则接管：{song_name}（画面序列+主线保持至歌终）")
        except Exception as _song_err:
            logger.debug(f"[点歌] 编排 on_song 调用异常（忽略，播放照常）：{_song_err}")
        copy_text = self._render_song_copy(
            self.my_handle.config.get("choose_song", "match_success_copy") or "",
            user=username, content=song_name, gift=gift_name or "")
        self.my_handle.webui_show_chat_log_callback("点歌", {"username": username}, copy_text)
        self.my_handle.audio_synthesis_handle(self._song_copy_message(username, copy_text))
        if hit is not None:
            cover_full, vocal, inst = hit
            # R6 主方案：分轨齐全→人声轨驱动+伴奏外放（+整轨随消息透传供本地
            # 分支播放）；缺失→整轨自动降级（full_path 留空，audio_path 即整轨）
            audio_path, backing = (vocal, inst) if vocal else (cover_full, None)
            logger.info(f"[点歌] 命中翻唱成品: {cover_full}（分轨={'有' if vocal else '无→整轨'}）")
            self._song_play_message(username, audio_path, backing, song_name,
                                    full_path=(cover_full if vocal else ""))
            return True
        logger.info(f"[点歌] 无成品，入队翻唱: {song_name}")
        self._song_enqueue_cover(username, song_name)
        return True

    def _song_enqueue_cover(self, username, song_name):
        """无成品→CoverQueue 入队（DX-5）；队列满/冷却静默（D6 既有语义）。"""
        try:
            from utils.cover_worker import CoverQueue
            _cq = getattr(self.my_handle, "cover_queue", None)
            if _cq is None:
                _cq = CoverQueue(self.my_handle.config, None)
                self.my_handle.cover_queue = _cq
            if getattr(_cq, "on_done", None) is None:
                _cq.on_done = self._play_cover_done
            _profile_id = self.my_handle.config.get("choose_song", "cover_profile_id") or "default"
            _r = _cq.enqueue(username, song_name, _profile_id)
            if _r["action"] == "queued":
                _cq.ensure_worker()
                logger.info(f"[点歌] 翻唱已入队（{song_name}，第 {_r['position']} 位）")
            elif _r["action"] == "queue_full":
                logger.info(f"[点歌] 队列已满，跳过翻唱入队: {song_name}")
            # cooldown/cached: 静默（D6 有意设计）
        except Exception:
            logger.error("[点歌] 翻唱入队异常（不阻塞播报）", exc_info=True)

    def choose_song_gift_trigger(self, data, hub_result=None):
        """R2/R5 礼物触发点歌（gift_handle 前段挂钩）：归一礼物名匹配
        gift_song_map→命中=答谢照旧（调用方保证）+成功播报+播放/入队；
        未命中=返回 False（仅答谢，语义不变）。异常不中断礼物主流程。

        2026-10-31 点歌审查批次：礼物点歌受 choose_song.gift_song_enable 门控
        （关闭=礼物仅答谢，映射不触发点歌）；同歌冷却随批次退役。
        2026-10-25 识别中枢改造：hub_result 非 None=中枢已判定
        （信任 hub_result.gift_song，空串=未命中）；None=自行匹配。"""
        try:
            gift_name = (data.get("gift_name") or "").strip()
            username = data.get("username") or ""
            if hub_result is not None:
                song_name = hub_result.gift_song or None
            else:
                if not self.my_handle.config.get("choose_song", "enable"):
                    return False
                if not self.my_handle.config.get("choose_song", "gift_song_enable"):
                    return False
                if not gift_name:
                    return False
                from utils.common.text_mixin import match_gift_to_song_entry
                mapping = self.my_handle.config.get("choose_song", "gift_song_map") or {}
                song_name = match_gift_to_song_entry(gift_name, mapping)
            if song_name is None:
                return False
            logger.info(f"[点歌] 礼物命中：[{username}] {gift_name} → {song_name}")
            return self._song_announce_and_play(username, song_name, gift_name)
        except Exception:
            logger.error("礼物点歌触发异常（降级仅答谢）", exc_info=True)
            return False

    def choose_song_handle(self, data, hub_result=None):
        """R1/R2 弹幕点歌判断：contains 触发词命中→剥离后对歌曲列表（映射表
        歌名 ∪ 翻唱成品 ∪ song/ 曲源，见 _song_song_names）相似度匹配。
        移除 stop_cmd/random_cmd/song_path（/autoplan 2026-10-23 批次 R1）。

        2026-10-31 点歌审查批次：命中行为按 gift_song_enable 分叉——
        开启=guide_copy 引导打赏（回应，不进播放，打赏礼物才唱）；
        关闭=match_success_copy 播报并直接进入播放流程（关键词免费点歌）。
        未命中→match_fail_copy（回应，不播放）。回应节流已退役。
        2026-10-25 识别中枢改造：hub_result 非 None=中枢已判定（信任
        hub_result.song_verdict，None=未触发直接返回 False）；None=自行匹配。"""
        try:
            username = data["username"]
            content = data["content"]

            # 合并字符串末尾连续的*  主要针对获取不到用户名的情况
            username = self.my_handle.common.merge_consecutive_asterisks(username)

            if hub_result is not None:
                verdict = hub_result.song_verdict
            elif self.my_handle.config.get("choose_song", "enable"):
                from utils.common.text_mixin import match_song_intent
                trigger_words = self.my_handle.config.get("choose_song", "start_cmd") or []
                similarity = self.my_handle.config.get("choose_song", "similarity")
                song_names = self._song_song_names()
                verdict = match_song_intent(content, trigger_words, song_names, similarity)
            else:
                return False

            if verdict is None:
                return False  # 未触发：静默交回弹幕链
            state, song_name, _ratio = verdict
            logger.info(f"[点歌] 弹幕意图{'命中' if state == 'matched' else '触发（列表无歌）'}："
                        f"[{username}] {content}" + (f" → {song_name}" if song_name else ""))
            if state == "matched":
                # 2026-10-31 分叉：礼物点歌开启→仅回应引导打赏，不进播放；
                # 关闭→播报匹配成功文案并进入播放流程（免费点歌）
                if self.my_handle.config.get("choose_song", "gift_song_enable"):
                    mapping = self.my_handle.config.get("choose_song", "gift_song_map") or {}
                    gift_for_song = next((str(k) for k, v in mapping.items()
                                          if str(v).strip() == song_name), "")
                    guide_text = self._render_song_copy(
                        self.my_handle.config.get("choose_song", "guide_copy") or "",
                        user=username, content=song_name, gift=gift_for_song)
                    self.my_handle.webui_show_chat_log_callback("点歌", data, guide_text)
                    self.my_handle.audio_synthesis_handle(self._song_copy_message(username, guide_text))
                    return True
                return self._song_announce_and_play(username, song_name, "")
            # 场景 4：列表无歌→失败文案，回应不播放
            fail_text = self._render_song_copy(
                self.my_handle.config.get("choose_song", "match_fail_copy") or "",
                user=username, content=content, gift="")
            self.my_handle.webui_show_chat_log_callback("点歌", data, fail_text)
            self.my_handle.audio_synthesis_handle(self._song_copy_message(username, fail_text))
            return True
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"点歌处理失败：{e}")
            return False

    def _play_cover_done(self, job: dict):
        """C-5（/autoplan 2026-10-14 终门 uc1a=立即插播）：翻唱 done 回调——
        构造 song 消息走点歌播放通道（audio_synthesis_handle），成品自动入播放。
        播放通道互斥策略=通道既有行为（与点歌手动播放一致，排队等待当前播报）。
        调用线程=cover-worker 线程（与弹幕线程同构，通道安全）。
        2026-11-04 erro3 批次 T2（R2）：翻唱命中点同挂 song 编排触发（R2②
        「翻唱命中点」——异步翻唱完成时 song 规则接管判定，未命中零变化）。"""
        try:
            # B 预武装（2026-11-26）：翻唱成品时长探测（整轨=歌曲时间轴全长）
            _cover_total_s = None
            try:
                import soundfile as _sf
                _cover_total_s = float(_sf.info(job.get("cover_path")).duration)
            except Exception:
                _cover_total_s = None
            try:
                from utils.orchestration import get_choreographer
                _choreo = get_choreographer()
                if _choreo is not None and bool(_choreo.on_song(
                        str(job.get("song") or ""), total_s=_cover_total_s)):
                    logger.info(f"[翻唱] song 编排规则接管：{job.get('song')}")
            except Exception as _choreo_err:
                logger.debug(f"[翻唱] 编排 on_song 调用异常（忽略，插播照常）：{_choreo_err}")
            message = {
                "type": "song",
                "tts_type": self.my_handle.config.get("audio_synthesis_type"),
                "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
                "config": self.my_handle.config.get("filter"),
                "username": "翻唱完成",
                "content": job["cover_path"],
            }
            logger.info(f"[翻唱] 自动插播: {job['song']} → {job['cover_path']}")
            self.my_handle.audio_synthesis_handle(message)
        except Exception:
            logger.error("[翻唱] 自动插播异常（成品已落盘 song/covers/）", exc_info=True)

    def integral_handle(self, type, data, hub_result=None):
        """
        积分处理（C1 链路补全）：签到/礼物/入场/关注四类行为记分 + 查询命令回复

        2026-11-19 积分记录前移批次：本方法收敛为「记分段」执行体——enable 检查/
        身份/档位/写库/限频，播报上下文写入 data["integral_gain_ctx"]（IntegralScore-
        Context），播报本身移至限入后挂载点消费（comment/chat 链签到消费点、
        event_handler 答谢链 integral_announce_if_scored）。原四个 handler 内的
        直接播报调用移除（防重：限入后链不再重复记分，只消费 ctx 播报）。

        2026-10-25 识别中枢改造：hub_result 非 None=中枢已判定命令词命中
        （crud 型查询消费点继续使用）；comment 记分仅由入口 worker 调用（无
        hub_result，签到命令词在记分段内自匹配）。

        Args:
            type (str): 行为类型（comment=签到记分 / gift / entrance / follow / crud=查询）
            data (dict): 行为数据（platform/username/uid/content/gift_name/total_price 等）
            hub_result (KeywordResult | None): 识别中枢结果（仅查询链使用）

        Returns:
            bool: 是否记分成功或限频拦截（True=积分链已消费该事件）。失败语义（CAP6）：
                  写库失败 log 后返回 False，不抛出、不中断直播主流程。
                  签到处于 24h 限频窗口时返回 True——该弹幕已被积分链消费（静默
                  拦截不计分），不再落入 LLM/助播链
        """
        try:
            if type == "crud":
                return self._integral_query_handle(data, hub_result=hub_result)
            if type not in ("comment", "gift", "entrance", "follow"):
                return False
            if not self.my_handle.config.get("integral", "enable"):
                return False

            # 记分上下文：入口异步模式由 integral_score_entry 预挂（监听线程同步
            # 创建，worker 复用填充）；同步直调形态（测试/兼容路径）此处自建并
            # 挂上 data——两形态共用同一消费协议（ctx.ready 置位后挂载点可消费）
            ctx = data.get("integral_gain_ctx") if isinstance(data, dict) else None
            if not isinstance(ctx, IntegralScoreContext):
                ctx = IntegralScoreContext("sign" if type in ("comment", "talk") else type)
                if isinstance(data, dict):
                    data["integral_gain_ctx"] = ctx

            if type == "comment":
                scored = self._integral_sign_handle(data, ctx)
            elif type == "gift":
                scored = self._integral_gift_handle(data, ctx)
            elif type == "entrance":
                scored = self._integral_entrance_handle(data, ctx)
            else:
                scored = self._integral_follow_handle(data, ctx)
            return scored
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"积分处理失败：{e}")
            return False
        finally:
            # 记分段落定（成功/拦截/失败/异常全路径）——挂载点 wait() 放行
            ctx_ref = data.get("integral_gain_ctx") if isinstance(data, dict) else None
            if isinstance(ctx_ref, IntegralScoreContext):
                ctx_ref.ready.set()

    # ---- 消息入口记分（2026-11-19 积分记录前移批次） ----

    def integral_score_entry(self, type, data):
        """消息入口积分记分（用户裁决）：监听到事件即记分，不受限入去重/遗忘窗口
        影响（修复限入时间较长时被过滤的入场/关注/礼物/签到事件漏记积分）。

        调用点=timer_handler.process_data：限流类型在黑名单拦截之后（名单内用户
        「不进行任何处理」含积分）、去重/遗忘窗口之前；talk 直通类型在异步分发
        之前。异步权衡：daemon 线程执行记分段（写库重试退避最长 ~0.3s 不阻塞监听
        worker），ctx 容器同步挂上 data["integral_gain_ctx"]（dict 键写入 GIL 原子），
        限入后挂载点经 ctx.wait 等写库完成再播报（时序见 IntegralScoreContext）。

        幂等/防重：单事件仅由入口调用一次；data 已挂 IntegralScoreContext（重复
        入口调用等理论形态）不重复记分。integral.enable 关 → 不启动记分（ctx 不挂，
        挂载点消费=答谢照旧/走 LLM，与积分手关语义一致）。
        """
        try:
            if type not in INTEGRAL_ENTRY_TYPES:
                return
            if not self.my_handle.config.get("integral", "enable"):
                return
            if type == "comment":
                # 签到命令词预匹配：未命中不启动记分任务（ctx 不挂，弹幕照常走链）；
                # 命中则 module=sign。与记分段内匹配共用词表解析（热载一致性）。
                content = str(data.get("content", "") or "").strip()
                if content not in self._integral_sign_cmds():
                    return
                module = "sign"
            elif type == "talk":
                # talk 直通类型仅签到语义（原 chat_handler 积分链），查询词不在
                # 入口预匹配（查询回复保持原链同步处理，不涉及记分）
                content = str(data.get("content", "") or "").strip()
                if content not in self._integral_sign_cmds():
                    return
                module = "sign"
            else:
                module = type
            if isinstance(data.get("integral_gain_ctx"), IntegralScoreContext):
                return  # 防重：已有上下文不重复记分
            ctx = IntegralScoreContext(module)
            data["integral_gain_ctx"] = ctx
            threading.Thread(target=self._integral_score_worker, args=(type, data, ctx),
                             name=f"integral-score-{module}", daemon=True).start()
        except Exception:
            # 入口记分调度异常不阻断消息主链（记分缺失=漏记，不挂死监听）
            logger.error(traceback.format_exc())
            logger.error("[积分] 入口记分调度异常（本事件未记分）")

    def _integral_score_worker(self, type, data, ctx):
        """入口记分 worker（daemon 线程）：执行记分段，完成后置 ready（含异常全路径）。
        写库重试退避逻辑随迁（_integral_db_write 在记分段内执行）。"""
        try:
            self.integral_handle(type, data)
        except Exception:
            logger.error(traceback.format_exc())
            logger.error("[积分] 入口记分异常（本事件未记分，不影响主链）")
        finally:
            ctx.ready.set()

    def _integral_sign_cmds(self):
        """签到命令词解析（入口预匹配与记分段共用）：config 缺键回退默认词 + warn_once。"""
        sign_cmds = as_str_list(self.my_handle.config.get("integral", "sign", "cmd"))
        if not sign_cmds:
            sign_cmds = ["签到", "打卡"]
            self._integral_warn_once("integral.sign.cmd", "积分配置缺少 integral.sign.cmd，使用默认签到命令词：签到/打卡")
        return sign_cmds

    def _integral_ctx_get(self, data):
        """取事件挂载的记分上下文（无/形态非法返回 None——同步直调兼容形态）。"""
        if isinstance(data, dict):
            ctx = data.get("integral_gain_ctx")
            if isinstance(ctx, IntegralScoreContext):
                return ctx
        return None

    # ---- 限入后挂载点消费（2026-11-19 积分记录前移批次） ----

    def integral_sign_consume(self, data):
        """签到弹幕消费点（comment/chat 链，限入后）：消费入口记分结果——播报挂载
        （broadcast 开）+ 终结判定。

        Returns:
            bool: True=积分链已消费该弹幕（计分成功或限频拦截，调用方 return 终结，
                  不再流向 LLM/助播链）；False=积分未消费（积分手关/签到词未命中/
                  写库失败），弹幕照旧走常规链路（原 integral_handle 返回 False 语义）。
        """
        ctx = self._integral_ctx_get(data)
        if ctx is None or ctx.module != "sign":
            return False
        # 等记分段（写库）落定再判定——时序权衡见 IntegralScoreContext
        if not ctx.wait(INTEGRAL_CTX_WAIT_S):
            logger.warning("[积分] 入口记分等待超时，签到弹幕按未消费处理（走常规链路）")
            return False
        if ctx.blocked:
            return True  # 24h 限频拦截：静默消费（防刷分弹幕进 LLM，原语义）
        if not ctx.scored:
            return False  # 写库失败（CAP6）：积分链未消费，弹幕照旧走常规链路
        self._integral_gain_announce(ctx, data)
        return True

    def integral_announce_if_scored(self, data, module):
        """礼物/入场/关注挂载点播报（event_handler 答谢链，限入后）：消费入口记分
        结果，按 integral.<module>.broadcast 开关播报积分获得文案（档位文案优先/
        内置默认文案兜底——2026-11-19 播报文案收敛批次）。

        Returns:
            bool: 播报是否实际发生——答谢抑制判定依据（播报发生→抑制答谢语音，
                  积分播报优先；广播关/限频拦截/写库失败/入口未启动记分→答谢照旧）。
        """
        ctx = self._integral_ctx_get(data)
        if ctx is None or ctx.module != module:
            return False
        if not ctx.wait(INTEGRAL_CTX_WAIT_S):
            logger.warning(f"[积分] 入口记分等待超时，{module} 按未记分处理（答谢照旧）")
            return False
        if not ctx.scored:
            return False
        return self._integral_gain_announce(ctx, data)

    def _integral_identity(self, data):
        """提取积分身份三元组 (platform, username, uid)。

        uid：弹幕链路当前无 uid 载荷（danmaku_consumer/webui 均只带 platform+username），
        落空串占位——唯一键退化为 (platform, username)，与现有数据面一致。
        """
        platform = str(data.get("platform", "") or "")
        username = str(data.get("username", "") or "")
        uid = str(data.get("uid", "") or "")
        return platform, username, uid

    def _integral_display_name(self, username: str) -> str:
        """积分回复展示名（2026-11-14 助播听感修复）：身份/写库口径保持原文
        （库内跨事件匹配依赖原名），回复文案 {username} 变量数字转文字——
        同弹幕链开关（filter.username_convert_digits_to_chinese）、幂等。
        合成侧关口只转 message["username"]（助播消息该键是助播名），转不到
        积分文案变量内嵌的数字。"""
        try:
            if self.my_handle.config.get("filter", "username_convert_digits_to_chinese"):
                return self.my_handle.common.convert_digits_to_chinese(username) or username
        except Exception:
            pass
        return username

    def _integral_warn_once(self, key, message):
        """积分配置缺键告警（每个键仅一次）。"""
        if key not in self._integral_warned_keys:
            self._integral_warned_keys.add(key)
            logger.warning(message)

    def _integral_db_write(self, sql, args):
        """积分写库（E3/CAP6）：指数退避重试包住写库（0.1*2^k 秒，最多 3 次尝试）。

        最终失败返回 False 不抛出，由调用方按「写库失败不中断直播主流程」处理。
        """
        for attempt in range(INTEGRAL_DB_MAX_ATTEMPTS):
            try:
                if self.my_handle.db.execute(sql, args):
                    return True
            except Exception:
                logger.error(traceback.format_exc())
            if attempt < INTEGRAL_DB_MAX_ATTEMPTS - 1:
                time.sleep(0.1 * (2 ** attempt))  # 退避 0.1s → 0.2s
        return False

    def _integral_db_probe(self):
        """库可达性探测（区分「查询失败」与「无记录」：fetch_one 对两者都返回 None）。"""
        try:
            return bool(self.my_handle.db.execute("SELECT 1"))
        except Exception:
            logger.error(traceback.format_exc())
            return False

    def _integral_fetch_row(self, platform, username, uid):
        """查询积分行，返回 (integral, view_num, sign_num, total_price, last_sign_ts, last_entrance_ts, last_follow_ts)
        或 None（无记录/查询失败）；末三列为限频时间戳列（2026-10-31 入场/签到批
        次 + 2026-11-16 关注批次新增，调用方按索引取前四列不受影响）。"""
        sql = ("SELECT integral, view_num, sign_num, total_price, last_sign_ts, last_entrance_ts, last_follow_ts "
               "FROM integral WHERE platform = ? AND username = ? AND uid = ?")
        try:
            return self.my_handle.db.fetch_one(sql, (platform, username, uid))
        except Exception:
            logger.error(traceback.format_exc())
            return None

    def _integral_tier_blocks(self, behavior):
        """读取行为档位表（D-17）：config 的 copywriting 块即档位表，缺键回退内置默认 2 档。"""
        blocks = self.my_handle.config.get("integral", behavior, "copywriting")
        if not blocks:
            logger.debug(f"积分配置缺少 integral.{behavior}.copywriting，使用内置默认档位表（2 档）")
            return _DEFAULT_TIERS[behavior]
        return blocks

    def _integral_reply(self, data, resp_content):
        """积分回复（复用弹幕回复通道：TTS 播报 + webui 聊天日志）。

        积分先行判定（十生产端接线，架构#2）：本方法产出 type=comment——若"积分"
        勾选则改判助播路由；判定在积分产线内先行完成，type=comment 产出不得被
        AI对话（llm_reply）语义误捕获。"""
        from .assistant_router import assistant_route, assistant_copy_message
        if assistant_route(self.my_handle.config, "integral"):
            message = assistant_copy_message(
                self.my_handle.config, resp_content,
                username=data.get("username", ""), producer_type="integral",
                hit_layer="direct",
                # 积分回复非 KB 产线：改判助播保留原产线 comment 权重——积分
                # 回复实际产出 type=comment，priority_mapping 的遗留键
                # "integral" 无产线消费（2026-11-19 助播权重保留批次，用户未
                # 裁决删除，暂保留键不清理）
                origin_type="comment")
        else:
            message = {
                "type": "comment",
                "tts_type": self.my_handle.config.get("audio_synthesis_type"),
                "data": self.my_handle.config.get(self.my_handle.config.get("audio_synthesis_type")),
                "config": self.my_handle.config.get("filter"),
                "username": data.get("username", ""),
                "content": resp_content,
            }
        self.my_handle.audio_synthesis_handle(message)
        self.my_handle.webui_show_chat_log_callback("积分", data, resp_content)

    def _integral_format_and_reply(self, copy_list, data, variables):
        """随机选文案 + 变量替换 + 回复。

        Returns:
            bool: False=回复缺失（CAP6 partial 语义由调用方记录：积分已计入、文案缺失可接受）
        """
        result = self.my_handle.common.get_random_str_in_list_and_format(None, copy_list, variables)
        resp_content = result.get("content") if result and result.get("ret") == 0 else None
        if not resp_content:
            logger.warning("积分文案变量替换失败，本行为积分已计入但不回复")
            return False
        try:
            self._integral_reply(data, resp_content)
        except Exception:
            # CAP6 partial：写库成功而回复失败——积分已计入，log 记录，不算失败
            logger.error(traceback.format_exc())
            logger.error("积分回复失败（partial：积分已计入，回复缺失）")
            return False
        return True

    def _integral_tier_reply(self, blocks, interval_key, metric_value, data, variables):
        """按档位选取文案并回复（D-17：回复文案按档位选取）。"""
        block = match_tier_block(blocks, interval_key, metric_value)
        if block is None:
            # 区间空洞容忍：无命中档位时取首个含文案的档位（积分已按平铺规则计入）
            for candidate in blocks or []:
                if isinstance(candidate, dict) and candidate.get("copywriting"):
                    block = candidate
                    break
        copy_list = block.get("copywriting") if isinstance(block, dict) else None
        copy_list = as_str_list(copy_list)
        if not copy_list:
            logger.warning("积分档位文案缺失，本行为积分已计入但不回复")
            return False
        return self._integral_format_and_reply(copy_list, data, variables)

    def _integral_gain_announce(self, ctx, data):
        """积分获得播报统一门（2026-11-19 积分记录前移批次：ctx 版）。

        播报段与记分段分离后，本方法由限入后挂载点消费 ctx 调用
        （integral_sign_consume / integral_announce_if_scored）——挂载点已在
        通过限入之后（与答谢/念弹幕同层级），只有通过限入的事件才播报积分
        获得文案（被限入过滤的事件仅记分不播报，避免每条积分记录都播报）。

        统一语义（用户裁决，2026-11-19 播报开关统管批次确立、本批次 ctx 化）：
        开启=播报一次积分获得文案（档位文案优先：sign/gift/entrance 走 ctx.blocks
        档位选择，follow 走 ctx.copy_list 平铺文案；档位文案缺失时用内置默认文案
        兜底——2026-11-19 播报文案收敛批次：播报文案独立配置项退役）；关闭=零积分
        播报（答谢照旧，由挂载点返回值判定）。

        Returns:
            bool: 播报是否实际发生（挂载点答谢抑制判定依据）
        """
        try:
            if not self.my_handle.config.get("integral", ctx.module, "broadcast"):
                return False
            # 档位文案优先：档位表选择播报（sign/gift/entrance）
            if ctx.blocks and self._integral_tier_reply(ctx.blocks, ctx.interval_key, ctx.metric_value, data, ctx.variables):
                return True
            # 平铺文案兜底（follow：无档位路径的档位文案）
            if ctx.copy_list and self._integral_format_and_reply(ctx.copy_list, data, ctx.variables):
                return True
            # 再兜底：文案缺失/未命中时用内置默认文案回退（2026-11-19 播报文案收敛批次）
            return self._integral_broadcast(ctx.module, data)
        except Exception:
            logger.error(traceback.format_exc())
            logger.error(f"[积分播报] {ctx.module} 获得播报统一门异常（积分已计入，播报缺失不影响主流程）")
            return False

    def _integral_broadcast(self, module, data):
        """积分累计播报（2026-11-17 积分播报批次；2026-11-19 播报文案收敛批次起
        仅承担内置默认文案兜底播报）：积分累计成功（写库成功且未被限频拦截）后按
        模块 broadcast 开关判定——开启则以内置默认播报文案组装播报（{username}/
        {integral} 变量填充，{integral}=本次累计后的当前总积分，取自写库后的最新
        行），复用 _integral_reply 通道入队（type=comment，与查询回复同 type/权重
        口径）。档位文案/平铺文案优先级由 _integral_gain_announce 统一门承担，
        本方法仅在文案链全空时作为兜底被调用。开关关闭（默认 False）/总积分查询
        失败/变量填充失败均静默跳过（播报为 best-effort，不影响积分主流程）。

        2026-11-19 积分记录前移批次：调用方已收敛为 _integral_gain_announce 统一门
        （挂载点消费 ctx），写库时序由 ctx.wait 保证（播报侧必然在写库后执行）；
        True=本事件播报实际发生（文案已入队），False=未播报（开关关/总积分查询
        失败/变量填充失败/异常）——挂载点据此判定答谢抑制。

        Args:
            module (str): 积分模块名（sign/gift/entrance/follow）
            data (dict): 行为数据（platform/username/uid 等）

        Returns:
            bool: 播报是否实际发生
        """
        try:
            enabled = self.my_handle.config.get("integral", module, "broadcast")
            if not enabled:
                return False  # 开关缺省/关闭：保持现状不播报（只写库）
            copy_template = _INTEGRAL_BROADCAST_DEFAULT_COPY.get(module)
            if not copy_template:
                return False

            platform, username, uid = self._integral_identity(data)
            row = self._integral_fetch_row(platform, username, uid)
            if row is None:
                # 累计后总积分取不到（库瞬时不可达等）：跳过播报（best-effort）
                logger.warning(f"[积分播报] {module} 累计后总积分查询失败，跳过播报：{username}")
                return False
            variables = {
                "username": self._integral_display_name(username),
                "integral": int(row[0] or 0),
            }
            result = self.my_handle.common.get_random_str_in_list_and_format(
                None, [str(copy_template)], variables)
            content = result.get("content") if result and result.get("ret") == 0 else None
            if not content:
                logger.warning(f"[积分播报] {module} 播报文案变量替换失败，跳过播报：{username}")
                return False
            self._integral_reply(data, content)
            return True
        except Exception:
            # CAP6 partial：积分已计入，播报失败 log 记录不算失败
            logger.error(traceback.format_exc())
            logger.error("[积分播报] 播报失败（积分已计入，播报缺失不影响主流程）")
            return False

    def _integral_sign_handle(self, data, ctx):
        """签到记分段（2026-11-19 积分记录前移批次）：弹幕命中签到命令词 → UPSERT
        计分（sign_num 自增）。播报上下文写入 ctx（档位文案/变量），播报由限入后
        消费点（integral_sign_consume）按 broadcast 开关执行。"""
        enable = self.my_handle.config.get("integral", "sign", "enable")
        if enable is None:
            self._integral_warn_once("integral.sign.enable", "积分配置缺少 integral.sign.enable，按默认开启处理")
            enable = True
        if not enable:
            return False

        content = str(data.get("content", "") or "").strip()
        # 命令词精确匹配（避免「签到啦」等前缀弹幕误触发计分回复）；词表解析与
        # 入口预匹配共用 _integral_sign_cmds（热载一致性）
        if content not in self._integral_sign_cmds():
            return False

        platform, username, uid = self._integral_identity(data)
        if not username:
            return False

        row = self._integral_fetch_row(platform, username, uid)
        now = datetime.now()
        # 固定时间窗口（自然日，2026-11-19 积分窗口语义批次，替代原 24h 滚动限频）：
        # 门卫 sign_num>0——上次签到真实发生过才看 last_sign_ts（排除非签到事件
        # fresh INSERT 写入的 now 占位值）。last_sign_ts 与当前时刻同属一个自然日
        # （本地时区 date() 相同）即拦截，次日 0 点起重新可计；NULL/解析失败=从未
        # 计分（fail-open 放行）。窗口内静默拦截：不计分、不写库、不播报（view/sign
        # 次数与积分同步不动，保持「总打卡次数=计分次数」口径）。记分段标记
        # ctx.blocked，消费点返回 True=该弹幕已被积分链消费，不再落入 LLM/助播链。
        if row and int(row[2] or 0) > 0 and same_day_active(row[4], now):
            logger.info(f"[积分] 用户 {username} 签到当日已计分（自然日窗口），本次不计分")
            ctx.blocked = True
            return True

        old_sign_num = int(row[2]) if row else 0
        new_sign_num = old_sign_num + 1

        # 积分按档位取值（D-17）：签到档位 metric=累计签到次数
        blocks = self._integral_tier_blocks("sign")
        block = match_tier_block(blocks, "sign_num_interval", new_sign_num)
        flat_points = self.my_handle.config.get("integral", "sign", "get_integral")
        if flat_points is None:
            flat_points = 1
            self._integral_warn_once("integral.sign.get_integral", "积分配置缺少 integral.sign.get_integral，使用默认值 1")
        points = int(block["get_integral"]) if (block is not None and block.get("get_integral") is not None) else int(flat_points)

        args = (platform, username, uid, points, 0, 1, now, 0, now, None, None)
        if not self._integral_db_write(INTEGRAL_UPSERT_SQL, args):
            # CAP6：写库失败不中断直播主流程——返回 False（状态条告警标记），弹幕继续走常规链路
            logger.error(f"签到积分写库失败（已重试 {INTEGRAL_DB_MAX_ATTEMPTS} 次），本次积分未计入：{username}")
            return False

        # 记分段完成：播报上下文入 ctx（限入后消费点判定 broadcast 开关再播报，
        # 档位文案优先/内置默认文案兜底由 _integral_gain_announce 统一门承担）
        ctx.scored = True
        ctx.blocks = blocks
        ctx.interval_key = "sign_num_interval"
        ctx.metric_value = new_sign_num
        ctx.variables = {
            "username": username,
            "get_integral": points,
            "sign_num": new_sign_num,
        }
        return True

    def _integral_gift_handle(self, data, ctx):
        """礼物记分段（2026-11-19 积分记录前移批次）：积分=int(比例×礼物总价)
        （显式取整，规则进 D-20）。播报上下文写入 ctx，播报由限入后挂载点消费。"""
        enable = self.my_handle.config.get("integral", "gift", "enable")
        if enable is None:
            self._integral_warn_once("integral.gift.enable", "积分配置缺少 integral.gift.enable，按默认开启处理")
            enable = True
        if not enable:
            return False

        platform, username, uid = self._integral_identity(data)
        if not username:
            return False

        total_price = float(data.get("total_price", 0) or 0)

        # 积分按档位取值（D-17）：礼物档位 metric=本次礼物价值；档位可覆盖比例/绝对分
        blocks = self._integral_tier_blocks("gift")
        block = match_tier_block(blocks, "gift_price_interval", total_price)
        proportion = self.my_handle.config.get("integral", "gift", "get_integral_proportion")
        if proportion is None:
            proportion = 10.0
            self._integral_warn_once("integral.gift.get_integral_proportion",
                                     "积分配置缺少 integral.gift.get_integral_proportion，使用默认比例 10.0")
        points = resolve_gift_points(block, proportion, total_price)

        now = datetime.now()
        # 非签到事件 last_sign_ts 传 now 占位（UPSERT CASE 不消费；存量表该列
        # NOT NULL，fresh INSERT 不可为 None）；last_entrance_ts/last_follow_ts
        # 传 None（可空列）
        args = (platform, username, uid, points, 0, 0, now, total_price, now, None, None)
        if not self._integral_db_write(INTEGRAL_UPSERT_SQL, args):
            logger.error(f"礼物积分写库失败（已重试 {INTEGRAL_DB_MAX_ATTEMPTS} 次），本次积分未计入：{username}")
            return False

        ctx.scored = True
        ctx.blocks = blocks
        ctx.interval_key = "gift_price_interval"
        ctx.metric_value = total_price
        ctx.variables = {
            "username": self._integral_display_name(username),
            "gift_name": data.get("gift_name", "礼物"),
            "gift_num": data.get("gift_num", data.get("num", 1)),
            "unit_price": data.get("unit_price", 0),
            "total_price": total_price,
            "get_integral": points,
        }
        return True

    def _integral_entrance_handle(self, data, ctx):
        """入场记分段（2026-11-19 积分记录前移批次）：view_num（计分入场次数，同
        自然日已计分则不计）+1，积分按入场次数档位累加。播报上下文写入 ctx。"""
        enable = self.my_handle.config.get("integral", "entrance", "enable")
        if enable is None:
            self._integral_warn_once("integral.entrance.enable", "积分配置缺少 integral.entrance.enable，按默认开启处理")
            enable = True
        if not enable:
            return False

        platform, username, uid = self._integral_identity(data)
        if not username:
            return False

        row = self._integral_fetch_row(platform, username, uid)
        now = datetime.now()
        # 固定时间窗口（自然日，2026-11-19 积分窗口语义批次，替代原 24h 滚动限频）：
        # 门卫 view_num>0——上次入场计分真实发生过才看 last_entrance_ts。同自然日
        # （本地时区 date() 相同）已计即拦截，次日 0 点起重新可计；NULL=迁移前存量
        # /从未计分（fail-open 放行）。窗口内静默拦截：不计分、不写库（view_num 即
        # 「总获得积分的进场次数」，与 {entrance_num} 变量口径一致）、不播报。
        if row and int(row[1] or 0) > 0 and same_day_active(row[5], now):
            logger.info(f"[积分] 用户 {username} 入场当日已计分（自然日窗口），本次不计分")
            ctx.blocked = True
            return True

        old_view_num = int(row[1]) if row else 0
        new_view_num = old_view_num + 1

        # 积分按档位取值（D-17）：入场档位 metric=累计入场（观看）次数
        blocks = self._integral_tier_blocks("entrance")
        block = match_tier_block(blocks, "entrance_num_interval", new_view_num)
        flat_points = self.my_handle.config.get("integral", "entrance", "get_integral")
        if flat_points is None:
            flat_points = 1
            self._integral_warn_once("integral.entrance.get_integral", "积分配置缺少 integral.entrance.get_integral，使用默认值 1")
        points = int(block["get_integral"]) if (block is not None and block.get("get_integral") is not None) else int(flat_points)

        args = (platform, username, uid, points, 1, 0, now, 0, now, now, None)
        if not self._integral_db_write(INTEGRAL_UPSERT_SQL, args):
            logger.error(f"入场积分写库失败（已重试 {INTEGRAL_DB_MAX_ATTEMPTS} 次），本次积分未计入：{username}")
            return False

        ctx.scored = True
        ctx.blocks = blocks
        ctx.interval_key = "entrance_num_interval"
        ctx.metric_value = new_view_num
        ctx.variables = {
            "username": self._integral_display_name(username),
            "get_integral": points,
            "entrance_num": new_view_num,
        }
        return True

    def _integral_follow_handle(self, data, ctx):
        """关注记分段（2026-11-19 积分记录前移批次，新增规则键缺键走安全默认仅告警
        一次）。播报上下文写入 ctx（follow 无档位路径，ctx.blocks=None → 统一门走
        平铺文案/内置默认文案兜底）。"""
        platform, username, uid = self._integral_identity(data)
        if not username:
            return False

        enable = self.my_handle.config.get("integral", "follow", "enable")
        if enable is None:
            self._integral_warn_once("integral.follow.enable",
                                     "积分配置缺少 integral.follow 节（新增规则键），按默认开启处理")
            enable = True
        if not enable:
            return False

        points = self.my_handle.config.get("integral", "follow", "get_integral")
        if points is None:
            points = 1
            self._integral_warn_once("integral.follow.get_integral",
                                     "积分配置缺少 integral.follow.get_integral，使用默认值 1")
        points = int(points)

        # follow 档位文案（平铺列表，无档位区间）：作为统一门「档位文案优先」的
        # 首选兜底——broadcast 开启时优先播报本文案；缺失（None）时统一门回退
        # 内置默认文案（2026-11-19 积分记录前移批次：follow 纳入统一门，原「档位
        # 回复不受开关门控」遗留语义收敛；2026-11-19 播报文案收敛批次：兜底收敛为
        # 内置默认文案）
        copy_list = as_str_list(self.my_handle.config.get("integral", "follow", "copywriting"))
        if not copy_list:
            self._integral_warn_once("integral.follow.copywriting",
                                     "积分配置缺少 integral.follow.copywriting，播报回退内置默认文案")
            copy_list = None

        now = datetime.now()
        # 一生一次（2026-11-19 积分窗口语义批次，用户裁决；收敛原 2026-11-16 批次的
        # 24h 滚动限频「关注与签到/入场同口径」语义）：last_follow_ts 非 NULL 即拦截
        # ——取关后重新关注永不重得；NULL=迁移前存量/从未计分（fail-open 放行一次）。
        # 静默拦截：不计分、不写库、不播报。
        row = self._integral_fetch_row(platform, username, uid)
        if row and row[6] is not None:
            logger.info(f"[积分] 用户 {username} 关注已计过分（一生一次），本次不计分")
            ctx.blocked = True
            return True

        # 列占位语义同礼物：last_sign_ts 传 now 占位（UPSERT CASE 不消费），
        # last_entrance_ts/last_follow_ts 传 None（可空列，仅对应行为覆盖）
        args = (platform, username, uid, points, 0, 0, now, 0, now, None, now)
        if not self._integral_db_write(INTEGRAL_UPSERT_SQL, args):
            logger.error(f"关注积分写库失败（已重试 {INTEGRAL_DB_MAX_ATTEMPTS} 次），本次积分未计入：{username}")
            return False

        ctx.scored = True
        ctx.blocks = None  # follow 无档位路径：统一门走 copy_list/内置默认文案兜底
        ctx.interval_key = None
        ctx.metric_value = None
        ctx.variables = {
            "username": self._integral_display_name(username),
            "get_integral": points,
        }
        ctx.copy_list = copy_list
        return True

    def _integral_query_handle(self, data, hub_result=None):
        """查询回复链路：命中查询命令 → SELECT 积分 → 文案回复；无记录回复「暂无积分」（D-12）。

        hub_result 非 None=中枢已判定查询命中（跳过 enable+命令词重复匹配）。"""
        query_cfg = self.my_handle.config.get("integral", "crud", "query") or {}
        enable = query_cfg.get("enable")
        if enable is None:
            enable = True
        if not enable:
            return False

        content = str(data.get("content", "") or "").strip()
        # 审查修复（发布批次）：缺键告警提到 hub 守卫外（同 _integral_sign_handle）
        cmds = as_str_list(query_cfg.get("cmd"))
        if not cmds:
            cmds = ["我的积分", "查询积分"]
            self._integral_warn_once("integral.crud.query.cmd", "积分配置缺少 integral.crud.query.cmd，使用默认查询命令词：我的积分/查询积分")
        if hub_result is None:
            if content not in cmds:
                return False

        platform, username, uid = self._integral_identity(data)
        if not username:
            return False

        variables = {"username": self._integral_display_name(username)}
        # 查询为只读链路（无写库定序问题）；先探活区分「库不可达」与「无记录」
        # （CAP6/DX：查询失败回复通用失败文案，不静默）
        if not self._integral_db_probe():
            self._integral_format_and_reply([_DEFAULT_QUERY_ERROR_COPY], data, variables)
            return True

        row = self._integral_fetch_row(platform, username, uid)
        if row is None:
            # D-12：无记录用户回复「暂无积分」分支文案（不静默）
            copy_list = as_str_list(query_cfg.get("no_record_copywriting")) or [_DEFAULT_QUERY_NO_RECORD_COPY]
            variables["integral"] = 0
        else:
            copy_list = as_str_list(query_cfg.get("copywriting")) or ["{username}，您当前的积分是{integral}"]
            variables["integral"] = int(row[0])

        self._integral_format_and_reply(copy_list, data, variables)
        return True
    
    # ---------------- 按键映射（T5 迁移恢复：源=my_handle.py.backup:2225-2520，T-c 四类对照后适配） ----------------

    # S-1 串口安全：全局+每用户滑动窗口限速 + 同句去重
    _serial_rate_window = None  # 类级 deque：全局窗口
    _serial_user_windows = None  # 类级 dict：每用户窗口
    _serial_last_content = None  # 同句去重：最近一次串口触发内容


    def _serial_rate_allow(self, username: str) -> bool:
        """S-1 限速：全局 key_mapping.serial_rate_limit_per_min（默认 6）+
        每用户 serial_per_user_limit_per_min（默认 2），超限拒绝串口触发。"""
        import time as _time
        now = _time.time()
        if FeatureHandler._serial_rate_window is None:
            FeatureHandler._serial_rate_window = deque()
            FeatureHandler._serial_user_windows = {}
        window = FeatureHandler._serial_rate_window
        window.append(now)
        while window and now - window[0] > 60:
            window.popleft()
        user_windows = FeatureHandler._serial_user_windows.setdefault(username, deque())
        user_windows.append(now)
        while user_windows and now - user_windows[0] > 60:
            user_windows.popleft()
        try:
            global_limit = int(self.my_handle.config.get("key_mapping", "serial_rate_limit_per_min") or 6)
            user_limit = int(self.my_handle.config.get("key_mapping", "serial_per_user_limit_per_min") or 2)
        except (TypeError, ValueError):
            global_limit, user_limit = 6, 2
        if len(window) > global_limit:
            logger.warning(f"S-1 串口限速：全局每分钟超 {global_limit} 次，拒绝触发（user={username}）")
            return False
        if len(user_windows) > user_limit:
            logger.warning(f"S-1 串口限速：用户 {username} 每分钟超 {user_limit} 次，拒绝触发")
            return False
        return True

    def _serial_send(self, key_mapping_config: dict, data: dict):
        """串口触发（S-1 限速+同句去重；asyncio 安全执行——T-c 适配点④）。

        2026-10-31 审查批次：①（F2）serial_send_data 空/全空白行提前返回
        None（原 random.choice([]) IndexError 落外层 traceback）；②（F3）同句
        去重限定弹幕/回复源——礼物载荷无 content，原实现连续同礼物仅首个触发、
        其余被误判"同句"静默吞掉（与全面战争类连送玩法冲突，刷屏由限速承担）。
        """
        username = str(data.get("username", ""))
        serial_pool = [str(item).strip() for item in (key_mapping_config.get("serial_send_data") or []) if str(item).strip()]
        if not serial_pool:
            logger.debug("串口触发跳过：配置组未填写串口发送内容")
            return None
        tmp = random.choice(serial_pool)
        if not tmp:
            return None
        tmp = self.my_handle.common.brackets_text_randomize(tmp)
        data_json = {
            "username": username,
            "gift_name": data.get("gift_name", ""),
            "gift_num": data.get("num", ""),
            "unit_price": data.get("unit_price", ""),
            "total_price": data.get("total_price", ""),
            "cur_time": self.my_handle.common.get_bj_time(5),
        }
        tmp = self.my_handle.common.dynamic_variable_replacement(tmp, data_json)

        # S-1 同句去重：同一弹幕内容不重复触发串口（仅弹幕/回复源——礼物无 content）
        if data.get("content") is not None and FeatureHandler._serial_last_content == tmp and data.get("content") == getattr(self, "_serial_last_source", None):
            logger.debug(f"S-1 同句去重：{tmp} 已触发过，跳过")
            return None

        if not self._serial_rate_allow(username):
            return None

        serial_name = key_mapping_config.get("serial_name", "")
        serial_config = None
        for cfg_item in self.my_handle.config.get("serial", "config") or []:
            if cfg_item.get("serial_name") == serial_name:
                serial_config = cfg_item
                break
        if not serial_config:
            logger.error(f"获取串口名：{serial_name} 的配置信息失败，请到 串口 页面检查配置是否正确！")
            return None

        async def _connect_and_send():
            from utils.serial_manager_instance import get_serial_manager
            manager = get_serial_manager()
            await manager.connect(serial_name, int(serial_config["baudrate"]))
            return await manager.send_data(serial_name, tmp, serial_config.get("serial_data_type", "ascii"))

        # T-c 适配点④：asyncio.run 在事件循环线程内会 RuntimeError——同步线程链（Timer）安全，
        # 仍以 try/except 防御性处理
        try:
            import asyncio
            resp_json = asyncio.run(_connect_and_send())
            logger.info(f"【触发按键映射】触发串口：{tmp}，{resp_json.get('msg', resp_json)}")
            FeatureHandler._serial_last_content = tmp
            self._serial_last_source = data.get("content")
            return tmp
        except RuntimeError as e:
            logger.error(f"串口发送失败（事件循环冲突）：{e}")
            return None
        except Exception as e:
            logger.error(f"串口发送失败（pyserial 缺失或设备不可达——启用串口触发需 pip install pyserial）：{e}")
            return None

    def _trigger_key_press(self, key_mapping_config: dict, data: dict):
        """按键触发（pyautogui 延迟导入——未安装时降级警告，T-c 适配点②）。

        2026-10-31 审查批次（F4）：空 keys（未填/全空白行）返回 None——原实现
        空转后仍返回 True 占位，once 开启时阻断同组串口触发。
        """
        try:
            import pyautogui
        except ImportError:
            logger.warning("按键触发需要 pyautogui（pip install pyautogui），当前未安装，跳过本次按键模拟")
            return None
        keys = [str(key).strip() for key in (key_mapping_config.get("keys") or []) if str(key).strip()]
        if not keys:
            return None
        for key in keys:
            pyautogui.keyDown(key)
        for key in keys:
            pyautogui.keyUp(key)
        logger.info(f"【触发按键映射】按键：{keys}")
        return True

    def key_mapping_handle(self, type, data, hub_result=None):
        """
        按键映射处理（T5 迁移恢复）

        2026-10-25 识别中枢改造：hub_result 非 None=中枢已匹配命中组
        （礼物分支信任 hub_result.keymap_gift_groups、文本分支信任
        hub_result.keymap_groups，直接逐组分派执行）；None=自行匹配
        （直调/既有测试兼容）。

        Args:
            type (str): 数据来源类型（弹幕/回复/礼物）
            data (dict): 平台侧传入的 data 数据
            hub_result (KeywordResult | None): 识别中枢结果

        Returns:
            bool: 是否正常触发了按键映射事件
        """
        flag = False
        try:
            if not self.my_handle.config.get("key_mapping", "enable"):
                return False

            def trigger_dispatch(trigger_type: str, key_mapping_config: dict, matched_text: str, source: str) -> bool:
                """按 trigger_type 分派（T-c 适配点①：键面 f"{prefix}_single_sentence_trigger_once"，无 _enable 后缀）。

                2026-10-24 精简：文案/本地音频/图片三路触发已移除，仅保留按键+串口。
                2026-10-31 审查批次（F1 来源区分恢复）：原实现 keyword_handle_trigger/
                gift_handle_trigger 双分派各自门控来源——弹幕/回复源仅 关键词|关键词+礼物
                生效、礼物源仅 礼物|关键词+礼物 生效；T5 迁移合并单函数后丢失来源区分
                （按键触发类型=礼物 时弹幕关键词误触按键、=关键词 时礼物误触），现恢复。
                """
                handlers_map = {
                    "key_trigger_type": lambda: self._trigger_key_press(key_mapping_config, data),
                    "serial_trigger_type": lambda: self._serial_send(key_mapping_config, data),
                }
                trigger_mode = self.my_handle.config.get("key_mapping", trigger_type)
                allowed_modes = ("礼物", "关键词+礼物") if source == "礼物" else ("关键词", "关键词+礼物")
                if trigger_mode not in allowed_modes:
                    return False
                logger.info(f"【触发按键映射】匹配：{matched_text}，类型：{trigger_type}，模式：{trigger_mode}")
                executed = handlers_map[trigger_type]()  # 降级（依赖缺失）返回 False
                if not executed:
                    return False  # 未实际执行 → 继续尝试下一触发器
                # 2026-10-24 修复：flag 为外层聚合变量（原实现缺 nonlocal，赋值
                # 落在闭包局部，外层永远读不到），语义=本句确实触发过动作
                nonlocal flag
                flag = True
                # once 语义：实际命中才终止后续匹配（键面适配：config 无 _enable 后缀，双键面兼容）
                prefix = trigger_type.split("_")[0]
                once = self.my_handle.config.get("key_mapping", f"{prefix}_single_sentence_trigger_once")
                if once is None:
                    once = self.my_handle.config.get("key_mapping", f"{prefix}_single_sentence_trigger_once_enable")
                return bool(once)

            key_mapping_configs = self.my_handle.config.get("key_mapping", "config") or []

            if "gift_name" in data:
                # 礼物触发：礼物名精确匹配（2026-10-24 修复：原实现 flag=True
                # 无条件置位——降级未执行也返回 True 致弹幕被静默吞掉；
                # 现由 trigger_dispatch 按实际执行聚合）
                if hub_result is not None:
                    # 中枢已匹配：逐组分派（2026-10-25 中枢接线，gift_handle 生产链恢复）
                    for key_mapping_config, matched_text in hub_result.keymap_gift_groups:
                        for trigger in self._KEYMAP_TRIGGERS:
                            if trigger_dispatch(trigger, key_mapping_config, matched_text, "礼物"):
                                return True
                    return flag
                for key_mapping_config in key_mapping_configs:
                    for gift in key_mapping_config.get("gift") or []:
                        if gift == data["gift_name"]:
                            for trigger in self._KEYMAP_TRIGGERS:
                                if trigger_dispatch(trigger, key_mapping_config, gift, "礼物"):
                                    return True
                return flag

            content = str(data.get("content", ""))
            start_cmd = self.my_handle.config.get("key_mapping", "start_cmd")
            if start_cmd and content.startswith(start_cmd):
                content = content[len(start_cmd):]

            if hub_result is not None:
                # 中枢已匹配（弹幕型）：命中组平铺逐条分派，once 语义由 trigger_dispatch 返回值保持
                for key_mapping_config, matched_text in hub_result.keymap_groups:
                    for trigger in self._KEYMAP_TRIGGERS:
                        if trigger_dispatch(trigger, key_mapping_config, matched_text, type):
                            return True
                return flag

            for key_mapping_config in key_mapping_configs:
                try:
                    similarity = float(key_mapping_config.get("similarity", 1))
                except (TypeError, ValueError):
                    similarity = 1.0
                for keyword in key_mapping_config.get("keywords") or []:
                    matched = False
                    if type == "弹幕":
                        import difflib
                        ratio = difflib.SequenceMatcher(None, content, keyword).ratio()
                        matched = ratio >= similarity
                    elif type == "回复":
                        matched = keyword in content

                    if matched:
                        for trigger in self._KEYMAP_TRIGGERS:
                            if trigger_dispatch(trigger, key_mapping_config, keyword, type):
                                return True
            return flag
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"【触发按键映射】错误：{e}")
            return False

    def blacklist_handle(self, data):
        """
        黑名单处理（T7 接线恢复：键面对齐 UI 写入键 filter.blacklist.username）

        S-2 匹配语义：平台 UID 优先，其次 NFKC+去全部空白+casefold 规范化匹配
        （防全角/零宽字符/首尾空格/大小写绕过）。

        2026-11-17 热切机制批次：名单值每事件实时读（改名单/开关即时生效不变），
        规范化集合按「签名比对+变更才重建」缓存——高频路径（每弹幕）此前全表
        重算 NFKC/casefold（名单数百人 × 每条弹幕线性放大）；签名=原始条目
        元组，内容变化（含换行名单重排）即失效重建。

        Args:
            data (dict): 数据（含 username，可能含 uid）

        Returns:
            bool: 是否在黑名单中
        """
        try:
            # 启用门控（2026-10-31 黑名单审查批次修复断链）：二级菜单开关
            # （enable_paths.py 注册 blacklist → filter.blacklist.enable）此前
            # 后端零消费——关了开关名单非空仍拦截。语义：显式 false=关闭；
            # 缺键/None 保持开启（存量配置无此键时不回退旧行为）。
            if self.my_handle.config.get("filter", "blacklist", "enable") is False:
                return False
            # 键面对齐：前端 blacklist tab 写 filter.blacklist.username（换行分隔 textarea）
            raw_list = self.my_handle.config.get("filter", "blacklist", "username")
            if isinstance(raw_list, str):
                entries = [item.strip() for item in raw_list.splitlines() if item.strip()]
            elif isinstance(raw_list, list):
                entries = [str(item).strip() for item in raw_list if str(item).strip()]
            else:
                return False
            if not entries:
                return False  # 空名单=功能关闭（UI 无独立开关）

            # 签名比对+变更才重建（2026-11-17 热切机制批次）：签名命中直接复用
            # 上次规范化集合，未命中重建并更新缓存
            sig = tuple(entries)
            if FeatureHandler._BLACKLIST_SIG != sig or FeatureHandler._BLACKLIST_SET is None:
                FeatureHandler._BLACKLIST_SET = {
                    self._normalize_blacklist_entry(e) for e in entries}
                FeatureHandler._BLACKLIST_SIG = sig
            normalized_entries = FeatureHandler._BLACKLIST_SET

            # UID 优先匹配（弹幕链路载荷含 uid 时）
            uid = data.get("uid")
            if uid and str(uid).strip() and self._normalize_blacklist_entry(str(uid)) in normalized_entries:
                logger.info(f"用户 uid={uid} 在黑名单中（UID 匹配），拦截")
                return True

            # 用户名规范化匹配（S-2：防全角/零宽/空白/大小写绕过）
            username = str(data.get("username", ""))
            if self._normalize_blacklist_entry(username) in normalized_entries:
                logger.info(f"用户 {username} 在黑名单中（规范化匹配），拦截")
                return True

            return False
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"黑名单处理失败：{e}")
            return False

    @staticmethod
    def _normalize_blacklist_entry(s: str) -> str:
        """S-2 规范化：NFKC（全角→半角等）→ 去全部空白（含零宽字符）→ casefold。"""
        import unicodedata
        normalized = unicodedata.normalize("NFKC", str(s))
        normalized = "".join(ch for ch in normalized if not ch.isspace() and not unicodedata.category(ch) == "Cf")
        return normalized.casefold()
    
