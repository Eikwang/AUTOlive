# -*- coding: UTF-8 -*-
"""AUTOlive 增量更新应用器核心库（发行线第二批 4d，2026-12-23）。

纯逻辑层（无 UI 依赖）——tkinter 向导（updater.py）与 CLI/守卫测试共用。
与安装器（Scripts/installer/installer_core.py）共用同一「校验→备份→落盘」
核心组件：路径安全（_safe_target）、SHA-256（_sha256_file）、跨卷 seek
reader（VolumeSpanReader）直接复用；本模块只新增更新链路语义：

- 停服探测：目标安装的 webui 端口探活（config.json webui.port，fallback
  8086）+ AUTOlive.exe 进程名（tasklist）——在服拒绝应用；
- 版本校验（2026-12-29 用户裁决：任意旧版可更新）：目标安装根
  BUILD_MANIFEST.json 存在且 version < to_version（数值元组比较，
  1.2.2/1.2.10 类版本不作字符串比较）即放行——不再限制 from_versions
  名单（该字段降级为展示/追溯元数据）；无 manifest 的 1.0 前老装机拒绝
  并指引全量重装；已到 to_version 时给「无需重复应用」的明确拒绝（重跑
  幂等）；高于 to_version 拒绝降级并明示（不静默）；
- 备份：被覆盖/删除的文件进安装根 update_backup_<ts>/（BACKUP_MANIFEST.json
  记录 created/overwritten/deleted 三类清单供回滚）；
- 落盘 → 删除清单 → 逐文件 SHA-256 读回校验；失败/中断自动回滚还原。

更新范围口径（4d 用户裁决）：代码/配置层；变更触及 runtime312/ 或 models/
时 pack-builder 直接拒绝并明示「请走全量包」（--allow-runtime 仅限构建机
特殊场景，正常发版永不使用）。
"""
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

try:
    from installer import installer_core as ic  # noqa: E402
except ImportError:
    # 冻结形态（Nuitka onefile）：'installer' 包经动态 sys.path 解析、静态
    # 不可见 → 未编译进 exe（R1 取证实证 ModuleNotFoundError→静默 exit=1）。
    # 构建侧经 --include-module=installer_core + PYTHONPATH 编入顶层模块名。
    try:
        import installer_core as ic  # noqa: E402
    except ImportError:
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location(
            "installer_core", _SCRIPTS / "installer" / "installer_core.py")
        ic = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(ic)

CHUNK = ic.CHUNK
BS = chr(92)  # backslash（路径归一用）
UpdateError = ic.InstallError
VolumeSpanReader = ic.VolumeSpanReader
_safe_target = ic._safe_target
_sha256_file = ic._sha256_file
missing_volumes = ic.missing_volumes   # 分卷齐全性（#23 同源单点）

DEFAULT_INSTALL_DIR = r"C:\AUTOlive"
MANIFEST_NAME = "UPDATE_MANIFEST.json"
BUILD_MANIFEST = "BUILD_MANIFEST.json"
BACKUP_PREFIX = "update_backup_"
FULL_SIZE_CAP_BYTES = 15 * 10**9
PROTECTED_TOPS = ("runtime312", "models")


# ---------------------------------------------------------------- manifest --

def find_pack(src_dir: Path) -> Path:
    """更新包目录内找唯一 UPDATE_MANIFEST.json（零/多份均为错误）。"""
    src_dir = Path(src_dir)
    if not src_dir.is_dir():
        raise UpdateError(f"更新包目录不存在：{src_dir}")
    hits = sorted(p for p in src_dir.glob(MANIFEST_NAME) if p.is_file())
    if not hits:
        raise UpdateError(
            f"目录内未找到更新包清单（{MANIFEST_NAME}）：{src_dir}\n"
            "请确认更新包 zip 与清单文件下载在同一目录。")
    if len(hits) > 1:
        raise UpdateError("目录内发现多份更新包清单，无法判定包组（请分开目录存放）")
    return hits[0]


def load_manifest(manifest_path: Path) -> dict:
    """读取并结构校验 UPDATE_MANIFEST（字段缺失即拒绝，fail-closed）。"""
    try:
        data = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    except Exception as e:
        raise UpdateError(f"更新包清单读取失败（{Path(manifest_path).name}）：{e}") from e
    for key in ("format", "from_versions", "to_version", "zip", "zip_bytes",
                "zip_sha256", "files", "deletions"):
        if key not in data:
            raise UpdateError(f"更新包清单缺少字段 {key}（清单不完整，请重新下载）")
    if data.get("format") != "autolive-update-manifest/1":
        raise UpdateError(f"更新包清单格式不受支持：{data.get('format')}")
    if not isinstance(data["from_versions"], list) or not data["from_versions"]:
        raise UpdateError("更新包清单 from_versions 为空（清单损坏）")
    if not isinstance(data["files"], dict):
        raise UpdateError("更新包清单 files 字段损坏（应为映射）")
    if not isinstance(data["deletions"], list):
        raise UpdateError("更新包清单 deletions 字段损坏（应为列表）")
    for rel, meta in data["files"].items():
        if not isinstance(meta, dict) or "sha256" not in meta or "bytes" not in meta:
            raise UpdateError(f"更新包清单 files[{rel}] 缺少 sha256/bytes（清单损坏）")
    data["files"] = {_validate_rel(rel, "files"): meta
                     for rel, meta in data["files"].items()}
    data["deletions"] = [_validate_rel(rel, "deletions")
                         for rel in data["deletions"]]
    return data


def _validate_rel(rel: str, where: str) -> str:
    """清单相对路径白名单校验（拒绝对路径/盘符/绝对/.. 逃逸——删除与备份
    与落盘共用同口径）；反斜杠归一为 POSIX 分隔。任何越界即整体拒绝。"""
    if not isinstance(rel, str) or not rel.strip():
        raise UpdateError(f"更新包清单 {where} 含空路径（清单损坏）")
    posix = rel.replace("\\", "/")
    pp = PurePosixPath(posix)
    bad = (not parts_ok(pp) or pp.is_absolute()
           or any(seg in ("..", ".") or (len(seg) >= 2 and seg[1] == ":")
                  for seg in pp.parts))
    if bad:
        raise UpdateError(
            f"更新包清单 {where} 含非法路径条目（{rel}），已中止——"
            "清单与包体不配套或被篡改，请重新下载更新包")
    return posix


def parts_ok(pp: PurePosixPath) -> bool:
    return len(pp.parts) > 0


# ------------------------------------------------------------------ verify --

def verify_pack(src_dir: Path, manifest: dict, on_volume=None,
                cancel: threading.Event | None = None) -> list[str]:
    """更新包校验：切片形态逐卷 SHA-256（复用安装器语义）；单 zip 整体 SHA-256。"""
    if manifest.get("volumes"):
        return ic.verify_volumes(src_dir, {"volumes": manifest["volumes"]},
                                 on_volume=on_volume, cancel=cancel)
    zpath = Path(src_dir) / manifest["zip"]
    if not zpath.is_file():
        if on_volume:
            on_volume(0, 1, manifest["zip"], "缺失")
        return [manifest["zip"]]
    if on_volume:
        on_volume(0, 1, manifest["zip"], "校验中…")
    actual = _sha256_file(zpath, cancel=cancel)
    ok = actual == manifest["zip_sha256"]
    if on_volume:
        on_volume(0, 1, manifest["zip"], "OK" if ok else "损坏（SHA-256 不匹配）")
    return [] if ok else [manifest["zip"]]


def open_zip(src_dir: Path, manifest: dict) -> tuple[zipfile.ZipFile, object]:
    """打开更新包 zip（切片 → VolumeSpanReader；单件 → 直开）。返回 (zf, reader)。"""
    if manifest.get("volumes"):
        paths = [Path(src_dir) / v["volume"] for v in manifest["volumes"]]
        sizes = [int(v["bytes"]) for v in manifest["volumes"]]
        reader = VolumeSpanReader(paths, sizes)
        buffered = io.BufferedReader(reader, CHUNK)
        try:
            zf = zipfile.ZipFile(buffered, "r")
        except zipfile.BadZipFile as e:
            reader.close()
            raise UpdateError(
                f"更新包合并读取失败：{e}\n最常见原因是分卷未下载完整或顺序被改变。") from e
        return zf, reader
    zpath = Path(src_dir) / manifest["zip"]
    if not zpath.is_file():
        raise UpdateError(f"更新包 zip 缺失：{zpath}")
    try:
        return zipfile.ZipFile(zpath, "r"), None
    except zipfile.BadZipFile as e:
        raise UpdateError(f"更新包 zip 损坏：{e}") from e


# ------------------------------------------------------------- 停服/版本探测 --

def resolve_port(cfg_path: Path) -> int:
    """webui 端口：config.json webui.port（str→int 容错），异常/越界 fallback 8086。"""
    try:
        node = json.loads(Path(cfg_path).read_text(encoding="utf-8-sig"))
        port = int(str((node.get("webui") or {}).get("port") or 8086))
        return port if 0 < port < 65536 else 8086
    except Exception:
        return 8086


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


def _autolive_process_running() -> bool:
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq AUTOlive.exe"],
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return False
    return "AUTOlive.exe" in (proc.stdout or "")


def server_running(cfg_path: Path, port: int | None = None,
                   probe_port: bool = True, probe_process: bool = True) -> str | None:
    """停服探测：返回在服原因描述；None = 可安全应用。"""
    reasons = []
    if probe_port:
        p = port if port is not None else resolve_port(cfg_path)
        if _port_open(p):
            reasons.append(f"端口 {p} 有服务在监听")
    if probe_process and _autolive_process_running():
        reasons.append("AUTOlive.exe 进程在运行")
    return "；".join(reasons) if reasons else None


def version_tuple(v: str) -> tuple:
    """版本字符串 → 可比较数值元组（'1.2.10' 与 '1.2.2' 绝不作字符串比较）。

    逐段取连续数字（非数字后缀如 '1.2.1-beta' 记 0）。比较请用
    version_cmp（短元组补零对齐，'1.2' 与 '1.2.0' 等价）。"""
    parts = []
    for seg in str(v).strip().split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def version_cmp(a: str, b: str) -> int:
    """数值版本比较：返回 -1 / 0 / 1（短元组补零对齐后逐段比较）。"""
    ta, tb = version_tuple(a), version_tuple(b)
    n = max(len(ta), len(tb))
    ta += (0,) * (n - len(ta))
    tb += (0,) * (n - len(tb))
    return (ta > tb) - (ta < tb)


def target_state(target: Path, manifest: dict) -> tuple[str, bool]:
    """读取目标版本锚。返回 (当前版本, 是否已到 to_version)。

    版本接受条件（2026-12-29 用户裁决「任意旧版可更新」）：当前 < to_version
    （数值元组比较）即放行，不再限制 from_versions 名单；当前 == to_version
    不在此抛——由 apply 区分「完整应用过」（幂等拒绝）与「中途被打断的
    半成品」（修复模式）；当前 > to_version 拒绝降级并明示（不静默）。
    """
    bm = Path(target) / BUILD_MANIFEST
    if not bm.is_file():
        raise UpdateError(
            f"目标目录缺少 {BUILD_MANIFEST}——早期（1.0 前）老装机无法增量更新，"
            "请走全量安装包重装（用户数据 config/data/log 不受影响）。")
    try:
        data = json.loads(bm.read_text(encoding="utf-8-sig"))
        current = str(data.get("version") or "")
    except Exception as e:
        raise UpdateError(f"{BUILD_MANIFEST} 读取失败：{e}——请走全量安装包重装") from e
    if not current:
        raise UpdateError(f"{BUILD_MANIFEST} 缺少 version 字段——请走全量安装包重装")
    to_version = str(manifest["to_version"])
    if current == to_version:
        return current, True
    if version_cmp(current, to_version) < 0:
        return current, False
    raise UpdateError(
        f"当前安装为 AUTOlive {current}，高于更新包目标 {to_version}——"
        "更新器不执行降级；如需回退旧版本，请使用对应旧版的全量安装包重装"
        "（用户数据 config/data/log 不受影响）。")


def check_target(target: Path, manifest: dict) -> str:
    """版本校验：返回目标当前版本；不满足即抛 UpdateError。"""
    current, already = target_state(target, manifest)
    if already:
        raise UpdateError(f"当前安装已是 {current}，无需重复应用本更新包。")
    return current


# ------------------------------------------------------------------- 备份 --

def backup_changed(target: Path, manifest: dict,
                   backup_root: Path | None = None) -> tuple[Path, dict]:
    """把将被覆盖/删除的现存文件拷进 update_backup_<ts>/，写 BACKUP_MANIFEST.json。

    返回 (backup_dir, 记录字典)；created（新增文件）在落盘后由
    record_created 补记。重复应用时备份目录按时间戳新开，不互相覆盖。
    """
    target = Path(target)
    backup_dir = backup_root or target / f"{BACKUP_PREFIX}{time.strftime('%Y%m%d_%H%M%S')}"
    overwritten, deleted = [], []
    for rel in manifest["files"]:
        if (target / rel).is_file():
            overwritten.append(rel)
    for rel in manifest["deletions"]:
        if (target / rel).is_file():
            deleted.append(rel)
    record = {"created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "to_version": manifest.get("to_version"),
              "overwritten": overwritten, "deleted": deleted, "created": []}
    try:
        for rel in overwritten + deleted:
            src = target / rel
            dst = _safe_target(backup_dir, rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "BACKUP_MANIFEST.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    except BaseException:
        # 备份半途失败（含磁盘满）：清掉残留的部分备份，不让它占着空间
        if backup_dir.is_dir() and not (backup_dir / "BACKUP_MANIFEST.json").is_file():
            shutil.rmtree(backup_dir, ignore_errors=True)
        raise
    return backup_dir, record


def record_created(backup_dir: Path, record: dict) -> None:
    """落盘后把「新增文件」补记进备份清单（回滚时需删掉它们）。"""
    (Path(backup_dir) / "BACKUP_MANIFEST.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")


# ------------------------------------------------------------------- 应用 --

def _clear_replaced_dir(target: Path, d: Path, manifest: dict) -> None:
    """落盘前清移「同路径旧目录」（新版本把目录换成了文件）。

    仅当目录内全部现存文件都在删除清单里（更新前状态已被备份账目覆盖）
    才允许整树移除；否则 fail-closed 拒绝，绝不吞掉账目外的现存文件。
    """
    if not d.is_dir():
        return
    del_set = {str(x).replace(BS, "/") for x in manifest["deletions"]}
    strays = []
    for f in d.rglob("*"):
        if f.is_file():
            rel = str(f.relative_to(target)).replace(BS, "/")
            if rel not in del_set:
                strays.append(rel)
    if strays:
        raise UpdateError(
            f"无法应用布局变更：{d.name} 目录下存在删除清单之外的文件（如 "
            f"{strays[0]}）——请手动确认后删除该目录再重试。")
    shutil.rmtree(d)


def apply_files(zf: zipfile.ZipFile, target: Path, manifest: dict,
                on_progress=None, cancel: threading.Event | None = None,
                record: dict | None = None, backup_dir: Path | None = None
                ) -> tuple[int, int]:
    """落盘变更文件（覆盖/新增）。返回 (文件数, 字节数)。条目逐个过路径安全。

    record/backup_dir 提供时，每个新增文件在开写之前先记账并落盘
    BACKUP_MANIFEST——中途任何失败（含写一半）回滚都能清掉它们。
    """
    target = Path(target)
    infos = zf.infolist()
    total_bytes = sum(i.file_size for i in infos)
    done_bytes, files = 0, 0
    last_report = 0.0
    overwritten = set(record["overwritten"]) if record is not None else set()
    for info in infos:
        if cancel is not None and cancel.is_set():
            raise UpdateError("已取消")
        rel = info.filename.replace(BS, "/")
        dest = _safe_target(target, rel)  # 拒绝逃逸条目（不创建任何东西）
        parent = dest.parent
        if parent.exists() and not parent.is_dir():
            # 布局变更：旧版本同位置是文件、新版本是目录。只有该文件在删除清单里
            # （= backup_changed 已备份）才允许清移；账目外文件（用户自加/被改安装）
            # 一律 fail-closed，绝不无声销毁。
            if str(parent.relative_to(target)).replace(BS, "/") not in (
                    {d.replace(BS, "/") for d in manifest["deletions"]}):
                raise UpdateError(
                    f"无法应用：{rel} 的父路径被删除清单之外的文件占用"
                    f"（{parent.name}）——请手动确认后处理再重试。")
            parent.unlink()
        _clear_replaced_dir(target, dest, manifest)
        if (record is not None and backup_dir is not None
                and rel not in overwritten and rel not in record["created"]):
            record["created"].append(rel)
            record_created(backup_dir, record)   # 开写前先落账：写一半也能回滚
        parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info, "r") as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out, CHUNK)
        files += 1
        done_bytes += info.file_size
        if on_progress:
            now = time.time()
            if now - last_report >= 0.2 or done_bytes == total_bytes:
                last_report = now
                on_progress(files, len(infos), done_bytes, total_bytes)
    if on_progress:
        on_progress(files, len(infos), done_bytes, total_bytes)
    return files, total_bytes


def verify_applied(target: Path, manifest: dict, on_progress=None,
                   cancel: threading.Event | None = None) -> None:
    """逐文件 SHA-256 读回校验（应用器落盘正确性的硬门）。失败抛 UpdateError。"""
    target = Path(target)
    files = manifest["files"]
    for i, (rel, meta) in enumerate(files.items(), 1):
        if cancel is not None and cancel.is_set():
            raise UpdateError("已取消")
        p = target / rel
        if not p.is_file():
            raise UpdateError(f"应用后校验失败：{rel} 缺失")
        if _sha256_file(p, cancel=cancel) != meta["sha256"]:
            raise UpdateError(f"应用后校验失败：{rel} SHA-256 不匹配")
        if on_progress:
            on_progress(i, len(files))


def _prune_empty_dirs(target: Path, keep: Path | None = None) -> None:
    """自底向上清空目录（只 rmdir 空目录，绝不删文件；keep 豁免）。"""
    for root, dirs, fns in os.walk(target, topdown=False):
        if dirs or fns:
            continue
        if keep is not None and Path(root) == Path(keep):
            continue
        try:
            Path(root).rmdir()
        except OSError:
            pass


def delete_removed(target: Path, manifest: dict) -> int:
    """执行删除清单；随后自底向上清掉因此变空的目录（仅限安装根内）。"""
    target = Path(target)
    removed = 0
    for rel in manifest["deletions"]:
        p = _safe_target(target, rel)
        if p.is_file():
            try:
                p.unlink()
                removed += 1
            except OSError as e:
                raise UpdateError(f"删除 {rel} 失败：{e}") from e
    _prune_empty_dirs(target)
    return removed


def rollback(target: Path) -> None:
    """按 update_backup_<ts>/ 内最新 BACKUP_MANIFEST.json 还原：

    - created：删除（本更新引入的新文件）；
    - overwritten/deleted：从备份拷回。
    """
    target = Path(target)
    cands = sorted(p for p in target.glob(f"{BACKUP_PREFIX}*") if p.is_dir())
    if not cands:
        raise UpdateError("未找到备份目录，无法回滚——请走全量安装包重装。")
    backup_dir = cands[-1]
    bm = backup_dir / "BACKUP_MANIFEST.json"
    if not bm.is_file():
        raise UpdateError("备份清单缺失，无法回滚——请走全量安装包重装。")
    record = json.loads(bm.read_text(encoding="utf-8-sig"))
    for rel in record.get("created", []):
        try:
            p = _safe_target(target, rel)
        except UpdateError:
            continue
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass
    for rel in record.get("overwritten", []) + record.get("deleted", []):
        src = backup_dir / rel
        if src.is_file():
            try:
                dst = _safe_target(target, rel)
            except UpdateError:
                continue
            if dst.is_dir():
                # 更新把文件换成了目录（或残留半成品目录）——先移除再还原文件
                shutil.rmtree(dst, ignore_errors=True)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    _prune_empty_dirs(target, keep=backup_dir)


def check_space(target: Path, manifest: dict, margin: float = 1.10) -> tuple[bool, int, int]:
    """应用盘余量预检：需要 ≈（变更文件字节 + 现存被覆盖/被删除文件备份字节）
    × 1.10（删除不折抵，从紧；备份要先占同等空间）。"""
    backup_need = 0
    for rel in list(manifest["files"]) + list(manifest["deletions"]):
        try:
            p = Path(target) / rel
            if p.is_file():
                backup_need += p.stat().st_size
        except OSError:
            continue
    need = int((manifest["total_bytes"] + backup_need) * margin)
    target_abs = Path(os.path.abspath(str(target)))
    probe = target_abs if target_abs.exists() else target_abs.anchor
    free = shutil.disk_usage(str(probe)).free
    return need <= free, need, free


def apply(src_dir: Path, target: Path, on_log=None, on_volume=None,
          on_extract=None, on_verify=None, cancel: threading.Event | None = None,
          allow_running: bool = False) -> dict:
    """全链应用：停服探测 → 版本校验 → 包校验 → 空间预检 → 备份 → 落盘
    → 删除 → 读回校验。任何失败自动回滚（备份还原）后抛 UpdateError。"""
    def log(msg: str):
        if on_log:
            on_log(msg)

    src_dir, target = Path(src_dir), Path(target)
    manifest = load_manifest(find_pack(src_dir))
    log(f"更新包：AUTOlive → {manifest['to_version']}"
        f"（{len(manifest['files'])} 个变更文件，{manifest['total_bytes'] / 1e9:.2f} GB；"
        "任意旧版安装可应用）")

    log("第 1/5 步：停服探测…")
    if not allow_running:
        reason = server_running(target / "config.json")
        if reason:
            raise UpdateError(
                f"AUTOlive 似乎正在运行（{reason}）——请先在托盘或任务管理器完全退出"
                " AUTOlive，再重新运行更新器。")
    log("  未检测到在服实例。")

    log("第 2/5 步：目标安装校验…")
    current, already = target_state(target, manifest)
    if already:
        # 已到 to_version：先核查上次应用完整性——完整（文件全过 + 删除清单
        # 已执行）即幂等拒绝；半成品（关窗/断电打断，含删了一半）进入修复模式
        # 重新落盘 + 重跑删除清单，而不是拒绝。
        log("  当前版本已是 to_version——核查上次应用完整性…")
        problem = None
        try:
            verify_applied(target, manifest)
        except UpdateError as ve:
            problem = str(ve)
        if problem is None:
            # is_file 与 delete_removed 同口径：文件→目录转换后，删除路径
            # 以目录形态存在是合法终态，不算残留
            leftover = [rel for rel in manifest["deletions"]
                        if (Path(target) / rel).is_file()]
            if leftover:
                problem = f"删除清单未执行完（残留 {leftover[0]}）"
        if problem is None:
            raise UpdateError(f"当前安装已是 {current}，无需重复应用本更新包。")
        log(f"  [WARN] 版本已换代但应用未完成（{problem}）——进入修复模式重新应用。")
    else:
        log(f"  当前版本 {current}，可应用。")

    log("第 3/5 步：更新包完整性校验…")
    bad = verify_pack(src_dir, manifest, on_volume=on_volume, cancel=cancel)
    if bad:
        raise UpdateError(
            "以下更新包文件损坏或缺失，请重新下载后重新运行更新器：\n"
            + "\n".join(f"  · {name}" for name in bad))
    log("  校验通过。")

    ok, need, free = check_space(target, manifest)
    if not ok:
        raise UpdateError(
            f"目标盘空间不足：应用约需 {need / 1e9:.1f} GB，"
            f"目标盘当前可用 {free / 1e9:.1f} GB。请清理磁盘后重试。")

    zf, reader = open_zip(src_dir, manifest)
    backup_dir = None
    try:
        log("第 4/5 步：备份将变更的文件…")
        backup_dir, record = backup_changed(target, manifest)
        log(f"  备份于 {backup_dir.name}（覆盖 {len(record['overwritten'])}，"
            f"删除 {len(record['deleted'])}）")

        try:
            log(f"第 5/5 步：落盘 {len(manifest['files'])} 个文件…")
            files, total = apply_files(zf, target, manifest, on_progress=on_extract,
                                       cancel=cancel, record=record,
                                       backup_dir=backup_dir)
            # 兜底对账（apply_files 已逐文件预记账，此处只补漏）
            for rel in manifest["files"]:
                if rel not in record["overwritten"] and rel not in record["created"]:
                    record["created"].append(rel)
            record_created(backup_dir, record)
            removed = delete_removed(target, manifest)
            log(f"  落盘完成：{files} 个文件 / {total / 1e9:.2f} GB；"
                f"删除 {removed} 个文件。")

            log("读回逐文件 SHA-256 校验…")
            verify_applied(target, manifest, on_progress=on_verify, cancel=cancel)
            log("  全部通过。")
        except Exception:
            # 落盘/删除/校验任一失败或中断 → 回滚到更新前状态（备份仍在，
            # 用户可再次运行；幂等由版本校验把守）。
            try:
                rollback(target)
                log("  已回滚到更新前状态。")
            except Exception as rb_err:  # noqa: BLE001 —— 回滚失败如实上抛
                log(f"  [FAIL] 回滚失败：{rb_err}——请走全量安装包重装。")
            raise
    finally:
        zf.close()
        if reader is not None:
            reader.close()

    if not (target / "AUTOlive.exe").is_file():
        rollback(target)
        raise UpdateError("应用后未找到 AUTOlive.exe——已回滚；请反馈此问题")

    return {"ok": True, "from_version": current, "to_version": manifest["to_version"],
            "files": len(manifest["files"]), "deleted": len(manifest["deletions"]),
            "bytes": manifest["total_bytes"], "target": str(target),
            "backup_dir": str(backup_dir) if backup_dir else None}
