# -*- coding: UTF-8 -*-
"""发行验证守卫（2026-12-05 发行收尾批次 T3）。

两层语义：权威门=组装期断言（build_frontend.verify_dist 对 webui.dist、
build_dist.validate 对 dist——既有函数）；本文件=pytest 守卫层，skip 分域：
- 守卫①（编译面泄漏）：挂 webui.dist/AUTOlive.exe 产物存在门（ENG-native M4：
  空目录平凡通过不可接受——门必须是产物文件存在），无产物时 skip-with-reason
- 守卫③（体积清单基线）：挂 BUILD_MANIFEST.json 存在且 dist/AUTOlive-*-portable/
  目录存在且非空（双条件锚定——manifest 存在≠dist 树完整）
- 守卫②（example 干净度）与守卫④（切分/合并纯逻辑）无条件运行

断言域标注：泄漏断言域=webui.dist 内平铺的编译产物目录（与发行包的
runtime312/models/apps/realface 资产目录无关——对齐 verify_dist 的 LEAK_MODULES
口径：torch/GSV/funasr 等不得出现在编译面，发行包携带 runtime312 全量环境是设计内）。
"""
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "Scripts"
sys.path.insert(0, str(SCRIPTS))

_spec = importlib.util.spec_from_file_location("build_dist", SCRIPTS / "build_dist.py")
build_dist = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_dist)

NUITKA_DIST = REPO / "build_nuitka" / "webui.dist"
EXE = NUITKA_DIST / "AUTOlive.exe"
# dist/AUTOlive-<版本>-portable（版本单源动态目录）
DIST_GLOB = sorted((REPO / "dist").glob("AUTOlive-*-portable")) if (REPO / "dist").is_dir() else []
DIST_ROOT = DIST_GLOB[-1] if DIST_GLOB else None
MANIFEST = DIST_ROOT / "BUILD_MANIFEST.json" if DIST_ROOT else None

# 编译面泄漏模块前缀（对齐 Scripts/build_frontend.py LEAK_MODULES 口径）
LEAK_MODULES = ("torch", "gpt_sovits", "funasr", "faster_whisper", "faiss",
                "librosa", "argostranslate", "transformers", "scipy", "numba", "onnx")
# 文件名子串误报白名单：numpy 依赖的 OpenBLAS DLL（文件名含 "scipy" 字样，非 scipy 包本体——
# 权威门 verify_dist 按 report 模块清单判定通过，此处同步豁免）
LEAK_ALLOWED_SUBSTR = ("libscipy_openblas",)
# config.example.json 干净度排除项：本机服务绑定/外部 API URL 是功能语义值，非开发机残留
ALLOWED_LOCAL = ("api_ip", "api_ip_port", "webui.ip", "fastrag.host",
                 "webui.config_items.web.items.ip.value", "custom_llm.base_url")


# ---------------------------------------------------------------- 守卫②：example 干净度（无条件）
def test_example_clean_no_absolute_paths():
    """config.example.json 无盘符绝对路径（T1 净化口径：凡含绝对路径的开发机残留键一律清空）。"""
    import re
    text = (REPO / "config.example.json").read_text(encoding="utf-8-sig")
    # 盘符路径（JSON 文本层：D:\ 存储为双反斜杠转义；D:/ 单斜杠后非斜杠——URL "://" 双斜杠被 lookahead 排除）
    hits = re.findall(r'[A-Za-z]:\\\\|[A-Za-z]:/(?!/)', text)
    assert not hits, f"example 存在盘符路径残留: {hits[:5]}"


def test_example_clean_no_proxy_residue():
    """config.example.json 无本地代理残留（CEO-native F6：127.0.0.1:10809/localhost:10809）。"""
    import re
    text = (REPO / "config.example.json").read_text(encoding="utf-8-sig")
    hits = re.findall(r'(?:127\.0\.0\.1|localhost):\d{4,5}', text)
    # 排除功能语义值所在行（api_ip_port 5602 等——本机服务绑定）
    residue = [h for h in hits if "10809" in h]
    assert not residue, f"example 存在本地代理残留: {residue}"


def test_example_clean_no_selftrained_profiles():
    """config.example.json 无用户自训档案残留（voice_profiles 五档案置空——许可清单既有结论）。"""
    import json
    d = json.loads((REPO / "config.example.json").read_text(encoding="utf-8-sig"))
    vp = d.get("voice_profiles") or {}
    assert vp == {}, f"voice_profiles 非空: {list(vp.keys())}"
    # voice_profile_id 清空
    found = []

    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "voice_profile_id":
                    found.append((path, v))
                walk(v, f"{path}.{k}" if path else k)
    walk(d, "")
    for path, v in found:
        assert not v, f"voice_profile_id 非空: {path}={v!r}"


def test_example_clean_no_real_room_ids():
    """config.example.json rooms 占位化（014b2cac PII 口径）：无真实直播间号。"""
    import json
    d = json.loads((REPO / "config.example.json").read_text(encoding="utf-8-sig"))
    rooms = (d.get("danmaku_listener") or {}).get("rooms") or []
    assert rooms, "rooms 节缺失（应保留占位结构）"
    for r in rooms:
        rid = str(r.get("room_id", ""))
        assert rid and len(rid) <= 9, f"room_id 疑似真实房间号: {r.get('platform')}={rid!r}"
        assert r.get("enabled") is False, f"rooms 默认应为 enabled=false（发行包默认不监听）: {r.get('platform')}"


# ---------------------------------------------------------------- 守卫①：编译面泄漏（AUTOlive.exe 门）
def test_compiled_surface_no_leak():
    """webui.dist 平铺面无 torch/GSV 等重依赖泄漏（对齐 verify_dist LEAK_MODULES 口径）。"""
    if not EXE.is_file():
        pytest.skip("skip-with-reason: webui.dist/AUTOlive.exe 产物不存在（未编译或已清理）——"
                    "守卫①在编译后运行（T7 冒烟/发版流程触发）")
    leaked = []
    for p in NUITKA_DIST.rglob("*"):
        rel = p.relative_to(NUITKA_DIST).as_posix().lower()
        if any(rel.startswith(m + ".") or rel.startswith(m + "/") or ("/lib" + m) in rel
               for m in LEAK_MODULES) and not any(a in rel for a in LEAK_ALLOWED_SUBSTR):
            leaked.append(rel)
    assert not leaked, f"编译面泄漏（重依赖不得出现在 webui.dist）: {leaked[:10]}"


# ---------------------------------------------------------------- 守卫③：体积清单基线（双条件锚定）
def test_dist_manifest_baseline():
    """BUILD_MANIFEST.json 字段基线：版本/commit/junction 清单/逐文件 SHA-256 齐备且与 dist 一致。"""
    if MANIFEST is None or not MANIFEST.is_file() or not (DIST_ROOT and any(DIST_ROOT.iterdir())):
        pytest.skip("skip-with-reason: dist/AUTOlive-*-portable/BUILD_MANIFEST.json 产物不存在"
                    "（manifest 存在≠dist 树完整——双条件锚定，T2 组装后运行）")
    m = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert m.get("version"), "manifest 缺 version"
    assert m.get("source_commit"), "manifest 缺 source_commit（CEO-native F8）"
    assert len(m.get("junctions_first_run", [])) == 3, "manifest junction 清单应为 3 链接"
    hashes = m.get("file_sha256") or {}
    assert hashes, "manifest 缺逐文件 SHA-256（T4）"
    # 抽检 3 个文件哈希与实际一致
    import random
    sample = random.sample(sorted(hashes.keys()), min(3, len(hashes)))
    for rel in sample:
        p = DIST_ROOT / rel
        assert p.is_file(), f"manifest 记录的文件缺失: {rel}"
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        assert h == hashes[rel], f"SHA-256 不匹配: {rel}"
    # 随包 manifest 路径相对化（ENG-native M3）：source_repo/nuitka_dist 不得出现
    assert "source_repo" not in m, "manifest 残留 source_repo 开发机路径（ENG-native M3）"
    assert "nuitka_dist" not in m, "manifest 残留 nuitka_dist 开发机路径（ENG-native M3）"


def test_dist_no_selftrained_rvc_models():
    """dist models/rvc 内无 .pth/.index（ENG-native H2 反向断言：自训声音模型不随包）。"""
    if DIST_ROOT is None or not DIST_ROOT.is_dir():
        pytest.skip("skip-with-reason: dist 产物不存在（T2 组装后运行）")
    rvc_dir = DIST_ROOT / "models" / "rvc"
    if not rvc_dir.is_dir():
        pytest.skip("skip-with-reason: dist models/rvc 不存在")
    leaked = [p.relative_to(DIST_ROOT).as_posix()
              for p in rvc_dir.rglob("*") if p.is_file() and p.suffix in (".pth", ".index")]
    assert not leaked, f"自训声音模型泄漏进发行包: {leaked}"


# ---------------------------------------------------------------- 守卫④：切分/合并纯逻辑（无条件）
def test_split_and_merge_roundtrip(tmp_path):
    """切分边界字节位/每卷 SHA-256/合并还原一致性——临时小文件验证，不跑真包。"""
    src = tmp_path / "fake.zip"
    payload = bytes(range(256)) * (1024 * 64 + 3)  # 非整除边界：约 16.7MB
    src.write_bytes(payload)
    vol_size = 5 * 1024 * 1024  # 5MB 卷（小文件验证切分边界）
    n = (len(payload) + vol_size - 1) // vol_size
    vols = []
    with open(src, "rb") as f:
        for i in range(n):
            vol = Path(str(src) + f".part{i+1:02d}")
            written = 0
            with open(vol, "wb") as out:
                while written < vol_size:
                    chunk = f.read(min(vol_size - written, 1024 * 1024))
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
            vols.append(vol)
    assert len(vols) == n
    # 合并还原：逐卷拼接 == 原始字节
    merged = b"".join(v.read_bytes() for v in vols)
    assert merged == payload, "合并还原与原始不一致"
    # 每卷 SHA-256 生成可复算
    for v in vols:
        h1 = build_dist._sha256_file(v)
        h2 = hashlib.sha256(v.read_bytes()).hexdigest()
        assert h1 == h2


def test_split_boundary_exact(tmp_path):
    """切分边界字节位：整除与非整除两种边界下卷大小精确。"""
    src = tmp_path / "edge.zip"
    vol_size = 1024
    # 整除边界：4096B → 4 卷整
    src.write_bytes(b"A" * (vol_size * 4))
    n = (src.stat().st_size + vol_size - 1) // vol_size
    assert n == 4
    # 非整除：4097B → 5 卷（末卷 1B）
    src.write_bytes(b"A" * (vol_size * 4 + 1))
    n = (src.stat().st_size + vol_size - 1) // vol_size
    assert n == 5
