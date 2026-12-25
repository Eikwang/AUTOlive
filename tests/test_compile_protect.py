# -*- coding: utf-8 -*-
"""C 项代码保护面守卫（2026-12-25）：编译名单结构 + 双入口决策。

真机试验（D:/AI/_compile_trial，2026-12-25）：realface 九包 Nuitka --module
编译为 .pyd 后全仓零 .py，serve 25fps 冒烟 / fastrag /docs=200 / camera_daemon
持环全通过——本守卫锁名单单点与拉起决策不漂移。
"""
import sys
from pathlib import Path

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
