"""Face repair module using ONNX Runtime (GPEN-BFR-256).

Repairs rendered face images to reduce artifacts and improve visual quality
before compositing onto the original frame.

Two call paths:
  repair_gpu()  — GPU-inline (preferred). The input is a PyTorch GPU tensor;
                  its data_ptr is bound directly as the ORT input (zero copy:
                  PyTorch and ORT share the same CUDA primary context), the
                  output stays in GPU memory and is wrapped back into a torch
                  tensor via dlpack. No GPU<->CPU round trips.
  repair()      — legacy CPU path (numpy in / numpy out), kept as fallback
                  and for the batch pre-processing script.

The final full frame still returns to CPU once for pyvirtualcam — that copy
is unavoidable; what this module removes is the per-frame double round trip
through numpy.
"""
import time

import numpy as np
import cv2
import torch
import onnxruntime as ort


class FaceRepair:
    """Face repair using ONNX Runtime with GPEN-BFR-256 model.

    A one-time warmup pass eliminates the first-inference CUDA kernel
    launch spike. GPU-inline IOBinding removes per-frame CPU round trips.
    """

    # 运行期 IOBinding 瞬态失败的限速自愈参数（2026-12-14 autoplan Eng F3）：
    # 单次失败→本帧直出未修复 GPU 张量，间隔 RETRY_INTERVAL_S 才允许重建
    # io_binding 重试；连续 RETRY_MAX_FAILS 次→本进程永久停用修复（不污染与
    # torch 共享的 CUDA primary context，交看门狗/自动重拉兜底）。
    RETRY_INTERVAL_S = 10.0
    RETRY_MAX_FAILS = 3
    CUDA_GPU_MEM_LIMIT = 512 * 1024 * 1024

    def __init__(self, model_path: str = 'weights/facefix256.onnx',
                 alpha: float = 0.7, use_cuda: bool = True,
                 strict: bool = False, clock=time.monotonic):
        """Initialize FaceRepair.

        Args:
            model_path: Path to the ONNX model file
            alpha: Repair strength (0.0 = no repair/keep original,
                   1.0 = full repair output)
            use_cuda: If True, prefer CUDA execution provider. False = explicit
                CPU mode (batch tools); never an ERROR condition.
            strict: If True AND a CUDA device is visible but the CUDA EP failed
                to activate (real accident, e.g. CPU-only onnxruntime package
                shadowing onnxruntime-gpu), raise at construction so the startup
                readiness/death-restart chain catches it. Default False keeps the
                live stream running (repair latched off + one ERROR alarm).
            clock: injectable monotonic clock (retry rate-limit), overridable in
                deterministic CPU-only tests — never sleep-based.
        """
        sess_options = ort.SessionOptions()
        sess_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        # 2026-12-14 真根因修复（autoplan 七轮终审，真机三方复现，推翻原
        # G7 定案）：onnxruntime 的 providers 列表元素只接受「字符串」或
        # 「(provider_name, options_dict) 元组」。此前（64901b14 起）传的是
        # 裸 dict {'device': 'CUDAExecutionProvider', ...}；f7da0793 仅把键
        # 'provider' 改成 'device'，结构仍非法——ORT 不抛异常，只打印
        # "EP Error 'providers' values must be either strings or (string,
        # dict) tuples" 后整体静默回退 CPUExecutionProvider，GPEN 每帧全 CPU
        # 推理（runtime312/ORT1.26 实测 59ms vs CUDA 6.5ms，约 9.2×），
        # 即「启动即卡 / CPU 90% / 帧率不达标」的共同根因。
        # 正确形态=元组；CUDA option 键必须是 device_id（'provider'/'device'
        # 均为非法语义键）。元组是 ORT 错误信息自身点名的长期合法形态，版本
        # 下限远早于现存 onnxruntime-gpu；未知/缺失 EP 时优雅回退 CPU 不抛。
        # arena 固定上限 + kSameAsRequested（50 帧 IOBinding 零分配失败、
        # 22min 实拍背书）保留，抑制启动期 arena cudaMalloc 扩张与 torch
        # 并发的 WDDM 挂起窗口。
        if use_cuda:
            providers = [
                ('CUDAExecutionProvider', {
                    'device_id': 0,
                    'arena_extend_strategy': 'kSameAsRequested',
                    'gpu_mem_limit': self.CUDA_GPU_MEM_LIMIT,
                }),
                'CPUExecutionProvider',
            ]
        else:
            providers = ['CPUExecutionProvider']

        self._session = ort.InferenceSession(
            model_path, sess_options=sess_options, providers=providers
        )
        self._input_name = self._session.get_inputs()[0].name
        self._output_name = self._session.get_outputs()[0].name
        self._alpha = alpha
        self._strict = bool(strict)
        self._clock = clock

        # ---- 三态单主状态机（autoplan Eng F1[High]，所有判定状态归 FaceRepair）----
        # cuda_available：torch 是否看得到 GPU（区分"本机本无 GPU" vs "有 GPU 却
        # 回退"）。在 InferenceSession 之前 ORT 是否提供 CUDA EP 也一并记录。
        self.cuda_available = bool(torch.cuda.is_available())
        self.ep_offered = ('CUDAExecutionProvider'
                           in ort.get_available_providers())
        self.provider_active = self._session.get_providers()[0]
        # repair_available：构造期一次性锁存、此后只读——渲染线程永不写。
        # 回答"CUDA EP 到底有没有激活"（不可恢复的启动期事故→门控/告警）；
        # 区别于运行期 IOBinding 瞬态（可限速自愈，见 _inline_*）。
        self.repair_available = (
            self.provider_active == 'CUDAExecutionProvider') if use_cuda else False
        # ok / inactive_accident(有 GPU 但 EP 没激活=事故) /
        # unavailable_expected(本机无 GPU=预期) / explicit_cpu(use_cuda=False)
        if not use_cuda:
            self.ep_state = 'explicit_cpu'
        elif self.repair_available:
            self.ep_state = 'ok'
        elif self.cuda_available:
            self.ep_state = 'inactive_accident'
        else:
            self.ep_state = 'unavailable_expected'

        # GPU-inline IOBinding state。
        self._io = None
        self.gpu_inline_ready = False
        # 运行期瞬态（仅渲染线程读写）：失败计数/限速窗口/永久停用。
        self._inline_fail_count = 0
        self._inline_retry_at = 0.0
        self._inline_dead = False  # 连续 RETRY_MAX_FAILS 次→本进程停用

        print(f"[FaceRepair] Model loaded: {model_path}")
        print(f"[FaceRepair] Provider: {self.provider_active}")
        if self.ep_state == 'inactive_accident':
            # 有 GPU（torch 健康、gen/gaze 图正常）唯独 ORT CUDA EP 没激活——
            # 典型为装错 CPU 版 onnxruntime 覆盖共享包目录。修复将被锁存为关
            # （不逐帧跑 59ms CPU），直播不中断、仅不锐化；主进程 15s 常驻
            # /status tick 据此发一次 ERROR 并在 webui 亮红横幅（非仅 print）。
            print(f"[FaceRepair] ERROR: CUDA 设备可见但 CUDA EP 未激活"
                  f"（实际 {self.provider_active}；torch.cuda={self.cuda_available}, "
                  f"ort_offered={self.ep_offered}）——人脸修复已停用（不会 CPU 卡顿）。"
                  "常见原因：onnxruntime(CPU) 覆盖了 onnxruntime-gpu；检查安装。")
            if self._strict:
                raise RuntimeError(
                    "REALFACE_REPAIR_STRICT: CUDA 设备可见但 ORT CUDA EP 未激活"
                    f"（active={self.provider_active}）")
        elif self.ep_state == 'unavailable_expected':
            print("[FaceRepair] 未检测到 CUDA 设备——人脸修复按预期停用（info，非事故）")
        print(f"[FaceRepair] Alpha (repair strength): {alpha}")
        print(self.selfcheck_line())

    def selfcheck_line(self) -> str:
        """单行机读哨兵；RUNBOOK / Scripts 冒烟 / /status 共用同一数据源。"""
        import json
        payload = {
            "ort_version": ort.__version__,
            "torch_cuda": self.cuda_available,
            "ort_ep_offered": self.ep_offered,
            "gpu_mem_limit": (self.CUDA_GPU_MEM_LIMIT
                              if self.ep_state != 'explicit_cpu' else None),
            "provider": self.provider_active,
            "ep_state": self.ep_state,
            "repair_available": self.repair_available,
            "iobinding_active": self.gpu_inline_ready,
            "gpu_inline_failed": self._inline_fail_count,
        }
        return "[FACE_REPAIR_SELFCHECK] " + json.dumps(
            payload, ensure_ascii=False, sort_keys=True)

    # ------------------------------------------------------------------
    # Warmup / GPU-inline setup
    # ------------------------------------------------------------------

    def warmup(self):
        """Burn lazy CUDA init on the GPU-inline path.

        2026-12-14 fail-safe（Eng F1/F3）：仅当构造期 CUDA EP 确实激活
        （repair_available=True）才预热。EP 未激活时**整段跳过**——不跑 numpy
        CPU repair（省 ~180ms）、不做 IOBinding GPU 探针，逐帧零尝试零打印。
        warmup 的 IOBinding 探针失败也**不得回写 repair_available**（它是构造期
        只读锁存；探针失败只影响 gpu_inline_ready，留待渲染路径限速自愈）。
        """
        if not self.repair_available:
            print(f"[FaceRepair] Warmup skipped (ep_state={self.ep_state})")
            return
        dummy_gpu = torch.zeros(3, 256, 256, dtype=torch.uint8, device='cuda')
        # 3 次推理：arena 在恒定尺寸下尽快到达稳态，cudaMalloc 收敛在启动期，
        # 之后 run_with_iobinding 复用已分配块（消除启动期并发分配挂起窗口）。
        for _ in range(3):
            _ = self.repair_gpu(dummy_gpu)
        print(f"[FaceRepair] GPU-inline IOBinding: "
              f"{'active' if self.gpu_inline_ready else 'unavailable'}")
        print(self.selfcheck_line())
        print("[FaceRepair] Warmup complete")

    def _try_setup_gpu_inline(self):
        """Create a FRESH IOBinding object and mark ready. Raises on failure.

        必须新建 io_binding()：旧对象绑定的是上帧已释放 torch 张量的 data_ptr
        （悬空地址），复用有解引用陈旧显存风险（Eng F3）。
        """
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA not available")
        self._io = self._session.io_binding()
        self.gpu_inline_ready = True

    # ------------------------------------------------------------------
    # GPU-inline path
    # ------------------------------------------------------------------

    def repair_gpu(self, gpu_chw_bgr: torch.Tensor) -> torch.Tensor:
        """Repair a (3, 256, 256) uint8 BGR tensor without leaving the GPU.

        Args:
            gpu_chw_bgr: uint8 BGR image in CHW layout on any device.

        Returns:
            Repaired (3, 256, 256) uint8 BGR tensor. Device is GPU on the
            inline path, CPU on the fallback path — callers must treat it
            as device-agnostic.
        """
        # 构造期 EP 未激活 / 运行期连续失败已永久停用 → 直出，零尝试零打印。
        if (not self.repair_available) or self._inline_dead:
            return gpu_chw_bgr
        now = self._clock()
        if not self.gpu_inline_ready:
            if now < self._inline_retry_at:
                return gpu_chw_bgr  # 限速窗内，零尝试零打印
            try:
                self._try_setup_gpu_inline()
            except Exception as e:
                self._note_inline_failure(e)
                return gpu_chw_bgr
        try:
            return self._repair_via_iobinding(gpu_chw_bgr)
        except Exception as e:
            self._note_inline_failure(e)
            return gpu_chw_bgr  # 本帧直出，绝不回退 59ms CPU 推理

    def _note_inline_failure(self, exc: Exception) -> None:
        """记录一次 IOBinding 瞬态失败：限速窗 + 计数 + 封顶永久停用。

        只动渲染线程私有状态，绝不回写构造期只读锁存 repair_available；
        fail_count 仅作观测/计数，不触发 alarm（避免长播抖动期误报事故）。
        """
        now = self._clock()
        self._inline_fail_count += 1
        self.gpu_inline_ready = False
        self._io = None
        self._inline_retry_at = now + self.RETRY_INTERVAL_S
        if self._inline_fail_count <= self.RETRY_MAX_FAILS:
            print(f"[FaceRepair] GPU-inline 瞬态失败 #{self._inline_fail_count}"
                  f"（本帧直出未修复，{self.RETRY_INTERVAL_S:.0f}s 后限速重试）: "
                  f"{type(exc).__name__}: {exc}")
        if self._inline_fail_count >= self.RETRY_MAX_FAILS and not self._inline_dead:
            self._inline_dead = True
            print(f"[FaceRepair] GPU-inline 连续 {self._inline_fail_count} 次失败"
                  "——本进程永久停用人脸修复（交看门狗/自动重拉恢复），不再重试")

    def _repair_via_iobinding(self, gpu_chw_bgr: torch.Tensor) -> torch.Tensor:
        """Zero-copy GPU inference: input AND output are torch GPU memory.

        Note: we deliberately do NOT use OrtValue/dlpack here — OrtValue's
        dlpack capsule can be consumed only once, and get_outputs() returns
        the same OrtValue every frame. Binding torch-allocated GPU buffers
        by data_ptr avoids that entirely.
        """
        # ORT runs on its own stream: make sure pending torch kernels that
        # produced gpu_chw_bgr are complete before ORT reads the memory.
        torch.cuda.synchronize()

        # uint8 BGR CHW -> fp32 RGB NCHW in [-1, 1]
        x = (gpu_chw_bgr.float() / 127.5 - 1.0).flip(0).unsqueeze(0).contiguous()
        # Output tensor owned by torch; ORT writes directly into its memory.
        out = torch.empty((1, 3, 256, 256), dtype=torch.float32, device=x.device)

        self._io.bind_input(
            self._input_name,
            'cuda', 0,
            np.float32,
            list(x.shape),
            x.data_ptr(),   # zero copy: torch GPU memory shared with ORT
        )
        self._io.bind_output(
            self._output_name,
            'cuda', 0,
            np.float32,
            list(out.shape),
            out.data_ptr(),
        )
        self._session.run_with_iobinding(self._io)

        y = out[0]  # (3,256,256) RGB fp32, torch tensor
        y = ((y * 0.5 + 0.5) * 255.0).round().clamp_(0, 255).to(torch.uint8).flip(0)  # BGR

        if self._alpha < 1.0:
            y = (y.float() * self._alpha
                 + gpu_chw_bgr.float() * (1.0 - self._alpha)).round().to(torch.uint8)

        return y.contiguous()

    # ------------------------------------------------------------------
    # Legacy CPU path
    # ------------------------------------------------------------------

    def repair(self, frame_bgr: np.ndarray) -> np.ndarray:
        """Repair a 256x256 rendered face image (CPU numpy path).

        Args:
            frame_bgr: Input frame (256, 256, 3) BGR uint8

        Returns:
            Repaired frame (256, 256, 3) BGR uint8
        """
        # BGR → RGB, normalize to [-1, 1]
        img_t = (frame_bgr[..., ::-1].astype(np.float32) / 255.0 - 0.5) / 0.5
        # HWC → NCHW
        img_t = img_t.transpose(2, 0, 1)[np.newaxis, ...]

        # Run inference
        ort_out = self._session.run(None, {self._input_name: img_t})[0]

        # NCHW → HWC, RGB → BGR, denormalize to [0, 255]
        out = (ort_out[0].transpose(1, 2, 0)[..., ::-1] * 0.5 + 0.5) * 255.0
        repaired = np.clip(out, 0, 255).astype(np.uint8)

        # Alpha blending with original
        if self._alpha < 1.0:
            repaired = cv2.addWeighted(repaired, self._alpha, frame_bgr, 1.0 - self._alpha, 0.0)

        return repaired
