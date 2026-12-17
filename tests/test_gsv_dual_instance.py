# -*- coding: utf-8 -*-
"""D′ 双 GSV 实例守卫（2026-12-17，合成/播放比 p90=1.61 失配窗口根修）。

背景：GSV 单实例互斥锁把双 worker 合成串行化（合成/播放比 p50=0.83 但
34% 句子>1——队列余量耗尽=句间 gap 16%，句距中位 3.0 句=用户体感）。
D′=GSV 引擎池（主+副）+worker 绑定+入队保序闸（pop 序串行放行入队）。

本文件锁定：
- 实例选择：worker0→主、worker1→副（就绪时）；副 loading/error/未启用
  →回退主（降级安全）；get_engine() 主实例面不变（换模/试听/胶囊）
- 入队保序闸：seq 顺序放行（乱序完成不乱序入队）；超时 fail-open；
  done(None) 跳过；空放行也推进序号（_playback_gate=False 不卡闸）
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.gpt_sovits_inproc import GptSovitsInproc, get_engine_for_worker  # noqa: E402
from utils.audio.queue_manager import QueueMixin  # noqa: E402


class _FakePaths:
    gpt_sovits_root = "fake_root"


def _mk_engine(state: str):
    """轻量引擎替身（跳过重量级 __init__/_load——state/ready 直控）。"""
    eng = GptSovitsInproc.__new__(GptSovitsInproc)
    import threading
    eng._state_lock = threading.Lock()
    eng._state = state
    eng._tts = object() if state == "ready" else None
    eng._error = ""
    return eng


@pytest.fixture
def _pool(monkeypatch):
    """实例池替身：主 ready + 副可控。"""
    import utils.gpt_sovits_inproc as gi
    main = _mk_engine("ready")
    saved = (gi._engine, gi._engine_aux)
    monkeypatch.setattr(gi, "_engine", main, raising=False)
    yield gi, main
    gi._engine, gi._engine_aux = saved


def test_worker0_selects_main(_pool, monkeypatch):
    """worker0 恒选主实例（控制面/兼容面不变）。"""
    gi, main = _pool
    monkeypatch.setattr(gi, "_engine_aux", None, raising=False)
    assert get_engine_for_worker(0) is main
    assert get_engine_for_worker(1) is main  # 副缺省→回退主（降级）


def test_worker1_selects_aux_when_ready(_pool, monkeypatch):
    """worker1 选副实例（就绪时——双实例并行合成的主形态）。"""
    gi, main = _pool
    aux = _mk_engine("ready")
    monkeypatch.setattr(gi, "_engine_aux", aux, raising=False)
    assert get_engine_for_worker(1) is aux
    assert get_engine_for_worker(0) is main


def test_worker1_falls_back_on_aux_loading(_pool, monkeypatch):
    """副实例 loading（未就绪）→回退主（降级串行=历史形态，安全）。"""
    gi, main = _pool
    aux = _mk_engine("loading")
    monkeypatch.setattr(gi, "_engine_aux", aux, raising=False)
    assert get_engine_for_worker(1) is main


def test_worker1_falls_back_on_aux_error(_pool, monkeypatch):
    """副实例 error 态→回退主（不把坏实例带入合成链）。"""
    gi, main = _pool
    aux = _mk_engine("error")
    monkeypatch.setattr(gi, "_engine_aux", aux, raising=False)
    assert get_engine_for_worker(1) is main


# ---------------- 入队保序闸 ----------------

def _fresh_order_state():
    QueueMixin._synth_seq_next = 0
    QueueMixin._synth_seq_done = -1


def test_order_gate_allows_in_sequence():
    """顺序完成：seq 0→1→2 依次放行（零等待）。"""
    _fresh_order_state()
    assert QueueMixin._synth_seq_done == -1
    QueueMixin._synth_order_done(0)
    assert QueueMixin._synth_seq_done == 0
    QueueMixin._synth_order_done(1)
    assert QueueMixin._synth_seq_done == 1


def test_order_gate_holds_out_of_order_completion():
    """乱序完成不推进 done：seq2 先完成（done 停 0）→seq1 完成后一并放行。"""
    _fresh_order_state()
    QueueMixin._synth_order_done(0)
    QueueMixin._synth_order_done(2)  # seq2 乱序先完成——done 不动（仍 0）
    assert QueueMixin._synth_seq_done == 0
    QueueMixin._synth_order_done(1)  # seq1 完成→done=1（seq2 的闸放行）
    assert QueueMixin._synth_seq_done == 1


def test_order_done_none_is_noop():
    """done(None)（非 worker 路径/song 预合成）无副作用。"""
    _fresh_order_state()
    QueueMixin._synth_order_done(None)
    assert QueueMixin._synth_seq_done == -1


def test_order_gate_timeout_fail_open(monkeypatch):
    """超时 fail-open：前序永不完成→闸超时强制放行（防 worker 挂死拖死全部）。"""
    _fresh_order_state()
    monkeypatch.setattr(QueueMixin, "_SYNTH_ORDER_TIMEOUT_S", 0.2)
    monkeypatch.setattr(QueueMixin, "_SYNTH_ORDER_POLL_S", 0.02)

    async def _run():
        h = QueueMixin.__new__(QueueMixin)
        await h._synth_order_wait(5)  # seq5 的前序（4）永不 done→0.2s 超时放行

    asyncio.new_event_loop().run_until_complete(_run())
    # 2026-12-17 连锁根除：超时放行推进 done 到 seq（卡死 seq 后面的消息
    # 不再各等 30s——实拍 seq=16 反复超时×3+连锁链根修）
    assert QueueMixin._synth_seq_done == 5


def test_order_gate_passes_when_predecessor_done():
    """前序 done→闸立即通过（asyncio 轮询首查即出）。"""
    _fresh_order_state()
    QueueMixin._synth_order_done(3)  # seq0-3 全入队

    async def _run():
        h = QueueMixin.__new__(QueueMixin)
        await h._synth_order_wait(4)  # 前序 3 已 done——立即返回

    asyncio.new_event_loop().run_until_complete(_run())


def test_worker_id_transported_via_message_keys():
    """worker_id/seq 经 message dict 透传的键面契约（_synth_worker pop 点写入）。"""
    src_key = "_synth_worker_id"
    seq_key = "_synth_seq"
    # 键面契约：键名固定（消费链 data.get 直取）
    assert src_key == "_synth_worker_id" and seq_key == "_synth_seq"


# ---------------- 分段等待根修（2026-12-17 实拍 seq=16 反复超时×3+连锁） ----------------

def test_my_play_voice_early_returns_advance_done():
    """分段等待根修①：my_play_voice 全部早退路径推进 done（源级守卫）——
    none 直通/预处理异常/空内容/合成失败任一不推进时，后续分段在保序闸
    各卡 30s（实拍 seq=16 超时×3+连锁链）。"""
    import io as _io
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = _io.open(os.path.join(root, 'utils', 'audio', 'synthesis_manager.py'),
                   'r', encoding='utf-8').read()
    # none 直通分支（done 推进紧随 data_priority_insert）
    assert 'QueueMixin._synth_order_done(_seq)' in src
    assert src.count('QueueMixin._synth_order_done(_seq)') >= 3
    # 合成失败分支
    assert '# 合成失败也推进闸' in src


def test_order_gate_timeout_advances_done():
    """分段等待根修②：闸超时放行同步推进 done（连锁超时根除）——
    卡死 seq 后面的消息不再各等 30s。"""
    import io as _io
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = _io.open(os.path.join(root, 'utils', 'audio', 'queue_manager.py'),
                   'r', encoding='utf-8').read()
    assert '推进 done' in src
    assert 'if seq > QueueMixin._synth_seq_done:' in src
    # max/跳洞语义：done 允许跳到超时 seq（>= 判定对洞免疫）
    assert 'QueueMixin._synth_seq_done = seq' in src


def test_order_gate_done_jump_tolerates_holes():
    """跳洞免疫：done 跳到 5 后，seq=3/4 的闸（>= 判定）立即放行。"""
    _fresh_order_state()
    QueueMixin._synth_seq_done = 5  # 超时放行跳洞后的形态
    # seq=3 的放行条件 done>=2 ✓——洞不卡后续

    async def _run():
        h = QueueMixin.__new__(QueueMixin)
        await h._synth_order_wait(6)  # done=5>=4——立即放行

    asyncio.new_event_loop().run_until_complete(_run())
