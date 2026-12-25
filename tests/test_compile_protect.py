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

from utils.realface_realtime.runtime import compiled_launch_cmd  # noqa: E402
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
