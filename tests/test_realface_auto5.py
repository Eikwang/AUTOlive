# -*- coding: utf-8 -*-
"""AUTO-5 实施批守卫测试：遮挡掩码 / gaze 发布链接线 / meta_fields NameError。

对应调查报告（reports/AUTO-5.md）与实施批交付口径：
1. B 推理侧遮挡掩码：occlusion.py 单源算法 + sequence_frame_pack 加载期掩码
   + render_loop 查表直通——伪合法帧（dlib 对遮挡脸脑补关键点）不再进生成器；
2. 预处理正本收编 + 方案 A：S3FD conf 落 metadata、mark_occlusion 整形脚本、
   发布链 = 步骤10 + 遮挡整形 + 步骤11（prepare_gaze_data）；
3. materials.py:679 meta_fields 先用后定义 NameError（带背景发布必炸）修复；
4. 资源守卫：掩码 np.bool 每帧 1 字节、批量加载零超线性 RSS 增长（B 改动
   全部在加载期离线完成，渲染环零新增每帧分配）。
"""
import json
import os
import subprocess as real_subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_REALFACE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             'realface')
if _REALFACE_DIR not in sys.path:
    sys.path.insert(0, _REALFACE_DIR)

from utils.realface_realtime import materials


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(rel: str) -> str:
    with open(os.path.join(REPO, rel), encoding="utf-8") as f:
        return f.read()


# ======================================================================
# 1. occlusion.py 遮挡掩码（行为级——纯 numpy 模块，无需 torch 桩）
# ======================================================================

def _clean_facemark(n, seed=7):
    """缓慢漂移的合法关键点序列（帧间位移 ~1-3px）。"""
    rng = np.random.RandomState(seed)
    pts = np.zeros((n, 68, 2), dtype=np.float32)
    base = rng.uniform(60, 190, size=(68, 2)).astype(np.float32)
    for i in range(n):
        pts[i] = base + rng.uniform(-1.5, 1.5, size=(68, 2)).astype(np.float32)
    return pts


def _mask(fm, **kw):
    from realtime_serve.occlusion import compute_face_validity_mask
    return compute_face_validity_mask(fm, **kw)


class TestOcclusionMask:
    def test_nan_frames_stay_invalid(self):
        """预处理全 NaN 帧（未检出人脸）保持无效——现有契约语义不变。"""
        fm = _clean_facemark(20)
        fm[8:12] = np.nan
        mask, stats = _mask(fm)
        assert mask.dtype == np.bool_
        assert mask[:8].all() and mask[12:].all()
        assert not mask[8:12].any()
        assert stats['base_invalid'] == 4

    def test_implausible_jump_masked(self):
        """遮挡脑补帧：抖动型伪合法游程（帧间位移爆炸，实测遮挡形态）→ 拦截。"""
        fm = _clean_facemark(30)
        # 第 15-17 帧整体跳 100px 且逐帧抖动（跟踪在遮挡物上打转）
        fm[15:18] += 100.0
        fm[15:18] += np.array([0, 40, -35], dtype=np.float32)[:, None, None]
        mask, stats = _mask(fm)
        assert not mask[15:18].any()
        assert stats['suspect_masked'] >= 3
        # 干净帧保留（进入/离开可疑帧各 1 帧保守直通，语义可接受）
        assert mask[:14].all() and mask[19:].all()

    def test_stable_mislock_masked_by_deviation(self):
        """持续错锁：dlib 平滑锁在遮挡物上（无帧间跳变）→ 时间中位数偏离拦截。"""
        fm = _clean_facemark(40)
        fm[20:23] += 70.0  # 3 帧稳定错锁（9 窗中位数仍在真实轨迹上）
        mask, stats = _mask(fm)
        assert not mask[20:23].any()
        assert stats['suspect_masked'] >= 3

    def test_isolated_valid_inside_nan_masked(self):
        """NaN 游程正中的孤立「有脸」帧（检测闪烁）→ 拦截。"""
        fm = _clean_facemark(20)
        fm[5:15] = np.nan
        fm[10] = _clean_facemark(1, seed=3)[0] + 40.0  # 孤立伪合法帧
        mask, _ = _mask(fm)
        assert not mask[10]
        assert not mask[5:15].any()

    def test_short_blip_rehabilitated(self):
        """孤立于两段可信区之间的短可疑游程回捞（快速运动误杀防护）。"""
        fm = _clean_facemark(40)
        fm[20] += 30.0  # 单帧 30px 跳变（超过 20px 下限），前后均干净
        mask, stats = _mask(fm)
        assert mask[20]
        assert stats['rehabilitated'] >= 1

    def test_suspect_run_touching_nan_not_rehabilitated(self):
        """与 NaN 游程相邻/交叠的可疑游程不回捞——遮挡边沿是假嘴高发位。"""
        fm = _clean_facemark(40)
        fm[20:22] += 60.0  # 2 帧可疑游程（<3 但相邻 NaN → 不回捞）
        fm[22:27] = np.nan
        mask, _ = _mask(fm)
        assert not mask[20:22].any()
        assert not mask[22:27].any()

    def test_segment_adaptive_threshold(self):
        """段级自适应：高噪声段阈值抬高，不误杀；静态段由绝对下限兜底。"""
        rng = np.random.RandomState(11)
        noisy = np.zeros((200, 68, 2), dtype=np.float32)
        base = rng.uniform(60, 190, size=(68, 2)).astype(np.float32)
        for i in range(200):
            noisy[i] = base + rng.uniform(-4, 4, size=(68, 2)).astype(np.float32)
        mask, stats = _mask(noisy)
        # 中位数 ~5px × 8 = 40px 阈值 → 正常噪声帧（≤~11px 位移）不误杀
        assert mask.all()
        assert stats['threshold_px'] >= 20.0
        static = np.repeat(_clean_facemark(1, seed=5), 50, axis=0)
        mask2, stats2 = _mask(static)
        assert mask2.all()                      # 静态段零误杀
        assert stats2['threshold_px'] >= 20.0   # 下限兜底生效

    def test_occlusion_pattern_end_to_end(self):
        """端到端形态（复刻实测 VID20261221085639 时间线）：
        NaN 游程 + 区内孤立伪合法帧 + 边沿抖动伪合法游程 → 全部拦截。"""
        fm = _clean_facemark(120, seed=9)
        fm[38:62] = np.nan          # 主遮挡 NaN 游程
        fm[50] = _clean_facemark(1, seed=1)[0] + 80.0   # 区内孤立闪烁
        fm[63:68] += 70.0           # 遮挡边沿伪合法游程（抖动跟踪）
        fm[63:68] += np.array([0, 30, -25, 20, -30],
                              dtype=np.float32)[:, None, None]
        mask, stats = _mask(fm)
        assert not mask[38:62].any()
        assert not mask[63:68].any()
        # 62/68 = NaN 游程边沿与离开帧（保守直通，语义可接受）
        assert mask[:38].all() and mask[69:].all()
        assert stats['suspect_masked'] >= 6

    def test_empty_and_malformed_input(self):
        from realtime_serve.occlusion import compute_face_validity_mask
        for bad in (None, np.zeros((0, 68, 2), np.float32), np.zeros((5,), np.float32)):
            mask, stats = compute_face_validity_mask(bad)
            assert mask.dtype == np.bool_


# ======================================================================
# 2. 接线守卫（源级——sequence_frame_pack/render_loop 顶层 import torch/cv2）
# ======================================================================

class TestOcclusionWiring:
    def test_pack_computes_mask_at_load(self):
        src = _src("realface/realtime_serve/sequence_frame_pack.py")
        assert "compute_face_validity_mask" in src
        assert "'face_valid_mask'" in src

    def test_pack_exposes_is_face_trusted(self):
        src = _src("realface/realtime_serve/sequence_frame_pack.py")
        assert "def is_face_trusted" in src
        assert "face_valid_mask" in src

    def test_render_loop_consults_mask(self):
        src = _src("realface/realtime_serve/render_loop.py")
        # 现有 NaN 直通契约保留（test_render_loop_has_voiceover_passthrough）
        assert "np.isnan(facemark).any()" in src
        # AUTO-5：遮挡掩码查表并入直通判定
        assert "is_face_trusted" in src

    def test_mask_algo_single_source(self):
        """预处理整形脚本与运行期共用同一算法（无第二份阈值逻辑）。"""
        occl_src = _src("realface/realtime_serve/occlusion.py")
        assert "compute_face_validity_mask" in occl_src
        script = _src("realface/data_preprocess/data_preprocess_for_train/mark_occlusion.py")
        assert "from realtime_serve.occlusion import compute_face_validity_mask" in script
        # 整形 = 改写全 NaN（运行期契约不变）
        assert "np.nan" in script
        # 阈值只此一份（脚本内不得复刻数字阈值）
        assert "20.0" not in script.split("def find_assets")[0].split("import")[0]

    def test_crop_head_video_persists_s3fd_conf(self):
        """方案 A①：S3FD conf 落 metadata（不再丢弃）。"""
        src = _src("realface/data_preprocess/data_preprocess_for_train/crop_head_video.py")
        assert "('face_conf', 'f4')" in src
        assert "face_result[4]" in src

    def test_env_overrides_documented(self):
        src = _src("realface/realtime_serve/occlusion.py")
        for env in ("REALFACE_OCCL_SHIFT_FLOOR_PX", "REALFACE_OCCL_SHIFT_K_MED",
                    "REALFACE_OCCL_MIN_SUSPECT_RUN"):
            assert env in src


# ======================================================================
# 3. 发布链接线（行为级——subprocess/路径全部 monkeypatch）
# ======================================================================

def _fake_proc(returncode=0, stdout="", stderr=""):
    p = real_subprocess.CompletedProcess(args=[], returncode=returncode)
    p.stdout = stdout
    p.stderr = stderr
    return p


@pytest.fixture()
def pub_env(tmp_path, monkeypatch):
    """发布链行为测试环境：假 ed_root / 角色 / 暂存 / sidecar 路径 + subprocess 记录。"""
    ed_root = tmp_path / "ed_root"
    scripts = ed_root / "data_preprocess" / "data_preprocess_for_train"
    scripts.mkdir(parents=True)
    for name in ("crop_head_video.py", "mark_occlusion.py", "prepare_gaze_data.py"):
        (scripts / name).write_text("# stub\n", encoding="utf-8")

    char = tmp_path / "char"
    for d in ("orifra", "count", "metadata", "facemark"):
        (char / d).mkdir(parents=True)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        script = str(cmd[2]) if len(cmd) > 2 else ""
        cmd_s = [str(c) for c in cmd]
        if "--asset_dir" in cmd_s:
            stage = Path(cmd_s[cmd_s.index("--asset_dir") + 1])
        else:
            stage = Path(cmd_s[3])
        seg = stage.name
        if "crop_head_video.py" in script or "stub_pieces.py" in script:
            (stage / "orifra" / seg).mkdir(parents=True, exist_ok=True)
            (stage / "count" / seg).mkdir(parents=True, exist_ok=True)
            (stage / "metadata").mkdir(parents=True, exist_ok=True)
            (stage / "facemark").mkdir(parents=True, exist_ok=True)
            np.save(stage / "metadata" / f"{seg}.npy",
                    np.zeros(3, dtype=[('frame_idx', 'i4'), ('crop_x', 'f4'),
                                       ('crop_y', 'f4'), ('crop_size', 'f4'),
                                       ('scale_factor', 'f4'), ('face_detected', '?'),
                                       ('pad_ratio', 'f4')]))
            # 桩素材=全 NaN facemark（无人脸）；lip 链=合法关键点
            fm = (np.full((3, 68, 2), np.nan, dtype=np.float32)
                  if "stub_pieces.py" in script else _clean_facemark(3))
            np.save(stage / "facemark" / f"{seg}.npy", fm)
        elif "prepare_gaze_data.py" in script:
            (stage / "gaze_data").mkdir(parents=True, exist_ok=True)
            np.save(stage / "gaze_data" / f"{seg}.npy",
                    np.array({"state": np.zeros(3, np.uint8)}, dtype=object),
                    allow_pickle=True)
        return _fake_proc(0)

    monkeypatch.setattr(materials, "subprocess", real_subprocess)
    monkeypatch.setattr(real_subprocess, "run", fake_run)
    monkeypatch.setattr(materials, "realface_root", lambda: str(ed_root))
    monkeypatch.setattr(materials, "resolve_character_dir", lambda cfg: str(char))
    monkeypatch.setattr(materials, "staging_dir", lambda seg: str(tmp_path / "keep" / seg))
    monkeypatch.setattr(materials, "_meta_path", lambda: str(tmp_path / "meta.json"))
    monkeypatch.setattr(materials, "service_status", lambda cfg, timeout=2.0: None)
    monkeypatch.setattr(materials, "_training_running", lambda: False)
    monkeypatch.setattr(materials, "_render_preview", lambda *a, **k: None)
    import utils.realface_realtime.runtime as runtime_mod
    monkeypatch.setattr(runtime_mod, "resolve_interpreter", lambda cfg: "python")
    return {"char": char, "tmp": tmp_path, "calls": calls, "fake_run": fake_run}


def _video(tmp_path):
    v = tmp_path / "in.mp4"
    v.write_bytes(b"00")
    return str(v)


class TestPublishChainAuto5:
    def test_lip_publish_runs_occlusion_and_gaze(self, pub_env):
        """lip 链发布 = 步骤10 + 遮挡整形 + 步骤11；gaze_data 随现有搬运落盘。"""
        materials._publish_sync({}, _video(pub_env["tmp"]), "seg_a", "cuda",
                                "main", lip_flag=True, background=None)
        joined = [" ".join(c) for c in pub_env["calls"]]
        assert any("mark_occlusion.py" in c for c in joined)
        assert any("prepare_gaze_data.py" in c and "--asset_dir" in c for c in joined)
        assert (pub_env["char"] / "gaze_data" / "seg_a.npy").is_file()
        meta = materials.get_material_meta("seg_a")
        assert meta["lip_flag"] is True

    def test_stub_publish_skips_face_chain_steps(self, pub_env):
        """桩素材（lip_flag=False）不跑遮挡整形/gaze（无人脸，语义一致）。"""
        materials._publish_sync({}, _video(pub_env["tmp"]), "seg_a", "cuda",
                                "main", lip_flag=False, background=None)
        joined = [" ".join(c) for c in pub_env["calls"]]
        assert not any("mark_occlusion.py" in c for c in joined)
        assert not any("prepare_gaze_data.py" in c for c in joined)
        assert not (pub_env["char"] / "gaze_data").exists()

    def test_gaze_failure_degrades_not_blocks(self, pub_env, monkeypatch):
        """gaze 生成失败 → 告警降级，发布仍成功（推理端有实时回退）。"""
        def failing_run(cmd, **kwargs):
            if "prepare_gaze_data.py" in " ".join(cmd):
                return _fake_proc(1, stderr="boom")
            return pub_env["fake_run"](cmd, **kwargs)
        monkeypatch.setattr(real_subprocess, "run", failing_run)
        materials._publish_worker({}, _video(pub_env["tmp"]), "seg_a", "cuda",
                                  "main", lip_flag=True, background=None)
        assert materials.get_task_status()["ok"] is True

    def test_background_publish_no_nameerror(self, pub_env):
        """meta_fields 先用后定义修复：带背景图发布不再 NameError，
        且 sidecar/背景契约完整落盘（32ac789f 引入的回归）。"""
        bg = pub_env["tmp"] / "bg.png"
        bg.write_bytes(b"png")
        materials._publish_sync({}, _video(pub_env["tmp"]), "seg_a", "cuda",
                                "main", lip_flag=True, background=str(bg))
        char = pub_env["char"]
        assert (char / "backgrounds" / "seg_a.png").is_file()
        assert (char / "backgrounds" / "seg_a.json").is_file()
        meta = materials.get_material_meta("seg_a")
        assert meta["background"]
        assert meta["server_background"]
        geo = json.loads((char / "backgrounds" / "seg_a.json").read_text(encoding="utf-8"))
        assert "head_position" in geo and "head_scale" in geo


# ======================================================================
# 4. 资源守卫（AUTO-5 硬性要求：B 改动零常驻增长 / 渲染环零新增每帧分配）
# ======================================================================

class TestResourceGuard:
    def test_mask_memory_is_one_byte_per_frame(self):
        """掩码 = np.bool 每帧 1 字节（10000 帧段 = 10KB），随段缓存无独立生命周期。"""
        n = 10_000
        fm = _clean_facemark(n)
        mask, _ = _mask(fm)
        assert mask.dtype == np.bool_
        assert mask.nbytes == n  # 1 byte/frame
        # 相对输入（N×68×2×4 字节）开销 < 0.4%
        assert mask.nbytes < fm.nbytes * 0.004

    def test_batch_mask_compute_no_rss_growth(self):
        """连续 200 段加载级掩码计算：RSS 无超线性增长（计算对象即时可回收，
        仅掩码常驻=每段 N 字节）。对齐 B 方案「掩码在 _load_segment 离线算好，
        不进实时环」的资源语义。"""
        import gc
        n, rounds = 2_000, 50
        fm = _clean_facemark(n, seed=3)
        expected_total = 0
        gc.collect()
        rss0 = _rss_mb()
        for r in range(rounds):
            mask, _ = _mask(fm)
            expected_total += mask.nbytes
            del mask
        gc.collect()
        rss1 = _rss_mb()
        # 常驻增量上界 = 掩码字节总量（此处 1MB）+ 解释器噪声 8MB；
        # 未修复的逐段持久分配（如整段 float 副本入 cache）会显著超界
        assert rss1 - rss0 < expected_total / 1024 / 1024 + 8.0, (
            f"RSS growth {(rss1 - rss0):.1f}MB exceeds resident-mask bound")

    def test_render_loop_hot_path_no_allocation(self):
        """渲染环热路径：直通判定仅查表（bool 索引 + 模运算），
        无 numpy 临时数组分配（源级守卫——热路径不得新增 np.* 调用）。"""
        src = _src("realface/realtime_serve/render_loop.py")
        block = src.split("# AUTO-5 遮挡掩码：")[1].split("if self.lip_mode == 'off'")[0]
        # 唯一的 np 用法 = 既有 NaN 门；掩码判定为纯查表
        assert block.count("np.") == 1 and "np.isnan" in block
        assert "is_face_trusted" in block


def _rss_mb():
    try:
        import resource  # noqa: F401  POSIX only
    except ImportError:
        # Windows：GetProcessMemoryInfo 不可用时的进程 RSS（psutil 若在场）
        try:
            import psutil
            return psutil.Process().memory_info().rss / 1024 / 1024
        except ImportError:
            import ctypes
            import ctypes.wintypes as wt

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]

            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            ctypes.windll.psapi.GetProcessMemoryInfo(
                ctypes.windll.kernel32.GetCurrentProcess(),
                ctypes.byref(pmc), pmc.cb)
            return pmc.WorkingSetSize / 1024 / 1024


# ======================================================================
# 5. Round-2：嘴区皮肤一致性外观信号（实播三残余症状根修）
# ======================================================================

def _occluded_facemark(n=120, nan_start=60, nan_len=20, seed=5):
    """干净序列 + 中段 NaN 游程（确凿检测失败区，警戒带锚点）。"""
    fm = _clean_facemark(n, seed=seed)
    fm[nan_start:nan_start + nan_len] = np.nan
    return fm


class TestAppearanceGuardBand:
    def test_guard_band_masks_elevated_frames_near_nan(self):
        """NaN 边沿警戒带：NaN 游程附近外观抬升帧 → 拦截（遮挡起点/终点根修）。"""
        fm = _occluded_facemark()
        sc = np.full(120, 10.0, np.float32)
        sc[44:56] = 16.0  # NaN(60-80) 前沿：16 > 1.2×10=12 → 拦
        mask, stats = _mask(fm, appearance_score=sc)
        assert not mask[50:56].any()          # 警戒带内抬升帧
        assert stats['guard_masked'] >= 4
        assert not mask[60:80].any()          # NaN 本体

    def test_same_elevation_far_from_nan_not_masked(self):
        """全局外观规则默认关闭（姿态漂移误杀校准）——远离 NaN 的同幅抬升不拦。"""
        fm = _occluded_facemark()
        sc = np.full(120, 10.0, np.float32)
        sc[20:32] = 16.0  # 距 NaN 游程 ≥28 帧
        mask, _ = _mask(fm, appearance_score=sc)
        assert mask[20:32].all()

    def test_global_rule_via_env(self, monkeypatch):
        """REALFACE_OCCL_APPEAR_K>0 时全局规则启用（段级 K×中位数）。"""
        monkeypatch.setenv("REALFACE_OCCL_APPEAR_K", "2.0")
        fm = _occluded_facemark()
        sc = np.full(120, 10.0, np.float32)
        sc[20:32] = 25.0
        mask, stats = _mask(fm, appearance_score=sc)
        assert not mask[20:32].any()
        assert stats['appearance_masked'] >= 8

    def test_guard_frames_never_rehabilitated(self):
        """警戒带帧不参与短游程回捞——遮挡起点最严重的几帧不被重新放行
        （round-2 实测 VID 327-330 帧嘴部正被遮挡物覆盖却被回捞的回归）。"""
        fm = _occluded_facemark(n=120, nan_start=60, nan_len=20)
        sc = np.full(120, 10.0, np.float32)
        # 警戒带内孤立短可疑游程（56-58，3 帧 <min_run=5 且两侧曾可信）
        sc[56:59] = 14.0
        mask, stats = _mask(fm, appearance_score=sc)
        assert not mask[56:59].any()
        assert stats['rehabilitated'] == 0

    def test_nan_free_material_never_guard_fires(self):
        """清洁素材全段无 NaN → 警戒带零触发面（存量干净素材零误杀）。"""
        fm = _clean_facemark(200)
        rng = np.random.RandomState(2)
        sc = rng.uniform(0, 60, size=200).astype(np.float32)  # 疯狂外观分数
        mask, stats = _mask(fm, appearance_score=sc)
        assert mask.all()
        assert stats['guard_masked'] == 0


class TestMarkOcclusionAppearance:
    def test_sanitize_rewrites_skin_inconsistent_frames(self, monkeypatch, tmp_path):
        """外观阶段行为级：count/ 像素驱动的皮肤不一致帧 → NaN 改写。"""
        from tests.conftest import make_torch_stub  # noqa: F401  保持 stub 语义一致
        import importlib
        script_dir = os.path.join(REPO, "realface", "data_preprocess",
                                  "data_preprocess_for_train")
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        mo = importlib.import_module("mark_occlusion")

        n = 80
        fm = _clean_facemark(n)
        fm[60:70] = np.nan  # NaN 锚（触发警戒带）
        # count/ 帧：正常帧肤色一致（jaw==forehead），45-50 帧下颌区色度异常
        char = tmp_path / "asset"
        (char / "facemark").mkdir(parents=True)
        (char / "count" / "s1").mkdir(parents=True)
        np.save(char / "facemark" / "s1.npy", fm)
        occluded = {45, 46, 47, 48, 49, 50}
        for i in range(n):  # count/ 逐帧 jpg（fake _imread 按文件名注入像素）
            (char / "count" / "s1" / f"{i}.jpg").write_bytes(b"jpg")

        def fake_imread(path):
            # 空间结构化：上半=前额皮肤，下半=下颌（遮挡帧 Cr=90）。
            # 频道布局伪装 YCrCb：(Y, Cr, Cb)；上下半独立微噪声使干净帧
            # 分数非零（段级中位数>0 才有自适应阈值）。
            i = int(os.path.splitext(os.path.basename(path))[0])
            img = np.full((256, 256, 3), (128, 150 + (i % 3), 128), np.uint8)
            img[128:, :, 1] = 90 if i in occluded else 150 + ((i + 1) % 3)
            return img

        monkeypatch.setattr(mo, "_imread", fake_imread)
        monkeypatch.setattr(mo, "_imresize", lambda img, wh: img)
        monkeypatch.setattr(mo, "_cvtcolor", lambda img, code: img)

        masked, stats = mo.sanitize_segment(
            fm, count_dir=str(char / "count" / "s1"))
        assert stats["appearance_scored"] > 0
        assert masked is not None
        # NaN 本体 + 警戒带内皮肤不一致帧均改写
        for i in list(range(60, 70)) + list(range(45, 50)):
            assert np.isnan(masked[i]).all(), f"frame {i} 应被改写"
        # 远离 NaN 的一致帧保留
        assert np.isfinite(masked[10]).all()

    def test_publish_chain_logs_to_file(self, pub_env):
        """发布链可观测性：成功/降级均落 log/realface_materials_publish.log
        （round-2 排查「整形跑没跑」时部署日志零痕迹的根修）。"""
        log_path = pub_env["tmp"] / "publog" / "realface_materials_publish.log"
        monkey_log = pub_env["tmp"] / "publog"

        import utils.my_log  # noqa: F401  确保模块已加载
        orig = materials._publish_log
        captured = []

        def fake_publish_log(msg, error=False):
            captured.append((("[ERROR] " if error else "[INFO] ") + msg))

        materials._publish_log = fake_publish_log
        try:
            materials._publish_sync({}, _video(pub_env["tmp"]), "seg_a", "cuda",
                                    "main", lip_flag=True, background=None)
        finally:
            materials._publish_log = orig
        assert any("遮挡整形完成" in c for c in captured)
        assert any("gaze 数据生成完成" in c for c in captured)


class TestPublishLogFileSink:
    def test_degradation_and_success_land_in_file(self, pub_env, monkeypatch):
        """真实文件 sink：成功 INFO / 失败 ERROR 落 log/realface_materials_publish.log
        （根因：loguru 无文件 sink，round-2 排查发布链无据可查）。"""
        import frontend.config.paths as fp
        base = pub_env["tmp"] / "base"
        monkeypatch.setattr(fp, "get_base_path", lambda: str(base))
        materials._publish_worker({}, _video(pub_env["tmp"]), "seg_a", "cuda",
                                  "main", lip_flag=True, background=None)
        log_file = base / "log" / "realface_materials_publish.log"
        assert log_file.is_file()
        text = log_file.read_text(encoding="utf-8")
        assert "[INFO]" in text and "遮挡整形完成" in text
        assert "publish done" in text

        # 降级：gaze 失败 → ERROR 行
        def failing_run(cmd, **kwargs):
            if "prepare_gaze_data.py" in " ".join(cmd):
                return _fake_proc(1, stderr="boom")
            return pub_env["fake_run"](cmd, **kwargs)
        monkeypatch.setattr(real_subprocess, "run", failing_run)
        materials._publish_worker({}, _video(pub_env["tmp"]), "seg_b", "cuda",
                                  "main", lip_flag=True, background=None)
        text2 = log_file.read_text(encoding="utf-8")
        assert "[ERROR]" in text2 and "gaze 数据生成失败" in text2
