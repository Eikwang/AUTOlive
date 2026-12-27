import os
import lmdb
import argparse
import multiprocessing
import glob as glob_module
from io import BytesIO
from tqdm import tqdm
from PIL import Image

# cv2 延迟导入（HDTFResizer.prepare / 探针内）：无 cv2 的守卫环境可导入本模块
# 走 mp4 回退估算口径；真实写出端仍需 cv2。


def format_for_lmdb(*args):
    key_parts = []
    for arg in args:
        if isinstance(arg, int):
            arg = str(arg).zfill(7)
        key_parts.append(arg)
    return '-'.join(key_parts).encode('utf-8')


# map_size 估算常量（口径与 prepare_feature_lmdb._estimate_map_size 对齐）
_MAP_SIZE_MIN = 128 * 1024 * 1024     # 下限 128MB
_MAP_SIZE_MARGIN = 1.5                # 主口径余量 50%
_MAP_SIZE_FALLBACK_MULTIPLIER = 4     # 回退口径: 源 mp4 总大小 × 4


def _encode_frame_bytes(img, img_format='jpeg'):
    """编码一帧为 bytes（视频已为 256×256，无需 resize）"""
    buf = BytesIO()
    img.save(buf, format=img_format)
    return buf.getvalue()


class HDTFResizer:
    """读取 HDTF 视频帧并编码为 JPEG bytes，用于写入 LMDB"""

    def __init__(self, video_dir, img_format='jpeg'):
        self.video_dir = video_dir
        self.img_format = img_format

    def prepare(self, filename):
        """读取单个视频的所有帧，返回 JPEG bytes 列表"""
        import cv2

        frames = []
        video_path = os.path.join(self.video_dir, filename + '.mp4')

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            print(f"[WARN] Cannot open: {video_path}")
            return {'img': []}

        while cap.isOpened():
            ret, frame = cap.read()
            if not ret:
                break
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            img_pil = Image.fromarray(frame)
            img_bytes = self._get_bytes(img_pil)
            frames.append(img_bytes)
        cap.release()

        return {'img': frames}

    def _get_bytes(self, img):
        """直接编码为 JPEG bytes（视频已为 256×256，无需 resize）"""
        return _encode_frame_bytes(img, self.img_format)

    def __call__(self, index_filename):
        index, filename = index_filename
        result = self.prepare(filename)
        return index, result, filename


def find_video_dir(base_dir):
    """自动查找 split_Xs_video 目录"""
    pattern = os.path.join(base_dir, 'split_*s_video')
    matches = sorted(glob_module.glob(pattern))
    if not matches:
        raise FileNotFoundError(
            f"未找到 split_Xs_video 目录，请先运行 split_HDTF_video.py。"
            f"\n  搜索路径: {base_dir}/split_*s_video"
        )
    return matches[0]


def _total_frames(video_paths):
    """按视频元数据统计总帧数（CAP_PROP_FRAME_COUNT，不解码像素）；不可用返回 None"""
    try:
        import cv2
    except ImportError:
        return None
    total = 0
    for path in video_paths:
        cap = cv2.VideoCapture(path)
        try:
            if not cap.isOpened():
                return None
            n = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        finally:
            cap.release()
        if not n or n <= 0 or n != n:  # 元数据缺失 / NaN
            return None
        total += int(n)
    return total or None


def _sample_avg_frame_bytes(video_dir, filenames, max_videos=3, max_frames=5):
    """抽样解码少量帧，实测平均 JPEG 帧大小（元数据口径的帧大小来源）；失败返回 None"""
    try:
        import cv2
    except ImportError:
        return None
    total, count = 0, 0
    for name in filenames[:max_videos]:
        cap = cv2.VideoCapture(os.path.join(video_dir, name + '.mp4'))
        try:
            if not cap.isOpened():
                continue
            for _ in range(max_frames):
                ret, frame = cap.read()
                if not ret:
                    break
                img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                total += len(_encode_frame_bytes(img))
                count += 1
        finally:
            cap.release()
    if count == 0:
        return None
    return total / count


def _estimate_map_size(video_dir, filenames, frame_counter=None, frame_sampler=None):
    """按真实输入体量动态估算 LMDB map_size（留 50% 余量，最小 128MB）。

    写出端数据 = 全部视频帧的 JPEG 编码 bytes。估算口径：
      1) 主口径：视频元数据总帧数（CAP_PROP_FRAME_COUNT，不解码像素）
         × 抽样实测平均 JPEG 帧大小（前 3 个视频各前 5 帧）× 1.5；
      2) 回退口径：元数据/抽样不可用时，源 mp4 文件总大小 × 4
         （256×256 JPEG q75 单帧体积可达 H.264 压缩码率的数倍，4× 覆盖常规素材）；
      3) 兜底下限 128MB。

    目的：避免 Windows 下 lmdb.open(map_size) 把 data.mdb 预分配到完整 map_size
    （此前固定 1024**4 曾预分配 ~1TB 撑爆磁盘），对齐同目录
    prepare_feature_lmdb._estimate_map_size 的先例。
    """
    if frame_counter is None:
        frame_counter = _total_frames
    if frame_sampler is None:
        frame_sampler = _sample_avg_frame_bytes

    mp4_paths = [os.path.join(video_dir, name + '.mp4') for name in filenames]
    mp4_bytes = sum(os.path.getsize(p) for p in mp4_paths if os.path.exists(p))

    total_frames = avg_frame = None
    try:
        total_frames = frame_counter(mp4_paths)
        avg_frame = frame_sampler(video_dir, filenames)
    except Exception as e:
        print(f"[WARN] map_size 主口径估算失败（{e}），回退 mp4 体量口径")

    if total_frames and avg_frame:
        return max(int(total_frames * avg_frame * _MAP_SIZE_MARGIN), _MAP_SIZE_MIN)
    return max(int(mp4_bytes * _MAP_SIZE_FALLBACK_MULTIPLIER), _MAP_SIZE_MIN)


def _map_full_guidance(map_size, out, map_size_scale):
    """MapFullError 转明确报错：不静默截断数据，给出扩容重跑路径"""
    return RuntimeError(
        f"LMDB 写满 (MapFullError)：估算 map_size={map_size / 1024 / 1024:.1f}MB"
        f"（map_size_scale={map_size_scale}）不足以容纳实际数据。"
        f"写入已中止，不会静默截断数据；未提交事务的写入已全部回滚，"
        f"输出目录 {out} 不含残缺数据。"
        f"扩容建议：加 --map_size_scale 2.0（或更大）重跑本命令（输出目录可直接复用）；"
        f"若反复写满，请核对 split_*s_video 下是否有异常超大/异常多帧的视频。"
    )


def _write_txn_content(txn, total, results):
    """把一个写入事务的全部键写进 txn（results 为 (idx, {'img': [...]}, filename) 迭代器）"""
    # 写入总长度
    txn.put(format_for_lmdb('length'), format_for_lmdb(total))
    for idx, result, filename in tqdm(results, total=total, desc="Building LMDB"):
        # 写入每个视频的帧数
        txn.put(format_for_lmdb(filename, 'length'), format_for_lmdb(len(result['img'])))
        # 写入每一帧
        for frame_idx, frame in enumerate(result['img']):
            txn.put(format_for_lmdb(filename, frame_idx), frame)


def _fill_lmdb_guarded(txn, total, results, map_size, out, map_size_scale):
    """put 阶段写满 → 转 _map_full_guidance（明确报错，不静默截断）"""
    try:
        _write_txn_content(txn, total, results)
    except lmdb.MapFullError as e:
        raise _map_full_guidance(map_size, out, map_size_scale) from e


def prepare_data(base_dir, out, n_worker=0, chunksize=10, map_size_scale=1.0):
    """
    将 HDTF split 视频打包为 LMDB 数据库

    用法: python prepare_lmdb.py --base_dir HDTF --out EDTalk_lmdb
    n_worker=0 (默认) 按硬件档位自动定档 (AUTO-18); 显式传入旧行为保留。
    """

    # 自动查找视频目录：HDTF/split_5s_video
    video_dir = find_video_dir(base_dir)

    if n_worker <= 0:
        try:
            from data_preprocess.data_preprocess_for_train import hw_profile
        except ImportError:
            import hw_profile
        n_worker = hw_profile.resolve_profile()['io_workers']

    # 扫描所有视频文件
    filenames = sorted([f.rsplit('.', 1)[0] for f in os.listdir(video_dir) if f.lower().endswith('.mp4')])
    total = len(filenames)

    print(f"Video dir : {video_dir}")
    print(f"Output    : {out}")
    print(f"Found {total} videos")

    # 根据真实输入体量动态估算 map_size, 避免 Windows 下 1TB 预分配问题
    map_size = int(_estimate_map_size(video_dir, filenames) * map_size_scale)
    print(f"LMDB map_size: {map_size / 1024 / 1024:.1f} MB (scale={map_size_scale})")

    os.makedirs(out, exist_ok=True)

    resizer = HDTFResizer(video_dir)

    try:
        with lmdb.open(out, map_size=map_size, readahead=False) as env:
            with env.begin(write=True) as txn:
                with multiprocessing.Pool(n_worker) as pool:
                    results = pool.imap_unordered(resizer, enumerate(filenames), chunksize=chunksize)
                    _fill_lmdb_guarded(txn, total, results, map_size, out, map_size_scale)
    except lmdb.MapFullError as e:
        # put 阶段已在 _fill_lmdb_guarded 内转义; 这里兜 commit 阶段（txn 退出提交）写满
        raise _map_full_guidance(map_size, out, map_size_scale) from e


def main(argv=None):
    """CLI 入口（编译保护双入口约定：编译态经 `from … import main; main()` 直调）。"""
    parser = argparse.ArgumentParser(formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument('--base_dir', type=str, required=True, help='数据集主目录（如 HDTF）')
    parser.add_argument('--out', type=str, default=None, help='LMDB 输出目录（默认 {base_dir}/lmdb）')
    parser.add_argument('--n_worker', type=int, default=0,
                        help='工作进程数 (0=按硬件档位自动, AUTO-18; 旧行为=8)')
    parser.add_argument('--chunksize', type=int, default=10, help='每个工作进程的分块大小')
    parser.add_argument('--map_size_scale', type=float, default=1.0,
                        help='map_size 估算放大系数（估算不足报 MapFullError 时加大，如 2.0）')
    args = parser.parse_args(argv)
    if args.out is None:
        args.out = os.path.join(args.base_dir, 'lmdb')

    prepare_data(**vars(args))


if __name__ == "__main__":
    main()
