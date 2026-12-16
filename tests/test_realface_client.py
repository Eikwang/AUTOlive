# -*- coding: utf-8 -*-
"""realface_client 单测（Eng 任务 T1：5 条新 codepath）

覆盖：16kHz 校验与重采样 / base64 推送 / 单飞行句限流 / 降级容错 / 三段式透传
"""
import asyncio
import io
import os
import sys
import wave

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.realface_realtime.realface_client import (  # noqa: E402
    RealFaceClient,
    TARGET_RATE,
    _resample_pcm,
    load_wav_as_16k_pcm,
)


def _make_wav(rate: int, seconds: float, channels: int = 1) -> str:
    """构造测试 wav 文件（正弦近似——恒定值即可）。"""
    import struct
    buf = io.BytesIO()
    n = int(rate * seconds)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = b"".join(
            struct.pack("<h", 100) for _ in range(n * channels)
        )
        wf.writeframes(frames)
    path = os.path.join(
        os.path.dirname(__file__), f"_tmp_test_{rate}_{channels}.wav"
    )
    with open(path, "wb") as f:
        f.write(buf.getvalue())
    return path


# ---------- 1. 16kHz 校验与重采样 ----------


def test_resample_24k_to_16k():
    """edge-tts 默认 24kHz → 自动重采样到 16kHz（native E3）。"""
    src = _make_wav(24000, 1.0)
    pcm, rate = load_wav_as_16k_pcm(src)
    assert rate == 24000
    expected_len = 16000  # 1 秒 @16kHz
    assert len(pcm) // 2 == pytest.approx(expected_len, rel=0.01)
    os.remove(src)


def test_resample_16k_passthrough():
    """已是 16kHz：原样通过（不重采样）。"""
    src = _make_wav(16000, 0.5)
    pcm, rate = load_wav_as_16k_pcm(src)
    assert rate == 16000
    assert len(pcm) // 2 == 8000
    os.remove(src)


def test_resample_stereo_downmix():
    """立体声 → 取第一声道。"""
    pcm = _resample_pcm(b"\x01\x00\x02\x00" * 100, 2, 2, 16000)
    assert len(pcm) // 2 == 100


# ---------- 2. base64 推送（成功路径） ----------


def test_push_full_success(monkeypatch):
    """推送成功：POST /audio/push_full 且健康计数清零。"""
    client = RealFaceClient({"api_ip_port": "http://127.0.0.1:8000"})
    client.failure_count = 3  # 前置失败计数，成功后应清零

    sent = {}

    class FakeResp:
        status = 200

        async def json(self):
            return {"ok": True, "duration_s": 1.0, "processing": "async"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeSession:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, url, json=None, headers=None):
            sent["url"] = url
            sent["pcm_len"] = len(json["pcm_base64"])
            return FakeResp()

        async def get(self, url, **kw):
            raise asyncio.CancelledError  # /status 探测直接失败（降级路径）

    import utils.realface_realtime.realface_client as mod
    monkeypatch.setattr(mod.aiohttp, "ClientSession", FakeSession)
    # /status 探测失败 → 降级为仅时间启发式（模拟 buffer_depth 不可用）
    monkeypatch.setattr(RealFaceClient, "_get_status", lambda self, s: asyncio.sleep(0, result={}))

    src = _make_wav(16000, 0.5)
    ok = asyncio.run(client.push_full(src, "测试"))
    assert ok is True
    assert client.failure_count == 0
    assert "/audio/push_full" in sent["url"]
    assert sent["pcm_len"] > 0
    os.remove(src)


# ---------- 3. 单飞行句限流 ----------


def test_push_full_rate_limit_blocks(monkeypatch):
    """单飞行句：上一句未完成（飞行窗口内）时下一句被阻塞等待。"""
    client = RealFaceClient({"api_ip_port": "http://127.0.0.1:8000"})
    import time as _time
    # 模拟上一句刚推送（5 秒音频 → 飞行窗口 6 秒）。T7b（2026-12-15）加固：
    # _flight_until 前移 0.2s 余量——实测全量负载下测试体自身开销（构造/
    # wav 写盘）可达 ~30ms，直接 =monotonic() 时背压窗尾擦线（实测 2.969
    # < 3.0 偶发红，时序脆弱非逻辑缺陷）。
    client.last_duration_s = 5.0
    client._flight_until = _time.monotonic() + 0.2

    sleep_calls = []

    class FakeResp:
        status = 200

        async def json(self):
            return {"ok": True}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeSession:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, *a, **kw):
            return FakeResp()

        async def get(self, *a, **kw):
            raise asyncio.CancelledError

    async def fake_sleep(t):
        sleep_calls.append(t)

    import utils.realface_realtime.realface_client as mod
    monkeypatch.setattr(mod.aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(RealFaceClient, "_get_status", lambda self, s: asyncio.sleep(0, result={}))

    src = _make_wav(16000, 0.5)
    asyncio.run(client.push_full(src))
    # 背压等待总时长 ≥ min_flight（last_duration × FLIGHT_MARGIN=0.6 → 5.0×0.6=3.0s）。
    # 2026-11-23 pending 自动衔接：margin 从 1.0 降至 0.6——新服务端支持 pending
    # 时下一句可提前推送（预推理缓冲，服务端等上句播完才激活，不丢尾）；本测试
    # _get_status 返回空（降级/旧服务端），不走 pending 提前放行，仅靠 min_flight 背压。
    total_wait = sum(t for t in sleep_calls)
    assert total_wait >= 3.0, f"期望背压等待总时长 ≥3.0s，实际 {sleep_calls}"
    os.remove(src)


# ---------- 4. 降级容错 ----------


def test_push_full_failure_degrades(monkeypatch):
    """连接失败：不抛异常，返回 False，失败计数递增。"""
    client = RealFaceClient({"api_ip_port": "http://127.0.0.1:9999"})

    class BoomSession:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            raise ConnectionError("refused")

        async def __aexit__(self, *a):
            return False

    import utils.realface_realtime.realface_client as mod
    monkeypatch.setattr(mod.aiohttp, "ClientSession", BoomSession)

    src = _make_wav(16000, 0.5)
    ok = asyncio.run(client.push_full(src))
    assert ok is False
    assert client.failure_count == 1
    assert "ConnectionError" in client.last_error
    os.remove(src)


# ---------- 5. 三段式错误透传 ----------


def test_push_full_error_passthrough(monkeypatch):
    """RealFace 4xx 错误体 {problem,cause,fix} 原样记录（DX 义务②）。"""
    client = RealFaceClient({"api_ip_port": "http://127.0.0.1:8000"})

    class FakeResp:
        status = 413

        async def json(self):
            return {"detail": {
                "problem": "载荷超限",
                "cause": "音频 10MB 上限",
                "fix": "缩短句子或降低采样率",
            }}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeSession:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, *a, **kw):
            return FakeResp()

        async def get(self, *a, **kw):
            raise asyncio.CancelledError

    import utils.realface_realtime.realface_client as mod
    monkeypatch.setattr(mod.aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(RealFaceClient, "_get_status", lambda self, s: asyncio.sleep(0, result={}))

    src = _make_wav(16000, 0.5)
    ok = asyncio.run(client.push_full(src))
    assert ok is False
    assert "载荷超限" in client.last_error
    os.remove(src)
