# -*- coding: UTF-8 -*-
"""AUTOlive 发版菜单（发行线收官批：管线编排入口）。

交互式编排层：选项 1=完整发行版 / 2=增量更新包 / 3=完整+增量 / Q=退出。
所有实际逻辑复用现有脚本（build_dist.py / build_update_pack.py /
build_updater.py / installer.py），本文件只做编排、日志落盘与失败指引——
不重写任何业务逻辑。

用法（或经 Scripts\\build_release_menu.bat 双击入口）：
    runtime312\\python.exe Scripts\\release_menu.py
    runtime312\\python.exe Scripts\\release_menu.py --menu 1 --skip-build
    runtime312\\python.exe Scripts\\release_menu.py --menu 2 --baseline <上一版 dist 树>

日志：build_release_logs/<时间戳>/<步号>-<步骤名>.log——任一步失败按指引
看对应日志文件；失败即暂停（开发者看完再回车退出）。

交互口径：选项 1/3 构建前会问「是否复用上次编译产物」（--skip-build 的交互
形态；产物不存在不问，--menu 无人值守不问，CLI 给旗标则直接生效）。

注意（发版流程口径）：
- 选项 3 的基线树提示**输入空=跳过增量包**，继续打包完整分卷；选项 2 单独
  跑时输入空=取消退出（两种口径不同，提示文案会如实标明）。
- `build_dist.py --package` 完成后会**删除组装树**——选项 3 的增量包步骤
  安排在打包**之前**（增量 diff 需要新版组装树在场）。
- 冒烟一轮需要把组装树复制到非仓库路径（模拟机构装机环境，~80G）——菜单
  内可跳过（跳过须自行承担发版流程阶段 2 的缺口，操作员裁量）。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "Scripts"
PYTHON = REPO / "runtime312" / "python.exe"
if not PYTHON.is_file():
    # 开发机替代布局（D:\AI\AUTOlive 主检出）
    PYTHON = Path(r"D:\AI\AUTOlive\runtime312\python.exe")
LOG_ROOT = REPO / "build_release_logs"

SMOKE_HOST = "127.0.0.1"
SMOKE_PORT = 8086


# ------------------------------------------------------------- 工具 --

def log_path(run_dir: Path, step: str) -> Path:
    return run_dir / f"{step}.log"


def run_step(run_dir: Path, step: str, title: str,
             cmd: list[str], cwd: Path = REPO) -> bool:
    """执行一条管线命令：日志落盘、失败给指引并暂停。返回成功与否。"""
    lp = log_path(run_dir, step)
    print(f"\n=== [{step}] {title}")
    print(f"    命令：{' '.join(str(c) for c in cmd)}")
    print(f"    日志：{lp}")
    with open(lp, "wb") as f:
        proc = subprocess.run(cmd, cwd=str(cwd), stdout=f,
                              stderr=subprocess.STDOUT)
    if proc.returncode != 0:
        print(f"[FAIL] {title} 失败（exit={proc.returncode}）")
        print(f"       请查看日志：{lp}")
        try:
            tail(lp, 15)
        except Exception:
            pass
        input("看完日志后按回车退出…")
        return False
    print(f"[OK] {title}")
    return True


def tail(path: Path, n: int) -> None:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for l in lines[-n:]:
        print("    | " + l)


def read_version() -> str:
    vf = REPO / "VERSION"
    if vf.is_file():
        v = vf.read_text(encoding="utf-8-sig").strip()
        if v:
            return v
    return "1.0.0"


def portable_tree(version: str | None = None) -> Path:
    v = version or read_version()
    return REPO / "dist" / f"AUTOlive-{v}-portable"


def last_release_info() -> str:
    """上次发行版信息：组装树 manifest / 卷清单 / 更新清单（存在即报）。"""
    infos = []
    dist = REPO / "dist"
    if dist.is_dir():
        for bm in sorted(dist.glob("AUTOlive-*-portable")):
            mf = bm / "BUILD_MANIFEST.json"
            if mf.is_file():
                try:
                    data = json.loads(mf.read_text(encoding="utf-8-sig"))
                    infos.append(f"组装树 {bm.name}（version={data.get('version')}）")
                except Exception:
                    infos.append(f"组装树 {bm.name}（manifest 不可读）")
        # write_volumes_manifest 用 zpath.stem——落盘名无 .zip 后缀
        for vj in sorted(dist.glob("AUTOlive-*-portable.volumes.json")):
            infos.append(f"分卷清单 {vj.name}")
        um = dist / "UPDATE_MANIFEST.json"
        if um.is_file():
            try:
                data = json.loads(um.read_text(encoding="utf-8-sig"))
                infos.append(f"更新清单 {data.get('from_version')}→{data.get('to_version')}")
            except Exception:
                infos.append("更新清单（不可读）")
    return "；".join(infos) if infos else "（dist 内无上次发行版留痕）"


def smoke_tree_visible(timeout: float = 60.0) -> str | None:
    """枚举可见窗口标题=AUTOlive（冒烟窗口可见性断言，Eng F6 口径）。"""
    user32 = ctypes.windll.user32
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)
        def cb(hwnd, _lp):
            if user32.IsWindowVisible(hwnd):
                title = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, title, 256)
                if title.value == "AUTOlive":
                    found.append(hwnd)
            return True

        user32.EnumWindows(cb, 0)
        if found:
            return f"hwnd={found[0]}"
        time.sleep(1.0)
    return None


def port_open(port: int = SMOKE_PORT, host: str = SMOKE_HOST) -> bool:
    for _ in range(2):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                if s.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            pass
        time.sleep(0.2)
    return False


def kill_process_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                   capture_output=True, text=True, timeout=30)


# ------------------------------------------------- 选项 1：完整发行版 --

def step_preflight(run_dir: Path, skip_build: bool) -> bool:
    print("\n=== [preflight] 版本/磁盘预检")
    v = read_version()
    tree = portable_tree(v)
    free_gb = shutil.disk_usage(str(REPO.anchor)).free / 1e9
    print(f"    VERSION={v}")
    print(f"    组装目标={tree}")
    print(f"    仓库盘剩余={free_gb:.0f} GB（发版全程峰值 ≈110G，低于 135G 预检阈值请先清盘）")
    print(f"    --skip-build={'是（复用已有 webui.dist）' if skip_build else '否（全量编译 20-40min）'}")
    print(f"    上次发行版：{last_release_info()}")
    if not PYTHON.is_file():
        print(f"[FAIL] runtime312 python 不存在：{PYTHON}")
        input("按回车退出…")
        return False
    return True


def step_smoke_round1(run_dir: Path, skip_smoke: bool) -> bool:
    """冒烟一轮：拷组装树到非仓库路径→启动→窗口可见性+端口断言→人工确认→收场。"""
    if skip_smoke:
        print("\n=== [smoke1] 冒烟一轮：操作员选择跳过（发版流程阶段 2 缺口，责任自负）")
        return True
    tree = portable_tree()
    if not (tree / "AUTOlive.exe").is_file():
        print(f"[FAIL] 组装树缺失或无 AUTOlive.exe：{tree}")
        return False
    smoke_dir = Path(os.environ.get("AUTOLIVE_SMOKE_DIR") or
                     f"C:{os.sep}smoke_release")
    # 启动必须用副本树里的 exe：bootstrap_frozen 会把 cwd 归位到 exe 父目录并在
    # 该处写 log/config.json——跑原树会污染组装树（--package 清洁度门必拒），
    # 且冒烟的"非仓库隔离"语义失效。
    exe = smoke_dir / "AUTOlive.exe"
    # 复制组装树（模拟机构装机环境：无仓库兄弟目录）。
    # 副本陈旧防线（R2 审查实证）：默认 C:\smoke_release 会被跨版次复用——
    # 以 BUILD_MANIFEST.json 字节比对源树，不同即整树重拷，绝不拿上一版
    # 的 exe 冒烟本版（断言全过≠本版可装）。
    src_manifest = tree / "BUILD_MANIFEST.json"
    smoke_manifest = smoke_dir / "BUILD_MANIFEST.json"
    stale = (smoke_manifest.is_file() and src_manifest.is_file()
             and smoke_manifest.read_bytes() != src_manifest.read_bytes())
    if (smoke_dir / "AUTOlive.exe").is_file() and not stale:
        print(f"[OK] 冒烟目录已有同版拷贝，复用：{smoke_dir}")
    else:
        if stale:
            print("[WARN] 冒烟目录为上一版副本——整树重拷（陈旧副本不得冒烟本版）")
            shutil.rmtree(smoke_dir, ignore_errors=True)
        print(f"\n=== [smoke1] 复制组装树 → {smoke_dir}（~80G，需 10-30 分钟）")
        lp = log_path(run_dir, "smoke1-copy.log")
        with open(lp, "wb") as f:
            rc = subprocess.run(["robocopy", str(tree), str(smoke_dir), "/E",
                                 "/NFL", "/NDL", "/NP", "/R:1", "/W:2"],
                                stdout=f, stderr=subprocess.STDOUT).returncode
        if rc >= 8:
            print(f"[FAIL] robocopy 复制失败 rc={rc}，日志：{lp}")
            input("按回车退出…")
            return False
    # 启动 + 窗口可见性 + 端口断言
    print("\n=== [smoke1] 启动 AUTOlive.exe（窗口可见性 + 8086 断言）")
    creationflags = 0x08000000  # CREATE_NO_WINDOW
    proc = subprocess.Popen([str(exe)], cwd=str(smoke_dir),
                            creationflags=creationflags)
    hwnd = smoke_tree_visible(60.0)
    ok_win = hwnd is not None
    time.sleep(5)
    ok_port = port_open()
    print(f"    窗口可见：{ok_win}（{hwnd or '60s 内未出现'}）")
    print(f"    8086 探活：{ok_port}")
    if not (ok_win and ok_port):
        log_hint = f"日志：{smoke_dir / 'stderr.log'} 与 {smoke_dir / 'log' / 'webui.log'}"
        print(f"[FAIL] 冒烟窗口断言未过。{log_hint}")
        kill_process_tree(proc.pid)
        input("按回车退出…")
        return False
    print("[OK] 冒烟一轮自动化断言全过。")
    input(">>> 请人工确认页面核心功能可用后回车继续（收场并杀进程树）…")
    kill_process_tree(proc.pid)
    time.sleep(2)
    print("[OK] 冒烟进程已收场。")
    return True


def step_package(run_dir: Path) -> bool:
    ok = run_step(run_dir, "03-package", "打包（--package：清洁度门→zip→切分→逐卷 SHA→安装器构建）",
                  [str(PYTHON), str(SCRIPTS / "build_dist.py"), "--package"])
    if ok:
        dist = REPO / "dist"
        vols = sorted(dist.glob("AUTOlive-*-portable.zip.part*"))
        setup = dist / f"AUTOlive-{read_version()}-Setup.exe"
        print(f"    产物：分卷 {len(vols)} 个 → {dist}")
        print(f"    安装器：{setup}（{'存在' if setup.is_file() else '缺失——查看 03-package 日志'}）")
    return ok


def step_smoke_round2(run_dir: Path) -> bool:
    """冒烟二轮：真分卷校验链 + 跨卷抽样解包 ≥24 条目（阶段 3.5/4 自动化部分）。"""
    dist = REPO / "dist"
    version = read_version()
    print("\n=== [smoke2] 真分卷校验链（installer --verify-only）")
    lp = log_path(run_dir, "smoke2-verify.log")
    with open(lp, "wb") as f:
        rc = subprocess.run(
            [str(PYTHON), str(SCRIPTS / "installer" / "installer.py"),
             "--cli", "--src", str(dist), "--verify-only"],
            stdout=f, stderr=subprocess.STDOUT).returncode
    if rc != 0:
        print(f"[FAIL] 分卷校验链未过（exit={rc}），日志：{lp}")
        input("按回车退出…")
        return False
    print("[OK] 分卷校验链全过。")
    print("=== [smoke2] 跨卷抽样解包（≥24 条目）")
    lp2 = log_path(run_dir, "smoke2-sample.log")
    sys.path.insert(0, str(SCRIPTS))
    try:
        from installer import installer_core as core
        manifest = core.load_manifest(core.find_manifest(dist))
        zf, reader, _top = core.open_payload(dist, manifest)
        try:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            sample = names[:: max(1, len(names) // 24)][:24]
            read_ok = 0
            for name in sample:
                with zf.open(name) as fin:
                    while fin.read(1 << 20):
                        pass
                read_ok += 1
            print(f"    抽样 {read_ok}/24 条目跨卷读取成功（共 {len(names)} 条目）")
        finally:
            zf.close()
            if reader is not None:
                reader.close()
        with open(lp2, "w", encoding="utf-8") as f:
            f.write(f"sample={read_ok}/24 entries={len(names)}\n")
        if read_ok < 24:
            print(f"[FAIL] 抽样不足 24 条（{read_ok}），日志：{lp2}")
            input("按回车退出…")
            return False
    except Exception as e:
        print(f"[FAIL] 抽样解包异常：{e}，日志：{lp2}")
        input("按回车退出…")
        return False
    print("[OK] 冒烟二轮全过。")
    return True


def do_build_and_smoke1(args, run_dir: Path) -> bool:
    """选项 1 前段：组装 + 冒烟一轮（组装树仍在场——增量 diff 依赖它）。"""
    build_cmd = [str(PYTHON), str(SCRIPTS / "build_dist.py")]
    if args.skip_build:
        build_cmd.append("--skip-build")
    if not run_step(run_dir, "01-build-dist", "构建+组装（预检→编译→组装→validate→manifest）",
                    build_cmd):
        return False
    return step_smoke_round1(run_dir, skip_smoke=args.skip_smoke)


def do_package_and_smoke2(run_dir: Path) -> bool:
    """选项 1 后段：打包 + 冒烟二轮（会删除组装树——增量必须在它之前）。"""
    if not step_package(run_dir):
        return False
    return step_smoke_round2(run_dir)


def do_full_release(args, run_dir: Path) -> bool:
    """选项 1 主体：组装→冒烟一轮→打包→冒烟二轮。"""
    if not do_build_and_smoke1(args, run_dir):
        return False
    return do_package_and_smoke2(run_dir)


# --------------------------------------------- 选项 2：增量更新包 --

class BaselineInvalid(Exception):
    """基线路径给了但无效（缺 BUILD_MANIFEST.json）——与空输入严格区分：
    无效路径必须失败，绝不当跳过（R1 审查实证：静默跳过会让 --package
    删掉组装树，重试须全量重组装）。"""


def resolve_baseline(args, allow_empty: bool = False) -> Path | None:
    """解析基线树：空输入 → None（取消/跳过意图）；路径无效 → BaselineInvalid。"""
    hint = "空=跳过增量包，继续打包完整分卷" if allow_empty else "空=取消"
    if args.baseline:
        p = Path(args.baseline)
    else:
        raw = input(f"上一版 dist 树路径（如 D:\\smoke_update\\install_120；{hint}）：").strip().strip('"')
        if not raw:
            return None
        p = Path(raw)
    if not (p / "BUILD_MANIFEST.json").is_file():
        print(f"[FAIL] 基线树无效（缺 BUILD_MANIFEST.json）：{p}")
        raise BaselineInvalid(str(p))
    return p


def do_incremental(args, run_dir: Path, to_tree: Path | None = None,
                   empty_baseline_ok: bool = False):
    """选项 2 主体：基线解析→pack-builder→更新器构建→verify-only。

    返回 True=成功 / False=失败 / "skip"=用户输入空基线且 empty_baseline_ok
    （仅选项 3 传该语义：跳过增量继续打包）。基线路径给了但无效一律 False。
    """
    to_tree = to_tree or portable_tree()
    if not (to_tree / "BUILD_MANIFEST.json").is_file():
        print(f"[FAIL] 新版组装树缺失：{to_tree}")
        print("       增量 diff 需要新版组装树在场——先跑选项 1（或 3），")
        print("       或把目标树指向解包后的新版树。注意：--package 完成后组装树会被删除。")
        return False
    try:
        baseline = resolve_baseline(args, allow_empty=empty_baseline_ok)
    except BaselineInvalid:
        return False   # 基线路径无效：在打包前失败拦截（组装树还在，可重试）
    if baseline is None:
        # 契约保证 resolve_baseline 返回 None ⇔ 交互输入为空——明确的
        # 跳过/取消意图，不存在「无效路径伪装成 None」的通道。
        if empty_baseline_ok:
            print("[跳过] 未提供基线树——跳过增量包，继续打包完整分卷。")
            return "skip"
        print("[取消] 未提供基线树。")
        return False
    bv = json.loads((baseline / "BUILD_MANIFEST.json").read_text(encoding="utf-8-sig")).get("version")
    tv = json.loads((to_tree / "BUILD_MANIFEST.json").read_text(encoding="utf-8-sig")).get("version")
    print(f"\n=== [incr] 增量包：{bv} → {tv}")
    if str(bv) == str(tv):
        print("[FAIL] 基线与目标版本相同——升号是增量更新的版本锚（先在 VERSION 升号并重新组装）。")
        return False
    out_dir = Path(args.out) if args.out else (REPO / "dist")
    ok = run_step(run_dir, "05-update-pack", "更新包构建（两树全量 SHA-256 diff→update.zip+清单）",
                  [str(PYTHON), str(SCRIPTS / "build_update_pack.py"),
                   "--from", str(baseline), "--to", str(to_tree),
                   "--out", str(out_dir)])
    if not ok:
        return False
    # build_updater.py 固定读仓库 dist\UPDATE_MANIFEST.json 取 toV 并把 exe 写
    # 到仓库 dist——自定义 --out 时须先同步清单，再把 exe 暂存进 out_dir
    #（否则更新器版本取错/分发目录缺件，R1 审查实证）。
    manifest = out_dir / "UPDATE_MANIFEST.json"
    if not manifest.is_file():
        tail(log_path(run_dir, "05-update-pack.log"), 5)
        print(f"[FAIL] 未在 {out_dir} 找到 UPDATE_MANIFEST.json")
        return False
    repo_dist_manifest = REPO / "dist" / "UPDATE_MANIFEST.json"
    if manifest.resolve() != repo_dist_manifest.resolve():
        shutil.copyfile(manifest, repo_dist_manifest)   # 默认 out=dist 时为同一文件，跳过
    if not run_step(run_dir, "06-update-exe", "更新器 exe 构建（AUTOlive-<toV>-Update.exe，requireAdministrator）",
                    [str(PYTHON), str(SCRIPTS / "build_updater.py")]):
        return False
    to_v = json.loads(manifest.read_text(encoding="utf-8-sig")).get("to_version")
    exe_src = REPO / "dist" / f"AUTOlive-{to_v}-Update.exe"
    if not exe_src.is_file():
        print(f"[FAIL] 更新器 exe 未产出：{exe_src}（查看 06-update-exe 日志）")
        return False
    exe_dst = out_dir / f"AUTOlive-{to_v}-Update.exe"
    if exe_src.resolve() != exe_dst.resolve():
        shutil.copyfile(exe_src, exe_dst)   # 默认 out=dist 时为同一文件，跳过
    print(f"    更新器三件齐备于 {out_dir}：update.zip + UPDATE_MANIFEST.json + {exe_dst.name}")
    if not run_step(run_dir, "07-update-verify", "更新器 verify-only 校验（包体 SHA-256+清单结构）",
                    [str(PYTHON), str(SCRIPTS / "updater" / "updater.py"),
                     "--cli", "--src", str(out_dir), "--verify-only"]):
        return False
    print(f"\n[OK] 增量包就绪：{manifest}")
    print(f"     分发三件：update.zip + UPDATE_MANIFEST.json + AUTOlive-{tv}-Update.exe")
    return True


# ------------------------------------- 交互问句：复用上次编译产物 --

def build_artifact_state() -> dict:
    """上次编译产物状态（尽力而为口径）：build_nuitka/webui.dist/AUTOlive.exe
    在场与否 + VERSION 相对产物的新旧（mtime 口径——产物编译后又改过
    VERSION 即视为「代码/版本可能已变」，无编译期版本标记可查）。"""
    exe = REPO / "build_nuitka" / "webui.dist" / "AUTOlive.exe"
    if not exe.is_file():
        return {"exists": False}
    changed = False
    vf = REPO / "VERSION"
    if vf.is_file() and vf.stat().st_mtime > exe.stat().st_mtime:
        changed = True
    return {"exists": True, "version_changed": changed}


def ask_skip_build(args) -> bool:
    """交互路径：进入选项 1/3 后、构建步骤前问是否复用上次编译产物。

    返回**本轮构建**是否复用——不改写 args（答案不得外溢到菜单下一轮发行，
    否则 VERSION/代码变更后被粘性静默跳过编译，R1 审查实证）。

    - CLI --skip-build 已给 → 直接 True 不问（与问句语义一致）。
    - 产物不存在 → 不问，False（全量编译）。
    - VERSION 比产物新 → 默认建议全量（[y/N]），文案提示可能打进旧代码。
    - 产物在场且 VERSION 未变 → 默认建议复用（[Y/n]）。
    """
    if args.skip_build:
        return True
    st = build_artifact_state()
    if not st["exists"]:
        return False
    cost = "复用=省 20-40 分钟编译但要求代码没改过；全量=慢但保险"
    if st["version_changed"]:
        print("[提示] VERSION 在上次编译后有改动——复用可能把旧代码打进发行包。")
        raw = input(f"检测到上次编译产物，是否复用？{cost} [y/N]：")
        return raw.strip().lower() not in ("", "n", "no", "否")
    raw = input(f"检测到上次编译产物，是否复用？{cost} [Y/n]：")
    return raw.strip().lower() not in ("n", "no", "否")


# ------------------------------------------------------------- 菜单 --

MENU_TEXT = """
==================== AUTOlive 发版菜单 ====================
  1) 完整发行版（组装→冒烟一轮→打包分卷+安装器→冒烟二轮）
  2) 增量更新包（基线树 diff→update.zip+Update.exe→校验）
  3) 完整+增量（先 1 后 2——增量在打包前做；基线留空=跳过增量只打包）
  Q) 退出
当前 VERSION：{version}
上次发行版：{last}
日志目录：{logs}
=========================================================="""


def menu_loop(args) -> int:
    run_dir = LOG_ROOT / time.strftime("%Y%m%d_%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    while True:
        print(MENU_TEXT.format(version=read_version(),
                               last=last_release_info(), logs=run_dir))
        one_shot = bool(args.menu)
        if one_shot:
            choice = str(args.menu)
        else:
            choice = input("选择：").strip().lower()
        if choice == "q":
            print("退出。")
            return 0
        run_args = args
        if choice in ("1", "3") and not one_shot:
            # 交互路径构建前问「是否复用上次编译产物」：CLI --skip-build 已给
            # 则直接生效不问；--menu 无人值守不问（防挂起）；选项 2 无编译不问。
            # 答案只作用于本轮构建（写进 run_args 副本、不改写 args）——菜单
            # 下一轮发行必须重新问（R1 审查实证：粘性复用静默跳过编译）。
            run_args = argparse.Namespace(**vars(args))
            run_args.skip_build = ask_skip_build(run_args)
        if choice == "1":
            ok = (do_build_and_smoke1(run_args, run_dir)
                  and do_package_and_smoke2(run_dir))
        elif choice == "2":
            ok = do_incremental(args, run_dir)
        elif choice == "3":
            # 时序：组装+冒烟一轮（组装树在场）→ 增量包 → 打包+冒烟二轮
            #（--package 会删除组装树——增量必须在它之前；R1 审查实证）
            # 空基线=跳过增量继续打包（用户实测缺陷修复：旧码在此整菜单退出）；
            # 增量真失败仍终止。do_incremental 三态：True/False/"skip"。
            if not do_build_and_smoke1(run_args, run_dir):
                return 1
            if do_incremental(run_args, run_dir, empty_baseline_ok=True) is False:
                return 1
            ok = do_package_and_smoke2(run_dir)
        else:
            print("无效选项。")
            continue
        if not ok:
            return 1
        if one_shot:
            return 0
        input("\n完成。按回车返回菜单…")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AUTOlive 发版菜单（编排层）")
    parser.add_argument("--menu", choices=["1", "2", "3"],
                        help="非交互直选（测试/无人值守）")
    parser.add_argument("--skip-build", action="store_true",
                        help="选项 1 复用已有 webui.dist（跳过 20-40min 编译）")
    parser.add_argument("--skip-smoke", action="store_true",
                        help="跳过冒烟一轮的组装树复制（缺口自负，默认不跳）")
    parser.add_argument("--baseline", help="增量包基线 dist 树（选项 2/3）")
    parser.add_argument("--out", help="增量包输出目录（默认仓库 dist）")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return menu_loop(args)
    except KeyboardInterrupt:
        print("\n中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
