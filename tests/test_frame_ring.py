# -*- coding: utf-8 -*-
"""共享内存帧环守卫（2026-12-13 商用级根治批次 L3，autoplan rec 批准）。

义务块：ring 协议单测（写读/回绕/分辨率变化/心跳/shutdown/重启恢复）——
推理进程崩溃/重启时守护进程零掉线（读端持续输出上一帧）。
"""
import os
import sys
import time

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from realface.realtime_serve.frame_ring import (  # noqa: E402
    FrameRingWriter, FrameRingReader, ring_size,
)

RING_BASE = 'autolive_test_ring'


@pytest.fixture()
def ring_pair():
    # 唯一 ring 名（Windows：跨测试残留块 unlink no-op——唯一名彻底避开
    # create FileExistsError；生产用固定名 autolive_cam_ring 不受影响）
    ring = f'{RING_BASE}_{os.getpid()}_{time.time_ns()}'
    w = FrameRingWriter(name=ring, width=64, height=64, fps=25, create=True)
    r = FrameRingReader(name=ring, width=64, height=64, fps=25)
    yield w, r
    w.close()
    r.close()
    try:
        from multiprocessing import shared_memory as _sm
        _sm.SharedMemory(name=ring).close()
        _sm.SharedMemory(name=ring).unlink()
    except Exception:
        pass


def _frame(w, h, fill):
    return np.full((h, w, 3), fill, dtype=np.uint8)


def test_roundtrip_single_frame(ring_pair):
    """写一帧→读端拾取（seq/尺寸/内容一致）。"""
    w, r = ring_pair
    frame = _frame(64, 64, 77)
    assert w.send(frame) is True
    got, info = r.read_latest()
    assert info['seq'] == 1
    assert got is not None and got[0, 0, 0] == 77
    assert info['width'] == 64 and info['height'] == 64


def test_no_new_frame_replays_last(ring_pair):
    """无新帧（写侧心跳停止=推理重启中）→读端重发上一帧（零掉线核心）。"""
    w, r = ring_pair
    frame = _frame(64, 64, 42)
    w.send(frame)
    got1, _ = r.read_latest()
    # 写侧不再发（模拟重启）——读端多次轮询仍输出上一帧
    for _ in range(5):
        got2, info = r.read_latest()
        assert got2 is not None and got2[0, 0, 0] == 42
        assert info['seq'] == 1  # seq 不变=重发（非新帧）


def test_double_buffer_no_tear(ring_pair):
    """双槽交替：写侧连写多帧（写槽切换）——读端逐帧拾取不撕裂。"""
    w, r = ring_pair
    for i in range(6):
        w.send(_frame(64, 64, i))
    got, info = r.read_latest()
    assert info['seq'] == 6
    assert got[0, 0, 0] == 5  # 最新帧内容


def test_resize_generation(ring_pair):
    """分辨率变化（段切换）：generation++——读端 resized 标志+新尺寸内容。"""
    w, r = ring_pair
    w.send(_frame(64, 64, 1))
    r.read_latest()
    assert w.resize(48, 96) is True
    w.send(_frame(48, 96, 9))
    got, info = r.read_latest()
    assert info['resized'] is True
    assert info['width'] == 48 and info['height'] == 96
    assert got.shape == (96, 48, 3)
    assert got[0, 0, 0] == 9


def test_shutdown_flag(ring_pair):
    """推理进程退出：shutdown=1 落盘——读端重启模式信号（重发上一帧）。"""
    w, r = ring_pair
    w.send(_frame(64, 64, 33))
    r.read_latest()
    w.close()
    _, info = r.read_latest()
    assert info['shutdown'] is True
    # 读端仍持有上一帧（守护进程重发——OBS 零掉线）
    got, _ = r.read_latest()
    assert got is not None


def test_writer_restart_reattach(ring_pair):
    """重启恢复（核心）：写侧 close→新写侧 attach 同名 ring（generation
    续写）——读端无感（seq 连续）。"""
    w, r = ring_pair
    w.send(_frame(64, 64, 1))
    r.read_latest()
    seq_before = r.read_latest()[1]['seq']
    w.close()
    # 新写侧 attach（R4 重启后新推理进程）
    w2 = FrameRingWriter(name=w._name, width=64, height=64, fps=25, create=False)
    w2.send(_frame(64, 64, 2))
    got, info = r.read_latest()
    assert info['seq'] == seq_before + 1
    assert got[0, 0, 0] == 2


def test_heartbeat_recorded(ring_pair):
    """写侧心跳落盘——读端心跳年龄可测（重启模式判定依据）。"""
    w, r = ring_pair
    w.send(_frame(64, 64, 1))
    _, info = r.read_latest()
    assert info['heartbeat_age_ms'] is not None and info['heartbeat_age_ms'] < 5000


def test_ring_size_accounting():
    """ring 尺寸核算：头部+槽（≥2 槽下限）。"""
    n = ring_size(1440, 2560, 2)
    assert n >= 4096 + 1440 * 2560 * 3 * 2
