"""
音频合成管理模块 - 管理TTS合成、变声等功能
"""

import asyncio
import aiohttp
import math
import os
import random
import shutil
import threading
import time
import traceback
from copy import deepcopy
from ..my_log import logger
from ..realface_realtime import is_realface_active
from .vocal_silences import silences_path_for as _silences_path_for
from .queue_manager import QueueMixin
from .vocal_silences import load_silences as _load_silences
from .vocal_silences import compute_silences as _vs_compute
from .vocal_silences import write_silences_file as _vs_write
from ..realface_realtime import is_realface_active
from ..audio_handle.tts_params import clamp_speed_factor
from .. import alarm_notifier
from ..config import Config


class SynthesisMixin:
    """音频合成管理Mixin类"""

    # 配置热同步（2026-10-29 实测修复）：webui 与 main 各持内存副本且互不同步
    # （config_watcher 未接线，platform_config.py 同款结论）——用户在 TTS 页改
    # 参考文本/关闭无参考文本模式/换参考音频后，弹幕链永远读进程启动快照，合成
    # 仍用旧参考音频+旧转写（实测：降级重试打出旧参考文本"マスター…"）。
    # mtime 门控惰性重载：文件未变仅 os.stat 零开销；变化才 Config.reload
    # （类缓存刷新，进程内全部 Config 实例可见，与测试链 reload_config 同语义）。
    _disk_config_mtime_seen = 0.0

    def _sync_config_from_disk(self):
        """弹幕链合成入口的配置热同步（mtime 门控，未变化零开销）。"""
        try:
            mtime = os.path.getmtime(self.config_path)
        except OSError:
            return
        if mtime == SynthesisMixin._disk_config_mtime_seen:
            return
        SynthesisMixin._disk_config_mtime_seen = mtime
        if Config.reload(str(self.config_path)):
            logger.info("[config] 检测到 config.json 变化，合成链已热重载")
    
    # #4 双 worker 并行合成（2026-11-25 用户裁决）：GPT-SoVITS 串行 1.5-3s/条
    # 是洪峰场景全链天花板，背压门只能延迟不能提速；song 切片预合成已证明
    # 并行可行。GPU 信号量控制 TTS 并发上限=worker 数；类级 asyncio.Semaphore
    # （Python 3.10+ 不绑事件循环，runtime312 安全）。在途合成计数落在
    # QueueMixin（queue_manager 不能反向 import 本模块）。
    _synth_gpu_sem = asyncio.Semaphore(2)

    # 空队列等待轮询步长（2026-11-25 双 worker 冻结回归修复）：worker 在事件
    # 循环线程内不得同步阻塞等新消息（见 _synth_worker 空队列分支注释）——
    # 50ms 轮询相对 1.5-3s 的合成耗时无感。
    _SYNTH_IDLE_POLL_S = 0.05

    async def message_queue_thread(self):
        """音频合成消息队列线程（2026-11-25 用户裁决#4：双 worker 并行合成
        ——出队在 message_queue_lock 内互斥，合成经 _synth_gpu_sem 控并发，
        门控/登记/flush 均幂等可重入）。"""
        logger.info("创建音频合成消息队列线程（双 worker 并行合成）")
        await asyncio.gather(*[asyncio.create_task(self._synth_worker(i))
                               for i in range(2)])

    async def _synth_worker(self, _worker_id=0):
        """合成 worker 循环（原 message_queue_thread 主体，双 worker 并行运行；
        2026-12-18 D′ 双 GSV 实例退役——两 worker 共用单引擎，合成被互斥锁
        串行化，并行语义仅对无锁引擎（edge-tts 等）保留）"""
        while True:  # 无限循环，直到队列为空时退出
            try:
                # 获取线程锁，避免同时操作
                # 出队（2026-11-16 消费回传背压批次：合成背压门——pop 前锁外
                # 判定队首条目豁免与待播放队列深度，门控期等消费出队回执唤醒，
                # 见 QueueMixin.synth_gate_wait_s；队首在等待窗口内可能变为
                # 豁免条目——每轮重 peek 重判）
                while True:
                    with self.message_queue_lock:
                        message = self.message_queue[0] if self.message_queue else None  # peek：门控判定用
                    if message is None:
                        # 空队列等待（2026-11-25 双 worker 冻结回归修复）：不得在
                        # 事件循环线程内同步阻塞等待（threading Condition.wait()
                        # 无超时冻结整个主循环——实测：队列收尾时空等 worker 冻结
                        # 循环，另一 worker 在飞合成的 to_thread 完成回执被扣住，
                        # 末段入库推迟至下一条消息 notify（log5 实测 17s），无后
                        # 续触发则永不入库=文案末句不播）——改异步短轮询；
                        # message_queue_not_empty.notify() 保留（对纯线程调用方
                        # 仍有效），轮询兜底保证必然推进
                        await asyncio.sleep(self._SYNTH_IDLE_POLL_S)
                        continue
                    # 链槽位阻塞与跳过（2026-11-28 设计规格 G1·编组完整性）：
                    # 存在活跃链预留（念白已处理、链回复未收口）且队首不是本
                    # 链成员 → 其它编组不得被 pop（设计重点1：链流程完成前更高
                    # 权重消息不能进入处理流程）。队首被阻塞时锁内扫描优先 pop
                    # 链回复条目（防双 worker 全阻塞死锁：两 worker 都拿到被阻
                    # 塞条目时链回复无人 pop=永久等待——跳过逻辑保证链推进）；
                    # 链回复未入队（LLM 生成中）→ 短轮询等链收口。TTL 120s 惰性
                    # 清理兜底 LLM 挂起（退化允许插队，不永久阻塞）。
                    if isinstance(message, dict) and QueueMixin._chain_slot:
                        _now_ts = time.monotonic()
                        for _k in [k for k, ts in QueueMixin._chain_slot.items()
                                   if _now_ts - ts > QueueMixin._CHAIN_SLOT_TTL_S]:
                            QueueMixin._chain_slot.pop(_k, None)
                        # 死链即时清理（2026-11-29 log20 实证修复）：链收口续期
                        # 为流式多分句设计（分句间链保持），但编组占位化后链
                        # 回复单条收口即完结——死链槽阻塞所有后续编组 pop 长达
                        # _CHAIN_SLOT_TTL_S=120s（log20 铁证：19:16:44 链收口 →
                        # 19:18:44 TTL 到期才恢复，期间 gift/念白/回复/entrance
                        # 全部堆积零消费；连续弹幕链叠加多个 120s 窗口=用户感知
                        # 「静默超 5 分钟」）。活链判定：队列存在同链成员 ∨ 同
                        # 链 LLM 在途（mark_llm_inflight 键=reply_link，流式
                        # 分句产出中链保持）；死链（两者皆无）即时清理，不等
                        # TTL。TTL 兜底保留——LLM 挂起场景在途键仍在=活链，
                        # 挂死由 TTL 强制清理。
                        try:
                            with self.message_queue_lock:
                                _mq_links = {it.get("reply_link")
                                             for it in self.message_queue
                                             if isinstance(it, dict)
                                             and it.get("reply_link")}
                        except Exception:
                            _mq_links = set()
                        for _k in list(QueueMixin._chain_slot.keys()):
                            if (_k not in _mq_links
                                    and _k not in QueueMixin._llm_inflight):
                                QueueMixin._chain_slot.pop(_k, None)
                    if (isinstance(message, dict) and QueueMixin._chain_slot
                            and message.get("reply_link") not in QueueMixin._chain_slot):
                        _me_link = message.get("reply_link")
                        with self.message_queue_lock:
                            _chain_idx = next(
                                (i for i, it in enumerate(self.message_queue)
                                 if isinstance(it, dict)
                                 and it.get("reply_link") in QueueMixin._chain_slot),
                                None)
                            if _chain_idx is not None:
                                message = self.message_queue.pop(_chain_idx)
                            else:
                                message = None  # 链回复未入队（LLM 生成中）：等链收口
                        if message is None:
                            await asyncio.sleep(self._SYNTH_IDLE_POLL_S)
                            continue
                        break  # pop 到链回复条目：直接进入处理流程（编组完整性优先）
                    if (self.synth_gate_wait_s(message) <= 0
                            and self.song_vocal_gate_wait_s(message) <= 0):
                        with self.message_queue_lock:
                            # #4 双 worker（2026-11-25）：锁外门控判定期间队首
                            # 可能已被另一 worker 消费——pop 前复核身份，队首
                            # 变动则重 peek 重判（防第二条目带着旧队首的豁免
                            # 判定绕过背压门）
                            if not self.message_queue or self.message_queue[0] is not message:
                                continue
                            message = self.message_queue.pop(0)
                        break
                    # 门控等待：消费出队回执提前唤醒；超时轮询兜底重查
                    # （第二门=歌曲人声合成门 D3 2026-12-26：人声段不出队合成、
                    # 待处理队列只更新，前奏/间奏/尾奏静音段恢复出队——判定与
                    # 豁免单源见 PlaybackMixin.song_vocal_gate_wait_s）
                    self.synth_gate_sleep(QueueMixin._SYNTH_GATE_POLL_S)

                # S1 遗弃保护（2026-11-21 队列优化批次）：念白出队（弹幕问答
                # 处理开始）即登记组活跃——LLM 回复分段稍后异步入队时即刻受
                # 两队列满载豁免保护（完整处理并消费闭环，早于播放出口 pending）
                if isinstance(message, dict) and message.get("reply_link"):
                    self.mark_reply_group_active(message["reply_link"])
                    # 链槽位登记（2026-11-28 G1）：念白 pop 即预留链槽——合成
                    # 窗口起其它编组即被阻塞（pop 前判定），链回复（LLM 完成后
                    # 入队）被 peek 跳过逻辑优先推进。已 abandon 链不登记。
                    if (message.get("type") == "read_comment"
                            and message["reply_link"] not in QueueMixin._reply_gate_abandoned):
                        QueueMixin._chain_slot.setdefault(
                            message["reply_link"], time.monotonic())
                # S2 组完整性保护（2026-11-26）：切分组任一段出队（合成开始）
                # 即登记组活跃——组剩余段在两队列满载路径不丢不驱逐、同组段
                # 永不互逐（不依赖 reply_link，聊天源长回复切分组同覆盖；
                # log9 实证：点歌 hold 期间 7 段回复第 6/7 段自相蚕食逐出第 2/3 段）
                _sg_msg = message.get("split_group") if isinstance(message, dict) else None
                if isinstance(_sg_msg, dict) and _sg_msg.get("id"):
                    self._mark_split_group_active(_sg_msg["id"])
                # bind 锚开始事件（2026-12-26 队列协同批次）：绑定消息出队=
                # 「开始处理」时刻（用户定义：开始处理≠音频进播放队列，而是从
                # 待处理消息队列出队进入处理流程）——上报编排触发对应画面规则
                # 开始执行（DEFAULT 出队即启动 / SEQUENCE 队首提升）。锁外上报
                # （S1/S2 登记已出锁），异常吞掉——上报不得影响合成链。无
                # choreo_link 的条目（keyword/dynamic_text/song 等）零开销跳过。
                _blink = message.get("choreo_link") if isinstance(message, dict) else None
                if _blink:
                    try:
                        from utils.orchestration import get_choreographer
                        _choreo = get_choreographer()
                        if _choreo is not None:
                            _choreo.on_message_started(str(_blink))
                    except Exception:
                        logger.debug(f"bind 开始事件上报异常（忽略）：{traceback.format_exc()}")

                # 此处的message数据，是等待合成音频的数据，此数据经过了优先级排队在此线程中被取出，即将进行音频合成。
                # 由于有些对接的项目自带音频播放功能，所以为保留相关机制的情况下做对接，此类型的对接源码应写于此处
                #
                # 音频分流（RealFace功能集成计划 §4.3.2，与启动条件对齐杜绝静音组合；
                # 2026-10-22 批次：metahuman_stream 驱动退役（G2）——本地 TTS 单路径）：
                # - realface_realtime 且 enable：走本地 TTS 合成 → 播放环节跳过本地播放、
                #   推送 /audio/push_full 给 RealFace 帧锁定播放（playback_manager 分流）
                # - realface_realtime 但 enable=false：走本地 TTS + 本地正常播放
                #   （有声音、无数字人画面）——UI 侧常驻警告提示服务未启用
                if self.config.get("visual_body") == "realface_realtime" and not is_realface_active(self.config):
                    logger.warning(
                        "数字人服务未启用（realface_realtime.enable=false）："
                        "本次音频将走本地声音播放，无数字人画面与口型"
                    )

                # 合成音频并插入待播放队列（#4 双 worker：在途计数供 E2
                # flush「无在途合成」判定；单事件循环内自增自减无竞态）
                # 2026-12-18 D′ 双 GSV 实例退役：worker_id 透传随实例选择逻辑
                # 一并删除；合成序号 _synth_seq 保留（入队保序闸的数据面——
                # 防双 worker 并行完成乱序入队）
                QueueMixin._synth_inflight += 1
                try:
                    if isinstance(message, dict):
                        # 2026-12-17 分段等待根修：_inline_split 占位消息不分配
                        # seq——占位的段落走 _inline_split_synth 直接入组队列
                        # （不经 put_to_queue），seq 的 done 永不推进=每条动态
                        # 文案后保序闸卡死一次（实拍超时 seq 间隔 ~13 条消息与
                        # 内联切分频率吻合）。段间顺序由 split_group 组原子
                        # 消费保证（playback_manager _group_atomic_pop），闸
                        # 无需也无从管组内段序。
                        if not message.get("_inline_split"):
                            message["_synth_seq"] = QueueMixin._synth_seq_alloc()
                    # 编组占位内联切分（2026-11-28 设计对齐批次）：带标记的全文
                    # 条目在编组内部逐段合成（每段 synth_gate 背压），音频段直接
                    # 进待播放队列——待处理队列不再被切分段回填占位
                    if isinstance(message, dict) and message.get("_inline_split"):
                        message.pop("_inline_split", None)
                        # S-1a（2026-12-01 稳定性批次）：gid 生成上提到 pop 点
                        # +预登记独立 link 键表（弃链感知+可见性配套）——
                        # _reply_group_preregistered[link]=gid；_inline_groups_
                        # inflight 保持 gid→monotonic 契约不动（4 个 gid 读者）
                        _pre_gid = f"{message.get('type', 'msg')}_{time.time_ns()}"
                        _pre_link = str(message.get("reply_link") or "")
                        if _pre_link:
                            QueueMixin._reply_group_preregistered[_pre_link] = _pre_gid
                        await self._inline_split_synth(message, gid=_pre_gid)
                    else:
                        await self.my_play_voice(message)
                finally:
                    QueueMixin._synth_inflight -= 1

                # 链槽位收口（2026-11-28 G1）：回复类条目（comment/流式分句）
                # 处理完成→链预留续期（流式多分句逐条续，链保持到 TTL 或
                # abandon）；念白（read_comment）已 pop 即登记，此处不动。
                try:
                    if (isinstance(message, dict) and message.get("reply_link")
                            and message.get("type") != "read_comment"):
                        QueueMixin._chain_slot[message["reply_link"]] = time.monotonic()
                except Exception:
                    pass

                # E2 饥饿路径 flush：突发结束（待合成队列空且无在途合成）时，
                # 若待播放队列积压未达首次播放阈值，立即放行——规则见
                # QueueMixin.flush_starved_playback_queue 注释
                self.flush_starved_playback_queue()

                # message = Audio.message_queue.get(block=True)
                # logger.debug(message)
                # await self.my_play_voice(message)
                # Audio.message_queue.task_done()

                # 加个延时 降低点edge-tts的压力
                # await asyncio.sleep(0.5)
            except Exception as e:
                logger.error(traceback.format_exc())

    async def _inline_split_synth(self, message, gid=None):
        """编组内联切分合成（2026-11-28 设计对齐批次·关键点二）。

        语义：全文条目在合成 worker 内切分逐段合成，音频段带 split_group
        直接进待播放队列（seq 有序插入与组原子门消费语义不变）——待处理
        队列只承载编组级占位（设计：弹幕+LLM 答复作为编组占 1 个位置）。

        背压口径（2026-11-28 两轮根修）：背压只在编组边界检查（worker pop
        门，synth_gate_wait_s）；段间不设硬背压——设计时间3语义「编组全部
        处理完成后待播放队列小于压力值才处理下一编组」，且段间硬等待×组原
        子门构成循环等待死锁（log14 实测 60s 静默）。段间设软限（2026-11-28
        log15 根修）：voice 深度≥max_len×2 时段间让路（消费追进），累计 8s
        强制继续——防连产把 voice 豁免超限无限推高挤丢普通条目（log15 实证
        念白音频被 voice 满载规则4 丢弃=配对断裂）。

        内联在产登记（2026-11-28 死锁根修；2026-12-01 稳定性批次 S-1a 修订）：
        组生成即登记 QueueMixin._inline_groups_inflight（gid→monotonic）——
        组原子门供给判定据此识别「下一段正在产出」。**pop 即预登记**
        `_reply_group_preregistered[link]=gid`（S-2 可见性配套：pop 后等槽期
        对配对门可见，走续等不首轮弃；S-1a：预登记独立 link 键表，
        _inline_groups_inflight 保持 gid→monotonic 契约——两处成文不变量
        「等待期间不登记任何供给信号」由此改写，A-2）。finally 保证清除（异
        常不残留）。单段合成失败续行（与原回填模式下丢段语义一致）。

        S-1 弃链感知（2026-12-01 稳定性批次主修）：**全部 await 轮询点**（入
        口/等槽含 takeover/让位挂起+重抢槽/段间背压/每段 TTS 前）查弃链——
        命中即终止产段收口（白跑 40-80s→≤1 段）；判定源=abandoned 表+门超
        时双写长 TTL 表（T-1 定案，覆盖 slot 等待全周期 ≥300s）。"""
        # P2-5（2026-11-29 健全审查）：变量 try 前预初始化——split_sentences
        # 等先期异常时 finally 引用未绑定会抛 UnboundLocalError 掩盖原异常
        _gid_registered = None
        _group_id = gid  # A-4：入预初始化清单（finally 心跳清理引用防未绑定）
        _slot_acquired = False
        _waiter_registered = False
        _expected = 0
        _produced = 0

        def _reply_link_of():
            return str(message.get("reply_link") or "")

        def _chain_abandoned() -> bool:
            """S-1 弃链感知（gate 锁外快照判 in——A-5 避免新增嵌套锁序）。
            判定源=abandoned 表 ∨ 门超时双写长 TTL 表（覆盖 slot 等待全周期
            ≥300s——abandoned TTL 120s 被 sweep 清后由长表承接，T-1）。"""
            _l = _reply_link_of()
            if not _l:
                return False
            if _l in QueueMixin._reply_gate_abandoned:
                return True
            return _l in QueueMixin._reply_gate_abandoned_long

        def _cleanup_preregistered():
            """S-1a 统一清理：预登记表 pop（S2 入口未登记无需 pop，统一
            pop(None) 兜底无害）。"""
            _l = _reply_link_of()
            if _l:
                QueueMixin._reply_group_preregistered.pop(_l, None)
        try:
            # S-1 入口检查点：抢槽前查弃链——命中即收口 return（白跑 0 段）
            if _chain_abandoned():
                _cleanup_preregistered()
                try:
                    from utils.obs_stats import record_drop
                    record_drop("abandoned_chain_skip_entry")
                except Exception:
                    pass
                logger.info(
                    f"[编组占位] 弃链感知（入口）：link={_reply_link_of()} 已 "
                    f"abandon，跳过产段（S-1 白跑根治）")
                return
            sentences = self.common.split_sentences(message.get('content', ''))
            _total = len(sentences)
            if _total <= 0:
                _cleanup_preregistered()
                return
            # B2 段数峰值观测（自 audio_synthesis 迁入）：S2 TTL 定标数据源
            try:
                from utils.obs_stats import record_split_total
                record_split_total(_total)
            except Exception:
                pass
            # S-1a：gid 由 pop 点上提传入（预登记已在该点完成）；无传入=
            # 兼容路径（非弹幕链编组）内部生成
            _group_id = gid or f"{message['type']}_{time.time_ns()}"
            # 编组产段槽位串行化（2026-11-28 审查验证批次）：CAS 抢占，抢不
            # 到则轮询等待在产编组收口——voice 内同时最多一个编组的段，跨
            # 组交错从产端根治（双 worker 跨类型并发是审查症状②-1 插队根
            # 因）。等待期间本编组停在 worker 手里、不登记 S2/inflight 任何
            # 供给信号——消费端无感知，无死锁面。300s 保险丝：在产编组异
            # 常滞留（极端背压累积）时强制接管，退回两态门放行兜底行为。
            _slot_acquired = False
            _slot_deadline = time.monotonic() + 300.0

            def _try_acquire_slot():
                """CAS 抢槽（锁内调用）。成功返回 True 并占用槽位。"""
                if QueueMixin._inline_produce_slot is None:
                    QueueMixin._inline_produce_slot = _group_id
                    return True
                return False

            # 等槽计数修复（2026-11-29 log21 实证）：原实现每轮轮询 +1、
            # 抢到才 -1——每次等槽泄漏（轮数-1）个计数，累积后永久 >0，
            # 文案让位轮转据此误判「有等待者」→ 每段让位 60s 保险丝抢回
            # =空闲期每段精确卡 60s（log21：20:11:30/20:12:35/20:13:39，
            # 期间 4 分钟无弹幕仍每段 65s）。改为一次性登记语义：进入等待
            # 时 +1，退出（抢到/超时接管）统一 -1。
            _waiter_registered = False
            while True:
                with QueueMixin._inline_produce_slot_lock:
                    if _try_acquire_slot():
                        if _waiter_registered:
                            QueueMixin._inline_produce_waiters = max(
                                0, QueueMixin._inline_produce_waiters - 1)
                            _waiter_registered = False
                        _slot_acquired = True
                        break
                    if not _waiter_registered:
                        QueueMixin._inline_produce_waiters += 1
                        _waiter_registered = True
                # P1-2（2026-11-29 健全审查）：takeover 心跳校验——原实现 300s
                # 到期即夺槽，合法长编组（37 段×背压累积）可超 300s 被误夺 →
                # 双编组并发产段交错（槽位机制要根治的症状回归）。持有者每段
                # 产出刷新心跳（_inline_produce_beat），心跳新鲜（≤300s）= 合
                # 法在产 → 不夺、deadline 顺延；心跳过期（真滞留）才强制接管。
                if time.monotonic() > _slot_deadline:
                    _takeover = False
                    with QueueMixin._inline_produce_slot_lock:
                        _holder = QueueMixin._inline_produce_slot
                        _holder_beat = QueueMixin._inline_produce_beat.get(
                            _holder, 0.0) if _holder else 0.0
                        if (not _holder
                                or time.monotonic() - _holder_beat > 300.0):
                            QueueMixin._inline_produce_slot = _group_id
                            _takeover = True
                            if _waiter_registered:
                                QueueMixin._inline_produce_waiters = max(
                                    0, QueueMixin._inline_produce_waiters - 1)
                                _waiter_registered = False
                    if _takeover:
                        _slot_acquired = True
                        try:
                            from utils.obs_stats import record_drop
                            record_drop("inline_produce_slot_takeover")
                        except Exception:
                            pass
                        logger.warning(f"[编组占位] 产段槽位等待超 300s 强制接管（在产编组异常滞留）：{_group_id}")
                        break
                    # 合法长编组在产：顺延等待 deadline 继续等（不夺槽）
                    _slot_deadline = time.monotonic() + 300.0
                await asyncio.sleep(0.3)
                # S-1 弃链感知（等槽轮询点）：弃链编组终止等待收口——
                # 白跑根治+槽位释放给活编组（链在等槽期被恒定替换/顶替弃）
                if _chain_abandoned():
                    _cleanup_preregistered()
                    if _waiter_registered:
                        with QueueMixin._inline_produce_slot_lock:
                            QueueMixin._inline_produce_waiters = max(
                                0, QueueMixin._inline_produce_waiters - 1)
                        _waiter_registered = False
                    try:
                        from utils.obs_stats import record_drop
                        record_drop("abandoned_chain_skip_waitslot")
                    except Exception:
                        pass
                    logger.info(
                        f"[编组占位] 弃链感知（等槽）：link={_reply_link_of()} "
                        f"已 abandon，终止等槽收口（S-1）")
                    return
                with QueueMixin._inline_produce_slot_lock:
                    if _try_acquire_slot():
                        if _waiter_registered:
                            QueueMixin._inline_produce_waiters = max(
                                0, QueueMixin._inline_produce_waiters - 1)
                            _waiter_registered = False
                        _slot_acquired = True
                        break
            # S2 组完整性保护登记提前到组生成点（原 worker pop 点对全文条目
            # 无 split_group 不触发）——组段在两队列满载路径不丢不驱逐。
            # 登记在抢到槽位之后：等待中的编组不产生任何供给信号。
            self._mark_split_group_active(_group_id)
            # 内联在产登记：组原子门供给判定信号（见方法 docstring 死锁根修）；
            # T3 面板：dict 值=登记时刻（在产时长显示，in 判定与 set 兼容）
            _gid_registered = _group_id
            QueueMixin._inline_groups_inflight[_group_id] = time.monotonic()
            # S-1a：inflight 正式登记后清预登记（可见性判定交接给
            # _reply_group_visible 的 inflight 增读路径）
            _cleanup_preregistered()
            # 对账指标（2026-11-28 审查验证批次）：expected=有效段（排除空
            # 符号段，与入队口径一致），produced=实际合成入队段数，缺口按
            # 原因归因——症状③「播放不完整」的量化基础
            _expected = 0
            _produced = 0
            for _seq, s in enumerate(sentences):
                if self.common.is_all_space_and_punct(s):
                    continue  # 空段/纯符号段跳过（与原回填分支同口径）
                _expected += 1
                # S-1 弃链感知（每段 TTS 前检查点）：命中即终止产段收口——
                # 当前段最多损 1 段（正常 TTS 延迟内，E-2 修订不写死 5s）
                if _chain_abandoned():
                    _cleanup_preregistered()
                    try:
                        from utils.obs_stats import record_drop
                        record_drop("abandoned_chain_skip_segment")
                    except Exception:
                        pass
                    logger.info(
                        f"[编组占位] 弃链感知（段前）：link={_reply_link_of()} "
                        f"已 abandon，终止剩余段产（S-1）")
                    return
                seg = deepcopy(message)
                seg["content"] = s
                seg["split_group"] = {"id": _group_id, "seq": _seq, "total": _total}
                seg.pop("_inline_split", None)
                # 段间滞回背压（2026-11-28 设计规格对齐 G3）：双线滞回——
                # voice ≥ max_len(6) 停产；**降到压力值(synth_gate_depth=2)
                # 才恢复**（设计原文「消费4个后只有2个达到了设定值，再继续
                # 处理…直到队列有6个音频满了为止」）。滞回带 [压力线,满线]
                # 吸收合成毛刺——根治审查症状①「bang-bang 阈值振荡」
                #（旧实现 <max_len 即复产，voice 在临界深度抖动=非线性）。
                # 60s 保险丝：消费端异常死亡时强制续产交由满载豁免兜底；
                # 触发记观测（segment_backpressure_timeout）。压力值 ≤0
                #（禁用）退回无滞回单线（<max_len 即复产）。
                try:
                    from utils.audio.audio_priority import voice_queue_max_len
                    _vmax = max(2, voice_queue_max_len(self.config))
                    try:
                        _resume = int(self.config.get("play_audio", "synth_gate_depth"))
                    except Exception:
                        _resume = 2
                    if _resume <= 0:
                        _resume = _vmax - 1  # 禁用压力背压：无滞回旧行为
                    # T2c（2026-11-30 差距#5 根修）：滞回判定改分账口径单源
                    # normal_queue_len——唱歌期 song 切片段/文案分段撑高总长度
                    # 会让正在产段的编组误判满载停产、空转 60s 保险丝；分账
                    # 口径与满载判定/门控深度同源（E11 三处口径统一）。
                    from utils.audio.queue_manager import normal_queue_len as _nql
                    if _nql(self.voice_tmp_path_queue) >= _vmax:
                        _hard_wait = 0.0
                        while _nql(self.voice_tmp_path_queue) > _resume and _hard_wait < 60.0:
                            # S-1 弃链感知（段间背压等待点，E-1）：背压滞留
                            # 最长 60s 恰为本批目标场景高发点——弃链 ≤0.6s
                            # 释放槽位收口
                            if _chain_abandoned():
                                _cleanup_preregistered()
                                try:
                                    from utils.obs_stats import record_drop
                                    record_drop("abandoned_chain_skip_backpressure")
                                except Exception:
                                    pass
                                logger.info(
                                    f"[编组占位] 弃链感知（背压滞留）："
                                    f"link={_reply_link_of()} 已 abandon，"
                                    f"终止产段收口（S-1）")
                                return
                            await asyncio.sleep(0.3)
                            _hard_wait += 0.3
                        if _hard_wait >= 60.0:
                            try:
                                from utils.obs_stats import record_drop
                                record_drop("segment_backpressure_timeout")
                            except Exception:
                                pass
                except Exception:
                    pass  # 深度快照失败不阻塞产段
                try:
                    # P1-4（2026-11-29 健全审查）：TTS 挂死超时——my_play_voice
                    # 内部 to_thread 合成若服务端无响应挂死（非异常），协程永久
                    # await → finally 不执行 → inflight/S2/槽位永久残留 → 触发
                    # 门永久卡停。120s 超时（GSV P95 23s 的 5 倍）保险丝，超时
                    # 跳段续行（与单段失败同语义），线程泄漏可观测（观测键
                    # tts_hang_timeout）。
                    try:
                        await asyncio.wait_for(self.my_play_voice(seg),
                                               timeout=120.0)
                    except asyncio.TimeoutError:
                        try:
                            from utils.obs_stats import record_drop
                            record_drop("tts_hang_timeout")
                        except Exception:
                            pass
                        logger.error(f"[编组占位] TTS 挂死超时（120s）跳段续行 "
                                     f"段 {_seq + 1}/{_total}：{_group_id}")
                        continue
                    _produced += 1
                    # P1-2 心跳刷新：每段产出刷新槽位持有者心跳（takeover 校验依据）
                    QueueMixin._inline_produce_beat[_group_id] = time.monotonic()
                    # S2 按段续期（2026-11-28 审查验证批次）：超长编组（37 段
                    # 级）×段间背压等待可能跨 300s TTL——原仅组生成时登记一次
                    # 会中途过期（组保护失效面），每段产出续期刷新
                    self._mark_split_group_active(_group_id)
                    # 文案让位轮转（2026-11-28 设计规格 G2·特殊规则动态文案）：
                    # 设计原文「文案处理中其它消息进来就立刻处理，完成后继续
                    # 文案」——产段中每段后感知等槽编组，有则主动释放槽位，
                    # 等待编组依次产出，再抢回槽从断点 seq 续产。挂起期间
                    # inflight/S2 保留（剩余段确将续产=真实供给信号），60s
                    # 等待保险丝防等待编组异常残留计数导致永久挂起。
                    if (message.get("type") == "trends_copywriting"
                            and QueueMixin._inline_produce_waiters > 0):
                        logger.info(f"[编组占位] 文案让位（{QueueMixin._inline_produce_waiters}"
                                    f" 个编组等待槽位）：{_group_id} 断点 seq={_seq}")
                        with QueueMixin._inline_produce_slot_lock:
                            if QueueMixin._inline_produce_slot == _group_id:
                                QueueMixin._inline_produce_slot = None
                        _yield_wait = 0.0
                        while (QueueMixin._inline_produce_waiters > 0
                               and _yield_wait < 60.0):
                            # S-1 弃链感知（让位挂起点，A-2：漏查则超 abandoned
                            # TTL 后感知永久失效白跑复发）
                            if _chain_abandoned():
                                _cleanup_preregistered()
                                try:
                                    from utils.obs_stats import record_drop
                                    record_drop("abandoned_chain_skip_yield")
                                except Exception:
                                    pass
                                logger.info(
                                    f"[编组占位] 弃链感知（让位挂起）："
                                    f"link={_reply_link_of()} 已 abandon，"
                                    f"终止产段收口（S-1）")
                                return
                            await asyncio.sleep(0.3)
                            _yield_wait += 0.3
                            self._mark_split_group_active(_group_id)  # 挂起期 S2 续期
                        # 重新抢槽续产（等待者清零后 CAS）。P1-3（2026-11-29
                        # 健全审查）：加 300s deadline 保险丝——原 while True
                        # 无上限，槽被异常滞留者占住时让位组永久挂起且
                        # inflight/S2 恒真（消费端误判在产静默）。心跳校验与
                        # 初抢 takeover 同语义：持有者心跳过期才强制接管。
                        _reacq_deadline = time.monotonic() + 300.0
                        while True:
                            with QueueMixin._inline_produce_slot_lock:
                                if QueueMixin._inline_produce_slot is None:
                                    QueueMixin._inline_produce_slot = _group_id
                                    break
                                _holder = QueueMixin._inline_produce_slot
                                _holder_beat = QueueMixin._inline_produce_beat.get(
                                    _holder, 0.0) if _holder else 0.0
                                if (time.monotonic() > _reacq_deadline
                                        and (not _holder or time.monotonic()
                                             - _holder_beat > 300.0)):
                                    QueueMixin._inline_produce_slot = _group_id
                                    break
                            await asyncio.sleep(0.3)
                        self._mark_split_group_active(_group_id)
                except Exception:
                    logger.error(f"[编组占位] 段 {_seq + 1}/{_total} 合成失败续行："
                                 + traceback.format_exc())
        except Exception:
            logger.error(f"[编组占位] 内联切分异常（编组放弃）：{message.get('type')} "
                         + traceback.format_exc())
        finally:
            # 等槽登记兜底清理（异常/取消路径防 waiters 泄漏——log21 同源）
            if _waiter_registered:
                with QueueMixin._inline_produce_slot_lock:
                    QueueMixin._inline_produce_waiters = max(
                        0, QueueMixin._inline_produce_waiters - 1)
                _waiter_registered = False
            if _gid_registered is not None:
                QueueMixin._inline_groups_inflight.pop(_gid_registered, None)
            # S-1a：finally 统一清预登记（入口 return/异常路径兜底）
            _cleanup_preregistered()
            # P1-2 心跳清理：编组收口移除心跳（防 _inline_produce_beat 无限增长）
            QueueMixin._inline_produce_beat.pop(_group_id, None)
            # 释放产段槽位（先清内联在产登记再放槽——消费端供给信号先收敛，
            # 后续编组才接管产段，窗口内门等待不误判）
            if _slot_acquired:
                with QueueMixin._inline_produce_slot_lock:
                    if QueueMixin._inline_produce_slot == _group_id:
                        QueueMixin._inline_produce_slot = None
            # 组收口对账（缺口=合成失败段；本实现背压不弃段故无其它归因）
            try:
                from utils.obs_stats import record_split_account
                record_split_account(_group_id, _expected, _produced,
                                     _expected - _produced,
                                     "tts_fail" if _expected > _produced else "ok")
            except Exception:
                pass

    # so_vits_svc_api 已随主流程变声退役（/autoplan 2026-10-22 批次 A-6：
    # 变声=独立 rvc-vc 流程，不参与系统主流程；外部 so-vits-svc 服务依赖解除）


    # ---------- ② 点歌切片插播（2026-10-27 架构优化批次） ----------

    _SONG_SEG_DIR_PREFIX = ".segs_"
    _SONG_SEG_STALE_S = 3600  # 泄漏兜底：切片目录超 1h 未清理则清扫

    # T5/F-C 惰性解析（2026-11-05 编排优化批次）：存量翻唱首次点播后台解析
    # vocal 静音段（类级 in-flight 注册表——多实例共享去重；超时=线程僵死放弃）
    _silence_parse_inflight: dict = {}
    _silence_parse_lock = threading.Lock()
    _SILENCE_PARSE_TIMEOUT_S = 120.0

    def _song_segment_seconds(self):
        """点歌切片时长读侧（play_audio.song_segment_seconds，缺省 45s；
        ≤0 = 关闭切片维持整曲单条目）。"""
        try:
            v = float(self.config.get("play_audio", "song_segment_seconds"))
        except (TypeError, ValueError):
            return 45.0
        return v if v > 0 else 0.0

    def _min_interlude_s(self):
        """间奏窗口最短读侧（2026-11-10 失步根修 R1）：检测静音段中 ≥ 此值才
        作间奏（切段+插播窗口）；短停顿留在人声段内自然播。

        config 键 choose_song.min_interlude_s 兜底可调（缺省 1.0，未落盘）；
        钳制 [0.5, 10.0]。R4c 检测参数回滚 -40/3.0 后检测静音段恒 ≥3s——本
        过滤退化为无操作（机制保留：未来检测粒度细化时兼容）。"""
        try:
            v = float(self.config.get("choose_song", "min_interlude_s"))
        except (TypeError, ValueError):
            v = 1.0
        if not (v > 0):  # 0/负值/None=回缺省
            v = 1.0
        clamped = min(max(v, 0.5), 10.0)
        if clamped != v:
            logger.info(
                f"[song] min_interlude_s 钳制：{v} → {clamped}（合法区间 [0.5, 10.0]s）")
        return clamped

    def _silence_detect_params(self):
        """静音检测参数读侧（R4c ground truth 校准回滚后开放调参）：
        Returns: (threshold_db, min_silence_s)——config 键
        choose_song.silence_threshold_db/silence_min_silence_s，缺省走
        vocal_silences.DEFAULT（-40/3.0，用户校准验证输出=标准答案）。"""
        from utils.audio.vocal_silences import (
            DEFAULT_MIN_SILENCE_S, DEFAULT_THRESHOLD_DB)
        try:
            th = float(self.config.get("choose_song", "silence_threshold_db"))
        except (TypeError, ValueError):
            th = DEFAULT_THRESHOLD_DB
        try:
            ms = float(self.config.get("choose_song", "silence_min_silence_s"))
        except (TypeError, ValueError):
            ms = DEFAULT_MIN_SILENCE_S
        if not (-100.0 <= th <= 0.0):
            th = DEFAULT_THRESHOLD_DB
        if not (0.1 <= ms <= 30.0):
            ms = DEFAULT_MIN_SILENCE_S
        return th, ms

    def _purge_stale_song_segments(self, base_dir):
        """陈旧切片目录清扫（泄漏兜底：跳过/打断导致末段清理未触达时，下次
        切片前按目录 mtime 清扫超时目录）。"""
        try:
            if not os.path.isdir(base_dir):
                return
            now = time.time()
            for name in os.listdir(base_dir):
                if not name.startswith(self._SONG_SEG_DIR_PREFIX):
                    continue
                path = os.path.join(base_dir, name)
                try:
                    if now - os.path.getmtime(path) > self._SONG_SEG_STALE_S:
                        shutil.rmtree(path, ignore_errors=True)
                        logger.info(f"[song] 陈旧切片目录清扫：{path}")
                except OSError:
                    pass
        except Exception:
            logger.error(traceback.format_exc())

    def _split_audio_segments(self, voice_path, seg_seconds):
        """点歌音频切片（② 可打断背景位）：按 N 秒切片分条目入队——回复等
        更高优先级音频可经优先级排序插播到片段之间，打断延迟上限=单片段时长。

        切片文件置于源文件同目录隐藏子目录 .segs_<ns>/（末段播放完 rmtree，
        异常残留由 _purge_stale_song_segments 兜底）。

        Args:
            voice_path (str): 歌曲音频文件路径
            seg_seconds (float): 单片段秒数（>0）

        Returns:
            list[dict] | None: 片段列表 [{voice_path, seq, total, seg_dir}]；
                短音频/失败返回 None（调用方降级整曲单条目，原语义）
        """
        try:
            from pydub import AudioSegment
            seg = AudioSegment.from_file(voice_path)
            total_ms = len(seg)
            if total_ms <= seg_seconds * 1000:
                return None
            self._purge_stale_song_segments(os.path.dirname(voice_path) or ".")
            seg_ms = int(seg_seconds * 1000)
            count = math.ceil(total_ms / seg_ms)
            seg_dir = os.path.join(
                os.path.dirname(voice_path) or ".",
                f"{self._SONG_SEG_DIR_PREFIX}{time.time_ns()}")
            os.makedirs(seg_dir, exist_ok=True)
            out = []
            for i in range(count):
                piece = seg[i * seg_ms:(i + 1) * seg_ms]
                p = os.path.join(seg_dir, f"seg_{i:02d}.mp3")
                piece.export(p, format="mp3")
                # start_s（2026-11-09 失步根修）：固定切片按等长推进——消费侧
                # 段间窗口门（含播完保底）同样生效，消除固定切片段间
                # push 互踩截断（原语义=背靠背连推）。
                out.append({"voice_path": p, "seq": i, "total": count,
                            "seg_dir": seg_dir,
                            "start_s": round(i * seg_seconds, 3)})
            logger.info(f"[song] 点歌切片：{count} 段 × {seg_seconds:g}s"
                        f"（回复音频可按优先级插播）：{voice_path}")
            return out
        except Exception:
            logger.error("点歌切片失败，降级整曲单条目播放\n" + traceback.format_exc())
            return None

    def _semantic_or_fixed_slices(self, voice_path: str, message: dict):
        """T5/d1/d15/d20（2026-11-05 批次）：RealFace 路径切片策略——

        - silences 数据文件存在（d15 旁挂）→ 语义切片（人声段=条目，间奏=
          插入窗口）；空 silences=合法「无间奏」→ 整曲单段（人工边界不引入）。
        - 无数据文件/损坏（e12 fail-soft）→ 45s 固定切片回退 + F-C 惰性解析
          调度（后台，本播不等待；完成后下次点播走语义切片）。
        - 切片关闭（song_segment_seconds≤0）→ None（整曲单条目）。

        Returns: (segments, silences)——segments 与 _split_audio_segments 同构
        （含 gap_after_s 间奏元数据），None=不可切片。
        """
        full = message.get("full_path") or ""
        sp = _silences_path_for(full) if full and os.path.isfile(full) else None
        silences = None
        if sp:
            silences = _load_silences(sp)
        if silences is None:
            self._schedule_lazy_silence_parse(full, voice_path)
        else:
            segs = self._split_by_silences(voice_path, silences)
            if segs:
                return segs, silences
        _seg_seconds = self._song_segment_seconds()
        if _seg_seconds > 0:
            return self._split_audio_segments(voice_path, _seg_seconds), None
        return None, silences

    def _split_by_silences(self, voice_path: str, silences):
        """d1：人声段=条目（silences 互补区间），间奏=插入窗口。目录/命名/
        陈旧清扫复用 _split_audio_segments 既有机制；条目附 gap_after_s
        （该段之后的间奏秒数——T7 插播窗口对齐与 X1 观测消费）。

        2026-11-10 R1：入口按 _min_interlude_s 过滤（检测标准 -20dB/0.3s 照
        用户指定；窗口粒度解耦——<min_interlude_s 的静音段不触发切片/不产生
        插播窗口，留在人声段内自然播放；gap_after 按过滤后区间计算=一致）。

        Returns: list[dict]（恒非空：silences 空=整曲单段；导出失败=[]）。"""
        try:
            from pydub import AudioSegment
            _interlude_min = self._min_interlude_s()
            _kept = [g for g in (silences or [])
                     if float(g["end_s"]) - float(g["start_s"]) >= _interlude_min]
            if len(_kept) != len(silences or []):
                logger.info(
                    f"[song] 间奏窗口过滤（min_interlude_s={_interlude_min}s）："
                    f"{len(silences or [])} 段检测静音 → {len(_kept)} 段间奏"
                    "（短停顿留人声段内自然播）")
            silences = _kept
            seg = AudioSegment.from_file(voice_path)
            total_s = len(seg) / 1000.0
            # 人声段=silences 互补区间（钳制到音频实际时长内）
            runs = []
            cursor = 0.0
            for gap in silences:
                if gap["start_s"] > cursor:
                    runs.append((cursor, min(gap["start_s"], total_s)))
                cursor = max(cursor, gap["end_s"])
                if cursor >= total_s:
                    break
            if cursor < total_s:
                runs.append((cursor, total_s))
            if not runs:
                return []
            # R6（2026-11-12 用户指令）：段长二分兜底退役——段边界完全以
            # silences.json 坐标为准（超长段整段推：74.7s/106.6s 实测链路
            # 正常，payload/超时均在限内；二分切点落句中+段间推送间隙=
            # 「唱几句停一下」的根因）。
            self._purge_stale_song_segments(os.path.dirname(voice_path) or ".")
            seg_dir = os.path.join(
                os.path.dirname(voice_path) or ".",
                f"{self._SONG_SEG_DIR_PREFIX}{time.time_ns()}")
            os.makedirs(seg_dir, exist_ok=True)
            out = []
            total = len(runs)
            for i, (s, e) in enumerate(runs):
                piece = seg[int(s * 1000):int(e * 1000)]
                p = os.path.join(seg_dir, f"seg_{i:02d}.mp3")
                piece.export(p, format="mp3")
                gap_after = 0.0
                if i < total - 1:
                    gap_after = round(runs[i + 1][0] - e, 3)
                # start_s（2026-11-09 失步根修）：段在歌曲时间轴的绝对起点——
                # 消费侧窗口门（_song_gate_wait_s）据此对齐伴奏时钟（人声段
                # 应在其歌曲位置起播，间奏时长不再被跳过）。首段 s>0=vocal
                # 前奏静音（伴奏先起），同样由消费侧前奏等待对齐。
                out.append({"voice_path": p, "seq": i, "total": total,
                            "seg_dir": seg_dir, "start_s": round(s, 3),
                            "gap_after_s": gap_after})
            logger.info(
                f"[song] 语义切片（d1/d15）：{total} 个人声段"
                f"（间奏 {len(silences)} 段）：{voice_path}")
            return out
        except Exception:
            logger.warning("[song] 语义切片失败，回退固定切片/整曲："
                           + traceback.format_exc())
            return []

    def _schedule_lazy_silence_parse(self, full_path: str, vocal_path: str):
        """F-C/d20：存量翻唱首次点播——后台解析 vocal 分轨静音段（本播 45s
        固定切片立即起播不等待），完成后写 .silences.json 供后续点播语义切片。
        守卫：仅 covers（full_path 成品旁存在 <base>_vocal.wav 分轨）——用户
        上传原曲无分轨=无静音数据源（45s 永久回退，d20）。in-flight 去重+
        超时放弃（观测桶 audio_silences_parse_timeout/fail）。"""
        if not full_path or not vocal_path or not os.path.isfile(full_path):
            return
        base = os.path.splitext(full_path)[0]
        vocal = f"{base}_vocal.wav"
        if not os.path.isfile(vocal):
            return
        sp = _silences_path_for(full_path)
        with self._silence_parse_lock:
            started = self._silence_parse_inflight.get(sp)
            if started is not None:
                if time.monotonic() - started <= self._SILENCE_PARSE_TIMEOUT_S:
                    return  # 解析中（去重，不重复调度）
                try:
                    from utils.obs_stats import record_drop
                    record_drop("audio_silences_parse_timeout")
                except Exception:
                    pass
            self._silence_parse_inflight[sp] = time.monotonic()

        def _work():
            try:
                # 检测参数读 config 键（R4c ground truth 校准回滚后开放调参：
                # choose_song.silence_threshold_db/silence_min_silence_s，缺省
                # 不落盘走 vocal_silences DEFAULT -40/3.0）；R4e 小间隔合并键
                # choose_song.silence_merge_gap_s（缺省 3.0）
                _th_db, _min_s = self._silence_detect_params()
                try:
                    _merge_gap = float(self.config.get(
                        "choose_song", "silence_merge_gap_s"))
                except (TypeError, ValueError):
                    _merge_gap = 3.0
                if not (0 <= _merge_gap <= 30.0):
                    _merge_gap = 3.0
                silences = _vs_compute(vocal, threshold_db=_th_db,
                                       min_silence_s=_min_s,
                                       merge_gap_s=_merge_gap)
                if _vs_write(sp, silences, threshold_db=_th_db,
                             min_silence_s=_min_s):
                    logger.info(f"[silences] 惰性解析完成：{sp}"
                                f"（{len(silences)} 段间奏，th={_th_db}/min_s={_min_s}，"
                                "下次点播语义切片生效）")
            except Exception:
                try:
                    from utils.obs_stats import record_drop
                    record_drop("audio_silences_parse_fail")
                except Exception:
                    pass
                logger.warning(f"[silences] 惰性解析失败（继续 45s 回退）：{sp}",
                               exc_info=True)
            finally:
                with self._silence_parse_lock:
                    self._silence_parse_inflight.pop(sp, None)

        threading.Thread(target=_work, name="silences-lazy-parse",
                         daemon=True).start()
        logger.info(f"[silences] 惰性解析已调度（本播固定切片不等待——F-C）：{sp}")

    def audio_synthesis(self, message):
        """音频合成（edge-tts / vits_fast等）并播放"""
        try:
            # TTS类型为 none 时不合成音频
            if self.config.get("audio_synthesis_type") == "none":
                return

            # 用户名合成前处理链（「用户名数字转文字」filter.username_convert_
            # digits_to_chinese 单开关驱动，2026-11-12 过滤优化批次职责重划：
            # 用户名处理归本开关、弹幕内容归 filter.emoji）——合成念用户名前
            # 的最终关口：弹幕链已过滤，语音对话/念弹幕回放/答谢等其余来源的
            # username 在此兜底。先清洁（表情/特殊字符/回复语言外文字，保留集
            # 按 need_lang）后数字转文字；清洁为空 → 默认"观众"（保底规则，
            # 替代原"保留原文"——全表情/特殊字符用户名念播出乱码）。
            if self.config.get("filter", "username_convert_digits_to_chinese"):
                if message.get("username"):
                    _uname = (self.common.clean_username(
                        message["username"], self.config.get("need_lang")) or "观众")
                    message["username"] = self.common.convert_digits_to_chinese(_uname)

            # 判断是否是点歌模式
            if message['type'] == "song":
                voice_path = message['content']
                _backing = message.get("backing_path") or ""
                # O6/O7（2026-10-28 消费批次）：编排实例序号+插队权重随歌曲
                # 直通链透传（整曲与切片两种 data_json 都要带，切片每片同 ID）
                _choreo_keys = {k: message[k] for k in ("choreo_step_id", "priority_override")
                                if message.get(k) is not None}
                # ② 点歌切片插播（2026-10-27 基础上 T5/d1/d15/d20 升级，2026-11-05）：
                # 切片策略三态——
                # a) RealFace 激活（人声推数字人）：语义切片优先（silences 数据文件
                #    人声段=条目，间奏=插入窗口，d1/d15）；无数据文件/损坏→45s
                #    固定切片回退（d1）+F-C 惰性解析调度（后台，本播不等待）
                # b) 双轨（uc4b 终门裁决：伴奏继续+人声失步）：语义切片/固定切片
                #    逐片入队，伴奏轨仅首片承载（起播门=首片 push_full 受理放行
                #    ——2026-11-04 两阶段门保留），后继片无 backing_path=伴奏线程
                #    不重启（「逐段重启伴奏语义错误」约束在 uc4b 语义下解除：
                #    伴奏连续播放，人声逐片推 RealFace，失步=插播时长+累积 e13 声明）
                # c) RealFace 未激活（builtin 本地 full_path 整轨）：维持 45s 固定
                #    切片现行为（F-D：vocal 静音窗对整曲混音无意义；builtin 插播
                #    机制重整=让位泛化，归 T6/e3）
                _realface = is_realface_active(self.config)
                segments = None
                if _realface:
                    segments, _silences = self._semantic_or_fixed_slices(voice_path, message)
                else:
                    _seg_seconds = self._song_segment_seconds()
                    segments = (self._split_audio_segments(voice_path, _seg_seconds)
                                if _seg_seconds > 0 else None)
                if segments:
                    # B2 段数峰值观测（2026-11-26 二期）：S2 TTL 定标数据源
                    try:
                        from utils.obs_stats import record_split_total
                        record_split_total(len(segments))
                    except Exception:
                        pass
                    for s in segments:
                        data_json = {
                            "type": "song",
                            "tts_type": "none",
                            "voice_path": s["voice_path"],
                            "content": message.get("content", voice_path),
                            "song_segment": {
                                "seq": s["seq"], "total": s["total"],
                                "seg_dir": s["seg_dir"],
                                # 歌曲时间轴起点（2026-11-09 失步根修：窗口门对齐锚）
                                "start_s": s.get("start_s", 0.0),
                            },
                        }
                        # uc4b 双轨逐片：伴奏仅首片承载（后继片重启伴奏=已判死语义）
                        if s["seq"] == 0 and _backing:
                            data_json["backing_path"] = _backing
                            data_json["backing_volume"] = message.get("backing_volume", 0.8)
                        # 间奏窗口元数据（T7 插播窗口对齐与 X1 观测消费；切片无间
                        # 奏语义时不带键=固定切片无窗口）
                        if s.get("gap_after_s"):
                            data_json["gap_after_s"] = s["gap_after_s"]
                        data_json.update(_choreo_keys)
                        # 是否开启了音频播放
                        if self.config.get("play_audio", "enable"):
                            self.data_priority_insert("等待合成消息", data_json)
                    return
                # 拼接json数据，存入队列（R6 双轨：backing_path 伴奏轨+音量透传，
                # /autoplan 2026-10-23 批次——RealFace 分支伴奏外放；full_path 完整
                # 混音成品透传（2026-11-04 本地整轨）：RealFace 未激活时本地分支播
                # 完整歌曲（前端预览同源），不再丢伴奏轨只出清唱）
                data_json = {
                    "type": message['type'],
                    "tts_type": "none",
                    "voice_path": voice_path,
                    "content": message.get("content", voice_path),
                    "backing_path": _backing,
                    "backing_volume": message.get("backing_volume", 0.8),
                    "full_path": message.get("full_path") or "",
                }
                data_json.update(_choreo_keys)

                # 是否开启了音频播放
                if self.config.get("play_audio", "enable"):
                    self.data_priority_insert("等待合成消息", data_json)
                return
            # 是否为本地问答音频
            elif message['type'] == "local_qa_audio":
                # 拼接json数据，存入队列
                data_json = {
                    "type": message['type'],
                    "tts_type": "none",
                    "voice_path": message['file_path'],
                    "content": message["content"]
                }

                # 是否开启了音频播放
                if self.config.get("play_audio", "enable"):
                    self.data_priority_insert("等待合成消息", data_json)
                return
            # 是否为助播-本地问答音频
            elif message['type'] == "assistant_anchor_audio":
                # 拼接json数据，存入队列
                data_json = {
                    "type": message['type'],
                    "tts_type": "none",
                    "voice_path": message['file_path'],
                    "content": message["content"]
                }

                # 是否开启了音频播放
                if self.config.get("play_audio", "enable"):
                    self.data_priority_insert("等待合成消息", data_json)
                return

            # 闲时任务
            elif message['type'] == "idle_time_task":
                # content_type 安全取值（2026-10-30 过滤审查批次）：text 类闲时消息
                # 无 content_type 键，原直接索引 KeyError 中断播报；["comment","reread"]
                # 分支为无生产者的死引用（复读退役）——仅保留 local_audio 分支，
                # 其余（text/TTS 类）照常落入下方合成链路
                if message.get('content_type') == "local_audio":
                    # A11（2026-10-22 审查批次，义务 R2-A11/E4）：本地音频类维持 enable
                    # 门控（原分支漏检直接入队，关闭态仍会播出——审查发现 R1(7)）；
                    # 本地音频不走 RealFace 豁免（F-7：闲时音效不应推给数字人端）。
                    if not self.config.get("play_audio", "enable"):
                        return
                    # 拼接json数据，存入队列
                    data_json = {
                        "type": message['type'],
                        "tts_type": "none",
                        "voice_path": message['file_path'],
                        "content": message["content"]
                    }
                    
                    self.data_priority_insert("等待合成消息", data_json)

                    return
            # 按键映射 本地音频
            elif message['type'] == "key_mapping" and "file_path" in message:
                # 拼接json数据，存入队列
                data_json = {
                    "type": message['type'],
                    "tts_type": "none",
                    "voice_path": message['file_path'],
                    "content": message["content"]
                }

                # 是否开启了音频播放
                if self.config.get("play_audio", "enable"):
                    self.data_priority_insert("等待合成消息", data_json)
                return

            # 是否语句切分——编组占位改造（2026-11-28 设计对齐批次）：切分不再
            # 在生产侧逐段回填 message_queue（一条 23 段回复曾占 23 位撑爆
            # message_queue_max_len=20，引发满载驱逐潮与整组丢弃，log13 实证），
            # 改为全文单条目入队（编组占 1 位）+ _inline_split 标记，由合成
            # worker pop 后在编组内部逐段合成（_inline_split_synth，每段经
            # synth_gate 背压）。待处理队列由此只承载编组级占位（设计关键点二）。
            if self.config.get("play_audio", "text_split_enable"):
                sentences = self.common.split_sentences(message['content'])
                # 任务 12 根修遗留观测：段数峰值统计迁至 worker 内联切分处
                #（record_split_total），此处仅记录编组占位信息
                if len(sentences) > 1:
                    logger.info(
                        f"[编组占位] {message['type']} 全文单条目入队，将内联切分 "
                        f"{len(sentences)} 段（不再回填待处理队列占位）")
                    message["_inline_split"] = True
                self.data_priority_insert("等待合成消息", message)
            else:
                self.data_priority_insert("等待合成消息", message)
            

            # 单独开线程播放
            # threading.Thread(target=self.my_play_voice, args=(type, data, config, content,)).start()
        except Exception as e:
            logger.error(traceback.format_exc())
            return


    # voice_change 已随主流程变声退役（/autoplan 2026-10-22 批次 A-6：变声=独立
    # rvc-vc 流程不参与主流程；so_vits_svc 分支退役后本方法为空壳，一并移除）

    def _resolve_random_synth_speed(self):
        """A2（2026-10-22 审查批次）：随机语速源迁移合成侧（义务 R2-A2/spec C-1）。

        读 audio_random_speed.normal.{enable,speed_min,speed_max}——键位保留、
        语义变更为合成侧随机语速源（旧 pydub 读侧随路径退役）；enable=false 或
        取值非法时返回 None（不变速=系统默认）。
        边界：tts_type=none 的本地音频/点歌在 audio_synthesis 短路直插播放队列、
        不经本函数，天然满足"本地音频与点歌不变速"边界声明（song 条目
        tts_type=none 已带标记，Feasibility 条件核实关闭）。
        """
        try:
            if not self.config.get("audio_random_speed", "normal", "enable"):
                return None
            _warn = lambda m: logger.warning(f"[变速] {m}")
            lo = clamp_speed_factor(self.config.get("audio_random_speed", "normal", "speed_min"), log_bad=_warn)
            hi = clamp_speed_factor(self.config.get("audio_random_speed", "normal", "speed_max"), log_bad=_warn)
            lo, hi = min(lo, hi), max(lo, hi)
            factor = random.uniform(lo, hi)
            logger.info(f"[变速] 随机语速 factor={factor:.3f}（域 [{lo}, {hi}]）")
            return factor
        except Exception:
            logger.error(traceback.format_exc())
            return None

    def _build_play_entry(self, message, voice_tmp_path, synth_speed=None):
        """拼接播放条目 json（put_to_queue/流式分段 sink 共用，2026-10-30
        审查批次提取——分段入队与单文件入队键面同源，防漂移）。"""
        data_json = {
            "type": message['type'],
            "voice_path": voice_tmp_path,
            "content": message["content"]
        }

        # 任务 12 根修：切分段组绑定透传（音频队列丢段可见面，queue_manager 消费）
        if message.get("split_group"):
            data_json["split_group"] = message["split_group"]

        # 配对链绑定透传（2026-11-28 审查验证批次根修）：voice 条目此前不带
        # reply_link——①voice 满载规则4'（配对成员豁免）判定恒 None=死代码，
        # 念白满载仍被规则4 丢弃（log15 念白丢失修复实际无效）；②消费出队
        # 回执 reply_gate_track_popped 取 link 恒 None 提前 return，念白 pending
        # 登记/解除链级语义全失效（配对门退化为 type 级近似）。补透传救活两处。
        if message.get("reply_link"):
            data_json["reply_link"] = message["reply_link"]

        # D-22：流式回复分句标记透传（queue_manager 连续对话待播舍弃豁免判定）
        if message.get("talk_stream"):
            data_json["talk_stream"] = True

        # P26：合成侧已应用语速时随条目透传（playback_manager 据此跳过 pydub 变速）
        if synth_speed is not None:
            data_json["synth_speed"] = synth_speed

        # O6/O7（2026-10-28 消费批次）：编排实例序号+插队权重透传到播放条目——
        # 播放完成回执按 choreo_step_id 精确关联（同内容重复入队不误配），
        # data_priority_insert 按 priority_override 插队（高于常规语音域）
        if message.get("choreo_step_id"):
            data_json["choreo_step_id"] = message["choreo_step_id"]
        if message.get("priority_override") is not None:
            data_json["priority_override"] = message["priority_override"]

        # bind 锚透传（2026-12-26 队列协同批次）：触发绑定键随播放条目透传——
        # 完成回执携带键（消费对账台账登记，出队重放短路数据源）。
        if message.get("choreo_link"):
            data_json["choreo_link"] = message["choreo_link"]

        if "insert_index" in message:
            data_json["insert_index"] = message["insert_index"]

        return data_json

    async def tts_handle(self, message):
        """根据本地配置，使用TTS进行音频合成，返回相关数据

        Args:
            message (dict): json数据，含tts配置，tts类型

        Returns:
            dict: json数据，含tts配置，tts类型，合成结果等信息
        """

        try:
            # 配置热同步（2026-10-29）：webui 改键落盘后无需重启即生效（mtime 门控，
            # 未变化零开销）；置于本链所有 config 读取之前（need_lang/params 装配）
            self._sync_config_from_disk()
            # A2：随机语速源合成侧解析（enable=false → None=系统默认；本地音频不经此路径）
            _random_speed = self._resolve_random_synth_speed()
            # 流式分段清单（2026-10-30 审查批次）：仅 gpt_sovits 分支填充
            seg_paths_collector: list = []

            if message["tts_type"] == "gpt_sovits":
                # P25 键面重构（实测修复）：旧 data.language/api_0322/api_0706/v2_api_0821/webtts
                # 键随参数精简退役——inproc 装配走 params 白名单（my_tts._gpt_sovits_inproc），
                # api 兜底路径用 .get({}) 保旧结构不炸。语言：params.text_lang 缺省"自动识别"
                # （动态检测后回写代码值，inproc 装配透传）。
                _gdata = message["data"]
                _params = _gdata.get("params") or {}
                _lang_raw = _params.get("text_lang") or _gdata.get("language") or "自动识别"
                if _lang_raw == "自动识别":
                    # 动态检测语言（ref_free 模式配套）——2026-10-22 批次（P13 潜伏缺陷修复）：
                    # 原调用的 common.lang_check 已弃用不存在（AttributeError 雷），
                    # 改走新建轻量 lang_check（TextMixin，粤/谚/假/拉/汉字符区段判定）
                    language = self.common.lang_check(message["content"])
                    logger.debug(f'language={language}')
                    _lang_code = language if language in ("en", "zh", "ja", "ko") else "zh"
                    _params.setdefault("text_lang", _lang_code)
                else:
                    # 显示名→代码值（inproc 装配 text_lang 需代码值；params.text_lang 优先已回写）
                    _name_to_code = {"英文": "en", "中文": "zh", "日文": "ja", "韩文": "ko",
                                     "所有": "auto", "粤语": "auto_yue"}
                    _lang_code = _name_to_code.get(_lang_raw, _params.get("text_lang", "zh"))
                    language = _lang_code

                # need_lang（回复语言）映射覆盖 params 静态值（G3/spec L1 落地路径，2026-10-22）——
                # 代码值直通 data.language→my_tts._gpt_sovits_inproc merged.text_lang→引擎
                # （{none→auto, zh→zh, en→en, jp→ja, ko→ko, yue→auto_yue}）
                _need_lang = self.config.get("need_lang") or "none"
                _need_to_text_lang = {"none": "auto", "zh": "zh", "en": "en",
                                      "jp": "ja", "ko": "ko", "yue": "auto_yue"}
                if _need_lang in _need_to_text_lang:
                    _lang_code = _need_to_text_lang[_need_lang]
                    language = _lang_code

                # 兜底数据链收敛（TODOS 基础功能节 #10 评估落地）：my_tts.gpt_sovits_api
                # 旧六分支退役为 v2 单通道（params 装配）——本构造同步清理死键
                # （type/gradio_ip_port/api_0322/api_0706/v2_api_0821/webtts，UI 侧
                # 已无参数卡+config 无存量，透传键无消费端）。
                # 流式分段（2026-10-30 审查批次，TTS 页"流式输出"开关）：引擎逐段
                # 产出即独立入队（首段不等全文合成完）——sink 在合成线程内同步执行，
                # data_priority_insert 持锁安全；条目键面与 put_to_queue 同源
                # （_build_play_entry）。段清单经 data 回传（gpt_sovits_api 返回值
                # 保持 audio_path str 契约不变），tts_handle 尾段收进 result。
                _stream_on = bool((self.config.get("gpt_sovits", "stream_reply") or {}).get("enable", False)
                                  if isinstance(self.config.get("gpt_sovits", "stream_reply"), dict)
                                  else self.config.get("gpt_sovits", "stream_reply", False))

                def _on_segment(seg_path, idx, _m=message, _speed=_random_speed,
                                _collector=seg_paths_collector):
                    _collector.append(seg_path)
                    _entry = self._build_play_entry(_m, seg_path, synth_speed=_speed)
                    if (self.config.get("play_audio", "enable")
                            or is_realface_active(self.config)):
                        self.data_priority_insert("待播放音频列表", _entry)

                data = {
                    "api_ip_port": _gdata.get("api_ip_port", ""),
                    "params": _params,
                    "ref_audio_path": _gdata.get("ref_audio_path", _params.get("ref_audio_path", "")),
                    "prompt_text": _gdata.get("prompt_text", _params.get("prompt_text", "")),
                    "prompt_language": _gdata.get("prompt_language", _params.get("prompt_lang", "zh")),
                    "language": _lang_code,
                    "cut": _gdata.get("cut", _params.get("text_split_method", "cut3")),
                    # P26/A2：运行时语速透传（合成参数变速；None=系统默认）
                    "speed": _random_speed,
                    "content": message["content"]
                }
                if _stream_on:
                    data["_on_segment"] = _on_segment

                voice_tmp_path = await self.my_tts.gpt_sovits_api(data)
            elif message["tts_type"] == "edge_tts":
                # edge-tts 合成（切片 3：WebTTS 退役改用 EDGE-TTS；P26/A2 语速经 rate 映射+pitch 联动）
                voice_tmp_path = await self.my_tts.edge_tts_api({
                    "content": message["content"],
                    "speed": _random_speed,
                })
            elif message["tts_type"] == "none":
                # Audio.voice_tmp_path_queue.put(message)
                voice_tmp_path = None

            message["result"] = {
                "code": 200,
                "msg": "合成成功",
                "audio_path": voice_tmp_path
            }
            # 流式分段清单回收（2026-10-30 审查批次）：非空=流式模式（audio_synthesis
            # 据此跳过 put_to_queue 防首段双播）
            if seg_paths_collector:
                message["result"]["segment_paths"] = list(seg_paths_collector)
            # P26/A2：合成侧已应用语速时随结果透传（播放侧据此识别；pydub 回退路径已退役）
            if voice_tmp_path and _random_speed is not None:
                try:
                    message["result"]["synth_speed"] = float(_random_speed)
                except (TypeError, ValueError):
                    pass
        except Exception as e:
            logger.error(traceback.format_exc())
            message["result"] = {
                "code": -1,
                "msg": f"合成失败，{e}",
                "audio_path": None
            }

        return message

    # A3（2026-10-22 审查批次）：send_audio_play_info_to_callback 方法随
    # play_audio.info_to_callback 参数退役删除——回路接收端（/callback 端点）本就
    # 仅打日志（死链，wait_play_audio_num 恒 0 从未写入），移除零功能损失；
    # builtin 完成回调注册一并移除（audio_core）。

    async def audio_synthesis_use_local_config(self, content, audio_synthesis_type="gpt_sovits"):
        """使用本地配置进行音频合成，返回音频路径（页面合成测试链 /tts/synthesize）

        【2026-10-22 审查批次自 processing_manager.py 迁入】——原文件随 pydub 变速
        路径（audio_speed_change）与文案合并（merge_audio_files）退役删除，本测试链
        方法为在飞消费点（web_server /tts/synthesize），迁移至 SynthesisMixin 保链。
        D-20 双代码路径纪律：本方法=页面测试链，与弹幕链（tts_handle）同键面但独立
        存在，改键面时两链同改。

        切片 3 键面重写（2026-10-20 实测修复）：与弹幕链同键面——gpt_sovits 参数装配
        收口在 _gpt_sovits_inproc（config.params 为事实来源，C-1），edge_tts 走
        edge_tts_api（voice/rate 自 edge_tts 节）。

        Args:
            content (str): 待合成的文本内容
            audio_synthesis_type (str, optional): 使用的tts类型. Defaults to "gpt_sovits".

        Returns:
            str: 合成的音频的路径（失败返回 None）
        """
        # 重载配置
        self.reload_config(self.config_path)

        voice_tmp_path = None
        if audio_synthesis_type == "gpt_sovits":
            data = {
                # P26：测试链默认语速取 params.speed_factor（与弹幕链 speed 透传同语义；
                # 测试链为静态配置语速，不走弹幕链随机语速源——语义差异登记 D-20）
                "speed": self.config.get("gpt_sovits", "params", "speed_factor"),
                "content": content
            }
            voice_tmp_path = await self.my_tts.gpt_sovits_api(data)
        elif audio_synthesis_type == "edge_tts":
            voice_tmp_path = await self.my_tts.edge_tts_api({"content": content})
        else:
            logger.error(f"不支持的合成类型：{audio_synthesis_type}（可选 gpt_sovits / edge_tts）")

        return voice_tmp_path


    async def my_play_voice(self, message):
        """合成音频并插入待播放队列

        Args:
            message (dict): 待合成内容的json串

        Returns:
            bool: 合成情况
        """
        # 2026-12-17 分段等待根修：seq 全路径 done 推进——早退（none 直通/
        # 预处理异常/空内容/合成失败）不推进 done 时，后续所有分段在保序闸
        # 各卡 30s（实拍 seq=16 反复超时×3 + 连锁超时链实证）。5 个早退点
        # 逐一补 done；闸超时放行同步标 done（连锁根除）。
        _seq = message.get("_synth_seq") if isinstance(message, dict) else None
        try:
            # 如果是tts类型为none，暂时这类为直接播放音频，所以就丢给路径队列
            if message["tts_type"] == "none":
                # 载荷预编码挂钩（2026-11-27 人声对齐根修）：song 切片入待播放
                # 队列即后台预编码 push_full 载荷（RIFF+16k PCM+base64）——
                # due 关键路径只剩 HTTP POST。根因：切片大文件同步编码在并发
                # TTS 合成（插播消息触发）抢占 CPU/GIL 时 2s+，人声受理晚于
                # 歌曲时间轴（log11 实测 seq0 受理迟 2.0s）。
                if (message.get("type") == "song"
                        and getattr(self, "realface_client", None) is not None):
                    try:
                        self.realface_client.prepare(message.get("voice_path") or "")
                    except Exception:
                        pass  # 预编码失败不阻塞入队（push_full 内联回退）
                self.data_priority_insert("待播放音频列表", message)
                QueueMixin._synth_order_done(_seq)
                return
        except Exception as e:
            logger.error(traceback.format_exc())
            QueueMixin._synth_order_done(_seq)
            return

        try:
            logger.debug(f"合成音频前的原始数据：{message['content']}")
            message["content"] = self.common.remove_extra_words(message["content"], message["config"]["max_len"], message["config"]["max_char_len"])
            # logger.info("裁剪后的合成文本:" + text)

            message["content"] = message["content"].replace('\n', '。')

            # 空数据就散了吧
            if message["content"] == "":
                QueueMixin._synth_order_done(_seq)
                return
        except Exception as e:
            logger.error(traceback.format_exc())
            QueueMixin._synth_order_done(_seq)
            return
        

        # 封装数据发到队列（/autoplan 2026-10-22 批次 A-6：变声已退役为独立
        # rvc-vc 流程，主流程音频直通入队——reply/read_comment 不再经变声环节）
        async def put_to_queue(message, voice_tmp_path, synth_speed=None):
            # 拼接json数据，存入队列（键面构造提取 _build_play_entry，流式分段共用）
            # 2026-12-17 D′ 入队保序闸：双 GSV 实例并行合成后完成顺序≠pop
            # 顺序——按 pop 序串行放行入队（合成已并行完成，闸只串行化
            # 「入队」一步——等待期是纯 asyncio 轮询不阻塞事件循环）。
            _seq = message.get("_synth_seq") if isinstance(message, dict) else None
            await self._synth_order_wait(_seq)
            data_json = self._build_play_entry(message, voice_tmp_path, synth_speed)

            # A11（2026-10-22 审查批次，义务 R2-A11/E4）：RealFace 推送链豁免 enable——
            # 数字人服务的音频不受 play_audio.enable 影响（设计开关行为条款）；
            # 豁免仅限经 TTS→push_full 的类型（本函数即 TTS 链收口）。
            _playback_gate = (self.config.get("play_audio", "enable")
                              or is_realface_active(self.config))
            # 是否开启了音频播放，如果没开，则不会传文件路径给播放队列
            if _playback_gate:
                self.data_priority_insert("待播放音频列表", data_json)

            # 完成标记（无论是否实际入队——_playback_gate=False 的空放行同样
            # 推进保序序号，防后续序号永久卡闸）
            QueueMixin._synth_order_done(_seq)
            return True


        _tts_t0 = time.time()
        # #4（2026-11-25 用户裁决）：GPU 信号量控制 TTS 并发上限（双 worker
        # 并行合成，洪峰吞吐提升；信号量类级共享，song 预合成等其它调用方
        # 同受控——GPU 过载保护）
        async with SynthesisMixin._synth_gpu_sem:
            resp_json = await self.tts_handle(message)
        if resp_json["result"]["code"] == 200:
            voice_tmp_path = resp_json["result"]["audio_path"]
        else:
            voice_tmp_path = None
        # T1 观测：TTS 合成耗时样本（成败分计，供吞吐/排队分析；异常吞掉不阻塞主链）
        try:
            from utils.obs_stats import record_tts
            record_tts(time.time() - _tts_t0, voice_tmp_path is not None)
        except Exception:
            pass

        if voice_tmp_path is None:
            logger.error(f"{message['tts_type']}合成失败，请排查服务端是否启动、是否正常，配置、网络等问题。如果排查后都没有问题，可能是接口改动导致的兼容性问题，可以前往官方仓库提交issue，传送门：https://github.com/Ikaros-521/AI-Vtuber/issues\n如果是GSV 400错误，请确认参考音频和参考文本是否正确，或替换参考音频进行尝试")
            # 报警重构（2026-10-26）：旧 abnormal_alarm_handle("tts")（错误计数+本地音频）
            # 退役，改走 alarm_notifier（webhook 推送，模块开关门控+60s 冷却）
            alarm_notifier.alarm_error(
                alarm_notifier.MODULE_TTS,
                f"TTS 合成失败（{message['tts_type']}）：{str(message.get('content', ''))[:80]}",
                fix_hint="排查 TTS 服务是否启动、配置与网络；GSV 400 请核对参考音频/文本")

            QueueMixin._synth_order_done(_seq)  # 合成失败也推进闸（分段等待根修）
            return False

        # 流式分段（2026-10-30 审查批次）：引擎逐段产出时 my_tts 在 sink 回调里
        # 已对每段（含首段）独立入队（首段即播、保序）——本层跳过 put_to_queue
        # 防首段双播，仅补记完整段集日志；单文件路径（流式关闭）走原路径。
        seg_paths = resp_json["result"].get("segment_paths") or []

        logger.info(f"[{message['tts_type']}]合成成功，合成内容：【{message['content']}】，音频存储在 {voice_tmp_path}")

        if seg_paths:
            logger.info(f"[{message['tts_type']}]流式分段完成：{len(seg_paths)} 段（首段 {os.path.basename(seg_paths[0])} 已随产出逐段入队）")
        else:
            await put_to_queue(
                message, voice_tmp_path,
                synth_speed=resp_json.get("result", {}).get("synth_speed"))

        return True
