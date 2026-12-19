# -*- coding: UTF-8 -*-
"""主进程内存诊断：tracemalloc + 进程指标周期采样。

用途：定位主进程常驻内存随运行时间增长的归属——Python 层对象（tracemalloc
按 文件:行号 给出增长点）或原生层（tracemalloc 持平而进程私有内存仍涨
= torch/CUDA/网络/音频等原生库或堆碎片）。

启用（默认关闭，零行为影响）：
  环境变量 AUTOLIVE_MEM_DIAG=1，或 config.json 的 "system": {"mem_diag": true}
可选调参（环境变量）：
  AUTOLIVE_MEM_DIAG_INTERVAL_S  采样间隔秒（默认 600）
  AUTOLIVE_MEM_DIAG_FIRST_S     首次采样延迟秒（默认 180，待引擎加载完成）
  AUTOLIVE_MEM_DIAG_FRAMES      tracemalloc 栈深（默认 1；增大可看调用链）
输出：log/mem_diag_main.log（每周期一个报告块），并向常规日志打一行摘要。

注意：tracemalloc 对分配密集路径有 CPU/内存开销（约 2~3 倍），诊断模式下
的时延数据不可用于卡顿评估；定位完成后关闭。
"""
import gc
import json
import os
import threading
import time
from collections import defaultdict

_ENV_FLAG = "AUTOLIVE_MEM_DIAG"
_ENV_INTERVAL = "AUTOLIVE_MEM_DIAG_INTERVAL_S"
_ENV_FIRST = "AUTOLIVE_MEM_DIAG_FIRST_S"
_ENV_FRAMES = "AUTOLIVE_MEM_DIAG_FRAMES"
_DEFAULT_OUT_NAME = "mem_diag_main.log"

_started = False


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, "") or default))
    except (TypeError, ValueError):
        return default


def _config_enabled(config_path: str) -> bool:
    """config.json 的 system.mem_diag（启动时读一次；读失败视为未启用）。"""
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            return _truthy((json.load(f).get("system") or {}).get("mem_diag"))
    except Exception:
        return False


def enabled(config_path: str = "config.json") -> bool:
    return _truthy(os.environ.get(_ENV_FLAG)) or _config_enabled(config_path)


def default_out_path() -> str:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "log", _DEFAULT_OUT_NAME)


def _proc_metrics() -> dict:
    try:
        import psutil
        p = psutil.Process()
        mi = p.memory_info()
        return {"private_mb": mi.private / 1048576, "ws_mb": mi.rss / 1048576,
                "os_threads": p.num_threads(), "handles": p.num_handles()}
    except Exception:
        return {}


def _thread_histogram() -> str:
    import re
    counts = defaultdict(int)
    for t in threading.enumerate():
        counts[re.sub(r"\d+", "#", t.name or "?")] += 1
    return ", ".join(f"{name}x{n}" for name, n in sorted(counts.items(), key=lambda kv: -kv[1]))


_STRIDE_PAGES = 16  # 每 16 页（64KB）抽 1 页估计驻留


def _vm_classes() -> dict:
    """私有提交内存按「分配块大小」分类：class -> [提交MB, 驻留MB, 块数]。

    tracemalloc 看不到的原生增长，按块大小分类可缩小范围（1MB 级=Python
    竞技场/堆段，32MB 级=BLAS 每线程缓冲，更大块=大数张量/库预留）。
    仅 Windows；失败返回空 dict。"""
    try:
        import ctypes
        from ctypes import wintypes

        class MBI(ctypes.Structure):
            _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                        ("AllocationProtect", wintypes.DWORD), ("PartitionId", wintypes.WORD),
                        ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD),
                        ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD)]

        class WSEX(ctypes.Structure):
            _fields_ = [("VirtualAddress", ctypes.c_void_p),
                        ("VirtualAttributes", ctypes.c_size_t)]

        k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
        handle = ctypes.c_void_p(k32.GetCurrentProcess())
        mbi = MBI()
        addr, committed, regions = 0, defaultdict(int), []
        while addr < 0x7FFFFFFFFFFF:
            if not k32.VirtualQueryEx(handle, ctypes.c_void_p(addr),
                                      ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            base = mbi.BaseAddress or 0
            if mbi.State == 0x1000 and mbi.Type == 0x20000:  # MEM_COMMIT / MEM_PRIVATE
                ab = mbi.AllocationBase or base
                committed[ab] += mbi.RegionSize
                regions.append((ab, base, mbi.RegionSize))
            addr = base + (mbi.RegionSize or 0)
        addrs, owners = [], []
        for ab, base, size in regions:
            for off in range(0, size, 4096 * _STRIDE_PAGES):
                addrs.append(base + off)
                owners.append(ab)
        resident = defaultdict(int)
        if addrs:
            info = (WSEX * len(addrs))()
            for i, a in enumerate(addrs):
                info[i].VirtualAddress = a
            if psapi.QueryWorkingSetEx(handle, info, ctypes.sizeof(info)):
                for i, a in enumerate(addrs):
                    if info[i].VirtualAttributes & 1:
                        resident[owners[i]] += 4096 * _STRIDE_PAGES
    except Exception:
        return {}
    out = defaultdict(lambda: [0.0, 0.0, 0])
    for ab, size in committed.items():
        mb = size / 1048576
        cls = f"{round(mb)}MB" if mb >= 1 else f"{max(16, round(mb * 64) * 16)}KB"
        row = out[cls]
        row[0] += mb
        row[1] += resident.get(ab, 0) / 1048576
        row[2] += 1
    return out


def _write_report(out_path: str, index: int, prev_snapshot, prev_proc: dict, prev_vm: dict):
    """采样一次并追加报告块；返回 (本次 tracemalloc 快照, 进程指标, VM 分类) 供下次做差。"""
    import tracemalloc
    lines = []
    pre_gc = tracemalloc.get_traced_memory()[0] / 1048576
    proc = _proc_metrics()
    gc.collect()
    cur, peak = tracemalloc.get_traced_memory()
    cur_mb, peak_mb = cur / 1048576, peak / 1048576
    lines.append(f"===== mem-diag #{index} {time.strftime('%Y-%m-%d %H:%M:%S')} =====")
    proc_line = " ".join(f"{k}={v:.0f}" if isinstance(v, float) else f"{k}={v}"
                         for k, v in proc.items())
    lines.append(f"process: {proc_line}")
    if prev_proc:
        d_priv = proc.get("private_mb", 0) - prev_proc.get("private_mb", 0)
        d_ws = proc.get("ws_mb", 0) - prev_proc.get("ws_mb", 0)
        lines.append(f"process_delta: private={d_priv:+.0f}MB ws={d_ws:+.0f}MB "
                     f"threads={proc.get('os_threads', 0) - prev_proc.get('os_threads', 0):+d} "
                     f"handles={proc.get('handles', 0) - prev_proc.get('handles', 0):+d}")
    lines.append(f"tracemalloc: current={cur_mb:.1f}MB (pre-gc {pre_gc:.1f}MB) "
                 f"peak={peak_mb:.1f}MB gc_objects={len(gc.get_objects())}")
    lines.append(f"threads: {threading.active_count()} -> {_thread_histogram()}")
    vm = _vm_classes()
    if vm:
        lines.append("vm_private: class committedMB residentMB count (top 12 by committed)")
        for cls, (cm, rm, n) in sorted(vm.items(), key=lambda kv: -kv[1][0])[:12]:
            lines.append(f"  {cls:>7s} {cm:9.0f} {rm:9.0f} {n:7d}")
        if prev_vm:
            rows = sorted(((vm[c][1] - prev_vm.get(c, [0, 0, 0])[1], c) for c in vm),
                           key=lambda r: -abs(r[0]))
            lines.append("vm_private resident growth since previous (top 8, >=4MB):")
            for d, cls in rows[:8]:
                if abs(d) >= 4:
                    lines.append(f"  {d:+8.0f}MB {cls}")

    snapshot = tracemalloc.take_snapshot()
    stats = snapshot.statistics("lineno")
    if prev_snapshot is not None:
        before = {(s.traceback[0].filename, s.traceback[0].lineno): s.size
                  for s in prev_snapshot.statistics("lineno")}
        growth, files = [], defaultdict(int)
        for s in stats:
            key = (s.traceback[0].filename, s.traceback[0].lineno)
            delta = s.size - before.get(key, 0)
            files[key[0]] += delta
            if delta >= 128 * 1024:
                growth.append((delta, s.size, key))
        growth.sort(key=lambda r: -r[0])
        lines.append("--- growth since previous (top 20, >=128KB) ---")
        for delta, size, (fn, ln) in growth[:20]:
            lines.append(f"  {delta / 1048576:+8.2f}MB (now {size / 1048576:8.2f}MB) {fn}:{ln}")
        if not growth:
            lines.append("  (no python line grew by >=128KB)")
        lines.append("--- top 10 files by growth ---")
        for fn, delta in sorted(files.items(), key=lambda kv: -kv[1])[:10]:
            if delta >= 128 * 1024:
                lines.append(f"  {delta / 1048576:+8.2f}MB {fn}")
    lines.append("--- top 15 by size now ---")
    for s in stats[:15]:
        tb = s.traceback[0]
        lines.append(f"  {s.size / 1048576:8.2f}MB {tb.filename}:{tb.lineno}")

    text = "\n".join(lines) + "\n"
    try:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass
    try:
        from utils.my_log import logger
        logger.info(f"[mem-diag #{index}] " + proc_line
                    + f" traced={cur_mb:.1f}MB py_threads={threading.active_count()}")
    except Exception:
        pass
    return snapshot, proc, vm


def _loop(out_path: str, interval_s: float, first_s: float) -> None:
    index, snapshot, proc, vm = 0, None, {}, {}
    time.sleep(first_s)
    while True:
        try:
            index += 1
            snapshot, proc, vm = _write_report(out_path, index, snapshot, proc, vm)
        except Exception as e:  # 诊断线程绝不影响主流程
            try:
                from utils.my_log import logger
                logger.warning(f"[mem-diag] 采样失败（已忽略）: {e!r}")
            except Exception:
                pass
        time.sleep(interval_s)


def maybe_start(config_path: str = "config.json") -> bool:
    """主进程启动入口调用：未启用返回 False；启用则启动追踪与采样线程（幂等）。"""
    global _started
    if _started or not enabled(config_path):
        return False
    try:
        import tracemalloc
        tracemalloc.start(max(1, _env_int(_ENV_FRAMES, 1)))
    except Exception:
        return False
    _started = True
    threading.Thread(
        target=_loop,
        args=(default_out_path(),
              float(_env_int(_ENV_INTERVAL, 600)), float(_env_int(_ENV_FIRST, 180))),
        name="mem-diag", daemon=True).start()
    try:
        from utils.my_log import logger
        logger.info("[mem-diag] 内存诊断已启动（tracemalloc 追踪 + 周期采样）→ "
                    f"{default_out_path()} cudnn_plan_lru="
                    f"{os.environ.get('TORCH_CUDNN_V8_API_LRU_CACHE_LIMIT', '<default>')}")
    except Exception:
        pass
    return True
