# -*- coding: UTF-8 -*-
"""
P2 管理页后端回归（/choreography/* 路由 + 热换装 apply_config + 写者矩阵）

覆盖：
- apply_config：DEFAULT 态换装（计数保留同名键/剔失效键）、序列执行中拒绝 409、
  RealFace 不可达 503、结构拒绝清单、段名缺口禁用、DEFAULT 重下发
- _write_choreography_section：原子写+读回一致（tmp 隔离，不污染真实 config）
- 路由：GET /choreography/status（装配/未装配）、POST /choreography/rules
  （applied+persisted / 409 / 503 / 422）
- get_state mood 字段（P2 状态条情绪档显示）
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import utils.orchestration.api as choreo_api
from utils.orchestration.choreographer import (ActionChoreographer, ChoreoEngine,
                                               RestoreDefault)
from utils.orchestration.config_model import load_choreography_config

from tests.test_action_choreography import (DottedConfig, AVAILABLE, gift_data,
                                            make_cfg, make_rule)


def _cfg_node(**over):
    node = {"enable": True, "default_mode": "rotate", "default_segments": ["1", "55"],
            "min_retrigger_s": 2, "min_sequence_hold_s": 5, "step_timeout_s": 60,
            "rules": [make_rule()]}
    node.update(over)
    return node


def _facade(node=None, worker=False):
    client = MagicMock()
    client.switch_segment.return_value = {"ok": True}
    client.schedule.return_value = {"ok": True}
    client.get_status.return_value = {"available_segments": sorted(AVAILABLE)}
    ch = ActionChoreographer(DottedConfig({"choreography": node or _cfg_node()}), client,
                             audio_enqueue=MagicMock(),
                             thanks_generate=MagicMock(return_value=None),
                             clock=lambda: 1000.0)
    if not worker:
        ch._worker = None  # 停掉真线程，同步驱动
        # GAP-1（2026-10-23 补完）：apply_config 现在会补启动 worker——本文件场景
        # 模拟"worker 已在运行"（幂等成功语义，与初始真线程行为一致），不触发
        # 回滚分支；热启用真路径由 tests/test_choreography_completion.py::TestHotEnable 专测。
        ch._ensure_worker = lambda enable=None: True
    return ch, client


class TestApplyConfig:
    def test_default_state_swap_keeps_same_id_counters(self):
        ch, client = _facade()
        ch.engine.on_realface_ready(AVAILABLE)
        ch.on_gift(gift_data())          # 计数 girl_A=1，序列执行中
        # 推完序列回 DEFAULT（直接置态模拟）
        ch.engine.state = "default"
        ch.engine.seq = None
        result = ch.apply_config(_cfg_node())  # 同 ID 规则换装
        assert result["applied"] is True and result["status"] == 200
        assert result["enabled_rules"] == ["girl_A"]
        assert ch.engine.counters.get("girl_A") == 1  # 同名键保留
        # DEFAULT 重新下发（worker=None：手动排空命令队列驱动执行）
        while True:
            try:
                item = ch._events.get_nowait()
            except Exception:
                break
            if isinstance(item, RestoreDefault):
                ch._execute([item])
        client.schedule.assert_called()

    def test_swap_drops_stale_counters(self):
        ch, _ = _facade()
        ch.engine.on_realface_ready(AVAILABLE)
        ch.engine.counters["ghost_rule"] = 5  # 失效键
        ch.engine.state = "default"
        ch.engine.seq = None
        ch.apply_config(_cfg_node())
        assert "ghost_rule" not in ch.engine.counters

    def test_sequence_active_staged_202(self):
        """C5 暂存换装（2026-11-27）：序列执行中不再 409 拒绝——接受写入暂存
        （staged=True），下个回默认点自动应用。"""
        ch, _ = _facade()
        ch.engine.on_realface_ready(AVAILABLE)
        ch.on_gift(gift_data())  # state=sequence
        result = ch.apply_config(_cfg_node())
        assert result["applied"] is False and result["status"] == 202
        assert result.get("staged") is True
        assert "暂存" in result["message"]
        assert ch._pending_cfg_node is not None  # 暂存位已装载

    def test_realface_unreachable_503(self):
        ch, client = _facade()
        client.get_status.return_value = {}  # 无可用段
        result = ch.apply_config(_cfg_node())
        assert result["applied"] is False and result["status"] == 503
        assert "RealFace 未连接" in result["message"]

    def test_structural_rejections_reported(self):
        ch, _ = _facade()
        ch.engine.state = "default"
        node = _cfg_node(rules=[make_rule(),
                                make_rule(rule_id="bad", trigger_type="bogus")])
        result = ch.apply_config(node)
        assert result["applied"] is True  # 好规则照常生效
        assert result["rejected"] and result["rejected"][0]["rule_id"] == "bad"

    def test_segment_gap_disables_rule(self):
        ch, client = _facade()
        client.get_status.return_value = {"available_segments": ["44", "55"]}  # A 段缺失
        ch.engine.state = "default"
        result = ch.apply_config(_cfg_node())
        assert result["applied"] is True
        assert result["enabled_rules"] == []  # girl_A 段（A_入场 等）不在 → 禁用
        assert ch.engine.enabled_rules == []

    def test_mood_in_state(self):
        # P2 状态条 mood 显示（义务：状态条=当前模式/活动序列/计数/mood/降级）
        tiers = [{"min_count": 1, "mood": "angry"}]  # 从第 1 次起=首次触发即进档
        node = _cfg_node(rules=[make_rule(emotion_tiers=tiers)])
        ch, _ = _facade(node=node)
        ch.engine.on_realface_ready(AVAILABLE)
        ch.on_gift(gift_data())
        st = ch.get_state()
        assert st["mood"] == "angry"
        assert "mood" in st  # 默认无档时为空串而非缺失


class TestWriteSection:
    def test_atomic_write_and_readback(self, tmp_path, monkeypatch):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps({"other": 1, "choreography": {"enable": False}}),
                            encoding="utf-8")
        monkeypatch.setattr(choreo_api, "_config_path", lambda: str(cfg_file))
        ok = choreo_api._write_choreography_section({"enable": True, "rules": [1]})
        assert ok is True
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert data["other"] == 1 and data["choreography"]["enable"] is True
        assert not list(tmp_path.glob("*.tmp"))  # 无残留临时文件

    def test_write_failure_returns_false(self, tmp_path, monkeypatch):
        monkeypatch.setattr(choreo_api, "_config_path", lambda: str(tmp_path / "no_dir" / "c.json"))
        assert choreo_api._write_choreography_section({"enable": True}) is False


class TestRoutes:
    def _app(self, ch, node):
        app = FastAPI()
        cfg = DottedConfig({"choreography": node})
        choreo_api.register_choreography_routes(app, cfg)
        client = TestClient(app)
        # GAP-3（2026-10-23）：POST 路由现在带回环校验依赖（非回环 403）——本文件
        # 测路由业务逻辑，放行门禁；403 行为由 tests/test_choreography_completion.py::TestEndpoints 专测。
        client.app.dependency_overrides[choreo_api._require_loopback] = lambda: None
        return client

    def test_status_assembled(self):
        ch, _ = _facade()
        ch.engine.on_realface_ready(AVAILABLE)
        client = self._app(ch, _cfg_node())
        with patch("utils.orchestration.api._choreographer", return_value=ch):
            r = client.get("/choreography/status")
        assert r.status_code == 200
        body = r.json()
        assert body["enable"] is True and body["configured_rules"] == 1
        assert body["persisted_enable"] is True

    def test_status_unassembled_503(self):
        client = self._app(None, _cfg_node())
        with patch("utils.orchestration.api._choreographer", return_value=None):
            r = client.get("/choreography/status")
        assert r.status_code == 503

    def test_rules_apply_and_persist(self, tmp_path, monkeypatch):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(choreo_api, "_config_path", lambda: str(cfg_file))
        ch, client_mock = _facade()
        client = self._app(ch, _cfg_node())
        with patch("utils.orchestration.api._choreographer", return_value=ch):
            r = client.post("/choreography/rules", json=_cfg_node())
        body = r.json()
        assert r.status_code == 200 and body["success"] is True
        assert body["applied"] is True and body["persisted"] is True
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert saved["choreography"]["enable"] is True

    def test_rules_staged_when_sequence_active(self, tmp_path, monkeypatch):
        """C5 暂存换装：序列执行中 → staged=202，照常持久化（配置稍后必然
        生效——暂存换装语义取代旧 409 不落盘）。"""
        cfg_file = tmp_path / "c.json"
        cfg_file.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(choreo_api, "_config_path", lambda: str(cfg_file))
        ch, _ = _facade()
        ch.engine.on_realface_ready(AVAILABLE)
        ch.on_gift(gift_data())  # sequence
        client = self._app(ch, _cfg_node())
        with patch("utils.orchestration.api._choreographer", return_value=ch):
            r = client.post("/choreography/rules", json=_cfg_node())
        assert r.status_code == 200
        body = r.json()
        assert body["applied"] is False and body["status"] == 202
        assert body.get("staged") is True
        assert body["persisted"] is True  # C5：暂存=配置必然生效，照常落盘

    def test_rules_persist_on_realface_unreachable(self, tmp_path, monkeypatch):
        """C5-1 语义落盘（2026-11-04 erro 批次根修）：RealFace 不可达=已保存、
        暂未生效——曾实现为 503 不写盘+前端照报「已保存」假成功，配置期改动
        （默认画面片段池/单段模式循环段）全部静默丢失（刷新页面回旧值）。"""
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(choreo_api, "_config_path", lambda: str(cfg_file))
        ch, client_mock = _facade()
        client_mock.get_status.return_value = {}  # RealFace 不可达（无可用段）
        node = _cfg_node(default_segments=["s1"], default_single_segment="s1")
        client = self._app(ch, node)
        with patch("utils.orchestration.api._choreographer", return_value=ch):
            r = client.post("/choreography/rules", json=node)
        body = r.json()
        assert body["applied"] is False and body["status"] == 503
        assert body.get("reason") == "realface_unreachable"
        assert body["persisted"] is True  # 已保存（暂不生效）
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert saved["choreography"]["default_segments"] == ["s1"]
        assert saved["choreography"]["default_single_segment"] == "s1"

    def test_rules_staged_persisted_to_disk(self, tmp_path, monkeypatch):
        """C5 暂存换装落盘：staged=202 → 持久化写盘（下个回默认点自动应用，
        重启后配置亦在）。"""
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(choreo_api, "_config_path", lambda: str(cfg_file))
        ch, _ = _facade()
        ch.engine.on_realface_ready(AVAILABLE)
        ch.on_gift(gift_data())  # sequence
        client = self._app(ch, _cfg_node())
        with patch("utils.orchestration.api._choreographer", return_value=ch):
            r = client.post("/choreography/rules", json=_cfg_node(default_segments=["s9"]))
        assert r.json()["persisted"] is True
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert saved["choreography"]["default_segments"] == ["s9"]

    def test_rules_422_non_object(self):
        client = self._app(None, _cfg_node())
        with patch("utils.orchestration.api._choreographer", return_value=None):
            r = client.post("/choreography/rules", json="not-a-dict")
        assert r.status_code == 422

    def test_rules_503_unassembled(self):
        client = self._app(None, _cfg_node())
        with patch("utils.orchestration.api._choreographer", return_value=None):
            r = client.post("/choreography/rules", json=_cfg_node())
        assert r.status_code == 503
