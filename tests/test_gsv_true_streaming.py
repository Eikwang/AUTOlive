# -*- coding: utf-8 -*-
"""GPT-SoVITS 真流式分段守卫 + D′ 双实例退役防复活（2026-12-18）。

真流式（调查报告 docs/GSV流式输出参数调查报告-2026-12-18.md 方案一）：
- my_tts 流式分支（sink callable）注入 return_fragment=True → 上游 TTS.run
  每切分片段独立 yield（首段推理完即产出，不等全文）；
- synthesize 流式模式逐段回调 on_chunk、不落整段主文件（分段落盘由回调方
  负责）；非流式保持单文件拼接落盘。

双实例退役（e8d49784 降默认值 → 本批删逻辑）：_engine_aux/GSV_DUAL_INSTANCE/
get_engine_for_worker/aux_engine/_synth_worker_id 全链清除，合成恒单实例。
"""
import os
import sys
import threading

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import utils.gpt_sovits_inproc as gi  # noqa: E402
from utils.gpt_sovits_inproc import GptSovitsInproc, ST_READY  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    with open(os.path.join(_ROOT, rel), 'r', encoding='utf-8') as f:
        return f.read()


# ==================== 一、双实例退役防复活（源级） ====================

def test_dual_instance_fully_retired_engine_module():
    """gpt_sovits_inproc：副实例/实例选择器/观测直取全部清除。"""
    src = _read('utils/gpt_sovits_inproc.py')
    assert "_engine_aux" not in src
    assert "GSV_DUAL_INSTANCE" not in src
    assert "get_engine_for_worker" not in src
    assert "aux_engine" not in src


def test_dual_instance_fully_retired_consumers():
    """my_tts/synthesis_manager：worker 绑定键与实例选择调用清除。"""
    assert "get_engine_for_worker" not in _read('utils/audio_handle/my_tts.py')
    assert "_synth_worker_id" not in _read('utils/audio_handle/my_tts.py')
    assert "_synth_worker_id" not in _read('utils/audio/synthesis_manager.py')


def test_init_engine_single_instance_idempotent(monkeypatch):
    """init_engine 幂等单实例：重复调用同实例；模块无 _engine_aux 属性。"""
    monkeypatch.setattr(gi, "_engine", None, raising=False)
    try:

        class _FakePaths:
            gpt_sovits_root = "fake_root"

        e1 = gi.init_engine({}, _FakePaths())
        e2 = gi.init_engine({}, _FakePaths())
        assert e1 is e2
        assert gi.get_engine() is e1
        assert not hasattr(gi, "_engine_aux")
    finally:
        monkeypatch.setattr(gi, "_engine", None, raising=False)


# ==================== 二、真流式分段（源级） ====================

def test_my_tts_streaming_branch_injects_return_fragment():
    """流式分支（sink callable）注入 return_fragment=True——上游按切分片段
    逐段独立 yield；注入必须在 callable 判定之后（单源判定=sink 存在性，
    config.params 静态值不得绕过流式判定）。"""
    src = _read('utils/audio_handle/my_tts.py')
    assert 'merged["return_fragment"] = True' in src
    assert src.index("if callable(sink):") < src.index('merged["return_fragment"] = True')


def test_inproc_param_whitelist_excludes_return_fragment():
    """_INPROC_PARAM_KEYS 白名单不含 return_fragment——该键仅由流式分支
    运行时注入，非用户可配静态参数（config.params 配置不得泄漏进非流式
    合成，否则非流式也走分段 yield=行为漂移）。"""
    src = _read('utils/audio_handle/my_tts.py')
    start = src.index("_INPROC_PARAM_KEYS = (")
    end = src.index(")", start)
    assert "return_fragment" not in src[start:end]


# ==================== 三、synthesize 流式/非流式消费语义（行为级） ====================

class _FakeTTS:
    """TTS.run 替身：按预置片段逐个 yield，并捕获 inputs（透传断言）。"""

    def __init__(self, segments, capture=None):
        self.segments = segments
        self.capture = capture

    def run(self, inputs):
        if self.capture is not None:
            self.capture.update(inputs)
        for sr, arr in self.segments:
            yield sr, arr


def _mk_engine(segments, capture=None):
    """轻量引擎替身（__new__ 跳过重量级 __init__——state/ready/tts 直控）。"""
    eng = GptSovitsInproc.__new__(GptSovitsInproc)
    eng._lock = threading.Lock()
    eng._state_lock = threading.Lock()
    eng._state = ST_READY
    eng._tts = _FakeTTS(segments, capture)
    eng._error = ""
    eng._inferencing = False
    eng.last_synth_ms = 0
    eng.last_first_chunk_ms = 0
    return eng


def test_synthesize_streaming_calls_back_per_segment_and_skips_main_file(tmp_path):
    """流式：每 yield 块回调一次（=每切分片段一段），不落整段主文件。"""
    seg1 = np.zeros(1600, dtype=np.int16)
    seg2 = np.full(1600, 5, dtype=np.int16)
    capture = {}
    eng = _mk_engine([(32000, seg1), (32000, seg2)], capture)
    out = str(tmp_path / "main.wav")
    got = []
    eng.synthesize("测试文本", {"text_lang": "zh", "return_fragment": True}, out,
                   on_chunk=lambda sr, chunk: got.append(np.asarray(chunk)))
    assert len(got) == 2                       # 两段独立回调（真流式核心）
    assert not os.path.exists(out)             # 主文件不落盘（冗余写盘已退役）
    assert capture.get("return_fragment") is True   # params 原样透传引擎
    assert capture.get("text_lang") == "zh"


def test_synthesize_single_file_concat_when_not_streaming(tmp_path):
    """非流式：无 on_chunk → 全部 yield 块拼接落盘单文件（行为不变）。"""
    seg1 = np.zeros(1600, dtype=np.int16)
    seg2 = np.full(1600, 7, dtype=np.int16)
    eng = _mk_engine([(32000, seg1), (32000, seg2)])
    out = str(tmp_path / "main.wav")
    eng.synthesize("测试文本", {"text_lang": "zh"}, out)
    assert os.path.exists(out)
    import soundfile as sf
    data, sr = sf.read(out, dtype="int16")
    assert sr == 32000
    assert len(data) == 3200                   # 两段拼接
    assert (data[1600:] == 7).all()            # 顺序保持


def test_synthesize_streaming_single_yield_single_callback(tmp_path):
    """return_fragment=False 引擎（单次 yield 全文）× 流式回调：退化单段
    （历史形态兼容——回调一次、不落主文件）。"""
    whole = np.full(3200, 3, dtype=np.int16)
    eng = _mk_engine([(32000, whole)])
    out = str(tmp_path / "main.wav")
    got = []
    eng.synthesize("测试文本", {"text_lang": "zh"}, out,
                   on_chunk=lambda sr, chunk: got.append(chunk))
    assert len(got) == 1
    assert not os.path.exists(out)
