# -*- coding: utf-8 -*-
"""AUTO-5 方案 A②：遮挡整形——facemark 几何合法性检验，伪合法帧改写全 NaN。

发布链契约（AUTO-5）：发布链 = 步骤10（crop_head_video 拆帧+人脸）+ 遮挡整形
（本脚本）+ 步骤11（prepare_gaze_data 视线/眨眼数据）。运行期对 facemark 的
消费契约不变：「任一 NaN → 该帧画外音直通」（render_loop.py），因此把伪合法
帧改写为全 NaN 即可让**任何版本**的服务端都跳过生成器——不再把嘴画在遮挡物上。

判定算法单源：realface/realtime_serve/occlusion.py（与运行期加载期掩码同一
实现，绝无第二份阈值逻辑）。NaN 帧、可疑帧（帧间位移超段级自适应阈值）、
遮挡区内的孤立可信帧 → 全 NaN；孤立于可信区之间的短可疑游程回捞（滞回，
防低头/侧脸/快速运动误杀——阈值取值与回捞门槛的校准依据见 AUTO-5 报告 §1.3）。

用法（与 prepare_gaze_data.py 同模式）:
    # 发布链（materials.py 调用）：stage 目录含 facemark/
    python data_preprocess/data_preprocess_for_train/mark_occlusion.py <stage_dir>

    # 单角色资产目录 / 数据集根（扫描 facemark/）
    python mark_occlusion.py --asset_dir <dir> [--dry_run]

幂等：已 NaN 的帧保持 NaN；整形后掩码稳定（可疑帧已 NaN，重跑零改动）。
"""
import os
import sys
import argparse

import numpy as np

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_SCRIPT_DIR))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from realtime_serve.occlusion import compute_face_validity_mask  # noqa: E402


def sanitize_segment(fm: np.ndarray) -> tuple:
    """Return (masked_copy_or_None, stats). None = 无需改写（幂等快路径）。"""
    mask, stats = compute_face_validity_mask(fm)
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
        masked, stats = sanitize_segment(fm)
        action = "dry_run" if dry_run else ("REWRITE" if masked is not None else "clean")
        print(f"  [{seg_name}] frames={stats['frames']} "
              f"nan={stats['base_invalid']} "
              f"occl_masked={stats['suspect_masked']} "
              f"rehabilitated={stats['rehabilitated']} "
              f"med_shift={stats['median_shift_px']:.2f}px "
              f"thr={stats['threshold_px']:.1f}px -> {action}")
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


def main():
    parser = argparse.ArgumentParser(description="AUTO-5: 遮挡整形（facemark 伪合法帧 → NaN）")
    parser.add_argument("input", nargs="?", default=None,
                        help="数据集目录（含 original_videos/ 与 facemark/，发布链 stage 布局）")
    parser.add_argument("--asset_dir", default=None,
                        help="单角色资产目录（直接含 facemark/，如 wy）")
    parser.add_argument("--base_dir", default=None,
                        help="数据集根目录（扫描含 facemark/ 的子目录）")
    parser.add_argument("--dry_run", action="store_true", default=False,
                        help="只打印修前后统计，不写盘（校准报告用）")
    opt = parser.parse_args()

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
