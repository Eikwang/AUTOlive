"""Character data pack for loading and managing preprocessed video frames.

Batched sliding-window preload design:
    Frames are preloaded in batches of BATCH_SIZE. A sliding window of two
    batches is maintained: the current batch is being rendered while the
    next batch is loaded in a background thread.

    Timing contract (critical for stable 25fps):
    - The preload of batch N+1 starts the moment batch N becomes current
      (NOT when the render reaches 90% of batch N). This gives the preloader
      the ENTIRE batch duration (~4s at 25fps for 100 frames) to load the
      next ~0.5s of work.
    - JPEG decoding is parallelized across a thread pool (cv2.imread
      releases the GIL), so the preload thread does not starve the render
      thread or the audio callback.
    - The render thread NEVER performs a synchronous batch load: if the
      requested frame is outside the window, a background load is started
      and get_frame() falls back to a single-frame disk read (~25ms).

Directory structure:
    <character_dir>/
    ├── orifra/<segment_name>/     # Original frames 1080p (JPEG)
    ├── count/<segment_name>/      # Cropped frames 256x256 (JPEG)
    ├── metadata/<segment_name>.npy  # Crop coordinates (structured array)
    ├── facemark/<segment_name>.npy  # 68 landmark points (N, 68, 2) float32
    └── checkpoint/
        ├── audio2lip.pt          # Audio2Lip model weights
        └── new.pt               # Generator model weights
"""
import collections
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Tuple, List, Optional

import numpy as np
import cv2
import torch

from realtime_serve.occlusion import compute_face_validity_mask


def _transfer_crops_to_device(crop_tensor: torch.Tensor, device: str,
                              chunk_size: int) -> torch.Tensor:
    """Move crops to the device in bounded chunks (~8MB each) so one large
    transfer cannot monopolize the CUDA context and stall render kernels."""
    chunks = []
    for i in range(0, crop_tensor.shape[0], chunk_size):
        chunks.append(crop_tensor[i:i + chunk_size].to(device))
    return chunks[0] if len(chunks) == 1 else torch.cat(chunks, dim=0)


def extract_pristine_crop(orifra: np.ndarray, meta) -> Optional[np.ndarray]:
    """Extract the 256x256 pristine crop region from an orifra frame.

    Replicates MouthCompositor.prepare_crop's clamp geometry (x/y clamped to
    frame bounds, padded when the crop runs past an edge) so the result lives
    in the SAME 256 space as the count crops / facemark. Returns a FRESH array
    (cv2.resize always allocates) — callers may mutate orifra afterwards
    without aliasing this crop (GAZE_TIMING_PLAN F5).
    """
    crop_x = float(meta['crop_x'])
    crop_y = float(meta['crop_y'])
    crop_size = float(meta['crop_size'])
    if crop_size <= 0:
        return None
    size = int(round(crop_size))
    if size <= 0:
        return None
    x1, y1 = int(round(crop_x)), int(round(crop_y))
    x2, y2 = x1 + size, y1 + size
    x1c, y1c = max(0, x1), max(0, y1)
    x2c = min(orifra.shape[1], x2)
    y2c = min(orifra.shape[0], y2)
    if x2c - x1c <= 0 or y2c - y1c <= 0:
        return None
    crop = orifra[y1c:y2c, x1c:x2c]
    if crop.shape[0] < size or crop.shape[1] < size:
        padded = np.zeros((size, size, 3), dtype=np.uint8)
        padded[y1c - y1:y1c - y1 + crop.shape[0],
               x1c - x1:x1c - x1 + crop.shape[1]] = crop
        crop = padded
    return cv2.resize(crop, (256, 256), interpolation=cv2.INTER_LINEAR)


class BatchPreloader:
    """Batched sliding-window preloader for video frames.

    Maintains a window of two batches. The batch after the current one is
    always being preloaded in the background (wrap-aware at segment end).

    Memory layout (BATCH_SIZE=100):
        orifra frames: CPU numpy arrays (100 x ~11MB = ~1.1GB per batch)
        crop tensors:  GPU float32 (100 x 786KB = ~79MB per batch)
    """

    BATCH_SIZE = 100   # frames per batch
    NUM_BATCHES = 2    # window = current + next

    # R2' decode pool 并行度（2026-12-12 run2 批次）：env REALFACE_DECODE_WORKERS
    # 2026-12-14 卡顿根修：默认 2→4——R7' 切换预热（prefetch batch 0=100 帧）
    # 与句长窗口竞速（2-4s 句长 vs 2 线程解码 1.5-3s）临界失败=每 ~3 句一次
    # 切换后素材 miss 窗口（0.4s 画面定格=用户感知卡顿，22min 实拍 fmis
    # 每次切换 +8~11 实证）；4 线程解码耗时减半（峰值暂存 4×11MB=44MB 可接受）
    # 可调（N=1/2/4 峰值内存实测表——单帧 1440x2560 BGR ≈11MB/帧暂存；
    # 默认 N=2 起步——8 worker 峰值 ~88MB 暂存在磁盘慢/内存压力场景与文件缓存
    # 争抢，N=2 =22MB 换批次加载时间换内存余量；实施期实测后可回调）。
    _DECODE_WORKERS = int(str(os.environ.get('REALFACE_DECODE_WORKERS', '4')).strip() or '4') or 4
    # Max frames per CPU->GPU transfer. Small chunks (~8MB) interleave with
    # render-loop kernels instead of one 79MB burst monopolizing PCIe/L2 —
    # measured as a contributor to gen p99 spikes (60-120ms).
    _TRANSFER_CHUNK = 10

    # 2026-12-14 周期性卡碟调查：批次预取在线计时遥测（默认关，零行为影响）。
    # REALFACE_BATCH_TIMING=1 时每个后台批次打印三阶段耗时 + 边界未就绪计数，
    # 用于定位"离线解码 ~0.34s/批≪4s 预算、在线却每 ~4-5s 边界 miss 7 帧"的
    # 真因（加载被在线竞争拖慢 / 预取被跳过 / 段切换 reset / swap 空洞）。
    _BATCH_TIMING = (os.environ.get('REALFACE_BATCH_TIMING', '0') == '1')

    def __init__(self, segment_cache: dict, device: str = 'cuda',
                 compositor=None):
        """Initialize BatchPreloader.

        Args:
            segment_cache: Reference to CharacterDataPack._segment_cache
            device: Device for crop tensors
            compositor: MouthCompositor instance for mask precomputation
        """
        self._segment_cache = segment_cache
        self._device = device
        self._compositor = compositor

        # Batch buffers: [batch_slot][frame_offset] = data
        # Two slots for double-buffering
        self._orifra_bufs: List[Optional[List[np.ndarray]]] = [None, None]
        self._crop_bufs: List[Optional[torch.Tensor]] = [None, None]  # [B, 3, 256, 256]
        self._mask_bufs: List[Optional[List[np.ndarray]]] = [None, None]  # precomputed masks
        self._facemark_bufs: List[Optional[List[np.ndarray]]] = [None, None]  # stored facemark for mask recompute
        # Pristine 256 crop per frame ((256,256,3) BGR uint8, GAZE_TIMING_PLAN T1):
        # decoded ONCE at batch load from the untouched orifra JPEG — blend()
        # writes the composited result into the orifra buffer in place, so the
        # eye-source for gaze correction must come from a copy that blend can
        # never reach (loop-wrap double-render would otherwise stack gaze
        # corrections, ENG A-3 / GAZE_TIMING_PLAN F5).
        self._pristine_bufs: List[Optional[List[np.ndarray]]] = [None, None]

        # Each batch's start frame index
        self._batch_starts: List[int] = [-1, -1]

        # Which slot is "current" (0 or 1)
        self._current_slot: int = 0

        # Current segment name
        self._segment: Optional[str] = None

        # Preload thread control
        self._preload_thread: Optional[threading.Thread] = None
        self._preload_lock = threading.Lock()
        self._preload_done = threading.Event()
        self._preload_target_start: int = -1
        self._preload_target_slot: Optional[int] = None

        # State lock: serializes ensure_loaded decisions from the render
        # thread and API threads (segment switch / prefetch).
        self._state_lock = threading.Lock()

        # Generation counter: bumped on reset(); in-flight workers discard
        # their results if the generation changed (segment switched away).
        self._gen = 0

        # Mask epoch (M18): bumped by invalidate_masks() when a paste-back
        # setting changes (e.g. eyes_enabled). In-flight batch loads check
        # the epoch before publishing and drop setting-dependent masks that
        # were generated under the OLD setting.
        self._mask_epoch = 0

        # 批次预取在线计时（REALFACE_BATCH_TIMING，诊断用）：最近一次完成批次
        # 的三阶段毫秒；以及 ensure_loaded 在批次边界遇到"下批仍在加载"的
        # 次数（=产线该边界被迫 miss 的根因计数）。
        self._last_batch_timing = None
        self._boundary_not_ready = 0
        self._preload_discarded = 0

        # Persistent decode pool (cv2.imread releases the GIL)
        self._decode_pool = ThreadPoolExecutor(
            max_workers=min(self._DECODE_WORKERS, os.cpu_count() or 4)
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def reset(self, segment: str):
        """Reset preloader for a new segment (fast, non-blocking).

        Abandoning any in-flight preload is safe: the worker checks the
        generation counter before publishing its results.
        """
        with self._state_lock:
            self._reset_locked(segment)

    def ensure_loaded(self, frame_idx: int, segment: str,
                     direction: int = 1):
        """Ensure frame_idx is available in the preloaded window.

        Call this BEFORE get_frame() for each render iteration. This method
        never blocks on disk I/O — worst case it starts a background load
        and get_frame() falls back to a single-frame disk read.

        Logic:
        1. frame_idx in current batch -> make sure next batch is preloading
        2. frame_idx in next batch -> swap to it (if loaded), keep chain going
        3. frame_idx outside window (jump / cold start) -> start a background
           load of the batch containing it; get_frame falls back meanwhile

        direction（2026-12-19 倒放预取根修）：播放方向，+1 正放 / -1 倒放。
        「下一批」按该方向取（正放 start+100，倒放 start-100）——素材
        pingpong 往返播放的倒放段，此前恒按正方向预取刚播过的批次，每越过
        一个批次边界请求批都未加载（渲染线程逐帧等待=周期性卡顿）。
        REALFACE_PREFETCH_DIRECTION=0 时忽略方向（旧行为）。
        """
        if direction < 0 and not self._direction_prefetch_enabled():
            direction = 1
        with self._state_lock:
            if segment != self._segment:
                self._reset_locked(segment)

            data = self._segment_cache[segment]
            total = data['total_frames']
            frame_idx %= total

            cur = self._current_slot
            other = 1 - cur

            # Fast path: frame_idx is in current batch
            if self._is_in_batch(frame_idx, cur):
                self._maybe_preload_next(segment, total, direction)
                return

            # frame_idx is in the other batch
            if self._is_in_batch(frame_idx, other):
                if self._is_preloading() and (
                        getattr(self, '_preload_target_slot', None) != other):
                    # 在途预取的目标不是 other 槽：other 批已发布且不会被覆盖，
                    # 直接换槽即可（2026-12-19）。
                    self._current_slot = other
                    self._maybe_preload_next(segment, total, direction)
                    return
                if self._is_preloading():
                    # 2026-12-19 回跳换槽根修：取帧位置向后跳（句首 flush 丢弃
                    # 未显示帧后重渲染）落回**已发布**的 other 批，而在途预取的
                    # 目标槽正是该槽（发布时会覆盖它）。原实现在此拒绝换槽并
                    # 等待——本帧素材其实已就绪，白等一个加载周期；等待结束后
                    # 该批已被覆盖，又要重新冷加载。改为：作废在途预取（其发布
                    # 前的 gen 复查会丢弃结果）并立即换槽。
                    self._gen += 1
                self._current_slot = other
                self._maybe_preload_next(segment, total, direction)
                return

            # frame_idx not in any batch (jump / cold start / 短段循环 wrap 落空)
            if self._is_preloading():
                # 2026-12-15 陈旧预取抢占（WaitStall 实锤）：视频位置跳变（段
                # 切换/调度推进复位 _video_base）后，在途预取往往还是旧位置的
                # 批——若不抢占，请求批要等陈旧链加载完再被 kick，~0.6-1.2s 内
                # 每帧 miss。目标批包含请求帧则正常等待；否则立即作废在途
                # （gen++，发布在锁内复查 gen 安全）并为请求帧启动加载。
                tgt = self._preload_target_start
                if tgt is None or not (
                        tgt <= frame_idx < tgt + self.BATCH_SIZE):
                    self._gen += 1
                    target_slot = other if self._batch_starts[cur] >= 0 else cur
                    self._start_preload(
                        target_slot,
                        (frame_idx // self.BATCH_SIZE) * self.BATCH_SIZE,
                        segment)
                if self._BATCH_TIMING:
                    self._boundary_not_ready += 1
                    print(f"[BatchTiming] 窗口外且在预取 frame={frame_idx} "
                          f"cur={self._batch_starts[cur]} other={self._batch_starts[other]}"
                          f" target={tgt}（第{self._boundary_not_ready}次）")
                return

            target_slot = other if self._batch_starts[cur] >= 0 else cur
            start = (frame_idx // self.BATCH_SIZE) * self.BATCH_SIZE
            if self._BATCH_TIMING:
                self._boundary_not_ready += 1
                print(f"[BatchTiming] 窗口外冷启动预取 frame={frame_idx} "
                      f"→slot{target_slot} start={start} cur={self._batch_starts[cur]} "
                      f"other={self._batch_starts[other]}（第{self._boundary_not_ready}次）")
            self._start_preload(target_slot, start, segment)

    def load_initial(self, segment: str):
        """Synchronously load batch 0 and kick off batch 1 (startup only)."""
        with self._state_lock:
            if segment != self._segment:
                self._reset_locked(segment)
            data = self._segment_cache[segment]
            total = data['total_frames']
            if self._is_in_batch(0, self._current_slot):
                return
            if self._is_in_batch(0, 1 - self._current_slot):
                self._current_slot = 1 - self._current_slot
                self._maybe_preload_next(segment, total)
                return
            self._load_batch_sync(self._current_slot, 0, segment, self._gen)
            self._maybe_preload_next(segment, total)

    def get_orifra(self, frame_idx: int) -> Optional[np.ndarray]:
        """Get orifra frame from preloaded buffer.

        Returns:
            orifra frame as BGR uint8 numpy array, or None if not loaded
        """
        slot = self._current_slot
        start = self._batch_starts[slot]
        if start < 0 or not (start <= frame_idx < start + self.BATCH_SIZE):
            return None
        offset = frame_idx - start
        bufs = self._orifra_bufs[slot]
        if bufs is None or offset >= len(bufs):
            return None
        return bufs[offset]

    def get_crop(self, frame_idx: int) -> Optional[torch.Tensor]:
        """Get crop tensor from preloaded buffer (already on GPU).

        Returns:
            crop tensor [1, 3, 256, 256] on GPU, or None if not loaded
        """
        slot = self._current_slot
        start = self._batch_starts[slot]
        if start < 0 or not (start <= frame_idx < start + self.BATCH_SIZE):
            return None
        offset = frame_idx - start
        batch = self._crop_bufs[slot]
        if batch is None or offset >= batch.shape[0]:
            return None
        return batch[offset:offset+1]  # [1, 3, 256, 256]

    def get_mask(self, frame_idx: int) -> Optional[np.ndarray]:
        """Get precomputed mouth mask from preloaded buffer.

        Returns:
            mask (256, 256) float32, or None if not available
        """
        slot = self._current_slot
        start = self._batch_starts[slot]
        if start < 0 or not (start <= frame_idx < start + self.BATCH_SIZE):
            return None
        offset = frame_idx - start
        masks = self._mask_bufs[slot]
        if masks is None or offset >= len(masks):
            return None
        return masks[offset]

    def get_pristine(self, frame_idx: int) -> Optional[np.ndarray]:
        """Get the pristine 256 crop from the preloaded buffer (T1).

        Returns:
            (256, 256, 3) BGR uint8 decoded from the untouched orifra JPEG,
            or None when the frame is outside the current window (caller
            falls back to extract_pristine_crop + pristine_fallback counter).
        """
        slot = self._current_slot
        start = self._batch_starts[slot]
        if start < 0 or not (start <= frame_idx < start + self.BATCH_SIZE):
            return None
        offset = frame_idx - start
        pristine = self._pristine_bufs[slot]
        if pristine is None or offset >= len(pristine):
            return None
        return pristine[offset]

    def recompute_current_masks(self):
        """Recompute masks for the currently loaded batch using the compositor.

        Call this after setting the compositor to generate masks for
        frames that were loaded before the compositor was available.
        """
        if self._compositor is None:
            return
        slot = self._current_slot
        facemark_data = self._facemark_bufs[slot]
        if facemark_data is None:
            return
        mask_list = []
        for fm in facemark_data:
            if fm is not None:
                mask = self._compositor.generate_mask(fm)
                mask_list.append(mask)
            else:
                mask_list.append(None)
        self._mask_bufs[slot] = mask_list

    def invalidate_masks(self) -> None:
        """Drop all computed masks after a paste-back setting change (M18).

        The two-slot window only recomputed the CURRENT slot before, and a
        batch load in flight would publish masks generated under the OLD
        setting — both left ~one batch window pasting the wrong eyes.
        Clearing everything forces the render loop's per-frame mask
        fallback (~1ms/frame) until fresh batches land; in-flight loads
        check the epoch before publishing and drop their stale masks.
        """
        with self._preload_lock:
            self._mask_epoch += 1
            self._mask_bufs = [None, None]

    @property
    def is_preloading(self) -> bool:
        """Whether a background preload is in progress."""
        return self._preload_thread is not None and self._preload_thread.is_alive()

    @property
    def stats(self) -> dict:
        """Diagnostics for logging."""
        return {
            'batch_start': self._batch_starts[self._current_slot],
            'preloading': self.is_preloading,
            'segment': self._segment,
        }

    def close(self):
        """Shut down the decode pool."""
        if self._decode_pool is not None:
            self._decode_pool.shutdown(wait=False)
            self._decode_pool = None

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _reset_locked(self, segment: str):
        """Reset all state for a new segment. Caller holds _state_lock."""
        self._gen += 1
        self._segment = segment
        self._orifra_bufs = [None, None]
        self._crop_bufs = [None, None]
        self._mask_bufs = [None, None]
        self._facemark_bufs = [None, None]
        self._pristine_bufs = [None, None]
        self._batch_starts = [-1, -1]
        self._current_slot = 0
        self._preload_target_start = -1
        self._preload_target_slot = None
        self._preload_done.set()

    # 方向感知预取开关（2026-12-19 倒放预取根修）：REALFACE_PREFETCH_DIRECTION
    # 默认 1=启用；=0 回退旧行为（恒按正方向预取——排障逃生口）。
    _DIRECTION_PREFETCH_ENV = 'REALFACE_PREFETCH_DIRECTION'

    @classmethod
    def _direction_prefetch_enabled(cls) -> bool:
        try:
            return str(os.environ.get(cls._DIRECTION_PREFETCH_ENV, '1')).strip() not in (
                '0', 'false', 'False')
        except Exception:
            return True

    def _maybe_preload_next(self, segment: str, total: int,
                            direction: int = 1):
        """Ensure the batch after the current one is (being) preloaded.

        Wrap-aware: after the last batch, the next batch is batch 0, so the
        segment loops seamlessly. Caller holds _state_lock.

        direction（2026-12-19）：+1 取 start+BATCH_SIZE（越尾折回批 0）；
        -1 取 start-BATCH_SIZE（越首折回最后一个批次——该批可能不足
        BATCH_SIZE，起点按 BATCH_SIZE 对齐）。
        """
        start = self._batch_starts[self._current_slot]
        if start < 0:
            return
        if direction < 0 and self._direction_prefetch_enabled():
            next_start = start - self.BATCH_SIZE
            if next_start < 0:
                next_start = ((total - 1) // self.BATCH_SIZE) * self.BATCH_SIZE
        else:
            next_start = start + self.BATCH_SIZE
            if next_start >= total:
                next_start = 0
        other = 1 - self._current_slot
        if self._batch_starts[other] == next_start:
            return  # already loaded (or being loaded) into the other slot
        if self._is_preloading():
            return
        self._start_preload(other, next_start, segment)

    def _start_preload(self, slot: int, start_idx: int, segment: str):
        """Start async preloading of a batch. Caller holds _state_lock."""
        self._preload_done.clear()
        self._preload_target_start = start_idx
        self._preload_target_slot = slot   # 在途预取将覆盖的槽（回跳换槽判定用）
        gen = self._gen
        self._preload_thread = threading.Thread(
            target=self._preload_worker,
            args=(slot, start_idx, segment, gen),
            daemon=True
        )
        self._preload_thread.start()

    def _preload_worker(self, slot: int, start_idx: int, segment: str,
                        gen: int):
        """Background thread: load next batch."""
        try:
            self._load_batch_sync(slot, start_idx, segment, gen)
            if self._BATCH_TIMING and self._last_batch_timing \
                    and self._last_batch_timing.get("start") == start_idx:
                t = self._last_batch_timing
                # 预算=批次窗口 100帧/25fps=4000ms；超 3000ms 即临界。
                warn = "  <<< 临界/超窗口" if t["total_ms"] >= 3000 else ""
                print(f"[BatchTiming] seg={t['seg']} start={t['start']:5d} "
                      f"n={t['n']} decode={t['decode_ms']}ms "
                      f"mask={t['mask_ms']}ms h2d={t['h2d_ms']}ms "
                      f"total={t['total_ms']}ms/4000 "
                      f"边界miss累计={self._boundary_not_ready} "
                      f"中断累计={self._preload_discarded}{warn}")
        except Exception as e:
            print(f"[BatchPreloader] Preload error: {e}")
        finally:
            self._preload_done.set()

    def _get_decode_pool(self) -> ThreadPoolExecutor:
        return self._decode_pool

    @staticmethod
    def _decode_frame(job):
        """Decode one frame triple (pure function, GIL-released in cv2).

        job = (orifra_path, crop_path, meta). The third element also yields
        the pristine 256 crop (GAZE_TIMING_PLAN T1) — computed here on the
        decode pool from the freshly read, never-yet-blended orifra.
        """
        orifra_path, crop_path, meta = job
        img = cv2.imread(orifra_path)
        if img is None:
            raise ValueError(f"Failed to read orifra: {orifra_path}")
        crop_img = cv2.imread(crop_path)
        if crop_img is None:
            raise ValueError(f"Failed to read crop: {crop_path}")
        crop_rgb = cv2.cvtColor(crop_img, cv2.COLOR_BGR2RGB)
        # Normalize in numpy (avoids per-frame torch CPU ops holding the GIL)
        crop_np = np.ascontiguousarray(
            crop_rgb.astype(np.float32).transpose(2, 0, 1) / 127.5 - 1.0
        )
        pristine = extract_pristine_crop(img, meta)
        return img, crop_np, pristine

    def _load_batch_sync(self, slot: int, start_idx: int, segment: str,
                         gen: int):
        """Load a batch of frames into the specified slot.

        Args:
            slot: Buffer slot (0 or 1)
            start_idx: First frame index to load
            segment: Segment name
            gen: Generation at request time; results are discarded if the
                 preloader was reset while loading.
        """
        data = self._segment_cache[segment]
        total = data['total_frames']
        count = min(self.BATCH_SIZE, total - start_idx)
        if count <= 0:
            return

        # Mask settings snapshot (M18): if the paste-back setting changes
        # while this batch decodes, the masks generated here are stale and
        # get dropped at publish time.
        mask_epoch = self._mask_epoch

        facemark_data = data.get('facemark')  # (total_frames, 68, 2)

        _t0 = time.perf_counter()
        # Phase 1: parallel JPEG decode (cv2 releases the GIL)
        jobs = []
        for i in range(count):
            idx = (start_idx + i) % total
            jobs.append((data['orifra_files'][idx], data['crop_files'][idx],
                         data['metadata'][idx]))
        pool = self._get_decode_pool()
        decoded = list(pool.map(self._decode_frame, jobs))
        _t1 = time.perf_counter()

        if gen != self._gen:
            if self._BATCH_TIMING:
                self._preload_discarded += 1
                print(f"[BatchTiming] DISCARD after phase1 seg={segment} "
                      f"start={start_idx} gen={gen}!={self._gen} "
                      f"(段切换中断批次加载)")
            return  # reset happened while loading — discard

        orifra_list = [d[0] for d in decoded]
        crop_np_list = [d[1] for d in decoded]
        pristine_list = [d[2] for d in decoded]

        # Phase 2: mask precomputation (serial — the compositor's landmark
        # EMA is order-dependent, so masks must be generated in frame order)
        mask_list = []
        facemark_list = []
        for i in range(count):
            fm = facemark_data[(start_idx + i) % total] if facemark_data is not None else None
            facemark_list.append(fm)
            if fm is not None and self._compositor is not None:
                mask_list.append(self._compositor.generate_mask(fm))
            else:
                mask_list.append(None)
        _t2 = time.perf_counter()

        # Phase 3: move to GPU in bounded chunks (each ~79MB, ~10ms) so a
        # large transfer cannot monopolize the CUDA context and stall the
        # render thread's kernels
        crop_np = np.stack(crop_np_list, axis=0)  # [B, 3, 256, 256]
        crop_tensor = torch.from_numpy(crop_np)
        del crop_np_list, decoded
        crop_batch = _transfer_crops_to_device(
            crop_tensor, self._device, self._TRANSFER_CHUNK)
        _t3 = time.perf_counter()

        if gen != self._gen:
            if self._BATCH_TIMING:
                self._preload_discarded += 1
                print(f"[BatchTiming] DISCARD after phase3 seg={segment} "
                      f"start={start_idx} gen={gen}!={self._gen}")
            return  # reset happened while loading — discard

        if self._BATCH_TIMING:
            p1 = (_t1 - _t0) * 1000
            p2 = (_t2 - _t1) * 1000
            p3 = (_t3 - _t2) * 1000
            self._last_batch_timing = {
                "seg": segment, "start": start_idx, "n": count,
                "decode_ms": round(p1), "mask_ms": round(p2),
                "h2d_ms": round(p3), "total_ms": round(p1 + p2 + p3)}

        if mask_epoch != self._mask_epoch:
            # Paste-back setting changed mid-load (M18): the orifra/crop
            # frames are setting-independent and stay; the masks were
            # generated under the old setting and are dropped — the render
            # loop's per-frame fallback covers until the next batch.
            mask_list = [None] * len(mask_list)

        with self._preload_lock:
            # 2026-12-15 抢占竞态加固：gen 复查移入发布锁内——ensure_loaded
            # 抢占（gen++）发生在渲染线程，若在途线程已过早期检查、正待发布，
            # 锁内复查保证陈旧批绝不覆盖抢占后的新目标批。
            if gen != self._gen:
                return
            self._orifra_bufs[slot] = orifra_list
            self._crop_bufs[slot] = crop_batch
            self._mask_bufs[slot] = mask_list
            self._facemark_bufs[slot] = facemark_list
            self._pristine_bufs[slot] = pristine_list
            self._batch_starts[slot] = start_idx

    def _is_in_batch(self, frame_idx: int, slot: int) -> bool:
        """Check if frame_idx falls within the batch in the given slot."""
        start = self._batch_starts[slot]
        if start < 0:
            return False
        return start <= frame_idx < start + self.BATCH_SIZE

    def _is_preloading(self) -> bool:
        """Whether a preload is in flight. Caller holds _state_lock."""
        return self._preload_thread is not None and self._preload_thread.is_alive()

    def publish_prefetch(self, segment: str, orifra_list: List[np.ndarray],
                         crop_batch: torch.Tensor,
                         facemark_list: List[Optional[np.ndarray]],
                         pristine_list: Optional[List[Optional[np.ndarray]]] = None) -> bool:
        """Install a prefetched batch-0 into slot 0 (M15 seamless switching).

        MUST be called right after reset(segment) and before ensure_loaded(0):
        the caller then proceeds with the normal fast path, which kicks off
        the batch-1 background preload — the cold-start disk-fallback window
        disappears entirely.

        Masks are NOT carried by the prefetch (the compositor's landmark EMA
        is order-sensitive and must not interleave two segments — H2): they
        are generated here in frame order, only when no preload worker is
        alive; otherwise slot 0 keeps mask=None and the render loop's
        per-frame fallback covers the window (~1ms/frame, self-healing).

        pristine_list (T1): the prefetcher's pristine 256 crops; None entries
        (or a missing list) leave those frames to the render loop's
        extract_pristine_crop fallback.

        Returns False when the preloader has moved to a different segment
        (stale publish — caller falls back to the normal cold path).
        """
        with self._preload_lock:
            if self._segment != segment:
                return False
            n = len(orifra_list)
            self._orifra_bufs[0] = orifra_list
            self._crop_bufs[0] = crop_batch
            self._facemark_bufs[0] = facemark_list
            self._mask_bufs[0] = [None] * n
            self._pristine_bufs[0] = (list(pristine_list)
                                      if pristine_list is not None
                                      else [None] * n)
            self._batch_starts[0] = 0

        # Lock-free mask generation in frame order (EMA is order-dependent).
        # Skipped when a preload worker is alive: its Phase-2 mask generation
        # would interleave with ours on the shared compositor EMA state.
        if (self._compositor is not None and not self._is_preloading()):
            masks = [self._compositor.generate_mask(fm) if fm is not None
                     else None for fm in facemark_list]
            with self._preload_lock:
                if (self._segment == segment and self._batch_starts[0] == 0
                        and self._mask_bufs[0] is not None
                        and len(self._mask_bufs[0]) == n
                        and all(m is None for m in self._mask_bufs[0])):
                    self._mask_bufs[0] = masks
        return True


class _PrefetchData:
    """A completed prefetch: raw materials of one segment's batch 0.

    Carries NO masks (H2): the compositor's landmark EMA is order-sensitive
    and must not see two segments interleaved — masks are generated after
    publish, in frame order, by BatchPreloader.publish_prefetch.
    pristine_list (T1) carries the pristine 256 crops (None entries allowed —
    the render loop's extract fallback covers those frames).
    """

    def __init__(self, segment: str, orifra_list: List[np.ndarray],
                 crop_batch: torch.Tensor,
                 facemark_list: List[Optional[np.ndarray]],
                 pristine_list: Optional[List[Optional[np.ndarray]]] = None):
        self.segment = segment
        self.orifra_list = orifra_list
        self.crop_batch = crop_batch
        self.facemark_list = facemark_list
        self.pristine_list = pristine_list


class PrefetchLoader:
    """Independent single-flight prefetcher for seamless segment switching (M15).

    Deliberately NOT part of BatchPreloader: the two-slot sliding window is a
    hard invariant (other = 1 - cur, single _preload_thread, single
    _preload_done) that a concurrent third buffer would break. This loader
    holds raw materials only (orifra/crop/facemark — no masks) in its own
    buffer; CharacterDataPack.switch_segment publishes them into slot 0 via
    BatchPreloader.publish_prefetch.

    Cancellation: a monotonic token per request; only the newest request's
    results are kept. Any newer start()/cancel() releases the previous
    result's references immediately (the ~1.1GB CPU / 79MB GPU transient is
    bounded and never dangles). Decode yields in chunks of BATCH_SIZE//4
    frames so the current segment's sliding-window preload keeps priority on
    the shared decode pool (E5: prefetch must not starve the window loader
    and re-create batch-boundary stalls elsewhere).
    """

    _YIELD_S = 0.002

    def __init__(self, character_data: 'CharacterDataPack',
                 preloader: BatchPreloader, device: str):
        self._pack = character_data
        self._preloader = preloader
        self._device = device
        self._lock = threading.Lock()
        self._token = 0
        self._state = 'idle'      # idle | loading | ready | discarded
        self._segment: Optional[str] = None
        self._result: Optional[_PrefetchData] = None
        self._thread: Optional[threading.Thread] = None

    def start(self, segment: str) -> None:
        """Start (or supersede) a prefetch for segment. Never blocks long."""
        with self._lock:
            if self._state in ('loading', 'ready') and self._segment == segment:
                # 同段在途或已就绪：保持现状（2026-12-19 S2 边界提前预热）——
                # 重新 start 会作废已就绪的批次，使提前预热在边界处失效。
                return
            self._token += 1
            token = self._token
            self._state = 'loading'
            self._segment = segment
            self._result = None  # release previous result references now
            self._thread = threading.Thread(
                target=self._worker, args=(segment, token), daemon=True)
            self._thread.start()

    def cancel(self) -> None:
        """Invalidate any in-flight/completed prefetch and free references."""
        with self._lock:
            self._token += 1
            self._result = None
            self._state = 'idle'
            self._segment = None

    def pop(self, segment: str) -> Optional[_PrefetchData]:
        """Consume the prefetch result for segment if it is ready and current."""
        with self._lock:
            if (self._state == 'ready' and self._result is not None
                    and self._result.segment == segment):
                data = self._result
                self._result = None
                self._state = 'idle'
                self._segment = None
                return data
        return None

    @property
    def status(self) -> dict:
        """Snapshot for /status: {'state': ..., 'segment': ...}."""
        with self._lock:
            return {'state': self._state, 'segment': self._segment}

    def _stale(self, token: int) -> bool:
        with self._lock:
            return token != self._token

    def _worker(self, segment: str, token: int) -> None:
        try:
            # Metadata/file lists are cached and idempotent; may raise if the
            # segment's data is broken — surfaced as a discarded prefetch.
            self._pack._load_segment(segment)
            data = self._pack._segment_cache[segment]
            total = data['total_frames']
            count = min(self._preloader.BATCH_SIZE, total)
            if count <= 0:
                raise ValueError(f"segment '{segment}' has no frames")

            pool = self._preloader._get_decode_pool()
            files = [(data['orifra_files'][i], data['crop_files'][i],
                      data['metadata'][i])
                     for i in range(count)]
            cap = max(1, self._preloader.BATCH_SIZE // 4)
            decoded = []
            for s in range(0, count, cap):
                if self._stale(token):
                    return
                decoded.extend(pool.map(BatchPreloader._decode_frame,
                                        files[s:s + cap]))
                time.sleep(self._YIELD_S)  # yield pool to the window loader
            if self._stale(token):
                return

            crop_np = np.stack([d[1] for d in decoded], axis=0)
            crop_batch = _transfer_crops_to_device(
                torch.from_numpy(crop_np), self._device,
                self._preloader._TRANSFER_CHUNK)
            facemark = data.get('facemark')
            facemark_list = [facemark[i] if facemark is not None else None
                             for i in range(count)]
            pristine_list = [d[2] for d in decoded]
            if self._stale(token):
                return

            with self._lock:
                if token == self._token:
                    self._result = _PrefetchData(
                        segment, [d[0] for d in decoded], crop_batch,
                        facemark_list, pristine_list)
                    self._state = 'ready'
        except Exception as e:
            # Prefetch is best-effort: a failure degrades the upcoming switch
            # to the normal cold path — never blocks, never kills anything.
            print(f"[PrefetchLoader] prefetch '{segment}' failed: {e}")
            with self._lock:
                if token == self._token:
                    self._result = None
                    self._state = 'discarded'


class CharacterDataPack:
    """Loads and manages preprocessed character data with multiple segments.

    Batched preload: Only metadata/facemark are loaded at startup. Orifra and
    crop frames are preloaded in batches via BatchPreloader — a sliding window
    of 2 x BATCH_SIZE frames is maintained, with the next batch always
    preloading in the background.

    Each segment contains:
    - orifra: Original frames at full resolution (batch-preloaded to CPU)
    - count: Cropped frames at 256x256 (batch-preloaded to GPU)
    - metadata: Crop coordinates for each frame (loaded at startup)
    - facemark: 68 facial landmark points per frame (loaded at startup)
    """

    def __init__(self, character_dir: str, device: str = 'cuda',
                 batch_size: int = 100):
        """Initialize CharacterDataPack.

        Args:
            character_dir: Path to character directory containing all data
            device: Device to load cropped frames on ('cuda' or 'cpu')
            batch_size: Number of frames per preload batch (default: 100)

        Raises:
            FileNotFoundError: If required paths don't exist
        """
        self.character_dir = character_dir
        self.device = device

        # Discover available segments by listing orifra subdirectories
        self.orifra_base = os.path.join(character_dir, "orifra")
        self.count_base = os.path.join(character_dir, "count")
        self.metadata_base = os.path.join(character_dir, "metadata")
        self.facemark_base = os.path.join(character_dir, "facemark")
        self.checkpoint_dir = os.path.join(character_dir, "checkpoint")

        if not os.path.exists(self.orifra_base):
            raise FileNotFoundError(f"orifra directory not found: {self.orifra_base}")

        self.segments: List[str] = sorted([
            d for d in os.listdir(self.orifra_base)
            if os.path.isdir(os.path.join(self.orifra_base, d))
        ])

        if not self.segments:
            raise ValueError(f"No segments found in {self.orifra_base}")

        # Default to first segment
        self.current_segment = self.segments[0]

        # Cache for loaded segment data
        self._segment_cache: dict = {}

        # Serializes concurrent switch_segment calls (double-load guard)
        self._switch_lock = threading.Lock()

        # Batch preloader (replaces LRU cache)
        BatchPreloader.BATCH_SIZE = batch_size
        self._preloader = BatchPreloader(self._segment_cache, device)
        # 稳态 miss 原因分桶（2026-12-15 长音频卡顿调查）：常驻、轻量，每次
        # peek miss 归类累计，供 FPS 行 fmiswhy 直接显示——长音频持续 fmis
        # 但纯预取器离线复现 0 miss，需在真机区分：cur/other 槽竞态、wrap
        # 落空、预取在途超时、段不匹配等。
        self._miss_buckets = collections.Counter()
        # 单帧磁盘桥缓存（2026-12-15 随机卡顿终局修复）：wait_for_frame 等待
        # 失败后单帧读盘放入此缓存，peek/get_frame 命中——前置 miss 路径不再
        # 产"静音块+重发"（每帧 miss 曾向帧锁音频 FIFO 插 40ms 静音=撕裂）。
        self._bridge_lock = threading.Lock()
        self._bridge_cache = None  # (seg, actual, orifra, cropped, mask)
        # 播放方向（2026-12-19 倒放预取根修）：+1 正放 / -1 倒放，由渲染循环经
        # ensure_loaded 传入；wait_for_frame 内部的 ensure 复调沿用该方向。
        self._play_direction = 1
        # 自适应等待（2026-12-19 冷加载根修）：同一在途批次内连续未就绪时，
        # 自第 2 帧起不再逐帧空等 60ms，直接走单帧读盘补位（见 wait_for_frame）。
        self._stall_key = None
        # 素材等待观测：累计等待毫秒 / 发生等待的帧数 / 停顿簇数
        self._wait_ms_total = 0.0
        self._wait_frames = 0
        self._wait_clusters = 0

        # Seamless-switch prefetcher (M15): independent single-flight loader
        # whose results are published into the preloader's slot 0 on switch.
        self._prefetch = PrefetchLoader(self, self._preloader, device)

        # Per-segment resolution cache (avoids re-reading a frame from disk;
        # keyed by segment because segments may differ in resolution)
        self._resolution_cache: dict = {}

        # Pristine-crop fallback counter (GAZE_TIMING_PLAN DX 发现6): frames
        # whose eye source came from the extract path instead of the preloaded
        # window — exposed as /status gaze_frames.pristine_fallback.
        self.pristine_fallbacks = 0

        # Load current segment (only metadata + facemark + file lists)
        self._load_segment(self.current_segment)

        # Preload first batch for current segment (blocking — startup only),
        # then kick off the background preload of the second batch.
        self._preloader.load_initial(self.current_segment)

        print(f'==> loaded character: {character_dir}')
        print(f'  -> Available segments: {self.segments}')
        print(f'  -> Current segment: {self.current_segment}')
        print(f'  -> Batch preload enabled (batch_size={batch_size}, window={batch_size*2})')

    def set_compositor(self, compositor):
        """Set the compositor for mask precomputation.

        Call this after MouthCompositor is created to enable mask precomputation
        during batch loading.
        """
        self._preloader._compositor = compositor
        # Recompute masks for already-loaded frames
        self._preloader.recompute_current_masks()

    def set_eyes_enabled(self, enabled: bool):
        """Toggle eye regions in the precomputed paste-back masks.

        Required for gaze correction: with eyes enabled the rendered eye
        regions are pasted back onto the original frame. Masks generated
        under the previous setting are invalidated across BOTH slots and
        in-flight loads (M18 mask epoch); the current batch is recomputed
        synchronously (~10ms per 100 frames), other windows fall back to
        per-frame mask generation until fresh batches land.
        """
        compositor = self._preloader._compositor
        if compositor is None:
            return
        compositor.set_eyes_enabled(enabled)
        self._preloader.invalidate_masks()
        self._preloader.recompute_current_masks()

    def has_gaze_data(self) -> bool:
        """Whether the current segment has precomputed gaze data (step 11)."""
        data = self._segment_cache.get(self.current_segment)
        return data is not None and data.get('gaze_data') is not None

    def is_face_trusted(self, idx: int) -> bool:
        """AUTO-5 occlusion-aware per-frame validity (True = run inference).

        Consults the precomputed face_valid_mask (NaN ∪ geometrically
        implausible frames). Missing mask (legacy cache entry) → trust the
        frame (caller still applies the per-frame NaN gate).
        """
        data = self._segment_cache.get(self.current_segment)
        m = (data or {}).get('face_valid_mask')
        if m is None or data is None:
            return True
        return bool(m[idx % data['total_frames']])

    def get_gaze_frame(self, idx: int) -> Optional[dict]:
        """Per-frame precomputed gaze data (state/eye centers/eye_size).

        Returns None when the segment has no gaze_data — the corrector then
        falls back to per-frame realtime landmark math.
        """
        data = self._segment_cache[self.current_segment]
        gd = data.get('gaze_data')
        if gd is None:
            return None
        i = idx % data['total_frames']
        return {
            'state': gd['state'][i],
            'l_center': gd['l_center'][i],
            'r_center': gd['r_center'][i],
            'eye_size': gd['eye_size'],  # segment-level scalar
        }

    def get_pristine_crop(self, idx: int, orifra: np.ndarray,
                          meta) -> Optional[np.ndarray]:
        """Pristine 256 crop for the gaze eye-source (GAZE_TIMING_PLAN T1/F5).

        Preloaded window first; on a window miss (disk-fallback frame right
        after a switch/jump) extracts from the freshly provided orifra frame
        via extract_pristine_crop (FRESH memory — cv2.resize always allocates,
        never a view of the blend-mutated buffer) and counts the fallback.

        Returns None only when the crop geometry is unusable (meta broken) —
        the caller then skips the eye paste for this frame.
        """
        pristine = self._preloader.get_pristine(idx % self._segment_cache[self.current_segment]['total_frames'])
        if pristine is not None:
            return pristine
        pristine = extract_pristine_crop(orifra, meta)
        if pristine is not None:
            self.pristine_fallbacks += 1
            print(f"[CharacterDataPack] pristine fallback "
                  f"(frame {idx}) — [{self.pristine_fallbacks}]")
        return pristine

    def _get_segment_paths(self, segment: str) -> dict:
        """Get paths for a specific segment."""
        return {
            'orifra': os.path.join(self.orifra_base, segment),
            'count': os.path.join(self.count_base, segment),
            'metadata': os.path.join(self.metadata_base, f"{segment}.npy"),
            'facemark': os.path.join(self.facemark_base, f"{segment}.npy"),
        }

    def _validate_segment(self, segment: str) -> bool:
        """Validate that a segment has all required data."""
        paths = self._get_segment_paths(segment)
        return (
            os.path.exists(paths['orifra']) and
            os.path.exists(paths['count']) and
            os.path.exists(paths['metadata']) and
            os.path.exists(paths['facemark'])
        )

    def _load_segment(self, segment: str):
        """Load a segment's metadata and file lists (NOT actual frame data).

        Frames are loaded lazily in batches via the BatchPreloader.
        Only metadata, facemark, and file path lists are loaded here.
        """
        if segment in self._segment_cache:
            return

        paths = self._get_segment_paths(segment)

        # Validate paths
        for key in ['orifra', 'count', 'metadata', 'facemark']:
            if not os.path.exists(paths[key]):
                raise FileNotFoundError(f"{key} not found: {paths[key]}")

        # Load metadata and facemark (small files, fast)
        metadata = np.load(paths['metadata'])
        facemark = np.load(paths['facemark'])

        # Optional precomputed gaze data (prepare_gaze_data.py step 11):
        # per-frame blink labels + smoothed eye trajectories for the
        # gaze corrector. Absent → corrector falls back to realtime
        # per-frame landmark math (noisy; preprocessing recommended).
        gaze_data = None
        gaze_path = os.path.join(
            os.path.dirname(paths['facemark']), '..', 'gaze_data',
            f"{segment}.npy")
        gaze_path = os.path.normpath(gaze_path)
        if os.path.exists(gaze_path):
            gaze_data = np.load(gaze_path, allow_pickle=True).item()
            if gaze_data['state'].shape[0] != facemark.shape[0]:
                print(f"  [WARN] segment '{segment}': gaze_data length mismatch, ignoring")
                gaze_data = None

        # Build sorted file lists (just paths, no image data)
        orifra_files = self._build_file_list(paths['orifra'])
        crop_files = self._build_file_list(paths['count'])

        # Validate consistency
        num_orifra = len(orifra_files)
        num_crop = len(crop_files)
        num_meta = len(metadata)
        num_facemark = facemark.shape[0]

        if num_orifra != num_crop or num_orifra != num_meta or num_orifra != num_facemark:
            raise ValueError(
                f"Data mismatch in segment '{segment}': "
                f"orifra={num_orifra}, crop={num_crop}, "
                f"metadata={num_meta}, facemark={num_facemark}"
            )

        # 无脸帧统计（画外音直通依据）：预处理对未检出人脸的帧写全 NaN 关键点
        # （crop_head_video.py 主循环）。face_ratio 供 /status 与素材管理页展示；
        # 逐帧直通判定在 RenderLoop（facemark 任一 NaN → 该帧跳过口型/视线/修复）。
        if facemark.ndim == 3:
            face_valid = ~np.isnan(facemark).all(axis=(1, 2))
        else:
            face_valid = np.zeros(num_orifra, dtype=bool)

        # AUTO-5 遮挡掩码（加载期一次，纯 numpy 离线计算，不进实时环）：
        # 遮挡帧 dlib 会脑补出「伪合法」关键点（帧间位移异常），生成器把嘴
        # 画在遮挡物上（假嘴巴）。掩码 = NaN 帧 ∪ 几何伪合法帧（段级自适应
        # 阈值 + 滞回整形，算法单源 realtime_serve/occlusion.py），np.bool
        # 每帧 1 字节随段缓存——零独立常驻增长面。RenderLoop 逐帧查表直通。
        face_valid_mask, occl = compute_face_validity_mask(facemark)

        self._segment_cache[segment] = {
            'orifra_files': orifra_files,   # list of file paths (lazy)
            'crop_files': crop_files,       # list of file paths (lazy)
            'metadata': metadata,           # numpy array (loaded)
            'facemark': facemark,           # numpy array (loaded)
            'gaze_data': gaze_data,         # dict of arrays or None
            'total_frames': num_orifra,
            'face_frames': int(face_valid.sum()),
            'face_ratio': float(face_valid.mean()) if face_valid.size else 0.0,
            'face_valid_mask': face_valid_mask,   # AUTO-5 occlusion-aware mask
            'occl_stats': occl,                   # mask 统计（日志/校准）
        }

        print(f'  -> Segment "{segment}": {num_orifra} frames (lazy), '
              f'face_ratio={self._segment_cache[segment]["face_ratio"]:.2f}, '
              f'occl_masked={occl["suspect_masked"]}, '
              f'resolution from metadata')

    def _build_file_list(self, directory: str) -> List[str]:
        """Build a numerically sorted list of JPEG file paths."""
        files = sorted([
            f for f in os.listdir(directory) if f.endswith('.jpg')
        ], key=self._numeric_sort_key)
        return [os.path.join(directory, f) for f in files]

    @staticmethod
    def _numeric_sort_key(filename: str):
        """Sort key that extracts the numeric part from filename."""
        stem = os.path.splitext(os.path.basename(filename))[0]
        try:
            return (0, int(stem))
        except ValueError:
            return (1, stem)

    def _read_orifra_frame(self, path: str) -> np.ndarray:
        """Read a single orifra frame from disk (fallback only)."""
        img = cv2.imread(path)
        if img is None:
            raise ValueError(f"Failed to read image: {path}")
        return img

    def ensure_loaded(self, idx: int, direction: Optional[int] = None):
        """Ensure frame idx is available in the preloaded window.

        Call this BEFORE get_frame() for each render iteration.
        Never blocks on I/O; worst case get_frame() reads the single
        requested frame from disk.

        direction（2026-12-19 倒放预取根修）：播放方向（+1/-1），由渲染循环
        按段循环模式计算；None=沿用上一次传入的方向（wait_for_frame 内部
        的 ensure 复调即走此路径，保持与外层同一方向）。
        """
        actual = idx % self._segment_cache[self.current_segment]['total_frames']
        if direction is not None:
            self._play_direction = 1 if direction >= 0 else -1
        self._preloader.ensure_loaded(actual, self.current_segment,
                                      getattr(self, '_play_direction', 1))

    def switch_segment(self, segment: str,
                       prefetched: Optional[_PrefetchData] = None) -> bool:
        """Switch to a different segment.

        Atomic order (autoplan ENG E1): load fully, prepare the preloader,
        and ONLY THEN publish current_segment. The render thread observes
        either the complete old segment or the complete new segment — never
        a half-loaded one (a KeyError here used to silently kill the render
        thread when a switch landed inside the load window).

        Seamless path (M15): when `prefetched` carries this segment's batch 0
        (from PrefetchLoader.pop), it is published into slot 0 right after
        reset — the new segment serves frames from cache immediately and the
        cold-start disk-fallback window disappears. Without it (no prefetch /
        discarded / stale) the switch degrades to the normal cold path and
        still succeeds.

        Any in-flight prefetch is cancelled at entry and its references
        released (a switch supersedes it by definition).

        Args:
            segment: Segment name to switch to
            prefetched: Optional ready prefetch result for this segment

        Returns:
            True if switch was successful
        """
        if segment not in self.segments:
            raise ValueError(f"Segment '{segment}' not found. Available: {self.segments}")

        with self._switch_lock:  # concurrent /segment/switch double-load guard
            self._prefetch.cancel()                   # in-flight prefetch is moot now
            self._load_segment(segment)               # may raise → old segment stays
            self._preloader.reset(segment)
            if prefetched is not None and prefetched.segment == segment:
                self._preloader.publish_prefetch(
                    segment, prefetched.orifra_list, prefetched.crop_batch,
                    prefetched.facemark_list, prefetched.pristine_list)
            self._preloader.ensure_loaded(0, segment)
            self.current_segment = segment            # publish LAST

        return True

    # ------------------------------------------------------------------
    # Seamless-switch prefetch (M15) — orchestrated by the control plane
    # ------------------------------------------------------------------

    def prefetch_segment(self, segment: str) -> None:
        """Start prefetching a segment's batch 0 (single-flight, token-based).

        Raises ValueError for unknown segments so callers get fail-fast
        validation at REQUEST time, not at switch time (M16).
        """
        if segment not in self.segments:
            raise ValueError(f"Segment '{segment}' not found. Available: {self.segments}")
        self._prefetch.start(segment)

    def pop_prefetch(self, segment: str) -> Optional[_PrefetchData]:
        """Consume a ready prefetch for segment (None if not ready — the
        caller then switches via the normal cold path)."""
        return self._prefetch.pop(segment)

    @property
    def prefetch_status(self) -> dict:
        """Snapshot for /status: {'state': idle|loading|ready|discarded, 'segment': ...}."""
        return self._prefetch.status

    # ------------------------------------------------------------------
    # Segment hot add/remove（素材管理：四件套落盘后热注册/热卸载）
    # ------------------------------------------------------------------

    def segment_info(self, segment: str) -> dict:
        """单段元信息快照（帧数/分辨率/人脸比例；素材管理与 /status 共用）。

        Raises ValueError for unknown segments（调用方映射 404）。
        """
        if segment not in self.segments:
            raise ValueError(
                f"Segment '{segment}' not found. Available: {self.segments}")
        data = self._segment_cache.get(segment)
        if data is None:
            self._load_segment(segment)  # may raise → caller surfaces 503
            data = self._segment_cache[segment]
        return {
            'segment': segment,
            'total_frames': int(data['total_frames']),
            'resolution': list(self.segment_resolution(segment)),
            'face_ratio': float(data.get('face_ratio', 0.0)),
            'face_frames': int(data.get('face_frames', 0)),
            'is_current': segment == self.current_segment,
        }

    def add_segment(self, segment: str) -> dict:
        """注册并（惰性）加载一个已落盘的段（素材热上线；幂等）。

        四件套必须已存在于 character_dir（orifra/<seg>/ + count/<seg>/ +
        metadata/<seg>.npy + facemark/<seg>.npy）——落盘由嵌入方（AUTOlive
        素材管理预处理）负责，本方法只做校验+注册，不复制不转换。

        注意：新段不自动进入播放调度（auto 序列在启动时解析）；需要参与
        默认轮播时由调用方 /segment/schedule 重装序列。
        """
        if not segment or '/' in segment or '\\' in segment or segment in ('.', '..'):
            raise ValueError(f"非法段名: {segment!r}")
        if segment not in self.segments:
            if not self._validate_segment(segment):
                raise FileNotFoundError(
                    f"段 '{segment}' 四件套不完整（需 orifra/<seg>/、count/<seg>/、"
                    f"metadata/<seg>.npy、facemark/<seg>.npy）：{self.character_dir}")
            # 重建排序列表（整体换绑：渲染线程读旧引用安全，GIL 下原子）
            self.segments = sorted(self.segments + [segment])
        self._load_segment(segment)  # 幂等；损坏数据在此抛出
        return self.segment_info(segment)

    def remove_segment(self, segment: str) -> dict:
        """热卸载一个段（内存移除；盘上文件由嵌入方负责删除）。

        保护：当前渲染段拒绝（渲染线程正从其缓存取帧）。与 switch_segment
        共用 _switch_lock 串行化，避免与切换事务交叠。若有针对该段的在途
        prefetch 一并取消。
        """
        info = self.segment_info(segment)  # unknown → ValueError（调用方 404）
        refuse = ValueError(
            f"段 '{segment}' 正在渲染中，不能删除；先切换到其他段")
        if segment == self.current_segment:
            raise refuse
        with self._switch_lock:  # 与 switch 事务串行（ENG E1 同源）
            if segment == self.current_segment:  # 锁内复检（竞态关闭）
                raise refuse
            self.segments = [s for s in self.segments if s != segment]
            self._segment_cache.pop(segment, None)
            self._resolution_cache.pop(segment, None)
            if self._prefetch.status.get('segment') == segment:
                self._prefetch.cancel()  # 在途 prefetch 已无意义
        return info

    # R1' 渲染线程去磁盘化（2026-12-12 run2 批次，autoplan rec 批准）：
    # 窗口 miss → 返回 None 组件（契约不变——mask 本就可为 None），调用方
    # 产线侧重发。磁盘 fallback 语义废弃（渲染线程像素路径零同步读盘不变量；
    # 8h 实测：每个 miss 丢 1-3 帧预算×贴线零余量=underrun 爆发根因）。
    # kill switch（native F9）：REALFACE_MISS_RESEND 默认 **1=启用**（R1''
    # 机制根修已实施：miss 判定前置到音频消费之前——chunk 留 lip 队列不消费
    # +静音 meta 保 DAC 节拍，prebuffer 死锁/miss 风暴两缺陷根除；守卫 8 绿
    # +机制冒烟三段）。=0 回退旧 disk fallback（紧急逃生口——实播排障用，
    # 3-4h 渐卡原状）。
    MISS_RESEND_DEFAULT = 1  # R1'' 机制根修默认启用

    @classmethod
    def _miss_resend_enabled(cls) -> bool:
        try:
            return str(os.environ.get('REALFACE_MISS_RESEND',
                                      cls.MISS_RESEND_DEFAULT)).strip() not in ('0', 'false', 'False')
        except Exception:
            return True

    # 自适应等待开关与上限（2026-12-19 冷加载根修）：REALFACE_ADAPTIVE_WAIT=0
    # 回退固定等待；REALFACE_ADAPTIVE_WAIT_S 覆盖连续未就绪帧的等待上限（秒）。
    ADAPTIVE_WAIT_ENV = 'REALFACE_ADAPTIVE_WAIT'
    ADAPTIVE_WAIT_S_ENV = 'REALFACE_ADAPTIVE_WAIT_S'

    @classmethod
    def _adaptive_wait_enabled(cls) -> bool:
        try:
            return str(os.environ.get(cls.ADAPTIVE_WAIT_ENV, '1')).strip() not in (
                '0', 'false', 'False')
        except Exception:
            return True

    @classmethod
    def _adaptive_wait_s(cls) -> float:
        try:
            return max(0.0, float(os.environ.get(cls.ADAPTIVE_WAIT_S_ENV, '0')))
        except Exception:
            return 0.0

    def wait_stats(self) -> dict:
        """素材等待累计（观测面）：毫秒 / 帧数 / 停顿簇数。"""
        return {'wait_ms': round(self._wait_ms_total, 1),
                'wait_frames': int(self._wait_frames),
                'wait_clusters': int(self._wait_clusters)}

    def wait_for_frame(self, idx: int, timeout_s: float = 0.06) -> bool:
        """R7' 未就绪有限等待（2026-12-12 run2 批次，native F3 定案 ≤60ms
        可中断——绝对上界非批次解码时长）。

        帧不在窗口且后台批次加载在途时等待 _preload_done（加载完成提前
        唤醒=可中断）。返回 True=帧已就绪；False=超时/无在途加载（调用方
        走产线侧重发路径）。渲染线程帧头内联等待——期间显示侧欠载重发
        兜底（underrun 口径不变；60ms=1.5 帧单帧样本不破 totP99<80ms）。"""
        try:
            data = self._segment_cache[self.current_segment]
            actual = idx % data['total_frames']
            preloader = self._preloader
            if (preloader.get_orifra(actual) is not None
                    and preloader.get_crop(actual) is not None):
                return True  # 已就绪（零等待）
            if preloader._is_preloading():
                # 自适应等待（2026-12-19 冷加载根修）：上一帧等满上限后本批次
                # 仍未就绪（冷启动/段切换典型 0.3–1.2s），自本帧起不再空等——
                # 批次明显不会在本帧内落地，逐帧空等 60ms 只会让产帧落后于
                # 播放（实测产帧速度仅为正常的约四成）。随后走单帧读盘补位
                # （~11ms），产帧回到一倍速以上，输出缓冲不再被抽空。
                wait_s = float(timeout_s)
                key = (self.current_segment,
                       getattr(preloader, '_preload_target_start', None))
                if (CharacterDataPack._adaptive_wait_enabled()
                        and getattr(self, '_stall_key', None) == key):
                    wait_s = min(wait_s, CharacterDataPack._adaptive_wait_s())
                t_wait = time.perf_counter()
                preloader._preload_done.wait(wait_s)  # 可提前唤醒
                done = preloader._preload_done.is_set()
                # 等待观测（渲染线程独占写）
                try:
                    self._wait_ms_total += (time.perf_counter() - t_wait) * 1000.0
                    self._wait_frames += 1
                    if (not done and wait_s >= float(timeout_s)
                            and getattr(self, '_stall_key', None) != key):
                        self._wait_clusters += 1  # 首帧等满上限=新的停顿簇
                except Exception:
                    pass
                self._stall_key = None if done else key
            # 2026-12-14 周期性卡碟根修：等待期间批可能已发布到 **other 槽**，
            # 但 get_orifra/get_crop 只读 current_slot——若不在此补一次
            # ensure_loaded 触发换槽，本帧即使批已就绪仍被判 miss（白等
            # 60ms + 重发），在非整数批段（如 total=288≠100 倍数）循环 wrap
            # 接缝处周期性成洞（画面定格+帧锁音频撕裂，~每段循环一次）。
            # ensure_loaded 幂等：批已发布→swap 到 other 使本帧命中；仍在
            # 加载→不换槽、返回 False 走既有重发兜底。正常帧首次 ensure 即
            # 命中、根本不进等待分支，故零稳态开销。
            self.ensure_loaded(idx)
            ready = (preloader.get_orifra(actual) is not None
                     and preloader.get_crop(actual) is not None)
            if not ready:
                # 2026-12-15 终局桥接：前置判定（peek）即将判 miss——若让调用
                # 方走重发+静音块路径，每帧 miss 向帧锁音频 FIFO 插 40ms 静音
                # （=撕裂）且画面定格。单帧磁盘读 ~6ms 入桥缓存，peek/get_frame
                # 命中，管线按"帧可用"正常渲染（真实 chunk 照常播放）。
                # REALFACE_MISS_DISK_BRIDGE=0 退役（fail-open 回重发）。
                if os.environ.get('REALFACE_MISS_DISK_BRIDGE', '1') != '0':
                    try:
                        self._bridge_put(self.current_segment, actual)
                        return True
                    except Exception:
                        pass  # 读盘失败 → fail-open 回重发
            return ready
        except Exception:
            return False  # fail-open：调用方走重发路径

    def peek_frame_ready(self, idx: int) -> bool:
        """R1'' miss 判定前置（2026-12-12 深夜根修批）：窗口命中零副作用判定
        ——在音频消费（_next_lip_frame）**之前**调用，miss 则调用方直接重发
        上一帧（chunk 留在 lip 队列不消费=音频指针不动，与 hold 帧语义同构：
        音频等口型）。修复 run2 缺陷：miss 判定后置导致 chunk 已消费入
        prebuffer+pixel-only 跳过 pop=prebuffer 只进不出→audio_prebuffer.put
        阻塞死锁（实播两连败）。"""
        try:
            data = self._segment_cache[self.current_segment]
            actual = idx % data['total_frames']
            if self._bridge_take(self.current_segment, actual) is not None:
                return True  # 桥缓存命中（wait 阶段单帧读盘垫住）
            preloader = self._preloader
            return (preloader.get_orifra(actual) is not None
                    and preloader.get_crop(actual) is not None)
        except Exception:
            return False  # fail-open：判定失败按 miss 处理（调用方重发）

    def _bridge_enabled(self) -> bool:
        return os.environ.get('REALFACE_MISS_DISK_BRIDGE', '1') != '0'

    def _bridge_put(self, seg: str, actual: int) -> None:
        """单帧磁盘读入桥缓存（wait_for_frame 专用；~6ms，含 crop H2D）。"""
        if not hasattr(self, '_bridge_lock'):
            self._bridge_lock = threading.Lock()
            self._bridge_cache = None
        data = self._segment_cache[seg]
        orifra = self._read_orifra_frame(data['orifra_files'][actual])
        img = cv2.imread(data['crop_files'][actual])
        if img is None:
            raise ValueError(f"bridge crop read failed: {data['crop_files'][actual]}")
        img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        tensor = torch.from_numpy(np.ascontiguousarray(
            img_rgb.astype(np.float32).transpose(2, 0, 1)) / 127.5 - 1.0)
        cropped = tensor.unsqueeze(0).to(self.device)
        with self._bridge_lock:
            self._bridge_cache = (seg, actual, orifra, cropped, None)

    def _bridge_take(self, seg: str, actual: int):
        """取桥缓存（段+帧号匹配才有效；不匹配=陈旧，返回 None）。"""
        lock = getattr(self, '_bridge_lock', None)
        if lock is not None:
            with lock:
                c = self._bridge_cache
        else:
            c = getattr(self, '_bridge_cache', None)
        if c is not None and c[0] == seg and c[1] == actual:
            return c[2], c[3], c[4]
        return None

    def record_miss(self, idx: int) -> None:
        """渲染线程确认一次素材 miss 后调用（与零副作用的 peek 分离）：
        常驻累计 miss 原因分桶，供 FPS 行 fmiswhy 定位长音频稳态 miss。"""
        try:
            data = self._segment_cache[self.current_segment]
            actual = idx % data['total_frames']
            self._classify_miss(actual, self._preloader)
        except Exception:
            self._miss_buckets['exception'] += 1

    def _classify_miss(self, actual, preloader):
        """常驻 miss 原因分桶（轻量、无字符串构造）。"""
        b = self._miss_buckets
        cur, other = preloader._current_slot, 1 - preloader._current_slot
        in_cur = preloader._is_in_batch(actual, cur)
        in_other = preloader._is_in_batch(actual, other)
        o_ready = preloader.get_orifra(actual) is not None
        c_ready = preloader.get_crop(actual) is not None
        if in_cur and (not o_ready or not c_ready):
            b['cur_slot_data_missing'] += 1
        elif in_other and preloader._is_preloading():
            b['other_loading'] += 1
        elif in_other and not preloader._is_preloading():
            b['other_loaded_not_swapped'] += 1
        elif (not in_cur and not in_other) and preloader._is_preloading():
            b['outside_loading'] += 1
        else:
            b['outside_no_load'] += 1
            # 常驻详细诊断（节流：每 25 次打一条）——帧不在任何槽且无预取，
            # 直接暴露 actual/total/双槽 start/preload，定位为何预取器没追。
            if b['outside_no_load'] % 25 == 1:
                print(f"[MissOutside] seg={self.current_segment} req={actual}"
                      f" total={preloader._segment_cache[self.current_segment]['total_frames']}"
                      f" cur_slot={cur} starts=({preloader._batch_starts[cur]},"
                      f"{preloader._batch_starts[other]}) preloading="
                      f"{preloader._is_preloading()} target="
                      f"{preloader._preload_target_start} gen={preloader._gen}")

    def miss_buckets(self) -> dict:
        """稳态 miss 原因分桶快照（FPS 行 fmiswhy 用）。"""
        return dict(self._miss_buckets)

    def miss_reason(self, idx: int) -> dict:
        """REALFACE_BATCH_TIMING 诊断：解析某帧为何未就绪（不改变状态）。

        返回当前段/双槽/预取状态与该帧的命中判定，供渲染线程 miss 点一次性
        打印，定位周期性缺帧的真因（wrap 落空 / 换槽竞态 / 仅 crop 未发布 /
        段不匹配）。"""
        try:
            seg = self.current_segment
            data = self._segment_cache[seg]
            total = data['total_frames']
            actual = idx % total
            pl = self._preloader
            cur, other = pl._current_slot, 1 - pl._current_slot
            return {
                "seg": seg, "idx": idx, "actual": actual, "total": total,
                "cur_slot": cur, "cur_start": pl._batch_starts[cur],
                "other_start": pl._batch_starts[other],
                "preloading": pl._is_preloading(),
                "preload_target": pl._preload_target_start,
                "in_cur": pl._is_in_batch(actual, cur),
                "in_other": pl._is_in_batch(actual, other),
                "orifra_ready": pl.get_orifra(actual) is not None,
                "crop_ready": pl.get_crop(actual) is not None,
            }
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"}

    def get_frame(self, idx: int) -> Tuple:
        """Get frame at index from current segment (batch-preloaded).

        IMPORTANT: Call ensure_loaded(idx) before this method to ensure
        the frame data is in the preloaded buffer.

        R1' 渲染线程去磁盘化：窗口 miss（段切换/批次边界/预加载在途）时
        **不再同步读盘**——返回 None 像素组件（meta/facemark 仍有效），调用方
        （render_loop._process_frame）判 orifra is None 产线侧重发。
        REALFACE_MISS_RESEND=0 时保留旧 disk fallback 行为（kill switch）。

        Args:
            idx: Frame index (can be any integer, will be modulo total_frames)

        Returns:
            Tuple of (orifra, cropped, meta, facemark, mask)
                - orifra: (H, W, 3) BGR uint8 numpy array, or **None on miss**
                  （去磁盘化启用时——调用方负责产线侧重发）
                - cropped: [1, 3, 256, 256] float tensor in [-1, 1], or None on miss
                - meta: Single metadata entry (structured array) — 始终有效
                - facemark: (68, 2) float32 numpy array — 始终有效
                - mask: (256, 256) float32 precomputed mouth mask, or None
        """
        data = self._segment_cache[self.current_segment]
        actual = idx % data['total_frames']

        # 桥缓存优先（wait 阶段单帧读盘；2026-12-15 终局桥接）
        bridged = self._bridge_take(self.current_segment, actual)
        if bridged is not None:
            b_orifra, b_cropped, b_mask = bridged
            return (b_orifra, b_cropped, data['metadata'][actual],
                    data['facemark'][actual], b_mask)

        # Try preloaded buffer first
        orifra = self._preloader.get_orifra(actual)
        cropped = self._preloader.get_crop(actual)
        mask = self._preloader.get_mask(actual)

        # R1' 去磁盘化 → 2026-12-15 磁盘桥接升级（WaitStall 实锤）：两类停顿
        # 现场——段切换后批0异步加载(~600ms)远超 60ms 等待窗 / 视频位置跳变后
        # 陈旧在途预取阻塞请求批——都产生 15-30 帧连续 miss（随机卡顿+帧锁音
        # 频撕裂+gaze/repair 深度门关闭）。单帧磁盘读 ~6ms（帧预算 15%）垫住
        # 生产节拍，后台批加载完成后自动回快路径。REALFACE_MISS_DISK_BRIDGE=0
        # 退役回 None+产线侧重发（R1' 原语义）。
        if (orifra is None or cropped is None) and self._miss_resend_enabled():
            if os.environ.get('REALFACE_MISS_DISK_BRIDGE', '1') == '0':
                return (None, None, data['metadata'][actual],
                        data['facemark'][actual], None)
            # 桥接：落到底部单帧磁盘读（orifra/crop 各一张 ~6ms）

        # kill switch 关闭态：旧 disk fallback（排障回退专用——开关启用态
        # 绝不走这里）
        if orifra is None:
            orifra = self._read_orifra_frame(data['orifra_files'][actual])
        if cropped is None:
            img = cv2.imread(data['crop_files'][actual])
            if img is None:
                raise ValueError(f"Failed to read crop: {data['crop_files'][actual]}")
            img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
            tensor = torch.from_numpy(
                np.ascontiguousarray(img_rgb.astype(np.float32).transpose(2, 0, 1)) / 127.5 - 1.0
            )
            cropped = tensor.unsqueeze(0).to(self.device)

        meta = data['metadata'][actual]
        facemark = data['facemark'][actual]

        return (orifra, cropped, meta, facemark, mask)

    @property
    def total_frames(self) -> int:
        """Get total number of frames in current segment."""
        data = self._segment_cache[self.current_segment]
        return data['total_frames']

    @property
    def resolution(self) -> tuple:
        """Get resolution of current segment frames (per-segment cache)."""
        return self.segment_resolution(self.current_segment)

    def segment_resolution(self, segment: str) -> tuple:
        """Get (H, W) of a segment's frames, cached after the first read."""
        res = self._resolution_cache.get(segment)
        if res is None:
            data = self._segment_cache[segment]
            # Read one orifra frame to determine resolution
            first_frame = self._read_orifra_frame(data['orifra_files'][0])
            res = first_frame.shape[:2]
            self._resolution_cache[segment] = res
        return res

    @property
    def preload_stats(self) -> dict:
        """Diagnostics from the batch preloader."""
        return self._preloader.stats

    def get_model_paths(self) -> dict:
        """Get paths to model checkpoints."""
        if not os.path.exists(self.checkpoint_dir):
            raise FileNotFoundError(f"Checkpoint directory not found: {self.checkpoint_dir}")

        audio2lip_path = os.path.join(self.checkpoint_dir, "audio2lip.pt")
        generator_path = os.path.join(self.checkpoint_dir, "new.pt")

        if not os.path.exists(audio2lip_path):
            raise FileNotFoundError(f"Audio2Lip model not found: {audio2lip_path}")
        if not os.path.exists(generator_path):
            raise FileNotFoundError(f"Generator model not found: {generator_path}")

        return {
            'audio2lip': audio2lip_path,
            'generator': generator_path,
        }

    def close(self):
        """Release GPU memory."""
        self._prefetch.cancel()
        self._preloader.close()
        self._preloader.reset('')
        for segment_data in self._segment_cache.values():
            segment_data.clear()
        self._segment_cache.clear()
