# -*- coding: UTF-8 -*-
"""增量更新应用器核心守卫（发行线第二批 4d，2026-12-23）。

覆盖面（队长实施口径第 5 条的三类负向用例先红后绿 + 全链正路）：
- 版本不匹配拒绝（target version ∉ from_versions / 缺 BUILD_MANIFEST /
  已是 to_version 的幂等拒绝）；
- 在服拒绝（端口探活，与 webui _resolve_webui_port 同口径）；
- 应用成功全链：覆盖/新增/删除三态 + BUILD_MANIFEST 版本换代 + 备份留存；
- 哈希校验失败 → 自动回滚到更新前状态；
- 更新包损坏（zip SHA 不匹配）拒绝且未动目标；
- 路径逃逸条目拒绝（与安装器共用 _safe_target）；
- 切片形态（vol_size 超限切分）应用全链。
"""
import hashlib
import importlib.util
import json
import socket
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "Scripts"
sys.path.insert(0, str(SCRIPTS))

_spec = importlib.util.spec_from_file_location(
    "updater_core", SCRIPTS / "updater" / "updater_core.py")
updater_core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(updater_core)

_spec2 = importlib.util.spec_from_file_location(
    "build_update_pack", SCRIPTS / "build_update_pack.py")
build_update_pack = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(build_update_pack)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(p: Path, data: bytes):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def _write_build_manifest(tree: Path, version: str, commit: str = "c0ffee",
                          file_sha256: dict | None = None):
    _write(tree / "BUILD_MANIFEST.json", json.dumps({
        "version": version, "source_commit": commit,
        "file_sha256": file_sha256 or {},
    }, ensure_ascii=False).encode())


def make_install_and_pack(tmp_path: Path, from_version="1.2.0",
                          to_version="1.2.1"):
    """装好的 <from> 安装树 + <to> 更新包（改 1 / 新增 2 / 删 1）。"""
    src_tree = tmp_path / "t_new"
    target = tmp_path / "install"
    _write_build_manifest(target, from_version, file_sha256={
        "AUTOlive.exe": _sha(b"exe-v120"),
        "frontend/main.py": _sha(b"print('v120')"),
        "config.example.json": _sha(b'{"webui": {"port": 8086}}'),
        "stale/removed.dll": _sha(b"old-only"),
    })
    _write_build_manifest(src_tree, to_version, commit="cafe01", file_sha256={
        "AUTOlive.exe": _sha(b"exe-v121"),
        "frontend/main.py": _sha(b"print('v121')"),
        "frontend/new_util.py": _sha(b"# new file"),
        "config.example.json": _sha(b'{"webui": {"port": 8086}}'),
        "stale/placeholder": _sha(b"keep"),
    })
    for base, exe in ((target, b"exe-v120"), (src_tree, b"exe-v121")):
        _write(base / "AUTOlive.exe", exe)
        _write(base / "config.example.json", b'{"webui": {"port": 8086}}')
    _write(target / "frontend" / "main.py", b"print('v120')")
    _write(target / "stale" / "removed.dll", b"old-only")
    _write(src_tree / "frontend" / "main.py", b"print('v121')")
    _write(src_tree / "frontend" / "new_util.py", b"# new file")
    _write(src_tree / "stale" / "placeholder", b"keep")
    out = tmp_path / "pack"
    _, manifest = build_update_pack.build_pack(target, src_tree, out)
    return target, out, manifest


# ------------------------------------------------------------- 版本校验 --

def test_check_target_accepts_matching_version(tmp_path):
    target, _, manifest = make_install_and_pack(tmp_path)
    assert updater_core.check_target(target, manifest) == "1.2.0"


def test_check_target_refuses_version_mismatch(tmp_path):
    target, _, manifest = make_install_and_pack(tmp_path)
    _write_build_manifest(target, "1.1.0")
    with pytest.raises(updater_core.UpdateError, match="适用于"):
        updater_core.check_target(target, manifest)


def test_check_target_refuses_missing_manifest(tmp_path):
    target, _, manifest = make_install_and_pack(tmp_path)
    (target / "BUILD_MANIFEST.json").unlink()
    with pytest.raises(updater_core.UpdateError, match="全量"):
        updater_core.check_target(target, manifest)


def test_check_target_refuses_already_updated(tmp_path):
    target, _, manifest = make_install_and_pack(tmp_path)
    _write_build_manifest(target, "1.2.1")
    with pytest.raises(updater_core.UpdateError, match="无需重复应用"):
        updater_core.check_target(target, manifest)


# ------------------------------------------------------------- 停服探测 --

def test_server_running_detects_open_port(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text('{"webui": {"port": 8086}}', encoding="utf-8")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        reason = updater_core.server_running(cfg, port=port, probe_process=False)
        assert reason and "端口" in reason
    assert updater_core.server_running(cfg, port=port, probe_process=False) is None


def test_apply_refuses_when_server_running(tmp_path):
    target, out, _ = make_install_and_pack(tmp_path)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        _write(target / "config.json",
               json.dumps({"webui": {"port": port}}).encode())
        with pytest.raises(updater_core.UpdateError, match="运行"):
            updater_core.apply(out, target, allow_running=False)
    # 未应用：目标保持原版本，且无备份目录残留
    assert json.loads((target / "BUILD_MANIFEST.json").read_text(
        encoding="utf-8"))["version"] == "1.2.0"
    assert not list(target.glob("update_backup_*"))


# ------------------------------------------------------------- 应用全链 --

def test_apply_end_to_end(tmp_path):
    target, out, _ = make_install_and_pack(tmp_path)
    result = updater_core.apply(out, target, allow_running=True)
    assert result["ok"] and result["from_version"] == "1.2.0"
    assert result["to_version"] == "1.2.1"
    assert (target / "AUTOlive.exe").read_bytes() == b"exe-v121"
    assert (target / "frontend" / "main.py").read_bytes() == b"print('v121')"
    assert (target / "frontend" / "new_util.py").read_bytes() == b"# new file"
    assert not (target / "stale" / "removed.dll").exists()
    assert (target / "stale" / "placeholder").read_bytes() == b"keep"
    bm = json.loads((target / "BUILD_MANIFEST.json").read_text(encoding="utf-8"))
    assert bm["version"] == "1.2.1"
    assert bm["file_sha256"]["frontend/main.py"] == _sha(b"print('v121')")
    assert "stale/removed.dll" not in bm["file_sha256"]
    backups = sorted(target.glob("update_backup_*"))
    assert backups, "备份目录必须留存"
    assert (backups[-1] / "frontend" / "main.py").read_bytes() == b"print('v120')"
    assert (backups[-1] / "stale" / "removed.dll").read_bytes() == b"old-only"


def test_apply_refuses_corrupt_pack(tmp_path):
    target, out, _ = make_install_and_pack(tmp_path)
    zpath = out / "AUTOlive-1.2.1-update.zip"
    data = bytearray(zpath.read_bytes())
    data[len(data) // 2] ^= 0xFF
    zpath.write_bytes(bytes(data))
    with pytest.raises(updater_core.UpdateError, match="损坏或缺失"):
        updater_core.apply(out, target, allow_running=True)
    assert json.loads((target / "BUILD_MANIFEST.json").read_text(
        encoding="utf-8"))["version"] == "1.2.0"
    assert (target / "AUTOlive.exe").read_bytes() == b"exe-v120"


def test_apply_rolls_back_on_hash_failure(tmp_path):
    target, out, manifest = make_install_and_pack(tmp_path)
    mpath = out / "UPDATE_MANIFEST.json"
    bad = dict(manifest)
    bad["files"] = {k: dict(v) for k, v in manifest["files"].items()}
    bad["files"]["AUTOlive.exe"]["sha256"] = "0" * 64
    mpath.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(updater_core.UpdateError, match="校验失败"):
        updater_core.apply(out, target, allow_running=True)
    assert (target / "AUTOlive.exe").read_bytes() == b"exe-v120"
    assert (target / "frontend" / "main.py").read_bytes() == b"print('v120')"
    assert not (target / "frontend" / "new_util.py").exists(), "新增文件应被回滚删除"
    assert (target / "stale" / "removed.dll").read_bytes() == b"old-only"
    assert json.loads((target / "BUILD_MANIFEST.json").read_text(
        encoding="utf-8"))["version"] == "1.2.0"


def test_apply_rejects_escape_entry(tmp_path):
    """与安装器共用的 _safe_target 拒绝逃逸条目（Windows 盘符形态段）。"""
    import zipfile
    target, out, manifest = make_install_and_pack(tmp_path)
    zpath = out / "AUTOlive-1.2.1-update.zip"
    with zipfile.ZipFile(zpath, "a") as zf:
        zf.writestr("C:../evil.txt", b"bad")
    bad = dict(manifest)
    bad["files"] = {k: dict(v) for k, v in manifest["files"].items()}
    bad["files"]["C:../evil.txt"] = {"sha256": _sha(b"bad"), "bytes": 3}
    bad["zip_bytes"] = zpath.stat().st_size
    bad["zip_sha256"] = _sha(zpath.read_bytes())
    (out / "UPDATE_MANIFEST.json").write_text(
        json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(updater_core.UpdateError, match="非法路径"):
        updater_core.apply(out, target, allow_running=True)
    assert not (tmp_path / "evil.txt").exists()
    assert json.loads((target / "BUILD_MANIFEST.json").read_text(
        encoding="utf-8"))["version"] == "1.2.0"


def test_verify_pack_reports_missing_zip(tmp_path):
    target, out, manifest = make_install_and_pack(tmp_path)
    (out / "AUTOlive-1.2.1-update.zip").unlink()
    assert updater_core.verify_pack(out, manifest) == ["AUTOlive-1.2.1-update.zip"]


def test_apply_from_sliced_volumes(tmp_path):
    """切片形态更新包：逐卷校验 + VolumeSpanReader 应用全链。"""
    target, _, _ = make_install_and_pack(tmp_path)
    out2 = tmp_path / "pack_vols"
    _, manifest = build_update_pack.build_pack(target, tmp_path / "t_new", out2,
                                               vol_size=32)
    assert manifest["volumes"]
    result = updater_core.apply(out2, target, allow_running=True)
    assert result["to_version"] == "1.2.1"
    assert (target / "frontend" / "main.py").read_bytes() == b"print('v121')"
