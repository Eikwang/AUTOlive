# -*- coding: utf-8 -*-
"""单文件自包含更新器守卫（PR #28）。

锁定面：updater_core 跨包导入三级回退（冻结形态根因）/import 期诊断守卫/
载荷嵌入构建参数与核验/分卷拒绝/冻结解包目录自动发现首位/单文件形态标注/
自包含应用链（内嵌清单经应用器真校验）。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))

UPDATER_SRC = REPO / "Scripts" / "updater" / "updater.py"
UPDATER_CORE_SRC = REPO / "Scripts" / "updater" / "updater_core.py"
BU_SRC = REPO / "Scripts" / "build_updater.py"


@pytest.fixture(scope="module")
def bu():
    import build_updater as m
    return m


@pytest.fixture(scope="module")
def um():
    import importlib.util
    # 源码运行时脚本目录自动入 sys.path；importlib 加载需手动补
    #（updater.py 以「脚本目录平级」语义导入 updater_core）。
    sys.path.insert(0, str(UPDATER_SRC.parent))
    try:
        spec = importlib.util.spec_from_file_location("updater_flow", UPDATER_SRC)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        yield mod
    finally:
        sys.path.remove(str(UPDATER_SRC.parent))


# ------------------------------------------ 跨包导入三级回退（根因） --

def test_updater_core_imports_without_installer_package(tmp_path):
    """R1 取证根因复现口径：仅 updater 目录 + installer_core 顶层模块可用
    （无 'installer' 包名空间）时 import updater_core 必须成功——冻结形态
    的实际解析环境。"""
    env = {**os.environ, "PYTHONUTF8": "1",
           "PYTHONPATH": os.pathsep.join(
               [str(REPO / "Scripts" / "updater"),
                str(REPO / "Scripts" / "installer")])}
    r = subprocess.run([sys.executable, "-c", "import updater_core; print('OK')"],
                       capture_output=True, cwd=str(tmp_path), env=env,
                       timeout=60)
    assert r.returncode == 0 and b"OK" in r.stdout, \
        f"冻结等价环境必须可导入 updater_core：{r.stderr[:300]}"


def test_updater_core_source_fallback_exists():
    """三级回退链在位：installer 包 → 顶层 installer_core（编译态）→ 源码加载。"""
    text = UPDATER_CORE_SRC.read_text(encoding="utf-8")
    assert "from installer import installer_core as ic" in text
    assert "import installer_core as ic" in text, \
        "冻结形态必须能以顶层模块名加载（--include-module 编入）"
    assert "spec_from_file_location" in text


def test_build_updater_includes_installer_core(bu):
    """构建参数必须显式收编 installer_core（否则冻结态 ModuleNotFoundError）。"""
    args = bu.nuitka_args()
    assert any("installer_core" in a for a in args), \
        "必须 --include-module=installer_core（#28 根因）"


# ------------------------------------------------ import 期诊断守卫 --

def test_updater_core_import_guard_wiring():
    """import updater_core 必须在启动诊断守卫内（R1 实证：其失败=静默
    exit=1 无日志——比 tkinter 更深的 import 期失败面）。"""
    text = UPDATER_SRC.read_text(encoding="utf-8")
    guard = text.find("import updater_core as core")
    assert guard > 0
    after = text[guard:guard + 500]
    assert "except Exception as _core_exc" in after
    assert "sys.exit(3)" in after and "_startup_diag_log" in after


def test_updater_core_import_failure_gets_diagnostic_log(tmp_path):
    """行为级：updater_core 导入失败（本 PR 根因形态）必须 exit=3 + 诊断文件。"""
    layout = tmp_path / "Scripts"
    (layout / "updater").mkdir(parents=True)
    (layout / "installer").mkdir(parents=True)
    shutil_copy(UPDATER_SRC, layout / "updater" / "updater.py")
    (layout / "updater" / "updater_core.py").write_text(
        "raise RuntimeError('core broken for test')\n", encoding="utf-8")
    import shutil as _sh
    _sh.copy(REPO / "Scripts" / "installer" / "installer_core.py",
             layout / "installer" / "installer_core.py")
    env = {**os.environ, "PYTHONUTF8": "1"}
    r = subprocess.run([sys.executable, str(layout / "updater" / "updater.py")],
                       capture_output=True, cwd=str(tmp_path), env=env,
                       timeout=60)
    assert r.returncode == 3, f"core 导入失败必须 exit=3（实测 {r.returncode}）"
    logs = list((layout / "updater").glob("updater_startup_error_*.log"))
    assert logs, "诊断文件必须落在 exe/脚本同目录"
    assert "core broken for test" in logs[0].read_text(encoding="utf-8")


def shutil_copy(src, dst):
    import shutil
    shutil.copy(src, dst)


# ------------------------------------------------------ 载荷嵌入 --

def test_nuitka_args_embed_payload(bu, tmp_path):
    """embed 模式：清单+zip 嵌入（--include-data-files），DLL 收编不丢。"""
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "UPDATE_MANIFEST.json").write_text(
        json.dumps({"zip": "AUTOlive-1.2.2-update.zip", "volumes": None}),
        encoding="utf-8")
    (pack / "AUTOlive-1.2.2-update.zip").write_bytes(b"ZIP")
    args = bu.nuitka_args(embed_dir=pack)
    joined = " ".join(args)
    assert "UPDATE_MANIFEST.json" in joined and "AUTOlive-1.2.2-update.zip" in joined
    assert any("include-data-files" in a for a in args)
    assert any("tcl86t.dll" in a for a in args), "DLL 收编不得因 embed 丢失"
    assert any("installer_core" in a for a in args)


def test_embed_refuses_sliced_pack(bu, tmp_path):
    """分卷形态不支持嵌入（单 zip ≤7GB 语义）——明确拒绝而非静默残缺。"""
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "UPDATE_MANIFEST.json").write_text(
        json.dumps({"zip": "z-update.zip",
                    "volumes": [{"volume": "z-update.zip.part01",
                                 "bytes": 1, "sha256": "x"}]}),
        encoding="utf-8")
    with pytest.raises(SystemExit, match="分卷形态"):
        bu._pack_zip_name(pack)


def test_verify_embed_checks_payload(bu, tmp_path, monkeypatch):
    """embed 模式构建后核验：载荷（清单+zip）必须落独立形态目录，缺则禁分发。"""
    pd = tmp_path / "updater.dist"
    pd.mkdir()
    (pd / "tcl86t.dll").write_bytes(b"MZ")
    (pd / "tk86t.dll").write_bytes(b"MZ")
    (pd / "_tkinter.pyd").write_bytes(b"x")
    monkeypatch.setattr(bu, "payload_dir", lambda: pd)
    exe = tmp_path / "f.exe"
    exe.write_bytes(b"0" * (2 * 1024 * 1024))
    monkeypatch.setattr(bu, "ONEFILE_OUT", exe)
    monkeypatch.setattr(bu, "DIST_OUT", tmp_path / "out" / "u.exe")
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "UPDATE_MANIFEST.json").write_text(
        json.dumps({"zip": "AUTOlive-1.2.2-update.zip", "volumes": None}),
        encoding="utf-8")
    assert bu.verify(embed_dir=pack) is False, "载荷缺失必须禁分发"
    (pd / "UPDATE_MANIFEST.json").write_text("{}", encoding="utf-8")
    (pd / "AUTOlive-1.2.2-update.zip").write_bytes(b"ZIP")
    assert bu.verify(embed_dir=pack) is True


def test_embed_payload_flag_requires_manifest(bu, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["build_updater.py", "--embed-payload",
                                      str(tmp_path)])
    assert bu.main() == 1, "embed 目录必须含 UPDATE_MANIFEST.json"


# --------------------------------- 冻结解包目录自动发现（单文件 UX）--

def test_autodetect_prefers_frozen_payload_dir(um, monkeypatch, tmp_path):
    """单文件形态：解包目录（__file__ 所在处）为首位候选——内嵌载荷命中。"""
    import tkinter as tk
    payload = tmp_path / "onefile_tmp"
    payload.mkdir()
    _make_pack(payload)
    monkeypatch.setattr(um, "__file__", str(payload / "updater.py"))
    monkeypatch.setattr(um, "_exe_base_dir", lambda: tmp_path / "empty")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    root = tk.Tk()
    root.withdraw()
    try:
        app = um.UpdaterApp(root)
        assert app.src_dir == payload, "内嵌载荷必须自动命中（免选数据包页）"
        texts = _walk_texts(app.page)
        assert any("已内置于本程序" in t for t in texts), \
            "单文件形态必须标注数据内置"
        assert not any("更新包目录：" in t for t in texts)
        app._validate_welcome()
        assert str(app.start_btn["state"]) == "normal"
    finally:
        root.destroy()


def test_autodetect_miss_keeps_manual_page(um, monkeypatch, tmp_path):
    import tkinter as tk
    monkeypatch.setattr(um, "__file__", str(tmp_path / "onefile_tmp" / "u.py"))
    monkeypatch.setattr(um, "_exe_base_dir", lambda: tmp_path / "empty")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    root = tk.Tk()
    root.withdraw()
    try:
        app = um.UpdaterApp(root)
        assert app.src_dir is None
        texts = _walk_texts(app.page)
        assert any("未在本程序旁找到更新数据" in t for t in texts)
        assert any("更新包目录：" in t for t in texts)
    finally:
        root.destroy()


def _make_pack(d: Path):
    """伪造单 zip 更新包（清单 + 文件条目，哈希自洽）。"""
    import hashlib
    zip_bytes = b"ZIPDATA"
    (d / "AUTOlive-1.2.2-update.zip").write_bytes(zip_bytes)
    (d / "UPDATE_MANIFEST.json").write_text(json.dumps({
        "format": "autolive-update-manifest/1", "kind": "update",
        "from_versions": ["1.2.1"], "to_version": "1.2.2",
        "zip": "AUTOlive-1.2.2-update.zip", "zip_bytes": len(zip_bytes),
        "zip_sha256": hashlib.sha256(zip_bytes).hexdigest(),
        "volumes": None,
        "files": {"frontend/ui/a.py": {"sha256": "0" * 64, "bytes": 7}},
        "deletions": [], "file_count": 1, "total_bytes": 7,
        "deleted_count": 0,
    }), encoding="utf-8")


def _walk_texts(widget):
    texts = []
    try:
        texts.append(str(widget.cget("text")))
    except Exception:
        pass
    for c in widget.winfo_children():
        texts.extend(_walk_texts(c))
    return texts


def test_selfcontained_manifest_loads_via_updater_core(um, tmp_path):
    """自包含断言（应用链口径）：内嵌载荷目录即 pack 目录——清单经
    updater_core.load_manifest 真校验通过（同目录分发形态零差异）。"""
    payload = tmp_path / "onefile_tmp"
    payload.mkdir()
    _make_pack(payload)
    m = um.core.load_manifest(um.core.find_pack(payload))
    assert m["to_version"] == "1.2.2"
    assert um.core.verify_pack(payload, m) == [], \
        "内嵌载荷必须通过应用器完整校验链（自包含语义）"
