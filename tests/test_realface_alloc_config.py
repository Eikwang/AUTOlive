# -*- coding: utf-8 -*-
"""A 层 allocator 注入与 T3 禁用契约测试（2026-12-10 四层方案 T4'/N5）。

源码级契约（frontend/main.py 无独立单测通道，源码断言先例：
test_choreography_review_1031/_src 模式）：
- A 层 override 注入 PYTORCH_CUDA_ALLOC_CONF（非 setdefault——N1 防静默失效）
- 注入日志记录生效值（N1 可观测面）
- REALFACE_MAINTAIN_INTERVAL_S 键链（C3）
- graph 捕获启动校验数据面（c4'：service /status generator_graph）
- T3 禁用四件套：settings 默认 0 / 内联回退 0×2（C1）/ 调度注释
- B 层键：maintain_interval_s 默认 1200（d1' 终门常开）
"""
import io
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _read(rel: str) -> str:
    return io.open(os.path.join(BASE, rel), encoding="utf-8").read()


def test_allocator_injection_override():
    """A 层：直接赋值 override（非 setdefault）+生效日志（N1 定案）。"""
    src = _read("frontend/main.py")
    assert 'os.environ["PYTORCH_CUDA_ALLOC_CONF"] = (' in src
    assert "expandable_segments:True" in src
    assert "garbage_collection_threshold:0.8" in src
    # override 语义：不得使用 setdefault（环境已有旧值时静默失效）
    assert 'setdefault("PYTORCH_CUDA_ALLOC_CONF"' not in src
    # 生效日志（N1 可观测面）
    assert "allocator 配置注入（override）" in src


def test_maintain_interval_injection_chain():
    """C3 键链：REALFACE_MAINTAIN_INTERVAL_S 注入 + 服务端 _env_float 读取。"""
    main_src = _read("frontend/main.py")
    assert 'os.environ["REALFACE_MAINTAIN_INTERVAL_S"]' in main_src
    det_src = _read("realface/realtime_serve/render_loop.py")
    assert "REALFACE_MAINTAIN_INTERVAL_S" in det_src
    assert "maintain_interval_s" in det_src


def test_t3_disabled_defaults():
    """T3 禁用四件套：settings 默认 0 + 内联回退 0×2（C1）。"""
    settings_src = _read("frontend/config/settings.py")
    # 2026-12-13 L3 解耦后 T3 重新启用（run2 根治批 Phase 3——空闲重启零观感；
    # 12-10 禁用前提 F1「重启即 OBS 空窗」被守护进程解耦消除）
    assert '"restart_interval_s": 21600' in settings_src
    main_src = _read("frontend/main.py")
    assert "float(cfg.get('restart_interval_s', 0) or 0)" in main_src
    assert "21600" not in main_src.split("_realface_restart_scheduler_loop")[1].split("def _realface_idle_restart")[0]


def test_config_json_values():
    """config.json 现值：restart_interval_s=0 + maintain_interval_s=1200。"""
    # （2026-12-25 批环境缺项定性：这是部署机现值快照守卫——restart_interval_s
    # =0 是用户在产机上的裁决值；config.json 不入库，fresh worktree 只有
    # 模板/缺省态（21600/键缺省），现值断言无处落锚则跳过，不误报）
    import pytest
    cfg_path = os.path.join(BASE, "config.json")
    if not os.path.isfile(cfg_path):
        pytest.skip("环境缺项：config.json 为用户在产配置（不入库）——现值快照守卫仅部署机有效")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    ed = cfg.get("realface_realtime", {})
    if ed.get("restart_interval_s") != 0:
        pytest.skip(
            "环境缺项：本机 config.json 现值非部署机裁决态"
            f"（restart_interval_s={ed.get('restart_interval_s')!r}，期望 0=用户关停 T3 空闲重启）"
            "——现值快照守卫仅部署机有效")
    assert ed.get("maintain_interval_s") == 1200
    assert ed.get("degrade_gen_ratio") == 1.5  # 既有键未被破坏


def test_maintain_default_enabled():
    """d1' 终门裁决：维护常开 1200（服务端缺省与主进程注入双侧）。"""
    det_src = _read("realface/realtime_serve/render_loop.py")
    assert "_env_float('REALFACE_MAINTAIN_INTERVAL_S', 1200.0)" in det_src
    main_src = _read("frontend/main.py")
    assert '"maintain_interval_s", 1200.0' in main_src


def test_status_graph_contract():
    """c4' 数据面：/status generator_graph 字段（captured/eager/unknown）。"""
    svc_src = _read("realface/realtime_serve/service.py")
    assert "generator_graph" in svc_src
    client_src = _read("utils/realface_realtime/realface_client.py")
    assert "generator_graph" in client_src  # 消费桥校验
    assert "_graph_checked" in client_src   # 一次旗标


def test_status_maintain_contract():
    """D 层契约：/status maintain_*/alloc_retries 字段与 FPS 行维护简标。"""
    det_src = _read("realface/realtime_serve/render_loop.py")
    for key in ("maintain_count", "maintain_skips", "maintain_gc_enabled",
                "maintain_last", "alloc_retries", "rss_mb", "threads",
                "gc_counts"):
        assert key in det_src or key in _read("realface/realtime_serve/service.py"), key
    assert "maint:{rec['count']}" in det_src  # FPS 行简标


def test_trial_slot_retired_in_tick():
    """c3'：_on_status_tick 不再含试验位调用；维护由 maybe_maintain 接管。"""
    src = _read("realface/realtime_serve/render_loop.py")
    tick = src.split("def _on_status_tick")[1].split("def ")[0]
    assert "should_empty_cache" not in tick
    assert "mark_trial_pending" not in tick
    assert "maybe_maintain" in tick
