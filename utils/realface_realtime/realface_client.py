# -*- coding: utf-8 -*-
"""
RealFace realtime_serve 客户端

照 AUDIO_PLAYER 模式（utils/audio_handle/audio_player.py）：HTTP 调用 + 配置驱动 +
try/except + logger。所有失败均降级处理，不阻塞直播主流程。

关键语义（RealFace功能集成计划 §4.3 + Eng 义务）：
- 推送通道：POST /audio/push_full（16kHz int16，EMBEDDING v0.4 唯一有效通道）
- 采样率：推送前校验 wav 头，非 16kHz 自动重采样（native E3：edge-tts 默认 24kHz）；
  非 RIFF 音频（edge_tts 产物是 mp3）先 pydub 转临时 wav 再推（2026-10-25 实测修复）
- 单飞行句 + 完成判定启发式（native E1）：最短飞行时间 = duration×1.2 + buffer_depth
  回落双条件；宁可延迟不截断（过早推送会被 render_loop 的 _flush_buffer 截断上一句）
- 背压：推送协程内阻塞等待，上游播放循环天然被背压（native A2）
- 错误透传：RealFace 错误体 {problem, cause, fix} 三段式原样记录（DX 义务②）
- 失败计数：供 webui 经 main.py API 轮询（推送健康度运营可见，native design F4）
"""
import asyncio
import base64
import io
import os
import threading
import time
import traceback
import wave

import aiohttp

from utils.my_log import logger
from utils import alarm_notifier

# 16kHz int16 单声道 = 每样本 2 字节
TARGET_RATE = 16000
# 推送载荷预编码缓存容量（2026-11-27 人声对齐根修）：最近 N 条待推载荷
# （RIFF+16k PCM+base64 编码产物）。song 切片 74-107s ≈ 3-5MB/条，4 条 ≈ 20MB。
_PUSH_PAYLOAD_CACHE_MAX = 4
# 单飞行句完成判定：最短飞行时间系数。
# 2026-11-23 pending 自动衔接：降至 0.6——客户端在上段有效语音生成完
# （produced>=total）后，仅需等上段 60% 时长即提前 push 下段为 pending，
# 下段与上段显示并行预推理；服务端严格等上段 displayed>=total 才激活下段
# （绝不提前丢有效语音尾，防截断由 seg 精确判定兜底，不依赖时间余量）。
# 下段在上段播完时已推理就绪 → 激活零推理 → 段间零间隙。旧 1.0 让客户端
# 等满上段时长才 push，此时上段已播完，pending 预推理失效（生产推理慢时
# 下段首帧延迟 = 推理时间，gap 反弹）。margin 仅控制提前量，不影响安全。
FLIGHT_MARGIN = 0.6
# buffer_depth / seg 完成度轮询间隔（2026-11-23 拖音修复：0.2→0.05，
# 让 displayed 达标后尽快放行，压缩段间空档；/status 极轻量，高频无害）。
_POLL_INTERVAL = 0.05
_POLL_DEADLINE = 1.0
# 2026-11-21 截断修复：轮询上限改为 max(固定值, 上一句时长×本系数)。
# 根因：推理慢于实时时帧锁定 pacing（'hold'）拉长真实播放时长，固定 1s
# 轮询超时强制放行 → 下一条 push 触发服务端 flush 替换 → 上一句尾字被
# 截断（用户实测「最后一个字没说完」）。正常路径 buffer 播完即回落、轮询
# 提前 break，不产生额外白等；上限仅封顶病态场景（GPU 卡死/服务异常）。
_POLL_DEADLINE_SCALE = 1.0
# 2026-11-17 热切机制批次：连接基址解析 TTL 缓存（秒）——resolve_api_base 每
# 次调用读运行时文件（磁盘 IO），push_full 属逐句音频路径，不做每请求 open；
# 端口变更（服务重启自动换端口写运行时文件/配置 api_ip_port 修改）最迟 TTL 内生效
_API_BASE_TTL_S = 60.0


def _resample_pcm(pcm_bytes: bytes, width: int, channels: int, rate: int) -> bytes:
    """任意采样率 int16 PCM → 16kHz（线性插值重采样，numpy 实现）。

    Args:
        pcm_bytes: 原始 PCM 字节（int16）
        width: 样本宽度（字节），仅支持 2（int16）
        channels: 声道数，>1 时取第一声道
        rate: 原始采样率

    Returns:
        16kHz int16 单声道 PCM 字节
    """
    import numpy as np

    samples = np.frombuffer(pcm_bytes, dtype=np.int16)
    if channels > 1:
        samples = samples[::channels]
    if rate == TARGET_RATE:
        return samples.tobytes()
    # 线性插值重采样
    duration = len(samples) / float(rate)
    target_len = int(duration * TARGET_RATE)
    if target_len <= 0 or len(samples) == 0:
        return b""
    x_old = np.linspace(0.0, len(samples) - 1, num=len(samples))
    x_new = np.linspace(0.0, len(samples) - 1, num=target_len)
    resampled = np.interp(x_new, x_old, samples.astype(np.float64))
    return resampled.astype(np.int16).tobytes()


def load_wav_as_16k_pcm(pcm_path: str):
    """读取 wav 文件并转换为 16kHz int16 单声道 PCM。

    Returns:
        (pcm_bytes, actual_rate)；actual_rate 为源采样率（用于日志）。
    Raises:
        ValueError: 非 wav 文件 / 非整型 PCM 编码等不可转换情形。
    """
    with wave.open(pcm_path, "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        if width != 2:
            raise ValueError(
                f"音频样本宽度 {width} 字节（需 2 字节 int16）。"
                f"problem=音频编码不受支持；cause=TTS 引擎输出了非 PCM 编码；"
                f"fix=更换 TTS 输出格式为 wav(PCM) 或检查 TTS 配置"
            )
        pcm = wf.readframes(wf.getnframes())
    if rate != TARGET_RATE or channels > 1:
        pcm = _resample_pcm(pcm, width, channels, rate)
    return pcm, rate


def _ensure_wav_riff(path: str):
    """RIFF 归一：非 wav 音频（edge_tts 产物是 mp3，无 RIFF 头）→ pydub 转临时 wav。

    wave.open 直读 mp3 必抛 "file does not start with RIFF id"（2026-10-25 实测
    致数字人推送全败）；pydub 解码依赖 ffmpeg（builtin_play_center 同款既有依赖）。

    Returns:
        (wav_path, tmp_created)：RIFF 头原样返回 (path, False)；转码成功返回
        (临时 wav 路径, True)——调用方用完负责删除。
    Raises:
        Exception: 解码/转码失败——由 push_full 兜底记录，不阻塞主流程。
    """
    try:
        with open(path, "rb") as f:
            if f.read(4) == b"RIFF":
                return path, False
    except OSError:
        return path, False  # 打不开交由后续 load 抛标准错误
    from pydub import AudioSegment
    tmp = f"{os.path.splitext(path)[0]}_realface.wav"
    try:
        AudioSegment.from_file(path).export(tmp, format="wav")
    except Exception as e:
        raise RuntimeError(
            f"非 RIFF 音频转码失败（{type(e).__name__}: {e}）。"
            f"problem=TTS 产物非 wav 且解码转码失败；"
            f"cause=pydub/ffmpeg 缺失或源音频损坏；"
            f"fix=安装 ffmpeg 并加入 PATH，或把 TTS 输出格式改为 wav"
        ) from e
    return tmp, True


class RealFaceClient:
    """RealFace realtime_serve HTTP 客户端（单例，挂在 Audio 类上）。"""

    def __init__(self, config_data: dict = None, config_obj=None):
        """2026-11-17 热切机制批次：连接级参数（api_ip_port/api_token）改运行期现读。

        - config_data：启动快照（realface_realtime 节），作 config_obj 缺失时的
          回退基线（旧签名兼容——测试/外部直调仍可只传节 dict）；
        - config_obj：共享 Config 实例（utils/config.py 类级缓存，Config.get
          实时读内存）——audio_core 注入，热重载（webui 落盘→合成链 mtime
          门控 Config.reload）后每请求取到新值，零磁盘 IO。

        连接语义说明：本客户端为 HTTP 通道（每请求独立 session，无长连 ws），
        连接地址/令牌变更即下次请求生效，无"重连"概念；enable 开关关断由
        push_full 入口实时门控（停止新发送）即时生效。
        """
        self.config_data = config_data or {}
        self._config_obj = config_obj
        # 端口解析统一走运行时文件（webui 拉起后写入，支持占用自动切换）；
        # config api_ip_port 仅作存量/测试回退（2026-10-26 配置面收敛）。
        # 构造时解析一次作初始值兼 TTL 缓存预热（运行期经 _api_base() 现读刷新）。
        from utils.realface_realtime.runtime import resolve_api_base
        self.api_ip_port = resolve_api_base(self.config_data)
        self._api_base_cache = self.api_ip_port
        self._api_base_at = time.monotonic()
        # 推送健康度（运营可见：webui 经 main.py /realface_status 轮询）
        self.failure_count = 0
        self.last_error = ""
        self.last_push_time = 0.0
        self.last_duration_s = 0.0
        # 单飞行句状态：飞行中的最短完成时刻（monotonic 秒）
        self._flight_until = 0.0
        # 推送锁：串行化推送（多消息来源防护）
        self._push_lock = asyncio.Lock()
        # pending 自动衔接（2026-11-23）：seg_id 跟踪串行。_last_seg_id 是最近
        # 一次 /status 观察到的服务端段标识；_expected_seg_id 是「下一次 wait
        # 要等其完成的段」的期望 seg_id（= 上次 push 时观察值 +1）。服务端支持
        # pending 时，wait 在上段 produced>=total 即提前放行 push 下段（pending），
        # 服务端严格等上段 displayed>=total 才激活 → 段间零间隙且不丢尾。
        self._last_seg_id = 0
        self._expected_seg_id = 0
        # 推送载荷预编码缓存（2026-11-27 人声对齐根修）：path → {"payload",
        # "duration_s"}；_payload_cache_order 为 LRU 淘汰序。push_full 命中
        # 缓存跳过同步重活（RIFF 归一+解码重采样+base64），due 关键路径只剩
        # HTTP POST——根因：song 切片大文件同步编码空闲 ~0.3s、并发 TTS 合成
        # 抢占 CPU/GIL 时 2s+（log11 实测同人声 seq0 首遍 0.3s/二遍 2.0s），
        # 人声受理晚于歌曲时间轴应到时刻。
        self._payload_cache = {}
        self._payload_cache_order = []
        self._payload_cache_lock = threading.Lock()
        self._payload_prep_inflight = set()
        # 服务端健康消费状态（2026-12-09 劣化探针批次 T1/E3）：degrade_state
        # 上一值 / underruns 上一累计值 / underrun 周期日志节流点
        self._last_degrade_state = None
        self._graph_checked = False  # c4'：generator_graph 校验一次旗标
        self._last_underruns = None
        self._last_pristine_high = False  # R6：pristine 布尔位状态变化转发（初始 False）
        self._underrun_log_at = 0.0

    # ---------- 2026-11-17 热切机制批次：配置现读 ----------
    def _live_section(self) -> dict:
        """realface_realtime 节现读：共享 Config 内存视图优先（零 IO、热重载即见），
        回退构造快照（config_obj 缺失时的旧语义）。"""
        if self._config_obj is not None:
            try:
                section = self._config_obj.get("realface_realtime")
                if isinstance(section, dict):
                    return section
            except Exception:
                pass
        return self.config_data or {}

    def _pending_early_enabled(self) -> bool:
        """pending 提前放行开关（H3 截断根修，2026-11-30）。

        pending_early 在上段 produced>=total（渲染完成）但 displayed<produced
        （仍在播放）时提前返回，信任服务端 seamless 会 hold 住下段不重叠。
        用户部署实测尾字截断（缺末尾几个字）→ 服务端衔接未真正保住尾音；
        且 pending_early 会绕过 seg_done 精确判定兜底，使「防截断由 seg
        精确判定兜底」的设计承诺失效。默认关闭：走 seg_done（displayed>=
        produced）等上段完整显示才推下段，从源头杜绝截断（代价=段间约一帧
        preroll 的自然停顿，远优于缺字）。确认服务端 seamless 零间隙工作
        正常后，可在 realface_realtime 节配置 pending_early=true 或环境变量
        REALFACE_PENDING_EARLY=1 重新开启旧的零间隙行为。"""
        if os.environ.get("REALFACE_PENDING_EARLY", "").strip() in (
                "1", "true", "True", "yes", "on"):
            return True
        try:
            v = self._live_section().get("pending_early")
        except Exception:
            v = None
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return False

    def _api_base(self) -> str:
        """连接基址现读（TTL 缓存防每请求磁盘 IO，见 _API_BASE_TTL_S 注释）。"""
        now = time.monotonic()
        if now - self._api_base_at < _API_BASE_TTL_S:
            return self._api_base_cache
        try:
            # 局部导入（对齐 __init__ 先例）；resolve_api_base 的 legacy 回退按
            # 全量 config 形态取 realface_realtime.api_ip_port——包装节 dict 保持
            # 该回退对节内现读值生效
            from utils.realface_realtime.runtime import resolve_api_base
            base = resolve_api_base({"realface_realtime": self._live_section()})
        except Exception:
            base = self._api_base_cache
        self._api_base_cache = base or self._api_base_cache
        self._api_base_at = now
        return self._api_base_cache

    def _realface_enabled(self) -> bool:
        """enable 开关现读（helpers.is_realface_active 同源语义：visual_body 双键
        判定）。config_obj 缺失（旧签名/测试替身）时维持构造时行为不门控。"""
        if self._config_obj is None:
            return True
        try:
            if self._config_obj.get("visual_body") != "realface_realtime":
                return False
            return bool(self._config_obj.get("realface_realtime", "enable"))
        except Exception:
            return True

    def _auth_headers(self) -> dict:
        # 热切机制批次：api_token 现读（原读构造快照引用，热重载后失效）
        token = str((self._live_section().get("api_token") or "")).strip()
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _get_status(self, session: aiohttp.ClientSession) -> dict:
        """GET /status；失败返回 {}。"""
        try:
            async with session.get(
                f"{self._api_base()}/status", headers=self._auth_headers(), timeout=aiohttp.ClientTimeout(total=3)
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
        except Exception:
            pass
        return {}

    async def _wait_flight_complete(self, session: aiohttp.ClientSession, duration_s: float):
        """完成判定启发式（Eng E1）：最短飞行时间 + buffer_depth 回落双条件。

        取舍：宁可延迟不截断——启发式超时也强制放行（避免死锁），但记录告警。
        2026-10-29 优化批次：等待构成观测日志——区分「上一句真在播」（合理
        串行等待）与「buffer 永不回落导致轮询超时」（系统性白等，需查服务端）。
        2026-11-16 段间让位批次：barge-in 打断即弃退役——飞行等待恢复完整
        语义（当前段播完才放行），插播由队列权重排序在段间完成。
        """
        t0 = time.monotonic()
        min_flight = duration_s * FLIGHT_MARGIN
        remaining = self._flight_until + min_flight - t0
        if remaining > 0:
            await asyncio.sleep(remaining)
        sleep_s = time.monotonic() - t0
        # 服务端健康消费旗标：本句飞行等待期间只消费一次 /status 健康面
        # （每句一次量级——两级告警桥+underruns 观测，见 _consume_service_health）
        _health_consumed = False
        # 双条件：buffer_depth 回落（低于 preroll 视为上一句已被消费）。
        # 轮询上限随上一句时长缩放（截断修复见 _POLL_DEADLINE_SCALE 注释）。
        deadline = time.monotonic() + max(
            _POLL_DEADLINE, duration_s * _POLL_DEADLINE_SCALE)
        buffer_depth = None
        timed_out = False
        seg_done = False
        pending_early = False
        target = self._expected_seg_id
        while True:
            status = await self._get_status(session)
            if not status:
                break  # /status 不可用：不阻塞推送（降级为仅时间启发式）
            if not _health_consumed:
                _health_consumed = True
                self._consume_service_health(status)
            seg_id = int(status.get("seg_id", 0) or 0)
            self._last_seg_id = seg_id
            pending_supported = bool(status.get("pending_supported"))
            # 精确完成判定（2026-11-21 撕裂修复）：seg_chunk_total/produced/
            # displayed 三者齐备，产出≥总数、显示≥产出 = 该段全部产出且播放完。
            seg_total = status.get("seg_chunk_total")
            if not seg_total:
                # 无活跃语音段（空闲/首段前）：新服务端直接放行（无上段要等）。
                if pending_supported:
                    seg_done = True
                    break
            else:
                produced = status.get("seg_chunk_produced", 0)
                displayed = status.get("seg_chunk_displayed", 0)
                buffer_depth = status.get("buffer_depth")
                if seg_id >= target:
                    # 期望段（上次 push 的段）已激活：等它显示完成才放行下一段。
                    # 2026-11-21 跳帧修复：只认精确完成判定，不用深度宽松放行，
                    # 否则上段仍有已产出未显示帧时提前推下段 → flush 丢尾 → 跳帧。
                    if produced >= seg_total and displayed >= produced:
                        # 段完成判定满足即放行。T4 drain 兜底已移除（2026-12-11
                        # T10）：阈值=稳态深度恒放行（no-op），displayed 虚高
                        # 根因在服务端记账，已由 seg_id 归属记账根治。
                        seg_done = True
                        break
                    if (pending_supported and produced >= seg_total
                            and self._pending_early_enabled()):
                        # 2026-11-23 pending 自动衔接：上一段已激活且有效语音
                        # 全部产出（仍在显示）→ 提前放行 push 下段为 pending。
                        # 服务端严格等上段 displayed>=total 才激活下段（防丢尾），
                        # 下段已预推理就绪 → 段间零间隙。
                        # 必须 seg_id>=target（上一段已激活）才提前：若上一段
                        # 仍是 pending 未激活（seg_id<target），此时 /status 反映
                        # 的是更早段，提前 push 会覆盖 pending 缓冲 → 丢句/乱序。
                        # H3 截断根修（2026-11-30）：默认关闭——实测服务端衔接
                        # 未保住尾音，提前返回=下段在上段仍播放时推送 → 尾字被
                        # 截。关闭后循环继续至 displayed>=produced（seg_done）才
                        # 放行，等上段完整显示；仅当配置/环境显式开启且确认
                        # seamless 正常时才恢复零间隙。
                        pending_early = True
                        break
                # seg_id < target：上一段尚未激活（仍在 pending 缓冲）→ 继续轮询
                # 等待，绝不提前放行，避免覆盖 pending 导致丢句或乱序。
            if not seg_total and not pending_supported:
                # 旧服务端无精确字段：退化到深度启发式。
                buffer_depth = status.get("buffer_depth")
                if buffer_depth is None or buffer_depth <= status.get("preroll_frames", 8):
                    break
            if time.monotonic() >= deadline:
                timed_out = True  # 轮询超时强制放行（避免死锁）
                break
            await asyncio.sleep(_POLL_INTERVAL)
        poll_s = time.monotonic() - t0 - sleep_s
        # 观测（2026-11-26 队列审查批次缺陷6）：飞行等待总时长分桶——渲染慢于
        # 音频时消费循环在此阻塞（阻塞式反压），代价转嫁为待播放队列积压、
        # 低优内容被满载规则逐出；等待持续偏大（>2×句时长）=服务端推理跟
        # 不上，需告警可见而非仅从「答谢被替换」间接推断。轮询超时=病态白等
        # （GPU 卡死/服务异常）。计数口径沿 song_gap_wait 先例（整秒计数）。
        _flight_total_s = sleep_s + poll_s
        try:
            from utils.obs_stats import record_drop
            record_drop("realface_flight_wait", max(1, int(round(_flight_total_s))))
        except Exception:
            pass
        if timed_out or _flight_total_s > max(2.0, duration_s * 2.0):
            logger.warning(
                f"[realface] 飞行等待异常：总等待 {_flight_total_s:.2f}s"
                f"（上句时长 {duration_s:.1f}s）"
                + ("，轮询超时强制放行（查服务端推理/GPU）" if timed_out else ""))
        logger.info(
            f"[realface-wait] 上句时长 {duration_s:.1f}s 飞行等待 {sleep_s:.2f}s "
            f"轮询 {poll_s:.2f}s buffer_depth={buffer_depth} "
            f"seg_id={self._last_seg_id} target={target}"
            + ("（句段完成判定）" if seg_done else "")
            + ("（pending 提前放行）" if pending_early else "")
            + ("（轮询超时放行）" if timed_out else "")
        )

    # ---------- 推送 ----------

    def prepare(self, pcm_path) -> None:
        """推送载荷预编码（2026-11-27 人声对齐根修）：后台线程提前完成 RIFF
        归一+16k PCM 解码重采样+base64 编码并缓存——push_full 在 due 关键路径
        只做 HTTP POST。挂点=song 切片进入待播放队列时（synthesis_manager
        my_play_voice none 分支），切片起播前有整段唱歌/间奏时间裕量。

        幂等：已缓存/在编跳过；异常静默降级（push_full 缓存未命中回退内联
        编码=既有语义）。任意线程可调（预编码读文件持 GIL 段短，base64 3MB
        ≈50ms，不影响事件循环时序）。"""
        try:
            if not pcm_path:
                return
            key = str(pcm_path)
            with self._payload_cache_lock:
                if key in self._payload_cache or key in self._payload_prep_inflight:
                    return
                self._payload_prep_inflight.add(key)
            threading.Thread(target=self._prepare_payload, args=(key,),
                             name="realface-payload-prep", daemon=True).start()
        except Exception:
            pass  # 预编码调度失败不阻塞主链（push_full 缓存未命中=内联回退）

    def _prepare_payload(self, pcm_path: str) -> None:
        """后台预编码任务体（prepare 专用线程）：成功写缓存并 LRU 淘汰。"""
        try:
            wav_path, tmp_created = _ensure_wav_riff(pcm_path)
            try:
                pcm, _src_rate = load_wav_as_16k_pcm(wav_path)
                if not pcm:
                    return
                payload = base64.b64encode(pcm).decode("ascii")
                duration_s = len(pcm) / 2.0 / TARGET_RATE
            finally:
                if tmp_created:
                    try:
                        os.remove(wav_path)
                    except OSError:
                        pass
            with self._payload_cache_lock:
                if pcm_path not in self._payload_cache:
                    self._payload_cache[pcm_path] = {
                        "payload": payload, "duration_s": duration_s}
                    self._payload_cache_order.append(pcm_path)
                    while len(self._payload_cache_order) > _PUSH_PAYLOAD_CACHE_MAX:
                        _old = self._payload_cache_order.pop(0)
                        self._payload_cache.pop(_old, None)
        except Exception:
            logger.debug(f"[realface] 载荷预编码失败（push_full 内联回退）：{pcm_path}")
        finally:
            with self._payload_cache_lock:
                self._payload_prep_inflight.discard(pcm_path)

    async def push_full(self, pcm_path: str, content: str = "",
                        wait_flight: bool = True) -> bool:
        """推送整句音频给 RealFace（异步；供 playback 播放循环 await）。

        单飞行句：上一句完成判定（启发式）通过前阻塞——阻塞式背压，
        不丢弃台词。失败降级：记录 + 计数，不抛异常。

        Args:
            pcm_path: wav 文件路径（TTS 落盘产物，可能已变速）
            content: 文本内容（仅日志用）
            wait_flight: T7/d3（2026-11-05 批次）——song 切片传 False：跳过
                上一句飞行等待（切片时序锚定伴奏，人声起即停答谢=push 即
                flush 替换，d3 替换语义；服务端 _push_lock 串行+flush 兜底
                服务侧安全）。答谢/普通语音保持 True（阻塞背压不丢台词）。

        Returns:
            True = 推送成功；False = 失败（已降级记录）
        """
        async with self._push_lock:
            # 2026-11-17 热切机制批次：enable 关断即时生效——推送入口现读
            # visual_body+realface_realtime.enable 双键（is_realface_active 同源），
            # 关断后停止一切新发送（HTTP 通道无长连可断，逐句门控即"断开"语义）。
            # 上游分流（synthesis_manager/playback_manager）同样实时判定，此处为
            # 竞态窗口内已入队推送的兜底闸；关断按显式决策记 debug（非故障，
            # 不计失败计数不告警）。
            if not self._realface_enabled():
                logger.debug("[RealFace] realface_realtime.enable=false（现读），跳过推送："
                             f"{content[:30]}")
                return False
            wav_path, tmp_created = pcm_path, False
            try:
                # 载荷预编码缓存命中（2026-11-27 人声对齐根修）：prepare() 已在
                # 后台线程完成 RIFF+16k PCM+base64 → due 关键路径只剩 HTTP POST；
                # 未命中回退内联编码（既有语义，兼容未挂钩来源）。
                _cached = None
                with self._payload_cache_lock:
                    _cached = self._payload_cache.get(str(pcm_path))
                if _cached is not None:
                    payload = _cached["payload"]
                    duration_s = _cached["duration_s"]
                    src_rate = TARGET_RATE
                else:
                    # RIFF 归一（2026-10-25 实测修复）：edge_tts 产物是 mp3（无 RIFF 头），
                    # wave.open 直读必抛 "file does not start with RIFF id"——先转临时 wav 再加载
                    wav_path, tmp_created = _ensure_wav_riff(pcm_path)
                    pcm, src_rate = load_wav_as_16k_pcm(wav_path)
                    if not pcm:
                        raise ValueError("音频内容为空")
                    duration_s = len(pcm) / 2.0 / TARGET_RATE
                    payload = base64.b64encode(pcm).decode("ascii")

                timeout = aiohttp.ClientTimeout(total=max(30, duration_s + 30))
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    if wait_flight:
                        await self._wait_flight_complete(session, self.last_duration_s)
                    async with session.post(
                        f"{self._api_base()}/audio/push_full",
                        json={"pcm_base64": payload,
                              "immediate": not wait_flight},
                        headers=self._auth_headers(),
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            self.failure_count = 0
                            self.last_error = ""
                            self.last_push_time = time.time()
                            self.last_duration_s = duration_s
                            self._flight_until = time.monotonic()
                            # 推送成功即出缓存（释放内存；失败保留供重试）
                            with self._payload_cache_lock:
                                self._payload_cache.pop(str(pcm_path), None)
                            # pending 串行锚点：下一次 wait 等「本次 push 的段」完成。
                            # pending 模式下本次 push 可能尚未激活（服务端存缓冲），
                            # seg_id 未变 → 用 push 前观察值 +1 作为期望，下次 wait
                            # 轮询到 seg_id 达标即表示本段已激活。
                            self._expected_seg_id = self._last_seg_id + 1
                            logger.info(
                                f"RealFace 推送成功：{content[:30]}… 时长 {duration_s:.1f}s "
                                f"(源采样率 {src_rate}Hz, processing={data.get('processing')}) "
                                f"expected_seg={self._expected_seg_id}"
                            )
                            return True
                        # RealFace 错误体三段式透传（detail 内 {problem,cause,fix}）
                        try:
                            detail = (await resp.json()).get("detail", {})
                            if isinstance(detail, dict):
                                logger.error(
                                    f"RealFace 推送失败[{resp.status}]：{detail.get('problem')} | "
                                    f"原因：{detail.get('cause')} | 修法：{detail.get('fix')}"
                                )
                                self.last_error = str(detail)
                            else:
                                raise ValueError("非结构化错误体")
                        except Exception:
                            self.last_error = f"HTTP {resp.status}"
                            logger.error(f"RealFace 推送失败：HTTP {resp.status}")
                        self.failure_count += 1
                        self._notify_push_failure()
                        return False
            except Exception as e:
                self.failure_count += 1
                self.last_error = f"{type(e).__name__}: {e}"
                logger.error(
                    f"RealFace 推送失败（第 {self.failure_count} 次）：{e}。"
                    f"problem=数字人服务未连接；cause={type(e).__name__}；"
                    f"fix=检查画面设置页开关与 realtime_serve 服务状态（详见 RUNBOOK §端口冲突）"
                )
                self._notify_push_failure()
                if self.failure_count == 1:
                    logger.error("RealFace 首次推送失败：直播将无数字人口型（音频已跳过本地播放）")
                return False
            finally:
                if tmp_created:
                    try:
                        os.remove(wav_path)
                    except OSError:
                        pass

    def _consume_service_health(self, status: dict) -> None:
        """服务端健康面消费桥（2026-12-09 劣化探针批次 T1/E3）。

        每句推送的飞行等待期恰好消费一次 /status（量级≈句频）。职责：
        - degrade_state 变化 → alarm_notifier 两级告警（S1 语义：触发点一次
          「检测到劣化」告警；persistent 升级「持续劣化」告警；恢复 info）。
          服务进程无法 import 主进程 alarm_notifier（独立副本目录），告警
          通道由本主进程侧桥接——服务端只负责检测与 /status 暴露。
        - underruns 累计 delta → record_drop('realface_underruns') 观测 +
          60s 节流周期日志。
        全捕获：健康消费任何异常不影响推送主链。
        """
        try:
            degrade = str(status.get('degrade_state') or '')
            if degrade and degrade != self._last_degrade_state:
                prev = self._last_degrade_state
                self._last_degrade_state = degrade
                baseline = status.get('degrade_baseline_ms')
                reason = status.get('degrade_reason') or ''
                runtime = status.get('runtime_s')
                if degrade == 'degraded':
                    logger.warning(
                        f"[realface] 服务端检测到劣化（state=degraded，基线 "
                        f"{baseline}ms，runtime={runtime}s）：{reason}"
                        "——empty_cache 试验将由服务端空闲窗口自动执行")
                    try:
                        from utils import alarm_notifier
                        alarm_notifier.alarm_error(
                            alarm_notifier.MODULE_DIGITAL_HUMAN,
                            f"RealFace 服务劣化触发（gen p50 超基线或 buffer 欠载）：{reason}",
                            fix_hint="服务端将自动执行 empty_cache 试验；持续劣化"
                                     "将升级告警并可在空闲窗口自动重启（restart_interval_s）")
                    except Exception:
                        pass
                elif degrade == 'persistent':
                    logger.error(
                        f"[realface] 服务端持续劣化（state=persistent）：{reason}"
                        "——empty_cache 试验无效，建议空闲重启或排查散热/显存")
                    try:
                        from utils import alarm_notifier
                        alarm_notifier.alarm_error(
                            alarm_notifier.MODULE_DIGITAL_HUMAN,
                            f"RealFace 服务持续劣化（empty_cache 试验无效）：{reason}",
                            fix_hint="等待空闲窗口自动重启（restart_interval_s），"
                                     "或手动重启服务；反复出现请检查散热与显存残留")
                    except Exception:
                        pass
                elif degrade == 'normal' and prev in ('degraded', 'persistent'):
                    logger.info(f"[realface] 服务端劣化恢复（{prev}→normal）")
            # c4'：A 层 expandable_segments × CUDA graph 兼容校验（首句一次）
            # ——generator_graph=eager 说明捕获失败（可能 allocator 配置不兼容），
            # 主进程侧告警提示评估 eager 代价（性能损失可观测：FPS 行 gen 上涨）
            if not self._graph_checked:
                g = str(status.get('generator_graph') or '')
                if g:
                    self._graph_checked = True
                    if g == 'eager':
                        logger.warning(
                            "[realface] Generator CUDA graph 未捕获（eager 兜底运行）"
                            "——若与 expandable_segments 注入相关，评估 FPS 行 gen "
                            "代价后可移除 PYTORCH_CUDA_ALLOC_CONF")
                        try:
                            from utils import alarm_notifier
                            alarm_notifier.alarm_error(
                                alarm_notifier.MODULE_DIGITAL_HUMAN,
                                "RealFace Generator CUDA graph 捕获失败（eager 兜底）",
                                fix_hint="检查启动日志捕获失败原因；若 expandable_"
                                         "segments 不兼容可将拉起链注入项移除恢复")
                        except Exception:
                            pass
                    else:
                        logger.info(f"[realface] Generator graph 状态校验: {g}")
            underruns = status.get('underruns')
            if isinstance(underruns, (int, float)) and self._last_underruns is not None:
                delta = int(underruns) - int(self._last_underruns)
                if delta > 0:
                    try:
                        from utils.obs_stats import record_drop
                        record_drop('realface_underruns', delta)
                    except Exception:
                        pass
                    now = time.monotonic()
                    if now - self._underrun_log_at >= 60.0:
                        self._underrun_log_at = now
                        logger.info(
                            f"[realface] 服务端 underrun 观测：累计 {int(underruns)}"
                            f"（本窗 +{delta}）")
            # R6 pristine 增速告警（2026-12-12 根修批次，native F-6 定案）：

            # 服务端 5s tick 计算 /status pristine_rate_high 布尔位——本桥按

            # 状态变化转发（变更触发天然去重，与 degrade_state 同模式；句频

            # 消费在深夜零推送期是盲区=恰是事发时段，故服务端计算）。

            pristine_high = bool(status.get('pristine_rate_high'))

            if pristine_high != self._last_pristine_high:

                prev_p = self._last_pristine_high

                self._last_pristine_high = pristine_high

                rate_v = status.get('pristine_rate_40min')

                if pristine_high:

                    logger.warning(

                        f"[realface] pristine fallback 增速超阈: {rate_v}/40min"

                        "——预加载窗口供给变慢（与劣化同步的观测信号）")

                    try:

                        from utils import alarm_notifier

                        alarm_notifier.alarm_notice(

                            alarm_notifier.MODULE_DIGITAL_HUMAN,

                            f"RealFace pristine fallback 增速超阈（{rate_v}/40min）",

                            fix_hint="预加载批次供给变慢前兆观测信号——结合 GPU "

                                     "温度/频率观测（/status gpu_telemetry）判定"

                                     "是否散热/IO 劣化")

                    except Exception:

                        pass

                elif prev_p:

                    logger.info("[realface] pristine 增速回落解除")

            if isinstance(underruns, (int, float)):
                self._last_underruns = int(underruns)
        except Exception:
            pass  # 健康消费失败绝不影响推送主链

    def _notify_push_failure(self):
        """报警重构（2026-10-26）：推送失败→数字人服务报警（webhook 推送，
        60s 模块级冷却防故障期逐句刷屏）。"""
        alarm_notifier.alarm_error(
            alarm_notifier.MODULE_DIGITAL_HUMAN,
            f"RealFace 音频推送失败（第 {self.failure_count} 次）：{self.last_error}",
            fix_hint="检查 RealFace 实时推理服务状态（画面设置页开关与 realtime_serve，详见 RUNBOOK）")

    # ---------- 控制面（直调 HTTP，实时生效） ----------

    def flush_silence(self, duration_s: float = 0.2) -> dict:
        """打断闭嘴（2026-11-16 聊天审查批次）：推送静音整句触发服务端 flush
        替换（d3 替换语义——push 即截断上一句缓冲），数字人立即闭嘴。

        背景：音频进入口型推理的方式=整句 push——服务端只要还有音频在消费
        就持续推理口型；因此打断闭嘴的关键是让服务端缓冲被静音替换。
        （/output/pause 只冻结消费与帧位，画面定格不等于闭嘴，不采用。）
        同通道 /audio/push_full（EMBEDDING v0.4 唯一有效），同步直调绕过
        单飞行句背压——打断必须立即生效；并发安全由服务端 _push_lock 串行
        +flush 兜底。成功后同步客户端飞行启发式状态（last_duration_s/
        _flight_until），下一句真实推送不被旧句飞行等待拖延。

        Args:
            duration_s: 静音时长（秒），默认 0.2s——足够 render_loop flush
                并消费完静音闭嘴，又不占用明显服务时间

        Returns:
            dict: {"ok": bool, ...}（失败降级不抛异常，与 pause_output 同款）
        """
        try:
            import requests
            samples = max(1, int(TARGET_RATE * duration_s))
            pcm = b"\x00\x00" * samples  # int16 单声道静音
            resp = requests.post(
                f"{self._api_base()}/audio/push_full",
                json={"pcm_base64": base64.b64encode(pcm).decode("ascii"),
                      "immediate": True},
                headers=self._auth_headers(),
                timeout=5,
            )
            if resp.status_code == 200:
                # 飞行启发式与服务端缓冲同步：服务端当前缓冲=本段静音
                self.last_duration_s = float(duration_s)
                self._flight_until = time.monotonic()
                self.last_push_time = time.time()
                # pending 串行锚点同步：打断替换了服务端当前段（seg_id 前进、
                # 可能覆盖未激活 pending），刷新观察值使下一次 wait 锚定静音段。
                try:
                    st = requests.get(f"{self._api_base()}/status",
                                      headers=self._auth_headers(), timeout=3)
                    if st.status_code == 200:
                        j = st.json()
                        self._last_seg_id = int(j.get("seg_id", 0) or 0)
                        self._expected_seg_id = self._last_seg_id + 1
                except Exception:
                    pass
                logger.info(f"[RealFace] 静音 flush 已推送（{duration_s:.1f}s，打断闭嘴）"
                            f" expected_seg={self._expected_seg_id}")
                return {"ok": True}
            return {"ok": False, "status": resp.status_code}
        except Exception as e:
            logger.warning(f"[RealFace] 静音 flush 失败（降级忽略）：{e}")
            return {"ok": False, "error": str(e)}

    def pause_output(self) -> dict:
        """F-A/uc2b（2026-11-05 批次 T6）：任意点暂停输出（消费冻结，精确帧位
        续播）。失败降级 {"ok": False}（999 机制 2026-11-15 已退役，本方法保留
        为服务端控制面通用端点——运行时降级=按队列序播放，不阻塞入队主链）。"""
        try:
            import requests
            resp = requests.post(
                f"{self._api_base()}/output/pause",
                json={},
                headers=self._auth_headers(),
                timeout=5,
            )
            if resp.status_code == 200:
                # 2026-11-14 实测修复：服务端成功体为 {"paused": true}（无 ok 键，
                # 契约见 test_choreo_t6_yield.py）——原样透传会让 _on_realface_yield
                # 的 .get("ok", False) 把成功误判为失败 → 走 d17 降级分支且永不
                # resume → 服务端输出永久冻结（画面停住、口型音频不消费）。
                # 成功统一归一 ok=True，与失败 {"ok": False} 契约对称。
                return {"ok": True, **(resp.json() or {})}
            return {"ok": False, "status": resp.status_code}
        except Exception as e:
            logger.warning(f"RealFace 暂停输出失败（降级维持排序）：{e}")
            return {"ok": False, "error": str(e)}

    def get_output_frames(self):  # -> int | None（失败 None）
        """F-A/uc2b（T7）：读 /status 的 output_frames（累计出帧数——让位冻结
        时刻的续播游标基座：consumed = pause 时读数 - push 受理时读数）。
        失败返回 None（调用方放弃精确续播=降级）。"""
        try:
            import requests
            resp = requests.get(
                f"{self._api_base()}/status",
                headers=self._auth_headers(),
                timeout=3,
            )
            if resp.status_code == 200:
                data = resp.json() or {}
                frames = data.get("output_frames")
                return int(frames) if frames is not None else None
        except Exception as e:
            logger.debug(f"RealFace output_frames 读取失败（忽略）：{e}")
        return None

    def resume_output(self) -> dict:
        """F-A/uc2b：从冻结帧位恢复输出。失败降级 {"ok": False}（恢复失败=
        输出持续冻结——alarm_notifier 告警由调用方处置，本方法不阻塞）。"""
        try:
            import requests
            resp = requests.post(
                f"{self._api_base()}/output/resume",
                json={},
                headers=self._auth_headers(),
                timeout=5,
            )
            if resp.status_code == 200:
                # 同 pause_output 归一：服务端成功体 {"paused": false} 无 ok 键
                return {"ok": True, **(resp.json() or {})}
            return {"ok": False, "status": resp.status_code}
        except Exception as e:
            logger.error(f"RealFace 恢复输出失败（输出将保持冻结）：{e}")
            return {"ok": False, "error": str(e)}

    def switch_segment(self, segment: str, at: str = "segment_end",
                       loop_mode: str = "loop") -> dict:
        """切换素材段（at=segment_end 边界无缝；immediate 硬切）。

        loop_mode（2026-11-24 pingpong 批次）：段循环模式——loop=锯齿折返
        （默认）；pingpong=三角波正放↔倒放无缝往返（编排主线 hold 场景，
        口型由音频帧锁定单独驱动不受倒放影响）。旧服务端忽略未知字段时
        仅退默认循环（向后兼容面）。"""
        try:
            import requests
            resp = requests.post(
                f"{self._api_base()}/segment/switch",
                json={"segment": segment, "at": at, "loop_mode": loop_mode},
                headers=self._auth_headers(),
                timeout=5,
            )
            return resp.json() if resp.status_code == 200 else {"ok": False, "status": resp.status_code}
        except Exception as e:
            logger.error(f"RealFace 切段失败（降级跳过）：{e}")
            return {"ok": False, "error": str(e)}

    def prefetch_segment(self, segment: str) -> dict:
        """预热素材段第 0 批（2026-12-19 卡顿根修 S2）。

        在 at="immediate" 切换之前调用，切换时素材已就绪、无冷启动停顿；
        幂等（服务端单飞）。失败降级 {"ok": False}——仅性能优化，不阻塞切换。"""
        try:
            import requests
            resp = requests.post(
                f"{self._api_base()}/segment/prefetch",
                json={"segment": segment},
                headers=self._auth_headers(),
                timeout=5,
            )
            return resp.json() if resp.status_code == 200 else {"ok": False, "status": resp.status_code}
        except Exception as e:
            logger.debug(f"RealFace 预热素材段失败（降级跳过）：{e}")
            return {"ok": False, "error": str(e)}

    def set_lip_params(self, mode: str) -> dict:
        """口型推理门控（R-ceo2/R-eng5：off=画外音直通，下一帧生效）。

        返回 {"ok": bool, "lip_mode": str?}；失败降级 {"ok": False}（联动为
        性能层——R-eng5 失败处置=debug 日志+低频告警，不阻塞切换）。
        """
        try:
            import requests
            resp = requests.post(
                f"{self._api_base()}/lip/params",
                json={"mode": mode},
                headers=self._auth_headers(),
                timeout=3,
            )
            if resp.status_code == 200:
                return {"ok": True, **(resp.json() or {})}
            return {"ok": False, "status": resp.status_code}
        except Exception as e:
            logger.error(f"RealFace 口型门控失败（降级跳过）：{e}")
            return {"ok": False, "error": str(e)}

    def set_repair_params(self, mode: str) -> dict:
        """面部修复热开关（2026-10-27 动作编排完善批次：编排动态设定）。

        mode ∈ on|adaptive|off；409=启动未构造（repair_capable=false）。
        失败降级 {"ok": False}（联动为性能层，不阻塞切换）。
        """
        try:
            import requests
            resp = requests.post(
                f"{self._api_base()}/repair/params",
                json={"mode": mode},
                headers=self._auth_headers(),
                timeout=3,
            )
            if resp.status_code == 200:
                return {"ok": True, **(resp.json() or {})}
            return {"ok": False, "status": resp.status_code}
        except Exception as e:
            logger.error(f"RealFace 面部修复门控失败（降级跳过）：{e}")
            return {"ok": False, "error": str(e)}

    def set_gaze_params(self, mode: str) -> dict:
        """眼神修正热开关（2026-10-27 动作编排完善批次：编排动态设定）。

        mode ∈ on|adaptive|off；on→off 恢复原生眼（mask epoch 联动）；
        409=启动未构造（gaze_capable=false）。失败降级 {"ok": False}。
        """
        try:
            import requests
            resp = requests.post(
                f"{self._api_base()}/gaze/params",
                json={"mode": mode},
                headers=self._auth_headers(),
                timeout=3,
            )
            if resp.status_code == 200:
                return {"ok": True, **(resp.json() or {})}
            return {"ok": False, "status": resp.status_code}
        except Exception as e:
            logger.error(f"RealFace 眼神修正门控失败（降级跳过）：{e}")
            return {"ok": False, "error": str(e)}

    def schedule(self, sequence: list, align: bool = True,
                 loop: str = "forward") -> dict:
        """下发段播放序列（/segment/schedule）。

        align=True 立即对齐 sequence[0]（编排回默认用）；False 仅装表下一边界生效。
        loop（2026-10-27 动作编排完善批次）：forward=顺序循环 |
        pingpong=首尾往返（默认画面单段模式）。
        失败降级返回 {"ok": False}，不抛异常（调用方负责重试）。
        """
        try:
            import requests
            resp = requests.post(
                f"{self._api_base()}/segment/schedule",
                json={"sequence": list(sequence), "align": bool(align),
                      "loop": loop if loop in ("forward", "pingpong") else "forward"},
                headers=self._auth_headers(),
                timeout=5,
            )
            return resp.json() if resp.status_code == 200 else {"ok": False, "status": resp.status_code}
        except Exception as e:
            logger.error(f"RealFace 序列下发失败（降级跳过）：{e}")
            return {"ok": False, "error": str(e)}

    def get_status(self) -> dict:
        """GET /status 同步版（供 webui 控制区轮询直连）。"""
        try:
            import requests
            resp = requests.get(f"{self._api_base()}/status", headers=self._auth_headers(), timeout=3)
            return resp.json() if resp.status_code == 200 else {}
        except Exception:
            return {}

    async def wait_last_push_displayed(self) -> None:
        """等待最近一次 push 的段在服务端完整显示（2026-11-25 回执精确对齐）。

        背景（问题①根因）：push_full 返回=受理（pending 提前放行时可早于
        本段开播整整一段），完成回执在受理点即发 → 编排据此推进切段/终结
        循环，末段音频尾被截（实测末句 1-2 字缺失）。分段消费回执须以
        「服务端显示完成」为准——复用 _wait_flight_complete 既有精确判定
        （seg_id≥期望段 ∧ produced≥total ∧ displayed≥produced），其 target
        锚正是刚 push 的段。轮询超时按上句时长缩放强制放行（与飞行等待
        同款 fail-open，宁可轻微滞后不悬挂消费循环）。异常全捕获放行。"""
        try:
            timeout = aiohttp.ClientTimeout(total=max(
                30, float(self.last_duration_s or 0.0) + 30))
            async with aiohttp.ClientSession(timeout=timeout) as session:
                await self._wait_flight_complete(session, self.last_duration_s)
        except Exception as e:
            logger.debug(f"[RealFace] 显示完成等待异常（放行）：{e}")

    def health_snapshot(self) -> dict:
        """推送健康度快照（供 main.py /realface_status 端点返回）。"""
        return {
            "failure_count": self.failure_count,
            "last_error": self.last_error,
            "last_push_time": self.last_push_time,
            "last_duration_s": self.last_duration_s,
        }


# 推送健康度全局快照（main.py 运行时进程内单例；web_server /realface_status 读取）
realface_client_holder = {"client": None}


def register_client(client: RealFaceClient) -> None:
    """注册客户端实例（Audio 初始化时调用），供健康度端点读取。"""
    realface_client_holder["client"] = client


def get_registered_client() -> "RealFaceClient | None":
    return realface_client_holder["client"]
