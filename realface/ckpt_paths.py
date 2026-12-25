# -*- coding: utf-8 -*-
"""底模 ckpt 命名解析（2026-12-25 模型改名批，用户裁决）。

改名映射：EDTalk.pt → realface.pt、EDTalk_lip_pose.pt → lippose.pt
（EDTalk-V.pt / Audio2Lip.pt 不在改名范围）。

查找顺序=**新名优先、旧名回退**：发行包下次全量打包自然带新名；已部署副本
磁盘仍是旧名文件时自动回退并告警（升级兼容，不丢模型）。两态都缺失时原样
返回请求路径——让下游报出明确的文件缺失信息。

全链引用零旧名守卫见 tests/test_ckpt_rename.py（本文件=唯一旧名白名单点）。
"""
import os

# (旧名, 新名)：磁盘历史文件名 → 改名后标准名（相对 realface 运行根）
RENAMED_CKPTS = (
    ("ckpts/EDTalk_lip_pose.pt", "ckpts/lippose.pt"),
    ("ckpts/EDTalk.pt", "ckpts/realface.pt"),
)


def resolve_ckpt(path):
    """解析 ckpt 路径（新名优先、旧名回退）。

    - 请求新名、新名在位 → 原样返回；
    - 请求新名、新名缺失但旧名在位 → 回退旧名 + 告警（升级兼容）；
    - 显式请求旧名、新名在位 → 改用新名 + 告警；
    - 请求旧名、仅旧名在位 → 可用（旧部署态）；
    - 双缺 → 原样返回（下游报明确缺失）。
    """
    p = str(path).replace("\\", "/")
    for old, new in RENAMED_CKPTS:
        if p == new:
            if os.path.exists(p):
                return p
            if os.path.exists(old):
                print(f"[ckpt] {new} 不存在，回退旧名文件 {old}"
                      f"（升级兼容；可将 {old} 改名为 {new} 消除本告警）")
                return old
        elif p == old:
            if os.path.exists(new):
                print(f"[ckpt] 已改用新名 {new}（{old} 为改名前文件名）")
                return new
            return p
    return p
