# -*- coding: utf-8 -*-
"""安装器数据包自动定位守卫（PR #23，栈基于 #22 的 _exe_base_dir 口径）。

用户实测：分卷+卷清单与 Setup.exe 本就同目录配套分发——数据包位置不该
让用户手选。守卫三分支（同目录命中/未命中/缺单卷）+ 真实 Tk 欢迎页断言
（命中=免选页只选安装位置+防呆更改入口；缺卷=精确报缺哪卷且开始键禁用）。
"""
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))

INSTALLER_SRC = REPO / "Scripts" / "installer" / "installer.py"

MANIFEST_NAME = "AUTOlive-1.2.1-portable.volumes.json"
VOL1 = "AUTOlive-1.2.1-portable.zip.part01"
VOL2 = "AUTOlive-1.2.1-portable.zip.part02"


def _manifest():
    return {"zip": "AUTOlive-1.2.1-portable.zip", "zip_bytes": 200,
            "volumes": [{"volume": VOL1, "bytes": 100, "sha256": "a"},
                        {"volume": VOL2, "bytes": 100, "sha256": "b"}]}


@pytest.fixture(scope="module")
def ic():
    sys.path.insert(0, str(REPO / "Scripts" / "installer"))
    import installer_core as core
    return core


@pytest.fixture(scope="module")
def im():
    import importlib.util
    spec = importlib.util.spec_from_file_location("installer_flow", INSTALLER_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _walk_texts(widget):
    texts = []
    try:
        texts.append(str(widget.cget("text")))
    except Exception:
        pass
    for c in widget.winfo_children():
        texts.extend(_walk_texts(c))
    return texts


def _make_app(im, monkeypatch, tmp_path, ready=False, partial=False):
    """构造欢迎页。ready=分卷齐备；partial=只有 VOL1；都否=同目录无数据包。"""
    import tkinter as tk
    src = tmp_path / "payload"
    src.mkdir()
    (src / MANIFEST_NAME).write_text(json.dumps(_manifest()), encoding="utf-8")
    if ready:
        (src / VOL1).write_bytes(b"v")
        (src / VOL2).write_bytes(b"v")
    elif partial:
        (src / VOL1).write_bytes(b"v")
    monkeypatch.setattr(im, "_exe_base_dir",
                        lambda: src if (ready or partial) else tmp_path / "empty")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    root = None
    import time
    for attempt in range(3):   # Tk init 偶发 transient（init.tcl 瞬时读取失败）
        try:
            root = tk.Tk()
            break
        except tk.TclError:
            if attempt == 2:
                raise
            time.sleep(0.8)
    root.withdraw()
    try:
        app = im.InstallerApp(root)
        yield app, root
    finally:
        root.destroy()


def test_missing_volumes_unit(ic, tmp_path):
    """缺卷精确到文件名（装机端据此提示重下哪卷）。"""
    assert ic.missing_volumes(tmp_path, _manifest()) == [VOL1, VOL2]
    (tmp_path / VOL1).write_bytes(b"v")
    assert ic.missing_volumes(tmp_path, _manifest()) == [VOL2]
    (tmp_path / VOL2).write_bytes(b"v")
    assert ic.missing_volumes(tmp_path, _manifest()) == []


def test_welcome_skips_src_page_when_sibling_hit(im, monkeypatch, tmp_path):
    """同目录命中：免选数据包页——用户只选安装位置；防呆保留更改入口。"""
    for app, root in _make_app(im, monkeypatch, tmp_path, ready=True):
        texts = _walk_texts(app.page)
        assert app.src_dir is not None and app.src_missing == []
        assert any(t.startswith("已自动定位数据包") for t in texts), \
            f"命中必须显示自动定位：{texts}"
        assert any("更改数据包位置" in t for t in texts), "防呆更改入口必须在位"
        assert not any("分卷目录：" in t for t in texts), \
            "命中时不得再要求数据包位置（用户实测交互缺陷）"
        app._validate_welcome()
        assert str(app.start_btn["state"]) == "normal", "齐备时开始键可用"


def test_welcome_manual_page_when_no_hit(im, monkeypatch, tmp_path):
    """未命中：手动定位页，文案说清「未在安装程序同级目录找到分卷」。"""
    for app, root in _make_app(im, monkeypatch, tmp_path):
        texts = _walk_texts(app.page)
        assert app.src_dir is None
        assert any("未在安装程序同级目录找到分卷" in t for t in texts)
        assert any("分卷目录：" in t for t in texts), "未命中保留手动选择"
        app._validate_welcome()
        assert str(app.start_btn["state"]) == "disabled", "无数据包不得开跑"


def test_welcome_warns_missing_volume(im, monkeypatch, tmp_path):
    """缺单卷：精确报缺哪卷 + 开始键禁用（不静默降级手动页死循环）。"""
    for app, root in _make_app(im, monkeypatch, tmp_path, partial=True):
        texts = _walk_texts(app.page)
        assert app.src_missing == [VOL2]
        warn = [t for t in texts if "缺少分卷" in t]
        assert warn and VOL2 in warn[0], f"必须精确报缺卷名：{texts}"
        app._validate_welcome()
        assert str(app.start_btn["state"]) == "disabled", "缺卷不得开跑"


def test_load_manifest_rejects_non_object(ic, tmp_path):
    """R2 审查实证：.volumes.json 解析为 null/数字等非对象时必须
    InstallError（fail-closed），不得 TypeError 逃出 UI 回调。"""
    import pytest as _pytest
    bad = tmp_path / MANIFEST_NAME
    bad.write_text("null", encoding="utf-8")
    with _pytest.raises(ic.InstallError, match="结构无效"):
        ic.load_manifest(bad)
    bad.write_text("42", encoding="utf-8")
    with _pytest.raises(ic.InstallError, match="结构无效"):
        ic.load_manifest(bad)


def test_warning_raw_value_and_bad_manifest(im, monkeypatch, tmp_path):
    """R2 审查实证：空格前缀路径不得显示健康（红字给原因）；清单损坏目录
    给「结构无效」而非空白。"""
    import tkinter as tk
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(im, "_exe_base_dir", lambda: empty)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    root = tk.Tk()
    root.withdraw()
    try:
        app = im.InstallerApp(root)
        app.src_var.set("  " + str(tmp_path / "no-such-dir"))
        assert "分卷目录不存在" in app.warn_lbl["text"],             "空格前缀路径必须给出原因（不得因 strip 显示健康）"
        bad = tmp_path / "bad-manifest"
        bad.mkdir()
        (bad / MANIFEST_NAME).write_text("null", encoding="utf-8")
        app.src_var.set(str(bad))
        assert "结构无效" in app.warn_lbl["text"], "清单损坏必须给诊断"
    finally:
        root.destroy()


def test_warning_tracks_current_selection(im, monkeypatch, tmp_path):
    """R1 审查实证回归锁：健康提示随当前所选目录实算——手动/更改到缺卷
    目录时开始键禁用且红字列缺哪卷；补齐后提示清空、开始键恢复。"""
    import tkinter as tk
    empty = tmp_path / "empty"
    empty.mkdir()
    src = tmp_path / "payload"
    src.mkdir()
    (src / MANIFEST_NAME).write_text(json.dumps(_manifest()), encoding="utf-8")
    (src / VOL1).write_bytes(b"v")
    monkeypatch.setattr(im, "_exe_base_dir", lambda: empty)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    root = tk.Tk()
    root.withdraw()
    try:
        app = im.InstallerApp(root)
        assert "未在安装程序同级目录找到分卷" in app.warn_lbl["text"]
        app.src_var.set(str(src))   # 手动选到「缺 VOL2」目录
        assert "缺少分卷" in app.warn_lbl["text"] and VOL2 in app.warn_lbl["text"],             "切换到缺卷目录必须实时显示缺哪卷（不得用启动快照）"
        app._validate_welcome()
        assert str(app.start_btn["state"]) == "disabled"
        (src / VOL2).write_bytes(b"v")   # 补齐缺卷
        app._refresh_space()
        assert app.warn_lbl["text"] == "", "补齐后提示必须清空"
        app._validate_welcome()
        assert str(app.start_btn["state"]) == "normal", "补齐后开始键恢复"
    finally:
        root.destroy()


def test_detect_uses_exe_base_dir_not_frozen_probe(im, monkeypatch, tmp_path):
    """frozen 路径解析口径（#22 探针：onefile 下 argv[0] 才是原始 exe）。"""
    import tkinter as tk
    src = tmp_path / "payload"
    src.mkdir()
    (src / MANIFEST_NAME).write_text(json.dumps(_manifest()), encoding="utf-8")
    (src / VOL1).write_bytes(b"v")
    (src / VOL2).write_bytes(b"v")
    # argv[0] 指向 src 下的 exe（模拟 onefile），__file__ 指向别处（解包目录模拟）
    exe = src / "AUTOlive-1.2.1-Setup.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "argv", [str(exe)])
    monkeypatch.setattr(im, "__file__", str(tmp_path / "onefile_tmp" / "installer.py"))
    assert im._exe_base_dir() == src, "自动发现必须拿到原始 exe 同目录"
    got, missing = im.InstallerApp.__dict__["_autodetect_src"](_ProbeApp())
    assert got == src and missing == [], "onefile 形态必须命中同级目录"


class _ProbeApp:
    """_autodetect_src 只用 core 与 _exe_base_dir——空壳即可直调。"""

    def __init__(self):
        pass
