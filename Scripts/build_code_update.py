# -*- coding: UTF-8 -*-
"""代码层增量更新包构建（固定代码层文件集，免全量组装；发行线代码更新批）。

适用口径（用户裁决 2026-12-25）：增量更新=只打包代码部分，不含模型和运行
时等大文件——已装机用户下载小包（≈450MB 级）即可更新；完整打包保持现状，
给未装机用户提供完整安装。**不做版本间 diff**：每次打包固定代码层文件集
（与组装树复制清单同源推导，见 _code_layer_plan），覆盖式更新。

包内容（构建中间件；菜单链收口后 dist 只留单文件 Update.exe）：
    dist/AUTOlive-<toV>-update.zip        STORE 模式，条目为安装根相对路径
    dist/UPDATE_MANIFEST.json             更新清单（应用器零改动兼容）
    dist/AUTOlive-<toV>-Update.exe        更新器（构建脚本读 dist 清单产出；
                                          经 build_updater --embed-payload 把
                                          上两件嵌入 exe——终态分发=单文件，
                                          散件由菜单链移入运行日志归档）

代码层文件集（与 build_dist.py COPY_ITEMS/ROOT_FILES/ROOT_DIRS 同源——
排除面单点在大载荷名单，防两处清单漂移）：
- 代码目录：COPY_ITEMS tops 剔除大载荷（runtime312/models/realface/apps
  ——apps 实测 8.5GB：gpt-sovits 4.7G + aicovergen 3.8G 模型权重混居）
- 根文件：ROOT_FILES 全量；根目录：ROOT_DIRS（config/config_templates/licenses）
- 编译产物 AUTOlive.exe（构建时必含；嵌入代码变更的生效载体）
- 随包刷新装机端 BUILD_MANIFEST.json（version 锚——不刷新则下一个更新包
  的版本校验必失败）

版本锚（最简语义）：release_anchors.json（repo 根）记录已发行版本——
from_versions = 最近 RELEASE_WINDOW 个发行版本，为展示/追溯元数据（应用器自
AUTO-23 起按「当前版本 < 目标版本」数值比较放行，任意旧版安装可更新；
from_versions 不再作为门槛）。随每次发行跑 --record-anchor 落锚（并建议
打 release/<V> tag）。

边界（如实告知）：
- 代码层更新**不能**升级模型/运行时/GSV-RVC——载荷变更走全量发行（两态分界）；
- 固定集语义：仓库内删除的文件不随包回收（装机端残留无害，全量发行时自然刷新）。

用法（在仓库根）：
    runtime312\\python.exe Scripts\\build_code_update.py --dry-run   # 只看计划
    runtime312\\python.exe Scripts\\build_code_update.py             # 构建
    runtime312\\python.exe Scripts\\build_code_update.py --record-anchor

注意：嵌入代码变更（frontend/utils/danmaku_listener/webui.py/main.py）的
生效载体是 exe——构建前确认 build_nuitka\\webui.dist\\AUTOlive.exe 在场且
不早于最新代码变更（缺/陈旧先跑 Scripts\\build_frontend.py，约 20-40 分钟；
免掉的是 56G 组装+分卷链）。
交互形态（2026-12-30 用户裁决）：检测到 exe 陈旧不再直接拒绝——控制台直跑
（stdin/stdout 均 TTY）先问询「是否现在重编译」，默认 Y=现场调
Scripts\\build_frontend.py（输出直传，约 20-40 分钟）后继续打包；
无人值守（--menu 重定向/CI）不问询维持拒绝，--allow-stale-exe 口径不变。
"""
import argparse
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))

from installer.installer_core import InstallError, _sha256_file  # noqa: E402
from build_update_pack import slice_zip  # noqa: E402  （分卷语义与全量树一致）

# 大载荷名单（单点——build_dist 复制清单里的"不走代码层更新包"子集）
PROTECTED_TOPS = ("runtime312", "models", "realface", "apps")
RELEASE_WINDOW = 3          # from_versions = 最近 N 个已发行版本
FULL_SIZE_CAP_BYTES_DEFAULT = 15 * 10**9
VOL_SIZE_DEFAULT = 7 * 10**9
WALK_EXCLUDE_DIRS = {"__pycache__", ".git"}
WALK_EXCLUDE_SUFFIXES = (".bak",)


def _anchors_file() -> Path:
    return REPO / "release_anchors.json"


def _exe_src() -> Path:
    return REPO / "build_nuitka" / "webui.dist" / "AUTOlive.exe"


def _version() -> str:
    vf = REPO / "VERSION"
    if vf.is_file():
        v = vf.read_text(encoding="utf-8-sig").strip()
        if v:
            return v
    return "1.0.0"


def _head_commit() -> str:
    r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(REPO),
                       capture_output=True, text=True)
    head = r.stdout.strip()
    if r.returncode != 0 or not head:
        raise InstallError(
            "git rev-parse HEAD 失败（source_commit 是报障身份字段，不许空）——"
            f"请在仓库根运行：{r.stderr.strip()}")
    return head


# ------------------------------------------------------- 代码层清单推导 --

def code_layer_plan() -> dict:
    """代码层文件集——与 build_dist 复制清单同源推导（排除面单点）。"""
    import build_dist
    tops = [top for (top, _dst, _exd, _exf) in build_dist.COPY_ITEMS
            if top not in PROTECTED_TOPS]
    plan = {"dirs": sorted(tops), "root_files": list(build_dist.ROOT_FILES),
            "root_dirs": sorted(build_dist.ROOT_DIRS)}
    plan["protected"] = sorted(t for (t, _d, _e, _f) in build_dist.COPY_ITEMS
                               if t in PROTECTED_TOPS)
    return plan


def collect_files() -> list:
    """枚举代码层文件（安装根相对 POSIX 路径）——目录按组装同款排除面
    （__pycache__/*.bak）走文件系统，与组装树内容同源。"""
    plan = code_layer_plan()
    rels, warnings = [], []
    for top in plan["dirs"]:
        base = REPO / top
        if not base.is_dir():
            raise InstallError(f"代码层目录缺失：{top}（工作树不完整？）")
        for w_root, dirs, fns in os.walk(base):
            dirs[:] = [d for d in dirs if d not in WALK_EXCLUDE_DIRS]
            for fn in fns:
                if fn.endswith(WALK_EXCLUDE_SUFFIXES):
                    continue
                rels.append((Path(w_root) / fn).relative_to(REPO).as_posix())
    for rel in plan["root_files"]:
        if not (REPO / rel).is_file():
            raise InstallError(f"随包根文件缺失：{rel}（工作树不完整？）")
        rels.append(rel.replace("\\", "/"))
    for top in plan["root_dirs"]:
        base = REPO / top
        if not base.is_dir():
            # 未跟踪的生成目录（如空的 config_templates）在部分检出/CI 缺席
            # ——与组装树不一致时如实警告并跳过（硬失败留给代码目录）。
            warnings.append(f"随包根目录缺席（跳过）：{top}（若应随包请核对组装清单）")
            continue
        for w_root, dirs, fns in os.walk(base):
            dirs[:] = [d for d in dirs if d not in WALK_EXCLUDE_DIRS]
            for fn in fns:
                if fn.endswith(WALK_EXCLUDE_SUFFIXES):
                    continue
                rels.append((Path(w_root) / fn).relative_to(REPO).as_posix())
    return sorted(set(rels)), warnings


# ------------------------------------------------------------- 版本锚 --

def read_anchors() -> dict:
    if not _anchors_file().is_file():
        raise InstallError(
            f"发行版本锚文件缺失：{_anchors_file()}\n"
            "       首次使用请 --record-anchor 落锚（或手工补录已发行版本）。")
    try:
        return json.loads(_anchors_file().read_text(encoding="utf-8-sig"))
    except Exception as e:
        raise InstallError(f"{_anchors_file().name} 读取失败：{e}") from e


def _version_key(v: str):
    parts = []
    for seg in str(v).split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return parts


def resolve_from_versions() -> tuple:
    """from_versions = 最近 RELEASE_WINDOW 个已发行版本（升序）。"""
    anchors = (read_anchors().get("releases") or {})
    if not anchors:
        raise InstallError(
            f"{_anchors_file().name} 无 releases 记录——请 --record-anchor 落锚。")
    versions = sorted((v for v in anchors if v != _version()),
                      key=_version_key)
    window = versions[-RELEASE_WINDOW:]
    if not window:
        raise InstallError(
            f"锚表内没有可用于 from_versions 的已发行版本（仅 {sorted(anchors)}）"
            "——升号并 --record-anchor 后重试。")
    return window



# 先红后绿（2026-12-30）：命中不再直接拒绝——交互形态先问询，默认 Y
# 现场重编译后继续打包；n/无人值守落回原 FAIL 文案（口径不变）。

REBUILD_ASK = ("是否现在重编译 (Scripts\\build_frontend.py, ~20-40 分钟)？"
               "[Y/n]：")


def _watch_sources(watch_rels: list) -> list:
    """嵌入代码监测集（exe 陈旧口径单点——守卫与菜单层引导共用）。"""
    return [REPO / r for r in watch_rels
            if r.startswith(("frontend/", "utils/", "danmaku_listener/"))
            or r in ("webui.py", "main.py")]


def stale_mtime(exe: Path, watch_rels: list):
    """exe 早于最新嵌入代码变更时返回该变更时刻，否则 None（检测单点，
    check_exe 守卫与交互引导共用——两处不得各判一套）。"""
    sources = _watch_sources(watch_rels)
    if not sources:
        return None
    newest = max(p.stat().st_mtime for p in sources)
    return newest if exe.stat().st_mtime < newest else None


def ask_rebuild() -> bool:
    """stale 交互问询（默认 Y=现场重编译；n=维持原 FAIL 口径）。"""
    print("[code-pack][提示] 检测到 AUTOlive.exe 早于最新代码变更——"
          "更新包内嵌 exe 将不含本次代码（冻结用户拿不到）。")
    try:
        raw = input(REBUILD_ASK)
    except EOFError:
        return False
    return raw.strip().lower() not in ("n", "no", "否")


def run_frontend_build(exe: Path, newest: float) -> bool:
    """现场调 Scripts\\build_frontend.py 重编译（复用其现有参数/输出
    惯例：Nuitka 输出直传），完成且 exe 已新于代码变更才放行。"""
    script = REPO / "Scripts" / "build_frontend.py"
    print(f"[code-pack] 开始重编译前端：{sys.executable} {script}"
          "（输出直传，约 20-40 分钟）")
    rc = subprocess.run([sys.executable, str(script)], cwd=str(REPO)).returncode
    if rc != 0:
        print(f"[code-pack][FAIL] build_frontend.py 退出码 {rc}——exe 未更新，"
              "不继续打包。")
        return False
    if exe.stat().st_mtime < newest:
        print("[code-pack][FAIL] 重编译后 exe 仍早于最新代码变更——不继续打包。")
        return False
    print("[code-pack][OK] 前端重编译完成——exe 已覆盖本次代码，继续打包。")
    return True


# ------------------------------------------------------------ exe 规则 --

def check_exe(allow_stale: bool, watch_rels: list,
              interactive: bool = False) -> tuple:
    """嵌入代码的生效载体——exe 必须在场且不早于最新代码变更（尽力口径）。

    interactive（standalone 控制台直跑，stdin/stdout 均 TTY 且非
    --dry-run）：命中先交互问询——默认 Y=现场重编译 build_frontend 后
    继续；n/无人值守（--menu 重定向/CI）与 --allow-stale-exe 维持原
    口径不变。"""
    exe = _exe_src()
    if not exe.is_file():
        raise InstallError(
            f"编译产物缺失：{exe}\n"
            "       请先跑 Scripts\\build_frontend.py（约 20-40 分钟；"
            "代码层更新包免的是 56G 组装+分卷链，编译本身不可省）。")
    newest = stale_mtime(exe, watch_rels)
    if newest is None or allow_stale:
        return exe
    if interactive and ask_rebuild() and run_frontend_build(exe, newest):
        return exe
    raise InstallError(
        "webui.dist/AUTOlive.exe 早于最新嵌入代码变更——exe 可能不含"
        "本次代码（冻结用户拿不到；仅回退源码链生效）。\n"
        "       请重跑 Scripts\\build_frontend.py；确要沿用旧 exe 用 "
        "--allow-stale-exe（自负）。")
    return exe


def write_build_manifest_entry(to_version: str, commit: str) -> bytes:
    """代码层更新随包刷新装机端 BUILD_MANIFEST.json（version 锚——不刷新则
    下一个更新包的版本校验必失败）。全量口径字段不重算，如实注记。"""
    data = {
        "version": to_version,
        "source_commit": commit,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "builder": "git-code-update",
        "note": "代码层增量更新——total_files/total_bytes/file_sha256 为上次"
                "全量组装口径，未随本包重算。",
    }
    return json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")


# ------------------------------------------------------------ 打包主流程 --

def _rebuild_interactive(args) -> bool:
    """交互重编译问询仅开在 standalone 控制台直跑（stdin/stdout 均 TTY 且
    非 --dry-run）：--menu/CI 输出重定向（非 TTY）不问询——防挂起，守卫
    保持原拒绝口径。"""
    if args.dry_run:
        return False
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (ValueError, OSError):  # 流已关闭/被替换的极端形态
        return False


def build_code_pack(args) -> dict:
    version = _version()
    from_versions = resolve_from_versions()
    if not args.dry_run and (version in from_versions
                             or version in (read_anchors().get("releases") or {})):
        raise InstallError(
            f"VERSION（{version}）已是已发行版本——升号是增量更新的版本锚，"
            "请先升 VERSION 再打包。")
    rels, warnings = collect_files()
    exe = check_exe(args.allow_stale_exe, rels, interactive=_rebuild_interactive(args))
    for w in warnings:
        print(f"[code-pack][WARN] {w}")

    files = {rel: {"sha256": _sha256_file(REPO / rel),
                   "bytes": (REPO / rel).stat().st_size} for rel in rels}
    files["AUTOlive.exe"] = {"sha256": _sha256_file(exe),
                             "bytes": exe.stat().st_size}
    total_bytes = sum(f["bytes"] for f in files.values())
    if total_bytes > int(args.size_cap_gb * 10**9):
        raise InstallError(
            f"[FULL-PACK REQUIRED] 代码层总量 {total_bytes / 1e9:.1f} GB 超过"
            f" 阈值 {args.size_cap_gb} GB——核对大载荷名单是否漂移。")

    head = _head_commit()
    plan = {
        "to_version": version, "from_versions": from_versions,
        "head": head, "rels": rels,
        "exe": str(exe), "exe_bytes": exe.stat().st_size,
        "total_bytes": total_bytes, "file_count": len(files),
        "warnings": warnings,
    }
    if args.dry_run:
        return plan

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    zpath = out_dir / f"AUTOlive-{version}-update.zip"
    if zpath.exists():
        zpath.unlink()
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED,
                         allowZip64=True) as zf:
        for rel in rels:
            zf.write(REPO / rel, rel)
        zf.write(exe, "AUTOlive.exe")
        zf.writestr("BUILD_MANIFEST.json",
                    write_build_manifest_entry(version, head))
    zip_bytes = zpath.stat().st_size
    from_version = from_versions[-1]   # 展示口径：最近一个已发行版本
    manifest = {
        "format": "autolive-update-manifest/1",
        "kind": "update",
        "builder": "git-code",
        "from_version": from_version,
        "from_versions": from_versions,
        "to_version": version,
        "source_commit": head,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "zip": zpath.name,
        "zip_bytes": zip_bytes,
        "zip_sha256": _sha256_file(zpath),
        "volumes": None,
        "files": files,
        "deletions": [],
        "file_count": len(files),
        "total_bytes": total_bytes,
        "deleted_count": 0,
    }
    if zip_bytes > args.vol_size_gb * 10**9:
        manifest["volumes"] = slice_zip(zpath, int(args.vol_size_gb * 10**9))
        (out_dir / f"AUTOlive-{version}-update.volumes.json").write_text(
            json.dumps({"version": version, "zip": zpath.name,
                        "zip_bytes": zip_bytes, "volumes": manifest["volumes"]},
                       ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "UPDATE_MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    plan["manifest"] = manifest
    return plan


def record_anchor() -> None:
    version = _version()
    require_clean_worktree_for_anchor()
    head = _head_commit()
    data = read_anchors() if _anchors_file().is_file() else {"releases": {}}
    data.setdefault("releases", {})[version] = {
        "commit": head[:12], "date": time.strftime("%Y-%m-%d")}
    _anchors_file().write_text(json.dumps(data, ensure_ascii=False, indent=1),
                               encoding="utf-8")
    print(f"[anchor][OK] {version} → {head[:12]}（{_anchors_file().name}）")
    print(f"[anchor] 建议同步打 tag：git tag release/{version} {head[:12]}")


def require_clean_worktree_for_anchor() -> None:
    """锚=发行事实记录：HEAD 即该次发行源，脏树落锚会让锚失真。"""
    st = subprocess.run(["git", "status", "--porcelain"], cwd=str(REPO),
                        capture_output=True, text=True)
    if st.returncode != 0:
        raise InstallError(f"git status 失败：{st.stderr.strip()}")
    if st.stdout.strip():
        raise InstallError(
            "工作树不干净——锚是发行事实记录（VERSION→HEAD），请先提交发行"
            "相关改动再落锚。")


def main() -> int:
    parser = argparse.ArgumentParser(description="AUTOlive 代码层增量更新包（固定代码层文件集）")
    parser.add_argument("--out", default=str(REPO / "dist"), help="输出目录")
    parser.add_argument("--size-cap-gb", type=float, default=15.0,
                        help="包体上限 GB（超限拒绝并核对大载荷名单）")
    parser.add_argument("--vol-size-gb", type=float, default=7.0,
                        help="分卷大小 GB（与全量树 pack 同语义）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印计划（清单/体积/exe 状态），不落盘")
    parser.add_argument("--record-anchor", action="store_true",
                        help="把 VERSION→HEAD 落入 release_anchors.json（随发行执行）")
    parser.add_argument("--allow-stale-exe", action="store_true",
                        help="沿用早于代码变更的 exe（明示：冻结用户拿不到本次代码）")
    args = parser.parse_args()
    if args.record_anchor:
        try:
            record_anchor()
            return 0
        except InstallError as e:
            print(f"[anchor][FAIL] {e}")
            return 1
    t0 = time.time()
    try:
        plan = build_code_pack(args)
    except InstallError as e:
        print(f"[code-pack][FAIL] {e}")
        return 1
    print(f"[code-pack] 代码层 {plan['file_count']} 文件 / "
          f"{plan['total_bytes'] / 1e6:.0f} MB（含 exe "
          f"{plan['exe_bytes'] / 1e6:.0f} MB）；{plan['from_versions']} → "
          f"{plan['to_version']}（HEAD {plan['head'][:12]}）")
    if args.dry_run:
        for rel in plan["rels"][:40]:
            print(f"[dry-run]   {rel}")
        if len(plan["rels"]) > 40:
            print(f"[dry-run]   …共 {len(plan['rels'])} 个代码文件")
        print("[dry-run] 未落盘。")
        return 0
    m = plan["manifest"]
    if m["volumes"]:
        print(f"[code-pack][OK] 分卷形态：{len(m['volumes'])} 卷 + volumes.json"
              f" + UPDATE_MANIFEST.json（耗时 {(time.time() - t0) / 60:.1f} 分钟）")
    else:
        print(f"[code-pack][OK] 单 zip：{m['zip']}（{m['zip_bytes'] / 1e6:.0f} MB）"
              f"+ UPDATE_MANIFEST.json（耗时 {(time.time() - t0) / 60:.1f} 分钟）")
    print("[code-pack] 提示：发行完成后跑 --record-anchor 落锚（或打 release/<V> tag）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
