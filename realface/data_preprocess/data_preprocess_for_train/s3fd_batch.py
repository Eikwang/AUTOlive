# -*- coding: utf-8 -*-
"""S3FD 批量人脸检测 (AUTO-18 C1 提级实施)。

复用 ckpts/s3fd 的 S3FDNet, 以 batch 维一次前向替代逐帧推理; 后处理口径与
data_preprocess/crop_image2.S3FDFaceDetector.detect_batch 生产先例一致
(score 阈值筛 + 取面积最大脸, 不做 NMS——选最大脸语义下 NMS 非必需, 与
逐帧路径的"选面积最大"行为对齐)。

任何批量前向异常 (形状不一/显存不足/接口变动) 自动回退逐帧, 保证与旧
S3FD 类行为等价; 无 GPU 时整类回退 CPU (device 由调用方解析)。
"""
import numpy as np

# 检测短边上限 (与 crop_video_HDTF.detect_face / crop_head_video 同口径):
# 大图先缩放再检测, bbox 映射回原坐标
MAX_DETECT_SIZE = 640

_IMG_MEAN = np.array([104., 117., 123.], dtype=np.float32).reshape(3, 1, 1)


def _preprocess(frame):
    """BGR HWC → 归一化 CHW float32 tensor (CPU; .to(device) 由批量统一做)"""
    img = frame.transpose(2, 0, 1).astype(np.float32)
    img -= _IMG_MEAN
    return img


class BatchedS3FD:
    """批量 S3FD 检测器: detect_faces 单帧兼容 + detect_faces_batch 批量加速。"""

    def __init__(self, device='cuda'):
        import torch
        from ckpts.s3fd.nets import S3FDNet
        self._torch = torch
        self.device = device
        import os
        from pathlib import Path
        weight_path = Path(__file__).resolve().parents[2] / 'ckpts' / 's3fd' / 'sfd_face.pth'
        self.net = S3FDNet(device=str(device)).to(device)
        state_dict = torch.load(str(weight_path), map_location=device, weights_only=False)
        self.net.load_state_dict(state_dict)
        self.net.eval()

    def _candidates(self, out, w, h, conf_th):
        """单帧输出 [classes, top_k, 5] → (k,5) 候选框 [x1,y1,x2,y2,score] (原坐标)"""
        cls = out[1]  # class 1 == face
        mask = cls[:, 0] > conf_th
        if not np.any(mask):
            return np.empty((0, 5), dtype=np.float32)
        boxes = cls[mask][:, 1:5] * np.array([w, h, w, h], dtype=np.float32)
        scores = cls[mask][:, 0:1]
        return np.concatenate((boxes, scores), axis=1)

    def _pick_largest(self, out, w, h, conf_th, min_face_size=0):
        """单帧输出 → 最大面积脸, 旧 detect_face 契约: (x1,y1,w,h,score) 或 None"""
        cands = self._candidates(out, w, h, conf_th)
        if len(cands) == 0:
            return None
        areas = (cands[:, 2] - cands[:, 0]) * (cands[:, 3] - cands[:, 1])
        best = cands[int(np.argmax(areas))]
        x1, y1, x2, y2, score = (float(v) for v in best)
        if max(x2 - x1, y2 - y1) < min_face_size:
            return None
        return (x1, y1, x2 - x1, y2 - y1, score)

    @property
    def _no_grad(self):
        return self._torch.no_grad()

    def detect_faces_batch(self, frames, conf_th=0.5, max_detect_size=MAX_DETECT_SIZE,
                           min_face_size=0):
        """批量检测: 返回与 frames 等长的 [(x1,y1,w,h,score)|None] 列表
        (契约与 crop_*.detect_face 包装层一致)。

        与逐帧路径的关键差异: 同批帧统一缩放到相同短边 (≤max_detect_size)
        后 stack 成 batch 维一次前向; bbox 按归一化坐标乘回原始 w/h。
        """
        torch = self._torch
        n = len(frames)
        if n == 0:
            return []

        tensors, sizes = [], []
        for f in frames:
            h, w = f.shape[:2]
            if max_detect_size and min(h, w) > max_detect_size:
                f = _resize(f, max_detect_size / min(h, w))
            sizes.append((w, h))  # 原始尺寸: 网络输出为归一化坐标, 乘回原 w/h
            tensors.append(torch.from_numpy(_preprocess(f)))

        try:
            batch = torch.stack(tensors, 0).to(self.device)
            with torch.no_grad():
                outputs = self.net(batch).cpu().numpy()
        except Exception:
            # 形状不一/显存不足等 → 逐帧回退 (与旧 S3FD 等价)
            return [self.detect_faces(f, conf_th=conf_th) for f in frames]

        return [self._pick_largest(outputs[i], w, h, conf_th, min_face_size)
                for i, (w, h) in enumerate(sizes)]

    def detect_faces(self, image, conf_th=0.5, max_detect_size=MAX_DETECT_SIZE):
        """单帧检测, 契约与 ckpts.s3fd.S3FD.detect_faces 对齐: 返回 (k,5)
        候选框数组 [x1,y1,x2,y2,score] (原坐标), 无脸返回 (0,5) 空数组——
        由调用方 (crop_*.detect_face 包装层) 选面积最大。"""
        h, w = image.shape[:2]
        if max_detect_size and min(h, w) > max_detect_size:
            image = _resize(image, max_detect_size / min(h, w))
        torch = self._torch
        x = torch.from_numpy(_preprocess(image)).unsqueeze(0).to(self.device)
        with torch.no_grad():
            out = self.net(x).cpu().numpy()[0]
        return self._candidates(out, w, h, conf_th)


def _resize(frame, scale):
    import cv2
    return cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
