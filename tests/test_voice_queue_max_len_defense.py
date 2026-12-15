# -*- coding: utf-8 -*-
"""voice_queue_max_len 防御读侧守卫（2026-12-15 审查批 T6，run main-autoplan-20261215-161358）。

历史缺陷（docs/三模块底层审查报告-2026-12-15.md F7-1）：四处读侧直接
int(config.get("filter","voice_tmp_path_queue_max_len"))，键缺失（旧版/手写
配置、测试 harness _FakeConfig）即 int(None) TypeError——_abandon_song_overflow
_locked 崩溃链致 29+ 守卫测试真红。本守卫锁定单源防御读侧契约：键缺失/None/
非法值/后端异常一律回退 100（对齐 config.example.json），字符串数值按字面解析。
"""
import pytest

from utils.audio.audio_priority import voice_queue_max_len


class _FakeConfig:
    """最小 section/key 双参 get 契约（与 playback_manager 各 Mixin 同型）。"""

    def __init__(self, table=None):
        self._table = table or {}

    def get(self, section, key):
        return self._table.get(section, {}).get(key)


class _BoomConfig:
    """config 后端异常——防御读侧不得外抛。"""

    def get(self, section, key):
        raise RuntimeError("config backend down")


def test_missing_key_falls_back_to_default():
    assert voice_queue_max_len(_FakeConfig({})) == 100


def test_none_value_falls_back_to_default():
    cfg = _FakeConfig({"filter": {"voice_tmp_path_queue_max_len": None}})
    assert voice_queue_max_len(cfg) == 100


def test_string_value_parsed_literally():
    cfg = _FakeConfig({"filter": {"voice_tmp_path_queue_max_len": "50"}})
    assert voice_queue_max_len(cfg) == 50


def test_invalid_string_falls_back_to_default():
    cfg = _FakeConfig({"filter": {"voice_tmp_path_queue_max_len": "abc"}})
    assert voice_queue_max_len(cfg) == 100


def test_int_value_passthrough():
    cfg = _FakeConfig({"filter": {"voice_tmp_path_queue_max_len": 6}})
    assert voice_queue_max_len(cfg) == 6


def test_config_backend_exception_falls_back_to_default():
    assert voice_queue_max_len(_BoomConfig()) == 100


@pytest.mark.parametrize("bad", [object(), [], {"x": 1}])
def test_non_int_coercible_values_fall_back(bad):
    """不可整型化值（object/list/dict）回退默认；float 可 int() 化走截断
    语义（test_float_value_truncated 单独锁定），与既有 int() 读侧逐点保真。"""
    assert voice_queue_max_len(_FakeConfig({"filter": {"voice_tmp_path_queue_max_len": bad}})) == 100


def test_float_value_truncated_like_int():
    cfg = _FakeConfig({"filter": {"voice_tmp_path_queue_max_len": 1.5}})
    assert voice_queue_max_len(cfg) == 1  # int(1.5)=1，与既有 int() 读侧语义一致
