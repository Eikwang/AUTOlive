# -*- coding: utf-8 -*-
"""动作编排三问题根修守卫（2026-12-21 用户实测反馈批次）。

问题 1（素材段名配置不生效）：素材添加表单「素材段名」单选填写时被忽略——
_publish_material 的段名规划分支只实现了「多选=前缀」与「留空=文件名派生」，
「单选且填写=直接使用」只写在注释里没写进代码（choreography.py 段名规划
ternary），用户填写的段名恒被视频文件名派生名覆盖。守卫=规划纯函数
_plan_material_names 的三形态断言。

问题 2（已有规则无法修改，最重）：_render_rules 的上场/主线/切换方式/离场
四个 ui.select 的 on_change 闭包晚绑定——`lambda e: seq.setdefault(...)`
未按同函数既有模式（r=rule/tr=tier/o=ov 默认参绑定）绑定 seq，循环结束后
闭包单元恒指向最后一条规则的 sequence：任何非末位规则的段选择修改实际写进
末位规则，应用时 POST 体携带未修改数据（运行中=假生效、落盘=旧值、重启=
回原配置；刷新页面回显 choreo_node 快照自然仍是原配置）。守卫=子进程构建
双规则页面、触发首规则上场下拉、断言修改落点。

问题 3（热重启异常信息堆积）：热重启（stop+run）的 stop_programs 未按设计
注释「独立 ManagedProcess 注册，stop_programs 独立停止」显式停
realface_cam_daemon——该进程被 _reap_orphan_processes 按特征收尸误杀
（cmdline 含 realtime_serve 标记+仓库根路径；psutil kill 在 Windows=
TerminateProcess(SIGTERM) → 实测退出码 15），死句柄滞留 my_subprocesses，
监控线程报「外围程序退出（exit=15）」——每次热重启累积一条。守卫=
stop_programs 必须计划内停 cam_daemon（句柄出表），监控对计划内停服静默。

运行方式：runtime312 解释器（系统 python 无 pytest）。
"""
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


# ======================================================================
# 问题 1：素材段名规划（单选填写=直接使用）
# ======================================================================

def _plan(videos, seg_input):
    from frontend.ui.tabs.choreography import _plan_material_names
    return _plan_material_names(videos, seg_input)


def test_plan_single_video_with_typed_name_uses_typed_name():
    """单选+填写段名=直接使用（用户报障主路径：曾恒被文件名派生覆盖）。"""
    plan = _plan([r"C:\vids\dance_show.mp4"], "dance_1")
    assert plan == [("dance_1", r"C:\vids\dance_show.mp4")]


def test_plan_single_video_empty_name_derives_from_filename():
    """单选+留空=文件名派生（既有语义保持）。"""
    plan = _plan([r"C:\vids\my clip.mp4"], "")
    (seg, _video), = plan
    assert seg == "my_clip"


def test_plan_multi_video_with_typed_name_uses_prefix():
    """多选+填写段名=前缀_1.._N（既有语义保持）。"""
    plan = _plan([r"C:\a.mp4", r"C:\b.mp4", r"C:\c.mp4"], "team")
    assert [seg for seg, _ in plan] == ["team_1", "team_2", "team_3"]


def test_plan_typed_name_sanitized_to_backend_whitelist():
    """填写段名清洗为后端白名单字符（^[A-Za-z0-9_-]{1,64}$）：
    空格/非法字符→下划线；纯非法（清洗后为空）→回退文件名派生。"""
    plan = _plan([r"C:\vids\orig_name.mp4"], "my dance 1!")
    (seg, _), = plan
    assert seg == "my_dance_1"
    # 纯中文段名清洗后为空 → 回退文件名派生（后端白名单不支持中文目录名）
    plan2 = _plan([r"C:\vids\orig_name.mp4"], "开场舞")
    (seg2, _), = plan2
    assert seg2 == "orig_name"


# ======================================================================
# 问题 2：规则序列下拉闭包晚绑定（子进程构建+触发）
# ======================================================================

_TWO_RULES = {
    "enable": True,
    "default_mode": "single",
    "default_segments": ["pool_1"],
    "rules": [
        {
            "rule_id": "r1", "trigger_type": "gift", "match": "",
            "pred_version": "new", "interrupt": "standard",
            "sequence": {
                "enter": {"segment": "e1", "switch_at": "segment_end"},
                "main": {"segment": "m1", "switch_at": "segment_end"},
                "exit": {"segment": "x1", "switch_at": "segment_end"},
            },
            "emotion_tiers": [],
        },
        {
            "rule_id": "r2", "trigger_type": "keyword", "match": "hi",
            "pred_version": "new", "interrupt": "standard",
            "sequence": {
                "enter": {"segment": "e2", "switch_at": "segment_end"},
                "main": {"segment": "m2", "switch_at": "segment_end"},
                "exit": {"segment": "x2", "switch_at": "segment_end"},
            },
            "emotion_tiers": [],
        },
    ],
}


def _run_binding_child() -> bool:
    """子进程断言主体：双规则页面，触发 r1 上场下拉，断言修改落点。"""
    import asyncio

    async def _build_and_fire() -> None:
        import nicegui.ui as nui
        from nicegui.testing.user_simulation import user_simulation

        import frontend.ui.tabs.choreography as ch

        # 观察缝：deepcopy→恒等（choreo_node 即传入 config 的 choreography 节，
        # 修改直接可断言；仅测试子进程内生效）
        ch._copy = SimpleNamespace(deepcopy=lambda x: x)

        created = []
        _real_select = nui.select

        def _recording_select(*a, **k):
            el = _real_select(*a, **k)
            created.append(el)
            return el

        nui.select = _recording_select

        config = {"api_port": 8082, "choreography": _TWO_RULES}

        from nicegui import ui

        async with user_simulation() as user:
            # 页面注册必须在 user_simulation 上下文内（全局重置会清掉
            # 进入前注册的路由——沿 test_choreography_ui_smoke 模式）
            @ui.page("/choreo-binding")
            def _page():
                ch.create_choreography_tab(
                    config=config,
                    theme_config={"card": "", "switch_internal": ""},
                    set_config_callback=lambda *a, **k: None,
                )

            await user.open("/choreo-binding")

        nui.select = _real_select

        # 按标签定位四个序列下拉（每规则各一；创建序=规则序）
        def _selects(label):
            return [el for el in created if getattr(el, "label", "") == label]

        r1_enter = _selects("上场（可选）")[0]
        r2_enter = _selects("上场（可选）")[1]
        r1_main = _selects("主线（必选）")[0]
        r1_switch = _selects("切换方式（主线）")[0]
        r1_exit = _selects("离场（可选）")[0]

        # 模拟用户在规则 1（非末位）改三段+切换方式
        r1_enter._handle_value_change("NEW_E")
        r1_main._handle_value_change("NEW_M")
        r1_switch._handle_value_change("immediate")
        r1_exit._handle_value_change("NEW_X")

        rules = config["choreography"]["rules"]
        assert rules[0]["sequence"]["enter"]["segment"] == "NEW_E", (
            f"规则1上场修改丢失（落点={rules[0]['sequence']['enter']['segment']}）"
            "——序列下拉 on_change 闭包未绑定 seq（晚绑定写进末位规则）")
        assert rules[0]["sequence"]["main"]["segment"] == "NEW_M", "规则1主线修改丢失"
        assert rules[0]["sequence"]["main"]["switch_at"] == "immediate", "规则1切换方式修改丢失"
        assert rules[0]["sequence"]["exit"]["segment"] == "NEW_X", "规则1离场修改丢失"
        # 末位规则不受波及（晚绑定缺陷的受害面）
        assert rules[1]["sequence"]["enter"]["segment"] == "e2", (
            f"末位规则被误写（enter={rules[1]['sequence']['enter']['segment']}）"
            "——晚绑定闭包把规则1的修改写进了末位规则")
        assert rules[1]["sequence"]["main"]["segment"] == "m2"
        # 未触发的 r2 下拉对象值不被误改（改的是 r1 的控件）
        assert r2_enter.value == "e2"

    return asyncio.run(_build_and_fire())


def test_rule_sequence_edit_lands_in_edited_rule():
    """守卫（问题 2）：非末位规则的序列段修改必须落进该规则本身。

    子进程隔离（沿 test_choreography_ui_smoke 模式——nicegui 全局态不还原）。
    """
    env = os.environ.copy()
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"  # 子进程中文断言消息不落 GBK 乱码
    r = subprocess.run(
        [sys.executable, os.path.abspath(__file__), "--binding-child"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180, env=env, cwd=ROOT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert r.returncode == 0, (
        f"规则编辑落点守卫子进程失败（rc={r.returncode}）\n"
        + str(getattr(r, "stdout", "")[-2000:]) + str(getattr(r, "stderr", "")[-2000:]))


# ======================================================================
# 问题 3：热重启计划内停服 cam_daemon 不报异常
# ======================================================================

@pytest.fixture(autouse=True)
def _quiet_nicegui(monkeypatch):
    """ui.notify/timer 静默化（沿 test_status_bar 模式）；缓冲每测试独立。"""
    import nicegui.ui as nicegui_ui

    calls = []

    def _record(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(nicegui_ui, "notify", _record)
    monkeypatch.setattr("frontend.main.threading.Timer", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(nicegui_ui, "timer", MagicMock())
    from frontend.main import AutoliveApp
    AutoliveApp._shared_exception_buffer.clear()
    nicegui_ui.NOTIFY_CALLS = calls
    return calls


def _fake_autolive(tmp_path):
    from frontend.main import AutoliveApp
    app = AutoliveApp.__new__(AutoliveApp)
    app.config = MagicMock()
    app.config._config = {}
    app.my_subprocesses = {}
    app.running_flag = False
    app.base_path = str(tmp_path)
    return app


def test_stop_programs_planned_stops_cam_daemon(tmp_path, monkeypatch):
    """守卫（问题 3）：stop_programs 必须计划内停 realface_cam_daemon
    （句柄出表）——收尸误杀+监控误报的根修面。"""
    from frontend.main import AutoliveApp

    app = _fake_autolive(tmp_path)
    live_daemon = MagicMock()
    live_daemon.poll.return_value = None
    live_daemon.pid = 4242
    app.my_subprocesses = {
        "realface_cam_daemon": live_daemon,
        "realface_realtime": MagicMock(pid=1),
        "fastrag": MagicMock(pid=2),
        "main": MagicMock(pid=3),
    }
    app.running_flag = True

    stopped = []
    monkeypatch.setattr(AutoliveApp, "stop_program",
                        lambda self, name: (stopped.append(name),
                                            app.my_subprocesses.pop(name, None)))
    reaped = []
    monkeypatch.setattr(AutoliveApp, "_reap_orphan_processes", lambda self: reaped)

    app.stop_programs()

    assert "realface_cam_daemon" in stopped, (
        f"stop_programs 未计划内停 realface_cam_daemon（停了 {stopped}）——"
        "该进程被收尸按 realtime_serve 特征误杀（exit=15）且死句柄滞留"
        "my_subprocesses 被监控报「外围程序退出」")
    assert "realface_cam_daemon" not in app.my_subprocesses, (
        "cam_daemon 死句柄未出表——监控线程将报「外围程序退出（exit=15）」")


def test_hot_restart_no_peripheral_exception_for_cam_daemon(tmp_path, monkeypatch):
    """守卫（问题 3）端到端：stop_programs → 监控 tick（running_flag 已复位
    True）不再产生 cam_daemon 的「外围程序退出」条目/notify。"""
    import nicegui.ui as nicegui_ui
    from frontend.main import AutoliveApp

    app = _fake_autolive(tmp_path)
    dead_daemon = MagicMock()
    dead_daemon.poll.return_value = 15
    app.my_subprocesses = {"realface_cam_daemon": dead_daemon}
    app.running_flag = True

    # 真实 stop_program 语义（kill 后句柄出表）——计划内停服后监控无对象可报
    monkeypatch.setattr(AutoliveApp, "stop_program",
                        lambda self, name: app.my_subprocesses.pop(name, None))
    monkeypatch.setattr(AutoliveApp, "_reap_orphan_processes", lambda self: None)

    app.stop_programs()
    app.running_flag = True  # 重启链拉回运行态后监控 tick
    app._monitor_subprocesses()

    assert not any(e["module"] == "realface_cam_daemon"
                   for e in AutoliveApp.recent_exceptions()), (
        "热重启后监控仍报 cam_daemon「外围程序退出」——计划内停服被误报为异常")
    assert nicegui_ui.NOTIFY_CALLS == [] or not any(
        "realface_cam_daemon" in str(c.get("message", ""))
        for c in nicegui_ui.NOTIFY_CALLS), "cam_daemon 计划内停服仍弹 notify"


if __name__ == "__main__":
    if "--binding-child" in sys.argv:
        try:
            _run_binding_child()
        except AssertionError as e:
            print(f"[binding] FAILED: {e}", file=sys.stderr)
            sys.exit(1)
        print("[binding] ok", file=sys.stderr)
        sys.exit(0)
    sys.exit(0)
