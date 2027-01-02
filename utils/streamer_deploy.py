# -*- coding: UTF-8 -*-
"""训练主播 checkpoint 自动部署独立子进程脚本（2027-01-02 装机修复）。

为什么独立成脚本：TrainPipeline.apply_to_digital_human 进程内
`import torch`（gen 键 fail-closed 校验 torch.load）——torch 在
build_frontend.py NOFOLLOW 重依赖排除名单，冻结主程序内 import 必败
（1.3.3 装机实报"自动部署失败 Module 'torch' was actively excluded..."
，与 faiss/librosa 同类）。本脚本由 train_streamer 管线以 runtime312
子进程拉起，实现原样复用（调同一 staticmethod，单一事实源不动）。

用法（cwd 无关，路径全绝对由实现内部解析）：
    python utils/streamer_deploy.py <role_name> <iter_count> <ckpt_rel|->
ckpt_rel 传 "-" 表示未传（回落 iter_count 产物路径假设）。
"""

import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def main(argv) -> int:
    if len(argv) < 3:
        print(f"[deploy] 参数错误: {argv[0]} <role_name> <iter_count> <ckpt_rel|->")
        return 2
    role_name, iter_count = argv[1], int(argv[2])
    ckpt_rel = argv[3] if len(argv) > 3 and argv[3] != "-" else None
    from utils.train_streamer.pipeline import TrainPipeline
    msg = TrainPipeline.apply_to_digital_human(
        role_name, iter_count=iter_count, ckpt_rel=ckpt_rel)
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
