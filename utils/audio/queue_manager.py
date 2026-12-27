"""
队列管理模块 - 管理消息队列和音频路径队列
"""

import asyncio
import os
import threading
import time
import traceback
from ..my_log import logger

# G2（2026-10-28 消费回传批次）：消费回执环形窗容量
_CONSUMED_RECEIPT_MAX = 50


def _split_group_note(data_json):
    """切分段组上下文附注（任务 12 根修，TODOS 2026-10-22 音频批次节）：长回复
    切分段带 split_group 组绑定（synthesis_manager 切分循环注入、put_to_queue
    透传）——队列取代/丢弃点的 log 附组上下文（第几段/共几段），失效模式恢复
    可定位可见面；非切分段返回空串。"""
    sg = data_json.get("split_group") if isinstance(data_json, dict) else None
    if not isinstance(sg, dict):
        return ""
    seq = sg.get("seq")
    return (f"〔长回复切分段：第 {seq + 1 if isinstance(seq, int) else '?'}/"
            f"{sg.get('total', '?')} 段〕")


def _is_song_slice_entry(e):
    """song 切片段判定（满载豁免/分账/驱逐候选排除共用单源）。"""
    return (isinstance(e, dict) and e.get("type") == "song"
            and bool(e.get("song_segment")))


def _is_bg_slice_entry(e):
    """背景流切片判定（2026-11-21 动态文案审查批次语义收口单源）：song 切片段
    /动态文案分段——编组序列不可丢，满载豁免+容量分账共用。"""
    return (isinstance(e, dict)
            and ((e.get("type") == "song" and e.get("song_segment"))
                 or (e.get("type") == "trends_copywriting"
                     and isinstance(e.get("split_group"), dict))))


# 一次性 TTS 产物前缀白名单（2026-12-20 音频生命周期加固批次）：my_tts 合成
# 落盘产物（GSV 进程内含流式 _seg 分段 / edge-tts）。点歌成品与切片、伴奏轨、
# /tts/preview 试听、inproc_warmup 预热等资产前缀不同，天然豁免删除。
_TTS_ARTIFACT_PREFIXES = ("gpt_sovits_inproc_", "edge_tts_")


def is_disposable_tts_artifact(path) -> bool:
    """TTS 一次性产物判定单源：消费端删除与启动清扫共用（防误删资产单点）。"""
    try:
        return os.path.basename(str(path or "")).startswith(_TTS_ARTIFACT_PREFIXES)
    except Exception:
        return False


def dispose_tts_artifact(path, context: str = "") -> None:
    """消费完成后删除一次性 TTS 产物（2026-12-20 加固批次）：原命名机制靠
    同名覆盖回收磁盘、无删除语义；唯一命名后由消费端显式删除。尽力而为
    （失败忽略——残留由启动清扫兜底），非白名单路径零操作。"""
    if not is_disposable_tts_artifact(path):
        return
    try:
        os.remove(str(path))
        logger.debug(f"[audio-lifecycle] 产物已删除{('（' + context + '）') if context else ''}：{path}")
    except OSError:
        pass


def _split_group_id_of(e):
    """条目 split_group.id 提取单源（S2 组完整性保护 2026-11-26）：无组=None。
    用于满载驱逐候选的「同组不互逐」过滤——同 split_group 的切分段互为组内
    序列，任一段被逐=回复/文案截断（log9 实证：7 段回复第 6/7 段入队时经
    同权重取代逐出第 2/3 段）。"""
    sg = e.get("split_group") if isinstance(e, dict) else None
    if isinstance(sg, dict) and sg.get("id"):
        return str(sg["id"])
    return None


def normal_queue_len(q):
    """容量分账口径单源（2026-11-21 队列优化批次 E3）：song 切片段=背景流
    不占普通音频队列容量、动态文案分段同入分账编组——两队列满载判定与长回复
    切分预检告警统一走本口径，消除告警虚报（点歌/文案在场时总队列长度≠普通
    容量占用量）。"""
    return sum(1 for e in q if not _is_bg_slice_entry(e))


class QueueMixin:
    """队列管理Mixin类"""
    
    def clear_queue(self, type: str="message_queue"):
        """清空 待合成消息队列|待播放音频队列

        Args:
            type (str, optional): 队列类型. Defaults to "message_queue".

        Returns:
            bool: 清空结果
        """
        try:
            if type == "voice_tmp_path_queue":
                if len(self.voice_tmp_path_queue) == 0:
                    return True
                with self.voice_tmp_path_queue_lock:
                    self.voice_tmp_path_queue.clear()
                return True
            elif type == "message_queue":
                if len(self.message_queue) == 0:
                    return True
                with self.message_queue_lock:
                    self.message_queue.clear()
                return True
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"清空{type}队列失败：{e}")
            return False

    def cancel_choreo_audio(self, step_id: str):
        """O8（2026-10-28 消费批次）：编排打断撤旧音轨——从两队列移除匹配
        choreo_step_id 的未消费条目（[:] 原地替换保对象身份，与锁外读者兼容）。

        已被消费者取出（合成中/播放中）的条目无法撤销：其完成回调因编排
        inflight 已重置被静默忽略（无错配副作用）。

        Returns:
            int: 撤销条数（两队列合计）
        """
        if not step_id:
            return 0
        removed = 0
        try:
            with self.message_queue_lock:
                keep = [d for d in self.message_queue
                        if not (isinstance(d, dict) and d.get("choreo_step_id") == step_id)]
                removed += len(self.message_queue) - len(keep)
                self.message_queue[:] = keep
            with self.voice_tmp_path_queue_lock:
                keep = [d for d in self.voice_tmp_path_queue
                        if not (isinstance(d, dict) and d.get("choreo_step_id") == step_id)]
                removed += len(self.voice_tmp_path_queue) - len(keep)
                self.voice_tmp_path_queue[:] = keep
            if removed:
                logger.info(f"编排打断撤销未消费音轨 {removed} 条（step_id={step_id}）")
        except Exception:
            logger.error(f"撤销编排音轨异常（忽略）：{traceback.format_exc()}")
        # F-ENG-3（T6-批）：撤销登记——无论扫描是否命中都登记（竞态窗口面正是
        # 「扫描时条目尚未入队，合成完成后才到」的迟到孤儿）；锁顺序与
        # data_priority_insert 拦截点一致（队列锁→登记锁，无反向嵌套）。
        self._register_cancelled_step(step_id)
        return removed

    def _register_cancelled_step(self, step_id: str):
        """登记已撤销编排 step_id（懒清理过期项；异常吞掉——登记失败不阻塞撤旧）"""
        try:
            now = time.monotonic()
            with QueueMixin._cancelled_choreo_lock:
                steps = QueueMixin._cancelled_choreo_steps
                for k in [k for k, ts in steps.items()
                          if now - ts > QueueMixin._CANCELLED_STEP_TTL_S]:
                    del steps[k]
                steps[str(step_id)] = now
        except Exception:
            logger.debug(f"撤销登记异常（忽略）：{traceback.format_exc()}")

    def _is_step_cancelled(self, step_id) -> bool:
        """step_id 是否处于撤销登记 TTL 内（异常保守 False——拦截失败退既有扫描语义）"""
        try:
            now = time.monotonic()
            with QueueMixin._cancelled_choreo_lock:
                ts = QueueMixin._cancelled_choreo_steps.get(str(step_id))
                return ts is not None and (now - ts) <= QueueMixin._CANCELLED_STEP_TTL_S
        except Exception:
            return False

    def get_audio_info(self):
        """获取音频队列信息

        TODOS 2026-10-28 消费逻辑审查 #4：builtin 播放器的 play() 是提前移交
        （满载背压上限 queue_max 条进 audio_json_list），已移交条目脱离
        voice_tmp_path_queue——wait_play_audio_num 叠加其内部队列深度，防观测
        面低估积压（仅统计语义，不影响 synth_gate_wait_s 等门控）。
        """
        info = {
            "wait_play_audio_num": len(self.voice_tmp_path_queue),
            "wait_synthesis_msg_num": len(self.message_queue),
        }
        player = getattr(self, "audio_player", None)
        if player is not None and hasattr(player, "internal_queue_len"):
            try:
                info["wait_play_audio_num"] += player.internal_queue_len()
            except Exception:
                pass  # 观测叠加失败不阻塞统计（快照尽力而为）
        # T1 观测面补齐包：丢弃分桶/消费延迟/合成吞吐摘要（观测面数据源单点；
        # D-1 常驻状态条 UI 消费留后续批次）
        try:
            from utils.obs_stats import snapshot as _obs_snapshot
            info["obs"] = _obs_snapshot()
        except Exception:
            pass
        return info

    # ------------------------------------------------------------------
    # G2（2026-10-28 消费回传批次）：音频条目消费完成回执（Sort 侧显式 API——
    # 图 v2.6 Frame→lineout→|回传|Sort 边的 Sort 侧落点）。类属性沿
    # message_queue 模式（Mixin 无 __init__，宿主继承共享）。
    # ------------------------------------------------------------------
    _consumed_receipts = []       # 环形窗（最近 _CONSUMED_RECEIPT_MAX 条回执）
    _consumed_total = 0           # 累计消费回执数
    _consumed_by_type = {}        # 累计分类型计数
    _consumed_mono_by_type = {}   # 分类型最近回执单调时刻（动态文案消费完成门 2026-11-26）
    _consumed_lock = threading.Lock()

    # F-ENG-3（T6-批 2026-11-06 协作机制流程审查）：编排撤销登记表——
    # CancelAudio 撤旧扫描（打断时刻）与 inflight 音轨合成完成入队（异步）
    # 之间存在竞态窗口：扫描后入队的迟到条目成孤儿音轨照常播出（画面/音频
    # 错配）。登记语义根治：cancel 时登记 step_id，此后 TTL 内该 step_id 的
    # 入队（两队列分支）一律按已撤销拦截。类属性沿 _consumed_* 模式。
    _cancelled_choreo_steps = {}  # step_id -> monotonic 撤销时刻
    _cancelled_choreo_lock = threading.Lock()
    _CANCELLED_STEP_TTL_S = 300.0  # 覆盖最长音轨生命周期（编排答谢为短音轨，300s 冗余）

    # 弹幕↔回复配对门状态（2026-11-16 中压实测批次：念白单飞）。生产端
    # comment_handler 给念白（read_comment 及助播同源条目）与 LLM 回复条目
    # 打同一 reply_link；消费出口（playback_manager 念白门）保证「念白 A →
    # 回复 A 消费后」才放行念白 B——根治弹幕快速进入时念白持续消费、回复
    # 堆积饿死（权重一致无法根治：回复经 LLM+TTS 延迟入队，生产时序天然
    # 乱序）。类属性沿 _cancelled_choreo 模式（Mixin 无 __init__）。
    _reply_gate_pending = {}    # reply_link -> monotonic（念白已消费、回复未出队）
    _reply_gate_abandoned = {}  # reply_link -> monotonic（无回复路径显式放弃/超时兜底）
    # S1 遗弃保护（2026-11-21 队列优化批次）：reply_link -> monotonic（回复组
    # 消费中——念白出队即登记、回复分段出队续期，TTL 兜底清理）
    _reply_gate_active = {}
    # S2 组完整性保护（2026-11-26 log9 实证修复）：split_group.id -> monotonic
    # （长回复切分组任一分段出队——合成侧/消费侧——即登记活跃，TTL 兜底清理）。
    # 实证场景：点歌 hold 期间 7 段回复的第 6/7 段经「同权重取代」逐出第 2/3 段
    # =组内自相蚕食（聊天源无 reply_link，S1 保护不覆盖）——活跃组段满载不丢
    # 不驱逐，且同组段永不互相驱逐。
    _split_group_active = {}
    # 配对门分级续等登记（2026-11-26 缺陷1 根修）：reply_link -> monotonic
    # （首次 15s 超时且组回复已在两队列可见 → 续等一轮 _READ_REPLY_GATE_EXTEND_S
    # 再放弃；已续等过仍超时=真失败）。登记随放弃/回复出队/生产端放弃三路清理，
    # 无独立 TTL 需求（pending 生命周期覆盖 extended）。
    _reply_gate_extended = {}
    _reply_gate_lock = threading.Lock()
    _REPLY_GATE_TTL_S = 120.0   # abandoned/pending 惰性清理上限
    _REPLY_GATE_ACTIVE_TTL_S = 300.0  # active 惰性清理上限（覆盖最长组消费周期）
    # R-A（2026-12-01 唱歌窗口批次 T1，G1 根修）：消费侧「已开始」登记表
    # ——link -> monotonic。与 _reply_gate_active（synth-pop 污染面：合成侧
    # pop 即登记，唱歌期点孵化链据此永久免替换）的关键差异=**写入点仅在
    # 消费出口**（reply_gate_track_popped 念白出队+回复段出队两分支，均续
    # 期）——「唱歌期已开始」从此=「已开始播出/消费」而非「合成已取件」。
    # 消费者=恒定替换与 song_reply_replace 两层的豁免判定（唱歌窗口门控下
    # 读本表；非唱歌期保持旧口径行为不变）。清扫：_sweep_reply_gate_stale
    # +abandon_reply_link 六表联动+TTL 兜底（E3：防 P2-6 无界增长回归）。
    _reply_gate_consume_active = {}
    # S-1a（2026-12-01 稳定性批次）：弹幕链预登记表——link -> gid（worker
    # pop 即登记，可见性配套：pop 后等槽期对配对门可见走续等不首轮弃）。
    # 独立 link 键表（_inline_groups_inflight 保持 gid→monotonic 契约，
    # 4 个 gid 读者+测试 set-stub 契约不动）。清除：abandon 六表联动+
    # inline 收口（_gid_registered 处）。
    _reply_group_preregistered = {}
    # S-4/T-1（2026-12-01 稳定性批次）：门超时弃链双写长 TTL 表——abandoned
    # 表 TTL 120s 被 sweep 清除后感知失效（slot 等待全周期 ≥300s），长表
    # TTL=组活跃上限 300s 保证弃链感知覆盖 slot 等待全周期。注册进
    # _sweep_reply_gate_stale 元组（守卫打 sweep 路径）。
    _reply_gate_abandoned_long = {}
    # LLM 在途供给登记（2026-11-27 二期·残留收口）：link -> monotonic
    # （生产端 LLM 调用前登记、回复入队/LLM 返回/放弃路径清除）——覆盖
    # 「念白/聊天消息已被合成取件、回复尚未入 message_queue」的 LLM 生成窗：
    # 一期文案供给判定仅借 S1 60s 在飞窗口罩住 comment 源（≤60s），
    # chatbox/voice 源（无 reply_link）零覆盖。键仅用于精确清除，不参与
    # 念白配对语义；TTL=120s 保险丝自愈 clear 遗漏，兜底触发记
    # llm_inflight_expired（LLM 失败旁证观测）。
    _llm_inflight = {}
    _LLM_INFLIGHT_TTL_S = 120.0
    # 内联编组在产登记（2026-11-28 死锁根修）：gid -> set 成员（编组占位
    # 内联切分开始登记、finally 清除）——组原子门供给判定信号。内联化后
    # message_queue 不再携带 split_group 条目，原「message_queue 同组条目」
    # 扫描对内联编组永远落空；「S2 活跃」单独为真时可能是孤儿组（log14
    # 实测 60s 静默），本集合=组段确实正在产出的硬信号（与 _synth_inflight
    # 同模式：GIL 原子操作，无锁）。由 synthesis_manager 侧读写。
    _inline_groups_inflight = {}  # gid -> monotonic 在产登记时刻（T3 面板显示在产时长；in 判定与 set 兼容）
    # 编组产段槽位（2026-11-28 审查验证批次·串行化方案）：同一时刻只允许
    # 一个编组在产段——双 worker 跨类型编组并发产段会让 voice 队列里两编
    # 组段交错，消费端两态组原子门在 voice 满且无本组段时放行其它条目（防
    # 死锁取舍），交错段被插队（审查症状②-1）。槽位串行化后 voice 内同时
    # 最多一个编组的段，交错从产端根治。None=空闲 / gid=占用中；threading.
    # Lock 只保护标志本身（短临界区），等待方用 await 轮询（不阻塞 worker
    # 线程事件循环，与 synth_gate 轮询模式一致）。等待中的编组停在 worker
    # 手里、不登记 S2/inflight 任何供给信号——消费端对其完全无感知，无死
    # 锁面；300s 保险丝强制接管防在产编组异常滞留（记录观测）。
    _inline_produce_slot = None
    _inline_produce_slot_lock = threading.Lock()
    # P1-2（2026-11-29 健全审查）：槽位持有者心跳（gid→monotonic），每段产出
    # 刷新、编组收口清除——takeover/重抢槽据此区分「合法长编组在产」与「真
    # 滞留」，防止误夺合法编组导致产段交错
    _inline_produce_beat = {}
    # 等槽编组计数（2026-11-28 设计规格 G2·文案让位轮转）：等待方在抢槽
    # 轮询前 +1（锁内），抢到/放弃后 -1——动态文案编组据此感知是否有编组
    # 等槽，段间主动让位（设计「文案处理中其它消息立刻处理，完成后继续
    # 文案」）。GIL 原子性不足（+1/-1 非原子），统一持 _inline_produce_slot_lock。
    _inline_produce_waiters = 0
    # 链槽位（2026-11-28 设计规格 G1·编组完整性）：弹幕「念白+LLM回复」=
    # 一个不可分割流程编组（设计重点1「处理完成以前更高权重的消息不能进入
    # 处理流程」）。念白 pop 即登记 link（合成窗口即阻塞），回复类条目收口
    # 续期；synth worker peek 循环见链预留阻塞时跳过队首优先 pop 链回复
    # （防双 worker 全阻塞死锁）。清除=abandon_reply_link（生产端放弃路径
    # 全覆盖）+ TTL 120s 惰性（对齐 _LLM_INFLIGHT_TTL_S，LLM 挂起不永久
    # 阻塞——超时后退化允许插队，编组完整性降级为尽力保证）。
    _chain_slot = {}
    _CHAIN_SLOT_TTL_S = 120.0

    def _sweep_reply_gate_stale(self, now):
        """P2-6（2026-11-29 健全审查）：配对门状态表 TTL 惰性扫描（须持
        _reply_gate_lock 调用）——pending 表原本无任何清扫点（abandon 只清
        本链、回复出队只清本链；LLM 失败且无放弃路径 / 回复被满载驱逐场景
        条目永久残留，24h 海量消息下无界增长）；abandoned 清扫原本只在
        abandon_reply_link 内触发（静默期不触发，同样残留）。统一挂在 S1
        高频登记入口（mark_reply_group_active）惰性清理。TTL
        _REPLY_GATE_TTL_S=120s 远大于配对门等待上限（15s+10s 续等），
        在途条目不受影响。"""
        for reg, ttl in (
                (QueueMixin._reply_gate_pending, QueueMixin._REPLY_GATE_TTL_S),
                (QueueMixin._reply_gate_abandoned, QueueMixin._REPLY_GATE_TTL_S),
                # R-A（2026-12-01 E3）：消费侧登记表纳入统一清扫（TTL=组活跃
                # 上限 300s——覆盖最长回复链消费周期，间奏间隔下界约束见
                # threshold_calibration 定标说明）
                (QueueMixin._reply_gate_consume_active,
                 QueueMixin._REPLY_GATE_ACTIVE_TTL_S),
                # S-4/T-1（2026-12-01 稳定性批次）：门超时弃链长 TTL 表——
                # 覆盖 slot 等待全周期（T-1 守卫打 sweep 路径）
                (QueueMixin._reply_gate_abandoned_long,
                 QueueMixin._REPLY_GATE_ACTIVE_TTL_S)):
            for k in [k for k, ts in reg.items() if now - ts > ttl]:
                del reg[k]

    def abandon_reply_link(self, link):
        """生产端放弃配对：本条弹幕走无 LLM 回复路径（积分/按键映射/助播KB/
        本地问答/点歌/LLM 空回复等 return 分支）——对应念白不参与配对等待，
        消费门直接放行。异常吞掉（登记失败退超时兜底语义）。"""
        if not link:
            return
        try:
            now = time.monotonic()
            with QueueMixin._reply_gate_lock:
                gates = QueueMixin._reply_gate_abandoned
                for k in [k for k, ts in gates.items()
                          if now - ts > QueueMixin._REPLY_GATE_TTL_S]:
                    del gates[k]
                gates[str(link)] = now
                # 念白若已被消费（pending 在途），放弃=立即解除等待
                QueueMixin._reply_gate_pending.pop(str(link), None)
                # 分级续等登记同步解除（组已放弃，不再续等）
                QueueMixin._reply_gate_extended.pop(str(link), None)
                # S1：无回复路径同时解除组活跃保护（组已不存在遗弃面）
                QueueMixin._reply_gate_active.pop(str(link), None)
                # LLM 在途登记同步解除（2026-11-27 二期）：放弃路径若已 mark
                #（LLM 前挂钩后的 return 分支），零遗漏清回收音面
                QueueMixin._llm_inflight.pop(str(link), None)
                # R-A（2026-12-01 E3）：消费侧登记表六表联动——abandon 后死链
                # 不得再被消费侧豁免（R-B 保留判定读本表 TTL 内会误保留死链
                # 滞留条目，与「禁读污染面」意图自相矛盾）
                QueueMixin._reply_gate_consume_active.pop(str(link), None)
                # S-4/T-1（2026-12-01 稳定性批次）：门超时双写长 TTL 表联动
                # pop——abandon 清六表时同步清长表（弃链感知判定源统一收口）
                QueueMixin._reply_gate_abandoned_long.pop(str(link), None)
                # S-1a：预登记表联动 pop（弃链收口清理预登记，防死链预登记
                # 残留被可见性判定误读为在产）
                QueueMixin._reply_group_preregistered.pop(str(link), None)
                # 链槽位同步解除（2026-11-28 G1）：放弃=链完结，其它编组不再
                # 被本链预留阻塞（无回复路径念白 pop 时已因 abandon 不登记）
                QueueMixin._chain_slot.pop(str(link), None)
        except Exception:
            logger.debug(f"放弃回复配对登记异常（忽略）：{traceback.format_exc()}")

    def mark_llm_inflight(self, link=None):
        """LLM 在途供给登记（2026-11-27 二期）：LLM 调用前调用，返回生效键
        （供 clear_llm_inflight 精确清除；link 缺省=自动生成键，供 chatbox/
        voice 等无 reply_link 链路使用——登记只回答「有回复正在生成」，不
        参与念白配对语义）。入口惰性清理过期项（TTL 兜底记
        llm_inflight_expired）。异常吞掉（登记失败退一期 S1 借道语义）。"""
        try:
            now = time.monotonic()
            _key = str(link) if link else f"ch-{time.time_ns()}"
            with QueueMixin._reply_gate_lock:
                reg = QueueMixin._llm_inflight
                for k in [k for k, ts in reg.items()
                          if now - ts > QueueMixin._LLM_INFLIGHT_TTL_S]:
                    del reg[k]
                    try:
                        from utils.obs_stats import record_drop
                        record_drop("llm_inflight_expired")
                    except Exception:
                        pass
                reg[_key] = now
            return _key
        except Exception:
            logger.debug(f"LLM 在途登记异常（忽略）：{traceback.format_exc()}")
            return None

    def clear_llm_inflight(self, link):
        """LLM 在途解除（2026-11-27 二期）：回复入队/LLM 返回/流式产出/
        finally 兜底调用；link 缺省或未登记静默忽略。异常吞掉。"""
        if not link:
            return
        try:
            with QueueMixin._reply_gate_lock:
                QueueMixin._llm_inflight.pop(str(link), None)
        except Exception:
            logger.debug(f"LLM 在途解除异常（忽略）：{traceback.format_exc()}")

    def _llm_supply_active(self):
        """消费侧供给读（2026-11-27 二期，锁外短查、锁内零 IO）：任一 LLM
        登记在 TTL 内=有回复正在生成（message_queue 尚不可见的生成窗）。
        顺带惰性清理过期项。异常 fail-open False（不阻塞文案消费）。"""
        try:
            now = time.monotonic()
            with QueueMixin._reply_gate_lock:
                reg = QueueMixin._llm_inflight
                for k in [k for k, ts in reg.items()
                          if now - ts > QueueMixin._LLM_INFLIGHT_TTL_S]:
                    del reg[k]
                    try:
                        from utils.obs_stats import record_drop
                        record_drop("llm_inflight_expired")
                    except Exception:
                        pass
                return bool(reg)
        except Exception:
            return False

    def reply_gate_track_popped(self, data_json):
        """消费出口出队回执（锁外调用，播放器移交前）：念白出队→登记 pending；
        回复出队→解除 pending（回复开始消费，下一条念白放行）。异常吞掉。"""
        try:
            if not isinstance(data_json, dict):
                return
            now = time.monotonic()
            # S2 组完整性保护（2026-11-26）：切分组任一段出队=组进入消费
            # ——登记组活跃（不依赖 reply_link，聊天源长回复切分组同样
            # 受保护；组剩余段在两队列满载时不丢不驱逐，TTL 兜底）
            _sg = data_json.get("split_group")
            if isinstance(_sg, dict) and _sg.get("id"):
                with QueueMixin._reply_gate_lock:
                    gates = QueueMixin._split_group_active
                    ttl = self._group_active_ttl_s()
                    # B4 越界观测：TTL 保险丝失效计数（口径同 _mark_split_group_active）
                    ts = gates.get(str(_sg["id"]))
                    if ts is not None and (now - ts) > ttl:
                        try:
                            from utils.obs_stats import record_drop
                            record_drop("group_active_ttl_lapsed")
                        except Exception:
                            pass
                    for k in [k for k, ts in gates.items()
                              if now - ts > ttl]:
                        del gates[k]
                    gates[str(_sg["id"])] = now
                # 快照化（2026-11-26 二期）：组激活回填两队列同组条目
                self._stamp_queues_by_gid(_sg["id"], True)
            link = data_json.get("reply_link")
            if not link:
                return
            link = str(link)
            is_rc = (data_json.get("type") == "read_comment"
                     or data_json.get("producer_type") == "read_comment")
            now = time.monotonic()
            with QueueMixin._reply_gate_lock:
                if link in QueueMixin._reply_gate_abandoned:
                    return  # 已放弃路径：不登记不解除
                # R-A（2026-12-01 T1）：消费侧「已开始」登记——两分支均写入/
                # 续期（F-1：仅念白单点写入则长链回复消费期无续期，TTL 过期
                # 被唱歌期恒定替换误顶替=预期①回归）。abandon 优先已在上方
                # return 保证（死链不复活）。
                QueueMixin._reply_gate_consume_active[link] = now
                if is_rc:
                    QueueMixin._reply_gate_pending[link] = now
                else:
                    QueueMixin._reply_gate_pending.pop(link, None)
                    # 分级续等登记同步解除（回复已出队，配对落地）
                    QueueMixin._reply_gate_extended.pop(link, None)
                    # S1（2026-11-21 队列优化批次）：回复分段出队=组进入连续消费
                    # ——登记/续期组活跃（TTL 兜底），组剩余段在两队列满载时
                    # 不丢不驱逐（完整处理并消费闭环）
                    QueueMixin._reply_gate_active[link] = now
                # 快照化（2026-11-26 二期）：S1 组活跃回填（consumer 出队路径
                # 锁外调用——调用方 playback 在 voice 锁释放后调用，无重入面）
                _link_effective = str(link)
            if not is_rc:
                self._stamp_queues_by_link(_link_effective, True)
        except Exception:
            logger.debug(f"念白配对出队回执异常（忽略）：{traceback.format_exc()}")

    def mark_reply_group_active(self, link):
        """S1 遗弃保护登记（生产侧最早信号）：念白条目自待合成消息队列出队
        （合成开始）即登记组活跃——LLM 回复分段稍后异步入队时即刻受满载豁免
        保护（早于播放出口 pending 登记的窗口）。异常吞掉。"""
        if not link:
            return
        try:
            now = time.monotonic()
            with QueueMixin._reply_gate_lock:
                # P2-6：顺带惰性清理 pending/abandoned 残留（见 sweep 注释）
                self._sweep_reply_gate_stale(now)
                gates = QueueMixin._reply_gate_active
                for k in [k for k, ts in gates.items()
                          if now - ts > self._group_active_ttl_s()]:
                    del gates[k]
                gates[str(link)] = now
                # 快照化（2026-11-26 二期）：放弃链接不授予保护（与活查询
                # abandoned 优先语义一致）
                effective = str(link) not in QueueMixin._reply_gate_abandoned
            # 回填两队列同 link 条目快照（gate 锁外——组提前激活，先期入队
            # 的分段快照由此刷新；锁外调用点=_synth_worker pop 后，无锁重入面）
            self._stamp_queues_by_link(link, effective)
        except Exception:
            logger.debug(f"回复组活跃登记异常（忽略）：{traceback.format_exc()}")

    def _group_active_ttl_s(self):
        """S1/S2 组活跃 TTL 读侧（B1 阈值配置化 2026-11-26）：config 键
        filter.reply_group_active_ttl_s，缺省/非法=300（原类常量值）。
        定标依据见 utils/threshold_calibration.py。"""
        try:
            v = float(self.config.get("filter", "reply_group_active_ttl_s"))
        except (TypeError, ValueError, AttributeError):
            return 300.0
        return v if v > 0 else 300.0

    def _mark_split_group_active(self, group_id):
        """S2 组完整性保护登记（2026-11-26）：切分组任一分段出队（合成侧
        最早信号）即登记活跃——组剩余段在两队列满载路径不丢不驱逐，且同组
        段永不互相驱逐（不依赖 reply_link，聊天源切分组同覆盖）。异常吞掉。"""
        if not group_id:
            return
        try:
            now = time.monotonic()
            with QueueMixin._reply_gate_lock:
                gates = QueueMixin._split_group_active
                ttl = self._group_active_ttl_s()
                # B4 越界观测：TTL 保险丝失效计数（组停顿超 TTL 后恢复登记
                # ——此窗口内该组段曾失去快照保护，观测面可见）
                ts = gates.get(str(group_id))
                if ts is not None and (now - ts) > ttl:
                    try:
                        from utils.obs_stats import record_drop
                        record_drop("group_active_ttl_lapsed")
                    except Exception:
                        pass
                for k in [k for k, ts in gates.items()
                          if now - ts > ttl]:
                    del gates[k]
                gates[str(group_id)] = now
            # 回填两队列同组条目快照（先期入队段由此获得保护；锁外调用点
            # 同 mark_reply_group_active）
            self._stamp_queues_by_gid(group_id, True)
        except Exception:
            logger.debug(f"切分组活跃登记异常（忽略）：{traceback.format_exc()}")

    def _split_group_protected(self, data_json, exclude_song_active=False):
        """S2 组完整性保护判定（2026-11-26）：data_json 带 split_group 且组
        活跃（登记 TTL 内）→ 该段满载不丢不驱逐、同组段互不驱逐。

        exclude_song_active=True（驱逐候选过滤场景）时点歌 hold 期间不保护
        ——唱歌期回复组遵循「顶替-保留最新」最新优先语义，旧组让位新组；
        同组不互逐与入队豁免不受该开关影响（组完整性恒成立）。异常吞掉。"""
        if not isinstance(data_json, dict):
            return False
        sg = data_json.get("split_group")
        if not isinstance(sg, dict) or not sg.get("id"):
            return False
        gid = str(sg["id"])
        now = time.monotonic()
        try:
            with QueueMixin._reply_gate_lock:
                ts = QueueMixin._split_group_active.get(gid)
                active = (ts is not None
                          and (now - ts) <= self._group_active_ttl_s())
            if not active:
                return False
            if exclude_song_active and self._song_state_active():
                return False
            return True
        except Exception:
            return False

    @staticmethod
    def _insert_pos_before_copy_locked(queue):
        """文案让位插入位（2026-11-24 用户实测根修·第三层，须在队列锁持有内
        调用）：从队尾向前扫描，跳过动态文案条目（type=trends_copywriting），
        返回第一个非文案条目之后的位置——新条目越过所有待处理文案条目，但不
        越过其它消息（非文案条目间保持 FIFO，song 切片 seq 顺序因此保序）。
        队列全为文案 → 0（文案全部让位）。

        背景（用户实测铁证 log2.txt）：song 切片合成消息绝对队尾追加（R5b
        「不插队」），压在动态文案生产者一次性批量入队的 28 条文案消息（权重
        10）之后 position=28/29——合成线程逐条消费文案 ~2 分钟后才轮到切片
        合成，伴奏/人声迟迟不产（16:24:54 入队 → 16:26:55 才出音频）。
        文案让位任何消息在此对齐出队层让位与合成门口径。"""
        for i in range(len(queue) - 1, -1, -1):
            e = queue[i]
            if not (isinstance(e, dict) and e.get("type") == "trends_copywriting"):
                return i + 1
        return 0

    @staticmethod
    def _split_group_seq_insert_pos_locked(queue, data_json):
        """切分段 seq 有序插入位单源（2026-11-26 双 worker 乱序根修泛化，须持
        队列锁）：任意带 split_group{id,seq} 条目（动态文案分段/弹幕/聊天源
        长回复切分段）在待播放队列按组内 seq 有序插入——插到同组更大 seq 的
        首段之前，无更大 seq=追加队尾天然保序。

        泛化背景：2026-11-25 双 worker 乱序根修只覆盖动态文案分段，
        reply/comment 长回复切分段漏网——双 worker 合成完成序≠seq 序，
        消费侧组原子门按「第一个同组段」推进，乱序入库即按完成序倒序播出。

        权重排序不变式不受影响：同组段同权重，seq 有序插入落在同权重区段内
        （权重排序队列中更高权重条目必在同组段之前，插入点不越过它们）。
        song 切片段走 song_segment 字段（无 split_group）返回队尾；缺 seq
        防御性返回队尾。"""
        _sg = (data_json.get("split_group")
               if isinstance(data_json, dict) else None)
        _seq = (_sg.get("seq") if isinstance(_sg, dict) else None)
        if not (isinstance(_sg, dict) and _sg.get("id")
                and isinstance(_seq, int)):
            return len(queue)
        for i, it in enumerate(queue):
            it_sg = (it.get("split_group")
                     if isinstance(it, dict) else None)
            if (isinstance(it_sg, dict)
                    and it_sg.get("id") == _sg.get("id")
                    and isinstance(it_sg.get("seq"), int)
                    and it_sg["seq"] > _seq):
                return i
        return len(queue)

    def _reply_group_protected(self, data_json) -> bool:
        """弹幕问答编组遗弃保护判定（S1，2026-11-21 队列优化批次）：reply_link
        命中且组已进入消费流程（念白已出队 pending / 组活跃 TTL 内）→ 组剩余段
        在两队列满载时不丢不驱逐——兑现「处理到之后必须完整处理并消费」。
        未进入消费流程的组维持可插队/可同权重顶替语义（设计预期前半段）。"""
        if not isinstance(data_json, dict):
            return False
        link = data_json.get("reply_link")
        if not link:
            return False
        link = str(link)
        now = time.monotonic()
        try:
            with QueueMixin._reply_gate_lock:
                if link in QueueMixin._reply_gate_abandoned:
                    return False
                if link in QueueMixin._reply_gate_pending:
                    return True
                ts = QueueMixin._reply_gate_active.get(link)
                return ts is not None and (now - ts) <= self._group_active_ttl_s()
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 保护判定快照化（2026-11-26 队列审查缺陷2 根治）：条目入队时把 S1/S2
    # 保护判定结果冻结进条目自身字段（_guard_link_active/_guard_sg_active），
    # 驱逐/顶替候选过滤只读字段——判定与动作使用同一份状态（TOCTOU 根治），
    # 且满载扫描不再对每个候选嵌套获取 gate 锁（锁内开销下降）。
    # 快照同步：① 入队时活查询 stamp（决策时刻即冻结）；② 组激活/解除时
    # 回填刷新两队列同组条目（保持与活查询语义一致）。TTL 过期后快照可能
    # 偏保守（多保护少驱逐）——TTL 本身是保险丝，方向安全可接受。
    # ------------------------------------------------------------------

    @staticmethod
    def _stamp_guard_new(data_json, reply_protected, sg_protected):
        """新条目入队 stamp（调用方已算出活查询结果，零额外查询）。"""
        if isinstance(data_json, dict):
            data_json["_guard_link_active"] = bool(reply_protected)
            data_json["_guard_sg_active"] = bool(sg_protected)

    def _stamp_queues_by_link(self, link, active):
        """S1 快照回填（gate 锁外调用）：刷新两队列中同 reply_link 条目的
        _guard_link_active。逐队列独立取锁（不嵌套），不破坏队列锁→登记锁序。"""
        if not link:
            return
        link = str(link)
        for qname in ("message_queue", "voice_tmp_path_queue"):
            try:
                q = getattr(self, qname)
                lk = getattr(self, qname + "_lock")
                with lk:
                    for e in q:
                        if (isinstance(e, dict)
                                and str(e.get("reply_link") or "") == link):
                            e["_guard_link_active"] = bool(active)
            except Exception:
                pass  # 回填失败退超时兜底语义（观测不阻塞主链）

    def _stamp_queues_by_gid(self, gid, active):
        """S2 快照回填（gate 锁外调用）：刷新两队列中同 split_group.id 条目
        的 _guard_sg_active。锁序同上。"""
        if not gid:
            return
        gid = str(gid)
        for qname in ("message_queue", "voice_tmp_path_queue"):
            try:
                q = getattr(self, qname)
                lk = getattr(self, qname + "_lock")
                with lk:
                    for e in q:
                        sg = e.get("split_group") if isinstance(e, dict) else None
                        if (isinstance(sg, dict)
                                and str(sg.get("id") or "") == gid):
                            e["_guard_sg_active"] = bool(active)
            except Exception:
                pass

    def _candidate_reply_protected(self, entry) -> bool:
        """驱逐候选 S1 保护判定（快照单源）。"""
        return bool(entry.get("_guard_link_active")) if isinstance(entry, dict) else False

    def _reply_consume_active_locked(self, link, now) -> bool:
        """R-A（2026-12-01 T1）消费侧「已开始」活判定（须持 _reply_gate_lock）
        ——唱歌窗口替换豁免的单源判定：pending（念白已播、回复未出队）∨
        consume_active TTL 内（任一段已消费）。**不读 _reply_gate_active**
        （synth-pop 污染面）与快照（_stamp 回填永真，F-3）。"""
        link = str(link) if link else ""
        if not link or link in QueueMixin._reply_gate_abandoned:
            return False
        if link in QueueMixin._reply_gate_pending:
            return True
        ts = QueueMixin._reply_gate_consume_active.get(link)
        return ts is not None and (now - ts) <= self._group_active_ttl_s()

    def _reply_consume_active(self, link) -> bool:
        """R-A 消费侧活判定锁外版（自取 gate 锁，短查）。异常 fail-open
        False（替换语义优先——判定失败宁可顶替不误保护）。"""
        if not link:
            return False
        try:
            with QueueMixin._reply_gate_lock:
                return self._reply_consume_active_locked(link, time.monotonic())
        except Exception:
            return False

    def _candidate_sg_protected(self, entry, exclude_song_active=False) -> bool:
        """驱逐候选 S2 保护判定（快照单源；exclude_song_active 语义与
        _split_group_protected 一致——唱歌期活跃组不再作为不可驱逐候选，
        唱歌期「顶替-保留最新」依赖此语义）。"""
        if not isinstance(entry, dict) or not entry.get("_guard_sg_active"):
            return False
        if exclude_song_active and self._song_state_active():
            return False
        return True

    def _bind_cancel_receipt(self, entry, reason: str = ""):
        """voice 层驱逐/顶替的 bind 台账收口（AUTO-16 残余缺口①，2026-12-27
        用户批准处置方案）：消息已从待处理消息队列 pop（开始事件已发起=画面
        已在播）后，其音频条目在待播放队列被规则 2/3 驱逐或唱歌期顶替——
        补挂取消事件（on_message_cancelled：pending 同步移除+活动序列判死+
        清延迟抢占，模式同恒定替换取消事件/PR #35）+消费台账回执（视为消费
        完成；被逐条目永不到达推送回执点=与 RealFace 主路径/D2 强切记账互斥
        不双报）。仅 choreo_link 条目进对账面（无键条目无幽灵序列面）；
        reply_link 的 abandon 由驱逐方既有逻辑承担（配对组整组驱逐/唱歌顶替
        已在位），此处不重复。异常隔离——回执不得影响入队链。"""
        if not isinstance(entry, dict):
            return
        link = entry.get("choreo_link")
        if not link:
            return
        if link:
            try:
                from utils.orchestration.choreographer import get_choreographer
                ch = get_choreographer()
                if ch is not None:
                    ch.on_message_cancelled(str(link), time.monotonic())
            except Exception:
                pass
        try:
            self.report_consumed(entry.get("type", ""),
                                 entry.get("content", ""))
        except Exception:
            pass
        try:
            from utils.obs_stats import record_drop
            record_drop("voice_evict_bind_cancel")
        except Exception:
            pass
        logger.info(
            f"[bind] voice 层驱逐/顶替台账收口（{reason or 'voice_evict'}）："
            f"choreo_link={link}【{str(entry.get('content', '') or '')[:30]}】"
            "——画面已在播而音频被删，取消回执+视为消费完成（残余缺口①）")

    def _evict_reply_pair_group_locked(self, queue, cand_idx):
        """未激活回复配对组整组驱逐（2026-11-25 用户裁决#6，须持队列锁）。

        背景：队满驱逐候选虽排除受保护回复组（_reply_group_protected），
        但未激活念白（组未进入消费流程）不在保护范围——单条驱逐会把念白/
        配对回复拆散，其组回复失去配对对象（靠 15s 超时兜底放行，产生 15s
        延迟毛刺）。裁决：未激活念白可以驱逐，但须与配对 LLM 回复整组同逐。

        语义：候选条目带 reply_link 且组未激活 → 驱逐该 link 全部在队条目
        （未激活念白+配对回复分段），并 abandon_reply_link 解除配对门；
        无 link 候选（普通条目）→ 维持单条驱逐。abandon 在队列锁内调用与
        P1 顶替批次锁序先例一致（队列锁→gate 锁，无反向嵌套）。

        Returns: 被驱逐条目列表（恒非空）。"""
        cand = queue[cand_idx]
        link = cand.get("reply_link") if isinstance(cand, dict) else None
        # 快照化（2026-11-26 二期）：候选保护判定读条目冻结快照
        if not link or self._candidate_reply_protected(cand):
            return [queue.pop(cand_idx)]
        link = str(link)
        evicted = [e for e in queue
                   if isinstance(e, dict) and str(e.get("reply_link")) == link]
        queue[:] = [e for e in queue
                    if not (isinstance(e, dict) and str(e.get("reply_link")) == link)]
        self.abandon_reply_link(link)
        try:
            from utils.obs_stats import record_drop
            record_drop("reply_pair_group_evict", len(evicted))
        except Exception:
            pass
        logger.info(
            f"未激活回复配对组整组驱逐 {len(evicted)} 条（link={link}，"
            f"含念白与配对回复，abandon 已解除配对门）："
            f"组首【{str(evicted[0].get('content', '') or evicted[0].get('voice_path', ''))[:30]}】")
        return evicted

    # ---------- P1 点歌期弹幕回复「顶替-保留最新」（2026-11-21 用户实测批次） ----------

    @staticmethod
    def _is_reply_entry(e) -> bool:
        """弹幕问答回复组条目判定：带 reply_link 且非念白（念白 read_comment
        本身属配对源不属回复组，唱歌期间念白照常间奏消费）。"""
        return (isinstance(e, dict) and e.get("reply_link")
                and not (e.get("type") == "read_comment"
                         or e.get("producer_type") == "read_comment"))

    def _song_state_active(self) -> bool:
        """点歌窗口状态判定（无锁启发式——调用方可能已持队锁，本方法不再取
        锁防自锁）：song 锚在位（唱歌/垃圾时间）或待播放队列存在 song 切片段
        （点歌触发→前奏等待窗口，锚尚未建立）。"""
        try:
            anchor = getattr(self, "_song_anchor", None)
            if anchor and anchor.get("t0") is not None:
                return True
            return any(_is_song_slice_entry(e) for e in self.voice_tmp_path_queue)
        except Exception:
            return False

    def _discard_stale_replies_for_song(self, data_json):
        """点歌窗口期弹幕回复「顶替-保留最新」（P1，2026-11-21 用户实测批次，
        待播放队列层；内部自取 voice_tmp_path_queue_lock——锁外调用）。

        用户设计预期：点歌触发后，前奏/间奏人声静音期只插播最新的高权重音频，
        人声结束后也从最新的开始播报；唱歌期间产生的旧回复直接舍弃——不将
        这期间所有 LLM 回复依次全量播报。实现：新的回复组段入队成功后，扫描
        待播放队列舍弃其它更旧的回复组段（S1 受保护组豁免——消费中组原子性
        优先）；被舍弃组经 abandon_reply_link 解除念白单飞门/活跃保护，防止
        配对门空等 15s 超时阻塞后续念白。"""
        if not self._is_reply_entry(data_json):
            return
        if not self._song_state_active():
            return
        new_link = str(data_json.get("reply_link"))
        dropped_links = []
        dropped_entries = []
        with self.voice_tmp_path_queue_lock:
            kept = []
            for e in self.voice_tmp_path_queue:
                if (self._is_reply_entry(e)
                        and str(e.get("reply_link")) != new_link
                        # R-A（2026-12-01 G3 根修）：豁免改读消费侧活表——旧
                        # 快照 _candidate_reply_protected 被 synth-pop 回填永真
                        # （G3：两层 0 次触发的 voice 层死因），唱歌期点孵化链
                        # 不再豁免；链收口（pending 清+consume_active TTL 过）
                        # 后恢复可顶替。本层仅在唱歌窗口运行（上方门控）。
                        and not self._reply_consume_active(
                            str(e.get("reply_link")))):
                    dropped_links.append(str(e.get("reply_link")))
                    dropped_entries.append(e)
                    continue
                kept.append(e)
            if not dropped_links:
                return
            self.voice_tmp_path_queue[:] = kept
        for lk in dict.fromkeys(dropped_links):
            self.abandon_reply_link(lk)
        # 缺口①（2026-12-27）：被顶替舍弃条目的 bind 台账收口（画面已在播而
        # 音频被删=静默尾巴）——abandon（既有）承担 reply_link，此处只补
        # choreo_link 取消回执+消费台账
        for _e in dropped_entries:
            self._bind_cancel_receipt(_e, reason="song_reply_replace")
        try:
            from utils.obs_stats import record_drop
            record_drop("song_reply_replace", len(dropped_links))
        except Exception:
            pass
        logger.info(
            f"[song] 唱歌期回复顶替：舍弃旧回复组段 {len(dropped_links)} 条"
            f"（links={sorted(set(dropped_links))}），保留最新"
            f"【{str(data_json.get('content', ''))[:30]}】")

    def _purge_links_from_voice(self, links):
        """2026-12-01 二轮实测反馈（全局消费侧口径配套）：被顶替链的 voice
        已合成段同步出队——防已废弃回复照播（弹幕1 播完进最新链语义的必要
        组成；F-4 TODOS 方向提前）。**锁外调用**（调用点在 message_queue_lock
        释放后的收尾区；本方法自取 voice 锁，无嵌套）。观测桶
        replace_voice_purge。"""
        if not links:
            return
        _link_set = {str(_l) for _l in links}
        try:
            with self.voice_tmp_path_queue_lock:
                _before = len(self.voice_tmp_path_queue)
                self.voice_tmp_path_queue[:] = [
                    e for e in self.voice_tmp_path_queue
                    if not (isinstance(e, dict) and e.get("reply_link")
                            and str(e.get("reply_link")) in _link_set)]
                _purged = _before - len(self.voice_tmp_path_queue)
            if _purged:
                try:
                    from utils.obs_stats import record_drop
                    record_drop("replace_voice_purge", _purged)
                except Exception:
                    pass
                logger.info(
                    f"[替换联动] 被顶替链 voice 滞留段同步出队 "
                    f"{_purged} 条（links={sorted(_link_set)}）——"
                    "已废弃回复不照播（全局消费侧口径配套）")
        except Exception:
            logger.debug(f"[替换联动] voice 滞留段清理异常（忽略）："
                         f"{traceback.format_exc()}")

    # ---------- 合成背压门（2026-11-16 消费回传背压批次，用户高压实测） ----------
    # 问题：合成线程无背压持续产音频，待播放队列不断增长（高压下打满 max_len
    # 触发满载驱逐——驱逐发生在 TTS 之后=成本白付）。门控：待播放队列深度
    # ≥门限时合成线程暂停 pop，消费出队回执（notify_synth_gate）后放行——
    # 供需速率匹配，溢出从"合成后驱逐"前移到待合成队列（drop-only，合成前）。
    _synth_gate_cond = threading.Condition()  # 消费出队回执唤醒（超时轮询兜底）

    def _prune_song_window_chains(self):
        """R-B（2026-12-01 唱歌窗口批次 T2，G4 根修）：人声结束（wrapping
        置位点）两队列弹幕问答链收缩快照——保留「消费中链 + 最新一条未消
        费链」，其余同链 abandon+出队（观测桶 song_window_prune）。

        挂点语义（E7）：wrapping 置位=末段受理（≈末段起播），先于垃圾时间
        自由消费开始——收缩先于倾泻，挂点不可挪到清锚点（那时垃圾时间 FIFO
        已把滞留链全量放出）。宿主=消费协程（音频线程专用循环，非 NiceGUI
        主循环，E4）：O(n) n≤10+豁免段微秒级 inline 安全；**须锁外调用**
        （置位点无队列锁，守卫钉死）。

        作用域（E2）：仅弹幕问答链（带 reply_link 的条目）；song 切片段/
        文案分段/编排条目（priority_override/choreo_step_id）不在链域不触
        碰——「锚存续期间文案一律留队」红线不受影响。

        保留判定（E1）：成员保护（_reply_gate_pending ∨ consume_active(TTL
        内) ∨ _llm_inflight，禁读 _reply_gate_active 污染面）∨ 扫描式最新
        选择（message_queue 中仍有该链未消费念白的链里 _enqueued_at 最新
        的一条整链保留——F-1/E1：成员测试在「最新链已孵化+LLM 完成」时序
        下是盲区，扫描式判定按队列实况选最新）。"""
        if not self._song_state_active():
            return
        try:
            now = time.monotonic()
            # ① 成员保护集合（gate 锁短查）+ 编排豁免集（无锁读条目字段）
            with QueueMixin._reply_gate_lock:
                _pending = set(QueueMixin._reply_gate_pending)
                _consume = {k for k, ts in QueueMixin._reply_gate_consume_active.items()
                            if (now - ts) <= self._group_active_ttl_s()}
                _llm = set(QueueMixin._llm_inflight)
            _member_kept = _pending | _consume | _llm  # E1：禁读 _reply_gate_active

            # ② 链域收集（逐队列独立取锁）+ 扫描式最新未消费念白链（E1）：
            # 「未消费念白」=message 占位（read_comment 在队）∨ voice 已合成
            # 念白音频滞留（synth 孵化态——E1 反例：最新链已孵化+LLM 完成
            # 时序下成员测试是盲区，扫描式按队列实况选最新）
            _chain_links = set()
            _latest_unconsumed_link = None
            _latest_enq = -1.0
            with self.voice_tmp_path_queue_lock:
                _voice_snapshot = list(self.voice_tmp_path_queue)
            for e in _voice_snapshot:
                if not isinstance(e, dict) or not e.get("reply_link"):
                    continue  # 链域外（song/文案/无链条目）不触碰
                if e.get("priority_override") is not None or e.get("choreo_step_id"):
                    continue  # E2 跳过集：编排插队音轨保真
                _chain_links.add(str(e.get("reply_link")))
            with self.message_queue_lock:
                _msg_snapshot = list(self.message_queue)
            for e in _msg_snapshot:
                if not isinstance(e, dict) or not e.get("reply_link"):
                    continue
                if e.get("priority_override") is not None or e.get("choreo_step_id"):
                    continue
                _chain_links.add(str(e.get("reply_link")))
            # 扫描式最新：两队列中仍有未消费念白的链（message 占位 read_comment
            # ∨ voice 已合成念白音频滞留）且链未被成员保护覆盖
            for e in _msg_snapshot + _voice_snapshot:
                if not isinstance(e, dict):
                    continue
                _l = e.get("reply_link")
                if not _l or str(_l) in _member_kept:
                    continue
                if (e.get("type") == "read_comment"
                        or e.get("producer_type") == "read_comment"):
                    try:
                        _enq = float(e.get("_enqueued_at") or 0.0)
                    except (TypeError, ValueError):
                        _enq = 0.0
                    if _enq > _latest_enq:
                        _latest_enq = _enq
                        _latest_unconsumed_link = str(_l)

            # ③ 幸存集=成员保护 ∨ 扫描式最新；其余链弃
            _keep_links = {_l for _l in _chain_links
                           if _l in _member_kept or _l == _latest_unconsumed_link}
            _drop_links = _chain_links - _keep_links
            if not _drop_links:
                return

            # ④ 执行：逐队列独立取锁移除被弃链条目（R-A 唱歌期口径下被弃链
            # 的 voice 滞留段由此同步出队——F-4 滞留窗口在收缩点终结）
            with self.voice_tmp_path_queue_lock:
                self.voice_tmp_path_queue[:] = [
                    e for e in self.voice_tmp_path_queue
                    if not (isinstance(e, dict) and e.get("reply_link")
                            and str(e.get("reply_link")) in _drop_links)]
            with self.message_queue_lock:
                self.message_queue[:] = [
                    e for e in self.message_queue
                    if not (isinstance(e, dict) and e.get("reply_link")
                            and str(e.get("reply_link")) in _drop_links)]
            for _lk in sorted(_drop_links):
                self.abandon_reply_link(_lk)
            try:
                from utils.obs_stats import record_drop
                record_drop("song_window_prune", len(_drop_links))
            except Exception:
                pass
            logger.info(
                f"[song] 唱歌窗口收缩（R-B）：人声结束保留消费中+最新链，"
                f"退役 {len(_drop_links)} 条（links={sorted(_drop_links)}，"
                f"幸存={sorted(_keep_links)}）")
        except Exception:
            logger.debug(f"[song] 唱歌窗口收缩异常（忽略，不影响消费）："
                         f"{traceback.format_exc()}")
    _SYNTH_GATE_BYPASS_PRIORITY = 500  # 高优豁免线（复读/编排 override=500）
    _SYNTH_GATE_POLL_S = 1.0  # 门控等待上限=轮询周期（覆盖漏通知路径）
    # #4 双 worker 在途合成计数（2026-11-25 用户裁决；单事件循环内自增自减
    # 无竞态）——flush_starved_playback_queue「无在途合成」判定依据
    _synth_inflight = 0

    # ---------- 合成入队保序闸（2026-12-17，#4 双 worker 防乱序） ----------
    # 背景：双 worker 并行合成下**完成顺序≠pop 顺序**（GSV 单实例互斥锁串行化
    # 时锁序=pop 序保序隐式成立——2026-12-18 D′ 双实例退役后 GSV 恒此形态；
    # edge-tts 等无锁引擎仍真并行）——播放入队乱序=播放内容错乱。本闸按
    # pop 序串行放行入队（合成仍可并行——闸只串行化「入队」这一步）。
    _synth_seq_next = 0      # 下一个待分配的合成序号（pop 时分配）
    _synth_seq_done = -1     # 已完成入队的最大序号（严格递增）
    _SYNTH_ORDER_TIMEOUT_S = 30.0  # 闸超时强制放行（某 worker 挂死不拖死全部）
    _SYNTH_ORDER_POLL_S = 0.05

    @staticmethod
    def _synth_seq_alloc() -> int:
        """pop 点分配合成序号（锁外调用——message_queue_lock 已持？否，
        pop 后调用=无锁；单事件循环内自增无竞态）。"""
        seq = QueueMixin._synth_seq_next
        QueueMixin._synth_seq_next += 1
        return seq

    @staticmethod
    def _synth_order_done(seq) -> None:
        """完成入队标记（严格递增：乱序完成序号不推进 done——后续序号
        在闸内等待，直到前序全部入队）。"""
        if seq is None:
            return
        if seq == QueueMixin._synth_seq_done + 1:
            QueueMixin._synth_seq_done = seq

    async def _synth_order_wait(self, seq) -> None:
        """入队保序等待（asyncio 轮询——worker 事件循环内不阻塞主循环）。

        放行条件：_synth_seq_done >= seq-1（前序全部入队）。超时强制放行
        （某 worker 异常挂死时不拖死整条合成链——fail-open）。
        2026-12-17 连锁根除：超时放行时同步标 done=max(done, seq)——否则
        卡死 seq 后面的每一条消息都要再等 30s（实拍 seq=16 反复超时×3+
        连锁超时链实证）；done 允许跳洞（>= 判定对洞免疫）。"""
        if seq is None:
            return
        deadline = time.monotonic() + QueueMixin._SYNTH_ORDER_TIMEOUT_S
        while QueueMixin._synth_seq_done < seq - 1:
            if time.monotonic() > deadline:
                logger.warning(f"[合成保序] seq={seq} 等待前序超时"
                               f" {QueueMixin._SYNTH_ORDER_TIMEOUT_S:.0f}s"
                               "——强制放行（fail-open 防死锁）+推进 done"
                               "（连锁超时根除）")
                if seq > QueueMixin._synth_seq_done:
                    QueueMixin._synth_seq_done = seq
                break
            await asyncio.sleep(QueueMixin._SYNTH_ORDER_POLL_S)

    def _synth_gate_depth_limit(self):
        """门限读侧（play_audio.synth_gate_depth，缺省 2；≤0=门禁用）。与首播
        阈值互锁防御：min_start_play>门限时取大——保证阈值可达（否则高压下
        待合成队列永不清空→E2 flush 不触发→永不开播）。"""
        try:
            limit = int(self.config.get("play_audio", "synth_gate_depth"))
        except (TypeError, ValueError):
            limit = 2
        if limit <= 0:
            return 0
        try:
            min_start = int(self.config.get("filter", "voice_tmp_path_queue_min_start_play") or 0)
        except (TypeError, ValueError):
            min_start = 0
        return max(limit, min_start) if min_start > 0 else limit

    def synth_gate_exempt(self, message) -> bool:
        """豁免判定（与既有机制联动，缺一不可）：
        - song 切片段：时间轴领先依赖预合成，门控会放大失步（e13 方向）；
        - 权重 ≥500（复读 reread_top_priority=500/编排 override=500）：保真
          "最高顺位"插队语义，不被门滞留 2 条播放时长；
        - reply_link 命中在途 pending（念白配对门）：配对回复被门滞留时念白
          单飞门 15s 超时兜底会被迫接管——配对机制退化为超时驱动，必须豁免；
        - 非 dict 条目防御放行。"""
        if not isinstance(message, dict):
            return True
        if message.get("type") == "song" and message.get("song_segment"):
            return True
        try:
            from utils.audio.audio_priority import entry_priority
            p = entry_priority(message, self.config.get("filter", "priority_mapping") or {})
        except Exception:
            p = None
        if p is not None and int(p) >= QueueMixin._SYNTH_GATE_BYPASS_PRIORITY:
            return True
        link = message.get("reply_link")
        return bool(link and str(link) in QueueMixin._reply_gate_pending)

    def _gate_normal_entries(self):
        """门控口径条目快照（2026-11-21 队列优化批次 E2）：待播放队列普通条目
        + builtin 播放器内部队列普通条目——本地路径 play() 提前移交，播放器
        内部队列才是真实积压点（旧口径只数待播放队列=门控盲区）。背景流切片
        （song 切片段/动态文案分段，_is_bg_slice_entry 单源）两处均排除：
        不占门控深度/秒数预算，其它消息的合成不被门滞留（2026-11-24 用户口径：
        文案让位任何消息——此前 song 请求消息排在队首仍被文案音频积压卡在
        合成门，实测文案全部消费完歌曲才起播；预合成/插队消费单源对齐
        normal_queue_len 分账口径）。"""
        entries = [e for e in self.voice_tmp_path_queue
                   if not _is_bg_slice_entry(e)]
        player = getattr(self, "audio_player", None)
        getter = (player.internal_normal_entries
                  if player is not None and hasattr(player, "internal_normal_entries")
                  else None)
        if callable(getter):
            try:
                entries.extend(getter() or [])
            except Exception:
                pass  # 快照失败退待播放队列口径
        return entries

    def synth_gate_wait_s(self, message) -> float:
        """合成背压门判定（须在 message_queue_lock 之外调用）。条目口径=待播放
        队列普通条目+播放器内部队列普通条目（E2 本地路径盲区修复；song 段=
        背景流不占容量，与满载分账同口径）。0=放行；>0=门控等待秒数（调用方
        等消费出队回执唤醒，超时轮询重查——队首可能已变为豁免条目，每轮重
        peek 重判）。

        压力口径（2026-12-16 用户设计澄清，取代 uc1a 2026-11-30 <= 口径）：
        待播放普通条目数 >= 门限即暂停合成（积压封顶在门限值），消费降到
        < 门限再继续——暂停期间新消息照常进待合成队列（优先级插队/同权重
        顶替/恒定同类型替换照常工作，同类只留最新）。"""
        if self.synth_gate_exempt(message):
            return 0.0
        entries = self._gate_normal_entries()
        limit = self._synth_gate_depth_limit()
        if limit <= 0:
            return 0.0
        return (QueueMixin._SYNTH_GATE_POLL_S
                if len(entries) >= limit else 0.0)

    def synth_gate_sleep(self, wait_s):
        """门控等待：消费出队回执（notify_synth_gate）提前唤醒；超时轮询兜底
        （覆盖 cancel_choreo_audio 等非常规出队路径的漏通知）。"""
        with QueueMixin._synth_gate_cond:
            QueueMixin._synth_gate_cond.wait(timeout=wait_s)

    def notify_synth_gate(self):
        """消费出队回执（消费循环每次成功出队后调用）：唤醒门控中的合成线程。
        异常吞掉——回执不得影响消费链。"""
        try:
            with QueueMixin._synth_gate_cond:
                QueueMixin._synth_gate_cond.notify_all()
        except Exception:
            pass

    def report_consumed(self, qtype: str = "", content: str = ""):
        """音频条目真实消费完成回执。

        接入点：playback_manager RealFace push_full 返回处 + audio_core builtin
        完成回调转发处（两路消费互斥不双报，G1）。维护环形回执窗+累计计数，
        供排序层/观测面查询（get_consumption_stats）；当前无排序决策依赖，
        仅观测透出（TODOS 2026-10-27 批 #1）。异常吞掉——回执不得影响消费链。"""
        try:
            receipt = {"ts": round(time.time(), 3), "type": str(qtype or ""),
                       "content": str(content or "")[:80]}
            with QueueMixin._consumed_lock:
                QueueMixin._consumed_total += 1
                t = receipt["type"]
                QueueMixin._consumed_by_type[t] = QueueMixin._consumed_by_type.get(t, 0) + 1
                # 分类型最近回执单调时刻（G2 扩展 2026-11-26）：动态文案触发门
                # 以「上一轮文案入队时刻之后的 trends_copywriting 消费回执」判定
                # 上一文案消费完成——RealFace 末段回执点=wait_last_push_displayed
                # （displayed 完成），builtin=完成回调，均为真实播完口径
                QueueMixin._consumed_mono_by_type[t] = time.monotonic()
                QueueMixin._consumed_receipts.append(receipt)
                if len(QueueMixin._consumed_receipts) > _CONSUMED_RECEIPT_MAX:
                    QueueMixin._consumed_receipts.pop(0)
        except Exception:
            logger.debug(f"消费回执记录异常（忽略）：{traceback.format_exc()}")

    def get_consumption_stats(self):
        """消费回执统计快照（累计计数+分类型计数+最近 10 条回执）。"""
        with QueueMixin._consumed_lock:
            return {
                "total_consumed": QueueMixin._consumed_total,
                "by_type": dict(QueueMixin._consumed_by_type),
                "recent": list(QueueMixin._consumed_receipts[-10:]),
            }


    def flush_starved_playback_queue(self):
        """E2 饥饿路径 flush：首次播放阈值门的保底放行

        规则（D-20 矩阵"音频播放队列首次触发阈值"行的 flush 规则）：
        待合成消息队列已空（本次突发全部合成完毕；待播放队列的唯一生产者
        就是合成线程自身，故此时亦无在途合成）且待播放队列仍有音频、
        首次播放触发标志 voice_tmp_path_queue_not_empty_flag 尚未置位
        （本次突发总量未达阈值 filter.voice_tmp_path_queue_min_start_play=N）
        时，立即置位标志并唤醒消费者放行积压音频。

        否则首次突发仅产出 N-1 条时，生产者永不 notify（生产者只在队列
        达到 N 或标志已置位时通知），消费者无限期 wait——积压的 N-1 条
        音频将永远不播，直到下一次突发把队列重新顶过阈值。

        只应在合成线程消费完一条消息（含合成失败）后调用；调用点在
        SynthesisMixin.message_queue_thread 循环尾。

        Returns:
            bool: 是否执行了放行（置位标志+notify）
        """
        # 快路径无锁初筛：待合成队列非空（突发未结束）/待播放队列空/
        # 标志已置位（阈值门已开，生产者自行 notify）均无需放行；
        # #4 双 worker（2026-11-25）：在途合成>0 时待合成队列空≠突发结束，
        # 提前 flush 会放行残缺突发（在途段随产随 notify，不饿死）
        if (self.message_queue or not self.voice_tmp_path_queue
                or self.voice_tmp_path_queue_not_empty_flag
                or QueueMixin._synth_inflight > 0):
            return False
        with self.voice_tmp_path_queue_lock:
            # 锁内复核：标志与队列的写入方（data_priority_insert/本方法）
            # 均持同一把锁，避免与生产者置位竞争
            if self.voice_tmp_path_queue_not_empty_flag or not self.voice_tmp_path_queue:
                return False
            self.voice_tmp_path_queue_not_empty_flag = True
            # 生产者通过notify()通知消费者列表中有新的消息
            self.voice_tmp_path_queue_not_empty.notify()
        logger.info(f"E2 flush：待合成队列已空，放行未达首次播放阈值的积压音频 {len(self.voice_tmp_path_queue)} 条")
        return True

    def is_audio_queue_empty(self):
        """判断等待合成和已经合成的队列是否为空

        A3（2026-10-22 审查批次）：mixer_copywriting 位退役（文案模块已弃用）。
        2026-10-30 审查批次：「音频播放器」配置退役——mixer_normal 位4随之移除
        （pygame.mixer 播放态探测不再存在，本地播放统一 builtin 播放器），位编码
        收缩为 4 态：0 都不空 | 1 message_queue 空 | 2 voice_tmp_path_queue 空 |
        3 双队列空（全空闲）；"全空"判定值 7→3（audio_processor 语音对话链调用点
        已同步）。

        Returns:
            int: 0 都不为空 | 1 message_queue 为空 | 2 voice_tmp_path_queue 为空 |
                 3 双队列空（全空闲）
        """

        flag = 0

        # 判断队列是否为空
        if len(self.message_queue) == 0:
            flag += 1

        if len(self.voice_tmp_path_queue) == 0:
            flag += 2

        return flag

    def purge_talk_inputs(self):
        """清除待合成队列中 talk 类型条目（连续对话最新优先，D-22 输入侧）。

        连续对话开启时新输入到来前调用——舍弃未回复/未合成的旧对话消息，
        处理最新的信息；只清 talk，不影响点歌/助播等其它类型。

        Returns:
            int: 清除条数
        """
        try:
            with self.message_queue_lock:
                keep = [m for m in self.message_queue
                        if not (isinstance(m, dict) and m.get("type") == "talk")]
                removed = len(self.message_queue) - len(keep)
                if removed:
                    self.message_queue[:] = keep
            return removed
        except Exception as e:
            logger.warning(f"purge_talk_inputs 异常（忽略）：{e}")
            return 0

    def _continuous_talk_discard_notify(self, count: int):
        """D-10：待播音频被舍弃的聊天区灰字反馈（webui /callback system 源，
        经后台队列投递——沿 utils_handler 聊天记录回调同款通道）。"""
        try:
            from ..common import Common
            from ..background_tasks import submit
            webui_ip = self.config.get("webui", "ip")
            webui_ip = "127.0.0.1" if webui_ip == "0.0.0.0" else webui_ip
            payload = {"type": "llm", "data": {
                "type": "系统", "chat_source": "system", "username": "系统",
                "content_type": "answer",
                "content": f"已舍弃 {count} 条待播音频（连续对话，仅播放最新一条）",
                "timestamp": Common().get_bj_time(0)}}
            submit(Common().send_request,
                   f'http://{webui_ip}:{self.config.get("webui", "port")}/callback',
                   "POST", payload, timeout=10)
        except Exception as e:
            logger.debug(f"舍弃反馈发送失败（忽略）：{e}")

    def _maybe_discard_pending_for_talk(self, data_json):
        """D-22（连续对话最新优先，2026-10-30 聊天审查批次）：talk 整段音频
        入待播放队列时若待播放 ≥2（=2 与 >2 同规则，消除边界缺口），舍弃
        等待播放音频只播最新一条，判断条件为待播放列表数量。

        豁免：切分段（split_group）与流式回复分句（talk_stream）——同一次
        回复的分段/分句必须完整排队，不受新输入淘汰影响。
        """
        try:
            if not (isinstance(data_json, dict) and data_json.get("type") == "talk"):
                return
            if data_json.get("split_group") or data_json.get("talk_stream"):
                return
            if not bool(self.config.get("talk", "continuous_talk")):
                return
            with self.voice_tmp_path_queue_lock:
                pending = len(self.voice_tmp_path_queue)
                if pending >= 2:
                    self.voice_tmp_path_queue.clear()
            if pending >= 2:
                try:
                    from utils.obs_stats import record_drop
                    record_drop("talk_discard")
                except Exception:
                    pass
                logger.info(f"[连续对话] 待播放 {pending} 条 ≥2，舍弃等待播放音频只播最新一条")
                self._continuous_talk_discard_notify(pending)
        except Exception as e:
            logger.warning(f"连续对话待播舍弃判断异常（忽略）：{e}")

    def _maybe_priority_yield_for(self, data_json):
        """新音频入队成功后的让位裁决（2026-11-16 段间让位批次：barge-in 打断
        即弃退役，原 _maybe_barge_in_for 改名重写）。

        插播语义（2026-11-16 用户确认）收敛为：动态文案切分段（split_group，
        权重低）在播时，更高权重音频入队 → 本方法仅处理 builtin 本地声道让位
        （d12）；RealFace 路径无需打断——正在播的文案段播完后，消费循环按权重
        重新 pop，高权重音频先消费，剩余文案段自然续播（切回）。

        d12 通用高优让位（2026-11-05 批次，保留）：builtin 在播条目 + 新音频
        有效权重严格高于在播条目 → request_yield（song 让位给答谢——builtin
        整曲暂停=伴奏人声同停近似声明，e3；同权重/更低=排队不打断）。
        **同声道前提**（2026-11-13 助播并行根修）：插播者路由 RealFace（推
        数字人出声）时不让位——其不占本地声道，让位只会使在播条目陷入
        「暂停→插播者推数字人→队列空续播回退 1s」循环：语句中段切断
        （撕裂）+静默间隙（卡顿）+尾段逐次重放（重复），且违背助播并行
        消费语义（2026-10-27 批次）；d12 原始场景=RealFace 未激活同声道，
        保持生效。
        **组原子让位门**（2026-11-17 组原子消费批次）：在播条目属于非动态
        文案切分段组 → 不让位（组原子语义：组播完前其他信息不得插入组中间，
        新条目仅入队等待组完）；动态文案组维持本方法既有让位现状。
        已挂起时播放器侧自行忽略（R2-A7c 排队不打断）。仅 builtin 具备暂停-
        续播机制。
        """
        try:
            player = getattr(self, "audio_player", None)
            if player is None or not hasattr(player, "request_yield"):
                return
            playing = (player.get_playing_weight()
                       if hasattr(player, "get_playing_weight") else None)
            new_p = None
            try:
                from utils.audio.audio_priority import entry_priority
                new_p = entry_priority(
                    data_json, self.config.get("filter", "priority_mapping") or {})
            except Exception:
                new_p = None
            if new_p is not None and playing is not None and new_p > playing:
                # 助播豁免（2026-11-20 助播插队审查批次，用户裁决）：助播条目
                # （assistant_anchor_*，权重 40）不触发让位——助播是并行锚点
                # 声道（playback_manager ASSISTANT_PLAYBACK_TYPES：无口型语义、
                # 永远本地外放），设计预期「除动态文案切分段外无插队机制」；
                # 助播分句连续入队经 d12 反复打断 talk(30)/integral(30)/
                # entrance(30) 等本地在播条目=实测「助播不停插队+在播音频
                # 播一小段即挂起」根因。助播高权重仅保留排序语义（在播条目
                # 播完后助播先消费），不打断。
                if isinstance(data_json, dict):
                    from utils.audio.playback_manager import ASSISTANT_PLAYBACK_TYPES
                    if data_json.get("type") in ASSISTANT_PLAYBACK_TYPES:
                        return
                # 同声道前提（2026-11-13 助播并行根修）：插播者路由 RealFace 时
                # 不让位（routes_to_realface 单源判定，防条件漂移）
                from utils.audio.playback_manager import routes_to_realface
                if routes_to_realface(data_json, self.config):
                    return
                # 组原子让位门（2026-11-17 组原子消费批次）：在播条目属于非
                # 动态文案切分段组 → 不让位——组播完前其他信息不得插入组中间
                # （新条目仅入队等待组完；消费循环组原子门保证组连续消费）。
                # 动态文案组/非切分条目维持 d12 让位现状。fail-open：在播条目
                # 不可得（无 get_playing_entry 能力）退既有让位语义。
                playing_entry = (player.get_playing_entry()
                                 if hasattr(player, "get_playing_entry") else None)
                _psg = (playing_entry.get("split_group")
                        if isinstance(playing_entry, dict) else None)
                if (isinstance(_psg, dict) and _psg.get("id")
                        and playing_entry.get("type") != "trends_copywriting"):
                    return
                # ② d12：严格更高权重新音频 → 在播条目让位
                player.request_yield()
                try:
                    from utils.obs_stats import record_drop
                    record_drop("builtin_yield_priority")
                except Exception:
                    pass
        except Exception:
            pass  # 打断/让位触发失败不阻塞入队主流程（在播条目播完自然轮到插队音频）

    def message_queue_normal_len(self) -> int:
        """消息队列分账口径长度（E3 告警口径对齐单源，2026-11-21 队列优化批次）：
        不含背景流切片（song 切片段/动态文案分段）——与满载判定同源，长回复
        切分预检告警防虚报。"""
        return normal_queue_len(self.message_queue)

    # —— 恒定同类型替换（2026-11-28 设计对齐批次·关键点一） ——
    # 设计口径：待处理消息队列中同类型未处理消息同时只保留一条；新消息入队
    # 时无条件替换旧的未处理同类型消息（不受队满条件限制）。「弹幕消息与该
    # 弹幕的 LLM 回答作为编组」——comment 系按 reply_link 链整组替换（链=
    # 念白+回复全文/流式分句）；其它聊天驱动类型按 type 聚类。
    _REPLACE_EXEMPT_TYPES = ("song", "trends_copywriting", "key_mapping")

    def _replace_exempt_entry(self, entry) -> bool:
        """替换豁免判定：读 audio_priority.TYPE_POLICIES 类型策略表
        （2026-11-30 义务：类型策略表驱动单源——点歌=设计明确豁免（触发点歌
        的消息保持在队列）、动态文案=特殊队列语义、key_mapping=按键域）；
        编排插队音轨（priority_override/choreo_step_id）保真插队语义独立
        豁免；非 dict 防御。"""
        if not isinstance(entry, dict):
            return True
        try:
            from utils.audio.audio_priority import type_policy
            if type_policy(entry.get("type")).get("replace_exempt"):
                return True
        except Exception:
            if entry.get("type") in self._REPLACE_EXEMPT_TYPES:
                return True  # 表读取异常回退既有常量（防御保真）
        if entry.get("priority_override") is not None or entry.get("choreo_step_id"):
            return True  # 编排插队音轨：保真插队语义，不参与替换
        return False

    def _is_read_comment_entry(self, entry) -> bool:
        """念白条目识别（与 reply_gate_track_popped 的 is_rc 同口径）：链首，
        念白在队列=链未进入消费流程。"""
        return (isinstance(entry, dict)
                and (entry.get("type") == "read_comment"
                     or entry.get("producer_type") == "read_comment"))

    def _replace_older_same_type_locked(self, data_json):
        """恒定同类型替换（须在 message_queue_lock 持有内调用；2026-11-28
        设计对齐批次·关键点一）。

        语义（设计时间4）：待处理队列中同类型未处理消息同时只保留一条——
        新消息入队即清除旧的未处理同类型消息，不受队满条件限制（原 F1
        同权重顶替仅队满触发，退化为积压后被动顶替）。

        - comment 系（reply_link 链）：新链（弹幕3）入队清除其它未开始链
          （弹幕2）——「未开始」=该链念白条目仍在队列（念白 pop 即视为
          已进入消费流程，其剩余条目不再替换，已处理部分完整保留）；
          清除=整链（念白+回复全文/流式分句）出队 + abandon_reply_link
          （解除配对门/在途登记，LLM 在途回复迟到入队时由插入侧 abandoned
          自弃拦截收口）。
        - 其它聊天驱动类型（entrance/follow/gift/like 等）：按 type 聚类，
          队列中同 type 既有条目全部清除（单条目，pop 即开始，天然满足
          「未开始」判定）。
        - 豁免：song（点歌，设计明确）/动态文案/编排音轨。
        返回 (被清链列表, 被清条目 bind 键列表)（日志用/编排取消上报用）。
        2026-12-26 bind 锚批次：返回形状由单列表统一为二元组（既有单列表
        返回点一并归一，调用方解包）。"""
        if self._replace_exempt_entry(data_json):
            return [], []
        new_link = data_json.get("reply_link")
        new_link_s = str(new_link) if new_link else None
        new_type = data_json.get("type")
        if new_link_s is not None and not self._is_read_comment_entry(data_json):
            # 链成员（回复全文/流式分句）入队不触发链替换——链替换只由链首
            # （念白）入队时刻执行：防「旧链的迟到回复顶掉更新的未开始链」
            # （弹幕2回复入队误清弹幕3链的时序倒挂），返回空元组
            return [], []
        # 按替换键聚类既有条目（锁内快照，O(n)）
        doomed_links = set()   # 待整链清除的 reply_link
        doomed_idx = []        # 待清除条目下标（保持队列序，倒序删除）
        for i, e in enumerate(self.message_queue):
            if self._replace_exempt_entry(e):
                continue
            e_link = e.get("reply_link") if isinstance(e, dict) else None
            if new_link_s is not None:
                # comment 系：键=link。同键=同链（自身链成员不清）；
                # 其它链按「念白仍在队列=未开始」判定整链清除
                if e_link and str(e_link) != new_link_s:
                    doomed_links.add(str(e_link))
                elif not e_link and e.get("type") == new_type:
                    # 混合防御：队列中无 link 的同 type 条目（旧数据兼容）
                    doomed_idx.append(i)
            elif e_link is None and e.get("type") == new_type:
                # 非链类型：同 type 即替换（弹幕链不入此分支）
                doomed_idx.append(i)
        # 链级「未开始」判定（2026-11-28 设计对齐批次；R-A 2026-12-01 口径
        # 分轨；2026-12-01 二轮实测反馈【全局化】：繁忙弹幕流下非唱歌期旧口径
        # （synth-pop 即保护）致播报落后恒定累积——用户裁决消费侧口径全局生
        # 效，去掉 _song_state_active 门控）：豁免=消费侧活表（pending ∨
        # consume_active）——synth-pop 的 _reply_gate_active 不再豁免（G1）；
        # 被顶替链 voice 滞留段由调用方出锁后 _purge_links_from_voice 同步
        # 出队（F-4 TODOS 方向提前，防已废弃回复照播）。
        _clearable_links = set(doomed_links)
        try:
            for _l in doomed_links:
                with QueueMixin._reply_gate_lock:
                    _protected = self._reply_consume_active_locked(
                        str(_l), time.monotonic())
                if _protected:
                    _clearable_links.discard(str(_l))  # 已开始：保留
        except Exception:
            pass  # 登记快照失败保守视为可清除（替换语义优先）
        if _clearable_links or doomed_idx:
            for i, e in enumerate(self.message_queue):
                if self._replace_exempt_entry(e):
                    continue
                _l = e.get("reply_link") if isinstance(e, dict) else None
                if _l and str(_l) in _clearable_links:
                    doomed_idx.append(i)
        if not doomed_idx:
            return [], []
        # 执行清除（倒序删除保序）+ 链 abandon（配对门/在途登记解除）
        _abandoned = []
        _bind_links = []  # bind 锚（2026-12-26 队列协同批次）：被清条目的绑定键
        for i in sorted(set(doomed_idx), reverse=True):
            if 0 <= i < len(self.message_queue):
                e = self.message_queue.pop(i)
                _l = e.get("reply_link") if isinstance(e, dict) else None
                if _l:
                    _abandoned.append(str(_l))
                _bl = e.get("choreo_link") if isinstance(e, dict) else None
                if _bl:
                    _bind_links.append(str(_bl))
        for _l in sorted(set(_abandoned)):
            self.abandon_reply_link(_l)  # 内部自取 _reply_gate_lock（单向嵌套安全）
        try:
            from utils.obs_stats import record_drop
            record_drop("constant_replace")
        except Exception:
            pass
        logger.info(
            f"[恒定替换] {new_type} 新条目入队，清除未处理旧消息 "
            f"{len(doomed_idx)} 条（链 abandon {len(set(_abandoned))} 条）——"
            "设计口径：同类型未处理消息同时只保留一条（豁免：点歌/文案/编排）")
        # 2026-12-01 二轮实测反馈（全局消费侧口径）：返回被清链给调用方——
        # 出锁后 _purge_links_from_voice 同步出队 voice 滞留段（已废弃回复
        # 不照播；F-4 TODOS 方向提前）；2026-12-26 bind 锚批次：同时返回被清
        # 条目的绑定键——出锁后上报编排取消事件（同步移除编排 pending 条目/
        # 活动序列判死，幽灵序列根治）。
        return sorted(set(_abandoned)), sorted(set(_bind_links))

    def _mq_replace_same_priority(self) -> bool:
        """F1 开关读侧（filter.message_queue_replace_same_priority，缺省 True=
        开启顶替）：待合成消息队列队满同权重堆积时，新条目顶替最旧同权重
        条目（对齐待播放队列规则2与设计预期）；false 回退既有 drop-only 语义。
        字符串值按字面解析（config_auto_save 对布尔不做类型转换，本仓库配置
        存在字符串落盘惯例——"false"/"0" 不得被 bool() 误判为 True）。"""
        try:
            v = self.config.get("filter", "message_queue_replace_same_priority")
            if v is None:
                return True
            if isinstance(v, str):
                return v.strip().lower() not in ("false", "0", "off", "no", "")
            return bool(v)
        except Exception:
            return True

    def data_priority_insert(self, type:str="等待合成消息", data_json:dict=None):
        # T1 观测面补齐包：入队时间戳（消费延迟=播放完成-_enqueued_at；_ 前缀=内部观测键，
        # 消费链无读取点、随条目透传不影响既有键面）
        try:
            if isinstance(data_json, dict) and "_enqueued_at" not in data_json:
                import time as _t
                data_json["_enqueued_at"] = _t.time()
        except Exception:
            pass  # 观测埋点不阻塞入队
        """
        数据根据优先级排队插入待合成音频队列

        type目前有
            reread_top_priority 最高优先级-复读
            talk 聊天（语音输入）
            comment 弹幕
            local_qa_audio 本地问答音频
            song 歌曲
            reread 复读
            key_mapping 按键映射
            integral 积分
            read_comment 念弹幕
            gift 礼物
            entrance 用户入场
            follow 用户关注
            schedule 定时任务
            idle_time_task 闲时任务
            trends_copywriting 动态文案
            assistant_anchor_text 助播-文本
            assistant_anchor_audio 助播-音频
        """
        # 定义 type 到优先级的映射，相同优先级的 type 映射到相同的值，值越大优先级越高
        priority_mapping = self.config.get("filter", "priority_mapping")

        def _priority_of(item):
            """条目有效权重数值化（O7 单源；None=未识别类型）"""
            p = _entry_priority(item)
            return int(p) if p is not None else None

        def get_priority_level(data_json):
            """根据 data_json 的 'type' 键返回优先级，未定义的 type 或缺失 'type'
            键将返回 None。2026-11-10 实测修复：映射表值可能为字符串（前端/
            手动编辑 config 写入 "80"）——490 行 int>=str 比较直接 TypeError
            中断入队（点歌整链失败）。经 audio_priority 单一源数值化：数值
            字符串→int；非数值映射→None（队尾语义），与 item_priority 侧
            int() 对称。"""
            audio_type = data_json.get("type")
            from utils.audio.audio_priority import entry_priority
            return entry_priority({"type": audio_type}, priority_mapping)

        def _entry_priority(item):
            """条目有效权重（O7，2026-10-28 消费批次）：条目自带
            priority_override（编排插队 500）优先于类型映射表——
            既有条目权重比较、同权重组定位、最低优驱逐都必须按插队权重判定，
            否则 500 插队条目会被误当映射权重参与排序/驱逐。判定经
            audio_priority 单一源（与 playback/builtin 同源防漂移）。"""
            from utils.audio.audio_priority import entry_priority
            return entry_priority(item, priority_mapping)

        # 查找插入位置
        new_data_priority = get_priority_level(data_json)

        # O7：新条目显式插队权重优先于类型映射表。通道值由注入方决定：
        # 500=编排插队音轨（高于常规语音域 10~30）与最高顺位复读
        # （2026-11-15 批次：999 特殊机制退役，reread_top_priority 改映射 500）。
        _override = data_json.get("priority_override") if isinstance(data_json, dict) else None
        if _override is not None:
            try:
                new_data_priority = int(_override)
            except (TypeError, ValueError):
                pass

        if type == "等待合成消息":
            logger.info(f"{type} 优先级: {new_data_priority} 内容：【{data_json['content']}】")

            # M1/M2（2026-10-28 消费批次）：扫描/满载判定/插入全部锁内完成——
            # 消除"锁外算位、锁内插入"的多生产者竞态超长窗口；满载时高优先级
            # 插入改为"插队+驱逐队尾"（净长度不变，队尾=最低优组 FIFO 尾），
            # 根治满载高优插入无界超长
            # 锁等待观测（2026-11-26 队列审查批次缺陷4）：获取锁耗时埋点——
            # 双 worker+多生产者竞争同一把锁，等待 P99 持续 >1ms 才考虑分锁优化
            # （当前锁内无 IO，O(n) 扫描微秒级，先观测后优化）
            _lw_t0 = time.perf_counter()
            with self.message_queue_lock:
                try:
                    from utils.obs_stats import record_lock_wait
                    record_lock_wait("message_queue_lock",
                                     time.perf_counter() - _lw_t0)
                except Exception:
                    pass
                # F-ENG-3（T6-批）：编排撤销登记拦截（消息面同音频面——撤旧扫描后
                # 迟到入队的已撤销 step_id 条目按已撤销语义丢弃）
                _sid_msg = data_json.get("choreo_step_id") if isinstance(data_json, dict) else None
                if _sid_msg and self._is_step_cancelled(_sid_msg):
                    logger.info(f"编排已撤销消息迟到入队拦截（step_id={_sid_msg}）：【{data_json.get('content', '')}】")
                    try:
                        from utils.obs_stats import record_drop
                        record_drop("choreo_cancelled_late")
                    except Exception:
                        pass
                    return {"code": 1, "msg": f"编排已撤销消息，丢弃迟到条目（step_id={_sid_msg}）"}

                # 恒定同类型替换配套收口（2026-11-28 设计对齐批次）：被新链
                # 替换的旧链（abandon 登记），其 LLM 在途回复迟到入队时自弃
                _rl_msg = data_json.get("reply_link") if isinstance(data_json, dict) else None
                if _rl_msg and str(_rl_msg) in QueueMixin._reply_gate_abandoned:
                    logger.info(
                        f"被替换链回复迟到入队拦截（link={_rl_msg}）："
                        f"【{str(data_json.get('content', ''))[:40]}】——链已被恒定替换遗弃")
                    try:
                        from utils.obs_stats import record_drop
                        record_drop("chain_replaced_late_reply")
                    except Exception:
                        pass
                    return {"code": 1, "msg": f"被替换链回复迟到入队，丢弃（link={_rl_msg}）"}

                # 恒定同类型替换（2026-11-28 设计对齐批次·关键点一）：新消息
                # 入队即清除未处理的旧同类型消息（设计时间4 语义；豁免点歌/
                # 文案/编排）。F1 队满同权重顶替保留为满载兜底。
                # 2026-12-01 二轮实测反馈：捕获被清链——出锁后 purge voice
                # 滞留段（全局消费侧口径配套，防已废弃回复照播）
                _replace_cleared_links, _replace_cleared_bind_links = \
                    self._replace_older_same_type_locked(
                        data_json)

                # 如果新数据没有 'type' 键或其类型不在 priority_mapping 中，直接插入到末尾
                # R5b（2026-11-11 用户模型）：song 切片段不插队——追加队尾
                # （切片组=「背景流」：答谢/入场等其它类型按优先级正常插到歌
                # 段之前，点歌应答先于歌播、间奏期新答谢正常插到歌段前被
                # 口型推理消费；song 段自身 seq 有序=队尾追加天然保序）
                if new_data_priority is None:
                    insert_position = len(self.message_queue)
                elif (isinstance(data_json, dict) and data_json.get("type") == "song"
                      and data_json.get("song_segment")):
                    # 2026-11-24 用户实测根修（第三层）：song 切片合成消息保持
                    # 不插队于其它消息（背景流语义，答谢/回复先于歌播），但必须
                    # 越过待合成的动态文案消息（文案让位任何消息）——此前绝对
                    # 队尾追加，实测 28 条文案消息压队时切片排 position=28/29，
                    # 合成线程逐条消费文案 ~2 分钟后才轮到切片（伴奏/人声迟迟
                    # 不产，点歌画面 hold 超时回默认）。
                    insert_position = self._insert_pos_before_copy_locked(
                        self.message_queue)
                    logger.debug(
                        f"song 切片合成消息越过文案消息插入 position={insert_position}")
                elif (isinstance(data_json, dict)
                      and data_json.get("type") == "trends_copywriting"
                      and isinstance(data_json.get("split_group"), dict)):
                    # 分账编组（2026-11-21 动态文案审查批次）：动态文案分段
                    # 不插队——队尾追加 seq 保序；其它消息按权重正常插到文案
                    # 段之前（插队消费），段间让位由播放侧组原子门放行
                    insert_position = len(self.message_queue)
                    logger.debug(f"动态文案分段追加队尾（不插队）position={insert_position}")
                else:
                    insert_position = 0  # 默认插入到列表开头
                    # 从列表的最后一个元素开始，向前遍历列表，直到第一个元素
                    for i in range(len(self.message_queue) - 1, -1, -1):
                        priority_level = _entry_priority(self.message_queue[i])
                        if priority_level is not None:
                            item_priority = int(priority_level)
                            # 确保比较时排除未定义类型的元素
                            if item_priority is not None and item_priority >= new_data_priority:
                                # 如果找到一个元素，其优先级小于或等于新数据，则将新数据插入到此元素之后
                                insert_position = i + 1
                                break

                logger.debug(f"insert_position={insert_position}")
                max_len = int(self.config.get("filter", "message_queue_max_len"))

                # R4f（2026-11-11 实测）：song 切片段豁免满载丢弃——切片序列
                # 不可丢（丢 1 段=歌不完整，实测 5 段切片第 5 段被满载丢弃后
                # 「四段后停」）；满载仍插入（队列超限消费后回落）。
                # F1（2026-11-21 队列优化批次）：普通条目队满同权重堆积改顶替
                # 最旧条目（开关 filter.message_queue_replace_same_priority，
                # 对齐设计预期），其余低优场景维持 drop-only 语义。
                # 2026-11-21 动态文案审查批次：动态文案分段同享豁免（编组
                # 序列不可丢——长文案百段不允许因普通消息挤占被丢段）。
                _is_song_slice = (isinstance(data_json, dict)
                                  and data_json.get("type") == "song"
                                  and data_json.get("song_segment"))
                _is_trends_slice = (isinstance(data_json, dict)
                                    and data_json.get("type") == "trends_copywriting"
                                    and isinstance(data_json.get("split_group"), dict))
                # S1 遗弃保护（2026-11-21 队列优化批次）：弹幕问答编组切分段
                # （reply_link 命中且组已进入消费流程）满载不丢不驱逐——
                # 「处理到之后必须完整处理并消费」闭环
                _reply_protected = self._reply_group_protected(data_json)
                # S2 组完整性保护（2026-11-26）：切分组活跃（任一段已出队合成/
                # 消费，TTL 内）→ 该段满载不丢不驱逐（不依赖 reply_link，聊天
                # 源长回复切分组同覆盖）
                _sg_protected_in = self._split_group_protected(data_json)
                # 快照化（2026-11-26 二期）：新条目保护状态冻结入条目——候选
                # 过滤读快照，判定与动作同一份状态（TOCTOU 根治）
                self._stamp_guard_new(data_json, _reply_protected, _sg_protected_in)
                _in_gid = _split_group_id_of(data_json)

                _mq_full = normal_queue_len(self.message_queue) >= max_len

                # 数据队列数据量超长判断：队满且插入位次在末尾（低优/同权重
                # 堆积/未识别类型）→ F1 同权重顶替（开关开启且存在同权重组时）
                # 或丢弃
                if (_mq_full and insert_position >= len(self.message_queue)
                        and not _is_song_slice and not _is_trends_slice
                        and not _reply_protected and not _sg_protected_in):
                    # F1（2026-11-21 队列优化批次）：同权重顶替——对齐设计预期
                    # 「新入队的消息顶替最旧的同权重消息」与待播放队列规则2：
                    # 顶替同权重组组首（最老）条目、新条目接组尾（净长度不变，
                    # 组内 FIFO 保序）。候选排除背景流切片、受保护回复组段、
                    # 活跃切分组段与新条目自身同组段（S2 组完整性保护）。
                    if (self._mq_replace_same_priority()
                            and new_data_priority is not None):
                        same_idx_list = [i for i, it in enumerate(self.message_queue)
                                         if _priority_of(it) == int(new_data_priority)
                                         and not _is_bg_slice_entry(it)
                                         and not self._candidate_reply_protected(it)
                                         and not (_in_gid and _split_group_id_of(it) == _in_gid)
                                         and not self._candidate_sg_protected(it, exclude_song_active=True)]
                        if same_idx_list:
                            front_idx = same_idx_list[0]
                            # #6（2026-11-25）：候选为未激活配对组 → 整组驱逐
                            # （念白+配对回复不拆散）；无 link 候选维持单条驱逐
                            _replaced_list = self._evict_reply_pair_group_locked(
                                self.message_queue, front_idx)
                            _replaced = _replaced_list[0]
                            # 整组驱逐后重算插入位（组驱逐可能移除多条；
                            # 新条目仍接同权重组尾，组内 FIFO 保序）
                            insert_position = 0
                            for i in range(len(self.message_queue) - 1, -1, -1):
                                priority_level = _entry_priority(self.message_queue[i])
                                if priority_level is not None and int(priority_level) >= int(new_data_priority):
                                    insert_position = i + 1
                                    break
                            self.message_queue.insert(insert_position, data_json)
                            self.message_queue_not_empty.notify()
                            try:
                                from utils.obs_stats import record_drop
                                record_drop("message_queue_same_tier_replace")
                            except Exception:
                                pass
                            logger.warning(
                                f"message_queue 已满，同权重顶替组首最老条目（原位置 {front_idx}）："
                                f"被顶替【{_replaced.get('content', '')}】{_split_group_note(_replaced)}，"
                                f"新数据【{data_json['content']}】{_split_group_note(data_json)}")
                            return {"code": 200, "msg": f"同权重顶替组首条目（原位置 {front_idx}）"}
                    # S2 例外（2026-11-26）：新条目为切分组段且队内存在同组段
                    # → 同组保序接组尾（超限豁免，序列保真，消费后回落）——
                    # 同组段被顶替候选排除后无候选，直接丢弃=截断回复组尾
                    if _in_gid and any(_split_group_id_of(it) == _in_gid
                                       for it in self.message_queue):
                        insert_position = len(self.message_queue)
                        _in_seq = data_json["split_group"].get("seq")
                        for i, it in enumerate(self.message_queue):
                            if _split_group_id_of(it) != _in_gid:
                                continue
                            it_seq = it.get("split_group", {}).get("seq")
                            if (isinstance(it_seq, int) and isinstance(_in_seq, int)
                                    and it_seq > _in_seq):
                                insert_position = i
                                break
                        self.message_queue.insert(insert_position, data_json)
                        self.message_queue_not_empty.notify()
                        logger.info(f"message_queue 已满，切分段同组保序接组尾（超限豁免，序列保真）：【{data_json['content']}】{_split_group_note(data_json)}")
                        return {"code": 200, "msg": "切分段同组保序接组尾（超限豁免）"}
                    # 任务 12 根修：切分段丢弃升级 warning+组上下文（_split_group_note）
                    logger.warning(f"message_queue 已满，数据丢弃：【{data_json['content']}】{_split_group_note(data_json)}")
                    try:
                        from utils.obs_stats import record_drop
                        record_drop("message_queue_full")
                    except Exception:
                        pass
                    return {"code": 1, "msg": f"message_queue 已满，数据丢弃：【{data_json['content']}】"}

                # 队满且插队位次有效（新数据优先级高于队内既有条目）→ 插队并驱逐队尾
                evicted = None
                if _mq_full and insert_position < len(self.message_queue):
                    # 分账编组保护（2026-11-21 动态文案审查批次）+ S1 遗弃保护
                    # + S2 组完整性保护：队尾驱逐跳过背景流切片、受保护回复组
                    # 段、活跃切分组段与新条目自身同组段（序列不可丢）
                    _evict_idx = next((i for i in range(len(self.message_queue) - 1, -1, -1)
                                       if not _is_bg_slice_entry(self.message_queue[i])
                                       and not self._candidate_reply_protected(self.message_queue[i])
                                       and not (_in_gid and _split_group_id_of(self.message_queue[i]) == _in_gid)
                                       and not self._candidate_sg_protected(self.message_queue[i], exclude_song_active=True)), None)
                    if _evict_idx is not None:
                        # #6（2026-11-25）：候选为未激活配对组 → 整组驱逐；
                        # 驱逐后重算插入位（组驱逐可能移除多条，位次校正失效）
                        evicted = self._evict_reply_pair_group_locked(
                            self.message_queue, _evict_idx)
                        insert_position = 0
                        for i in range(len(self.message_queue) - 1, -1, -1):
                            priority_level = _entry_priority(self.message_queue[i])
                            if priority_level is not None and int(priority_level) >= int(new_data_priority):
                                insert_position = i + 1
                                break
                    elif not (_reply_protected or _sg_protected_in or _is_song_slice
                              or _is_trends_slice
                              or (_in_gid and any(_split_group_id_of(it) == _in_gid
                                                  for it in self.message_queue))):
                        # 无驱逐候选（普通条目全为受保护编组段）且新条目不受
                        # 保护、亦非带同组在队段的切分组 → 丢弃新条目（受保护
                        # 段不可驱逐）；S2：切分组段同组在队 → 满载豁免直插
                        # （队列暂时超限，消费回落）防组尾截断
                        logger.warning(f"message_queue 已满且无可驱逐候选（受保护编组段占满），数据丢弃：【{data_json['content']}】")
                        try:
                            from utils.obs_stats import record_drop
                            record_drop("message_queue_full")
                        except Exception:
                            pass
                        return {"code": 1, "msg": f"message_queue 已满，数据丢弃：【{data_json['content']}】"}
                    # 受保护新条目无候选 → 满载豁免直插（队列暂时超限，消费回落）

                # 在计算出的位置插入新数据
                self.message_queue.insert(insert_position, data_json)
                # B4 深度峰值观测（2026-11-26 二期）：真实长度 vs 分账口径
                try:
                    from utils.obs_stats import record_queue_depth
                    record_queue_depth("message_queue",
                                       len(self.message_queue),
                                       normal_queue_len(self.message_queue))
                except Exception:
                    pass
                # 生产者通过notify()通知消费者列表中有新的消息
                self.message_queue_not_empty.notify()

                # P1（2026-11-21 用户实测批次）：点歌窗口期回复组「顶替-保留
                # 最新」待合成层——新回复入队即舍弃更旧回复（合成成本前移节省，
                # 唱歌结束后残留回复不再依次全量播报）；被舍弃组解除念白配对门
                # （abandon_reply_link，gate 锁序与本锁内 _reply_group_protected
                # 既有先例一致）。S1 受保护组豁免（消费中组原子性优先）。
                # 2026-12-01 二轮实测反馈（全局消费侧口径）：去掉 _song_state_
                # active 门控——繁忙弹幕流下非唱歌期同样「只留最新」（弹幕1 播
                # 完进最新链而非 FIFO 落后链）；被弃链 voice 滞留段出锁后同步
                # purge（下方收尾区）。
                _song_dropped_links = []
                if self._is_reply_entry(data_json):
                    _new_link = str(data_json.get("reply_link"))
                    _song_dropped_links = []
                    _kept = []
                    for _e in self.message_queue:
                        if (self._is_reply_entry(_e)
                                and str(_e.get("reply_link")) != _new_link
                                # R-A（2026-12-01 G3 根修）：豁免改读消费侧活表
                                # （同 voice 层）——旧快照被 synth-pop 回填永真
                                # 为 message 层 0 次触发的豁免面死因。
                                and not self._reply_consume_active(
                                    str(_e.get("reply_link")))):
                            _song_dropped_links.append(str(_e.get("reply_link")))
                            continue
                        _kept.append(_e)
                    if _song_dropped_links:
                        self.message_queue[:] = _kept
                        for _lk in dict.fromkeys(_song_dropped_links):
                            self.abandon_reply_link(_lk)
                        try:
                            from utils.obs_stats import record_drop
                            record_drop("song_reply_replace_mq", len(_song_dropped_links))
                        except Exception:
                            pass
                        logger.info(
                            f"[song] 唱歌期回复顶替（待合成层）：舍弃旧回复 "
                            f"{len(_song_dropped_links)} 条，保留最新"
                            f"【{str(data_json.get('content', ''))[:30]}】")
                    # 2026-12-01 二轮实测反馈（全局消费侧口径配套）：message
                    # 层被弃链的 voice 滞留段同步出队（锁外——此区已在
                    # message_queue_lock 释放后，_purge 自取 voice 锁无嵌套）
                    if _song_dropped_links:
                        self._purge_links_from_voice(_song_dropped_links)

            # 2026-12-01 二轮实测反馈（全局消费侧口径配套）：恒定替换被清链
            # 的 voice 滞留段同步出队（繁忙弹幕流下 synth-pop 链被顶替后其
            # 已合成回复不再照播——弹幕1 播完进最新链的用户语义）
            if _replace_cleared_links:
                self._purge_links_from_voice(_replace_cleared_links)

            # bind 锚取消事件（2026-12-26 队列协同批次）：被清条目携带绑定键时
            # 出锁后上报编排——同步移除编排 pending 条目/活动序列判死/清延迟
            # 抢占登记（画面与音频始终一致，幽灵序列根治）。异常吞掉——上报
            # 不得影响入队链。
            if _replace_cleared_bind_links:
                try:
                    from utils.orchestration import get_choreographer
                    _choreo = get_choreographer()
                    if _choreo is not None:
                        for _bl in _replace_cleared_bind_links:
                            _choreo.on_message_cancelled(_bl)
                except Exception:
                    logger.debug(
                        f"bind 取消事件上报异常（忽略）：{_replace_cleared_bind_links}")

            if evicted is not None:
                try:
                    from utils.obs_stats import record_drop
                    record_drop("message_queue_evict")
                except Exception:
                    pass
                # #6（2026-11-25）整组驱逐返回列表——取组首条目记录，整组时附条数
                _ev0 = evicted[0]
                logger.warning(
                    f"message_queue 已满，高优数据插队并驱逐队尾（最低优）："
                    f"被驱逐【{_ev0.get('content', '')}】{_split_group_note(_ev0)}"
                    + (f"（整组 {len(evicted)} 条）" if len(evicted) > 1 else "")
                    + f"，新数据【{data_json['content']}】{_split_group_note(data_json)}")
            return {"code": 200, "msg": f"数据已插入到位置 {insert_position}"}
        else:
            logger.info(f"{type} 优先级: {new_data_priority} 音频={data_json['voice_path']}")

            # A1（2026-10-22 审查批次，义务 E1）：溢出语义对齐设计示例——实现前经四示例+主
            # 叙述逐行复推精化的权威规则（比义务块字面"取代最靠后同权重"更强，后者在示例4
            # 双 150 连发下残留旧条目无法复现设计终态）：
            #   规则1 未满 → 按权重序插入（同权重接组尾，组内 FIFO）
            #   规则2 满 且同权重组存在 → 取代该组组首（最老）条目，新条目接组尾（净长度不变）
            #   规则3 满 且无同权重 且新权重 > 最低优组 → 插入后驱逐最低优组组首（最老）条目
            #   规则4 其余（满且新权重更低）→ 舍弃新音频
            # 注意：等待合成消息分支原为 drop-only（2026-11-21 队列优化批次
            # F1 起在同权重堆积场景对齐本规则2，见 filter.
            # message_queue_replace_same_priority 开关）。
            #
            # T1-批（2026-11-06 协作机制流程审查，W1 根修）：音频队列 M1 同款锁内化——
            # 满载判定/规则 1-4 扫描与插入/同权重组与最低优组定位全部在
            # voice_tmp_path_queue_lock 内完成，消除「锁外算位、锁内插入」多生产者竞态
            # （规则 2/3 组首驱逐索引漂移 / 满载判定与插入间超限）。
            # 对齐 message_queue 分支 M1/M2（2026-10-28）。锁内零外部 IO：
            # _maybe_discard_pending_for_talk 内部自取本锁（锁外调用——触发集合不变，
            # 仅成功插入的 talk 条目触发，实际舍弃在消费侧 purge_talk_inputs）；
            # _maybe_priority_yield_for 涉及播放器 yield 事件（锁外调用，
            # 锁内禁外部 IO）。
            queue = self.voice_tmp_path_queue
            from utils.audio.audio_priority import voice_queue_max_len
            max_len = voice_queue_max_len(self.config)
            # 缺口①（2026-12-27）：规则 2/3 驱逐的 bind 条目暂存，锁外收尾
            # 统一补取消回执+台账（on_message_cancelled 触编排 facade 锁，
            # 不持 voice 队列锁调用）
            _bind_evicted = []

            def _insert_and_notify(pos, item):
                """锁内插入并执行首次播放阈值/唤醒逻辑（原语义保真；调用方须持锁）"""
                self.voice_tmp_path_queue.insert(pos, item)
                # B4 深度峰值观测（2026-11-26 二期）：真实长度 vs 分账口径
                try:
                    from utils.obs_stats import record_queue_depth
                    record_queue_depth("voice_tmp_path_queue",
                                       len(self.voice_tmp_path_queue),
                                       normal_queue_len(self.voice_tmp_path_queue))
                except Exception:
                    pass
                # 待播放音频数量大于首次播放阈值 且 处于首次播放情况下：
                if len(self.voice_tmp_path_queue) >= int(self.config.get("filter", "voice_tmp_path_queue_min_start_play")) and self.voice_tmp_path_queue_not_empty_flag is False:
                    self.voice_tmp_path_queue_not_empty_flag = True
                    # 生产者通过notify()通知消费者列表中有新的消息
                    self.voice_tmp_path_queue_not_empty.notify()
                # 非首次触发情况下，有数据就触发消费者播放
                elif self.voice_tmp_path_queue_not_empty_flag:
                    # 生产者通过notify()通知消费者列表中有新的消息
                    self.voice_tmp_path_queue_not_empty.notify()

            inserted = False
            insert_msg = None
            # 锁等待观测（2026-11-26 队列审查批次缺陷4，口径同 message_queue_lock）
            _lw_t0 = time.perf_counter()
            with self.voice_tmp_path_queue_lock:
                try:
                    from utils.obs_stats import record_lock_wait
                    record_lock_wait("voice_tmp_path_queue_lock",
                                     time.perf_counter() - _lw_t0)
                except Exception:
                    pass
                # F-ENG-3（T6-批）：编排撤销登记拦截——合成完成晚于撤旧扫描的
                # 迟到音轨（竞态窗口孤儿）按已撤销语义丢弃（先于全部插入规则）
                _sid = data_json.get("choreo_step_id") if isinstance(data_json, dict) else None
                if _sid and self._is_step_cancelled(_sid):
                    logger.info(f"编排已撤销音轨迟到入队拦截（step_id={_sid}）：【{data_json.get('voice_path')}】")
                    try:
                        from utils.obs_stats import record_drop
                        record_drop("choreo_cancelled_late")
                    except Exception:
                        pass
                    return {"code": 1, "msg": f"编排已撤销音轨，丢弃迟到条目（step_id={_sid}）"}

                # H1（2026-11-30 反复复发病症根修）：被 abandon 链的已合成音频
                # 段迟到入队拦截——对齐 message_queue 分支同款守卫（L1378-1390 只
                # 覆盖待合成侧，voice 侧原缺 → 孤儿段入库后歌毕乱序漏出，病症①④）。
                # 持 voice 锁取 gate 锁=队列锁→登记锁，符合既有锁序。
                _rl_voice = data_json.get("reply_link") if isinstance(data_json, dict) else None
                if _rl_voice:
                    try:
                        with QueueMixin._reply_gate_lock:
                            _abandoned_now = str(_rl_voice) in QueueMixin._reply_gate_abandoned
                    except Exception:
                        _abandoned_now = False
                    if _abandoned_now:
                        logger.info(
                            f"被遗弃链音频迟到入队拦截（link={_rl_voice}）："
                            f"【{data_json.get('voice_path')}】——链已 abandon，丢弃")
                        try:
                            from utils.obs_stats import record_drop
                            record_drop("chain_abandoned_late_audio")
                        except Exception:
                            pass
                        return {"code": 1, "msg": f"已 abandon 链音频丢弃（link={_rl_voice}）"}

                # 快照化（2026-11-26 二期）：保护判定前置到未满/满载派发前——
                # 未满路径提前 return 也必须冻结快照（候选过滤读条目字段）
                _reply_protected = self._reply_group_protected(data_json)
                _sg_protected_in = self._split_group_protected(data_json)
                self._stamp_guard_new(data_json, _reply_protected,
                                      _sg_protected_in)

                # 未识别类型：维持既有语义——插队尾，满则丢弃
                if new_data_priority is None:
                    if normal_queue_len(queue) >= max_len:
                        logger.warning(f"voice_tmp_path_queue 已满，音频丢弃（未识别类型）：【{data_json['voice_path']}】{_split_group_note(data_json)}")
                        try:
                            from utils.obs_stats import record_drop
                            record_drop("unknown_type_dropped")
                        except Exception:
                            pass
                        return {"code": 1, "msg": f"voice_tmp_path_queue 已满，音频丢弃：【{data_json['voice_path']}】"}
                    _insert_and_notify(len(queue), data_json)
                    inserted = True
                    insert_msg = {"code": 200, "msg": f"音频已插入到位置 {len(queue) - 1}"}
                elif normal_queue_len(queue) < max_len:
                    # R5b：song 切片段不插队——追加队尾（背景流语义，其它类型
                    # 按优先级正常插到歌段前）；容量分账（R4h）：普通音频容量
                    # 不被 song 段挤压
                    if (isinstance(data_json, dict) and data_json.get("type") == "song"
                            and data_json.get("song_segment")):
                        insert_position = len(queue)
                        _insert_and_notify(insert_position, data_json)
                        logger.debug(f"song 切片段追加队尾（不插队）position={insert_position}")
                        inserted = True
                        insert_msg = {"code": 200, "msg": "song 切片段追加队尾（不插队）"}
                    elif (isinstance(data_json, dict)
                          and isinstance(data_json.get("split_group"), dict)):
                        # 分账编组（2026-11-21 动态文案审查批次）：切分段
                        # 不插队于其它消息（其它消息按权重插到切分段之前）；
                        # 2026-11-25 双 worker 乱序根修 + 2026-11-26 泛化：
                        # 组内按 seq 有序插入（并发合成完成序≠seq 序，纯队尾
                        # 追加会倒序播放）——原修复只覆盖动态文案分段，
                        # reply/comment 长回复切分段漏网，统一走单源
                        insert_position = self._split_group_seq_insert_pos_locked(
                            queue, data_json)
                        _insert_and_notify(insert_position, data_json)
                        logger.debug(
                            f"切分段按 seq 有序插入 position={insert_position}")
                        inserted = True
                        insert_msg = {"code": 200,
                                      "msg": f"动态文案分段有序插入 position={insert_position}"}
                    else:
                        # 规则1：未满 → 权重序插入（从尾向头找第一个 ≥ 新权重的条目，插其后=接组尾）
                        insert_position = 0
                        for i in range(len(queue) - 1, -1, -1):
                            p = _priority_of(queue[i])
                            if p is not None and p >= int(new_data_priority):
                                insert_position = i + 1
                                break
                        _insert_and_notify(insert_position, data_json)
                    logger.debug(f"insert_position={insert_position}")
                    inserted = True
                    insert_msg = {"code": 200, "msg": f"音频已插入到位置 {insert_position}"}
                else:
                    # 队满路径（规则2/3/4）——组定位与驱逐全部锁内
                    # R4g（2026-11-11 song3.log 实测）：song 切片段豁免满载
                    # 取代/驱逐——切片序列不可丢（实测 seg_00 被「同权取代组首」
                    # 挤掉连锁：伴奏不启动（backing_path 仅在 seq0）+锚不建立
                    # （窗口机制全瘫）+人声从歌曲中间开始唱）。满载仍插组尾
                    # （队列超限消费后回落）；普通条目维持 A1 权威语义。
                    # 2026-11-21 动态文案审查批次：动态文案分段同享豁免。
                    _is_song_slice = (isinstance(data_json, dict)
                                      and data_json.get("type") == "song"
                                      and data_json.get("song_segment"))
                    # 2026-11-26 泛化（双 worker 乱序根修）：seq 有序插入位
                    # 单源适用于任意 split_group 条目（reply/comment 长回复
                    # 切分段）；满载豁免语义保持原状（trends 分段/S1/S2 活跃
                    # 组）——唱歌期「顶替-保留最新」依赖旧回复组段可被驱逐
                    # （exclude_song_active=True），不可 blanket 豁免
                    _is_trends_slice = (isinstance(data_json, dict)
                                        and data_json.get("type") == "trends_copywriting"
                                        and isinstance(data_json.get("split_group"), dict))
                    _is_split_slice = (isinstance(data_json, dict)
                                       and isinstance(data_json.get("split_group"), dict))
                    # S1 遗弃保护（2026-11-21 队列优化批次）：弹幕问答编组切分段
                    # （reply_link 命中且组已进入消费流程）满载不丢不驱逐；
                    # S2 同理——判定已前置到派发前并 stamp（快照化二期）
                    if (_is_song_slice or _is_trends_slice or _reply_protected
                            or _sg_protected_in):
                        # 2026-11-26 泛化：豁免插入位改按 seq 有序单源（原接队尾
                        # 在乱序完成序下破坏组序）；song 切片段/缺组条目=队尾
                        insert_position = self._split_group_seq_insert_pos_locked(
                            queue, data_json)
                        _insert_and_notify(insert_position, data_json)
                        inserted = True
                        insert_msg = {"code": 200, "msg": "编组切片满载豁免（seq 有序插入，序列保真）"}
                        logger.info(f"voice_tmp_path_queue 已满，编组切片豁免 seq 有序插入（序列保真）：【{data_json['voice_path']}】{_split_group_note(data_json)}")
                    else:
                        # 分账编组保护（2026-11-21 动态文案审查批次）+ S1 遗弃
                        # 保护 + S2 组完整性保护：规则2/3 的同权重/最低优候选排
                        # 除背景流切片、受保护回复组段、活跃切分组段，以及新条
                        # 目自身同组段（组内序列不可丢——log9 实证 7 段回复第
                        # 6/7 段经同权重取代自相蚕食逐出第 2/3 段）
                        _in_gid = _split_group_id_of(data_json)
                        same_idx_list = [i for i, item in enumerate(queue)
                                         if _priority_of(item) == int(new_data_priority)
                                         and not _is_bg_slice_entry(item)
                                         and not self._candidate_reply_protected(item)
                                         and not (_in_gid and _split_group_id_of(item) == _in_gid)
                                         and not self._candidate_sg_protected(item, exclude_song_active=True)]
                        if same_idx_list:
                            # 规则2：取代同权重组组首（最老）条目，新条目接组尾（净长度不变，组内 FIFO）
                            # #6（2026-11-25）：候选为未激活配对组 → 整组驱逐
                            # （念白+配对回复不拆散），驱逐后重算插入位
                            front_idx = same_idx_list[0]
                            _evicted_rule2 = self._evict_reply_pair_group_locked(queue, front_idx)
                            _bind_evicted.extend(
                                e for e in _evicted_rule2
                                if isinstance(e, dict) and e.get("choreo_link"))
                            insert_position = 0
                            for i in range(len(queue) - 1, -1, -1):
                                p = _priority_of(queue[i])
                                if p is not None and p >= int(new_data_priority):
                                    insert_position = i + 1
                                    break
                            # 2026-11-26 泛化：切分段（唱歌期经规则2入场的非活跃
                            # 组段等）插入位改按组内 seq 有序——权重序不变式由
                            # 同权重区段天然保持
                            if _is_split_slice:
                                insert_position = self._split_group_seq_insert_pos_locked(
                                    queue, data_json)
                            self.voice_tmp_path_queue.insert(insert_position, data_json)
                            if self.voice_tmp_path_queue_not_empty_flag:
                                self.voice_tmp_path_queue_not_empty.notify()
                            try:
                                from utils.obs_stats import record_drop
                                record_drop("audio_same_tier_evict")
                            except Exception:
                                pass
                            _evict_note = "".join(
                                f"；被逐【{e.get('voice_path', '')}】{_split_group_note(e)}"
                                for e in _evicted_rule2[:3])
                            logger.info(f"voice_tmp_path_queue 已满，同权重取代组首最老条目（原位置 {front_idx}）：【{data_json['voice_path']}】{_split_group_note(data_json)}{_evict_note}")
                            inserted = True
                            insert_msg = {"code": 200, "msg": f"同权重取代组首条目（原位置 {front_idx}）"}
                        else:
                            non_none_priorities = [_priority_of(it) for it in queue
                                                   if _priority_of(it) is not None
                                                   and not _is_bg_slice_entry(it)
                                                   and not self._candidate_reply_protected(it)
                                                   and not (_in_gid and _split_group_id_of(it) == _in_gid)
                                                   and not self._candidate_sg_protected(it, exclude_song_active=True)]
                            min_priority = min(non_none_priorities) if non_none_priorities else None
                            if min_priority is not None and int(new_data_priority) > min_priority:
                                # 规则3：插入后驱逐最低优组组首（最老）条目——主叙述 10old/10new 双存要求组首驱逐
                                # #6（2026-11-25）：候选为未激活配对组 → 整组驱逐
                                # （念白+配对回复不拆散），驱逐后重算插入位
                                evict_idx = next(i for i, it in enumerate(queue)
                                                 if _priority_of(it) == min_priority
                                                 and not _is_bg_slice_entry(it)
                                                 and not self._candidate_reply_protected(it)
                                                 and not (_in_gid and _split_group_id_of(it) == _in_gid)
                                                 and not self._candidate_sg_protected(it, exclude_song_active=True))
                                _evicted_rule3 = self._evict_reply_pair_group_locked(queue, evict_idx)
                                _bind_evicted.extend(
                                    e for e in _evicted_rule3
                                    if isinstance(e, dict) and e.get("choreo_link"))
                                insert_position = 0
                                for i in range(len(queue) - 1, -1, -1):
                                    p = _priority_of(queue[i])
                                    if p is not None and p >= int(new_data_priority):
                                        insert_position = i + 1
                                        break
                                # 2026-11-26 泛化：切分段插入位 seq 有序（口径同规则2）
                                if _is_split_slice:
                                    insert_position = self._split_group_seq_insert_pos_locked(
                                        queue, data_json)
                                _insert_and_notify(insert_position, data_json)
                                try:
                                    from utils.obs_stats import record_drop
                                    record_drop("audio_same_tier_evict")
                                except Exception:
                                    pass
                                _evict_note = "".join(
                                    f"；被逐【{e.get('voice_path', '')}】{_split_group_note(e)}"
                                    for e in _evicted_rule3[:3])
                                logger.info(f"voice_tmp_path_queue 已满，新权重 {new_data_priority} 插入并驱逐最低优组条目（原位置 {evict_idx}）：【{data_json['voice_path']}】{_split_group_note(data_json)}{_evict_note}")
                                inserted = True
                                insert_msg = {"code": 200, "msg": f"插入位置 {insert_position}，驱逐最低优组条目（原位置 {evict_idx}）"}
                            elif (_in_gid and any(_split_group_id_of(it) == _in_gid
                                                  for it in queue)):
                                # 规则4 S2 例外（2026-11-26）：新条目为切分组段且
                                # 队内存在同组段 → 同组保序接组尾（超限豁免，序列
                                # 保真，消费后回落）——同组段被规则2/3候选排除后
                                # 无驱逐候选，直接丢弃=截断回复组尾（log9 实证：
                                # 段 6/7 入队时段 2/3 被逐）
                                insert_position = len(queue)
                                _in_seq = data_json["split_group"].get("seq")
                                for i, it in enumerate(queue):
                                    if _split_group_id_of(it) != _in_gid:
                                        continue
                                    it_seq = it.get("split_group", {}).get("seq")
                                    if (isinstance(it_seq, int) and isinstance(_in_seq, int)
                                            and it_seq > _in_seq):
                                        insert_position = i
                                        break
                                _insert_and_notify(insert_position, data_json)
                                inserted = True
                                insert_msg = {"code": 200, "msg": "切分段满载同组保序接组尾（超限豁免）"}
                                logger.info(f"voice_tmp_path_queue 已满，切分段同组保序接组尾（超限豁免，序列保真）：【{data_json['voice_path']}】{_split_group_note(data_json)}")
                            elif isinstance(data_json.get("reply_link"), str) and data_json.get("reply_link"):
                                # 规则4' 配对成员豁免（2026-11-28 log15 根修）：
                                # 念白/配对回复/流式分句（reply_link 成员）满载
                                # 超限接队尾（序列保真语义同规则4 例外）——念白
                                # 音频被规则4 丢弃=回复段照播而念白消失，念白↔
                                # 回复配对断裂（log15 L2186/L2687 实证：连产把
                                # voice 塞满后念白被丢，"念白没有了，直接连续
                                # 播报答复"）。配对成员丢一条=链残缺，宁可超限
                                # 暂存由消费回落消化。
                                insert_position = len(queue)
                                _insert_and_notify(insert_position, data_json)
                                inserted = True
                                insert_msg = {"code": 200, "msg": "配对成员满载超限接队尾（豁免，序列保真）"}
                                logger.info(f"voice_tmp_path_queue 已满，配对成员（reply_link）超限接队尾（豁免，序列保真）：【{data_json['voice_path']}】{_split_group_note(data_json)}")
                            else:
                                # 规则4 全量豁免（2026-11-28 设计规格 G4）：
                                # 设计原文「播放队列正常情况下不设遗弃机制，
                                # 队满时暂停处理消息」——段间滞回背压（G3）已
                                # 在产端保证满载罕见，此处满载=背压竞态窗口，
                                # 一律超限接队尾由消费回落消化，不再丢弃。
                                # （旧规则4 丢弃独立条目=念白/短音频消失，
                                # log15「念白没有了」的残留成因。）
                                insert_position = len(queue)
                                _insert_and_notify(insert_position, data_json)
                                inserted = True
                                insert_msg = {"code": 200, "msg": "满载超限接队尾（全量豁免，不遗弃）"}
                                logger.info(f"voice_tmp_path_queue 已满，超限接队尾（全量豁免）：【{data_json['voice_path']}】{_split_group_note(data_json)}")
                                try:
                                    from utils.obs_stats import record_drop
                                    record_drop("voice_full_bypass")
                                except Exception:
                                    pass

            # 锁外收尾：D-22 待播舍弃通知与 barge-in/让位裁决（均不得持锁调用——前者内部
            # 自取本锁，后者触达播放器 yield/RealFace 打断事件）。原实现 discard 在插入前
            # 评估、interrupt 在各插入点后调用；现统一为「插入成功才触发」，触发集合
            # 不变（未插入路径原实现同样不触发 interrupt；talk 条目被满载丢弃时原
            # 实现会多发一次舍弃通知——该通知语义本就指向实际舍弃，丢弃场景不发更准）。
            if inserted:
                self._maybe_discard_pending_for_talk(data_json)
                self._maybe_priority_yield_for(data_json)
                # P1（2026-11-21 用户实测批次）：点歌窗口期回复组「顶替-保留
                # 最新」——成功插入回复段后舍弃更旧回复组段（锁外自取锁）
                self._discard_stale_replies_for_song(data_json)
                # 缺口①（2026-12-27）：规则 2/3 驱逐的 bind 条目锁外补挂取消
                # 回执+消费台账（画面已在播而音频被删=静默尾巴收口）
                for _be in _bind_evicted:
                    self._bind_cancel_receipt(_be, reason="voice_rule_evict")
            return insert_msg
