# -*- coding: utf-8 -*-
"""安装器/更新器启动健全性守卫（1.2.1 双击无响应缺陷批，PR #22）。

根因（本机实证）：Nuitka tk-inter 插件在 conda 布局 runtime 下只拷 tcl/tk
数据文件、不拷 tcl86t.dll/tk86t.dll（在 <env>\\Library\\bin）→ _tkinter 导入
失败 → 控制台禁用形态静默 exit=1（双击无响应、事件日志零记录）。

本文件锁三层：
1. 构建参数层：两 DLL 显式收编（--include-data-files）；
2. 构建门层：构建前缺 DLL 拒构建；构建后核验 payload 两 DLL 在场否则禁分发；
3. 诊断层：GUI 启动异常落盘 + exit=3（「无响应」变「有日志有退出码」）。
真双击冒烟由发版流程人工确认承载（requireAdministrator 交互面）。
"""
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))

INSTALLER_SRC = REPO / "Scripts" / "installer" / "installer.py"
UPDATER_SRC = REPO / "Scripts" / "updater" / "updater.py"


@pytest.fixture(scope="module")
def bi():
    import build_installer as m
    return m


@pytest.fixture(scope="module")
def bu():
    import build_updater as m
    return m


# ------------------------------------------------------- 构建参数层 --

def test_nuitka_args_include_tk_dlls(bi, bu):
    """两个构建器的 nuitka 参数必须显式收编 tcl86t/tk86t（1.2.1 缺陷根源：
    tk-inter 插件在 conda 布局下不拷这两支 DLL——不赌插件行为）。"""
    for m, label in ((bi, "installer"), (bu, "updater")):
        joined = " ".join(m.nuitka_args())
        assert "--include-data-files" in joined, f"{label} 未收编 Tk DLL"
        for name in ("tcl86t.dll", "tk86t.dll"):
            assert name in joined, f"{label} 未收编 {name}"
        assert "--enable-plugin=tk-inter" in joined
        # UAC 口径不变（默认 requireAdministrator；--no-uac 仅构建机冒烟）
        assert "--windows-uac-admin" in joined
        assert "--windows-uac-admin" not in " ".join(m.nuitka_args(no_uac=True))


def test_find_tk_dlls_locates_conda_layout(bi, bu, monkeypatch, tmp_path):
    """DLL 解析器必须覆盖 conda 布局（<env>\\Library\\bin——1.2.1 缺陷位置）。"""
    lib = tmp_path / "Library" / "bin"
    lib.mkdir(parents=True)
    for n in ("tcl86t.dll", "tk86t.dll"):
        (lib / n).write_bytes(b"MZ")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path))
    for m, label in ((bi, "installer"), (bu, "updater")):
        found = {p.name for p in m.find_tk_dlls()}
        assert found == {"tcl86t.dll", "tk86t.dll"}, f"{label} 解析失败：{found}"


# --------------------------------------------------------- 构建门层 --

def test_build_fails_when_tk_dlls_missing(bi, bu, monkeypatch):
    """DLL 缺失必须拒构建（带可执行信息），绝不产出双击无响应的 exe。"""
    for m, label in ((bi, "installer"), (bu, "updater")):
        monkeypatch.setattr(m, "find_tk_dlls", lambda: [])
        assert m.build() == 1, f"{label} 在 Tcl/Tk DLL 缺失时不得继续构建"


def test_verify_gate_rejects_payload_missing_dlls(bi, monkeypatch, tmp_path):
    """构建后核验：payload 缺 Tcl/Tk DLL → verify False（构建即拦，
    1.2.1 的缺陷产物若有此门当次必拦下）。"""
    d = tmp_path / "installer.dist"
    d.mkdir()
    (d / "_tkinter.pyd").write_bytes(b"x")
    monkeypatch.setattr(bi, "payload_dir", lambda: d)
    exe = tmp_path / "fake-setup.exe"
    exe.write_bytes(b"0" * (2 * 1024 * 1024))   # 过体积门（1-150MB）
    monkeypatch.setattr(bi, "ONEFILE_OUT", exe)
    monkeypatch.setattr(bi, "DIST_OUT", tmp_path / "out" / "s.exe")
    assert bi.verify() is False, "payload 缺 Tcl/Tk DLL 必须拦下，禁止分发"

    (d / "tcl86t.dll").write_bytes(b"MZ")
    (d / "tk86t.dll").write_bytes(b"MZ")
    assert bi.verify() is True, "DLL 齐备时核验必须放行"


def test_payload_dir_prefers_dist_falls_back_onefile_build(bi, tmp_path, monkeypatch):
    monkeypatch.setattr(bi, "BUILD_DIR", tmp_path)
    stem = bi.SOURCE.stem
    assert bi.payload_dir().name == f"{stem}.dist"   # 默认名（未存在也返回）
    (tmp_path / f"{stem}.dist").mkdir()
    assert bi.payload_dir() == tmp_path / f"{stem}.dist"
    (tmp_path / f"{stem}.onefile-build").mkdir()
    dist = tmp_path / f"{stem}.dist"
    (dist / "keep.txt").write_text("x", encoding="utf-8")
    assert bi.payload_dir() == dist, "dist 在场优先"


# ----------------------------------------------------------- 诊断层 --

def test_installer_gui_startup_fallback_wiring():
    """GUI 启动异常必须落盘诊断文件并以 exit=3 退出（无控制台形态的
    「无响应」由此变「有日志、有退出码」）。"""
    text = INSTALLER_SRC.read_text(encoding="utf-8")
    assert "def _startup_diag_log" in text
    idx = text.find("def main()")
    seg = text[idx:]
    assert "root.mainloop()" in seg
    assert "except Exception as e:" in seg, "main 的 GUI 段必须有兜底 except"
    assert "sys.exit(3)" in seg, "启动失败必须以非零可诊断码退出"
    assert "_startup_diag_log(e)" in seg
    assert "installer_startup_error.log" in text
    assert "AUTOlive-installer_startup_error.log" in text


def test_updater_gui_startup_fallback_wiring():
    """更新器同款兜底（同一构建方式=同一缺陷面）。"""
    text = UPDATER_SRC.read_text(encoding="utf-8")
    assert "def _startup_diag_log" in text
    idx = text.find("def main()")
    seg = text[idx:]
    assert "root.mainloop()" in seg
    assert "except Exception as e:" in seg
    assert "sys.exit(3)" in seg
    assert "updater_startup_error.log" in text
    assert "AUTOlive-updater_startup_error.log" in text


def test_startup_diag_log_writes_file(bi, tmp_path, monkeypatch):
    """诊断落盘行为面：以 installer 侧 helper 为样本（更新器同款实现）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("installer_guard", INSTALLER_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake_exe = tmp_path / "frozen.exe"
    fake_exe.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    lp = mod._startup_diag_log(RuntimeError("tk dll gone"))
    assert Path(lp).is_file(), "诊断文件必须落盘"
    assert "tk dll gone" in Path(lp).read_text(encoding="utf-8")
