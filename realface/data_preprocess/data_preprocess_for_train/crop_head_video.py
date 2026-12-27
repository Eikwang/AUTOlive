import os
import sys
import argparse
import warnings
import cv2
import numpy as np
from tqdm import tqdm
import threading
import queue
import dlib
import subprocess
warnings.filterwarnings("ignore")

# 使用独立版 FFMPEG（更稳定，适合大规模数据处理）
# 优先使用 runtime312/ffmpeg/bin/ffmpeg.exe
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_SCRIPT_DIR))
_FFMPEG_PATH = os.path.join(_PROJECT_ROOT, 'runtime312', 'ffmpeg', 'bin', 'ffmpeg.exe')
_FFPROBE_PATH = os.path.join(_PROJECT_ROOT, 'runtime312', 'ffmpeg', 'bin', 'ffprobe.exe')

if not os.path.exists(_FFMPEG_PATH):
    # 回退链: repo 根 runtime312 (AUTO-18 修复: 原实现只找 realface/runtime312,
    # 部署布局 runtime312 在仓库根, 找不到即静默拆 0 帧) → imageio-ffmpeg → PATH
    _ROOT_FFMPEG = os.path.join(os.path.dirname(_PROJECT_ROOT), 'runtime312', 'ffmpeg', 'bin', 'ffmpeg.exe')
    _ROOT_FFPROBE = os.path.join(os.path.dirname(_PROJECT_ROOT), 'runtime312', 'ffmpeg', 'bin', 'ffprobe.exe')
    if os.path.exists(_ROOT_FFMPEG):
        _FFMPEG_PATH, _FFPROBE_PATH = _ROOT_FFMPEG, _ROOT_FFPROBE
    else:
        try:
            import imageio_ffmpeg
            _FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
            _FFPROBE_PATH = os.path.join(os.path.dirname(_FFMPEG_PATH), 'ffprobe.exe')
        except ImportError:
            _FFMPEG_PATH = 'ffmpeg'
            _FFPROBE_PATH = 'ffprobe'

print(f"[INFO] Using FFMPEG: {_FFMPEG_PATH}")


# 当前脚本位于 data_preprocess/data_preprocess_for_train/，向上两级到项目根目录
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _sort_frame_files(files):
    def _key(f):
        stem = os.path.splitext(os.path.basename(f))[0]
        try:
            return (0, int(stem))
        except ValueError:
            return (1, stem)
    return sorted(files, key=_key)


# ============================================================
# S3FD 人脸检测器 (PyTorch, GPU 加速)
# 输出格式: (x1, y1, w, h, conf) 或 None
# ============================================================

def _get_face_detector(device='cuda', s3fd_conf_th=0.5):
    """加载人脸检测器 (AUTO-18: 批量前向优先, 逐帧 S3FD 回退)"""
    try:
        import torch
        sys.path.insert(0, _PROJECT_ROOT)
        from ckpts.s3fd import S3FD
    except Exception as e:
        raise RuntimeError(f'Failed to import S3FD: {e}. '
                           f'Make sure ckpts/s3fd/sfd_face.pth exists.')

    # 自动选择设备
    if device == 'cuda' and not torch.cuda.is_available():
        device = 'cpu'

    try:
        from data_preprocess.data_preprocess_for_train.s3fd_batch import BatchedS3FD
        detector = BatchedS3FD(device=device)
        print(f'[INFO] S3FD 批量检测器就绪 (device={device})')
    except Exception as e:
        print(f'[WARN] 批量检测器初始化失败, 回退逐帧 S3FD: {e}')
        detector = S3FD(device=device)
    return ('s3fd', detector, device, float(s3fd_conf_th))


def detect_face(detector_info, frame, min_face_size=30, max_detect_size=640):
    """检测单帧中的人脸，返回最大置信度的一个

    Args:
        detector_info: 检测器元组
        frame: BGR 图像
        min_face_size: 最小人脸尺寸（像素）
        max_detect_size: 检测时图像最大短边（超过则缩小，加速 10x+）
    """
    det_type = detector_info[0]

    if det_type == 's3fd':
        _, detector, _, conf_th = detector_info

        # 缩小图像加速检测（4K → 640 短边，速度提升 10-20 倍）
        h, w = frame.shape[:2]
        scale = 1.0
        if max_detect_size > 0 and min(h, w) > max_detect_size:
            scale = max_detect_size / min(h, w)
            small_frame = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
        else:
            small_frame = frame

        bboxes = detector.detect_faces(small_frame, conf_th=conf_th)
        if len(bboxes) == 0:
            return None

        # 选面积最大的
        areas = (bboxes[:, 2] - bboxes[:, 0]) * (bboxes[:, 3] - bboxes[:, 1])
        best_idx = int(np.argmax(areas))
        x1, y1, x2, y2, score = bboxes[best_idx]

        # 映射回原始分辨率
        if scale != 1.0:
            x1, y1, x2, y2 = x1 / scale, y1 / scale, x2 / scale, y2 / scale

        w_face = float(x2 - x1)
        h_face = float(y2 - y1)
        if max(w_face, h_face) < min_face_size:
            return None
        return (float(x1), float(y1), w_face, h_face, float(score))

    return None


def detect_faces_batch(detector_info, frames, min_face_size=30, max_detect_size=640):
    """批量检测人脸 (逐帧调用，PriorBox 已缓存)"""
    return [detect_face(detector_info, f, min_face_size, max_detect_size) for f in frames]


# ============================================================
# dlib 面部关键点检测 (68 landmarks)
# ============================================================

def _get_landmark_predictor(model_path=None):
    """加载 dlib 68 点面部关键点检测器"""
    if model_path is None:
        model_path = os.path.join(_PROJECT_ROOT, 'ckpts', 'shape_predictor_68_face_landmarks.dat')
    if not os.path.exists(model_path):
        print(f'[WARN] dlib landmark model not found: {model_path}, landmark detection disabled.')
        return None
    try:
        predictor = dlib.shape_predictor(str(model_path))
        print(f'[INFO] dlib landmark predictor loaded: {model_path}')
        return predictor
    except Exception as e:
        print(f'[WARN] Failed to load dlib landmark predictor: {e}')
        return None


def detect_landmarks(predictor, frame, face_bbox):
    """检测单帧 68 个面部关键点

    Args:
        predictor: dlib shape_predictor 对象
        frame: BGR 图像（原始分辨率）
        face_bbox: (x1, y1, w, h) 人脸 bbox（原始帧坐标）

    Returns:
        (68, 2) float32 数组，每行为 (x, y)；失败返回 None
    """
    if predictor is None:
        return None
    x1, y1, w, h = face_bbox
    rect = dlib.rectangle(int(x1), int(y1), int(x1 + w), int(y1 + h))
    try:
        shape = predictor(frame, rect)
        pts = np.zeros((68, 2), dtype=np.float32)
        for i in range(68):
            pts[i, 0] = shape.part(i).x
            pts[i, 1] = shape.part(i).y
        return pts
    except Exception:
        return None


# ============================================================
# 简化的头部跟踪器（2025 重写版）
# 核心原则：
# 1. 裁切框中心 = 鼻尖位置（面部几何中心近似）
# 2. 裁切框大小 = 面部尺寸 × pad_ratio（线性，无复杂平滑）
# 3. 无论人物如何移动/转头，始终保持面部在画面中心
# 4. 无论靠近或远离镜头，都在设定的 pad_ratio 范围内
# ============================================================

class HeadTracker:
    """极简跟踪器：鼻尖居中 + EMA 平滑 + 线性 pad_ratio"""

    def __init__(self, pan_alpha=0.3, zoom_alpha=0.3, dead_zone_ratio=0.12,
                 pad_ratio_range=(1.05, 1.3)):
        # 平滑系数 (0-1，越小越平滑，越大越响应迅速)
        self.pan_alpha = pan_alpha  # 位置平滑
        self.zoom_alpha = zoom_alpha  # 尺寸平滑

        # 固定 pad_ratio，使用默认值（中间值）
        self.pad_ratio = sum(pad_ratio_range) / 2.0
        self.default_pad_ratio = self.pad_ratio

        # 裁切框状态
        self.crop_cx = None  # 裁切框中心 X
        self.crop_cy = None  # 裁切框中心 Y
        self.crop_size = None  # 裁切框尺寸

        self.first_detection = False

    def update(self, face_cx=None, face_cy=None, face_size=0.0,
               face_w=0.0, face_h=0.0, frame_w=1920, frame_h=1080,
               face_detected=True):
        fh, fw = float(frame_h), float(frame_w)

        # 未检测到面部：返回画面中心 + 默认尺寸
        if not face_detected or face_size <= 0:
            default_size = min(fh, fw)
            if self.crop_size is not None:
                # 未检测时保持上一帧尺寸
                crop_size = self.crop_size
            else:
                crop_size = default_size

            # 裁切框中心保持在最后检测到的位置，或默认画面中心
            crop_cx = self.crop_cx if self.crop_cx is not None else fw / 2.0
            crop_cy = self.crop_cy if self.crop_cy is not None else fh / 2.0

            crop_x = crop_cx - crop_size / 2.0
            crop_y = crop_cy - crop_size / 2.0

            return {
                'crop_x': float(crop_x),
                'crop_y': float(crop_y),
                'crop_size': float(crop_size),
                'face_cx': float(crop_cx),
                'face_cy': float(crop_cy),
                'face_w': float(face_w),
                'face_h': float(face_h),
                'smooth_crop_size': float(crop_size),
                'pad_ratio': self.pad_ratio,
            }

        # 鼻尖近似位置：面部中心偏上 1/6（鼻子在面部上方 2/3 处）
        nose_cx = face_cx if face_cx is not None else 0.0
        nose_cy = (face_cy if face_cy is not None else 0.0) - (face_h if face_h is not None else 0.0) / 6.0

        # 目标裁切框：鼻尖居中 + 向上偏移35像素
        target_cx = nose_cx
        target_cy = nose_cy + 60.0
        target_size = (face_size if face_size is not None else 0.0) * self.pad_ratio

        # 首次检测到面部：直接初始化
        if not self.first_detection:
            self.crop_cx = target_cx
            self.crop_cy = target_cy
            self.crop_size = target_size
            self.first_detection = True
        else:
            # EMA 平滑：当前位置向目标位置插值
            # crop_cx = crop_cx * (1 - alpha) + target_cx * alpha
            self.crop_cx = (self.crop_cx if self.crop_cx is not None else 0.0) + self.pan_alpha * (target_cx - (self.crop_cx if self.crop_cx is not None else 0.0))
            self.crop_cy = (self.crop_cy if self.crop_cy is not None else 0.0) + self.pan_alpha * (target_cy - (self.crop_cy if self.crop_cy is not None else 0.0))
            self.crop_size = (self.crop_size if self.crop_size is not None else 0.0) + self.zoom_alpha * (target_size - (self.crop_size if self.crop_size is not None else 0.0))

        # ========== 画面边界约束 ==========
        crop_size = self.crop_size if self.crop_size is not None else 0.0
        # 确保不超出画面
        self.crop_cx = max(crop_size / 2.0, min(self.crop_cx if self.crop_cx is not None else 0.0, fw - crop_size / 2.0))
        self.crop_cy = max(crop_size / 2.0, min(self.crop_cy if self.crop_cy is not None else 0.0, fh - crop_size / 2.0))

        # 确保裁切框尺寸不小于画面
        crop_size = min(crop_size, min(fh, fw))

        crop_x = self.crop_cx - crop_size / 2.0
        crop_y = self.crop_cy - crop_size / 2.0

        return {
            'crop_x': float(crop_x),
            'crop_y': float(crop_y),
            'crop_size': float(crop_size),
            'face_cx': float(nose_cx),
            'face_cy': float(nose_cy),
            'face_w': float(face_w),
            'face_h': float(face_h),
            'smooth_crop_size': float(crop_size),
            'pad_ratio': float(self.pad_ratio),
        }


# ============================# 裁切 + resize============================================

def crop_and_resize(frame, crop_info, output_size=256, do_resize=True):
    fh, fw = frame.shape[:2]
    x1 = max(0, int(round(crop_info['crop_x'])))
    y1 = max(0, int(round(crop_info['crop_y'])))
    x2 = min(fw, int(round(crop_info['crop_x'] + crop_info['crop_size'])))
    y2 = min(fh, int(round(crop_info['crop_y'] + crop_info['crop_size'])))

    cropped = frame[y1:y2, x1:x2]
    if cropped.size == 0:
        cropped = frame

    if not do_resize:
        scale_factor = 1.0
        return cropped, scale_factor

    # 缩放到目标尺寸
    resized = cv2.resize(cropped, (output_size, output_size), interpolation=cv2.INTER_AREA)
    scale_factor = output_size / float(max(1, crop_info['crop_size']))
    return resized, scale_factor


# ============================================================
# 帧迭代器
# ============================================================

def iter_frames(input_path):
    """统一的帧迭代器：输入可以是视频文件或序列帧目录
    返回 (generator, total_frames) - total_frames 用于进度条显示
    """
    if os.path.isdir(input_path):
        files = [f for f in os.listdir(input_path)
                 if f.lower().endswith(('.jpg', '.jpeg', '.png', '.bmp'))]
        files = _sort_frame_files(files)
        total = len(files)

        def _gen():
            for fname in files:
                img = cv2.imread(os.path.join(input_path, fname))
                if img is not None:
                    yield img
        return _gen(), total
    else:
        cap = cv2.VideoCapture(input_path)
        if not cap.isOpened():
            total = 0
        else:
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

        def _gen():
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                yield frame
            cap.release()
        return _gen(), total


def extract_frames(video_path, output_dir, longest_edge=1920, quality=95):
    """从视频拆帧并缩放最长边到指定长度，保存为 JPEG
    
    使用独立版 FFMPEG 进行拆帧，避免 OpenCV 内置 FFmpeg 的稳定性问题。
    
    Args:
        video_path: 视频文件路径
        output_dir: 输出目录（序列帧保存位置）
        longest_edge: 最长边目标长度（默认 1920）
        quality: JPEG 保存质量 1-100（默认 95，视觉无损）
    Returns:
        实际处理的帧数
    """
    os.makedirs(output_dir, exist_ok=True)
    
    # 续传：扫描已有帧
    start_idx = 0
    if os.path.isdir(output_dir):
        for f in os.listdir(output_dir):
            if f.lower().endswith(('.jpg', '.jpeg', '.png', '.bmp')):
                try:
                    idx = int(os.path.splitext(f)[0])
                    if idx >= start_idx:
                        start_idx = idx + 1
                except ValueError:
                    pass
    
    if start_idx > 0:
        print(f'[INFO] 检测到已有帧，从序号 {start_idx} 开始拆帧')
    
    # 获取视频总帧数（用于进度显示; AUTO-18: 改用 cv2 元数据, 不再 ffprobe
    # -count_frames 整片解码——原实现为进度条把每个视频完整解码一遍）
    try:
        _probe_cap = cv2.VideoCapture(video_path)
        _n = _probe_cap.get(cv2.CAP_PROP_FRAME_COUNT)
        _probe_cap.release()
        total_frames = int(_n) if _n and _n == _n and _n > 0 else 0
    except Exception as e:
        print(f'[WARN] 无法获取视频帧数: {e}')
        total_frames = 0
    
    # 构建缩放滤镜（保持宽高比）
    # scale='min(1920,iw)':-2 表示：宽度最大1920，高度自动计算
    scale_filter = f"scale='min({longest_edge},iw)':-2"
    
    # FFMPEG 质量参数：1-31（数字越小质量越高）
    # quality=95 对应 ffmpeg 的 -q:v 2
    ffmpeg_quality = max(1, min(31, 32 - int(quality * 31 / 100)))
    
    # 使用 FFMPEG 拆帧
    # -start_number: 从指定帧开始（支持断点续传）
    cmd = [
        _FFMPEG_PATH,
        '-y',  # 覆盖已存在的文件
        '-i', video_path,
        '-vf', scale_filter,
        '-q:v', str(ffmpeg_quality),
        '-start_number', str(start_idx),
        os.path.join(output_dir, '%d.jpg'),
    ]
    
    print(f"[INFO] 拆帧: {video_path} -> {output_dir}/")
    print(f"       总帧数: {total_frames}, 起始序号: {start_idx}, 最长边: {longest_edge}")
    
    try:
        # 执行 FFMPEG，实时显示进度
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding='utf-8',
            errors='replace'
        )
        
        # 解析 FFMPEG 输出，提取帧计数
        pbar = tqdm(
            total=total_frames if total_frames > 0 else None,
            desc='拆帧', unit='帧',
            mininterval=2.0, miniters=50, ncols=90,
            bar_format='{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}]',
        )
        
        frame_count = start_idx
        for line in process.stderr:
            # FFMPEG 输出格式: frame= 123 fps= 30 q= 2.0 ...
            if 'frame=' in line:
                try:
                    # 提取当前帧数
                    parts = line.split('frame=')
                    if len(parts) > 1:
                        frame_str = parts[1].strip().split()[0]
                        current_frame = int(frame_str)
                        # 更新进度条
                        pbar.update(current_frame - frame_count)
                        frame_count = current_frame
                except (ValueError, IndexError):
                    pass
        
        process.wait()
        pbar.close()
        
        if process.returncode != 0:
            print(f'[ERROR] FFMPEG 拆帧失败 (返回码 {process.returncode})')
            # 打印错误信息
            stderr_output = process.stderr.read() if process.stderr else ''
            if stderr_output:
                print(f'       错误信息: {stderr_output[:500]}')
            return 0
        
        # 统计实际生成的帧数
        generated_count = 0
        if os.path.isdir(output_dir):
            generated_count = len([f for f in os.listdir(output_dir) 
                                   if f.lower().endswith(('.jpg', '.jpeg'))])
        
        print(f'[OK] 拆帧完成: 生成 {generated_count} 帧')
        return generated_count
        
    except subprocess.TimeoutExpired:
        print('[ERROR] FFMPEG 执行超时')
        return 0
    except FileNotFoundError:
        print(f'[ERROR] FFMPEG 未找到: {_FFMPEG_PATH}')
        return 0
    except Exception as e:
        print(f'[ERROR] 拆帧异常: {e}')
        return 0


def _load_saved_dets(dataset_dir, video_stem, total_frames, frame_offset=0):
    """AUTO-18 去重复检测: 读取步骤 1 落盘的逐帧检测结果 (face_dets/<stem>.npy)。

    返回 {frame_idx: (x1,y1,w,h,score)|None} 或 None (缺失/帧数不匹配 →
    回退自行检测, 不影响正确性)。dets 行号=原始帧序 (= orifra 文件序)。
    """
    det_path = os.path.join(dataset_dir, 'face_dets', video_stem + '.npy')
    if not os.path.isfile(det_path):
        return None
    try:
        arr = np.load(det_path)
        if arr.ndim != 2 or arr.shape[1] != 6:
            return None
        if frame_offset + total_frames > len(arr):
            return None  # 覆盖不满本视频全部帧 → 回退
        dets = {}
        for row in arr[frame_offset:frame_offset + total_frames]:
            idx = int(row[0])
            dets[idx] = None if np.isnan(row[1]) else (
                float(row[1]), float(row[2]), float(row[3]),
                float(row[4]), float(row[5]))
        return dets
    except Exception as e:
        print(f'[WARN] face_dets 读取失败, 回退自行检测: {e}')
        return None


def _detect_chunk(detector_info, frames, start_frame_idx, detect_interval,
                  min_face_size, max_detect_size):
    """对一个 chunk 做人脸检测: 优先批量前向 (AUTO-18), 回退逐帧。

    detect_interval>1 时只检测间隔帧, 其余位置返回 None (沿用上一检测的
    语义由调用方 last_face_result 兜住, 与旧实现一致)。
    """
    detector = detector_info[1]
    conf_th = detector_info[3]
    detect_positions = [
        i for i in range(len(frames))
        if detect_interval <= 1 or (start_frame_idx + i) % detect_interval == 0
    ]
    results = [None] * len(frames)
    if not detect_positions:
        return results

    batch_capable = hasattr(detector, 'detect_faces_batch')
    if batch_capable:
        try:
            dets = detector.detect_faces_batch(
                [frames[i] for i in detect_positions],
                conf_th=conf_th, max_detect_size=max_detect_size,
                min_face_size=min_face_size)
            for i, d in zip(detect_positions, dets):
                results[i] = d
            return results
        except Exception as e:
            print(f'[WARN] 批量检测异常, 回退逐帧: {e}')

    for i in detect_positions:
        results[i] = detect_face(detector_info, frames[i],
                                 min_face_size=min_face_size,
                                 max_detect_size=max_detect_size)
    return results


def process(input_path, output_dir, output_size=256, output_format='jpg',
            pad_ratio_range=(1.05, 1.3), min_face_size=30,
            num_workers=4, device='cuda', s3fd_conf_th=0.5,
            max_detect_size=640, detect_interval=1,
            landmark_model=None, enable_landmark=True, detect_batch_size=1,
            enable_reuse_dets=True):

    os.makedirs(output_dir, exist_ok=True)
    output_ext = output_format.lower()
    if output_ext not in ('png', 'jpg', 'jpeg'):
        output_ext = 'jpg'

    # 扫描输出目录中已有的图像文件，获取最大序号
    start_idx = 0
    existing_files = []
    if os.path.isdir(output_dir):
        existing_files = [f for f in os.listdir(output_dir)
                          if f.lower().endswith(('.jpg', '.jpeg', '.png', '.bmp'))]
        for fname in existing_files:
            stem = os.path.splitext(fname)[0]
            try:
                idx = int(stem)
                if idx >= start_idx:
                    start_idx = idx + 1
            except ValueError:
                pass
    if start_idx > 0:
        print(f'[INFO] 检测到已有 {len(existing_files)} 张图像，新帧从 {start_idx} 开始编号')

    # PNG 无压缩 = 写入速度快 5-10 倍；JPG 用适度质量
    if output_ext == 'png':
        imwrite_params = [int(cv2.IMWRITE_PNG_COMPRESSION), 0]
    else:
        imwrite_params = [int(cv2.IMWRITE_JPEG_QUALITY), 85]

    # 加载人脸检测器 (AUTO-18: 复用步骤 1 检测结果时惰性加载, 省 CUDA 初始化)
    dataset_dir_proc = os.path.dirname(os.path.dirname(os.path.abspath(input_path)))
    video_stem_proc = os.path.basename(os.path.abspath(input_path))

    detector_info = None

    def _ensure_detector():
        nonlocal detector_info
        if detector_info is None:
            detector_info = _get_face_detector(device=device, s3fd_conf_th=s3fd_conf_th)
        return detector_info

    # 获取帧生成器 + 总数 (AUTO-18: 复用判定需要总帧数, 放在检测器加载前)
    frame_gen, total_frames = iter_frames(input_path)

    reuse_map = None
    if enable_reuse_dets:
        reuse_map = _load_saved_dets(dataset_dir_proc, video_stem_proc,
                                     total_frames=total_frames,
                                     frame_offset=start_idx)
        if reuse_map is not None:
            print(f'[INFO] 复用步骤 1 检测结果 (face_dets/{video_stem_proc}.npy), '
                  '本视频跳过步骤 10 重复 S3FD 检测')

    if reuse_map is None:
        _ensure_detector()
    det_device = detector_info[2] if detector_info is not None else 'none'

    # 加载 dlib 关键点检测器
    landmark_predictor = _get_landmark_predictor(landmark_model) if enable_landmark else None

    # 初始化跟踪器
    tracker = HeadTracker(
        pad_ratio_range=pad_ratio_range,
    )

    # metadata
    metadata = {
        'input_path': input_path,
        'output_size': output_size,
        'output_format': output_ext,
        'pad_ratio_range': list(pad_ratio_range),
        'min_face_size': min_face_size,
        'num_workers': num_workers,
        'device': det_device,
        'frames': [],
    }

    # ========== 核心优化：检测与写入解耦 (AUTO-18 扩展) ==========
    # 写入队列：主线程放入裁切好的数据, num_workers 个写盘线程消费
    # (原实现 num_workers 是死参数——仅写进 metadata, 写线程硬编码 1 个)
    write_queue = queue.Queue(maxsize=256)
    write_error_count = 0
    _write_lock = threading.Lock()

    def _writer_loop():
        """写盘线程：从队列取数据并写磁盘"""
        nonlocal write_error_count
        while True:
            item = write_queue.get()
            if item is None:
                write_queue.task_done()
                break
            resized_img, out_path, params = item
            try:
                cv2.imwrite(out_path, resized_img, params)
            except Exception as e:
                with _write_lock:
                    write_error_count += 1
            write_queue.task_done()

    num_writer_threads = max(1, num_workers)
    writer_threads = []
    for _ti in range(num_writer_threads):
        wt = threading.Thread(target=_writer_loop, name=f'disk_writer_{_ti}', daemon=True)
        wt.start()
        writer_threads.append(wt)

    # (帧生成器已在上方 iter_frames 取得)

    pbar = tqdm(
        total=total_frames if total_frames > 0 else None,
        desc='裁切', unit='帧',
        mininterval=2.0,
        miniters=50,
        ncols=90,
        bar_format='{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}]',
    )

    frame_idx = start_idx
    face_hit = 0
    last_face_result = None
    landmarks_list = []

    import torch

    # AUTO-18: 解码预取——cv2.imread 释放 GIL, 后台线程读帧与 GPU 检测重叠
    frame_q = queue.Queue(maxsize=max(8, detect_batch_size * 4))
    decode_done = threading.Event()

    def _decode_producer():
        def _put(item):
            while not decode_done.is_set():
                try:
                    frame_q.put(item, timeout=1.0)
                    return
                except queue.Full:
                    continue
        try:
            for frame in frame_gen:
                if frame is None:
                    continue
                _put(frame)
            _put(None)  # 结束哨兵
        finally:
            decode_done.set()

    def _next_chunk(batch_size):
        """取下一块帧 (不足 batch 时取尽); 流结束返回 []"""
        chunk = []
        while len(chunk) < batch_size:
            try:
                frame = frame_q.get(timeout=30)
            except queue.Empty:
                break
            if frame is None:
                break
            chunk.append(frame)
        return chunk

    producer_thread = None
    try:
        producer_thread = threading.Thread(target=_decode_producer,
                                           name='frame_decoder', daemon=True)
        producer_thread.start()

        # 预热 GPU：让 CUDA context 和模型权重常驻 GPU
        warmup_frame = None
        while warmup_frame is None:
            try:
                frame = frame_q.get(timeout=30)
            except queue.Empty:
                break
            if frame is None:
                break
            if frame is not None:
                warmup_frame = frame

        if warmup_frame is not None:
            warmup_h, warmup_w = warmup_frame.shape[:2]
            if 'source_resolution' not in metadata:
                metadata['source_resolution'] = [warmup_w, warmup_h]

            # 预热检测 (AUTO-18: 复用模式下直接取步骤 1 检测结果)
            if reuse_map is not None:
                _warmup_result = reuse_map.get(frame_idx)
            else:
                _warmup_result = detect_face(_ensure_detector(), warmup_frame,
                                              min_face_size=min_face_size,
                                              max_detect_size=max_detect_size)

            # 确保 CUDA stream 同步完毕
            if torch.cuda.is_available():
                torch.cuda.synchronize()

            # 处理预热帧
            face_result = _warmup_result
            last_face_result = face_result

            if face_result is not None:
                x1, y1, w, h, conf = face_result
                face_size = max(w, h)
                face_cx = x1 + w / 2.0
                face_cy = y1 + h / 2.0
                crop_info = tracker.update(
                    face_cx=face_cx, face_cy=face_cy, face_size=face_size,
                    face_w=w, face_h=h, frame_w=warmup_w, frame_h=warmup_h,
                )
                face_hit += 1
            else:
                crop_info = tracker.update(
                    face_detected=False, frame_w=warmup_w, frame_h=warmup_h,
                )

            crop_info['frame_idx'] = frame_idx

            # Crop and resize first — we need the 256x256 image for landmark detection
            resized, _ = crop_and_resize(warmup_frame, crop_info, output_size)

            if face_result is not None:
                fx1, fy1, fw, fh, _ = face_result
                scale = output_size / float(max(1, crop_info['crop_size']))
                bbox_256 = (
                    (fx1 - crop_info['crop_x']) * scale,
                    (fy1 - crop_info['crop_y']) * scale,
                    fw * scale,
                    fh * scale,
                )
                lms = detect_landmarks(landmark_predictor, resized, bbox_256)
            else:
                lms = None
            landmarks_list.append(lms if lms is not None else np.full((68, 2), np.nan, dtype=np.float32))

            out_path = os.path.join(output_dir, f'{frame_idx}.{output_ext}')
            write_queue.put((resized, out_path, imwrite_params))

            _append_meta(metadata, crop_info, face_result, frame_idx)
            frame_idx += 1
            pbar.update(1)

        # 主循环: 解码预取 (后台线程) → 批量 GPU 检测 → 顺序跟踪/关键点/写盘
        while True:
            chunk = _next_chunk(detect_batch_size)
            if not chunk:
                break

            # 批量检测 (detect_interval<=1 全检; >1 时仅检间隔帧, 其余沿用上一检测)
            # AUTO-18: 复用模式下直接取步骤 1 检测结果 (全覆盖, 无需检测)
            if reuse_map is not None:
                face_results = [reuse_map.get(frame_idx + i)
                                for i in range(len(chunk))]
            else:
                face_results = _detect_chunk(_ensure_detector(), chunk, frame_idx,
                                             detect_interval, min_face_size,
                                             max_detect_size)

            for face_result, frame in zip(face_results, chunk):
                frame_h, frame_w = frame.shape[:2]
                if 'source_resolution' not in metadata:
                    metadata['source_resolution'] = [frame_w, frame_h]

                if face_result is not None:
                    last_face_result = face_result

                if face_result is not None:
                    x1, y1, w, h, conf = face_result
                    face_size = max(w, h)
                    face_cx = x1 + w / 2.0
                    face_cy = y1 + h / 2.0
                    crop_info = tracker.update(
                        face_cx=face_cx, face_cy=face_cy, face_size=face_size,
                        face_w=w, face_h=h, frame_w=frame_w, frame_h=frame_h,
                    )
                    face_hit += 1
                else:
                    crop_info = tracker.update(
                        face_detected=False, frame_w=frame_w, frame_h=frame_h,
                    )

                crop_info['frame_idx'] = frame_idx

                # Crop and resize first — we need the 256x256 image for landmark detection
                resized, _ = crop_and_resize(frame, crop_info, output_size)

                if face_result is not None:
                    fx1, fy1, fw, fh, _ = face_result
                    scale = output_size / float(max(1, crop_info['crop_size']))
                    bbox_256 = (
                        (fx1 - crop_info['crop_x']) * scale,
                        (fy1 - crop_info['crop_y']) * scale,
                        fw * scale,
                        fh * scale,
                    )
                    lms = detect_landmarks(landmark_predictor, resized, bbox_256)
                else:
                    lms = None
                landmarks_list.append(lms if lms is not None else np.full((68, 2), np.nan, dtype=np.float32))

                out_path = os.path.join(output_dir, f'{frame_idx}.{output_ext}')
                write_queue.put((resized, out_path, imwrite_params))

                _append_meta(metadata, crop_info, face_result, frame_idx)
                frame_idx += 1
                pbar.update(1)

    finally:
        decode_done.set()
        # 每个写线程一个结束哨兵 (FIFO: 先排空数据项再发哨兵)
        for _wt in writer_threads:
            write_queue.put(None)
        write_queue.join()
        for wt in writer_threads:
            wt.join()
        if producer_thread is not None:
            producer_thread.join(timeout=5)
        pbar.close()

    if write_error_count > 0:
        print(f'[WARN] {write_error_count} 帧写入失败')

    metadata['frame_count'] = len(metadata['frames'])

    # 保存 metadata 为 npy 到 <dataset_dir>/metadata/<video_name>.npy
    video_stem = os.path.splitext(os.path.basename(input_path))[0]
    dataset_dir = os.path.dirname(os.path.dirname(input_path))
    meta_dir = os.path.join(dataset_dir, 'metadata')
    os.makedirs(meta_dir, exist_ok=True)
    meta_path = os.path.join(meta_dir, f'{video_stem}.npy')

    dtype = np.dtype([
        ('frame_idx', 'i4'), ('crop_x', 'f4'), ('crop_y', 'f4'),
        ('crop_size', 'f4'), ('scale_factor', 'f4'),
        ('face_detected', '?'), ('pad_ratio', 'f4'),
        ('face_bbox_x', 'f4'), ('face_bbox_y', 'f4'),
        ('face_bbox_w', 'f4'), ('face_bbox_h', 'f4'),
        # AUTO-5 方案 A①：S3FD 置信度落盘（此前 detect_face 返回后即弃）——
        # 遮挡强度信号，供遮挡分段标注/校准与后续像素级方案消费。
        # 无人脸帧写 NaN。消费方均按键名取字段，新增列向后兼容。
        ('face_conf', 'f4'),
    ])
    records = []
    for m in metadata['frames']:
        fb = m.get('face_bbox', {})
        records.append((
            m['frame_idx'], m['crop_x'], m['crop_y'],
            m['crop_size'], m['scale_factor'],
            m['face_detected'], m['pad_ratio'],
            fb.get('x', np.nan), fb.get('y', np.nan),
            fb.get('w', np.nan), fb.get('h', np.nan),
            m.get('face_conf', np.nan),
        ))
    arr = np.array(records, dtype=dtype)
    np.save(meta_path, arr)

    # 保存 facemark 为 npy 到 <dataset_dir>/facemark/<video_name>.npy
    if len(landmarks_list) > 0:
        landmarks_arr = np.stack(landmarks_list, axis=0).astype(np.float32)
        facemark_dir = os.path.join(dataset_dir, 'facemark')
        os.makedirs(facemark_dir, exist_ok=True)
        facemark_path = os.path.join(facemark_dir, f'{video_stem}.npy')
        np.save(facemark_path, landmarks_arr)

    # 总结输出
    summary = (
        f'完成: {output_dir} | '
        f'{len(metadata["frames"])} 帧 '
        f'({output_size}×{output_size} {output_ext.upper()}) | '
        f'人脸检测率: {face_hit}/{len(metadata["frames"])} '
        f'({100 * face_hit / max(1, len(metadata["frames"])):.1f}%)'
    )
    print(summary)
    print(f'元数据: {meta_path}')

    if len(metadata['frames']) == 0:
        print('[WARN] 没有处理任何帧，请检查输入')

    return metadata, meta_path


def _append_meta(metadata, crop_info, face_result, frame_idx):
    """追加帧元数据"""
    meta = {
        'frame_idx': frame_idx,
        'crop_x': crop_info['crop_x'],
        'crop_y': crop_info['crop_y'],
        'crop_size': crop_info['crop_size'],
        'scale_factor': 1.0,
        'face_detected': face_result is not None,
        'pad_ratio': crop_info.get('pad_ratio', 0.0),
        # AUTO-5 方案 A①：S3FD conf 不再丢弃（无人脸帧 NaN）
        'face_conf': float(face_result[4]) if face_result is not None else np.nan,
    }
    if face_result is not None:
        meta['face_bbox'] = {
            'x': crop_info['face_cx'] - crop_info['face_w'] / 2,
            'y': crop_info['face_cy'] - crop_info['face_h'] / 2,
            'w': crop_info['face_w'],
            'h': crop_info['face_h'],
        }
    metadata['frames'].append(meta)


# ============================================================
# CLI
# ============================================================

def main(argv=None):
    """CLI 入口（编译保护双入口约定：编译态经 `from … import main; main()` 直调）。"""
    parser = argparse.ArgumentParser(
        description='Face detection + crop to sequence frames'
    )
    parser.add_argument('input', type=str,
                        help='Input dataset directory (must contain original_videos/ subdirectory)')
    parser.add_argument('--output_dir', type=str, default=None,
                        help='Output directory (default: <dataset_dir>/count/)')
    parser.add_argument('--output_size', type=int, default=256,
                        help='Output image size N*N (default: 256)')
    parser.add_argument('--output_format', type=str, default='jpg',
                        choices=['png', 'jpg'],
                        help='Output image format (default: jpg)')
    parser.add_argument('--num_workers', type=int, default=0,
                        help='写盘线程数 (0=按硬件档位自动, AUTO-18; 旧行为=4)')

    # S3FD 检测参数
    parser.add_argument('--device', type=str, default='cuda',
                        choices=['cuda', 'cpu'],
                        help='Device for S3FD detection (default: cuda, auto-falls-back to cpu)')
    parser.add_argument('--s3fd_conf_th', type=float, default=0.5,
                        help='S3FD confidence threshold (default: 0.5)')
    parser.add_argument('--max_detect_size', type=int, default=480,
                        help='Max image short side for detection (4K->1280 = 10x faster, default: 1280)')
    parser.add_argument('--detect_interval', type=int, default=1,
                        help='Detect every N frames (1=all frames, 5=every 5th frame, default: 1)')
    parser.add_argument('--detect_batch', type=int, default=0,
                        help='批量检测帧数 (GPU 一次前向; 0=按硬件档位自动, AUTO-18; 1=逐帧)')

    parser.add_argument('--pad_ratio_min', type=float, default=1.2,
                        help='Minimum pad ratio (tight crop, default: 1.2)')
    parser.add_argument('--pad_ratio_max', type=float, default=1.3,
                        help='Maximum pad ratio (default: 1.3)')
    parser.add_argument('--min_face_size', type=int, default=30,
                        help='Minimum face size in pixels (default: 30)')

    # 关键点检测参数
    parser.add_argument('--landmark_model', type=str, default=None,
                        help='Path to dlib shape_predictor model (default: <project_root>/ckpts/shape_predictor_68_face_landmarks.dat)')
    parser.add_argument('--no-landmark', action='store_true', default=False,
                        help='Disable facial landmark detection')

    # 拆帧参数
    parser.add_argument('--longest_edge', type=int, default=1920,
                        help='Target longest edge length for frame extraction (default: 1920)')
    parser.add_argument('--extract_quality', type=int, default=95,
                        help='JPEG quality for extracted frames 1-100 (default: 95, visually lossless)')

    opt = parser.parse_args(argv)

    # 验证输入目录存在
    dataset_dir = os.path.abspath(opt.input)
    if not os.path.isdir(dataset_dir):
        print(f'[ERROR] Input directory does not exist: {dataset_dir}')
        sys.exit(1)

    # 在数据集目录下寻找 original_videos 子目录
    original_videos_dir = os.path.join(dataset_dir, 'original_videos')
    if not os.path.isdir(original_videos_dir):
        print(f'[ERROR] original_videos/ subdirectory not found in: {dataset_dir}')
        sys.exit(1)

    # 遍历 original_videos 目录中的视频文件
    video_extensions = ('.mp4', '.avi', '.mov', '.mkv', '.webm', '.flv', '.wmv', '.m4v')
    video_files = [f for f in os.listdir(original_videos_dir)
                   if f.lower().endswith(video_extensions)]
    video_files.sort()

    if len(video_files) == 0:
        print(f'[ERROR] No video files found in: {original_videos_dir}')
        sys.exit(1)

    # 默认输出目录: <dataset_dir>/count/
    if opt.output_dir is None:
        opt.output_dir = os.path.join(dataset_dir, 'count')

    # AUTO-18: num_workers=0 时按硬件档位自动定档 (写盘线程数)
    if opt.num_workers <= 0:
        sys.path.insert(0, _SCRIPT_DIR)
        try:
            import hw_profile
        except ImportError:
            from data_preprocess.data_preprocess_for_train import hw_profile  # type: ignore[no-redef]
        opt.num_workers = hw_profile.resolve_profile()['writer_threads']
        if hw_profile.is_legacy_serial():
            opt.num_workers = 1

    # AUTO-18: 批量检测帧数 (0=按档位; 1=逐帧旧行为)
    detect_batch = opt.detect_batch
    if detect_batch <= 0:
        sys.path.insert(0, _SCRIPT_DIR)
        try:
            import hw_profile
        except ImportError:
            from data_preprocess.data_preprocess_for_train import hw_profile  # type: ignore[no-redef]
        detect_batch = hw_profile.resolve_profile()['detect_batch']

    # 确保输出目录是绝对路径
    if not os.path.isabs(opt.output_dir):
        opt.output_dir = os.path.join(_PROJECT_ROOT, opt.output_dir)

    # 启动消息
    print(f'Dataset: {os.path.basename(dataset_dir)} | '
          f'Videos: {len(video_files)} | '
          f'Output: {os.path.basename(opt.output_dir)}'
          f' | {opt.output_size}x{opt.output_size} {opt.output_format.upper()}'
          f' | device={opt.device} | workers={opt.num_workers}'
          f' | longest_edge={opt.longest_edge}')

    # 遍历每个视频文件进行处理
    for video_file in video_files:
        video_path = os.path.join(original_videos_dir, video_file)
        video_name = os.path.splitext(video_file)[0]

        # 第一步：拆帧并缩放最长边到 longest_edge
        orifra_dir = os.path.join(dataset_dir, 'orifra', video_name)
        print(f'\n{"="*60}')
        print(f'[Step 1] 拆帧: {video_file} -> orifra/{video_name}/ (longest_edge={opt.longest_edge})')
        print(f'{"="*60}')
        n_extracted = extract_frames(video_path, orifra_dir, longest_edge=opt.longest_edge, quality=opt.extract_quality)
        print(f'拆帧完成: {n_extracted} 帧')

        # 第二步：面部裁切 + 关键点
        video_output_dir = os.path.join(opt.output_dir, video_name)
        print(f'\n{"="*60}')
        print(f'[Step 2] 裁切 + 关键点: orifra/{video_name}/ -> {video_name}/')
        print(f'{"="*60}')

        process(
            input_path=orifra_dir,
            output_dir=video_output_dir,
            output_size=opt.output_size,
            output_format=opt.output_format,
            pad_ratio_range=(opt.pad_ratio_min, opt.pad_ratio_max),
            min_face_size=opt.min_face_size,
            num_workers=opt.num_workers,
            device=opt.device,
            s3fd_conf_th=opt.s3fd_conf_th,
            max_detect_size=opt.max_detect_size,
            detect_interval=opt.detect_interval,
            landmark_model=opt.landmark_model,
            enable_landmark=not opt.no_landmark,
            detect_batch_size=detect_batch,
        )

    print(f'\n{"="*60}')
    print(f'All done. {len(video_files)} videos processed.')
    print(f'Output directory: {opt.output_dir}')
    print(f'{"="*60}')


if __name__ == "__main__":
    main()
