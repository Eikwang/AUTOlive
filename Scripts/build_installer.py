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


def nuitka_args(no_uac: bool = False) -> list:
    args = [
        "--onefile",
        "--enable-plugin=tk-inter",
        "--windows-console-mode=disable",
        f"--windows-icon-from-ico={REPO / 'logo.ico'}",
        # requireAdministrator：C 盘根建目录 + 全局快捷方式（安装器常规 UAC 行为）
        *([] if no_uac else ["--windows-uac-admin"]),
        "--assume-yes-for-downloads",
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
    cmd = [sys.executable, "-m", "nuitka"] + nuitka_args(no_uac)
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
