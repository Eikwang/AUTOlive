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

def test_startup_diag_handler_precedes_tkinter_import():
    """R1 审查实证（onefile 探针）：sys.frozen 不存在、sys.argv[0] 才是
    原始 exe 路径。1.2.1 根因是 import 期 ImportError——诊断处理器必须
    先于 tkinter import 就位且模块顶层 import 有守卫（exit=3）。"""
    for src, stem in ((INSTALLER_SRC, "installer"), (UPDATER_SRC, "updater")):
        text = src.read_text(encoding="utf-8")
        h = text.find("def _startup_diag_log")
        t = text.find("import tkinter")
        assert 0 < h < t, f"{stem}: 诊断处理器必须先于 tkinter import"
        guard = text.find("except Exception as _tk_exc")
        assert 0 < guard < text.find("def run_cli"), \
            f"{stem}: tkinter import 必须有模块级守卫"
        assert "sys.exit(3)" in text[guard:guard + 400], \
            f"{stem}: import 失败必须 exit=3"
        assert "sys.argv[0]" in text, f"{stem}: 必须用 argv[0] 定位原始 exe 目录"
        assert "def _exe_base_dir" in text
        assert 'getattr(sys, "frozen"' not in text, \
            f"{stem}: frozen 判定在 Nuitka 下恒假，不得再用于定位（探针实证）"


def test_installer_gui_startup_fallback_wiring():
    """Tk()/mainloop 运行期异常仍有 main() 兜底（exit=3）。"""
    text = INSTALLER_SRC.read_text(encoding="utf-8")
    idx = text.find("def main()")
    seg = text[idx:]
    assert "root.mainloop()" in seg
    assert "except Exception as e:" in seg, "main 的 GUI 段必须有兜底 except"
    assert "sys.exit(3)" in seg, "启动失败必须以非零可诊断码退出"
    assert "_startup_diag_log(e)" in seg
    assert "installer_startup_error" in text   # 时间戳文件名前缀
    assert "AUTOlive-installer_startup_error" in text   # %TEMP% 兜底名


def test_updater_gui_startup_fallback_wiring():
    """更新器同款兜底（同一构建方式=同一缺陷面）。"""
    text = UPDATER_SRC.read_text(encoding="utf-8")
    idx = text.find("def main()")
    seg = text[idx:]
    assert "root.mainloop()" in seg
    assert "except Exception as e:" in seg
    assert "sys.exit(3)" in seg
    assert "_startup_diag_log(e)" in seg
    assert "updater_startup_error" in text
    assert "AUTOlive-updater_startup_error" in text


def test_startup_diag_log_persistent_location(tmp_path, monkeypatch):
    """R1 审查实证：日志必须落持久位（argv[0] exe 同目录），不得写进
    onefile 临时解包目录（__file__ 指向处，随进程消失）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("installer_guard", INSTALLER_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    exe = tmp_path / "AUTOlive-1.2.1-Setup.exe"
    exe.write_bytes(b"MZ")
    payload = tmp_path / "onefile_tmp"
    payload.mkdir()
    monkeypatch.setattr(sys, "argv", [str(exe)])
    monkeypatch.setattr(mod, "__file__", str(payload / "installer.py"))
    lp = mod._startup_diag_log(RuntimeError("tk dll gone"))
    assert Path(lp).is_file(), "诊断文件必须落盘"
    assert "onefile_tmp" not in lp, "日志不得写进一次性解包目录"
    assert Path(lp).parent == tmp_path, "日志必须落在原始 exe 同目录"
    assert "tk dll gone" in Path(lp).read_text(encoding="utf-8")


def test_tkinter_import_failure_gets_diagnostic_log(tmp_path):
    """行为级（1.2.1 根因形态复现）：import 期 tkinter 失败必须落诊断
    文件并 exit=3——而非静默 exit=1 无日志。"""
    import os
    import shutil
    import subprocess
    shutil.copy(INSTALLER_SRC, tmp_path / "installer.py")
    shutil.copy(REPO / "Scripts" / "installer" / "installer_core.py",
                tmp_path / "installer_core.py")
    (tmp_path / "tkinter.py").write_text(
        "raise ImportError('simulated broken _tkinter')\n", encoding="utf-8")
    env = {**os.environ, "PYTHONUTF8": "1"}
    r = subprocess.run([sys.executable, str(tmp_path / "installer.py")],
                       capture_output=True, cwd=tmp_path, env=env, timeout=60)
    assert r.returncode == 3, f"import 期失败必须 exit=3（实测 {r.returncode}）"
    logs = list(tmp_path.glob("installer_startup_error_*.log"))
    assert logs, "诊断文件必须落在脚本/exe 同目录（持久位）"
    assert "ImportError" in logs[0].read_text(encoding="utf-8")
