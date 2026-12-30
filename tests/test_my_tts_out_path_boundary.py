# -*- coding: UTF-8 -*-
"""AUTO-24 现象② my_tts.play_audio.out_path 读取边界守卫。

守卫面（先红后绿）：
- 全新安装残缺 config（无 play_audio 节 / 节缺 out_path / 值 None）→
  不崩，用缺省 "./out"（安装根相对，随包发行），目录自动建立；
- 显式配置 → 原样使用（绝对路径不改动；相对路径 ./ 前缀语义不变）。
"""
import json

import pytest

from utils.config import Config
from utils.audio_handle.my_tts import MY_TTS


@pytest.fixture(autouse=True)
def _reset_config_class_cache():
    """utils/config.py Config 类级缓存跨测试复位（对齐 test_audio_playback_review 先例）。"""
    yield
    Config.config = None
    Config._config_path = None


def _write_config(tmp_path, cfg: dict):
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return p


def test_fresh_config_without_play_audio_uses_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # "./out" 落在 tmp，不污染仓库
    cfg_path = _write_config(tmp_path, {"other": {}})
    t = MY_TTS(str(cfg_path))
    assert t.audio_out_path == "./out"
    assert (tmp_path / "out").is_dir()          # 缺省目录已建


def test_play_audio_section_without_out_path_uses_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path, {"play_audio": {"enable": True}})
    t = MY_TTS(str(cfg_path))
    assert t.audio_out_path == "./out"


def test_explicit_absolute_path_used_unchanged(tmp_path):
    target = tmp_path / "custom_audio"
    cfg_path = _write_config(tmp_path, {"play_audio": {"out_path": str(target)}})
    t = MY_TTS(str(cfg_path))
    assert t.audio_out_path == str(target)
    assert target.is_dir()


def test_explicit_relative_path_keeps_dot_prefix(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path, {"play_audio": {"out_path": "sound_out"}})
    t = MY_TTS(str(cfg_path))
    assert t.audio_out_path == "./sound_out"


@pytest.mark.parametrize("bad", [None, "", "   ", 123])
def test_bad_values_fall_back_to_default(tmp_path, monkeypatch, bad):
    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path, {"play_audio": {"out_path": bad}})
    t = MY_TTS(str(cfg_path))
    assert t.audio_out_path == "./out"
    assert (tmp_path / "out").is_dir()
