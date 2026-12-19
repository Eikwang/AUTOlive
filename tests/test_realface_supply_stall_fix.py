# -*- coding: utf-8 -*-
"""回归锁：数字人素材供给停顿根修（2026-12-19 卡顿根修 S1/S2/S3/S5）。

背景（当日生产日志 + 离线复现定案）：
- 素材 pingpong 往返播放，但批次预加载器恒按正方向预取「下一批」——倒放段
  每越过一个批次边界，请求批都未加载（渲染线程逐帧等待 60ms）。有素材等待
  的窗口 underrun 率是正常窗口的 24–49 倍，93% 的 underrun 落在其中。
- 立即切换拿不到预热批即冷启动；冷加载期间每个未就绪帧空等 60ms，产帧
  速度只有正常的约四成。
- 视线/修复门控按瞬时缓冲深度判定，一次浅跌就让视线修正整段消失。

本文件用可控的确定性装置钉死修复后的行为（纯 CPU，不依赖素材与 GPU）。
"""
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (BASE, os.path.join(BASE, "realface")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("cv2", reason="RealFace 域需要 cv2（主环境缺省，runtime312 运行）")
pytest.importorskip("torch", reason="RealFace 域需要 torch（主环境缺省，runtime312 运行）")

from realface.realtime_serve.sequence_frame_pack import (  # noqa: E402
    BatchPreloader, CharacterDataPack)


# ---------------------------------------------------------------- 装置

class _FakeBatch:
    def __init__(self, n):
        self.shape = (n, 3, 256, 256)

    def __getitem__(self, sl):
        return "CROP"


class _FakeThread:
    """替代预取线程：由测试显式控制「加载完成」时刻（确定性，无真实线程）。"""

    def __init__(self):
        self.alive = True

    def is_alive(self):
        return self.alive


def _cache(total):
    return {"S": {"total_frames": total,
                  "orifra_files": [f"o{i}" for i in range(total)],
                  "crop_files": [f"c{i}" for i in range(total)],
                  "metadata": [None] * total,
                  "facemark": None}}


def _publish(self, slot, start_idx, segment, gen):
    count = min(self.BATCH_SIZE, self._segment_cache[segment]["total_frames"] - start_idx)
    if gen != self._gen:
        return
    with self._preload_lock:
        self._orifra_bufs[slot] = [f"O{start_idx + i}" for i in range(count)]
        self._crop_bufs[slot] = _FakeBatch(count)
        self._mask_bufs[slot] = [None] * count
        self._facemark_bufs[slot] = [None] * count
        self._pristine_bufs[slot] = [None] * count
        self._batch_starts[slot] = start_idx


def _deferred_preloader(total, monkeypatch, latency_frames):
    """确定性预加载器：批次加载在被请求后第 latency_frames 次 pump() 完成。"""
    bp = BatchPreloader(_cache(total), device="cpu", compositor=None)
    pending = []

    def fake_start(self, slot, start_idx, segment):
        self._preload_done.clear()
        self._preload_target_start = start_idx
        self._preload_target_slot = slot
        th = _FakeThread()
        self._preload_thread = th
        pending.append({"slot": slot, "start": start_idx, "segment": segment,
                        "gen": self._gen, "age": 0, "th": th})

    monkeypatch.setattr(BatchPreloader, "_load_batch_sync", _publish)
    monkeypatch.setattr(BatchPreloader, "_start_preload", fake_start)

    def pump():
        for p in list(pending):
            p["age"] += 1
            if p["age"] >= latency_frames:
                _publish(bp, p["slot"], p["start"], p["segment"], p["gen"])
                p["th"].alive = False
                pending.remove(p)
                if not pending:
                    bp._preload_thread = None
                    bp._preload_done.set()

    bp._reset_locked("S")
    bp._batch_starts[:] = [-1, -1]
    bp._current_slot = 0
    bp.load_initial("S")
    pending.clear()          # 从「仅批 0 已加载、无在途」的干净状态出发
    bp._preload_thread = None
    bp._preload_done.set()
    bp._batch_starts[1] = -1
    bp._orifra_bufs[1] = None
    bp._crop_bufs[1] = None
    return bp, pump


def _ready(bp, total, idx):
    a = idx % total
    return (bp.get_orifra(a) is not None and bp.get_crop(a) is not None)


def _walk(bp, pump, total, order, direction_of):
    """按帧遍历，返回「到达时素材尚未就绪」的帧号（跳过起始预热期）。"""
    not_ready = []
    latency = 5
    for n, idx in enumerate(order):
        bp.ensure_loaded(idx, "S", direction_of(n, idx))
        if n >= latency and not _ready(bp, total, idx):
            not_ready.append(idx)
        pump()
    return not_ready


# ---------------------------------------------------------------- S1 倒放预取

@pytest.mark.parametrize("total", [893, 49, 288])
def test_reverse_playback_has_no_boundary_stall(monkeypatch, total):
    """S1 核心：倒放时下一批按反方向预取——整段倒放每越过一个批次边界，
    素材都已就绪（修复前：每个边界连续数帧未就绪）。"""
    bp, pump = _deferred_preloader(total, monkeypatch, latency_frames=5)
    not_ready = _walk(bp, pump, total, range(total - 1, -1, -1),
                      lambda n, idx: -1)
    assert not not_ready, f"倒放仍有 {len(not_ready)} 帧到达时未就绪: {not_ready[:8]}"


def test_forward_direction_in_reverse_is_the_old_stall(monkeypatch):
    """根因对照：倒放却按正方向预取（修复前行为）——每个批次边界必有帧
    到达时未就绪。此用例钉死「方向」正是倒放停顿的充要条件。"""
    total = 893
    bp, pump = _deferred_preloader(total, monkeypatch, latency_frames=5)
    not_ready = _walk(bp, pump, total, range(total - 1, -1, -1),
                      lambda n, idx: 1)
    assert not_ready, "按正方向预取的倒放 traversal 应出现边界未就绪帧"
    # 首个未就绪帧正好是刚越过批次边界的那一帧（799 → 批 [700,800)）
    assert not_ready[0] % 100 == 99
    assert len(not_ready) >= 5 * 5, "每个批次边界都有连续多帧未就绪"


def test_pingpong_full_period_no_stall_including_turns(monkeypatch):
    """S1 往返全程（含顶部/底部两个折返点）：方向由显示序位置计算，整周期
    零未就绪帧——折返点处另一槽的旧批次有充足余量被替换。"""
    from realtime_serve.frame_index import pingpong_frame_idx
    total = 493
    bp, pump = _deferred_preloader(total, monkeypatch, latency_frames=5)
    period = 2 * total - 2
    positions = list(range(period * 2))

    def dir_of(n, _idx):
        p = positions[n] % period
        return 1 if p < total - 1 else -1

    order = [pingpong_frame_idx(p, total) for p in positions]
    not_ready = _walk(bp, pump, total, order, dir_of)
    assert not not_ready, f"pingpong 全程仍有未就绪帧: {not_ready[:8]}"


def test_kill_switch_restores_forward_only_prefetch(monkeypatch):
    """逃生口：REALFACE_PREFETCH_DIRECTION=0 时忽略方向（恒正方向预取）。"""
    total = 893
    monkeypatch.setenv("REALFACE_PREFETCH_DIRECTION", "0")
    bp, pump = _deferred_preloader(total, monkeypatch, latency_frames=5)
    not_ready = _walk(bp, pump, total, range(total - 1, -1, -1),
                      lambda n, idx: -1)
    assert not_ready, "开关关闭后应回退旧行为（倒放边界未就绪）"


@pytest.mark.parametrize("total,start,expected", [
    (893, 0, 800),      # 越首折回最后一个不满批
    (8940, 0, 8900),
    (288, 100, 0),
    (893, 800, 700),    # 尾部不满批向上一批
    (49, 0, 0),         # 单批次段：折回自身
])
def test_reverse_next_batch_wrap_rule(monkeypatch, total, start, expected):
    bp, _ = _deferred_preloader(total, monkeypatch, latency_frames=5)
    bp._current_slot = 0
    bp._batch_starts[0] = start
    bp._batch_starts[1] = -1
    bp._maybe_preload_next("S", total, -1)
    assert bp._preload_target_start == expected


def test_pack_remembers_play_direction(monkeypatch):
    """CharacterDataPack.ensure_loaded 记住方向：wait_for_frame 内部的
    ensure 复调（不传方向）沿用上一次方向。"""
    monkeypatch.setattr(BatchPreloader, "_start_preload", lambda *a, **k: None)
    cd = CharacterDataPack.__new__(CharacterDataPack)
    cd.current_segment = "S"
    cd._segment_cache = {"S": {"total_frames": 893}}
    cd._preloader = BatchPreloader(cd._segment_cache, device="cpu", compositor=None)
    cd.ensure_loaded(5, -1)
    assert cd._play_direction == -1
    cd.ensure_loaded(6)
    assert cd._play_direction == -1
    cd.ensure_loaded(7, 1)
    assert cd._play_direction == 1


def test_backward_jump_into_published_batch_swaps_immediately(monkeypatch):
    """回跳换槽根修（加深输出缓冲后暴露）：句首 flush 丢弃未显示帧，取帧
    位置向后跳最多 buffer_frames 帧；若落回**已发布**的 other 批，而在途预取
    的目标槽正是该槽——必须作废在途预取并立即换槽，而不是等待一个加载周期
    （等待结束后该批已被覆盖，还要重新冷加载）。"""
    total = 893
    bp, pump = _deferred_preloader(total, monkeypatch, latency_frames=5)
    _walk(bp, pump, total, range(0, 103), lambda n, i: 1)
    # 现场复刻：cur=[100,200)，other=[0,100) 已发布，在途预取批 200 目标=other 槽
    assert bp._batch_starts[0] == 0 and bp._batch_starts[1] == 100
    assert bp._current_slot == 1 and bp._is_preloading()
    gen_before = bp._gen
    bp.ensure_loaded(90, "S", 1)                  # 回跳到 90（在 other 批）
    assert _ready(bp, total, 90), "回跳帧所在批次已发布，却被判未就绪"
    assert bp._gen == gen_before + 1, "覆盖该批的在途预取未被作废"
    pump()                                        # 陈旧预取完成后不得覆盖 [0,100)
    for _ in range(6):
        pump()
    assert bp._batch_starts[1 - bp._current_slot] == 100
    # 位置继续前进：落回的批仍在窗口内，正常换槽
    bp.ensure_loaded(101, "S", 1)
    assert _ready(bp, total, 101)


def test_forward_jump_into_published_other_not_blocked_by_cur_target_load(monkeypatch):
    """在途预取目标不是 other 槽（不会覆盖 other 批）时，同样立即换槽。"""
    total = 893
    bp, pump = _deferred_preloader(total, monkeypatch, latency_frames=5)
    _walk(bp, pump, total, range(0, 103), lambda n, i: 1)
    # 人为把在途目标标记为 cur 槽（等价于「冷启动时 cur 槽为空」的加载形态）
    bp._preload_target_slot = bp._current_slot
    gen_before = bp._gen
    bp.ensure_loaded(90, "S", 1)
    assert _ready(bp, total, 90)
    assert bp._gen == gen_before, "不覆盖 other 批的在途预取不应被作废"


# ---------------------------------------------------------------- S3 自适应等待

def _threaded_preloader(total, delay_ms, monkeypatch):
    """真实线程版装置（沿用 test_realface_batch_wrap 的桩形态）。"""
    bp = BatchPreloader(_cache(total), device="cpu", compositor=None)

    def slow_load(self, slot, start_idx, segment, gen):
        time.sleep(delay_ms / 1000.0)
        _publish(self, slot, start_idx, segment, gen)

    monkeypatch.setattr(BatchPreloader, "_load_batch_sync", slow_load)
    bp._reset_locked("S")
    bp._batch_starts[:] = [-1, -1]
    bp._current_slot = 0
    bp.load_initial("S")
    return bp


def _wait_fn(bp, total):
    shim = SimpleNamespace(current_segment="S",
                           _segment_cache={"S": {"total_frames": total}},
                           _preloader=bp)
    shim.ensure_loaded = lambda idx: bp.ensure_loaded(idx % total, "S")
    return lambda idx, timeout=0.06: CharacterDataPack.wait_for_frame(
        shim, idx, timeout)


def test_adaptive_wait_skips_idle_wait_on_consecutive_cold_frames(monkeypatch):
    """S3：同一在途批次的第 2 个未就绪帧起不再空等 60ms（冷加载期间产帧
    不再落后于播放）。"""
    total = 893
    bp = _threaded_preloader(total, 300.0, monkeypatch)   # 批次加载 300ms
    wait = _wait_fn(bp, total)
    idx = 450                                              # 批 400 未加载=冷启动
    bp.ensure_loaded(idx, "S")
    t0 = time.perf_counter()
    ok1 = wait(idx, 0.06)
    first = time.perf_counter() - t0
    assert ok1 is False
    assert first >= 0.05, "停顿簇首帧仍应给批次一个完整等待窗"
    t1 = time.perf_counter()
    wait(idx, 0.06)
    second = time.perf_counter() - t1
    assert second < 0.03, f"连续未就绪帧仍在空等（{second * 1000:.0f}ms）"


def test_adaptive_wait_kill_switch(monkeypatch):
    total = 893
    monkeypatch.setenv("REALFACE_ADAPTIVE_WAIT", "0")
    bp = _threaded_preloader(total, 300.0, monkeypatch)
    wait = _wait_fn(bp, total)
    idx = 450
    bp.ensure_loaded(idx, "S")
    wait(idx, 0.06)
    t1 = time.perf_counter()
    wait(idx, 0.06)
    assert time.perf_counter() - t1 >= 0.05, "开关关闭后应回退固定 60ms 等待"


def test_wait_stats_count_clusters_and_ms():
    """S6 观测：等待毫秒/等待帧数/停顿簇数累计正确。"""
    cd = CharacterDataPack.__new__(CharacterDataPack)
    cd.current_segment = "S"
    cd._segment_cache = {"S": {"total_frames": 10}}
    cd._stall_key = None
    cd._wait_ms_total = 0.0
    cd._wait_frames = 0
    cd._wait_clusters = 0
    rel = threading.Event()
    cd._preloader = SimpleNamespace(
        _preload_target_start=0, _is_preloading=lambda: True,
        _preload_done=SimpleNamespace(wait=lambda s: rel.wait(0.05),
                                      is_set=lambda: False),
        get_orifra=lambda a: None, get_crop=lambda a: None)
    cd.ensure_loaded = lambda idx, direction=None: None
    cd._bridge_enabled = lambda: False
    cd.wait_for_frame(3, 0.05)
    cd.wait_for_frame(4, 0.05)
    cd.wait_for_frame(5, 0.05)
    st = cd.wait_stats()
    assert st["wait_frames"] == 3
    assert st["wait_clusters"] == 1        # 三帧同属一个停顿簇
    assert st["wait_ms"] >= 45.0           # 首帧等满，后续帧不空等


# ---------------------------------------------------------------- S1 方向计算

def _loop(**attrs):
    from realtime_serve.render_loop import RenderLoop
    rl = RenderLoop.__new__(RenderLoop)
    rl._flushed_frames = 0
    rl._video_base = 0
    rl._clock = time.perf_counter
    rl._segment_lock = threading.RLock()
    for k, v in attrs.items():
        setattr(rl, k, v)
    return rl


def test_video_direction_matches_pingpong_frame_order():
    """渲染循环的播放方向与 pingpong 帧序同源：+1 时下一帧序号递增，
    -1 时递减（周期回绕处单独校验）。"""
    from realtime_serve.frame_index import pingpong_frame_idx
    total = 50
    period = 2 * total - 2
    rl = _loop(_seg_loop_mode="pingpong")
    for pos in range(period + 5):
        rl._frame_index = pos
        d = rl._video_direction(total)
        cur = pingpong_frame_idx(pos, total)
        nxt = pingpong_frame_idx(pos + 1, total)
        if d > 0:
            assert nxt == cur + 1 or nxt == 0, (pos, cur, nxt)
        else:
            assert nxt == cur - 1, (pos, cur, nxt)
        # 倒放段恰好覆盖显示序位置的另一半
        if pos % period >= total - 1:
            assert d == -1


def test_video_direction_is_forward_for_loop_mode():
    rl = _loop(_seg_loop_mode="loop", _frame_index=12345)
    assert rl._video_direction(893) == 1


# ---------------------------------------------------------------- S5 门控防抖

def _gated_loop(depth):
    import numpy as np
    from realtime_serve.output_buffer import FrameBuffer
    rl = _loop(face_repair_mode="adaptive", gaze_mode="adaptive",
               _gate_hysteresis=True, _gaze_min_buffer=4.0, _gaze_grace=0,
               _gaze_gate_offs=0, _dip_repair_frames=0, _dip_gaze_frames=0)
    rl.frame_buffer = FrameBuffer(capacity=16, reserve=5)
    for _ in range(depth):
        rl.frame_buffer.put(np.zeros((2, 2), dtype="uint8"))
    return rl


def test_gate_dip_keeps_gaze_and_repair_on_briefly():
    """S5：深度 5（修复门 6 的浅跌带）——修复不再瞬时关闭；连续浅跌超过
    上限后才关门（GPU 余量保护语义保留）。"""
    rl = _gated_loop(5)
    rl._track_depth_dips()
    assert rl._repair_allowed() is True
    assert rl._gaze_allowed() is True and rl._gaze_gate_offs == 0
    for _ in range(rl.GATE_DIP_MAX_FRAMES):
        rl._track_depth_dips()
    assert rl._repair_allowed() is False, "浅跌超上限后必须关门"
    # 深度回到门限以上立即恢复
    from realtime_serve.output_buffer import FrameBuffer
    import numpy as np
    rl.frame_buffer.put(np.zeros((2, 2), dtype="uint8"))
    rl._track_depth_dips()
    assert rl._repair_allowed() is True


def test_gate_deep_drop_still_closes_immediately():
    """深度跌出浅跌带（如句首 flush 后从 0 重建）——门控仍按原语义关闭。"""
    rl = _gated_loop(1)
    rl._track_depth_dips()
    assert rl._repair_allowed() is False
    assert rl._gaze_allowed() is False and rl._gaze_gate_offs == 1


def test_gate_hysteresis_kill_switch():
    rl = _gated_loop(5)
    rl._gate_hysteresis = False
    rl._track_depth_dips()
    assert rl._repair_allowed() is False
    assert rl._gaze_allowed() is True   # 视线门 4：深度 5 本就达标


# ---------------------------------------------------------------- S2 预热

def test_segment_scheduler_peek_next():
    from realtime_serve.render_loop import SegmentScheduler
    fwd = SegmentScheduler(["a", "b", "c"])
    assert fwd.peek_next() == "b"
    assert fwd.position == 0, "peek 不得推进游标"
    assert fwd.advance() == "b"
    assert fwd.peek_next() == "c"
    pp = SegmentScheduler(["a", "b", "c"], loop="pingpong")
    pp.advance()                      # -> b
    pp.advance()                      # -> c
    assert pp.peek_next() == "b"
    assert SegmentScheduler(["only"]).peek_next() == "only"


def _early_loop(total, pos, scheduler=None, pending=None):
    calls = []
    cd = SimpleNamespace(total_frames=total, current_segment="a",
                         prefetch_status={"state": "idle", "segment": None},
                         prefetch_segment=lambda s: calls.append(s))
    cd.prefetch_status = {"state": "idle", "segment": None}
    rl = _loop(_character_data=cd, _scheduler=scheduler,
               _pending_switch=pending, _early_prefetch_at=0.0,
               _frame_index=pos)
    return rl, cd, calls


def test_early_prefetch_near_segment_end():
    from realtime_serve.render_loop import SegmentScheduler
    rl, cd, calls = _early_loop(893, 893 - 10, SegmentScheduler(["a", "b"]))
    rl._early_prefetch_tick()
    assert calls == ["b"], "段尾应对下一段提前发起预热"
    assert not rl._early_prefetch_tick()


def test_early_prefetch_not_far_from_end():
    """远离段尾（剩余帧数大于提前量）：不发起预热（结果若长期滞留会
    多占一份批次内存）。"""
    from realtime_serve.render_loop import SegmentScheduler
    rl, _, calls = _early_loop(893, 100, SegmentScheduler(["a", "b"]))
    rl._early_prefetch_tick()
    assert calls == []


def test_early_prefetch_skips_ready_same_segment():
    """已就绪的同段预取不得重发（重发会作废已就绪批次）。"""
    from realtime_serve.render_loop import SegmentScheduler
    rl, cd, calls = _early_loop(893, 893 - 5, SegmentScheduler(["a", "b"]))
    cd.prefetch_status = {"state": "ready", "segment": "b"}
    rl._early_prefetch_tick()
    assert calls == []


def test_early_prefetch_targets_pending_switch_first():
    rl, _, calls = _early_loop(893, 893 - 5, None, pending=("z", "pingpong"))
    rl._early_prefetch_tick()
    assert calls == ["z"]


def test_early_prefetch_kill_switch(monkeypatch):
    from realtime_serve.render_loop import SegmentScheduler
    monkeypatch.setenv("REALFACE_EARLY_PREFETCH", "0")
    rl, _, calls = _early_loop(893, 893 - 5, SegmentScheduler(["a", "b"]))
    rl._early_prefetch_tick()
    assert calls == []


def test_prefetch_start_keeps_ready_result(monkeypatch):
    """S2 配套：同段预取已就绪时再次 start 不得作废重载——调度器在边界处
    无条件调用 prefetch_segment 后立即 pop，提前预热的批次必须还在。"""
    from realtime_serve.sequence_frame_pack import PrefetchLoader
    pl = PrefetchLoader.__new__(PrefetchLoader)
    pl._lock = threading.Lock()
    pl._token = 5
    pl._state = 'ready'
    pl._segment = 'S'
    pl._result = object()
    pl._thread = None
    pl.start('S')
    assert pl._state == 'ready' and pl._token == 5
    assert pl._thread is None, "已就绪的同段预取被重新 start（批次被作废）"
    # 不同段：仍然接管（last-write-wins 语义不变）
    monkeypatch.setattr(PrefetchLoader, "_worker", lambda *a, **k: None, raising=False)
    pl.start('T')
    assert pl._token == 6 and pl._state == 'loading' and pl._segment == 'T'


def test_warm_prefetch_waits_and_hands_batch_to_switch(monkeypatch):
    """S2 热切换（需显式开启）：立即切换拿不到预热批时，发起预取并等待就绪，
    再把批次交给切换事务（走无冷启动路径）。"""
    from realface.realtime_serve.service import RealtimeService
    monkeypatch.setenv("REALFACE_WARM_SWITCH", "1")
    got = []
    state = {"n": 0}
    token = object()

    def pop(segment):
        state["n"] += 1
        return token if state["n"] >= 3 else None

    cd = SimpleNamespace(segments=["s1"], prefetch_status={"state": "loading", "segment": "s1"},
                         prefetch_segment=lambda s: got.append(("prefetch", s)),
                         pop_prefetch=pop)
    fake = RealtimeService.__new__(RealtimeService)
    fake.render_loop = SimpleNamespace(
        switch_segment=lambda *a, **k: got.append(("switch", k)) or {"ok": 1})
    fake._require_character_data = lambda: cd
    out = RealtimeService.switch_segment(fake, "s1", at="immediate")
    assert out == {"ok": 1, "queued": False}
    kinds = [g[0] for g in got]
    assert kinds == ["prefetch", "switch"]
    assert got[1][1]["prefetched"] is token


def test_warm_prefetch_falls_back_on_discard(monkeypatch):
    from realface.realtime_serve.service import RealtimeService
    monkeypatch.setenv("REALFACE_WARM_SWITCH", "1")
    cd = SimpleNamespace(segments=["s1"], prefetch_status={"state": "discarded", "segment": "s1"},
                         prefetch_segment=lambda s: None,
                         pop_prefetch=lambda s: None)
    fake = SimpleNamespace(WARM_SWITCH_WAIT_S=2.0)
    fake._require_character_data = lambda: cd
    t0 = time.perf_counter()
    assert RealtimeService._warm_prefetch(fake, "s1") is None
    assert time.perf_counter() - t0 < 0.5, "预取失败后不得空等到超时"


def test_warm_prefetch_off_by_default(monkeypatch):
    """默认关闭：立即切换不经预热等待（避免阻塞编排器工作线程），直接走
    原冷路径——配合自适应等待只慢一帧。"""
    from realface.realtime_serve.service import RealtimeService
    monkeypatch.delenv("REALFACE_WARM_SWITCH", raising=False)
    cd = SimpleNamespace(segments=["s1"], prefetch_status={"state": "idle", "segment": None},
                         prefetch_segment=lambda s: pytest.fail("默认关闭态不应发起预热"),
                         pop_prefetch=lambda s: None)
    seen = {}
    fake = RealtimeService.__new__(RealtimeService)
    fake._require_character_data = lambda: cd
    fake.render_loop = SimpleNamespace(
        switch_segment=lambda seg, source, seamless, prefetched, loop_mode: seen.update(prefetched=prefetched) or {"ok": 1})
    out = RealtimeService.switch_segment(fake, "s1", at="immediate")
    assert out["ok"] == 1 and seen["prefetched"] is None
