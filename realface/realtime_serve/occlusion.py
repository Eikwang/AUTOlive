# -*- coding: utf-8 -*-
"""AUTO-5 遮挡掩码：预处理 facemark 的逐帧人脸可信度判定（纯 numpy，无 torch）。

背景（AUTO-5 调查报告 §1）：预处理唯一的无脸信号是「S3FD 未出框 → 全 NaN 关键点」；
嘴部被遮挡时 dlib 仍会回归出 68 个点（形状回归无拒绝语义），S3FD 还常在部分遮挡下
持续出框——这些「伪合法帧」进生成器后把嘴画在遮挡物上（直播观感：举起衣服展示，
衣服上出现假嘴巴）。实测素材 VID20261221085639 遮挡区帧间关键点位移 max=132px
（干净素材 p99=11px/max=24px），几何位移是最强且零成本的遮挡信号。

本模块是遮挡判定的**单一来源**，两处消费：
  1. 运行期：sequence_frame_pack._load_segment 加载时算好整段掩码（离线 numpy，
     不进 25fps 实时环），RenderLoop 逐帧查表决定直通；
  2. 预处理期：data_preprocess/mark_occlusion.py（AUTO-5 方案 A）用同一算法把
     伪合法帧改写为全 NaN（运行期契约不变，老版本服务也能受益）。

判定规则（段级自适应 + 滞回，防低头/侧脸/快速运动误杀）：
  1. 基础无效：预处理未检出人脸的全 NaN 帧（现有画外音直通契约，语义不变）；
  2. 可疑帧：与相邻可信帧的单帧 68 点最大位移超过阈值
     thr = max(SHIFT_FLOOR_PX, SHIFT_K_MED × 段内位移中位数)
     ——段级中位数吸收分辨率/人物尺寸差异；绝对下限兜底静态人脸段；
  3. 孤立帧：左右相邻帧均无效（NaN/可疑）的孤立可信帧（遮挡区内的检测闪烁）
     一并判可疑——它没有可靠的过渡上下文；
  4. 滞回整形：孤立于两段可信区之间的短可疑游程（< MIN_SUSPECT_RUN 帧）回捞为
     可信（快速运动误杀防护），与 prepare_gaze_data.remove_short_runs 同思路；
  5. 与 NaN 游程相邻/交叠的可疑帧不回捞——遮挡区边沿是假嘴巴高发位。

掩码为 np.bool_（每帧 1 字节，N 帧段 = N 字节常驻，_segment_cache 随段缓存，
无独立生命周期 → 零新增常驻增长面）。

环境变量（默认值即可，无需配置；为极端素材留调参口）：
  REALFACE_OCCL_SHIFT_FLOOR_PX   位移绝对下限（默认 20）
  REALFACE_OCCL_SHIFT_K_MED      中位数倍率（默认 8）
  REALFACE_OCCL_MIN_SUSPECT_RUN  可疑游程回捞门槛（默认 5；游程 ≥ 门槛不回捞）
"""
import os
import warnings

import numpy as np

_SHIFT_FLOOR_PX = 20.0
_SHIFT_K_MED = 8.0
# 进入/离开可疑帧会把游程两端各扩 1 帧——默认门槛 5 = 放行「本体 ≤2 帧」的
# 孤立快速运动闪烁，同时仍拦截实测遮挡边沿游程（VID 素材 5-8 帧）。
_MIN_SUSPECT_RUN = 5
_APPEAR_K = 0.0         # 全局外观阈值倍率（0=关闭）。round-2 校准：K=2.0/3.0 在
                        # 55 段俯仰姿态下分别误杀 19%/11%（下颌-前额色度随姿态
                        # 系统性漂移，段级阈值无法与遮挡分离）——遮挡证据只信
                        # NaN 边沿警戒带（下方 APPEAR_GUARD_*），那里有「确凿
                        # 检测失败」作锚，色度抬升才有遮挡语义
_APPEAR_FLOOR = 1.0     # 外观分数绝对下限（超低中位数段的噪声兜底）
_GUARD_K = 1.2          # NaN 边沿警戒带外观阈值 = K × 段中位数（round-2 校准：
                        # 白色遮挡物色度中性——1.5× 漏掉起点 135-137/终点 360-364
                        # 与第二遮挡起点 324-326；1.2× 全覆盖。代价=NaN 边沿少量
                        # 可信帧被保守直通（真实画面定格 ≤3 帧）；清洁素材无
                        # NaN 帧，警戒带零触发面）
_GUARD_W = 24           # NaN 边沿警戒带宽（帧；≈0.96s@25fps；round-2 实测遮挡
                        # 物收起段 355-377 需覆盖到 NaN 终点后 24 帧）


def _param(name_suffix: str, default: float) -> float:
    try:
        return float(os.environ.get('REALFACE_OCCL_' + name_suffix, default))
    except (TypeError, ValueError):
        return default


_MEDFILT_K = 9          # deviation-reference temporal median window (odd)
_MEDFILT_CHUNK = 1024   # frames per deviation chunk (peak mem ≈ chunk×K×136×4B)


def _median_deviation(fm32: np.ndarray, k: int = _MEDFILT_K,
                      chunk: int = _MEDFILT_CHUNK) -> np.ndarray:
    """Per-frame max landmark deviation from the temporal median trajectory.

    NaN-aware (nanmedian over each window); NaN frames yield NaN deviation.
    Edge-padded, chunked so peak allocation stays at chunk×k×68×2×4 bytes.
    """
    n = fm32.shape[0]
    pad = k // 2
    out = np.full(n, np.nan, dtype=np.float32)
    padded = np.pad(fm32, ((pad, pad), (0, 0), (0, 0)), mode='edge')
    for s in range(0, n, chunk):
        e = min(n, s + chunk)
        windows = np.stack([padded[s + o:e + o] for o in range(k)], axis=1)
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', RuntimeWarning)  # 全 NaN 窗（段内长 NaN 游程序）
            med = np.nanmedian(windows, axis=1)
            out[s:e] = np.nanmax(np.abs(fm32[s:e] - med), axis=(1, 2))
    return out


def compute_face_validity_mask(facemark: np.ndarray,
                               appearance_score: np.ndarray = None,
                               shift_floor_px: float = None,
                               shift_k_med: float = None,
                               min_suspect_run: int = None):
    """Compute the per-frame occlusion-aware face-validity mask.

    Args:
        facemark: (N, 68, 2) float array in 256-crop space (preprocessed).
        appearance_score: optional (N,) per-frame mouth-appearance deviation
            (round-2: 嘴区像素外观对段自身模板的偏离，由 mark_occlusion.py 离线
            计算——几何信号对「dlib 平滑错锁/部分遮挡」双盲，外观分数实测
            遮挡区达中位数 5 倍+). None → geometry-only.
        shift_floor_px: absolute single-frame displacement floor (px in 256
            space). None → REALFACE_OCCL_SHIFT_FLOOR_PX (default 20).
        shift_k_med: segment-median multiplier for the adaptive threshold.
            None → REALFACE_OCCL_SHIFT_K_MED (default 8).
        min_suspect_run: suspect runs shorter than this, isolated between
            trusted stretches, are rehabilitated. None →
            REALFACE_OCCL_MIN_SUSPECT_RUN (default 5; the enter/leave rule
            pads a run by one frame on each side, so the effective core
            allowance is ≤2 frames).

    Returns:
        (mask, stats):
        mask   — (N,) bool; True = frame trusted for mouth inference.
        stats  — dict with counts for load-time logging / calibration:
            frames, base_invalid (NaN frames), suspect_masked
            (geometry+appearance-masked valid-looking frames),
            rehabilitated, appearance_masked, guard_masked,
            median_shift_px, threshold_px, appearance_thr.
    """
    if shift_floor_px is None:
        shift_floor_px = _param('SHIFT_FLOOR_PX', _SHIFT_FLOOR_PX)
    if shift_k_med is None:
        shift_k_med = _param('SHIFT_K_MED', _SHIFT_K_MED)
    if min_suspect_run is None:
        min_suspect_run = int(_param('MIN_SUSPECT_RUN', _MIN_SUSPECT_RUN))

    stats = {'frames': 0, 'base_invalid': 0, 'suspect_masked': 0,
             'rehabilitated': 0, 'appearance_masked': 0, 'guard_masked': 0,
             'median_shift_px': float('nan'), 'threshold_px': float('nan'),
             'appearance_thr': float('nan')}
    if facemark is None or facemark.ndim != 3 or facemark.shape[0] == 0:
        return np.zeros(0, dtype=bool), stats

    n = facemark.shape[0]
    stats['frames'] = n

    # 1) Base invalidity: preprocessing wrote all-NaN landmarks for undetected
    #    faces (the existing voiceover passthrough contract — unchanged).
    valid = ~np.isnan(facemark.astype(np.float32)).any(axis=(1, 2))
    stats['base_invalid'] = int((~valid).sum())

    # 2) Single-frame displacement on valid→valid transitions only.
    suspect = np.zeros(n, dtype=bool)
    guard = np.zeros(n, dtype=bool)   # 2d 警戒带帧（不可回捞，见规则 4）
    fm32 = facemark.astype(np.float32)
    if n >= 2:
        with np.errstate(invalid='ignore'):
            step = np.abs(np.diff(fm32, axis=0)).max(axis=(1, 2))
        trans = valid[:-1] & valid[1:]
        d = np.where(trans, step, np.nan)
        finite = np.isfinite(d)
        if finite.any():
            med = float(np.nanmedian(d[finite]))
            thr = max(float(shift_floor_px), float(shift_k_med) * med)
            stats['median_shift_px'] = med
            stats['threshold_px'] = thr
            over = finite & (step > thr)
            # A frame is suspect when entering OR leaving it jumps implausibly.
            suspect[:-1] |= over
            suspect[1:] |= over

            # 2b) Sustained mis-lock: dlib locks onto the occluder and tracks
            # it smoothly — per-frame steps stay small while the trajectory
            # drifts off the true face path. Flag frames whose landmarks
            # deviate from a NaN-aware temporal median (window 9) — a stable
            # garbage block ≤4 frames sits in the median minority and pops
            # out; longer blocks almost always carry step violations or NaN
            # anchors anyway. Chunked to keep peak memory ~MB-scale.
            dev = _median_deviation(fm32)
            with np.errstate(invalid='ignore'):
                dev_over = valid & np.isfinite(dev) & (dev > thr)
            suspect |= dev_over

    # 2c/2d) Appearance evidence (round-2): geometry is blind when dlib
    # regresses smooth, plausible landmarks onto a partially occluded mouth.
    sc = None
    if appearance_score is not None:
        sc = np.asarray(appearance_score, np.float32)
        if sc.shape[0] == len(valid):
            finite_sc = np.isfinite(sc)
            med_sc = float(np.nanmedian(sc[valid & finite_sc])) \
                if (valid & finite_sc).any() else float('nan')
            if np.isfinite(med_sc) and med_sc > 0:
                thr_a = max(_param('APPEAR_FLOOR', _APPEAR_FLOOR),
                            _param('APPEAR_K', _APPEAR_K) * med_sc) \
                    if _param('APPEAR_K', _APPEAR_K) > 0 else None
                stats['appearance_thr'] = float('nan') if thr_a is None else thr_a
                if thr_a is not None:
                    appear_over = valid & finite_sc & (sc > thr_a)
                    stats['appearance_masked'] = int(appear_over.sum())
                    suspect |= appear_over

                # 2d) NaN-edge guard band: frames near a NaN run must clear a
                # STRICTER appearance bar (dlib 可信地「脑补」标准嘴位 — 遮挡
                # 起点/结束处的分数只是轻中度抬升，round-2 实测 1.5-2× 中位数).
                # 清洁素材全段无 NaN 帧 → 警戒带从不触发（零误杀面）。
                guard_w = int(_param('APPEAR_GUARD_W', _GUARD_W))
                guard_k = _param('APPEAR_GUARD_K', _GUARD_K)
                thr_g = max(_param('APPEAR_FLOOR', _APPEAR_FLOOR),
                            guard_k * med_sc)
                invalid = ~valid
                if invalid.any() and guard_w > 0:
                    inv_idx = np.flatnonzero(invalid)
                    pos = np.arange(n)
                    lo = np.searchsorted(inv_idx, pos - guard_w, side='left')
                    hi = np.searchsorted(inv_idx, pos + guard_w, side='right')
                    near = (hi > lo)
                    guard = (valid & near & finite_sc & (sc > thr_g))
                    stats['guard_masked'] = int(guard.sum())
                    suspect |= guard

    # 3) Isolated trusted frame with both neighbors invalid — detection
    #    flicker inside an occlusion, no reliable transition context.
    if n >= 3:
        isolated = valid[1:-1] & ~valid[:-2] & ~valid[2:]
        suspect[1:-1] |= isolated

    # 4) Hysteresis: rehabilitate short suspect runs fully isolated between
    #    trusted stretches (fast-motion false positives). Runs touching any
    #    NaN frame or the sequence boundary stay masked. Guard-band frames
    #    (round-2 2d) never rehabilitate——它们紧邻确凿的检测失败区，色度抬升
    #    有遮挡语义（否则遮挡起点/终点最严重的几帧会被短游程回捞重新放行，
    #    round-2 实测 VID 素材 327-330 帧嘴部正被遮挡物覆盖）。
    no_rehab = guard.copy()
    mask = valid & ~suspect
    i = 0
    while i < n:
        if not suspect[i]:
            i += 1
            continue
        j = i
        while j < n and suspect[j]:
            j += 1
        run = j - i
        left_ok = i > 0 and bool(mask[i - 1])
        right_ok = j < n and bool(mask[j])
        if (run < int(min_suspect_run) and left_ok and right_ok
                and valid[i:j].all() and not no_rehab[i:j].any()):
            mask[i:j] = True
            stats['rehabilitated'] += run
        i = j

    stats['suspect_masked'] = int((valid & ~mask).sum())
    return mask, stats
