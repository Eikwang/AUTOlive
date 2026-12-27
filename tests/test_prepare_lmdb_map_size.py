# -*- coding: utf-8 -*-
"""守卫: realface prepare_lmdb 动态 map_size 估算 + MapFullError 防御（AUTO-17, 2026-12-27）。

背景: prepare_lmdb.py 曾用 `lmdb.open(out, map_size=1024**4)` 写出端固定 1TB
map_size——Windows 下 LMDB 把 data.mdb 预分配到完整 map_size, 实际数据远小于此,
曾撑爆用户磁盘。本守卫锁:

1. 估算口径——小样本输入 map_size 合理非 1TB (≥128MB 下限、= 公式值);
   大输入余量充足 (主口径=总帧数×抽样实测 JPEG 帧大小×1.5;
   回退口径=源 mp4 总大小×4);
2. MapFullError 防御——写满时转明确 RuntimeError (含扩容建议, 不静默截断),
   未提交事务无残留数据。

口径来源: prepare_feature_lmdb._estimate_map_size 既有先例 (50% 余量+128MB 下限)。
"""
import os
import sys
import types
from pathlib import Path

import pytest

lmdb = pytest.importorskip("lmdb", reason="环境缺项: 需要 lmdb")

try:
    import cv2  # noqa: F401
    HAS_CV2 = True
except ImportError:
    # 无 cv2 环境下的守卫降级: 注入抛错 stub, 估算器应捕获并走 mp4 回退口径
    _stub = types.ModuleType("cv2")

    def _no_capture(*args, **kwargs):
        raise RuntimeError("cv2 stub: 无 cv2 环境, 估算器应回退 mp4 口径")

    _stub.VideoCapture = _no_capture
    _stub.CAP_PROP_FRAME_COUNT = 7
    _stub.cvtColor = _no_capture
    sys.modules.setdefault("cv2", _stub)
    HAS_CV2 = False

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "realface"))

from data_preprocess.data_preprocess_for_train import prepare_lmdb as pl  # noqa: E402

MIN_MAP_SIZE = 128 * 1024 * 1024
ONE_TB = 1024 ** 4


def _make_video_dir(tmp_path, sizes):
    d = tmp_path / "split_5s_video"
    d.mkdir()
    for i, size in enumerate(sizes):
        (d / f"vid{i:03d}.mp4").write_bytes(b"\x00" * size)
    return d


class TestEstimateMapSize:
    def test_small_input_not_1tb_and_meets_formula(self, tmp_path):
        """小样本: map_size 合理 (非 1TB), = 回退口径公式值, ≥128MB 下限。"""
        d = _make_video_dir(tmp_path, [1024, 2048, 512])
        # 无 cv2 / 元数据不可用 → 回退口径: sum(mp4)×4 = 3.5KB×4 ≪ 128MB 下限
        size = pl._estimate_map_size(str(d), ["vid000", "vid001", "vid002"])
        assert size == MIN_MAP_SIZE
        assert 0 < size < ONE_TB

    def test_large_input_margin_sufficient(self, tmp_path):
        """大输入: 余量充足 = 源数据×4 (回退口径), 远小于 1TB。"""
        d = _make_video_dir(tmp_path, [64 * 1024 * 1024])
        size = pl._estimate_map_size(str(d), ["vid000"])
        assert size == 64 * 1024 * 1024 * 4
        assert size < ONE_TB

    def test_primary_caliber_frames_times_sampled_bytes(self, tmp_path):
        """主口径: 元数据总帧数 × 抽样实测 JPEG 帧大小 × 1.5 余量 (注入探针)。"""
        d = _make_video_dir(tmp_path, [1024, 1024])
        size = pl._estimate_map_size(
            str(d), ["vid000", "vid001"],
            frame_counter=lambda paths: 100_000,
            frame_sampler=lambda video_dir, names: 20_000.0,
        )
        assert size == int(100_000 * 20_000 * 1.5)
        assert size < ONE_TB

    def test_primary_falls_back_when_metadata_missing(self, tmp_path):
        """元数据/抽样不可用 (None) → 回退 mp4 总大小×4, 不抛异常。"""
        d = _make_video_dir(tmp_path, [32 * 1024 * 1024])
        size = pl._estimate_map_size(
            str(d), ["vid000"],
            frame_counter=lambda paths: None,
            frame_sampler=lambda video_dir, names: None,
        )
        assert size == 32 * 1024 * 1024 * 4

    def test_real_probe_tolerates_garbage_video(self, tmp_path):
        """真实探针 (无注入): 垃圾字节 mp4 打不开时走回退, 不抛异常且非 1TB。"""
        d = _make_video_dir(tmp_path, [8192])
        size = pl._estimate_map_size(str(d), ["vid000"])
        assert size == MIN_MAP_SIZE
        assert size < ONE_TB


class TestMapFullDefense:
    def test_map_full_raises_runtime_with_guidance(self, tmp_path):
        """写满 → 明确 RuntimeError (非静默 lmdb.MapFullError), 含扩容建议。"""
        env = lmdb.open(str(tmp_path / "out"), map_size=64 * 1024, readahead=False)
        txn = env.begin(write=True)
        results = [
            (i, {"img": [b"x" * 4096] * 20}, f"vid{i:03d}") for i in range(10)
        ]
        with pytest.raises(RuntimeError) as exc:
            pl._fill_lmdb_guarded(txn, len(results), iter(results),
                                  64 * 1024, str(tmp_path / "out"), 1.0)
        env.close()
        msg = str(exc.value)
        assert "MapFullError" in msg or "写满" in msg
        assert "--map_size_scale" in msg
        assert "不会静默截断" in msg

    def test_map_full_leaves_no_partial_data(self, tmp_path):
        """MapFullError 中止后未提交事务回滚: 库内无残留条目 (不静默截断)。"""
        out = tmp_path / "out"
        env = lmdb.open(str(out), map_size=64 * 1024, readahead=False)
        txn = env.begin(write=True)
        results = [
            (i, {"img": [b"x" * 4096] * 20}, f"vid{i:03d}") for i in range(10)
        ]
        with pytest.raises(RuntimeError):
            pl._fill_lmdb_guarded(txn, len(results), iter(results),
                                  64 * 1024, str(out), 1.0)
        # 事务已坏 (MDB_BAD_TXN)，只能 abort；abort 后无残留条目（不静默截断）
        txn.abort()
        stat = env.stat()
        env.close()
        assert stat["entries"] == 0

    def test_normal_write_within_map(self, tmp_path):
        """对照: 余量充足时正常写全 (length 键 + 每视频帧数 + 全部帧)。"""
        out = tmp_path / "out"
        env = lmdb.open(str(out), map_size=MIN_MAP_SIZE, readahead=False)
        txn = env.begin(write=True)
        frames = [b"y" * 100] * 5
        results = [(i, {"img": frames}, f"vid{i:03d}") for i in range(3)]
        pl._write_txn_content(txn, len(results), iter(results))
        txn.commit()
        stat = env.stat()
        env.close()
        assert stat["entries"] == 1 + 3 + 3 * 5  # length + 每视频 length + 帧


@pytest.mark.integration
class TestPrepareLmdbSmoke:
    @pytest.mark.skipif(not HAS_CV2, reason="环境缺项: 装机产物不入库 (需 cv2 造样视频)")
    def test_small_sample_prepare_output_bounded(self, tmp_path, capsys):
        """小样本冒烟: 真实跑 prepare_data。Windows 下 data.mdb 预分配到完整
        map_size，故守卫口径 = map_size 有界且按真实输入估算：
        产出 ≤ 估算 map_size（小样本命中 128MB 下限，对齐 feature LMDB 先例）、
        ≪ 1TB、键数齐全、打印的估算值有界。"""
        import cv2
        import numpy as np

        base = tmp_path / "HDTF"
        video_dir = base / "split_5s_video"
        video_dir.mkdir(parents=True)
        mp4_total = 0
        for i in range(2):
            path = str(video_dir / f"smoke{i}.mp4")
            writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), 5, (64, 64))
            assert writer.isOpened()
            frame = np.full((64, 64, 3), i * 30 + 10, dtype=np.uint8)
            for _ in range(10):
                writer.write(frame)
            writer.release()
            mp4_total += os.path.getsize(path)
            assert mp4_total > 0

        out = str(tmp_path / "lmdb_out")
        pl.prepare_data(str(base), out, n_worker=2, chunksize=2)

        captured = capsys.readouterr().out
        assert "LMDB map_size" in captured
        mb = float(captured.split("LMDB map_size:")[1].split("MB")[0])
        assert 0 < mb <= MIN_MAP_SIZE / 1024 / 1024

        data_mdb = Path(out) / "data.mdb"
        assert data_mdb.exists()
        out_size = data_mdb.stat().st_size
        env = lmdb.open(out, readonly=True, lock=False)
        entries = env.stat()["entries"]
        env.close()
        # 2 视频 × 10 帧 + 2 每视频 length + 1 总 length
        assert entries == 23
        assert 0 < out_size <= MIN_MAP_SIZE
        assert out_size < ONE_TB
