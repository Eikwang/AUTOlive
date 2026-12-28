# -*- coding: utf-8 -*-
"""硬件探测与预处理调度定档 (AUTO-18, 2026-12-27)。

历史背景 (2026-12 用户证实): 此前用户电脑 CPU 硬件损坏, 训练/预处理频繁崩溃
被误判为代码问题, run_preprocess.py 由此引入 Windows spawn Pool 钳制 (步骤
1/6/7 并行度强制 1)。更换硬件后从未再崩——钳制依据不可信, 已移除; 本模块
保留防御性后路, 零常态成本:

    AUTO_PREPROCESS_LEGACY_SERIAL=1  → 恢复旧串行行为 (Windows spawn Pool
                                       步骤并行度=1, 关闭 CPU 步骤 fan-out)

设计目标: 发行包用户硬件差异大 (低端笔记本→高端台式), 按探测结果自动定档——
低端机不劣化 (旧串行即其下界), 高端机吃满硬件。

档位:
    low : 无 GPU, 或 CPU<=4, 或 内存<=8GB
    high: 有 GPU 且 显存>=10GB 且 CPU>=12 且 内存>=32GB
    mid : 其余

所有 worker 数均可在 config (preprocess.json) 或 CLI 显式覆盖; 未显式指定
时按档位默认值。任何探测失败都降级 (psutil 缺失→ctypes→None), 不抛出。
"""
import os

# 防御性后路: 置 1 恢复旧串行行为 (见模块 docstring 历史背景)
LEGACY_SERIAL_ENV = "AUTO_PREPROCESS_LEGACY_SERIAL"

_TIER_ORDER = ("low", "mid", "high")

# 档位阈值
_LOW_CPU = 4
_LOW_RAM_GB = 8.0
_HIGH_CPU = 12
_HIGH_RAM_GB = 32.0
_HIGH_VRAM_GB = 10.0


def _cpu_count():
    try:
        return os.cpu_count() or 1
    except Exception:
        return 1


def _total_ram_gb():
    """总内存 GB; psutil 优先, 缺失时 ctypes GlobalMemoryStatusEx, 再缺 None。"""
    try:
        import psutil
        return psutil.virtual_memory().total / 1024 ** 3
    except Exception:
        pass
    try:
        import ctypes


        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(stat)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
        return stat.ullTotalPhys / 1024 ** 3
    except Exception:
        return None


def _gpu_info():
    """GPU 探测: torch 优先 (懒导入), 失败回退 nvidia-smi; 均不可用 → 无 GPU。

    返回 {"gpu": bool, "gpu_name": str|None, "vram_gb": float|None}。不抛出。
    """
    try:
        import torch
        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            return {"gpu": True, "gpu_name": props.name,
                    "vram_gb": props.total_memory / 1024 ** 3}
        return {"gpu": False, "gpu_name": None, "vram_gb": None}
    except Exception:
        pass
    try:
        import subprocess
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total",
             "--format=csv,noheader"], capture_output=True, timeout=10, text=True)
        if out.returncode == 0 and out.stdout.strip():
            name, mem = out.stdout.strip().splitlines()[0].split(",")[:2]
            return {"gpu": True, "gpu_name": name.strip(),
                    "vram_gb": float(mem.strip().split()[0]) / 1024.0}
    except Exception:
        pass
    return {"gpu": False, "gpu_name": None, "vram_gb": None}


def detect_hardware():
    """一次性硬件探测 (CPU 核数 / 总内存 / GPU 与显存)。不抛出。"""
    return {
        "cpu": _cpu_count(),
        "ram_gb": _total_ram_gb(),
        **_gpu_info(),
    }


def resolve_tier(hw, override=None):
    """按硬件定档 low/mid/high; override 显式指定时校验后直用。"""
    if override is not None:
        if override not in _TIER_ORDER:
            raise ValueError(f"未知档位: {override} (可选 {_TIER_ORDER})")
        return override
    if not hw.get("gpu"):
        return "low"
    if hw.get("cpu", 1) <= _LOW_CPU or (hw.get("ram_gb") or 0) <= _LOW_RAM_GB:
        return "low"
    if (hw.get("cpu", 0) >= _HIGH_CPU
            and (hw.get("ram_gb") or 0) >= _HIGH_RAM_GB
            and (hw.get("vram_gb") or 0) >= _HIGH_VRAM_GB):
        return "high"
    return "mid"


# 每档默认调度 (worker 均为上限, 实际再按核数封顶)
# detect_batch: S3FD 批量前向帧数。wy1 实测 (AUTO-18 A/B): 步骤 10 的检测
# 输入缩到短边 480 后单帧 net ~20ms, batch 前向无收益 (0.18s/8帧 ≈ 逐帧)，
# 默认 1 (逐帧, 与旧行为一致); 需要时 --detect_batch 显式开启。
_TIER_DEFAULTS = {
    "low": {
        "cpu_workers": 2, "io_workers": 2, "writer_threads": 1,
        "gpu_workers": 1, "gpu_batch": 8, "detect_batch": 1, "fanout": 1,
    },
    "mid": {
        "cpu_workers": 8, "io_workers": 6, "writer_threads": 2,
        "gpu_workers": 2, "gpu_batch": 16, "detect_batch": 1, "fanout": 2,
    },
    "high": {
        "cpu_workers": 16, "io_workers": 12, "writer_threads": 4,
        "gpu_workers": 3, "gpu_batch": 32, "detect_batch": 1, "fanout": 3,
    },
}


def resolve_profile(tier=None, hw=None, overrides=None):
    """解析调度档: 档位默认 → 核数封顶 → 显式覆盖。

    Args:
        tier: 显式档位覆盖 ("auto"/None=按 hw 探测)。
        hw: detect_hardware() 结果; None 时现场探测。
        overrides: {worker 名: 值} 显式覆盖 (CLI/config), None 项忽略。

    Returns dict: tier, cpu, ram_gb, gpu, gpu_name, vram_gb,
        cpu_workers (dlib 等 CPU 计算进程数), io_workers (解码/编码 IO 进程数),
        writer_threads (crop_head_video 写盘线程数), gpu_workers (GPU 检测
        进程数), gpu_batch (唇姿特征批量), detect_batch (S3FD 批量前向帧数),
        fanout (编排层 CPU 步骤并发度)。
    """
    if hw is None:
        hw = detect_hardware()
    if tier in (None, "", "auto"):
        tier = resolve_tier(hw)
    else:
        tier = resolve_tier(hw, override=tier)

    cpu = hw.get("cpu", 1)
    headroom = max(1, cpu - 2)  # 留主进程/系统余量

    profile = {
        "tier": tier,
        "cpu": cpu,
        "ram_gb": hw.get("ram_gb"),
        "gpu": bool(hw.get("gpu")),
        "gpu_name": hw.get("gpu_name"),
        "vram_gb": hw.get("vram_gb"),
    }
    for key, default in _TIER_DEFAULTS[tier].items():
        if key in ("cpu_workers", "io_workers"):
            profile[key] = min(default, headroom)
        else:
            profile[key] = default
    profile["gpu"] = profile["gpu"] and profile["gpu_workers"] > 0

    for key, value in (overrides or {}).items():
        if value is None or key not in profile or key == "tier":
            continue
        profile[key] = value
    return profile


def is_legacy_serial():
    """防御性后路开关: AUTO_PREPROCESS_LEGACY_SERIAL 置真值恢复旧串行行为。"""
    return os.environ.get(LEGACY_SERIAL_ENV, "").strip().lower() in ("1", "true", "yes")


def describe(profile):
    """一行档位日志: '检测到硬件档位 X, 采用 worker=N, GPU=是/否'。"""
    gpu_txt = "是"
    if profile.get("gpu"):
        gpu_txt = f"是 ({profile.get('gpu_name') or '?'} {profile.get('vram_gb') or 0:.1f}GB)"
    else:
        gpu_txt = "否 (GPU 步骤自动回退 CPU)"
    ram = profile.get("ram_gb")
    return (f"检测到硬件档位 {profile['tier']} (CPU={profile['cpu']}核, "
            f"RAM={'未知' if ram is None else f'{ram:.1f}GB'}, GPU={gpu_txt}): "
            f"worker=CPU计算 {profile['cpu_workers']}/IO {profile['io_workers']}/"
            f"写盘 {profile['writer_threads']}/GPU进程 {profile['gpu_workers']}, "
            f"批大小={profile['gpu_batch']}, 步骤并发={profile['fanout']}")
