# -*- coding: utf-8 -*-
"""fastrag 重排序末位 logits 根修（M1）与请求后显存回收（M2）守卫测试。

2026-12-19 遥测：fastrag 显存 2 小时 4.8→8.4GB 阶梯增长——主因是 _rerank 物化
[batch, seq_len, vocab]（~151k 词表 × ≤1024 × batch）全量 logits，缓存分配器随
形状阶梯抬升；次因是请求后无 empty_cache。修复：主干前向 + 各序列真实末位
gather + lm_head 仅算末位（结构不识别回退旧路径）；server.py 请求后回收。
"""
import os
import sys
from types import SimpleNamespace

import pytest

torch = pytest.importorskip("torch")

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "realface", "fastrag", "fastrag-python"))

fastrag_native = pytest.importorskip("fastrag_native")

_NATIVE = os.path.join(_ROOT, "realface", "fastrag", "fastrag-python", "fastrag_native.py")
_SERVER = os.path.join(_ROOT, "realface", "fastrag", "fastrag-python", "server.py")


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _stub_self(model, tokenizer, qwen3=True, pos_id=1, neg_id=0):
    return SimpleNamespace(
        reranker_model=model, reranker_tokenizer=tokenizer,
        _reranker_qwen3=qwen3, _reranker_pos_id=pos_id, _reranker_neg_id=neg_id)


class _Tok:
    """最小 tokenizer 桩：按 content 长度右填充，max_len 补齐。"""

    def __init__(self, lengths):
        self._lengths = lengths

    def __call__(self, prompts, return_tensors="pt", padding=True, truncation=True, max_length=1024):
        lengths = [self._lengths[i % len(self._lengths)] for i in range(len(prompts))]
        L = min(max(lengths), max_length)
        ids = torch.zeros(len(prompts), L, dtype=torch.long)
        mask = torch.zeros(len(prompts), L, dtype=torch.long)
        for i, n in enumerate(lengths):
            n = min(n, L)
            ids[i, :n] = torch.arange(1, n + 1)
            mask[i, :n] = 1
        return {"input_ids": ids, "attention_mask": mask}


class _BackboneOut:
    def __init__(self, hidden):
        self.last_hidden_state = hidden


class _SpyLinear(torch.nn.Linear):
    """记录每次 forward 收到的张量形状（断言 lm_head 只收末位隐状态）。"""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.shapes = []

    def forward(self, x):
        self.shapes.append(tuple(x.shape))
        return super().forward(x)


class _OptimizedModel:
    """主干+lm_head 形态桩：记录两段调用，可断言 lm_head 只收末位隐状态。"""

    def __init__(self, in_features, vocab, hidden_state, device="cpu"):
        self.device = device
        self.calls = {"model": 0, "full": 0}
        self._hidden = hidden_state
        self.model = self._backbone
        self.lm_head = _SpyLinear(in_features, vocab, bias=False)

    def _backbone(self, **inputs):
        self.calls["model"] += 1
        return _BackboneOut(self._hidden.clone())


def _mk_hidden(batch, seq, hidden):
    # 每 (b, l) 编码唯一值，便于断言 gather 位置
    flat = torch.arange(batch * seq * hidden, dtype=torch.float32)
    return flat.reshape(batch, seq, hidden)


def _expected_gathered(hidden, mask):
    idx = mask.sum(dim=1) - 1
    return hidden[torch.arange(hidden.shape[0]), idx]


class TestRerankLastPositionLogits:
    """M1 行为测试：末位 gather 正确、lm_head 不再收全序列"""

    def test_optimized_path_gathers_last_real_positions(self):
        """右填充 batch（长度不一）：lm_head 收到的必须=各序列 mask 末位隐状态"""
        B, L, H, V = 3, 7, 8, 16
        lengths = [7, 4, 2]  # 含短序列，验证 padding 不影响末位定位
        hidden = _mk_hidden(B, L, H)
        model = _OptimizedModel(H, V, hidden)
        mask = torch.zeros(B, L, dtype=torch.long)
        for i, n in enumerate(lengths):
            mask[i, :n] = 1
        tok = _Tok(lengths)

        self_stub = _stub_self(model, tok)
        candidates = [{"content": f"doc{i}"} for i in range(B)]
        out = fastrag_native.fastragNative._rerank(self_stub, "问题", candidates, top_k=2)

        assert model.calls["model"] == 1        # 走主干前向
        assert len(model.lm_head.shapes) == 1   # lm_head 恰好调用一次
        assert model.lm_head.shapes[0] == (B, H)  # 只收 [batch, hidden]，非全序列
        assert len(out) == 2
        assert all(0.0 <= c["rerank_score"] <= 1.0 for c in out)

    def test_gather_positions_match_attention_mask(self):
        """显式断言 gather 的行=各序列 attention_mask 末位（防左/右填充错位）"""
        B, L, H, V = 2, 6, 4, 8
        lengths = [6, 3]
        hidden = _mk_hidden(B, L, H)
        model = _OptimizedModel(H, V, hidden)
        mask = torch.zeros(B, L, dtype=torch.long)
        for i, n in enumerate(lengths):
            mask[i, :n] = 1
        tok = _Tok(lengths)
        self_stub = _stub_self(model, tok)

        captured = {}
        orig_lm_head = model.lm_head

        def _spy(x):
            captured["x"] = x.detach().clone()
            return orig_lm_head(x)

        model.lm_head = _spy
        fastrag_native.fastragNative._rerank(self_stub, "问题", [{"content": "a"}, {"content": "b"}], top_k=2)
        expect = _expected_gathered(hidden, mask)
        assert torch.equal(captured["x"], expect)

    def test_fallback_to_full_logits_when_structure_unknown(self):
        """模型无 .model/.lm_head（结构不识别）：回退全量路径，分数仍正确"""
        B, L, H, V = 2, 5, 4, 8
        lengths = [5, 2]

        class _FullOnlyModel:
            device = "cpu"

            def __init__(self):
                self.calls = 0

            def __call__(self, **inputs):
                self.calls += 1
                logits = torch.zeros(B, L, V)
                logits[:, :, 1] = 2.0   # pos_id=1 恒大于 neg_id=0
                return SimpleNamespace(logits=logits)

        model = _FullOnlyModel()
        tok = _Tok(lengths)
        self_stub = _stub_self(model, tok)
        out = fastrag_native.fastragNative._rerank(self_stub, "问题", [{"content": "a"}, {"content": "b"}], top_k=2)
        assert model.calls == 1
        # logits[pos=1]=2, logits[neg=0]=0 → qwen3 分支 = sigmoid(2)
        expect = float(torch.sigmoid(torch.tensor(2.0)).item())
        assert all(c["rerank_score"] == pytest.approx(expect) for c in out)

    def test_scores_ranked_desc_and_topk(self):
        """分数降序排序 + top_k 截断"""
        B, L, H, V = 4, 3, 4, 8
        hidden = _mk_hidden(B, L, H)
        model = _OptimizedModel(H, V, hidden)
        # 让不同 batch 行给出不同分数：按行缩放 hidden 影响线性层输出
        with torch.no_grad():
            model.lm_head.weight.zero_()
            model.lm_head.weight[1, :] = 1.0
            model.lm_head.weight[0, :] = torch.tensor([1.0, 0, 0, 0])
        tok = _Tok([3] * B)
        self_stub = _stub_self(model, tok)
        candidates = [{"content": f"c{i}", "id": i} for i in range(B)]
        out = fastrag_native.fastragNative._rerank(self_stub, "问题", candidates, top_k=2)
        assert len(out) == 2
        scores = [c["rerank_score"] for c in out]
        assert scores == sorted(scores, reverse=True)


class TestM2ReleaseVramSource:
    """M2 源级守卫：server.py 定义并调用请求后显存回收"""

    def test_helper_defined(self):
        src = _read(_SERVER)
        assert "def _release_vram()" in src
        assert "torch.cuda.empty_cache()" in src

    def test_called_in_all_query_handlers(self):
        src = _read(_SERVER)
        assert src.count("_release_vram()") >= 4  # 定义 1 + /query + 流式 finally + batch


class TestM1SourceGuards:
    """M1 源级守卫：优化路径与回退并存"""

    def test_backbone_lastpos_path_present(self):
        src = _read(_NATIVE)
        assert "self.reranker_model.model(**inputs)" in src
        assert "self.reranker_model.lm_head(" in src
        assert "attention_mask" in src.split("def _rerank")[1].split("def insert_document")[0]

    def test_fallback_path_preserved(self):
        src = _read(_NATIVE)
        seg = src.split("def _rerank")[1].split("def insert_document")[0]
        assert "except (AttributeError, TypeError)" in seg
        assert "outputs.logits" in seg
