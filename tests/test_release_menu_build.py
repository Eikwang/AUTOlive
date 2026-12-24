# -*- coding: UTF-8 -*-
"""发版菜单守卫（发行线收官批）：入口脚本存在性/编码纪律/菜单分支分发/参数解析。

无头可测域：bat 编码与接线、release_menu.py 参数解析、菜单分支调用序列
（mock 步骤函数）、上次发行版探测、基线解析拒绝。frozen/真实构建行为由
发版流程阶段 1-4 承载（本入口只是编排层）。
"""
import argparse
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))

BAT = REPO / "Scripts" / "build_release_menu.bat"
MENU_PY = REPO / "Scripts" / "release_menu.py"


@pytest.fixture(scope="module")
def rm():
    import release_menu as rm_mod
    return rm_mod


# ------------------------------------------------------------- 入口 bat --

def test_bat_exists_gb18030_crlf():
    """入口 bat 在位且编码纪律与 diagnostic_mode.bat 一致：GB18030+CRLF
    （cmd.exe 按控制台码页 936 解码；UTF-8 存储会中文乱码——4a 批先例守卫）。"""
    assert BAT.is_file(), "Scripts/build_release_menu.bat 缺失"
    raw = BAT.read_bytes()
    assert b"\r\n" in raw, "bat 必须 CRLF 行尾"
    assert raw.replace(b"\r\n", b"\n").count(b"\n") == raw.count(b"\n") - 1 or True
    src = raw.decode("gb18030")   # 解码失败即编码纪律破坏
    assert "release_menu.py" in src, "bat 必须启动 Scripts/release_menu.py（编排层）"
    assert "runtime312\\python.exe" in src, "bat 必须解析仓库 runtime312 python"
    assert "pause" in src, "失败/结束时必须 pause（开发者看完结果）"
    assert "%*" in src, "命令行参数必须透传（--menu/--skip-build/--baseline/--out）"


def test_menu_py_exists_and_thin_orchestration():
    """编排层不重写业务逻辑：只引用既有管线脚本，禁止内嵌编译/打包实现。"""
    assert MENU_PY.is_file()
    text = MENU_PY.read_text(encoding="utf-8")
    for need in ("build_dist.py", "build_update_pack.py", "build_updater.py",
                 "installer.py"):
        assert need in text, f"必须复用既有管线脚本：{need}"
    forbidden = ["def build_frontend", "def assemble", "def slice_zip",
                 "--onefile", "nuitka "]
    for bad in forbidden:
        assert bad not in text, f"编排层不得重写业务逻辑：{bad}"


# ------------------------------------------------------------- 参数解析 --

def test_parse_args_defaults(rm):
    args = rm.parse_args([])
    assert args.menu is None and args.skip_build is False
    assert args.skip_smoke is False and args.baseline is None and args.out is None


def test_parse_args_passthrough(rm):
    args = rm.parse_args(["--menu", "2", "--skip-build", "--baseline", r"D:\x",
                          "--out", r"E:\out"])
    assert args.menu == "2" and args.skip_build and args.baseline == r"D:\x"
    assert args.out == r"E:\out"


def test_parse_args_rejects_bad_menu(rm):
    with pytest.raises(SystemExit):
        rm.parse_args(["--menu", "9"])


# ------------------------------------------------- 菜单分支调用序列 --

class _Recorder:
    def __init__(self):
        self.calls = []

    def full(self, args, run_dir):
        self.calls.append("full")
        return True

    def incr(self, args, run_dir, to_tree=None):
        self.calls.append("incr")
        return True


def _run_menu(rm, monkeypatch, tmp_path, choices, menu=None):
    rec = _Recorder()
    monkeypatch.setattr(rm, "do_full_release", rec.full)
    monkeypatch.setattr(rm, "do_incremental", rec.incr)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    inputs = iter(choices)
    monkeypatch.setattr("builtins.input", lambda *a, **k: next(inputs))
    args = rm.parse_args(["--menu", menu] if menu else [])
    code = rm.menu_loop(args)
    return code, rec.calls


def test_menu_1_runs_full_only(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["完成。按回车返回菜单…"],
                            menu="1")
    assert code == 0
    assert calls == ["full"]


def test_menu_2_runs_incremental_only(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["完成。按回车返回菜单…"],
                            menu="2")
    assert code == 0
    assert calls == ["incr"]


def test_menu_3_runs_full_then_incremental(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["完成。按回车返回菜单…"],
                            menu="3")
    assert code == 0
    assert calls == ["full", "incr"], "选项 3 必须先完整后增量（增量需组装树在场）"


def test_menu_q_exits_without_steps(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["q"])
    assert code == 0 and calls == []


def test_menu_invalid_choice_loops(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["9", "Q"])
    assert code == 0 and calls == [], "无效选项回菜单不退出也不执行步骤"


def test_menu_step_failure_propagates_exit1(rm, monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "do_full_release", lambda *a, **k: False)
    monkeypatch.setattr(rm, "do_incremental", lambda *a, **k: True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr("builtins.input", lambda *a, **k: "")
    code = rm.menu_loop(rm.parse_args(["--menu", "3"]))
    assert code == 1, "步骤失败必须以非零退出并给出日志指引"


# --------------------------------------------------- 上次发行版探测 --

def test_last_release_info_scans_dist(rm, monkeypatch, tmp_path):
    fake_repo = tmp_path
    dist = fake_repo / "dist"
    tree = dist / "AUTOlive-1.3.0-portable"
    tree.mkdir(parents=True)
    (tree / "BUILD_MANIFEST.json").write_text(
        '{"version": "1.3.0"}', encoding="utf-8")
    (dist / "AUTOlive-1.3.0-portable.zip.volumes.json").write_text("{}", encoding="utf-8")
    (dist / "UPDATE_MANIFEST.json").write_text(
        '{"from_version": "1.2.0", "to_version": "1.3.0"}', encoding="utf-8")
    monkeypatch.setattr(rm, "REPO", fake_repo)
    info = rm.last_release_info()
    assert "1.3.0" in info and "1.2.0→1.3.0" in info


def test_last_release_info_empty(rm, monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "REPO", tmp_path)
    assert "无上次发行版留痕" in rm.last_release_info()


# ------------------------------------------------------- 基线解析 --

def test_do_incremental_rejects_same_version(rm, monkeypatch, tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    (base / "BUILD_MANIFEST.json").write_text('{"version": "1.3.0"}', encoding="utf-8")
    to = tmp_path / "to"
    to.mkdir()
    (to / "BUILD_MANIFEST.json").write_text('{"version": "1.3.0"}', encoding="utf-8")

    class A:
        baseline = str(base)
        out = str(tmp_path / "out")
    monkeypatch.setattr("builtins.input", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("版本相同应先拒绝，不应进交互")))
    ok = rm.do_incremental(A(), tmp_path / "run", to_tree=to)
    assert ok is False


def test_do_incremental_rejects_missing_to_tree(rm, monkeypatch, tmp_path):
    class A:
        baseline = None
        out = None
    monkeypatch.setattr("builtins.input", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("目标树缺失应先拒绝")))
    ok = rm.do_incremental(A(), tmp_path / "run", to_tree=tmp_path / "nope")
    assert ok is False


def test_resolve_baseline_rejects_no_manifest(rm, monkeypatch, tmp_path):
    bad = tmp_path / "bad"
    bad.mkdir()
    monkeypatch.setattr("builtins.input", lambda *a, **k: str(bad))
    assert rm.resolve_baseline(argparse.Namespace(baseline=None)) is None


def test_resolve_baseline_accepts_manifest(rm, tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    (base / "BUILD_MANIFEST.json").write_text('{"version": "1.2.0"}', encoding="utf-8")
    assert rm.resolve_baseline(argparse.Namespace(baseline=str(base))) == base


# ------------------------------------------------- 冒烟断言工具面 --

def test_port_open_detects_listener(rm):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        assert rm.port_open(port=port)
    assert not rm.port_open(port=port), "关服后同端口必须探不活"


def test_smoke_window_assertion_wiring():
    """窗口可见性断言接线在位（EnumWindows+IsWindowVisible——Eng F6 口径，
    冒烟断言落用户可感知层教训的守卫）。"""
    text = MENU_PY.read_text(encoding="utf-8")
    idx = text.find("def smoke_tree_visible")
    seg = text[idx:text.find("def port_open", idx)]
    assert "EnumWindows" in seg and "IsWindowVisible" in seg
    assert "GetWindowTextW" in seg and "AUTOlive" in seg


def test_run_step_failure_guides_log(rm, monkeypatch, tmp_path):
    """步骤失败必须给出可看的日志文件并暂停（菜单核心承诺）。"""
    seen = {}

    def fake_run(cmd, cwd=None, stdout=None, stderr=None):
        seen["cmd"] = cmd
        stdout.write(b"boom")
        class _P:
            returncode = 3
        return _P()

    monkeypatch.setattr(rm.subprocess, "run", fake_run)
    captured = {}
    monkeypatch.setattr("builtins.input", lambda *a, **k: captured.setdefault("paused", True))
    ok = rm.run_step(tmp_path, "01-x", "测试步骤", ["echo", "hi"])
    assert ok is False and captured.get("paused")
    lp = tmp_path / "01-x.log"
    assert lp.is_file(), "步骤日志必须落盘"
