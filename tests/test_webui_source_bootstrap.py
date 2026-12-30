# -*- coding: UTF-8 -*-
"""AUTO-24 现象②根修守卫——诊断模式（源码链）共用引导 bootstrap_shared。

现象：装包版真机（D:\\AUTOlive）「诊断模式」启动后浏览器 127.0.0.1:8086
前端不完整（function_groups 缺失=空壳页），同一根因令 my_tts.py:63
TypeError NoneType。取证：诊断模式 = runtime312\\python.exe webui.py（源码
链），而引导块（首启零配置 example→config.json 等）此前 frozen-only——
源码链首启全部跳过。

守卫面（先红后绿）：
- 源码链根（tmp 仿装机）：无 config.json + example 在位 → 复制发生，
  webui.function_groups / play_audio.out_path 随 example 到位；
- config.json 已存在 → 零覆盖（用户值原样）；
- example 缺失 → 不炸不建；
- 结构 junction 目标在位 → 幂等重建；
- 重入（NiceGUI script-mode 页面重连 runpy 重执行）→ 日志 sink 不翻倍。
"""
import json
import os
import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
EXAMPLE = REPO / "config.example.json"


@pytest.fixture()
def boot_base(tmp_path, monkeypatch):
    """仿装机根：带 example、无 config.json。"""
    monkeypatch.delenv("NICEGUI_STORAGE_PATH", raising=False)
    base = tmp_path / "install"
    base.mkdir()
    shutil.copyfile(EXAMPLE, base / "config.example.json")
    return base


def test_source_chain_zero_config_copy_places_key_sections(boot_base):
    from webui import bootstrap_shared
    bootstrap_shared(boot_base)
    cfg = json.loads((boot_base / "config.json").read_text(encoding="utf-8"))
    # 前端导航/内容区唯一数据源 + my_tts 消费点必须随 example 到位
    assert cfg["webui"]["function_groups"]
    assert cfg["play_audio"]["out_path"] == "out"


def test_existing_config_never_overwritten(boot_base):
    from webui import bootstrap_shared
    existing = {"webui": {"retired_keys_notice_shown": True}, "user_marker": "keep-me"}
    (boot_base / "config.json").write_text(
        json.dumps(existing, ensure_ascii=False), encoding="utf-8")
    bootstrap_shared(boot_base)
    assert json.loads((boot_base / "config.json").read_text(encoding="utf-8")) == existing


def test_missing_example_no_copy_no_crash(tmp_path, monkeypatch):
    monkeypatch.delenv("NICEGUI_STORAGE_PATH", raising=False)
    from webui import bootstrap_shared
    base = tmp_path / "bare"
    base.mkdir()
    bootstrap_shared(base)  # 不抛
    assert not (base / "config.json").exists()


def test_junction_recreated_when_target_present(tmp_path, monkeypatch):
    monkeypatch.delenv("NICEGUI_STORAGE_PATH", raising=False)
    base = tmp_path / "install"
    base.mkdir()
    shutil.copyfile(EXAMPLE, base / "config.example.json")
    (base / "realface").mkdir()                    # 发行包内 realface/ 必在位
    (base / "models" / "realface").mkdir(parents=True)
    from webui import bootstrap_shared
    bootstrap_shared(base)
    assert (base / "realface" / "ckpts").exists()  # junction 幂等重建


def test_reentry_no_duplicate_log_sink(tmp_path_factory, monkeypatch):
    from loguru import logger as loguru_logger
    monkeypatch.delenv("NICEGUI_STORAGE_PATH", raising=False)
    from webui import bootstrap_shared
    base = tmp_path_factory.mktemp("webui_sink_session")
    shutil.copyfile(EXAMPLE, base / "config.example.json")
    bootstrap_shared(base)
    n1 = len(loguru_logger._core.handlers)
    bootstrap_shared(base)  # script-mode 页面重连 = runpy 重执行入口
    bootstrap_shared(base)
    assert len(loguru_logger._core.handlers) == n1
    assert getattr(loguru_logger, "_autolive_file_sink_installed", False)


def test_source_mode_bootstrap_frozen_stays_noop(boot_base):
    """源码态 bootstrap_frozen 必须保持纯 no-op（frozen 专属机制不外泄）。"""
    import webui
    assert webui._is_frozen() is False
    cwd, path_env = os.getcwd(), os.environ["PATH"]
    webui.bootstrap_frozen()
    assert os.getcwd() == cwd
    assert os.environ["PATH"] == path_env
