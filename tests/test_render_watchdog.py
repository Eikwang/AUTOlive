# -*- coding: utf-8 -*-
"""渲染心跳看门狗+eager 回退开关守卫（2026-12-14 实播五连败根修批 T1/T3）。

背景：渲染线程无声挂死于 C 扩展（CUDA graph replay/ORT）——Python 层全部
锁/队列/等待路径均有时限（排除法穷尽），torch CUDA 调用无超时面 → 唯一
止血面=进程级看门狗自杀（os._exit 52）+L3 守护重发（零观感）+前端死亡重拉。

本文件锁定：
- T1 看门狗结构面：计数器存在性/自战线程名/_run 循环递增接线/kill 动作
  （os._exit 码 52+WATCHDOG 诊断日志+faulthandler 栈打印）
- T3 eager 回退：REALFACE_FORCE_EAGER=1 时 Generator/gaze 两处 graph 捕获
  跳过（源码级——挂载真模型不现实，AST/文本守卫先例=tests/test_render_no_disk）
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# T7b（2026-12-15）收集期豁免：RealFace 渲染域硬依赖 cv2/torch（render_loop
# 模块顶层 import 面）——主环境缺省收集错误 → importorskip 整体跳过；
# RUNBOOK 守卫基线 runtime312 段为运行环境。
pytest.importorskip("cv2", reason="RealFace 域需要 cv2（主环境缺省，runtime312 运行）")
pytest.importorskip("torch", reason="RealFace 域需要 torch（主环境缺省，runtime312 运行）")

from realface.realtime_serve.render_loop import RenderLoop  # noqa: E402


# ---------------- T1：看门狗结构面 ----------------

def test_produced_cycles_field_exists():
    """产帧循环计数器接线（__init__ 初始化——实例属性；跳过重量级构造，
    用源码级断言）。"""
    import inspect
    init_src = inspect.getsource(RenderLoop.__init__)
    assert 'self._produced_cycles = 0' in init_src
    assert 'self._watchdog_thread = None' in init_src


def test_run_loop_increments_produced_cycles():
    """_run 源码级接线守卫：循环体递增 _produced_cycles（原局部 frame_count
    已退役——实例字段是 watchdog 的唯一数据源）。行级正则防 _fps_frame_count
    子串误触。"""
    import inspect
    import re
    src = inspect.getsource(RenderLoop._run)
    assert re.search(r'^\s+self\._produced_cycles \+= 1$', src, re.M)
    assert not re.search(r'^\s+frame_count \+= 1$', src, re.M)  # 局部计数退役
    # FPS 打印行同步迁移（原 frame:{frame_count} 局部变量引用=NameError 隐患）
    assert 'frame:{self._produced_cycles}' in src
    assert 'frame:{frame_count}' not in src


def test_start_wires_watchdog_thread():
    """start() 启动独立看门狗线程（渲染线程挂死时唯一幸存检测层——必须
    独立线程而非渲染线程内联）。"""
    import inspect
    src = inspect.getsource(RenderLoop.start)
    assert '_render_watchdog_loop' in src
    assert 'daemon=True' in src


def test_stop_joins_watchdog():
    """stop() 清理看门狗线程（短 join ≤6s——不阻塞停机）。"""
    import inspect
    src = inspect.getsource(RenderLoop.stop)
    assert '_watchdog_thread' in src
    assert 'join(timeout=6.0)' in src


def test_watchdog_kill_exit_code_and_log(capsys, monkeypatch):
    """kill 动作：os._exit(52)（前端死亡重拉辨识面）+WATCHDOG 诊断日志
    （含产帧计数/快照/恢复链说明）。faulthandler 栈打印与 os._exit 前置。"""
    rl = RenderLoop.__new__(RenderLoop)
    rl._produced_cycles = 4242
    rl._frame_miss_resends = 0
    rl._frame_miss_consecutive = 0
    rl.last_error = None
    rl.frame_buffer = None
    rl.output_streamer = None
    rl._runtime_started_at = 0.0
    # os._exit 捕获（不真退出）
    exited = {}
    monkeypatch.setattr(os, '_exit', lambda code: exited.setdefault('code', code))
    rl._watchdog_kill(4242)
    out = capsys.readouterr().out
    assert exited.get('code') == 52
    assert 'WATCHDOG' in out
    assert '4242' in out
    assert 'os._exit 52' in out
    assert 'camera_daemon' in out  # 恢复链说明


def test_watchdog_loop_respects_kill_switch(monkeypatch):
    """kill switch：REALFACE_RENDER_WATCHDOG=0 → 循环直接返回（零副作用）。"""
    rl = RenderLoop.__new__(RenderLoop)
    rl._produced_cycles = 0
    rl._running = True
    monkeypatch.setenv('REALFACE_RENDER_WATCHDOG', '0')
    # 正常路径应立即 return（不进入 sleep 循环）——用 stub 证明未采样
    sleeps = []
    monkeypatch.setattr(RenderLoop, 'RENDER_WATCHDOG_INTERVAL_S', 0.01)
    import time as _time
    monkeypatch.setattr(_time, 'sleep', lambda s: sleeps.append(s))
    rl._render_watchdog_loop()
    assert sleeps == []  # kill switch 生效：未进入采样循环


def test_watchdog_constants_contract():
    """常量契约：采样 5s/豁免 30s/连续 2 次无增量（≥10s）判定/退出码 52。"""
    assert RenderLoop.RENDER_WATCHDOG_INTERVAL_S == 5.0
    assert RenderLoop.RENDER_WATCHDOG_GRACE_S == 30.0
    assert RenderLoop.RENDER_WATCHDOG_STALL_CHECKS == 2
    assert RenderLoop.RENDER_WATCHDOG_EXIT_CODE == 52


# ---------------- T3：REALFACE_FORCE_EAGER 回退开关 ----------------

def _real_repo_source(rel_path: str) -> str:
    import io
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with io.open(os.path.join(root, rel_path), 'r', encoding='utf-8') as f:
        return f.read()


def test_force_eager_guard_in_models():
    """models.py：graph 捕获入口前置 REALFACE_FORCE_EAGER 检查（eager 路径=
    _gen_graph 保持 None → /status generator_graph=eager）。"""
    src = _real_repo_source(os.path.join('realface', 'realtime_serve', 'models.py'))
    assert "REALFACE_FORCE_EAGER" in src
    # 检查位于 try 之前（return 不经 except 捕获——异常面干净）
    guard_pos = src.find("REALFACE_FORCE_EAGER")
    try_pos = src.find("def _capture_generator_graph")
    assert guard_pos > try_pos


def test_force_eager_guard_in_gaze():
    """gaze_correction.py：try_capture_graph 前置开关检查+return False。"""
    src = _real_repo_source(os.path.join('realface', 'realtime_serve',
                                         'gaze_correction.py'))
    assert "REALFACE_FORCE_EAGER" in src
    assert 'return False' in src.split('REALFACE_FORCE_EAGER', 1)[1][:600]


def test_env_keys_registered_in_runbook():
    """RUNBOOK 环境键登记表收录三个新键（T1/T2/T3——运维可见性契约）。"""
    src = _real_repo_source(os.path.join('realface', 'realtime_serve',
                                         'RUNBOOK.md'))
    for key in ('REALFACE_RENDER_WATCHDOG', 'REALFACE_UNDERRUN_RESTART',
                'REALFACE_FORCE_EAGER'):
        assert key in src


# ---------------- P0 回归守卫（2026-12-16 实拍 KeyError 'd2h'） ----------------

def test_record_timings_accepts_dynamic_keys():
    """动态计时 key 未预登记也绝不炸——setdefault 容纳（实拍：694009de 只加
    赋值端未登记 dict key→_record_timings 每帧 KeyError→渲染主循环 frame
    error 500+ 熔断边缘=服务不可运行）。"""
    import threading as _th
    rl = RenderLoop.__new__(RenderLoop)
    rl._timings = {'gen': []}
    rl._timing_window = 10
    rl._timing_lock = _th.Lock()
    rl.degrade_detector = None  # _record_timings 尾部采集守卫路径
    rl._record_timings({'d2h': 1.5, 'blend': 2.0, 'ccomp': 3.0})
    assert rl._timings['d2h'] == [1.5]
    assert rl._timings['blend'] == [2.0]
    assert rl._timings['ccomp'] == [3.0]
    rl._record_timings({'d2h': 2.5})
    assert rl._timings['d2h'] == [1.5, 2.5]


def test_timings_registry_has_new_segment_keys():
    """__init__ 预登记 d2h/blend/ccomp（与 _timing_summary 固定 keys 同源）。"""
    import inspect
    init_src = inspect.getsource(RenderLoop.__init__)
    for key in ("'d2h'", "'blend'", "'ccomp'"):
        assert key in init_src


def test_timings_registry_includes_gpre():
    """__init__ 预登记 'gpre'（2026-12-25 实拍 exit=52 根修登记面之一）：
    gpre 仅在 ori 眼源分支写入（gaze=off 启动 gaze_corrector=None 恒不写），
    未登记键在读取端 KeyError——与 d2h/blend/ccomp 同一登记约定。"""
    import inspect
    init_src = inspect.getsource(RenderLoop.__init__)
    assert "'gpre'" in init_src


def test_timing_summary_tolerates_unwritten_keys_gaze_off():
    """实拍 2026-12-25 复现守卫（视线修正 off → exit=52 根因）：
    gaze=off 启动时 gaze_corrector=None → 'gpre' 永不写入（'gaze' 有
    3172 行 0.0 兜底、'gpre' 没有）→ 首个 5s FPS 节拍 _timing_summary
    直接 KeyError('gpre') → 渲染线程 Thread-7 整体死亡（帧熔断不覆盖
    节拍段）→ 产帧停滞 → T1 看门狗 35s 后 os._exit(52)。
    读端必须容错：未写入键跳过，绝不允许异常逃出 _run 的节拍段。"""
    import threading as _th
    rl = RenderLoop.__new__(RenderLoop)
    # gaze=off 启动 ~35s 时的真实键面：gen/wait/gaze(0.0 兜底)/comp/repair/
    # d2h/blend/ccomp/put/total 全在写，唯独 gpre 缺席
    rl._timings = {
        'gen': [11.4, 11.8], 'wait': [0.0, 0.1], 'gaze': [0.0, 0.0],
        'comp': [0.5, 0.6], 'repair': [2.0, 2.1], 'd2h': [0.3, 0.2],
        'blend': [0.1, 0.1], 'ccomp': [0.2, 0.2], 'put': [0.4, 0.4],
        'total': [15.0, 15.5],
    }
    rl._timing_lock = _th.Lock()
    summary = rl._timing_summary()
    assert 'gen=' in summary and 'total=' in summary
    assert 'gpre' not in summary  # 未写入键静默跳过，非崩溃


def test_watchdog_faulthandler_dump_no_limit_kwarg():
    """_watchdog_kill 的 faulthandler.dump_traceback 不得携带 limit kwarg
    （faulthandler.dump_traceback 签名只有 file/all_threads——实拍 2026-12-25
    exit=52 现场诊断面整体丢失：'limit' is an invalid keyword argument，
    C 扩展挂死点的 C 帧栈无法落盘）。源码级守卫。"""
    import inspect
    src = inspect.getsource(RenderLoop._watchdog_kill)
    for line in src.splitlines():
        stripped = line.strip()
        if 'dump_traceback(' in stripped:
            assert 'limit=' not in stripped, (
                f"faulthandler.dump_traceback 不支持 limit：{stripped}")
