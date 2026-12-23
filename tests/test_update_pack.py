# -*- coding: UTF-8 -*-
"""增量更新包构建守卫（发行线第二批 4d，2026-12-23）。

覆盖面（AUTO-8 批次计划 + 队长实施口径）：
- 全量哈希 diff：新增/变更/删除三类识别正确（同名同哈希不算变更）；
- 范围口径负向用例：触及 runtime312/ 或 models/ → 拒绝并明示「请走全量包」
  （先红后绿流程：本文件与实现同批落地，负向用例即回归锚）；
- 包体兜底：超 --size-cap-gb → 拒绝并明示该版次走全量包；
- 版本锚：from == to → 拒绝；
- zip 内容与 UPDATE_MANIFEST 一致（逐文件 SHA-256）、STORE 模式、
  相对路径条目（无顶层组件）；
- 超卷切分：小 vol_size 下切分 + 清单语义与安装器 volumes.json 一致。
"""
import hashlib
import importlib.util
import json
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "Scripts"
sys.path.insert(0, str(SCRIPTS))

_spec = importlib.util.spec_from_file_location(
    "build_update_pack", SCRIPTS / "build_update_pack.py")
build_update_pack = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_update_pack)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(p: Path, data: bytes):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def _write_build_manifest(tree: Path, version: str, commit: str = "c0ffee"):
    _write(tree / "BUILD_MANIFEST.json",
           json.dumps({"version": version, "source_commit": commit},
                      ensure_ascii=False).encode())


def make_trees(tmp_path: Path):
    """1.2.0 树（基线）+ 1.2.1 树（改 1 / 新增 1 / 删 1）。返回 (old, new, 期望)。"""
    old = tmp_path / "t120"
    new = tmp_path / "t121"
    for base in (old, new):
        _write_build_manifest(base, "1.2.0" if base is old else "1.2.1")
        _write(base / "AUTOlive.exe", b"exe-v" + (b"120" if base is old else b"121"))
        _write(base / "frontend" / "main.py", b"print('hi')")
        _write(base / "config.example.json", b'{"webui": {"port": 8086}}')
    _write(old / "stale" / "removed.dll", b"old-only")
    _write(new / "frontend" / "new_util.py", b"# new file")
    expected_changed = {"AUTOlive.exe", "BUILD_MANIFEST.json",
                        "frontend/new_util.py"}
    expected_deleted = ["stale/removed.dll"]
    return old, new, expected_changed, expected_deleted


def test_diff_trees_identifies_all_three_kinds(tmp_path):
    old, new, changed, deleted = make_trees(tmp_path)
    o = build_update_pack.scan_tree(old)
    n = build_update_pack.scan_tree(new)
    got_changed, got_deleted = build_update_pack.diff_trees(o, n)
    assert set(got_changed) == changed
    assert got_deleted == deleted


def test_diff_same_hash_not_changed(tmp_path):
    p = tmp_path / "a"
    q = tmp_path / "b"
    _write_build_manifest(p, "1.2.0")
    _write_build_manifest(q, "1.2.0")
    _write(p / "x" / "f.py", b"same")
    _write(q / "x" / "f.py", b"same")
    o = build_update_pack.scan_tree(p)
    n = build_update_pack.scan_tree(q)
    changed, deleted = build_update_pack.diff_trees(o, n)
    assert changed == [] and deleted == []


def test_build_pack_end_to_end(tmp_path):
    old, new, changed, deleted = make_trees(tmp_path)
    out = tmp_path / "out"
    mpath, manifest = build_update_pack.build_pack(old, new, out)
    assert mpath.name == "UPDATE_MANIFEST.json"
    assert manifest["from_version"] == "1.2.0"
    assert manifest["to_version"] == "1.2.1"
    assert manifest["from_versions"] == ["1.2.0"]
    assert set(manifest["files"]) == changed
    assert manifest["deletions"] == deleted
    assert manifest["format"] == "autolive-update-manifest/1"
    # zip 内容与清单一致；STORE 模式；相对路径条目（无顶层组件）
    zpath = out / manifest["zip"]
    with zipfile.ZipFile(zpath) as zf:
        assert zf.testzip() is None
        for info in zf.infolist():
            assert info.compress_type == zipfile.ZIP_STORED
            assert "\\" not in info.filename and ".." not in info.filename
            data = zf.read(info.filename)
            assert _sha(data) == manifest["files"][info.filename]["sha256"]
        assert set(zf.namelist()) == changed
    assert zpath.stat().st_size == manifest["zip_bytes"]
    assert hashlib.sha256(zpath.read_bytes()).hexdigest() == manifest["zip_sha256"]


def test_build_pack_refuses_same_version(tmp_path):
    old, new, _, _ = make_trees(tmp_path)
    _write_build_manifest(new, "1.2.0")  # 与旧树同版本
    with pytest.raises(Exception, match="版本相同"):
        build_update_pack.build_pack(old, new, tmp_path / "out")


def test_build_pack_refuses_protected_top(tmp_path):
    old, new, _, _ = make_trees(tmp_path)
    _write(new / "runtime312" / "python312.dll", b"changed-runtime")
    with pytest.raises(Exception, match="全量"):
        build_update_pack.build_pack(old, new, tmp_path / "out")


def test_build_pack_refuses_protected_top_models(tmp_path):
    old, new, _, _ = make_trees(tmp_path)
    _write(new / "models" / "hub" / "m.pt", b"changed-model")
    with pytest.raises(Exception, match="全量"):
        build_update_pack.build_pack(old, new, tmp_path / "out")


def test_build_pack_size_cap_refuses(tmp_path):
    old, new, _, _ = make_trees(tmp_path)
    _write(new / "big" / "blob.bin", b"x" * 1000)
    with pytest.raises(Exception, match="FULL-PACK REQUIRED"):
        build_update_pack.build_pack(old, new, tmp_path / "out",
                                     size_cap=100)


def test_build_pack_slices_oversized_zip(tmp_path):
    old, new, changed, _ = make_trees(tmp_path)
    out = tmp_path / "out"
    mpath, manifest = build_update_pack.build_pack(old, new, out, vol_size=64)
    assert manifest["volumes"], "zip 超过 vol_size 必须切片"
    vols = manifest["volumes"]
    assert sum(v["bytes"] for v in vols) == manifest["zip_bytes"]
    assert all((out / v["volume"]).is_file() for v in vols)
    assert not (out / manifest["zip"]).exists(), "切分后原 zip 必须移除"
    vols_manifest = json.loads(
        (out / "AUTOlive-1.2.1-update.volumes.json").read_text(encoding="utf-8"))
    assert vols_manifest["volumes"] == vols
    assert vols_manifest["version"] == "1.2.1"
