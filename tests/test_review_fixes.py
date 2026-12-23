# -*- coding: UTF-8 -*-
"""PR #16 Round-1 审查修复守卫（追加）：7 条 confirmed 缺陷的负向先红后绿。"""
import hashlib
import json
import threading
import unittest.mock
import zipfile
from pathlib import Path

import sys as _sys
_sys.path.insert(0, str(Path(__file__).parent))
import pytest

from test_updater_core import (  # noqa: F401  复用同口径夹具/助手
    REPO, SCRIPTS, updater_core, build_update_pack,
    make_install_and_pack, _sha, _write, _write_build_manifest,
)


# ------------------------------------------------ high：清单路径逃逸拒绝 --

def test_load_manifest_rejects_escape_deletion(tmp_path):
    """删除清单 ../ 逃逸路径必须在清单加载期 fail-closed（修复前：放行）。"""
    target, out, manifest = make_install_and_pack(tmp_path)
    mpath = out / "UPDATE_MANIFEST.json"
    bad = dict(manifest)
    bad["deletions"] = list(manifest["deletions"]) + ["../victim.txt"]
    mpath.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    _write(tmp_path / "victim.txt", b"outside")
    with pytest.raises(updater_core.UpdateError, match="非法路径"):
        updater_core.load_manifest(updater_core.find_pack(out))
    assert (tmp_path / "victim.txt").read_bytes() == b"outside", "不得触碰包外文件"


def test_load_manifest_rejects_drive_path_file_key(tmp_path):
    target, out, manifest = make_install_and_pack(tmp_path)
    mpath = out / "UPDATE_MANIFEST.json"
    bad = dict(manifest)
    bad["files"] = {k: dict(v) for k, v in manifest["files"].items()}
    bad["files"]["C:/evil.txt"] = {"sha256": _sha(b"x"), "bytes": 1}
    mpath.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(updater_core.UpdateError, match="非法路径"):
        updater_core.load_manifest(updater_core.find_pack(out))


def test_delete_removed_never_touches_outside_root(tmp_path):
    """删除清单越界项 fail-closed：即使绕过清单校验也不出安装根。"""
    target, out, manifest = make_install_and_pack(tmp_path)
    _write(tmp_path / "victim.txt", b"outside")
    escaped = dict(manifest)
    escaped["deletions"] = list(manifest["deletions"]) + ["../victim.txt"]
    with pytest.raises(updater_core.UpdateError, match="非法路径"):
        updater_core.delete_removed(target, escaped)
    assert (tmp_path / "victim.txt").read_bytes() == b"outside"


# --------------------------------- medium：中途打断的 created 预记账 --

def test_created_files_recorded_before_write_and_rolled_back(tmp_path):
    """解压中途取消：新增文件开写前已进 BACKUP_MANIFEST，回滚可清掉。"""
    import io as _io
    target = tmp_path / "install"
    _write_build_manifest(target, "1.2.0")
    _write(target / "AUTOlive.exe", b"exe")
    record = {"overwritten": [], "deleted": [], "created": []}
    bd = target / "update_backup_00000000_000000"
    bd.mkdir(parents=True)
    (bd / "BACKUP_MANIFEST.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a_new.txt", b"A" * 10)
        z.writestr("b_new.txt", b"B" * 10)
    zf = zipfile.ZipFile(buf)
    manifest = {"files": {"a_new.txt": {"sha256": _sha(b"A" * 10), "bytes": 10},
                          "b_new.txt": {"sha256": _sha(b"B" * 10), "bytes": 10}},
                "deletions": [], "total_bytes": 20}
    cancel = threading.Event()

    def prog(files, total, b, bt):
        if record["created"]:
            cancel.set()   # 首个新增文件写完即取消

    with pytest.raises(updater_core.UpdateError, match="取消"):
        updater_core.apply_files(zf, target, manifest, on_progress=prog,
                                 cancel=cancel, record=record, backup_dir=bd)
    bm = json.loads((bd / "BACKUP_MANIFEST.json").read_text(encoding="utf-8"))
    assert bm["created"] == ["a_new.txt"], "首个新增文件必须在开写前落账"
    assert (target / "a_new.txt").exists(), "已写入的新文件在取消前留存"
    assert not (target / "b_new.txt").exists(), "取消后的文件不得落盘"
    updater_core.rollback(target)
    assert not (target / "a_new.txt").exists(), "created 必须被回滚删除"


# --------------------------------- medium：半成品更新的修复模式 --

def test_apply_repairs_interrupted_partial_update(tmp_path):
    """版本已换代但文件不完整（被打断的半成品）→ 修复模式重应用，而非拒绝。"""
    target, out, _ = make_install_and_pack(tmp_path)
    assert updater_core.apply(out, target, allow_running=True)["ok"]
    # 模拟中途被打断：版本换代了，但一个新文件内容残缺
    _write(target / "frontend" / "new_util.py", b"# PARTIAL WRITE")
    result = updater_core.apply(out, target, allow_running=True)
    assert result["ok"], "半成品必须可修复重应用"
    assert (target / "frontend" / "new_util.py").read_bytes() == b"# new file"


def test_apply_idempotent_when_fully_applied(tmp_path):
    """完整应用过 → 幂等拒绝（不得重复落盘）。"""
    target, out, _ = make_install_and_pack(tmp_path)
    updater_core.apply(out, target, allow_running=True)
    with pytest.raises(updater_core.UpdateError, match="无需重复应用"):
        updater_core.apply(out, target, allow_running=True)


# --------------------------------- medium：布局变更（文件↔目录） --

def _layout_tree(tmp_path, old_is_file, new_is_file):
    target = tmp_path / "install"
    src_tree = tmp_path / "t_new"
    _write(target / "AUTOlive.exe", b"exe")
    _write(src_tree / "AUTOlive.exe", b"exe")
    if old_is_file:
        _write(target / "pkg", b"old-file-blob")
        _write_build_manifest(target, "1.2.0", file_sha256={"pkg": _sha(b"old-file-blob")})
    else:
        _write(target / "pkg" / "a.txt", b"aaa")
        _write(target / "pkg" / "b.txt", b"bbb")
        _write_build_manifest(target, "1.2.0", file_sha256={
            "pkg/a.txt": _sha(b"aaa"), "pkg/b.txt": _sha(b"bbb")})
    if new_is_file:
        _write(src_tree / "pkg", b"new-file-blob")
        _write_build_manifest(src_tree, "1.2.1", commit="cafe02",
                              file_sha256={"pkg": _sha(b"new-file-blob")})
    else:
        _write(src_tree / "pkg" / "module.py", b"# mod")
        _write_build_manifest(src_tree, "1.2.1", commit="cafe02",
                              file_sha256={"pkg/module.py": _sha(b"# mod")})
    out = tmp_path / "pack"
    _, manifest = build_update_pack.build_pack(target, src_tree, out)
    return target, out, manifest


def test_layout_change_file_becomes_dir(tmp_path):
    target, out, _ = _layout_tree(tmp_path, old_is_file=True, new_is_file=False)
    assert updater_core.apply(out, target, allow_running=True)["ok"]
    assert (target / "pkg" / "module.py").read_bytes() == b"# mod"
    assert not (target / "pkg").is_file()
    # 幂等：二次运行必须幂等拒绝（删除路径以目录形态存在不是残留）
    with pytest.raises(updater_core.UpdateError, match="无需重复应用"):
        updater_core.apply(out, target, allow_running=True)
    backups = sorted(target.glob("update_backup_*"))
    updater_core.rollback(target)   # 回滚还原旧文件形态
    assert (target / "pkg").read_bytes() == b"old-file-blob"
    assert not (target / "pkg" / "module.py").exists()
    assert backups, "备份目录必须留存"


def test_layout_change_dir_becomes_file(tmp_path):
    target, out, _ = _layout_tree(tmp_path, old_is_file=False, new_is_file=True)
    assert updater_core.apply(out, target, allow_running=True)["ok"]
    assert (target / "pkg").read_bytes() == b"new-file-blob"
    updater_core.rollback(target)
    assert (target / "pkg" / "a.txt").read_bytes() == b"aaa"
    assert (target / "pkg" / "b.txt").read_bytes() == b"bbb"


def test_layout_change_refuses_unlisted_strays(tmp_path):
    """目录→文件变更时，目录内存在删除清单外的文件 → fail-closed 拒绝。"""
    target, out, _ = _layout_tree(tmp_path, old_is_file=False, new_is_file=True)
    _write(target / "pkg" / "user_unlisted.txt", b"keep me")
    with pytest.raises(updater_core.UpdateError, match="布局变更"):
        updater_core.apply(out, target, allow_running=True)
    assert (target / "pkg" / "user_unlisted.txt").read_bytes() == b"keep me"
    assert (target / "pkg" / "a.txt").read_bytes() == b"aaa"


# --------------------------------- medium：空间预检计入备份占用 --

def test_check_space_includes_backup_of_existing_files(tmp_path):
    target = tmp_path / "install"
    _write_build_manifest(target, "1.2.0")
    big = b"x" * (300 * 10**6)
    _write(target / "big.bin", big)
    manifest = {"total_bytes": 100,
                "files": {"new.txt": {"sha256": _sha(b"n"), "bytes": 100}},
                "deletions": ["big.bin"]}
    ok, need, _free = updater_core.check_space(target, manifest)
    assert need >= int((100 + len(big)) * 1.10), "预检必须计入被删大文件的备份占用"


# --------------------------------- medium：备份半途失败清残留 --

def test_backup_failure_cleans_partial_backup_dir(tmp_path):
    target, out, manifest = make_install_and_pack(tmp_path)
    manifest = updater_core.load_manifest(updater_core.find_pack(out))
    real_copy2 = updater_core.shutil.copy2
    state = {"n": 0}

    def flaky(src, dst, **kw):
        state["n"] += 1
        if state["n"] >= 2:
            raise OSError("模拟磁盘满")
        return real_copy2(src, dst, **kw)

    with unittest.mock.patch.object(updater_core.shutil, "copy2", flaky):
        with pytest.raises(OSError, match="磁盘满"):
            updater_core.backup_changed(target, manifest)
    assert not list(target.glob("update_backup_*")), "半途备份目录必须被清理"

def test_layout_parent_file_outside_deletions_refused(tmp_path):
    """清移父路径文件前必须核对删除清单——账目外文件 fail-closed 且不被动。"""
    target, out, manifest = make_install_and_pack(tmp_path)
    # 构造：包内有 newdir/x.txt，但目标树的 newdir 是清单外文件
    mpath = out / "UPDATE_MANIFEST.json"
    import zipfile as _zf
    zpath = out / "AUTOlive-1.2.1-update.zip"
    with _zf.ZipFile(zpath, "a") as zf:
        zf.writestr("newdir/x.txt", b"new module")
    bad = dict(manifest)
    bad["files"] = {k: dict(v) for k, v in manifest["files"].items()}
    bad["files"]["newdir/x.txt"] = {"sha256": _sha(b"new module"), "bytes": 10}
    bad["zip_bytes"] = zpath.stat().st_size
    bad["zip_sha256"] = _sha(zpath.read_bytes())
    mpath.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    _write(target / "newdir", b"user-precious")
    with pytest.raises(updater_core.UpdateError, match="删除清单之外"):
        updater_core.apply(out, target, allow_running=True)
    assert (target / "newdir").read_bytes() == b"user-precious", "清单外文件不得被清移"


def test_layout_parent_file_in_deletions_still_applies(tmp_path):
    """合法布局变更（父路径文件在删除清单里、已备份）不受新校验影响。"""
    target, out, _ = _layout_tree(tmp_path, old_is_file=True, new_is_file=False)
    assert updater_core.apply(out, target, allow_running=True)["ok"]
    assert (target / "pkg" / "module.py").read_bytes() == b"# mod"


def test_apply_repairs_interruption_during_deletions(tmp_path):
    """打断窗口：包文件全落盘（版本已换代）但删除清单没跑完 → 修复模式补删。"""
    target, out, _ = make_install_and_pack(tmp_path)
    assert updater_core.apply(out, target, allow_running=True)["ok"]
    # 模拟：删除循环被打断——被删文件以旧内容残留
    _write(target / "stale" / "removed.dll", b"old-only")
    result = updater_core.apply(out, target, allow_running=True)
    assert result["ok"], "删除残留必须进修复模式补跑删除清单"
    assert not (target / "stale" / "removed.dll").exists()
