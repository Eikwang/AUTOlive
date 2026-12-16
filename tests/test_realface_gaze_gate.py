# -*- coding: utf-8 -*-
"""视线门阈值分离（T3a）+ 推送纪元释锁（T3b）守卫（2026-12-10 本批）。

T3a：`_gaze_allowed` 仅后 grace 门改 `_gaze_min_buffer`（REALFACE_GAZE_MIN_
BUFFER 注入默认 4；grace 清除条件维持 REPAIR_MIN_BUFFER=6；repair 门不动）
——段首脆弱区与句中 4-5 震荡不再关门（M2/M3 收敛）。
T3b：`process_full_audio` 推理段释放 `_push_lock`（纪元守卫五条钉死 +
`_infer_lock` 串行化 Eng F1 + F3 覆盖语义 + gzab 计数）——竞态守卫一律
事件/屏障驱动（Eng F6，禁 sleep 时序）。
"""
import os
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# realtime_serve 以 realface/ 为导入根（沿 test_choreo_t6_yield 的 sys.path 注入惯例）
_REALFACE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           'realface')
if _REALFACE_DIR not in sys.path:
    sys.path.insert(0, _REALFACE_DIR)


class _FakeTensor(list):
    """torch 桩下的最小张量替身（仅支撑 lip_all[0:_first] = lip0 赋值）。"""

    def __setitem__(self, idx, val):
        pass


def _render_loop_cls():
    """导入 RenderLoop：模块顶层依赖 cv2/torch——桩替换（t6_yield 同款）。
    T7b（2026-12-15）收口：stub 构造统一走 conftest 完备工厂（zeros 返回
    list 支持切片赋值=原 _FakeTensor 语义）——各文件私有 stub 形态不一
    （t6_yield 精简桩先行入 sys.modules → render_loop 缓存绑定不完备对象
    → 产品代码 torch.zeros AttributeError 偶发红）的根治；真 torch 在场
    （runtime312）时注入守卫不触发，无需 else 补属性分支。"""
    import sys
    import types
    from tests.conftest import make_torch_stub
    if 'cv2' not in sys.modules:
        sys.modules['cv2'] = types.ModuleType('cv2')
    if 'torch' not in sys.modules:
        sys.modules['torch'] = make_torch_stub()
    from realtime_serve.render_loop import RenderLoop
    return RenderLoop


def _gate_loop(depth: int, grace: int = 0):
    """T3a 装置：最小 `_gaze_allowed` 依赖（__new__ 手设属性，t6_yield 同款）。"""
    from realtime_serve.output_buffer import FrameBuffer
    RenderLoop = _render_loop_cls()
    rl = RenderLoop.__new__(RenderLoop)
    rl.gaze_mode = 'adaptive'
    rl.frame_buffer = FrameBuffer(capacity=16, reserve=5)
    rl._gaze_grace = grace
    rl._gaze_grace_max = 150
    rl._gaze_min_buffer = 4.0
    rl._gaze_gate_offs = 0
    for _ in range(depth):
        rl.frame_buffer.put(np.zeros((2, 2), dtype='uint8'))
    return rl


def _push_loop():
    """T3b 装置：__new__ + 手设推送路径所需属性（推理 monkeypatch，无模型）。"""
    RenderLoop = _render_loop_cls()
    rl = RenderLoop.__new__(RenderLoop)
    rl._push_lock = threading.Lock()
    rl._infer_lock = threading.Lock()
    rl._audio_lock = threading.Lock()
    rl._push_epoch = 0
    rl._push_inference_busy = False
    rl._abandoned_pushes = 0
    rl._debug_audio_chunks = 0
    rl.audio_processor = SimpleNamespace()   # truthy（仅判空）
    rl.model_manager = SimpleNamespace()     # truthy（仅判空）
    rl._lip_coeffs = None
    rl._audio_chunks = None
    rl._seg_chunk_total = 0
    rl._next_ready = False
    rl._next_lip_coeffs = None
    rl._next_audio_chunks = None
    rl._next_total = 0
    rl._next_tail_frames = 0
    rl._next_pcm_duration = 0.0
    rl.lip_mode = 'on'
    rl.LIP_CHUNK_FRAMES = 5
    rl._pending_frame_flush = False
    rl._pending_flush_reset_displayed = False
    rl._pending_flush_keep_seg = False
    return rl


def _res(T=10):
    """_infer_segment 返回形状：(lip_all, chunks, T, tail_frames, pcm_duration)。"""
    return ('lip_all', ['c'] * T, T, 2, 0.4)


# ------------------------------------------------------- T3a 视线门阈值分离

def test_adaptive_depth5_allowed_after_grace():
    """T3a 红绿：grace 清除后 depth=5 放行（旧实现 5<6 拒绝=段首 1-5 帧
    原生眼根因 M2）；gzoff 不计（放行）。"""
    rl = _gate_loop(depth=5)
    assert rl._gaze_allowed() is True
    assert rl._gaze_gate_offs == 0


def test_adaptive_depth3_denied_and_counted():
    """T3a：depth=3 仍拒绝（阈值之下不无限放行）；gzoff 计数。"""
    rl = _gate_loop(depth=3)
    assert rl._gaze_allowed() is False
    assert rl._gaze_gate_offs == 1


def test_repair_gate_depth5_still_denied():
    """T3a 语义分离：repair 门（REPAIR_MIN_BUFFER=6）在 depth=5 仍拒绝
    （GPEN +9ms/帧在低深度不可负担——性能保护语义不丢）。"""
    rl = _gate_loop(depth=5)
    rl.face_repair_mode = 'adaptive'  # __new__ 装置手设（t6_yield 同款惯例）
    assert rl._repair_allowed() is False
    rl.frame_buffer.put(np.zeros((2, 2), dtype='uint8'))
    assert rl._repair_allowed() is True   # depth 6 达标


def test_depth4_stable_release_across_frames():
    """Eng F5：depth=4 连续多帧放行稳定（3↔4 边界开关抖动不发生；单阈值
    语义 + gzoff 观测兜底，滞回双常量缓行）。"""
    rl = _gate_loop(depth=4)
    for _ in range(24):
        assert rl._gaze_allowed() is True
    assert rl._gaze_gate_offs == 0


def test_gaze_mode_off_not_counted():
    """T3c 口径：gaze_mode='off' 帧不计 gzoff（恒 False 会污染「增速趋零」
    观测信号——义务块钉死）。"""
    rl = _gate_loop(depth=0)
    rl.gaze_mode = 'off'
    for _ in range(5):
        assert rl._gaze_allowed() is False
    assert rl._gaze_gate_offs == 0


def test_env_default_anchor_source():
    """T3a：env 注入链源码锚定（REALFACE_GAZE_MIN_BUFFER 默认 4，对齐
    _env_float/REALFACE_MAINTAIN_INTERVAL_S 先例）；grace 清除条件维持 6。"""
    import inspect
    RenderLoop = _render_loop_cls()
    src = inspect.getsource(RenderLoop)
    assert "_env_float('REALFACE_GAZE_MIN_BUFFER', 4.0)" in src
    assert RenderLoop.REPAIR_MIN_BUFFER == 6


# ------------------------------------------------------- T3b 推送纪元释锁

def test_cold_epoch_mismatch_repacks_pending(monkeypatch):
    """③'：释锁窗口内并发 push 递增纪元 → 冷激活改存 pending（无损），gzab
    计数，不激活（Eng F6：事件驱动，无 sleep）。"""
    rl = _push_loop()
    monkeypatch.setattr(rl, '_segment_active', lambda: False)
    activated = []
    monkeypatch.setattr(rl, '_activate_segment', lambda *a: activated.append(a))

    def fake_infer(pcm, from_idle=False):
        rl._push_epoch += 1  # 模拟：窗口内并发 push B 赢得锁（纪元递增）
        return _res(T=10)

    monkeypatch.setattr(rl, '_infer_segment', fake_infer)
    rl.process_full_audio(np.zeros(8, dtype='float32'))
    assert rl._next_ready is True            # 改存 pending（无损）
    assert rl._next_total == 10
    assert rl._abandoned_pushes == 1         # gzab 计数
    assert activated == []                   # 未激活
    assert rl._push_inference_busy is False  # Eng F2：窗口退出恒清


def test_cold_epoch_mismatch_existing_pending_kept(monkeypatch):
    """Eng F3：纪元不匹配且已有 pending → 保留已存、丢弃本句（gzab 计数，
    覆盖语义=接受项）。"""
    rl = _push_loop()
    monkeypatch.setattr(rl, '_segment_active', lambda: False)
    rl._next_ready = True
    rl._next_total = 999  # 已存 pending 的标记
    activated = []
    monkeypatch.setattr(rl, '_activate_segment', lambda *a: activated.append(a))

    def fake_infer(pcm, from_idle=False):
        rl._push_epoch += 1
        return _res(T=10)

    monkeypatch.setattr(rl, '_infer_segment', fake_infer)
    rl.process_full_audio(np.zeros(8, dtype='float32'))
    assert rl._next_total == 999            # 已存 pending 保留（未覆盖）
    assert rl._abandoned_pushes == 1        # 本句丢弃计数
    assert activated == []


def test_immediate_epoch_mismatch_discards(monkeypatch):
    """immediate 声明式替换：纪元不匹配 → 丢弃本推理（并发推送方必已激活
    某段，无死 air）；先断语义在丢弃前已发生（_lip_coeffs 清空+flush staged，
    Eng C2 ②）。"""
    rl = _push_loop()
    monkeypatch.setattr(rl, '_segment_active', lambda: False)
    rl._lip_coeffs = object()  # 有旧段（先断会清空）
    activated = []
    monkeypatch.setattr(rl, '_activate_segment',
                        lambda *a, **k: activated.append(a))
    entered = threading.Event()

    def fake_prepare(pcm, from_idle=False):
        entered.set()
        rl._push_epoch += 1  # 窗口内并发 push 接管
        return ('mel', ['c'] * 10, 10, 2, 0.4)

    monkeypatch.setattr(rl, '_prepare_segment', fake_prepare)
    # 真实 torch 在场时 lip_all 为 (T,20) FloatTensor——fake 返回经现行 torch
    # 模块构造的同形状张量（桩形态 zeros→FakeTensor / 真形态 FloatTensor，
    # 两种形态下切片赋值均可；Eng F6：守卫不得依赖桩形态）。
    # T7b（2026-12-15）加固：torch 引用取时防御——conftest 收集期清理后
    # 主环境 sys.modules 可能无 torch 键（真实时序下 lambda 被调用时
    # KeyError=全量偶发红路径），缺失时回退 list 形态（fake_prepare 同款
    # ['c']*10 list 形态消费端已兼容）。
    def _fake_infer_lip(mel, s, e, T):
        _t = sys.modules.get("torch")
        if _t is not None and hasattr(_t, "zeros"):
            return _t.zeros(e - s, 20)
        return [[0.0] * 20 for _ in range(e - s)]
    monkeypatch.setattr(rl, '_infer_lip_chunk', _fake_infer_lip)
    rl.process_full_audio(np.zeros(8, dtype='float32'), immediate=True)
    assert entered.is_set()
    # T7b（2026-12-15）加固：epoch 不匹配的处置（先断清 _lip_coeffs/staged
    # flush/_abandoned_pushes 递增，render_loop.py:2250-2254）整体运行在
    # 后台推理线程——主线程此前的裸断言链=全量大序负载下竞速偶发红（单跑
    # 稳定绿）。有界等待弃置路径落地后再断全部三项（2s 上限，事件驱动
    # 同款先例=release.wait(2.0)），杜绝调度漂移。
    _gzab_deadline = time.monotonic() + 2.0
    while rl._abandoned_pushes < 1 and time.monotonic() < _gzab_deadline:
        time.sleep(0.01)
    assert rl._lip_coeffs is None            # 先断已发生（不受作废影响）
    assert rl._pending_frame_flush is True   # staged flush 已 stage
    assert rl._abandoned_pushes == 1
    assert activated == []


def test_inference_window_releases_push_lock(monkeypatch):
    """T3b 核心（M1 根修）：推理在途时 `_push_lock` 必须已释放——渲染线程
    帧头（_maybe_activate_pending）可完成。旧实现此处被整段推理阻塞 4-8 帧
    （逐句冻结根因）。Eng F6：事件驱动，无 sleep。"""
    rl = _push_loop()
    monkeypatch.setattr(rl, '_segment_active', lambda: False)
    entered = threading.Event()
    release = threading.Event()
    activated = []
    monkeypatch.setattr(rl, '_activate_segment', lambda *a: activated.append(a))

    def fake_infer(pcm, from_idle=False):
        entered.set()
        release.wait(2.0)  # 模拟整段推理时长（阻塞直至主线程验证完毕）
        return _res(T=10)

    monkeypatch.setattr(rl, '_infer_segment', fake_infer)
    done = {}

    def push():
        rl.process_full_audio(np.zeros(8, dtype='float32'))
        done['ok'] = True

    th = threading.Thread(target=push, daemon=True)
    th.start()
    assert entered.wait(2.0), '推理未开始'
    # 核心断言：推理在途期间主线程立即取得 _push_lock
    assert rl._push_lock.acquire(timeout=0.2), '推理窗口内 _push_lock 未释放'
    rl._push_lock.release()
    rl._maybe_activate_pending()  # 渲染线程帧头操作可完成（空 pending 即返）
    release.set()
    th.join(2.0)
    assert done.get('ok')
    assert len(activated) == 1               # 纪元未变 → 正常激活
    assert rl._push_inference_busy is False  # 窗口退出恒清


def test_stale_pending_activated_repacks(monkeypatch):
    """③：释锁窗口内渲染线程兑现了陈旧 pending（段态转活跃）→ 冷激活改存
    pending（不截断在播段）；gzab 不计（纪元未变，非作废）。"""
    rl = _push_loop()
    activated = []
    monkeypatch.setattr(rl, '_activate_segment', lambda *a: activated.append(a))

    def fake_infer(pcm, from_idle=False):
        # 渲染线程在窗口内激活 pending：段态转活跃
        monkeypatch.setattr(rl, '_segment_active', lambda: True)
        return _res(T=10)

    monkeypatch.setattr(rl, '_infer_segment', fake_infer)
    rl.process_full_audio(np.zeros(8, dtype='float32'))
    assert rl._next_ready is True            # 改存 pending
    assert rl._next_total == 10
    assert activated == []                   # 未直接激活（不截断在播段）
    assert rl._abandoned_pushes == 0         # 非作废（纪元未变）


def test_busy_flag_cleared_on_inference_exception(monkeypatch):
    """Eng F2 异常路径：推理异常 → busy 恒清（标志泄漏=维护静默饿死新形态，
    2am 排障主嫌疑）；异常向调用方传播（不吞）。"""
    rl = _push_loop()
    monkeypatch.setattr(rl, '_segment_active', lambda: False)

    def fake_infer(pcm, from_idle=False):
        raise RuntimeError('mock inference failure')

    monkeypatch.setattr(rl, '_infer_segment', fake_infer)
    with pytest.raises(RuntimeError):
        rl.process_full_audio(np.zeros(8, dtype='float32'))
    assert rl._push_inference_busy is False  # finally 恒清
    assert rl._abandoned_pushes == 0


def test_pending_path_epoch_mismatch_repacks(monkeypatch):
    """pending 路径（上段在播时推送）同样受纪元守卫：窗口内并发 push → 改存
    pending（无损）。"""
    rl = _push_loop()
    monkeypatch.setattr(rl, '_segment_active', lambda: True)  # 上段在播
    activated = []
    monkeypatch.setattr(rl, '_activate_segment', lambda *a: activated.append(a))
    monkeypatch.setattr(rl, '_infer_segment', lambda pcm: _bump_and_res(rl))

    def _bump_and_res(rl_):
        rl_._push_epoch += 1
        return _res(T=10)

    rl.process_full_audio(np.zeros(8, dtype='float32'))
    assert rl._next_ready is True
    assert rl._abandoned_pushes == 1
    assert activated == []


def test_inference_serialization_source_contract():
    """Eng F1 源码断言：`_infer_segment`/`_prepare_segment`/`_infer_lip_chunk`
    的全部调用点位于 `_inference_window` 或 `_infer_lock` 上下文（推理永不
    真并发；`_infer_segment` 方法体内的 `_prepare_segment` 委托豁免——其
    调用方已持锁）；FPS 行含 gzoff/gzab 观测位。"""
    import inspect
    import re
    RenderLoop = _render_loop_cls()
    src = inspect.getsource(RenderLoop)
    lines = src.splitlines()
    in_infer_segment_body = False
    for i, ln in enumerate(lines):
        if re.match(r'^\s*def (_infer_segment|_prepare_segment|_infer_lip_chunk)\(', ln):
            in_infer_segment_body = '_infer_segment(' in ln
            continue
        if in_infer_segment_body:
            if re.match(r'^ {4}\S', ln):
                in_infer_segment_body = False  # 同级方法/类边界 → 离开方法体
            else:
                continue  # 委托调用：调用方持锁
        if re.search(r'self\._(?:infer_segment|prepare_segment|infer_lip_chunk)\(', ln):
            window = '\n'.join(lines[max(0, i - 3):i + 2])
            assert ('_inference_window' in window or '_infer_lock' in window), (
                f"推理调用点未持锁（line {i + 1}）: {ln.strip()}")
    assert '" gzoff:{gzoff_n} gzab:{gzab_n}"' in src  # FPS 行观测位
