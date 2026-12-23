# -*- coding: UTF-8 -*-
"""增量更新包构建脚本（发行线第二批 4d，2026-12-23）。

对「上一发行版 dist 树 vs 新 dist 树」做逐文件全量 SHA-256 diff（不复用
BUILD_MANIFEST 的小文件聚合口径——更新包必须知道每个字节的去向），产出：

    dist/AUTOlive-<toV>-update.zip        STORE 模式，条目为安装根相对路径
    dist/UPDATE_MANIFEST.json             更新清单（from/to 版本、逐文件
                                          SHA-256、删除清单、zip 整体校验）
    （zip 超过 --vol-size-gb 时改为分卷 .partNN + *.update.volumes.json，
     应用器经同一跨卷 reader 读取——装机端零合并中间档）

口径（4d 用户裁决）：
- 更新范围 = 代码/配置层；变更触及 runtime312/ 或 models/ → 直接拒绝，
  明示「请走全量包」（该类变更需全量重装语义）；
- 变更总量超 --size-cap-gb（默认 15GB）→ 拒绝并明示该版次改走全量包；
- from_version == to_version → 拒绝（升号是版本校验的锚）。

用法（在仓库根）：
    runtime312\\python.exe Scripts\\build_update_pack.py --from <旧 dist 树>
        [--to <新 dist 树>] [--out dist] [--allow-runtime] [--size-cap-gb 15]

磁盘：本脚本只读两棵树 + 写 zip（≈变更体量），无 55G 级峰值。
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))

from installer.installer_core import CHUNK, InstallError, _sha256_file  # noqa: E402

BUILD_MANIFEST = "BUILD_MANIFEST.json"
FULL_SIZE_CAP_BYTES_DEFAULT = 15 * 10**9
PROTECTED_TOPS = ("runtime312", "models")


def scan_tree(root: Path, on_progress=None) -> dict:
    """全量扫描 dist 树：rel(posix) → {"bytes": int, "sha256": str}。"""
    root = Path(root)
    if not root.is_dir():
        raise InstallError(f"dist 树不存在：{root}")
    out = {}
    paths = []
    for w_root, _, fns in os.walk(root):
        for fn in fns:
            paths.append(Path(w_root) / fn)
    for i, p in enumerate(paths, 1):
        rel = p.relative_to(root).as_posix()
        try:
            st = p.stat()
        except OSError as e:
            raise InstallError(f"扫描失败 {rel}：{e}") from e
        out[rel] = {"bytes": st.st_size, "sha256": _sha256_file(p)}
        if on_progress and i % 500 == 0:
            on_progress(i, len(paths))
    return out


def _protected_hits(changed: list[str], deleted: list[str]) -> list[str]:
    hits = []
    for rel in changed + deleted:
        top = rel.replace("\\", "/").split("/")[0]
        if top in PROTECTED_TOPS:
            hits.append(rel)
    return hits


def diff_trees(old: dict, new: dict) -> tuple[list[str], list[str]]:
    """返回 (changed[新增或内容不同], deleted[旧有新无])；同名同哈希不算变更。"""
    changed = [rel for rel in new if rel not in old or old[rel]["sha256"] != new[rel]["sha256"]]
    deleted = [rel for rel in old if rel not in new]
    return sorted(changed), sorted(deleted)


def _read_tree_version(tree: Path) -> dict:
    bm = Path(tree) / BUILD_MANIFEST
    if not bm.is_file():
        raise InstallError(
            f"{tree} 缺少 {BUILD_MANIFEST}——增量更新只支持带清单的发行版树"
            "（1.0 前老树请直接走全量包）。")
    try:
        data = json.loads(bm.read_text(encoding="utf-8-sig"))
        version = str(data.get("version") or "")
    except Exception as e:
        raise InstallError(f"{bm} 读取失败：{e}") from e
    if not version:
        raise InstallError(f"{bm} 缺少 version 字段")
    return data


def write_pack_zip(changed: list[str], to_tree: Path, zpath: Path,
                   on_progress=None) -> int:
    """STORE zip：条目 = 安装根相对路径（更新包不带顶层组件）。返回 zip 字节数。"""
    to_tree = Path(to_tree)
    total = 0
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED,
                         allowZip64=True) as zf:
        for i, rel in enumerate(changed, 1):
            src = to_tree / rel
            zf.write(src, rel)
            total += src.stat().st_size
            if on_progress and i % 50 == 0:
                on_progress(i, len(changed))
    return zpath.stat().st_size


def slice_zip(zpath: Path, vol_size: int) -> list:
    """流式切分（build_dist.split_volumes 同语义）：返回卷清单。

    分块拷贝（8MB 步长），整卷绝不全量驻留内存——7GB 卷内存峰值恒定 8MB。
    """
    vols = []
    src = open(zpath, "rb")
    seq = 0
    step = 8 * 1024 * 1024
    try:
        while True:
            seq += 1
            vpath = zpath.parent / f"{zpath.name}.part{seq:02d}"
            if vpath.exists():
                vpath.unlink()
            written = 0
            with open(vpath, "wb") as out:
                while written < vol_size:
                    chunk = src.read(min(step, vol_size - written))
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
            if written == 0 and seq > 1:
                vpath.unlink()
                seq -= 1
                break
            vols.append({"volume": vpath.name, "bytes": written,
                         "sha256": _sha256_file(vpath)})
            if written < vol_size:
                break
    finally:
        src.close()
    if not zpath.exists():
        raise InstallError(f"切分后原 zip 意外缺失：{zpath}")
    zpath.unlink()
    return vols


def build_pack(from_dir: Path, to_dir: Path, out_dir: Path,
               allow_runtime: bool = False,
               size_cap: int = FULL_SIZE_CAP_BYTES_DEFAULT,
               vol_size: int = 7 * 10**9, on_scan=None) -> tuple[Path, dict]:
    """构建增量更新包。返回 (UPDATE_MANIFEST 路径, 清单字典)。"""
    from_dir, to_dir, out_dir = Path(from_dir), Path(to_dir), Path(out_dir)
    old_bm = _read_tree_version(from_dir)
    new_bm = _read_tree_version(to_dir)
    from_version, to_version = str(old_bm["version"]), str(new_bm["version"])
    if from_version == to_version:
        raise InstallError(
            f"两棵树版本相同（{to_version}）——升号是增量更新版本校验的锚，"
            "请先更新 to 树的 VERSION/BUILD_MANIFEST。")

    if on_scan:
        on_scan("扫描旧树…")
    old = scan_tree(from_dir, on_progress=on_scan)
    if on_scan:
        on_scan("扫描新树…")
    new = scan_tree(to_dir, on_progress=on_scan)
    changed, deleted = diff_trees(old, new)

    hits = _protected_hits(changed, deleted)
    if hits and not allow_runtime:
        tops = sorted({r.split("/")[0] for r in hits})
        raise InstallError(
            f"本次变更触及需全量重装的目录（{'、'.join(tops)}，"
            f"{len(hits)} 个文件）——增量更新范围=代码/配置层，"
            "该版次请改走全量安装包（--allow-runtime 仅限构建机特殊场景）。")
    total_bytes = sum(new[r]["bytes"] for r in changed)
    if total_bytes > size_cap:
        raise InstallError(
            f"[FULL-PACK REQUIRED] 变更总量 {total_bytes / 1e9:.1f} GB 超过 "
            f"增量阈值 {size_cap / 1e9:.0f} GB——该版次请改走全量安装包并在发版"
            "公告中明示。")

    out_dir.mkdir(parents=True, exist_ok=True)
    zpath = out_dir / f"AUTOlive-{to_version}-update.zip"
    if zpath.exists():
        zpath.unlink()
    write_pack_zip(changed, to_dir, zpath, on_progress=on_scan)
    zip_bytes = zpath.stat().st_size
    zip_sha = _sha256_file(zpath)

    manifest = {
        "format": "autolive-update-manifest/1",
        "kind": "update",
        "from_version": from_version,
        "from_versions": [from_version],
        "to_version": to_version,
        "source_commit": new_bm.get("source_commit", ""),
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "zip": zpath.name,
        "zip_bytes": zip_bytes,
        "zip_sha256": zip_sha,
        "volumes": None,
        "files": {r: {"sha256": new[r]["sha256"], "bytes": new[r]["bytes"]}
                  for r in changed},
        "deletions": deleted,
        "file_count": len(changed),
        "total_bytes": total_bytes,
        "deleted_count": len(deleted),
    }
    if zip_bytes > vol_size:
        manifest["volumes"] = slice_zip(zpath, vol_size)
        vols_manifest = out_dir / f"AUTOlive-{to_version}-update.volumes.json"
        vols_manifest.write_text(
            json.dumps({"version": to_version, "zip": f"AUTOlive-{to_version}-update.zip",
                        "zip_bytes": zip_bytes, "volumes": manifest["volumes"]},
                       ensure_ascii=False, indent=1), encoding="utf-8")
    mpath = out_dir / "UPDATE_MANIFEST.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    return mpath, manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="AUTOlive 增量更新包构建")
    parser.add_argument("--from", dest="from_dir", required=True, help="上一发行版 dist 树")
    parser.add_argument("--to", dest="to_dir", help="新 dist 树（默认 dist/AUTOlive-<V>-portable）")
    parser.add_argument("--out", default=str(REPO / "dist"), help="输出目录（默认仓库 dist）")
    parser.add_argument("--allow-runtime", action="store_true",
                        help="放行 runtime312/models 变更（仅限构建机特殊场景）")
    parser.add_argument("--size-cap-gb", type=float, default=15.0,
                        help="增量包体上限 GB（超限拒绝并明示走全量包）")
    args = parser.parse_args()

    to_dir = args.to_dir
    if not to_dir:
        vf = REPO / "VERSION"
        version = vf.read_text(encoding="utf-8-sig").strip() if vf.is_file() else "1.0.0"
        to_dir = REPO / "dist" / f"AUTOlive-{version}-portable"

    def on_scan(*a):
        if len(a) == 2 and isinstance(a[0], int):
            print(f"[pack]   {a[0]}/{a[1]}", flush=True)
        else:
            print(f"[pack] {a[0]}", flush=True)

    t0 = time.time()
    try:
        mpath, manifest = build_pack(args.from_dir, to_dir, Path(args.out),
                                     allow_runtime=args.allow_runtime,
                                     size_cap=int(args.size_cap_gb * 10**9),
                                     on_scan=on_scan)
    except InstallError as e:
        print(f"[pack][FAIL] {e}")
        return 1
    if manifest["volumes"]:
        n = len(manifest["volumes"])
        print(f"[pack][OK] 分卷形态：{n} 卷 + .update.volumes.json + UPDATE_MANIFEST.json"
              f"（{mpath.parent}，耗时 {(time.time() - t0) / 60:.1f} 分钟）")
    else:
        print(f"[pack][OK] 单 zip：{manifest['zip']}（{manifest['zip_bytes'] / 1e9:.2f} GB）"
              f"+ UPDATE_MANIFEST.json（{mpath.parent}，耗时 {(time.time() - t0) / 60:.1f} 分钟）")
    print(f"[pack]    变更 {manifest['file_count']} 文件 / 删除 {manifest['deleted_count']} 文件；"
          f"{manifest['from_version']} → {manifest['to_version']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
