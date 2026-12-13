# -*- coding: utf-8 -*-
"""摄像头发送守护进程（2026-12-13 商用级根治批次 L3，autoplan rec 批准）。

长驻独立进程：持有 pyvirtualcam 句柄与共享内存 ring 读端——推理进程崩溃/
R4 重启**零观感**（本进程持续向 OBS 输出：有新帧发新帧、无新帧重发上一帧）。

由主系统 frontend/main.py 作为 ManagedProcess 托管（先于推理进程启动）：
    runtime312/python.exe -m realtime_serve.camera_daemon
        --width 1440 --height 2560 --fps 25 --ring-name autolive_cam_ring

重启协议：推理进程退出→写侧 shutdown=1+心跳停止→本进程重发上一帧保持
摄像头有输入→新推理进程 attach 同名 ring（心跳恢复）→回到实时输出。
全程 OBS 侧表现为"口型静止"而非"源掉线黑屏"（商用核心）。
"""
import argparse
import sys
import time

import numpy as np


def main() -> int:
    ap = argparse.ArgumentParser(description="RealFace camera daemon (L3 解耦)")
    ap.add_argument('--width', type=int, default=1080)
    ap.add_argument('--height', type=int, default=1920)
    ap.add_argument('--fps', type=int, default=25)
    ap.add_argument('--ring-name', default='autolive_cam_ring')
    # L3 审查修正：backend 必须显式 unitycapture（与原 UnityCaptureSender
    # 链路一致——自动后端会选 OBS Virtual Camera，设备错位=直播软件无信号）
    ap.add_argument('--backend', default='unitycapture',
                    help='pyvirtualcam backend（默认 unitycapture——原链路设备）')
    ap.add_argument('--heartbeat-timeout-ms', type=int, default=5000,
                    help='写侧心跳超时（超过=推理重启中，转重发模式）')
    args = ap.parse_args()

    from realtime_serve.frame_ring import FrameRingReader
    import pyvirtualcam

    reader = FrameRingReader(args.ring_name, args.width, args.height, args.fps)
    cam = None
    cam_w, cam_h = args.width, args.height
    last_sent: np.ndarray | None = None
    last_seq = -1
    restarting_announced = False

    print(f"[camera-daemon] ring={args.ring_name} 初始 {args.width}x{args.height}"
          f"@{args.fps}fps——长驻持有 pyvirtualcam（推理重启零观感）")

    interval = 1.0 / max(1, args.fps)
    frame_interval = 1.0 / max(1, args.fps)
    next_t = time.perf_counter()
    while True:
        now = time.perf_counter()
        next_t += interval
        wait = next_t - now
        if wait > 0.002:
            time.sleep(wait * 0.8)
        else:
            # 落后追帧上限（防 burst）
            max_catchup = interval * 4
            if wait < -max_catchup:
                next_t = now - max_catchup
        while time.perf_counter() < next_t:
            pass

        frame, info = reader.read_latest()

        # 分辨率变化（段切换）——重开 pyvirtualcam
        if info.get('resized') and frame is not None:
            w, h = info['width'], info['height']
            print(f"[camera-daemon] 分辨率变化 {cam_w}x{cam_h} → {w}x{h}——重开摄像头")
            try:
                cam.close()
            except Exception:
                pass
            cam = None
            cam_w, cam_h = w, h

        if cam is None and frame is not None:
            try:
                cam = pyvirtualcam.Camera(width=info['width'],
                                          height=info['height'],
                                          fps=args.fps,
                                          fmt=pyvirtualcam.PixelFormat.BGR,
                                          backend=args.backend)
                print(f"[camera-daemon] 摄像头已打开: {cam.device} "
                      f"({info['width']}x{info['height']})")
            except Exception as e:
                print(f"[camera-daemon] 摄像头打开失败（1s 重试）: {e}")
                time.sleep(1.0)
                continue

        if frame is not None:
            last_sent = frame
            last_seq = info['seq']

        restarting = (info.get('shutdown') or
                      (info.get('heartbeat_age_ms') is not None
                       and info['heartbeat_age_ms'] > args.heartbeat_timeout_ms))
        if restarting and not restarting_announced:
            print("[camera-daemon] 写侧心跳超时/shutdown——推理进程重启中，"
                  "转重发模式（OBS 零掉线）")
            restarting_announced = True
        elif not restarting and restarting_announced:
            print("[camera-daemon] 写侧心跳恢复——回到实时输出")
            restarting_announced = False

        if cam is not None and last_sent is not None:
            try:
                if (last_sent.shape[1], last_sent.shape[0]) != (cam_w, cam_h):
                    last_sent = np.ascontiguousarray(last_sent)
                cam.send(last_sent)
                cam.sleep_until_next_frame()
            except Exception as e:
                print(f"[camera-daemon] send error（摄像头重开）: {e}")
                try:
                    cam.close()
                except Exception:
                    pass
                cam = None
        elif cam is not None:
            # 无帧可发（首帧前）——pyvirtualcam 自身节拍
            cam.sleep_until_next_frame()


if __name__ == '__main__':
    sys.exit(main())
