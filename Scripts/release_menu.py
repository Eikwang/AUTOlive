# -*- coding: UTF-8 -*-
"""AUTOlive 发版菜单（发行线收官批：管线编排入口）。

交互式编排层：选项 1=完整发行版 / 2=代码层更新包 / 3=完整+代码层 / Q=退出。
所有实际逻辑复用现有脚本（build_dist.py / build_code_update.py /
build_updater.py / installer.py），本文件只做编排、日志落盘与失败指引——
不重写任何业务逻辑。

用法（或经 Scripts\\build_release_menu.bat 双击入口）：
    runtime312\\python.exe Scripts\\release_menu.py
    runtime312\\python.exe Scripts\\release_menu.py --menu 1 --skip-build
    runtime312\\python.exe Scripts\\release_menu.py --menu 2

日志：build_release_logs/<时间戳>/<步号>-<步骤名>.log——任一步失败按指引
看对应日志文件；失败即暂停（开发者看完再回车退出）。

交互口径：选项 1/3 构建前会问「是否复用上次编译产物」（--skip-build 的交互
形态；产物不存在不问，--menu 无人值守不问，CLI 给旗标则直接生效）。
选项 2 交互路径在打包前会问「是否现在重编译 AUTOlive.exe」（stale exe
先红后绿，默认 Y；--menu 无人值守不问，守卫维持原拒绝口径）。

注意（发版流程口径）：
- 代码层更新包（选项 2/3 后半）= 固定代码层文件集 + 新 AUTOlive.exe——
  不做版本间 diff、**不需要组装树**（用户裁决 2026-12-25：已装机用户下载
  ≈450MB 级小包即可更新；模型/运行时等大载荷变更走全量发行）。
- `build_dist.py --package` 完成后会**删除组装树**——代码层更新不依赖
  组装树，选项 3 先完整后代码层无时序耦合。
- 冒烟一轮需要把组装树复制到非仓库路径（模拟机构装机环境，~80G）——菜单
  内可跳过（跳过须自行承担发版流程阶段 2 的缺口，操作员裁量）。
- 冒烟开关（用户裁决 2026-12-29）：一个开关同时控制冒烟一轮（含人工确认）
  与打包后冒烟二轮——缺省=跳过（多次实施未出问题），交互菜单选项 1/3 会问、
  答案记忆到 build_release_logs/（详见 smoke_pref_file()）供下轮缺省沿用；
  CLI --skip-smoke / --run-smoke 显式优先（一次性覆盖，不改写记忆）。跳过时
  dist 仍须过清洁度门+validate+manifest（非冒烟断言保留，只免启动主程序
  与人工确认）。
- 更新包终态（用户裁决 2026-12-29：单文件）：载荷（清单+zip）嵌入
  Update.exe 后，dist 内散件移入 build_release_logs/<run>/update_payload/
  归档——升级产物只剩单文件 Update.exe（用户只下载一个程序即可升级）。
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


# ------------------------------------------------- 冒烟开关（两轮同控） --

def smoke_pref_file() -> Path:
    """冒烟开关记忆文件（随日志根——运行态状态，不入库）。"""
    return Path(LOG_ROOT) / "smoke_pref.json"


def load_smoke_pref() -> bool:
    """记忆的上次选择：True=跳过冒烟。文件缺失/损坏回缺省（跳过）。"""
    try:
        data = json.loads(smoke_pref_file().read_text(encoding="utf-8"))
        return bool(data.get("skip_smoke", True))
    except (OSError, ValueError):
        return True


def save_smoke_pref(skip_smoke: bool) -> None:
    try:
        Path(LOG_ROOT).mkdir(parents=True, exist_ok=True)
        smoke_pref_file().write_text(
            json.dumps({"skip_smoke": bool(skip_smoke)}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass   # 记忆落盘失败不拦流程——本轮答案已在 args 生效


def resolve_skip_smoke(args) -> bool:
    """冒烟开关裁决（不发问）：CLI 显式旗标优先（一次性覆盖），否则记忆的
    上次选择；缺省=跳过（用户裁决 2026-12-29：多次实施未出问题，两轮太耗时）。"""
    if getattr(args, "run_smoke", False):
        return False
    if args.skip_smoke:
        return True
    return load_smoke_pref()


def ask_smoke(args) -> bool:
    """交互路径问句（选项 1/3）：是否跳过冒烟测试。答案写进记忆文件供下一轮
    缺省沿用（config 记忆上次选择口径）；空输入=沿用当前缺省不改记忆。"""
    default_skip = resolve_skip_smoke(args)
    tag = "[Y/n]" if default_skip else "[y/N]"
    raw = input(f"是否跳过冒烟测试（冒烟一轮含人工确认 + 打包后冒烟二轮）？{tag}：")
    raw = raw.strip().lower()
    skip = (raw not in ("n", "no", "否")) if default_skip \
        else (raw not in ("", "y", "yes", "是"))
    save_smoke_pref(skip)
    return skip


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


def step_smoke_round2(run_dir: Path, skip_smoke: bool = False) -> bool:
    """冒烟二轮：真分卷校验链 + 跨卷抽样解包 ≥24 条目（阶段 3.5/4 自动化部分）。

    受冒烟开关控制（与冒烟一轮同一开关）：跳过时不跑校验/抽样子进程——
    非冒烟断言（清洁度门+validate+manifest，build_dist 内建）不受影响。"""
    if skip_smoke:
        print("\n=== [smoke2] 冒烟二轮：操作员选择跳过（发版流程阶段 4 缺口，责任自负）")
        return True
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


def do_package_and_smoke2(run_dir: Path, skip_smoke: bool = False) -> bool:
    """选项 1 后段：打包 + 冒烟二轮（会删除组装树——增量必须在它之前）。"""
    if not step_package(run_dir):
        return False
    return step_smoke_round2(run_dir, skip_smoke=skip_smoke)


def do_full_release(args, run_dir: Path) -> bool:
    """选项 1 主体：组装→冒烟一轮→打包→冒烟二轮。"""
    if not do_build_and_smoke1(args, run_dir):
        return False
    return do_package_and_smoke2(run_dir, skip_smoke=args.skip_smoke)


# --------------------------------------------- 选项 2：增量更新包 --

def pre_ask_rebuild(args, run_dir: Path) -> bool:
    """选项 2 交互问句：stale exe 先红后绿（2026-12-30 用户裁决）。

    code-pack 守卫在 run_step 重定向形态下不可交互——菜单层先问「是否
    现在重编译」：Y→ 按日志惯例跑 build_frontend（04-frontend-rebuild，
    输出落盘，约 20-40 分钟）后继续 05；n→ 放行（05 守卫维持原拒绝
    口径，--allow-stale-exe 指引不变）。检测单点=
    build_code_update.stale_mtime（与守卫同口径，不各判一套）。"""
    if getattr(args, "menu", None):
        return True   # --menu 无人值守：不问，守卫按原口径拒绝
    sys.path.insert(0, str(SCRIPTS))
    try:
        import build_code_update as bcu
    except Exception as e:
        print(f"[code-pack][WARN] 引导模块导入失败（{e}）——直接走 05 守卫。")
        return True
    try:
        rels, _warn = bcu.collect_files()
        exe = bcu._exe_src()
        stale = exe.is_file() and bcu.stale_mtime(exe, rels) is not None
    except bcu.InstallError:
        return True   # 工作树/产物问题由 05 守卫原口径报告
    if not (stale and bcu.ask_rebuild()):
        return True
    return run_step(run_dir, "04-frontend-rebuild",
                    "重编译前端 AUTOlive.exe（覆盖本次代码，约 20-40 分钟）",
                    [str(PYTHON), str(SCRIPTS / "build_frontend.py")])


def do_code_pack(args, run_dir: Path) -> bool:
    """选项 2 主体：代码层固定集（免组装树）→ 更新器构建 → verify-only。

    包内容=代码层文件集（build_dist 复制清单同源推导，剔大载荷）+ 新
    AUTOlive.exe + BUILD_MANIFEST 版本锚刷新——应用器/备份/回滚零改动兼容。
    嵌入代码变更会要求 webui.dist 编译产物在场（缺则先跑 build_frontend.py）。
    交互路径 stale exe 先红后绿：pre_ask_rebuild 先问询/按需重编译
    （--menu 无人值守不问，05 守卫维持原判定口径）。
    """
    if not pre_ask_rebuild(args, run_dir):
        return False   # 重编译中止/失败——run_step 已给日志指引
    cmd = [str(PYTHON), str(SCRIPTS / "build_code_update.py")]
    out_dir = Path(args.out) if args.out else (REPO / "dist")
    if args.out:
        cmd += ["--out", str(out_dir)]
    if not run_step(run_dir, "05-code-pack", "代码层更新包（固定代码层文件集，免组装树）",
                    cmd):
        return False
    ok = _update_exe_and_verify(run_dir, out_dir, pack_log="05-code-pack.log")
    if ok:
        print("[code-pack] 提示：发行完成后跑 "
              "Scripts\\build_code_update.py --record-anchor 落锚（或打 release/<V> tag）。")
    return ok


def _retire_update_loose_files(out_dir: Path, run_dir: Path, to_version: str) -> list:
    """单文件终态收口（用户裁决 2026-12-29）：载荷（清单+zip）已嵌入
    Update.exe——dist 内散件移入本次运行日志目录 update_payload/ 归档，
    升级产物只剩单文件 Update.exe。verify-only（07 步）通过后调用。"""
    payload_dir = Path(run_dir) / "update_payload"
    names = ["UPDATE_MANIFEST.json"]
    manifest = Path(out_dir) / "UPDATE_MANIFEST.json"
    if manifest.is_file():
        try:
            zip_name = json.loads(
                manifest.read_text(encoding="utf-8")).get("zip")
            if zip_name:
                names.append(zip_name)
        except (OSError, ValueError):
            pass   # 清单不可读时只按名单收（zip 名从清单来）
    vols = Path(out_dir) / f"AUTOlive-{to_version}-update.volumes.json"
    if vols.is_file():
        names.append(vols.name)
    payload_dir.mkdir(parents=True, exist_ok=True)
    moved = []
    for name in names:
        src = Path(out_dir) / name
        if not src.is_file():
            continue
        shutil.move(str(src), str(payload_dir / name))
        moved.append(name)
    # 自定义 --out 时同步进仓库 dist 的清单副本（更新器版本命名输入）——
    # 同字节的构建中间件，随收口一并移除（默认 out=dist 时同一文件，已移）。
    repo_dist_manifest = REPO / "dist" / "UPDATE_MANIFEST.json"
    if repo_dist_manifest.is_file() \
            and repo_dist_manifest.resolve() != manifest.resolve():
        repo_dist_manifest.unlink()
    return moved


def _update_exe_and_verify(run_dir: Path, out_dir: Path,
                           pack_log: str = "05-code-pack.log") -> bool:
    """更新包收尾三步（构建路径共用）：清单同步→更新器 exe→verify-only。"""
    manifest = out_dir / "UPDATE_MANIFEST.json"
    if not manifest.is_file():
        tail(log_path(run_dir, pack_log), 5)
        print(f"[FAIL] 未在 {out_dir} 找到 UPDATE_MANIFEST.json")
        return False
    repo_dist_manifest = REPO / "dist" / "UPDATE_MANIFEST.json"
    if manifest.resolve() != repo_dist_manifest.resolve():
        shutil.copyfile(manifest, repo_dist_manifest)   # 默认 out=dist 时为同一文件，跳过
    # 单文件自包含形态（用户裁决）：载荷（清单+zip）嵌入 Update.exe——
    # 用户只下载一个 exe 即可更新；dist 散件收口见 _retire_update_loose_files。
    if not run_step(run_dir, "06-update-exe", "更新器单文件构建（载荷嵌入 AUTOlive-<toV>-Update.exe，requireAdministrator）",
                    [str(PYTHON), str(SCRIPTS / "build_updater.py"),
                     "--embed-payload", str(out_dir)]):
        return False
    to_v = json.loads(manifest.read_text(encoding="utf-8-sig")).get("to_version")
    exe_src = REPO / "dist" / f"AUTOlive-{to_v}-Update.exe"
    if not exe_src.is_file():
        print(f"[FAIL] 更新器 exe 未产出：{exe_src}（查看 06-update-exe 日志）")
        return False
    exe_dst = out_dir / f"AUTOlive-{to_v}-Update.exe"
    if exe_src.resolve() != exe_dst.resolve():
        shutil.copyfile(exe_src, exe_dst)   # 默认 out=dist 时为同一文件，跳过
    print(f"    更新器单文件产物：{exe_dst.name}（载荷内嵌，用户只下载一个程序即可升级）")
    if not run_step(run_dir, "07-update-verify", "更新器 verify-only 校验（包体 SHA-256+清单结构）",
                    [str(PYTHON), str(SCRIPTS / "updater" / "updater.py"),
                     "--cli", "--src", str(out_dir), "--verify-only"]):
        return False
    # 单文件终态收口（用户裁决）：载荷已嵌入 exe——verify 通过后把 dist 内
    # 清单/zip 散件移出归档，升级产物只剩单文件 Update.exe。
    moved = _retire_update_loose_files(out_dir, run_dir, to_v)
    print(f"    [OK] 升级产物=单文件 {exe_dst.name}（dist 只留这一个分发件）")
    if moved:
        print(f"    构建中间件（清单+zip，已嵌入 exe）归档："
              f"{Path(run_dir) / 'update_payload'}")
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
  2) 代码层更新包（固定代码层文件集+新 exe→单文件 Update.exe——分钟级，免组装）
  3) 完整发行版+代码层更新包（先 1 后 2——完整给新装机，更新包给已装机）
  Q) 退出
当前 VERSION：{version}
冒烟测试（选项 1/3 运行时可改，记忆上次选择）：{smoke}
上次发行版：{last}
日志目录：{logs}
=========================================================="""


def menu_loop(args) -> int:
    run_dir = LOG_ROOT / time.strftime("%Y%m%d_%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    while True:
        print(MENU_TEXT.format(version=read_version(),
                               smoke="跳过（缺省）" if load_smoke_pref() else "运行",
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
        if choice in ("1", "3"):
            # 交互路径构建前问「是否复用上次编译产物」与「是否跳过冒烟」：
            # CLI 旗标已给则直接生效不问；--menu 无人值守不问（防挂起——冒烟
            # 口径=CLI 旗标优先→记忆→缺省跳过）；选项 2 无编译/冒烟不问。
            # 答案只作用于本轮构建（写进 run_args 副本、不改写 args）——菜单
            # 下一轮发行必须重新问（R1 审查实证：粘性复用静默跳过编译）。
            run_args = argparse.Namespace(**vars(args))
            if one_shot:
                run_args.skip_smoke = resolve_skip_smoke(run_args)
            else:
                run_args.skip_build = ask_skip_build(run_args)
                run_args.skip_smoke = ask_smoke(run_args)
        if choice == "1":
            ok = (do_build_and_smoke1(run_args, run_dir)
                  and do_package_and_smoke2(run_dir,
                                            skip_smoke=run_args.skip_smoke))
        elif choice == "2":
            ok = do_code_pack(run_args, run_dir)
        elif choice == "3":
            # 完整发行 + 代码层更新包：代码层不依赖组装树（无时序耦合）——
            # 完整发行给未装机用户，代码层更新包给已装机用户（一次发行两态齐备）。
            if not do_full_release(run_args, run_dir):
                return 1
            ok = do_code_pack(run_args, run_dir)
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
                        help="跳过冒烟（一轮含人工确认+冒烟二轮；与 --run-smoke 互斥，"
                             "本旗标显式优先于记忆）")
    parser.add_argument("--run-smoke", action="store_true",
                        help="强制运行冒烟（覆盖缺省跳过与记忆；不改写记忆）")
    parser.add_argument("--out", help="更新包输出目录（默认仓库 dist）")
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
