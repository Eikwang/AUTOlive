# -*- coding: utf-8 -*-
"""共享内存帧环（2026-12-13 商用级根治批次 L3，autoplan rec 批准）。

架构：推理进程（可崩溃/重启，劣化归零）与摄像头发送守护进程（长驻不重启，
持有 pyvirtualcam 句柄）通过共享内存 ring 传输帧——**推理进程重启零观感**
（守护进程持有 shared memory 引用与摄像头句柄，重启期间重发上一帧，OBS
持续有信号）。

Ring 布局（单写单读双槽交替——读侧永不撕裂）：
    [header 4KB] [slot0 N bytes] [slot1 N bytes]
    header 字段（struct）：magic / generation / write_slot(0|1) / frame_seq
    / width / height / fps / heartbeat_ts / shutdown / reserved
写侧：写帧到非当前显示槽 → 原子更新 write_slot+frame_seq+heartbeat。
读侧：轮询 frame_seq 变化 → 从 write_slot 拷贝 → pyvirtualcam.send；
    无新帧（写侧心跳超时=推理重启中）→ 重发上一帧保持摄像头有输入。

分辨率变化：写侧更新 header.width/height + generation++ → 读侧检测到
尺寸变化 → 重开 pyvirtualcam（复用 UnityCaptureSender.update_resolution
语义）。generation 由写侧递增，读侧据此重连。

生命周期：守护进程创建 SharedMemory（长驻持有引用——推理进程崩溃/退出
不销毁块）；推理进程 attach 同名块（存在即连接）。跨重启恢复：新推理
进程 attach 后读 header.generation 递增续写。
"""
import os
import struct
import time
from multiprocessing import shared_memory
from typing import Optional, Tuple

import numpy as np

RING_HEADER_SIZE = 4096
HEADER_FMT = 'qqqqqqqqqq'  # 10×int64: magic/gen/write_slot/frame_seq/w/h/fps/heartbeat/shutdown/reserved
HEADER_STRUCT = struct.Struct(HEADER_FMT)
RING_MAGIC = 0x414C424D  # 'ALBM'

DEFAULT_RING_FRAMES = 4      # 双槽+余量（实际用 2 槽，其余备用）
DEFAULT_MAX_WIDTH = 2560
DEFAULT_MAX_HEIGHT = 2560


def ring_size(width: int, height: int, frames: int = 2) -> int:
    """共享内存总字节数=头部+帧槽（BGR 3 通道）。"""
    slot = width * height * 3
    return RING_HEADER_SIZE + slot * max(2, frames)


class FrameRingWriter:
    """推理进程侧写端（attach 既有 ring 或创建；替代 UnityCaptureSender 的
    send() 接口——RenderLoop sender 接线零改动）。

    帧尺寸可变（段分辨率切换）：resize(width, height) 摊平重建槽布局
    （generation++），守护进程检测到尺寸变化重开 pyvirtualcam。
    """

    def __init__(self, name: str, width: int, height: int, fps: int = 25,
                 create: bool = False):
        self._name = name
        self._width = width
        self._height = height
        self._fps = fps
        self._frame_seq = 0
        self._write_slot = 0
        self._gen = 1
        self._closed = False
        size = ring_size(width, height, 2)
        if create:
            try:
                self._shm = shared_memory.SharedMemory(name=name, create=True, size=size)
            except FileExistsError:
                # Windows 残留块（前实例未清）——降级 attach+继承（seq 单调保证）
                self._shm = shared_memory.SharedMemory(name=name)
                if self._shm.size < size:
                    self._shm.close()
                    self._shm.unlink()
                    self._shm = shared_memory.SharedMemory(name=name, create=True, size=size)
        else:
            # attach 既有块（守护进程拥有）；不存在则创建（首启/守护未起）
            try:
                self._shm = shared_memory.SharedMemory(name=name)
                if self._shm.size < size:
                    self._shm.close()
                    self._shm.unlink()
                    self._shm = shared_memory.SharedMemory(name=name, create=True, size=size)
                else:
                    # R4 重启恢复：继承既有 frame_seq/gen/write_slot（读端拾取
                    # 判定依赖 seq 单调——新写侧 seq 重置会让读端误判无新帧）
                    try:
                        vals = HEADER_STRUCT.unpack(
                            bytes(self._shm.buf[:HEADER_STRUCT.size]))
                        if vals[0] == RING_MAGIC:
                            self._frame_seq = vals[3]
                            self._gen = vals[1]
                            self._write_slot = 1 - vals[2]  # 写另一槽（防撕裂）
                    except Exception:
                        pass
            except FileNotFoundError:
                self._shm = shared_memory.SharedMemory(name=name, create=True, size=size)
        # slot 布局（BGR 3 通道）
        self._slot_size = width * height * 3
        self._slot0_off = RING_HEADER_SIZE
        self._slot1_off = RING_HEADER_SIZE + self._slot_size
        self._write_header()

    def _write_header(self) -> None:
        hb = int(time.time() * 1000) & 0x7FFFFFFFFFFFFFFF
        vals = (RING_MAGIC, self._gen, self._write_slot, self._frame_seq,
                self._width, self._height, self._fps, hb,
                1 if self._closed else 0, 0)
        self._shm.buf[:HEADER_STRUCT.size] = HEADER_STRUCT.pack(*vals)

    def send(self, frame: np.ndarray) -> bool:
        """写帧到 ring（RenderLoop sender 接口同款签名）。

        帧尺寸与 ring 布局不符时自动 resize（generation++）。返回 True=
        已写入（守护进程将拾取）。
        """
        if self._closed:
            return False
        try:
            h, w = frame.shape[0], frame.shape[1]
            if (w, h) != (self._width, self._height) or not frame.flags['C_CONTIGUOUS']:
                frame = np.ascontiguousarray(frame)
                h, w = frame.shape[0], frame.shape[1]
            if (w, h) != (self._width, self._height):
                if not self.resize(w, h):
                    return False
            # 双槽交替：写 other 槽（写完才把 write_slot 指向它——读端永不撕裂）
            other = 1 - self._write_slot
            slot_off = self._slot0_off if other == 0 else self._slot1_off
            raw = frame.astype(np.uint8, copy=False).tobytes()
            self._shm.buf[slot_off:slot_off + len(raw)] = raw
            self._frame_seq += 1
            self._write_slot = other
            self._write_header()
            return True
        except Exception as e:
            print(f"[FrameRingWriter] send error: {e}")
            return False

    def resize(self, width: int, height: int) -> bool:
        """分辨率变化（段切换）——generation++ 通知守护进程重开摄像头。"""
        try:
            self._width, self._height = width, height
            self._gen += 1
            self._write_header()
            print(f"[FrameRingWriter] resize {width}x{height} gen={self._gen}")
            return True
        except Exception as e:
            print(f"[FrameRingWriter] resize error: {e}")
            return False

    def close(self) -> None:
        """推理进程退出（R4 重启）——置 shutdown 标记（守护进程转重发模式）
        并释放引用（守护进程持有→块存活）。"""
        if self._closed:
            return
        self._closed = True
        try:
            self._write_header()  # shutdown=1 落盘
        except Exception:
            pass
        try:
            self._shm.close()
        except Exception:
            pass

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height


class FrameRingReader:
    """摄像头发送守护进程侧读端（长驻持有 SharedMemory 引用与 pyvirtualcam
    句柄——推理进程崩溃/重启不影响本进程与摄像头设备信号）。"""

    def __init__(self, name: str, width: int, height: int, fps: int = 25):
        self._name = name
        self._width = width
        self._height = height
        self._fps = fps
        self._last_seq = -1
        self._last_frame: Optional[np.ndarray] = None
        self._last_gen = -1
        size = ring_size(width, height, 2)
        # attach（守护进程先启=创建；推理后启=连接既有块）
        try:
            self._shm = shared_memory.SharedMemory(name=name)
            if self._shm.size < size:
                raise FileNotFoundError(f"ring size {self._shm.size} < {size}")
        except FileNotFoundError:
            self._shm = shared_memory.SharedMemory(name=name, create=True, size=size)
        self._slot_size = width * height * 3
        self._slot0_off = RING_HEADER_SIZE
        self._slot1_off = RING_HEADER_SIZE + self._slot_size

    def _read_header(self) -> Optional[dict]:
        raw = bytes(self._shm.buf[:HEADER_STRUCT.size])
        vals = HEADER_STRUCT.unpack(raw)
        if vals[0] != RING_MAGIC:
            return None
        return {'gen': vals[1], 'write_slot': vals[2], 'frame_seq': vals[3],
                'width': vals[4], 'height': vals[5], 'fps': vals[6],
                'heartbeat': vals[7], 'shutdown': vals[8]}

    def read_latest(self) -> Tuple[Optional[np.ndarray], dict]:
        """读取最新帧（无新帧返回上一帧 copy+状态 dict）。

        Returns:
            (frame_or_None, info)——info: {seq, width, height, gen,
            heartbeat_age_ms, shutdown, resized}
        """
        hdr = self._read_header()
        info = {'seq': -1, 'width': self._width, 'height': self._height,
                'gen': self._last_gen, 'heartbeat_age_ms': None,
                'shutdown': False, 'resized': False}
        if hdr is None:
            return self._last_frame, info
        info['gen'] = hdr['gen']
        info['width'] = hdr['width']
        info['height'] = hdr['height']
        info['shutdown'] = bool(hdr['shutdown'])
        now_ms = int(time.time() * 1000) & 0x7FFFFFFFFFFFFFFF
        info['heartbeat_age_ms'] = max(0, now_ms - hdr['heartbeat'])
        slot_off = self._slot0_off if hdr['write_slot'] == 0 else self._slot1_off
        w, h = int(hdr['width']), int(hdr['height'])
        n = w * h * 3
        if hdr['frame_seq'] != self._last_seq:
            # 新帧：从 write_slot 拷贝（写侧已写完才更新 write_slot——不撕裂）
            raw = np.frombuffer(self._shm.buf, dtype=np.uint8,
                                count=n, offset=slot_off)
            frame = raw.reshape(h, w, 3).copy()
            if (w, h) != (self._width, self._height):
                self._width, self._height = w, h
                info['resized'] = True
            self._last_frame = frame
            self._last_seq = hdr['frame_seq']
        info['seq'] = self._last_seq
        return self._last_frame, info

    def close(self):
        try:
            self._shm.close()
        except Exception:
            pass
