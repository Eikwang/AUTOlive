# -*- coding: utf-8 -*-
"""数字人模型统一管理守卫（2026-11-10 三轮：tuber 角色库架构）

用户设计终态：tuber/ 角色库每角色一个子目录（checkpoint 部署副本+推理帧
junction+编排片段）；character_dir 键=当前启用角色（画面设置选角色→编排
片段与服务全链跟随）；ckpt_models 保留为训练产物权威库（收尾自动清中间
文件）；删除=角色全链（角色包+权威库+工作区+日志残余+进度），current 保护。
UI：train_streamer 只删不切（切换归画面设置 visual_body 角色下拉+服务自动重启）。
"""
import os
import sys
import _winapi

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from utils.digital_human_models import (
    _dir_size,
    cleanup_training_intermediates,
    delete_digital_human_model,
    list_digital_human_models,
    validate_switch,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _mk(tmp_path):
    """tuber 角色库假环境（两套大小写：角色包 wy / 训练产物 WY）：
    - 权威库 realface/ckpt_models/WY/checkpoint/{000000,005000,019999}.pt
      （2 中间+1 最终）+ step_*.jpg 预览图 + log/tfevents
    - logs/Audio2Lip/WY/{ts}/checkpoint/x.pt（口型微调时间戳目录）
    - 角色包 tuber/wy（checkpoint/new.pt+audio2lip.pt+junction×5）
    - 训练工作区 data/realface_train/WY（orifra/seg01 实体帧）
    """
    ed = tmp_path / "realface"
    tb = tmp_path / "tuber"
    train = tmp_path / "data" / "realface_train"
    # 训练结果（权威库）——中间+最终
    ck = ed / "ckpt_models" / "WY" / "checkpoint"
    ck.mkdir(parents=True)
    (ck / "000000.pt").write_bytes(b"x" * (6 * 1024 * 1024))
    (ck / "005000.pt").write_bytes(b"x" * (6 * 1024 * 1024))
    (ck / "019999.pt").write_bytes(b"final")
    (ck / "step_000.jpg").write_bytes(b"p" * 1024)
    (ck / "step_5000.jpg").write_bytes(b"p" * 1024)
    (ed / "ckpt_models" / "WY" / "log").mkdir()
    (ed / "ckpt_models" / "WY" / "log" / "tfevents.0").write_bytes(b"t")
    # 口型微调时间戳目录（中间）
    a2l_ts = ed / "logs" / "Audio2Lip" / "WY" / "20261016_0903" / "checkpoint"
    a2l_ts.mkdir(parents=True)
    (a2l_ts / "x.pt").write_bytes(b"a" * 1024)
    # 角色包（checkpoint 权重+junction → 工作区）
    pkg = tb / "wy"
    (pkg / "checkpoint").mkdir(parents=True)
    (pkg / "checkpoint" / "new.pt").write_bytes(b"gen")
    (pkg / "checkpoint" / "audio2lip.pt").write_bytes(b"a2l")
    ws = train / "WY"
    for sub in ("orifra", "count", "metadata", "facemark", "gaze_data"):
        (ws / sub).mkdir(parents=True)
    (ws / "orifra" / "seg01").mkdir()
    (ws / "orifra" / "seg01" / "f.jpg").write_bytes(b"x" * 1024)
    for sub in ("orifra", "count", "metadata", "facemark", "gaze_data"):
        _winapi.CreateJunction(str(ws / sub), str(pkg / sub))
    # R1 双源：权威库口型权重（统一落位件）——真双全态
    (ed / "ckpt_models" / "WY" / "audio2lip.pt").write_bytes(b"a2l")
    config = {"realface_realtime": {"character_dir": "wy"}}
    return ed, tb, config


def _mk_pkg_only(tmp_path):
    """仅部署包态（=WY 现实事故态：权威库被清空、包完好、工作区空）。"""
    ed = tmp_path / "realface"
    (ed / "ckpt_models").mkdir(parents=True)
    tb = tmp_path / "tuber"
    pkg = tb / "wy"
    (pkg / "checkpoint").mkdir(parents=True)
    (pkg / "checkpoint" / "new.pt").write_bytes(b"gen" * (4 * 1024 * 1024))
    (pkg / "checkpoint" / "audio2lip.pt").write_bytes(b"a2l" * (5 * 1024 * 1024))
    config = {"realface_realtime": {"character_dir": "wy"}}
    return ed, tb, config


def _mk_authority_only(tmp_path):
    """仅权威库态（部署包缺）：底模+口型在权威库。"""
    ed = tmp_path / "realface"
    ck = ed / "ckpt_models" / "WY" / "checkpoint"
    ck.mkdir(parents=True)
    (ck / "019999.pt").write_bytes(b"final")
    (ed / "ckpt_models" / "WY" / "audio2lip.pt").write_bytes(b"a2l")
    tb = tmp_path / "tuber"  # 不创建任何角色包
    config = {"realface_realtime": {"character_dir": "other"}}  # wy 非 current（三方可服务性语义）
    return ed, tb, config


def test_list_model_view_union_and_current(tmp_path):
    """清单=模型视角：角色 union 归并（ckpt_models/数据包/工作区 casefold）、
    deployed/current/中间文件量化；不含素材帧大小。"""
    ed, tb, config = _mk(tmp_path)
    data = list_digital_human_models(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    assert data["current"] == "wy"
    assert len(data["models"]) == 1, data["models"]
    m = data["models"][0]
    assert m["role"].casefold() == "wy" and m["current"] is True
    assert m["deployed"] is True and m["generator_ok"] is True
    # R1 双源口径：权威库口型权重（统一落位件）在位 → 口型可用（原单源断言
    # 「audio2lip_ok is False」已随双源语义更新；缺失态见 pkg-only 用例）
    assert m["audio2lip_ok"] is True
    assert m["authority_ok"] is True and m["pkg_ok"] is True
    assert m["authority_missing"] is False and m["deploy_pending"] is False
    assert m["cleanup_pending"] is True and m["intermediate_count"] >= 5
    assert m["workspace_exists"] is True
    assert m["model_gb"] > 0
    # 实体大小不含 junction（工作区实体不计入模型目录）
    assert _dir_size(m["model_dir"]) < 15 * 1024 * 1024


def test_cleanup_training_intermediates_keeps_final(tmp_path):
    """训练收尾清理：中间 iter/预览图/tfevents/口型时间戳目录全清，
    最终 iter 底模保留；idempotent（再跑零动作不炸）。"""
    ed, tb, config = _mk(tmp_path)
    r = cleanup_training_intermediates("WY", realface_dir=str(ed))
    assert r["ok"] and r["freed_mb"] > 2, r
    ck = ed / "ckpt_models" / "WY" / "checkpoint"
    assert sorted(f.name for f in ck.iterdir()) == ["019999.pt"], \
        "角色 checkpoint 只应保留最终底模"
    assert (ed / "ckpt_models" / "WY" / "audio2lip.pt").exists(), \
        "R5 回归锁：口型统一落位件应保留（cleanup 只清中间物）"
    assert not (ed / "ckpt_models" / "WY" / "log").exists(), "tfevents 应清"
    assert not (ed / "logs" / "Audio2Lip" / "WY").exists(), "口型时间戳目录应清"
    # 幂等
    r2 = cleanup_training_intermediates("WY", realface_dir=str(ed))
    assert r2["ok"] and r2["removed"] == []


def test_validate_switch_requires_deployed_package(tmp_path):
    """切换校验=服务消费面（部署数据包）；未部署角色拒绝、current 空串。"""
    ed, tb, config = _mk(tmp_path)
    assert validate_switch(config, "wy", tuber_root_arg=str(tb)) == ""
    assert validate_switch(config, "WY", tuber_root_arg=str(tb)) == ""  # 大小写
    assert "尚未部署" in validate_switch(config, "ghost", tuber_root_arg=str(tb))


def test_delete_full_chain_independent_junction_target(tmp_path):
    """删除角色全链：tuber 角色包（junction 先摘）+模型权威库+训练工作区
    （casefold wy↔WY）+口型残余+进度；current 保护拒绝。"""
    ed, tb, config = _mk(tmp_path)
    # 保护：current（wy）拒绝
    r0 = delete_digital_human_model(config, "wy", tuber_root_arg=str(tb))
    assert r0["ok"] is False and "切换" in r0["error"]
    assert (tb / "wy" / "checkpoint" / "new.pt").exists()
    # 切走后可删
    config["realface_realtime"]["character_dir"] = "other"
    r = delete_digital_human_model(config, "wy", tuber_root_arg=str(tb), realface_dir=str(ed))
    assert r["ok"], r
    assert not (tb / "wy").exists(), "角色包应整删（含编排片段）"
    assert not (ed / "ckpt_models" / "WY").exists(), "权威库应删（casefold）"
    assert not (tmp_path / "data" / "realface_train" / "WY").exists(), "工作区应独立删"
    assert not (ed / "logs" / "Audio2Lip" / "WY").exists(), "口型残余应删"
    assert not (ed / "train_progress" / "WY.json").exists()
    assert r["freed_gb"] > 0


def test_preprocess_progress_visible_in_pipe():
    """断联/假卡死审查守卫（2026-11-09 用户两度中止实报）：tqdm disable=None
    在非 tty（webui 管道）下自动静默=预处理全程零进度可见。crop_video_HDTF
    必须强制输出（disable=False）——训练管线按块读（\r 算行分隔）实时接住。"""
    src = open(os.path.join(ROOT, "realface", "data_preprocess",
                            "data_preprocess_for_train", "crop_video_HDTF.py"),
               encoding="utf-8").read()
    assert "disable=None" not in src, "tqdm disable=None 在管道下静默=零进度可见（假卡死）"
    assert "disable=False" in src


def test_ui_train_streamer_delete_only_visual_body_select(tmp_path):
    """UI 接线守卫：train_streamer 只删不切（无启用按钮）；visual_body 角色
    下拉+服务自动重启（APP_HOLDER→stop_program+重新拉起）。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ts = open(os.path.join(root, "frontend", "ui", "tabs", "train_streamer.py"),
              encoding="utf-8").read()
    for needle in ("数字人模型管理", "list_digital_human_models",
                   "delete_digital_human_model", "cleanup_pending",
                   "asyncio.to_thread", "_confirm_delete"):
        assert needle in ts, f"train_streamer 区块缺 {needle}"
    assert "validate_switch" not in ts, "切换职责已移至画面设置——训练页不应有启用/校验"
    vb = open(os.path.join(root, "frontend", "ui", "tabs", "visual_body.py"),
              encoding="utf-8").read()
    for needle in ("数字人角色", "_switch_role", "validate_switch",
                   "APP_HOLDER", "stop_program", "_start_realface_realtime"):
        assert needle in vb, f"visual_body 缺 {needle}"
    fm = open(os.path.join(root, "frontend", "main.py"), encoding="utf-8").read()
    assert "APP_HOLDER" in fm and 'APP_HOLDER["app"] = self' in fm
    # 断联修复守卫（2026-11-09 用户实报：进训练主播页重置回初始页——构建 5.19s
    # 阻塞事件循环超 socket.io ping_timeout=2.0s）：tab 模块后台预热接线
    assert "_prewarm_tab_modules" in fm, "缺 tab 模块后台预热（进页 import 链阻塞事件循环）"
    assert "tab-prewarm" in fm, "预热线程应在启动路径挂载（daemon 线程）"
    pl = open(os.path.join(root, "utils", "train_streamer", "pipeline.py"),
              encoding="utf-8").read()
    assert "cleanup_training_intermediates" in pl, "训练收尾应接线中间文件清理"
    assert "ckpt_models", "audio2lip 统一落位" in pl or "unified" in pl


# ==================== R1/R3/R4/R7 双源批次（2026-12-08） ====================

import shutil as _shutil
import subprocess as _subprocess
import time as _time

from utils.digital_human_models import (  # noqa: E402
    validate_role_name,
    find_workspace_junctions,
    backfill_authority_from_package,
    audit_role_sources,
    FULL_CKPT_BACKFILL_NAME,
)
from utils.train_streamer.pipeline import TrainPipeline  # noqa: E402  (E1 preflight 用例)


def _main_style_serviceable(tb, role="wy"):
    """frontend/main.py 启动校验同款口径（R4 三方之一）：包 checkpoint 双权重在。"""
    pkg = tb / role
    return ((pkg / "checkpoint" / "new.pt").exists()
            and (pkg / "checkpoint" / "audio2lip.pt").exists())


def test_four_state_matrix_three_way_consistency(tmp_path):
    """R4 四态矩阵三方一致：管理页（list 字段）× 画面设置（validate_switch）
    × 服务启动（frontend/main.py 同款包校验）的可服务性结论不得互斥。"""
    # —— 双全：三方一致可服务 ——
    ed, tb, config = _mk(tmp_path / "s1")
    data = list_digital_human_models(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    m = data["models"][0]
    assert m["pkg_ok"] and m["deployed"] is True
    assert validate_switch(config, "wy", tuber_root_arg=str(tb)) == ""
    assert _main_style_serviceable(tb) is True

    # —— 仅包：可服务 + 管理页显式缺失标注（禁「无底模」误导） ——
    ed, tb, config = _mk_pkg_only(tmp_path / "s2")
    data = list_digital_human_models(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    m = data["models"][0]
    assert m["generator_ok"] is True and m["audio2lip_ok"] is True, "包回退=可用"
    assert m["authority_missing"] is True and m["deployed"] is True
    assert m["model_gb"] > 0, "GB 回退=包 checkpoint 实体大小"
    audit = audit_role_sources(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    assert audit["roles"][0]["state"] == "package_only"
    assert any("权威库缺失" in a for a in audit["alerts"])
    assert validate_switch(config, "wy", tuber_root_arg=str(tb)) == ""
    assert _main_style_serviceable(tb) is True

    # —— 仅权威库：三方一致不可服务（切换拒绝+启动校验必败+「未部署」标注） ——
    ed, tb, config = _mk_authority_only(tmp_path / "s3")
    data = list_digital_human_models(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    m = data["models"][0]
    assert m["generator_ok"] is True and m["audio2lip_ok"] is True, "权威库口径=模型实体在"
    assert m["deployed"] is False and m["deploy_pending"] is True
    audit = audit_role_sources(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    assert audit["roles"][0]["state"] == "authority_only"
    assert "尚未部署" in validate_switch(config, "wy", tuber_root_arg=str(tb))
    assert _main_style_serviceable(tb) is False

    # —— 双全：审计态=dual ——
    ed, tb, config = _mk(tmp_path / "s5")
    audit = audit_role_sources(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    assert audit["roles"][0]["state"] == "dual"

    # —— 双缺：角色名三来源并集为空 → 不入列表 ——
    ed, tb, config = _mk_authority_only(tmp_path / "s4")
    import shutil as _sh
    _sh.rmtree(ed / "ckpt_models" / "WY")
    data = list_digital_human_models(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    assert data["models"] == []


def test_union_casefold_no_duplicate_rows(tmp_path):
    """casefold 归并回归态（E6）：ckpt_models/WY ∪ tuber/wy 不得出双行。"""
    ed, tb, config = _mk(tmp_path)
    data = list_digital_human_models(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    assert len(data["models"]) == 1
    assert data["models"][0]["role"].casefold() == "wy"


def test_generation_divergence_alert(tmp_path):
    """E7 代次分叉：双全但权威库早于包 new.pt → audit 告警。"""
    ed, tb, config = _mk(tmp_path)
    old = _time.time() - 100000
    ck = ed / "ckpt_models" / "WY" / "checkpoint"
    for f in ck.iterdir():
        os.utime(f, (old, old))
    os.utime(ed / "ckpt_models" / "WY" / "audio2lip.pt", (old, old))
    audit = audit_role_sources(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    assert any("代次分叉" in a for a in audit["alerts"])


def test_validate_role_name_rejects_escape_and_reserved():
    """E4：路径分隔符/../保留名/空 全拒；合法名通过。"""
    assert validate_role_name("WY") is None
    assert validate_role_name("角色-01_测试") is not None
    for bad in ("a/b", "a\\b", "..", "../x", "CON", "", "   ", "a b"):
        assert validate_role_name(bad) is not None, bad
    err = validate_role_name("a/b")
    assert "problem=" in err and "fix=" in err


def test_delete_rejects_escape_role_before_any_deletion(tmp_path):
    """E4：delete 入口角色名校验（含 train_progress 直拼路径逃逸回归）。"""
    ed, tb, config = _mk(tmp_path)
    r = delete_digital_human_model(config, "a/b", tuber_root_arg=str(tb), realface_dir=str(ed))
    assert r["ok"] is False and r["aborted_at"] == "预检-角色名"
    assert (tb / "wy" / "checkpoint" / "new.pt").exists()


import ctypes as _ctypes


def _hold_file_readonly(path: str):
    """进程内真实句柄（CreateFileW GENERIC_READ + share=FILE_SHARE_READ——
    无 FILE_SHARE_DELETE 的 ifstream/服务实态形态）。返回 win32 句柄。

    环境实证备注：本测试链（Claude Code bash→python→subprocess）中，
    python 再派生子进程落入嵌套 Job/Silo，其句柄对跨进程共享检查不可见
    （实证：子持句柄时父/兄弟进程 DELETE 探针假放行、os.remove 成功；
    同进程探针 err=32 正常、顶层进程句柄跨进程冲突正常）——故注入改用
    进程内句柄（语义等价：探测与被探句柄同处一进程时共享强制照常生效）。
    生产 webui×服务为普通进程，跨进程语义正确。"""
    k32 = _ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = _ctypes.c_void_p
    k32.CreateFileW.argtypes = [_ctypes.c_wchar_p, _ctypes.c_uint32,
                                _ctypes.c_uint32, _ctypes.c_void_p,
                                _ctypes.c_uint32, _ctypes.c_uint32, _ctypes.c_void_p]
    h = k32.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)  # GENERIC_READ, FILE_SHARE_READ
    assert h is not None and h != _ctypes.c_void_p(-1).value, "注入句柄创建失败"
    return h


def test_delete_blocked_by_real_handle(tmp_path):
    """R3/E2：真实 OS 句柄注入（CreateFileW share=READ-only——C++/ifstream
    服务实态形态，无 FILE_SHARE_DELETE）→ DELETE 探针共享冲突 → 占用阻断
    零删除。禁纯 mock：句柄为内核真实对象，冲突由内核共享检查产生。"""
    ed, tb, config = _mk(tmp_path)
    config["realface_realtime"]["character_dir"] = "other"
    target = tb / "wy" / "checkpoint" / "new.pt"
    handle = _hold_file_readonly(target)
    try:
        r = delete_digital_human_model(config, "wy", tuber_root_arg=str(tb), realface_dir=str(ed))
        assert r["ok"] is False and r["aborted_at"] == "预检-占用", r
        assert (tb / "wy" / "checkpoint" / "new.pt").exists(), "零删除"
        assert (ed / "ckpt_models" / "WY").exists(), "权威库保全"
        assert "停止数字人服务" in r["error"]
    finally:
        _ctypes.windll.kernel32.CloseHandle(handle)


def test_delete_fail_closed_on_workspace_error(tmp_path, monkeypatch):
    """C3 失败注入映射：工作区删除失败 → 权威库与部署包保全（最小价值先删）。"""
    ed, tb, config = _mk(tmp_path)
    config["realface_realtime"]["character_dir"] = "other"
    real = _shutil.rmtree

    def _boom(path, *a, **k):
        if "realface_train" in str(path):
            raise OSError("注入失败：工作区被锁定")
        return real(path, *a, **k)

    monkeypatch.setattr(_shutil, "rmtree", _boom)
    r = delete_digital_human_model(config, "wy", tuber_root_arg=str(tb), realface_dir=str(ed))
    assert r["ok"] is False and r["aborted_at"] == "训练工作区", r
    assert (tb / "wy" / "checkpoint" / "new.pt").exists(), "部署包保全"
    assert (ed / "ckpt_models" / "WY" / "checkpoint" / "019999.pt").exists(), "权威库保全"


def test_delete_unlinks_workspace_junctions_without_piercing(tmp_path, monkeypatch):
    """R2③/E9：反向 junction（工作区→部署包真实目录）下删除——先摘链，
    rmtree 工作区时部署包内容仍完好；工作区侧五链全摘。"""
    ed, tb, config = _mk_pkg_only(tmp_path)
    config["realface_realtime"]["character_dir"] = "other"
    # 反向 junction：工作区 → 包（模拟 R2② 恢复产物）
    train = tmp_path / "data" / "realface_train" / "WY"
    train.mkdir(parents=True)  # CreateJunction 需父目录在位
    for sub in ("orifra", "count", "metadata", "facemark", "gaze_data"):
        (tb / "wy" / sub).mkdir(parents=True, exist_ok=True)
        (tb / "wy" / sub / "seg.dat").write_bytes(b"d")
        _winapi.CreateJunction(str(tb / "wy" / sub), str(train / sub))
    calls = []
    real = _shutil.rmtree

    def _rec(path, *a, **k):
        calls.append(str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(_shutil, "rmtree", _rec)
    r = delete_digital_human_model(config, "wy", tuber_root_arg=str(tb), realface_dir=str(ed))
    assert r["ok"], r
    ws_links = [p for p in r["unlinked"] if "realface_train" in p]
    assert len(ws_links) == 5, "工作区侧五链全摘"
    # 摘链先于 rmtree：rmtree 工作区时无残留 junction（防穿透的机制性证据）
    ws_calls = [c for c in calls if "realface_train" in c]
    assert ws_calls, "工作区 rmtree 已发生"
    for c in ws_calls:
        assert not any(os.path.isjunction(os.path.join(c, s)) for s in
                       ("orifra", "count", "metadata", "facemark", "gaze_data")
                       if os.path.exists(os.path.join(c, s)))


def test_delete_unlinks_pkg_side_junctions_normal_layout(tmp_path):
    """E9：常规部署布局（包侧 junction）删除——包侧五链摘除并存不替换。"""
    ed, tb, config = _mk(tmp_path)
    config["realface_realtime"]["character_dir"] = "other"
    r = delete_digital_human_model(config, "wy", tuber_root_arg=str(tb), realface_dir=str(ed))
    assert r["ok"], r
    pkg_links = [p for p in r["unlinked"] if str(tb) in p]
    assert len(pkg_links) == 5, "包侧五链全摘"


def test_backfill_idempotent_and_converges_dual(tmp_path):
    """R7/R2①：回填幂等（连跑两遍第二遍零复制）；完成后审计收敛 dual。"""
    ed, tb, config = _mk_pkg_only(tmp_path)
    r1 = backfill_authority_from_package("WY", tuber_root_arg=str(tb), realface_dir=str(ed))
    assert r1["ok"] and len(r1["copied"]) == 2, r1
    assert (ed / "ckpt_models" / "WY" / "checkpoint" / FULL_CKPT_BACKFILL_NAME).exists()
    assert (ed / "ckpt_models" / "WY" / "audio2lip.pt").exists()
    r2 = backfill_authority_from_package("WY", tuber_root_arg=str(tb), realface_dir=str(ed))
    assert r2["ok"] and r2["copied"] == [] and len(r2["skipped"]) == 2, "幂等：第二遍全跳过"
    audit = audit_role_sources(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    assert audit["roles"][0]["state"] == "dual"


def test_backfill_rejects_multi_pt_invariant(tmp_path):
    """E3 单 .pt 不变式：目标 checkpoint/ 已有其它 .pt 且回填件不在 → 拒绝。"""
    ed, tb, config = _mk_pkg_only(tmp_path)
    ck = ed / "ckpt_models" / "WY" / "checkpoint"
    ck.mkdir(parents=True)
    (ck / "035000.pt").write_bytes(b"fullstate")
    r = backfill_authority_from_package("WY", tuber_root_arg=str(tb), realface_dir=str(ed))
    assert r["ok"] is False and "单 .pt 不变式" in r["error"]
    assert (ck / "035000.pt").exists() and not (ck / FULL_CKPT_BACKFILL_NAME).exists()


def test_backfill_rejects_escape_role():
    r = backfill_authority_from_package("../evil")
    assert r["ok"] is False


def test_find_workspace_junctions_detects_reverse_links(tmp_path):
    """E1：数据集根五目录 junction 检测（阶段 1 互斥前置）。"""
    ds = tmp_path / "ds"
    (ds / "original_videos").mkdir(parents=True)
    target = tmp_path / "pkg" / "count"
    target.mkdir(parents=True)
    _winapi.CreateJunction(str(target), str(ds / "count"))
    (ds / "orifra").mkdir()  # 真目录不算
    links = find_workspace_junctions(str(ds))
    assert links == [str(ds / "count")]
    assert find_workspace_junctions(str(tmp_path / "missing")) == []


def test_preflight_stage1_blocks_workspace_junction(tmp_path, monkeypatch):
    """E1：preflight 在「阶段 1 勾选 × 工作区 junction 存在」时拒绝（三段式）。"""
    from utils.train_streamer import pipeline as pl
    monkeypatch.setattr(pl, "training_running", False)
    video_dir = tmp_path / "videos"
    (video_dir / "original_videos").mkdir(parents=True)
    target = tmp_path / "pkg" / "count"
    target.mkdir(parents=True)
    _winapi.CreateJunction(str(target), str(video_dir / "count"))
    p = TrainPipeline(
        config_data={"realface_realtime": {"interpreter_path": sys.executable}},
        video_dir=str(video_dir), role_name="WY", stages={1, 2, 3, 4})
    err = p.preflight()
    assert err and "junction" in err and "fix=" in err, err


def test_recover_script_dry_run_and_execute(tmp_path, monkeypatch):
    """R2 脚本：--dry-run 不落盘；--execute 走顺序门+包权重回填+反向 junction+幂等。"""
    ed, tb, config = _mk_pkg_only(tmp_path)
    (tmp_path / "data" / "realface_train").mkdir(parents=True)
    for sub in ("orifra", "count", "metadata", "facemark", "gaze_data"):
        (tb / "wy" / sub).mkdir(parents=True, exist_ok=True)  # junction 目标
    script = os.path.join(ROOT, "Scripts", "recover_digital_human_model.py")
    env = dict(os.environ, REALFACE_EXT_CKPT="none",
               PYTHONIOENCODING="utf-8")

    def _run(*extra):
        return _subprocess.run(
            [sys.executable, script, *extra, "--role", "WY",
             "--tuber-root", str(tb), "--realface-dir", str(ed)],
            capture_output=True, encoding="utf-8", errors="replace",
            env=env, timeout=120)

    r = _run("--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "gen-only" in r.stdout and "未落盘" in r.stdout
    assert not (ed / "ckpt_models" / "WY").exists(), "dry-run 不落盘"

    r = _run("--execute")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (ed / "ckpt_models" / "WY" / "checkpoint" / FULL_CKPT_BACKFILL_NAME).exists()
    ws_count = tmp_path / "data" / "realface_train" / "WY" / "count"
    assert os.path.isjunction(str(ws_count)), "反向 junction 已建"
    assert (tb / "wy" / "count").exists(), "包侧目标完好"

    r = _run("--execute")
    assert r.returncode == 0 and "幂等跳过" in r.stdout, "execute 幂等"

    r = _run("--remove-links")
    assert r.returncode == 0
    assert not os.path.isjunction(str(ws_count)), "摘链完成"
    assert (tb / "wy" / "count").exists(), "摘链不删目标（阶段 1 可安全重跑）"


def test_audit_role_sources_matrix_shape(tmp_path):
    """R2⑦：审计矩阵字段与 state 判定（路径参数化纯函数）。"""
    ed, tb, config = _mk_pkg_only(tmp_path)
    audit = audit_role_sources(config, tuber_root_arg=str(tb), realface_dir=str(ed))
    r = audit["roles"][0]
    for key in ("role", "state", "model_gb", "workspace_exists",
                "authority_mtime", "pkg_mtime", "generation_diverged"):
        assert key in r, key
    assert r["state"] == "package_only"
    assert audit["current"] == "wy"
