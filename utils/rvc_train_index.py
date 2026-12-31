# -*- coding: UTF-8 -*-
"""RVC 特征索引独立子进程脚本（2026-12-31 装机修复批次）。

为什么独立成脚本：train_rvc_pipeline._st_index 旧实现进程内 `import faiss`，
而发行主程序是 Nuitka 冻结 exe——faiss 在 build_frontend.py 重依赖排除名单
（build_frontend.py NOFOLLOW，随发行裁剪），冻结进程内 import 必然失败
（1.3.2 装机实报"Module 'faiss' was actively excluded from Nuitka
compilation"）。faiss 为 C 扩展，改为 runtime312 子进程执行本脚本
（train_rvc_pipeline._st_index 经 rvc_python 拉起）。

逻辑复刻上游 infer-web.py train_index:636-731（原进程内实现逐行等价迁移）：
3_feature768 合并 → >2e5 行 KMeans 降采样（sklearn 缺则截断，诚实降级）→
n_ivf=min(16√N, N//39) → faiss IVF,Flat → added_* 命名 → 硬链 assets/indices
（推理端只认 added_ 前缀，事实 5）。

用法（cwd 无关，路径全绝对）：
    python utils/rvc_train_index.py <exp_dir> <rvc_root> <exp_name> <version>

stdout 逐行回传管线日志缓冲（[index] 前缀约定不变）；rc=0 成功。
"""

import os
import shutil
import sys


def main(argv) -> int:
    try:
        import faiss
        import numpy as np
    except ImportError as e:
        print(f"[index] faiss/numpy 不可用: {e}")
        return 1
    if len(argv) != 5:
        print(f"[index] 参数错误: {argv[0]} <exp_dir> <rvc_root> <exp_name> <version>")
        return 2
    exp_dir, rvc_root, exp_name, version = argv[1:]

    feat_dir = os.path.join(exp_dir, "3_feature768")
    big = []
    for fn in sorted(os.listdir(feat_dir)):
        if fn.endswith(".npy"):
            arr = np.load(os.path.join(feat_dir, fn))
            big.append(arr.reshape(-1, arr.shape[-1]))
    if not big:
        print("[index] 3_feature768 为空")
        return 1
    big_npy = np.concatenate(big, axis=0)
    n = big_npy.shape[0]
    print(f"[index] 特征 {n} 行 × {big_npy.shape[1]} 维")
    if n > 2e5:
        try:
            from sklearn.cluster import MiniBatchKMeans
            km = MiniBatchKMeans(n_clusters=10000, batch_size=256 * 8, n_init=3)
            big_npy = km.cluster_centers_
            print("[index] KMeans 降采样至 10000 中心")
        except ImportError:
            big_npy = big_npy[:200000]
            print("[index] sklearn 缺失，截断降级至 200000 行（诚实降级）")
    np.save(os.path.join(exp_dir, "total_fea.npy"), big_npy)
    n_ivf = min(int(16 * pow(n, 0.5)), n // 39)
    if n_ivf < 1:
        n_ivf = 1
    index = faiss.index_factory(big_npy.shape[1], f"IVF{n_ivf},Flat")
    index.train(big_npy)
    trained_name = f"trained_IVF{n_ivf}_Flat_nprobe_1_{exp_name}_{version}.index"
    added_name = f"added_IVF{n_ivf}_Flat_nprobe_1_{exp_name}_{version}.index"
    index.add(big_npy)
    faiss.write_index(index, os.path.join(exp_dir, added_name))
    # os.link 硬链到 assets/indices（上游 outside_index_root；失败回退复制）
    out_root = os.path.join(rvc_root, "assets", "indices")
    os.makedirs(out_root, exist_ok=True)
    dst = os.path.join(out_root, added_name)
    if not os.path.exists(dst):
        try:
            os.link(os.path.join(exp_dir, added_name), dst)
        except OSError:
            shutil.copy2(os.path.join(exp_dir, added_name), dst)
    print(f"[index] {added_name}（n_ivf={n_ivf}）→ assets/indices")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
