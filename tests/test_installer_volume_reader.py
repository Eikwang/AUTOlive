# -*- coding: UTF-8 -*-
"""安装器核心守卫（发行线第二批 4b，2026-12-23）。

覆盖面（AUTO-8 批次计划验收口径的守卫层）：
- 跨卷 seek reader 纯逻辑：roundtrip（逐字节）/随机 seek/zipfile 解包 roundtrip
- 逐卷校验三负向用例：卷损坏 / 卷缺失 / 卷序错 → 精确指明卷名（先证后修：
  本文件先写（红），installer_core.VolumeSpanReader/verify_volumes 落地后转绿）
- 顶层组件剥离、路径逃逸拒绝、磁盘余量预检、CRC32 二道校验、端到端 install
"""
import hashlib
import importlib.util
import io
import json
import math
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "Scripts"
sys.path.insert(0, str(SCRIPTS))

_spec = importlib.util.spec_from_file_location(
    "installer_core", SCRIPTS / "installer" / "installer_core.py")
installer_core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(installer_core)

TOP = "AUTOlive-9.9.9-portable"
VOL_SIZE = 256 * 1024  # 256KB 小卷——迫使单文件跨卷、多卷边界被密集踩到


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_payload(tmp_path: Path, files: dict, vol_size: int = VOL_SIZE,
                 version: str = "9.9.9") -> tuple[Path, dict]:
    """构建 STORE zip → 按 vol_size 切分卷 → 写 volumes manifest → 删原 zip。"""
    zpath = tmp_path / f"{TOP}.zip"
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        for name, data in files.items():
            zf.writestr(f"{TOP}/{name}", data)
    data = blob.getvalue()
    n = math.ceil(len(data) / vol_size)
    entries = []
    for i in range(n):
        chunk = data[i * vol_size:(i + 1) * vol_size]
        vname = f"{TOP}.zip.part{i + 1:02d}"
        (tmp_path / vname).write_bytes(chunk)
        entries.append({"volume": vname, "bytes": len(chunk), "sha256": _sha(chunk)})
    manifest = {"zip": zpath.name, "zip_bytes": len(data), "zip_sha256": _sha(data),
                "volumes": entries, "version": version, "built_at": "test"}
    (tmp_path / f"{TOP}.volumes.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return tmp_path, manifest


def sample_files() -> dict:
    """覆盖：小文本/空文件/跨卷大文件/嵌套目录/中文名。"""
    big1 = bytes(range(256)) * 2000          # 512KB > VOL_SIZE → 单条目跨卷
    big2 = b"\x00" * (VOL_SIZE * 3 + 137)    # 3.5 卷大小，尾部越界
    return {
        "AUTOlive.exe": b"MZ" + b"\x90" * 1023,
        "BUILD_MANIFEST.json": b'{"version": "9.9.9"}',
        "config/base.json": b'{"a": 1}',
        "runtime312/deep/pkg/_mod.py": b"x = 1\n" * 500,
        "models/big1.bin": big1,
        "models/big2.bin": big2,
        "frontend/ui/横幅.png": b"PNG" + b"\x01" * 777,
        "empty_dir_placeholder.txt": b"",
    }


# ------------------------------------------------------------- reader 基元 --

def test_reader_roundtrip_bytes(tmp_path):
    d, m = make_payload(tmp_path, sample_files())
    paths = installer_core.volume_paths(d, m)
    sizes = [v["bytes"] for v in m["volumes"]]
    r = installer_core.VolumeSpanReader(paths, sizes)
    assert r.size == m["zip_bytes"]
    got = bytearray()
    while True:
        chunk = r.read(64 * 1024)
        if not chunk:
            break
        got += chunk
    assert bytes(got) == blob_bytes(d, m)
    r.close()


def blob_bytes(d: Path, m: dict) -> bytes:
    return b"".join((d / v["volume"]).read_bytes() for v in m["volumes"])


def test_reader_seek_random_offsets(tmp_path):
    import random
    random.seed(42)
    d, m = make_payload(tmp_path, sample_files())
    blob = blob_bytes(d, m)
    r = installer_core.VolumeSpanReader(installer_core.volume_paths(d, m),
                                        [v["bytes"] for v in m["volumes"]])
    for _ in range(200):
        off = random.randrange(len(blob))
        n = random.choice([1, 17, 4096, 100000])
        r.seek(off)
        got = r.read(n)
        assert got == blob[off:off + n], f"offset={off} n={n}"
    # 尾部与越界语义
    r.seek(len(blob))
    assert r.read(10) == b""
    r.seek(0)
    assert r.tell() == 0
    r.close()


def test_reader_via_buffered_zipfile_roundtrip(tmp_path):
    d, m = make_payload(tmp_path, sample_files())
    zf, reader, top = installer_core.open_payload(d, m)
    assert top == TOP
    files = {}
    for info in zf.infolist():
        rel = info.filename.split("/", 1)[1]
        files[rel] = zf.read(info)
    for name, data in sample_files().items():
        assert files[name] == data, name
    zf.close()
    reader.close()


# ------------------------------------------------------------ 逐卷校验负向 --

def test_verify_all_ok(tmp_path):
    d, m = make_payload(tmp_path, sample_files())
    assert installer_core.verify_volumes(d, m) == []


def test_corrupt_volume_is_named(tmp_path):
    d, m = make_payload(tmp_path, sample_files())
    victim = 3
    p = d / m["volumes"][victim]["volume"]
    raw = bytearray(p.read_bytes())
    raw[len(raw) // 2] ^= 0xFF
    p.write_bytes(bytes(raw))
    bad = installer_core.verify_volumes(d, m)
    assert bad == [m["volumes"][victim]["volume"]]


def test_missing_volume_is_named(tmp_path):
    d, m = make_payload(tmp_path, sample_files())
    victim = m["volumes"][2]["volume"]
    (d / victim).unlink()
    assert installer_core.verify_volumes(d, m) == [victim]


def test_wrong_order_is_named(tmp_path):
    """卷序错（part01/part02 内容对调）→ 两卷同时报损坏（不静默装坏包）。"""
    d, m = make_payload(tmp_path, sample_files())
    a, b = (d / m["volumes"][0]["volume"]), (d / m["volumes"][1]["volume"])
    ca, cb = a.read_bytes(), b.read_bytes()
    a.write_bytes(cb)
    b.write_bytes(ca)
    bad = installer_core.verify_volumes(d, m)
    assert set(bad) == {m["volumes"][0]["volume"], m["volumes"][1]["volume"]}


def test_crc_second_gate_catches_inner_corruption(tmp_path):
    """最坏情形：卷 SHA 校验被重签绕过 → 解包期 zipfile 逐文件 CRC32 二道校验必须拦住。"""
    d, m = make_payload(tmp_path, sample_files())
    p = d / m["volumes"][0]["volume"]
    raw = bytearray(p.read_bytes())
    raw[len(raw) // 2] ^= 0x01
    p.write_bytes(bytes(raw))
    m["volumes"][0]["sha256"] = _sha(bytes(raw))  # 模拟"清单被同步伪造"
    assert installer_core.verify_volumes(d, m) == []  # 一道校验已被绕过
    zf, reader, top = installer_core.open_payload(d, m)
    with pytest.raises(Exception):  # BadZipFile（头/CRC 校验失败，zipfile 异常族）
        for info in zf.infolist():
            zf.read(info)
    zf.close()
    reader.close()


# -------------------------------------------------------------- 解包语义 --

def test_extract_strips_top_and_roundtrips(tmp_path):
    d, m = make_payload(tmp_path, sample_files())
    target = tmp_path / "install"
    zf, reader, top = installer_core.open_payload(d, m)
    files, total = installer_core.extract_payload(zf, top, target)
    zf.close()
    reader.close()
    assert files == len(sample_files())
    assert total == sum(len(data) for data in sample_files().values())
    for name, data in sample_files().items():
        assert (target / name).read_bytes() == data, name
    assert (target / "AUTOlive.exe").is_file()
    # 顶层组件不得残留在安装根
    assert not (target / TOP).exists()


def test_extract_rejects_escape_entry(tmp_path):
    d, m = make_payload(tmp_path, {"ok.txt": b"x"})
    blob = blob_bytes(d, m)
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(f"{TOP}/ok.txt", b"x")
        zf.writestr(f"{TOP}/../evil.txt", b"bad")
    # 用原始 blob 前 1/2 + evil 拼一个 2 卷假包（只测 extract 的路径安全，不测校验）
    (d / f"{TOP}.zip.part01").write_bytes(evil.getvalue())
    m["volumes"] = [{"volume": f"{TOP}.zip.part01",
                     "bytes": len(evil.getvalue()), "sha256": _sha(evil.getvalue())}]
    zf, reader, top = installer_core.open_payload(d, m)
    with pytest.raises(installer_core.InstallError, match="非法路径"):
        installer_core.extract_payload(zf, top, tmp_path / "t2")
    zf.close()
    reader.close()
    assert not (tmp_path / "evil.txt").exists()


def test_extract_rejects_windows_drive_escape_entry(tmp_path):
    """盘符形态段（如 `C:..`）经 Windows join 可逃出安装根——必须拒绝。"""
    d, m = make_payload(tmp_path, {"ok.txt": b"x"})
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(f"{TOP}/C:../evil.txt", b"bad")
    (d / f"{TOP}.zip.part01").write_bytes(evil.getvalue())
    m["volumes"] = [{"volume": f"{TOP}.zip.part01",
                     "bytes": len(evil.getvalue()), "sha256": _sha(evil.getvalue())}]
    zf, reader, top = installer_core.open_payload(d, m)
    with pytest.raises(installer_core.InstallError, match="非法路径"):
        installer_core.extract_payload(zf, top, tmp_path / "t3")
    zf.close()
    reader.close()
    assert not (tmp_path / "evil.txt").exists()


def test_safe_target_rejects_dotdot_and_drive(tmp_path):
    for rel in ("..", "a/../b", "C:", "C:..", "C:/x", "//srv/share/f", "a/.."):
        with pytest.raises(installer_core.InstallError, match="非法路径"):
            installer_core._safe_target(tmp_path, rel)
    assert installer_core._safe_target(tmp_path, "a/b.txt") == tmp_path / "a" / "b.txt"


# -------------------------------------------------------------- 空间/清单 --

def test_check_space_insufficient(tmp_path):
    d, m = make_payload(tmp_path, {"a.txt": b"x"})
    m["zip_bytes"] = 10**15  # 1PB
    ok, need, free = installer_core.check_space(tmp_path, m)
    assert not ok and need == int(10**15 * 1.10) and free > 0


def test_check_space_nonexistent_target(tmp_path):
    d, m = make_payload(tmp_path, {"a.txt": b"x"})
    ok, need, free = installer_core.check_space(tmp_path / "no" / "such", m)
    assert ok and free > 0


def test_find_manifest_errors(tmp_path):
    with pytest.raises(installer_core.InstallError, match="未找到分卷清单"):
        installer_core.find_manifest(tmp_path)
    d, m = make_payload(tmp_path, {"a.txt": b"x"})
    # 正常目录：唯一清单 → 命中
    only = tmp_path / "clean"
    only.mkdir()
    make_payload(only, {"a.txt": b"x"})
    assert installer_core.find_manifest(only) == only / f"{TOP}.volumes.json"
    # 两份清单共存 → 拒绝（避免装错卷组）
    (tmp_path / "AUTOlive-8.8.8-portable.volumes.json").write_text("{}", encoding="utf-8")
    with pytest.raises(installer_core.InstallError, match="多份分卷清单"):
        installer_core.find_manifest(tmp_path)


def test_load_manifest_fail_closed(tmp_path):
    bad = tmp_path / "x.volumes.json"
    bad.write_text('{"zip": "z.zip"}', encoding="utf-8")  # 缺 zip_bytes/volumes
    with pytest.raises(installer_core.InstallError, match="缺少字段"):
        installer_core.load_manifest(bad)
    bad.write_text("not json", encoding="utf-8")
    with pytest.raises(installer_core.InstallError, match="读取失败"):
        installer_core.load_manifest(bad)


# -------------------------------------------------------------- 端到端 --

def test_install_end_to_end(tmp_path):
    d, m = make_payload(tmp_path, sample_files())
    target = tmp_path / "installed"
    result = installer_core.install(d, target, do_shortcuts=False)
    assert result["ok"] is True
    assert result["version"] == "9.9.9"
    assert (target / "AUTOlive.exe").is_file()
    for name, data in sample_files().items():
        assert (target / name).read_bytes() == data, name
    # 幂等重跑（覆盖语义）
    result2 = installer_core.install(d, target, do_shortcuts=False)
    assert result2["ok"] is True
    assert (target / "config/base.json").read_bytes() == b'{"a": 1}'


def test_install_rejects_bad_volumes_with_names(tmp_path):
    d, m = make_payload(tmp_path, sample_files())
    victim = m["volumes"][1]["volume"]
    (d / victim).unlink()
    with pytest.raises(installer_core.InstallError, match=victim):
        installer_core.install(d, tmp_path / "out", do_shortcuts=False)


def test_cancel_stops_install(tmp_path):
    d, m = make_payload(tmp_path, sample_files())
    cancel = __import__("threading").Event()
    cancel.set()
    with pytest.raises(installer_core.InstallError, match="取消"):
        installer_core.install(d, tmp_path / "out", cancel=cancel, do_shortcuts=False)
