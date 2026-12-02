# -*- coding: utf-8 -*-
"""
DanmakuListener 进程内托管层（整合计划第二阶段：进程内化与全面替换）

架构（specs/integration/DanmakuListener系统模块整合计划.md 第 3 节，已批准）：

    AUTOlive main.py 进程
     ├─ 托管层 utils/danmaku_consumer.py（本模块）
     │   ├─ 专用 asyncio daemon 线程（_loop_main）
     │   │    └─ AutoliveBridge(DanmakuBridge) 子类实例
     │   │         ├─ 12 平台引擎 + 登录门 + 房间注册表（组件库，副本零改动）
     │   │         └─ 消息 hook（重写 _broadcast）→ _BoundedDropQueue（线程安全）
     │   ├─ 消费线程：队列 → 契约线格式解析 → 活跃路由 → _dispatch → my_handle
     │   └─ 控制面：FastAPI /danmaku/*（utils/web_server.py 通道）→ 同步方法
     │        → asyncio.run_coroutine_threadsafe → Bridge 协程（Eng A1）
     └─ 前端（webui 进程）→ fetch /danmaku/*（跨进程边界唯一通道）

关键语义（对应计划义务块 autoplan-accepted:ceo/dx/eng）：
- 线程亲和（Eng A1 高危）：Bridge 控制方法均为协程，UI/FastAPI 线程直调只会得到
  未执行的 coroutine 对象——所有控制面调用统一经 _submit()（future+超时+异常转换）。
- 丢弃结构（Eng E1）：queue.Queue 无删除 API，排空-回灌与消费 get() 并发交错会
  乱序竞态——自实现 deque+Condition 有界结构，按可丢类型扫描淘汰，下播裁剪同构。
- 停机顺序（Eng T4）：先提交 stop_all 并等待 future 完成，再停事件循环，再 join。
- 数据落点纪律：cookie_dir/房间注册表/关键词文件全部显式外置仓库根
  persistence_data/ 与 cookie/——danmaku_listener/ 会被 copy_danmaku.py 重跑 rmtree。
- 副本纯净：对组件的全部集成走子类覆写与组合调用，零组件源码改动；
  升级流程含 hook 存在性断言（_broadcast/_rooms_file/_load_blocked_keywords 等）。
- 抖音 GIFT 增量换算：组件 TODOS"GIFT.count 是 totalCount 累计值透传"——按
  (room_id, user_id, gift_id) 维护上次值，首见视为 1，LRU 5000 键。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import socket
import threading
import time
import uuid
from collections import OrderedDict, deque
from typing import Any, Callable, Optional

from utils.my_log import logger

# ---------- 运行时阈值（默认值；queue_maxsize/web_console_port/stall_threshold_seconds 可经 config 覆盖——DX 5.1） ----------
QUEUE_MAX_DEFAULT = 500            # 业务队列上限（可覆盖：danmaku_listener.queue_maxsize）
WEB_CONSOLE_PORT_DEFAULT = 8080    # web_console 调试通道端口（可覆盖）
STALL_THRESHOLD_S_DEFAULT = 60     # 收流停滞判定阈值（可覆盖）
LIKE_AGG_WINDOW_S = 5.0            # LIKE 聚合时间窗（原 DANMU_AGG_*——DANMU 聚合退役后仅 LIKE 聚合使用）
LIKE_AGG_MAX = 5                   # LIKE 聚合条数上限
CONTRACT_VERSION_MAJOR = 1         # 兼容断言：1.x 接受，2.x 拒绝
CONTROL_TIMEOUT_S = 30             # 控制面协程等待超时（登录门启动等合法耗时最长）
REBUILD_GUARD_MAX = 3              # 守护重建失控防护（连续 3 次停止重建、置红）
GIFT_LRU_MAX = 5000                # 抖音 GIFT 换算映射上限（Section 7 闭环）
SELF_SEND_LRU_MAX = 5000           # R39 自联回环去重键上限（对齐 GIFT_LRU_MAX 先例）
SELF_SEND_WINDOW_S = 10            # R39：收到时刻与 sent_at 差 ≤10s 才判回环（sent_at 秒级、payload 无 room 维度——窗口收紧防批量同秒误杀；2026-11-14 起仅服务手动发送回环滤除——闲时源豁免登记，回声放行触发 LLM）

# 溢出丢弃优先级（数值小先丢；与组件 bus_drop_order 及契约对齐——双端一致性）
_DROP_ORDER = {"LIKE": 0, "ENTER_ROOM": 1, "DANMU": 2, "SOCIAL": 3, "ROOM_STATS": 4, "GIFT": 5, "SUPER_CHAT": 6}

# 未分类消息类型告警限频（2026-11-16 审查批次⑤A）：同类型 60s 至多告警一次，
# 防高频未知类型刷爆日志；计数（unknown_type_count）不受限频照常累加
_UNKNOWN_TYPE_WARN_INTERVAL_S = 60.0
_unknown_type_warn_ts: dict = {}   # mtype -> 上次告警 monotonic 时间戳

_SERVICE_INSTANCE: Optional["DanmakuListenerService"] = None
_CONFIG_LOCK = threading.Lock()    # config.json danmaku_listener 节 RMW 锁（main.py 进程内）


def _warn_unknown_type(mtype: str) -> None:
    """未分类消息类型告警（2026-11-16 审查批次⑤A）：每类型 60s 限频一条。

    仅记日志不改变分发行为——未知类型本就不进入系统处理流程，
    告警目的：上游组件新增/变更消息类型时运行期可感知（此前仅静默计数）。
    """
    try:
        now = time.monotonic()
        last = _unknown_type_warn_ts.get(mtype, 0.0)
        if now - last < _UNKNOWN_TYPE_WARN_INTERVAL_S:
            return
        _unknown_type_warn_ts[mtype] = now
        logger.warning(
            f"[danmaku_listener] 收到未分类消息类型: {mtype}"
            f"（未进入系统处理流程；同类 {int(_UNKNOWN_TYPE_WARN_INTERVAL_S)}s 内不重复告警）")
    except Exception:
        pass


def set_service_instance(svc: Optional["DanmakuListenerService"]) -> None:
    global _SERVICE_INSTANCE
    _SERVICE_INSTANCE = svc


def get_service_instance() -> Optional["DanmakuListenerService"]:
    return _SERVICE_INSTANCE


# ---------- 有界丢弃队列（Eng E1：deque+Condition 原子结构） ----------

class _BoundedDropQueue:
    """有界消息队列：满载按背压同序扫描淘汰，支持按类型批量裁剪。

    替代 queue.Queue 的排空-回灌（racy）模式；put/get 全程持锁，
    消费侧 get(timeout) 用 Condition 等待，任何路径不 busy-wait。
    """

    def __init__(self, maxsize: int):
        self._max = max(1, int(maxsize))
        self._items: deque = deque()
        self._cond = threading.Condition()
        self.dropped_count = 0

    def put(self, item) -> None:
        with self._cond:
            if len(self._items) >= self._max:
                if not self._drop_one_locked():
                    # 可丢类型穷尽 → 丢最新（本条）并入计数；不阻塞（Eng E1/R3-2）
                    self.dropped_count += 1
                    return
            self._items.append(item)
            self._cond.notify()

    _DROPPABLE = {"LIKE", "ENTER_ROOM", "DANMU", "SOCIAL", "ROOM_STATS"}
    """可淘汰类型集合：GIFT/SUPER_CHAT 为保类型（背压语义——满载且仅剩保类型时丢最新）。"""

    def _drop_one_locked(self) -> bool:
        if not self._items:
            return False
        worst_idx, worst_pri = None, -1
        for i, (mtype, _msg) in enumerate(self._items):
            if mtype not in self._DROPPABLE:
                continue
            pri = _DROP_ORDER.get(mtype, 99)
            if worst_idx is None or pri < worst_pri:
                worst_idx, worst_pri = i, pri
        if worst_idx is None:
            return False
        del self._items[worst_idx]
        self.dropped_count += 1
        return True

    def get(self, timeout: float = 0.5):
        with self._cond:
            if not self._items:
                self._cond.wait(timeout)
            if self._items:
                return self._items.popleft()
        return None

    def prune_keep(self, keep_types: set) -> int:
        """下播裁剪：仅保留 keep_types 中的类型（Eng E1：同构原子操作）。"""
        with self._cond:
            before = len(self._items)
            kept = [it for it in self._items if it[0] in keep_types]
            dropped = before - len(kept)
            self._items.clear()
            self._items.extend(kept)
            return dropped

    def qsize(self) -> int:
        with self._cond:
            return len(self._items)

    def drain(self) -> int:
        with self._cond:
            n = len(self._items)
            self._items.clear()
            return n


# ---------- 配置 RMW（main.py 进程内原子写回；前端写盘通道独立——低频短窗口） ----------

def _config_path() -> str:
    return "config.json"


def _read_config_file() -> dict:
    try:
        with open(_config_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception:
        logger.error("[danmaku_listener] config.json 读取失败", exc_info=True)
        return {}


def _write_config_section(mutator: Callable[[dict], None]) -> bool:
    """原子改写 config.json 的 danmaku_listener 节（tmp+os.replace，模块级锁）。

    mutator(section) 在锁内修改节字典（原地）；写失败返回 False。
    """
    with _CONFIG_LOCK:
        try:
            cfg = _read_config_file()
            sec = cfg.setdefault("danmaku_listener", {})
            mutator(sec)
            tmp = _config_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            os.replace(tmp, _config_path())
            _refresh_memory_section(sec)  # Eng F-ENG-1：内存节同步刷新（写者分配矩阵）
            return True
        except Exception:
            logger.error("[danmaku_listener] config.json 写回失败", exc_info=True)
            return False


def _refresh_memory_section(new_sec: dict) -> None:
    """写者分配矩阵（Eng F-ENG-1）：窄端点写盘后同步刷新 main.py 内存节。"""
    try:
        from utils.config import Config
        if isinstance(Config.config, dict):
            Config.config["danmaku_listener"] = dict(new_sec)
    except Exception:
        logger.error("[danmaku_listener] 内存节刷新失败", exc_info=True)


# ---------- AutoliveBridge：组件 Bridge 的 AUTOlive 子类（副本纯净——仅覆写） ----------

class AutoliveBridge:
    """DanmakuBridge 子类：消息 hook + 持久化外置。

    采用延迟导入包装而非直接继承，避免在模块顶层触发组件重依赖
    （playwright/quickjs）的 import（组件自身 pitfall：eager-import-heavy-deps）。
    实际类在 _build_bridge_class() 内构造（继承 DanmakuBridge）。
    """
    pass


def _build_bridge_class():
    """构造 AutoliveBridge 类（进程内首次调用时执行；继承组件 DanmakuBridge）。"""
    from danmaku_listener.web.bridge import DanmakuBridge

    class AutoliveBridge(DanmakuBridge):
        """AUTOlive 进程内桥：消息 → 托管队列；持久化外置副本。"""

        def __init__(self, svc: "DanmakuListenerService"):
            self._autolive_svc = svc
            super().__init__()
            # Eng A2：基类构造无参且 __init__ 内无条件赋值 _rooms_file——
            # 构造后重定向到仓库根 persistence_data/ 并重载（消除 cwd 漂移 + rmtree 区外）
            import os
            self._rooms_file = os.path.join("persistence_data", "rooms.json")
            self._rooms.clear()
            self._load_rooms_registry()

        # ---- 消息 hook（数据面唯一出口；Eng 义务：不阻塞 asyncio 事件循环） ----

        async def _broadcast(self, message: dict) -> None:
            """契约线格式 → AUTOlive 有界队列（同步非阻塞）+ 保留组件广播。"""
            try:
                self._autolive_svc._on_wire(message)
            except Exception:
                logger.error("[danmaku_listener] 队列投递异常", exc_info=True)
            await super()._broadcast(message)

        # ---- 持久化外置（Eng A3：blocked_keywords.json 在副本 web/ 内——升级清数据+版本戳漂移） ----

        def _kw_file(self) -> str:
            import os
            return os.path.join("persistence_data", "blocked_keywords.json")

        def _load_blocked_keywords(self) -> None:
            import os
            try:
                with open(self._kw_file(), "r", encoding="utf-8") as f:
                    self._blocked_keywords = json.load(f)
                logger.info(f"[danmaku_listener] 关键词已加载 {len(self._blocked_keywords)} 条（外置文件）")
            except (FileNotFoundError, json.JSONDecodeError):
                self._blocked_keywords = []

        def _save_blocked_keywords(self) -> None:
            import os
            try:
                os.makedirs(os.path.dirname(self._kw_file()) or ".", exist_ok=True)
                with open(self._kw_file(), "w", encoding="utf-8") as f:
                    json.dump(self._blocked_keywords, f, indent=2, ensure_ascii=False)
            except OSError:
                logger.error("[danmaku_listener] 关键词保存失败", exc_info=True)

    return AutoliveBridge


# ---------- 托管服务 ----------

class DanmakuListenerService:
    """DanmakuListener 进程内托管（挂载 main.py 启停；控制面经 FastAPI 暴露）。"""

    def __init__(self, config_getter: Callable[[], dict]):
        self._cfg = config_getter
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._bridge: Any = None
        self._web_runner: Any = None
        self._stop_evt = threading.Event()
        self._state_cb: Optional[Callable[[str], None]] = None
        self._service_on = False          # set_service_enabled 运行时态
        self._rebuild_count = 0           # 守护重建计数（3 次停止、置红）
        # 事件环（G4 保留：前端经 /danmaku/events 轮询）
        self.events: deque = deque(maxlen=200)
        self._event_seq = 0
        self._evt_lock = threading.Lock()
        # 登录队列（G5 保留）
        self.login_queue: list = []
        self.login_active: Optional[dict] = None
        # 消息面
        self._queue: Optional[_BoundedDropQueue] = None
        self._worker: Optional[threading.Thread] = None
        self._last_heartbeat = time.time()
        self._unknown_type_count = 0
        self._invalid_msg_count = 0
        self._self_send: "OrderedDict[str, int]" = OrderedDict()  # R39：content → sent_at（发送回执登记）
        self._self_echo_dropped = 0       # R39 回环丢弃计数
        # 闲时源发送豁免表（2026-11-14 回环驱动重构）：request_id 集合——闲时
        # 弹幕触发LLM模式的发送回执不登记自联回环，自发声回声放行进 comment
        # 链触发 LLM 对话（弹幕触发LLM设计语义；LRU 有界防悬挂条目堆积）
        self._idle_send_request_ids: "OrderedDict[str, None]" = OrderedDict()
        self._seen_event_keys: OrderedDict = OrderedDict()  # 事件去重（60s 窗口——Eng E3）
        self._gift_lru: OrderedDict = OrderedDict()         # 抖音 GIFT 换算（LRU 5000）
        self._last_msg_ts = 0.0                             # 生命信号（P2-0 ②）
        self._msg_today_count = 0
        self._no_active_warned = False

    # ---------- 配置 ----------

    def _section(self) -> dict:
        """danmaku_listener 节快照（约定：_cfg 返回节本身——build 工厂与冒烟均已包装）。"""
        try:
            sec = self._cfg()
            return dict(sec) if isinstance(sec, dict) else {}
        except Exception:
            return {}

    def _queue_max(self) -> int:
        return int(self._section().get("queue_maxsize") or QUEUE_MAX_DEFAULT)

    def _stall_threshold(self) -> float:
        return float(self._section().get("stall_threshold_seconds") or STALL_THRESHOLD_S_DEFAULT)

    def _cookie_dir(self) -> str:
        sec = self._section()
        return str(sec.get("cookie_dir") or os.path.join("cookie"))

    # ---------- 事件环 / 登录队列（保留自上轮，前端经 /danmaku/* 轮询） ----------

    def push_event(self, kind: str, data: dict, dedup_key: str = "") -> None:
        with self._evt_lock:
            if dedup_key:
                now = time.time()
                for k, ts in list(self._seen_event_keys.items()):
                    if now - ts > 60:
                        self._seen_event_keys.pop(k, None)
                if dedup_key in self._seen_event_keys:
                    return
                self._seen_event_keys[dedup_key] = now
            self._event_seq += 1
            self.events.append({"seq": self._event_seq, "ts": time.time(),
                                "kind": kind, "data": data})

    def events_since(self, last_seq: int) -> list:
        with self._evt_lock:
            return [e for e in self.events if e["seq"] > last_seq]

    def submit_login_request(self, payload: dict) -> None:
        failure = payload.get("failure") or {}
        item = {
            "platform": str(failure.get("reason_code", "unknown")).split(".")[0],
            "reason_code": failure.get("reason_code", ""),
            "fix_hint": failure.get("fix_hint", ""),
            "docs_anchor": failure.get("docs_anchor", ""),
            "interactive": payload.get("interactive_login") or {},
            "ts": time.time(),
        }
        self.login_queue.append(item)
        if self.login_active is None:
            self.login_active = self.login_queue.pop(0)
        self.push_event("login_request", item,
                        dedup_key=f"login:{item['platform']}:{item['reason_code']}")
        logger.info(f"[danmaku_listener] 登录请求入队（{item['platform']}，队列 {len(self.login_queue)}）")

    def ack_login_done(self) -> None:
        self.login_active = None
        if self.login_queue:
            self.login_active = self.login_queue.pop(0)

    # ---------- 数据面入口（AutoliveBridge._broadcast 调用；asyncio 线程内） ----------

    def _on_wire(self, message: dict) -> None:
        """契约线格式单条处理（组件引擎线程内调用；全路径非阻塞）。

        system → 事件环/登录队列；business → 活跃路由判定 → 有界队列。
        """
        if not isinstance(message, dict):
            return
        norm = _normalize_wire(message)
        if norm is None:
            self._invalid_msg_count += 1
            return
        if not str(norm["version"]).startswith(f"{CONTRACT_VERSION_MAJOR}."):
            logger.error(f"[danmaku_listener] 契约版本不兼容: {norm['version']}")
            self.push_event("contract_mismatch", {"version": norm["version"]})
            return
        mtype, room = norm["type"], norm["room"]
        platform = str(norm["env"].get("platform", ""))
        if mtype == "HEARTBEAT":
            self._last_heartbeat = time.time()
            return
        if norm["category"] == "system":
            self._handle_system(mtype, norm["payload"])
            return
        if norm["category"] == "command":
            # R39：发送回执尽力推送经此登记 sent_at+content（进程内接线见 _start_web_console）
            if mtype == "DANMU_SEND_RESULT" and str(norm["payload"].get("status", "")) == "sent":
                req_id = str(norm["payload"].get("request_id", ""))
                if req_id and req_id in self._idle_send_request_ids:
                    # 2026-11-14 回环驱动重构：闲时源回执豁免登记——自联回声放行
                    # 进 comment 链触发 LLM 对话（弹幕触发LLM模式设计语义）
                    self._idle_send_request_ids.pop(req_id, None)
                else:
                    self._record_self_send(norm["payload"])
            return
        if norm["category"] != "business":
            self._unknown_type_count += 1
            _warn_unknown_type(mtype)
            return
        # 2026-10-24 审查批次：撤销 ENTER_ROOM/ROOM_STATS 计数快路径拦截——
        # 原快路径使入场答谢断流、房间信息永不下发（last_liveroom_data 恒空）；
        # 两类改经 _dispatch 正常下发，限流由 my_handle 遗忘&保留+去重承担。
        if mtype == "DANMU" and self._is_self_echo(str(norm["payload"].get("content", ""))):
            # R39：命中已登记发送且 ≤10s 窗口 → 自联回环，不派发（窗口外/异常均放行）
            self._self_echo_dropped += 1
            logger.info(f"[danmaku_listener] R39 自联回环丢弃: {str(norm['payload'].get('content', ''))[:30]}")
            return
        self._msg_today_count += 1
        self._last_msg_ts = time.time()
        self._queue.put((mtype, {"envelope": norm["env"], "payload": norm["payload"]}))

    def _handle_system(self, mtype: str, payload: dict) -> None:
        if mtype == "GAP":
            self.push_event("gap", payload,
                            dedup_key=f"gap:{payload.get('window_start')}:{payload.get('reason')}")
        elif mtype == "NEEDS_LOGIN":
            self.submit_login_request(payload)
        elif mtype == "ENGINE_STATUS":
            self.push_event("engine", {"engine": payload.get("engine"), "detail": payload.get("detail")})
        elif mtype == "ROUTE_FAILED":
            f = payload.get("failure") or {}
            self.push_event("route_failed", f,
                            dedup_key=f"route:{f.get('reason_code')}:{payload.get('room_id', '')}")
        elif mtype == "BACKPRESSURE":
            self.push_event("backpressure", payload)
        elif mtype == "RECOVERED":
            self.push_event("component_recovered", payload)
        elif mtype == "ROOM_STATUS":
            self.push_event("room", {"online": payload.get("online")})
        else:
            self._unknown_type_count += 1
            _warn_unknown_type(mtype)

    # ---------- R39 自联回环去重（ENG-M4/M5：sent_at+content，≤10s 窗口收紧） ----------

    def _record_self_send(self, payload: dict) -> None:
        """登记发送回执的 sent_at+content（LRU 有界；异常降级为不登记）。

        （2026-11-14 回环驱动重构：闲时源 120s 扩展窗退役——闲时发送按
        request_id 豁免登记，自联回声放行触发 LLM；本登记仅服务手动发送
        回环滤除。）"""
        try:
            sent_at = payload.get("sent_at")
            content = payload.get("content")
            if not sent_at or not content:
                return
            content = str(content)
            if content in self._self_send:
                self._self_send.move_to_end(content)
            self._self_send[content] = int(sent_at)
            while len(self._self_send) > SELF_SEND_LRU_MAX:
                self._self_send.popitem(last=False)
        except Exception:
            logger.warning("[danmaku_listener] R39 自发声登记异常（降级不登记）", exc_info=True)

    def _is_self_echo(self, content: str) -> bool:
        """R39 判定：content 命中已登记发送且 |now-sent_at| ≤10s → 自联回环。

        窗口外放行（防同内容合法弹幕误杀）；去重自身异常放行（监听主链不断）。
        """
        try:
            sent_at = self._self_send.get(content)
            if sent_at is None:
                return False
            return abs(time.time() - int(sent_at)) <= SELF_SEND_WINDOW_S
        except Exception:
            return False

    # ---------- 消费线程（队列 → 逐条透传 + LIKE 聚合；用户裁定多房间全互动，
    # ---------- active 活跃路由已退役） ----------

    def _worker_loop(self) -> None:
        like_agg = _LikeAggregator(on_flush=self._dispatch_like_agg)
        while not self._stop_evt.is_set():
            item = self._queue.get(timeout=0.5)
            if item is None:
                like_agg.maybe_flush()
                continue
            mtype, msg = item
            if mtype == "LIKE":
                like_agg.add(msg)
            else:
                # DANMU 等其余类型逐条透传（2026-11-12 弹幕合并退役）：原
                # _DanmuAggregator 5s 窗口把 ≥2 条弹幕合并成一条（user_name
                # '、'连接 + content '[名]内容；'拼接）进对话链——黑名单按合并
                # 串查失效、一条违禁/外语殃及窗口内他人正常弹幕、LLM 无法分别
                # 回复、念弹幕念拼接串。限速职能归 comment 遗忘定时器
                # （comment_forget_duration，攒批但逐条独立处理，语义完好）。
                self._dispatch(mtype, msg)
        like_agg.flush()

    def _dispatch_like_agg(self, merged: dict) -> None:
        try:
            from utils import my_global
            handle = getattr(my_global, "my_handle", None)
            if handle is None:
                return
            env = merged.get("envelope") or {}
            data = {"platform": str(env.get("platform", "")),
                    "username": merged.get("like_user_summary") or "有人",
                    "count": merged.get("like_count", 1),
                    "content": f"点赞了直播 x{merged.get('like_count', 1)}"}
            # 2026-10-24 审查批次：点赞独立 like 类别——经 like 遗忘定时器限流后
            # 仅计数不播报（原实现 fallback 冒充 comment 走 LLM 对话链）
            handle.process_data(data, "like")
        except Exception:
            logger.error("[danmaku_listener] like 派发失败", exc_info=True)

    def _dispatch(self, mtype: str, msg: dict) -> None:
        """business 消息映射进 my_handle 交互链（复用不重建）+ 活跃路由 + GIFT 增量换算。"""
        payload = msg.get("payload") or {}
        env = msg.get("envelope") or {}
        platform = str(env.get("platform", ""))
        room = str(env.get("room_id", ""))
        try:
            from utils import my_global
            handle = getattr(my_global, "my_handle", None)
            if handle is None:
                logger.warning("[danmaku_listener] my_handle 未就绪，消息丢弃")
                return
            if mtype == "DANMU":
                data = {"platform": platform, "username": payload.get("user_name") or "匿名",
                        "content": _sanitize_danmu_text(str(payload.get("content") or ""))}
                handle.process_data(data, "comment")
            elif mtype == "GIFT":
                num = _gift_increment(room, payload, self._gift_lru)
                if num <= 0:
                    return
                price = float(payload.get("gift_value") or 0)
                per = price / _gift_base_count(payload) if _gift_base_count(payload) else 0
                data = {"platform": platform, "gift_name": payload.get("gift_name") or "礼物",
                        "username": payload.get("user_name") or "匿名", "num": num,
                        "unit_price": per, "total_price": per * num}
                handle.process_data(data, "gift")
            elif mtype == "SUPER_CHAT":
                data = {"platform": platform, "username": payload.get("user_name") or "匿名",
                        "content": _sanitize_danmu_text(str(payload.get("content") or "")),
                        "price": payload.get("price") or 0}
                handle.process_data(data, "comment")
            elif mtype == "ENTER_ROOM":
                self.push_event("count", {"type": mtype, "room": room})
                handle.process_data({"platform": platform, "username": payload.get("user_name") or "匿名"},
                                    "entrance")
            elif mtype == "SOCIAL":
                action = str(payload.get("action") or "")
                if "关注" in action or "follow" in action.lower():
                    # 2026-10-24 审查批次：关注改经 follow 遗忘定时器（原直调
                    # follow_handle 绕过遗忘&保留，follow 配置空转）
                    handle.process_data({"platform": platform,
                                         "username": payload.get("user_name") or "匿名"}, "follow")
                else:
                    self.push_event("count", {"type": "SOCIAL", "action": action})
            elif mtype == "ROOM_STATS":
                # 2026-10-24 审查批次：房间信息下发——经 room_stats 遗忘定时器限流后
                # 仅更新内部人气数据不播报；content=值键串（供限定时间去重按值丢弃）
                self.push_event("count", {"type": mtype, "room": room})
                stats = {k: v for k, v in payload.items() if k != "type"}
                handle.process_data({"platform": platform, "room_id": room,
                                     "username": "房间信息",
                                     "content": _room_stats_value_key(stats),
                                     "stats": stats}, "room_stats")
            elif mtype == "LIVE_STATUS_CHANGE":
                live = bool(payload.get("live"))
                if not live:
                    dropped = self._queue.prune_keep({"GIFT", "SUPER_CHAT"})
                    logger.info(f"[danmaku_listener] 下播裁剪：清空 {dropped} 条低优先级")
                else:
                    logger.info("[danmaku_listener] 开播复位")
            else:
                self._unknown_type_count += 1
                _warn_unknown_type(mtype)
        except Exception:
            logger.error(f"[danmaku_listener] {mtype} 处理异常", exc_info=True)

    # ---------- 控制面（跨线程封装——Eng A1 高危：全部经 _submit） ----------

    def _submit(self, coro, timeout: float = CONTROL_TIMEOUT_S):
        """提交协程到组件事件循环并同步等待（UI/FastAPI 线程安全）。

        返回协程结果；RoomError 转 dict（success=False + 三段式）；
        超时/未启动抛 RuntimeError。
        """
        if self._loop is None or self._loop.is_closed():
            raise RuntimeError("DanmakuListener 服务未运行")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout=timeout)
        except RuntimeError as e:
            if e.__class__.__name__ == "RoomError" or hasattr(e, "status"):
                return {"success": False, "error": str(e),
                        "reason_code": getattr(e, "reason_code", "") or "room_error",
                        "fix_hint": getattr(e, "fix_hint", ""), "docs_anchor": getattr(e, "docs_anchor", "")}
            raise

    def _submit_room_op(self, coro_factory, timeout: float = CONTROL_TIMEOUT_S) -> dict:
        """房间操作统一出口：RoomError → {success:False,...} 三段式（组件异常类）。

        timeout 可覆写：重登编排同步段最坏 >35s（supersede join 15s+发送会话 close 20s+清理，
        v0.8.0 relogin.py:101/103）+ 一次排队等待——调用方用专用预算（≥75s），勿走通用 30s。
        """
        if self._loop is None or self._loop.is_closed():
            return {"success": False, "error": "服务未运行",
                    "reason_code": "service.not_running",
                    "fix_hint": "开启 danmaku_listener.enabled 后重启系统",
                    "docs_anchor": "docs/danmaku_module.md"}
        fut = asyncio.run_coroutine_threadsafe(coro_factory(), self._loop)
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            # 编排未被取消——可能仍在进行（弹窗照常）。专用 reason_code 供前端判别
            # 「失败 toast 与实际弹窗并存」的假失败窗口（ENG F2）
            logger.error(f"[danmaku_listener] 控制面操作超时（{timeout}s）——编排可能仍在进行")
            return {"success": False, "error": f"控制面等待超时（{timeout:.0f}s）",
                    "reason_code": "control.timeout",
                    "fix_hint": "编排可能仍在进行——以实际弹窗为准，勿盲目重试", "docs_anchor": ""}
        except Exception as e:
            et = e.__class__.__name__
            if et == "RoomError" or hasattr(e, "status"):
                return {"success": False, "error": str(e), "status": getattr(e, "status", 400),
                        "reason_code": f"room.{et.lower()}", "fix_hint": "", "docs_anchor": ""}
            logger.error("[danmaku_listener] 控制面操作异常", exc_info=True)
            return {"success": False, "error": str(e)[:200], "reason_code": "room.internal",
                    "fix_hint": "查看 logs/ 日志", "docs_anchor": ""}

    # ---- 发送控制面（O2 单条手动发送：进程内直调管线——线程亲和经 _submit） ----

    SEND_BUDGET_S = 70  # 对齐 sender 管线兜底超时（taobao 55s + 裕量）

    def _send_auth_check(self, token: str) -> Optional[dict]:
        """发送鉴权（组件 web 层同语义）：token 未配置=503 AUTH_UNCONFIGURED；不匹配=401。"""
        try:
            from danmaku_listener.config.settings import get_settings
            from danmaku_listener.push.ws_server import load_token, constant_time_equal
            expected = load_token(get_settings().ws_token_file, os.environ.get("DANMAKU_TOKEN"))
        except Exception as e:
            logger.error("[danmaku_listener] 发送鉴权 token 读取失败", exc_info=True)
            return {"status_code": 503, "error": "AUTH_UNCONFIGURED", "detail": str(e)[:120],
                    "fix_hint": "配置 ws_token_file（persistence_data/send_token.txt）后重启"}
        if not expected:
            return {"status_code": 503, "error": "AUTH_UNCONFIGURED",
                    "fix_hint": "配置 ws_token_file 或 DANMAKU_TOKEN 后重启"}
        if not token or not constant_time_equal(str(token), expected):
            return {"status_code": 401, "error": "unauthorized",
                    "fix_hint": "token 与 persistence_data/send_token.txt 不匹配"}
        return None

    def send_danmu(self, platform: str, room_id: str, content: str,
                   request_id: str, token: str) -> dict:
        """单条手动发送（主 webui 控制面 → 发送管线，复用组件守卫链/审计/回执全链）。

        返回 {status_code, status?, ...}：status 线格式小写 sent/failed/dry_run/unknown；
        failed 带三段式（reason_code/fix_hint）；dry_run=已记录未实发（不得视为已实发）。
        批量队列节奏不在本入口（O2 浸泡后项——单条人工路径与 web_console 四宫格等价）。
        """
        auth = self._send_auth_check(token)
        if auth:
            return auth
        if self._loop is None or self._loop.is_closed():
            return {"status_code": 503, "error": "service.not_running",
                    "fix_hint": "DanmakuListener 服务未运行"}
        try:
            from danmaku_listener.senders.wiring import get_send_pipeline
            pipeline = get_send_pipeline()
        except Exception:
            logger.error("[danmaku_listener] 发送管线构建失败", exc_info=True)
            return {"status_code": 503, "error": "send.pipeline_unavailable",
                    "fix_hint": "查看启动日志 senders/registry 段"}
        try:
            wire = self._submit(pipeline.handle_request(
                platform=platform, room_id=room_id, request_id=request_id,
                content=content, source="autolive-webui"), timeout=self.SEND_BUDGET_S)
        except Exception as e:
            logger.error("[danmaku_listener] 发送请求异常", exc_info=True)
            return {"status_code": 500, "status": "failed", "request_id": request_id,
                    "reason_code": "send.invoke_failed", "fix_hint": str(e)[:120]}
        # 线格式转换（SendStatus 为 str 枚举——json 序列化后为小写值，勿 str() 直转）
        try:
            payload = json.loads(json.dumps((wire or {}).get("payload") or {}))
        except Exception:
            payload = {}
        return {"status_code": 200, "request_id": request_id,
                "status": str(payload.get("status", "")),
                "reason_code": payload.get("reason_code"),
                "fix_hint": payload.get("fix_hint"),
                "detail": payload.get("detail")}

    def send_results(self, request_id: str, token: str) -> dict:
        """发送对账（幂等索引只读）：语义同组件 GET /api/send-results（鉴权同发送）。"""
        auth = self._send_auth_check(token)
        if auth:
            return auth
        try:
            from danmaku_listener.senders.wiring import get_send_pipeline
            seen = get_send_pipeline()._audit.lookup(request_id)
        except Exception:
            logger.error("[danmaku_listener] 对账查询异常", exc_info=True)
            return {"status_code": 500, "error": "audit.lookup_failed"}
        return {"status_code": 200, "request_id": request_id, "result": seen}

    def send_status_snapshot(self, token: str) -> dict:
        """发送状态快照（开关/熔断/限速——发送前预检）。"""
        auth = self._send_auth_check(token)
        if auth:
            return auth
        try:
            from danmaku_listener.senders.wiring import get_send_pipeline
            return {"status_code": 200, "send": get_send_pipeline().send_status_snapshot()}
        except Exception:
            return {"status_code": 503, "send": None}

    def send_danmu_idle(self, content: str, source: str = "autolive-idle-task") -> dict:
        """闲时任务发送真实弹幕（2026-11-14 回环驱动重构——设计对齐）。

        闲时文案以真实弹幕送进当前监听中的直播间（观众可见），LLM 对话由监听端
        收到自发声（DANMU 回环）正常触发——username=直播账号昵称，与真实观众
        弹幕同链完全拟真。原 2026-10-27 实现（发送后登记 120s 自联回环窗滤除
        回声 + 调用方本地虚拟弹幕触发 LLM）已退役：闲时源发送按 request_id
        豁免自联回环登记，回声照常进 comment 链。

        进程内直调发送管线（免 token 鉴权——token 门为 HTTP 面设计，进程内
        调用无伪造面），守卫链/审计/dry-run/熔断/幂等全链生效（与 webui 手动
        发送同管线 F1）。目标房间=监听中（status=running，登录态丢失房间为
        login_required 不参与）房间按序取第一个；回执 failed 且
        reason=RELOGIN_IN_PROGRESS（重登编排进行中）时自动顺延下一监听房间
        重试（单房间语义：同一周期至多一条真实弹幕在播）。

        非阻塞：提交组件事件循环后立即返回（发送耗时最长 70s——taobao 慢路径，
        闲时线程不得被同步挂住）；回执经 done-callback 记日志，失败经告警面
        触达（T1）。发送失败不降级虚拟弹幕——设计语义：本模式只走真实弹幕。

        Returns:
            dict: submitted=True 提交成功（status=submitted，含 platform/room_id/
                  request_id）；submitted=False 未提交（reason_code 三段式，调用方跳过本轮）
        """
        if self._loop is None or self._loop.is_closed() or not self._service_on:
            return {"submitted": False, "status": "failed",
                    "reason_code": "service.not_running",
                    "fix_hint": "弹幕监听服务未运行（danmaku_listener.enabled）"}
        candidates = []
        try:
            for r in (self.get_rooms().get("rooms") or []):
                if str(r.get("status", "")) == "running":
                    candidates.append((str(r.get("platform", "")), str(r.get("room_id", ""))))
        except Exception:
            logger.error("[danmaku_listener] 闲时发送目标房间解析异常", exc_info=True)
        if not candidates:
            return {"submitted": False, "status": "failed",
                    "reason_code": "room.not_listened",
                    "fix_hint": "无监听中房间——先在弹幕监听页添加并启动房间（待登录房间不参与）"}
        try:
            from danmaku_listener.senders.wiring import get_send_pipeline
            pipeline = get_send_pipeline()
        except Exception:
            logger.error("[danmaku_listener] 发送管线构建失败", exc_info=True)
            return {"submitted": False, "status": "failed",
                    "reason_code": "send.pipeline_unavailable",
                    "fix_hint": "查看启动日志 senders/registry 段"}

        text = str(content or "")
        state = {"idx": 0}

        def _submit_at(idx: int) -> str:
            platform, room_id = candidates[idx]
            request_id = uuid.uuid4().hex
            # 闲时源回执豁免自联回环登记（回声放行触发 LLM——见方法 docstring）
            self._idle_send_request_ids[request_id] = None
            while len(self._idle_send_request_ids) > 100:
                self._idle_send_request_ids.popitem(last=False)
            fut = asyncio.run_coroutine_threadsafe(
                pipeline.handle_request(platform=platform, room_id=room_id,
                                        request_id=request_id, content=text,
                                        source=source),
                self._loop)

            def _on_send_done(f: "concurrent.futures.Future") -> None:
                """发送回执处理（尽力而为；管线自身已兜底异常转 FAILED 回执）。

                sent：不登记自联回环——监听端收到自发声照常进 comment 链触发
                LLM 对话（回环驱动）。RELOGIN_IN_PROGRESS：顺延下一监听房间。
                其余失败：T1 观测面告警（模块开关门控+60s 冷却）。"""
                try:
                    wire = f.result() or {}
                    payload = json.loads(json.dumps(wire.get("payload") or {}))
                    logger.info(
                        f"[闲时任务] 真实弹幕发送回执：{platform}:{room_id} "
                        f"status={payload.get('status', 'unknown')} "
                        f"reason={payload.get('reason_code') or ''} "
                        f"content={str(payload.get('content', ''))[:30]}")
                    if payload.get("status") == "sent":
                        return  # 回声由监听端照常触发 LLM（豁免登记见 _on_wire）
                    if (payload.get("status") == "failed"
                            and payload.get("reason_code") == "RELOGIN_IN_PROGRESS"
                            and state["idx"] + 1 < len(candidates)):
                        state["idx"] += 1
                        logger.info(f"[闲时任务] 重登编排进行中，顺延下一监听房间重试：{candidates[state['idx']]}")
                        _submit_at(state["idx"])
                        return
                    # T1 观测面补齐包（盲区接入）：闲时真实弹幕发送失败触达告警
                    try:
                        from utils.alarm_notifier import alarm_error, MODULE_DANMAKU_SEND
                        alarm_error(MODULE_DANMAKU_SEND,
                                    f"闲时弹幕发送失败（{platform}:{room_id}）："
                                    f"status={payload.get('status')} "
                                    f"reason={payload.get('reason_code') or ''}",
                                    fix_hint="检查登录态与平台发送限制；失败期间该轮闲时无 LLM 触达")
                    except Exception:
                        pass  # 报警失败不影响回执链
                except Exception:
                    logger.error("[闲时任务] 真实弹幕发送回执读取异常", exc_info=True)
                finally:
                    self._idle_send_request_ids.pop(request_id, None)

            fut.add_done_callback(_on_send_done)
            return request_id

        first_request_id = _submit_at(0)
        platform, room_id = candidates[0]
        return {"submitted": True, "status": "submitted",
                "platform": platform, "room_id": room_id,
                "request_id": first_request_id}

    # ---- 房间 ----

    def set_room_enabled(self, platform: str, room_id: str, enabled: bool) -> dict:
        """窄端点（F1 config-first）：磁盘 RMW 写 rooms[].enabled + 联动该房间启停
        + 内存节刷新（Eng F-ENG-1）；幂等（重复同值返回当前态）。"""
        key = f"{platform}:{room_id}"
        found = {"found": False}

        def mut(sec):
            rooms = sec.setdefault("rooms", [])
            for r in rooms:
                if isinstance(r, dict) and r.get("platform") == platform and                         str(r.get("room_id")) == room_id:
                    r["enabled"] = bool(enabled)
                    found["found"] = True
                    break
        if not _write_config_section(mut) or not found["found"]:
            return {"success": False, "error": f"房间不存在：{key}", "status": 404,
                    "reason_code": "room.not_found",
                    "fix_hint": "刷新平台配置页后重试", "docs_anchor": "docs/danmaku_module.md"}
        if self._bridge is not None and self._loop and not self._loop.is_closed():
            if enabled:
                # 2026-11-21 开关切换修复：注册表缺口自愈——持久化文件丢失或
                # 从未注入的 disabled 房间直接 start_room 会 RoomError 404
                # （前端表现为「运行面切换失败｜服务仍在线——请重试」假失败）。
                # config 为权威源（found 已确认房间存在），先补登记再启动。
                self._submit_room_op(
                    lambda: self._bridge.ensure_room_registered(platform, room_id))
                result = self._submit_room_op(lambda: self._bridge.start_room(platform, room_id))
                if result.get("status") == "login_required":
                    return {"success": True, "listening": False,
                            "status": "login_required", "room_id": room_id}
                return {"success": result.get("success", False),
                        "listening": result.get("success", False),
                        "room": result.get("room"), "error": result.get("error")}
            self._submit_room_op(lambda: self._bridge.stop_room(platform, room_id))
            return {"success": True, "listening": False}
        return {"success": True, "listening": False}  # Bridge 未起——配置已写，启动时注入

    def reload_keywords(self) -> dict:
        """窄端点（M-1 ③）：磁盘 config.keywords 热载 Bridge 内存态（单向流契约
        Eng F-ENG-4：禁止 body 传词表——一律从磁盘读；外置文件以 config 覆写）。"""
        sec = self._section()
        kws = [str(k) for k in (sec.get("keywords") or [])]
        kw_on = bool(sec.get("keyword_filter_enabled", True))
        if self._bridge is None:
            return {"success": False, "error": "服务未运行", "reason_code": "service.not_running"}
        self._bridge._blocked_keywords = kws
        self._bridge._keyword_filter_enabled = kw_on
        self._bridge._save_blocked_keywords()  # 外置文件缓存覆写（约定固化）
        return {"success": True, "count": len(kws), "enabled": kw_on}

    def remove_room(self, platform: str, room_id: str) -> dict:
        result = self._submit_room_op(lambda: self._bridge.remove_room(platform, room_id))
        if result.get("success"):
            def mut(sec):
                sec["rooms"] = [r for r in (sec.get("rooms") or [])
                                if not (isinstance(r, dict) and r.get("platform") == platform
                                        and str(r.get("room_id")) == room_id)]
            _write_config_section(mut)
        return result

    def start_room(self, platform: str, room_id: str) -> dict:
        return self._submit_room_op(lambda: self._bridge.start_room(platform, room_id))

    def stop_room(self, platform: str, room_id: str) -> dict:
        return self._submit_room_op(lambda: self._bridge.stop_room(platform, room_id))

    def get_rooms(self) -> dict:
        if self._bridge is None:
            return {"rooms": self._section().get("rooms") or [], "running": False}
        status = self._bridge.get_status()
        rooms = [dict(r) for r in (status.get("rooms") or {}).values()]
        return {"rooms": rooms, "running": True, "message_count": status.get("message_count", 0)}

    def get_status(self) -> dict:
        sec = self._section()
        alive = self._loop is not None and not self._loop.is_closed()
        return {
            "enabled": bool(sec.get("enabled")),
            "running": alive and self._service_on,
            "red": self._rebuild_count >= REBUILD_GUARD_MAX,
            "rebuild_count": self._rebuild_count,
            "queue_size": self._queue.qsize() if self._queue else 0,
            "dropped_count": self._queue.dropped_count if self._queue else 0,
            "unknown_type_count": self._unknown_type_count,
            "invalid_msg_count": self._invalid_msg_count,
            "self_echo_dropped": self._self_echo_dropped,
            "last_msg_age_s": round(time.time() - self._last_msg_ts, 1) if self._last_msg_ts else None,
            "stall_threshold_s": self._stall_threshold(),
        }

    # ---- 关键词 ----

    # ---- 服务/平台开关 ----

    def set_service_enabled(self, enabled: bool) -> dict:
        """服务总开关（持久写回 enabled；false=stop_all+停消费，true=按 config 恢复）。"""
        _write_config_section(lambda sec: sec.__setitem__("enabled", bool(enabled)))
        if enabled:
            if self._loop is not None and not self._loop.is_closed():
                # 活循环强制全量重建（2026-10-12）：settings 覆写（发送白名单/
                # dry_run 等）只发生在 _async_start——此前活循环直接 return，
                # 开关 off→on 后监听不恢复、发送配置改了也不生效。stop 走完整
                # 关停（join 线程/set_service_instance(None)），start 内部自查
                # enabled（刚落盘 true）并重建线程+重注册实例。
                self.stop()
                try:
                    started = self.start()
                except Exception:
                    logger.error("[danmaku_listener] 运行中重建失败", exc_info=True)
                    return {"success": False, "enabled": True,
                            "error": "监听重建失败", "fix_hint": "重启系统后重试"}
                return {"success": bool(started), "enabled": True}
            ok = self._resume_service()
            return {"success": ok, "enabled": True}
        if self._bridge is not None and self._loop and not self._loop.is_closed():
            self._submit_room_op(lambda: self._bridge.stop_all())
        self._service_on = False
        self.push_event("service_state", {"running": False})
        return {"success": True, "enabled": False}

    def request_restart(self) -> bool:
        """手动重启（守护置红出路）：清防护计数并重建。"""
        self._rebuild_count = 0
        return self._start_loop_service()

    # ---------- 生命周期 ----------

    def start(self, state_cb: Optional[Callable[[str], None]] = None) -> bool:
        """拉起进程内托管（enabled=true 才构建——build_danmaku_listener_service 已过滤）。"""
        sec = self._section()
        if not sec.get("enabled"):
            logger.info("[danmaku_listener] enabled=false，跳过启动")
            return False
        self._state_cb = state_cb
        self._queue = _BoundedDropQueue(self._queue_max())
        self._stop_evt.clear()
        self._loop_thread = threading.Thread(target=self._loop_main, name="danmaku-bridge-loop", daemon=True)
        self._loop_thread.start()
        self._worker = threading.Thread(target=self._worker_loop, name="danmaku-worker", daemon=True)
        self._worker.start()
        set_service_instance(self)
        return True

    def _loop_main(self) -> None:
        """专用 asyncio daemon 线程主函数（Eng A1/T4：顶层防护 + 停机顺序）。

        守护语义（P1-6）：顶层异常 → 事件上报 → 重建 Bridge；连续 3 次停止重建、置红。
        """
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._async_start())
            self._loop.run_forever()
        except Exception:
            logger.error("[danmaku_listener] 事件循环致命异常", exc_info=True)
            self.push_event("loop_crashed", {
                "reason_code": "service.loop_crashed",
                "fix_hint": "守护将自动重建；连续失败请查看 logs/ 并手动重启" ,
                "docs_anchor": "docs/danmaku_module.md#排障"},
                dedup_key=f"loop_crash:{time.time()}")
            self._rebuild_count += 1
            if self._rebuild_count < REBUILD_GUARD_MAX:
                logger.warning(f"[danmaku_listener] 守护重建（第 {self._rebuild_count} 次）")
                self._stop_evt.clear()
                self._loop_main()  # 重建（递归；计数上限防护）
            else:
                logger.error("[danmaku_listener] 连续 3 次失败——停止重建，状态置红")
                self.push_event("service_red", {"reason_code": "service.guard_tripped",
                                                "fix_hint": "手动重启：服务状态条胶囊 → 重启",
                                                "docs_anchor": "docs/danmaku_module.md#排障"})
                if self._state_cb:
                    try:
                        self._state_cb("red")
                    except Exception:
                        pass
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    async def _async_start(self) -> None:
        """事件循环内启动：settings 覆写 → Bridge 构造 → rooms/keywords 注入 → web_console。"""
        # Eng E5 + v0.7.0 O2：组件 settings 构造期覆写——cookie 路径 + config.json 发送键灌入
        # （进程内形态无 serve TOML 通道，config.json danmaku_listener 节是唯一配置入口；
        #   缺此灌入则 ws_token_file=None→发送恒 503、send_enabled_platforms 空→恒 disabled）
        try:
            from danmaku_listener.config.settings import get_settings, set_settings
            s = get_settings()
            updates = {}
            cookie_dir = os.path.abspath(self._cookie_dir())
            if hasattr(s, "cookie_dir"):
                updates["cookie_dir"] = cookie_dir
            sec = self._section() or {}
            _CONFIG_KEYS = (
                "send_enabled_platforms", "send_blocked_keywords", "send_dry_run",
                "send_min_interval_seconds",
                "send_jitter_seconds", "send_rate_key", "send_circuit_threshold",
                "send_dedup_window_seconds", "send_max_length", "send_lock_timeout_seconds",
                "send_audit_file", "send_idempotency_index", "send_session_idle_timeout_seconds",
                "send_window_mode", "send_min_interval_overrides", "ws_token_file")
            for k in _CONFIG_KEYS:
                if k in sec and sec[k] not in (None, ""):
                    updates[k] = sec[k]
            # 重建走 pydantic 校验（畸形配置值→异常→回落出厂默认，对齐 overrides 畸形处置语义）
            set_settings(type(s)(**{**s.model_dump(), **updates}))
            applied = [k for k in updates if k != "cookie_dir"]
            logger.info(f"[danmaku_listener] 组件 settings 覆写: cookie_dir={cookie_dir}"
                        + (f"；发送/鉴权键 {len(applied)} 项 {applied}" if applied else "；无发送键配置"))
            # 启动断言：cookie/profile 路径在副本外
            if os.path.abspath("danmaku_listener") in cookie_dir:
                logger.warning("[danmaku_listener] cookie_dir 落在组件副本内——copy_danmaku.py 重跑会清除登录态！")
        except Exception:
            logger.error("[danmaku_listener] 组件 settings 覆写失败", exc_info=True)

        bridge_cls = _build_bridge_class()
        self._bridge = bridge_cls(self)
        # O2 wiring：web.app 全局 _bridge 对齐（先于发送管线首建；web_console 关闭时控制面发送仍正确）
        try:
            import danmaku_listener.web.app as _dl_webapp
            _dl_webapp._bridge = self._bridge
        except Exception:
            logger.warning("[danmaku_listener] web.app 全局 bridge 对齐失败（发送房间判定将失败）", exc_info=True)

        # 启动就绪门控（2026-11-19 批次·用户裁决：弹幕监听延迟连接）：监听
        # 服务本体（settings/bridge/web_console）照常拉起，平台房间连接
        # （_inject_rooms）延后到慢模块（GSV/数字人）就绪——启动期完全无互动。
        # to_thread 等待不阻塞事件循环；超时兜底强制继续（一次性告警在
        # readiness.wait_ready 内），防单服务挂死永不连房。
        from utils.readiness import wait_ready, required_keys, STARTUP_READY_TIMEOUT_S
        await asyncio.to_thread(wait_ready, required_keys(), STARTUP_READY_TIMEOUT_S)

        # rooms 注入 + ghost 对账（Eng A5）：config 为权威源
        await self._inject_rooms()

        # keywords 注入（整体替换语义——Eng A3）
        sec = self._section()
        kws = [str(k) for k in (sec.get("keywords") or [])]
        self._bridge._blocked_keywords = kws
        self._bridge._keyword_filter_enabled = bool(sec.get("keyword_filter_enabled", True))
        self._bridge._save_blocked_keywords()

        # web_console 调试通道（默认关；8080 占用预检——P1-4）
        if sec.get("web_console"):
            await self._start_web_console(int(sec.get("web_console_port") or WEB_CONSOLE_PORT_DEFAULT))

        self._service_on = True
        self.push_event("service_state", {"running": True})
        restored = len(self._bridge._rooms)
        if restored:
            self.push_event("restored_summary",
                            {"message": f"已恢复 {restored} 个房间配置（启用中自动启动）"})
        logger.info(f"[danmaku_listener] 进程内托管已启动（rooms={restored}）")

    async def _inject_rooms(self) -> None:
        """config.rooms 权威源注入：enabled 且平台启用 → add（自动 start）；ghost 对账（Eng A5）。"""
        sec = self._section()
        config_keys = set()
        for r in (sec.get("rooms") or []):
            if not isinstance(r, dict):
                continue
            p, rid = str(r.get("platform", "")), str(r.get("room_id", ""))
            config_keys.add(f"{p}:{rid}")
            if not p or not rid:
                continue
            if not r.get("enabled"):
                # 2026-11-21 开关切换修复：disabled 房间也注册（stopped，不
                # 连接不登录）——运行面开关切换 start_room 不再依赖历史注册表
                # 文件存活（ Eng A2 迁移/重跑 copy_danmaku 后文件缺失场景）
                try:
                    await self._bridge.ensure_room_registered(p, rid)
                except Exception as e:
                    logger.error(f"[danmaku_listener] 注册房间 {p}:{rid} 失败: {e}")
                continue
            try:
                res = await self._bridge.add_room(rid, p)
                logger.info(f"[danmaku_listener] 注入房间 {p}:{rid} → {res.get('status', 'ok')}")
            except Exception as e:
                # 409「Room already exists」：对账/重注入路径的幂等成功——运行态即
                # 事实，房间已 running 正是期望终态（前端房间开关先经窄端点 start_room
                # 拉起，/danmaku/rooms-config 再触发 _inject_rooms 重注入时命中）。
                # 记 INFO 而非 ERROR，避免每次开关房间都刷误导性错误日志（2026-12-02）。
                if getattr(e, "status", None) == 409 or "Room already exists" in str(e):
                    logger.info(f"[danmaku_listener] 注入房间 {p}:{rid} 跳过（已在监听中）")
                else:
                    logger.error(f"[danmaku_listener] 注入房间 {p}:{rid} 失败: {e}")
        # ghost 对账：组件注册表中不在 config 的条目清除
        for key in list(self._bridge._rooms.keys()):
            if key not in config_keys:
                p, _, rid = key.partition(":")
                try:
                    await self._bridge.remove_room(p, rid)
                    logger.info(f"[danmaku_listener] ghost 房间已对账清除: {key}")
                except Exception:
                    pass

    async def _start_web_console(self, port: int) -> None:
        """web_console=true：组件 web 层绑 127.0.0.1（app['bridge'] 注入 AutoliveBridge——零组件改动）。"""
        # 占用预检（P1-4）
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                self.push_event("web_console_error", {
                    "reason_code": "webconsole.eaddrinuse",
                    "fix_hint": f"释放端口 {port} 或改 web_console_port",
                    "docs_anchor": "docs/danmaku_module.md#排障"})
                return
        except OSError:
            pass
        try:
            from aiohttp import web as aioweb
            from danmaku_listener.web.app import create_app
            # O2 wiring 缺口：进程内形态 web.app 全局 _bridge 对齐 AutoliveBridge——
            # 发送管线 room_checker/get_bridge 查询的全局实例（serve 形态由 serve 赋值；
            # 不对齐则管线绑到裸 Bridge → 恒 ROOM_NOT_LISTENED）。须先于管线首建。
            try:
                import danmaku_listener.web.app as _dl_webapp
                _dl_webapp._bridge = self._bridge
            except Exception:
                logger.warning("[danmaku_listener] web.app 全局 bridge 对齐失败（发送房间判定将失败）", exc_info=True)
            app = create_app()
            app["bridge"] = self._bridge
            # R39：发送回执广播接入进程内 Bridge（独立进程形态在组件 __main__.py 接线；
            # web_console 与 Bridge 同环——pipeline await broadcaster 即同环协程调用）
            try:
                from danmaku_listener.senders import wiring as _send_wiring
                _send_wiring.set_result_broadcaster(self._bridge._broadcast)
            except Exception:
                logger.warning("[danmaku_listener] 发送回执广播接线失败（R39 去重降级为不登记）", exc_info=True)
            self._web_runner = aioweb.AppRunner(app)
            await self._web_runner.setup()
            site = aioweb.TCPSite(self._web_runner, "127.0.0.1", port)
            await site.start()
            logger.info(f"[danmaku_listener] web_console 已启动 http://127.0.0.1:{port}（无鉴权，仅本机调试）")
        except Exception:
            logger.error("[danmaku_listener] web_console 启动失败", exc_info=True)

    def _resume_service(self) -> bool:
        """set_service_enabled(true)：守护置红后的恢复路径（重建循环）。"""
        if self._loop is None or self._loop.is_closed():
            self._rebuild_count = 0
            self._loop_thread = threading.Thread(target=self._loop_main, name="danmaku-bridge-loop", daemon=True)
            self._loop_thread.start()
        return True

    def _start_loop_service(self) -> bool:
        """request_restart 出路：重建事件循环线程。"""
        self._resume_service()
        return True

    def stop(self) -> None:
        """关停（Eng T4 顺序写死）：stop_all future 等待 → 停循环 → join。"""
        self._service_on = False
        if self._bridge is not None and self._loop and not self._loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._bridge.stop_all(), self._loop)
                fut.result(timeout=10)
            except Exception:
                logger.error("[danmaku_listener] stop_all 等待失败（继续停机）", exc_info=True)
        self._stop_evt.set()
        if self._loop and not self._loop.is_closed():
            if self._web_runner is not None:
                async def _cleanup():
                    await self._web_runner.cleanup()
                try:
                    asyncio.run_coroutine_threadsafe(_cleanup(), self._loop).result(timeout=5)
                except Exception:
                    pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._loop_thread:
            self._loop_thread.join(timeout=5)
            self._loop_thread = None
        if self._worker:
            self._worker.join(timeout=3)
            self._worker = None
        self._bridge = None
        set_service_instance(None)
        logger.info("[danmaku_listener] 已关停（stop_all 完成/循环停止/线程 join 干净）")

    # ---------- 状态快照（/danmaku/status 数据源） ----------

    def worker_snapshot(self) -> dict:
        return self.get_status()


# ---------- 抖音 GIFT 增量换算（P1-2 义务；组件 TODOS"勿按增量消费"） ----------

def _gift_key(payload: dict, room: str) -> tuple:
    return (room, str(payload.get("user_id") or payload.get("user_name") or ""),
            str(payload.get("gift_id") or payload.get("gift_name") or ""))


def _gift_base_count(payload: dict) -> int:
    try:
        return max(1, int(payload.get("gift_count") or 1))
    except (TypeError, ValueError):
        return 1


def _gift_increment(room: str, payload: dict, lru: OrderedDict) -> int:
    """totalCount → 本次增量。首见视为 1（差额丢弃计数——答谢宁可少报）；
    差值 ≤0 丢弃；LRU 5000 键淘汰最旧（淘汰后首见语义重新触发，安全侧）。"""
    key = _gift_key(payload, room)
    total = _gift_base_count(payload)
    prev = lru.get(key)
    lru[key] = total
    if len(lru) > GIFT_LRU_MAX:
        lru.popitem(last=False)
    if prev is None:
        return 1
    delta = total - prev
    return delta if delta > 0 else 0


# ---------- 线格式归一（保留自上轮：扁平/嵌套双形态兼容） ----------

def _normalize_wire(msg: dict) -> Optional[dict]:
    if not isinstance(msg, dict):
        return None
    payload = msg.get("payload")
    if isinstance(msg.get("envelope"), dict) and isinstance(payload, dict):
        env = msg["envelope"]
    elif isinstance(payload, dict) and msg.get("category"):
        env = msg
        payload = dict(payload)
    else:
        return None
    return {
        "env": env,
        "payload": payload,
        "category": env.get("category"),
        "type": env.get("type") or payload.get("type"),
        "room": str(env.get("room_id", "")),
        "seq": env.get("seq"),
        "version": str(env.get("contract_version", "1.0.0")),
    }


def _sanitize_danmu_text(text: str) -> str:
    """S-1 最低防线（保留）：长度钳制 + 控制字符/零宽字符剥离。"""
    text = "".join(ch for ch in text if ch.isprintable() and ch not in "​‌‍﻿")
    return text[:200]


def _room_stats_value_key(stats: dict) -> str:
    """ROOM_STATS 值键串（2026-10-24 审查批次）：稳定排序拼接统计值——
    供限定时间去重按值丢弃（同值重复上报在窗口内只保留首次）。"""
    try:
        return ";".join(f"{k}={stats[k]}" for k in sorted(stats))[:200]
    except Exception:
        return ""


def build_danmaku_listener_service(config) -> Optional[DanmakuListenerService]:
    """main.py 托管挂钩工厂（保留原签名）：返回 None 表示未启用。"""
    def cfg_getter() -> dict:
        try:
            sec = config.get("danmaku_listener")
            return dict(sec) if isinstance(sec, dict) else {}
        except Exception:
            return {}
    sec = cfg_getter()
    if not sec.get("enabled"):
        logger.info("[danmaku_listener] enabled=false，托管服务不构建")
        return None
    return DanmakuListenerService(cfg_getter)


# ---------- 聚合器（保留自上轮：LIKE 聚合；DANMU 窗口聚合已于 2026-11-12 退役） ----------

class _LikeAggregator:
    """LIKE 窗口聚合（保留：用户需求"监听到谁点赞"）。"""

    def __init__(self, on_flush: Callable[[dict], None]):
        self._on_flush = on_flush
        self._buf: list[dict] = []
        self._window_start = time.time()

    def add(self, msg: dict) -> None:
        payload = msg.get("payload") or {}
        self._buf.append(payload)
        if (len(self._buf) >= LIKE_AGG_MAX
                or time.time() - self._window_start >= LIKE_AGG_WINDOW_S):
            self.flush()

    def maybe_flush(self) -> None:
        if self._buf and time.time() - self._window_start >= LIKE_AGG_WINDOW_S:
            self.flush()

    def flush(self) -> None:
        if not self._buf:
            return
        names = [str(p.get("user_name") or "") for p in self._buf]
        named = [n for n in names if n]
        shown = "、".join(named[:3])
        if len(named) > 3:
            shown += f" 等{len(named)}人"
        elif not named:
            shown = "有人"
        head, rest = self._buf[0], self._buf[1:]
        merged = dict(head)
        merged["like_user_summary"] = shown
        merged["like_count"] = len(self._buf)
        self._on_flush(merged)
        self._buf = []
        self._window_start = time.time()


# _DanmuAggregator（DANMU 窗口聚合，B-1 对话链限速）已于 2026-11-12 退役：
# 5s 窗口内 ≥2 条弹幕被合并成一条（user_name '、'连接 + content '[名]内容；'
# 拼接）进对话链——黑名单按合并串查失效、一条违禁/外语殃及窗口内他人正常弹幕、
# LLM 无法分别回复、念弹幕念拼接串；且其打下的 aggregated 标记在 _dispatch 即
# 被丢弃，下游全程无感知。限速职能归 comment 遗忘定时器
# （comment_forget_duration，攒批但逐条独立处理，语义完好）。
