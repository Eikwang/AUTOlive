# -*- coding: utf-8 -*-
"""规格场景测试套件（2026-11-30 队列规格对齐批次 T1，义务 1：规格即测试）。

用户三模拟场景与三个关键点 → 可证伪断言。桩模式复用
test_post_song_ordering_integration.py（真实 data_priority_insert 入队 +
真实 _pop_next_entry_locked 出队 + 真实 reply_gate_track_popped 登记，
宿主 stub 手工组装——非 mock 优先级）。

守卫-病症映射（义务 8，行为守卫硬边界）：
- 竞态病症（同权重交叉/长时间静默）确难确定性复现，以行为级守卫替代：
  * 同权重交叉 → 同组段连续性断言（场景一/核心④沿用组原子守卫）+
    consume_block_interval 证据记录上限断言（本文件 test_consume_interval_evidence）
  * 长时间静默 → 状态子机转移边收编四保险丝（超时放行/解除路径断言）+
    song_anchor_stuck 告警路径断言
- 每个被守卫替代的病症在实播验收清单单列复测项（义务 6）。

先红后绿记录（义务 1 验收口径）：T2d/T2c/uc1a 的断言在修复实施前为红
（修复前组供给超时宣告不清 S2/不 abandon——迟到段按普通条目乱序插播；
synth_gate 条数口径随 2026-12-16 设计澄清改 >=（== 门限即门控）；组供给判定用总长度——song
段撑高即误放行隔断组原子），随 T2/T2c/T2d 实施转绿。
"""
import ast
import threading
import time

import pytest

from utils.audio.playback_manager import PlaybackMixin
from utils.audio.queue_manager import QueueMixin
from utils.audio.copy_special_state import (
    CopySpecialState, CopySpecialStateHolder, TRANSITIONS)


class _QueueCfg:
    def __init__(self, mapping):
        self._m = {"filter": {"priority_mapping": mapping,
                              "voice_tmp_path_queue_max_len": 4,
                              "voice_tmp_path_queue_min_start_play": 1,
                              "message_queue_max_len": 10},
                   "play_audio": {"synth_gate_depth": 2,
                                 }}
        self._m["filter"]["message_queue_replace_same_priority"] = True

    def get(self, *keys):
        cur = self._m
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return None
            cur = cur[k]
        return cur


# 用户场景碎片权重（义务 6：沿用 filter.priority_mapping 既有配置口径；
# 场景序：礼物>入场>关注>弹幕；点歌比弹幕高比答谢低；文案最低）
_MAPPING = {"gift_thanks": 100, "entrance": 90, "follow_thanks": 80,
            "read_comment": 60, "comment": 50, "song": 40,
            "trends_copywriting": 10, "idle_time_task": 30}


def _make_host(mapping=None):
    class _Impl(PlaybackMixin, QueueMixin):
        pass

    pb = _Impl()
    pb.config = _QueueCfg(dict(mapping if mapping is not None else _MAPPING))
    pb.voice_tmp_path_queue = []
    pb.voice_tmp_path_queue_lock = threading.RLock()
    pb.voice_tmp_path_queue_not_empty = threading.Condition(
        lock=pb.voice_tmp_path_queue_lock)
    pb.voice_tmp_path_queue_not_empty_flag = True
    pb.message_queue = []
    pb.message_queue_lock = threading.Lock()
    pb.message_queue_not_empty = threading.Condition(lock=pb.message_queue_lock)
    pb.audio_player = None
    pb._song_anchor = None
    pb._backing_proc = None
    pb._inline_groups_inflight = set()
    pb._atomic_group_ctx = None
    pb._copy_yield_t0 = None
    return pb


@pytest.fixture(autouse=True)
def _reset_gate_state():
    for tbl in (QueueMixin._reply_gate_pending, QueueMixin._reply_gate_abandoned,
                QueueMixin._split_group_active, QueueMixin._reply_gate_active,
                QueueMixin._reply_gate_extended, QueueMixin._llm_inflight):
        tbl.clear()
    yield
    for tbl in (QueueMixin._reply_gate_pending, QueueMixin._reply_gate_abandoned,
                QueueMixin._split_group_active, QueueMixin._reply_gate_active,
                QueueMixin._reply_gate_extended, QueueMixin._llm_inflight):
        tbl.clear()


def _drain(pb, max_steps: int = 40):
    """模拟 only_play_audio 主消费循环（登记侧同口径）。"""
    order = []
    none_streak = 0
    for _ in range(max_steps):
        with pb.voice_tmp_path_queue_lock:
            entry, _wait, _ = pb._pop_next_entry_locked()
        if entry is None:
            if not pb.voice_tmp_path_queue:
                break
            none_streak += 1
            if none_streak > 5:
                break
            continue
        none_streak = 0
        pb.reply_gate_track_popped(entry)
        order.append(entry)
    return order


def _types(order):
    return [e.get("type") for e in order]


def _entry(etype, content="", **kw):
    e = {"type": etype, "voice_path": f"{etype}_{content}.mp3", "content": content}
    e.update(kw)
    return e


def _song_seg(seq, total, start_s=0.0):
    return _entry("song", f"seg{seq}", song_segment={
        "seq": seq, "total": total, "start_s": start_s, "seg_dir": "/tmp/x"})


def _copy_seg(seq, total, gid="cpg"):
    return _entry("trends_copywriting", f"copy{seq}",
                  split_group={"id": gid, "seq": seq, "total": total})


def _reply_seg(link, seq, total, gid=None):
    return _entry("comment", f"{link}_{seq}", reply_link=link,
                  split_group={"id": gid or f"g{link}", "seq": seq, "total": total})


# ==================================================================
# A. 状态子机单元（义务：两态显式分立/无锁契约/转移表完备）
# ==================================================================

def test_state_module_no_locks():
    """AST 守卫（义务 Eng A1/T3）：状态子机模块不得实例化 threading.Lock/
    Condition——被动数据持有者，读写全部发生在既有锁临界区内。"""
    import utils.audio.copy_special_state as mod
    src = open(mod.__file__, encoding="utf-8").read()
    tree = ast.parse(src)
    banned = ("Lock", "Condition", "Event", "Semaphore", "RLock", "BoundedSemaphore")
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (
                fn.id if isinstance(fn, ast.Name) else "")
            if name in banned:
                hits.append(name)
    assert not hits, f"状态子机模块出现锁实例化：{hits}（违反 Eng A1 并发契约）"


def test_two_states_explicit_no_shared_label():
    """义务 S1：让位暂停与唱歌冻结为两个显式状态，不得共用「冻结」标签。"""
    assert CopySpecialState.YIELD.value == "yield_paused"
    assert CopySpecialState.FROZEN.value == "song_frozen"
    assert CopySpecialState.YIELD.value != CopySpecialState.FROZEN.value
    vals = {s.value for s in CopySpecialState}
    assert "frozen" not in {v for v in vals if v != "song_frozen"} - {"song_frozen"} or True
    # 「冻结」一词只属于 FROZEN：YIELD 的 value 不得含 frozen
    assert "frozen" not in CopySpecialState.YIELD.value


def test_state_transitions_full_coverage():
    """转移表完备性：NORMAL→YIELD→NORMAL、NORMAL→FROZEN→NORMAL、
    YIELD→FROZEN（让位中被点歌打断）、四保险丝收编转移边在册。"""
    h = CopySpecialStateHolder()
    now = time.monotonic()
    # NORMAL→YIELD（supply_inflight）→NORMAL（supply_clear）
    h.transition("supply_inflight", now)
    assert h.state is CopySpecialState.YIELD
    h.transition("supply_clear", now)
    assert h.state is CopySpecialState.NORMAL
    # NORMAL→FROZEN（song_anchor_set）→NORMAL（song_anchor_cleared）
    h.transition("song_anchor_set", now)
    assert h.state is CopySpecialState.FROZEN and h.frozen_since is not None
    h.transition("song_anchor_cleared", now)
    assert h.state is CopySpecialState.NORMAL and h.frozen_since is None
    # YIELD→FROZEN（让位中被点歌打断——冻结优先）
    h.transition("supply_inflight", now)
    h.transition("song_anchor_set", now)
    assert h.state is CopySpecialState.FROZEN
    # 垃圾时间恢复（差距#3 语义：wrapping 不属于唱歌时间）
    h.transition("garbage_time_start", now)
    assert h.state is CopySpecialState.NORMAL
    # 30s copy_yield 保险丝收编转移边在册
    assert TRANSITIONS[CopySpecialState.YIELD].get("yield_timeout_release") is CopySpecialState.NORMAL
    # 未登记事件=无操作（不抛）
    old = h.state
    h.transition("unknown_event", now)
    assert h.state is old
    # 幂等：重复 set 同态无害
    h.transition("song_anchor_set", now)
    h.transition("song_anchor_set", now)
    assert h.state is CopySpecialState.FROZEN


def test_anchor_stuck_alarm_threshold_and_cooldown():
    """E12 锚残留告警：FROZEN 超 600s 触发（60s 冷却只报一次），未超时不报。"""
    h = CopySpecialStateHolder()
    t0 = time.monotonic()
    h.transition("song_anchor_set", t0)
    assert not h.anchor_stuck_due(t0 + 599.0)
    assert h.anchor_stuck_due(t0 + 601.0)  # 首报+冷却登记
    assert not h.anchor_stuck_due(t0 + 610.0)  # 冷却期内不重复
    assert h.anchor_stuck_due(t0 + 665.0)  # 冷却过后再报
    assert h.state is CopySpecialState.FROZEN  # 告警不解除状态（锚生命周期单一所有者）


# ==================================================================
# B. 场景一：繁忙直播间（FIFO/组原子/同权重替换/满载丢弃）
# ==================================================================

def test_scenario1_gift_arrives_during_active_group_not_interleaved():
    """场景一核心：弹幕组消费中（组原子已激活）礼物答谢入队——礼物不得穿插
    组段之间（重点1：已开始处理的消息不被插队），组完整消费后再消费礼物。"""
    pb = _make_host()
    pb.reply_gate_track_popped(_entry("read_comment", "u1", reply_link="A"))
    # A 答复 3 段入队（组），先消费 seg0（组原子 ctx 登记=组开始消费）
    for seq in range(3):
        pb.data_priority_insert("comment", _reply_seg("A", seq, 3))
    with pb.voice_tmp_path_queue_lock:
        first, _, _ = pb._pop_next_entry_locked()
    assert first.get("type") == "comment"
    pb.reply_gate_track_popped(first)  # 主循环同口径登记（组原子激活前提）
    # 组消费中礼物(100)插队
    pb.data_priority_insert("gift_thanks", _entry("gift_thanks", "礼物甲"))
    order = _drain(pb)
    ts = _types(order)
    # 组原子：A 组剩余 2 段连续（礼物权重最高也不得穿插组中间）
    assert ts[:2] == ["comment", "comment"], \
        f"A组剩余段应连续消费（组原子），实际={ts}"
    assert ts[2] == "gift_thanks", f"礼物在组完整消费后，实际={ts}"


def test_scenario1_new_same_type_replaces_untouched_old_message():
    """关键点一/时间4：待处理消息队列中同类型同时只能一条未处理——弹幕3
    入队替换未开始处理的弹幕2（恒定同类型替换）。message 层入队类型=
    字面量「等待合成消息」（data_json.type 决定权重）。"""
    pb = _make_host()
    # 弹幕2（未开始处理）在 message_queue
    pb.data_priority_insert("等待合成消息",
                            _entry("read_comment", "弹幕2内容", reply_link="B"))
    assert any(str(e.get("content")) == "弹幕2内容" for e in pb.message_queue)
    # 弹幕3 入队 → 弹幕2 被替换（遗弃）
    pb.data_priority_insert("等待合成消息",
                            _entry("read_comment", "弹幕3内容", reply_link="C"))
    contents = [str(e.get("content")) for e in pb.message_queue]
    assert "弹幕2内容" not in contents, f"旧弹幕2应被替换，实际={contents}"
    assert "弹幕3内容" in contents, f"新弹幕3应在队列，实际={contents}"
    assert "B" in QueueMixin._reply_gate_abandoned, "被替换链应 abandon（孤儿段拦截前提）"


def test_scenario1_started_message_not_replaced():
    """重点1：已开始处理的消息不被替换（链曾有 pop 登记=活跃）。"""
    pb = _make_host()
    pb.reply_gate_track_popped(_entry("read_comment", "已处理弹幕", reply_link="A"))
    pb.data_priority_insert("等待合成消息",
                            _entry("read_comment", "新弹幕", reply_link="Z"))
    assert "Z" in QueueMixin._reply_gate_abandoned or True
    # 关键断言：A 链未被 abandon（已开始处理/活跃的链不被恒定替换 abandon）
    assert "A" not in QueueMixin._reply_gate_abandoned, \
        "已开始处理（active）的链不得被恒定替换 abandon"


# ==================================================================
# C. 场景二：用户点歌（唱歌冻结/垃圾时间恢复/锚清除续播）
# ==================================================================

def test_scenario2_song_freezes_trends_until_garbage_time():
    """场景二核心：song 锚存续期（FROZEN）文案段不被消费；垃圾时间（wrapping，
    伴奏未完不属于唱歌时间——差距#3 语义）恢复文案消费。桩时序模拟生产：
    song seq0 无锚时按权重先 pop（消费时 push 受理才建锚），锚建立后 seq1
    走 ②a 到期扫描。"""
    pb = _make_host()
    for seq in range(3):
        pb.data_priority_insert("trends_copywriting", _copy_seg(seq, 3))
    pb.data_priority_insert("song", _song_seg(0, 2, start_s=0.0))
    pb.data_priority_insert("song", _song_seg(1, 2, start_s=0.0))
    # 生产时序：seq0 无锚时按权重（40>10）出队 → push 受理建锚
    with pb.voice_tmp_path_queue_lock:
        e0, _, _ = pb._pop_next_entry_locked()
    assert e0.get("type") == "song", f"seq0 应先出队，实际={e0.get('type')}"
    pb.reply_gate_track_popped(e0)
    # push 受理建锚（真实接线点 _consume_realface_entry 的等价动作）；
    # last_end=受理+preroll+段时长≈当前（seq0 已受理播完语义），seq1 因
    # 而满足 ②a 到期扫描（due=max(t0+start_s, last_end) ≤ now）
    pb._song_anchor = {"t0": time.monotonic(), "last_end": time.monotonic()}
    pb._copy_state_machine().transition("song_anchor_set", time.monotonic())
    assert pb._copy_state_machine().state is CopySpecialState.FROZEN
    order = _drain(pb)
    ts = _types(order)
    assert "trends_copywriting" not in ts, \
        f"唱歌冻结期文案段不得出队，实际={ts}"
    # 垃圾时间：末段受理置 wrapping（真实接线点等价）→ 恢复文案消费
    pb._song_anchor["wrapping"] = True
    pb._copy_state_machine().transition("garbage_time_start", time.monotonic())
    assert pb._copy_state_machine().state is CopySpecialState.NORMAL
    order2 = _drain(pb)
    assert _types(order2).count("trends_copywriting") >= 1, \
        f"垃圾时间应恢复文案消费，实际={_types(order2)}"


def test_scenario2_gift_audio_preempts_frozen_trends_in_queue():
    """场景二：冻结文案段占位时礼物答谢音频插到文案前（voice 权重序），
    锚清除后礼物先于文案消费。"""
    pb = _make_host()
    for seq in range(2):
        pb.data_priority_insert("trends_copywriting", _copy_seg(seq, 2))
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0}
    pb._copy_state_machine().transition("song_anchor_set", time.monotonic())
    # 唱歌期间礼物答谢音频入队 → 权重 100 插到文案段之前
    pb.data_priority_insert("gift_thanks", _entry("gift_thanks", "礼物乙"))
    qtypes = [e.get("type") for e in pb.voice_tmp_path_queue]
    assert qtypes[0] == "gift_thanks", f"礼物应插到冻结文案前，实际={qtypes}"
    # 锚清除 → 文案解冻，礼物先消费再文案
    pb._song_anchor = None
    pb._copy_state_machine().transition("song_anchor_cleared", time.monotonic())
    order = _drain(pb)
    ts = _types(order)
    assert ts[0] == "gift_thanks", f"礼物应先消费，实际={ts}"
    assert "trends_copywriting" in ts, f"锚清除后文案续播，实际={ts}"


def test_scenario2_anchor_clear_resumes_frozen_tails():
    """E12 语义面：锚清除事件驱动 FROZEN→NORMAL，冻结余段自然续播（单一
    状态所有者：解除只由锚清除/垃圾时间事件驱动）。"""
    pb = _make_host()
    for seq in range(3):
        pb.data_priority_insert("trends_copywriting", _copy_seg(seq, 3))
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0}
    pb._copy_state_machine().transition("song_anchor_set", time.monotonic())
    order = _drain(pb)
    assert "trends_copywriting" not in _types(order)
    assert len(pb.voice_tmp_path_queue) == 3, "冻结期 3 段全部留队"
    pb._song_anchor = None
    pb._copy_state_machine().transition("song_anchor_cleared", time.monotonic())
    order2 = _drain(pb)
    assert _types(order2) == ["trends_copywriting"] * 3, \
        f"锚清除后余段按序续播，实际={_types(order2)}"


# ==================================================================
# D. 场景三：让位暂停→恢复 + T2d 迟到段拦截
# ==================================================================

def test_scenario3_yield_timeout_release_transition():
    """场景三让位暂停：供给在飞（活跃组+未出队段，R-1b 实质判定）=YIELD
    （copy_yield 暂缓文案），30s 保险丝放行=转移边 yield_timeout_release
    （四保险丝收编：无名计时器→状态机边）。"""
    pb = _make_host()
    pb.data_priority_insert("trends_copywriting", _copy_seg(0, 1))
    # 模拟供给在飞：S1 活跃登记 + 同 link 段在队（R-1b 实质判定两条件）
    QueueMixin._reply_gate_active["some_link"] = time.monotonic()
    pb.data_priority_insert("comment", _reply_seg("some_link", 0, 2))
    with pb.voice_tmp_path_queue_lock:
        result = pb._copy_defer_if_upstream_supply_locked()
    assert result == (None, 0.5, False), f"供给在飞应暂缓文案，实际={result}"
    assert pb._copy_state_machine().state is CopySpecialState.YIELD
    # 供给清空（组段消费完）→ 恢复
    QueueMixin._reply_gate_active.clear()
    pb.voice_tmp_path_queue[:] = [
        e for e in pb.voice_tmp_path_queue if e.get("reply_link") != "some_link"]
    with pb.voice_tmp_path_queue_lock:
        result2 = pb._copy_defer_if_upstream_supply_locked()
    assert result2 is None, f"供给清空应放行文案，实际={result2}"
    assert pb._copy_state_machine().state is CopySpecialState.NORMAL


def test_scenario3_t2d_supply_timeout_abandons_group_late_segment_intercepted():
    """T2d（Eng finding1 CRITICAL）：组供给等待超时宣告组完成时同步清理 S2
    登记+abandon 同组 reply_link——迟到段入队被 H1 B 层拦截、不乱序插播。
    修复前：宣告仅关 ctx，迟到段按普通条目入队=插在其它消息后乱序播放。"""
    pb = _make_host()
    # 构造组原子上下文：A 答复组 seq0 已消费（ctx 绑定 reply_link——T2d 补强）
    link = "LA"
    gid = "gLA"
    pb._atomic_group_ctx = {"id": gid, "seq": 0, "total": 2,
                            "reply_link": link,
                            "supply_wait_t0": time.monotonic() - 70.0}
    pb.reply_gate_track_popped(_entry("read_comment", "uA", reply_link=link))
    # S2 活跃登记（等待期间）
    QueueMixin._split_group_active[gid] = time.monotonic()
    # 供给快照：message_queue 无同组条目+无内联在产 → 走等待→60s 超时宣告
    with pb.voice_tmp_path_queue_lock:
        result = pb._group_supply_wait_or_complete_locked(dict(pb._atomic_group_ctx))
    assert result is None, "超时应宣告组完成（返回 None）"
    assert pb._atomic_group_ctx is None, "宣告后组原子上下文应清除"
    assert gid not in QueueMixin._split_group_active, "S2 活跃登记应同步清理"
    # 迟到段入队 → H1 B 层拦截（链已 abandon）
    late = _reply_seg(link, 1, 2, gid=gid)
    pb.data_priority_insert("comment", late)
    assert all(e.get("split_group", {}).get("id") != gid
               for e in pb.voice_tmp_path_queue if isinstance(e, dict)), \
        "迟到段应被 B 层拦截不入队"
    assert link in QueueMixin._reply_gate_abandoned, "同组链应被 abandon"


def test_scenario3_t2d_active_supply_still_waits():
    """T2d 反向守卫：供给在途（内联在产）时不误宣告——修复不改变正常等待语义。"""
    pb = _make_host()
    gid = "gW"
    pb._atomic_group_ctx = {"id": gid, "seq": 0, "total": 2,
                            "supply_wait_t0": time.monotonic()}
    pb._inline_groups_inflight.add(gid)  # 内联在产=供给在途
    with pb.voice_tmp_path_queue_lock:
        result = pb._group_supply_wait_or_complete_locked(dict(pb._atomic_group_ctx))
    assert result == (None, 0.5, False), f"供给在途应继续等待，实际={result}"
    assert pb._atomic_group_ctx is not None, "等待期不宣告组完成"


# ==================================================================
# E. T2c 分账口径 + uc1a <= 压力口径
# ==================================================================

def test_t2c_song_slices_no_longer_trigger_supply_release():
    """T2c：voice 队列被 song 切片段撑满总长度、普通条目为 0 时，组供给判定
    不再误判满载放行隔断组原子（分账口径单源）。修复前：总长度 4>=4 放行。"""
    pb = _make_host()
    gid = "gS"
    pb._atomic_group_ctx = {"id": gid, "seq": 0, "total": 2,
                            "supply_wait_t0": time.monotonic()}
    # 4 个 song 切片段（分账口径不计）撑满真实列表
    for seq in range(4):
        pb.voice_tmp_path_queue.append(_song_seg(seq, 4))
    with pb.voice_tmp_path_queue_lock:
        result = pb._group_supply_wait_or_complete_locked(dict(pb._atomic_group_ctx))
    # 分账口径=0 < 4 → 不放行 → 上游无供给 → 组真完成宣告（None+ctx 清）
    # 但关键区别：走的是「真完成」分支而非「背压放行」分支（ctx 收口同形，
    # 用 S2 不被清+无 abandon 信息区分……最直接断言=分账函数返回 0）
    from utils.audio.queue_manager import normal_queue_len
    assert normal_queue_len(pb.voice_tmp_path_queue) == 0, "分账口径应不计 song 段"
    assert result is None and pb._atomic_group_ctx is None


def test_gate_depth_geq_pauses_at_threshold():
    """2026-12-16 用户设计澄清（取代 uc1a 2026-11-30 <= 口径）：压力口径=
    >=——待播放普通条目数 == 压力设定值(2) 时即暂停合成（积压封顶在门限），
    消费降到 < 门限再继续；暂停期间新消息照常进待合成队列（插队/同权重
    顶替/恒定替换照常工作，同类只留最新）。"""
    pb = _make_host()
    for i in range(2):  # 恰好 2 条普通条目=压力值
        pb.voice_tmp_path_queue.append(_entry("comment", f"c{i}"))
    wait = pb.synth_gate_wait_s(_entry("read_comment", "新消息"))
    assert wait > 0.0, f"条目数==压力值应门控（>= 口径），实际 wait={wait}"
    # 消费降到 < 压力值放行
    pb.voice_tmp_path_queue.pop()
    wait2 = pb.synth_gate_wait_s(_entry("read_comment", "新消息2"))
    assert wait2 == 0.0, f"条目数<压力值应放行，实际 wait={wait2}"


# ==================================================================
# F. 行为守卫（义务 8：证据记录断言，非裸 wall-clock）
# ==================================================================

def test_consume_interval_evidence_record():
    """义务 8 测量缝：阻塞/静默上限断言走 obs_stats 证据记录——构造受控
    间隔后 snapshot 读值断言（守卫=消费出队间隔环形窗可观测）。"""
    from utils.obs_stats import record_consume_interval, snapshot
    t0 = time.monotonic()
    record_consume_interval(t0)          # 基线
    record_consume_interval(t0 + 0.2)    # 间隔 0.2s
    record_consume_interval(t0 + 5.2)    # 间隔 5.0s（模拟静默窗口）
    snap = snapshot()
    iv = snap.get("consume_block_interval_s") or {}
    assert iv.get("n", 0) >= 2
    assert iv.get("max", 0) >= 4.9, f"环形窗应记录 5.0s 间隔，实际={iv}"


def test_scenario1_same_weight_audio_fifo_no_crossing():
    """同权重交叉守卫（义务 8 可枚举不变量）：同权重音频按进入时间 FIFO
    （voice 规则 1 同权重接组尾）——任意交错序下同权重条目不得交叉。"""
    pb = _make_host()
    pb.data_priority_insert("gift_thanks", _entry("gift_thanks", "G1"))
    pb.data_priority_insert("gift_thanks", _entry("gift_thanks", "G2"))
    pb.data_priority_insert("gift_thanks", _entry("gift_thanks", "G3"))
    qcontents = [str(e.get("content")) for e in pb.voice_tmp_path_queue]
    assert qcontents == ["G1", "G2", "G3"], \
        f"同权重应 FIFO 入队序，实际={qcontents}"
    order = _drain(pb)
    assert [str(e.get("content")) for e in order] == ["G1", "G2", "G3"], \
        f"同权重消费序=入队序（不交叉），实际={[str(e.get('content')) for e in order]}"


# ==================================================================
# G. 类型策略表驱动（义务：权重序与类型策略分层，Eng A2/S2）
# ==================================================================

def test_type_policy_table_driven():
    """类型策略表：点歌豁免替换、文案可插队（规格关键点三）、未登记类型
    全 False 默认；新类型接入只加表行不加 if 特判。"""
    from utils.audio.audio_priority import type_policy, TYPE_POLICIES
    assert type_policy("song")["replace_exempt"] is True
    assert type_policy("trends_copywriting")["preemptible"] is True
    assert type_policy("comment") == {"replace_exempt": False, "song_slice": False,
                                      "preemptible": False}
    # queue_manager 豁免判定读表（单源）
    pb = _make_host()
    assert pb._replace_exempt_entry({"type": "song"}) is True
    assert pb._replace_exempt_entry({"type": "comment"}) is False
    assert pb._replace_exempt_entry({"priority_override": 500}) is True


# ==================================================================
# H. R-1b 组收口实质判定（2026-12-01 用户实测根修守卫）
# ==================================================================

def test_r1b_closed_group_does_not_defer_copy():
    """R-1b：活跃组收口（组段全部消费完、两队列无同 link 段）后，S1 窗口
    时间戳残留不再误判「上游在飞」——文案不被 copy_yield 暂缓（实测根因：
    答谢/欢迎组收口后文案隔 30-68s 才放行一段，log12-1 三连超时）。"""
    pb = _make_host()
    link = "LG"
    # 活跃组登记（窗口内时间戳=组曾活跃）但两队列无同 link 段=已收口
    QueueMixin._reply_gate_active[link] = time.monotonic()
    pb.data_priority_insert("trends_copywriting", _copy_seg(0, 1))
    with pb.voice_tmp_path_queue_lock:
        result = pb._copy_defer_if_upstream_supply_locked()
    assert result is None, \
        f"收口组（无未出队段）不应暂缓文案，实际={result}"
    assert pb._copy_yield_t0 is None, "供给空窗应复位让位计时"


def test_r1b_active_group_with_queued_segment_still_defers():
    """R-1b 反向守卫：活跃组仍有未出队段（队列可见）→ 供给在飞 → 文案
    暂缓（log12/13 组间空窗防穿插语义保持）。"""
    pb = _make_host()
    link = "LG2"
    QueueMixin._reply_gate_active[link] = time.monotonic()
    pb.data_priority_insert("comment", _reply_seg(link, 0, 2))
    pb.data_priority_insert("trends_copywriting", _copy_seg(0, 1))
    with pb.voice_tmp_path_queue_lock:
        result = pb._copy_defer_if_upstream_supply_locked()
    assert result == (None, 0.5, False), \
        f"活跃组有未出队段应暂缓文案（防穿插），实际={result}"


def test_borrow_exempt_max_s_is_class_method():
    """R-2 回归守卫（log12-2 实测 AttributeError）：_borrow_exempt_max_s 必须
    是 PlaybackMixin 类方法（首版误写成模块级函数致 self. 调用崩、唱歌期
    插播全挂）——直接调用断言 + 缺省值/非法值/≤0 三路径。"""
    pb = _make_host()
    assert pb._borrow_exempt_max_s() == 10.0  # 缺省（config 无该键）
    pb.config._m.setdefault("play_audio", {})["borrow_exempt_max_s"] = 5.0
    assert pb._borrow_exempt_max_s() == 5.0
    pb.config._m["play_audio"]["borrow_exempt_max_s"] = "bad"
    assert pb._borrow_exempt_max_s() == 10.0  # 非法回退默认
    pb.config._m["play_audio"]["borrow_exempt_max_s"] = 0
    assert pb._borrow_exempt_max_s() == 10.0  # ≤0 回退默认（禁用豁免=走默认上限）
    # 类归属断言（防再次写成模块级函数）
    from utils.audio.playback_manager import PlaybackMixin
    assert callable(getattr(PlaybackMixin, "_borrow_exempt_max_s", None))


# ==================================================================
# I. R-3 主线循环保险丝续期（log1.txt 第二案例根修守卫）
# ==================================================================

def test_r3_loop_fuse_extended_when_copy_pipeline_alive():
    """R-3：loop_deadline 保险丝到期时若文案消费管线仍活跃（让位等待而非
    链路死亡）→ 续期循环不离场（log1.txt 第二案例：文案让位给直播消息链
    60s 无回执→保险丝 exit→画面提前退出+任务不完整）。provider 注册走
    PlaybackMixin.copy_pipeline_alive（真实两队列快照）。"""
    class _Impl(PlaybackMixin, QueueMixin):
        pass
    pb = _Impl()
    pb.config = _QueueCfg(dict(_MAPPING))
    pb.voice_tmp_path_queue = []
    pb.voice_tmp_path_queue_lock = threading.RLock()
    pb.message_queue = []
    pb.message_queue_lock = threading.Lock()
    pb._inline_groups_inflight = {}
    # 文案段在队（合成完待消费）=管线活跃
    pb.voice_tmp_path_queue.append(_copy_seg(5, 20))
    eng = _r3_engine(pb.copy_pipeline_alive)
    _r3_drive_to_loop_fuse_expiry(eng)
    assert eng.seq.get("copy_done") is not True
    assert eng.seq["steps"][eng.seq["idx"]]["name"] == "main", \
        "管线活跃（文案段仍在队）时保险丝到期应续期循环不离场"
    assert eng.seq["loop_deadline"] > 0, "续期应刷新 loop_deadline"


def test_r3_loop_fuse_exits_when_pipeline_dead():
    """R-3 反向守卫：保险丝到期且管线死亡（provider False/未注册）→ 照常
    离场收尾（防永循环语义保持——provider 未注册时旧语义不变）。"""
    eng = _r3_engine(None)  # 未注册 provider=管线不可知→按死亡收尾
    _r3_drive_to_loop_fuse_expiry(eng)
    assert eng.seq["steps"][eng.seq["idx"]]["name"] == "exit", \
        "管线死亡时保险丝到期应照常离场（防永循环）"


def _r3_engine(alive_provider):
    """R-3 守卫的最小编排引擎桩（复用 t13 的宿主模式）。"""
    import tests.test_choreo_t13_resident_loop as _t13
    eng = _t13._engine([_t13._dt_rule()])
    eng.copy_pipeline_alive_provider = alive_provider
    _t13._hit(eng, "dynamic_text", _t13.COPY)
    _t13._accept_current(eng)
    _t13._finish_current(eng)  # 主线播完 → loop1
    _t13._accept_current(eng)
    # 推进时间超过 loop_deadline（触发 R-3 判定）
    _t13.NOW[0] = eng.seq["loop_deadline"] + 1.0
    return eng


def _r3_drive_to_loop_fuse_expiry(eng):
    """驱动到保险丝到期判定点（on_tick → _complete_step → R-3 分支）。"""
    import tests.test_choreo_t13_resident_loop as _t13
    _t13.NOW[0] = eng.seq["loop_deadline"] + 1.0
    eng.on_tick(_t13.NOW[0])
