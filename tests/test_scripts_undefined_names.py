# -*- coding: utf-8 -*-
"""Scripts 构建链静态"未定义名"守卫（2026-12-28，AUTO-21）。

背景：build_installer.py 缺 `import os`（a3ceb065 引入），1.2.2/1.3.0 安装器
构建均卡 NameError。runtime312 未装 pyflakes，这里用精简 AST 检查替代：
收集 import/赋值目标/函数与类定义/参数/except 名/for·with·推导式目标后，
对 Load 态 Name 求差集，排除 builtins 与模块级 dunder。

先红后绿：本文件先落（守卫红于 build_installer.py 的 os）→ 补 import → 绿。
"""
import ast
import builtins
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "Scripts"

# Scripts 顶层 + 构建链子包（installer/updater）——glob 用相对模式（Path.glob 限制）
SCRIPT_GLOBS = ["*.py", "installer/*.py", "updater/*.py"]

_BOUND_BUILTINS = set(dir(builtins))
_MODULE_DUNDERS = {
    "__name__", "__file__", "__doc__", "__package__", "__spec__",
    "__builtins__", "__loader__", "__cached__", "__annotations__",
}


def _collect_bound(tree) -> set:
    """收集源码树内所有被绑定的名字（含 builtins 与模块级 dunder）。"""
    bound = _BOUND_BUILTINS | _MODULE_DUNDERS
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    bound.add(alias.asname or alias.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            # 赋值目标、for/with/推导式目标、walrus 等（Store/Del 皆视为绑定）
            bound.add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
    return bound


def undefined_names(source: str) -> list:
    """返回源码中 Load 态但从未绑定的名字（排序去重）。"""
    tree = ast.parse(source)
    bound = _collect_bound(tree)
    return sorted({
        node.id for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        and node.id not in bound
    })


def _script_paths() -> list:
    paths = []
    for pattern in SCRIPT_GLOBS:
        paths.extend(sorted(SCRIPTS_DIR.glob(pattern)))
    return paths


def test_checker_detects_missing_import(tmp_path):
    """守卫自证红：无 import 的 os.environ 必须被点名。"""
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import sys\n\n\ndef main():\n    return dict(os.environ)\n",
        encoding="utf-8",
    )
    findings = undefined_names(bad.read_text(encoding="utf-8"))
    assert "os" in findings


def test_checker_precision_no_false_positives(tmp_path):
    """守卫自证不误报：函数定义/参数/for·with·推导式/except/walrus/别名导入
    均应计入绑定集，不产生发现。"""
    good = tmp_path / "good.py"
    good.write_text(
        "import sys as _sys\n"
        "from pathlib import Path\n"
        "from os import pathsep as SEP\n"
        "\n"
        "\n"
        "def run(*args, **kwargs):\n"
        "    items = [p for p in args if p]\n"
        "    for i, item in enumerate(items):\n"
        "        with Path(str(i)) as fh:\n"
        "            pass\n"
        "    try:\n"
        "        _sys.stdout.write('')\n"
        "    except OSError as exc:\n"
        "        kwargs['err'] = str(exc)\n"
        "    if (walrus := len(items)) > 0:\n"
        "        return walrus\n"
        "    return None\n"
        "\n"
        "\n"
        "class Runner:\n"
        "    def go(self):\n"
        "        return run()\n"
        "\n"
        "\n"
        "RESULT = Runner().go()\n",
        encoding="utf-8",
    )
    assert undefined_names(good.read_text(encoding="utf-8")) == []


def test_build_installer_undefined_names_clean():
    """事件回归锁：build_installer.py 不得再缺 import（os.environ/os.pathsep）。"""
    src = (SCRIPTS_DIR / "build_installer.py").read_text(encoding="utf-8")
    assert undefined_names(src) == []


def test_all_scripts_undefined_names_clean():
    """全量守卫：Scripts 构建链脚本静态无未定义名（先红后绿口径的绿态）。"""
    problems = {}
    for path in _script_paths():
        findings = undefined_names(path.read_text(encoding="utf-8"))
        if findings:
            problems[str(path.relative_to(REPO))] = findings
    assert problems == {}
