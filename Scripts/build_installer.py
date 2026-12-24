# -*- coding: UTF-8 -*-
"""安装器构建脚本（发行线第二批 4b，2026-12-23）。

把 Scripts/installer/installer.py（tkinter 向导 + 跨卷解包核心）用 Nuitka
onefile 编译为单文件安装器 exe，随分卷一起分发（体积 ~20-50MB，独立于
55G 载荷——分卷是数据、安装器是程序，二者一次下载各自校验）。

用法（在仓库根）：
    runtime312\\python.exe Scripts\\build_installer.py            # 构建
    runtime312\\python.exe Scripts\\build_installer.py --no-uac   # 构建机冒烟版（免 UAC 提权，勿分发）
    runtime312\\python.exe Scripts\\build_installer.py --report-only  # 仅校验产物

产物：dist\\AUTOlive-<VERSION>-Setup.exe（与分卷同目录分发）。
默认带 requireAdministrator manifest（安装器常规 UAC 行为：C 盘根建目录
与全局快捷方式需要）；构建机自动化冒烟用 --no-uac 关闭以免弹 UAC。
"""
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

BUILD_DIR = REPO / "build_nuitka"
SOURCE = REPO / "Scripts" / "installer" / "installer.py"

# ---------------------------------------------------- Tcl/Tk DLL 收编 --
# 根因（1.2.1 实证）：Nuitka tk-inter 插件在 conda 布局 runtime 下只拷
# tcl/tk 数据文件，不拷 tcl86t.dll/tk86t.dll（在 <env>\Library\bin）——
# _tkinter.pyd 导入失败，控制台禁用形态静默 exit=1（双击无响应）。
# 显式收编两 DLL + 构建后核验，不赌插件行为（Nuitka 4.3.5→升级前长期在位）。

TK_DLL_NAMES = ("tcl86t.dll", "tk86t.dll")


def find_tk_dlls() -> list:
    """定位运行时环境里的 Tcl/Tk DLL（conda 布局 Library\bin 优先）。"""
    base = Path(sys.base_prefix if hasattr(sys, "base_prefix") else sys.prefix)
    exe_dir = Path(sys.executable).resolve().parent
    seen = []
    for d in (exe_dir / "Library" / "bin", base / "Library" / "bin",
              base, exe_dir):
        if d.is_dir():
            for name in TK_DLL_NAMES:
                p = d / name
                if p.is_file() and p not in seen:
                    seen.append(p)
    return seen


def payload_dir() -> Path:
    """Nuitka 保留的独立形态目录（dist 优先，onefile-build 兜底）。"""
    stem = SOURCE.stem
    for name in (f"{stem}.dist", f"{stem}.onefile-build"):
        d = BUILD_DIR / name
        if d.is_dir():
            return d
    return BUILD_DIR / f"{stem}.dist"



# ---------------------------------------------------- Tcl/Tk DLL 收编 --
# 根因（1.2.1 实证）：Nuitka tk-inter 插件在 conda 布局 runtime 下只拷
# tcl/tk 数据文件，不拷 tcl86t.dll/tk86t.dll（在 <env>\Library\bin）——
# _tkinter.pyd 导入失败，控制台禁用形态静默 exit=1（双击无响应）。
# 显式收编两 DLL + 构建后核验，不赌插件行为（Nuitka 4.3.5→升级前长期在位）。

TK_DLL_NAMES = ("tcl86t.dll", "tk86t.dll")


def find_tk_dlls() -> list:
    """定位运行时环境里的 Tcl/Tk DLL（conda 布局 Library\bin 优先）。"""
    base = Path(sys.base_prefix if hasattr(sys, "base_prefix") else sys.prefix)
    exe_dir = Path(sys.executable).resolve().parent
    seen = []
    for d in (exe_dir / "Library" / "bin", base / "Library" / "bin",
              base, exe_dir):
        if d.is_dir():
            for name in TK_DLL_NAMES:
                p = d / name
                if p.is_file() and p not in seen:
                    seen.append(p)
    return seen


def payload_dir() -> Path:
    """Nuitka 保留的独立形态目录（dist 优先，onefile-build 兜底）。"""
    stem = SOURCE.stem
    for name in (f"{stem}.dist", f"{stem}.onefile-build"):
        d = BUILD_DIR / name
        if d.is_dir():
            return d
    return BUILD_DIR / f"{stem}.dist"




def _read_version() -> str:
    vf = REPO / "VERSION"
    if vf.is_file():
        v = vf.read_text(encoding="utf-8-sig").strip()
        if v:
            return v
    return "1.0.0"


VERSION = _read_version()
EXE_NAME = f"AUTOlive-{VERSION}-Setup.exe"
ONEFILE_OUT = BUILD_DIR / EXE_NAME          # nuitka --output-dir 根下的 onefile 产物
DIST_OUT = REPO / "dist" / EXE_NAME         # 分发位（与分卷同目录）


def nuitka_args(no_uac: bool = False, tk_dlls: list | None = None) -> list:
    dlls = find_tk_dlls() if tk_dlls is None else tk_dlls
    args = [
        "--onefile",
        "--enable-plugin=tk-inter",
        "--windows-console-mode=disable",
        f"--windows-icon-from-ico={REPO / 'logo.ico'}",
        # requireAdministrator：C 盘根建目录 + 全局快捷方式（安装器常规 UAC 行为）
        *([] if no_uac else ["--windows-uac-admin"]),
        "--assume-yes-for-downloads",
        *[f"--include-data-files={p}={p.name}" for p in dlls],
        f"--output-dir={BUILD_DIR.name}",
        f"--output-filename={EXE_NAME}",
        str(SOURCE),
    ]
    return args


def build(no_uac: bool = False) -> int:
    if not SOURCE.is_file():
        print(f"[build][FAIL] 安装器源缺失: {SOURCE}")
        return 1
    if not (REPO / "logo.ico").is_file():
        print("[build][FAIL] logo.ico 缺失（仓库根）")
        return 1
    dlls = find_tk_dlls()
    if len(dlls) < len(TK_DLL_NAMES):
        missing = [n for n in TK_DLL_NAMES if n not in [p.name for p in dlls]]
        print("[build][FAIL] Tcl/Tk 运行库缺失：" + "、".join(missing))
        print("       conda 布局应位于 runtime312\\Library\\bin——缺了它们"
              "编译产物双击必无响应（1.2.1 实证）。请检查 runtime 完整性。")
        return 1
    cmd = [sys.executable, "-m", "nuitka"] + nuitka_args(no_uac, dlls)
    print("[build] $ " + " ".join(cmd))
    rc = subprocess.run(cmd, cwd=str(REPO)).returncode
    if rc != 0:
        print(f"[build][FAIL] nuitka 退出码 {rc}")
        return rc
    return 0 if verify() else 1


def verify() -> bool:
    if not ONEFILE_OUT.is_file():
        print(f"[verify][FAIL] 产物缺失: {ONEFILE_OUT}")
        return False
    size = ONEFILE_OUT.stat().st_size
    if not (1e6 < size < 150e6):
        print(f"[verify][FAIL] 产物体积异常: {size / 1e6:.1f} MB（预期 1-150MB，疑似依赖泄漏）")
        return False
    # 构建即拦门（1.2.1 双击无响应缺陷）：payload 内 Tcl/Tk DLL 必须在场
    pd = payload_dir()
    missing = [n for n in TK_DLL_NAMES if not (pd / n).is_file()]
    if missing:
        print(f"[verify][FAIL] 安装器 payload 缺 Tcl/Tk 运行库：{missing}"
              f"（{pd}）——该产物双击必无响应，禁止分发")
        return False
    if not (pd / "_tkinter.pyd").is_file():
        print(f"[verify][FAIL] payload 缺 _tkinter.pyd（{pd}）——tkinter 向导不可用")
        return False
    print(f"[verify][OK] Tcl/Tk 运行库在场（{pd.name}）：{'、'.join(TK_DLL_NAMES)}")
    DIST_OUT.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ONEFILE_OUT, DIST_OUT)
    print(f"[verify][OK] {DIST_OUT}（{size / 1e6:.1f} MB，UAC manifest="
          f"{'--no-uac 冒烟版' if '--no-uac' in sys.argv else 'requireAdministrator'}）")
    return True


def main():
    if "--report-only" in sys.argv:
        sys.exit(0 if verify() else 1)
    sys.exit(build(no_uac="--no-uac" in sys.argv))


if __name__ == "__main__":
    main()
