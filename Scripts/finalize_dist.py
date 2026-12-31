# -*- coding: UTF-8 -*-
"""dist 收尾 v3：validate + manifest 分层哈希。

分层策略（2026-12-05 用户裁决驱动——39 万小帧图逐文件哈希冗余）：
- ≥10MB 或关键类型（.pt/.ckpt/.pth/.yaml/.json/.exe/.dll/.py）→ 逐文件 SHA-256（损坏定位价值高）
- 其余小文件（帧图 jpg 等）→ 只聚合计数与体积，不逐个哈希——完整性由
  分卷 zip 的 CRC32（每文件自动校验）+ 整包/逐卷 SHA-256 + 装机端 merge_volumes.ps1 承载
"""
import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "Scripts"))

from build_dist import VERSION, DIST_ROOT, validate  # noqa: E402

HASH_MIN_BYTES = 10 * 1024 * 1024  # ≥10MB 逐文件哈希
HASH_EXTS = {".pt", ".ckpt", ".pth", ".yaml", ".yml", ".json", ".exe", ".dll", ".pyd", ".py", ".zip"}

problems = validate()
if problems:
    print("[finalize][FAIL] validate 未通过：")
    for p in problems:
        print("  - " + p)
    sys.exit(1)


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(64 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


all_files = []
for root, _, fns in os.walk(DIST_ROOT):
    for fn in fns:
        all_files.append(Path(root) / fn)
print(f"[finalize] 文件总数: {len(all_files)}", flush=True)

need_hash = [p for p in all_files
             if p.stat().st_size >= HASH_MIN_BYTES or p.suffix.lower() in HASH_EXTS]
need_set = set(need_hash)  # O(1) 查找（列表 in 是 O(n)——39 万² 实测 2.5h 卡死元凶）
small_count = len(all_files) - len(need_hash)
small_bytes = sum(p.stat().st_size for p in all_files if p not in need_set)
print(f"[finalize] 分层：逐文件哈希 {len(need_hash)} 个（≥10MB 或关键类型）；"
      f"小文件 {small_count} 个（{small_bytes/1e9:.2f} GB）聚合校验（zip CRC32+卷 SHA-256 承载）", flush=True)

file_hashes = {}
total = sum(p.stat().st_size for p in all_files)
t0 = time.time()
done = [0]


def hash_one(p: Path):
    rel = p.relative_to(DIST_ROOT).as_posix()
    return rel, _sha256_file(p)


WORKERS = min(16, (os.cpu_count() or 4) * 2)
if need_hash:
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for rel, h in ex.map(hash_one, need_hash):
            file_hashes[rel] = h
            done[0] += 1
            if done[0] % 500 == 0:
                rate = done[0] / max(time.time() - t0, 1)
                print(f"[finalize] 哈希进度 {done[0]}/{len(need_hash)}（{rate:.0f} 文件/秒）", flush=True)

src_commit = ""
try:
    src_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(REPO),
                                capture_output=True, text=True).stdout.strip()
except Exception:
    pass
tuber_dir = DIST_ROOT / "models" / "tuber"
tuber_empty = not any(tuber_dir.iterdir()) if tuber_dir.is_dir() else True
manifest = {
    "version": VERSION,
    "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    "source_commit": src_commit,
    "layout": "models/ 统一根 + 首启 junction 重建（zip 无链接）",
    "junctions_first_run": [
        "realface/ckpts -> models/realface",
        "apps/gpt-sovits/GPT_SoVITS/pretrained_models -> models/gpt_sovits",
        "apps/gpt-sovits/tools/asr/models -> models/asr_train",
        "apps/rvc/assets/hubert -> models/rvc_assets/hubert",
        "apps/rvc/assets/rmvpe -> models/rvc_assets/rmvpe",
        "apps/rvc/assets/pretrained -> models/rvc_assets/pretrained",
        "apps/rvc/assets/pretrained_v2 -> models/rvc_assets/pretrained_v2",
        "apps/rvc/logs/mute -> models/rvc_assets/mute",
        "apps/aicovergen/rvc_models -> models/rvc_cover",
    ],
    "tuber_trimmed": tuber_empty,
    "total_files": len(all_files),
    "total_bytes": total,
    "hash_strategy": {
        "per_file": f">= {HASH_MIN_BYTES // 1024 // 1024}MB 或关键类型（.pt/.ckpt/.pth/.yaml/.json/.exe/.dll/.pyd/.py/.zip）",
        "small_files_agg": {"count": small_count, "bytes": small_bytes,
                            "note": "完整性由 zip CRC32 + 整包/逐卷 SHA-256 承载（装机端 merge_volumes.ps1 校验）"},
    },
    "file_sha256": file_hashes,
    "fallback": "runtime312\\python.exe webui.py",
}
out = DIST_ROOT / "BUILD_MANIFEST.json"
out.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"[finalize][OK] BUILD_MANIFEST.json 落盘（{len(all_files)} 文件 / {total / 1e9:.2f} GB / "
      f"逐文件哈希 {len(file_hashes)} / commit {src_commit[:8] or 'unknown'} / tuber_trimmed={tuber_empty}）", flush=True)
print(f"[finalize][OK] 总耗时 {(time.time() - t0) / 60:.1f} 分钟（{WORKERS} 线程）", flush=True)
