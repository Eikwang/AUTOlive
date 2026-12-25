# -*- coding: utf-8 -*-
"""打包大载荷排除守卫（PR #29：用户裁决 2026-12-25 不需要分发的数据）。

排除面=单点名单 EXCLUDE_PAYLOAD_DIRS（build_dist），装配进 COPY_ITEMS 的
robocopy /XD；名单漂移或未接线即红。功能后果口径见名单注释（D-14 降级/
推理读角色包不读 ckpt_models）。
"""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Scripts"))


def test_exclusion_list_single_point():
    import build_dist
    assert build_dist.EXCLUDE_PAYLOAD_DIRS == {
        "realface": ["ckpt_models/WY",
                     "pytorch_gaze_redirection/eyespatch_dataset",
                     "pytorch_gaze_redirection/img",
                     "pytorch_gaze_redirection/img1"],
        "models": ["tuber/wy"],
    }, "排除名单变化必须过用户裁决（2026-12-25 口径）"


def test_exclusions_wired_into_copy_items():
    import build_dist
    by_top = {top: exd for (top, _dst, exd, _exf) in build_dist.COPY_ITEMS}
    for top, subs in build_dist.EXCLUDE_PAYLOAD_DIRS.items():
        for sub in subs:
            assert sub in by_top[top], f"排除项 {top}/{sub} 必须装配进 COPY_ITEMS"


def test_excluded_dirs_not_payload_whitelisted():
    """交叉确认：被排除目录不在代码层更新包白名单（代码层更新不夹带大载荷）。"""
    import build_dist
    import build_code_update as bcu
    code_tops = bcu.code_layer_plan()["dirs"]
    for top in build_dist.EXCLUDE_PAYLOAD_DIRS:
        assert top not in code_tops, f"{top} 是大载荷，不得进代码层更新包"
