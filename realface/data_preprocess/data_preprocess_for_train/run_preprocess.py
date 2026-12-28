# -*- coding: utf-8 -*-
"""
EDTalk 数据集一键预处理脚本

按照 数据集处理流程.md 中的步骤，依次调用各子脚本完成全流程预处理：
  1.  crop_video_HDTF.py           - 面部裁剪            -> video/
  2.  split_HDTF_video.py          - 视频分割(5s)        -> split_5s_video/
  3.  split_HDTF_audio.py          - 音频分割(5s)        -> split_5s_audio/
  4.  prepare_lmdb.py              - 视频转 LMDB         -> lmdb/
  5.  get_mel.py                   - 梅尔谱图提取        -> mel/
  6.  extract_lmdk.py              - 关键点提取          -> landmark/
  7.  extract_bbox.py              - 边界框提取          -> bbox/
  8.  extract_lip_pose_features.py - 唇部姿态特征提取    -> lip_feature/, pose_feature/
  9.  prepare_feature_lmdb.py      - 特征转 LMDB         -> lmdb_features/
  10. crop_head_video.py           - 拆帧+面部裁剪       -> orifra/, count/, metadata/, facemark/
  11. correct_gaze.py              - 视线纠正数据        -> gaze/

说明:
  - 通过 subprocess 依次调用各脚本（而非 import），避免多进程 start_method 冲突
    和模块级副作用；每个脚本运行在独立 Python 进程中。
  - 各子脚本本身支持幂等（跳过已处理文件），可安全重复运行。
  - 某步失败默认停止后续步骤，可用 --no-stop_on_fail 调整。

调度 (AUTO-18, 2026-12-27):
  - 硬件探测定档（hw_profile）：CPU 核数/内存/GPU 显存 → low/mid/high 档，
    worker 数/批大小/步骤并发度自动适配，低端机不劣化，高端机吃满硬件。
    启动时打印一行 "检测到硬件档位 X, 采用 worker=N, GPU=是/否"。
  - CPU 步骤 fan-out：无依赖冲突的步骤（如 5/6/8、10）并发执行；
    GPU 步骤（1/7/8/10）同一时刻仅一个独占 GPU。
  - 历史：此前版本在 Windows 把 spawn Pool 步骤 (1/6/7) 并行度钳为 1——
    源自用户电脑 CPU 硬件损坏期的崩溃误判（2026-12 用户证实，换硬件后
    从未复现），已移除。防御性后路：环境变量
    AUTO_PREPROCESS_LEGACY_SERIAL=1 一键恢复旧串行行为（零常态成本）。

用法:
  # 完整流程
  python data_preprocess/data_preprocess_for_train/run_preprocess.py --base_dir HDTF

  # 只执行指定步骤
  python data_preprocess/data_preprocess_for_train/run_preprocess.py --base_dir HDTF --steps 1,2,3

  # 跳过指定步骤
  python data_preprocess/data_preprocess_for_train/run_preprocess.py --base_dir HDTF --skip_steps 6,7

  # 强制 CPU
  python data_preprocess/data_preprocess_for_train/run_preprocess.py --base_dir HDTF --device cpu
"""

import os
import sys
import time
import json
import argparse
import subprocess
import threading
import concurrent.futures

# 脚本所在目录: data_preprocess/data_preprocess_for_train/
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# 项目根目录
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))

# AUTO-18: 硬件探测定档模块（同目录；文件路径执行时 script dir 在 sys.path,
# 包模块导入时经由命名空间包也可达——两种入口都插 SCRIPT_DIR 兜底）
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
import hw_profile


# 步骤定义: (序号, 名称, 脚本文件名, 输出目录说明)
PIPELINE_STEPS = [
    (1,  "面部裁剪",            "crop_video_HDTF.py",                 "video/"),
    (2,  "视频分割(5s)",        "split_HDTF_video.py",                "split_5s_video/"),
    (3,  "音频分割(5s)",        "split_HDTF_audio.py",                "split_5s_audio/"),
    (4,  "视频转LMDB",          "prepare_lmdb.py",                    "lmdb/"),
    (5,  "梅尔谱图提取",        "get_mel.py",                         "mel/"),
    (6,  "关键点提取",          "extract_lmdk.py",                    "landmark/"),
    (7,  "边界框提取",          "extract_bbox.py",                    "bbox/"),
    (8,  "唇部姿态特征提取",    "extract_lip_pose_features.py",       "lip_feature/, pose_feature/"),
    (9,  "特征转LMDB",          "prepare_feature_lmdb.py",            "lmdb_features/"),
    (10, "拆帧+面部裁剪",       "crop_head_video.py",                 "orifra/, count/, metadata/, facemark/"),
    (11, "视线纠正数据",        "prepare_gaze_data.py",               "gaze_data/"),
]

TOTAL_STEPS = len(PIPELINE_STEPS)

# ---------------------------------------------------------------------------
# AUTO-18 编排调度: 步骤依赖 + GPU 独占
# ---------------------------------------------------------------------------
# 步骤依赖 (数据流): 值=前置步骤集合。3/10 只读 original_videos, 无前置。
STEP_DEPS = {
    1: set(), 2: {1}, 3: set(), 4: {2}, 5: {4}, 6: {4}, 7: {4}, 8: {4},
    9: {5, 7, 8}, 10: set(), 11: {10},
}
# GPU 步骤 (S3FD/Generator 推理): 同一时刻仅一个占 GPU (显存/WDDM 保守)
GPU_STEPS = {1, 7, 8, 10}
# Windows spawn Pool 步骤 (legacy 开关 AUTO_PREPROCESS_LEGACY_SERIAL=1 恢复
# 的旧钳制对象; 钳制源自硬件故障期误判, 见 hw_profile.py 模块 docstring)
SPAWN_POOL_STEPS = {1, 6, 7}


def resolve_script(filename):
    """解析脚本绝对路径，优先 SCRIPT_DIR，回退到项目根"""
    p = os.path.join(SCRIPT_DIR, filename)
    if os.path.exists(p):
        return p
    p2 = os.path.join(PROJECT_ROOT, filename)
    if os.path.exists(p2):
        return p2
    return p  # 返回默认路径，让后续报错更直观


# 子步骤模块包名（import 根=PROJECT_ROOT；run_preprocess 以 cwd=PROJECT_ROOT
# 拉起子步骤，编译态 -c 直调即从该包路径 import main）
_STEP_PACKAGE = "data_preprocess.data_preprocess_for_train"


def launch_step_cmd(script_path, script_file):
    """子步骤双入口（2026-12-25 训练驱动编译批）：编译发行包内子脚本源码已删
    （同名 .pyd 在位），按路径拉起必败——编译态改 `-c "from <包>.<模块> import
    main; main()"` 直调（各子脚本逻辑已收进 main(argv)，退出码经 sys.exit
    原样传递）；开发态源码在位，维持文件路径执行（行为不变）。
    返回 None=源码与 .pyd 均不在位（调用方报脚本不存在）。"""
    if os.path.exists(script_path):
        return [sys.executable, "-u", script_path]
    stem = os.path.splitext(script_file)[0]
    pyd = os.path.join(os.path.dirname(script_path), stem + ".cp312-win_amd64.pyd")
    if os.path.exists(pyd):
        return [sys.executable, "-u", "-c",
                f"from {_STEP_PACKAGE}.{stem} import main; main()"]
    return None


def run_step(step_idx, name, script_file, base_dir, step_specific_args, dry_run=False):
    """执行单个步骤：以子进程方式调用对应脚本"""
    script_path = resolve_script(script_file)
    cmd = launch_step_cmd(script_path, script_file)
    if cmd is None:
        print(f"[ERROR] 步骤 {step_idx} 脚本不存在: {script_path}")
        return False

    # crop_head_video.py 使用 positional input 而非 --base_dir
    if step_idx == 10:
        cmd.append(base_dir)
    else:
        cmd.extend(["--base_dir", base_dir])

    # 步骤特定参数
    cmd.extend(step_specific_args.get(step_idx, []))

    print("=" * 70, flush=True)
    print(f"[Step {step_idx}/{TOTAL_STEPS}] {name}", flush=True)
    print(f"  脚本: {script_file}", flush=True)
    print(f"  命令: {' '.join(cmd)}", flush=True)
    print("=" * 70, flush=True)

    if dry_run:
        print("  (dry-run, 跳过实际执行)")
        return True

    # 子进程环境：强制无缓冲 + UTF-8，确保 tqdm/print 实时刷新
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # OpenMP 重复运行时修复(cv2+torch) + WDDM 显存碎片化缓解
    # 即使子脚本自身也设置了，这里再兜底一层，覆盖未设置的脚本(extract_lmdk 等)
    env.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    env.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=PROJECT_ROOT, env=env)
        elapsed = time.time() - t0
        if proc.returncode != 0:
            print(f"[FAIL] 步骤 {step_idx} 失败 (返回码 {proc.returncode}, 用时 {elapsed:.1f}s)")
            return False
        print(f"[OK] 步骤 {step_idx} 完成 (用时 {elapsed:.1f}s)")
        return True
    except KeyboardInterrupt:
        print(f"\n[中断] 步骤 {step_idx} 被用户中断")
        raise
    except Exception as e:
        print(f"[ERROR] 步骤 {step_idx} 异常: {e}")
        return False


def _load_preprocess_config(config_path=None):
    """加载预处理 config (AUTO-18): CLI --config 显式路径, 或默认
    config/preprocess.json (存在才加载, 缺失=全默认)。返回 overrides dict
    (键与 hw_profile.resolve_profile 的 overrides 对齐, 值 None 忽略)。"""
    if config_path is None:
        config_path = os.path.join(PROJECT_ROOT, "config", "preprocess.json")
    if not os.path.isfile(config_path):
        return {}
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception as e:
        print(f"[WARN] 预处理 config 加载失败, 忽略 ({config_path}): {e}")
        return {}
    allowed = {"cpu_workers", "io_workers", "writer_threads", "gpu_workers",
               "gpu_batch", "detect_batch", "fanout"}
    overrides = {k: v for k, v in data.items() if k in allowed and v is not None}
    legacy = data.get("legacy_serial")
    if legacy:
        os.environ.setdefault(hw_profile.LEGACY_SERIAL_ENV, "1")
    return overrides


def _resolve_step_workers(profile, is_windows, n_videos=None):
    """步骤 → 并行度 (AUTO-18)。

    legacy 开关 (AUTO_PREPROCESS_LEGACY_SERIAL=1) 恢复旧钳制: Windows 下
    spawn Pool 步骤 (1/6/7) 并行度=1 (历史背景见 hw_profile.py 模块 docstring)。
    n_videos: 视频数——逐视频并行步骤 (1/7) 的并行度不超过视频数, 避免
    小数据集上多余的 spawn+CUDA 初始化开销 (单视频 Pool(3) 纯亏)。
    """
    legacy = hw_profile.is_legacy_serial()
    workers = {
        1: profile["gpu_workers"],
        2: 1, 3: 1,
        4: profile["io_workers"],
        5: 1, 9: 1, 11: 1,
        6: profile["cpu_workers"],
        7: profile["gpu_workers"],
        8: 1,
        10: profile["writer_threads"],
    }
    if n_videos:
        for idx in (1, 7):
            workers[idx] = min(workers[idx], n_videos)
    if legacy and is_windows:
        for idx in SPAWN_POOL_STEPS:
            workers[idx] = 1
    return workers


def _run_fanout(selected, step_args, base_dir, args, profile, dry_run):
    """AUTO-18 B1: 按依赖 fan-out——就绪的 CPU 步骤并发执行, GPU 步骤
    (GPU_STEPS) 经锁串行独占。失败语义与串行一致: stop_on_fail 时下游
    全部跳过; --no-stop_on_fail 时失败不阻断下游 (与旧行为对齐)。"""
    step_map = {idx: (name, script, output) for idx, name, script, output in PIPELINE_STEPS}
    results = {}
    results_lock = threading.Lock()
    gpu_lock = threading.Lock()

    def deps_done(idx):
        return all(results.get(d) in ("ok", "fail", "skipped")
                   for d in STEP_DEPS[idx] if d in selected)

    def downstream_of_fail(idx):
        return args.stop_on_fail and any(
            results.get(d) == "fail" for d in STEP_DEPS[idx] if d in selected)

    def run_one(idx):
        name, script, output = step_map[idx]
        print(f"[START] 步骤 {idx}. {name}")
        ok = False
        for attempt in range(args.max_retries + 1):
            if attempt > 0:
                wait_s = min(3 * attempt, 15)
                print(f"\n[RETRY] 步骤 {idx} 第 {attempt}/{args.max_retries} 次重试 "
                      f"(等待 {wait_s}s 后开始, 断点续跑会从上次进度继续)...")
                time.sleep(wait_s)
            if idx in GPU_STEPS:
                with gpu_lock:
                    ok = run_step(idx, name, script, base_dir, step_args, dry_run=dry_run)
            else:
                ok = run_step(idx, name, script, base_dir, step_args, dry_run=dry_run)
            if ok or dry_run:
                break
        return "ok" if ok else "fail"

    pending = set(selected)
    max_workers = max(1, profile["fanout"])
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {}
        while pending or futures:
            progressed = False
            for idx in sorted(list(pending)):
                if downstream_of_fail(idx):
                    results[idx] = "skipped"
                    print(f"[SKIP] 步骤 {idx}. {step_map[idx][0]} (前置步骤失败)")
                    pending.discard(idx)
                    progressed = True
                    continue
                if not deps_done(idx):
                    continue
                pending.discard(idx)
                futures[pool.submit(run_one, idx)] = idx
                progressed = True
            if futures:
                done, _ = concurrent.futures.wait(
                    futures, return_when=concurrent.futures.FIRST_COMPLETED)
                for fut in done:
                    idx = futures.pop(fut)
                    results[idx] = fut.result()
            elif not progressed and pending:
                # 理论不可达 (deps_done/downstream 全覆盖); 防御性跳出防死循环
                for idx in pending:
                    results[idx] = "skipped"
                break
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="EDTalk 数据集一键预处理脚本",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--base_dir", required=True,
                        help="数据集主目录(需包含 original_videos/ 子目录)")
    parser.add_argument("--duration", type=int, default=5,
                        help="音视频分割时长(秒)")
    parser.add_argument("--device", type=str, default="cuda", choices=["cuda", "cpu"],
                        help="人脸检测/GPU 推理设备")
    parser.add_argument("--gpu_id", type=int, default=0,
                        help="GPU ID(用于唇部姿态特征提取)")
    parser.add_argument("--num_workers", type=int, default=None,
                        help="全局工作进程数 (旧行为参数, 保留; None=按硬件档位"
                             "自动定档, 显式传入时覆盖档位默认值)")
    parser.add_argument("--hw_profile", type=str, default="auto",
                        choices=["auto", "low", "mid", "high"],
                        help="硬件档位: auto=按 CPU/内存/GPU 探测定档 (AUTO-18)")
    parser.add_argument("--workers_cpu", type=int, default=None,
                        help="CPU 计算步骤 (6 关键点 dlib) 进程数覆盖; 默认按档位")
    parser.add_argument("--workers_io", type=int, default=None,
                        help="IO 步骤 (4 LMDB 打包) 进程数覆盖; 默认按档位")
    parser.add_argument("--workers_gpu", type=int, default=None,
                        help="GPU 检测步骤 (1/7) 进程数覆盖; 默认按档位")
    parser.add_argument("--fanout", type=int, default=None,
                        help="无依赖冲突步骤的并发度覆盖 (1=退回全串行); 默认按档位")
    parser.add_argument("--config", type=str, default=None,
                        help="预处理配置 JSON 路径 (默认 config/preprocess.json,"
                             " 存在则加载; CLI 显式参数优先于 config)")
    parser.add_argument("--steps", type=str, default=None,
                        help="只执行指定步骤,逗号分隔(如 1,2,3)。默认全部")
    parser.add_argument("--skip_steps", type=str, default=None,
                        help="跳过指定步骤,逗号分隔(如 6,7)。优先级高于 --steps")
    parser.add_argument("--image_shape", type=str, default="256,256",
                        help="crop_video_HDTF 输出图像尺寸 W,H")
    parser.add_argument("--output_size", type=int, default=256,
                        help="crop_head_video 输出图像边长")
    parser.add_argument("--output_format", type=str, default="jpg", choices=["jpg", "png"],
                        help="crop_head_video 输出图像格式")
    parser.add_argument("--longest_edge", type=int, default=1920,
                        help="crop_head_video 拆帧最长边")
    parser.add_argument("--no_landmark", action="store_true",
                        help="crop_head_video 禁用关键点检测")
    parser.add_argument("--no_stop_on_fail", dest="stop_on_fail", action="store_false",
                        help="某步失败时继续执行后续步骤(默认失败即停止)")
    parser.set_defaults(stop_on_fail=True)
    parser.add_argument("--dry_run", action="store_true",
                        help="只打印命令不实际执行")
    # Windows WDDM 安全参数：防止人脸检测长时间运行后 CUDA 死锁
    parser.add_argument("--safe_mode", dest="safe_mode", action="store_true",
                        help="Windows 安全模式 (等效于 --num_workers 1 + --detect_interval 3 + --no_landmark)")
    parser.add_argument("--detect_interval", type=int, default=1,
                        help="S3FD 人脸检测间隔 (帧): 1=每帧检测(最准最慢), 3=每3帧一次(快很多)")
    parser.add_argument("--detect_timeout_s", type=float, default=15.0,
                        help="单帧人脸检测超时阈值 (秒): Windows WDDM 下 S3FD 偶发死锁时跳帧")
    parser.add_argument("--max_retries", type=int, default=5,
                        help="单步失败自动重试次数。配合步骤1的断点续跑，C级崩溃后可从断点继续")
    args = parser.parse_args(argv)

    # AUTO-18 (2026-12-27): 硬件故障期误判钳制已移除。此前版本在 Windows 把
    # spawn Pool 步骤 (1/6/7) 并行度强制为 1——崩溃源自用户电脑 CPU 硬件损坏
    # (2026-12 用户证实, 换硬件后从未复现), 与 spawn/torch 无关。防御性后路:
    # 环境变量 AUTO_PREPROCESS_LEGACY_SERIAL=1 一键恢复旧串行行为。
    IS_WINDOWS = sys.platform.startswith("win")
    legacy_serial = hw_profile.is_legacy_serial()
    if legacy_serial:
        print(f"[LEGACY] 已启用旧串行行为 ({hw_profile.LEGACY_SERIAL_ENV}=1): "
              "Windows spawn Pool 步骤 (1/6/7) 并行度=1, 关闭步骤 fan-out")
    # safe_mode: 显式用户出口, 任何平台都强制串行 (保留不变)
    if args.safe_mode:
        args.num_workers = 1
        if args.detect_interval < 3:
            args.detect_interval = 3
        args.no_landmark = True
        print("[SAFE_MODE] 已启用: num_workers=1(全流程无 spawn Pool), detect_interval=3, no_landmark")

    base_dir = os.path.abspath(args.base_dir)

    # 校验输入目录
    original_videos = os.path.join(base_dir, "original_videos")
    if not os.path.isdir(original_videos):
        print(f"[ERROR] 未找到 original_videos 目录: {original_videos}")
        print("        请将视频放入 <base_dir>/original_videos/ 后重试")
        sys.exit(1)

    # AUTO-18: config 加载 (CLI 显式参数优先于 config) + 硬件探测定档 (一次)
    config_overrides = _load_preprocess_config(args.config)
    cli_overrides = {}
    if args.workers_cpu is not None:
        cli_overrides["cpu_workers"] = args.workers_cpu
    if args.workers_io is not None:
        cli_overrides["io_workers"] = args.workers_io
    if args.workers_gpu is not None:
        cli_overrides["gpu_workers"] = args.workers_gpu
    if args.fanout is not None:
        cli_overrides["fanout"] = args.fanout
    # 旧参数 --num_workers 显式传入: 覆盖 CPU/IO worker (旧行为路径保留)
    if args.num_workers is not None:
        cli_overrides.setdefault("cpu_workers", args.num_workers)
        cli_overrides.setdefault("io_workers", args.num_workers)

    profile = hw_profile.resolve_profile(
        tier=args.hw_profile,
        overrides={**config_overrides, **cli_overrides} or None,
    )
    print("[PROFILE] " + hw_profile.describe(profile))
    if not profile["gpu"] and args.device == "cuda":
        print("[PROFILE] 未探测到 GPU: 检测/推理步骤将自动回退 CPU")

    step_workers = _resolve_step_workers(
        profile, is_windows=IS_WINDOWS,
        n_videos=sum(1 for f in os.listdir(original_videos)
                     if f.lower().endswith(('.mp4', '.avi', '.mov', '.mkv'))))

    # 解析步骤选择
    if args.steps:
        try:
            selected = {int(s) for s in args.steps.split(",") if s.strip()}
        except ValueError:
            print("[ERROR] --steps 参数格式错误,应为逗号分隔的数字(如 1,2,3)")
            sys.exit(1)
    else:
        selected = {s[0] for s in PIPELINE_STEPS}
    if args.skip_steps:
        try:
            skipped = {int(s) for s in args.skip_steps.split(",") if s.strip()}
        except ValueError:
            print("[ERROR] --skip_steps 参数格式错误,应为逗号分隔的数字(如 6,7)")
            sys.exit(1)
        selected -= skipped

    # 各步骤的特定参数 (worker 数来自硬件档位解析; legacy/safe_mode 见
    # _resolve_step_workers)
    step_args = {
        1: [
            "--image_shape", args.image_shape,
            "--detect_interval", str(args.detect_interval),
            "--detect_timeout_s", str(args.detect_timeout_s),
            "--num_processes", str(step_workers[1]),
        ],
        2: ["--duration", str(args.duration)],
        3: ["--duration", str(args.duration)],
        4: ["--n_worker", str(step_workers[4])],
        # extract_lmdk.py: --num_processes -> mp.Pool (dlib 纯 CPU 多进程)
        6: ["--num_processes", str(step_workers[6])],
        # extract_bbox.py: --num_workers -> mp.Pool (S3FD GPU, 无 GPU 自动回退 CPU)
        7: ["--num_workers", str(step_workers[7])],
        8: ["--gpu_id", str(args.gpu_id),
            "--batch_size", str(profile["gpu_batch"])],
        10: [
            "--device", args.device,
            "--num_workers", str(step_workers[10]),
            "--output_size", str(args.output_size),
            "--output_format", args.output_format,
            "--longest_edge", str(args.longest_edge),
            "--detect_interval", str(args.detect_interval),
        ],
        # prepare_gaze_data.py: 从步骤 10 产出的 facemark/ 推导，无额外参数
        11: [],
    }
    if args.no_landmark:
        step_args[10].append("--no-landmark")
    if args.device == "cpu":
        step_args[1].append("--cpu")

    # 总览
    print("#" * 70)
    print("# EDTalk 数据集一键预处理")
    print("#" * 70)
    print(f"  base_dir   : {base_dir}")
    print(f"  duration   : {args.duration}s")
    print(f"  device     : {args.device}")
    print(f"  workers    : {'auto(档位默认, --num_workers 可覆盖)' if args.num_workers is None else args.num_workers}")
    print(f"  fanout     : {profile['fanout']}")
    print(f"  dry_run    : {args.dry_run}")
    print()
    print("  执行计划:")
    for idx, name, script, output in PIPELINE_STEPS:
        mark = "v" if idx in selected else "x"
        print(f"    [{mark}] {idx:2d}. {name:<20s} -> {output}")
    print()

    t_start = time.time()
    results = {}

    use_sequential = (
        legacy_serial or args.safe_mode or profile["fanout"] <= 1
    )
    if use_sequential:
        # 串行路径 (旧行为): legacy 开关 / --safe_mode / fanout<=1
        for idx, name, script, output in PIPELINE_STEPS:
            if idx not in selected:
                print(f"[SKIP] 步骤 {idx}. {name}")
                results[idx] = "skipped"
                continue

            # 自动重试: Windows 下 C 级崩溃(access violation)会静默杀掉子进程,
            # 步骤 1 有断点续跑, 重试从断点继续而不是从头再来
            ok = False
            for attempt in range(args.max_retries + 1):
                if attempt > 0:
                    wait_s = min(3 * attempt, 15)
                    print(f"\n[RETRY] 步骤 {idx} 第 {attempt}/{args.max_retries} 次重试 "
                          f"(等待 {wait_s}s 后开始, 断点续跑会从上次进度继续)...")
                    time.sleep(wait_s)
                ok = run_step(idx, name, script, base_dir, step_args, dry_run=args.dry_run)
                if ok or args.dry_run:
                    break
            results[idx] = "ok" if ok else "fail"

            if not ok and args.stop_on_fail:
                print(f"\n[STOP] 步骤 {idx} 重试 {args.max_retries} 次后仍失败,停止后续步骤")
                break
    else:
        # AUTO-18 fan-out 路径: 就绪 CPU 步骤并发, GPU 步骤串行独占
        print(f"[FANOUT] 步骤并发度={profile['fanout']} "
              f"(GPU 步骤 {sorted(GPU_STEPS & selected)} 串行独占 GPU)")
        results = _run_fanout(selected, step_args, base_dir, args, profile,
                              dry_run=args.dry_run)

    # 总结
    elapsed = time.time() - t_start
    print()
    print("#" * 70)
    print(f"# 流程结束 (总用时 {elapsed:.1f}s)")
    print("#" * 70)
    for idx, name, _, output in PIPELINE_STEPS:
        status = results.get(idx, "n/a")
        symbol = {"ok": "OK", "fail": "FAIL", "skipped": "SKIP"}.get(status, status)
        print(f"  [{symbol:>4s}] {idx:2d}. {name:<20s} -> {output}")

    # 全部成功时输出最终目录结构
    if all(v in ("ok", "skipped") for v in results.values()) and not args.dry_run:
        print()
        print("数据集预处理完成! 目录结构:")
        print(f"  {base_dir}/")
        print("    original_videos/   原始视频(输入)")
        print("    video/             面部裁剪视频")
        print("    split_5s_video/    5秒视频片段")
        print("    split_5s_audio/    5秒音频片段")
        print("    lmdb/              视频帧 LMDB")
        print("    mel/               梅尔谱图")
        print("    landmark/          面部关键点")
        print("    bbox/              人脸边界框")
        print("    lip_feature/       唇部特征")
        print("    pose_feature/      姿态特征")
        print("    lmdb_features/     特征 LMDB")
        print("    orifra/            原始拆帧")
        print("    count/             面部裁剪帧")
        print("    metadata/          裁切元数据")
        print("    facemark/          面部关键点")
        print("    gaze_data/         视线纠正数据(眨眼标签/眼轨迹)")

    sys.exit(0 if all(v in ("ok", "skipped") for v in results.values()) else 1)


if __name__ == "__main__":
    main()
