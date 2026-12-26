# -*- coding: utf-8 -*-
"""AUTO-5 方案 A②：遮挡整形——facemark 几何+外观合法性检验，可疑帧改写全 NaN。

发布链契约（AUTO-5，round-2 修订）：发布链 = 步骤10（crop_head_video 拆帧+人脸）
+ 遮挡整形（本脚本：几何 + 嘴区外观两路信号）+ 步骤11（prepare_gaze_data）。
运行期对 facemark 的消费契约不变：「任一 NaN → 该帧画外音直通」（render_loop.py），
把可疑帧改写为全 NaN 即可让**任何版本**的服务端都跳过生成器——不再把嘴画在
遮挡物上。

round-2（用户实播三残余症状：遮挡起点/终点各十几帧假嘴、部分遮挡变形）根因：
几何信号（帧间位移/中位数偏离）对「dlib 平滑错锁/部分遮挡」双盲——dlib 对
部分可见的脸照样回归出平滑、貌似合法的关键点（实测 S3FD conf 遮挡区仍
0.97-1.00，conf 判据无效，仅记录）。新增**同帧皮肤一致性**（对段自身分布
自适应阈值）：前额皮肤 vs 下颌/脸颊皮肤逐帧比 YCrCb 色度（同帧对比天然抗
光照；嘴部开合/口红不影响——对比对象是皮肤不是嘴唇）。实测：VID 素材遮挡
起点 126-137、终点 355-374 全部命中（中位数的 2-3 倍），6 个干净段 K=2.0 下
零 ≥2 帧误报游程；NaN 边沿警戒带（NaN 游程 ±GUARD_W 帧内用更严阈值 1.5×），
清洁素材全段无 NaN 帧 → 警戒带零触发面。判据算法单源：
realface/realtime_serve/occlusion.py。已知局限：遮挡物色度接近皮肤（肤色
衣物/胡须）时色度判据弱化——留环境变量调参与后续像素级方案。

用法（与 prepare_gaze_data.py 同模式）:
    # 发布链（materials.py 调用）：stage 目录含 facemark/ 与 count/
    python data_preprocess/data_preprocess_for_train/mark_occlusion.py <stage_dir>

    # 单角色资产目录 / 数据集根（扫描 facemark/）
    python mark_occlusion.py --asset_dir <dir> [--dry_run]

幂等：已 NaN 的帧保持 NaN；整形后掩码稳定（可疑帧已 NaN，重跑零改动）。
"""
import os
import sys
import time
import argparse

import numpy as np

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_SCRIPT_DIR))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from realtime_serve.occlusion import compute_face_validity_mask  # noqa: E402

# 皮肤一致性参数（256 crop 空间；VID20261221085639 白色摇壶瓶遮挡 + 6 个干净段校准）
_APPEAR_MIN_CONTRIB = 20   # 最低有效帧数（不足→跳过外观阶段，降级纯几何）
_FOREHEAD = (0.6, 1.05, 0.55)   # 前额框：眼中心 ±0.6×眼距，纵向 -1.05/-0.55
_JAW_SPAN = 0.55            # 下颌框半宽 = 0.55×眼距
_JAW_Y = (0.45, 1.15)       # 下颌框纵向：嘴中心 +0.45/+1.15×眼距
_CHEEK_SPAN = 0.15          # 脸颊框（dlib 轮廓点 3/13 邻域）半宽系数

# 可注入 I/O（测试桩；生产 = cv2）
try:
    import cv2 as _cv2

    def _imread(path):
        return _cv2.imread(path)

    def _imresize(img, wh):
        return _cv2.resize(img, wh).astype(np.uint8)

    def _cvtcolor(img, code):
        return _cv2.cvtColor(img, code)
except ImportError:  # 非预处理环境（无 cv2）→ 外观阶段自动降级
    def _imread(path):
        return None

    def _imresize(img, wh):
        return None

    def _cvtcolor(img, code):
        return None


def _numeric_key(name):
    stem = os.path.splitext(name)[0]
    try:
        return (0, int(stem))
    except ValueError:
        return (1, stem)


def _patch_chroma(img, box):
    """Patch 的 YCrCb Cr/Cb 均值（同帧色度对照用）。越界/过小 → None。"""
    x1, y1, x2, y2 = box
    x1, y1 = max(0, int(x1)), max(0, int(y1))
    x2, y2 = min(256, int(x2)), min(256, int(y2))
    if x2 - x1 < 6 or y2 - y1 < 6:
        return None
    p = _imresize(img[y1:y2, x1:x2], (16, 8))
    if p is None:
        return None
    ycc = _cvtcolor(p, 36)  # cv2.COLOR_BGR2YCrCb
    if ycc is None:
        return None
    ycc = np.asarray(ycc, np.float32)
    return ycc[..., 1:].reshape(-1, 2).mean(axis=0)


def appearance_scores(count_dir: str, facemark: np.ndarray,
                      trusted_idx: np.ndarray):
    """同帧皮肤一致性分数：下颌/脸颊色度 vs 前额色度（L1 色度距离）。

    返回 (N,) float32：NaN = 无法计算（帧不可读/几何无效/贡献不足）。
    同帧对比 → 光照变化天然抵消；嘴部开合/口红不影响（对比对象是皮肤）。
    """
    n = facemark.shape[0]
    scores = np.full(n, np.nan, np.float32)
    if trusted_idx.size < _APPEAR_MIN_CONTRIB:
        return scores
    files = sorted((f for f in os.listdir(count_dir) if f.endswith('.jpg')),
                   key=_numeric_key)
    if len(files) < n:
        files = files[:n]
    L = list(range(36, 42)); R = list(range(42, 48)); M = list(range(48, 68))
    JAW = list(range(2, 15))
    eye_mid = (facemark[:, L, :].mean(axis=1) + facemark[:, R, :].mean(axis=1)) / 2.0
    d_eye = np.linalg.norm(facemark[:, L, :].mean(axis=1)
                           - facemark[:, R, :].mean(axis=1), axis=1)
    mouth_c = facemark[:, M, :].mean(axis=1)

    def boxes(i):
        de = float(d_eye[i])
        emx, emy = float(eye_mid[i][0]), float(eye_mid[i][1])
        mcx, mcy = float(mouth_c[i][0]), float(mouth_c[i][1])
        forehead = (int(emx - de * _FOREHEAD[0]), int(emy - de * _FOREHEAD[1]),
                    int(emx + de * _FOREHEAD[0]), int(emy - de * _FOREHEAD[2]))
        jaw = (int(jaw_cx - de * _JAW_SPAN), int(mcy + de * _JAW_Y[0]),
               int(jaw_cx + de * _JAW_SPAN), int(mcy + de * _JAW_Y[1])) \
            if (jaw_cx := float(np.mean([facemark[i, j][0] for j in JAW]))) else None
        cheek_l = (int(facemark[i, 3][0] - de * _CHEEK_SPAN),
                   int(facemark[i, 3][1] - de * _CHEEK_SPAN),
                   int(facemark[i, 3][0] + de * _CHEEK_SPAN),
                   int(facemark[i, 3][1] + de * _CHEEK_SPAN))
        cheek_r = (int(facemark[i, 13][0] - de * _CHEEK_SPAN),
                   int(facemark[i, 13][1] - de * _CHEEK_SPAN),
                   int(facemark[i, 13][0] + de * _CHEEK_SPAN),
                   int(facemark[i, 13][1] + de * _CHEEK_SPAN))
        return forehead, jaw, cheek_l, cheek_r

    for i in range(n):
        if not np.isfinite(facemark[i]).all():
            continue
        img = _imread(os.path.join(count_dir, files[int(i)]))
        if img is None:
            continue
        forehead, jaw, cheek_l, cheek_r = boxes(i)
        f = _patch_chroma(img, forehead)
        parts = [p for p in (_patch_chroma(img, jaw),
                             _patch_chroma(img, cheek_l),
                             _patch_chroma(img, cheek_r)) if p is not None]
        if f is None or not parts:
            continue
        j = np.mean(parts, axis=0)
        scores[i] = float(np.abs(f - j).sum())
    return scores


def sanitize_segment(fm: np.ndarray, count_dir: str = None) -> tuple:
    """Return (masked_copy_or_None, stats)。count_dir 提供时启用外观阶段。"""
    if count_dir and os.path.isdir(count_dir):
        geo_mask, _ = compute_face_validity_mask(fm)
        trusted_idx = np.flatnonzero(geo_mask)
        t0 = time.time()
        scores = appearance_scores(count_dir, fm, trusted_idx)
        n_scored = int(np.isfinite(scores).sum())
        mask, stats = compute_face_validity_mask(fm, appearance_score=scores)
        stats['appearance_scored'] = n_scored
        stats['appearance_s'] = round(time.time() - t0, 1)
    else:
        mask, stats = compute_face_validity_mask(fm)
        stats['appearance_scored'] = 0
        stats['appearance_s'] = 0.0
    if bool(mask.all()):
        return None, stats
    out = fm.copy()
    out[~mask] = np.nan
    return out, stats


def process_asset(asset_dir: str, dry_run: bool = False) -> bool:
    facemark_dir = os.path.join(asset_dir, "facemark")
    if not os.path.isdir(facemark_dir):
        print(f"  [WARN] {facemark_dir} 不存在，跳过")
        return False

    seg_files = sorted(f for f in os.listdir(facemark_dir) if f.endswith(".npy"))
    if not seg_files:
        print(f"  [WARN] {facemark_dir} 下无 npy 文件")
        return False

    for seg_file in seg_files:
        seg_name = os.path.splitext(seg_file)[0]
        in_path = os.path.join(facemark_dir, seg_file)
        try:
            fm = np.load(in_path)
        except Exception as e:
            print(f"  [WARN] {seg_name}: facemark 读取失败（跳过）: {e}")
            continue
        count_dir = os.path.join(asset_dir, "count", seg_name)
        masked, stats = sanitize_segment(fm, count_dir=count_dir)
        action = "dry_run" if dry_run else ("REWRITE" if masked is not None else "clean")
        print(f"  [{seg_name}] frames={stats['frames']} "
              f"nan={stats['base_invalid']} "
              f"occl_masked={stats['suspect_masked']} "
              f"(geo+appear, appear_scored={stats['appearance_scored']}, "
              f"guard={stats['guard_masked']}, {stats['appearance_s']}s) "
              f"rehabilitated={stats['rehabilitated']} "
              f"med_shift={stats['median_shift_px']:.2f}px "
              f"thr={stats['threshold_px']:.1f}px "
              f"appear_thr={stats['appearance_thr']:.2f} -> {action}")
        if masked is not None and not dry_run:
            # 就地改写（float32；全 NaN 行与预处理「未检出人脸」写法一致）
            np.save(in_path, masked.astype(np.float32))
    return True


def find_assets(base: str):
    """base 本身是资产目录，或扫描其下含 facemark/ 的一级子目录。"""
    if os.path.isdir(os.path.join(base, "facemark")):
        return [base]
    assets = []
    for d in sorted(os.listdir(base)):
        p = os.path.join(base, d)
        if os.path.isdir(os.path.join(p, "facemark")):
            assets.append(p)
    return assets


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="AUTO-5: 遮挡整形（facemark 几何+嘴区外观可疑帧 → NaN）")
    parser.add_argument("input", nargs="?", default=None,
                        help="数据集目录（含 original_videos/ 与 facemark/，发布链 stage 布局）")
    parser.add_argument("--asset_dir", default=None,
                        help="单角色资产目录（直接含 facemark/，如 wy）")
    parser.add_argument("--base_dir", default=None,
                        help="数据集根目录（扫描含 facemark/ 的子目录）")
    parser.add_argument("--dry_run", action="store_true", default=False,
                        help="只打印修前后统计，不写盘（校准报告用）")
    opt = parser.parse_args(argv)

    target = opt.asset_dir or opt.base_dir or opt.input
    if not target or not os.path.isdir(target):
        print(f"[ERROR] 目录不存在: {target}")
        sys.exit(1)

    assets = find_assets(target)
    if not assets:
        print(f"[ERROR] 未找到含 facemark/ 的资产目录: {target}")
        sys.exit(1)

    print(f"遮挡整形: {target} | assets={len(assets)} | dry_run={opt.dry_run}")
    ok = all(process_asset(a, dry_run=opt.dry_run) for a in assets)
    if not ok:
        print("[WARN] 部分资产目录缺 facemark/（已跳过）")
    print("done.")
    sys.exit(0)


if __name__ == "__main__":
    main()
