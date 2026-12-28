# -*- coding: utf-8 -*-
"""守卫: realface 预处理硬件定档 + 调度放宽 (AUTO-18, 2026-12-27)。

背景 (2026-12 用户证实): 此前电脑 CPU 硬件损坏, 训练/预处理频繁崩溃被误判为
代码问题, run_preprocess.py 由此引入 Windows spawn Pool 钳制 (并行度强制 1)。
换硬件后从未复现——钳制移除, 保留防御性后路 AUTO_PREPROCESS_LEGACY_SERIAL=1
一键恢复旧串行行为。本守卫锁:

1. 硬件档位探测——低/中/高定档正确, 覆盖显式指定;
2. worker 解析——auto 按核数定, 封顶不超核, 旧显式参数路径保留,
   legacy 开关恢复旧串行 (Windows spawn 步骤并行度=1);
3. GPU 回退——无 GPU 时检测/推理步骤自动回退 CPU, 不崩;
4. 分割无损——视频分割段数与音频段数对齐, 重编码模式帧数精确守恒。

口径来源: reports/AUTO-18.md 调查批 (A+B 级方案, 用户 2026-12-27 批准实施)。
"""
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "realface"))

from data_preprocess.data_preprocess_for_train import hw_profile  # noqa: E402
from data_preprocess.data_preprocess_for_train import run_preprocess as rp  # noqa: E402


def _hw(cpu=8, ram=16.0, gpu=True, vram=8.0):
    return {"cpu": cpu, "ram_gb": ram, "gpu": gpu, "gpu_name": "X" if gpu else None,
            "vram_gb": vram if gpu else None}


class TestTierDetection:
    def test_no_gpu_is_low(self):
        """无 GPU 一律 low 档 (GPU 步骤回退 CPU)。"""
        assert hw_profile.resolve_tier(_hw(gpu=False)) == "low"

    def test_low_end_cpu_is_low(self):
        assert hw_profile.resolve_tier(_hw(cpu=4, gpu=True, vram=6.0)) == "low"

    def test_workstation_is_high(self):
        hw = _hw(cpu=20, ram=64.0, gpu=True, vram=16.0)
        assert hw_profile.resolve_tier(hw) == "high"

    def test_mid_tier(self):
        assert hw_profile.resolve_tier(_hw(cpu=8, gpu=True, vram=8.0)) == "mid"

    def test_override_tier_wins(self):
        hw = _hw(cpu=20, ram=64.0, gpu=True, vram=16.0)
        assert hw_profile.resolve_tier(hw, override="low") == "low"
        assert hw_profile.resolve_tier(_hw(gpu=False), override="high") == "high"

    def test_invalid_override_raises(self):
        with pytest.raises(ValueError):
            hw_profile.resolve_tier(_hw(), override="ultra")


class TestProfileWorkers:
    def test_profile_monotonic_by_tier(self):
        """档位升, worker 不减 (低端机保底, 高端机吃满)。"""
        sizes = []
        for tier in ("low", "mid", "high"):
            p = hw_profile.resolve_profile(tier=tier, hw=_hw())
            sizes.append((p["cpu_workers"], p["io_workers"], p["gpu_batch"]))
        assert sizes[0] <= sizes[1] <= sizes[2]

    def test_workers_capped_by_cores(self):
        """worker 封顶不超核数-2 (留主进程/系统余量)。"""
        p = hw_profile.resolve_profile(tier="high", hw=_hw(cpu=6, vram=16.0))
        assert p["cpu_workers"] <= max(1, 6 - 2)
        assert p["io_workers"] <= max(1, 6 - 2)

    def test_no_gpu_profile_gpu_false(self):
        p = hw_profile.resolve_profile(tier="low", hw=_hw(gpu=False))
        assert p["gpu"] is False

    def test_overrides_pin_workers(self):
        p = hw_profile.resolve_profile(
            tier="high", hw=_hw(), overrides={"cpu_workers": 3, "io_workers": 2})
        assert p["cpu_workers"] == 3
        assert p["io_workers"] == 2

    def test_describe_mentions_tier_workers_gpu(self):
        p = hw_profile.resolve_profile(tier="high", hw=_hw(cpu=20, ram=64.0, vram=16.0))
        text = hw_profile.describe(p)
        assert "high" in text
        assert "worker" in text
        assert "GPU" in text


class TestLegacySerialSwitch:
    def test_env_off_by_default(self, monkeypatch):
        monkeypatch.delenv(hw_profile.LEGACY_SERIAL_ENV, raising=False)
        assert hw_profile.is_legacy_serial() is False

    def test_env_on_restores_serial(self, monkeypatch):
        monkeypatch.setenv(hw_profile.LEGACY_SERIAL_ENV, "1")
        assert hw_profile.is_legacy_serial() is True

    def test_legacy_clamps_windows_spawn_steps(self, monkeypatch):
        """legacy 开关: Windows spawn Pool 步骤 (1/6/7) 并行度回 1。"""
        monkeypatch.setenv(hw_profile.LEGACY_SERIAL_ENV, "1")
        profile = hw_profile.resolve_profile(tier="high", hw=_hw(cpu=20, vram=16.0))
        workers = rp._resolve_step_workers(profile, is_windows=True)
        for step_idx in (1, 6, 7):
            assert workers[step_idx] == 1, f"步骤 {step_idx} legacy 下应钳 1"

    def test_no_clamp_without_legacy(self, monkeypatch):
        """硬件故障期钳制已移除: 非 legacy 下 spawn 步骤按档位定并行度。"""
        monkeypatch.delenv(hw_profile.LEGACY_SERIAL_ENV, raising=False)
        profile = hw_profile.resolve_profile(tier="high", hw=_hw(cpu=20, vram=16.0))
        workers = rp._resolve_step_workers(profile, is_windows=True)
        assert workers[1] > 1
        assert workers[6] > 1
        assert workers[7] > 1


class TestGpuFallback:
    def test_resolve_device_falls_back_without_cuda(self):
        """无 GPU 机器: 设备解析回退 cpu, 不崩 (步骤 7 曾硬编码 cuda 必败)。"""
        import types
        stub = types.ModuleType("torch")
        stub.cuda = types.SimpleNamespace(is_available=lambda: False)
        with mock.patch.dict(sys.modules, {"torch": stub}):
            from data_preprocess.data_preprocess_for_train import extract_bbox as eb
            assert eb._resolve_device() == "cpu"

    def test_resolve_device_prefers_cuda(self):
        import types
        stub = types.ModuleType("torch")
        stub.cuda = types.SimpleNamespace(is_available=lambda: True)
        with mock.patch.dict(sys.modules, {"torch": stub}):
            from data_preprocess.data_preprocess_for_train import extract_bbox as eb
            assert eb._resolve_device() == "cuda"


class TestVideoSplit:
    @pytest.fixture(scope="class")
    def sample_video(self, tmp_path_factory):
        cv2 = pytest.importorskip("cv2", reason="需要 cv2 生成样例视频")
        ffmpeg = os.environ.get("AUTOLIVE_FFMPEG")
        if not ffmpeg:
            pytest.skip("环境无 ffmpeg 路径 (AUTOLIVE_FFMPEG), 跳过分割守卫")
        tmp = tmp_path_factory.mktemp("split")
        path = str(tmp / "src.mp4")
        w, h, fps, n = 64, 64, 25, 50
        vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
        for i in range(n):
            frame = np_full = (i * 5) % 255
            vw.write(__import__("numpy").full((h, w, 3), frame, dtype="uint8"))
        vw.release()
        return path, n, fps

    def _split_module(self):
        from data_preprocess.data_preprocess_for_train import split_HDTF_video as sv
        return sv

    def test_segment_count_matches_audio_convention(self, sample_video, tmp_path):
        """段数 = ceil(时长/5s), 命名 name#N.mp4 (与音频段约定对齐)。"""
        sv = self._split_module()
        path, n, fps = sample_video
        out = tmp_path / "out"
        segs = sv.split_video(path, duration=5, name="src", save_dir=str(out))
        duration = n / fps  # 2s → 1 段
        assert len(segs) == max(1, -(-int(duration * 100) // 500))
        assert all(os.path.basename(s).startswith("src#") for s in segs)

    def test_reencode_frame_exact(self, sample_video, tmp_path):
        """默认重编码模式: 各段帧数之和 == 源帧数 (无损切割, 帧精确)。"""
        sv = self._split_module()
        cv2 = pytest.importorskip("cv2")
        path, n, fps = sample_video
        out = tmp_path / "out_exact"
        segs = sv.split_video(path, duration=5, name="src", save_dir=str(out))
        total = 0
        for s in segs:
            cap = cv2.VideoCapture(str(s))
            total += int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            cap.release()
        assert total == n
