import os
import subprocess
from argparse import ArgumentParser

# 使用独立版 FFMPEG（更稳定，适合大规模数据处理）
# 优先使用 runtime312/ffmpeg/bin/
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
FFMPEG_BIN_DIR = os.path.join(PROJECT_ROOT, 'runtime312', 'ffmpeg', 'bin')

if os.path.exists(FFMPEG_BIN_DIR):
    # 将独立版 FFMPEG 添加到 PATH 最前面（优先级最高）
    os.environ["PATH"] = FFMPEG_BIN_DIR + os.pathsep + os.environ.get("PATH", "")
    print(f"[INFO] Using standalone FFMPEG: {FFMPEG_BIN_DIR}")
else:
    # 回退到 imageio-ffmpeg
    try:
        import imageio_ffmpeg
        os.environ["PATH"] = os.path.dirname(imageio_ffmpeg.get_ffmpeg_exe()) + os.pathsep + os.environ.get("PATH", "")
        print(f"[INFO] Using imageio-ffmpeg")
    except ImportError:
        print("[WARN] No FFMPEG found, using system default")


def _find_ffmpeg():
    """定位 ffmpeg: env AUTOLIVE_FFMPEG > runtime312 > imageio-ffmpeg > PATH"""
    env_path = os.environ.get("AUTOLIVE_FFMPEG")
    if env_path and os.path.exists(env_path):
        return env_path
    local = os.path.join(FFMPEG_BIN_DIR, "ffmpeg.exe")
    if os.path.exists(local):
        return local
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return "ffmpeg"


def _find_ffprobe():
    env_path = os.environ.get("AUTOLIVE_FFPROBE")
    if env_path and os.path.exists(env_path):
        return env_path
    local = os.path.join(FFMPEG_BIN_DIR, "ffprobe.exe")
    if os.path.exists(local):
        return local
    return "ffprobe"


def _probe_duration(video_path):
    """ffprobe 读时长 (秒); 失败返回 None"""
    try:
        out = subprocess.run(
            [_find_ffprobe(), "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(video_path)],
            capture_output=True, text=True, timeout=30)
        if out.returncode == 0 and out.stdout.strip():
            return float(out.stdout.strip())
    except Exception as e:
        print(f"[WARN] ffprobe 时长读取失败: {e}")
    return None


def split_video(input_file, duration=5, name=None, save_dir=None, copy_mode=False,
                max_workers=0):
    """按 duration 秒切分视频为 name#N.mp4 段, 返回段路径列表。

    AUTO-18: 原实现 moviepy 逐段串行重编码。改为 ffmpeg 并行逐段:
    - 默认重编码模式 (libx264 ultrafast): 帧精确切分, 段边界与音频 5s 段约定对齐;
    - 段间并行 (max_workers 路 ffmpeg 子进程) 摊薄单段进程启动开销;
    - copy_mode=True: -c copy 流复制 (无损、更快, 但段边界吸附关键帧, 非帧精确,
      仅供明确接受边界偏移的场景);
    - ffmpeg 不可用/失败: 回退 moviepy 旧行为。
    """
    import math

    total_duration = _probe_duration(input_file)
    if total_duration is None:
        return _split_video_moviepy(input_file, duration, name, save_dir)

    if max_workers <= 0:
        try:
            from data_preprocess.data_preprocess_for_train import hw_profile
        except ImportError:
            import hw_profile
        max_workers = max(1, min(4, hw_profile.resolve_profile()["io_workers"] // 2))

    ffmpeg = _find_ffmpeg()
    os.makedirs(save_dir, exist_ok=True)

    # 段边界与 moviepy 旧口径逐段一致: start=i*duration, end=min((i+1)*d, total)
    seg_specs = []
    start_time = 0.0
    count = 1
    while start_time < total_duration:
        end_time = min(start_time + duration, total_duration)
        seg_specs.append((count, start_time, end_time - start_time))
        start_time += duration
        count += 1

    segments = [None] * len(seg_specs)

    def _cut(spec):
        idx, start, seg_duration = spec
        output_file = os.path.join(save_dir, f"{name}#{idx}.mp4")
        if copy_mode:
            cmd = [ffmpeg, "-y", "-loglevel", "error",
                   "-ss", f"{start:.6f}", "-i", str(input_file),
                   "-t", f"{seg_duration:.6f}",
                   "-c", "copy", output_file]
        else:
            cmd = [ffmpeg, "-y", "-loglevel", "error",
                   "-ss", f"{start:.6f}", "-i", str(input_file),
                   "-t", f"{seg_duration:.6f}",
                   "-map", "0:v:0", "-map", "0:a?",
                   "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                   "-pix_fmt", "yuv420p",
                   "-c:a", "aac", output_file]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if result.returncode != 0:
                print(f"[WARN] ffmpeg 分段失败 (段 {idx}): {result.stderr.strip()[:300]}")
                return None
        except FileNotFoundError:
            return None
        return output_file

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = list(pool.map(_cut, seg_specs))

    if any(r is None for r in results):
        # 任一段失败 → 整体回退 moviepy 旧行为 (幂等: 段文件覆盖写)
        return _split_video_moviepy(input_file, duration, name, save_dir)

    segments = results
    return segments


def _split_video_moviepy(input_file, duration=5, name=None, save_dir=None):
    """moviepy 旧行为回退 (ffmpeg 不可用/失败时); 段数口径一致"""
    from moviepy import VideoFileClip

    video = VideoFileClip(input_file)
    total_duration = video.duration

    start_time = 0
    end_time = duration
    count = 1

    os.makedirs(save_dir, exist_ok=True)
    segments = []

    while start_time < total_duration:
        if end_time > total_duration:
            end_time = total_duration
        nnn = name+'#'+str(count)
        output_file = os.path.join(save_dir, nnn+'.mp4')
        sub_video = video.subclipped(start_time, end_time)
        sub_video.write_videofile(output_file)
        segments.append(output_file)

        start_time += duration
        end_time += duration
        count += 1

    video.close()
    return segments


def main(argv=None):
    """CLI 入口（编译保护双入口约定：编译态经 `from … import main; main()` 直调）。"""
    parser = ArgumentParser()
    parser.add_argument("--base_dir", required=True, help="Base directory path (contains video folder)")
    parser.add_argument("--duration", type=int, default=5, help="Split duration (seconds)")
    parser.add_argument("--image_shape", default=(256, 256), type=lambda x: tuple(map(int, x.split(','))),
                        help="Image shape")
    parser.add_argument("--split_copy", action="store_true",
                        help="流复制分段 (-c copy, 无损但关键帧吸附非帧精确; 默认重编码帧精确)")

    args = parser.parse_args(argv)

    root_dir = os.path.join(args.base_dir, 'video')
    save_dir = os.path.join(args.base_dir, f'split_{args.duration}s_video')
    os.makedirs(save_dir, exist_ok=True)

    videos = sorted(f for f in os.listdir(root_dir) if f.lower().endswith('.mp4'))
    print(f"Found {len(videos)} videos in {root_dir}")

    for v in videos:
        video_path = os.path.join(root_dir, v)
        split_video(video_path, args.duration, v.split('.')[0], save_dir,
                    copy_mode=args.split_copy)


if __name__ == "__main__":
    main()
