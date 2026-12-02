# -*- coding: UTF-8 -*-
"""
队列观测面板标签页（2026-11-30 队列规格对齐批次 T3，义务 3+Eng E4；
2026-12-02 跨进程数据源根修批次 R2/R3）。

只读运行态观测：两队列实时内容（文本截断 [:80]）、内联在产编组登记面
（Eng E4 第三显示面——「队列全空却无声音」误报消除）、文案特殊态两态分开
显示（让位暂停≠唱歌冻结，义务 S1）、丢弃观测桶计数、队列行为参数生效值。

数据源=主进程 8082 GET /queue_observation（web_server.py 顶层键 envelope）。
原实现进程内直读 APP_HOLDER["app"].my_handle.audio——双进程拓扑下恒 None
（webui 无播放链），面板自出生即恒显"系统未运行"（死链路已拆除，T5 守卫
防复活）。轮询走 asyncio.to_thread（nicegui316 纪律：事件循环禁同步阻塞），
失败沿触发日志（状态变化记一次，防 2s 刷屏）。
"""
import asyncio
import logging

import requests
from nicegui import ui

from frontend.ui.components.config_helper import get_nested_value

logger = logging.getLogger("autolive.queue_observation")  # 面板日志沿触发（webui 进程）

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

# 2026-12-02 批次 R3：模块级禁代理 session——面板轮询走本机回环，
# 防系统代理劫持（choose_song.py 先例）；轮询统一走此 session（T5 锁）。
_session = requests.Session()
_session.proxies = {"http": None, "https": None}

_POLL_INTERVAL_S = 2.0
_POLL_TIMEOUT_S = 3  # 深队列快照不误标（timeout 兜底传输层，纯函数断言守实现层）

_INTERESTING_DROPS = [
    "message_queue_full", "message_queue_evict",
    "message_queue_same_tier_replace",
    "chain_replaced_late_reply", "chain_abandoned_late_audio",
    "group_supply_timeout", "copy_yield_timeout",
    "song_anchor_stuck", "segment_backpressure_timeout",
    "read_reply_gate_timeout", "llm_inflight_expired",
    "reply_link_abandoned_dropped",
]


def _poll_payload_branch(payload, config):
    """响应载荷分支判定纯函数（T3 断言面）——返回失败文案，None=继续渲染。

    与 _poll 闭包共用（单一事实源）：code/available/snapshot_ok 三层。
    """
    if not isinstance(payload, dict):
        return "主系统响应格式异常；响应体不是 JSON 对象"
    if payload.get("code") != 200:
        return f"轮询失败：{payload.get('message') or '未知错误'}"
    if not payload.get("available"):
        reason = payload.get("reason") or "主系统音频模块未初始化"
        return f"主系统音频模块未初始化；{reason}"
    if payload.get("snapshot_ok") is False:
        return payload.get("snapshot_reason") or "快照生成失败"
    return None


def _poll_failure_text(exc, config):
    """异常分层映射纯函数（T3 断言面）——顺序即 except 层级（HTTPError 最前）。"""
    import requests as _rq
    if isinstance(exc, _rq.HTTPError):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 404:
            return "主系统版本未生效（重启系统）；HTTP 404"
        return f"轮询失败：HTTP {status}"
    if isinstance(exc, _rq.Timeout):
        return f"主系统响应超时（{_POLL_TIMEOUT_S}s）"
    if isinstance(exc, _rq.ConnectionError):
        return "主系统未运行（控制面不可达）"
    if isinstance(exc, ValueError):
        return f"主系统响应格式异常；{exc}"
    return f"轮询异常：{exc}"


def _resolve_api_base(config):
    """api_ip+api_port 双解析与 0.0.0.0→127.0.0.1 转换——对齐既有四 tab
    轮询先例（audio_play.py:33-36 同款），每 poll 调用（先例口径）。"""
    api_ip = get_nested_value(config, "api_ip", default="127.0.0.1") or "127.0.0.1"
    if api_ip == "0.0.0.0":
        api_ip = "127.0.0.1"
    api_port = get_nested_value(config, "api_port", default=8082) or 8082
    return f"http://{api_ip}:{api_port}"


def _parse_snapshot(payload, config):
    """快照解析纯函数（输入端点响应 dict → 输出各渲染面数据）。

    UI 组件为薄壳；T4 断言打在本函数上（含 _STATE_LABEL 映射契约）。
    任何形态意外抛出的异常由调用方 except 兜底呈现（不静默）。
    """
    data = payload if isinstance(payload, dict) else {}
    obs = data.get("queue_observation") or {}
    mq = obs.get("message_queue") or {}
    vq = obs.get("voice_queue") or {}
    st = str(obs.get("copy_special_state") or "normal")
    label, color = _STATE_LABEL.get(st, (st, "grey"))
    _dur = obs.get("frozen_since_s") or obs.get("yield_since_s")
    infl = obs.get("inflight_groups") or []
    params = obs.get("params") or {}
    drops = (data.get("obs") or {}).get("drops") or {}
    shown = [f"{k}={drops[k]}" for k in _INTERESTING_DROPS if drops.get(k)]
    return {
        "state_text": f"文案特殊态：{label}",
        "state_color": color,
        "state_detail": f"持续 {_dur:.0f}s" if _dur is not None else "—",
        "mq_rows": list(mq.get("items") or []),
        "mq_len_text": f"普通 {mq.get('normal_len', 0)} / 总 {mq.get('total_len', 0)}",
        "vq_rows": list(vq.get("items") or []),
        "vq_len_text": f"普通 {vq.get('normal_len', 0)} / 总 {vq.get('total_len', 0)}",
        "inflight_text": "内联在产编组：" + ("；".join(
            f"{g.get('type') or g.get('gid')}（在产 {g.get('producing_s')}s）"
            for g in infl) if infl else "无"),
        "params_text": "参数生效值（None=未配置走源码默认）：\n" + "\n".join(
            f"  {_cn} = {params.get(_k)}" for _k, _cn in _PARAM_LABELS),
        "drops_text": "丢弃/保险丝观测桶（非零项）：\n  " + (
            "\n  ".join(shown) if shown else "全部为零"),
    }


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

        poll_lock = {"busy": False}  # 保留忙判定：timeout 3s > 轮询 2s，防 to_thread 叠放
        last_state = {"ok": None}    # 日志沿触发：状态变化记一次，防 2s 刷屏

        def _mark_failure(detail_text):
            """失败路径统一呈现：灰色徽章+state_detail 摘要；日志沿触发。"""
            state_badge.set_text(detail_text.split("；")[0] if "；" in detail_text else detail_text)
            state_badge.props("color=grey")
            state_detail.set_text(detail_text)
            mq_table.rows = []
            mq_table.update()
            vq_table.rows = []
            vq_table.update()
            if last_state["ok"] is not False:
                logger.warning(f"[queue-observation] 轮询失败：{detail_text}")
                last_state["ok"] = False

        async def _poll():
            """2s 轮询主进程快照（to_thread——请求离事件循环，nicegui316 纪律）。"""
            if poll_lock["busy"]:
                return
            poll_lock["busy"] = True
            try:
                base = _resolve_api_base(config)
                resp = await asyncio.to_thread(
                    _session.get, f"{base}/queue_observation", timeout=_POLL_TIMEOUT_S)
                # 分层 except 的前置：HTTP 层先过（404=旧主进程半新半旧窗口）
                resp.raise_for_status()
                payload = resp.json()
                branch = _poll_payload_branch(payload, config)
                if branch is not None:
                    _mark_failure(branch)
                    return
                parsed = _parse_snapshot(payload, config)
                state_badge.set_text(parsed["state_text"])
                state_badge.props(f"color={parsed['state_color']}")
                state_detail.set_text(parsed["state_detail"])
                mq_table.rows = parsed["mq_rows"]
                mq_table.update()
                mq_len.set_text(parsed["mq_len_text"])
                vq_table.rows = parsed["vq_rows"]
                vq_table.update()
                vq_len.set_text(parsed["vq_len_text"])
                inflight_label.set_text(parsed["inflight_text"])
                params_label.set_text(parsed["params_text"])
                drops_label.set_text(parsed["drops_text"])
                if last_state["ok"] is not True:
                    logger.info("[queue-observation] 轮询恢复")
                    last_state["ok"] = True
            except requests.HTTPError as e:
                _mark_failure(_poll_failure_text(e, config))
            except requests.Timeout as e:
                _mark_failure(_poll_failure_text(e, config))
            except requests.ConnectionError as e:
                _mark_failure(_poll_failure_text(e, config))
            except ValueError as e:
                _mark_failure(_poll_failure_text(e, config))
            except Exception as e:
                # 兜底分支（捕获面外异常——如快照形态意外的 AttributeError）：
                # 观测面板不得吞自己的错（except pass 已拆除，T5 锁）
                _mark_failure(_poll_failure_text(e, config))
            finally:
                poll_lock["busy"] = False

        ui.timer(_POLL_INTERVAL_S, _poll)
