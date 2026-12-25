# -*- coding: UTF-8 -*-
"""更新器构建脚本（发行线第二批 4d，2026-12-23）。

把 Scripts/updater/updater.py（tkinter 向导 + 增量应用核心）用 Nuitka
onefile 编译为单文件更新器 exe，随更新包一起分发。

用法（在仓库根）：
    runtime312\\python.exe Scripts\\build_updater.py             # 构建
    runtime312\\python.exe Scripts\\build_updater.py --no-uac    # 构建机冒烟版（免 UAC，勿分发）
    runtime312\\python.exe Scripts\\build_updater.py --report-only  # 仅校验产物

产物：dist\\AUTOlive-<toV>-Update.exe（toV 取 dist/UPDATE_MANIFEST.json 的
to_version；无清单时退回仓库 VERSION）。默认 requireAdministrator
（覆盖 C:\\AUTOlive 安装根需要管理员令牌，与安装器同权限面）。
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))

BUILD_DIR = REPO / "build_nuitka"
SOURCE = REPO / "Scripts" / "updater" / "updater.py"
UPDATE_MANIFEST = REPO / "dist" / "UPDATE_MANIFEST.json"


def _read_version() -> str:
    if UPDATE_MANIFEST.is_file():
        try:
            v = json.loads(UPDATE_MANIFEST.read_text(encoding="utf-8-sig")).get("to_version")
            if v:
                return str(v)
        except Exception:
            pass
    vf = REPO / "VERSION"
    if vf.is_file():
        v = vf.read_text(encoding="utf-8-sig").strip()
        if v:
            return v
    return "1.0.0"


VERSION = _read_version()
EXE_NAME = f"AUTOlive-{VERSION}-Update.exe"
ONEFILE_OUT = BUILD_DIR / EXE_NAME
DIST_OUT = REPO / "dist" / EXE_NAME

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
    seen, out = set(), []
    for d in (exe_dir / "Library" / "bin", base / "Library" / "bin",
              base, exe_dir):
        if d.is_dir():
            for name in TK_DLL_NAMES:
                p = d / name
                if p.is_file() and p.resolve() not in seen:
                    seen.add(p.resolve())
                    out.append(p)
    return out


def payload_dir() -> Path:
    """Nuitka 保留的独立形态目录（dist 优先，onefile-build 兜底）。"""
    stem = SOURCE.stem
    for name in (f"{stem}.dist", f"{stem}.onefile-build"):
        d = BUILD_DIR / name
        if d.is_dir():
            return d
    return BUILD_DIR / f"{stem}.dist"




def nuitka_args(no_uac: bool = False, tk_dlls: list | None = None,
                embed_dir=None) -> list:
    """embed_dir：单文件自包含形态——把 UPDATE_MANIFEST.json + update.zip
    经 --include-data-files 嵌入 onefile（随解包落临时目录，运行期直读，
    随进程清理）。装机端零解包成本=onefile 本身的解包；450MB 载荷实测
    解包数秒。分卷形态（>7GB）不支持嵌入——单 zip 语义。"""
    dlls = find_tk_dlls() if tk_dlls is None else tk_dlls
    args = [
        "--onefile",
        "--enable-plugin=tk-inter",
        "--windows-console-mode=disable",
        f"--windows-icon-from-ico={REPO / 'logo.ico'}",
        # requireAdministrator：覆盖 C:\AUTOlive 安装根（与安装器同权限面）
        *([] if no_uac else ["--windows-uac-admin"]),
        "--assume-yes-for-downloads",
        # installer_core 跨包导入的编译收编（R1 取证根因：动态 sys.path 导入
        # 静态不可见 → 未编译 → 冻结态 ModuleNotFoundError 静默 exit=1）
        "--include-module=installer_core",
        *[f"--include-data-files={p}={p.name}" for p in dlls],
        *([] if not embed_dir else [
            f"--include-data-files={Path(embed_dir) / 'UPDATE_MANIFEST.json'}=UPDATE_MANIFEST.json",
            f"--include-data-files={Path(embed_dir) / _pack_zip_name(embed_dir)}={_pack_zip_name(embed_dir)}",
        ]),
        f"--output-dir={BUILD_DIR.name}",
        f"--output-filename={EXE_NAME}",
        str(SOURCE),
    ]
    return args


def _pack_zip_name(embed_dir) -> str:
    import json
    manifest = json.loads((Path(embed_dir) / "UPDATE_MANIFEST.json")
                          .read_text(encoding="utf-8-sig"))
    if manifest.get("volumes"):
        raise SystemExit(
            "[embed][FAIL] 分卷形态（>7GB）不支持单文件嵌入——单文件需单 zip；"
            "请核对该版次是否应走全量发行，或用同目录分发形态（update.zip 三件）。")
    return str(manifest["zip"])


def build(no_uac: bool = False, embed_dir=None) -> int:
    if not SOURCE.is_file():
        print(f"[build][FAIL] 更新器源缺失: {SOURCE}")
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
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "Scripts" / "installer") + os.pathsep + \
        env.get("PYTHONPATH", "")
    cmd = [sys.executable, "-m", "nuitka"] + \
        nuitka_args(no_uac, dlls, embed_dir=embed_dir)
    print("[build] $ " + " ".join(cmd))
    rc = subprocess.run(cmd, cwd=str(REPO), env=env).returncode
    if rc != 0:
        print(f"[build][FAIL] nuitka 退出码 {rc}")
        return rc
    return 0 if verify(embed_dir=embed_dir) else 1


def verify(embed_dir=None) -> bool:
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
        print(f"[verify][FAIL] 更新器 payload 缺 Tcl/Tk 运行库：{missing}"
              f"（{pd}）——该产物双击必无响应，禁止分发")
        return False
    if not (pd / "_tkinter.pyd").is_file():
        print(f"[verify][FAIL] payload 缺 _tkinter.pyd（{pd}）——tkinter 向导不可用")
        return False
    print(f"[verify][OK] Tcl/Tk 运行库在场（{pd.name}）：{'、'.join(TK_DLL_NAMES)}")
    if embed_dir is not None:
        embed_dir = Path(embed_dir)
        missing = [n for n in ("UPDATE_MANIFEST.json", _pack_zip_name(embed_dir))
                   if not (pd / n).is_file()]
        if missing:
            print(f"[verify][FAIL] 单文件形态载荷缺失：{missing}（{pd}）——禁止分发")
            return False
        print(f"[verify][OK] 内嵌载荷在场（{pd.name}）：UPDATE_MANIFEST.json + "
              f"{_pack_zip_name(embed_dir)}")
    DIST_OUT.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ONEFILE_OUT, DIST_OUT)
    print(f"[verify][OK] {DIST_OUT}（{size / 1e6:.1f} MB，UAC manifest="
          f"{'--no-uac 冒烟版' if '--no-uac' in sys.argv else 'requireAdministrator'}）")
    return True


def main():
    if "--report-only" in sys.argv:
        sys.exit(0 if verify() else 1)
    embed_dir = None
    if "--embed-payload" in sys.argv:
        i = sys.argv.index("--embed-payload")
        embed_dir = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
        if not embed_dir or not (Path(embed_dir) / "UPDATE_MANIFEST.json").is_file():
            print("[build][FAIL] --embed-payload 需要含 UPDATE_MANIFEST.json 的目录")
            return 1
    sys.exit(build(no_uac="--no-uac" in sys.argv, embed_dir=embed_dir))


if __name__ == "__main__":
    main()
