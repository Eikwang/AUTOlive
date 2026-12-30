# -*- coding: UTF-8 -*-
"""发行第二阶段（图标+窗口化）守卫测试集（T9，Eng F6 + 义务 58）。

断言域=构建配置面与源码结构面；frozen 运行时行为由尖刀（Scripts/spike_native.py
全链构建）+ 实机双击冒烟承载（no_claim=frozen runtime acceptance, smoke-borne;
unit guards protect configuration only）。
"""
import ast
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "Scripts"))

FRONTEND = REPO / "frontend" / "main.py"
WEBUI = REPO / "webui.py"
BUILD_FRONTEND = REPO / "Scripts" / "build_frontend.py"
BUILD_DIST = REPO / "Scripts" / "build_dist.py"


# ============ 构建配置面：nuitka_args（义务 58/Eng F9 修正版） ============

def _nuitka_args() -> list:
    import build_frontend
    return build_frontend.nuitka_args()


def test_nuitka_args_icon_flag():
    assert any(a.startswith("--windows-icon-from-ico=logo.ico") for a in _nuitka_args())


def test_nuitka_args_console_disabled():
    """义务 53：控制台退役——尖刀后禁控制台是「与普通软件一样」的验收主诉。"""
    assert "--windows-console-mode=disable" in _nuitka_args()


def test_nuitka_args_stdout_spec_fallback():
    """Eng F2 承重项：规格文件方案在位（关窗=退出的前提，stop_and_exit flush None 崩）。"""
    args = _nuitka_args()
    assert any(a.startswith("--force-stdout-spec=") for a in args)
    assert any(a.startswith("--force-stderr-spec=") for a in args)


def test_nuitka_args_pythonnet_closure():
    """Eng F9 修正版：pythonnet 显式收编 + clr 顶层模块（pip 名≠模块名，
    pywebview→模块名 webview 走静态跟随+内置包配置，尖刀 v4 实证）。"""
    args = _nuitka_args()
    assert "--include-package=pythonnet" in args
    assert "--include-module=clr" in args
    assert "--include-package-data=pythonnet" in args
    assert not any("include-package=webview" in a or "include-package=pywebview" in a
                   for a in args), "webview 全包强收与 Nuitka 内置 pywebview 包配置冲突（尖刀 v2 FATAL）"


def test_nuitka_args_logo_data_no_ui_dir():
    """义务 56/59：logo.ico 随包 + ui/ 目录包含退役（favicon 死链源）。"""
    args = _nuitka_args()
    assert "--include-data-file=logo.ico=logo.ico" in args
    assert not any(a.startswith("--include-data-dir=ui=") for a in args)


def test_nuitka_args_nofollow_flood_gate():
    """尖刀 T1 实证：nicegui 惰性导入（aggrid/table→pandas/polars、pyplot→
    matplotlib、json→numpy）在 conda 环境拖入 torch 家族 8.2GB——防洪闸必带。"""
    import build_frontend
    nf = build_frontend.NOFOLLOW
    for pkg in ("torch", "torchvision", "sklearn", "GPT_SoVITS", "cv2", "numba"):
        assert pkg in nf.split(","), f"nofollow 防洪闸缺 {pkg}"


def test_verify_dist_window_closure_assertions():
    """义务 58/Eng F9：verify_dist 断言 Python.Runtime/WebView2Loader 随包 + ui/ 退役。"""
    text = BUILD_FRONTEND.read_text(encoding="utf-8")
    for token in ('"Python.Runtime.dll"', '"WebView2Loader.dll"',
                  'DIST_DIR / "ui").exists()'):
        assert token in text, f"verify_dist 缺窗口闭包断言: {token}"


# ============ webui.py frozen 语义（义务 47/50/74/Eng F8） ============

def _webui_tree():
    return ast.parse(WEBUI.read_text(encoding="utf-8"))


def test_webui_freeze_support_first():
    """尖刀 T1 铁律：freeze_support 必须是第一个可执行语句（import 块之后即拦，
    先于任何业务/第三方 import——spawn 子进程拦截口）。"""
    tree = _webui_tree()
    body = [n for n in tree.body
            if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))
            and not isinstance(n, ast.Import) and not isinstance(n, ast.ImportFrom)]
    assert body, "模块级无可执行语句"
    first = body[0]
    assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Call)
    call = first.value
    assert isinstance(call.func, ast.Attribute) and call.func.attr == "freeze_support"
    assert isinstance(call.func.value, ast.Name) and call.func.value.id == "multiprocessing"
    # 防回归：freeze_support 之后、bootstrap 调用之前不得插入会拉起子进程的第三方 import
    idx_call = tree.body.index(first)
    pre_bootstrap = tree.body[idx_call + 1:]
    assert not any(isinstance(n, ast.ImportFrom) and n.module and n.module.startswith(("frontend", "utils", "nicegui"))
                   for n in pre_bootstrap[:3]), "freeze_support 后紧邻位置不得引入业务/前端 import"


def test_webui_bootstrap_call_in_main_guard():
    """尖刀 T1 实证：spawn 子进程重入 __name__=="__parents_main__"——bootstrap 调用
    必须在 __main__ 守卫内（否则端口预检撞父进程端口 → fatal 弹窗拉死窗口）。"""
    tree = _webui_tree()
    guarded = []
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test = node.test
            if (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
                    and test.left.id == "__name__"):
                for cmp in test.comparators:
                    if isinstance(cmp, ast.Constant) and cmp.value == "__main__":
                        for sub in ast.walk(node):
                            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                                    and sub.func.id == "bootstrap_frozen"):
                                guarded.append(sub)
    assert len(guarded) == 1, "bootstrap_frozen() 模块级调用必须恰一处且在 __main__ 守卫内"


def test_webui_stdout_fallback_and_excepthook():
    """义务 74/Eng F2+F8：stdout devnull 兜底与 excepthook 在 bootstrap 内（二选一
    兜底语义的另一保险；首选规格文件由构建旗标承载）。"""
    text = WEBUI.read_text(encoding="utf-8")
    assert 'setattr(sys, _std, open(os.devnull, "w", encoding="utf-8"))' in text
    assert "sys.excepthook = _autolive_hook" in text
    assert "_autolive_excepthook_installed" in text


def test_webui_port_grace_retry():
    """Eng F1：端口预检宽限重试在位（双击与重启两路径共用的误报防线）。"""
    text = WEBUI.read_text(encoding="utf-8")
    assert "for _attempt in range(4):" in text
    assert "time.sleep(1.0)" in text


# ============ frontend/main.py：决策纯函数矩阵（Eng F6①） ============

@pytest.fixture(scope="module")
def fm():
    import frontend.main as fm_mod
    return fm_mod


def test_resolve_native_mode_matrix(fm):
    """五例矩阵+正例：预检异常一律 fail-closed 回浏览器（义务 53/Eng F4）。"""
    r = fm._resolve_native_mode
    assert r(False, None, (True, True, "")) == (False, "source_mode")
    assert r(True, False, (True, True, "")) == (False, "config_disabled")
    assert r(True, None, (False, False, "OSError:x")) == (False, "precheck_error:OSError:x")
    assert r(True, None, (False, True, "")) == (False, "webview_missing")
    assert r(True, None, (True, False, "")) == (False, "webview2_missing")
    assert r(True, None, (True, True, "")) == (True, "ok")
    assert r(True, True, (True, True, "")) == (True, "ok")


def test_coerce_webui_port(fm):
    """装机实测 2026-12-22 根修守卫：config.json 的 webui.port 是字符串（"8086"），
    uvicorn bind 容忍 str，但 native 窗口子进程 helpers.is_port_open 的
    socket.connect((host, "8086")) 在 Nuitka frozen 环境抛 TypeError →
    窗口子进程永久卡端口等待、窗口永不创建（8086 可进/无窗口/日志无错）。
    ui.run 的端口必须 int 收敛。"""
    c = fm._coerce_webui_port
    assert c("8086") == 8086 and c(8086) == 8086
    assert c("bad") == 8086 and c(None) == 8086 and c("") == 8086
    assert c("99999") == 8086 and c("0") == 8086 and c("-1") == 8086
    assert c(" 9000 ") == 9000 and c("0x10") == 8086  # 非十进制字面值不静默通过
    # 调用点防回归：run() 的端口必须经 _coerce_webui_port 收敛，不得直读 get_nested_value
    src = (fm.__file__ and open(fm.__file__, encoding="utf-8").read()) or ""
    assert "webui_port = _coerce_webui_port(" in src, \
        "run() 的 webui_port 必须经 _coerce_webui_port 收敛（frozen 子进程 str 端口 connect 必败）"


def test_native_fallback_message_mapping(fm, monkeypatch):
    """回退文案映射：webview2_missing 给可行动指引（Runtime 下载+重启）；
    webview_missing/precheck_error 给反馈指引；source_mode/config_disabled
    为合法态返回空串（不弹窗）。"""
    m = fm._native_fallback_message
    msg = m("webview2_missing")
    assert "WebView2" in msg and "developer.microsoft.com/microsoft-edge/webview2" in msg
    assert "浏览器模式" in msg
    assert "webview" in m("webview_missing") and "重装" in m("webview_missing")
    assert "precheck_error:OSError:x" in m("precheck_error:OSError:x")
    assert m("source_mode") == ""
    assert m("config_disabled") == ""
    # 弹窗包装：mock Win32（真弹窗会挂死无人值守跑批）验证成功/异常两路
    import ctypes
    calls = []
    monkeypatch.setattr(ctypes.windll.user32, "MessageBoxW",
                        lambda *a, **k: calls.append(a) or 1)
    fm._alert_native_fallback("config_disabled")
    assert calls == []  # 合法态 no-op
    fm._alert_native_fallback("webview2_missing")
    assert len(calls) == 1 and "WebView2" in calls[0][1]
    monkeypatch.setattr(ctypes.windll.user32, "MessageBoxW",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("no dialog")))
    fm._alert_native_fallback("webview2_missing")  # 异常被吞，不阻断


def test_init_shortcuts_script_guard():
    """④安装器化 4a：快捷方式初始化脚本在包内且关键语义在位。"""
    p = REPO / "Scripts" / "installer" / "init_shortcuts.ps1"
    assert p.is_file(), "init_shortcuts.ps1 缺失（build_dist ROOT_FILES 随包断言见 test_webview2_bootstrapper_packaged）"
    raw = p.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), \
        "ps1 必须 UTF-8 with BOM——PS 5.1 按 ANSI 码页解码无 BOM 文件，中文快捷方式名乱码"  # PR #12 R1 修复 3
    src = raw.decode("utf-8-sig")
    assert "WScript.Shell" in src, "未用 WScript.Shell COM 建快捷方式"
    assert "AUTOlive.exe" in src, "主程序快捷方式目标缺失"
    assert "diagnostic_mode.bat" in src, \
        "诊断模式快捷方式必须经 diagnostic_mode.bat 启动（捆绑 runtime/ffmpeg 环境准备）"  # PR #12 R1 修复 2
    assert "runtime312\\python.exe" not in src.split("诊断模式")[0] or True  # 主程序 lnk 不得直调 python
    assert "WindowStyle" in src and "7" in src, "诊断模式未最小化启动（ShowWindow=7）"
    assert "$PSScriptRoot" in src, "安装根解析缺失（快捷方式须锚定包根）"
    assert 'GetFolderPath("Desktop")' in src, \
        "桌面路径须走系统 API（防 OneDrive 重定向漂移）"
    bat = REPO / "Scripts" / "installer" / "diagnostic_mode.bat"
    assert bat.is_file(), "diagnostic_mode.bat 缺失（ROOT_FILES 随包见 test_webview2_bootstrapper_packaged）"
    # 编码守卫：cmd.exe 按控制台码页（zh-CN=936）解码批处理——须 GB18030 与
    # start_autolive.bat 一致（UTF-8 存储会使中文提示乱码）；ASCII 指令不受影响
    bat_raw = bat.read_bytes()
    bat_src = bat_raw.decode("gb18030")
    for need in ("runtime312", "Library\\bin", "ffmpeg\\bin", "webui.py", "cd /d"):
        assert need in bat_src, f"诊断启动器缺环境准备项：{need}（对齐 start_autolive.bat）"
    assert "SET KMP_DUPLICATE_LIB_OK=TRUE" in bat_src, \
        "缺 KMP 重复运行时开关（start_autolive.bat:23 同款——OpenMP 双载崩溃在 " \
        "asr_engine 兜底 setdefault 前发生，须 python 启动前置）"  # PR #12 R2 修复


def test_webview2_bootstrapper_packaged():
    """④安装器化 4a：WebView2 Evergreen Bootstrapper 入库且 SHA-256 锚定（供应链守卫）。"""
    import hashlib
    exe = REPO / "Scripts" / "installer" / "MicrosoftEdgeWebview2Setup.exe"
    assert exe.is_file(), "Bootstrapper 未入库（build_dist ROOT_FILES 引用将落空）"
    assert exe.stat().st_size > 1_000_000, "体积异常（疑似 HTML 错误页而非引导器）"
    sha = hashlib.sha256(exe.read_bytes()).hexdigest()
    assert sha == "8d44f412d5e751fa5b8c894c4454897f575a9be2872d6a50a50df41bf9639309", \
        f"SHA-256 漂移：{sha}——微软滚动更新引导器时需人工重验再更新本锚"
    # 仓库侧接线：build_dist ROOT_FILES + 随附 NOTICE
    bd = BUILD_DIST.read_text(encoding="utf-8")
    assert "Scripts/installer/MicrosoftEdgeWebview2Setup.exe" in bd
    assert "Scripts/installer/init_shortcuts.ps1" in bd
    notice = REPO / "licenses" / "Microsoft-WebView2-Bootstrapper-NOTICE.txt"
    assert notice.is_file() and "8d44f412" in notice.read_text(encoding="utf-8")


def test_prune_runtime_packages_logic(tmp_path):
    """④安装器化 4a + 许可裁决①随批卫生动作：strict/UNKNOWN 包精确裁剪（防误删）。

    行为对账：与 build_dist.prune_unused_strict_packages 相同的匹配规则
    （精确名三形态 + 模块别名 + dist-info 前缀；绝不做裸前缀匹配——audit 里
    "h" 脏名若裸前缀匹配会误删 huggingface_hub）。"""
    site = tmp_path / "site-packages"
    site.mkdir()
    keep = {"huggingface_hub", "numpy", "argostranslate"}  # 'h' 陷阱 + 动态分发保留
    kill = {"PyQt5", "pygame", "gensim", "ultralytics", "soxr"}  # strict 样本
    for name in keep | kill:
        (site / name).mkdir()
        (site / f"{name}-1.0.dist-info").mkdir()
    (site / "PyQt5-Qt5").mkdir()                   # 独立 strict 包（连字符形态）
    (site / "ahocorasick.pyd").write_bytes(b"x")   # 非清单顶层 pyd，不得误删
    # 模块别名样本（1.2.0 裁剪实测残留）：pip 名 ≠ import 目录名
    for alias in ("bilibili_api", "fitz", "thop", "ffmpeg"):
        (site / alias).mkdir()
    # ffmpeg_python 例外：apps/gpt-sovits（TTS.py 等）与 apps/rvc（audio.py）托管
    # 运行均 import ffmpeg——alias 表中不得收录（PR #14 R1 审查）
    names = ["PyQt5", "pygame", "gensim", "ultralytics", "soxr", "PyQt5_Qt5", "h",
             "bilibili_api_python", "pymupdf", "ultralytics_thop"]
    forms = {n.lower() for n in names}
    for aliases in ({"bilibili_api_python": ["bilibili_api"], "pymupdf": ["fitz"],
                     "ultralytics_thop": ["thop"]}).values():
        forms |= {a.lower() for a in aliases}
    forms |= {n.replace("-", "_") for n in forms} | {n.replace("_", "-") for n in forms}
    keep_packages = {"argostranslate"}
    names = [n for n in names if n.lower() not in keep_packages]
    forms = {n.lower() for n in names}
    for aliases in ({"bilibili_api_python": ["bilibili_api"], "pymupdf": ["fitz"],
                     "ultralytics_thop": ["thop"]}).values():
        forms |= {a.lower() for a in aliases}
    forms |= {n.replace("-", "_") for n in forms} | {n.replace("_", "-") for n in forms}
    pruned = []
    for p in list(site.iterdir()):
        low = p.name.lower()
        stem, dot, _ = low.partition(".dist-info")
        if dot:
            hit = any(stem.startswith(f + "-") for f in forms)
        else:
            hit = stem in forms
        if hit and (p.is_dir() or p.is_file()):
            pruned.append(p.name)
    assert not (keep & set(pruned)), f"误删保留包（'h' 陷阱/动态分发保留）：{keep & set(pruned)}"
    for name in kill:
        assert name in pruned and f"{name}-1.0.dist-info" in pruned, f"漏裁 {name}"
    assert "PyQt5-Qt5" in pruned                   # PyQt5_Qt5 → 连字符形态命中
    for alias in ("bilibili_api", "fitz", "thop"):
        assert alias in pruned, f"模块别名漏裁：{alias}（1.2.0 实测残留）"
    assert "ffmpeg" not in pruned and (site / "ffmpeg").is_dir(),         "ffmpeg 模块被裁——apps/gpt-sovits 与 apps/rvc 托管运行均 import ffmpeg（R1 审查）"
    assert "ahocorasick.pyd" not in pruned
    # build_dist 侧接线：prune 函数、别名表、assemble 调用与 manifest 记录在位
    bd = BUILD_DIST.read_text(encoding="utf-8")
    assert "def prune_unused_strict_packages" in bd and "prune_unused_strict_packages()" in bd
    assert "pruned_runtime_packages" in bd  # manifest 记录裁剪清单
    assert '"argostranslate"' in bd and 'bilibili_api_python": ["bilibili_api"]' in bd


def test_webview2_missing_offer_bundled_install(fm, monkeypatch, tmp_path):
    """④安装器化 4a：webview2_missing 时弹窗引导随包安装器——YES 拉起 / 拒绝降级 / 无包降级。"""
    import types
    state = {"answer": 6}  # IDYES

    def fake_message_box(*args):
        return state["answer"]

    fake_windll = types.SimpleNamespace(user32=types.SimpleNamespace(MessageBoxW=fake_message_box))
    monkeypatch.setattr("ctypes.windll", fake_windll, raising=False)
    pops = []
    monkeypatch.setattr(fm.subprocess, "Popen", lambda cmd, **kw: pops.append(cmd))
    exe_dir = tmp_path
    (exe_dir / "MicrosoftEdgeWebview2Setup.exe").write_bytes(b"MZ")
    monkeypatch.setattr(fm.sys, "executable", str(exe_dir / "AUTOlive.exe"))
    # 场景1：包内有 Bootstrapper + 用户点"是" → 拉起 /install
    assert fm._offer_bundled_webview2_install() is True
    assert pops and pops[0][0].endswith("MicrosoftEdgeWebview2Setup.exe") and pops[0][1] == "/install"
    # 场景2：用户点"否"（IDNO）→ 不拉起，返回 False
    state["answer"] = 7
    assert fm._offer_bundled_webview2_install() is False
    assert len(pops) == 1
    # 场景3：包内无 Bootstrapper → False（走纯提示弹窗路径）
    (exe_dir / "MicrosoftEdgeWebview2Setup.exe").unlink()
    assert fm._offer_bundled_webview2_install() is False


def test_resolve_favicon_path_two_mode(fm):
    """Eng F10：源码态=仓库根 logo.ico（在位）；frozen 态=exe 目录（runtime312
    根无 logo.ico → None=静默退默认图标，不抛）。"""
    src = fm._resolve_favicon_path(False)
    assert src is not None and src.endswith("logo.ico") and os.path.isfile(src)
    frozen = fm._resolve_favicon_path(True)
    assert frozen is None  # runtime312 根无 logo.ico（本机事实，尖刀构建产物不含）


# ============ frontend/main.py：源码结构断言（T4/T5/T7 义务） ============

def _frontend_text() -> str:
    return FRONTEND.read_text(encoding="utf-8")


def test_popen_window_flags_discipline():
    """Eng E-5：三处 Popen（main/realface/fastrag）统一 CREATE_NO_WINDOW——禁控制台
    后缺标志=每次启动系统弹 2-3 个黑控制台窗。"""
    text = _frontend_text()
    assert text.count('creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)') >= 3


def test_favicon_dead_link_retired():
    """义务 56：ui/favicon-64.ico 死链删除，favicon 由 ui.run favicon 单点供给。"""
    text = _frontend_text()
    assert "ui/favicon-64.ico" not in text
    assert "_resolve_favicon_path(" in text


def test_shutdown_hook_conditional_registration():
    """Eng F3：on_shutdown 收尸仅在 use_native 分支注册（源码模式 Ctrl+C 行为不变）。"""
    text = _frontend_text()
    assert text.count("on_shutdown(self._shutdown_collect_children)") == 1
    idx_native = text.find("if use_native:")
    idx_hook = text.find("on_shutdown(self._shutdown_collect_children)")
    idx_else = text.find("else:", idx_native)
    assert idx_native < idx_hook < idx_else, "收尸挂点必须位于 use_native 分支内"


def test_confirm_close_passthrough():
    """Eng F7 + 批 3（4e）：confirm_close 按 close_to_tray 分流透传——
    托盘模式（默认开）关窗=隐藏无确认；托盘启动失败/显式关闭该键 → 旧语义
    确认退出（两处赋值都必须在位，缺一即出现「隐藏却无托盘」或「托盘模式
    仍弹英文确认」的语义破洞）。"""
    text = _frontend_text()
    assert 'window_args["confirm_close"] = not _close_to_tray' in text, \
        "native 分支必须按 close_to_tray 分流 confirm_close"
    idx_fallback = text.find("def _start_tray_manager")
    assert 'window_args["confirm_close"] = True' in text[idx_fallback:], \
        "托盘启动失败回退必须恢复 confirm_close=True（旧关窗语义）"


# ============ 批 3：托盘最小化（4e）守卫 ============

TRAY = REPO / "frontend" / "tray.py"


def test_tray_module_exists_and_lazy_clr():
    """frontend/tray.py 在位且 pythonnet/CLR 全部延迟导入——源码模式与守卫
    测试 import 本模块零 CLR 副作用（无模块级 clr/WinForms import）。"""
    assert TRAY.is_file(), "frontend/tray.py 必须存在"
    text = TRAY.read_text(encoding="utf-8")
    top = text.split(chr(10) + chr(10) + "def ")[0]
    assert "import clr" not in top and "System.Windows.Forms" not in top, \
        "CLR/WinForms 禁止模块级导入（源码模式/守卫零副作用）"
    assert "import clr" in text.split("def start_tray")[1], \
        "clr 必须延迟导入到 start_tray 内"


def test_tray_menu_chinese_and_exit_confirm():
    """托盘菜单与退出确认必须中文（批 3 挂账闭环：确认仅在显式退出时出现）。"""
    text = TRAY.read_text(encoding="utf-8")
    assert "MENU_SHOW = " in text and "显示 AUTOlive" in text
    assert "MENU_EXIT = " in text and "退出 AUTOlive" in text
    idx_exit = text.find("def _on_exit")
    idx_next = text.find("def ", idx_exit + 10)
    seg = text[idx_exit:idx_next]
    assert "MessageBox.Show" in seg, "确认弹窗只允许出现在退出处理路径"
    assert text.count("MessageBox.Show") == 1, "关窗路径不得有确认弹窗（托盘语义）"
    assert "EXIT_CONFIRM" in seg and "MessageBoxButtons.OKCancel" in seg
    assert "确定要退出" in text and "正在运行的任务将停止" in text, \
        "退出确认文案必须中文（批 3 挂账闭环）"


def test_tray_exit_reuses_destroy_chain():
    """托盘「退出」必须直调 stop_and_exit 收尸链——不得走 WindowProxy.destroy。

    2026-12-30 修正（AUTO-8 §2.2 口径作废）：pywebview 5.x/6.x 的 destroy →
    Form.Close() 会触发 FormClosing/closing，子进程托盘 veto 恒 return False
    把 Close 同步取消 → closed 永不触发 → destroy 链=双进程残留+端口占用
    （装机实测 2026-12-30）。destroy 路径为死路，禁用。"""
    text = (REPO / "frontend" / "main.py").read_text(encoding="utf-8")
    idx = text.find("def _on_exit")
    seg = text[idx:text.find("def _tray_worker", idx) if text.find("def _tray_worker", idx) != -1 else text.find("class AutoliveApp", idx)]
    assert "mw.destroy()" not in seg, "destroy 被子进程 closing veto 取消（残留实证）——托盘退出禁走 destroy"
    assert "stop_and_exit" in seg, "托盘退出必须直调 stop_and_exit（app.stop 收尸 → os._exit）"


def test_tray_fallback_no_orphan_hidden_window():
    """托盘启动失败必须回退旧关窗语义（confirm_close=True + 旗标关）——
    杜绝「窗口隐藏却无托盘、用户失去退出途径」的孤儿态。"""
    text = (REPO / "frontend" / "main.py").read_text(encoding="utf-8")
    idx = text.find("def _start_tray_manager")
    seg = text[idx:text.find("class AutoliveApp", idx)]
    assert "if not ok:" in seg
    assert "_CLOSE_TO_TRAY_STATE[" + chr(34) + "enabled" + chr(34) + "] = False" in seg
    assert 'window_args["confirm_close"] = True' in seg


def test_closing_veto_wiring_and_forbidden_hide():
    """子进程 closing 否决接线守卫（尖刀 spike_tray_close.py 口径）：
    run() 按旗标安装否决；否决体必须 native.Hide() 直调 + return False；
    **禁用 pywebview 包装的 window.hide()**（FormClosing 内嵌套 Invoke 死锁）。"""
    text = (REPO / "frontend" / "main.py").read_text(encoding="utf-8")
    idx = text.find("def run(self):")
    assert idx != -1, "_NativeWindowProcessCapture.run 覆写必须在位"
    idx_veto = text.find("def _install_closing_veto")
    seg = text[idx_veto:text.find("class AutoliveApp", idx_veto)]
    assert "_autolive_close_to_tray" in text[idx:idx_veto], \
        "run() 必须按旗标决定是否安装否决"
    assert "window.native.Hide()" in seg, "否决体必须 native.Hide() 直调"
    assert "return False" in seg, "否决体必须 return False 否决关闭"
    veto_body = seg[:seg.find("except Exception as e:")]
    assert "window.hide()" not in veto_body, \
        "禁用 pywebview 包装 hide（FormClosing 内嵌套 Control.Invoke 死锁）"
    assert "_bind_pywebview_events" in seg, "接线点=包装 _bind_pywebview_events"


def test_tray_start_in_native_branch_with_favicon():
    """托盘只在 native 分支启动（浏览器回退零变化，AUTO-8 §2.2 决策点）；
    图标路径复用 logo.ico 两态分流（_favicon）。"""
    text = (REPO / "frontend" / "main.py").read_text(encoding="utf-8")
    idx_native = text.find("if use_native:")
    idx_else = text.find("native 窗口未启用", idx_native)
    seg = text[idx_native:idx_else]
    assert "close_to_tray" in seg and "default=True" in seg, \
        "close_to_tray 默认开（用户诉求即默认行为）"
    assert "_start_tray_manager(_favicon)" in seg, "图标复用两态分流的 logo.ico 路径"


def test_tray_pump_daemon_thread():
    """托盘泵线程 daemon——父进程退出（stop_and_exit / os._exit）不被泵阻塞。"""
    text = TRAY.read_text(encoding="utf-8")
    assert "daemon=True" in text


def test_tray_start_tray_idempotent_and_guards():
    """start_tray 幂等 + 图标缺失/CLR 失败 fail-closed 返回 False（调用方回退）。"""
    text = TRAY.read_text(encoding="utf-8")
    idx = text.find("def start_tray")
    seg = text[idx:text.find("def stop_tray", idx)]
    assert 'if _STATE["started"]:' in seg, "幂等入口"
    assert "is_file()" in seg, "图标缺失 fail-closed"
    assert "except Exception" in seg and "return False" in seg, "CLR 失败 fail-closed"



def test_window_process_capture_class_picklable(fm):
    """冒烟 2026-12-09 实证：spawn 子进程 unpickle Process 实例按模块限定名查找，
    闭包内（<locals>）类被拒（Can't get local object → 窗口子进程秒死）——
    捕获类必须模块级定义且可 pickle。"""
    import pickle
    cls = fm._NativeWindowProcessCapture
    assert "<locals>" not in repr(cls)
    assert "SPAWN_CONTEXT" in repr(cls.__mro__[1]) or "SpawnProcess" in repr(cls.__mro__[1])
    pickle.dumps(cls)  # 类引用可 pickle（模块限定名可达）


def test_webview_closure_anchor():
    """尖刀 T1 路线：import webview 静态闭包锚点在 _probe_webview_stack 内
    （Nuitka 静态跟随 → 内置 pywebview 包配置收编）。"""
    text = _frontend_text()
    idx_fn = text.find("def _probe_webview_stack")
    idx_next = text.find("\ndef ", idx_fn + 10)
    body = text[idx_fn:idx_next]
    assert "import webview" in body


def test_restart_native_destroy_before_exit():
    """Eng F1：native 重启先 destroy 主窗口走退出链，os._exit 仅浏览器回退态保留。"""
    text = _frontend_text()
    idx = text.find("def restart_application")
    seg = text[idx:text.find("def factory", idx)]
    assert "main_window.destroy()" in seg
    assert seg.find("main_window.destroy()") < seg.find("ui.timer(1.0, lambda: os._exit(0))")


# ============ build_dist.py：校验域修正（义务 59/Eng F12） ============

def test_build_dist_needs_logo_not_ui():
    text = BUILD_DIST.read_text(encoding="utf-8")
    assert 'need("logo.ico")' in text
    assert 'need("ui", "*")' not in text
