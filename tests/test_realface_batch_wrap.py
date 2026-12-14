# -*- coding: utf-8 -*-
"""回归锁：非整数批次长度的段循环 wrap 接缝不得周期性缺帧。

背景（2026-12-14 周期性卡碟真机定案）：total 不是 BATCH_SIZE(100) 整数倍
（如 288）时，段尾循环 wrap 接缝处下一帧恰好在边界附近发布到 **other 槽**，
而 wait_for_frame 等待结束后直接读只认 current_slot 的 get_orifra/get_crop，
没有再换槽 → 本帧已就绪却被判 miss（白等 60ms+重发），每段循环周期成一个
~6 帧（250ms）洞；帧锁音频（声卡垫底仅 120ms）同步撕裂=DVD 卡碟感。

本测试用真实 BatchPreloader 双槽状态机 + 真实 CharacterDataPack.wait_for_frame
（绑定到最小 shim），桩解码为可控异步延迟，钉死：接缝竞态延迟（<60ms 等
待窗）内，整段循环零缺帧。
"""
import os
import sys
import time
from types import SimpleNamespace

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from realface.realtime_serve.sequence_frame_pack import (  # noqa: E402
    BatchPreloader, CharacterDataPack)


class _FakeBatch:
    def __init__(self, n):
        self.shape = (n, 3, 256, 256)

    def __getitem__(self, sl):
        return "CROP"


def _make_preloader(total, delay_ms, monkeypatch):
    cache = {"S": {"total_frames": total,
                   "orifra_files": [f"o{i}" for i in range(total)],
                   "crop_files": [f"c{i}" for i in range(total)],
                   "metadata": [None] * total,
                   "facemark": None}}
    bp = BatchPreloader(cache, device="cpu", compositor=None)

    def fake_load(self, slot, start_idx, segment, gen):
        count = min(self.BATCH_SIZE, total - start_idx)
        if delay_ms:
            time.sleep(delay_ms / 1000.0)
        if gen != self._gen:
            return
        with self._preload_lock:
            self._orifra_bufs[slot] = [f"O{start_idx + i}" for i in range(count)]
            self._crop_bufs[slot] = _FakeBatch(count)
            self._mask_bufs[slot] = [None] * count
            self._facemark_bufs[slot] = [None] * count
            self._pristine_bufs[slot] = [None] * count
            self._batch_starts[slot] = start_idx

    monkeypatch.setattr(BatchPreloader, "_load_batch_sync", fake_load)
    # load_initial 会同步装批 0，走真实 _load_batch_sync（已被桩）。
    bp._reset_locked("S")
    bp._batch_starts[:] = [-1, -1]
    bp._current_slot = 0
    bp.load_initial("S")
    return bp


def _bind_wait(bp, total):
    """把真实 CharacterDataPack.wait_for_frame 绑到最小 shim 上执行。"""
    shim = SimpleNamespace(
        current_segment="S",
        _segment_cache={"S": {"total_frames": total}},
        _preloader=bp)

    def ensure(idx):
        bp.ensure_loaded(idx % total, "S")

    shim.ensure_loaded = ensure
    return lambda idx, timeout=0.06: CharacterDataPack.wait_for_frame(
        shim, idx, timeout)


def _peek(bp, total, idx):
    actual = idx % total
    return (bp.get_orifra(actual) is not None
            and bp.get_crop(actual) is not None)


@pytest.mark.parametrize("total", [288, 893, 8940, 49, 33])
def test_non_integer_batch_segment_loop_no_wrap_miss(total, monkeypatch):
    # 30ms：接缝处下一批在 60ms 等待窗内发布（真机该竞态的典型量级）。
    bp = _make_preloader(total, delay_ms=30.0, monkeypatch=monkeypatch)
    wait = _bind_wait(bp, total)
    misses = []
    for f in range(total * 3):  # 三圈段循环
        idx = f % total
        bp.ensure_loaded(idx, "S")
        if not _peek(bp, total, idx):
            wait(idx, 0.06)
        if not _peek(bp, total, idx):
            misses.append(idx)
    assert not misses, (
        f"total={total} 段循环接缝缺帧 {len(misses)} 处，样本={misses[:8]}")


def test_wait_swaps_to_newly_published_other_slot(monkeypatch):
    """直接锁：等待期间批发布到 other，wait_for_frame 必须换槽使本帧命中。"""
    total = 288
    bp = _make_preloader(total, delay_ms=20.0, monkeypatch=monkeypatch)
    wait = _bind_wait(bp, total)
    # 推进到批 100 边界：首帧 100 触发 ensure（other 在加载），wait 应换槽。
    idx = 100
    bp.ensure_loaded(idx, "S")
    ok = wait(idx, 0.06)
    assert ok, "批 100 在等待窗内发布后应换槽命中（wait_for_frame 未 re-ensure=回归）"
    assert bp._current_slot == 1 or _peek(bp, total, idx)
