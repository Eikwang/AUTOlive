# -*- coding: utf-8 -*-
"""训练驱动脚本入口重构守卫（2026-12-25 训练侧编译保护批）。

口径（用户批准）：逐脚本入口重构=脚本逻辑包进 main(argv) + 保留 __main__ 直跑；
启动器双模式=编译态 `-c "from <模块> import main; main()"` 直调 / 开发态按文件
路径源码执行。本守卫锁行为等价：**同参数下，源码直跑与模块调用退出码一致**
（argparse 构造不变、sys.exit 语义不变——退出码是训练页失败即停编排的唯一判据）。

探针口径：统一用 `--__entry_guard_probe`（未注册参数）——argparse 报错退出码 2，
两模式都必须命中"参数解析"这一层（退出码一致 + stderr 含探针旗标），不触发
任何实际训练/预处理副作用；run_preprocess 另加 --dry_run 功能探针（退出码 +
执行计划行一致）。
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
REALFACE = REPO / "realface"

PROBE = "--__entry_guard_probe"

# (rel_script 相对 realface, import 模块路径, 额外功能探针) —— 与
# runtime.TRAIN_ENTRY_SCRIPTS 同源口径；缺文件的（未复制运行副本的机器）跳过。
ENTRY_SCRIPTS = [
    ("train_fine_tune.py", "train_fine_tune"),
    ("data_preprocess/data_preprocess_for_train/run_preprocess.py",
     "data_preprocess.data_preprocess_for_train.run_preprocess"),
    ("data_preprocess/data_preprocess_for_train/crop_video_HDTF.py",
     "data_preprocess.data_preprocess_for_train.crop_video_HDTF"),
    ("data_preprocess/data_preprocess_for_train/split_HDTF_video.py",
     "data_preprocess.data_preprocess_for_train.split_HDTF_video"),
    ("data_preprocess/data_preprocess_for_train/split_HDTF_audio.py",
     "data_preprocess.data_preprocess_for_train.split_HDTF_audio"),
    ("data_preprocess/data_preprocess_for_train/prepare_lmdb.py",
     "data_preprocess.data_preprocess_for_train.prepare_lmdb"),
    ("data_preprocess/data_preprocess_for_train/get_mel.py",
     "data_preprocess.data_preprocess_for_train.get_mel"),
    ("data_preprocess/data_preprocess_for_train/extract_lmdk.py",
     "data_preprocess.data_preprocess_for_train.extract_lmdk"),
    ("data_preprocess/data_preprocess_for_train/extract_bbox.py",
     "data_preprocess.data_preprocess_for_train.extract_bbox"),
    ("data_preprocess/data_preprocess_for_train/extract_lip_pose_features.py",
     "data_preprocess.data_preprocess_for_train.extract_lip_pose_features"),
    ("data_preprocess/data_preprocess_for_train/prepare_feature_lmdb.py",
     "data_preprocess.data_preprocess_for_train.prepare_feature_lmdb"),
    ("data_preprocess/data_preprocess_for_train/crop_head_video.py",
     "data_preprocess.data_preprocess_for_train.crop_head_video"),
    ("data_preprocess/data_preprocess_for_train/mark_occlusion.py",
     "data_preprocess.data_preprocess_for_train.mark_occlusion"),
    ("data_preprocess/data_preprocess_for_train/prepare_gaze_data.py",
     "data_preprocess.data_preprocess_for_train.prepare_gaze_data"),
    ("tools/eval_finetune.py", "tools.eval_finetune"),
    ("train/train_audio2mouth.py", "train.train_audio2mouth"),
]


def _run(cmd, cwd):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8",
           "PYTHONUNBUFFERED": "1"}
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=240)


def _module_cmd(module, argv):
    return [sys.executable, "-u", "-c",
            f"from {module} import main; main()"] + argv


@pytest.mark.parametrize("rel,module", ENTRY_SCRIPTS)
def test_entry_direct_run_equals_module_call(rel, module):
    """源码直跑 == 模块调用（同参数同退出码）——双模式行为等价守卫。"""
    script = REALFACE / rel
    if not script.is_file():
        pytest.skip(f"运行副本缺 {rel}（本机未复制 RealFace 代码）")
    # [PROBE, PROBE]：第一个探针旗标对带必选位置的脚本（crop_head_video）充当
    # 位置参数占位，第二个触发"未注册参数"argparse 错误——全脚本统一退出码 2。
    probe_argv = [PROBE, PROBE]
    direct = _run([sys.executable, "-u", str(script)] + probe_argv, cwd=REALFACE)
    # 上游子包缺项兜底（2026-12-26 对账补收）：realface 上游层子包
    # （networks/fine_tune 等）不入库（.gitignore，装机产物）——fresh
    # worktree 直跑在 argparse 前死于 ModuleNotFoundError，等价断言无从
    # 落锚；装机环境（上游子包在位）照常实跑。
    if direct.returncode != 0 and "usage:" not in (direct.stderr or "") \
            and "No module named" in (direct.stderr or ""):
        pytest.skip(
            f"环境缺项：realface 上游子包未随库（装机产物不入库）——{rel} "
            f"直跑 import 链在 argparse 前中断"
            f"（{direct.stderr.strip().splitlines()[-1][:120]}）")
    via_module = _run(_module_cmd(module, probe_argv), cwd=REALFACE)
    assert direct.returncode == via_module.returncode, (
        f"{rel} 退出码漂移：直跑={direct.returncode} 模块调用={via_module.returncode}\n"
        f"直跑 stderr 尾: {(direct.stderr or '')[-300:]}\n"
        f"模块 stderr 尾: {(via_module.stderr or '')[-300:]}")
    # 两模式都必须死在 argparse 参数解析层（usage+error 输出；探针旗标不一定
    # 出现在报错文本里——缺必选参数的报错先于未识别参数触发）
    assert "usage:" in (direct.stderr or ""), (
        f"{rel} 直跑未到 argparse 层: {(direct.stderr or '')[-200:]}")
    assert "usage:" in (via_module.stderr or ""), (
        f"{rel} 模块调用未到 argparse 层: {(via_module.stderr or '')[-200:]}")
    assert via_module.returncode == 2, (
        f"{rel} 模块调用探针退出码 {via_module.returncode} != 2（argparse 语义破坏）")


def test_run_preprocess_dry_run_equivalence(tmp_path):
    """run_preprocess --dry_run 功能探针：直跑与模块调用同退出码、同执行计划。

    dry_run 只打印命令不执行子步骤——零副作用，可验证 main(argv) 后全流程
    编排（步骤计划/退出码 sys.exit 语义）不变。"""
    rel = "data_preprocess/data_preprocess_for_train/run_preprocess.py"
    module = "data_preprocess.data_preprocess_for_train.run_preprocess"
    script = REALFACE / rel
    if not script.is_file():
        pytest.skip("运行副本缺 run_preprocess.py")
    base = tmp_path / "ds"
    (base / "original_videos").mkdir(parents=True)
    argv = ["--base_dir", str(base), "--dry_run"]
    direct = _run([sys.executable, "-u", str(script)] + argv, cwd=REALFACE)
    via_module = _run(_module_cmd(module, argv), cwd=REALFACE)
    assert direct.returncode == via_module.returncode == 0
    for marker in ("执行计划", "[  OK] 11.", "流程结束"):
        assert marker in direct.stdout, f"直跑缺 {marker}"
        assert marker in via_module.stdout, f"模块调用缺 {marker}"
    # 退出码语义：缺 original_videos 的目录 → sys.exit(1)，两模式一致
    bad = tmp_path / "bad"
    bad.mkdir()
    argv_bad = ["--base_dir", str(bad)]
    d2 = _run([sys.executable, "-u", str(script)] + argv_bad, cwd=REALFACE)
    m2 = _run(_module_cmd(module, argv_bad), cwd=REALFACE)
    assert d2.returncode == m2.returncode == 1
