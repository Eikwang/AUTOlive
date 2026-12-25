"""Render loop for realtime streaming inference.

Key design: producer-consumer decoupling via FrameBuffer/OutputStreamer.
----------------------------------------------------------------------------
- RenderLoop (producer) renders frames as fast as possible and pushes them
  into a bounded FrameBuffer. It does NOT pace the camera output.
- OutputStreamer (consumer) owns the single output pacing clock and pulls
  frames from the FrameBuffer at a steady target_fps.
- Audio-driven lip coefficients are chosen by wall-clock audio position with
  a forward-looking buffer-depth compensation, so the lip shape displayed
  ~depth/fps seconds from now matches the audio that will be heard then.
- Audio playback is triggered by OutputStreamer when it pops the frame
  marked as the start of a new audio segment.
"""
import contextlib
import os
import subprocess
import sys
import time
import threading
from bisect import insort
from collections import deque
from typing import Optional

import cv2
import numpy as np
import torch


def _env_float(key: str, default: float) -> float:
    """环境变量浮点读取（非法/缺失回默认；主进程拉起链注入 REALFACE_DEGRADE_*）。"""
    try:
        return float(str(os.environ.get(key, "")).strip() or default)
    except (TypeError, ValueError):
        return default


class _NullLock:
    """恒成功假锁（退役态——与 threading.Lock 同 acquire(timeout)/release
    接口，使调用面无需按开关分支）。"""

    def acquire(self, timeout=None):
        return True

    def release(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class GpuTelemetry:
    """nvidia-smi 物理量轮询（2026-12-12 根修批次 R5，autoplan rec 批准）。

    采集钉死（native F-5 定案）：**独立 daemon 线程**轮询——绝不在渲染线程
    同步 spawn（观测探针不得成为新劣化源：系统劣化期 nvidia-smi 可达数百 ms，
    渲染线程内执行直接吃 40ms 帧预算）；快照缓存 ≥30s 节流；子进程 timeout
    2s；失败 fail-open 字段缺省（FPS 行只读缓存值）。

    字段（native F-4 定案）：设备级温度/频率/功耗/风扇/利用率为主目标；
    每进程仅显存（WDDM 下可得则记、N/A 显式留空），per-process 利用率=
    accounting mode 可启用时的尽力项（11-07 显存残留批次实证：Windows
    nvidia-smi 显存列常 N/A 须走 PDH——降级路径不崩、字段缺省合法）。
    """

    QUERY_KEYS = ('temperature.gpu', 'clocks.current.graphics', 'power.draw',
                  'fan.speed', 'utilization.gpu', 'memory.used')

    def __init__(self, interval_s: float = 30.0, clock=time.monotonic):
        self._interval_s = max(15.0, float(interval_s))
        self._clock = clock
        self._lock = threading.Lock()
        self._snapshot = None       # dict 或 None（fail-open）
        self._last_error = ''
        self._last_ok_at = None
        self._stop = threading.Event()
        self._thread = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name='gpu-telemetry')
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        # 立即首采（观测面启动即有数据），之后固定节流周期
        while not self._stop.is_set():
            self._poll()
            self._stop.wait(self._interval_s)

    def _run_nvidia_smi(self, args: list, timeout_s: float = 2.0):
        """nvidia-smi 子进程（timeout 钉死；失败抛给调用方 fail-open）。"""
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
        proc = subprocess.run(['nvidia-smi'] + args, capture_output=True,
                              timeout=timeout_s, creationflags=flags)
        if proc.returncode != 0:
            raise RuntimeError(f"nvidia-smi exit {proc.returncode}")
        return proc.stdout.decode('utf-8', errors='replace')

    def _poll(self) -> None:
        try:
            keys = ','.join(self.QUERY_KEYS)
            out = self._run_nvidia_smi(
                [f'--query-gpu={keys}', '--format=csv,noheader,nounits'])
            vals = [v.strip() for v in out.strip().splitlines()[0].split(',')]
            vals += [''] * (len(self.QUERY_KEYS) - len(vals))

            def _num(s):
                try:
                    return float(s)
                except (TypeError, ValueError):
                    return None  # N/A 显式留空（fail-open）

            snap = {
                'temperature_c': _num(vals[0]),
                'clock_mhz': _num(vals[1]),
                'power_w': _num(vals[2]),
                'fan_percent': _num(vals[3]),
                'utilization_percent': _num(vals[4]),
                'memory_used_mb': _num(vals[5]),
                'per_process_memory': None,
            }
            # 每进程仅显存（native F-4：WDDM 下 per-process 利用率不可得——
            # accounting mode 尽力项不在本查询；N/A → 留空）
            try:
                pout = self._run_nvidia_smi(
                    ['--query-compute-apps=pid,used_memory',
                     '--format=csv,noheader,nounits'])
                procs = []
                for line in pout.strip().splitlines():
                    parts = [p.strip() for p in line.split(',')]
                    if len(parts) >= 2:
                        mb = _num(parts[1])
                        if mb is not None:
                            procs.append({'pid': parts[0], 'memory_mb': mb})
                snap['per_process_memory'] = procs or None  # 全 N/A → 留空
            except Exception:
                snap['per_process_memory'] = None  # 尽力项：失败留空不记错
            with self._lock:
                self._snapshot = snap
                self._last_ok_at = self._clock()
                self._last_error = ''
        except Exception as e:
            # fail-open：保留旧快照（消费方读时效判断），错误节流记录
            self._last_error = f"poll: {type(e).__name__}: {e}"

    def snapshot(self) -> Optional[dict]:
        """缓存快照（FPS 行/HTTP 读；None=尚无有效数据）。"""
        with self._lock:
            snap = dict(self._snapshot) if self._snapshot else None
        if snap is not None and self._last_ok_at is not None:
            snap['age_s'] = round(self._clock() - self._last_ok_at, 1)
        snap_err = self._last_error or None
        if snap is None:
            snap = {'temperature_c': None, 'clock_mhz': None, 'power_w': None,
                    'fan_percent': None, 'utilization_percent': None,
                    'memory_used_mb': None, 'per_process_memory': None,
                    'age_s': None}
        snap['last_error'] = snap_err
        return snap


class DegradationDetector:
    """长时运行 CUDA 链路劣化检测器（2026-12-09 批次 T1，autoplan rec 批准）。

    背景：12h 直播实测服务进程连续运行 7-8h 后 gen/gaze 单调劣化（+38%/+28%
    后期加速），单帧成本突破 40ms 节拍线 → FrameBuffer 耗尽（underrun）→
    画面重发+音频静音（卡顿撕裂）。本检测器让劣化可见并可试验性缓解。

    语义（全部 autoplan 定案）：
    - 基线=首个 gen 样本后 baseline_window_s（默认 30min）窗内 p50，固定不滚动
      （防劣化被基线吸收）；窗闭时样本不足则延迟到样本累计后再固定（K1/C-1）
    - 触发=滑窗 gen p50 超基线 ×gen_ratio（默认 1.5）或窗内 FPS 采样
      buffer_depth==0 占比超 underrun_ratio（默认 0.3，ENG2 口径：服务端自身
      5s 采样，与客户端完成判定口径独立并存）
    - 两级告警状态（S1）：normal→degraded（触发点，主进程经 /status 转发
      alarm）→persistent（empty_cache 试验后观察窗仍劣化）；回落→normal 不告警
    - empty_cache 执行位（F1）：仅 degraded 态+冷却外+空闲窗口（调用方以
      should_empty_cache(seg_active=False) 查询），冷却 cooldown_s 内不重试
    - 全捕获（E1）：公共方法绝不抛——异常记 _last_error 并返回安全值，
      绝不影响渲染线程（不进 _process_frame 错误断路器）
    - 跨线程（ENG1）：record_*（render 线程）/snapshot()（HTTP 线程）——
      GIL 原子读写 + 读侧快照复制后计算，禁止遍历时并发变更
    """

    BUCKET_S = 60.0  # gen 样本 1 分钟桶（滑窗过期粒度）

    def __init__(self, gen_ratio: float = 1.5, underrun_ratio: float = 0.3,
                 window_s: float = 600.0, baseline_window_s: float = 1800.0,
                 cooldown_s: float = 1800.0, observe_s: float = 600.0,
                 baseline_min_samples: int = 3000, clock=time.monotonic,
                 p95_ratio: float = 3.5, drift_ratio: float = 1.2,
                 shallow_min_depth: int = 3,
                 buffer_trigger_ratio: float = 0.9,
                 buffer_recover_ratio: float = 0.9,
                 p95_recover_ratio: float = 2.0):
        self._clock = clock
        self._gen_ratio = max(1.1, float(gen_ratio))
        self._underrun_ratio = min(max(float(underrun_ratio), 0.0), 1.0)
        self._window_s = max(60.0, float(window_s))
        self._baseline_window_s = max(60.0, float(baseline_window_s))
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._observe_s = max(0.0, float(observe_s))
        self._baseline_min_samples = max(10, int(baseline_min_samples))
        # 2026-12-12 根修批次（main-autoplan-20261212-092432 rec 批准）新增参数：
        # - p95_ratio：gen p95 触发比例（native L-1 定案 3.5；钳 ≥2.0 防误配
        #   启动即重启循环，native F-10）
        # - drift_ratio：R2 空转跳过漂移信号阈值（钳 ≥1.0 防永不空转）
        # - shallow_min_depth：R1 浅门（native F-12 定案 ≥3=120ms 跑道，≥2 时
        #   80ms 维护必然贴 0；buffer 0-2=underrun 进行时永不维护）
        # - buffer_trigger_ratio：占比口径（native F-8 定案——600s 窗 depth<6
        #   样本占比 ≥0.9 触发，均值被尖峰稀释/全样本过严，占比两者兼防）
        # - buffer_recover_ratio：buffer 源解除谓词（depth≥7 占比）
        # - p95_recover_ratio：p95 解除谓词（回落 <2× 基线，native F-9 定案；
        #   时间衰减恢复通路已删除——防真劣化洗白）
        self._p95_ratio = max(2.0, float(p95_ratio))
        self._drift_ratio = max(1.0, float(drift_ratio))
        self._shallow_min_depth = max(0, int(shallow_min_depth))
        self._buffer_trigger_ratio = min(max(float(buffer_trigger_ratio), 0.0), 1.0)
        self._buffer_recover_ratio = min(max(float(buffer_recover_ratio), 0.0), 1.0)
        self._p95_recover_ratio = max(1.1, float(p95_recover_ratio))

        self._started_at = clock()
        self._gen_buckets = deque()       # (bucket_start, sorted_samples list)
        self._baseline_samples = []       # 基线收集缓冲（独立于滑窗，不 expire）
        self._first_gen_at = None         # 基线窗口起点=首个 gen 样本（C-1）
        self._baseline = None             # 固定基线 gen p50（ms）
        self._fps_samples = deque()       # (ts, buffer_depth) 5s 采样
        self._state = 'normal'
        self._degraded_at = None
        self._trial_done_at = None        # empty_cache 试验完成时刻
        self._cooldown_until = 0.0
        self._last_reason = ''
        self._last_error = ''
        self._empty_cache_count = 0
        # F-1 升级链扩展（2026-12-12 native Eng 定案）：触发源集合+活跃源——
        # 观察窗到期时任一活跃源未解除 → persistent（修复纯碎片型劣化无限
        # 滞留 degraded 的断链）。解除谓词按源定义（buffer=占比达标/其余=回落）。
        self._triggered_sources = set()   # 进入 degraded 时的命中源集合
        self._p95_hit_since = None        # gen p95 首次超阈时刻（突发免疫：
                                          # 持续 ≥window_s 才算 p95 源命中）
        # B 层维护状态机（2026-12-10 四层方案）：间隔/序数/gc 开关/空转基线/
        # 最近记录——渲染线程私有（维护路径同线程），snapshot 供 HTTP 读
        self._maintain_interval_s = 1200.0
        self._last_maintain_at = 0.0
        self._maintain_count = 0
        self._maintain_skips = 0
        # 在途顺延计数（2026-12-10 本批 T2/Eng F2）：推理占用 GPU 时维护顺延
        # 一拍——独立于 maint_skips（验收判据「degraded 期 maint_skips 不增长」
        # 口径纯净），排障可区分「合理顺延」与「标志泄漏」。
        self._maintain_defers = 0
        self._maintain_gc_enabled = True
        self._last_maintain_reserved = -1
        self._last_maintain_retries = -1
        self._last_maintain_record = None
        # R1 预算门（native F-7 定案）：浅门重开标志（初始开——任一次执行
        # elapsed>80ms 回退、≤80ms 重开）与慢连击计数；连续 2 次慢→停用浅门。
        self._maintain_elapsed_history = deque(maxlen=3)
        self._shallow_maintain_disabled = False
        self._shallow_slow_streak = 0
        self._shallow_rearm = True
        # 观测缓存（check() 5s tick 写，snapshot/HTTP 读）
        self._last_active_sources = []
        self._last_gen_p95 = None
        self._last_low_ratio = None
        # R3' 灰色带闭合（2026-12-12 run2 批次）：buffer 5-6 区间维护空白
        # （8h 实测第二进程 2h 零维护——深门 ≥6 拦截+占比 0.9 未达双盲）。
        # 拦截计数+低风险维护（buffer≥5 empty_cache-only 无 gc ≤80ms）+
        # C2 回灌+超界停用（native F6）。作用域 normal 态专属。
        self._maintain_gray_skips = 0       # 深门拦截连续计数（灰带信号）
        self._maintain_gray_runs = 0        # 低风险维护执行计数
        self._maintain_gray_overrun = 0     # 超界（>80ms）连续计数
        self._maintain_gray_disabled = False  # 超界达限停用（防维护自身劣化）
        # R6 pristine 增速观测（native F-6/F-10 定案）：阈值 env
        # REALFACE_PRISTINE_FALLBACK_ALERT_RATE 默认 1500/40min（钳 ≥100 且
        # 0=禁用）；解除迟滞=阈值/2。布尔位初始 False。
        self._pristine_samples = deque()
        self._pristine_threshold = _env_float(
            'REALFACE_PRISTINE_FALLBACK_ALERT_RATE', 1500.0)
        if self._pristine_threshold > 0:
            self._pristine_threshold = max(100.0, self._pristine_threshold)
        self._pristine_rate_high = False
        self._last_pristine_rate = None
        # R4'' underrun-rate 门（2026-12-13 紧急根修批）：underrun 增速为
        # 主判据对齐用户感知——gen p50/p95 门在 +18% 劣化幅度下全部不触发
        # （三次实播 underrun 34566/26769/2950 而检测器恒 normal 的盲区）。
        # 窗 30min 增速 ≥阈值触发 degraded（→persistent→R4 自动重启）；
        # 解除迟滞=阈值/2；env REALFACE_DEGRADE_UNDERRUN_RATE 钳 ≥50 且
        # 0=禁用。
        # 2026-12-17 12H 实拍阈值校准（500→1500）：12H 场 21 次重拉（每
        # 30min 失败冷却整）全部由 556/h 级触发——该形态=轻微尾部漏损
        # （重发兜底观众无感，用户体感「几乎无卡顿」），500 阈值语义来自
        # 12-14 画面风暴形态已过时；1500=可感劣化线（帧时尾部失控级）。
        # 重拉频率降 ~20 倍，同步消减重拉链的资源累积（泄漏 12-17 主诉）。
        self._underrun_samples = deque()
        self._underrun_rate_threshold = _env_float(
            'REALFACE_DEGRADE_UNDERRUN_RATE', 1500.0)
        if self._underrun_rate_threshold > 0:
            self._underrun_rate_threshold = max(50.0, self._underrun_rate_threshold)
        self._underrun_rate_high = False
        self._last_underrun_rate = None

    # ---------- 采集（render 线程，轻量 O(log n)~O(1)） ----------

    def record_gen(self, ms: float) -> None:
        """每帧 gen 耗时样本（render 线程）。全捕获。"""
        try:
            now = self._clock()
            ms = float(ms)
            b = int(now // self.BUCKET_S) * self.BUCKET_S
            if not self._gen_buckets or self._gen_buckets[-1][0] != b:
                self._gen_buckets.append((b, []))
                self._expire(now)
            insort(self._gen_buckets[-1][1], ms)
            if self._first_gen_at is None:
                self._first_gen_at = now
            # 基线收集缓冲（独立于滑窗——滑窗会被 expire 削掉早段样本，
            # 基线"首 30min p50"必须全量收集；上限保护防异常高频膨胀）
            if self._baseline is None and len(self._baseline_samples) < 60000:
                self._baseline_samples.append(ms)
        except Exception as e:
            self._last_error = f"record_gen: {type(e).__name__}: {e}"

    def record_fps_sample(self, buffer_depth: int) -> None:
        """每 5s FPS 节拍采样 buffer 深度（render 线程）。全捕获。"""
        try:
            now = self._clock()
            self._fps_samples.append((now, int(buffer_depth)))
            cutoff = now - self._window_s
            while self._fps_samples and self._fps_samples[0][0] < cutoff:
                self._fps_samples.popleft()
        except Exception as e:
            self._last_error = f"record_fps: {type(e).__name__}: {e}"

    # R6 pristine 增速观测（2026-12-12 根修批次，native F-6 定案）：服务端
    # 5s tick 内计算增速、/status 布尔位 pristine_rate_high——句频消费在深夜
    # 零推送期是盲区（恰是事发时段 160min 后 3000-4000/40min）；主进程桥按
    # 状态变化转发（变更触发天然去重，与 degrade 同模式）。
    PRISTINE_WINDOW_S = 2400.0       # 40min 标准窗
    PRISTINE_MIN_SPAN_S = 600.0      # 启动初期 span 不足不评估（防噪声外推）
    PRISTINE_RELEASE_FACTOR = 0.5    # 解除迟滞=阈值/2（native F-6：回落 750/1500）

    def record_pristine_sample(self, total_count: int) -> None:
        """每 5s tick 采样 pristine fallback 累计值（render 线程）。全捕获。"""
        try:
            now = self._clock()
            self._pristine_samples.append((now, int(total_count)))
            cutoff = now - self.PRISTINE_WINDOW_S
            while self._pristine_samples and self._pristine_samples[0][0] < cutoff:
                self._pristine_samples.popleft()
        except Exception as e:
            self._last_error = f"record_pristine: {type(e).__name__}: {e}"

    def record_underrun_sample(self, total_count: int) -> None:
        """R4'' 每 5s tick 采样 underrun 累计值（render 线程）。全捕获。"""
        try:
            now = self._clock()
            self._underrun_samples.append((now, int(total_count)))
            cutoff = now - 1800.0  # 30min 窗
            while self._underrun_samples and self._underrun_samples[0][0] < cutoff:
                self._underrun_samples.popleft()
        except Exception as e:
            self._last_error = f"record_underrun: {type(e).__name__}: {e}"

    def _underrun_rate_30min(self) -> Optional[float]:
        """窗内 underrun 增速归一化到每小时（span 不足返回 None）。"""
        snap = list(self._underrun_samples)
        if len(snap) < 2:
            return None
        (ts0, c0), (ts1, c1) = snap[0], snap[-1]
        span = ts1 - ts0
        if span < 600.0:  # 10min 最小 span（启动期防噪声）
            return None
        return max(0.0, (c1 - c0)) / span * 3600.0

    def _evaluate_underrun_rate(self) -> None:
        """R4'' 布尔位迟滞判定：增速 ≥500/h → True（触发源underrun_rate）；
        回落 <250 才解除（native F6 迟滞先例）。阈值 0=禁用。"""
        rate = self._underrun_rate_30min()
        self._last_underrun_rate = rate
        if self._underrun_rate_threshold <= 0:
            self._underrun_rate_high = False
            return
        if rate is None:
            return
        if not self._underrun_rate_high and rate >= self._underrun_rate_threshold:
            self._underrun_rate_high = True
            print(f"[DegradationDetector] underrun 增速超阈: {rate:.0f}/h ≥ "
                  f"{self._underrun_rate_threshold:.0f}（触发源 underrun_rate）")
        elif self._underrun_rate_high and rate < self._underrun_rate_threshold * 0.5:
            self._underrun_rate_high = False
            print(f"[DegradationDetector] underrun 增速回落解除: {rate:.0f}/h "
                  f"< {self._underrun_rate_threshold * 0.5:.0f}")

    def _pristine_rate_40min(self) -> Optional[float]:
        """窗内 pristine fallback 增速归一化到 40min（span 不足返回 None）。"""
        snap = list(self._pristine_samples)
        if len(snap) < 2:
            return None
        (ts0, c0), (ts1, c1) = snap[0], snap[-1]
        span = ts1 - ts0
        if span < self.PRISTINE_MIN_SPAN_S:
            return None
        return max(0.0, (c1 - c0)) / span * self.PRISTINE_WINDOW_S

    def _evaluate_pristine(self) -> None:
        """布尔位迟滞判定：≥阈值翻转 True、回落 <阈值/2 才解除（native F-6
        防阈值边界振荡）。阈值 0=禁用（native F-10）。"""
        rate = self._pristine_rate_40min()
        self._last_pristine_rate = rate
        if self._pristine_threshold <= 0:  # 0=禁用
            self._pristine_rate_high = False
            return
        if rate is None:
            return  # span 不足：维持现状（不翻转）
        if not self._pristine_rate_high and rate >= self._pristine_threshold:
            self._pristine_rate_high = True
            print(f"[DegradationDetector] pristine fallback 增速超阈: "
                  f"{rate:.0f}/40min ≥ {self._pristine_threshold:.0f}"
                  "（/status pristine_rate_high 由主进程桥转发告警）")
        elif self._pristine_rate_high and rate < self._pristine_threshold * self.PRISTINE_RELEASE_FACTOR:
            self._pristine_rate_high = False
            print(f"[DegradationDetector] pristine 增速回落解除: "
                  f"{rate:.0f}/40min < {self._pristine_threshold * self.PRISTINE_RELEASE_FACTOR:.0f}")

    # ---------- 计算（读侧快照复制——ENG1） ----------

    def _expire(self, now: float) -> None:
        """淘汰滑窗外的 gen 桶（锁外私有，调用点在 append 路径）。"""
        cutoff = now - self._window_s - self.BUCKET_S
        while self._gen_buckets and self._gen_buckets[0][0] < cutoff:
            self._gen_buckets.popleft()

    def _window_gen_p50(self) -> Optional[float]:
        """滑窗 gen p50（快照复制后计算）。样本不足返回 None。

        2026-12-10 根修（本批 T1）：桶内 insort 有序、跨桶按时间序拼接——
        拼接序列并非全局有序，直接取中点元素=时间中点的单个样本（常为推送
        争抢尖峰帧），不是中位数（S1 实测：误报 gen p50=20.3ms 时真值 10.0）。
        修复=合并后全局 sorted 再取中位；~15k 样本/600s 窗、每 5s tick 一次
        （~2ms），为批准成本（对照同文件 _maybe_calibrate_baseline :176-177
        既有 sorted 先例）。"""
        snap = sorted(x for _, samples in list(self._gen_buckets) for x in samples)
        if len(snap) < 50:
            return None
        return snap[len(snap) // 2]

    def _window_underrun_ratio(self) -> float:
        """窗内 FPS 采样 buffer_depth==0 占比（ENG2 口径）。无采样=0.0。"""
        snap = list(self._fps_samples)
        if not snap:
            return 0.0
        return sum(1 for _, d in snap if d <= 0) / len(snap)

    def _window_gen_p95(self) -> Optional[float]:
        """滑窗 gen p95（快照复制后全局 sorted——与 _window_gen_p50 同型）。

        R3 触发源（2026-12-12 native L-1 定案）：检测器既有 gen 样本桶每帧
        采样零新增采集面；~15k 样本/600s 窗、每 5s tick 一次（~2ms 批准成本）。"""
        snap = sorted(x for _, samples in list(self._gen_buckets) for x in samples)
        if len(snap) < 50:
            return None
        return snap[min(len(snap) - 1, int(len(snap) * 0.95))]

    def _window_low_depth_ratio(self) -> float:
        """窗内 buffer_depth<6 样本占比（R3 缓降触发占比口径，native F-8）。

        占比口径防两类误判：均值被短暂尖峰稀释、全样本 <6 过严（健康期偶发
        dip 复位永不触发）。无采样=0.0。"""
        snap = list(self._fps_samples)
        if not snap:
            return 0.0
        return sum(1 for _, d in snap if d < self.SHALLOW_MIN_DEPTH_BOUND) / len(snap)

    def _window_recover_depth_ratio(self) -> float:
        """窗内 buffer_depth≥7 样本占比（R3 buffer 源解除谓词）。无采样=0.0。"""
        snap = list(self._fps_samples)
        if not snap:
            return 0.0
        return sum(1 for _, d in snap if d >= self.RECOVER_DEPTH_BOUND) / len(snap)

    # ---------- 状态机（FPS 5s 节拍调用） ----------

    # R3 缓降触发/解除边界（native F-8 定案）：触发=窗内 depth<6 占比 ≥0.9，
    # 解除=窗内 depth≥7 占比 ≥0.9（独立于维护浅门值——维护浅门见 maybe_maintain）
    SHALLOW_MIN_DEPTH_BOUND = 6
    RECOVER_DEPTH_BOUND = 7
    # R1 预算门（native F-7 定案）：滚动窗=最近 3 次执行 elapsed 均值
    MAINTAIN_BUDGET_MS = 80.0
    MAINTAIN_BUDGET_WINDOW = 3
    MAINTAIN_SLOW_STREAK_LIMIT = 2  # 连续慢维护达限→停用浅门

    def check(self) -> dict:
        """节拍评估：基线校准→触发判定→试验观察→状态推进→pristine 布尔位。
        全捕获。"""
        try:
            now = self._clock()
            if self._baseline is None:
                self._maybe_calibrate_baseline(now)
            if self._baseline is not None:
                self._evaluate(now)
            # R6 pristine 增速布尔位（native F-6：服务端 5s tick 内计算）
            self._evaluate_pristine()
            # R4'' underrun 增速布尔位（主判据对齐用户感知）
            self._evaluate_underrun_rate()
            return self.snapshot()
        except Exception as e:
            self._last_error = f"check: {type(e).__name__}: {e}"
            return self.snapshot()

    def _maybe_calibrate_baseline(self, now: float) -> None:
        """基线校准：首个 gen 样本后 baseline_window_s 且样本累计足 → 固定。

        样本不足（开播前重启后长空闲）→ 延迟固定（C-1）：缓冲继续累计，
        活跃样本达 baseline_min_samples 后再固定（时间与样本双条件）。"""
        if self._first_gen_at is None:
            return
        elapsed = now - self._first_gen_at
        n = len(self._baseline_samples)
        if elapsed >= self._baseline_window_s and n >= self._baseline_min_samples:
            arr = sorted(self._baseline_samples)
            p50 = arr[len(arr) // 2]
            if p50 > 0.5:
                self._baseline = p50
                self._baseline_samples = []  # 固定即释放
                print(f"[DegradationDetector] 基线固定: gen p50={p50:.1f}ms"
                      f"（样本 {n}，首样本后 {elapsed/60:.0f}min）")

    # R3 触发源集合（native F-1 定案）：观察窗到期时任一活跃源未解除 →
    # persistent。源与谓词：
    #   gen_p50  触发=p50≥基线×1.5        解除=p50<基线×1.2（既有回落语义）
    #   gen_p95  触发=p95≥基线×3.5 且持续≥window_s（突发免疫：2min 尖峰不触发）
    #            解除=p95<基线×2.0（native F-9；时间衰减通路已删除）
    #   buffer   触发=窗内 depth<6 占比≥0.9  解除=窗内 depth≥7 占比≥0.9
    #   underrun 触发=depth==0 占比>0.3     解除=占比≤0.3
    # gen_p50/gen_p95 中位数与分位数天然稀释短突发；buffer/underrun 占比口径
    # 自带稀释；gen_p95 另加持续时长条件（_p95_hit_since）显式覆盖义务块
    # 「2min 突发尖峰不触发、持续 >10min 才触发」。

    def _source_hits(self, p50, p95, ur, low_ratio) -> dict:
        """各触发源当前命中状态（dict[bool]）。"""
        baseline = self._baseline
        gen_p50_hit = (p50 is not None and baseline is not None
                       and p50 >= baseline * self._gen_ratio)
        # gen_p95：比例命中 且 持续时长达窗（突发免疫）
        p95_ratio_hit = (p95 is not None and baseline is not None
                         and p95 >= baseline * self._p95_ratio)
        now = self._clock()
        if p95_ratio_hit:
            if self._p95_hit_since is None:
                self._p95_hit_since = now
            p95_hit = (now - self._p95_hit_since) >= self._window_s
        else:
            self._p95_hit_since = None
            p95_hit = False
        return {
            'gen_p50': gen_p50_hit,
            'gen_p95': p95_hit,
            'buffer': low_ratio >= self._buffer_trigger_ratio,
            'underrun': ur > self._underrun_ratio,
            # R4'' underrun 增速门（主判据——gen p50/p95 在 +18% 劣化下全盲）
            'underrun_rate': bool(self._underrun_rate_high),
        }

    def _source_released(self, p50, p95, ur, rec_ratio, source: str) -> bool:
        """单源解除谓词（native F-9：恢复=各触发源按源专属谓词解除）。"""
        baseline = self._baseline
        if source == 'buffer':
            return rec_ratio >= self._buffer_recover_ratio
        if source == 'underrun':
            return ur <= self._underrun_ratio
        if source == 'underrun_rate':
            return not self._underrun_rate_high  # 布尔位回落即解除（迟滞内置）
        if source == 'gen_p50':
            return (p50 is not None and baseline is not None
                    and p50 < baseline * 1.2)
        if source == 'gen_p95':
            return (p95 is not None and baseline is not None
                    and p95 < baseline * self._p95_recover_ratio)
        return True  # 未知源视为解除（不卡恢复链）

    def _evaluate(self, now: float) -> None:
        """触发判定与状态推进（基线已固定时）。F-1 升级链扩展版。"""
        p50 = self._window_gen_p50()
        p95 = self._window_gen_p95()
        ur = self._window_underrun_ratio()
        low_ratio = self._window_low_depth_ratio()
        rec_ratio = self._window_recover_depth_ratio()
        hits = self._source_hits(p50, p95, ur, low_ratio)
        # 观测缓存（5s tick 计算一次，snapshot 只读——HTTP 线程零窗口计算）
        self._last_gen_p95 = p95
        self._last_low_ratio = low_ratio

        if self._state == 'normal':
            fired = [s for s, hit in hits.items() if hit]
            self._last_active_sources = []
            if fired:
                self._state = 'degraded'
                self._degraded_at = now
                self._trial_done_at = None
                self._triggered_sources = set(fired)
                self._last_reason = '触发源: ' + ','.join(sorted(fired)) + (
                    f"；gen p50={p50:.1f}ms" if p50 is not None else '')
                print(f"[DegradationDetector] 劣化触发: {self._last_reason}"
                      f"（告警经 /status degrade_state 由主进程转发）")
        elif self._state == 'degraded':
            # 试验观察窗（K2）：维护/试验完成后 observe_s 评估（防抖保留）；
            # F-1 扩展：活跃源=触发源集合中未解除者——任一未解除即升级
            # persistent（旧代码仅 gen/ur 命中才升级，buffer 源触发后观察窗
            # 到期无条件滞留 degraded → 无限循环断链）。
            if (self._trial_done_at is not None
                    and now - self._trial_done_at >= self._observe_s):
                active = [s for s in sorted(self._triggered_sources)
                          if not self._source_released(p50, p95, ur, rec_ratio, s)]
                self._last_active_sources = active
                if not active:
                    self._state = 'normal'
                    self._triggered_sources = set()
                    self._last_reason = '触发源全部解除，回落正常'
                    print(f"[DegradationDetector] 恢复: {self._last_reason}")
                else:
                    self._state = 'persistent'
                    self._last_reason = (
                        f"观察窗到期活跃源未解除: {','.join(active)}")
                    print(f"[DegradationDetector] 持续劣化（升级告警）: "
                          f"{self._last_reason}")
            else:
                self._last_active_sources = [
                    s for s in sorted(self._triggered_sources)
                    if not self._source_released(p50, p95, ur, rec_ratio, s)]
            # 观察窗未到期：维持 degraded（既有防抖语义；源记忆不因 tick 清除）
        elif self._state == 'persistent':
            active = [s for s in sorted(self._triggered_sources)
                      if not self._source_released(p50, p95, ur, rec_ratio, s)]
            self._last_active_sources = active
            if not active:
                self._state = 'normal'
                self._triggered_sources = set()
                self._last_reason = '持续劣化自行回落（源全部解除）'
                print(f"[DegradationDetector] 恢复: {self._last_reason}")
                self._cooldown_until = now + self._cooldown_s

    # ---------- B 层帧边界周期维护（2026-12-10 四层方案，autoplan rec 批准） ----------

    MAINTAIN_MIN_DEPTH = 6  # 深门：normal 态 ≥6 帧=240ms 消费余量（buffer_frames=8 配置下）
    MAINTAIN_GC_BUDGET_MS = 80.0  # gc 计时护栏（C4 定案）：超限本进程停用 gc

    def maybe_maintain(self, depth: int,
                       inference_busy: bool = False) -> Optional[dict]:
        """B 层周期维护（帧边界/分档深度门/在途顺延/空转跳过+漂移信号/预算门
        /gc 分档）。全捕获（E1）。

        门控链（2026-12-12 根修批次定案；Eng F4 门序不变——在途门仍先于执行）：
        - 间隔门：maintain_interval_s（REALFACE_MAINTAIN_INTERVAL_S 注入，默认
          1200=20min；0=禁用）
        - 深度门分档（R1，native F-12 定案）：
          * buffer 0-2（<浅门下限）：永不维护——underrun 进行时不得雪上加霜
          * normal 态：≥6（深门不变）
          * degraded/persistent 态：≥3（浅门=120ms 跑道；≥2 时 80ms 维护必然
            贴 0 制造 underrun）——**死亡螺旋根修**：旧门 ≥6 在 buffer 恒 3-5.5
            的劣化期让维护零执行（12h 实测 21 次）
          * 浅门回退：预算门触发或慢连击达限时浅门不可用（等效回 ≥6）
        - 在途门（Eng F2）：`inference_busy` 时顺延一拍——浅门下仍优先
          （门序不变断言）；顺延单独计数 maintain_defers
        - 空转跳过（normal 态）+ R2 漂移信号：reserved/alloc_retries 未变才
          跳过——追加「gen p50 相对基线漂移 ≥drift_ratio（默认 1.2）视为不
          空转」（防碎片在 expandable 段内、reserved 恒定时被误判空闲）；
          基线未固定期保守维持跳过现状
        - 预算门（R1，native F-7 定案）：浅门执行前检查滚动执行历史——
          最近一次执行 elapsed>80ms 即回退浅门（等效 ≥6），执行 ≤80ms 重开；
          连续 2 次慢维护→本进程停用浅门+观测字段（native F-7：回退期间
          深门维护照常执行，elapsed≤80ms 自然重开，无冻结死区）
        - 执行：帧边界 synchronize+empty_cache（渲染线程内，缓冲续播观众
          无感）；**gc 分档（native F-12）**：浅门运行（degraded/persistent
          且 depth<6）跳过 gc 分支——浅门单次 ≤80ms 贴线可承受，叠加 gc 最坏
          160ms 会抽干 2-3 帧跑道；深门保留 gc 分支（gc 类劣化仍留自愈路）
        - 回灌（C2 接线）：完成后 note_empty_cache_done(ok) 登记观察窗

        Returns:
            维护记录 dict（elapsed_ms/freed_mb/gc_ms/reserved_mb/alloc_retries…）；
            未触发维护返回 None。绝不抛（E1）。
        """
        try:
            if self._maintain_interval_s <= 0:
                return None
            now = self._clock()
            if now - self._last_maintain_at < self._maintain_interval_s:
                return None
            state = self._state
            # R1 深度门分档（native F-12）：0-2 永不维护；normal 深门 ≥6；
            # degraded/persistent 浅门 ≥3（停用/回退时等效 ≥6）
            if state == 'normal':
                min_depth = self.MAINTAIN_MIN_DEPTH
            elif (self._shallow_maintain_disabled
                  or not self._shallow_rearm):
                min_depth = self.MAINTAIN_MIN_DEPTH
            else:
                min_depth = self._shallow_min_depth
            if depth < min_depth:
                # R3' 灰色带闭合（2026-12-12 run2 批次）：normal 态深门拦截
                # 连续 3 次且 buffer ≥5 → 低风险维护路径（empty_cache-only
                # 无 gc ≤80ms 上界；native F6 超界停用）；否则计拦截计数。
                # 作用域 normal 专属（degraded/persistent 已有浅门 ≥3）。
                if (state == 'normal'
                        and not self._maintain_gray_disabled
                        and 5 <= depth < self.MAINTAIN_MIN_DEPTH):
                    self._maintain_gray_skips += 1
                    if self._maintain_gray_skips >= 3:
                        return self._gray_maintain(now)
                    return None
                return None  # 深度门：余量不足时维护会挤占消费跑道
            if inference_busy:
                # 在途门（Eng F2）：推理占用 GPU，维护顺延一拍（间隔不推进，
                # 下个 tick 重试）；浅门下仍优先（门序不变）。
                self._maintain_defers += 1
                return None
            try:
                stats = torch.cuda.memory_stats()
                reserved = int(stats.get('reserved_bytes.all.current', 0))
                retries = int(stats.get('num_alloc_retries', 0))
            except Exception:
                reserved = retries = -1  # 统计不可得 → 不空转跳过（保守执行）
            if (state == 'normal'
                    and reserved >= 0
                    and reserved == self._last_maintain_reserved
                    and retries == self._last_maintain_retries):
                # R2 漂移信号：gen p50 相对基线漂移 ≥drift_ratio 视为不空转
                # （碎片可能在 expandable 段内——reserved 恒定但分配变慢）。
                # 基线未固定期（None）→ drift_active=False → 保守跳过（现状）。
                p50 = self._window_gen_p50()
                drift_active = (p50 is not None and self._baseline is not None
                                and p50 >= self._baseline * self._drift_ratio)
                if not drift_active:
                    self._last_maintain_at = now  # 空转也推进间隔（防每 tick 重试）
                    self._maintain_skips += 1
                    return None
            shallow_run = (state != 'normal'
                           and depth < self.MAINTAIN_MIN_DEPTH)
            t0 = self._clock()
            ok = False
            freed_mb = None
            try:
                before = torch.cuda.memory_reserved()
                torch.cuda.synchronize()
                torch.cuda.empty_cache()
                freed_mb = (before - torch.cuda.memory_reserved()) / (1024 * 1024)
                ok = True
            except Exception as e:
                self._last_error = f"maintain: {type(e).__name__}: {e}"
            elapsed_ms = (self._clock() - t0) * 1000.0
            gc_ms = None
            self._maintain_count += 1
            # gc 分档（native F-12）：浅门运行跳过 gc（80ms+80ms=160ms 最坏
            # >120ms 浅门跑道）；深门保留 gc 分支
            if (not shallow_run and self._maintain_gc_enabled
                    and self._maintain_count % 3 == 0):
                import gc as _gc
                t1 = self._clock()
                _gc.collect()
                gc_ms = (self._clock() - t1) * 1000.0
                if gc_ms > self.MAINTAIN_GC_BUDGET_MS:
                    self._maintain_gc_enabled = False
                    print(f"[DegradationDetector] gc 维护停用（实测 {gc_ms:.0f}ms "
                          f"超预算 {self.MAINTAIN_GC_BUDGET_MS:.0f}ms）——本进程"
                          "后续维护跳过 gc（C4）")
            # R1 预算门记账（native F-7）：≤80ms 重开浅门；>80ms 回退；
            # 连续 2 次慢（非 normal 态）→ 停用浅门
            if elapsed_ms <= self.MAINTAIN_BUDGET_MS:
                self._shallow_rearm = True
                self._shallow_slow_streak = 0
            else:
                self._shallow_rearm = False
                if state != 'normal':
                    self._shallow_slow_streak += 1
                    if (self._shallow_slow_streak
                            >= self.MAINTAIN_SLOW_STREAK_LIMIT
                            and not self._shallow_maintain_disabled):
                        self._shallow_maintain_disabled = True
                        print(f"[DegradationDetector] 浅门维护停用（连续 "
                              f"{self._shallow_slow_streak} 次 elapsed>"
                              f"{self.MAINTAIN_BUDGET_MS:.0f}ms）——本进程后续"
                              "degraded 态维护回退深门 ≥6（观测面 "
                              "maintain_shallow_disabled）")
            self._last_maintain_at = now
            self._last_maintain_reserved = reserved
            self._last_maintain_retries = retries
            rec = {'elapsed_ms': round(elapsed_ms, 1),
                   'freed_mb': round(freed_mb, 1) if freed_mb is not None else None,
                   'gc_ms': round(gc_ms, 1) if gc_ms is not None else None,
                   'ok': ok, 'count': self._maintain_count,
                   'shallow_run': shallow_run,
                   'reserved_mb': (round(reserved / (1024 * 1024), 1)
                                   if reserved >= 0 else None),
                   'alloc_retries': retries if retries >= 0 else None}
            self._last_maintain_record = rec
            print(f"[DegradationDetector] 帧边界维护 #{self._maintain_count}"
                  f"{'（浅门）' if shallow_run else ''}: "
                  f"{elapsed_ms:.1f}ms 释放 {rec['freed_mb']}MB"
                  + (f" gc {gc_ms:.0f}ms" if gc_ms is not None else ""))
            # C2 回灌：维护完成登记观察窗（试验位语义移交）——观察窗驱动
            # degraded→persistent 升级与两级告警，persistent 即未来 C 层数据门
            self.note_empty_cache_done(ok)
            return rec
        except Exception as e:
            self._last_error = f"maybe_maintain: {type(e).__name__}: {e}"
            return None

    def _gray_maintain(self, now: float) -> Optional[dict]:
        """R3' 低风险维护（灰色带：normal 态 buffer 5-6——2026-12-12 run2 批次）。

        empty_cache-only（无 gc——浅门同款 ≤80ms 上界）；完成后 C2 回灌
        （note_empty_cache_done——防维护尖峰被当劣化，native spec 1-2）；
        超界（>80ms）连续 ≥2 次自动停用灰带维护（native F6：防维护自身
        成为劣化源）。全捕获（E1）。"""
        try:
            t0 = self._clock()
            ok = False
            freed_mb = None
            try:
                before = torch.cuda.memory_reserved()
                torch.cuda.synchronize()
                torch.cuda.empty_cache()
                freed_mb = (before - torch.cuda.memory_reserved()) / (1024 * 1024)
                ok = True
            except Exception as e:
                self._last_error = f"gray_maintain: {type(e).__name__}: {e}"
            elapsed_ms = (self._clock() - t0) * 1000.0
            self._last_maintain_at = now  # 间隔推进（复用主间隔门）
            self._maintain_gray_runs += 1
            if elapsed_ms > self.MAINTAIN_BUDGET_MS:
                self._maintain_gray_overrun += 1
                if self._maintain_gray_overrun >= 2:
                    self._maintain_gray_disabled = True
                    print(f"[DegradationDetector] 灰带维护停用（连续 "
                          f"{self._maintain_gray_overrun} 次 elapsed>"
                          f"{self.MAINTAIN_BUDGET_MS:.0f}ms）——防维护自身"
                          "成为劣化源（native F6）")
            else:
                self._maintain_gray_overrun = 0
            rec = {'elapsed_ms': round(elapsed_ms, 1),
                   'freed_mb': round(freed_mb, 1) if freed_mb is not None else None,
                   'gc_ms': None, 'ok': ok, 'count': self._maintain_count,
                   'shallow_run': False, 'gray_run': True,
                   'reserved_mb': None, 'alloc_retries': None}
            self._last_maintain_record = rec
            print(f"[DegradationDetector] 灰带维护 #{self._maintain_gray_runs}: "
                  f"{elapsed_ms:.1f}ms 释放 {rec['freed_mb']}MB")
            self.note_empty_cache_done(ok)  # C2 回灌（spec 1-2）
            self._maintain_gray_skips = 0
            return rec
        except Exception as e:
            self._last_error = f"gray_maintain: {type(e).__name__}: {e}"
            return None

    def note_empty_cache_done(self, ok: bool) -> None:
        """观察窗登记（2026-12-10 C2 接线：由 B 层维护完成调用——试验位语义
        移交为维护登记；观察窗驱动 degraded→persistent 升级与回落）。"""
        try:
            self._trial_done_at = self._clock()
            self._empty_cache_count += 1
            if not ok:
                self._last_reason = '维护执行异常（观察窗继续）'
        except Exception as e:
            self._last_error = f"note_empty_cache: {type(e).__name__}: {e}"

    # ---------- 快照（HTTP 线程读；GIL 原子读+属性多为标量） ----------

    def snapshot(self) -> dict:
        """/status degrade_* 字段快照（additive-only）。"""
        return {
            'degrade_state': self._state,
            'degrade_baseline_ms': (round(self._baseline, 1)
                                    if self._baseline else None),
            'degrade_reason': self._last_reason,
            'degrade_empty_cache_count': self._empty_cache_count,
            'degrade_last_error': self._last_error or None,
            # R3 触发源观测（2026-12-12 根修批次）：活跃源集合+窗口指标缓存
            # （check() 5s tick 计算一次，HTTP 读零窗口计算）
            'degrade_active_sources': list(getattr(self, '_last_active_sources', [])),
            'degrade_triggered_sources': sorted(self._triggered_sources),
            'degrade_gen_p95_ms': (round(self._last_gen_p95, 1)
                                   if getattr(self, '_last_gen_p95', None) else None),
            'degrade_buffer_low_ratio': (round(self._last_low_ratio, 3)
                                         if getattr(self, '_last_low_ratio', None) is not None
                                         else None),
            # R6 pristine 增速观测（native F-6：服务端计算、布尔位转发）
            'pristine_rate_high': self._pristine_rate_high,
            # R4'' underrun 增速观测（主判据——对齐用户感知）
            'underrun_rate_high': self._underrun_rate_high,
            'underrun_rate_per_hour': (round(self._last_underrun_rate, 1)
                                       if self._last_underrun_rate is not None else None),
            'underrun_rate_threshold': self._underrun_rate_threshold,
            'pristine_rate_40min': (round(self._last_pristine_rate, 1)
                                    if self._last_pristine_rate is not None else None),
            'pristine_threshold': self._pristine_threshold,
            # B 层维护观测（2026-12-10 四层方案 D 层面 + 本批 R1 预算门字段）
            'maintain_count': self._maintain_count,
            'maintain_skips': self._maintain_skips,
            'maintain_defers': self._maintain_defers,
            'maintain_gc_enabled': self._maintain_gc_enabled,
            'maintain_last': self._last_maintain_record,
            'maintain_shallow_disabled': self._shallow_maintain_disabled,
            'maintain_shallow_rearm': self._shallow_rearm,
            # R3' 灰色带观测（2026-12-12 run2 批次）
            'maintain_gray_skips': self._maintain_gray_skips,
            'maintain_gray_runs': self._maintain_gray_runs,
            'maintain_gray_overrun': self._maintain_gray_overrun,
            'maintain_gray_disabled': self._maintain_gray_disabled,
        }

    @property
    def state(self) -> str:
        return self._state

    @classmethod
    def from_env(cls) -> "DegradationDetector":
        """主进程拉起链环境变量注入（REALFACE_DEGRADE_*；缺省=批准的默认值）。"""
        det = cls(
            gen_ratio=_env_float('REALFACE_DEGRADE_GEN_RATIO', 1.5),
            underrun_ratio=_env_float('REALFACE_DEGRADE_UNDERRUN_RATIO', 0.3),
            window_s=_env_float('REALFACE_DEGRADE_WINDOW_S', 600.0),
            cooldown_s=_env_float('REALFACE_DEGRADE_COOLDOWN_S', 1800.0),
            # R3 gen p95 触发比例（native L-1/F-10 定案：默认 3.5，构造器钳 ≥2.0）
            p95_ratio=_env_float('REALFACE_DEGRADE_GEN_P95_RATIO', 3.5),
            # R2 空转跳过漂移信号阈值（native P3/F-10 定案：默认 1.2，钳 ≥1.0）
            drift_ratio=_env_float('REALFACE_MAINTAIN_DRIFT_RATIO', 1.2),
        )
        # B 层维护间隔（C3：REALFACE_MAINTAIN_INTERVAL_S，d1' 默认 1200=20min 常开；0=禁用）
        det._maintain_interval_s = max(
            0.0, _env_float('REALFACE_MAINTAIN_INTERVAL_S', 1200.0))
        return det


def _pingpong_frame_idx(pos: int, total: int) -> int:
    """帧级 pingpong 三角波映射——单源 [frame_index.pingpong_frame_idx]。
    保留薄别名（render_loop 内部调用点与既有引用兼容）。"""
    from .frame_index import pingpong_frame_idx as _map
    return _map(pos, total)


class SegmentScheduler:
    """Segment playback sequence state machine (pure; no threads, no clocks).

    Owns the playback ORDER only: which segment plays next when the current
    one finishes. The completion signal and the actual switch stay in
    RenderLoop (single pacing clock principle). All state transitions are
    lock-guarded: advance() runs on the producer thread, sync_to() on API
    threads.
    """

    def __init__(self, sequence: list, mode: str = 'list', loop: str = 'forward'):
        if not sequence:
            raise ValueError("SegmentScheduler requires a non-empty sequence")
        self._lock = threading.Lock()
        self._sequence = list(sequence)
        self.mode = mode  # 'list' | 'auto'
        # 循环方式（2026-10-27 动作编排完善批次）：'forward'=顺序循环（首→尾→首）；
        # 'pingpong'=首尾往返（…2→1→0→1→2…，端点不重复播放）——单段默认画面
        # "pingpong 首尾循环"语义由编排器下发（单元素序列 pingpong 退化为顺序循环）。
        self.loop = loop if loop in ('forward', 'pingpong') else 'forward'
        self._index = 0
        self._dir = 1  # pingpong 游走方向（+1 正放 / -1 回放游标）
        self.paused = False  # True while the current segment is outside the sequence

    @property
    def sequence(self) -> list:
        with self._lock:
            return list(self._sequence)

    @property
    def position(self) -> int:
        """0-based index into the sequence; -1 while paused (segment outside)."""
        with self._lock:
            return -1 if self.paused else self._index

    def advance(self) -> str:
        with self._lock:
            if self.loop == 'pingpong' and len(self._sequence) > 1:
                nxt = self._index + self._dir
                if nxt >= len(self._sequence):
                    nxt, self._dir = len(self._sequence) - 2, -1
                elif nxt < 0:
                    nxt, self._dir = 1, 1
                self._index = nxt
            else:
                self._index = (self._index + 1) % len(self._sequence)
            self.paused = False
            return self._sequence[self._index]

    def sync_to(self, segment: str) -> None:
        """Align the scheduler after a MANUAL switch.

        Segment inside the sequence → continue the loop from there.
        Segment outside → pause the scheduler until the user switches back
        into the sequence (the current playback is NOT interrupted).
        """
        with self._lock:
            if segment in self._sequence:
                self._index = self._sequence.index(segment)
                self.paused = False
            else:
                self.paused = True

    def peek_next(self) -> str:
        """下一段名（不推进游标）——边界提前预热用（2026-12-19 S2）。

        与 advance() 同一套游走规则：pingpong 多段序列按方向折返，其余
        顺序循环。单元素序列返回自身（调用方据此跳过预热）。
        """
        with self._lock:
            n = len(self._sequence)
            if self.loop == 'pingpong' and n > 1:
                nxt = self._index + self._dir
                if nxt >= n:
                    nxt = n - 2
                elif nxt < 0:
                    nxt = 1
            else:
                nxt = (self._index + 1) % n
            nxt = max(0, min(nxt, n - 1))
            return self._sequence[nxt]


class RenderLoop:
    """Main rendering loop that produces frames as fast as GPU allows.

    The loop continuously renders frames and pushes them into a FrameBuffer.
    Output pacing is handled by OutputStreamer, which consumes from the same
    buffer.

    Thread model: Runs in a separate thread, independent of API server and
    the OutputStreamer consumer thread.
    """

    # Seconds to keep holding the last lip coefficient after the audio
    # finishes before returning to idle (closed mouth) mode.
    AUDIO_END_GRACE_S = 1.0

    # 句尾静音填充时长（秒，原版 crop_pad_audio 机制还原）。TTS 切片常在字尾
    # 戛然而止，而 mel 滑窗对末帧向前钳制（重复最后一个语音帧）→ 收口系数停留
    # 在开口形状，句后 hold 窗口原样持有 → 句间/句尾嘴巴保持张开。句尾补静音
    # （≥ mel 滑窗 0.2s 跨度 + 2 帧偏移）让末段帧的 mel 窗完全落在静音内 →
    # 口型自然闭合；填充帧的音频 chunk 为全零，帧锁定播放听感无感。
    AUDIO_TAIL_SILENCE_S = 0.3

    # Lip frames per Audio2Lip chunk (125 = 5s at 25fps). Small enough
    # that one chunk (~100-200ms GPU) never starves the render loop.
    LIP_CHUNK_FRAMES = 125

    # Fixed Audio2Lip input batch size (LIP_CHUNK_FRAMES + 2 halo + 1).
    # MUST match ModelManager.LIP_INFER_BATCH.
    LIP_INFER_BATCH = 128

    # Buffer depth at or above which adaptive face repair is allowed.
    # The buffer depth is the real-time measure of production headroom:
    # repair costs ~9ms/frame of synchronous GPU wait, so it is only
    # affordable when production is comfortably ahead of consumption.
    REPAIR_MIN_BUFFER = 6

    # 门控防抖参数（2026-12-19 卡顿根修 S5）：深度落在 [门限-容差, 门限) 的
    # 浅跌带内时，最多维持 GATE_DIP_MAX_FRAMES 帧继续放行视线/修复。
    GATE_DIP_TOLERANCE = 2
    GATE_DIP_MAX_FRAMES = 12
    # 边界提前预热（2026-12-19 卡顿根修 S2）：当前段剩余帧数不超过该值时，
    # 即对排队切换/调度的下一段发起第 0 批预取——到边界时素材已就绪。
    EARLY_PREFETCH_FRAMES = 150

    def __init__(self, target_fps: int = 25):
        """Initialize RenderLoop.

        Args:
            target_fps: Target output frame rate (default: 25)
        """
        self.target_fps = target_fps
        self.frame_interval = 1.0 / target_fps
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._character_data = None
        # RLock: the scheduler path re-enters (check holds the lock, then
        # calls switch_segment which takes it again on the same thread).
        self._segment_lock = threading.RLock()
        self._frame_index = 0
        self.actual_fps = 0.0

        # Injected components (set by main.py before start())
        self.model_manager = None
        self.frame_buffer = None
        self.output_streamer = None
        self.audio_buffer = None
        self.audio_processor = None
        self.compositor = None
        self.face_repair = None
        self.face_repair_mode: str = 'off'  # 'off' | 'on' | 'adaptive'
        self.gaze_corrector = None
        self.gaze_mode: str = 'off'  # 'off' | 'on' | 'adaptive'
        # 口型推理门控（'on' | 'off'）：off=画外音——跳过 Audio2Lip GPU 推理与
        # 画面口型渲染，音频 chunk 照常帧锁定出声（/lip/params 运行中热切）。
        self.lip_mode: str = 'on'
        self.audio_player = None
        # 2026-11-23 音节内拖音修复：音频预缓冲 FIFO（OutputBuffer.AudioPreBuffer）。
        # 产帧时把 audio_meta 同时入队，OutputStreamer 每 tick 取未来帧垫底，
        # 吸收软件时钟抖动。None=未装配（退化旧行为）。段切换时 flush。
        self.audio_prebuffer = None
        # Optional callback(width, height) fired after a successful segment
        # switch: re-opens the virtual camera at the new segment's native
        # resolution (wired by main.py to UnityCaptureSender.update_resolution).
        self.resolution_change_cb = None

        # self._clock is injectable (FPS/status timing; tests substitute a
        # fake). The video position itself is display-order driven — see
        # _video_idx / _video_base below.
        self._clock = time.perf_counter

        # 2026-11-23 开口跳帧根治：视频位置改为「显示序」驱动——
        #   显示序位置 = _frame_index(累计产出) − _flushed_frames(flush 累计丢弃)
        #              − _video_base(段基线)
        # 显示顺序恒等于产出顺序（FIFO 帧缓冲 + put 满载背压零丢帧），被 flush
        # 丢弃的帧永不显示，故该位置与实际已显示帧数严格一致：每句冷激活的
        # flush/停顿/追赶后，下一帧体态自动接续最后显示帧（零跳变）；产出抖动
        # 也不再造成 wall-clock int 截断的重复/跳位。（替代旧 _video_start_time
        # wall-clock 时钟——任何输出停顿都会造成体态前跳。）
        self._flushed_frames = 0
        self._video_base = 0
        # staged 帧缓冲排空（2026-11-23 显示序时钟）：API/HTTP 线程置位，
        # 渲染线程在下一帧头（idx 计算前）执行 flush + _flushed_frames 记账
        # ——保证不存在「idx 已按 flush 前基线算好、帧却被 flush」或反过来的
        # 竞态，显示序位置与实际显示严格一致。见 _flush_buffer/_do_frame_flush。
        self._pending_frame_flush = False
        # T11（2026-11-30）：flush 是否需重置 displayed。仅音频段切换/打断
        # 激活（_activate_segment 非 cont、immediate 先断后续激活）传 True；
        # 纯画面素材切换（switch_segment）传 False——画面切换不换音频段，
        # 当前段 displayed 必须继续累计，否则客户端等不到 seg_done 超时放行、
        # 下段 flush 丢上段尾音（T5 把 reset 放通用路径曾误伤此场景）。
        self._pending_flush_reset_displayed = False
        # T12（2026-11-30）：flush 是否保留语音帧（meta 'seg'）。画面素材
        # 切换（switch_segment）传 True——不换音频段，当前段 seg 帧须继续
        # 播完，仅清 hold/idle 尾帧（flush_keep_seg），否则丢尾音。音频段
        # 切换/打断激活传 False（默认），走 flush_for_new_audio 全清。
        self._pending_flush_keep_seg = False

        # Segment scheduling (None = legacy single-segment loop)
        self._scheduler: Optional[SegmentScheduler] = None
        # Queued at=segment_end switch (M16): fires at the next loop/segment
        # boundary, BEFORE the scheduler guard — works in legacy mode too.
        # 2026-11-24 pingpong 批次：pending 元组携带 loop_mode（边界续接段
        # 的循环模式随切换意图一起排队，触发时透传切换事务）。
        self._pending_switch: Optional[tuple] = None
        # 当前段循环模式（2026-11-24 pingpong 批次）：'loop'=锯齿折返
        # （pos % total，尾帧跳回首帧=用户实测「A-B 循环」硬切）；'pingpong'=
        # 三角波正放↔倒放往返（首尾边界零跳变）。随每次切换事务重置。
        self._seg_loop_mode: str = 'loop'
        # 门控防抖（2026-12-19 卡顿根修 S5）：修复门(6)/视线门(4)原先按瞬时
        # 深度判定——一次浅跌（素材加载、句首 flush 后重建）就让视线修正/
        # 面部修复整段消失。改为：深度落在 [门限-容差, 门限) 的浅跌带内时
        # 最多维持 GATE_DIP_MAX_FRAMES 帧放行；深度跌出浅跌带（如 flush 后
        # 从 0 重建）仍按原语义关门。REALFACE_GATE_HYSTERESIS=0 回退瞬时判定。
        self._gate_hysteresis = (str(os.environ.get(
            'REALFACE_GATE_HYSTERESIS', '1')).strip() not in ('0', 'false', 'False'))
        self._dip_repair_frames = 0   # 连续处于修复门浅跌带的帧数
        self._dip_gaze_frames = 0    # 连续处于视线门浅跌带的帧数
        # 切换/等待观测（S6）：冷切换累计、最近一个状态窗的素材等待毫秒
        self._cold_switches = 0
        self._last_wait_ms = 0.0
        # 边界提前预热的节流时间戳（S2，每秒最多判定一次）
        self._early_prefetch_at = 0.0
        # Frame-boundary gaze param application slot (M2): API threads write,
        # the render thread applies at frame head — no cross-stream races
        # with CUDA graph replay.
        self._pending_gaze_params: Optional[dict] = None

        # Frame-error circuit breaker (producer-thread protection)
        self._frame_errors = 0
        self.last_error: str = ""

        # Audio-driven lip state — FRAME-LOCKED SYNC: the CONSUMER paces
        # audio. Each produced frame consumes the next lip coefficient and
        # carries its 640-sample audio chunk (16kHz / 25fps); the
        # OutputStreamer pushes the chunk to the player exactly when the
        # frame is DISPLAYED. Audio position ≡ displayed-frame position ≡
        # lip position by construction (lead = DAC latency ≤ ~40ms); when
        # inference is behind, NO chunk is allocated and the audio waits —
        # lips can never lag the audio.
        self._lip_coeffs: Optional[torch.Tensor] = None
        self._audio_chunks: Optional[list] = None   # per-frame 640-sample PCM
        self._total_lip_frames: int = 0
        self._lip_filled: int = 0
        # 流式激活世代号（2026-11-27 方案一）：_activate_segment 每次激活递增
        # （持 _audio_lock），后台续推线程据此检测新激活并自我作废。
        self._stream_gen: int = 0
        self._last_rendered_lip_idx: int = -1
        self._audio_arm_start: bool = False   # first advancing frame → audio_start
        self._audio_hold_frames: int = int(self.AUDIO_END_GRACE_S * target_fps)
        self._audio_lock = threading.Lock()

        # Serializes full-audio pushes (each push resets the player).
        self._push_lock = threading.Lock()
        # 推送纪元 + 推理串行化（2026-12-10 本批 T3b，autoplan rec 批准）：
        # - _push_epoch 仅在 process_full_audio 首次取 _push_lock 时递增（重取
        #   不递增；_maybe_activate_pending/_activate_segment 一律不递增——
        #   渲染线程激活绝不触发作废）。释锁窗口内纪元不匹配 → 改存 pending
        #   （无损）/immediate 丢弃（声明式替换），gzab 计数可观测。
        # - _infer_lock 串行化 push 侧推理全路径（Eng F1 前置条件）：释锁后
        #   两个整段推理永不真并发；渲染线程绝不取它（冻结消除语义不变）。
        # - _push_inference_busy 推理在途标志（T2 维护顺延数据源；Eng F2
        #   生命周期=释锁前置 True、try/finally 同段恒清 False）。
        self._push_epoch: int = 0
        self._infer_lock = threading.Lock()
        self._push_inference_busy: bool = False
        self._abandoned_pushes: int = 0

        # Idle lip coefficient cache
        self._idle_lip_cache: Optional[torch.Tensor] = None
        self._idle_lip_cache_valid: bool = False

        # P3 静音填充（2026-11-21 用户实测批次）：最近产出的闭口 idle 帧
        # 缓存（合成整帧引用，零拷贝）——供 OutputStreamer 在 preroll 等待/
        # underrun 期间喂 sink，避免冻结在上一句开口尾帧。
        self._runtime_started_at = time.perf_counter()
        # 劣化检测器（2026-12-09 批次 T1；参数经主进程拉起链 REALFACE_DEGRADE_*
        # 环境变量注入，缺省=批准默认）。全捕获——检测器任何异常不影响渲染。
        self.degrade_detector: Optional[DegradationDetector] = None
        try:
            self.degrade_detector = DegradationDetector.from_env()
        except Exception as e:
            print(f"[DegradationDetector] 初始化失败（禁用降级）: {e}")
            self.degrade_detector = None
        # R5 GPU 物理观测（2026-12-12 根修批次，native F-4/F-5 定案）：独立
        # daemon 线程+≥30s 缓存节流+timeout 2s+fail-open——FPS 行只读缓存值，
        # 绝不在渲染线程同步 spawn。轮询失败不影响渲染（线程内全捕获）。
        self.gpu_telemetry: Optional[GpuTelemetry] = None
        try:
            self.gpu_telemetry = GpuTelemetry()
            self.gpu_telemetry.start()
        except Exception as e:
            print(f"[GpuTelemetry] 初始化失败（观测降级）: {e}")
            self.gpu_telemetry = None
        self._last_idle_frame: Optional[np.ndarray] = None
        # R1' 渲染线程去磁盘化状态（2026-12-12 run2 批次）：
        # _last_rendered_frame=句中重发像素源（产线自持，spec 3-1' 定案——
        # 与显示侧 _last_sent、闭口 _last_idle_frame 职责正交）
        self._last_rendered_frame: Optional[np.ndarray] = None
        self._miss_lock = threading.Lock()
        self._frame_miss_resends = 0        # 独立累计（underruns 口径不变）
        self._frame_miss_consecutive = 0
        # 慢帧栈采样器（2026-12-15 随机卡顿定位，REALFACE_SLOW_STACK 默认开）
        self._frame_start = 0.0
        self._frame_seq = 0
        self._slow_dumped_seq = 0
        self._slow_sampler_on = (os.environ.get('REALFACE_SLOW_STACK', '1') == '1')    # 连续 miss（≥8 纯兜底饱和——native F2）
        # 渲染心跳看门狗（2026-12-14 实播五连败根修批 T1）：产帧循环计数+
        # 独立检测线程。渲染线程挂死于 C 扩展（CUDA graph replay/ORT）时
        # Python 层无异常无日志、进程内检测全盲（采样/统计同死）——唯一
        # 幸存的检测层。os._exit 自杀 → L3 守护重发（零观感）→ 前端重拉。
        self._produced_cycles = 0           # 产帧循环计数（含 miss 帧，活着必增）
        self._watchdog_thread = None
        # 音频预缓冲满载丢弃计数（2026-12-14 挂死根修——put timeout 护栏的
        # 观测面；持续增长=显示侧 topup 消费停滞，需查 player 积压链）
        self._audio_prebuf_drops = 0
        # 帧缓冲满载丢弃计数（同款护栏观测面——frame_buffer.put timeout）
        self._frame_put_drops = 0
        # GPU 渲染互斥（2026-12-14 引入 → 2026-12-16 5h 实拍终审退役）：
        # 引入依据「四案挂死全在语音激活+双线程 GPU 并发期」——已被案 5
        # 全线程栈证伪（真凶=音频预缓冲死锁，8ff06379 三层护栏根治）。
        # 退役依据：锁的实测代价=推线持锁窗口排队 → 渲染帧时 p95 尾部
        # 18→41.7ms → 25fps 节拍 buffer 持续漏损（underrun 240→840/h
        # 加速）→ 声音撕裂（player 断粮）/画面卡顿（重发）/眼神修正失效
        # （gzoff 门恒拒）三症状同根。默认 no-op；=1 可重启互斥。
        # 2026-12-16 5h 实拍终审：默认退役（1→0）。
        # 2026-12-16 傍晚终审二次反转（本案 18:26 挂死栈定案）：锁退役后
        # 渲染线程挂死复发——全线程栈顶=**face_repair run_with_iobinding
        # （ORT CUDA 推理内部 C 层永不返回）**，与推线 infer_lip（torch）
        # 并发竞态=G4 精化实锤（独立于已根治的音频死锁——两个挂死形态
        # 并存；锁在位期 12H 场零挂死佐证）。粒度精化：**锁只保 repair
        # （ORT）段与推线段**（gen/gaze 是 torch↔torch 并发无挂死实证，
        # 摘锁恢复帧时余量）；渲染线程取锁带 0.06s 超时——超时跳过 repair
        # 降级直出（该帧无修复，画质轻微损失），产线永不因锁停摆。
        # REALFACE_GPU_SERIALIZE=0 仍可完全退役（ORT 并发挂死回归时启用）。
        if os.environ.get('REALFACE_GPU_SERIALIZE', '0') == '1':
            self._gpu_render_lock = threading.Lock()
        else:
            import contextlib as _ctx
            self._gpu_render_lock = _ctx.nullcontext()  # 退役默认：no-op 上下文
        # repair（ORT）专用串行锁：与推线 infer_lip 互斥（G4 精化——挂死
        # 点=run_with_iobinding 与 torch 并发）；渲染线程 acquire 带 0.06s
        # 超时，超时跳过 repair 降级直出（_repair_lock_skips 观测）。
        # REALFACE_REPAIR_SERIALIZE=0 退役（默认启用）。
        self._repair_lock_skips = 0
        if os.environ.get('REALFACE_REPAIR_SERIALIZE', '1') == '1':
            self._ort_lock = threading.Lock()
        else:
            self._ort_lock = _NullLock()
        # R6' 最小降帧机制（native F1 升格，2026-12-12 run2 批次）：低 buffer
        # 降视觉产帧档位——贴线零余量下「平滑降质」而非「卡顿」。迟滞（native
        # F7）：进入 <4 持续 ≥2s、恢复 ≥6 持续 ≥5s（防 4-5 震荡高频翻转）。
        # 音频节拍不变：跳过帧仍推 DAC 静音保活块（与 hold 帧同构）。
        self._frame_drop_active = False     # 降帧档位激活标志
        self._frame_drop_since = None       # 进入条件起始时刻（迟滞计时）
        self._frame_recover_since = None    # 恢复条件起始时刻

        # 句段音频完成度计数（2026-11-21 音频结尾撕裂修复）：push_full 受理时
        # 归零基线，chunk 帧产出时递增 produced，OutputStreamer 显示 chunk 帧
        # 时递增 displayed（经 stats 汇入 /status）。客户端 wait_flight 以
        # produced>=total 且 displayed>=produced 精确判定上一句播放完毕——
        # 替代「buffer 深度≤阈值」启发式（生产滞后时深度骤降会提前放行 →
        # flush 遗弃未产出句尾 → 音频结尾撕裂/尾字丢失）。
        self._seg_chunk_total = 0
        self._seg_chunk_produced = 0
        # pending 自动衔接（2026-11-23 段间空档/拖音修复）：客户端在上段有效
        # 语音生成完（produced>=total）即提前 push 下段，服务端在此预推理下段
        # （与上段显示并行，HTTP 线程），渲染线程在上段 displayed>=total 的
        # 同一帧激活下段——省掉客户端轮询检测 + HTTP 往返 ~100ms，段间 gap
        # 从 ~120ms 压到首帧延迟 ~20ms。激活严格等上段 displayed>=total（不
        # 丢尾）。_seg_id 每激活一段递增，客户端据此串行（等期望 seg_id 完成
        # 才推下一段，避免覆盖 pending）。
        self._seg_id = 0
        # 消费时快照（2026-12-11 seg_id 归属记账）：_next_lip_frame 在
        # _audio_lock 内分配 chunk 时捕获 (seg_id, total)，_process_frame 用它
        # 打 meta 标 + 判 is_voice——激活（换段）落在「消费」与「产出」之间时，
        # 该帧仍按所属旧段记账（不计入新段 produced/displayed），消除
        # produced 虚高/displayed 缺口的跨线程竞态（失败方向=延迟而非丢尾）。
        self._cur_lip_seg_id: Optional[int] = None
        self._cur_lip_seg_total = 0
        self._next_ready = False
        self._next_lip_coeffs: Optional[torch.Tensor] = None
        self._next_audio_chunks: Optional[list] = None
        self._next_total = 0
        self._next_tail_frames = 0
        self._next_pcm_duration = 0.0

        # 视线修正宽限（2026-11-21 视线异常修复，批次五深化为「宽限至深度
        # 重建」）：flush 清空/抽低帧缓冲后，深度低于自适应阈值期间 generate
        # 门控拒绝生成（ori 模式只贴原帧未修正眼）。原固定 6 帧宽限不够——
        # 阈值 1 的中流 re-arm 下深度以每帧 ~0.2-0.3 净速爬升，约 1s 后才
        # 过阈，期间每帧都退回未修正眼（用户实测：段首视线回退仍存在）。
        # 改为 armed 标志：深度 ≥ REPAIR_MIN_BUFFER 或帧数兜底（150 帧
        # ≈6s，防生产端长期欠速时长开）后回归深度门控（GPU 余量保护不丢）。
        self._gaze_grace = 0
        self._gaze_grace_max = 0
        # 视线门阈值分离（2026-12-10 本批 T3a，autoplan rec 批准）：adaptive
        # 门（grace 清除后的放行线）用 _gaze_min_buffer（REALFACE_GAZE_MIN_BUFFER
        # 注入，默认 4，对齐 from_env 的 REALFACE_MAINTAIN_INTERVAL_S 先例）；
        # grace 清除条件维持 REPAIR_MIN_BUFFER=6 不动（grace 保到 6、门放 4，
        # 暴露区从 <6 收缩到 <4）。数学依据：深度 4-5 时生产 ≈ gen 11.6 +
        # gaze 10.6（S1 实测 p50；下方 _gaze_allowed docstring「~2-3ms」已
        # 过时修正）+ comp 0.6 ≈ 22.8ms < 40ms 消费间隔（自持不下坠）。
        self._gaze_min_buffer: float = max(1.0, _env_float('REALFACE_GAZE_MIN_BUFFER', 4.0))
        # gzoff 计数（T3c）：adaptive 门拒绝帧累计（gaze_mode=='off' 帧不计
        # ——恒 False 会污染「增速趋零」观测信号）；FPS 行 gzoff:N 出口。
        self._gaze_gate_offs: int = 0

        self._debug_audio_chunks = 0

        # Frame timing histogram (last N samples)
        self._timing_window = 240
        self._timings = {
            'gen': [],
            'wait': [],
            'gaze': [],
            'comp': [],
            'repair': [],
            'put': [],
            'total': [],
            # 2026-12-16 尾部盲区计时段（d2h/blend/ccomp——P0 回归修复：
            # 694009de 只加了赋值端未登记 dict key→_record_timings 每帧
            # KeyError→渲染主循环 frame error 熔断边缘——本行登记+下方
            # setdefault 双保险，动态 key 永不炸）
            'd2h': [],
            'blend': [],
            'ccomp': [],
            # 2026-12-25 exit=52 根修（gaze=off 启动崩溃）：gpre 仅在 ori 眼源
            # 分支写入（gaze_corrector=None 时恒不写）——与上方同约定预登记，
            # 读取端 _timing_summary 同步改 .get 容错（双保险）
            'gpre': [],
        }
        self._timing_lock = threading.Lock()

    def set_character_data(self, character_data):
        """Set or replace the character data pack."""
        with self._segment_lock:
            self._character_data = character_data
            # 显示序时钟：新 pack 从位置 0 开始（等效旧 wall-clock 重锚）。
            self._video_base = self._frame_index - self._flushed_frames

    def get_current_pack(self):
        """Get the current character data pack (thread-safe)."""
        with self._segment_lock:
            return self._character_data

    def switch_segment(self, segment: str, source: str = 'manual',
                       seamless: bool = False,
                       prefetched=None, loop_mode: str = 'loop') -> bool:
        """Switch to a different segment within the current character.

        Args:
            segment: Target segment name.
            source: 'manual' (API/CLI) aligns the scheduler to the new
                    segment; 'pending' (queued segment_end, same sync rule)
                    and 'scheduler' (auto-advance) / 'startup' (schedule
                    installation) manage the scheduler index themselves.
            seamless: True for boundary continuations (M8): buffered tail
                    frames of the old segment ARE the legitimate continuation,
                    so nothing is flushed and preroll is NOT re-armed — output
                    keeps ticking through the switch. False (immediate) keeps
                    the E2 hard cut: flush + preroll re-arm, ≤~0.3s gap.
            prefetched: Optional ready PrefetchLoader result — published into
                    the preloader's slot 0 so the new segment serves frames
                    from cache with no cold-start disk-fallback window (M15).
            loop_mode: 段循环模式（2026-11-24 pingpong 批次）：'loop'=锯齿
                    折返（默认，尾帧跳回首帧）；'pingpong'=三角波正放↔倒放
                    无缝往返（编排主线 hold 场景：唱歌/文案循环期画面零跳变，
                    口型由音频帧锁定单独驱动不受倒放影响）。随切换事务重置。

        Returns:
            Snapshot dict {'segment', 'frame_count', 'resolution'} built
            inside the switch transaction (E3), or None if the pack refused.
        """
        with self._segment_lock:
            if self._character_data is None:
                raise ValueError("No character data loaded")
            # L3: any switch supersedes a queued segment_end switch.
            self._pending_switch = None
            # 2026-11-24 pingpong 批次：循环模式随切换事务生效（非法值保守
            # 退默认锯齿循环，编排/服务层已校验——此为最后防线）。
            self._seg_loop_mode = loop_mode if loop_mode in (
                'loop', 'pingpong') else 'loop'
            if prefetched is not None:
                # M15 seamless path: publish the prefetched batch 0 (kwarg
                # omitted otherwise — keeps the pack's base contract and
                # every existing caller/double unchanged).
                ok = self._character_data.switch_segment(segment,
                                                         prefetched=prefetched)
            else:
                # 冷切换观测（S6）：无预热批，第 0 批需现场加载
                self._cold_switches = getattr(self, '_cold_switches', 0) + 1
                ok = self._character_data.switch_segment(segment)
            if ok:
                # E3/E4: response snapshot built INSIDE the switch transaction
                # (_segment_lock) — concurrent switches cannot cross-wire
                # another caller's response.
                snapshot = {
                    'segment': segment,
                    'frame_count': self._character_data.total_frames,
                    'resolution': list(self._character_data.resolution),
                }
                # 显示序时钟：新段从位置 0 开始（等效旧 wall-clock 重锚）。
                self._video_base = self._frame_index - self._flushed_frames
                # (Old S7 re-mark removed with the wall-clock sync: the
                # audio-start arm flag survives flushes by design — the
                # first advancing lip frame after a push carries the reset
                # marker regardless of intervening switches.)
                if seamless:
                    # M8 boundary continuation: keep the buffer and the output
                    # clock; buffered old-segment tail frames play out, then
                    # new-segment frames follow. No freeze, no jump.
                    pass
                else:
                    # E2: drop ALL buffered tail frames of the old segment and
                    # re-arm a controlled preroll (flush(5)+reset_preroll(4) was
                    # a no-op — depth 5 >= threshold 4 passed instantly).
                    # 2026-11-23 显示序时钟：flush 改为帧头 staged 执行（见
                    # _pending_frame_flush）——与 _flushed_frames 记账原子地
                    # 发生在渲染线程两帧之间，消除 in-flight 帧 idx 竞态。
                    # T12：画面切换不换音频段，keep_seg=True 保留当前段语音
                    # 帧继续播（仅清 idle 尾帧），避免丢尾音（病症②）。
                    self._flush_buffer(keep_seg=True)
                    if self.output_streamer is not None:
                        self.output_streamer.reset_preroll()
                    # 段首视线修正宽限（深度重建前放行，见 _gaze_allowed 注释）
                    self._arm_gaze_grace()
                if self.gaze_corrector is not None:
                    self.gaze_corrector.reset()
                # Native-resolution passthrough: the consumer side is paused
                # (immediate) or at a natural boundary (seamless), so the
                # camera can be re-opened at the new segment's size.
                if self.resolution_change_cb is not None and                         getattr(self, 'canvas_compositor', None) is None:
                    # 统一画布政策（R-ceo9）：合成层在场时出帧恒画布尺寸，
                    # 逐段分辨率重建退役（摄像头重建仅会话启动——消灭实播抖动源）
                    try:
                        h, w = self._character_data.resolution
                        self.resolution_change_cb(w, h)
                    except Exception as e:
                        print(f"[Scheduler] 摄像头分辨率切换失败: {e}")
                if self._scheduler is not None and source in ('manual', 'pending'):
                    self._scheduler.sync_to(segment)
                print(f"[Scheduler] segment -> '{segment}' (source: {source})")
                return snapshot
            return None

    def set_segment_sequence(self, sequence: list, mode: str = 'list',
                             align: bool = True, loop: str = 'forward') -> None:
        """Install/replace a segment playback schedule (list/auto mode).

        Scheduler replacement happens ENTIRELY under _segment_lock (M10/E6:
        an unlocked swap let advance() land on the new scheduler and skip
        its first segment). `align=False` (runtime replaces, M10) installs
        the order only — the current segment keeps playing and the new order
        takes effect at the next boundary; `align=True` (startup semantics)
        additionally switches to sequence[0] when it differs.

        Any queued segment_end switch is cleared (M3): a replaced schedule
        supersedes pending intent.
        """
        with self._segment_lock:
            self._scheduler = SegmentScheduler(sequence, mode=mode, loop=loop)
            self._pending_switch = None
            cd = self._character_data
            if align and cd is not None and sequence[0] != cd.current_segment:
                self.switch_segment(sequence[0], source='startup')
            # R7' 预热补全（2026-12-14 卡顿根修）：schedule 安装后自动异步
            # 预取首段 batch 0——startup/restore 切换原无预热源（实拍 fmis
            # 每次 restore +11=0.4s 定格）；首次仍可能冷启动（异步竞速），
            # 同段重复 restore 起即零冷启动窗口。
            try:
                if cd is not None:
                    cd.prefetch_segment(sequence[0])
            except Exception:
                pass  # 预热尽力而为（M15——就绪与否边界时再取）

    # ------------------------------------------------------------------
    # Queued segment_end switch (M16)
    # ------------------------------------------------------------------

    def queue_segment_switch(self, segment: str,
                             loop_mode: str = 'loop') -> None:
        """Queue a switch that fires at the next segment boundary.

        The caller MUST validate the segment name at request time (M16) —
        this queue stores intent only. Last-write-wins; any immediate
        switch clears it. loop_mode（2026-11-24 pingpong 批次）随切换意图
        一起排队，边界触发时透传切换事务（元素序向后兼容裸段名存量）。
        """
        self._pending_switch = (segment, loop_mode)

    def clear_pending_switch(self) -> None:
        self._pending_switch = None

    @property
    def pending_switch(self) -> Optional[str]:
        """Queued segment name（元组存量兼容读取；pingpong 批次改为元组）"""
        pending = self._pending_switch
        if isinstance(pending, tuple):
            return pending[0]
        return pending

    # ------------------------------------------------------------------
    # Frame-boundary gaze param application (M2)
    # ------------------------------------------------------------------

    def queue_gaze_params(self, convergence: Optional[float] = None,
                          smooth_alpha: Optional[float] = None,
                          mode: Optional[str] = None,
                          eye_source: Optional[str] = None) -> None:
        """Stage gaze param changes; the render thread applies them at the
        next frame head (no cross-stream copy_/replay races). Values must be
        validated by the caller BEFORE queueing."""
        params = {}
        if convergence is not None:
            params['convergence'] = convergence
        if smooth_alpha is not None:
            params['smooth_alpha'] = smooth_alpha
        if mode is not None:
            params['mode'] = mode
        if eye_source is not None:
            params['eye_source'] = eye_source
        if params:
            self._pending_gaze_params = params

    def _apply_pending_params(self) -> None:
        """Apply staged gaze params at frame head (render thread only)."""
        pending = self._pending_gaze_params
        if not pending:
            return
        self._pending_gaze_params = None
        mode = pending.get('mode')
        if mode is not None and mode != self.gaze_mode:
            self.gaze_mode = mode
            # on→off must restore native eyes (mask loses eye regions);
            # off→on re-enables them. Mask epoch invalidation (M18) covers
            # the already-loaded batches.
            if self._character_data is not None:
                self._character_data.set_eyes_enabled(mode != 'off')
        gc = self.gaze_corrector
        if gc is not None:
            if 'convergence' in pending:
                gc.set_convergence(pending['convergence'])
            if 'smooth_alpha' in pending:
                gc.smooth_alpha = pending['smooth_alpha']
            if 'eye_source' in pending:
                gc.set_eye_source(pending['eye_source'])

    def start(self):
        """Start the rendering loop in a separate thread."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        # 渲染心跳看门狗（2026-12-14 T1）——独立于渲染线程；渲染线程挂死时
        # 唯一能触发自动恢复的层（L3 架构「推理进程可崩溃重启零观感」的
        # 检测闭环：守护重发+前端死亡重拉缺的前置信号由本线程提供）。
        self._watchdog_thread = threading.Thread(
            target=self._render_watchdog_loop, daemon=True,
            name="render-watchdog")
        self._watchdog_thread.start()
        # 慢帧栈采样（与 watchdog 独立，阈值低得多：随机卡顿单帧 >50ms）
        if self._slow_sampler_on:
            self._slow_thread = threading.Thread(
                target=self._slow_frame_sampler_loop, daemon=True,
                name="render-slowstack")
            self._slow_thread.start()

    def _slow_frame_sampler_loop(self):
        """每 10ms 检查渲染线程当前帧是否已持续 >50ms；是则抓它"正在阻塞"
        的栈（限每 2s 一条）。这是随机卡顿根因的直接证据——栈顶即阻塞点。"""
        import traceback as _tb
        threshold = 0.050
        last_dump = 0.0
        while getattr(self, "_running", False):
            time.sleep(0.010)
            try:
                t0 = self._frame_start
                seq = self._frame_seq
                if t0 <= 0 or seq == self._slow_dumped_seq:
                    continue
                elapsed = time.perf_counter() - t0
                now = time.perf_counter()
                if elapsed < threshold or now - last_dump < 2.0:
                    continue
                # 抓渲染线程（本循环非渲染线程）当前栈
                rid = getattr(self._thread, "ident", None)
                frames = sys._current_frames()
                f = frames.get(rid)
                if f is None:
                    continue
                last_dump = now
                self._slow_dumped_seq = seq
                stack = "".join(_tb.format_stack(f, limit=10))
                print(f"\n[SlowFrame] 单帧已 {elapsed*1000:.0f}ms（seq={seq}）"
                      f"渲染线程正在：\n{stack}", flush=True)
            except Exception:
                pass

    def stop(self):
        """Stop the rendering loop.

        Closing the frame buffer first wakes any threads blocked on put/get,
        so the producer and consumer can shut down cleanly.
        """
        self._running = False
        if self.frame_buffer is not None:
            try:
                self.frame_buffer.close()
            except Exception as e:
                print(f"[RenderLoop] Error closing frame buffer: {e}")
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._watchdog_thread is not None:
            # _running=False 后 watchdog 循环 ≤5s 自行退出；短 join 不阻塞停机
            self._watchdog_thread.join(timeout=6.0)
            self._watchdog_thread = None

    # ------------------------------------------------------------------
    # 渲染心跳看门狗（2026-12-14 实播五连败根修批 T1）
    # ------------------------------------------------------------------

    RENDER_WATCHDOG_INTERVAL_S = 5.0
    RENDER_WATCHDOG_GRACE_S = 30.0    # 启动豁免（模型加载后首帧延迟）
    RENDER_WATCHDOG_STALL_CHECKS = 2  # 连续 2 次采样无增量（≥10s）判定挂死
    RENDER_WATCHDOG_EXIT_CODE = 52    # 自杀退出码（前端死亡重拉辨识面）

    def _render_watchdog_loop(self):
        """渲染线程活性看门狗（独立线程——渲染线程死时唯一幸存的检测层）。

        根因（2026-12-14 双案实锤）：渲染线程无声挂死于 C 扩展内部（CUDA
        graph replay / ORT repair——Python 层全部锁/队列/等待路径均有时限，
        排除法穷尽；torch CUDA 调用无超时面）。挂死后链式后果：FPS 停 →
        buffer 耗尽 → 显示线程 underrun 风暴（画面定格）→ 进程内全部检测
        （采样/统计/R4'' 增速门）挂在渲染线程上同死 = 服务端检测全盲
        （degrade 恒 normal，persistent 永不触发）。

        本线程独立读 _produced_cycles（产帧循环计数——含 miss 帧，只要
        线程活着必增；正常 25fps 下每 5s 采样增量 ≥100）。连续 2 次无增量
        → 判定挂死 → os._exit 自杀（立即终止，不再触碰已挂死的 CUDA 状态
        ——清理路径同样会挂）。恢复链：camera_daemon 心跳超时 5s 转重发
        （OBS 零观感）→ webui 死亡重拉（T2，~30s 就绪）。

        kill switch：REALFACE_RENDER_WATCHDOG=0 禁用。"""
        try:
            if os.environ.get('REALFACE_RENDER_WATCHDOG', '1') != '1':
                return
            grace_until = time.perf_counter() + self.RENDER_WATCHDOG_GRACE_S
            last_cycles = None
            stall = 0
            # T3（2026-12-15 审查批）：显示线程活性同窗采样——渲染活着但
            # output_frames 冻结 = OutputStreamer 线程卡死/消亡（其致命错误
            # 仅 print 后线程退出，原恢复链=underrun 增速门分钟级）。同
            # STALL_CHECKS 判定自杀（L3 重发+死亡重拉兜底，秒级）。paused
            # （F-A/uc2b 任意点暂停）为合法冻结面，豁免。
            last_out_frames = None
            display_stall = 0
            while self._running:
                time.sleep(self.RENDER_WATCHDOG_INTERVAL_S)
                if not self._running:
                    break
                if time.perf_counter() < grace_until:
                    last_cycles = self._produced_cycles
                    continue
                cur = self._produced_cycles
                if last_cycles is None:
                    last_cycles = cur
                    continue
                render_alive = cur > last_cycles
                if render_alive:
                    stall = 0
                else:
                    stall += 1
                    if stall >= self.RENDER_WATCHDOG_STALL_CHECKS:
                        self._watchdog_kill(cur, reason='render')
                        return  # os._exit 不返回；此行仅防御
                last_cycles = cur
                # 显示线程心跳采样（仅渲染活着时有意义——渲染死由上一分支处理）
                streamer = getattr(self, 'output_streamer', None)
                if streamer is not None and render_alive:
                    try:
                        out_frames = int(streamer.output_frames)
                        paused = bool(streamer.is_paused)
                    except Exception:
                        out_frames, paused = None, True  # 采样失败保守豁免
                    if out_frames is not None and not paused:
                        if last_out_frames is None:
                            last_out_frames = out_frames
                        elif out_frames > last_out_frames:
                            display_stall = 0
                            last_out_frames = out_frames
                        else:
                            display_stall += 1
                            last_out_frames = out_frames
                            if display_stall >= self.RENDER_WATCHDOG_STALL_CHECKS:
                                self._watchdog_kill(cur, reason='display')
                                return
        except Exception:
            pass  # 看门狗自守（E1）：任何异常不影响主链

    def _watchdog_kill(self, cycles: int, reason: str = 'render') -> None:
        """判定挂死后的自杀自救。os._exit 立即终止（不做任何清理——清理
        路径同样会触碰挂死的 CUDA 状态）。reason：'render'=渲染线程挂死；
        'display'=显示线程冻结而渲染活着（T3 2026-12-15 审查批——看门狗
        同窗采样 output_frames 增量）。

        诊断面（2026-12-14 三轮实拍迭代）：faulthandler 栈两轮未落盘
        （stderr 不进收集面/stdout 路径存疑）——改用 Python 层
        sys._current_frames() 抓全线程栈（print+flush 强制落盘——渲染线程
        挂死时其 Python 栈顶帧=C 扩展调用点，直接定案 gen/gaze/repair）；
        faulthandler 双路保留（异常不再吞——打印进日志）。"""
        import sys
        import traceback as _tb
        try:
            depth = (self.frame_buffer.depth
                     if self.frame_buffer is not None else -1)
        except Exception:
            depth = -1
        try:
            und = (int(self.output_streamer.underruns)
                   if self.output_streamer is not None else -1)
        except Exception:
            und = -1
        print(f"\n[RenderLoop] WATCHDOG({reason}): 产帧计数 {cycles} 判定挂死——"
              f"{'渲染线程挂死于 C 扩展（CUDA/ORT）调用' if reason == 'render' else '显示线程冻结（渲染活着，T3 同窗采样）'}"
              f"，进程自杀自救"
              f"（os._exit {self.RENDER_WATCHDOG_EXIT_CODE}）"
              f"\n  快照: depth={depth} underruns={und} "
              f"fmis={self._frame_miss_resends}/"
              f"{self._frame_miss_consecutive} "
              f"last_error={self.last_error} "
              f"runtime_s={self.runtime_s:.0f}"
              f"\n  恢复链: camera_daemon 心跳超时重发（观众零观感）→ "
              f"webui 死亡重拉（~30s 就绪）")
        try:
            sys.stdout.flush()
        except Exception:
            pass
        # Python 层全线程栈（挂死点定位主证据——逐段 flush 保证落盘）
        try:
            frames = sys._current_frames()
            import threading as _th
            for t in _th.enumerate():
                f = frames.get(getattr(t, 'ident', None))
                if f is None:
                    continue
                print(f"\n=== 线程 {t.name} (ident={t.ident}) 栈 ===")
                sys.stdout.flush()
                _tb.print_stack(f, limit=40)
                sys.stdout.flush()
        except Exception as e:
            print(f"[RenderLoop] WATCHDOG: Python 栈抓取失败: {e}")
            try:
                sys.stdout.flush()
            except Exception:
                pass
        # faulthandler 双路（异常不吞——打印进日志）。dump_traceback 签名只有
        # file/all_threads——曾带 limit=40 kwarg 恒 TypeError 被吞，C 扩展挂死
        # 点的 C 帧栈诊断面整体丢失（2026-12-25 exit=52 现场实证）。
        try:
            import faulthandler
            faulthandler.dump_traceback(file=sys.stdout)
            sys.stdout.flush()
            faulthandler.dump_traceback()
        except Exception as e:
            print(f"[RenderLoop] WATCHDOG: faulthandler 栈失败: {e}")
            try:
                sys.stdout.flush()
            except Exception:
                pass
        os._exit(self.RENDER_WATCHDOG_EXIT_CODE)

    def _run(self):
        """Producer loop: render as fast as possible."""
        _fps_timer_start = self._clock()
        _fps_frame_count = 0
        _last_status_time = self._clock()

        while self._running:
            # Producer-thread protection (ENG E3/F3): a single frame failure
            # must never kill the thread — log (rate-limited), count, and
            # trip a circuit breaker after sustained failure.
            try:
                self._check_segment_schedule()
                # R6' 降帧机制默认禁用（紧急回退 2026-12-12：低水位判定方向
                # 反思——buffer 低=产线追不上，停帧使恢复条件永不可达；机制
                # 重新设计另批。保留观测方法 _maybe_frame_drop_tick 供评估）
                # self._maybe_frame_drop_tick()
                # if not self._frame_drop_active:
                #     self._process_frame()
                # else:
                #     time.sleep(self.interval if hasattr(self, 'interval') else 0.04)
                self._process_frame()
            except Exception as e:
                self._frame_errors += 1
                self.last_error = f"{type(e).__name__}: {e}"
                if self._frame_errors <= 3 or self._frame_errors % 100 == 0:
                    import traceback
                    print(f"[RenderLoop] frame error #{self._frame_errors}: {e}")
                    traceback.print_exc()
                if self._frame_errors >= 750:  # ~30s sustained: give up loudly
                    print(f"[RenderLoop] FATAL: {self._frame_errors} consecutive "
                          f"frame errors, stopping producer. Last: {self.last_error}")
                    self._running = False
                    break
                time.sleep(0.02)
                continue
            else:
                self._frame_errors = 0

            # 看门狗心跳计数（2026-12-14 T1）：每循环+1（含 miss 帧）——
            # 只要渲染线程活着必增；watchdog 线程据停滞判定 C 扩展挂死。
            self._produced_cycles += 1
            _fps_frame_count += 1

            # Calculate production FPS over 1-second windows
            fps_elapsed = time.perf_counter() - _fps_timer_start
            if fps_elapsed >= 1.0:
                self.actual_fps = _fps_frame_count / fps_elapsed
                _fps_frame_count = 0
                _fps_timer_start = time.perf_counter()

            # Print status every 5 seconds
            now = time.perf_counter()
            if now - _last_status_time >= 5.0:
                _last_status_time = now
                mode = "audio" if self._lip_coeffs is not None else "idle"
                depth = 0
                if self.frame_buffer is not None:
                    depth = self.frame_buffer.depth
                # 劣化检测器节拍（T1：采样+评估+空闲 empty_cache；E1 隔离）
                self._on_status_tick(depth, mode)
                timing = self._timing_summary()
                # T1 扩展字段：underruns 累计 / CUDA 常驻显存 / 劣化状态标
                # （追加式打印，无解析器依赖已核；温度走主进程 nvidia-smi 辅路）
                underrun_n = 0
                cuda_mb = None
                degrade_tag = ''
                try:
                    if self.output_streamer is not None:
                        underrun_n = int(self.output_streamer.underruns)
                except Exception:
                    pass
                try:
                    if torch.cuda.is_available():
                        cuda_mb = torch.cuda.memory_reserved() / (1024 * 1024)
                except Exception:
                    pass
                try:
                    if self.degrade_detector is not None:
                        degrade_tag = f" degrade:{self.degrade_detector.state}"
                except Exception:
                    pass
                # D 层观测（2026-12-10 四层方案）：alloc_retries/维护简标
                # （全字段走 /status maintain_*/alloc_retries；此处精简标）
                ret_tag = ''
                maint_tag = ''
                try:
                    det = self.degrade_detector
                    if det is not None:
                        if det._last_maintain_record is not None:
                            rec = det._last_maintain_record
                            # T2/Eng F2：df=维护在途顺延计数（独立于 skips，
                            # 排障可区分「合理顺延」与「标志泄漏」）
                            maint_tag = (f" maint:{rec['count']}/"
                                         f"{rec['elapsed_ms']}ms"
                                         f" df:{det._maintain_defers}")
                        if ret_tag == '' and det._last_maintain_retries > 0:
                            ret_tag = f" ret:{det._last_maintain_retries}"
                except Exception:
                    pass
                # T3c/T3b 观测位（2026-12-10 本批）：gzoff=视线门 adaptive 拒绝
                # 帧累计（off 帧不计）；gzab=推送纪元作废/改存累计。
                gzoff_n = 0
                gzab_n = 0
                try:
                    gzoff_n = int(self._gaze_gate_offs)
                except Exception:
                    pass
                try:
                    gzab_n = int(self._abandoned_pushes)
                except Exception:
                    pass
                extra = (f" underruns:{underrun_n}"
                         f" gzoff:{gzoff_n} gzab:{gzab_n}")
                # R1' 观测位（2026-12-12 run2 批次）：fmis=重发累计/连续 miss
                try:
                    extra += (f" fmis:{self._frame_miss_resends}"
                              f"/{self._frame_miss_consecutive}")
                except Exception:
                    pass
                # 挂死护栏观测位（2026-12-14 五案终审批）：pbd=音频预缓冲
                # 满载丢弃/fbd=帧缓冲满载丢弃（持续增长=显示侧消费停滞链）
                try:
                    extra += (f" pbd:{self._audio_prebuf_drops}"
                              f" fbd:{self._frame_put_drops}")
                except Exception:
                    pass
                # ORT 锁忙跳过观测（2026-12-16 傍晚 G4 精化：repair 超时
                # 直出计数——持续增长=推线持锁密集，评估粒度再调）
                try:
                    extra += f" ors:{self._repair_lock_skips}"
                except Exception:
                    pass
                # 素材供给观测（2026-12-19 卡顿根修 S6）：wms=本状态窗内渲染
                # 线程等待素材的实际毫秒数；wcl=累计停顿簇数；csw=累计冷切换
                # （切换时无预热批）。停顿根修达标形态：wms≈0，wcl/csw 不再增长。
                try:
                    _ws = self._character_data.wait_stats()
                    _win = _ws['wait_ms'] - getattr(self, '_last_wait_ms', 0.0)
                    self._last_wait_ms = _ws['wait_ms']
                    extra += (f" wms:{max(0.0, _win):.0f}"
                             f" wcl:{_ws['wait_clusters']}"
                             f" csw:{getattr(self, '_cold_switches', 0)}")
                except Exception:
                    pass
                # 声卡供给健康（2026-12-14 随机声音撕裂）：aund=声卡回调补零
                # 次数累计（每次≈一个可听缺口）；a0ms=回调取数时最低缓冲水位
                # （<20ms 即濒临补零）。持续增长=显示侧喂不饱声卡。
                try:
                    ap = self.audio_player
                    ah = ap.audio_health() if ap is not None else None
                    if ah:
                        extra += (f" aund:{ah['underrun_callbacks']}"
                                  f" a0ms:{ah['min_buffered_ms']:.0f}"
                                  f" apb:{ah['buffered_ms']:.0f}")
                except Exception:
                    pass
                # 音频预缓冲 FIFO 实时深度（真音频 chunk 供给平衡直接证据）：
                # afifo 长期为 0/1 而 apb 也低=生产没喂上（根在装载/激活）；
                # afifo 深但 apb 低=显示侧 _topup 没填（根在消费）。
                try:
                    if self.audio_prebuffer is not None:
                        extra += f" afifo:{len(self.audio_prebuffer)}"
                except Exception:
                    pass
                # 稳态素材 miss 原因分桶（2026-12-15 长音频卡顿，常驻）：
                # curmiss=当前槽数据缺失 / otherload=下批在加载(边界) /
                # outside=越窗在加载 / 等。长音频持续 fmis 的真因归类。
                try:
                    mb = self._character_data.miss_buckets()
                    if mb:
                        compact = ",".join(f"{k}:{v}"
                                          for k, v in sorted(mb.items())
                                          if v)
                        extra += f" fmiswhy[{compact}]"
                except Exception:
                    pass
                if cuda_mb is not None:
                    extra += f" cuda:{cuda_mb:.0f}MB"
                # R5 GPU 物理量（2026-12-12 批次）：只读 GpuTelemetry 缓存值
                # （独立线程轮询 ≥30s 节流——渲染线程零 spawn；None=n/a
                # fail-open）。native F-5 定案。
                try:
                    if self.gpu_telemetry is not None:
                        g = self.gpu_telemetry.snapshot()
                        if g.get('temperature_c') is not None:
                            extra += (f" gpu:{g['temperature_c']:.0f}C/"
                                      f"{g.get('clock_mhz') or 0:.0f}MHz/"
                                      f"{g.get('power_w') or 0:.0f}W/"
                                      f"{g.get('utilization_percent') or 0:.0f}%")
                        else:
                            extra += " gpu:n/a"
                except Exception:
                    pass
                if degrade_tag:
                    extra += degrade_tag
                if ret_tag:
                    extra += ret_tag
                if maint_tag:
                    extra += maint_tag
                print(f"[RenderLoop] FPS:{self.actual_fps:.1f}  "
                      f"frame:{self._produced_cycles}  mode:{mode}  buffer:{depth}"
                      f"{extra}  {timing}")

    # ------------------------------------------------------------------
    # Audio processing
    # ------------------------------------------------------------------

    def _segment_active(self) -> bool:
        """上段有效语音是否仍在显示（未到可激活 pending 的时刻）。

        调用者应持 _push_lock（保证读到的 total 与装载状态一致）。"""
        if self._seg_chunk_total == 0 or self._lip_coeffs is None:
            return False
        if self.output_streamer is None:
            return False
        return self.output_streamer.seg_displayed_count() < self._seg_chunk_total

    @staticmethod
    def _trim_silence(pcm: np.ndarray, sr: int = 16000) -> np.ndarray:
        """裁掉 PCM 首尾近静音（迟滞双阈值：core 定位语音 + edge 扩展边界）。

        2026-11-23 段间卡顿修复：源 wav（GPT-SoVITS）自带长首尾真数字静音
        + 噪声底，不裁剪会被当作有效语音帧播完才激活下段 → 段间 1–3s 死寂。
        迟滞：core(2% 窗峰值)稳健定位语音主体，edge(0.3%)向外扩展保留弱起
        止/混响尾，仅在真静音(<edge)处停止——避免单阈值(1%)误剪句首句尾弱
        辅音（实测 1% 阈值会剪掉 file 78 达 260ms 弱语音，听感截断）。全静
        音段返回空数组（调用方判 len==0 忽略）。"""
        if pcm is None or len(pcm) == 0:
            return pcm
        win = sr // 50  # 20ms
        arr = np.asarray(pcm, dtype=np.float32)
        n = len(arr)
        nwin = n // win
        if nwin < 2:
            return arr
        usable = nwin * win
        rms_w = np.sqrt(np.mean(arr[:usable].reshape(nwin, win) ** 2, axis=1))
        pk = float(rms_w.max()) or 1e-9
        if pk <= 0:
            return arr[:0]
        core_thr = max(pk * 0.02, 1e-4)   # 2% — definite speech core
        edge_thr = max(pk * 0.003, 1e-4)  # 0.3% — soft onsets/offsets + reverb tail
        core = np.where(rms_w >= core_thr)[0]
        if len(core) == 0:
            return arr[:0]
        s = int(core[0])
        while s > 0 and rms_w[s - 1] >= edge_thr:
            s -= 1
        e = int(core[-1])
        while e < nwin - 1 and rms_w[e + 1] >= edge_thr:
            e += 1
        start = s * win
        end = min((e + 1) * win, n)
        if start >= end:
            return arr[:0]
        return arr[start:end]

    def _seamless(self) -> bool:
        """连续流接替实验开关（REALFACE_SEAMLESS=1）。

        段间跳帧根因：每段激活时 ap.reset() 清软件缓冲但 sounddevice 硬件
        FIFO 仍在播上段尾静音 → 80–240ms 可听缺口；叠加 AUDIO_TAIL_SILENCE_S
        0.3s 填充与 flush/preroll 的 1 帧画面冻结。开启后让 audio→audio 段切
        换像 idle→audio 首启一样连续：不 reset player、不 flush/preroll、下段
        chunk 经 FIFO 尾随上段末 chunk 出声，段间音频零缺口、画面无冻结。
        默认开；REALFACE_SEAMLESS=0 可回退原行为用于 A/B。"""
        return os.environ.get('REALFACE_SEAMLESS', '1') == '1'

    def _idle_onset_ramp_s(self) -> float:
        """idle→audio 首段口型起音渐变静音时长（秒）。

        根因：_trim_silence 裁掉源音频首静音后，首帧 mel 直接落在语音起始
        → Audio2Lip 首帧口型从 idle 缓存闭嘴形状突变（实测帧间 L2 Δ 1.24，
        超 p95），2 帧内 snapping 到开口 → 1–2 帧画面跳变。违背原设计"服务
        器填充静音垫底、音频接替时口型自然张开"。仅对 idle→audio（非活跃段、
        非 immediate 打断）在推理前预置该静音 ramp：mel 窗从静音渐变到语
        音，前 ~ramp*25 帧口型由闭渐开，消除 snapping。audio→audio 不加（会
        在段间插入死空气隙）。REALFACE_IDLE_RAMP_S=0 可关，seamless 关时恒 0。"""
        if not self._seamless():
            return 0.0
        try:
            return max(0.0, float(os.environ.get('REALFACE_IDLE_RAMP_S', '0.1')))
        except (TypeError, ValueError):
            return 0.1

    def _prepare_segment(self, pcm_float: np.ndarray, from_idle: bool = False):
        """段预制备（纯 CPU，无 GPU）：静音裁剪/起音 ramp/尾静音填充/mel 转换/
        帧锁定音频切块。返回 (mel_input, chunks, T, tail_frames, pcm_duration)；
        空音频返回 None。整段推理与流式激活共用（2026-11-27 人声对齐根修）。"""
        # 2026-11-23 段间卡顿根因修复：GPT-SoVITS 产出的 wav 自带 0.6–1.4s
        # 尾静音、0.2–0.56s 首静音，流水线不裁剪 → 当作有效语音帧播完才激活
        # 下段 → 每句之间 1–3s 死寂（听感卡顿/跳帧）。先裁掉源首尾静音，段尾
        # 再统一补 AUDIO_TAIL_SILENCE_S 供收口。
        pcm_float = self._trim_silence(pcm_float)
        if len(pcm_float) == 0:
            print("[RenderLoop] _infer_segment: all-silence after trim, ignored")
            return None
        if from_idle:
            # idle→audio 起音渐变：在裁过首静音的语音前预置 ramp 静音，mel 窗
            # 从静音渐变到语音 → 前若干帧口型由闭渐开，消除闭嘴→开口 snapping。
            ramp_s = self._idle_onset_ramp_s()
            if ramp_s > 0:
                ramp = np.zeros(int(round(ramp_s * 16000)),
                                dtype=pcm_float.dtype)
                pcm_float = np.concatenate([ramp, pcm_float])
        # 句尾静音填充（AUDIO_TAIL_SILENCE_S，原版机制还原）后再转 mel：
        # 末段帧的 mel 窗完全落入静音 → 收口系数闭合，hold 窗口不再持有
        # 开口末帧。
        # 连续流（REALFACE_SEAMLESS）下段 pending 就绪时，_maybe_activate_pending
        # 在 produced>=total（语音刚渲染完）即提前激活，抢先于 tail 帧产出 → tail
        # 静音不会在段间播出、不制造缺口；仅在真正句末（无 pending）时 tail 帧
        # 产出，用于 mel 窗自然收口。故两种模式都保留尾静音填充。
        tail_frames = int(round(self.AUDIO_TAIL_SILENCE_S * self.target_fps))
        if tail_frames > 0:
            pcm_float = np.pad(
                pcm_float, (0, tail_frames * (16000 // self.target_fps)))
        mel_input, bs, T = self.audio_processor.pcm_to_mel(pcm_float)
        if mel_input is None or T <= 0:
            print("[RenderLoop] _infer_segment: empty audio, ignored")
            return None

        pcm_duration = len(pcm_float) / 16000.0
        lip_duration = T / self.target_fps
        print(f"[RenderLoop] infer: pcm={pcm_duration:.3f}s, T={T} frames, "
              f"lip_dur={lip_duration:.3f}s")

        # Frame-locked audio chunks: one 640-sample slice per lip frame.
        samples_per_frame = 16000 // self.target_fps
        needed = T * samples_per_frame
        pcm_f = np.asarray(pcm_float, dtype=np.float32)
        if len(pcm_f) < needed:
            pcm_f = np.pad(pcm_f, (0, needed - len(pcm_f)))
        chunks = [pcm_f[i * samples_per_frame:(i + 1) * samples_per_frame]
                  for i in range(T)]
        return mel_input, chunks, T, tail_frames, pcm_duration

    def _infer_lip_chunk(self, mel_input, s: int, e: int, T: int):
        """推理单块口型系数 [s,e)（含边界 1 帧 mel 上下文）。GPU 调用，
        调用方在锁外执行；异常上抛交调用方降级。"""
        hs, he = max(0, s - 1), min(T, e + 1)
        mel_chunk = mel_input[0, hs:he]
        mel_chunk = self._pad_mel_chunk(mel_chunk)
        # ORT 串行锁（2026-12-16 傍晚 G4 精化——推线全部 infer_lip 汇聚
        # 此处：_infer_segment 整段/immediate 首块/stream-fill 续推共用；
        # 与渲染线程 repair 的 run_with_iobinding 互斥——18:26 挂死栈顶
        # 实证两者并发竞态）
        with self._ort_lock:
            lip = self.model_manager.infer_lip(
                mel_chunk.reshape(-1, 1, 80, 16), 1, mel_chunk.shape[0])
        keep = lip[s - hs: s - hs + (e - s)]
        return keep.detach().to(torch.float32)

    def _infer_segment(self, pcm_float: np.ndarray, from_idle: bool = False):
        """纯推理下段（整段，同步）：返回 (lip_all, chunks, T, tail_frames,
        pcm_duration)。不触碰当前活跃段的状态字段——预推理与上段显示并行
        （HTTP 线程），结果暂存 _next_*，渲染线程激活时才装载
        （_activate_segment）。注意：绝不能作废 _idle_lip_cache
        （2026-11-21 空闲张嘴根因）。

        2026-11-27 重构（人声对齐根修）：制备（CPU）与口型推理（GPU 分块）
        拆分为 _prepare_segment/_infer_lip_chunk——immediate 打断路径改走
        流式激活（首块推理即起播+后台续推），pending 路径保持整段预推理。"""
        res = self._prepare_segment(pcm_float, from_idle=from_idle)
        if res is None:
            return None
        mel_input, chunks, T, tail_frames, pcm_duration = res

        # Progressive lip buffer（结果累积到局部 lip_all，激活时一次性装载）
        lip_all = torch.zeros(T, 20, dtype=torch.float32)
        chunk = self.LIP_CHUNK_FRAMES
        if self.lip_mode != 'on':
            # 口型推理关闭（画外音）：跳过 Audio2Lip GPU 推理，系数置零
            # （闭嘴）；音频 chunk 已按帧切好，帧锁定出声不受影响。
            print("[RenderLoop] 口型推理关闭（画外音）——跳过 Audio2Lip，"
                  "音频照常帧锁定播放")
        else:
            for s in range(0, T, chunk):
                e = min(s + chunk, T)
                lip = self._infer_lip_chunk(mel_input, s, e, T)
                if lip is not None:
                    lip_all[s:e] = lip
                # Yield to the render thread between chunks
                if e < T:
                    time.sleep(0.004)
        return lip_all, chunks, T, tail_frames, pcm_duration

    def _activate_segment(self, lip_all, chunks, T, tail_frames, pcm_duration,
                          continuous: bool = False, filled_frames=None):
        """装载已推理好的下段为当前活跃段。调用者必须已持 _push_lock。

        flush 上段未显示尾（tail 静音/hold/idle 尾帧，听感无损）→ 装载状态
        → seg_id++。激活时下段已全部推理就绪 → 首帧立即可显示，段间零间隙。
        任何激活（直接/immediate 打断/pending 兑现）都使之前缓冲的 pending
        失效：时间线已改变，旧 pending 绝不能在本段之后被错误激活播放。

        filled_frames（2026-11-27 方案一·流式激活）：口型系数已填充帧数。
        None=整段就绪（既有语义，_lip_filled=T）；传入 <T 的值=流式激活——
        _lip_filled=filled_frames，渲染线程在 nxt>=_lip_filled 时 'hold'
        （音频帧锁定随口型同停），后台 _start_stream_fill 续推剩余块推进
        水位。同时递增 _stream_gen 使在途续推流作废。
        continuous=True（仅由 _maybe_activate_pending 在 REALFACE_SEAMLESS 下调
        用）：连续流接替——不 flush frame_buffer（上段未显示语音帧保留、顺序
        播出，下段帧尾随其后）、不清空 audio_prebuffer FIFO（上段尾音 chunk
        仍待播，下段 chunk 紧随 → 音频零缺口）、不 reset_preroll（输出不中
        断 → 无 1 帧画面冻结）、不 reset 音频/不 prime。上段残留帧数计入
        leftover 偏移，防止误判下段提前播完。"""
        cont = bool(continuous and self._seamless())
        self._next_ready = False
        self._next_lip_coeffs = None
        self._next_audio_chunks = None
        if not cont:
            # 2026-11-23 显示序时钟：flush 改为帧头 staged 执行（含
            # audio_prebuffer FIFO 同步排空）——与 _flushed_frames 记账原子地
            # 发生在渲染线程两帧之间，消除 in-flight 帧 idx 竞态；新段首帧
            # 体态位置自动接续最后显示帧（零跳变）。在此之前的 1-2 tick 由
            # OutputStreamer 中流 re-arm 非阻塞路径（underrun 重发）垫画面。
            # reset_displayed=True：音频段切换，flush 后须清零上段 displayed。
            self._flush_buffer(reset_displayed=True)
        # 2026-11-23 拖音修复 + 显示序时钟：段切换同步清空音频预缓冲 FIFO，防
        # 旧段垫底音频在新段激活后外泄。清空动作并入帧头 staged flush（见
        # _do_frame_flush）——与 frame_buffer flush、_flushed_frames 记账原子
        # 执行，且保证新段首帧的 chunk 在清空之后才入队。连续流例外：不清空
        # ——上段尾音（真实语音，tail=0 无填充）仍在 FIFO 待播，清空会截断句
        # 尾；下段 chunk 尾随其后经 topup 顺序推送 → 零缺口。
        # 段首视线修正宽限（深度不足时放行，见 _gaze_allowed 注释）
        self._arm_gaze_grace()
        if self.output_streamer is not None and not cont:
            # preroll(1)：段间最小间隙（40ms）。首帧 underrun 仅 1 块（20ms，
            # 听感不可察）且 OutputStreamer keepalive 兜底；不可用更大 preroll——
            # pending 偶发未触发时下段走冷激活，preroll 过大会把 40ms 间隙放大成
            # 120ms 可听卡顿（违背段间无缝目标）。连续流不 re-arm → 无冻结。
            self.output_streamer.reset_preroll(1)

        with self._audio_lock:
            # 流式世代递增：使在途 _start_stream_fill 续推流作废（ authoritative
            # 检查在续推线程的 _audio_lock 内，与此处同锁互斥）
            self._stream_gen += 1
            self._lip_coeffs = lip_all
            self._audio_chunks = chunks
            self._total_lip_frames = T
            # 流式激活：水位=已填充帧数（<T），渲染按 hold 等待续推；
            # 整段激活：水位=T（既有语义）
            self._lip_filled = (T if filled_frames is None
                                else int(filled_frames))
            self._last_rendered_lip_idx = -1
            # seamless 下段首帧 audio_start=False → _topup_audio 不 reset player
            # （reset 清软件缓冲但硬件 FIFO 仍播上段尾音 → 段间缺口）。不 prime、
            # 不 flush：首帧 chunk 经 audio_prebuffer FIFO 按生产序尾随上段末
            # chunk，topup 顺序推送 → 音频首尾相接零缺口。
            self._audio_arm_start = not self._seamless()
            # total 只计有效语音帧（不含 tail 静音）：displayed>=total 在有效
            # 语音播完即成立——不必等 ~0.3s tail 静音也显示完，消除段间空档。
            # tail 帧仍推 DAC 保活但不打 seg、不计完成度（见 _process_frame）；
            # 下段激活时 flush 丢弃它们（静音，听感无损）且不计 dropped。
            self._seg_chunk_total = max(0, T - tail_frames)
            self._seg_chunk_produced = 0
            # seg_id 递增并入音频锁（2026-12-11 归属记账）：与 coeffs swap、
            # total/produced 基线同锁原子——_next_lip_frame 持锁消费新 coeffs
            # 时读到的 _seg_id 必为新段 id，快照一致（递增原在锁外，存在新段
            # 帧被旧 id 标记 → displayed 永不达标 → 客户端轮询超时的竞态）。
            self._seg_id += 1
            if self.output_streamer is not None:
                # 归属记账（2026-12-11）：cont 模式上段残留帧自带旧 seg_id，
                # 显示时不再计入下段 → leftover 偏移退役（恒 0），此处切换
                # 计数段即完成基线重置。
                if cont:
                    self.output_streamer.reset_seg_displayed(
                        leftover=0, seg_id=self._seg_id)
                # 非 cont 模式：reset 延迟到 _do_frame_flush 的 flush 之后执行
                # （T5 2026-11-30 截断根修）。此处 _flush_buffer() 仅置 staged
                # 标志，真正 flush 在渲染帧头；若在此立即 reset，flush 前的窗口
                # 内 OutputStreamer 消费上段残留帧会错误递增下段 _seg_displayed
                # （leftover=0 不扣）→ 下段 displayed 虚高 → 客户端误判 seg_done
                # → 提前推下段 → flush 丢上段残留有效语音（每次 ~8 帧=0.3s 缺
                # 字）。延迟 reset 让 flush 先清空 buffer 再清零，消除竞态窗口。
        if (not self._seamless()
                and self.output_streamer is not None
                and self.audio_prebuffer is not None
                and os.environ.get('REALFACE_PRIME_BOUNDARY', '0') == '1'):
            # 2026-11-23 段间无缝（prime 预推，默认关）：实测 Fix 4 源静音裁剪
            # 已根治段间间隙且 prime 反而引入声领先口型 ~39ms 回归。seamless
            # 模式不走 prime——下段 chunk 经 FIFO 按序自然接续上段。
            self.output_streamer.prime_new_segment_audio(chunks)
        duration_s = T / self.target_fps
        if filled_frames is not None and int(filled_frames) < T:
            print(f"[RenderLoop] Ready seg#{self._seg_id} (streaming "
                  f"{int(filled_frames)}/{T} frames, filling): "
                  f"voice_total={self._seg_chunk_total}, "
                  f"audio={pcm_duration:.2f}s, lip={duration_s:.2f}s")
        else:
            print(f"[RenderLoop] Ready seg#{self._seg_id}: T={T} lip coeffs, "
                  f"voice_total={self._seg_chunk_total}, "
                  f"audio={pcm_duration:.2f}s, lip={duration_s:.2f}s")

    def process_full_audio(self, pcm_float: np.ndarray, immediate: bool = False):
        """Run Audio2Lip on a full audio segment（pending 自动衔接入口）。

        上段有效语音仍在显示 → 下段预推理存 _next_*（pending，与上段显示并
        行），渲染线程在上段 displayed>=total 时激活（段间零间隙，省客户端
        轮询检测+HTTP ~100ms）；上段已结束/空闲 → 直接激活。
        immediate=True（song 切片/打断，客户端 wait_flight=False）：立即激活
        替换当前段（原 d3 替换语义），不存 pending——避免连续切片被缓冲覆盖
        丢句。帧锁定音频：PCM 切为每帧 640 采样挂 frame meta，OutputStreamer
        在显示时刻 push 给 player → 音频位置 ≡ 显示帧位置。

        2026-12-10 本批 T3b（autoplan rec 批准；Eng F1-F6 前置/钉死）：推理段
        释放 _push_lock（此前全程持锁 → 渲染线程每帧头经 _maybe_activate_
        pending 取同一把锁被冻结 4-8 帧=逐句欠载与段首低深度重启的根因 M1）。
        纪律（义务块钉死条款）：
        - `_push_epoch` 仅在本方法首次取 _push_lock 时递增（重取不递增）；
          _maybe_activate_pending/_activate_segment 一律不递增——渲染线程
          激活/pending 兑现绝不触发作废。
        - 推理全路径持 _infer_lock（Eng F1：释锁后两整段推理永不真并发；
          渲染线程绝不取它，冻结消除语义不变）+ `_push_inference_busy`
          标志（T2 维护顺延数据源；Eng F2 生命周期=_inference_window 内
          try/finally 恒清）。
        - 重取锁后纪元不匹配：非 immediate → 改存 pending（无损；已有
          pending 则保留已存、丢弃本句——Eng F3 覆盖语义=接受项）；
          immediate → 丢弃（声明式替换语义，并发推送方必已激活某段，无死
          air）。全部 gzab 计数（FPS 行 gzab:N）。
        - 重取锁后 `_segment_active()`（渲染线程在窗口内兑现了陈旧 pending）
          → 改存 pending，不直接激活（不截断在播段；现状锁挡激活语义等价）。
        - 推理段异常经 _inference_window 的 finally 恒清 busy，不吞帧错误
          断路器。
        """
        if self.audio_processor is None or self.model_manager is None:
            return

        # ① 取锁+纪元递增（仅此一处；重取不递增——义务块①钉死）
        with self._push_lock:
            self._push_epoch += 1
            epoch = self._push_epoch
            self._debug_audio_chunks += 1
            pending_eligible = (not immediate and self._segment_active())

        if pending_eligible:
            # pending 路径：上段仍在显示 → 整段预推理存 _next_*（推理在锁外）
            with self._inference_window():
                res = self._infer_segment(pcm_float)
            if res is None:
                return
            lip_all, chunks, T, tail_frames, pcm_duration = res
            with self._push_lock:
                if self._push_epoch != epoch:
                    # ③' 纪元不匹配（非 immediate）：改存 pending（无损）；
                    # 已有 pending（新 push 已存/已激活）→ 保留已存、丢弃本
                    # 句（Eng F3 覆盖语义=接受项，注释明示）。全部 gzab 计数。
                    self._abandoned_pushes += 1
                    if self._next_ready:
                        print(f"[RenderLoop] push 纪元过期：已有 pending，"
                              f"丢弃本句 gzab={self._abandoned_pushes}")
                    else:
                        self._next_lip_coeffs = lip_all
                        self._next_audio_chunks = chunks
                        self._next_total = T
                        self._next_tail_frames = tail_frames
                        self._next_pcm_duration = pcm_duration
                        self._next_ready = True
                        print(f"[RenderLoop] push 纪元过期：本句改存 pending "
                              f"T={T} gzab={self._abandoned_pushes}")
                    return
                self._next_lip_coeffs = lip_all
                self._next_audio_chunks = chunks
                self._next_total = T
                self._next_tail_frames = tail_frames
                self._next_pcm_duration = pcm_duration
                self._next_ready = True
                print(f"[RenderLoop] pending buffered: T={T} "
                      f"voice={max(0, T - tail_frames)}")
            return

        if immediate:
            # immediate 打断路径（2026-11-27 流式激活+先断后推；本批 T3b 释锁）：
            # ① 先断（持锁）：清活跃段+stage flush——旧音频下一帧头即停（插播
            #    不再"还在响"），数字人闭嘴 idle；先断不受作废影响（Eng C2 ②）。
            # ② mel 制备+首块推理在锁外（_infer_lock 串行化，busy 标志护住）。
            # ③ 重取锁激活（纪元不匹配 → 丢弃本推理=声明式替换语义，gzab）。
            # ④ _start_stream_fill 后台续推剩余块。
            # 推理 ~500fps ≫ 播放 25fps，水位等待仅极端 GPU 竞争时出现。
            with self._push_lock:
                with self._audio_lock:
                    self._lip_coeffs = None      # 旧段即刻断供（idle 闭嘴）
                    self._audio_chunks = None
                self._flush_buffer()             # stage：下一帧头排空旧帧+FIFO
            with self._inference_window():
                res = self._prepare_segment(pcm_float, from_idle=False)
            if res is None:
                return
            mel_input, chunks, T, tail_frames, pcm_duration = res
            _first = min(self.LIP_CHUNK_FRAMES, T)
            lip_all = torch.zeros(T, 20, dtype=torch.float32)
            if self.lip_mode != 'on':
                # 口型推理关闭（画外音）：系数全置零，音频照常帧锁定播放
                with self._push_lock:
                    if self._push_epoch == epoch:
                        self._activate_segment(lip_all, chunks, T, tail_frames,
                                               pcm_duration)
                    else:
                        self._abandoned_pushes += 1
                return
            with self._inference_window():
                lip0 = self._infer_lip_chunk(mel_input, 0, _first, T)
            if lip0 is not None:
                lip_all[0:_first] = lip0
            with self._push_lock:
                if self._push_epoch != epoch:
                    # immediate 声明式替换：并发推送方已接管（必已激活某段，
                    # 无死 air）→ 丢弃本推理。
                    self._abandoned_pushes += 1
                    print(f"[RenderLoop] immediate 纪元过期：丢弃本推理 "
                          f"gzab={self._abandoned_pushes}")
                    return
                self._activate_segment(lip_all, chunks, T, tail_frames,
                                       pcm_duration, filled_frames=_first)
            if _first < T:
                self._start_stream_fill(mel_input, lip_all, T, _first)
            return

        # 冷激活路径（idle→audio 首启）：整段推理在锁外；仅"真 idle"（_lip_
        # coeffs is None，闭嘴）走起音渐变 ramp——posthold 内嘴仍保持张开，
        # 若强加 ramp 会先闭合再张开造成多余跳变。_lip_coeffs 引用读受 GIL
        # 保护，仅用于决定渐变（重取锁后还有纪元/段态复查兜底）。
        from_idle = self._lip_coeffs is None
        with self._inference_window():
            res = self._infer_segment(pcm_float, from_idle=from_idle)
        if res is None:
            return
        with self._push_lock:
            if self._push_epoch != epoch:
                # ③' 纪元不匹配（非 immediate）：改存 pending（无损）；已有
                # pending → 保留已存、丢弃本句（Eng F3 覆盖语义）。
                self._abandoned_pushes += 1
                if self._next_ready:
                    print(f"[RenderLoop] push 纪元过期：已有 pending，"
                          f"丢弃本句 gzab={self._abandoned_pushes}")
                else:
                    lip_all, chunks, T, tail_frames, pcm_duration = res
                    self._next_lip_coeffs = lip_all
                    self._next_audio_chunks = chunks
                    self._next_total = T
                    self._next_tail_frames = tail_frames
                    self._next_pcm_duration = pcm_duration
                    self._next_ready = True
                    print(f"[RenderLoop] push 纪元过期：本句改存 pending "
                          f"T={T} gzab={self._abandoned_pushes}")
                return
            if self._segment_active():
                # ③ 释锁窗口内渲染线程兑现了陈旧 pending → 改存 pending
                # （不截断在播段；现状锁挡激活语义的等价保持）
                lip_all, chunks, T, tail_frames, pcm_duration = res
                self._next_lip_coeffs = lip_all
                self._next_audio_chunks = chunks
                self._next_total = T
                self._next_tail_frames = tail_frames
                self._next_pcm_duration = pcm_duration
                self._next_ready = True
                print(f"[RenderLoop] 冷激活改存 pending（窗口内已激活）: T={T}")
                return
            self._activate_segment(*res)

    @contextlib.contextmanager
    def _inference_window(self):
        """T3b 推理窗口（Eng F1/F2 前置条件）：_infer_lock 串行化 + 在途标志。

        - push 侧推理全路径经此窗口（_infer_segment/_prepare_segment/
          _infer_lip_chunk 的调用点；_start_stream_fill 续推线程逐块同锁）
          ——两个整段推理永不真并发；渲染线程绝不取 _infer_lock（冻结消除
          语义不变，锁序 _infer_lock→_audio_lock 与既有次序无环）。
        - busy 标志与 try/finally 同段恒清（Eng F2 异常路径清位纪律）——
          T2 维护在途顺延的数据源；标志泄漏=维护静默饿死的新形态，故此处
          是唯一置位/清位点。"""
        with self._infer_lock:
            self._push_inference_busy = True
            try:
                yield
            finally:
                self._push_inference_busy = False

    def _start_stream_fill(self, mel_input, lip_all, T: int, filled: int) -> None:
        """流式激活的后台续推线程（2026-11-27 方案一）：逐块推理剩余口型系数
        并推进 _lip_filled 水位——渲染线程在 nxt>=_lip_filled 时 'hold'（音频
        帧锁定随口型同停），推理跟上后自动续播。

        并发守卫：
        - 不持 _push_lock（不阻塞下一次推送；GPU 推理锁外执行）；
        - 块写入与水位推进持 _audio_lock，与渲染线程/激活互斥；
        - 世代守卫：_activate_segment 递增 _stream_gen（_audio_lock 内），
          本流在锁内复查不匹配即退出（lip_all 已被新段替换，写旧张量无害）；
        - 失败降级：单块推理异常时该块口型保持置零（闭嘴），音频 chunk 已
          预切照常帧锁定播放，水位照常推进——绝不因推理异常卡死数字人。"""
        gen = self._stream_gen
        chunk = self.LIP_CHUNK_FRAMES

        def _worker():
            s = filled
            while s < T:
                e = min(s + chunk, T)
                if self._stream_gen != gen:
                    return  # 快路径作废检查（权威检查在锁内）
                try:
                    # Eng F1（2026-12-10 本批 T3b）：续推块推理同入 _infer_lock
                    # ——与 push 侧整段推理串行（永不真并发）；逐块持锁，push
                    # 等待 ≤ 单块时长。锁内不做其他事，锁序无环。
                    with self._infer_lock:
                        lip = self._infer_lip_chunk(mel_input, s, e, T)
                except Exception:
                    print(f"[RenderLoop] stream_fill 块推理异常（口型置零降级）"
                          f"[{s},{e})")
                    lip = None
                with self._audio_lock:
                    if self._stream_gen != gen:
                        return  # 权威检查：新激活已接管，本流作废
                    if lip is not None:
                        lip_all[s:e] = lip
                    self._lip_filled = e
                s = e
                if e < T:
                    time.sleep(0.004)

        threading.Thread(target=_worker, name="realface-stream-fill",
                         daemon=True).start()

    def _maybe_activate_pending(self) -> None:
        """渲染线程每帧检查：上段有效语音显示完且有 pending → 立即激活下段。

        默认严格等 displayed>=total 才激活（防丢上段尾帧）。下段已预推理就绪
        → 激活零推理，首帧本帧/下一帧立即可显示，段间 gap ≈ 首帧延迟。

        REALFACE_SEAMLESS 连续流：上段语音渲染一结束（produced>=total）即提前
        激活下段。渲染比显示超前约 1 个 buffer 深度（~320ms），若等 displayed
        追上，该窗口内 player 会播空补零（上段尾音垫底仅 ~120ms）→ 段间缺
        口。提前激活让下段帧/音频紧跟上段，零窗口零缺口；上段残留未显示帧由
        _activate_segment(continuous=True) 计入 leftover 偏移，不丢音。"""
        with self._push_lock:
            if not self._next_ready:
                return
            seamless = self._seamless()
            if self._segment_active():
                if not (seamless
                        and self._seg_chunk_total > 0
                        and self._seg_chunk_produced >= self._seg_chunk_total):
                    return
            lip_all = self._next_lip_coeffs
            chunks = self._next_audio_chunks
            T = self._next_total
            tail_frames = self._next_tail_frames
            pcm_duration = self._next_pcm_duration
            self._next_ready = False
            self._next_lip_coeffs = None
            self._next_audio_chunks = None
            self._activate_segment(lip_all, chunks, T, tail_frames, pcm_duration,
                                   continuous=seamless)

    def _next_lip_frame(self) -> Optional[tuple]:
        """Consume the next lip frame — FRAME-LOCKED audio (consumer-paced).

        Called once per PRODUCED frame. Returns one of:
          None                          — no audio stream active (idle mouth)
          ('hold',)                     — inference behind: keep the idle
                                          (closed) mouth this frame and
                                          allocate NO audio chunk — the audio
                                          waits for the lips (never lags)
          ('play', coeff, idx, first,   — advance: coeff[idx] for the frame,
                 chunk)                   chunk[idx] rides the frame's meta;
                                          first=True only on the first
                                          advancing frame after a push
                                          (carries the player reset marker);
                                          chunk=None on the post-speech hold

        The OutputStreamer pushes chunk[idx] to the player at DISPLAY time
        (its precision 40ms clock), so audio position ≡ displayed-frame
        position ≡ lip position by construction. The old wall-clock scheme
        (audio free-runs on the device, lips chase it via elapsed-time
        compensation) froze/zeroed the lips whenever inference lagged —
        the 1-2s desync this replaces.
        """
        with self._audio_lock:
            if self._lip_coeffs is None or self._total_lip_frames == 0:
                return None
            nxt = self._last_rendered_lip_idx + 1
            total = self._total_lip_frames
            if nxt >= total + self._audio_hold_frames:
                # speech finished and the hold window elapsed → back to idle
                self._lip_coeffs = None
                self._audio_chunks = None
                return None
            if nxt >= total:
                # speech ended — hold the final mouth shape ~1s (no audio)
                self._last_rendered_lip_idx = nxt
                return ('play', self._lip_coeffs[total - 1:total],
                        total - 1, False, None)
            if nxt >= self._lip_filled:
                # progressive inference behind this frame: HOLD — no advance,
                # no chunk (the audio will wait for the lips)
                return ('hold',)
            self._last_rendered_lip_idx = nxt
            first = self._audio_arm_start
            self._audio_arm_start = False
            chunk = (self._audio_chunks[nxt]
                     if self._audio_chunks is not None else None)
            # 原子捕获归属（2026-12-11）：idx 与 (seg_id, total) 必须同一次
            # _audio_lock 持锁捕获——激活换段发生在锁内 swap，此后消费的帧
            # 天然归属新段；换段前消费的帧归属旧段（见 __init__ 快照注释）。
            self._cur_lip_seg_id = self._seg_id
            self._cur_lip_seg_total = self._seg_chunk_total
            return ('play', self._lip_coeffs[nxt:nxt + 1], nxt, first, chunk)

    def _pad_mel_chunk(self, mel_rows: torch.Tensor) -> torch.Tensor:
        """Pad a mel chunk [n, 1, 80, 16] to the fixed inference batch size."""
        target = self.LIP_INFER_BATCH
        n = mel_rows.shape[0]
        if n >= target:
            return mel_rows
        pad = mel_rows[-1:].expand(target - n, *mel_rows.shape[1:])
        return torch.cat([mel_rows, pad], dim=0)

    def _get_idle_lip_coeff(self) -> Optional[torch.Tensor]:
        """Get a closed-mouth lip coefficient for idle mode."""
        if self._idle_lip_cache_valid and self._idle_lip_cache is not None:
            return self._idle_lip_cache

        if (self.audio_processor is not None
                and self.model_manager is not None):
            # 固定窗口（位置 0）而非推进式消费：重算必须确定性复现同一闭嘴
            # 系数（见 process_full_audio 内注释，2026-11-21 空闲张嘴根因）。
            idle_pcm = self.audio_processor.idle_pcm_window()
            mel_input, bs, mel_T = self.audio_processor.pcm_to_mel(idle_pcm)

            if mel_input is not None:
                mel_input_flat = self._pad_mel_chunk(
                    mel_input.view(-1, 1, 80, 16))
                # ORT 串行锁：idle 口型缓存构建（渲染线程，启动期一次——
                # 与推线首句推理并发）
                with self._ort_lock:
                    lip_coeffs = self.model_manager.infer_lip(
                        mel_input_flat, 1, mel_input_flat.shape[0])
                lip_coeffs = lip_coeffs[:1]
                self._idle_lip_cache = lip_coeffs.detach().clone()
                self._idle_lip_cache_valid = True
                return self._idle_lip_cache

        return None

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _check_segment_schedule(self) -> None:
        """Fire queued segment_end switches, then advance the scheduler.

        MUST run at frame HEAD (before _process_frame): the completion check
        and the switch transaction both land between two produced frames, so
        the display-order clock never overshoots `total` and no wrap-around
        frame can flash 40ms of the old segment's frame 0 after the switch
        (ENG F5 — guaranteed by construction now, see _video_idx).

        Ordering (M16/L1/L2): the queued segment_end switch is checked
        BEFORE the scheduler None/paused early-return — it must fire in
        legacy mode too — and BEFORE scheduler.advance(), which would
        otherwise steal the boundary.

        The completion check shares the display-order clock (_video_base) —
        re-anchoring the base by a manual switch inside the lock resets the
        position to 0 and naturally cancels this advance (ENG S3).
        """
        # 边界提前预热（2026-12-19 S2）：段尾前对下一段发起第 0 批预取
        self._early_prefetch_tick()
        if self._pending_switch is not None:
            with self._segment_lock:
                nxt = self._pending_switch
                cd = self._character_data
                if cd is None:
                    return
                total = cd.total_frames
                if self._video_pos() < total:
                    return
                self._pending_switch = None
                # 2026-11-24 pingpong 批次：pending 元组 (segment, loop_mode)
                # ——边界续接段的循环模式随切换意图透传（裸段名存量退默认）。
                _seg_name = nxt[0] if isinstance(nxt, tuple) else nxt
                _loop_mode = nxt[1] if isinstance(nxt, tuple) and len(nxt) > 1 \
                    else 'loop'
                try:
                    # R7' 段切换预热（2026-12-12 run2 批次，spec 1-3）：pending
                    # 边界切换传入 prefetched——零冷启动窗口（94 次/3.47h 实证）
                    _prefetched = None
                    try:
                        cd_pending = character_data
                        if cd_pending is not None:
                            cd_pending.prefetch_segment(_seg_name)
                            _prefetched = cd_pending.pop_prefetch(_seg_name)
                    except Exception:
                        _prefetched = None  # best-effort：失败降级冷切路径（M15 语义）
                    self.switch_segment(_seg_name, source='pending',
                                        seamless=True, loop_mode=_loop_mode,
                                        prefetched=_prefetched)
                except Exception as e:
                    # Same log-storm guard as the scheduler path: re-anchor.
                    self._video_base = self._frame_index - self._flushed_frames
                    print(f"[Scheduler] pending switch to '{_seg_name}' failed "
                          f"({e}); restarting current segment")
                return

        if self._scheduler is None or self._scheduler.paused:
            return
        with self._segment_lock:
            cd = self._character_data
            if cd is None:
                return
            total = cd.total_frames
            if total <= 0:
                return
            if self._video_pos() < total:
                return
            nxt = self._scheduler.advance()
            try:
                # R7' 预热接入（scheduler 自动推进路径——native spec 1-3 缺口②）
                _prefetched = None
                try:
                    cd_sched = self._character_data
                    if cd_sched is not None:
                        cd_sched.prefetch_segment(nxt)
                        _prefetched = cd_sched.pop_prefetch(nxt)
                except Exception:
                    _prefetched = None
                self.switch_segment(nxt, source='scheduler', seamless=True,
                                    prefetched=_prefetched)
            except Exception as e:
                # Re-anchor the CURRENT segment so this failure doesn't
                # re-trigger every frame (log-storm / chain-advance guard);
                # advance() already moved the index — the next boundary
                # naturally skips the broken segment.
                self._video_base = self._frame_index - self._flushed_frames
                print(f"[Scheduler] switch to '{nxt}' failed ({e}); "
                      f"restarting current segment")

    def _early_prefetch_tick(self) -> None:
        """边界提前预热（2026-12-19 卡顿根修 S2）。

        排队切换（segment_end）与调度推进原先都只在到达边界的瞬间才发起
        预取并立即取用——预取必然来不及，切换即冷启动（渲染线程逐帧读盘
        补位）。这里在当前段剩余帧数不超过 EARLY_PREFETCH_FRAMES 时提前
        对目标段发起预取；到边界时 pop_prefetch 即命中，走无冷启动路径。
        预取由独立线程用共享解码池分片执行（让行窗口加载），不触碰渲染
        线程。REALFACE_EARLY_PREFETCH=0 关闭。全捕获。
        """
        try:
            now = self._clock()
            if now - getattr(self, '_early_prefetch_at', 0.0) < 1.0:
                return
            self._early_prefetch_at = now
            if str(os.environ.get('REALFACE_EARLY_PREFETCH', '1')).strip() in (
                    '0', 'false', 'False'):
                return
            with self._segment_lock:
                cd = self._character_data
                if cd is None:
                    return
                total = cd.total_frames
                if total <= 0 or self._video_pos() < total - self.EARLY_PREFETCH_FRAMES:
                    return
                if self._pending_switch is not None:
                    nxt = self._pending_switch
                    target = nxt[0] if isinstance(nxt, tuple) else nxt
                elif self._scheduler is not None and not self._scheduler.paused:
                    target = self._scheduler.peek_next()
                else:
                    return
                if not target or target == cd.current_segment:
                    return
                st = cd.prefetch_status
                # 已就绪的同段结果不再重发（重发会作废已就绪的批次）
                if st.get('state') in ('ready', 'loading') and st.get('segment') == target:
                    return
                cd.prefetch_segment(target)
        except Exception:
            pass

    def _video_pos(self) -> int:
        """Display-order position in the current segment (unwrapped).

        2026-11-23 开口跳帧根治：位置 = 累计产出 − flush 累计丢弃 − 段基线。
        显示顺序恒等于产出顺序（FIFO 帧缓冲 + put 满载背压零丢帧），被 flush
        丢弃的帧永不显示，故该值与「本段内实际已显示帧数」严格一致——flush/
        停顿/追赶后下一帧自动接续最后显示帧的体态位置（零跳变）。
        """
        return self._frame_index - self._flushed_frames - self._video_base

    def _video_idx(self, total_frames) -> int:
        """Display-order position in the current segment (wraps at the end).

        2026-11-24 pingpong 批次：段循环模式为 'pingpong' 时显示帧序改三角波
        （正放 0→total-1 后倒放 total-2→1 无缝往返）——正放↔倒放交界处同帧
        衔接、首尾边界零跳变；'loop'（默认）保持 pos % total 锯齿折返（尾帧
        跳回首帧硬切）。显示序时钟（_video_pos 单调递增）不受影响——段边界
        判定/pending 切换触发时刻语义不变，pingpong 只改「该显示哪一帧」。
        """
        try:
            total = int(total_frames)
        except (TypeError, ValueError):
            return max(0, self._video_pos())
        if total <= 0:
            return 0
        pos = self._video_pos()
        if getattr(self, '_seg_loop_mode', 'loop') == 'pingpong' and total > 2:
            return _pingpong_frame_idx(pos, total)
        return pos % total

    def _video_direction(self, total_frames) -> int:
        """当前播放方向（+1 正放 / -1 倒放），供素材预取按方向取下一批。

        与 _video_idx / pingpong_frame_idx 同源：pingpong 的显示序位置
        p = pos % (2*total-2)，p < total-1 时下一步仍在正放段，否则进入
        倒放段；'loop' 模式恒为正放。
        """
        try:
            total = int(total_frames)
        except (TypeError, ValueError):
            return 1
        if (getattr(self, '_seg_loop_mode', 'loop') == 'pingpong'
                and total > 2):
            p = self._video_pos() % (2 * total - 2)
            return 1 if p < total - 1 else -1
        return 1

    def _track_depth_dips(self) -> None:
        """每帧刷新一次门控浅跌带计数（渲染线程，帧头调用）。"""
        try:
            depth = (self.frame_buffer.depth
                     if self.frame_buffer is not None else self.REPAIR_MIN_BUFFER)
        except Exception:
            depth = self.REPAIR_MIN_BUFFER
        tol = self.GATE_DIP_TOLERANCE
        r, g = self.REPAIR_MIN_BUFFER, self._gaze_min_buffer
        self._dip_repair_frames = (
            self._dip_repair_frames + 1 if r - tol <= depth < r else 0)
        self._dip_gaze_frames = (
            self._dip_gaze_frames + 1 if g - tol <= depth < g else 0)

    def _process_frame(self) -> None:
        """Render one frame and push it into the output buffer."""
        t_total_0 = time.perf_counter()
        self._frame_start = t_total_0
        self._frame_seq += 1
        timings = {}

        with self._segment_lock:
            character_data = self._character_data

        if character_data is None:
            print("[RenderLoop] ERROR: No character data!")
            return

        # Frame-boundary param application (M2): staged by API threads,
        # applied here on the render thread — serialized with graph replay.
        self._apply_pending_params()

        # pending 自动衔接（2026-11-23）：上段有效语音显示完且有预推理好的
        # pending → 立即激活下段（零推理），使本帧即可消费下段首帧，段间零间隙。
        self._maybe_activate_pending()

        # staged 帧头 flush（2026-11-23 显示序时钟）：必须在 video_idx 计算
        # 之前执行——flush 与 _flushed_frames 记账原子地落在两帧之间，保证
        # 本帧体态位置严格接续最后显示帧（零跳变）。见 _flush_buffer。
        self._do_frame_flush()

        total = character_data.total_frames
        video_idx = self._video_idx(total)

        # Pick lip coefficient: frame-locked audio consumption or idle.
        # The consumed frame's audio chunk rides the frame meta — the
        # OutputStreamer pushes it to the player at display time, so the
        # audio position IS the displayed lip position (never lags).
        audio_meta = None
        lip_result = self._next_lip_frame()
        if lip_result is None:
            alpha_D_lip = self._get_idle_lip_coeff()
        elif lip_result[0] == 'hold':
            # Progressive inference behind this frame: closed mouth, no
            # chunk allocated — the audio waits for the lips.
            alpha_D_lip = self._get_idle_lip_coeff()
            # 帧锁定音频保活（2026-11-21 撕裂修复）：hold 帧推进静音块喂
            # DAC——此前 hold 期间零推送造成音频设备断流爆音（声音撕裂）。
            # 静音块不计入句段完成度（非句子 chunk），时间线语义不变。
            audio_meta = {'audio': np.zeros(16000 // self.target_fps,
                                            dtype=np.float32),
                          'audio_start': False}
        else:
            _, alpha_D_lip, _lip_idx, first, chunk = lip_result
            if chunk is not None:
                # 2026-11-23 拖音修复：tail 静音帧（_lip_idx >= 有效语音总数）
                # 仍推 chunk 给 DAC 保活（口型收口 + 设备不断流），但不打 seg
                # 标、不计完成度——它们不是有效语音，不应阻塞下一句推送；下段
                # flush 丢弃它们也不计入 dropped（无尾音截断）。
                # 2026-12-11 归属记账：is_voice 与 seg_id 用 _next_lip_frame
                # 持锁捕获的快照（同一次分配）——激活换段落在消费与产出之间
                # 时，本帧按旧段记账：打旧 seg_id 标（显示侧不计入新段）、
                # produced 也不递增（下方归属守卫），两侧口径一致。
                is_voice = _lip_idx < self._cur_lip_seg_total
                _same_seg = self._cur_lip_seg_id == self._seg_id
                audio_meta = {'audio': chunk, 'audio_start': bool(first),
                              'seg': is_voice and _same_seg,
                              'seg_id': self._cur_lip_seg_id}
                if is_voice and _same_seg:
                    self._seg_chunk_produced += 1
            else:
                # 句后 hold（nxt 越过 total）：保持收口口型显示，但向 DAC 喂
                # 等长静音块保活——批次六补全：句后 hold 此前返回 chunk=None
                # 致 audio_meta 为空、零推送，speech→idle 边界 player 缓冲跑
                # 空补零（欠载）。与句前 hold 对称处理；不计入 seg 完成度、
                # 不打 seg 标（时间线语义不变）。
                if self._seamless() and self._next_ready:
                    # 连续流接替：pending 已就绪、下段即将激活——不向 DAC 推
                    # 句后静音（渲染超前产出的 ~8 帧静音会先于下段播出，制造
                    # 段间缺口）。audio_meta=None 不入 prebuffer；player 靠上
                    # 段尾音垫底，下段首帧 chunk 紧随其后零缺口衔接。
                    audio_meta = None
                else:
                    audio_meta = {'audio': np.zeros(
                        16000 // self.target_fps, dtype=np.float32),
                        'audio_start': False}

        # 2026-11-23 音节内拖音修复：本帧 audio_meta 同时入音频预缓冲 FIFO，
        # 供 OutputStreamer 提前垫底（吸收软件时钟抖动）。idle 帧 audio_meta
        # 为 None（无音频段）不入队。
        # 2026-12-14 挂死根修（五案终审）：本 put 原为无 timeout——显示侧
        # _topup_audio 在 player 缓冲积压时（buffered≥target break）停止消费
        # FIFO → 本 put 满载永久等待=渲染线程死锁（实拍全线程栈定案：
        # _process_frame→audio_prebuffer.put→_not_full.wait 永挂；前四案
        # 无栈期极可能同根）。timeout 满载丢弃（40ms 音频小缺口 ≪ 全链死锁）。
        if audio_meta is not None and self.audio_prebuffer is not None:
            try:
                self.audio_prebuffer.put(audio_meta, timeout=0.04)
            except Exception:
                self._audio_prebuf_drops += 1  # 满载放弃（显示侧泄压兜底）

        # Load frame data (never blocks on batch I/O)
        # 2026-12-19 倒放预取根修（S1）：把播放方向传给预加载器——pingpong
        # 往返播放的倒放段此前恒按正方向预取刚播过的批次，每越过一个批次
        # 边界请求批都未加载（生产日志：93% 的 underrun 落在素材等待窗口）。
        character_data.ensure_loaded(video_idx, self._video_direction(total))
        self._track_depth_dips()
        # R7' 未就绪有限等待（2026-12-12 run2 批次，native F3：≤60ms 可中断——
        # 帧不在窗口且后台加载在途时等待加载完成；期间显示侧欠载重发兜底）
        _t_wait_0 = time.perf_counter()
        try:
            character_data.wait_for_frame(video_idx, timeout_s=0.06)
        except Exception:
            pass  # fail-open：等待失败走 get_frame 判定
        _wait_ms = (time.perf_counter() - _t_wait_0) * 1000.0
        timings['wait'] = _wait_ms
        # wait>10ms=本帧实际等了素材（系统性慢帧的直接现场）。限频打一条，
        # 带等待后的窗口/预取状态，定位素材供给为何没跟上 25fps。
        if _wait_ms > 10.0:
            now = time.perf_counter()
            if now - getattr(self, '_last_wait_log', 0.0) > 2.0:
                self._last_wait_log = now
                try:
                    rsn = character_data.miss_reason(video_idx)
                except Exception:
                    rsn = {}
                print(f"[WaitStall] {now - t_total_0:.0f}ms@帧头 wait={_wait_ms:.0f}ms "
                      f"state={rsn}", flush=True)

        # R1'' miss 判定前置（2026-12-12 深夜根修批）：**在音频消费之前**判定
        # 窗口命中——miss 则 chunk 留在 lip 队列不消费（音频指针不动=音频等
        # 口型，与 hold 帧语义同构）、静音 meta 保 DAC 节拍、重发上一帧。
        # 修复 run2 缺陷：判定后置导致 chunk 已入 prebuffer+pixel-only 跳过
        # pop=prebuffer 只进不出→audio_prebuffer.put 阻塞死锁（实播两连败）。
        if not character_data.peek_frame_ready(video_idx):
            with self._miss_lock:
                self._frame_miss_consecutive += 1
                miss_n = self._frame_miss_consecutive
            # 常驻 miss 原因分桶（与零副作用 peek 分离；FPS 行 fmiswhy 读）。
            try:
                character_data.record_miss(video_idx)
            except Exception:
                pass
            # REALFACE_BATCH_TIMING：每次连续 miss 簇的首帧打印一次原因（节流，
            # 不刷屏），定位周期性缺帧真因。
            if (os.environ.get('REALFACE_BATCH_TIMING', '0') == '1'
                    and miss_n == 1):
                try:
                    rsn = character_data.miss_reason(video_idx)
                    print(f"[MissReason] {rsn}")
                except Exception:
                    pass
            # 静音保活 meta（与 hold 帧同构——音频等口型；无 seg 标不计完成度）
            silent_meta = {'audio': np.zeros(16000 // self.target_fps,
                                            dtype=np.float32),
                           'audio_start': False}
            if self.audio_prebuffer is not None:
                try:
                    self.audio_prebuffer.put(silent_meta, timeout=0.04)
                except Exception:
                    pass  # 满载放弃（静音可丢——不影响有效语音）
            # 重发上一帧（饱和 ≥8 后纯静音拍——显示侧 _last_sent 兜底）
            if miss_n < 8 and self.frame_buffer is not None:
                # numpy 数组禁 or 真值（实播实锤：ndarray or→ValueError→熔断停产）
                resend = (self._last_rendered_frame if self._last_rendered_frame is not None
                          else self._last_idle_frame)
                if resend is not None:
                    try:
                        self.frame_buffer.put(resend, meta=silent_meta,
                                              timeout=0.04)
                        with self._miss_lock:
                            self._frame_miss_resends += 1
                    except Exception:
                        pass  # 满载放弃（native F2）
            timings['total'] = (time.perf_counter() - t_total_0) * 1000.0
            self._record_timings(timings)
            return

        orifra, cropped, meta, facemark, pre_mask = character_data.get_frame(video_idx)

        # R1'' 二线降级（罕见竞态：peek 命中后窗口切换）——get_frame miss 时
        # chunk 已消费：单帧静音回退（40ms，可听感极小）+重发上一帧。
        if orifra is None or cropped is None:
            with self._miss_lock:
                self._frame_miss_resends += 1
                self._frame_miss_consecutive += 1
            try:
                character_data.record_miss(video_idx)
            except Exception:
                pass
            silent_meta = {'audio': np.zeros(16000 // self.target_fps,
                                            dtype=np.float32),
                           'audio_start': False}
            if (self.audio_prebuffer is not None
                    and self.frame_buffer is not None):
                try:
                    self.audio_prebuffer.put(silent_meta, timeout=0.04)
                except Exception:
                    pass
                # numpy 数组禁 or 真值（实播实锤：ndarray or→ValueError→熔断停产）
                resend = (self._last_rendered_frame if self._last_rendered_frame is not None
                          else self._last_idle_frame)
                if resend is not None:
                    try:
                        self.frame_buffer.put(resend, meta=silent_meta,
                                              timeout=0.04)
                    except Exception:
                        pass
            timings['total'] = (time.perf_counter() - t_total_0) * 1000.0
            self._record_timings(timings)
            return

        # 画外音直通（无人脸帧 / 口型推理关闭）：跳过生成器/视线/修复/合成全套
        # GPU 推理，原帧直出。音频 chunk 已挂 frame_meta（帧锁定出声不受影响）
        # ——切到无人脸素材时不再报错，也不再空烧 GPU（口型系数无处可贴）。
        # 判定口径：预处理对未检出人脸的帧写全 NaN 关键点，任一 NaN 即视为
        # 本帧无脸（与 compositor 的 NaN 拒绝口径一致）。
        # AUTO-5 遮挡掩码：NaN 之外再叠加加载期算好的「几何伪合法」帧（dlib
        # 对遮挡脸脑补关键点 → 生成器画假嘴）——查表 bool，零新增每帧分配。
        facemark_nan = (facemark is None or bool(np.isnan(facemark).any()))
        face_trusted = (not facemark_nan) and (
            character_data.is_face_trusted(video_idx)
            if hasattr(character_data, 'is_face_trusted') else True)
        if self.lip_mode == 'off' or not face_trusted:
            t_put_0 = time.perf_counter()
            t_ccomp_0 = time.perf_counter()
            out_frame = self._composite_out(orifra)
            timings['ccomp'] = (time.perf_counter() - t_ccomp_0) * 1000.0
            if lip_result is None:
                self._last_idle_frame = out_frame  # P3 静音填充：闭口帧缓存
            if self.frame_buffer is not None:
                try:
                    if not self.frame_buffer.put(out_frame, meta=audio_meta,
                                                 timeout=0.04):
                        self._frame_put_drops += 1
                except Exception:
                    self._frame_put_drops += 1
            self._last_rendered_frame = out_frame  # R1' 句中重发像素源（产线自持）
            self._reset_miss_streak()
            timings['put'] = (time.perf_counter() - t_put_0) * 1000.0
            timings['total'] = (time.perf_counter() - t_total_0) * 1000.0
            self._record_timings(timings)
            self._frame_index += 1
            return

        # Generator inference — output stays ON GPU (CHW BGR uint8) so face
        # repair can run GPU-inline (IOBinding, zero copy). Single GPU->CPU
        # download happens once, after repair, below.
        # Pristine 256 crop (GAZE_TIMING_PLAN T1/X1): the decode-time copy of
        # the orifra crop region — blend base (fixes the loop-wrap mouth
        # drift) AND the 'ori' eye source. None → blend uses prepare_crop's
        # own crop and the ori-mode gaze skips this frame's paste.
        pristine = None
        if self.compositor is not None:
            pristine = character_data.get_pristine_crop(video_idx, orifra, meta)

        rendered_gpu_chw = None
        t_gen_0 = time.perf_counter()
        rendered_c = None
        if self.model_manager is not None and cropped is not None and alpha_D_lip is not None:
            # GPU 渲染互斥（挂死根修实验）：gen graph replay 段
            with self._gpu_render_lock:
                rendered = self.model_manager.infer_frame(cropped, alpha_D_lip, cropped)
            rendered_c = rendered.clamp(-1, 1)

            # Gaze correction — 单调用点，repair 之前（GAZE_TIMING_PLAN 最终门
            # 裁决 2：全脸统一修复）。两种 eye_source 的差异只剩眼源张量：
            #   'rendered' = legacy Route C'（自纠正，整体门控，逐位现状/U11）
            #   'ori'      = 原生眼贴回 rendered（调用不受门控/ENG F2，生成段
            #                受 _gaze_allowed）——纠正后的整脸随后进 GPEN，
            #                眼与嘴鼻获得同一遍修复锐化。
            if self.gaze_corrector is not None:
                gaze_frame = character_data.get_gaze_frame(video_idx) \
                    if hasattr(character_data, 'get_gaze_frame') else None
                if self.gaze_corrector.eye_source_mode == 'rendered':
                    if self._gaze_allowed():
                        t_gaze_0 = time.perf_counter()
                        # GPU 渲染互斥：gaze graph replay 段
                        with self._gpu_render_lock:
                            rendered_c = self.gaze_corrector.correct(
                                rendered_c[0], rendered_c[0], facemark, gaze_frame).unsqueeze(0)
                        timings['gaze'] = (time.perf_counter() - t_gaze_0) * 1000.0
                elif pristine is not None:
                    t_gaze_0 = time.perf_counter()
                    try:
                        # uint8 BGR HWC → GPU 端转换+归一化（2026-12-17 gpre
                        # 8ms 定案：cv2.cvtColor/astype/transpose 的 CPU 链
                        # 被 GIL 争抢放大到 8ms——改为 H2D 直传 uint8 原图
                        # （小拷贝），BGR→RGB/归一化/CHW 全部 GPU 端 CUDA op
                        # ——CPU 段 ~1ms，gpre 归零级）
                        t_gpre_0 = time.perf_counter()
                        eye_source = torch.from_numpy(
                            np.ascontiguousarray(pristine)
                        ).to(self.model_manager.device)
                        eye_source = (eye_source.flip(2).float() / 127.5 - 1.0
                                      ).permute(2, 0, 1).contiguous()
                        timings['gpre'] = (time.perf_counter() - t_gpre_0) * 1000.0
                        # GPU 渲染互斥：ori-mode gaze graph replay 段
                        # （H2D 上传+correct 一起入锁——保证 eye_source 生产
                        # 与消费在 GPU 串行段内连续完成）
                        with self._gpu_render_lock:
                            corrected = self.gaze_corrector.correct(
                                eye_source, rendered_c[0], facemark, gaze_frame,
                                generate=self._gaze_allowed())
                            rendered_c = corrected.unsqueeze(0)
                    except Exception as e:
                        # 降级链：该帧维持 Generator 眼（corrector 内部异常
                        # 由其自计数，此处只计转换/上传侧，首帧打栈）。
                        self.gaze_corrector.error_skips += 1
                        if self.gaze_corrector.error_skips == 1:
                            import traceback
                            print(f"[RenderLoop] ori-mode gaze failed ({e}); "
                                  f"frame keeps rendered eyes. Traceback (once):")
                            traceback.print_exc()
                    timings['gaze'] = (time.perf_counter() - t_gaze_0) * 1000.0

            rendered_post = (rendered_c[0] * 127.5 + 127.5).to(torch.uint8)
            rendered_gpu_chw = rendered_post[[2, 1, 0], :, :].contiguous()
        if 'gaze' not in timings:
            timings['gaze'] = 0.0
        timings['gen'] = (time.perf_counter() - t_gen_0) * 1000.0

        # CPU prep: resolve mask and resize ori crop for blending.
        t_comp_0 = time.perf_counter()
        prepared_crop = None
        mask_256 = None
        if self.compositor is not None and facemark is not None:
            mask_256 = self._resolve_mask(facemark, pre_mask)
            prepared_crop = self.compositor.prepare_crop(orifra, meta)
            if prepared_crop is not None and pristine is not None:
                # X1: blend against the pristine 256 crop instead of the
                # blend-mutated orifra buffer — the paste-back base no longer
                # drifts across loop wraps.
                prepared_crop = (pristine, prepared_crop[1])
        timings['comp'] = (time.perf_counter() - t_comp_0) * 1000.0

        # Face repair — 整脸统一处理（GAZE_TIMING_PLAN 最终门裁决 2）：视线
        # 纠正后的眼睛随整脸一起进 GPEN，眼与嘴鼻获得同一遍修复锐化。
        # （GPEN 为保结构修复网——legacy rendered 模式数周生产验证纠正方向
        # 经修复保留。）
        t_repair_0 = time.perf_counter()
        # repair_available=构造期一次性只读锁存（CUDA EP 真激活才 True）；
        # getattr 默认 True 兼容嵌入方替身。EP 失效时此处真正短路，配合
        # FaceRepair 内部锁存使修复帧路径完全不可达（不再逐帧 CPU/重试）。
        if (self.face_repair is not None and rendered_gpu_chw is not None
                and self._repair_allowed()
                and getattr(self.face_repair, 'repair_available', True)):
            # GPU-inline: tensor in, tensor out; no numpy round trip.
            # ORT 串行锁（2026-12-16 傍晚 G4 精化——18:26 挂死栈顶=
            # run_with_iobinding 与推线 torch 并发竞态）：acquire 带 0.06s
            # 超时——推线 infer_lip 持锁窗口排队有界；超时跳过 repair 该帧
            # 直出（无修复，画质轻微损失）——产线永不因锁停摆（挂死/尾部
            # 双防；超时计数 ors 观测面）。
            if self._ort_lock.acquire(timeout=0.06):
                try:
                    rendered_gpu_chw = self.face_repair.repair_gpu(rendered_gpu_chw)
                finally:
                    self._ort_lock.release()
            else:
                self._repair_lock_skips += 1  # 锁忙超时——该帧无修复直出
        timings['repair'] = (time.perf_counter() - t_repair_0) * 1000.0

        # Single GPU->CPU download of the (optionally repaired) render.
        # 2026-12-16 尾部盲区显性化：同步 D2H（.cpu() 是 stall 点——等 GPU
        # 流排空+跨 PCIe 拷贝）原无计时，d2h 计时补盲。
        rendered_np = None
        if rendered_gpu_chw is not None:
            t_d2h_0 = time.perf_counter()
            rendered_np = rendered_gpu_chw.permute(1, 2, 0).cpu().numpy()
            timings['d2h'] = (time.perf_counter() - t_d2h_0) * 1000.0

        # Composite mouth onto original frame
        # 2026-12-16 尾部盲区显性化：blend（256 贴回原帧 CPU 段）原无计时。
        if self.compositor is not None and rendered_np is not None and mask_256 is not None:
            t_blend_0 = time.perf_counter()
            composited = self.compositor.blend(orifra, rendered_np, mask_256, prepared_crop)
            timings['blend'] = (time.perf_counter() - t_blend_0) * 1000.0
        else:
            composited = orifra

        # Frame meta: the audio chunk rides the frame — the OutputStreamer
        # pushes it at display time (frame-locked sync; no wall clock).
        frame_meta = audio_meta

        # Push into the output buffer (blocking when full — backpressure)
        # 2026-12-14 挂死根修同款护栏：满载 timeout 丢弃（显示侧 40ms/tick
        # 消费 1 帧——正常永不满载；显示侧停滞时丢帧远优于渲染线程死锁）
        # 2026-12-16 尾部盲区显性化：_composite_out（画布合成 CPU 段）原
        # 无计时——p95 尾部帧 ~60ms 中 ~8-10ms 未归账（40% CUDA 利用率
        # 实证瓶颈非 GPU 算力而是串行流水线 CPU 段），ccomp 计时补盲。
        t_ccomp_0 = time.perf_counter()
        composited = self._composite_out(composited)
        timings['ccomp'] = (time.perf_counter() - t_ccomp_0) * 1000.0
        if lip_result is None:
            self._last_idle_frame = composited  # P3 静音填充：闭口帧缓存
        t_put_0 = time.perf_counter()
        if self.frame_buffer is not None:
            try:
                if not self.frame_buffer.put(composited, meta=frame_meta,
                                             timeout=0.04):
                    self._frame_put_drops += 1
            except Exception:
                self._frame_put_drops += 1
        self._last_rendered_frame = composited  # R1' 句中重发像素源（产线自持）
        self._reset_miss_streak()
        timings['put'] = (time.perf_counter() - t_put_0) * 1000.0

        timings['total'] = (time.perf_counter() - t_total_0) * 1000.0
        self._record_timings(timings)

        self._frame_index += 1

    def _resolve_mask(self, facemark, precomputed_mask):
        """Resolve mask via compositor or return precomputed."""
        if precomputed_mask is not None:
            return precomputed_mask
        if self.compositor is not None:
            return self.compositor._resolve_mask(facemark, None)
        return None

    def _composite_out(self, frame):
        """统一出帧出口（R-eng11①：直通与 blend 两口均改道——2026-10-27 画面输出批次）。

        canvas_compositor 缺省（显式 --no-composite）：原帧直出，行为与
        分叉前逐字节一致。合成层在场但 disabled（构造失败占位/自动旁路）：
        fit_fallback 保底适配到画布尺寸——虚拟摄像头设备分辨率不随素材原生
        尺寸漂移（2026-12-24 显示画面批次，AUTO-10 调查病灶路径根修）；
        适配失败在 fit_fallback 内部末级直出。合成异常在 compositor 内部
        降级并计数（R-eng11④），不进本循环的逐帧熔断（降级语义=适配而非停线）。
        """
        comp = getattr(self, 'canvas_compositor', None)
        if comp is None:
            return frame
        if not comp.enabled:
            return comp.fit_fallback(frame)
        try:
            with self._segment_lock:
                seg = (self._character_data.current_segment
                       if self._character_data is not None else None)
            return comp.apply(frame, seg)
        except Exception as e:
            print(f"[RenderLoop] 画布合成外层异常（直出）: {e}")
            return frame

    def _repair_allowed(self) -> bool:
        """Whether face repair may run on this frame.

        'off': never (runtime hot switch may set this while the FaceRepair
        model stays constructed — the gate, not the model, is what turns).
        'on': every frame. 'adaptive': only while the output buffer has
        headroom (production comfortably ahead of consumption) — the
        ~9ms synchronous GPU wait is unaffordable otherwise.
        """
        if self.face_repair_mode == 'off':
            return False
        if self.face_repair_mode != 'adaptive':
            return True
        if self.frame_buffer is None:
            return True
        if self.frame_buffer.depth >= self.REPAIR_MIN_BUFFER:
            return True
        # 门控防抖（S5）：浅跌带内的瞬时下探不关门（连续帧数有上限）
        return (getattr(self, '_gate_hysteresis', False)
                and 0 < getattr(self, '_dip_repair_frames', 0)
                <= self.GATE_DIP_MAX_FRAMES)

    def _gaze_allowed(self) -> bool:
        """Whether gaze correction may run on this frame (adaptive mode).

        'off': never (runtime hot switch may set this while the corrector
        stays constructed). 'on': every frame. 'adaptive': gaze costs
        ~10.6ms/frame of GPU work（2026-12-10 修正：原 docstring「~2-3ms」
        为过时估计，S1 实测 p50=10.6ms）; adaptive 门用 _gaze_min_buffer
        （默认 4）与 repair 门（REPAIR_MIN_BUFFER=6）分离——深度 4-5 时
        生产 ≈22.8ms<40ms 消费间隔自持，句中 4-5 震荡与段首脆弱区不再
        关门（M2/M3 收敛）。段首宽限（armed）期间强制放行；深度达标
        （≥REPAIR_MIN_BUFFER）或帧数兜底耗尽后清宽限、落本门。
        """
        if self.gaze_mode == 'off':
            return False
        if self.gaze_mode != 'adaptive':
            return True
        if self.frame_buffer is None:
            return True
        # 段首宽限（批次五：宽限至深度重建）：flush 后深度从 0/低位重建，
        # 固定 N 帧宽限无法覆盖深度爬升期——期间每帧退回未修正眼（用户实
        # 测段首视线回退）。armed 期间强制放行；深度达标（≥REPAIR_MIN_BUFFER）
        # 或帧数兜底耗尽后回归深度门控（GPU 余量保护语义不丢）。
        if self._gaze_grace > 0:
            self._gaze_grace_max -= 1
            if (self.frame_buffer.depth >= self.REPAIR_MIN_BUFFER
                    or self._gaze_grace_max <= 0):
                self._gaze_grace = 0
            return True
        # T3a：仅此处（grace 清除后的放行线）改用 _gaze_min_buffer；
        # 上方清除条件维持 REPAIR_MIN_BUFFER 不动（M2 叙事前提）。
        # T3c gzoff：adaptive 门拒绝帧计数（off 帧在上方已 return，不计）。
        if self.frame_buffer.depth >= self._gaze_min_buffer:
            allowed = True
        else:
            # 门控防抖（S5）：浅跌带内的瞬时下探不关门（连续帧数有上限）
            allowed = (getattr(self, '_gate_hysteresis', False)
                       and 0 < getattr(self, '_dip_gaze_frames', 0)
                       <= self.GATE_DIP_MAX_FRAMES)
        if not allowed:
            self._gaze_gate_offs += 1
        return allowed

    def _maybe_frame_drop_tick(self) -> None:
        """R6' 最小降帧机制迟滞判定（native F1/F7 定案，2026-12-12 run2 批次）。

        进入：buffer 深度 <4 持续 ≥2s；恢复：≥6 持续 ≥5s。全捕获（E1）。
        FrameBuffer 深度=消费侧剩余（产线 put 满=8 满、消费后低）——低水位
        即产线追不上消费。降帧=每拍跳过视觉产帧换产线余量恢复。"""
        try:
            depth = self.frame_buffer.depth if self.frame_buffer is not None else 8
            now = self._clock()
            if not self._frame_drop_active:
                if depth < 4:
                    if self._frame_drop_since is None:
                        self._frame_drop_since = now
                    elif now - self._frame_drop_since >= 2.0:
                        self._frame_drop_active = True
                        self._frame_recover_since = None
                        print(f"[RenderLoop] 降帧档位激活（buffer<4 持续 2s）——"
                              "平滑降质保音频节拍（R6' native F1）")
                else:
                    self._frame_drop_since = None
            else:
                if depth >= 6:
                    if self._frame_recover_since is None:
                        self._frame_recover_since = now
                    elif now - self._frame_recover_since >= 5.0:
                        self._frame_drop_active = False
                        self._frame_drop_since = None
                        self._frame_recover_since = None
                        print("[RenderLoop] 降帧档位恢复（buffer≥6 持续 5s）")
                else:
                    self._frame_recover_since = None
        except Exception as e:
            self._last_error = f"frame_drop: {type(e).__name__}: {e}"

    def _reset_miss_streak(self) -> None:
        """R1'：产帧成功帧复位连续 miss 计数（饱和兜底模式恢复入口）。"""
        with self._miss_lock:
            if self._frame_miss_consecutive:
                self._frame_miss_consecutive = 0

    def _record_timings(self, timings: dict):
        """Append timings to rolling histogram."""
        with self._timing_lock:
            for k, v in timings.items():
                # 2026-12-16 P0 回归修复：setdefault 容纳动态 key（d2h/
                # blend/ccomp 等后续新增段）——预初始化遗漏即每帧 KeyError
                # （渲染主循环 frame error 熔断，实拍 500+ 实证）。
                self._timings.setdefault(k, []).append(v)
                if len(self._timings[k]) > self._timing_window:
                    self._timings[k].pop(0)
        # 劣化检测器 gen 样本采集（T1；E1 全捕获，锁外轻量 append）
        det = self.degrade_detector
        if det is not None and 'gen' in timings:
            try:
                det.record_gen(float(timings['gen']))
            except Exception:
                pass

    @property
    def runtime_s(self) -> float:
        """服务运行秒数（/status runtime_s 数据源；additive-only 契约）。"""
        return time.perf_counter() - self._runtime_started_at

    def _on_status_tick(self, depth: int, mode: str) -> None:
        """FPS 5s 节拍挂点：检测器采样+评估+B 层周期维护（2026-12-10 四层方案）。

        E1 全捕获：本方法任何异常仅打印隔离，绝不进 _process_frame 的帧错误
        断路器（防检测链路故障误熔断渲染线程）。本 tick 本身运行在两帧之间=
        天然帧边界；维护由检测器 maybe_maintain 内部门控（间隔/深度≥6/空转
        跳过/gc 护栏），完成后回灌 note_empty_cache_done（C2 接线）。
        旧「空闲窗口 empty_cache 试验位」已退役（c3'：忙直播无空闲窗口，
        前批 F2 死锁根因）。
        """
        try:
            det = self.degrade_detector
            if det is None:
                return
            det.record_fps_sample(int(depth))
            det.check()
            # R6 pristine 采样（native F-6：5s tick 读 CharacterDataPack 累计
            # 计数——服务端内部计算增速，深夜零推送期不再是盲区）
            try:
                cd = getattr(self, '_character_data', None)
                if cd is not None:
                    det.record_pristine_sample(int(getattr(cd, 'pristine_fallbacks', 0)))
            except Exception:
                pass
            # R4'' underrun 累计采样（主判据——增速对齐用户感知）
            try:
                if self.output_streamer is not None:
                    det.record_underrun_sample(int(self.output_streamer.underruns))
            except Exception:
                pass
            # T2 在途门（Eng F2）：推理占用 GPU 时维护顺延一拍（maintain_defers）
            det.maybe_maintain(int(depth),
                               inference_busy=self._push_inference_busy)
        except Exception as e:
            print(f"[DegradationDetector] status tick 异常（E1 隔离）: {e}")

    def _timing_summary(self) -> str:
        """Return p50/p95/p99 summary string for the last frames.

        2026-12-25 exit=52 根修：读端容错——固定 key 列表中的键可能尚未
        写入过（gaze=off 启动 → 'gpre' 永不写），直取下标曾 KeyError
        杀死渲染线程（Thread-7）→ 产帧停滞 → T1 看门狗 os._exit(52)。
        未写入键静默跳过；任何 key 都不允异常逃出 _run 的 5s 节拍段。"""
        import numpy as np
        with self._timing_lock:
            if not self._timings.get('total'):
                return ""
            parts = []
            for key in ['gen', 'wait', 'gaze', 'gpre', 'comp', 'repair', 'd2h',
                        'blend', 'ccomp', 'put', 'total']:
                vals = self._timings.get(key)
                if not vals:
                    continue
                p50, p95, p99 = np.percentile(vals, [50, 95, 99])
                parts.append(f"{key}=p50:{p50:.1f}/p95:{p95:.1f}/p99:{p99:.1f}ms")
            return " ".join(parts)

    def _arm_gaze_grace(self) -> None:
        """段首视线修正宽限重臂（flush 双路径调用；语义见 _gaze_allowed 注释）。"""
        self._gaze_grace = 1
        self._gaze_grace_max = 150

    def _flush_buffer(self, reset_displayed: bool = False,
                      keep_seg: bool = False) -> None:
        """Stage a frame-buffer drain for execution at the next frame head.

        Args:
            reset_displayed: True 时帧头 flush 后一并 reset_seg_displayed
                (leftover=0)。仅音频段切换/打断激活应传 True（段换了，上段
                displayed 须清零）；纯画面素材切换（switch_segment）传 False
                （音频段未换，displayed 须继续累计）。T11 修复 T5 回归：T5
                曾把 reset 无条件放在通用 flush 路径，导致画面切换误清当前
                段 displayed → 客户端 seg_done 超时 → 下段 flush 丢尾音。
            keep_seg: True 时帧头 flush 走 flush_keep_seg（仅清 hold/idle 尾
                帧，保留 seg 语音帧继续播）。仅画面素材切换（switch_segment）
                传 True——不换音频段，当前段尾音不能丢（T12 B 类截断根修）。
                音频段切换/打断激活传 False（默认），走 flush_for_new_audio
                全清（让位语义）。

        2026-11-23 显示序时钟：flush 必须与 _flushed_frames 记账原子地发生在
        渲染线程两帧之间。若在 API/HTTP 线程直接 flush：正处于渲染中的帧
        （idx 已按 flush 前基线算好）会在 flush 后完成入队并幸存显示，其实际
        显示序位置比 idx 落后 Q_flush 帧 → 体态前跳 Q 帧。渲染线程帧头执行时
        不存在 in-flight 帧（上一帧已入队被丢弃、本帧 idx 在 flush 之后计算）
        → 显示序位置与实际显示严格一致。audio_prebuffer FIFO 同步排空（拖音
        修复语义），并保证新段首帧 chunk 在清空之后才入队。连续流（seamless
        cont）不经过此路径——不 flush，位置自然连续。
        """
        self._pending_frame_flush = True
        self._pending_flush_reset_displayed = bool(reset_displayed)
        self._pending_flush_keep_seg = bool(keep_seg)

    def _do_frame_flush(self) -> None:
        """Execute the staged frame-buffer drain (render thread, frame head).

        MUST run before the frame's video_idx computation — see
        _flush_buffer / _video_pos.
        """
        if not self._pending_frame_flush:
            return
        self._pending_frame_flush = False
        # T11：消费 reset 标志（仅段切换/打断激活为真），画面切换为假。
        _do_reset = self._pending_flush_reset_displayed
        self._pending_flush_reset_displayed = False
        # T12：消费 keep_seg 标志（画面切换为真，保留 seg 语音帧）。
        _keep_seg = self._pending_flush_keep_seg
        self._pending_flush_keep_seg = False
        if self.frame_buffer is not None:
            # 诊断（2026-11-30 截断根因定位）：flush 前后快照 buffer 深度与
            # 段完成度，判定 dropped>0 时是 displayed 虚高（报告播完但 buf
            # 仍有 seg 帧）还是 total/produced 偏小。仅 dropped>0 打印。
            _pre_buf = getattr(self.frame_buffer, '_size', -1)
            # T12：画面切换(keep_seg)走 flush_keep_seg 保留语音帧不丢尾音；
            # 段切换/打断走 flush_for_new_audio 全清（让位语义）。
            if _keep_seg:
                dropped = self.frame_buffer.flush_keep_seg()
            else:
                dropped = self.frame_buffer.flush_for_new_audio()
            # 显示序时钟记账：被丢弃的帧永不显示，计入累计丢弃，使下一帧
            # 体态位置严格接续最后显示帧（零跳变）。
            self._flushed_frames += self.frame_buffer.last_flush_total
            if dropped:
                _os = self.output_streamer
                _disp = (_os.seg_displayed_count()
                         if _os is not None else -1)
                _leftover = (getattr(_os, '_seg_displayed_leftover', -1)
                             if _os is not None else -1)
                _post_buf = getattr(self.frame_buffer, '_size', -1)
                print(f"[RenderLoop] Flushed {dropped} unplayed speech frames | "
                      f"seg#{self._seg_id} displayed={_disp}/{self._seg_chunk_total} "
                      f"produced={self._seg_chunk_produced} leftover={_leftover} "
                      f"pre_buf={_pre_buf} post_buf={_post_buf}")
            # T5（2026-11-30 截断根修）+ T11（2026-11-30 回归修复）：flush 后
            # 仅当 reset 标志为真（音频段切换/打断激活）才 reset displayed；
            # 纯画面切换（switch_segment）标志为假，当前段 displayed 继续累计。
            # reset 与 flush 原子化执行，消除 reset→帧头 flush 窗口内
            # OutputStreamer 消费上段残留帧导致的下段 displayed 虚高竞态。
            if _do_reset and self.output_streamer is not None:
                # 归属记账（2026-12-11）：切换计数段到本段——flush 后上段残留
                # 帧已清空，残余竞态帧按旧 seg_id 也不再计入（双保险）。
                self.output_streamer.reset_seg_displayed(
                    leftover=0, seg_id=self._seg_id)
        # 拖音修复语义：段切换同步排空音频预缓冲 FIFO，防旧段垫底音频在新段
        # 激活后外泄；新段首帧 chunk 在本帧头之后才入队（_next_lip_frame 消费
        # 在 flush 之后）。
        if self.audio_prebuffer is not None:
            self.audio_prebuffer.flush()

    def get_idle_frame(self) -> Optional[np.ndarray]:
        """P3 静音填充供给（OutputStreamer.set_idle_frame_provider 消费）。

        无音频段在播（_lip_coeffs=None——flush 后空闲/句后 hold 期满）时
        返回最近产出的闭口 idle 帧；音频段在播返回 None（streamer 维持
        _last_sent 重发语义，口型连续）。异常自守不抛。"""
        try:
            if self._lip_coeffs is not None:
                return None
            return self._last_idle_frame
        except Exception:
            return None

    @property
    def frame_index(self) -> int:
        """Get current frame index."""
        return self._frame_index
