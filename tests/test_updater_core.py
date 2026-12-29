# -*- coding: UTF-8 -*-
"""增量更新应用器核心守卫（发行线第二批 4d，2026-12-23）。

覆盖面（AUTO-23 门槛根修先红后绿 + 全链正路）：
- 版本门槛（2026-12-29 用户裁决「任意旧版可更新」）：当前 < 目标一律放行
  （含 from_versions 名单外的更老版次；数值比较，1.2.10/1.2.2 类陷阱）；
  已是 to_version 幂等拒绝；高于 to_version 拒绝降级并明示；缺
  BUILD_MANIFEST 的 1.0 前老装机拒绝指引全量重装；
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

def _gate_manifest(to_version="1.3.0", from_versions=("1.2.1",)) -> dict:
    """门槛矩阵用清单（from_versions 名单与放行无关——展示/追溯口径）。"""
    return {"format": "autolive-update-manifest/1", "kind": "update",
            "from_versions": list(from_versions), "to_version": to_version,
            "zip": "x.zip", "zip_bytes": 1, "zip_sha256": "0" * 64,
            "volumes": None, "files": {}, "deletions": [],
            "file_count": 0, "total_bytes": 0, "deleted_count": 0}


@pytest.mark.parametrize("installed,to_version", [
    # （当前安装版本, 更新包目标）——低于目标一律放行（任意旧版可更新）
    ("1.0.0", "1.3.0"), ("1.2.1", "1.3.0"), ("1.2.2", "1.3.0"),
    ("1.2.10", "1.3.0"),           # 数值 > "1.2.2"：字符串比较陷阱的对例
    ("1.2.2", "1.2.10"),           # 同上反向：字符串序会误判 1.2.10 < 1.2.2
    ("1.2.0", "1.2.1"),            # 既有正路（from_versions 命中）
])
def test_check_target_accepts_any_older_version(tmp_path, installed, to_version):
    target, _, _ = make_install_and_pack(tmp_path)
    _write_build_manifest(target, installed)
    m = _gate_manifest(to_version, from_versions=("1.2.1",))
    assert updater_core.check_target(target, m) == installed


def test_version_tuple_numeric_order():
    """元组数值比较：1.2.10 > 1.2.2（字符串序相反）；缺段/非数字段容错。"""
    vt, vc = updater_core.version_tuple, updater_core.version_cmp
    assert vt("1.2.10") > vt("1.2.2")
    assert vt("1.2.2") < vt("1.2.10")
    assert vt("1.2.2") < vt("1.3.0")
    assert vt("1.0.0") < vt("1.2.1")
    assert vt("2.0.0") > vt("1.9.10")
    assert vc("1.2", "1.2.0") == 0   # 短元组补零对齐（'1.2' 与 '1.2.0' 等价）
    assert vc("1.2.1-beta", "1.2.1") == 0   # 非数字段记 0，不炸
    assert vc("1.2.2", "1.2.10") == -1 and vc("1.2.10", "1.2.2") == 1


def test_check_target_already_latest(tmp_path):
    target, _, _ = make_install_and_pack(tmp_path)
    _write_build_manifest(target, "1.2.1")
    with pytest.raises(updater_core.UpdateError, match="无需重复应用"):
        updater_core.check_target(target, _gate_manifest("1.2.1"))


@pytest.mark.parametrize("installed,to_version", [
    ("2.0.0", "1.3.0"), ("1.2.10", "1.2.2"),
])
def test_check_target_refuses_downgrade(tmp_path, installed, to_version):
    target, _, _ = make_install_and_pack(tmp_path)
    _write_build_manifest(target, installed)
    with pytest.raises(updater_core.UpdateError, match="降级"):
        updater_core.check_target(target, _gate_manifest(to_version))


def test_check_target_refuses_missing_manifest(tmp_path):
    target, _, _ = make_install_and_pack(tmp_path)
    (target / "BUILD_MANIFEST.json").unlink()
    with pytest.raises(updater_core.UpdateError, match="全量"):
        updater_core.check_target(target, _gate_manifest("1.2.1"))


def test_apply_older_install_skipping_versions_end_to_end(tmp_path):
    """跨版次直跳（用户真机口径）：装 1.2.2 + from_versions=[1.2.1] 的
    1.2.1→1.3.0 包 → 放行、全链应用、版本换代到 1.3.0。"""
    target, out, _ = make_install_and_pack(tmp_path, from_version="1.2.1",
                                           to_version="1.3.0")
    bm = json.loads((target / "BUILD_MANIFEST.json").read_text(
        encoding="utf-8"))
    bm["version"] = "1.2.2"
    (target / "BUILD_MANIFEST.json").write_text(
        json.dumps(bm, ensure_ascii=False), encoding="utf-8")
    result = updater_core.apply(out, target, allow_running=True)
    assert result["ok"] and result["from_version"] == "1.2.2"
    assert result["to_version"] == "1.3.0"
    assert json.loads((target / "BUILD_MANIFEST.json").read_text(
        encoding="utf-8"))["version"] == "1.3.0"


def test_apply_refuses_downgrade(tmp_path):
    target, out, _ = make_install_and_pack(tmp_path)
    _write_build_manifest(target, "2.0.0")
    with pytest.raises(updater_core.UpdateError, match="降级"):
        updater_core.apply(out, target, allow_running=True)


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
