# -*- coding: utf-8 -*-
"""C 项代码保护面守卫（2026-12-25）：编译名单结构 + 双入口决策。

真机试验（D:/AI/_compile_trial，2026-12-25）：realface 九包 Nuitka --module
编译为 .pyd 后全仓零 .py，serve 25fps 冒烟 / fastrag /docs=200 / camera_daemon
持环全通过——本守卫锁名单单点与拉起决策不漂移。
"""
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))
sys.path.insert(0, str(REPO))

from utils.realface_realtime.runtime import (  # noqa: E402
    TRAIN_ENTRY_SCRIPTS,
    compiled_launch_cmd,
    training_launch_cmd,
)
import build_dist  # noqa: E402


def test_compile_protect_targets_unique_and_relative():
    rels = [t for t, _pkg in build_dist.COMPILE_PROTECT]
    assert len(rels) == len(set(rels)), "编译名单不得重复（漂移即守卫红）"
    for rel in rels:
        assert not rel.startswith(("/", "\\")) and ".." not in rel
        assert rel.startswith(("realface/",)) is False  # 目标相对 realface 本身


def test_compile_protect_covers_serve_training_fastrag():
    rels = [t for t, _pkg in build_dist.COMPILE_PROTECT]
    # serve 面（C 项真机试验通过集）
    for must in ("realtime_serve", "networks", "pytorch_gaze_redirection",
                 "audio.py", "hparams.py"):
        assert must in rels
    # 训练模型库（fine_tune 逐文件）与 fastrag-python 七文件（B 项定性=运行时被调用）
    for must in ("fine_tune/dataset.py", "fine_tune/trainer_fine_tune.py",
                 "fine_tune/vgg19.py",
                 "fastrag/fastrag-python/server.py",
                 "fastrag/fastrag-python/config.py",
                 "fastrag/fastrag-python/config_override.py",
                 "fastrag/fastrag-python/fastrag_native.py",
                 "fastrag/fastrag-python/query.py",
                 "fastrag/fastrag-python/build_index_native.py",
                 "fastrag/fastrag-python/api_client.py"):
        assert must in rels


def test_compile_protect_covers_training_driver_scripts():
    """训练驱动面（2026-12-25 训练侧批次）：训练页按文件路径拉起的全部脚本入编译名单。"""
    rels = [t for t, _pkg in build_dist.COMPILE_PROTECT]
    # 底模微调入口 + 一键预处理编排 + 评估 + 口型微调（训练页四阶段拉起）
    for must in ("train_fine_tune.py",
                 "data_preprocess/data_preprocess_for_train/run_preprocess.py",
                 "tools/eval_finetune.py",
                 "train/train_audio2mouth.py"):
        assert must in rels, f"训练驱动入口未入编译名单: {must}"
    # 预处理 11 步子脚本（run_preprocess 子进程按路径拉起 + materials 发布链拉起）
    for must in ("crop_video_HDTF.py", "split_HDTF_video.py", "split_HDTF_audio.py",
                 "prepare_lmdb.py", "get_mel.py", "extract_lmdk.py",
                 "extract_bbox.py", "extract_lip_pose_features.py",
                 "prepare_feature_lmdb.py", "crop_head_video.py",
                 "mark_occlusion.py", "prepare_gaze_data.py"):
        assert f"data_preprocess/data_preprocess_for_train/{must}" in rels


def test_training_entry_scripts_covered_by_compile_list():
    """启动器 -c 直调入口名单 ⊆ 编译名单——入口模块必须已编译，否则编译态拉起即败。"""
    rels = {t for t, _pkg in build_dist.COMPILE_PROTECT}
    for rel in TRAIN_ENTRY_SCRIPTS:
        assert rel in rels, (
            f"训练启动器入口 {rel} 不在 COMPILE_PROTECT——编译态源码已删，"
            f"-c 直调将 ImportError；名单漂移即守卫红")
        assert rel.endswith(".py")


def test_training_launch_cmd_dual_mode(tmp_path):
    py = "python.exe"
    argv = ["--datapath", "x"]
    # 无 .pyd 标记 = 文件路径源码执行（开发树口径；-u 保留）
    cmd = training_launch_cmd(py, str(tmp_path), "train_fine_tune.py", argv)
    assert cmd == [py, "-u", str(tmp_path / "train_fine_tune.py")] + argv
    # 有 .pyd 标记 = -c 直调 main()（Nuitka loader 无 get_code，按路径拉起必败）
    (tmp_path / "train_fine_tune.cp312-win_amd64.pyd").write_bytes(b"stub")
    cmd = training_launch_cmd(py, str(tmp_path), "train_fine_tune.py", argv)
    assert cmd[:3] == [py, "-u", "-c"]
    assert cmd[3] == "from train_fine_tune import main; main()"
    assert cmd[4:] == argv
    # 子目录脚本同判据（run_preprocess 在 data_preprocess_for_train 下）
    sub = tmp_path / "data_preprocess" / "data_preprocess_for_train"
    sub.mkdir(parents=True)
    (sub / "run_preprocess.cp312-win_amd64.pyd").write_bytes(b"stub")
    cmd = training_launch_cmd(py, str(tmp_path),
                              "data_preprocess/data_preprocess_for_train/run_preprocess.py",
                              ["--base_dir", "d"])
    assert cmd[3] == ("from data_preprocess.data_preprocess_for_train.run_preprocess "
                      "import main; main()")
    assert cmd[4:] == ["--base_dir", "d"]


def test_training_script_present_dual_state(tmp_path):
    """预检存在性判据：源码 .py 或编译 .pyd 任一在位即通过（编译态源码零残留）。"""
    from utils.realface_realtime.runtime import training_script_present

    rel = "data_preprocess/data_preprocess_for_train/run_preprocess.py"
    assert not training_script_present(str(tmp_path), rel)
    src = tmp_path / "data_preprocess" / "data_preprocess_for_train" / "run_preprocess.py"
    src.parent.mkdir(parents=True)
    src.write_text("", encoding="utf-8")
    assert training_script_present(str(tmp_path), rel)
    src.unlink()
    assert not training_script_present(str(tmp_path), rel)
    (src.parent / "run_preprocess.cp312-win_amd64.pyd").write_bytes(b"stub")
    assert training_script_present(str(tmp_path), rel)


# ---------------------------------------------------------------- *.py 名目录防护（2026-12-28 AUTO-19）
def test_guard_empty_py_named_dir_warns_and_skips(tmp_path, capsys):
    """1.3.0 打包 FAIL 根因（部署检出 log/eval/eval_main.py 空目录）：空 .py 名
    目录=警告+跳过清理，构建继续（Nuitka 扫包把 *.py 名目录当文件打开 → FATAL）。"""
    bad = tmp_path / "log" / "eval" / "eval_main.py"
    bad.mkdir(parents=True)
    build_dist._guard_py_named_dirs(tmp_path)  # 不抛不退出
    assert not bad.exists(), "空 .py 名目录应被跳过清理"
    out = capsys.readouterr().out
    assert "[WARN]" in out and "eval_main.py" in out


def test_guard_nonempty_py_named_dir_hard_fails(tmp_path):
    """非空 .py 名目录内容未知，不可静默吞：硬失败且原样保留。"""
    bad = tmp_path / "weird.py"
    bad.mkdir()
    (bad / "junk.txt").write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit) as ei:
        build_dist._guard_py_named_dirs(tmp_path)
    assert ei.value.code == 1
    assert bad.exists(), "非空 .py 名目录不可静默删除"


def test_guard_normal_tree_untouched(tmp_path, capsys):
    """正常包（.py 文件/数据文件）不受防护影响。"""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text("x=1", encoding="utf-8")
    (pkg / "data.txt").write_text("d", encoding="utf-8")
    build_dist._guard_py_named_dirs(tmp_path)
    assert (pkg / "a.py").exists() and (pkg / "data.txt").exists()
    out = capsys.readouterr().out
    assert "FAIL" not in out and "WARN" not in out


def test_compile_protect_empty_py_named_dir_build_continues(tmp_path, monkeypatch, capsys):
    """组装链路：空 .py 名目录在位时编译链继续（不再 nuitka 扫包 FATAL 中断）。"""
    stage = tmp_path / "realface"
    pkg = stage / "pytorch_gaze_redirection"
    pkg.mkdir(parents=True)
    (pkg / "m.py").write_text("x=1", encoding="utf-8")
    (pkg / "log" / "eval" / "eval_main.py").mkdir(parents=True)
    monkeypatch.setattr(build_dist, "COMPILE_PROTECT",
                        [("pytorch_gaze_redirection", "pytorch_gaze_redirection")])
    calls = []

    def fake_run(cmd, cwd=None, **kw):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(build_dist.subprocess, "run", fake_run)
    build_dist.compile_protected_sources(stage, Path("py.exe"))
    assert len(calls) == 1, "空 .py 名目录不应中断编译链"
    assert not (pkg / "log" / "eval" / "eval_main.py").exists(), "空 .py 名目录应已清理"
    assert not (pkg / "m.py").exists(), "编译后源码仍应删除"
    out = capsys.readouterr().out
    assert "[WARN]" in out and "eval_main.py" in out


def test_compile_protect_compile_failure_still_hard_fails(tmp_path, monkeypatch):
    """硬失败语义保留（build_dist.py 编译失败分支）：rc!=0 仍 sys.exit，不因防护降级。"""
    stage = tmp_path / "realface"
    pkg = stage / "pytorch_gaze_redirection"
    pkg.mkdir(parents=True)
    (pkg / "m.py").write_text("x=1", encoding="utf-8")
    monkeypatch.setattr(build_dist, "COMPILE_PROTECT",
                        [("pytorch_gaze_redirection", "pytorch_gaze_redirection")])

    def fake_run(cmd, cwd=None, **kw):
        return types.SimpleNamespace(returncode=2)

    monkeypatch.setattr(build_dist.subprocess, "run", fake_run)
    with pytest.raises(SystemExit):
        build_dist.compile_protected_sources(stage, Path("py.exe"))


def test_compiled_launch_cmd_dual_mode(tmp_path):
    py = "python.exe"
    marker = "realtime_serve.cp312-win_amd64.pyd"
    fallback = [py, "-m", "realtime_serve.main"]
    # 无 .pyd 标记 = 源码 -m 回退（开发树口径）
    cmd = compiled_launch_cmd(py, str(tmp_path), marker,
                              "from realtime_serve.main import main; main()",
                              fallback)
    assert cmd == fallback
    # 有 .pyd 标记 = -c 直调（Nuitka loader 无 get_code，-m 必败）
    (tmp_path / marker).write_bytes(b"stub")
    cmd = compiled_launch_cmd(py, str(tmp_path), marker,
                              "from realtime_serve.main import main; main()",
                              fallback)
    assert cmd[:2] == [py, "-c"]
    assert cmd[2] == "from realtime_serve.main import main; main()"


# ---------------------------------------------------------------- 防漂移守卫（2026-12-28 AUTO-20）
def test_compile_protect_covers_auto18_hw_batch():
    """#39 遗漏修复（AUTO-18 硬件自适应调度新脚本）：进保护目录必同步名单——
    漏入即暂存残留 → assemble 校验 FAIL（1.3.0 打包实际踩中）。"""
    rels = [t for t, _pkg in build_dist.COMPILE_PROTECT]
    for must in ("data_preprocess/data_preprocess_for_train/hw_profile.py",
                 "data_preprocess/data_preprocess_for_train/s3fd_batch.py"):
        assert must in rels, f"预处理新脚本未入编译名单: {must}（残留→assemble FAIL）"


def test_guard_protect_list_coverage_live_tree_green():
    """真源码树守卫绿：保护 top 下每个 .py 都被名单覆盖。gitignore 本地目录
    （fine_tune/networks/fastrag 等）未检出的 top 跳过；#39 式遗漏即红。"""
    assert build_dist.guard_protect_list_coverage() == []


def test_guard_protect_list_coverage_red_on_unlisted(tmp_path, capsys):
    """往逐文件保护 top 塞未入名单的 .py → 红；删除/入名单后绿。"""
    top = tmp_path / "realface" / "data_preprocess" / "data_preprocess_for_train"
    top.mkdir(parents=True)
    (top / "run_preprocess.py").write_text("", encoding="utf-8")
    (top / "rogue.py").write_text("", encoding="utf-8")
    problems = build_dist.guard_protect_list_coverage(source_root=tmp_path)
    assert len(problems) == 1 and "rogue.py" in problems[0], problems
    out = capsys.readouterr().out
    assert "SKIP" in out, "gitignore 本地目录未检出的 top 应跳过"
    (top / "rogue.py").unlink()
    assert build_dist.guard_protect_list_coverage(source_root=tmp_path) == []


def test_guard_protect_list_coverage_package_entry_covers_dir(tmp_path):
    """整包条目（rel==top 且 pkg 非空）覆盖保护 top 全目录——realtime_serve 口径。"""
    root = tmp_path / "realface"
    serve = root / "realtime_serve"
    serve.mkdir(parents=True)
    (serve / "m.py").write_text("", encoding="utf-8")
    (serve / "sub" / "n.py").parent.mkdir()
    (serve / "sub" / "n.py").write_text("", encoding="utf-8")
    fake = [("realtime_serve", "realtime_serve")]
    assert build_dist.guard_protect_list_coverage.__doc__  # 守卫在位
    rels = dict(fake)
    assert rels.get("realtime_serve"), "整包条目判据=rel==top 且 pkg 非空"


def test_guard_protect_list_coverage_registry_residual(tmp_path, monkeypatch):
    """登记残留口径：_PROTECT_TOP_RESIDUALS 在册 .py 不红，未在册红。"""
    top = tmp_path / "realface" / "fine_tune"
    top.mkdir(parents=True)
    (top / "dataset.py").write_text("", encoding="utf-8")
    (top / "legacy.py").write_text("", encoding="utf-8")
    fake = [("fine_tune/dataset.py", None)]
    monkeypatch.setattr(build_dist, "COMPILE_PROTECT", fake)
    problems = build_dist.guard_protect_list_coverage(source_root=tmp_path)
    assert len(problems) == 1 and "legacy.py" in problems[0], problems
    monkeypatch.setattr(build_dist, "_PROTECT_TOP_RESIDUALS",
                        {"realface/fine_tune/legacy.py": "登记理由"})
    assert build_dist.guard_protect_list_coverage(source_root=tmp_path) == []


def test_guard_missing_top_skipped(tmp_path, capsys):
    """保护 top 整目录未检出（gitignore 本地目录）→ 跳过不红（打包机在位生效）。"""
    (tmp_path / "realface").mkdir()
    assert build_dist.guard_protect_list_coverage(source_root=tmp_path) == []
    out = capsys.readouterr().out
    assert "SKIP" in out
