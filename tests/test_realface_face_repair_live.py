# -*- coding: utf-8 -*-
"""真机守卫：FaceRepair 在有 GPU + 模型文件时必须真正激活 CUDA EP。

与常驻结构守卫（test_realface_face_repair_provider.py，任何 CI 跑）互补：
本测试会真实建 onnxruntime 会话 + 跑一次 IOBinding 推理，因此在缺模型/无 GPU
的 CI 上自动 skip；但显式 REALFACE_REQUIRE_GPU=1（本机全量门禁、装机冒烟）时
任一前置不满足一律 pytest.fail（绝不静默 skip）——工程化保证本机 4080 不被
跳过（autoplan Eng F4）。

模型路径用 __file__ 锚定，与 pytest 的 cwd 无关（服务 Popen cwd=realface，
相对路径在仓库根跑会找不到模型→静默 skip 的陷阱）。
"""
import os
import sys

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REALFACE = os.path.join(BASE, "realface")
MODEL = os.path.join(REALFACE, "realtime_serve", "weights", "facefix256.onnx")
if REALFACE not in sys.path:
    sys.path.insert(0, REALFACE)

require_gpu = os.environ.get("REALFACE_REQUIRE_GPU", "0") == "1"


def _fail_or_skip(reason):
    if require_gpu:
        pytest.fail(f"REALFACE_REQUIRE_GPU=1 但前置不满足：{reason}")
    pytest.skip(reason, allow_module_level=False)


def test_face_repair_cuda_ep_live():
    if not os.path.exists(MODEL):
        _fail_or_skip(f"模型文件不存在：{MODEL}（facefix256.onnx 被 gitignore）")

    # onnxruntime/torch=RealFace 渲染域硬依赖（主环境缺省——环境面 skip，
    # T7 续批定性；本文件属 RUNBOOK runtime312 守卫域）
    pytest.importorskip("onnxruntime", reason="RealFace 域需要 onnxruntime（主环境缺省，runtime312 运行）")
    import onnxruntime as ort
    import torch

    if "CUDAExecutionProvider" not in ort.get_available_providers():
        _fail_or_skip("onnxruntime 未提供 CUDAExecutionProvider（非 GPU 版包）")
    if not torch.cuda.is_available():
        _fail_or_skip("torch.cuda.is_available()=False（无 CUDA 设备）")

    from realtime_serve.face_repair import FaceRepair

    fr = FaceRepair(model_path=MODEL, alpha=0.7, use_cuda=True)

    # 决定性断言：请求 CUDA ≠ 激活 CUDA——必须看建会话后的实际首位 provider。
    assert fr._session.get_providers()[0] == "CUDAExecutionProvider", \
        f"CUDA EP 未真正激活，实际 {fr._session.get_providers()}"
    assert fr.repair_available is True
    assert fr.ep_state == "ok"

    fr.warmup()
    assert fr.gpu_inline_ready is True, "IOBinding warmup 后未就绪"

    # 真实 IOBinding 推理：输出 cuda/uint8/(3,256,256)。
    g = torch.zeros((3, 256, 256), dtype=torch.uint8, device="cuda")
    out = fr.repair_gpu(g)
    assert out.device.type == "cuda"
    assert out.dtype == torch.uint8
    assert tuple(out.shape) == (3, 256, 256)
    # 正常路径不应有逐帧失败计数。
    assert fr._inline_fail_count == 0
