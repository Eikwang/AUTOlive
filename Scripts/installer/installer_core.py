# -*- coding: UTF-8 -*-
"""AUTOlive 装机端安装器核心库（发行线第二批 4b，2026-12-23）。

纯逻辑层（无 UI 依赖）——tkinter 向导（installer.py）与 CLI/守卫测试共用：

- 跨卷 seek reader：按 volumes.json 卷序把 N 个 8GB 分卷映射为单一可 seek
  字节流直喂 zipfile —— 全程不落合并中间档（装机端峰值 = 分卷 + 安装树，
  对比旧流程"合并 63G zip + 解压 55G"省一整份载荷）；
- 逐卷 SHA-256 校验：复用 merge_volumes.ps1 的语义（损坏/缺失/序错精确
  指明重下哪卷）；STORE zip 解包时 zipfile 内建逐文件 CRC32 二道校验；
- 顶层组件剥离（AUTOlive-<V>-portable/ → 所选安装根）、路径安全、
  磁盘余量预检、快捷方式（复用随包 init_shortcuts.ps1——4a 实证逻辑）；
- 卸载语义本批不做（无注册表安装器）：卸载 = 删除安装目录。
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath


class InstallError(Exception):
    """安装器用户态错误（消息直接面向装机用户展示）。"""


CHUNK = 4 * 1024 * 1024
MANIFEST_SUFFIX = ".volumes.json"
PAYLOAD_ROOT_RE = re.compile(r"AUTOlive-([0-9][A-Za-z0-9.\-]*)-portable")
DEFAULT_INSTALL_DIR = r"C:\AUTOlive"
SHORTCUT_SCRIPT = "init_shortcuts.ps1"


# ---------------------------------------------------------------- manifest --

def find_manifest(src_dir: Path) -> Path | None:
    """在分卷目录找唯一 *.volumes.json；多份/零份均为错误（避免装错卷组）。"""
    src_dir = Path(src_dir)
    if not src_dir.is_dir():
        raise InstallError(f"分卷目录不存在：{src_dir}")
    hits = sorted(p for p in src_dir.glob(f"*{MANIFEST_SUFFIX}") if p.is_file())
    if not hits:
        raise InstallError(
            f"目录内未找到分卷清单（*{MANIFEST_SUFFIX}）：{src_dir}\n"
            "请确认全部分卷与清单文件下载在同一目录。")
    if len(hits) > 1:
        names = "、".join(p.name for p in hits)
        raise InstallError(f"目录内发现多份分卷清单，无法判定卷组：{names}")
    return hits[0]


def missing_volumes(src_dir: Path, manifest: dict) -> list:
    """分卷齐全性检查（只查存在性，不读内容）——缺卷返回文件名清单
    （装机端据此精确提示重下哪卷，而不是把用户推回手动选择页）。"""
    if not manifest.get("volumes"):
        return []   # 单 zip 形态无分卷概念（zip 完整性由 zip_sha256 承载）
    return [p.name for p in volume_paths(src_dir, manifest) if not p.is_file()]


def load_manifest(manifest_path: Path) -> dict:
    """读取并结构校验 volumes manifest（字段缺失即拒绝，fail-closed）。"""
    try:
        data = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    except Exception as e:
        raise InstallError(f"分卷清单读取失败（{manifest_path.name}）：{e}") from e
    if not isinstance(data, dict):
        raise InstallError(
            f"分卷清单结构无效（应为 JSON 对象，实为 {type(data).__name__}；清单损坏，请重新下载）")
    for key in ("zip", "zip_bytes", "volumes"):
        if key not in data:
            raise InstallError(f"分卷清单缺少字段 {key}（清单不完整，请重新下载清单）")
    vols = data["volumes"]
    if not isinstance(vols, list) or not vols:
        raise InstallError("分卷清单 volumes 为空（清单损坏，请重新下载）")
    for i, v in enumerate(vols):
        for key in ("volume", "bytes", "sha256"):
            if key not in v:
                raise InstallError(f"分卷清单第 {i + 1} 卷缺少字段 {key}（清单损坏）")
    return data


def manifest_version(manifest: dict) -> str:
    """版本号：优先 manifest.version，缺失时从 zip 名解析。"""
    v = str(manifest.get("version") or "")
    if v:
        return v
    m = PAYLOAD_ROOT_RE.search(str(manifest.get("zip", "")))
    return m.group(1) if m else "未知"


def volume_paths(src_dir: Path, manifest: dict) -> list[Path]:
    """按清单卷序展开分卷路径（缺失卷保留占位，由 verify 阶段精确报缺）。"""
    return [Path(src_dir) / v["volume"] for v in manifest["volumes"]]


# ------------------------------------------------------------------ verify --

def _sha256_file(path: Path, on_progress=None, cancel: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    done = 0
    with open(path, "rb") as f:
        while True:
            if cancel is not None and cancel.is_set():
                raise InstallError("已取消")
            chunk = f.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
            if on_progress:
                on_progress(done)
    return h.hexdigest()


def verify_volumes(src_dir: Path, manifest: dict, on_volume=None,
                   cancel: threading.Event | None = None) -> list[str]:
    """逐卷 SHA-256 校验（merge_volumes.ps1 同语义）。返回损坏/缺失卷名列表。"""
    bad = []
    vols = manifest["volumes"]
    for i, v in enumerate(vols):
        if cancel is not None and cancel.is_set():
            raise InstallError("已取消")
        p = Path(src_dir) / v["volume"]
        if not p.is_file():
            bad.append(v["volume"])
            if on_volume:
                on_volume(i, len(vols), v["volume"], "缺失")
            continue
        actual = _sha256_file(p, cancel=cancel)
        if actual != v["sha256"]:
            bad.append(v["volume"])
            state = "损坏（SHA-256 不匹配）"
        else:
            state = "OK"
        if on_volume:
            on_volume(i, len(vols), v["volume"], state)
    return bad


# --------------------------------------------------------- 跨卷 seek reader --

class VolumeSpanReader(io.RawIOBase):
    """把按序切分的 N 个分卷映射为单一可 seek 只读字节流（zipfile 直喂）。

    与 merge_volumes.ps1 的"先合并 63G 再解压"等价，但零中间档：
    seek/read 按卷边界映射到对应分卷文件。只暴露 zipfile 需要的语义
    （read/seek/tell/seekable/readable），作为 BufferedReader 内核使用。
    """

    def __init__(self, paths: list[Path], sizes: list[int]):
        super().__init__()
        if len(paths) != len(sizes) or not paths:
            raise InstallError("分卷列表为空或路径/长度不一致")
        self._paths = [Path(p) for p in paths]
        self._sizes = list(sizes)
        self._offsets = []
        acc = 0
        for s in self._sizes:
            self._offsets.append(acc)
            acc += s
        self.size = acc
        self._pos = 0
        self._handles: dict[int, object] = {}

    def _handle(self, idx: int):
        h = self._handles.get(idx)
        if h is None:
            h = open(self._paths[idx], "rb")
            self._handles[idx] = h
        return h

    def close(self):
        for h in self._handles.values():
            try:
                h.close()
            except OSError:
                pass
        self._handles.clear()

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self._pos

    def _locate(self, pos: int) -> tuple[int, int]:
        """全局偏移 → (卷号, 卷内偏移)。线性扫 7-8 项，无性能问题。"""
        for i in range(len(self._offsets) - 1, -1, -1):
            if pos >= self._offsets[i]:
                return i, pos - self._offsets[i]
        raise InstallError("内部错误：分卷偏移定位失败")

    def readinto(self, b) -> int:
        want = len(b)
        got = 0
        while got < want and self._pos < self.size:
            idx, off = self._locate(self._pos)
            f = self._handle(idx)
            f.seek(off)
            n = min(want - got, self._sizes[idx] - off)
            chunk = f.read(n)
            if not chunk:
                raise InstallError(f"分卷读取提前结束：{self._paths[idx].name}（文件被截断或被占用）")
            memoryview(b)[got:got + len(chunk)] = chunk
            got += len(chunk)
            self._pos += len(chunk)
        return got

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            pos = offset
        elif whence == 1:
            pos = self._pos + offset
        elif whence == 2:
            pos = self.size + offset
        else:
            raise ValueError(f"无效 whence: {whence}")
        self._pos = max(0, min(pos, self.size))
        return self._pos


def open_payload(src_dir: Path, manifest: dict):
    """打开跨卷 zip。返回 (BufferedReader 包装的 ZipFile, reader, 顶层组件名)。"""
    paths = volume_paths(src_dir, manifest)
    sizes = [int(v["bytes"]) for v in manifest["volumes"]]
    reader = VolumeSpanReader(paths, sizes)
    buffered = io.BufferedReader(reader, 4 * 1024 * 1024)
    try:
        zf = zipfile.ZipFile(buffered, "r")
    except zipfile.BadZipFile as e:
        reader.close()
        raise InstallError(
            f"分卷合并读取失败：{e}\n最常见原因是分卷未下载完整或顺序被改变——"
            "请回到上一步重新校验各卷。") from e
    names = zf.namelist()
    if not names:
        zf.close()
        reader.close()
        raise InstallError("安装包内容为空（包损坏，请重新下载全部分卷）")
    top = names[0].replace("\\", "/").split("/")[0]
    if not PAYLOAD_ROOT_RE.fullmatch(top):
        zf.close()
        reader.close()
        raise InstallError(f"安装包结构与预期不符（顶层目录 {top}，期望 AUTOlive-x.y.z-portable）")
    for name in names:
        first = name.replace("\\", "/").split("/")[0]
        if first != top:
            zf.close()
            reader.close()
            raise InstallError(f"安装包含多个顶层目录（{first} / {top}），包损坏")
    return zf, reader, top


# ------------------------------------------------------------------- space --

def check_space(target_dir: Path, manifest: dict, margin: float = 1.10) -> tuple[bool, int, int]:
    """安装盘余量预检：需要 ≈ zip 字节数 × 1.10（STORE 解压体 ≈ zip 体）。"""
    need = int(manifest["zip_bytes"] * margin)
    target_abs = Path(os.path.abspath(str(target_dir)))
    probe = target_abs if target_abs.exists() else target_abs.anchor
    free = shutil.disk_usage(str(probe)).free
    return need <= free, need, free


# ----------------------------------------------------------------- extract --

def _safe_target(target: Path, rel: str) -> Path:
    """zip 内相对路径 → 安装根内绝对路径（拒绝对路径/盘符/.. 逃逸条目）。

    Windows 感知：任何形如盘符的段（`C:`、`C:..`）、绝对/UNC 前缀与 `..`/`.`
    段一律拒绝；最终以 realpath 归属安装根为准（目录条目同用本函数校验）。
    """
    parts = PurePosixPath(rel).parts
    if not parts or PurePosixPath(rel).is_absolute() or any(
            seg in ("..", ".") or (len(seg) >= 2 and seg[1] == ":")
            for seg in parts):
        raise InstallError(f"安装包含非法路径条目，已中止：{rel}")
    dest = Path(os.path.abspath(str(target / rel)))
    root = Path(os.path.realpath(str(target)))
    if not Path(os.path.realpath(dest)).is_relative_to(root):
        raise InstallError(f"安装包含非法路径条目，已中止：{rel}")
    return dest


def extract_payload(zf: zipfile.ZipFile, top: str, target: Path,
                    on_progress=None, cancel: threading.Event | None = None) -> tuple[int, int]:
    """解包 STORE zip 到安装根（剥离顶层组件）。返回 (文件数, 字节数)。

    逐文件 CRC32 由 zipfile 在读流时自动校验（BadZipFile/CRC 失败即中止）。
    覆盖语义：已存在文件直接覆盖（重装幂等）；用户态产物（config.json/
    log/data/cookie）不在发行包内（打包期清洁度门），结构性不可误伤。
    """
    target = Path(target)
    infos = zf.infolist()
    total_bytes = sum(i.file_size for i in infos)
    done_bytes = 0
    files = 0
    last_report = 0.0
    for info in infos:
        if cancel is not None and cancel.is_set():
            raise InstallError("已取消")
        name = info.filename.replace("\\", "/")
        rel = name[len(top) + 1:] if name.startswith(top + "/") else name
        if not rel or rel.endswith("/"):
            dest = target if not rel else _safe_target(target, rel)
            dest.mkdir(parents=True, exist_ok=True)
            continue
        dest = _safe_target(target, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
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
    return files, done_bytes


# --------------------------------------------------------------- shortcuts --

def create_shortcuts(target: Path) -> tuple[bool, str]:
    """随包 init_shortcuts.ps1（4a 实证逻辑：桌面/开始菜单/诊断模式，幂等）。

    安装器为管理员令牌（UAC manifest）——与 4a 手动"右键管理员运行"同权限面。
    """
    ps1 = Path(target) / SHORTCUT_SCRIPT
    if not ps1.is_file():
        return False, f"随包脚本缺失：{SHORTCUT_SCRIPT}（包不完整）"
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-File", str(ps1)]
    try:
        proc = subprocess.run(cmd, cwd=str(target), capture_output=True,
                              text=True, timeout=120,
                              creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as e:
        return False, f"快捷方式创建执行失败：{e}"
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        detail = " | ".join(tail) if tail else f"退出码 {proc.returncode}"
        return False, ("快捷方式创建失败：" + detail +
                       "。可稍后在安装目录手动运行 " + SHORTCUT_SCRIPT)
    return True, "快捷方式已创建（桌面 / 开始菜单 / 诊断模式）"


# --------------------------------------------------------------- orchestrate --

def install(src_dir: Path, target: Path, on_log=None, on_volume=None,
            on_extract=None, cancel: threading.Event | None = None,
            do_shortcuts: bool = True) -> dict:
    """全链安装：校验 → 空间预检 → 跨卷解包 → 快捷方式。返回结果字典。

    任何一步失败抛 InstallError（调用方展示 message；已解包文件保留，
    重跑安装器幂等覆盖）。
    """
    def log(msg: str):
        if on_log:
            on_log(msg)

    manifest_path = find_manifest(src_dir)
    manifest = load_manifest(manifest_path)
    version = manifest_version(manifest)
    log(f"发现安装包：AUTOlive {version}（{len(manifest['volumes'])} 卷，"
        f"{manifest['zip_bytes'] / 1e9:.2f} GB）")

    log("第 1/3 步：逐卷 SHA-256 校验…")
    bad = verify_volumes(src_dir, manifest, on_volume=on_volume, cancel=cancel)
    if bad:
        raise InstallError(
            "以下分卷损坏或缺失，请重新下载后重新运行安装器：\n"
            + "\n".join(f"  · {name}" for name in bad))
    log("逐卷校验全部通过。")

    target = Path(target)
    ok, need, free = check_space(target, manifest)
    if not ok:
        raise InstallError(
            f"目标盘空间不足：安装约需 {need / 1e9:.0f} GB，"
            f"目标盘当前可用 {free / 1e9:.0f} GB。请更换安装目录或清理磁盘。")

    log(f"第 2/3 步：解压到 {target} …")
    zf, reader, top = open_payload(src_dir, manifest)
    try:
        files, total = extract_payload(zf, top, target, on_progress=on_extract,
                                       cancel=cancel)
    finally:
        zf.close()
        reader.close()
    log(f"解压完成：{files} 个文件，{total / 1e9:.2f} GB。")

    if not (target / "AUTOlive.exe").is_file():
        raise InstallError("安装完成后未找到 AUTOlive.exe——安装包结构异常，请重试或反馈")

    shortcuts = ("已跳过", "")
    if do_shortcuts:
        log("第 3/3 步：创建快捷方式…")
        shortcuts = create_shortcuts(target)
        log(shortcuts[1])
        if not shortcuts[0]:
            log("（不影响本体的使用：可直接双击安装目录中的 AUTOlive.exe）")

    return {"ok": True, "version": version, "files": files, "bytes": total,
            "shortcuts_ok": shortcuts[0] if do_shortcuts else None,
            "target": str(target)}
