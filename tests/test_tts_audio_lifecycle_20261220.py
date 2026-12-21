# -*- coding: utf-8 -*-
"""TTS 音频生命周期加固守卫（2026-12-20）。

背景（调查结论）：原产物命名 get_bj_time(4)=1-100 循环计数——同名槽位滚动
覆盖，队列积压超一个循环时未播条目被新合成覆盖（播放/推送均无新鲜度校验=
错内容竞态），磁盘回收依赖覆盖、消费后无删除语义。

本批：①产物改毫秒时间戳唯一命名（单调去重）；②消费端删除（builtin 播完/
挂起弃置/解码失败、RealFace push 受理后——删除点晚于字幕时长与闪避时长
读取）；③启动清扫兜底跨进程残留。资产（点歌成品/切片/伴奏/preview/warmup）
经前缀白名单天然豁免。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.audio.queue_manager import (  # noqa: E402
    dispose_tts_artifact, is_disposable_tts_artifact)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    with open(os.path.join(_ROOT, rel), 'r', encoding='utf-8') as f:
        return f.read()


# ==================== 一、唯一命名（源级+行为级） ====================

def test_my_tts_no_counter_naming_left():
    """my_tts 四处产物命名全部弃用 get_bj_time(4) 循环计数。"""
    src = _read('utils/audio_handle/my_tts.py')
    assert "self.common.get_bj_time(4)" not in src  # 注释记载不受限，调用点清零
    assert src.count("_tts_unique_ms()") >= 4  # download×2 + gsv + edge


def test_tts_unique_ms_monotonic_and_unique():
    """毫秒时间片单调去重：快速连取严格递增（同毫秒自动 +1 防同名）。"""
    from utils.audio_handle.my_tts import _tts_unique_ms
    values = [int(_tts_unique_ms()) for _ in range(64)]
    assert len(set(values)) == 64
    assert values == sorted(values)
    now_ms = values[-1]
    assert abs(now_ms - int(__import__('time').time() * 1000)) < 5000


# ==================== 二、一次性产物白名单（行为级） ====================

def test_is_disposable_tts_artifact_whitelist():
    """TTS 产物前缀白名单：GSV/edge 命中；资产（点歌/切片/伴奏/预览/预热）豁免。"""
    assert is_disposable_tts_artifact(r"D:\x\out\gpt_sovits_inproc_1734698800123.wav")
    assert is_disposable_tts_artifact(r"D:\x\out\gpt_sovits_inproc_1734698800123_seg0.wav")
    assert is_disposable_tts_artifact(r"D:\x\out\edge_tts_1734698800456.mp3")
    for keep in (
        r"D:\x\out\README.md",
        r"D:\x\out\tmp_1734698800789.wav",
        r"D:\x\sliced\songA\seg0.wav",
        r"D:\x\song\demo_full_mix.wav",
        r"D:\AI\AUTOlive\音频输出\preview_1734698800.wav",
        r"D:\AI\AUTOlive\音频输出\inproc_warmup.wav",
        "",
        None,
    ):
        assert not is_disposable_tts_artifact(keep), keep


def test_dispose_tts_artifact_removes_only_whitelisted(tmp_path):
    """dispose：白名单产物删除；资产零误删；文件缺失/白名单外不抛异常。"""
    art = tmp_path / "gpt_sovits_inproc_1734698800123.wav"
    art.write_bytes(b"x")
    asset = tmp_path / "demo_full_mix.wav"
    asset.write_bytes(b"x")
    dispose_tts_artifact(str(art), context="test")
    assert not art.exists()
    dispose_tts_artifact(str(asset), context="test")
    assert asset.exists()
    dispose_tts_artifact(str(tmp_path / "ghost.wav"), context="test")  # 缺失不抛
    dispose_tts_artifact(None, context="test")


# ==================== 三、builtin 消费端删除（行为级） ====================

def _bare_player(tmp_path):
    from utils.audio.builtin_play_center import AUDIO_PLAY_CENTER
    p = AUDIO_PLAY_CENTER.__new__(AUDIO_PLAY_CENTER)
    p.stream = None
    p._current = None
    p._playing_weight = None
    p._playing_entry = None
    p._use_mci = False
    p.audio_out_path = str(tmp_path)
    return p


def test_finish_cleanup_disposes_source(tmp_path):
    """播完终态清理：白名单原文件删除、资产保留（source_path 显式传参）。"""
    art = tmp_path / "edge_tts_1734698800456.mp3"
    art.write_bytes(b"x")
    asset = tmp_path / "song_full.wav"
    asset.write_bytes(b"x")
    tmp_wav = tmp_path / "tmp_1.wav"
    tmp_wav.write_bytes(b"x")
    p = _bare_player(tmp_path)
    p._finish_cleanup(None, str(tmp_wav), source_path=str(art))
    p._finish_cleanup(None, None, source_path=str(asset))
    assert not art.exists()
    assert asset.exists()


def test_startup_sweep_clears_artifacts_and_tmp(tmp_path):
    """启动清扫：tmp_* 与 TTS 产物清理；README/资产保留。"""
    names = ["tmp_1.wav", "gpt_sovits_inproc_1.wav", "gpt_sovits_inproc_2_seg0.wav",
             "edge_tts_1.mp3", "README.md", "song_full.wav"]
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    p = _bare_player(tmp_path)
    p._startup_tmp_cleanup()
    remaining = {f.name for f in tmp_path.iterdir()}
    assert remaining == {"README.md", "song_full.wav"}


# ==================== 四、消费端删除点接线（源级守卫） ====================

def test_playback_realface_dispose_after_duration_reads():
    """RealFace 主循环/前奏借位两消费点接线；删除晚于 release_later 时长读取。"""
    src = _read('utils/audio/playback_manager.py')
    assert src.count("dispose_tts_artifact(") >= 3
    main_loop = src[src.find("await self._consume_realface_entry(data_json, voice_tmp_path)"):]
    main_loop = main_loop[:main_loop.find("\n                    else:")]
    assert "_backing_duck_release_later(data_json)" in main_loop
    assert main_loop.index("_backing_duck_release_later(data_json)") \
        < main_loop.index("dispose_tts_artifact(voice_tmp_path")
    intro = src[src.find("async def _intro_borrow_consume"):]
    intro = intro[:intro.find("\n    def ")]
    assert intro.index("_backing_duck_release_later(entry)") \
        < intro.rindex("dispose_tts_artifact(entry.get(\"voice_path\")")


def test_builtin_all_terminal_paths_pass_source():
    """builtin 四终态（正常/异常/续播完成/续播异常）+弃置+解码失败全部接线。"""
    src = _read('utils/audio/builtin_play_center.py')
    assert "def _finish_cleanup(self, wf=None, tmp_audio_path=None, source_path=None)" in src
    assert src.count("source_path=voice_path") == 2
    assert "source_path=item.get(\"voice_path\")" in src
    assert "source_path=(item.get(\"voice_path\") if item else None)" in src
    assert "dispose_tts_artifact(path, context=\"挂起弃置\")" in src
    assert "dispose_tts_artifact(voice_path, context=\"解码失败\")" in src
