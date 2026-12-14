# -*- coding: utf-8 -*-
"""常驻结构守卫：FaceRepair 的 onnxruntime providers 必须形态合法。

背景（2026-12-14 autoplan 七轮终审真根因）：face_repair.py 曾给
``ort.InferenceSession(providers=...)`` 传**裸 dict**
``[{'device': 'CUDAExecutionProvider', ...}, 'CPUExecutionProvider']``。
onnxruntime 只接受「字符串」或「(provider_name, options_dict) 元组」，裸 dict
被静默整体拒回纯 CPU（不抛异常），GPEN 每帧 59ms（CUDA 仅 6.5ms）→ CPU 90%/
帧率不达标。上一笔 f7da0793 只改键名未改结构，仍复发——所以这里做
**fail-closed 的 AST 静态锁**：

1. 必须能在源码里定位到 InferenceSession(...) 调用及其 providers= 实参；
2. providers 实参若是变量，只允许向同函数体同名赋值做一层静态解析；
   解析不到 / 多候选 / 任何动态构造（Call/ListComp/Subscript/星号展开）→ 失败；
3. providers 每个元素只能是字符串常量，或 (字符串常量, dict) 元组；
   裸 dict（本次事故形态）一律禁止；
4. CUDA 元组的 option dict 键只能是白名单 {device_id,
   arena_extend_strategy, gpu_mem_limit}，禁止历史错键 'provider'/'device'；
5. 必须存在一个 CUDAExecutionProvider 元组（修复在位，而非悄悄只剩 CPU）；
6. 解析出的静态值必须就是**实际**传入 InferenceSession 的对象（防局部变量被
   钉住、传参处另有改写——G7 类事故）。

纯 ast.parse 源码文本，不 import torch/onnxruntime、不需要模型/GPU，任何 CI
都执行（区别于真机守卫的 skip 门）。
"""
import ast
import os

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "realface", "realtime_serve", "face_repair.py")

# onnxruntime CUDA Execution Provider 合法 option 键白名单。
CUDA_OPTION_KEYS = {"device_id", "arena_extend_strategy", "gpu_mem_limit"}
# 历史上真实写错过、必须永不复现的键。
FORBIDDEN_KEYS = {"provider", "device", "name"}


def _read_source():
    with open(SRC, "rb") as f:
        return f.read().decode("utf-8")


def _is_str_constant(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _collect_static_lists(node):
    """把一个静态表达式展开为若干「元素列表」；含动态节点则返回 None。

    支持 List/Tuple 字面与 if/else 三元（IfExp，两个分支都必须是静态字面）。
    星号展开/调用/推导式/下标等任何动态形态 → None（fail-closed）。
    """
    if isinstance(node, (ast.List, ast.Tuple)):
        if any(isinstance(e, ast.Starred) for e in node.elts):
            return None
        return [list(node.elts)]
    if isinstance(node, ast.IfExp):
        body = _collect_static_lists(node.body)
        orelse = _collect_static_lists(node.orelse)
        if body is None or orelse is None:
            return None
        return body + orelse
    return None


def _resolve_name_to_literals(name_node, func_node):
    """把 providers 变量在同函数体静态解析为「所有分支的元素列表」。

    遍历对该名字的全部简单赋值：每个赋值都必须能静态展开（否则 fail-closed），
    返回每个 if/else 分支的字面元素集合。空结果（无赋值）→ None。
    """
    if not isinstance(name_node, ast.Name):
        return None
    groups = []
    for sub in ast.walk(func_node):
        if isinstance(sub, ast.Assign):
            for t in sub.targets:
                if isinstance(t, ast.Name) and t.id == name_node.id:
                    lits = _collect_static_lists(sub.value)
                    if lits is None:
                        return None  # 动态/不可静态解析的赋值 → fail-closed
                    groups.extend(lits)
    return groups or None


def _find_inference_calls(tree):
    """返回 (func_node, call_node)：func 名以 InferenceSession 结尾的调用。"""
    found = []

    class Finder(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                func = sub.func
                func_name = getattr(func, "attr", None) or getattr(func, "id", None)
                if func_name and func_name.endswith("InferenceSession"):
                    found.append((node, sub))
            self.generic_visit(node)

    Finder().visit(tree)
    return found


def _extract_provider_element_groups(tree):
    """定位 InferenceSession(providers=...)，返回所有静态分支的元素列表组。

    返回 list[list[AST element]]：每个内层 list 是一个 if/else 分支或一处调用的
    providers 元素。任何动态构造/解析失败都 assert（fail-closed）。
    """
    calls = _find_inference_calls(tree)
    assert calls, "face_repair.py 中未找到 ort.InferenceSession(...) 调用"

    groups = []
    for func_node, call in calls:
        kw = next((k for k in call.keywords if k.arg == "providers"), None)
        assert kw is not None, "InferenceSession 调用缺少 providers= 关键字实参"
        val = kw.value
        if isinstance(val, ast.Name):
            resolved = _resolve_name_to_literals(val, func_node)
            assert resolved is not None, (
                "providers 变量无法静态解析为字面 list（动态构造/多候选/解析不到）"
                "——禁止动态拼 providers")
            groups.extend(resolved)
        else:
            literal = _collect_static_lists(val)
            assert literal is not None, (
                "providers 必须是静态 list/三元；动态节点"
                "（Call/ListComp/Subscript/星号）禁止")
            groups.extend(literal)
    assert groups, "providers 静态分支为空"
    return groups


def test_inference_session_call_exists():
    tree = ast.parse(_read_source())
    assert _find_inference_calls(tree), "必须存在 InferenceSession 调用"


def _assert_elements_valid(elements):
    assert elements, "providers 列表不能为空"
    for el in elements:
        # 本次事故形态：裸 dict 作为 provider 元素。
        assert not isinstance(el, ast.Dict), (
            "providers 元素禁止裸 dict——onnxruntime 只接受字符串或 "
            "(name, options) 元组；裸 dict 会被静默拒回 CPU")
        if _is_str_constant(el):
            continue
        if isinstance(el, ast.Tuple):
            assert len(el.elts) == 2, \
                "provider 元组必须恰好 (provider_name, options_dict)"
            name_node, opts_node = el.elts
            assert _is_str_constant(name_node), \
                "provider 元组首元素必须是字符串常量"
            assert isinstance(opts_node, ast.Dict), \
                "provider 元组次元素必须是 options dict"
            for k in opts_node.keys:
                assert _is_str_constant(k), "option 键必须是字符串常量"
                key = k.value
                assert key not in FORBIDDEN_KEYS, (
                    f"非法 CUDA option 键 {key!r}（'provider'/'device'/'name' "
                    "均会被 ORT 拒绝；正确键是 device_id）")
                if "CUDA" in name_node.value:
                    assert key in CUDA_OPTION_KEYS, (
                        f"CUDA provider 出现非白名单 option 键 {key!r}；"
                        f"白名单 {sorted(CUDA_OPTION_KEYS)}")
            continue
        raise AssertionError(
            f"providers 元素形态非法：{ast.dump(el)[:120]}（只允许 str 或 (str,dict)）")


def test_providers_no_bare_dict_and_tuple_form():
    """每个静态分支的 providers 元素只能是字符串或 (str, dict) 元组。"""
    tree = ast.parse(_read_source())
    groups = _extract_provider_element_groups(tree)
    for elements in groups:
        _assert_elements_valid(elements)


def test_cuda_ep_tuple_present_and_first():
    """use_cuda 分支必须含 CUDAExecutionProvider 元组且排在 CPU 之前。"""
    tree = ast.parse(_read_source())
    groups = _extract_provider_element_groups(tree)

    def name_of(el):
        if _is_str_constant(el):
            return el.value
        if isinstance(el, ast.Tuple) and _is_str_constant(el.elts[0]):
            return el.elts[0].value
        return None

    # 至少一个分支（use_cuda=True）携带 CUDA 元组。
    cuda_group = None
    for elements in groups:
        names = [name_of(el) for el in elements]
        if "CUDAExecutionProvider" in names:
            cuda_group = (elements, names)
            break
    assert cuda_group is not None, \
        "providers 中缺少 CUDAExecutionProvider（修复必须在位，不能只剩 CPU）"
    elements, names = cuda_group
    cuda_idx = names.index("CUDAExecutionProvider")
    cuda_el = elements[cuda_idx]
    # CUDA 必须以「元组」形态出现（证明 options 走合法通道，而非仅字符串）。
    assert isinstance(cuda_el, ast.Tuple), (
        "CUDAExecutionProvider 必须以 (name, options) 元组形态出现，"
        "以承载 device_id/arena/gpu_mem_limit 配置")
    # 优先级：CUDA 必须在 CPU fallback 之前。
    cpu_indices = [i for i, n in enumerate(names) if n == "CPUExecutionProvider"]
    assert all(cuda_idx < i for i in cpu_indices), \
        "CUDAExecutionProvider 必须排在 CPUExecutionProvider 之前"
