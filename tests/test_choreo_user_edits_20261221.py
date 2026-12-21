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
        _real_input = nui.input

        def _recording_select(*a, **k):
            el = _real_select(*a, **k)
            created.append(el)
            return el

        def _recording_input(*a, **k):
            el = _real_input(*a, **k)
            created.append(el)
            return el

        nui.select = _recording_select
        nui.input = _recording_input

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
        nui.input = _real_input

        # 按标签定位四个序列下拉（每规则各一；创建序=规则序）
        def _selects(label):
            return [el for el in created if getattr(el, "label", "") == label]

        r1_enter = _selects("上场（可选）")[0]
        r2_enter = _selects("上场（可选）")[1]
        r1_main = _selects("主线（必选）")[0]
        r1_switch = _selects("切换方式（主线）")[0]
        r1_exit = _selects("离场（可选）")[0]

        # 模拟用户在规则 1（非末位）编辑参数：匹配值（FormField.create_input
        # = ui.input；2026-12-21 回归批次补充——用户措辞「编辑已有规则的参数」）
        def _inputs(label_prefix):
            return [el for el in created
                    if getattr(el, "label", "") and
                    str(getattr(el, "label", "")).startswith(label_prefix)]

        r1_match = _inputs("匹配值")[0]
        r2_match = _inputs("匹配值")[1]
        r1_match._handle_value_change("NEW_KEYWORD")

        # 模拟用户在规则 1（非末位）改三段+切换方式
        r1_enter._handle_value_change("NEW_E")
        r1_main._handle_value_change("NEW_M")
        r1_switch._handle_value_change("immediate")
        r1_exit._handle_value_change("NEW_X")

        rules = config["choreography"]["rules"]
        assert rules[0]["match"] == "NEW_KEYWORD", (
            f"规则1匹配值修改丢失（落点={rules[0]['match']}）——参数输入闭包未绑定 rule")
        assert rules[1]["match"] == "hi", (
            f"末位规则被误写（match={rules[1]['match']}）")
        assert r2_match.value == "hi"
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


def _run_delete_child() -> bool:
    """子进程断言主体：删除规则 → 断言配置落盘 → 重载不再出现。

    2026-12-21 用户实测回归（部署已在 b0ffac29）：删除只改页面快照
    choreo_node，持久化依赖用户手动点「应用」——删除后刷新页面规则重现。
    守卫=点删除按钮 → 自动走应用链（main 不可达=降级窄写）→ tmp 落盘
    断言 + 重载断言。
    """
    import asyncio
    import json as _json
    import tempfile

    async def _delete_and_assert() -> None:
        import nicegui.ui as nui
        from nicegui.testing.user_simulation import user_simulation
        import requests as _requests

        import frontend.config.settings as _settings
        import frontend.ui.tabs.choreography as ch

        ch._copy = SimpleNamespace(deepcopy=lambda x: x)

        created = []
        buttons = []
        _real_select = nui.select
        _real_button = nui.button

        def _recording_select(*a, **k):
            el = _real_select(*a, **k)
            created.append(el)
            return el

        def _recording_button(*a, **k):
            el = _real_button(*a, **k)
            buttons.append(el)
            return el

        nui.select = _recording_select
        nui.button = _recording_button

        # main 不可达 → 走 webui 降级窄写（守卫断言的就是这条落盘链）
        real_post = _requests.post

        def _conn_refused(*a, **k):
            raise _requests.exceptions.ConnectionError("refused")

        _requests.post = _conn_refused

        # 隔离的 tmp config.json（webui 降级窄写的目标）；用真实 Settings
        # init_config 指向 tmp（打桩 get_config 会被子进程内真实调用绕过）
        node = _json.loads(_json.dumps(_TWO_RULES))
        full_cfg = {"api_port": 8082, "choreography": node}
        tmpdir = tempfile.mkdtemp()
        cfg_path = os.path.join(tmpdir, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            _json.dump(full_cfg, f, ensure_ascii=False)

        _settings.init_config(cfg_path)

        config = {"api_port": 8082, "choreography": node}

        try:
            from nicegui import ui

            async with user_simulation() as user:
                @ui.page("/choreo-delete")
                def _page():
                    ch.create_choreography_tab(
                        config=config,
                        theme_config={"card": "", "switch_internal": ""},
                        set_config_callback=lambda *a, **k: None,
                    )

                await user.open("/choreo-delete")

                # 删除按钮定位：icon=delete，创建序=规则序（问题 2 诉求：带文字）
                del_btns = [b for b in buttons if b._props.get("icon") == "delete"]
                assert len(del_btns) == 2, f"删除按钮数异常：{len(del_btns)}"
                # UI 改动诉求守卫：删除按钮必须带文字（曾仅图标不显眼）
                label = str(del_btns[0]._props.get("label")
                            or getattr(del_btns[0], "text", "") or "")
                assert label == "删除", (
                    f"删除按钮无文字（label={label!r}）——用户要求带文字按钮")

                # 触发规则 1（首条）的删除按钮 click
                # （_event_listeners 是 dict[id, Listener]；交互须在
                # user_simulation 上下文内进行——上下文退出后 client/slot
                # 状态不再代表生产运行态，调度任务会静默夭折）
                from nicegui.events import GenericEventArguments
                for l in list(del_btns[0]._event_listeners.values()):
                    if getattr(l, "type", "") == "click" and callable(getattr(l, "handler", None)):
                        l.handler(GenericEventArguments(sender=del_btns[0],
                                                        client=del_btns[0].client, args={}))

                # 删除即走应用链（async 任务被 handle_event 调度）——让出循环执行
                for _ in range(50):
                    await asyncio.sleep(0.02)

                # 页面快照已删
                rules_now = config["choreography"]["rules"]
                assert [r["rule_id"] for r in rules_now] == ["r2"], (
                    f"删除后页面规则={[r.get('rule_id') for r in rules_now]}")
                # 配置落盘（降级窄写目标=tmp config.json）
                with open(cfg_path, encoding="utf-8") as f:
                    disk = _json.load(f)
                disk_rules = (disk.get("choreography") or {}).get("rules") or []
                assert [r["rule_id"] for r in disk_rules] == ["r2"], (
                    f"删除未落盘（磁盘规则={[r.get('rule_id') for r in disk_rules]}）——"
                    "删除只改 UI 未写配置（用户实测：刷新页面规则重现）")
                # 重载页面状态不再出现（新快照读盘面）
                reloaded = _json.loads(_json.dumps(disk["choreography"]))
                assert all(r["rule_id"] != "r1" for r in reloaded["rules"])
        finally:
            nui.select = _real_select
            nui.button = _real_button
            _requests.post = real_post

    return asyncio.run(_delete_and_assert())


def test_rule_delete_persists_and_button_has_text():
    """守卫（2026-12-21 回归批次）：删除规则必须走应用链落盘（重载不再出现）；
    删除按钮必须带文字（用户直接 UI 诉求）。子进程隔离沿 smoke 模式。"""
    env = os.environ.copy()
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run(
        [sys.executable, os.path.abspath(__file__), "--delete-child"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180, env=env, cwd=ROOT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert r.returncode == 0, (
        f"删除持久化守卫子进程失败（rc={r.returncode}）"
        + str(getattr(r, "stdout", "")[-2000:]) + str(getattr(r, "stderr", "")[-2000:]))


# ======================================================================
# 第三批（2026-12-21 二次反馈）：素材显示名/目录名两层 + 删除素材 slot 报错
# ======================================================================

def _plan_disp(videos, seg_input):
    from frontend.ui.tabs.choreography import _plan_material_displays
    return _plan_material_displays(videos, seg_input)


def test_plan_displays_chinese_single_fill():
    """单选+中文填写=显示名保留中文；目录名仍文件名派生（白名单不放松）。"""
    disp = _plan_disp([r"C:\vids\dance_show.mp4"], "打赏镜头")
    assert disp == ["打赏镜头"]
    seg = _plan([r"C:\vids\dance_show.mp4"], "打赏镜头")[0][0]
    assert seg == "dance_show"


def test_plan_displays_prefix_and_empty():
    """多选+填写=显示名带序号后缀；留空=无显示名（回退目录名）。"""
    disp = _plan_disp(["a.mp4", "b.mp4"], "舞蹈")
    assert disp == ["舞蹈_1", "舞蹈_2"]
    segs = [s for s, _ in _plan(["a.mp4", "b.mp4"], "舞蹈")]
    assert "舞蹈" not in " ".join(segs)
    assert _plan_disp(["a.mp4"], "") == [""]


class TestMaterialDisplayBackend:
    """后端守卫：display 入 sidecar 元数据、校验、清单透出、发布链落盘。"""

    def test_meta_defaults_carry_display(self):
        from utils.realface_realtime.materials import _META_DEFAULTS
        assert "display" in _META_DEFAULTS
        assert _META_DEFAULTS["display"] is None

    def test_display_set_get_roundtrip_persists(self, tmp_path, monkeypatch):
        import json as _json
        import utils.realface_realtime.materials as materials
        meta_file = tmp_path / "meta.json"
        meta_file.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(materials, "_meta_path", lambda: str(meta_file))
        materials.set_material_meta("seg_a", display="镜头一")
        disk = _json.loads(meta_file.read_text(encoding="utf-8"))
        assert disk["seg_a"]["display"] == "镜头一"
        assert materials.get_material_meta("seg_a")["display"] == "镜头一"

    def test_display_validation(self, tmp_path, monkeypatch):
        import json as _json
        import pytest
        import utils.realface_realtime.materials as materials
        meta_file = tmp_path / "meta.json"
        meta_file.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(materials, "_meta_path", lambda: str(meta_file))
        with pytest.raises(materials.MaterialError):
            materials.set_material_meta("seg_a", display="x" * 65)
        # 空白显示名=不落盘（回退目录名语义）
        materials.set_material_meta("seg_a", display="   ")
        disk = _json.loads(meta_file.read_text(encoding="utf-8"))
        assert "display" not in disk.get("seg_a", {})

    def test_publish_signature_has_display_and_dir_whitelist_intact(self):
        import inspect
        import pytest
        from utils.realface_realtime.materials import MaterialError, publish_material
        assert "display" in inspect.signature(publish_material).parameters
        with pytest.raises(MaterialError):
            publish_material({}, r"C:\nonexistent.mp4", "中文段名")

    def test_list_materials_carries_display(self, tmp_path, monkeypatch):
        import json as _json
        import utils.realface_realtime.materials as materials
        char_dir = tmp_path / "char"
        (char_dir / "orifra" / "seg_a").mkdir(parents=True)
        (char_dir / "count" / "seg_a").mkdir(parents=True)
        (char_dir / "metadata").mkdir(parents=True)
        (char_dir / "facemark").mkdir(parents=True)
        (char_dir / "metadata" / "seg_a.npy").write_bytes(b"")
        (char_dir / "facemark" / "seg_a.npy").write_bytes(b"")
        meta_file = tmp_path / "meta.json"
        meta_file.write_text('{"seg_a": {"display": "镜头一", "type": "main"}}',
                             encoding="utf-8")
        monkeypatch.setattr(materials, "_meta_path", lambda: str(meta_file))
        monkeypatch.setattr(materials, "resolve_character_dir", lambda cfg: str(char_dir))
        monkeypatch.setattr(materials, "service_status", lambda cfg, timeout=2.0: None)
        monkeypatch.setattr(materials, "collect_references", lambda cfg: {"seg_a": []})
        out = materials.list_materials({})
        item = next(i for i in out["items"] if i["segment"] == "seg_a")
        assert item["display"] == "镜头一"


def _run_material_child() -> None:
    """子进程守卫：添加素材填中文段名 → publish 载荷 display=中文+segment=英文
    目录名；素材列表行与规则/池下拉显示中文（label），引用值仍为目录名。"""
    import asyncio
    import json as _json
    import tempfile

    async def _display_and_assert() -> None:
        import nicegui.ui as nui
        from nicegui.testing.user_simulation import user_simulation
        import requests as _requests
        from nicegui.events import GenericEventArguments

        import frontend.ui.tabs.choreography as ch

        vid = os.path.join(tempfile.mkdtemp(), "video1.mp4")
        with open(vid, "wb") as f:
            f.write(b"x")

        # 视频选择器替身（走真实 _open_video_picker 链填充 _picked_videos）
        class _FakePicker:
            def __init__(self, *a, **k):
                pass

            def __await__(self):
                async def _c():
                    return [vid]
                return _c().__await__()

        _real_picker = ch.LocalFilePicker
        ch.LocalFilePicker = _FakePicker

        items = [{"segment": "seg_a", "display": "镜头一", "type": "main",
                  "total_frames": 75, "references": []}]
        published = []
        real_get, real_post = _requests.get, _requests.post

        class _R:
            def __init__(self, body):
                self.status_code = 200
                self._body = body

            def json(self):
                return self._body

        def _fake_get(url, **k):
            if url.endswith("/realface_materials/task"):
                return _R({"state": "done", "stage": "完成"})
            if url.endswith("/realface_materials"):
                return _R({"items": [dict(i) for i in items], "service_online": False})
            return _R({})

        def _fake_post(url, **k):
            if url.endswith("/realface_materials/publish"):
                published.append(dict(k.get("json") or {}))
                return _R({"accepted": True, "task": {"state": "done"}})
            raise AssertionError(f"unexpected POST {url}")

        _requests.get, _requests.post = _fake_get, _fake_post

        node = {"enable": False, "rules": [{
            "rule_id": "r1", "trigger_type": "gift", "match": "A",
            "sequence": {"main": {"segment": "seg_a"}},
        }], "default_segments": []}
        config = {"api_port": 8082, "webui": {"port": 8086},
                  "choreography": node}
        with ch._CHOREO_AVAIL_LOCK:
            ch._CHOREO_AVAIL["typed"] = {"items": [dict(i) for i in items]}
            ch._CHOREO_AVAIL["typed_sig"] = (("seg_a", "main"),)

        inputs, selects, buttons, labels = [], [], [], []
        _real_input, _real_select = nui.input, nui.select
        _real_button, _real_label = nui.button, nui.label

        def _rec_input(*a, **k):
            el = _real_input(*a, **k)
            inputs.append(el)
            return el

        def _rec_select(*a, **k):
            el = _real_select(*a, **k)
            selects.append(el)
            return el

        def _rec_button(*a, **k):
            el = _real_button(*a, **k)
            buttons.append(el)
            return el

        def _rec_label(*a, **k):
            el = _real_label(*a, **k)
            labels.append(el)
            return el

        nui.input, nui.select = _rec_input, _rec_select
        nui.button, nui.label = _rec_button, _rec_label

        try:
            from nicegui import ui

            async with user_simulation() as user:
                @ui.page("/choreo-display")
                def _page():
                    ch.create_choreography_tab(
                        config=config,
                        theme_config={"card": "", "switch_internal": ""},
                        set_config_callback=lambda *a, **k: None,
                    )

                await user.open("/choreo-display")
                # 素材列表行显示中文显示名
                await asyncio.sleep(0.3)
                assert any(getattr(l, "text", "") == "镜头一" for l in labels), (
                    "素材列表行未显示中文显示名「镜头一」")
                # 下拉候选：label=中文显示名、value=目录名
                opt_hits = [s for s in selects
                            if "seg_a" in (s.options or {})
                            and str((s.options or {}).get("seg_a", "")).find("镜头一") >= 0]
                assert opt_hits, (
                    "下拉候选未显示中文显示名（options="
                    + repr([s.options for s in selects if "seg_a" in (s.options or {})])
                    + "）")
                # 选视频（替身选择器）→ 添加素材：中文填写 → display=中文、
                # segment=英文目录名派生
                pick_btn = next(b for b in buttons if getattr(b, "text", "") == "选择视频文件")
                for l in list(pick_btn._event_listeners.values()):
                    if getattr(l, "type", "") == "click" and callable(getattr(l, "handler", None)):
                        l.handler(GenericEventArguments(sender=pick_btn,
                                                        client=pick_btn.client, args={}))
                await asyncio.sleep(0.2)
                seg_input = next(i for i in inputs
                                 if str(i._props.get("label") or "").startswith(("素材段名", "素材显示名")))
                seg_input.value = "打赏镜头"
                add_btn = next(b for b in buttons if getattr(b, "text", "") == "添加到素材库")
                for l in list(add_btn._event_listeners.values()):
                    if getattr(l, "type", "") == "click" and callable(getattr(l, "handler", None)):
                        l.handler(GenericEventArguments(sender=add_btn,
                                                        client=add_btn.client, args={}))
                for _ in range(50):
                    await asyncio.sleep(0.02)
                    if published:
                        break
                await asyncio.sleep(0.2)
                assert published, "添加素材未发出 publish 请求"
                payload = published[0]
                assert payload.get("display") == "打赏镜头", (
                    f"publish 载荷缺中文显示名（payload={payload}）")
                assert payload.get("segment") == "video1", (
                    f"目录名应文件名派生为英文（payload={payload}）")
        finally:
            nui.input, nui.select = _real_input, _real_select
            nui.button, nui.label = _real_button, _real_label
            _requests.get, _requests.post = real_get, real_post
            ch.LocalFilePicker = _real_picker

    return asyncio.run(_display_and_assert())


def _run_matdel_child() -> None:
    """子进程守卫：删除素材确认链中清单刷新销毁菜单 slot 后，notify 不再抛
    'The parent element this slot belongs to has been deleted.'（用户实测
    控制台报错；先证后修——修复前本守卫 RED）。"""
    import asyncio
    import json as _json
    import tempfile

    async def _delete_and_assert() -> None:
        import nicegui.ui as nui
        from nicegui.testing.user_simulation import user_simulation
        import requests as _requests
        from nicegui import core

        import frontend.ui.tabs.choreography as ch

        items = [{"segment": "seg_a", "type": "main", "total_frames": 75,
                  "references": []}]
        real_get, real_post = _requests.get, _requests.post

        class _R:
            def __init__(self, body, code=200):
                self.status_code = code
                self._body = body

            def json(self):
                return self._body

        def _fake_get(url, **k):
            if url.endswith("/realface_materials/task"):
                return _R({"state": "idle"})
            if url.endswith("/realface_materials"):
                return _R({"items": [dict(i) for i in items], "service_online": False})
            return _R({})

        def _fake_post(url, **k):
            if url.endswith("/realface_materials/delete"):
                import time
                time.sleep(1.0)  # 模拟 GB 级 rmtree——刷新窗口竞态
                return _R({"ok": True, "segment": "seg_a"})
            raise AssertionError(f"unexpected POST {url}")

        _requests.get, _requests.post = _fake_get, _fake_post

        config = {"api_port": 8082, "webui": {"port": 8086},
                  "choreography": {"enable": False, "rules": [],
                                   "default_segments": []}}
        with ch._CHOREO_AVAIL_LOCK:
            ch._CHOREO_AVAIL["typed"] = {"items": [dict(i) for i in items]}
            ch._CHOREO_AVAIL["typed_sig"] = (("seg_a", "main"),)

        buttons, item_els = [], []
        _real_button, _real_item = nui.button, nui.item

        def _rec_button(*a, **k):
            el = _real_button(*a, **k)
            buttons.append(el)
            return el

        def _rec_item(*a, **k):
            el = _real_item(*a, **k)
            item_els.append(el)
            return el

        nui.button, nui.item = _rec_button, _rec_item

        excs = []
        _real_handle_exc = core.app.handle_exception
        core.app.handle_exception = lambda e: excs.append(e)

        from nicegui import ui
        from nicegui.events import GenericEventArguments

        def _fire(el):
            for l in list(el._event_listeners.values()):
                if getattr(l, "type", "") == "click" and callable(getattr(l, "handler", None)):
                    l.handler(GenericEventArguments(sender=el, client=el.client, args={}))

        try:
            async with user_simulation() as user:
                @ui.page("/choreo-matdel")
                def _page():
                    ch.create_choreography_tab(
                        config=config,
                        theme_config={"card": "", "switch_internal": ""},
                        set_config_callback=lambda *a, **k: None,
                    )

                await user.open("/choreo-matdel")
                await asyncio.sleep(0.5)  # 等 0.1s 一次性清单 timer 渲染素材列表
                built = len(buttons)
                # ui.item 的文本在子 item_section 的 .text（TextElement）
                def _item_text(i):
                    for sec in i:
                        t = getattr(sec, "text", "")
                        if t:
                            return t
                    return ""
                del_item = next(i for i in item_els if _item_text(i) == "删除")
                _fire(del_item)
                await asyncio.sleep(0.3)
                dlg_del = next(b for b in buttons[built:]
                               if getattr(b, "text", "") == "删除"
                               and (b._props.get("color") == "negative"))
                _fire(dlg_del)          # 确认删除 → POST（1s 窗口）
                await asyncio.sleep(0.3)
                _fire(next(b for b in buttons if getattr(b, "text", "") == "刷新清单"))
                # 释放对已删除菜单元素的强引用并 GC（生产环境无测试侧引用，
                # 元素被回收后 slot.parent 弱引用失效——复现用户实测时序）
                await asyncio.sleep(0.3)
                buttons.clear()
                item_els.clear()
                del_item = None
                dlg_del = None
                import gc
                gc.collect()
                for _ in range(150):
                    await asyncio.sleep(0.02)
                slot_errs = [e for e in excs
                             if isinstance(e, RuntimeError)
                             and "slot belongs to has been deleted" in str(e)]
                assert not slot_errs, (
                    f"删除素材链抛 slot 已删除 RuntimeError（{len(slot_errs)} 次）——"
                    "notify 运行在已销毁菜单 slot 上下文（用户实测控制台报错）")
        finally:
            nui.button, nui.item = _real_button, _real_item
            _requests.get, _requests.post = real_get, real_post
            core.app.handle_exception = _real_handle_exc

    return asyncio.run(_delete_and_assert())


def test_material_display_chain_ui():
    """守卫（第三批①）：中文显示名全链——列表/下拉显示中文、publish 载荷
    display=中文+segment=英文目录名。子进程隔离沿 smoke 模式。"""
    env = os.environ.copy()
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run(
        [sys.executable, os.path.abspath(__file__), "--material-child"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=240, env=env, cwd=ROOT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert r.returncode == 0, (
        f"显示名链守卫子进程失败（rc={r.returncode}）"
        + str(getattr(r, "stdout", "")[-2000:]) + str(getattr(r, "stderr", "")[-2000:]))


def test_delete_material_no_slot_error():
    """守卫（第三批②）：删除素材确认链在清单刷新销毁 slot 后 notify 不抛
    RuntimeError（用户实测控制台报错）。子进程隔离沿 smoke 模式。"""
    env = os.environ.copy()
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run(
        [sys.executable, os.path.abspath(__file__), "--matdel-child"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=240, env=env, cwd=ROOT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert r.returncode == 0, (
        f"删除素材 slot 守卫子进程失败（rc={r.returncode}）"
        + str(getattr(r, "stdout", "")[-2000:]) + str(getattr(r, "stderr", "")[-2000:]))


if __name__ == "__main__":
    if "--binding-child" in sys.argv:
        try:
            _run_binding_child()
        except AssertionError as e:
            print(f"[binding] FAILED: {e}", file=sys.stderr)
            sys.exit(1)
        print("[binding] ok", file=sys.stderr)
        sys.exit(0)
    if "--delete-child" in sys.argv:
        try:
            _run_delete_child()
        except AssertionError as e:
            print(f"[delete] FAILED: {e}", file=sys.stderr)
            sys.exit(1)
        print("[delete] ok", file=sys.stderr)
        sys.exit(0)
    if "--material-child" in sys.argv:
        try:
            _run_material_child()
        except AssertionError as e:
            print(f"[material] FAILED: {e}", file=sys.stderr)
            sys.exit(1)
        print("[material] ok", file=sys.stderr)
        sys.exit(0)
    if "--matdel-child" in sys.argv:
        try:
            _run_matdel_child()
        except AssertionError as e:
            print(f"[matdel] FAILED: {e}", file=sys.stderr)
            sys.exit(1)
        print("[matdel] ok", file=sys.stderr)
        sys.exit(0)
    sys.exit(0)
