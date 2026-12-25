# -*- coding: utf-8 -*-
"""模型改名守卫（2026-12-25 模型改名批）：底模 ckpt 更名 EDTalk.pt→realface.pt、
EDTalk_lip_pose.pt→lippose.pt。

口径：全链引用零旧名（唯一兼容回退点=realface/ckpt_paths.py 改名映射表）；
解析语义=新名优先、旧名回退（已部署副本磁盘仍是旧名文件的升级兼容）；
真机探针=改名后默认 ckpt 在位、解析命中新名。
"""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "realface"))

from ckpt_paths import RENAMED_CKPTS, resolve_ckpt  # noqa: E402

# 兼容回退点白名单（改名映射表 + 本守卫自身的映射断言）
ALLOWLIST = {"realface/ckpt_paths.py", "tests/test_ckpt_rename.py"}
# 历史记录豁免（旧名=既往事实，非活引用）
HISTORICAL = ("CHANGELOG.md", "specs/", "docs/开发记录/",
              "docs/发行/发行工作总结.md", "docs/许可核查清单")
# 旧模型名 token（不含 EDTalk-V.pt——该文件不在改名范围）
STALE_PAT = re.compile(r"EDTalk(_lip_pose)?\.pt")
# 运行副本 gitignored 文件 best-effort 扫描（新克隆缺文件自动跳过）
RUNTIME_COPIES = (
    "realface/tools/eval_finetune.py",
    "realface/train/train_audio2mouth.py",
    "realface/train/trainer_audio2mouth.py",
    "realface/train/diagnose_lip_dim.py",
    "realface/train/diagnose_teacher_forcing.py",
)


def _scan_files():
    out = subprocess.run(["git", "ls-files"], cwd=str(REPO), capture_output=True,
                         text=True).stdout.splitlines()
    files = [f for f in out
             if f.endswith((".py", ".json", ".md"))
             and not f.startswith(HISTORICAL)]
    files += [rel for rel in RUNTIME_COPIES if (REPO / rel).is_file()]
    return files


def test_resolve_ckpt_new_first_old_fallback(tmp_path, monkeypatch):
    """解析四态：新名在位直用 / 新名缺失回退旧名 / 旧名请求改用新名 / 双缺原样。"""
    monkeypatch.chdir(tmp_path)
    os.makedirs("ckpts")
    # 新名在位 → 直接用
    Path("ckpts/lippose.pt").write_bytes(b"x")
    assert resolve_ckpt("ckpts/lippose.pt") == "ckpts/lippose.pt"
    # 新名缺失 + 旧名在位 → 回退旧名（升级兼容）
    os.remove("ckpts/lippose.pt")
    Path("ckpts/EDTalk_lip_pose.pt").write_bytes(b"x")
    assert resolve_ckpt("ckpts/lippose.pt") == "ckpts/EDTalk_lip_pose.pt"
    # 显式请求旧名 + 新名在位 → 改用新名
    Path("ckpts/lippose.pt").write_bytes(b"x")
    assert resolve_ckpt("ckpts/EDTalk_lip_pose.pt") == "ckpts/lippose.pt"
    # 双缺 → 原样返回（下游报明确缺失）
    os.remove("ckpts/lippose.pt")
    os.remove("ckpts/EDTalk_lip_pose.pt")
    assert resolve_ckpt("ckpts/lippose.pt") == "ckpts/lippose.pt"
    # 映射表单点锁定（漂移即守卫红）
    assert RENAMED_CKPTS == (("ckpts/EDTalk_lip_pose.pt", "ckpts/lippose.pt"),
                             ("ckpts/EDTalk.pt", "ckpts/realface.pt"))


def test_real_disk_new_names_present(monkeypatch):
    """真机探针：改名后默认 ckpt 在位（realface/ckpts junction 同源）且解析命中新名。"""
    if not (REPO / "realface" / "ckpts").is_dir():
        pytest.skip("本机无 realface/ckpts 运行副本 junction")
    monkeypatch.chdir(REPO / "realface")
    assert (REPO / "realface" / "ckpts" / "lippose.pt").is_file(), \
        "磁盘未改名（EDTalk_lip_pose.pt → lippose.pt）"
    assert (REPO / "realface" / "ckpts" / "realface.pt").is_file(), \
        "磁盘未改名（EDTalk.pt → realface.pt）"
    assert resolve_ckpt("ckpts/lippose.pt") == "ckpts/lippose.pt"
    assert resolve_ckpt("ckpts/realface.pt") == "ckpts/realface.pt"


def test_zero_stale_ckpt_names():
    """全链引用零旧名（除 ckpt_paths.py 兼容回退点与历史记录豁免）。"""
    offenders = []
    for rel in _scan_files():
        if rel in ALLOWLIST:
            continue
        text = (REPO / rel).read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(text.splitlines(), 1):
            if STALE_PAT.search(line):
                offenders.append(f"{rel}:{i}")
    assert not offenders, (
        f"旧模型名残留 {len(offenders)} 处（活引用必须改走 ckpt_paths.resolve_ckpt）: "
        f"{offenders[:12]}")
