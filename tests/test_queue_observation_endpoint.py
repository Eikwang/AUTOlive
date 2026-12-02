# -*- coding: UTF-8 -*-
"""队列观测面板跨进程数据源根修守卫（2026-12-02 批次 R4）。

T1 端点注册与结构（真实采样 stub+JSON 往返契约）
T2 端点四分支（my_handle/audio/无方法/抛异常）
T3 面板降级（逐异常注入八态+200 形状两条+畸形快照）
T4 纯函数渲染（正常+深队列结构断言+_STATE_LABEL 契约）
T5 回归守卫（无 APP_HOLDER/无裸 requests.get/_poll 含 to_thread）
"""
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from utils.web_server import WebServer
from frontend.ui.tabs import queue_observation as qo


# ---------- stub：QueueMixin 最小宿主（真实调 _queue_observation_snapshot，禁手写 dict） ----------

class _CfgStub:
    def __init__(self, mapping):
        self._m = mapping

    def get(self, section, key):
        return self._m.get((section, key))


class _HolderStub:
    """文案状态子机最小壳（state/frozen_since/yield_since 与 QueueMixin 读取面一致）。"""

    class _State:
        value = "normal"

    state = _State()
    frozen_since = None
    yield_since = None


def _make_real_snapshot_host(msg_items, voice_items):
    """构造最小宿主并真实调用 QueueMixin._queue_observation_snapshot——
    stub 数据取自真实代码路径采样（CEO-F1 条件：禁手写 dict）。"""
    from utils.audio.queue_manager import QueueMixin
    import utils.audio.queue_manager as qm

    host = QueueMixin.__new__(QueueMixin)
    host.message_queue = list(msg_items)
    host.voice_tmp_path_queue = list(voice_items)
    host._copy_state_holder = _HolderStub()
    host.config = _CfgStub({
        ("audio_player", "queue_max"): 20,
        ("filter", "message_queue_max_len"): 50,
        ("filter", "voice_tmp_path_queue_max_len"): 40,
        ("play_audio", "synth_gate_depth"): 2,
        ("play_audio", "synth_gate_budget_s"): 0,
        ("filter", "voice_tmp_path_queue_min_start_play"): 0,
        ("trends_copywriting", "play_interval"): 30,
        ("filter", "message_queue_replace_same_priority"): True,
    })
    # 类级在产编组登记面（保留原值，测试后恢复）
    saved = dict(qm.QueueMixin._inline_groups_inflight)
    qm.QueueMixin._inline_groups_inflight.clear()
    try:
        snap = host._queue_observation_snapshot()
    finally:
        qm.QueueMixin._inline_groups_inflight.clear()
        qm.QueueMixin._inline_groups_inflight.update(saved)
    return snap


_MSG_SAMPLE = [{"type": "comment", "content": "主播好", "reply_link": "l1"}]
_VOICE_SAMPLE = [{"type": "comment", "content": "感谢", "weight": 100}]


@pytest.fixture(scope="module")
def real_snapshot():
    return _make_real_snapshot_host(_MSG_SAMPLE, _VOICE_SAMPLE)


@pytest.fixture(scope="module")
def client(real_snapshot):
    """构造真实 WebServer（stub my_handle + get_audio_info 走真实采样快照路径）。

    my_handle.audio 层面=stub 对象持有 get_audio_info——其返回值由真实
    QueueMixin 快照组装（JSON 往返契约的输入即真实代码路径产物）。
    """
    class _AudioStub:
        def get_audio_info(self):
            return {
                "wait_play_audio_num": 1,
                "wait_synthesis_msg_num": 1,
                "queue_observation": json.loads(json.dumps(real_snapshot)),
                "obs": {"drops": {"message_queue_full": 2}},
            }

    class _MyHandleStub:
        audio = _AudioStub()

    cfg = _CfgStub({})
    ws = WebServer(cfg, _MyHandleStub())
    tc = TestClient(ws.app)
    yield tc


# ---------- T1 端点注册与结构 ----------

def test_t1_endpoint_registered_and_shape(client, real_snapshot):
    resp = client.get("/queue_observation")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 200
    assert body["available"] is True
    qo_snap = body["queue_observation"]
    # 结构存在性（真实采样路径产物）
    assert "message_queue" in qo_snap and "voice_queue" in qo_snap
    assert qo_snap["message_queue"]["items"][0]["type"] == "comment"
    assert qo_snap["message_queue"]["items"][0]["content"] == "主播好"
    # JSON 往返类型契约（真实快照 dumps/loads 后类型一致——CEO-F1 条件 1）
    round_trip = json.loads(json.dumps(real_snapshot))
    assert type(round_trip) is type(real_snapshot)
    for key in ("copy_special_state", "message_queue", "voice_queue", "params"):
        assert type(round_trip[key]) is type(real_snapshot[key])
    assert body["wait_play_audio_num"] == 1
    assert body["wait_synthesis_msg_num"] == 1


# ---------- T2 端点四分支 ----------

def test_t2_endpoint_branches():
    class _AudioNoMethod:
        pass

    class _HandleNone:
        audio = None

    cases = [
        (None, None, False),                       # my_handle=None
        (_HandleNone(), None, False),              # audio=None
        (_AudioNoMethod(), None, False),           # audio 无 get_audio_info
    ]
    for my_handle, _, expect_available_false in cases:
        ws = WebServer(_CfgStub({}), my_handle)
        body = TestClient(ws.app).get("/queue_observation").json()
        assert body["code"] == 200 and body["available"] is False
        assert body["reason"]

    class _BoomHandle:
        class _BoomAudio:
            def get_audio_info(self):
                raise RuntimeError("boom")

        audio = _BoomAudio()

    ws = WebServer(_CfgStub({}), _BoomHandle())
    body = TestClient(ws.app).get("/queue_observation").json()
    assert body["code"] == -1 and "获取队列观测失败" in body["message"]

    # 快照键缺失分支（get_audio_info 吞错→端点 snapshot_ok=False 可见）
    class _MissingKeyHandle:
        class _Audio:
            def get_audio_info(self):
                return {"wait_play_audio_num": 0}  # 无 queue_observation 键

        audio = _Audio()

    ws = WebServer(_CfgStub({}), _MissingKeyHandle())
    body = TestClient(ws.app).get("/queue_observation").json()
    assert body["code"] == 200 and body["available"] is True
    assert body["snapshot_ok"] is False and body["snapshot_reason"]


# ---------- T3 面板降级（逐异常+200 形状） ----------

def _mock_session(side_effect):
    return patch.object(qo._session, "get", side_effect=side_effect)


def test_t3_panel_degrades_per_exception():
    import requests as _rq

    def _resp(status_code):
        r = _rq.Response()
        r.status_code = status_code
        return r

    cases = [
        (_rq.ConnectionError(), "主系统未运行（控制面不可达）"),
        (_rq.Timeout(), "主系统响应超时"),
        (_rq.HTTPError(response=_resp(404)), "主系统版本未生效"),
        (_rq.HTTPError(response=_resp(500)), "轮询失败：HTTP 500"),
        (ValueError("bad json"), "主系统响应格式异常"),
        (AttributeError("boom"), "轮询异常"),
    ]
    for exc, expected in cases:
        with _mock_session(lambda *a, **k: (_ for _ in ()).throw(exc)):
            parsed = qo._poll_failure_text(exc, _resolve_cfg())
        assert expected in parsed, f"{type(exc).__name__} → {parsed}"
        assert parsed and parsed != "—"


def _resolve_cfg():
    return {"api_port": 8082}


def test_t3_payload_shapes():
    """200 形状注入两条：code=-1 与 available=False（reason 透出）。"""
    assert qo._poll_payload_branch(
        {"code": -1, "message": "获取队列观测失败：x"}, None) == "轮询失败：获取队列观测失败：x"
    reason = qo._poll_payload_branch(
        {"code": 200, "available": False, "reason": "主系统音频模块未初始化"}, None)
    assert "主系统音频模块未初始化" in reason
    assert qo._poll_payload_branch(
        {"code": 200, "available": True, "snapshot_ok": False,
         "snapshot_reason": "快照生成失败（queue_observation 键缺失）"}, None) == \
        "快照生成失败（queue_observation 键缺失）"


# ---------- T4 纯函数渲染 ----------

def test_t4_parse_snapshot_renders(real_snapshot):
    payload = {"code": 200, "available": True, "snapshot_ok": True,
               "queue_observation": json.loads(json.dumps(real_snapshot)),
               "obs": {"drops": {"message_queue_full": 2}}}
    out = qo._parse_snapshot(payload, _resolve_cfg())
    assert out["mq_rows"][0]["content"] == "主播好"
    assert out["vq_rows"][0]["type"] == "comment"
    assert out["state_text"].startswith("文案特殊态：正常轮转")
    assert out["state_color"] == "positive"
    assert "message_queue_full=2" in out["drops_text"]
    # _STATE_LABEL 契约（Native Eng E-2：特殊态映射锁）
    p2 = dict(payload)
    p2["queue_observation"] = dict(json.loads(json.dumps(real_snapshot)), copy_special_state="yield_paused")
    out2 = qo._parse_snapshot(p2, _resolve_cfg())
    assert "让位暂停" in out2["state_text"] and out2["state_color"] == "warning"


def test_t4_deep_queue_truncation():
    """深队列结构性断言（截断 [:20] 生效+rows 长度正确）——无 wall-clock 计时。"""
    deep_msg = [{"type": f"t{i}", "content": f"c{i}" * 40, "reply_link": ""} for i in range(50)]
    deep_voice = [{"type": f"v{i}", "content": f"d{i}" * 40} for i in range(40)]
    snap = _make_real_snapshot_host(deep_msg, deep_voice)
    payload = {"code": 200, "available": True, "snapshot_ok": True,
               "queue_observation": snap, "obs": {}}
    out = qo._parse_snapshot(payload, _resolve_cfg())
    assert len(out["mq_rows"]) == 20  # [:20] 截断生效
    assert len(out["vq_rows"]) == 20
    assert out["mq_len_text"] == "普通 50 / 总 50"
    assert out["vq_len_text"] == "普通 40 / 总 40"
    # 全字段渲染面完整（成功分支枚举齐备：两队列/编组/参数/丢弃桶/特殊态）
    for key in ("state_text", "state_detail", "mq_rows", "mq_len_text", "vq_rows",
                "vq_len_text", "inflight_text", "params_text", "drops_text"):
        assert key in out


# ---------- T5 回归守卫 ----------

def test_t5_source_guards():
    src = (PROJECT_ROOT / "frontend" / "ui" / "tabs" / "queue_observation.py").read_text(encoding="utf-8")
    assert "AutoliveApp" not in src, "进程内直读死链路不得复活（import AutoliveApp 即死链）"
    assert "APP_HOLDER.get" not in src, "APP_HOLDER 取数调用不得复活（docstring 历史说明除外）"
    assert "requests.get(" not in src, "轮询必须统一走禁代理 session"
    assert "to_thread" in src, "_poll 请求须 to_thread 包裹（nicegui316 行为面锁）"
    assert "except Exception" in src, "兜底分支必须在位（吞异常拆除的面）"
