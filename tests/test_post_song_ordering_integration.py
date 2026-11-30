# -*- coding: utf-8 -*-
"""歌毕消费序端到端集成仿真（2026-11-30 H1/H4/H6/H7 联合正确性证明）。

用户病症①④的精确场景：动态文案期间进入唱歌 → 唱歌期间新弹幕念白（权重
60）按优先级插到旧弹幕答复（权重 50）前面入队 → 歌毕 wrapping 垃圾时间。
修复前歌毕按队序自由消费 → 最新念白先播、旧答复后播（病症④），且回复组
段间被高权条目穿插（病症①）。

本仿真用真实的 data_priority_insert 入队（复现优先级插队）+ 真实的
_pop_next_entry_locked 出队（H1 弃守 / H4 组原子 / H6 配对门）+ 真实的
reply_gate_track_popped 登记（模拟 only_play_audio 主循环 L2013 的登记侧），
在 wrapping 锚下驱动完整消费循环，断言歌毕消费序正确。这是单元测试（各
测一个分支）之上的**联合正确性**证据——在用户实机运行前证明修复闭合。

宿主 stub 手工组装（test_group_atomic / test_copy_segment_yield 同款模式）。
"""
import threading
import time

import pytest

from utils.audio.playback_manager import PlaybackMixin
from utils.audio.queue_manager import QueueMixin


class _QueueCfg:
    def __init__(self, mapping):
        self._m = {"filter": {"priority_mapping": mapping,
                              "voice_tmp_path_queue_max_len": 100,
                              "voice_tmp_path_queue_min_start_play": 1,
                              "message_queue_max_len": 100}}

    def get(self, *keys):
        cur = self._m
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return None
            cur = cur[k]
        return cur


# 复现生产优先级：念白(60) > 答复(50) → 唱歌期间新念白插到旧答复前
_MAPPING = {"read_comment": 60, "comment": 50, "reread": 500,
            "song": 10, "trends_copywriting": 10, "assistant_anchor_text": 40}


def _make_host(mapping=None):
    class _Impl(PlaybackMixin, QueueMixin):
        pass

    pb = _Impl()
    pb.config = _QueueCfg(dict(mapping if mapping is not None else _MAPPING))
    pb.voice_tmp_path_queue = []
    pb.voice_tmp_path_queue_lock = threading.RLock()
    pb.voice_tmp_path_queue_not_empty = threading.Condition(
        lock=pb.voice_tmp_path_queue_lock)
    pb.voice_tmp_path_queue_not_empty_flag = True  # 已达首播阈值，直接可消费
    pb.message_queue = []
    pb.message_queue_lock = threading.Lock()
    pb.message_queue_not_empty = threading.Condition(lock=pb.message_queue_lock)
    pb.audio_player = None
    pb._song_anchor = None
    pb._backing_proc = None
    pb._inline_groups_inflight = set()
    return pb


@pytest.fixture(autouse=True)
def _reset_gate_state():
    QueueMixin._reply_gate_pending.clear()
    QueueMixin._reply_gate_abandoned.clear()
    QueueMixin._split_group_active.clear()
    QueueMixin._reply_gate_active.clear()
    QueueMixin._reply_gate_extended.clear()
    yield
    QueueMixin._reply_gate_pending.clear()
    QueueMixin._reply_gate_abandoned.clear()
    QueueMixin._split_group_active.clear()
    QueueMixin._reply_gate_active.clear()
    QueueMixin._reply_gate_extended.clear()


def _rc(link):
    return {"type": "read_comment", "reply_link": link,
            "voice_path": f"rc_{link}.mp3", "content": f"念白{link}"}


def _reply(link, gid=None, seq=None, total=None):
    e = {"type": "comment", "reply_link": link,
         "voice_path": f"reply_{link}_{seq if seq is not None else 0}.mp3",
         "content": f"回复{link}" + (f"第{seq + 1}段" if seq is not None else "")}
    if gid is not None:
        e["split_group"] = {"id": gid, "seq": seq, "total": total}
    return e


def _wrapping(t_offset: float = 5.0):
    """歌毕 wrapping 锚：t0 仍在（人声已结束），wrapping=True。"""
    return {"t0": time.monotonic() - t_offset, "wrapping": True, "last_end": 0.0}


def _drain(pb, max_steps: int = 40):
    """模拟 only_play_audio 主消费循环：出队 → 登记（track_popped）→ 记录。

    与生产一致：每次 _pop_next_entry_locked 返回后，对出队条目调用
    reply_gate_track_popped（配对门登记侧，H7 修复点）。entry=None 表示
    门控等待或队列空；队列空即停。"""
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
                break  # 门控持续等待（无供给），仿真不无限循环
            continue
        none_streak = 0
        pb.reply_gate_track_popped(entry)  # 登记侧：与主循环 L2013 同口径
        order.append(entry)
    return order


def _links(order):
    return [e.get("reply_link") for e in order]


def _link_seq(order):
    return [(e.get("reply_link"),
             (e.get("split_group") or {}).get("seq")) for e in order]


# ------------------------------------------------------------------ 病症④核心

def test_wrapping_older_pending_reply_group_before_newer_read_comment():
    """核心回归：歌毕 wrapping，pending 旧答复(2段组) 在队尾、最新念白在队首
    → 必须先完整消费旧答复组（H4 组原子 contiguous），再消费新念白（H6 配对门
    跳过队首念白）。修复前会先播新念白（病症④）或在答复组段间插念白（病症①）。"""
    pb = _make_host()
    pb._song_anchor = _wrapping()
    # 唱歌前：旧念白 A 已消费 → pending[A] 登记（其答复合成中）
    pb.reply_gate_track_popped(_rc("A"))
    assert "A" in QueueMixin._reply_gate_pending
    # 唱歌期间：旧答复 A 合成（2 段组），随后新念白 B 到达 → 优先级 60>50，
    # B 被插到 A 答复前面（这正是致病前提）
    pb.data_priority_insert("comment", _reply("A", gid="gA", seq=0, total=2))
    pb.data_priority_insert("comment", _reply("A", gid="gA", seq=1, total=2))
    pb.data_priority_insert("read_comment", _rc("B"))
    qlinks = [e.get("reply_link") for e in pb.voice_tmp_path_queue]
    assert qlinks.index("B") < qlinks.index("A"), \
        f"前提：新念白B应排在旧答复A前（优先级插队），实际队序={qlinks}"
    order = _drain(pb)
    ls = _link_seq(order)
    # H6：旧答复 A 组先于新念白 B 消费（配对门跳过队首 B）
    assert _links(order)[0] == "A", f"旧答复A应最先消费，实际={_links(order)}"
    # H4：A 组两段连续（seg0→seg1，中间不插 B）
    assert ls[:2] == [("A", 0), ("A", 1)], f"A组应连续，实际={ls}"
    # 新念白 B 在 A 组完整消费后才出现
    assert "B" not in _links(order)[:2], f"B不得插入A组中间，实际={_links(order)}"
    assert _links(order)[-1] == "B", f"B应最后消费，实际={_links(order)}"


def test_wrapping_multiple_pending_replies_all_before_any_new_read_comment():
    """病症①混乱：多个 pending 旧答复 + 一条最新念白 → 所有旧答复消费完才
    放行新念白，不得新旧交错。"""
    pb = _make_host()
    pb._song_anchor = _wrapping()
    pb.reply_gate_track_popped(_rc("A"))  # 更早
    pb.reply_gate_track_popped(_rc("B"))  # 稍晚
    # 旧答复 A、B 入队（同权重 50，FIFO：A 在前），新念白 C（60）插队到最前
    pb.data_priority_insert("comment", _reply("A"))
    pb.data_priority_insert("comment", _reply("B"))
    pb.data_priority_insert("read_comment", _rc("C"))
    qlinks = [e.get("reply_link") for e in pb.voice_tmp_path_queue]
    assert qlinks[0] == "C", f"前提：C应在队首，实际={qlinks}"
    order = _drain(pb)
    links = _links(order)
    # 所有旧答复（A、B）必须在新念白 C 之前
    c_pos = links.index("C")
    assert set(links[:c_pos]) == {"A", "B"}, \
        f"C之前应只有A/B答复，实际前半段={links[:c_pos]}"
    assert links[-1] == "C", f"C应最后，实际={links}"
    # 不得出现 C 之后又出现旧答复（交错）
    assert "A" not in links[c_pos:] and "B" not in links[c_pos:], \
        f"不得新旧交错，实际={links}"


def test_wrapping_abandoned_reply_dropped_then_newer_read_comment():
    """H1+H6 联合：旧答复段先合成入库（B 层未拦，因当时未 abandon），随后链在
    唱歌中被 abandon（恒定替换）→ 该段成为滞留 voice 队列的孤儿 → H1 出队最后
    一公里丢弃它；pending 已被 abandon 解除 → 新念白正常消费，不被已死链阻塞。
    （若先 abandon 再入队，B 层入队拦截会直接丢弃——本测试刻意先入队后 abandon，
    覆盖 H1 出队守卫这条互补路径。）"""
    pb = _make_host()
    pb._song_anchor = _wrapping()
    pb.reply_gate_track_popped(_rc("A"))          # A 念白已消费，pending[A]
    # 生产时序：答复先合成入库（此时 A 未 abandon，B 层放行）
    pb.data_priority_insert("comment", _reply("A", gid="gA", seq=0, total=1))
    pb.data_priority_insert("read_comment", _rc("B"))
    qlinks = [e.get("reply_link") for e in pb.voice_tmp_path_queue]
    assert "A" in qlinks and qlinks.index("B") < qlinks.index("A"), \
        f"前提：A段已滞留队列且B在队首，实际={qlinks}"
    # 唱歌中 A 链被替换/遗弃 → 滞留段成孤儿（abandon 不清 voice 队列=锁序约束）
    pb.abandon_reply_link("A")
    assert "A" not in QueueMixin._reply_gate_pending, "abandon 应解除 pending"
    assert "A" in QueueMixin._reply_gate_abandoned
    assert "A" in [e.get("reply_link") for e in pb.voice_tmp_path_queue], \
        "abandon 不应清 voice 队列（H1 守卫点在出队侧）"
    order = _drain(pb)
    links = _links(order)
    assert "A" not in links, f"孤儿A段应被H1出队丢弃，不得消费，实际={links}"
    assert links == ["B"], f"应只剩B消费，实际={links}"


# ------------------------------------------------- 真实生产配置（100/100）场景

# config.json 实测：read_comment=100, comment=100（等优先级，FIFO 入库）。
# 此时病症④不靠优先级插队复现，而靠【回复多切分段的合成间隙】：A 念白先消费
# → A 答复 seg0 合成入库 → 新念白 B 到达入库（FIFO 排在 seg0 后）→ A 答复
# seg1 稍后合成入库 → 队序 [A-seg0, B, A-seg1]。wrapping 期（H4 修复前）组原子
# fail-open → 自由消费按队序弹 A0→B→A1 = B 穿插进 A 组 = 病症④实锤。
_REAL_MAPPING = dict(_MAPPING)
_REAL_MAPPING["read_comment"] = 100
_REAL_MAPPING["comment"] = 100


def test_real_config_100_100_reply_segments_interleaved_by_read_comment_group_atomic():
    """真实部署配置（念白=答复=100，FIFO）下，念白在回复两段合成间隙入队 →
    队序 [A0, B, A1]。wrapping 期 H4 组原子须强制 A0→A1 连续，B 不得穿插。
    修复前（组原子 wrapping fail-open）= A0→B→A1 = 病症④。"""
    pb = _make_host(_REAL_MAPPING)
    pb._song_anchor = _wrapping()
    pb.reply_gate_track_popped(_rc("A"))  # A 念白已消费，pending[A]
    # 合成时序模拟：A-seg0 先入库 → B 到达 → A-seg1 后入库（等优先级 FIFO）
    pb.data_priority_insert("comment", _reply("A", gid="gA", seq=0, total=2))
    pb.data_priority_insert("read_comment", _rc("B"))
    pb.data_priority_insert("comment", _reply("A", gid="gA", seq=1, total=2))
    qlinks = [e.get("reply_link") for e in pb.voice_tmp_path_queue]
    assert qlinks == ["A", "B", "A"], \
        f"前提：等优先级 FIFO 应得 [A0,B,A1]，实际={qlinks}"
    order = _drain(pb)
    ls = _link_seq(order)
    assert ls[:2] == [("A", 0), ("A", 1)], \
        f"H4 应强制 A 组连续（A0→A1），B 不得穿插，实际={ls}"
    assert _links(order) == ["A", "A", "B"], \
        f"应 [A0,A1,B]，实际={_links(order)}"


def test_real_config_100_100_no_pending_fifo_order_preserved():
    """真实配置无 pending 时：FIFO 序不变（B 在 A 后则先 A 后 B），证明 H4/H6
    不误伤正常消费序。"""
    pb = _make_host(_REAL_MAPPING)
    pb._song_anchor = _wrapping()
    pb.reply_gate_track_popped(_rc("A"))
    pb.data_priority_insert("comment", _reply("A"))
    pb.data_priority_insert("read_comment", _rc("B"))
    assert [e.get("reply_link") for e in pb.voice_tmp_path_queue] == ["A", "B"]
    order = _drain(pb)
    assert _links(order) == ["A", "B"], f"应 FIFO [A,B]，实际={_links(order)}"


# -------------------------------------------------------- 回归：门不过度阻塞

def test_wrapping_no_pending_newer_read_comment_first():
    """无 pending 时 wrapping 自由消费语义不变：高权重新念白先于无主答复。
    （证明 H6 配对门只在 pending 存在时拦，不误伤正常优先级消费。）"""
    pb = _make_host()
    pb._song_anchor = _wrapping()
    # 注意：不登记任何 pending —— 答复 A 是无主的（其念白从未消费）
    pb.data_priority_insert("comment", _reply("A"))
    pb.data_priority_insert("read_comment", _rc("B"))
    qlinks = [e.get("reply_link") for e in pb.voice_tmp_path_queue]
    assert qlinks[0] == "B"
    order = _drain(pb)
    assert _links(order) == ["B", "A"], \
        f"无pending应按优先级B先A后，实际={_links(order)}"


def test_idle_after_wrapping_cleared_normal_priority_pop():
    """锚清除（wrapping 结束回 IDLE）后：组原子与配对门仍生效，消费序正确
    （证明 H4/H6 不依赖 wrapping 标志本身，IDLE 常态也不回归）。"""
    pb = _make_host()
    pb._song_anchor = None  # 回 IDLE
    pb.reply_gate_track_popped(_rc("A"))
    pb.data_priority_insert("comment", _reply("A", gid="gA", seq=0, total=2))
    pb.data_priority_insert("comment", _reply("A", gid="gA", seq=1, total=2))
    pb.data_priority_insert("read_comment", _rc("B"))
    order = _drain(pb)
    ls = _link_seq(order)
    assert ls[:2] == [("A", 0), ("A", 1)], f"IDLE态A组应连续，实际={ls}"
    assert _links(order)[-1] == "B", f"IDLE态B应在A组后，实际={_links(order)}"
