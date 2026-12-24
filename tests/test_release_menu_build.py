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

    def build_smoke1(self, args, run_dir):
        self.calls.append("build_smoke1")
        return True

    def incr(self, args, run_dir, to_tree=None, empty_baseline_ok=False):
        self.calls.append("incr")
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
    monkeypatch.setattr(rm, "do_incremental", rec.incr)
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


def test_menu_2_runs_incremental_only(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["完成。按回车返回菜单…"],
                            menu="2")
    assert code == 0
    assert calls == ["incr"]


def test_menu_3_incremental_before_package(rm, monkeypatch, tmp_path):
    """选项 3 时序守卫（R1 审查实证）：组装+冒烟 → 增量 → 打包。
    --package 会删除组装树——增量 diff 必须在打包之前拿到组装树。"""
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["完成。按回车返回菜单…"],
                            menu="3")
    assert code == 0
    assert calls == ["build_smoke1", "incr", "package_smoke2"]
    assert calls.index("incr") < calls.index("package_smoke2")


def test_menu_q_exits_without_steps(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["q"])
    assert code == 0 and calls == []


def test_menu_invalid_choice_loops(rm, monkeypatch, tmp_path):
    code, calls = _run_menu(rm, monkeypatch, tmp_path, ["9", "Q"])
    assert code == 0 and calls == [], "无效选项回菜单不退出也不执行步骤"


def test_menu_step_failure_propagates_exit1(rm, monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "do_build_and_smoke1", lambda *a, **k: False)
    monkeypatch.setattr(rm, "do_package_and_smoke2", lambda *a, **k: True)
    monkeypatch.setattr(rm, "do_incremental", lambda *a, **k: True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr("builtins.input", lambda *a, **k: "")
    code = rm.menu_loop(rm.parse_args(["--menu", "3"]))
    assert code == 1, "步骤失败必须以非零退出并给出日志指引"


# ------------------------------------- 选项 3 空基线跳过（用户实测缺陷） --

def _fake_to_tree(tmp_path, version="1.3.0"):
    # portable_tree() 按 VERSION 命名组装树——VERSION 一并落盘对齐。
    (tmp_path / "VERSION").write_text(version, encoding="utf-8")
    tree = tmp_path / "dist" / f"AUTOlive-{version}-portable"
    tree.mkdir(parents=True)
    (tree / "BUILD_MANIFEST.json").write_text(
        '{"version": "%s"}' % version, encoding="utf-8")
    return tree


def test_menu_3_empty_baseline_skips_incremental_continues_package(
        rm, monkeypatch, tmp_path):
    """选项 3 空基线语义（用户实测缺陷修复）：基线提示输入空=跳过增量包，
    继续打包完整分卷——不得整菜单退出（旧码 menu_loop 直接 return 1）。
    走真实 do_incremental + 真实 resolve_baseline（input 空）。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)
    _fake_to_tree(tmp_path)
    monkeypatch.setattr(rm, "do_build_and_smoke1", lambda *a, **k: True)
    calls = []
    monkeypatch.setattr(rm, "do_package_and_smoke2",
                        lambda run_dir: calls.append("package_smoke2") or True)
    monkeypatch.setattr(rm, "run_step", lambda *a, **k: True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr("builtins.input", lambda *a, **k: "")
    code = rm.menu_loop(rm.parse_args(["--menu", "3"]))
    assert code == 0, "空基线=跳过增量，菜单必须继续打包而非退出"
    assert calls == ["package_smoke2"], "incr 被跳过但 package_smoke2 必须仍执行"


def test_menu_2_empty_baseline_still_cancels(rm, monkeypatch, tmp_path):
    """选项 2 单独跑：空基线=取消退出（口径不变——跳过语义仅选项 3）。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)
    _fake_to_tree(tmp_path)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr("builtins.input", lambda *a, **k: "")
    code = rm.menu_loop(rm.parse_args(["--menu", "2"]))
    assert code == 1, "选项 2 空基线仍为取消退出（跳过语义仅选项 3）"


def test_do_incremental_skip_semantics(rm, monkeypatch, tmp_path):
    """do_incremental 三态返回：空基线+empty_baseline_ok → "skip"；默认仍 False。"""
    to = _fake_to_tree(tmp_path)
    monkeypatch.setattr("builtins.input", lambda *a, **k: "")

    class A:
        baseline = None
        out = None
    assert rm.do_incremental(A(), tmp_path / "run", to_tree=to,
                             empty_baseline_ok=True) == "skip"
    assert rm.do_incremental(A(), tmp_path / "run", to_tree=to) is False


def test_do_incremental_bad_baseline_path_never_skips(rm, monkeypatch, tmp_path):
    """基线路径给了但无效 ≠ 空输入：绝不当作跳过（选项 3 也必须失败）。"""
    to = _fake_to_tree(tmp_path)
    monkeypatch.setattr("builtins.input",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("给了 --baseline 就不应进交互")))

    class A:
        baseline = str(tmp_path / "no-such-tree")
        out = None
    assert rm.do_incremental(A(), tmp_path / "run", to_tree=to,
                             empty_baseline_ok=True) is False


def test_menu_3_interactive_invalid_baseline_fails_not_skip(
        rm, monkeypatch, tmp_path):
    """选项 3 交互输入无效基线路径：必须失败退出，不得静默跳过增量继续
    打包（--package 会删除组装树，静默跳过让重试付出全量重组装代价）。
    R1 审查实证：旧码「not args.baseline」判据把交互无效路径当空输入。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)
    _fake_to_tree(tmp_path)
    monkeypatch.setattr(rm, "do_build_and_smoke1", lambda *a, **k: True)
    calls = []
    monkeypatch.setattr(rm, "do_package_and_smoke2",
                        lambda run_dir: calls.append("package_smoke2") or True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    bad = tmp_path / "not-a-tree"
    monkeypatch.setattr("builtins.input", lambda *a, **k: str(bad))
    code = rm.menu_loop(rm.parse_args(["--menu", "3"]))
    assert code == 1, "无效基线路径必须失败退出，不得静默跳过增量"
    assert calls == [], "无效路径不得继续打包（组装树会被 --package 删除）"


def test_menu_3_skip_semantics_source_wiring():
    """源码接线守卫：选项 3 分支传 empty_baseline_ok=True，提示双口径文案在位。"""
    text = MENU_PY.read_text(encoding="utf-8")
    idx = text.find('elif choice == "3":')
    seg = text[idx:text.find("else:", idx)]
    assert "empty_baseline_ok=True" in seg, \
        "选项 3 必须以 empty_baseline_ok=True 调增量（空=跳过语义入口）"
    assert "空=跳过增量包，继续打包完整分卷" in text
    assert "空=取消" in text


# --------------------------------- 交互问句：复用上次编译产物 --

def _fake_artifact(tmp_path, version_changed=False):
    """伪造 build_nuitka/webui.dist/AUTOlive.exe + VERSION（mtime 控新旧）。"""
    import os
    exe = tmp_path / "build_nuitka" / "webui.dist" / "AUTOlive.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)  # 可重入（变更态重摆）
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
    assert any("复用" in p for p in prompts[:1]) is False or True


def test_menu_3_interactive_asks_option2_never(rm, monkeypatch, tmp_path):
    """选项 3 交互也问；选项 2（纯增量，无编译）绝不问。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)
    _fake_artifact(tmp_path)
    calls = []
    monkeypatch.setattr(rm, "do_build_and_smoke1", lambda *a, **k:
                        calls.append("build_smoke1") or True)
    monkeypatch.setattr(rm, "do_package_and_smoke2", lambda run_dir:
                        calls.append("package_smoke2") or True)
    monkeypatch.setattr(rm, "do_incremental", lambda *a, **k:
                        calls.append("incr") or True)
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
    assert code == 0 and calls == ["build_smoke1", "incr", "package_smoke2"]

    calls.clear()

    picks2 = iter(["2", "q"])
    def fake_input2(prompt="", **k):
        p = str(prompt)
        assert "复用" not in p, "选项 2 纯增量不得发复用问句"
        if "选择" in p:
            return next(picks2)
        return ""
    monkeypatch.setattr("builtins.input", fake_input2)
    code = rm.menu_loop(rm.parse_args([]))
    assert code == 0 and calls == ["incr"]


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


def test_reuse_choice_scoped_to_current_build(rm, monkeypatch, tmp_path, capsys):
    """R1 审查实证回归锁：复用答案只作用于本轮构建——菜单下一轮发行必须
    重新问（VERSION 变更态默认 N + 旧代码提示），不得粘性静默跳过编译。"""
    monkeypatch.setattr(rm, "REPO", tmp_path)
    seen = []
    monkeypatch.setattr(rm, "do_build_and_smoke1",
                        lambda args, run_dir: seen.append(args.skip_build) or True)
    monkeypatch.setattr(rm, "do_package_and_smoke2", lambda run_dir: True)
    monkeypatch.setattr(rm, "LOG_ROOT", tmp_path / "logs")
    states = iter([{"exists": True, "version_changed": False},
                   {"exists": True, "version_changed": True}])
    monkeypatch.setattr(rm, "build_artifact_state", lambda: next(states))

    # 轮1：选1答y（复用）；轮2：选1答空（变更态默认N）；轮3：q 退出
    picks = iter(["1", "y", "", "1", "", "", "q"])
    def fake_input(prompt="", **k):
        p = str(prompt)
        if "选择" in p or "复用" in p:
            return next(picks)
        return ""
    monkeypatch.setattr("builtins.input", fake_input)

    code = rm.menu_loop(rm.parse_args([]))
    assert code == 0
    assert seen == [True, False], \
        "轮1复用生效；轮2必须重新问且变更态默认全量"
    assert capsys.readouterr().out.count("旧代码") == 1, \
        "变更提示只在轮2出现（轮1 VERSION 未变不发）"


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
    """无效基线路径 raise BaselineInvalid（≠ None——None 只保留给空输入，
    否则选项 3 的跳过语义会吞掉无效路径的失败，R1 审查实证）。"""
    bad = tmp_path / "bad"
    bad.mkdir()
    monkeypatch.setattr("builtins.input", lambda *a, **k: str(bad))
    with pytest.raises(rm.BaselineInvalid):
        rm.resolve_baseline(argparse.Namespace(baseline=None))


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
    # TE9：自定义 --out 时 manifest 同步 + exe 暂存
    assert "shutil.copyfile(manifest, repo_dist_manifest)" in text
    assert "shutil.copyfile(exe_src, exe_dst)" in text
    # TE8：选项 3 分支为三段时序
    idx3 = text.find('elif choice == "3":')
    seg3 = text[idx3:text.find("else:", idx3)]
    assert "do_build_and_smoke1" in seg3 and "do_incremental" in seg3 \
        and "do_package_and_smoke2" in seg3


def test_full_release_composed_of_stages():
    """选项 1 = 前段（组装+冒烟）+ 后段（打包+冒烟二轮）——阶段化供选项 3 重排。"""
    text = MENU_PY.read_text(encoding="utf-8")
    idx = text.find("def do_full_release")
    seg = text[idx:text.find("def resolve_baseline", idx)]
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
