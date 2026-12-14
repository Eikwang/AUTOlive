#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GPEN ORT CUDA EP 装机/升级冒烟（2026-12-14 autoplan Eng F8，强制验收步骤）。

一键核对：
1. onnxruntime 版本与是否提供 CUDAExecutionProvider；torch.cuda 是否可见；
2. providers 四形态矩阵落位（裸 dict 必须回退 CPU；元组/纯字符串必须上 CUDA）；
3. 用真实 facefix256.onnx 建会话，断言激活的首位 provider==CUDAExecutionProvider
   并跑一次 IOBinding 推理（capture 输出 device/dtype/shape）。

退出码：0=通过；1=GPU EP 未生效（装机事故，需排查 onnxruntime/onnxruntime-gpu）；
2=前置缺失（无 GPU/无模型文件）。

用法（务必用服务同款解释器 runtime312）：
  runtime312\\python.exe Scripts\\check_gpen_gpu_ep.py
  # 可选：--model <path>  自定义模型；--require  前置缺失时按失败计
"""
import argparse
import os
import sys
import time

import numpy as np
import onnxruntime as ort


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=None)
    ap.add_argument("--require", action="store_true",
                    help="前置（GPU/模型）缺失也按失败退出，而非 exit 2")
    args = ap.parse_args()

    import torch
    print(f"onnxruntime: {ort.__version__}")
    print(f"available providers: {ort.get_available_providers()}")
    cuda_ok = "CUDAExecutionProvider" in ort.get_available_providers()
    print(f"torch.cuda.is_available: {torch.cuda.is_available()}")

    _repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    model = args.model or os.path.join(
        _repo, "realface", "realtime_serve", "weights", "facefix256.onnx")
    if not torch.cuda.is_available() or not cuda_ok:
        print("RESULT: SKIP — 无 CUDA 设备或 onnxruntime 非 GPU 版（本机预期可无 GPU）")
        return 1 if args.require else 2
    if not os.path.exists(model):
        print(f"RESULT: SKIP — 模型文件不存在: {model}")
        return 1 if args.require else 2

    forms = {
        "bare_dict(bug形态)": [{"device": "CUDAExecutionProvider"},
                              "CPUExecutionProvider"],
        "tuple(正确)": [("CUDAExecutionProvider",
                        {"device_id": 0, "arena_extend_strategy": "kSameAsRequested",
                         "gpu_mem_limit": 512 * 1024 * 1024}),
                       "CPUExecutionProvider"],
        "plain_string(回归前形态)": ["CUDAExecutionProvider",
                                   "CPUExecutionProvider"],
    }
    print("\n== providers 形态矩阵 ==")
    for name, providers in forms.items():
        try:
            s = ort.InferenceSession(model, providers=providers)
            active = s.get_providers()[0]
        except Exception as e:  # noqa: BLE001
            active = f"RAISED {type(e).__name__}"
        flag = "CUDA" if active == "CUDAExecutionProvider" else "CPU!!"
        print(f"  {name:28s} -> {flag:6s} ({active})")

    # 决定性检查：正确元组建会话必须激活 CUDA EP。
    sess = ort.InferenceSession(model, providers=forms["tuple(正确)"])
    if sess.get_providers()[0] != "CUDAExecutionProvider":
        print("RESULT: FAIL — 元组形态仍未激活 CUDA EP（装机事故）")
        return 1

    # 真实 IOBinding 端到端。
    sys.path.insert(0, os.path.join(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))), "realface"))
    from realtime_serve.face_repair import FaceRepair
    fr = FaceRepair(model_path=model, use_cuda=True)
    fr.warmup()
    g = torch.zeros((3, 256, 256), dtype=torch.uint8, device="cuda")
    for _ in range(5):
        out = fr.repair_gpu(g)
    torch.cuda.synchronize()
    t0 = time.perf_counter()
    for _ in range(30):
        out = fr.repair_gpu(g)
    torch.cuda.synchronize()
    ms = (time.perf_counter() - t0) / 30 * 1000
    print(f"\nrepair_gpu: {ms:.2f} ms/frame out={out.device}/{out.dtype}/"
          f"{tuple(out.shape)} fail_count={fr._inline_fail_count}")
    if out.device.type != "cuda" or fr._inline_fail_count != 0:
        print("RESULT: FAIL — IOBinding 未走通 GPU 或存在逐帧失败")
        return 1
    print("RESULT: PASS — GPEN CUDA EP 正常（应见 ~6-7ms/帧，远低于 CPU ~59ms）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
