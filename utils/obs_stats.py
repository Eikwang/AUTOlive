# -*- coding: UTF-8 -*-
"""
运行时观测统计单点（T1 观测面补齐包，/autoplan main-20261031-201249 终门批准批次）。

职责：跨 handler 的轻量线程安全计数器注册表——队列丢弃分桶、消费延迟样本、
TTS 合成吞吐、编排静默窗口等待。全部写入点各自兜底（观测不得影响主链），
读取统一 snapshot()（供 get_audio_info 叠加与后续 D-1 常驻状态条消费）。

丢弃分桶口径（P-1，docs/架构审查报告-2026-10-31.md 四、精准维）：
- message_queue_full    消息队列满载丢弃（低优/未识别类型插入位在末尾）
- message_queue_evict   消息队列满载插队驱逐队尾（最低优组 FIFO 尾）
- unknown_type_dropped  音频队列未识别类型满载丢弃
- audio_rule4_dropped   音频队列四规则之规则4（满且新权重更低）舍弃
- audio_same_tier_evict 音频队列同权重组首取代/高优插入驱逐最低优组首
- talk_discard          连续对话待播舍弃（只播最新一条）
- dedup_dropped         限定时间去重丢弃（入口即弃）
- throttle_merged       限入窗口合并暂缓（**非丢弃**：窗口末补发最新 reserve_num-1 条，
                        计数语义=未即时分发的消息量，与丢弃分桶并列透出）
"""
import threading
import time
import traceback
from collections import deque

from utils.my_log import logger

_LATENCY_WINDOW_MAX = 200      # 消费延迟环形窗（条）
_TTS_WINDOW_MAX = 200          # 合成耗时环形窗（条）

_lock = threading.Lock()
_drop_counts = {}              # bucket -> int
_drop_total = 0
_lock_wait_stats = {}          # bucket -> {"n", "sum_s", "max_s"}（锁等待观测）
_queue_depth_stats = {}        # bucket -> {"real_max","normal_max","last_*"}（深度峰值）
_llm_samples = deque(maxlen=_LATENCY_WINDOW_MAX)       # LLM 请求耗时环形窗（秒）
_split_total_max = 0           # 切分段数峰值（split_group.total）
_latency_samples = deque(maxlen=_LATENCY_WINDOW_MAX)   # 秒（float）
_tts_samples = deque(maxlen=_TTS_WINDOW_MAX)           # {"s": 耗时秒, "ok": bool}
_choreo_mute_events = deque(maxlen=50)                 # {"waited_s": ...}（超 60s 打点事件）
_lip_switch_events: list = []  # X4：lip 联动切换事件（环形 50）
_consume_intervals = deque(maxlen=64)                  # 消费出队间隔（义务 8 测量缝）
_consume_last_mono = None                              # 上次成功出队时刻（monotonic）
_started_at = time.time()


def record_drop(bucket: str, n: int = 1):
    """丢弃/合并事件计数（分桶见模块 docstring）。观测失败不外抛。"""
    global _drop_total
    try:
        with _lock:
            _drop_counts[bucket] = _drop_counts.get(bucket, 0) + int(n)
            _drop_total += int(n)
    except Exception:
        pass  # 观测写入永不影响主链（对齐 report_consumed 兜底语义）


def record_latency(seconds: float):
    """消费延迟样本（入队→播放完成）。"""
    try:
        with _lock:
            _latency_samples.append(round(float(seconds), 3))
    except Exception:
        pass


def record_tts(seconds: float, ok: bool):
    """TTS 合成耗时样本（成败分计，吞吐=样本率推演）。"""
    try:
        with _lock:
            _tts_samples.append({"s": round(float(seconds), 3), "ok": bool(ok)})
    except Exception:
        pass


def record_llm(seconds: float, ok: bool):
    """LLM 请求耗时样本（2026-11-26 二期 B2：配对门/背压门阈值定标数据源
    ——完整回复生成延迟；成败分计）。观测失败不外抛。"""
    try:
        with _lock:
            _llm_samples.append({"s": round(float(seconds), 3), "ok": bool(ok)})
    except Exception:
        pass


def record_split_total(total: int):
    """切分段数峰值（2026-11-26 二期 B2：S2 TTL 定标数据源——组最大段数
    ×段间合成间隔≈组最长消费周期）。观测失败不外抛。"""
    global _split_total_max
    try:
        with _lock:
            _split_total_max = max(_split_total_max, int(total))
    except Exception:
        pass


# 编组段数对账（2026-11-28 审查验证批次·对账指标）：应播/实播缺口按原因
# 归因——症状③「播放不完整」的量化基础。_split_account 保留最近 20 个
# 缺口组快照（FIFO 淘汰），summary 为累计口径。
_split_account = {}            # gid -> {"expected","produced","missing","reason"}
_split_account_summary = {"groups": 0, "ok": 0, "incomplete": 0,
                          "missing_max": 0, "missing_sum": 0,
                          "missing_by_reason": {}}


def record_split_account(gid, expected: int, produced: int, missing: int, reason: str):
    """编组段数对账（内联切分编组收口时调用）：expected=切分有效段数（排除
    空符号段），produced=实际合成入待播放段数，missing=缺口，reason=归因
    （tts_fail=段合成失败 / unknown）。缺口>0 记快照；全对齐计数 ok。
    观测失败不外抛。"""
    try:
        with _lock:
            s = _split_account_summary
            s["groups"] += 1
            if missing > 0:
                s["incomplete"] += 1
                s["missing_sum"] += int(missing)
                s["missing_max"] = max(s["missing_max"], int(missing))
                rb = s["missing_by_reason"]
                rb[reason] = rb.get(reason, 0) + int(missing)
                _split_account[str(gid)] = {
                    "expected": int(expected), "produced": int(produced),
                    "missing": int(missing), "reason": reason}
                if len(_split_account) > 20:
                    _split_account.pop(next(iter(_split_account)))
            else:
                s["ok"] += 1
    except Exception:
        pass


def record_queue_depth(bucket: str, real: int, normal: int):
    """队列深度峰值（2026-11-26 二期 B4 越界观测）：真实列表长度 vs 分账口径
    长度——背景流切片（song 切片段/文案分段）不占分账容量但占真实列表长度，
    差值=O(n) 扫描放大器可视化面（缺陷4）。观测失败不外抛。"""
    try:
        with _lock:
            st = _queue_depth_stats.setdefault(
                bucket, {"real_max": 0, "normal_max": 0,
                         "last_real": 0, "last_normal": 0})
            st["real_max"] = max(st["real_max"], int(real))
            st["normal_max"] = max(st["normal_max"], int(normal))
            st["last_real"] = int(real)
            st["last_normal"] = int(normal)
    except Exception:
        pass


def record_lip_switch(mode: str, since_last_s: float):
    """X4（2026-11-05 编排优化批次）：song 序列 lip_mode 人声段/间奏段切换
    观测（切换次数+距上次切换耗时）。观测失败不外抛。"""
    try:
        with _lock:
            _lip_switch_events.append({"mode": str(mode),
                                       "since_last_s": round(float(since_last_s), 2),
                                       "ts": round(time.time(), 3)})
            if len(_lip_switch_events) > 50:
                _lip_switch_events.pop(0)
    except Exception:
        pass


def record_choreo_mute(waited_s: float):
    """编排静默窗口超阈值等待事件（>60s 打点，F6a 量化观测）。"""
    try:
        with _lock:
            _choreo_mute_events.append({"waited_s": round(float(waited_s), 1),
                                        "ts": round(time.time(), 3)})
    except Exception:
        pass


def record_lock_wait(bucket: str, seconds: float):
    """锁等待样本（2026-11-26 队列审查批次缺陷4：获取耗时=等待+调度开销，
    分桶累计 n/sum/max——P99 语义由 max+sum/n 近似，供「是否成吞吐瓶颈」
    判据；写入点在锁内首行，本函数成本必须远小于锁 hold，仅 dict 更新）。
    观测失败不外抛。"""
    try:
        with _lock:
            st = _lock_wait_stats.setdefault(
                bucket, {"n": 0, "sum_s": 0.0, "max_s": 0.0})
            st["n"] += 1
            st["sum_s"] = round(st["sum_s"] + float(seconds), 6)
            st["max_s"] = round(max(st["max_s"], float(seconds)), 6)
    except Exception:
        pass


def record_consume_interval(now_mono: float):
    """消费出队间隔样本（2026-11-30 队列规格对齐批次·义务 8 测量缝）：消费
    循环每次成功出队调用，间隔=上条出队至本条出队的真实阻塞时长环形窗——
    阻塞/静默上限的行为守卫断言读此证据（构造受控阻塞后断言记录值），不裸
    断言 wall-clock（防 CI 慢机 flaky）。观测失败不外抛。"""
    global _consume_last_mono
    try:
        with _lock:
            if _consume_last_mono is not None:
                iv = float(now_mono) - _consume_last_mono
                if iv >= 0:
                    _consume_intervals.append(round(iv, 3))
            _consume_last_mono = float(now_mono)
    except Exception:
        pass


def _pctl(samples, q: float):
    """环形窗样本分位数（样本不足返回 None）。"""
    if not samples:
        return None
    data = sorted(samples)
    idx = min(len(data) - 1, max(0, int(len(data) * q)))
    return data[idx]


def snapshot(include_gpu: bool = False) -> dict:
    """观测快照（obs 全量一次读齐；include_gpu 时现查 GPU——查询有子进程成本，
    仅供低频面板/诊断调用，不入热路径）。"""
    try:
        with _lock:
            drops = dict(_drop_counts)
            lat = list(_latency_samples)
            tts = list(_tts_samples)
            llm = list(_llm_samples)
            mute = list(_choreo_mute_events)
            lock_wait = {b: dict(v) for b, v in _lock_wait_stats.items()}
            queue_depth = {b: dict(v) for b, v in _queue_depth_stats.items()}
            ci = list(_consume_intervals)
            consume_iv = {
                "n": len(ci),
                "p50": _pctl(ci, 0.50),
                "p95": _pctl(ci, 0.95),
                "max": (max(ci) if ci else None),
            }
            split_total_max = _split_total_max
            split_account_summary = {k: (dict(v) if isinstance(v, dict) else v)
                                     for k, v in _split_account_summary.items()}
            split_account_recent = {k: dict(v) for k, v in list(_split_account.items())[-20:]}
        info = {
            "drops": drops,
            "drop_total": sum(drops.values()),
            "consumed_latency_s": {
                "n": len(lat),
                "p50": _pctl(lat, 0.50),
                "p95": _pctl(lat, 0.95),
                "max": (max(lat) if lat else None),
            },
            "tts_synth": {
                "n": len(tts),
                "ok_n": sum(1 for x in tts if x.get("ok")),
                "p50_s": _pctl([x.get("s", 0) for x in tts], 0.50),
                "p95_s": _pctl([x.get("s", 0) for x in tts], 0.95),
            },
            "llm_synth": {
                "n": len(llm),
                "ok_n": sum(1 for x in llm if x.get("ok")),
                "p50_s": _pctl([x.get("s", 0) for x in llm], 0.50),
                "p95_s": _pctl([x.get("s", 0) for x in llm], 0.95),
            },
            "split_total_max": split_total_max,
            "split_account": {
                "summary": split_account_summary,
                "recent_missing": split_account_recent,
            },
            "queue_depth": queue_depth,
            "consume_block_interval_s": consume_iv,
            "choreo_mute_over_60s": len(mute),
            "choreo_mute_last": (mute[-1] if mute else None),
            "lock_wait": lock_wait,
            "uptime_s": round(time.time() - _started_at, 1),
        }
        if include_gpu:
            try:
                from utils.gpu_policy import gpu_snapshot
                info["gpu"] = gpu_snapshot()
            except Exception as e:
                info["gpu"] = {"error": str(e)}
        return info
    except Exception:
        logger.debug(f"[obs] 观测快照异常（忽略）：{traceback.format_exc()}")
        return {"error": "snapshot_failed"}
