# -*- coding: utf-8 -*-
"""CPU-only 行为测试：FaceRepair 三态 fail-safe 与运行期限速 re-arm。

零 GPU、零模型文件依赖（monkeypatch ort.InferenceSession /
get_available_providers 与 torch.cuda），任何 CI 都执行——真机 EP 激活由
test_realface_face_repair_live.py 在有 GPU/模型时另测。

覆盖 autoplan Eng 义务：
- (b) inactive_accident：torch 见得到 GPU 但 ORT CUDA EP 未激活（装错 CPU 包）
  → repair_available False、warmup 零 session.run、repair_gpu 原样返回、
    零 io_binding、strict=True 构造期 raise；
- (a) unavailable_expected：本机无 GPU → info，strict 也不 raise；
- explicit_cpu：use_cuda=False 不 ERROR，numpy repair() 批处理路径仍可用；
- 运行期 re-arm：10s 限速窗 + 连续 3 次永久锁存，直出入参、不回写构造锁存、
  每次到期新建 io_binding，用注入时钟确定性验证（无 sleep）。
"""
import os
import sys

import numpy as np
import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REALFACE = os.path.join(BASE, "realface")
if REALFACE not in sys.path:
    sys.path.insert(0, REALFACE)

# T7b（2026-12-15）收集期豁免：本文件裸 import torch/onnxruntime + face_repair
# 链的 cv2 依赖——主环境缺省收集错误 → importorskip 整体跳过（须先于裸
# import）；RUNBOOK 守卫基线 runtime312 段为运行环境。
pytest.importorskip("cv2", reason="RealFace 域需要 cv2（主环境缺省，runtime312 运行）")
pytest.importorskip("torch", reason="RealFace 域需要 torch（主环境缺省，runtime312 运行）")
pytest.importorskip("onnxruntime", reason="RealFace 域需要 onnxruntime（主环境缺省，runtime312 运行）")

import torch  # noqa: E402
import onnxruntime as ort  # noqa: E402

from realtime_serve import face_repair as fr_mod  # noqa: E402
from realtime_serve.face_repair import FaceRepair  # noqa: E402


class FakeBinding:
    def __init__(self, session):
        self.session = session
        self.bind_inputs = 0
        self.bind_outputs = 0

    def bind_input(self, *a, **k):
        self.bind_inputs += 1

    def bind_output(self, *a, **k):
        self.bind_outputs += 1


class FakeSession:
    """记录调用并按配置模拟 ORT provider 落位与 IOBinding 行为。"""
    def __init__(self, model_path, sess_options=None, providers=None):
        self.providers_arg = providers
        self.run_calls = 0
        self.io_bindings = 0
        self.run_iobinding_calls = 0
        self.fail_run = False
        # 模拟 ORT：CUDA EP 在 available 列表里才激活；否则静默回退 CPU。
        names = [p if isinstance(p, str) else p[0] for p in providers]
        offered = getattr(self, "_offered", None)

    def set_active(self, active, offered):
        self._active = list(active)
        self._offered = list(offered)

    def get_providers(self):
        return list(self._active)

    def get_inputs(self):
        return [type("I", (), {"name": "input"})()]

    def get_outputs(self):
        return [type("O", (), {"name": "output"})()]

    def io_binding(self):
        self.io_bindings += 1
        return FakeBinding(self)

    def run_with_iobinding(self, io):
        self.run_iobinding_calls += 1
        if self.fail_run:
            raise RuntimeError("simulated ORT run failure")

    def run(self, *a, **k):
        self.run_calls += 1
        return [np.zeros((1, 3, 256, 256), dtype=np.float32)]


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


@pytest.fixture
def patched(monkeypatch):
    """装配可配置的假 ORT 会话与 torch.cuda 标志；返回控制句柄。"""
    state = {"active": ["CPUExecutionProvider"],
             "offered": ["CPUExecutionProvider"],
             "torch_cuda": False,
             "session": None}

    def fake_inference_session(model_path, sess_options=None, providers=None):
        s = FakeSession(model_path, sess_options, providers)
        s.set_active(state["active"], state["offered"])
        state["session"] = s
        return s

    monkeypatch.setattr(ort, "InferenceSession", fake_inference_session)
    monkeypatch.setattr(fr_mod.ort, "InferenceSession", fake_inference_session)
    monkeypatch.setattr(ort, "get_available_providers",
                        lambda: list(state["offered"]))
    monkeypatch.setattr(fr_mod.ort, "get_available_providers",
                        lambda: list(state["offered"]))
    monkeypatch.setattr(torch.cuda, "is_available", lambda: state["torch_cuda"])
    monkeypatch.setattr(fr_mod.torch.cuda, "is_available",
                        lambda: state["torch_cuda"])
    # re-arm 测试里无真实 GPU，synchronize 置空。
    monkeypatch.setattr(torch.cuda, "synchronize", lambda *a, **k: None)
    monkeypatch.setattr(fr_mod.torch.cuda, "synchronize", lambda *a, **k: None)
    return state


def _gpu_tensor_cpu_placeholder():
    # 无真实 GPU 时用 CPU 张量占位；re-arm 路径在 run_with_iobinding 处即抛，
    # 不触达真实设备。
    return torch.zeros((3, 256, 256), dtype=torch.uint8)


def test_state_b_gpu_present_but_ep_inactive_latches_off(patched):
    patched["torch_cuda"] = True
    patched["offered"] = ["CPUExecutionProvider"]  # 装错 CPU 包：无 CUDA EP
    patched["active"] = ["CPUExecutionProvider"]

    fr = FaceRepair(model_path="DUMMY", use_cuda=True)
    assert fr.ep_state == "inactive_accident"
    assert fr.repair_available is False
    assert fr.cuda_available is True

    # warmup 必须跳过：零 session.run、不做 io_binding
    fr.warmup()
    assert patched["session"].run_calls == 0
    assert patched["session"].io_bindings == 0
    assert fr.gpu_inline_ready is False

    # repair_gpu 原样返回入参，零 io_binding，不回退 CPU
    g = _gpu_tensor_cpu_placeholder()
    out = fr.repair_gpu(g)
    assert out is g
    assert patched["session"].io_bindings == 0


def test_state_b_strict_raises(patched):
    patched["torch_cuda"] = True
    patched["offered"] = ["CPUExecutionProvider"]
    patched["active"] = ["CPUExecutionProvider"]
    with pytest.raises(RuntimeError, match="CUDA EP"):
        FaceRepair(model_path="DUMMY", use_cuda=True, strict=True)


def test_state_a_no_gpu_is_expected_info_not_strict_error(patched):
    patched["torch_cuda"] = False
    patched["offered"] = ["CPUExecutionProvider"]
    patched["active"] = ["CPUExecutionProvider"]
    # 无 GPU 即使 strict 也不 raise（预期降级，非事故）
    fr = FaceRepair(model_path="DUMMY", use_cuda=True, strict=True)
    assert fr.ep_state == "unavailable_expected"
    assert fr.repair_available is False


def test_explicit_cpu_mode_keeps_numpy_repair_working(patched):
    patched["torch_cuda"] = True
    fr = FaceRepair(model_path="DUMMY", use_cuda=False)
    assert fr.ep_state == "explicit_cpu"
    assert fr.repair_available is False
    # 批处理工具走 numpy repair()，必须仍可用、不受 latch 门控
    out = fr.repair(np.zeros((256, 256, 3), dtype=np.uint8))
    assert out.shape[-1] == 3
    assert patched["session"].run_calls >= 1


def test_runtime_rearm_rate_limit_and_dead_latch(patched):
    patched["torch_cuda"] = True
    patched["offered"] = ["CUDAExecutionProvider", "CPUExecutionProvider"]
    patched["active"] = ["CUDAExecutionProvider", "CPUExecutionProvider"]

    clock = FakeClock()
    fr = FaceRepair(model_path="DUMMY", use_cuda=True, clock=clock)
    assert fr.repair_available is True and fr.ep_state == "ok"

    sess = patched["session"]
    sess.fail_run = True  # IOBinding run 每次都失败（模拟 OOM/GPU reset）
    g = _gpu_tensor_cpu_placeholder()

    # 第 1 次：尝试 setup + run → 失败，count=1，开窗
    assert fr.repair_gpu(g) is g
    assert fr._inline_fail_count == 1
    assert fr.gpu_inline_ready is False
    bindings_after_1 = sess.io_bindings

    # 限速窗内：直出，不重建 io_binding、不再 run
    assert fr.repair_gpu(g) is g
    assert fr.repair_gpu(g) is g
    assert sess.io_bindings == bindings_after_1
    assert sess.run_iobinding_calls == 1
    assert fr._inline_fail_count == 1  # 窗内不计新失败

    # 过窗 → 第 2 次尝试失败
    clock.advance(11)
    assert fr.repair_gpu(g) is g
    assert fr._inline_fail_count == 2
    assert sess.io_bindings == bindings_after_1 + 1

    # 窗内仍只直出
    assert fr.repair_gpu(g) is g
    assert fr._inline_fail_count == 2

    # 再过窗 → 第 3 次 → 永久停用
    clock.advance(11)
    assert fr.repair_gpu(g) is g
    assert fr._inline_fail_count == 3
    assert fr._inline_dead is True

    # 永久停用后：即使再过窗也不重建、不 run；构造锁存 repair_available 不被回写
    clock.advance(100)
    assert fr.repair_gpu(g) is g
    assert fr.repair_available is True  # 构造期只读锁存未被动
    assert sess.io_bindings == bindings_after_1 + 2
