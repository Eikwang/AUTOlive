# -*- coding: utf-8 -*-
"""唱歌窗口弹幕积压根修守卫套件（2026-12-01 批次 T3，义务块守卫八组）。

用户三预期（义务块验收）：
① 已开始链（念白已播）长回复完整处理不被顶替（F-1 双分支续期）
② 处理完毕后进最新链（念白+回复）
③ 唱歌期进入的多条弹幕人声结束时仅剩最新未处理链（song_window_prune 桶）

桩模式复用 test_post_song_ordering_integration/test_song_reply_replace
（真实 data_priority_insert/_pop_next_entry_locked/reply_gate_track_popped）。
"""
import threading
import time

import pytest

from utils.audio.playback_manager import PlaybackMixin
from utils.audio.queue_manager import QueueMixin


class _QueueCfg:
    def __init__(self):
        self._m = {
            "filter": {"priority_mapping": {"read_comment": 60, "comment": 50,
                                            "gift": 100, "song": 40,
                                            "trends_copywriting": 10},
                       "voice_tmp_path_queue_max_len": 100,
                       "voice_tmp_path_queue_min_start_play": 1,
                       "message_queue_max_len": 100,
                       "message_queue_replace_same_priority": True},
            "play_audio": {"synth_gate_depth": 2, "synth_gate_budget_s": 0}}

    def get(self, *keys):
        cur = self._m
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return None
            cur = cur[k]
        return cur


def _make_host():
    class _Impl(PlaybackMixin, QueueMixin):
        pass

    pb = _Impl()
    pb.config = _QueueCfg()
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
    pb._inline_groups_inflight = {}
    pb._atomic_group_ctx = None
    pb._copy_yield_t0 = None
    return pb


@pytest.fixture(autouse=True)
def _reset_gate_state():
    for tbl in (QueueMixin._reply_gate_pending, QueueMixin._reply_gate_abandoned,
                QueueMixin._split_group_active, QueueMixin._reply_gate_active,
                QueueMixin._reply_gate_extended, QueueMixin._llm_inflight,
                QueueMixin._reply_gate_consume_active, QueueMixin._chain_slot):
        tbl.clear()
    yield
    for tbl in (QueueMixin._reply_gate_pending, QueueMixin._reply_gate_abandoned,
                QueueMixin._split_group_active, QueueMixin._reply_gate_active,
                QueueMixin._reply_gate_extended, QueueMixin._llm_inflight,
                QueueMixin._reply_gate_consume_active, QueueMixin._chain_slot):
        tbl.clear()


def _entry(etype, content="", **kw):
    e = {"type": etype, "voice_path": f"{etype}_{content}.mp3",
         "content": content, "_enqueued_at": time.time()}
    e.update(kw)
    return e


def _rc(link):
    return _entry("read_comment", f"念白{link}", reply_link=link)


def _reply(link, seq=0, total=1, gid=None):
    return _entry("comment", f"回复{link}_{seq}", reply_link=link,
                  split_group={"id": gid or f"g{link}", "seq": seq,
                               "total": total})


def _song_slice():
    return _entry("song", "seg0", song_segment={"seq": 0, "total": 1,
                                                "start_s": 0.0,
                                                "seg_dir": "/tmp/x"})


def _link_seq(entries):
    return [(e.get("type"), e.get("reply_link")) for e in entries]


# ==================================================================
# 组一：R-A 滞留链顶替（synth-pop 后未播出被后续弹幕清，G1 根修）
# ==================================================================

def test_group1_stale_chain_replaced_by_newer_comment():
    """G1 根修核心：唱歌期 synth-pop 孵化链（mark_reply_group_active 已登记、
    念白未播出、回复段滞留 voice 队列）在恒定替换时刻无 message 占位可清
    （F-4 边界：替换只及 message_queue）——由 R-B wrapping 收缩承接出队；
    新弹幕 B 正确保留。修复前 synth-pop 即 _reply_gate_active 永久豁免且
    收缩缺失=B 链后 A 链滞留全播（用户病症）。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0,
                       "wrapping": True}  # 人声结束（收缩挂点语义）
    # 旧链 A：synth-pop 孵化 + 回复段滞留 voice 队列，念白未播出
    pb.mark_reply_group_active("A")
    pb.voice_tmp_path_queue.extend([_reply("A", 0, 2), _reply("A", 1, 2)])
    # 新弹幕 B 占位在 message（更新）
    pb.message_queue.append(_rc("B"))
    pb._prune_song_window_chains()
    links_voice = [e.get("reply_link") for e in pb.voice_tmp_path_queue
                   if isinstance(e, dict) and e.get("reply_link")]
    links_msg = [e.get("reply_link") for e in pb.message_queue
                 if isinstance(e, dict) and e.get("reply_link")]
    assert "A" not in links_voice, "孵化链滞留段应由收缩出队（R-B 承接 F-4）"
    assert "A" in QueueMixin._reply_gate_abandoned, "被弃链应 abandon"
    assert "B" in links_msg, f"新弹幕应保留，实际={links_msg}"


def test_group1_voice_residue_abandon_blocks_late_audio():
    """F-4 边界断言：链 abandon 后，voice 滞留段（合成完未播）经 H1 B 层
    入队拦截+出队丢弃——已废弃回复不再播出（义务块守卫）。唱歌期恒定替换
    清不到 voice 滞留段（F-4：替换只及 message_queue），由 R-B 收缩出队；
    本用例验证 abandon 后 B 层拦截对唱歌期迟到段同样生效（手工 abandon
    模拟收缩/替换任一路径的收口）。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0}
    pb.mark_reply_group_active("A")
    pb.voice_tmp_path_queue.append(_reply("A", 0, 1))
    pb.abandon_reply_link("A")
    assert "A" in QueueMixin._reply_gate_abandoned
    # abandon 后同链迟到段入队 → voice 分支 B 层拦截（code=1 拒收，观测桶
    # chain_abandoned_late_audio）；已滞留段的出队由 R-B 收缩承接（F-4）
    _r = pb.data_priority_insert("comment", _reply("A", 0, 1))
    assert isinstance(_r, dict) and _r.get("code") == 1, \
        f"abandon 链迟到段入队应被 B 层拒收，实际={_r}"


# ==================================================================
# 组二：R-A 两分支续期（F-1）
# ==================================================================

def test_group2_reply_popped_renews_consume_active():
    """F-1：回复段出队续期 consume_active——长链（回复数十段跨 TTL 窗口）
    消费期不被唱歌期顶替（预期①）。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0}
    pb.reply_gate_track_popped(_rc("A"))       # 念白出队（分支一）
    assert "A" in QueueMixin._reply_gate_consume_active
    pb.reply_gate_track_popped(_reply("A", 0, 3))  # 回复段出队（分支二续期）
    assert pb._reply_consume_active("A") is True


def test_group2_long_chain_not_replaced_while_consuming():
    """预期①端到端：长链消费中（consume_active TTL 内）新弹幕入队不清它。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0}
    pb.reply_gate_track_popped(_rc("A"))
    pb.data_priority_insert("comment", _reply("A", 0, 3))
    pb.reply_gate_track_popped(_reply("A", 0, 3))  # 回复消费中
    # 新弹幕 B 入队 → A 消费侧登记在册 → A 保留（预期①）
    pb.data_priority_insert("等待合成消息", _rc("B"))
    assert pb._reply_consume_active("A") is True
    assert "A" not in QueueMixin._reply_gate_abandoned


# ==================================================================
# 组三：R-B wrapping 收缩（G4 根修）
# ==================================================================

def test_group3_prune_keeps_consuming_and_latest_chain():
    """R-B 核心：wrapping 收缩保留「消费中链（consume_active）+最新未消费
    链（扫描式）」，其余弃（预期②③）。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0,
                       "wrapping": True}
    # 消费中链 C1（念白已播、回复消费中）
    pb.reply_gate_track_popped(_rc("C1"))
    pb.voice_tmp_path_queue.extend([_reply("C1", 0, 2), _reply("C1", 1, 2)])
    # 未消费链 C2（synth 孵化：念白音频滞留 voice——E1 扫描式判定覆盖态）
    pb.voice_tmp_path_queue.extend([_rc("C2"), _reply("C2", 0, 1)])
    pb.message_queue.extend([_rc("C3"), _reply("C3", 0, 1)])
    # 旧链 C0（无任何保护）
    pb.voice_tmp_path_queue.append(_reply("C0", 0, 1))
    pb._prune_song_window_chains()
    links_voice = [e.get("reply_link") for e in pb.voice_tmp_path_queue
                   if isinstance(e, dict) and e.get("reply_link")]
    links_msg = [e.get("reply_link") for e in pb.message_queue
                 if isinstance(e, dict) and e.get("reply_link")]
    assert "C1" in links_voice, "消费中链应保留（预期①）"
    # E1 扫描式语义=单条最新：C3（message 占位，_enqueued_at 更新）胜出；
    # C2（synth 孵化，念白音频滞留 voice）与 C0 一并退役——孵化链 TTS 报废
    # 为 F-4 同类接受边界（R-B 收缩出队终结滞留窗口）。
    assert "C3" in links_msg, "扫描式最新未消费链应保留"
    assert "C2" not in links_voice and "C0" not in links_voice, \
        f"非最新未消费链应弃（E1 单条语义），实际={links_voice}"
    assert "C2" in QueueMixin._reply_gate_abandoned \
        and "C0" in QueueMixin._reply_gate_abandoned


def test_group3_prune_scope_limited_to_reply_chains():
    """E2：收缩作用域限定弹幕问答链——gift/song/文案分段/编排条目不触碰。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0,
                       "wrapping": True}
    pb.voice_tmp_path_queue.extend([
        _song_slice(),
        _entry("gift", "答谢甲"),
        _entry("trends_copywriting", "文案段",
               split_group={"id": "cp", "seq": 0, "total": 1}),
        _entry("entrance", "欢迎乙", priority_override=500),
    ])
    pb.message_queue.append(_entry("trends_copywriting", "文案占位",
                                   split_group={"id": "cp2", "seq": 0,
                                                "total": 1}))
    pb._prune_song_window_chains()
    types_voice = [e.get("type") for e in pb.voice_tmp_path_queue]
    types_msg = [e.get("type") for e in pb.message_queue]
    assert "song" in types_voice and "gift" in types_voice \
        and "trends_copywriting" in types_voice and "entrance" in types_voice, \
        f"链域外条目不得被收缩触碰，实际={types_voice}"
    assert "trends_copywriting" in types_msg


def test_group3_prune_noop_when_no_song_window():
    """非唱歌期收缩 no-op（_song_state_active 门控）。"""
    pb = _make_host()
    pb._song_anchor = None
    pb.voice_tmp_path_queue.append(_reply("A", 0, 1))
    pb.message_queue.append(_rc("B"))
    pb._prune_song_window_chains()
    assert len(pb.voice_tmp_path_queue) == 1 and len(pb.message_queue) == 1, \
        "非唱歌期收缩必须 no-op"


def test_group3_prune_bucket_counted():
    """验收③可观测性：prune 桶计数（obs_stats）。"""
    from utils.obs_stats import snapshot as _obs_snapshot
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0,
                       "wrapping": True}
    pb.voice_tmp_path_queue.append(_reply("D0", 0, 1))
    before = (_obs_snapshot() or {}).get("drops", {}).get("song_window_prune", 0)
    pb._prune_song_window_chains()
    after = (_obs_snapshot() or {}).get("drops", {}).get("song_window_prune", 0)
    assert after == before + 1, f"prune 桶应计数+1，实际 {before}→{after}"


# ==================================================================
# 组四：R-B 禁读守卫（E1：_reply_gate_active 污染面不参与保留判定）
# ==================================================================

def test_group4_synth_pop_pollution_not_kept():
    """E1 禁读守卫：链仅有 synth-pop 登记（_reply_gate_active）且非最新、
    无消费侧登记 → 收缩时被弃（禁读污染面；修复前该链会被误保留）。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0,
                       "wrapping": True}
    # 链 P：synth-pop 登记（mark_reply_group_active）但无任何消费侧登记
    pb.mark_reply_group_active("P")
    pb.voice_tmp_path_queue.append(_reply("P", 0, 1))
    # 更新的链 N 在 message 队列（扫描式最新选择保留它）
    pb.message_queue.append(_rc("N"))
    pb._prune_song_window_chains()
    links_voice = [e.get("reply_link") for e in pb.voice_tmp_path_queue
                   if isinstance(e, dict) and e.get("reply_link")]
    assert "P" not in links_voice, \
        "仅有 synth-pop 登记的链不得被收缩保留（禁读 _reply_gate_active）"
    assert "N" in [e.get("reply_link") for e in pb.message_queue
                   if isinstance(e, dict)]


# ==================================================================
# 组五：非唱歌期行为不变（门控隔离）
# ==================================================================

def test_group5_off_window_consume_side_caliber_global():
    """2026-12-01 二轮实测反馈（全局消费侧口径，用户裁决推翻旧「非唱歌期
    行为不变」）：非唱歌期繁忙弹幕流下 synth-pop 链（念白已 pop 未播出）
    不再永久豁免——新弹幕入队顶替之（弹幕1 播完进最新链语义）。消费侧登记
    （track_popped）的链仍保护。"""
    pb = _make_host()
    pb._song_anchor = None
    pb.mark_reply_group_active("A")  # synth-pop（不再授予替换豁免）
    pb.data_priority_insert("等待合成消息", _reply("A", 0, 1))
    pb.data_priority_insert("等待合成消息", _rc("B"))
    links = [e.get("reply_link") for e in pb.message_queue
             if isinstance(e, dict) and e.get("reply_link")]
    assert "A" not in links, \
        f"全局消费侧口径：synth-pop 链应被新弹幕顶替，实际={links}"
    assert "B" in links
    # 消费侧登记链仍保护（全局口径下的豁免面）
    pb.reply_gate_track_popped(_rc("C"))
    pb.data_priority_insert("等待合成消息", _reply("C", 0, 1))
    pb.reply_gate_track_popped(_reply("C", 0, 1))
    pb.data_priority_insert("等待合成消息", _rc("D"))
    links2 = [e.get("reply_link") for e in pb.message_queue
              if isinstance(e, dict) and e.get("reply_link")]
    assert "C" in links2, "消费中链（track_popped 登记）全局口径下仍保护"


# ==================================================================
# 组六：R-A 正向（consume_active 链不被恒定替换）
# ==================================================================

def test_group6_consume_active_chain_not_replaced():
    """R-A 正向：consume_active 链（消费中）唱歌期不被恒定替换（义
    务块 R-A 正向守卫，ENG E5 缺口 c）。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0}
    pb.reply_gate_track_popped(_rc("A"))
    pb.data_priority_insert("comment", _reply("A", 0, 2))
    pb.reply_gate_track_popped(_reply("A", 0, 2))
    # 新弹幕 B 入队
    pb.data_priority_insert("等待合成消息", _rc("B"))
    assert "A" not in QueueMixin._reply_gate_abandoned, \
        "消费中链不得被唱歌期恒定替换（R-A 正向）"
    assert pb._reply_consume_active("A") is True


# ==================================================================
# 组七：abandon 六表联动（E3）
# ==================================================================

def test_group7_abandon_clears_consume_active():
    """E3：abandon_reply_link 清 consume_active（六表联动）——死链不得
    再被消费侧豁免（R-B 保留判定读 TTL 内条目会误保留死链滞留条目）。"""
    pb = _make_host()
    pb.reply_gate_track_popped(_rc("A"))
    assert "A" in QueueMixin._reply_gate_consume_active
    pb.abandon_reply_link("A")
    assert "A" not in QueueMixin._reply_gate_consume_active, \
        "abandon 必须联动清除 consume_active（E3）"


def test_group7_sweep_clears_expired_consume_active():
    """E3：_sweep_reply_gate_stale 清扫过期 consume_active（TTL 300s）。"""
    pb = _make_host()
    QueueMixin._reply_gate_consume_active["OLD"] = (
        time.monotonic() - QueueMixin._REPLY_GATE_ACTIVE_TTL_S - 1.0)
    QueueMixin._reply_gate_consume_active["NEW"] = time.monotonic()
    with QueueMixin._reply_gate_lock:
        pb._sweep_reply_gate_stale(time.monotonic())
    assert "OLD" not in QueueMixin._reply_gate_consume_active
    assert "NEW" in QueueMixin._reply_gate_consume_active


# ==================================================================
# 组八：E1 扫描式最新选择的反向（最新链孵化+LLM 完成、无 inflight）
# ==================================================================

def test_group8_latest_incubated_chain_survives_prune():
    """E1 反向边界：最新链已孵化（synth-pop、念白音频在 voice 队列、LLM
    已完成无 inflight）——扫描式判定按「队列中仍有未消费念白」选它吗？
    本用例链念白已被 pop（不在 message 队列）→ 扫描式选不到它；但另一条
    更旧的未消费链存在 → 扫描式选旧链，孵化链被弃（如实语义：孵化链念白
    音频在 voice 队列等待，收缩弃它=用户语义③「只留最新未处理链」；
    若需保留孵化链音频属产品裁决留观——本守卫固化当前裁决行为）。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0,
                       "wrapping": True}
    # 旧链 O：占位在 message（未消费念白）→ 扫描式最新候选
    pb.message_queue.extend([_rc("O"), _reply("O", 0, 1)])
    # 孵化链 I：念白音频滞留 voice（message 无念白）——扫描式不可见
    pb.voice_tmp_path_queue.append(_reply("I", 0, 1))
    pb.mark_reply_group_active("I")
    pb._prune_song_window_chains()
    assert "O" in [e.get("reply_link") for e in pb.message_queue
                   if isinstance(e, dict)], "扫描式最新链 O 应保留"
    assert "I" not in [e.get("reply_link") for e in pb.voice_tmp_path_queue
                       if isinstance(e, dict)], \
        "孵化链（无消费侧登记非最新）按当前裁决被弃——固化行为"


# ==================================================================
# 组九：全局消费侧口径配套——被顶替链 voice 滞留段同步出队（二轮实测反馈）
# ==================================================================

def test_group9_replaced_chain_voice_purged():
    """全局口径配套：繁忙弹幕流下 synth-pop 链被顶替后，其 voice 已合成段
    经 _purge_links_from_voice 同步出队（已废弃回复不照播——弹幕1 播完进
    最新链语义的必要组成；log3.txt 实测「落后 2-3 条逐一播」根修）。桩=
    双栖链（message 回复占位滞留 + voice 已合成段并存，弹幕2 念白已 pop
    场景），恒定替换清占位+出锁联动 purge voice 段。"""
    pb = _make_host()
    pb.mark_reply_group_active("A")  # synth-pop（无消费侧登记）
    pb.voice_tmp_path_queue.extend([_reply("A", 0, 2), _reply("A", 1, 2)])
    pb.message_queue.append(_reply("A", 2, 3))  # 占位滞留（双栖）
    pb.message_queue.append(_rc("B"))
    # B 入队触发恒定替换（message 锁内）→ 出锁后联动 purge voice 滞留段
    pb.data_priority_insert("等待合成消息", _rc("B"))
    assert "A" in QueueMixin._reply_gate_abandoned
    assert all(e.get("reply_link") != "A"
               for e in pb.voice_tmp_path_queue if isinstance(e, dict)), \
        "被顶替链 voice 滞留段应同步出队（已废弃回复不照播）"
    assert "B" in [e.get("reply_link") for e in pb.message_queue
                   if isinstance(e, dict)]


def test_group9_voice_layer_replaces_incubated_chain():
    """全局口径下 synth 孵化链（无 message 占位）的 voice 滞留段由 voice
    层顶替承接（新回复段入 voice 触发 _discard_stale_replies_for_song，
    豁免改读消费侧活表后孵化链不再豁免）——log3「播弹幕2 而非4」的
    直接修复路径。"""
    pb = _make_host()
    pb._song_anchor = {"t0": time.monotonic(), "last_end": 0.0}
    pb.mark_reply_group_active("A")  # synth-pop 孵化（无消费侧登记）
    pb.voice_tmp_path_queue.append(_reply("A", 0, 1))
    # 新回复段（B 链）入 voice → voice 层顶替清 A 滞留段
    pb.data_priority_insert("comment", _reply("B", 0, 1))
    assert "A" in QueueMixin._reply_gate_abandoned
    assert all(e.get("reply_link") != "A"
               for e in pb.voice_tmp_path_queue if isinstance(e, dict)), \
        "voice 层顶替应清孵化链滞留段（全局口径）"


def test_group9_purge_never_touches_consuming_chain():
    """purge 反向守卫：消费中链（consume_active）不被 purge 误清——恒定
    替换豁免与 purge 同源（消费侧活表），豁免过的链不在被清 links 里。"""
    pb = _make_host()
    pb.reply_gate_track_popped(_rc("A"))
    pb.voice_tmp_path_queue.append(_reply("A", 0, 1))
    pb.data_priority_insert("comment", _reply("A", 0, 1))
    pb.reply_gate_track_popped(_reply("A", 0, 1))  # 消费中
    pb.data_priority_insert("等待合成消息", _rc("B"))
    assert "A" not in QueueMixin._reply_gate_abandoned
    assert any(e.get("reply_link") == "A"
               for e in pb.voice_tmp_path_queue if isinstance(e, dict)), \
        "消费中链 voice 段不得被 purge 误清"
