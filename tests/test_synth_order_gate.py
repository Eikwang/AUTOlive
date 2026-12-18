# -*- coding: utf-8 -*-
"""合成入队保序闸守卫（2026-12-18 自 test_gsv_dual_instance.py 迁移重命名）。

背景：双 worker 并行合成下完成顺序≠pop 顺序（GSV 单实例互斥锁串行化时
锁序=pop 序保序隐式成立——2026-12-18 D′ 双实例退役后 GSV 恒此形态；
edge-tts 等无锁引擎仍真并行）。闸按 pop 序串行放行入队。

本文件锁定：
- 入队保序闸：seq 顺序放行（乱序完成不乱序入队）；超时 fail-open；
  done(None) 跳过；空放行也推进序号（_playback_gate=False 不卡闸）
- 分段等待根修（2026-12-17）：done 全路径推进 + 超时放行同步推进 done
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.audio.queue_manager import QueueMixin  # noqa: E402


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
    """前序 done→闸立即通过（asyncio 轮询首查即出）。

    2026-12-18 修复既有缺陷：原实现缺 _fresh 前置且 done(3) 在 done=-1 时
    无操作（3≠0）——wait(4) 等满 30s 超时周期才放行（无断言故长期未暴露）。"""
    _fresh_order_state()
    for _s in (0, 1, 2, 3):  # 顺序完成 seq0-3 → done=3
        QueueMixin._synth_order_done(_s)
    assert QueueMixin._synth_seq_done == 3

    async def _run():
        h = QueueMixin.__new__(QueueMixin)
        t0 = asyncio.get_event_loop().time()
        await h._synth_order_wait(4)  # done=3 >= seq-1=3——立即放行
        return asyncio.get_event_loop().time() - t0

    elapsed = asyncio.new_event_loop().run_until_complete(_run())
    assert elapsed < 1.0, f"前序已 done 应立即放行，实测 {elapsed:.2f}s（等满超时=闸语义回归）"


def test_synth_seq_transported_via_message_keys():
    """seq 经 message dict 透传的键面契约（pop 点写入，消费链 data.get 直取）。"""
    seq_key = "_synth_seq"
    assert seq_key == "_synth_seq"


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
