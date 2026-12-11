"""T5 语义切片+静音段数据文件守卫（2026-11-05 编排优化批次）。

覆盖裁决条款：
- d15：schema 往返（write→load）+旁挂命名（成品 → .silences.json）
- F-H：畸形拒绝（NaN/Infinity/负值/倒置/版本/非对象）+排序去重合并
- e12：损坏/半写/缺失 fail-soft（返回 None 不抛错）
- d1：语义切片两分支边界（有数据文件=人声段条目+gap_after_s；无=45s 回退；
  空 silences=整曲单段）
- d20/F-C：惰性解析时序（首播固定切片不等待/解析完成后第二播语义切片/
  in-flight 去重/超时放弃+观测桶/仅 covers 有 vocal 分轨才调度）
- 三态路由（F-D/e1）：RealFace 激活=语义优先；未激活=45s 现行为（vocal 静音窗
  对整曲混音无意义）；uc4b 双轨逐片=伴奏仅首片承载
"""
import json
import os
import threading

import pytest

from utils.audio import synthesis_manager as sm
from utils.audio import vocal_silences as vs
from utils.audio.synthesis_manager import SynthesisMixin


# ------------------------------------------------- d15/F-H/e12 纯契约

def test_d15_round_trip(tmp_path):
    sp = str(tmp_path / "cover.silences.json")
    silences = [{"start_s": 1.0, "end_s": 2.5}, {"start_s": 10.0, "end_s": 13.0}]
    assert vs.write_silences_file(sp, silences) is True
    doc = json.loads(open(sp, encoding="utf-8").read())
    # R4c ground truth 校准回滚：-40dB/3s（0.3 产生 31 个换气碎段误判）
    assert doc["version"] == 1 and doc["threshold_db"] == -40.0
    assert doc["min_silence_s"] == 3.0
    assert vs.load_silences(sp) == silences  # 往返一致（已排序）


def test_d15_param_mismatch_invalidates(tmp_path):
    """失效重算（2026-11-10）：文件参数与当前 DEFAULT 不一致（含字段缺失）→
    load_silences 返回 None（三种 None 统一走惰性解析链路重算）。"""
    sp = str(tmp_path / "old.silences.json")
    # 旧参数文件（-40/3.0）→ 参数不一致 → None（触发重算）
    vs.write_silences_file(sp, [{"start_s": 1.0, "end_s": 2.0}],
                           threshold_db=-20.0, min_silence_s=0.3)
    assert vs.load_silences(sp) is None
    # 字段缺失 = 不一致 → None（防把缺失当匹配）
    import json as _json
    doc = _json.loads(open(sp, encoding="utf-8").read())
    doc.pop("threshold_db")
    with open(sp, "w", encoding="utf-8") as f:
        _json.dump(doc, f)
    assert vs.load_silences(sp) is None


def test_d15_sidecar_naming():
    assert vs.silences_path_for("covers/a__p1.wav") == "covers/a__p1.silences.json"


@pytest.mark.parametrize("doc", [
    {"version": 2, "threshold_db": -40, "min_silence_s": 3, "silences": []},
    {"version": 1, "threshold_db": "x", "min_silence_s": 3, "silences": []},
    {"version": 1, "threshold_db": -40, "min_silence_s": 3,
     "silences": [{"start_s": 2.0, "end_s": 1.0}]},           # 倒置
    {"version": 1, "threshold_db": -40, "min_silence_s": 3,
     "silences": [{"start_s": -1.0, "end_s": 1.0}]},          # 负起点
    {"version": 1, "threshold_db": -40, "min_silence_s": 3,
     "silences": [{"start_s": float("nan"), "end_s": 1.0}]},  # NaN
    {"version": 1, "threshold_db": -40, "min_silence_s": 3,
     "silences": [{"start_s": 1.0, "end_s": float("inf")}]},  # Infinity
    {"version": 1, "threshold_db": -40, "min_silence_s": 3,
     "silences": "oops"},                                      # 非列表
    [1, 2, 3],                                                 # 非对象
])
def test_fh_malformed_rejected(doc):
    assert vs.parse_silences_document(doc) is None


def test_fh_normalize_sorts_and_merges():
    out = vs.parse_silences_document({
        "version": 1, "threshold_db": -40, "min_silence_s": 3,
        "silences": [{"start_s": 5.0, "end_s": 7.0},
                     {"start_s": 1.0, "end_s": 3.0},
                     {"start_s": 2.5, "end_s": 4.5}]})
    assert out == [{"start_s": 1.0, "end_s": 4.5}, {"start_s": 5.0, "end_s": 7.0}]


def test_e12_corrupt_or_missing_fail_soft(tmp_path):
    bad = tmp_path / "bad.silences.json"
    bad.write_text('{"version": 1, "threshold_db": -40, "min_silence_s": 3, '
                   '"silences": [{"start_s": NaN, "end_s": 2}]}', encoding="utf-8")
    assert vs.load_silences(str(bad)) is None  # NaN 字面量（json 默认接受）→ 拒绝
    half = tmp_path / "half.silences.json"
    half.write_text('{"version": 1, "thres', encoding="utf-8")  # 半写
    assert vs.load_silences(str(half)) is None
    assert vs.load_silences(str(tmp_path / "missing.silences.json")) is None


# ------------------------------------------------- compute_silences（内存音频）

def _loud_silent_loud():
    """1s 有声 + 1.2s 静音 + 1s 有声（无 ffmpeg——pydub 内存构造）。"""
    from pydub import AudioSegment
    from pydub.generators import Sine
    return (Sine(440).to_audio_segment(duration=1000)
            .append(AudioSegment.silent(duration=1200))
            .append(Sine(440).to_audio_segment(duration=1000)))


def test_compute_silences_detects_interlude(monkeypatch):
    from pydub import AudioSegment
    seg = _loud_silent_loud()
    monkeypatch.setattr(AudioSegment, "from_file",
                        classmethod(lambda cls, path, **k: seg))
    runs = vs.compute_silences("dummy.wav", min_silence_s=1.0)
    assert len(runs) == 1
    assert runs[0]["start_s"] == pytest.approx(1.0, abs=0.05)
    # 尾段有声=静音窗终点≈总长-1s（pydub append 帧量化可能缩 0.1~0.2s）
    assert runs[0]["end_s"] == pytest.approx(len(seg) / 1000.0 - 1.0, abs=0.2)


# ------------------------------------------------- 消费端 fixture

class _FakeConfig:
    def __init__(self, seg=45):
        self._single = {"audio_synthesis_type": "edge"}
        self._data = {("play_audio", "song_segment_seconds"): seg,
                      ("play_audio", "enable"): True,
                      ("filter", "emoji"): False}

    def get(self, *keys):
        if len(keys) == 1:
            return self._single.get(keys[0])
        return self._data.get(keys)


class _SynFixture(SynthesisMixin):
    def __init__(self, seg=45):
        self.config = _FakeConfig(seg)
        self.captured = []

    def data_priority_insert(self, type="等待合成消息", data_json=None):
        self.captured.append(data_json)
        return {"code": 200}


@pytest.fixture
def fake_pydub():
    """ffmpeg 缺失环境替身：from_file 返回注入段；export 落 dummy 文件。
    手动 patch/restore（monkeypatch 对 pydub 类属性 undo 走 mappingproxy 删除
    会 TypeError——from_file 定义在基类）。"""
    from pydub import AudioSegment
    holder = {"seg": AudioSegment.silent(duration=3000)}
    orig_from, orig_export = AudioSegment.from_file, AudioSegment.export
    AudioSegment.from_file = classmethod(lambda cls, path, **k: holder["seg"])
    AudioSegment.export = lambda self, path, **k: open(path, "wb").close()
    yield holder
    AudioSegment.from_file = orig_from
    AudioSegment.export = orig_export


# ------------------------------------------------- d1 语义切片两分支

def test_d1_semantic_slices_boundaries(tmp_path, fake_pydub):
    vocal = tmp_path / "a__p1_vocal.wav"
    vocal.write_bytes(b"fake")
    (tmp_path / "a__p1.wav").write_bytes(b"fake-mix")  # full 成品（sp 门）
    sp = tmp_path / "a__p1.silences.json"
    vs.write_silences_file(str(sp), [{"start_s": 1.0, "end_s": 2.0}])
    fx = _SynFixture(seg=45)
    segs, silences = fx._semantic_or_fixed_slices(str(vocal), {"full_path": str(tmp_path / "a__p1.wav")})
    assert silences == [{"start_s": 1.0, "end_s": 2.0}]
    assert len(segs) == 2  # 人声段 [0,1]+[2,3]（d1：人声段=条目）
    assert segs[0]["seq"] == 0 and segs[0]["total"] == 2
    assert segs[0]["gap_after_s"] == 1.0  # 间奏窗口元数据
    assert segs[1]["gap_after_s"] == 0.0


def test_d1_empty_silences_whole_track(tmp_path, fake_pydub):
    vocal = tmp_path / "b__p1_vocal.wav"
    vocal.write_bytes(b"fake")
    (tmp_path / "b__p1.wav").write_bytes(b"fake-mix")
    vs.write_silences_file(str(tmp_path / "b__p1.silences.json"), [])  # 合法「无间奏」
    fx = _SynFixture(seg=45)
    segs, _ = fx._semantic_or_fixed_slices(str(vocal), {"full_path": str(tmp_path / "b__p1.wav")})
    assert len(segs) == 1  # 整曲单段（人工边界不引入）


def test_d1_fallback_fixed_when_no_silences(tmp_path, fake_pydub, monkeypatch):
    # 3s 音频 + 1s 固定切片 → 3 片（45s 回退分支可观测化）
    vocal = tmp_path / "c__p1_vocal.wav"
    vocal.write_bytes(b"fake")
    (tmp_path / "c__p1.wav").write_bytes(b"fake-mix")
    fx = _SynFixture(seg=1)  # song_segment_seconds=1（回退切片可观测）
    segs, silences = fx._semantic_or_fixed_slices(
        str(vocal), {"full_path": str(tmp_path / "c__p1.wav")})
    assert silences is None
    assert len(segs) == 3  # 45s（此处 1s）固定切片回退（d1）
    assert all("gap_after_s" not in s for s in segs)  # 固定切片无间奏语义


# ------------------------------------------------- F-C 惰性解析时序

@pytest.fixture
def lazy_env(tmp_path, monkeypatch):
    """covers 形态：成品 + vocal 分轨（假件）+ compute/write 同步桩。"""
    full = tmp_path / "d__p1.wav"
    full.write_bytes(b"fake-mix")
    vocal = tmp_path / "d__p1_vocal.wav"
    vocal.write_bytes(b"fake-vocal")
    calls = {"compute": 0}
    monkeypatch.setattr(sm, "_vs_compute",
                        lambda p, **kw: (calls.__setitem__("compute", calls["compute"] + 1),
                                         [{"start_s": 1.0, "end_s": 2.0}])[1])
    return {"full": str(full), "vocal": str(vocal), "calls": calls}


def test_fc_first_play_falls_back_and_schedules(tmp_path, lazy_env, monkeypatch, fake_pydub):
    fx = _SynFixture(seg=1)
    # 同步 Thread 桩：start() 即跑 target（确定性）
    created = []

    class _SyncThread:
        def __init__(self, target=None, name=None, daemon=None):
            self._target = target
            created.append(self)

        def start(self):
            self._target()

    monkeypatch.setattr(sm.threading, "Thread", _SyncThread)
    segs, silences = fx._semantic_or_fixed_slices(
        lazy_env["vocal"], {"full_path": lazy_env["full"]})
    assert silences is None and len(segs) == 3  # 首播：固定切片（不等待解析）
    assert lazy_env["calls"]["compute"] == 1    # 后台解析已执行（同步桩）
    assert vs.load_silences(vs.silences_path_for(lazy_env["full"])) is not None
    # 第二播：语义切片生效（d20/F-C）
    segs2, silences2 = fx._semantic_or_fixed_slices(
        lazy_env["vocal"], {"full_path": lazy_env["full"]})
    assert silences2 == [{"start_s": 1.0, "end_s": 2.0}]
    assert len(segs2) == 2 and segs2[0]["gap_after_s"] == 1.0


def test_fc_inflight_dedup_and_timeout(tmp_path, lazy_env, monkeypatch, fake_pydub):
    fx = _SynFixture(seg=1)
    created = []

    class _SyncThread:
        def __init__(self, target=None, name=None, daemon=None):
            self._target = target
            created.append(self)

        def start(self):
            pass  # 不执行（模拟长时间在飞）

    monkeypatch.setattr(sm.threading, "Thread", _SyncThread)
    sp = vs.silences_path_for(lazy_env["full"])
    fx._schedule_lazy_silence_parse(lazy_env["full"], lazy_env["vocal"])
    n1 = len(created)
    fx._schedule_lazy_silence_parse(lazy_env["full"], lazy_env["vocal"])
    assert len(created) == n1  # in-flight 去重（不重复调度）
    # 超时：在飞标记老化 → 放弃+重调度
    with sm.SynthesisMixin._silence_parse_lock:
        sm.SynthesisMixin._silence_parse_inflight[sp] -= sm.SynthesisMixin._SILENCE_PARSE_TIMEOUT_S + 1
    monkeypatch.setattr(sm.threading.Thread, "start",
                        lambda self: self._target())
    fx._schedule_lazy_silence_parse(lazy_env["full"], lazy_env["vocal"])
    assert vs.load_silences(sp) is not None  # 重调度已执行


def test_fc_skip_without_vocal_stem(tmp_path, lazy_env, monkeypatch, fake_pydub):
    created = []

    class _SyncThread:
        def __init__(self, target=None, name=None, daemon=None):
            created.append(self)

        def start(self):
            pass

    monkeypatch.setattr(sm.threading, "Thread", _SyncThread)
    os.remove(lazy_env["vocal"])  # 无分轨（用户上传原曲形态）
    fx = _SynFixture(seg=1)
    fx._schedule_lazy_silence_parse(lazy_env["full"], lazy_env["vocal"])
    assert created == []  # 不调度（45s 永久回退，d20）


# ------------------------------------------------- 三态路由 + uc4b 双轨

def _song_message(full, backing=""):
    return {"type": "song", "content": full, "full_path": full,
            "backing_path": backing, "backing_volume": 0.8}


def test_route_realface_active_semantic(tmp_path, fake_pydub, monkeypatch):
    vocal = tmp_path / "e__p1_vocal.wav"
    vocal.write_bytes(b"fake")
    (tmp_path / "e__p1.wav").write_bytes(b"fake-mix")
    vs.write_silences_file(str(tmp_path / "e__p1.silences.json"),
                           [{"start_s": 1.0, "end_s": 2.0}])
    fx = _SynFixture(seg=45)
    monkeypatch.setattr(sm, "is_realface_active", lambda cfg: True)
    fx.audio_synthesis(_song_message(str(tmp_path / "e__p1.wav")))
    assert len(fx.captured) == 2
    assert fx.captured[0]["song_segment"]["seq"] == 0
    assert fx.captured[0]["gap_after_s"] == 1.0  # 语义切片（无 backing 键=纯人声路径）


def test_route_realface_inactive_fixed(tmp_path, fake_pydub, monkeypatch):
    full = tmp_path / "f__p1.wav"
    full.write_bytes(b"fake")
    vs.write_silences_file(str(tmp_path / "f__p1.silences.json"),
                           [{"start_s": 1.0, "end_s": 2.0}])  # 有数据文件也不用于 builtin
    fx = _SynFixture(seg=1)
    monkeypatch.setattr(sm, "is_realface_active", lambda cfg: False)
    fx.audio_synthesis(_song_message(str(full)))
    assert len(fx.captured) == 3  # 45s（此处 1s）固定切片（F-D：builtin 不走语义切片）
    assert all("gap_after_s" not in c for c in fx.captured)


def test_uc4b_dual_track_backing_on_first_slice_only(tmp_path, fake_pydub, monkeypatch):
    vocal = tmp_path / "g__p1_vocal.wav"
    vocal.write_bytes(b"fake")
    (tmp_path / "g__p1.wav").write_bytes(b"fake-mix")
    vs.write_silences_file(str(tmp_path / "g__p1.silences.json"),
                           [{"start_s": 1.0, "end_s": 2.0}])
    fx = _SynFixture(seg=45)
    monkeypatch.setattr(sm, "is_realface_active", lambda cfg: True)
    backing = tmp_path / "g__p1_inst.wav"
    backing.write_bytes(b"fake-inst")
    fx.audio_synthesis(_song_message(str(tmp_path / "g__p1.wav"), backing=str(backing)))
    assert len(fx.captured) == 2
    assert fx.captured[0].get("backing_path") == str(backing)  # 伴奏仅首片承载（uc4b）
    assert "backing_path" not in fx.captured[1]
    assert fx.captured[0]["gap_after_s"] == 1.0


def test_manual_flag_skips_recompute(tmp_path):
    """manual 豁免（R4c）：文件加 "manual": true =用户人工精修——参数不一致
    也直接采用（跳过失效重算，人工值全责不被覆盖——用户校准路径）。"""
    import json as _json
    sp = str(tmp_path / "m.silences.json")
    vs.write_silences_file(sp, [{"start_s": 0.0, "end_s": 31.0},
                                {"start_s": 105.0, "end_s": 131.1}],
                           threshold_db=-40.0, min_silence_s=3.0)
    doc = _json.loads(open(sp, encoding="utf-8").read())
    doc["manual"] = True
    doc["threshold_db"] = -55.0  # 用户自定义参数也全责保留
    with open(sp, "w", encoding="utf-8") as f:
        _json.dump(doc, f)
    loaded = vs.load_silences(sp)
    assert loaded == [{"start_s": 0.0, "end_s": 31.0},
                      {"start_s": 105.0, "end_s": 131.1}]  # 被采用未失效


def test_ground_truth_params_output(tmp_path, monkeypatch):
    """ground truth 校准（R4c）：-40/3.0 下（monkeypatch 真实扫描不可用——
    验证 DEFAULT 常量回滚+load 参数校验对齐）。"""
    assert vs.DEFAULT_THRESHOLD_DB == -40.0
    assert vs.DEFAULT_MIN_SILENCE_S == 3.0
    # -20/0.3 旧参数文件在回滚后失效（触发重算）
    sp = str(tmp_path / "old.silences.json")
    vs.write_silences_file(sp, [{"start_s": 1.0, "end_s": 2.0}],
                           threshold_db=-20.0, min_silence_s=0.3)
    assert vs.load_silences(sp) is None


def test_adaptive_threshold_peak_baseline():
    """自适应阈值（R4d）：人声峰基准偏移 P85−35——三态分布（人声/换气/静音）
    换气不误判、真静音检出；单峰回退 None；样本不足回退 None。"""
    from utils.audio.vocal_silences import _adaptive_threshold
    import random
    random.seed(42)
    # 三态分布（牧马城市实况）：人声 -15~-18（60%）、换气 -25~-45（20%）、
    # 真静音 -76~-120（20%）
    dbs = ([random.uniform(-18, -15) for _ in range(600)]
           + [random.uniform(-45, -25) for _ in range(200)]
           + [random.uniform(-120, -76) for _ in range(200)])
    th = _adaptive_threshold(dbs)
    assert th is not None and -60 <= th <= -45  # 峰-35 落在人声/换气之间
    assert th < -40  # 换气（-25~-45）整体高于阈值 → 不误判
    # 单峰（全人声）→ None 回退
    assert _adaptive_threshold([random.uniform(-18, -15) for _ in range(300)]) is None
    # 样本不足 → None
    assert _adaptive_threshold([-16.0] * 10) is None


def test_compute_silences_adaptive_none_path(tmp_path, monkeypatch):
    """threshold_db=None 自适应路径：compute_silences 全链（假件 RMS 分布
    难造——验证参数贯通+config 键读侧不回归）。"""
    from utils.audio import vocal_silences as vs
    # config 读侧：缺省不落盘 → None → 自适应；显式配置 → 固定
    from utils.audio.synthesis_manager import SynthesisMixin

    class _Syn(SynthesisMixin):
        def __init__(self, data):
            self.config = type("C", (), {"get": staticmethod(
                lambda *k: data.get(k) if len(k) == 2 else None)})()

    fx_none = _Syn({})
    assert fx_none._silence_detect_params() == (-40.0, 3.0)  # DEFAULT 回滚值
    fx_cfg = _Syn({("choose_song", "silence_threshold_db"): -55,
                   ("choose_song", "silence_min_silence_s"): 2.0})
    assert fx_cfg._silence_detect_params() == (-55.0, 2.0)
    # compute_silences None 路径签名贯通（假件音频=极短 → 自适应样本不足回退）
    from pydub import AudioSegment
    fake = tmp_path / "tiny.wav"
    AudioSegment.silent(duration=800).export(fake, format="wav")
    out = vs.compute_silences(str(fake), threshold_db=None, min_silence_s=3.0)
    assert out == []  # 极短音频无静音段


def test_merge_small_gaps_harmony_residue():
    """小间隔合并（R4e 用户指令）：和声/混音残留（<3s 的人声碎片）把间奏
    切碎 → 相邻静音段间隔 <3s 合并（例：[150.0-164.6]+[166.7-215.4] 间隔
    2.1s → [150.0-215.4]）；≥3s 间隔保留（真歌词段）；链式合并。"""
    from utils.audio.vocal_silences import _merge_small_gaps
    # 用户实测示例：2.1s 和声残留切碎间奏
    runs = [{"start_s": 150.0, "end_s": 164.6},
            {"start_s": 166.7, "end_s": 215.4}]
    out = _merge_small_gaps(runs, 3.0)
    assert out == [{"start_s": 150.0, "end_s": 215.4}]
    # ≥3s 间隔=真歌词段 → 保留
    runs2 = [{"start_s": 10.0, "end_s": 20.0},
             {"start_s": 24.0, "end_s": 40.0}]  # 间隔 4s
    assert _merge_small_gaps(runs2, 3.0) == runs2
    # 链式合并（连续小间隔）
    runs3 = [{"start_s": 0.0, "end_s": 10.0},
             {"start_s": 11.5, "end_s": 20.0},
             {"start_s": 21.0, "end_s": 30.0}]  # 1.5s+1.0s 间隔
    out3 = _merge_small_gaps(runs3, 3.0)
    assert out3 == [{"start_s": 0.0, "end_s": 30.0}]
    # 空列表/零阈值安全
    assert _merge_small_gaps([], 3.0) == []
    assert _merge_small_gaps(runs, 0.0) == runs
