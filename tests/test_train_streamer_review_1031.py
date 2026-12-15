# -*- coding: utf-8 -*-
"""训练主播审查批次守卫测试（2026-10-31）

审查目标：训练出错/完成后正确推送通知 + 训练结果正确应用于数字人服务。
锁定修复：
- F1 全新全流程（含阶段 2）不被底模产物前置校验必拦；阶段 2 后动态发现+缺失即拦
- F2 部署目标与服务/素材管理同源（默认 wy，存量自定义仍生效）
- F3 跨角色部署数据联接自动重对齐（旧联接指向他角色数据→重建；真目录不动）
- F4 推送分级：部署失败=报警（非完成通知）；主动停止不发
- F6 进度文件 completed_stage 语义（done=stage 否则 stage-1）
- F7 config.example start_stage 残留键清理 + 退役登记
"""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import utils.train_streamer.pipeline as pl  # noqa: E402
import utils.alarm_notifier as alarm_notifier  # noqa: E402
from utils.train_streamer.pipeline import TrainPipeline, resolve_character_dir_name  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------- 测试脚手架 ----------

def _make_pipeline(tmp_path, role="freshrole", stages=None, on_complete=None,
                   on_confirm=None):
    video_dir = tmp_path / "videos"
    (video_dir / "original_videos").mkdir(parents=True, exist_ok=True)
    return TrainPipeline(
        config_data={"realface_realtime": {"interpreter_path": sys.executable}},
        video_dir=str(video_dir), role_name=role, stages=stages,
        on_log=lambda line, stage=None: None,
        on_complete=on_complete or (lambda ok, msg: None),
        on_confirm_needed=on_confirm or (lambda: None),
    )


def _isolate_realface(tmp_path, monkeypatch):
    """realface_dir 隔离到 tmp（进度/锁/日志/ckpt 动态发现全部落 tmp）。"""
    ed = tmp_path / "realface"
    ed.mkdir(exist_ok=True)
    monkeypatch.setattr(pl, "get_realface_dir", lambda: str(ed))
    # preflight 副本存在性判据（阶段 1 子脚本占位）
    pp = ed / "data_preprocess" / "data_preprocess_for_train" / "run_preprocess.py"
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_text("# stub", encoding="utf-8")
    return ed


def _patch_gpu_and_vram(monkeypatch):
    """GPU 冲突判据（端口探测拒连）+ 显存查询降级（不依赖 nvidia-smi）。"""
    import requests as _rq
    monkeypatch.setattr(_rq, "get",
                        lambda *a, **k: (_ for _ in ()).throw(ConnectionError()))
    monkeypatch.setattr(TrainPipeline, "_query_vram_gb", lambda self: None)


def _capture_notify(monkeypatch):
    """拦截 notify_train_result（run() finally 调用点）与报警出口。"""
    notified = []
    monkeypatch.setattr(pl, "notify_train_result",
                        lambda *a, **k: notified.append((a, k)))
    return notified


def _run_full(monkeypatch, tmp_path, role="freshrole", with_ckpt=True,
              apply_impl=None):
    """全新全流程 {1,2,3,4}：子进程步骤 mock 成功，跑通 run() 收集断言素材。"""
    _isolate_realface(tmp_path, monkeypatch)
    _patch_gpu_and_vram(monkeypatch)
    monkeypatch.setattr(pl, "training_running", False)
    if with_ckpt:
        ck = tmp_path / "realface" / "ckpt_models" / role / "checkpoint"
        ck.mkdir(parents=True, exist_ok=True)
        (ck / "019999.pt").write_bytes(b"x")  # off-by-one：最大编号产物
    completed = []
    applied = []
    confirm_holder = {}

    def _on_confirm():
        confirm_holder["p"].confirm_continue()  # 模拟用户点"仍要继续"

    p = _make_pipeline(tmp_path, role=role, stages={1, 2, 3, 4},
                       on_complete=lambda ok, msg: completed.append((ok, msg)),
                       on_confirm=_on_confirm)
    confirm_holder["p"] = p
    monkeypatch.setattr(TrainPipeline, "_run_step",
                        lambda self, cmd, stage, cwd=None: True)
    monkeypatch.setattr(TrainPipeline, "_cleanup_after_step",
                        lambda self, proc, stage: None)

    def _fake_apply(role_name, character_dir="", iter_count=30000, ckpt_rel=None):
        applied.append((role_name, character_dir, iter_count, ckpt_rel))
        if apply_impl:
            return apply_impl()
        return "mock-deploy-ok"

    monkeypatch.setattr(TrainPipeline, "apply_to_digital_human",
                        staticmethod(_fake_apply))
    notified = _capture_notify(monkeypatch)
    p.run()
    return p, completed, applied, notified


# ---------- F1：全新全流程不再被底模产物前置校验必拦 ----------

def test_fresh_full_run_reaches_deploy_and_success(tmp_path, monkeypatch):
    """一键全流程（1-4 全选，ckpt 尚不存在）必须跑完四阶段并部署成功。

    回归锁：原前置校验 `stages & {3,4}` 未排除阶段 2 同跑——全新训练在
    ckpt 未产出时即被"底模微调产物缺失"拦停（训练从未开始还推失败报警）。
    """
    p, completed, applied, notified = _run_full(monkeypatch, tmp_path)
    assert completed and completed[0][0] is True, completed
    assert "训练完成" in completed[0][1]
    # 阶段 2 后动态发现：部署消费的 ckpt_rel=最大编号产物（off-by-one）
    assert len(applied) == 1
    assert applied[0][2] == p.iter_count
    assert applied[0][3].endswith("019999.pt")
    # 成功路径推送完成通知（非报警、非部署失败）
    assert notified, "run() finally 必须推送训练结果"
    assert notified[0][0][0] is True
    assert notified[0][1].get("deploy_failed") is False


def test_fresh_run_stage2_ckpt_missing_aborts_before_eval(tmp_path, monkeypatch):
    """阶段 2 跑完仍无产物 → 动态发现即拦（不进评估静默空过）。"""
    p, completed, applied, notified = _run_full(
        monkeypatch, tmp_path, with_ckpt=False)
    assert completed[0][0] is False
    assert "底模微调产物缺失" in completed[0][1]
    assert applied == []  # 未触达部署
    assert notified[0][0][0] is False  # 失败报警
    prog = TrainPipeline.read_progress(p.role_name)
    assert prog["status"] == "failed" and prog["current_stage"] == 2


def test_resume_without_stage2_still_preflight_blocks(tmp_path, monkeypatch):
    """续训（勾 3/4 不勾 2）且产物缺失 → 前置校验仍拦截（原意图保留）。"""
    _isolate_realface(tmp_path, monkeypatch)
    _patch_gpu_and_vram(monkeypatch)
    monkeypatch.setattr(pl, "training_running", False)
    completed = []
    p = _make_pipeline(tmp_path, role="resumerole", stages={3, 4},
                       on_complete=lambda ok, msg: completed.append((ok, msg)))
    notified = _capture_notify(monkeypatch)
    p.run()
    assert completed[0][0] is False
    assert "底模微调产物缺失" in completed[0][1]


# ---------- F2：部署目标与服务/素材管理同源 ----------

def test_resolve_character_dir_name_defaults_wy():
    """character_dir 退役为内部量：缺省=wy（与启动参数、materials 同源）。"""
    assert resolve_character_dir_name({}) == "wy"
    assert resolve_character_dir_name({"realface_realtime": {}}) == "wy"
    assert resolve_character_dir_name({"realface_realtime": {"character_dir": ""}}) == "wy"


def test_resolve_character_dir_name_legacy_custom_value_applies():
    """存量自定义值仍生效（与 frontend/main.py 启动参数一致）。"""
    assert resolve_character_dir_name(
        {"realface_realtime": {"character_dir": "alice"}}) == "alice"


def test_deploy_targets_service_character_dir(tmp_path, monkeypatch):
    """部署目标=训练角色名（2026-11-10 tuber 角色库改造）。

    回归锁演进：原锁"部署与服务同源解析"（单包覆盖架构）；tuber 改造后
    部署=按训练角色名建角色包（tuber/{role}），启用哪个角色由画面设置的
    character_dir 决定——本锁断言部署目标=训练角色名（多角色并存基石）。
    """
    _, _, applied, _ = _run_full(monkeypatch, tmp_path, role="somerole")
    assert applied[0][0] == "somerole"


# ---------- F4：推送分级（部署失败=报警；主动停止不发） ----------

def test_notify_routing_success_notice(monkeypatch):
    calls = []
    monkeypatch.setattr(alarm_notifier, "alarm_notice",
                        lambda m, msg: calls.append(("notice", m, msg)))
    monkeypatch.setattr(alarm_notifier, "alarm_error",
                        lambda m, msg, fix_hint="": calls.append(("error", m, msg)))
    pl.notify_train_result(True, "训练完成（总耗时 1.0 小时）。")
    assert calls == [("notice", "train_streamer", "训练完成（总耗时 1.0 小时）。")]


def test_notify_routing_deploy_failed_is_alarm_with_fix_hint(monkeypatch):
    calls = []
    monkeypatch.setattr(alarm_notifier, "alarm_notice",
                        lambda m, msg: calls.append(("notice", m, msg)))

    def _err(m, msg, fix_hint=""):
        calls.append(("error", m, msg, fix_hint))
    monkeypatch.setattr(alarm_notifier, "alarm_error", _err)
    pl.notify_train_result(True, "训练完成。自动部署失败：x", deploy_failed=True)
    assert len(calls) == 1 and calls[0][0] == "error"
    assert calls[0][1] == "train_streamer"
    assert "兜底" in calls[0][3]  # 手动兜底指引（审查目标②）


def test_notify_routing_failure_alarm_and_stop_silent(monkeypatch):
    calls = []
    monkeypatch.setattr(alarm_notifier, "alarm_notice",
                        lambda m, msg: calls.append(("notice", m, msg)))
    monkeypatch.setattr(alarm_notifier, "alarm_error",
                        lambda m, msg, fix_hint="": calls.append(("error", m, msg)))
    pl.notify_train_result(False, "评估未过门槛已停止")
    assert calls[-1][0] == "error"
    pl.notify_train_result(True, "x", stop_requested=True)   # 主动停止不发
    pl.notify_train_result(False, "x", stop_requested=True)
    assert len(calls) == 1


def test_deploy_failure_end_to_end_pushes_deploy_failed(tmp_path, monkeypatch):
    """部署抛异常：训练完成 success=True，但推送带 deploy_failed=True。"""
    p, completed, applied, notified = _run_full(
        monkeypatch, tmp_path, apply_impl=lambda: (_ for _ in ()).throw(
            RuntimeError("mklink boom")))
    assert completed[0][0] is True  # 训练本身完成
    assert notified[0][1].get("deploy_failed") is True
    assert p._deploy_ok is False and "mklink boom" in p._deploy_msg


# ---------- F3：跨角色部署数据联接重对齐 ----------

def _mkjunction(link: str, target: str):
    r = subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr or r.stdout


def _make_two_role_data(tmp_path):
    """构造 新角色 NEW / 旧角色 OLD 训练数据根 + 角色包骨架。"""
    data_root = tmp_path / "data" / "realface_train" / "NEW"
    old_root = tmp_path / "data" / "realface_train" / "OLD"
    for root in (data_root, old_root):
        for n in ("orifra", "count", "metadata", "facemark", "gaze_data"):
            (root / n).mkdir(parents=True, exist_ok=True)
    char_root = tmp_path / "char" / "wy"
    (char_root / "checkpoint").mkdir(parents=True, exist_ok=True)
    return char_root, data_root, old_root


def test_ensure_serve_data_realigns_cross_role_junction(tmp_path, monkeypatch):
    """旧联接指向他角色数据 → 自动重建对齐本次角色数据（新权重不配旧脸数据）。"""
    char_root, data_root, old_root = _make_two_role_data(tmp_path)
    monkeypatch.setattr(pl, "get_realface_dir", lambda: str(tmp_path / "realface"))
    # 旧部署残留：orifra 联接指向 OLD 角色数据
    _mkjunction(str(char_root / "orifra"), str(old_root / "orifra"))
    msg = TrainPipeline._ensure_serve_data(str(char_root), "NEW")
    assert "重对齐" in msg
    cur = TrainPipeline._norm_link_path(os.readlink(str(char_root / "orifra")))
    want = TrainPipeline._norm_link_path(str(data_root / "orifra"))
    assert cur == want  # 已指向本次角色数据
    # 其余子目录正常联接
    for n in ("count", "metadata", "facemark"):
        assert (char_root / n).is_dir()
    # 旧角色数据未被触碰（os.rmdir 只删联接）
    assert (old_root / "orifra").is_dir()


def test_ensure_serve_data_aligned_junction_skipped(tmp_path, monkeypatch):
    """联接已指向本次角色数据 → 跳过不动（幂等）。"""
    char_root, data_root, _ = _make_two_role_data(tmp_path)
    monkeypatch.setattr(pl, "get_realface_dir", lambda: str(tmp_path / "realface"))
    for n in ("orifra", "count", "metadata", "facemark", "gaze_data"):
        _mkjunction(str(char_root / n), str(data_root / n))
    before = os.readlink(str(char_root / "orifra"))
    msg = TrainPipeline._ensure_serve_data(str(char_root), "NEW")
    assert "已齐全" in msg
    assert os.readlink(str(char_root / "orifra")) == before


def test_ensure_serve_data_real_dir_untouched(tmp_path, monkeypatch):
    """真目录（用户手工资产）保持不动——不删不重建。"""
    char_root, _, _ = _make_two_role_data(tmp_path)
    monkeypatch.setattr(pl, "get_realface_dir", lambda: str(tmp_path / "realface"))
    marker = char_root / "orifra" / "keep.txt"
    (char_root / "orifra").mkdir(parents=True, exist_ok=True)
    marker.write_text("hand-made", encoding="utf-8")
    msg = TrainPipeline._ensure_serve_data(str(char_root), "NEW")
    assert marker.read_text(encoding="utf-8") == "hand-made"
    assert "已齐全" in msg or "已有" in msg


# ---------- F6：进度文件 completed_stage 语义 ----------

def test_progress_completed_stage_semantics(tmp_path, monkeypatch):
    monkeypatch.setattr(pl, "get_realface_dir", lambda: str(tmp_path))
    p = _make_pipeline(tmp_path)
    p.realface_dir = str(tmp_path)
    p._write_progress(2, "done")
    assert TrainPipeline.read_progress(p.role_name)["completed_stage"] == 2
    p._write_progress(3, "running")
    assert TrainPipeline.read_progress(p.role_name)["completed_stage"] == 2


# ---------- F7：退役键清理与登记（源码断言守卫） ----------

def test_guard_example_start_stage_removed():
    with open(os.path.join(_ROOT, "config.example.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    assert "start_stage" not in (cfg.get("train_streamer") or {})


def test_guard_retired_key_registered():
    with open(os.path.join(_ROOT, "frontend", "main.py"), encoding="utf-8") as f:
        src = f.read()
    assert '("train_streamer", "start_stage")' in src


def test_guard_pipeline_preflight_condition_and_same_source_deploy():
    with open(os.path.join(_ROOT, "utils", "train_streamer", "pipeline.py"),
              encoding="utf-8") as f:
        src = f.read()
    # F1：前置校验必须排除阶段 2 同跑场景
    assert "2 not in self.stages" in src
    # F2：旧 role_name fallback 移除，同源解析启用
    assert "or self.role_name" not in src
    assert "def resolve_character_dir_name" in src
    # F4：部署失败分级推送
    assert "deploy_failed" in src


def test_guard_ui_copy_retired_role_selection_removed():
    with open(os.path.join(_ROOT, "frontend", "ui", "tabs", "train_streamer.py"),
              encoding="utf-8") as f:
        src = f.read()
    # F5：画面设置页角色选择已退役，完成引导不得再指向该操作
    assert "选择该角色" not in src
    # F4：完成通知按部署结果分级
    assert "_deploy_ran" in src and "_deploy_ok" in src


# ---------- T8/T10（2026-12-11 uc2a）：全量 ckpt 原子直部署 ----------

class _Exotic:  # weights_only=True 拒载的非常规对象（Eng F12）——模块级可 pickle
    pass


def _deploy_sandbox(tmp_path, monkeypatch):
    """部署链沙箱：realface_dir+tuber_root 双隔离；_ensure_serve_data 另测（F3）。"""
    import utils.digital_human_models as dhm
    ed = _isolate_realface(tmp_path, monkeypatch)
    monkeypatch.setattr(dhm, "tuber_root", lambda *a, **k: str(tmp_path / "tuber"))
    monkeypatch.setattr(TrainPipeline, "_ensure_serve_data",
                        lambda char_root, role: "junction ok (stub)")
    return ed


def _write_full_ckpt(path, with_gen=True, exotic=False):
    """合成全量结构件：gen+disc+optimizer 多键（uc2a 语义）。
    torch 依赖（torch.save 写真实 ckpt）——主环境无 torch 时跳过
    （T7 续批定性：环境面非 harness 漂移；runtime312 子集为运行环境）。"""
    torch = pytest.importorskip("torch")

    state = {"iter": 35000, "disc": {"d": [1, 2, 3]}}
    if with_gen:
        state["gen"] = {"w": torch.randn(4, 4), "b": torch.randn(4)}
    if exotic:
        state["weird"] = _Exotic()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    torch.save(state, path)
    return state


def test_full_ckpt_atomic_deploy_byte_equivalent(tmp_path, monkeypatch):
    """uc2a 主断言：new.pt=源 ckpt 字节等价+多键全保留+临时件零残留。

    注意：字节等价=uc2a（字节全量复制）裁决分支断言；uc2 翻转时本断言
    随 T10 重写为「模型权重键全保留+无 optimizer」口径（不变断言集=gen 在且多键）。
    """
    torch = pytest.importorskip("torch")

    _deploy_sandbox(tmp_path, monkeypatch)
    ed = tmp_path / "realface"
    ck = ed / "ckpt_models" / "wy" / "checkpoint"
    src = _write_full_ckpt(str(ck / "035000.pt"))
    src_bytes = (ck / "035000.pt").read_bytes()

    msg = TrainPipeline.apply_to_digital_human("wy", ckpt_rel="ckpt_models/wy/checkpoint/035000.pt")
    new_pt = tmp_path / "tuber" / "wy" / "checkpoint" / "new.pt"
    assert new_pt.exists(), msg
    # uc2a：字节等价
    assert new_pt.read_bytes() == src_bytes
    # 加载端契约镜像（models.py:120-124 同表达式）：['gen'] 可读且键=源 gen 键
    d = torch.load(str(new_pt), map_location=lambda s, l: s, weights_only=False)
    assert "gen" in d and len(d) > 1  # 多键全保留（非单键提取件）
    assert set(d["gen"].keys()) == set(src["gen"].keys())
    # 临时件零残留（Eng F6）
    leftovers = [p for p in os.listdir(new_pt.parent) if p.startswith(".new.pt.tmp")]
    assert leftovers == []
    # 返回文案=全量语义
    assert "全量 ckpt" in msg


def test_deploy_missing_gen_key_rejected(tmp_path, monkeypatch):
    """gen 键缺失 → fail-closed 拒绝（验收断言：gen 缺失件部署必拒）。"""
    _deploy_sandbox(tmp_path, monkeypatch)
    ed = tmp_path / "realface"
    ck = ed / "ckpt_models" / "wy" / "checkpoint"
    _write_full_ckpt(str(ck / "035000.pt"), with_gen=False)
    with pytest.raises(ValueError, match="gen 键"):
        TrainPipeline.apply_to_digital_human("wy", ckpt_rel="ckpt_models/wy/checkpoint/035000.pt")


def test_deploy_exotic_outside_whitelist_rejected(tmp_path, monkeypatch):
    """Eng F12：严格模式拒载且源在白名单（ckpt_models）外 → 拒绝。"""
    _deploy_sandbox(tmp_path, monkeypatch)
    ed = tmp_path / "realface"
    _write_full_ckpt(str(ed / "external" / "x.pt"), exotic=True)
    with pytest.raises(ValueError, match="非常规对象"):
        TrainPipeline.apply_to_digital_human("wy", ckpt_rel="external/x.pt")


def test_deploy_exotic_inside_whitelist_fallback_succeeds(tmp_path, monkeypatch):
    """Eng F12 回退为预期路径：白名单内（ckpt_models）整载 weights_only=False 成功。"""
    _deploy_sandbox(tmp_path, monkeypatch)
    ed = tmp_path / "realface"
    ck = ed / "ckpt_models" / "wy" / "checkpoint"
    _write_full_ckpt(str(ck / "035000.pt"), exotic=True)
    msg = TrainPipeline.apply_to_digital_human("wy", ckpt_rel="ckpt_models/wy/checkpoint/035000.pt")
    assert (tmp_path / "tuber" / "wy" / "checkpoint" / "new.pt").exists()


def test_deploy_permission_error_keeps_old_artifact(tmp_path, monkeypatch):
    """R3 F-5/Eng F6：os.replace 服务持句柄 → 报错即失败，旧件完好+临时件清理。"""
    _deploy_sandbox(tmp_path, monkeypatch)
    ed = tmp_path / "realface"
    ck = ed / "ckpt_models" / "wy" / "checkpoint"
    _write_full_ckpt(str(ck / "035000.pt"))

    real_replace = os.replace

    def _busy_replace(src, dst):
        if str(dst).endswith("new.pt"):
            raise PermissionError(32, "句柄被占用")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _busy_replace)
    old = tmp_path / "tuber" / "wy" / "checkpoint" / "new.pt"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"OLD-ARTIFACT")
    with pytest.raises(PermissionError, match="停止数字人服务"):
        TrainPipeline.apply_to_digital_human("wy", ckpt_rel="ckpt_models/wy/checkpoint/035000.pt")
    assert old.read_bytes() == b"OLD-ARTIFACT"  # 旧件完好
    leftovers = [p for p in os.listdir(old.parent) if p.startswith(".new.pt.tmp")]
    assert leftovers == []  # 临时件已清理


def test_deploy_disk_full_rejected(tmp_path, monkeypatch):
    """Eng F6：空间 < 源×1.2 → 明确 OSError。"""
    import shutil as _shutil

    _deploy_sandbox(tmp_path, monkeypatch)
    ed = tmp_path / "realface"
    ck = ed / "ckpt_models" / "wy" / "checkpoint"
    _write_full_ckpt(str(ck / "035000.pt"))
    real_usage = _shutil.disk_usage
    _usage_nt = _shutil._ntuple_diskusage

    monkeypatch.setattr(
        pl.shutil, "disk_usage",
        lambda p: _usage_nt(real_usage(p).total, real_usage(p).used, 1))
    with pytest.raises(OSError, match="磁盘空间不足"):
        TrainPipeline.apply_to_digital_human("wy", ckpt_rel="ckpt_models/wy/checkpoint/035000.pt")


def test_deploy_lock_mutex(tmp_path, monkeypatch):
    """Eng F6：部署互斥——持锁期间第二次部署 RuntimeError。"""
    _deploy_sandbox(tmp_path, monkeypatch)
    ed = tmp_path / "realface"
    ck = ed / "ckpt_models" / "wy" / "checkpoint"
    _write_full_ckpt(str(ck / "035000.pt"))
    assert TrainPipeline._deploy_lock.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError, match="部署互斥|已有部署"):
            TrainPipeline.apply_to_digital_human("wy", ckpt_rel="ckpt_models/wy/checkpoint/035000.pt")
    finally:
        TrainPipeline._deploy_lock.release()
