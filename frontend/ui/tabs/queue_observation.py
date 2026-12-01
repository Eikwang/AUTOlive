# -*- coding: UTF-8 -*-
"""
队列观测面板标签页（2026-11-30 队列规格对齐批次 T3，义务 3+Eng E4）。

只读运行态观测：两队列实时内容（文本截断 [:80]）、内联在产编组登记面
（Eng E4 第三显示面——「队列全空却无声音」误报消除）、文案特殊态两态分开
显示（让位暂停≠唱歌冻结，义务 S1）、丢弃观测桶计数、队列行为参数生效值。

数据源=宿主 get_audio_info()["queue_observation"]（queue_manager._queue_
observation_snapshot 单点）。轮询走 asyncio.to_thread（nicegui316 学习：
事件循环上任何 >2s 同步阻塞即 WS 判死断联——快照含锁外扫描，必须离循环）。
"""
import asyncio

from nicegui import ui

from frontend.ui.components.config_helper import get_nested_value

_STATE_LABEL = {
    "normal": ("正常轮转", "positive"),
    "yield_paused": ("让位暂停（上游消息合成在飞，插队者消费完恢复）", "warning"),
    "song_frozen": ("唱歌冻结（song 锚存续期，歌毕/垃圾时间解除）", "negative"),
}

_PARAM_LABELS = [
    ("audio_player_queue_max", "播放缓冲队列上限"),
    ("message_queue_max_len", "待处理队列长度"),
    ("voice_tmp_path_queue_max_len", "待播放队列长度"),
    ("synth_gate_depth", "待播放队列压力"),
    ("synth_gate_budget_s", "压力秒数预算（>0 优先条数）"),
    ("voice_tmp_path_queue_min_start_play", "启动消费队列长度"),
    ("trends_play_interval", "动态文案段间间隔(s)"),
    ("message_queue_replace_same_priority", "同权重顶替开关"),
]


def create_queue_observation_tab(config, theme_config, set_cb):
    """队列观测面板（只读；不注册任何写面）。"""
    with ui.column().classes("w-full gap-2"):
        ui.label("队列观测（运行态只读，2s 刷新）").classes("text-h6")
        ui.markdown(
            "两队列实时内容 + 内联在产编组 + 文案特殊态（两态分开）+ 丢弃桶 + 参数生效值。"
            "队列全空但无声音时，先看下方「内联在产编组」——编组在 worker 产段中，不在任何队列。")

        state_badge = ui.badge("—").classes("text-sm")
        state_detail = ui.label("").classes("text-xs opacity-70")

        with ui.row().classes("w-full gap-4 flex-wrap"):
            with ui.column().classes("flex-1 min-w-[320px]"):
                ui.label("待处理消息队列（message_queue）").classes("text-sm font-bold")
                mq_table = ui.table(
                    columns=[{"name": "type", "label": "类型", "field": "type", "align": "left"},
                             {"name": "content", "label": "内容(截断80)", "field": "content", "align": "left"},
                             {"name": "link", "label": "链", "field": "link", "align": "left"}],
                    rows=[], row_key="content").classes("w-full text-xs")
                mq_len = ui.label("普通 0 / 总 0").classes("text-xs opacity-70")
            with ui.column().classes("flex-1 min-w-[320px]"):
                ui.label("待播放音频队列（voice_tmp_path_queue）").classes("text-sm font-bold")
                vq_table = ui.table(
                    columns=[{"name": "type", "label": "类型", "field": "type", "align": "left"},
                             {"name": "frozen", "label": "冻结", "field": "frozen", "align": "left"},
                             {"name": "content", "label": "内容(截断80)", "field": "content", "align": "left"}],
                    rows=[], row_key="content").classes("w-full text-xs")
                vq_len = ui.label("普通 0 / 总 0").classes("text-xs opacity-70")

        inflight_label = ui.label("内联在产编组：—").classes("text-xs")
        params_label = ui.label("").classes("text-xs whitespace-pre-wrap")
        drops_label = ui.label("").classes("text-xs whitespace-pre-wrap opacity-80")

        poll_lock = {"busy": False}

        async def _poll():
            """2s 轮询快照（to_thread——快照含队列扫描，禁在事件循环同步跑）。"""
            if poll_lock["busy"]:
                return
            poll_lock["busy"] = True
            try:
                from frontend.main import AutoliveApp
                _app = AutoliveApp.APP_HOLDER.get("app")
                audio = getattr(getattr(_app, "my_handle", None), "audio", None) \
                    if _app is not None else None
                if audio is None or not hasattr(audio, "get_audio_info"):
                    state_badge.set_text("系统未运行")
                    state_badge.props(f'color=grey')
                    return
                info = await asyncio.to_thread(audio.get_audio_info)
                obs = (info or {}).get("queue_observation") or {}
                st = str(obs.get("copy_special_state") or "normal")
                label, color = _STATE_LABEL.get(st, (st, "grey"))
                state_badge.set_text(f"文案特殊态：{label}")
                state_badge.props(f"color={color}")
                _dur = obs.get("frozen_since_s") or obs.get("yield_since_s")
                state_detail.set_text(
                    f"持续 {_dur:.0f}s" if _dur is not None else "—")

                mq = obs.get("message_queue") or {}
                mq_table.rows = list(mq.get("items") or [])
                mq_table.update()
                mq_len.set_text(f"普通 {mq.get('normal_len', 0)} / 总 {mq.get('total_len', 0)}")

                vq = obs.get("voice_queue") or {}
                vq_table.rows = list(vq.get("items") or [])
                vq_table.update()
                vq_len.set_text(f"普通 {vq.get('normal_len', 0)} / 总 {vq.get('total_len', 0)}")

                infl = obs.get("inflight_groups") or []
                if infl:
                    inflight_label.set_text(
                        "内联在产编组：" + "；".join(
                            f"{g.get('type') or g.get('gid')}（在产 {g.get('producing_s')}s）"
                            for g in infl))
                else:
                    inflight_label.set_text("内联在产编组：无")

                params = obs.get("params") or {}
                params_label.set_text("参数生效值（None=未配置走源码默认）：\n" + "\n".join(
                    f"  {_cn} = {params.get(_k)}"
                    for _k, _cn in _PARAM_LABELS))

                drops = ((info or {}).get("obs") or {}).get("drops") or {}
                interesting = ["message_queue_full", "message_queue_evict",
                               "message_queue_same_tier_replace",
                               "chain_replaced_late_reply", "chain_abandoned_late_audio",
                               "group_supply_timeout", "copy_yield_timeout",
                               "song_anchor_stuck", "segment_backpressure_timeout",
                               "read_reply_gate_timeout", "llm_inflight_expired",
                               "reply_link_abandoned_dropped"]
                shown = [f"{k}={drops[k]}" for k in interesting if drops.get(k)]
                drops_label.set_text(
                    "丢弃/保险丝观测桶（非零项）：\n  " + ("\n  ".join(shown) if shown else "全部为零"))
            except Exception:
                pass  # 观测失败静默（面板不得影响运行）
            finally:
                poll_lock["busy"] = False

        ui.timer(2.0, _poll)
