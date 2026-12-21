# -*- coding: utf-8 -*-
r"""AUTO-5 存量素材 gaze data 回填（部署侧一次性维护脚本，幂等）。

背景：素材发布链此前从未接预处理步骤 11（prepare_gaze_data.py），2026-11-04
起发布的素材全部缺 gaze_data/（眨眼/视线预计算数据）——训练链产物（2026-09-03）
除外。发布链已在同期批次接通步骤 11；本脚本为**存量**回填入口：

    python Scripts/backfill_gaze_data.py                # 当前启用角色整包回填
    python Scripts/backfill_gaze_data.py --dry_run     # 只统计缺 gaze_data 的段
    python Scripts/backfill_gaze_data.py --character_dir D:\AI\AUTOlive\models\tuber\wy

实现：定位 character_dir（utils.digital_human_models 单一来源）→ 用 RealFace
runtime 解释器跑 data_preprocess/data_preprocess_for_train/prepare_gaze_data.py
--asset_dir <character_dir>（对 facemark/ 下全部段重算，幂等覆盖）。纯 CPU
numpy，秒级/段。运行中的 RealFace 服务需重启或对该段 /segment/remove + add
触发 _load_segment 重载（_segment_cache 不主动失效）后才消费新数据。
"""
import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main():
    parser = argparse.ArgumentParser(description="存量素材 gaze_data 回填（幂等）")
    parser.add_argument("--character_dir", default=None,
                        help="角色包目录（默认=当前启用角色，config.json 解析）")
    parser.add_argument("--dry_run", action="store_true", default=False,
                        help="只列出缺 gaze_data 的段，不执行回填")
    opt = parser.parse_args()

    from frontend.config.paths import get_base_path
    from utils.digital_human_models import resolve_active_character_dir
    from utils.realface_realtime.runtime import resolve_interpreter

    base = str(get_base_path())
    if opt.character_dir:
        char_dir = opt.character_dir
    else:
        with open(os.path.join(base, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        char_dir = resolve_active_character_dir(cfg)
    facemark_dir = os.path.join(char_dir, "facemark")
    if not os.path.isdir(facemark_dir):
        print(f"[ERROR] facemark/ 不存在: {facemark_dir}")
        sys.exit(1)

    segments = sorted(f[:-4] for f in os.listdir(facemark_dir) if f.endswith(".npy"))
    missing = [s for s in segments
               if not os.path.isfile(os.path.join(char_dir, "gaze_data", s + ".npy"))]
    print(f"character_dir = {char_dir}")
    print(f"segments = {len(segments)}  缺 gaze_data = {len(missing)}")
    if missing:
        print("  " + ", ".join(missing))
    if opt.dry_run or not missing:
        return

    ed_root = os.path.join(base, "realface")
    script = os.path.join(ed_root, "data_preprocess", "data_preprocess_for_train",
                          "prepare_gaze_data.py")
    if not os.path.isfile(script):
        print(f"[ERROR] prepare_gaze_data.py 不存在: {script}"
              "（先同步仓库 realface/data_preprocess/ 到部署副本）")
        sys.exit(1)
    interpreter = resolve_interpreter({"realface_realtime": {}})
    if not interpreter:
        print("[ERROR] RealFace runtime 解释器未找到（runtime312）")
        sys.exit(1)

    env = os.environ.copy()
    env.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    print(f"回填: {interpreter} -u {script} --asset_dir {char_dir}")
    proc = subprocess.run([interpreter, "-u", script, "--asset_dir", char_dir],
                          cwd=ed_root, env=env)
    if proc.returncode != 0:
        print(f"[ERROR] prepare_gaze_data.py 返回码 {proc.returncode}")
        sys.exit(proc.returncode)
    print("[OK] 回填完成。运行中的 RealFace 服务需重启或对段 remove/add 重载"
          "（_segment_cache 不主动失效）。")


if __name__ == "__main__":
    main()
