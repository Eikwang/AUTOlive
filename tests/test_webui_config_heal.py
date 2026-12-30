# -*- coding: UTF-8 -*-
"""AUTO-24 现象②残缺 config 愈合守卫（frontend/config/settings.py）。

残缺 config（诊断模式源码链首启 / 前端先写出的 6 节配置）此前静默缺
webui.function_groups（前端导航/内容区唯一数据源——缺=空壳页「没有完整
前端」）与 play_audio.out_path（my_tts 消费点——缺=TypeError）。守卫锁定
_ensure_defaults 按 config.example.json 补齐缺失顶层节、用户既有值零触碰、
已删退役键不复活（节内不深合并）。
"""
import json
import shutil
from pathlib import Path

from frontend.config.settings import Settings, _ensure_defaults

REPO = Path(__file__).resolve().parent.parent


def _mk_base(tmp_path, cfg: dict, with_example: bool = True):
    base = tmp_path / "cfgbase"
    base.mkdir()
    if with_example:
        shutil.copyfile(REPO / "config.example.json", base / "config.example.json")
    path = base / "config.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def test_stub_config_heals_missing_sections_from_example(tmp_path):
    path = _mk_base(tmp_path, {
        "audio_player": {"device_index": 2},
        "webui": {"retired_keys_notice_shown": True},
    })
    settings = Settings(str(path))
    _ensure_defaults(settings)
    cfg = json.loads(path.read_text(encoding="utf-8"))
    assert cfg["play_audio"]["out_path"] == "out"        # my_tts 消费点到位
    assert cfg["webui"]["function_groups"]               # 前端导航恢复
    assert cfg["webui"]["config_items"]                  # 结构页恢复
    assert cfg["webui"]["retired_keys_notice_shown"] is True   # 用户既有值零触碰
    assert cfg["audio_player"]["device_index"] == 2


def test_full_config_untouched_by_heal(tmp_path):
    """example 全量档 + 用户标记：愈合只增缺失节，绝不改既有节内容。
    （known-sections 子键缺省补齐属 _ensure_defaults 既有语义，不在本守卫
    断言面内——按节子集断言而非全等。）"""
    example = json.loads((REPO / "config.example.json").read_text(encoding="utf-8"))
    example["webui"]["function_groups"] = [
        {"name": "自定义分组", "icon": "star", "functions": []}]
    example["user_extra"] = {"note": "keep"}
    path = _mk_base(tmp_path, example)
    before = json.loads(path.read_text(encoding="utf-8"))
    settings = Settings(str(path))
    _ensure_defaults(settings)
    after = json.loads(path.read_text(encoding="utf-8"))
    assert set(before) <= set(after)                     # 无节丢失
    assert after["user_extra"] == before["user_extra"]
    assert after["webui"]["function_groups"] == before["webui"]["function_groups"]
    for name, section in before.items():                 # 既有节内容零替换
        if isinstance(section, dict) and isinstance(after.get(name), dict):
            assert set(section) <= set(after[name])


def test_missing_example_stub_left_alone_for_missing_sections(tmp_path):
    path = _mk_base(tmp_path, {"webui": {"retired_keys_notice_shown": True}},
                    with_example=False)
    settings = Settings(str(path))
    _ensure_defaults(settings)   # 不抛；无 example 无从补全
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "play_audio" not in data          # example 缺位时不凭空造节
    assert "function_groups" not in data["webui"] \
        and "config_items" not in data["webui"]


def test_heal_does_not_deep_merge_existing_user_sections(tmp_path):
    """节内不深合并：用户已有节的缺失子键不被 example 回填（退役键可删除语义）。"""
    example = json.loads((REPO / "config.example.json").read_text(encoding="utf-8"))
    assert "auto_run" in example["webui"]    # 前提：example webui 携带该子键
    user_webui = {"retired_keys_notice_shown": True, "dark_mode": True}
    path = _mk_base(tmp_path, {"webui": dict(user_webui)})
    settings = Settings(str(path))
    _ensure_defaults(settings)
    cfg = json.loads(path.read_text(encoding="utf-8"))
    assert cfg["webui"]["dark_mode"] is True
    assert cfg["webui"]["retired_keys_notice_shown"] is True
    assert cfg["webui"].get("auto_run") is None      # 用户节缺子键不回填
    # function_groups/config_items 属前端结构硬依赖白名单例外——缺失必须补
    assert cfg["webui"]["function_groups"]
    assert cfg["webui"]["config_items"]
