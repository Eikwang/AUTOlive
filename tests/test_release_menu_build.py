# -*- coding: utf-8 -*-
"""发版菜单守卫：入口脚本存在性/编码纪律/菜单分支分发/参数解析。

无头可测域：bat 编码与接线、release_menu.py 参数解析、菜单分支调用序列
（mock 步骤函数）、上次发行版探测、代码层更新包编排、交互问句。frozen/
真实构建行为由发版流程阶段 1-4 承载（本入口只是编排层）。

（2026-12-25 代码层更新批：选项 2=代码层更新包、3=完整+代码层；旧树对树
增量语义随菜单退役——pack-builder 保留为高级 CLI，不再有菜单接线守卫。）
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
    src = raw.decode("gb18030")   # 解码失败即编码纪律破坏
    assert "release_menu.py" in src, "bat 必须启动 Scripts/release_menu.py（编排层）"
    assert "runtime312\\python.exe" in src, "bat 必须解析仓库 runtime312 python"
    assert "pause" in src, "失败/结束时必须 pause（开发者看完结果）"
    assert "%*" in src, "命令行参数必须透传（--menu/--skip-build/--out）"


def test_menu_py_exists_and_thin_orchestration():
    """编排层不重写业务逻辑：只引用既有管线脚本，禁止内嵌编译/打包实现。"""
    assert MENU_PY.is_file()
    text = MENU_PY.read_text(encoding="utf-8")
    for need in ("build_dist.py", "build_code_update.py", "build_updater.py",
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
    assert args.skip_smoke is False and args.out is None


def test_parse_args_passthrough(rm):
    args = rm.parse_args(["--menu", "2", "--skip-build",
                          "--out", r"E:\out"])
    assert args.menu == "2" and args.skip_build
    assert args.out == r"E:\out"


def test_parse_args_rejects_bad_menu(rm):
    with pytest.raises(SystemExit):
        rm.parse_args(["--menu", "9"])


def test_parse_args_baseline_retired(rm):
    """树对树增量随菜单退役——--baseline 旗标不再存在（pack-builder 走高级 CLI）。"""
    with pytest.raises(SystemExit):
        rm.parse_args(["--menu", "2", "--baseline", r"D:\x"])


# ------------------------------------------------- 菜单分支调用序列 --

class _Recorder:
    def __init__(self):
        self.calls = []

    def build_smoke1(self, args, run_dir):
        self.calls.append("build_smoke1")
        return True

    def code_pack(self, args, run_dir):
        self.calls.append("code_pack")
        return True

    def package_smoke2(self, run_dir):
        self.calls.append("package_smoke2")
        return True

    def full(self, args, run_dir):
        self.calls.append("full")
        return True


def _run_menu(rm, monkeypatch, tmp_path, choices, menu=None):
    rec = _Recorder()
    monkeypatch.setattr(rm, "do_build_and_smoke1", rec.build_smoke1)
    monkeypatch.setattr(rm, "do_package_and_smoke2", rec.package_smoke2)
    monkeypatch.setattr(rm, "do_code_pack", rec.code_pack)
    monkeypatch.setattr(rm, "do_full_release", rec.full)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    inputs = iter(choices)
    monkeypatch.setattr("builtins.input", lambda *a, **k: next(inputs))
    args = rm.parse_args(["--menu", menu] if menu else [])
    code = rm.menu_loop(args)
    return code, rec.calls


def test_menu_1_runs_full_stages(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["完成。按回车返回菜单…"],
                            menu="1")
    assert code == 0
    assert calls == ["build_smoke1", "package_smoke2"]


def test_menu_2_runs_code_pack(rm, monkeypatch, tmp_path):
    """选项 2 = 代码层更新包（固定代码层文件集，免组装树）——无基线询问。"""
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["完成。按回车返回菜单…"],
                            menu="2")
    assert code == 0
    assert calls == ["code_pack"]


def test_menu_3_full_then_code_pack(rm, monkeypatch, tmp_path):
    """选项 3 = 完整发行 + 代码层更新包（无时序耦合——代码层不依赖组装树）。"""
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["完成。按回车返回菜单…"],
                            menu="3")
    assert code == 0
    assert calls == ["full", "code_pack"], "选项 3 走 do_full_release 组合（内部即两段）"


def test_menu_q_exits_without_steps(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["q"])
    assert code == 0 and calls == []


def test_menu_invalid_choice_loops(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["9", "Q"])
    assert code == 0 and calls == [], "无效选项回菜单不退出也不执行步骤"


def test_menu_step_failure_propagates_exit1(rm, monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "do_build_and_smoke1", lambda *a, **k: False)
    monkeypatch.setattr(rm, "do_package_and_smoke2", lambda *a, **k: True)
    monkeypatch.setattr(rm, "do_code_pack", lambda *a, **k: True)
    monkeypatch.setattr(rm, "do_full_release", lambda *a, **k: True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr("builtins.input", lambda *a, **k: "")
    code = rm.menu_loop(rm.parse_args(["--menu", "1"]))
    assert code == 1, "步骤失败必须以非零退出并给出日志指引"


def test_menu_2_code_pack_failure_propagates_exit1(rm, monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "do_code_pack", lambda *a, **k: False)
    monkeypatch.setattr(rm, "do_build_and_smoke1", lambda *a, **k: True)
    monkeypatch.setattr(rm, "do_package_and_smoke2", lambda *a, **k: True)
    monkeypatch.setattr(rm, "do_full_release", lambda *a, **k: True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr("builtins.input", lambda *a, **k: "")
    code = rm.menu_loop(rm.parse_args(["--menu", "2"]))
    assert code == 1, "代码层打包失败必须以非零退出"


def test_code_pack_menu_wiring():
    """源码接线守卫：选项 2/3 走 do_code_pack；选项 3 先完整后代码层。"""
    text = MENU_PY.read_text(encoding="utf-8")
    idx = text.find("def menu_loop")
    seg = text[idx:text.find("def parse_args", idx)]
    assert 'choice == "2"' in seg and "do_code_pack(run_args, run_dir)" in seg
    i3 = seg.find('choice == "3":')
    seg3 = seg[i3:seg.find("else:", i3)]
    assert "do_full_release(run_args, run_dir)" in seg3
    assert seg3.index("do_full_release") < seg3.index("do_code_pack"), \
        "选项 3 必须先完整发行再代码层"
    assert "do_incremental" not in text, "树对树增量已随菜单退役"


def test_update_exe_single_file_wiring():
    """单文件自包含形态接线：更新器构建带 --embed-payload（载荷嵌入）。"""
    text = MENU_PY.read_text(encoding="utf-8")
    assert '--embed-payload' in text, "菜单构建更新器必须嵌载荷（用户裁决：单文件）"
    assert "载荷嵌入" in text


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


def test_r1_fixes_source_wiring():
    """R1 五条修复的源码接线守卫（编排层无头可测面）。"""
    text = MENU_PY.read_text(encoding="utf-8")
    # TE6：冒烟启动用副本树 exe（污染防线）
    idx = text.find("def step_smoke_round1")
    seg = text[idx:text.find("def step_package", idx)]
    assert 'exe = smoke_dir / "AUTOlive.exe"' in seg, \
        "冒烟必须启动副本树 exe（bootstrap_frozen 归位 cwd 会污染组装树）"
    assert 'exe = tree / "AUTOlive.exe"' not in seg
    # TE7：open_payload 三元组
    assert "zf, reader, _top = core.open_payload" in text
    # TEA：卷清单 glob 对齐 write_volumes_manifest（zpath.stem 无 .zip）
    assert 'dist.glob("AUTOlive-*-portable.volumes.json")' in text
    assert 'dist.glob("AUTOlive-*-portable.zip.volumes.json")' not in text
    # TE9：自定义 --out 时 manifest 同步 + exe 暂存（更新包收尾共用路径）
    assert "shutil.copyfile(manifest, repo_dist_manifest)" in text
    assert "shutil.copyfile(exe_src, exe_dst)" in text


def test_full_release_composed_of_stages():
    """选项 1 = 前段（组装+冒烟）+ 后段（打包+冒烟二轮）——阶段化供选项 3 复用。"""
    text = MENU_PY.read_text(encoding="utf-8")
    idx = text.find("def do_full_release")
    seg = text[idx:text.find("def do_code_pack", idx)]
    assert "do_build_and_smoke1" in seg and "do_package_and_smoke2" in seg
    assert seg.index("do_build_and_smoke1") < seg.index("do_package_and_smoke2")


def test_r2_fixes_source_wiring():
    """R2 两条修复的源码接线守卫。"""
    text = MENU_PY.read_text(encoding="utf-8")
    # HIGH：默认 out==仓库 dist 时同文件 copyfile 必炸——路径相等即跳过
    assert "manifest.resolve() != repo_dist_manifest.resolve()" in text
    assert "exe_src.resolve() != exe_dst.resolve()" in text
    # MEDIUM：冒烟副本陈旧防线（BUILD_MANIFEST 字节比对 → 整树重拷）
    assert "smoke_manifest.read_bytes() != src_manifest.read_bytes()" in text
    assert "shutil.rmtree(smoke_dir" in text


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


# --------------------------------- 交互问句：复用上次编译产物 --

def _fake_artifact(tmp_path, version_changed=False):
    """伪造 build_nuitka/webui.dist/AUTOlive.exe + VERSION（mtime 控新旧）。"""
    import os
    exe = tmp_path / "build_nuitka" / "webui.dist" / "AUTOlive.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    (tmp_path / "VERSION").write_text("1.3.0", encoding="utf-8")
    # 显式时间序（R2 审查：文件系统时钟在两次 write 间推进会误判 changed）——
    # 产物永远早于 VERSION；变更态再让 VERSION 反超产物。
    base = exe.stat().st_mtime
    os.utime(exe, (base - 1000, base - 1000))
    os.utime(tmp_path / "VERSION",
             (base + 1000, base + 1000) if version_changed
             else (base - 2000, base - 2000))
    return exe


def test_ask_skip_build_mapping_and_defaults(rm, monkeypatch, tmp_path, capsys):
    """问句→skip_build 映射：未变默认 [Y/n]（空=复用）；变更默认 [y/N]
    （空=全量）——代价文案必须在问句里讲清楚。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)
    _fake_artifact(tmp_path)
    args = rm.parse_args([])

    monkeypatch.setattr("builtins.input", lambda *a, **k: "")
    assert rm.ask_skip_build(args) is True, "VERSION 未变：空输入=默认复用"
    assert args.skip_build is False, "答案只作用本轮——不得改写 args（R1 审查）"

    args = rm.parse_args([])
    monkeypatch.setattr("builtins.input", lambda *a, **k: "n")
    assert rm.ask_skip_build(args) is False, "显式 n=全量编译"

    args = rm.parse_args([])
    prompts = []
    def _inp(prompt="", **k):
        prompts.append(str(prompt))
        return ""
    monkeypatch.setattr("builtins.input", _inp)
    _fake_artifact(tmp_path, version_changed=True)   # 重摆显式时间序：VERSION 新于产物
    assert rm.ask_skip_build(args) is False, "VERSION 已变：空输入=默认全量（建议 N）"
    assert "旧代码" in capsys.readouterr().out, "变更态文案必须提示可能打进旧代码"

    args = rm.parse_args([])
    monkeypatch.setattr("builtins.input", lambda *a, **k: "y")
    assert rm.ask_skip_build(args) is True, "变更态显式 y=操作员自负复用"


def test_ask_skip_build_no_artifact_and_cli_flag(rm, monkeypatch, tmp_path):
    """产物不存在=不问直接全量；CLI --skip-build 已给=直接生效不问（互斥）。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)

    def _boom(*a, **k):
        raise AssertionError("产物不存在/CLI 已给时不得发问")
    monkeypatch.setattr("builtins.input", _boom)

    args = rm.parse_args([])
    assert rm.ask_skip_build(args) is False, "产物不存在：不问，返回全量"
    assert args.skip_build is False, "args 不得被改写"

    args = rm.parse_args(["--skip-build"])
    assert rm.ask_skip_build(args) is True, "CLI 旗标直接生效且不发问"
    assert args.skip_build is True


def test_menu_interactive_asks_and_maps_to_build(rm, monkeypatch, tmp_path):
    """交互选项 1：问句在构建步骤前发出，答案映射到 do_build_and_smoke1。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)
    _fake_artifact(tmp_path)
    seen = {}

    def fake_build(args, run_dir):
        seen["skip"] = args.skip_build
        return True
    monkeypatch.setattr(rm, "do_build_and_smoke1", fake_build)
    monkeypatch.setattr(rm, "do_package_and_smoke2", lambda run_dir: True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")

    prompts = []
    picks = iter(["1", "q"])   # 第一轮选 1（答 n 全量），完成后回菜单即 q 退出
    def fake_input(prompt="", **k):
        prompts.append(str(prompt))
        if "选择" in str(prompt):
            return next(picks)
        if "复用" in str(prompt):
            return "n"
        return ""
    monkeypatch.setattr("builtins.input", fake_input)
    code = rm.menu_loop(rm.parse_args([]))
    assert code == 0
    assert seen["skip"] is False, "问句答 n → 全量编译传给构建段"
    assert any("复用" in p for p in prompts), "交互选项 1 必须发复用问句"


def test_menu_3_interactive_asks_option2_never(rm, monkeypatch, tmp_path):
    """选项 3 交互也问；选项 2（代码层打包，无组装编译）绝不问。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)
    _fake_artifact(tmp_path)
    calls = []
    monkeypatch.setattr(rm, "do_build_and_smoke1", lambda *a, **k:
                        calls.append("build_smoke1") or True)
    monkeypatch.setattr(rm, "do_package_and_smoke2", lambda run_dir:
                        calls.append("package_smoke2") or True)
    monkeypatch.setattr(rm, "do_code_pack", lambda *a, **k:
                        calls.append("code_pack") or True)
    monkeypatch.setattr(rm, "do_full_release", lambda *a, **k:
                        calls.append("full") or True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")

    picks = iter(["3", "q"])   # 第一轮选 3（答 y 复用），完成后回菜单即 q 退出
    def fake_input(prompt="", **k):
        p = str(prompt)
        if "选择" in p:
            return next(picks)
        if "复用" in p:
            return "y"
        return ""
    monkeypatch.setattr("builtins.input", fake_input)
    code = rm.menu_loop(rm.parse_args([]))
    assert code == 0 and calls == ["full", "code_pack"]

    calls.clear()

    picks2 = iter(["2", "q"])
    def fake_input2(prompt="", **k):
        p = str(prompt)
        assert "复用" not in p, "选项 2 代码层打包不得发复用问句"
        if "选择" in p:
            return next(picks2)
        return ""
    monkeypatch.setattr("builtins.input", fake_input2)
    code = rm.menu_loop(rm.parse_args([]))
    assert code == 0 and calls == ["code_pack"]


def test_menu_unattended_never_asks_reuse(rm, monkeypatch, tmp_path):
    """--menu 无人值守：不发问不挂起（无 --skip-build 时全量编译口径不变）。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)
    _fake_artifact(tmp_path)
    seen = {}
    monkeypatch.setattr(rm, "do_build_and_smoke1",
                        lambda args, run_dir: seen.setdefault("skip", args.skip_build) or True)
    monkeypatch.setattr(rm, "do_package_and_smoke2", lambda run_dir: True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr("builtins.input",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("--menu 无人值守不得等待输入")))
    code = rm.menu_loop(rm.parse_args(["--menu", "1"]))
    assert code == 0 and seen["skip"] is False


def test_reuse_ask_source_wiring():
    """源码接线守卫：问句只挂在交互路径（not one_shot）且仅选项 1/3。"""
    text = MENU_PY.read_text(encoding="utf-8")
    idx = text.find("def menu_loop")
    seg = text[idx:text.find("def parse_args", idx)]
    assert 'choice in ("1", "3") and not one_shot' in seg
    assert "ask_skip_build(run_args)" in seg
    assert seg.count("ask_skip_build(run_args)") == 1, "问句注入点唯一（menu_loop）"
    assert "def ask_skip_build(args)" in text
    assert "argparse.Namespace(**vars(args))" in seg, \
        "本轮答案必须走 args 副本（不粘性外溢，R1 审查实证）"
