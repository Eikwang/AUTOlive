# -*- coding: utf-8 -*-
"""代码层更新包守卫（PR #27：固定代码层文件集，免组装树，无 git diff）。

锁定面：清单同源推导（COPY_ITEMS 剔大载荷）/文件枚举排除面/exe 三态门/
manifest 与应用器真兼容（load_manifest+_validate_rel）/BUILD_MANIFEST 版本锚
随包刷新/同版本拒绝/from_versions 发行窗。真 Tk/文件系统驱动，不 mock 核心。
"""
import json
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))

CODE_SRC = REPO / "Scripts" / "build_code_update.py"
UPDATER_CORE = REPO / "Scripts" / "updater" / "updater_core.py"


@pytest.fixture(scope="module")
def bc():
    import build_code_update as m
    return m


@pytest.fixture(scope="module")
def uc():
    sys.path.insert(0, str(REPO / "Scripts" / "updater"))
    import updater_core as m
    return m


@pytest.fixture()
def fake_repo(tmp_path, monkeypatch, bc):
    """伪造仓库：白名单代码目录/根文件/大载荷名单/anchors/VERSION/exe。"""
    def w(rel: str, data: bytes = b"x"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p
    for f in ("frontend/ui/a.py", "utils/config.py", "danmaku_listener/x.py",
              "frontend/ui/__pycache__/junk.pyc", "frontend/ui/junk.bak",
              "main.py", "webui.py", "config.example.json",
              "Scripts/autolive_entry.py",
              "Scripts/migrate_edtalk_to_realface.py",
              "Scripts/installer/init_shortcuts.ps1",
              "Scripts/installer/diagnostic_mode.bat",
              "Scripts/installer/MicrosoftEdgeWebview2Setup.exe",
              "config/base.json", "config_templates/t.yaml", "licenses/N.txt",
              "models/big.bin", "runtime312/python.exe", "realface/w.bin",
              "apps/gpt-sovits/w.bin", "docs/note.md"):
        w(f, b"payload-" + f.encode())
    w("build_nuitka/webui.dist/AUTOlive.exe", b"EXE" * 100)
    (tmp_path / "VERSION").write_text("1.2.2", encoding="utf-8")
    (tmp_path / "release_anchors.json").write_text(json.dumps(
        {"releases": {"1.2.1": {"commit": "91c958d6"},
                      "1.2.0": {"commit": "dcf1ea51"}}}), encoding="utf-8")
    monkeypatch.setattr(bc, "REPO", tmp_path)
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path))
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=str(tmp_path))
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(tmp_path))
    subprocess.run(["git", "add", "-A"], cwd=str(tmp_path))
    subprocess.run(["git", "commit", "-qm", "init"], cwd=str(tmp_path))
    return tmp_path


def _args(bc, tmp_path, **kw):
    import argparse
    d = {"out": str(tmp_path / "out"), "size_cap_gb": 15.0,
         "vol_size_gb": 7.0, "dry_run": True, "record_anchor": False,
         "allow_stale_exe": False}
    d.update(kw)
    return argparse.Namespace(**d)


# --------------------------------------------------- 清单同源推导 --

def test_plan_derives_from_build_dist(bc):
    """代码层清单与 build_dist 复制清单同源：COPY tops 剔大载荷名单——
    两处清单漂移即守卫红（大载荷名单是单点）。"""
    import build_dist
    plan = bc.code_layer_plan()
    copy_tops = {t for (t, _d, _e, _f) in build_dist.COPY_ITEMS}
    assert set(plan["protected"]) == copy_tops & set(bc.PROTECTED_TOPS)
    assert set(plan["dirs"]) == copy_tops - set(bc.PROTECTED_TOPS)
    assert plan["root_files"] == list(build_dist.ROOT_FILES)
    assert set(plan["root_dirs"]) == set(build_dist.ROOT_DIRS)
    for t in ("runtime312", "models", "realface", "apps"):
        assert t in bc.PROTECTED_TOPS, f"大载荷 {t} 必须在排除名单"


def test_collect_files_exclusions(fake_repo, bc):
    """文件枚举：白名单全集 + __pycache__/*.bak 排除（与组装同款排除面）。"""
    rels, warnings = bc.collect_files()
    assert "frontend/ui/a.py" in rels and "utils/config.py" in rels
    assert "main.py" in rels and "config/base.json" in rels
    assert "Scripts/autolive_entry.py" in rels
    assert "frontend/ui/__pycache__/junk.pyc" not in rels, "__pycache__ 必须排除"
    assert "frontend/ui/junk.bak" not in rels, "*.bak 必须排除"
    assert not any(r.startswith(("models/", "runtime312/", "apps/", "realface/"))
                   for r in rels), "大载荷绝不入包"
    assert not any(r.startswith("docs/") for r in rels), "非随包路径不入包"


# ---------------------------------------------------------- exe 门 --

def test_exe_required_and_missing(fake_repo, bc):
    fake_repo  # noqa —— exe 缺席场景
    (fake_repo / "build_nuitka" / "webui.dist" / "AUTOlive.exe").unlink()
    with pytest.raises(bc.InstallError, match="build_frontend"):
        bc.check_exe(allow_stale=False, watch_rels=["frontend/ui/a.py"])


def test_exe_stale_gate(fake_repo, bc, monkeypatch):
    import os
    exe = fake_repo / "build_nuitka" / "webui.dist" / "AUTOlive.exe"
    st = exe.stat()
    os.utime(exe, (st.st_atime - 10_000, st.st_mtime - 10_000))  # exe 早于代码
    with pytest.raises(bc.InstallError, match="早于最新嵌入代码变更"):
        bc.check_exe(allow_stale=False, watch_rels=["frontend/ui/a.py"])
    got = bc.check_exe(allow_stale=True, watch_rels=["frontend/ui/a.py"])
    assert got == exe, "--allow-stale-exe 覆盖生效（明示自负）"


def test_exe_fresh_passes(fake_repo, bc):
    exe = fake_repo / "build_nuitka" / "webui.dist" / "AUTOlive.exe"
    assert bc.check_exe(allow_stale=False,
                        watch_rels=["frontend/ui/a.py"]) == exe


# ------------------------------------------------------- 打包与清单 --

def test_build_pack_dry_run_and_manifest(fake_repo, bc, uc):
    args = _args(bc, fake_repo)
    plan = bc.build_code_pack(args)
    assert plan["to_version"] == "1.2.2"
    assert plan["from_versions"] == ["1.2.1", "1.2.0"][-bc.RELEASE_WINDOW:] or \
        plan["from_versions"] == ["1.2.0", "1.2.1"], \
        f"from_versions 应为已发行版本窗：{plan['from_versions']}"
    assert plan["exe_bytes"] > 0
    # 真落盘
    args.dry_run = False
    plan = bc.build_code_pack(args)
    m = plan["manifest"]
    out = fake_repo / "out"
    zpath = out / "AUTOlive-1.2.2-update.zip"
    assert zpath.is_file()
    with zipfile.ZipFile(zpath) as zf:
        names = set(zf.namelist())
        assert "AUTOlive.exe" in names, "编译产物必入包（嵌入代码生效载体）"
        assert "BUILD_MANIFEST.json" in names, "版本锚必须随包刷新"
        assert "frontend/ui/a.py" in names
        assert "models/big.bin" not in names and "runtime312/python.exe" not in names
        assert zf.getinfo("BUILD_MANIFEST.json").file_size > 0
        bm = json.loads(zf.read("BUILD_MANIFEST.json"))
        assert bm["version"] == "1.2.2", "装机端版本锚必须刷新到 to_version"
        assert bm.get("source_commit"), "source_commit 随包（报障身份字段）"
    # 应用器真兼容：load_manifest 结构校验 + 路径白名单校验
    loaded = uc.load_manifest(out / "UPDATE_MANIFEST.json")
    assert loaded["from_versions"] == m["from_versions"]
    assert loaded["to_version"] == "1.2.2"
    assert m["deletions"] == [] and m["deleted_count"] == 0
    for rel in m["files"]:
        assert uc._validate_rel(rel, "files") == rel


def test_same_version_refused(fake_repo, bc, monkeypatch):
    monkeypatch.setattr(bc, "_version", lambda: "1.2.1")   # 与锚版本同
    with pytest.raises(bc.InstallError, match="升号"):
        bc.build_code_pack(_args(bc, fake_repo, dry_run=False))


def test_no_anchors_refused(fake_repo, bc, monkeypatch):
    (fake_repo / "release_anchors.json").unlink()
    with pytest.raises(bc.InstallError, match="record-anchor"):
        bc.build_code_pack(_args(bc, fake_repo))


def test_from_versions_window(fake_repo, bc):
    """from_versions = 最近 RELEASE_WINDOW 个已发行版本（升序）——AUTO-23
    起为展示/追溯元数据（应用器门槛改为「当前 < 目标」数值比较）。"""
    window = bc.resolve_from_versions()
    assert window == sorted(window) and len(window) <= bc.RELEASE_WINDOW
    assert "1.2.2" not in window   # 未发行版本不入窗


def test_record_anchor_writes(fake_repo, bc, monkeypatch):
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=str(fake_repo))
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=str(fake_repo))
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(fake_repo))
    subprocess.run(["git", "add", "-A"], cwd=str(fake_repo))
    subprocess.run(["git", "commit", "-qm", "init"], cwd=str(fake_repo))
    monkeypatch.setattr(bc, "_version", lambda: "1.2.2")
    bc.record_anchor()
    data = json.loads((fake_repo / "release_anchors.json").read_text(encoding="utf-8"))
    assert "1.2.2" in data["releases"] and data["releases"]["1.2.2"]["commit"]


def test_builder_source_wiring():
    """源码接线守卫：BUILD_MANIFEST 版本锚写入 + STORE zip + 应用器同格式。"""
    text = CODE_SRC.read_text(encoding="utf-8")
    assert "write_build_manifest_entry" in text
    assert "ZIP_STORED" in text, "与安装器/应用器同口径（跨卷流式读取语义）"
    assert '"format": "autolive-update-manifest/1"' in text
    assert '"deletions": []' in text, "固定集语义：无删除清单"
    assert "RELEASE_WINDOW" in text
    uc_text = UPDATER_CORE.read_text(encoding="utf-8")
    assert '"from_versions"' in uc_text


# ------------------------------------- exe 门：先红后绿（2026-12-30 批） --

def _stale_exe(fake_repo):
    import os
    exe = fake_repo / "build_nuitka" / "webui.dist" / "AUTOlive.exe"
    st = exe.stat()
    os.utime(exe, (st.st_atime - 10_000, st.st_mtime - 10_000))
    return exe


def test_stale_mtime_detects_and_clears(fake_repo, bc):
    """陈旧检测单点（守卫与交互引导共用口径）：旧 exe 报变更时刻，新 exe
    返回 None；非嵌入代码路径不触发。"""
    exe = _stale_exe(fake_repo)
    assert bc.stale_mtime(exe, ["frontend/ui/a.py"]) is not None
    import os
    st = exe.stat()
    os.utime(exe, (st.st_atime + 20_000, st.st_mtime + 20_000))
    assert bc.stale_mtime(exe, ["frontend/ui/a.py"]) is None
    assert bc.stale_mtime(exe, ["models/big.bin"]) is None, "非嵌入代码不触发"


def test_stale_interactive_yes_rebuilds_then_green(fake_repo, bc, monkeypatch):
    """Y 分支（默认）：问询 → 触发重编译 stub → exe 转绿 → 继续打包（不拒绝）。"""
    exe = _stale_exe(fake_repo)
    calls = []
    monkeypatch.setattr(bc, "ask_rebuild", lambda: calls.append("ask") or True)

    def fake_rebuild(exe, newest):
        import os
        calls.append("rebuild")
        st = exe.stat()
        os.utime(exe, (st.st_atime, newest + 60))   # 模拟编译产物落盘变新
        return True

    monkeypatch.setattr(bc, "run_frontend_build", fake_rebuild)
    got = bc.check_exe(allow_stale=False, watch_rels=["frontend/ui/a.py"],
                       interactive=True)
    assert got == exe and calls == ["ask", "rebuild"], "Y=重编译后继续打包"


def test_stale_interactive_no_keeps_red(fake_repo, bc, monkeypatch):
    """n 分支：拒绝重编译 → 维持原 FAIL 文案（--allow-stale-exe 指引不变）。"""
    _stale_exe(fake_repo)

    def boom(*a, **k):
        raise AssertionError("n 分支不得触发重编译")

    monkeypatch.setattr(bc, "ask_rebuild", lambda: False)
    monkeypatch.setattr(bc, "run_frontend_build", boom)
    with pytest.raises(bc.InstallError, match="早于最新嵌入代码变更"):
        bc.check_exe(allow_stale=False, watch_rels=["frontend/ui/a.py"],
                     interactive=True)


def test_stale_unattended_never_asks(fake_repo, bc, monkeypatch):
    """无人值守/CI（非 TTY→interactive=False）：不问不重编，原口径 FAIL；
    --allow-stale-exe 覆盖语义不变。"""
    exe = _stale_exe(fake_repo)

    def boom(*a, **k):
        raise AssertionError("无人值守不得问询/重编译")

    monkeypatch.setattr(bc, "ask_rebuild", boom)
    monkeypatch.setattr(bc, "run_frontend_build", boom)
    with pytest.raises(bc.InstallError, match="早于最新嵌入代码变更"):
        bc.check_exe(allow_stale=False, watch_rels=["frontend/ui/a.py"])
    assert bc.check_exe(allow_stale=True,
                        watch_rels=["frontend/ui/a.py"]) == exe


def test_rebuild_interactive_gate(bc, monkeypatch):
    """交互问询门：仅 standalone 控制台（stdin/stdout 均 TTY）且非 --dry-run。"""
    import argparse
    assert bc._rebuild_interactive(
        argparse.Namespace(dry_run=True)) is False, "--dry-run 不问询"

    class _TTY:
        def isatty(self):
            return True

    class _PIPE:
        def isatty(self):
            return False

    ns = argparse.Namespace(dry_run=False)
    monkeypatch.setattr(bc.sys, "stdin", _TTY())
    monkeypatch.setattr(bc.sys, "stdout", _TTY())
    assert bc._rebuild_interactive(ns) is True
    monkeypatch.setattr(bc.sys, "stdout", _PIPE())
    assert bc._rebuild_interactive(ns) is False, "stdout 重定向（--menu/CI）→ 无人值守"
