# -*- coding: utf-8 -*-
"""RealFace 运行时状态（2026-10-26 配置面收敛批次）。

把「端口 / 解释器」从用户配置降为系统内部运行时量：
- 端口：webui 拉起时优先 8000，被其他服务占用则自动扫描切换；实际端口写入
  运行时文件，全部消费方（RealFaceClient / 素材管理 / 前端控制区 / 编排页）
  经 resolve_api_base() 统一解析——杜绝"配置端口与实际监听端口漂移"。
- 解释器：自动探测 + 记忆。解析顺序 = 旧配置键（存量兼容，存在才用）→
  运行时文件记忆（上次实际使用）→ 仓库根 runtime312（2026-11-06 物理迁移，
  项目内环境的唯一正式位置）→ 兄弟安装 D:\\AI\\RealFace\\runtime312（过渡期
  兜底，源已迁出后自然失效）。解析结果回写运行时文件。

运行时文件：data/realface_runtime.json（get_base_path()/data，与素材暂存区
同盘同根；每次拉起成功后重写，读取方对缺失/损坏一律降级默认值）。
"""
import json
import os
import socket
import time
from pathlib import Path
from urllib.parse import urlparse

from utils.my_log import logger

DEFAULT_PORT = 8000
_PORT_SCAN_END = 8100  # 8000 被占时向后扫描的上界（不含）
_DEFAULT_INTERPRETER = "D:\\AI\\RealFace\\runtime312\\python.exe"


def _runtime_file() -> str:
    from frontend.config.paths import get_base_path
    return os.path.join(str(get_base_path()), "data", "realface_runtime.json")


def read_runtime() -> dict:
    """运行时状态快照（缺失/损坏 → {}，不抛错——消费方降级默认值）。"""
    try:
        with open(_runtime_file(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_runtime(port: int, interpreter: str) -> None:
    """拉起成功后记录实际端口与解释器（失败仅告警，不影响拉起结果）。"""
    try:
        path = _runtime_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"port": int(port), "interpreter": str(interpreter),
                       "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                      f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"[realface_runtime] 运行时状态写入失败（不影响服务）：{e}")


# ----------------------------------------------------------------------
# 端口：探测 / 扫描 / 解析
# ----------------------------------------------------------------------

def probe_identity(port: int, timeout: float = 2.0) -> str:
    """探测 127.0.0.1:port 上的占用者身份。

    Returns: "realtime_serve"（/status 含 available_segments）|
             "other"（200 但身份不符）| "free"（连接失败）。
    """
    try:
        import requests
        resp = requests.get(f"http://127.0.0.1:{port}/status", timeout=timeout)
        if resp.status_code == 200:
            return "realtime_serve" if "available_segments" in resp.text else "other"
        return "other"
    except Exception:
        return "free"


def _tcp_free(port: int) -> bool:
    """TCP bind 试探（SO_REUSEADDR 关闭——真实反映端口占用）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def find_free_port(start: int = DEFAULT_PORT + 1) -> int:
    """从 start 起找第一个可绑定端口（无可用 → ValueError，三段式由调用方包装）。"""
    for port in range(start, _PORT_SCAN_END):
        if _tcp_free(port):
            return port
    raise ValueError(
        f"problem=无可用端口；cause={start}~{_PORT_SCAN_END - 1} 均被占用；"
        "fix=释放端口后重试")


def resolve_api_base(config_data: dict = None) -> str:
    """控制面基址统一解析（全消费方共用：客户端/素材/前端/编排页）。

    优先级：运行时文件（每次拉起刷新，最权威）→ 旧配置 api_ip_port
    （存量兼容/测试注入）→ 默认回环。端口自动切换后旧配置自然失效。
    """
    port = read_runtime().get("port")
    if isinstance(port, int) and 0 < port < 65536:
        return f"http://127.0.0.1:{port}"
    legacy = str(((config_data or {}).get("realface_realtime", {}) or {})
                 .get("api_ip_port", "") or "").strip()
    if legacy.startswith("http"):
        return legacy
    return f"http://127.0.0.1:{DEFAULT_PORT}"


# ----------------------------------------------------------------------
# 解释器：自动探测 + 记忆
# ----------------------------------------------------------------------

def resolve_interpreter(config_data: dict = None) -> str:
    """RealFace runtime312 解释器解析（2026-11-22 阶段 A3 收编：薄委托注册中心）。

    候选链（utils/resource_paths.runtime_python）：旧配置键
    realface_realtime.interpreter_path（存在才采纳）→ data/realface_runtime.json
    记忆（上次实际使用）→ <home>/runtime312/python.exe → RealFace 兄弟安装兜底。

    返回第一个真实存在的候选；全缺失返回空串（调用方三段式报错）。
    """
    from utils import resource_paths
    return resource_paths.runtime_python(config_data)


def parse_api_port(api_base: str) -> int:
    """从基址提取端口（健壮性小工具，探测/日志用）。"""
    try:
        return int(urlparse(api_base).port or DEFAULT_PORT)
    except Exception:
        return DEFAULT_PORT


# ----------------------------------------------------------------------
# 编译保护面（2026-12-25 C 项：realface 代码保护——Nuitka --module .pyd）
# ----------------------------------------------------------------------

def compiled_launch_cmd(interpreter: str, base_dir: str, marker_pyd: str,
                        c_entry: str, fallback_cmd: list) -> list:
    """编译保护面双入口：base_dir 存在 .pyd 标记 → `-c` 直调入口；否则源码回退。

    背景（2026-12-25 真机试验，D:\\AI\\_compile_trial）：Nuitka --module 编译包
    的 loader 不实现 get_code，`python -m 包.模块`（runpy）在编译包下必败；
    `-c "from 包.模块 import main; main()"` 经真机冒烟验证等效（argparse 仍
    吃后续 argv）。fastrag 同理（uvicorn.run 在 __main__ 守卫内，-c 逐字复刻
    守卫参数）。命令参数追加由调用方负责。
    """
    if (Path(str(base_dir)) / marker_pyd).is_file():
        return [str(interpreter), "-c", c_entry]
    return [str(x) for x in fallback_cmd]


# 编译保护面 -c 入口（与各服务源码 __main__ 守卫逐字同参，2026-12-25 真机试验）：
REALTIME_SERVE_ENTRY = "from realtime_serve.main import main; main()"
CAMERA_DAEMON_ENTRY = "from realtime_serve.camera_daemon import main; main()"
FASTRAG_SERVER_ENTRY = ("import uvicorn, server; uvicorn.run(server.app, "
                        "host='127.0.0.1', port=server.SERVER_PORT, "
                        "log_level='info', workers=1, limit_concurrency=50)")

# 训练驱动双入口名单（2026-12-25 训练侧批次）：rel_script（相对 realface，
# 正斜杠）→ -c 直调的 import 模块路径。覆盖面=训练页/素材发布链按文件路径
# 拉起的入口脚本（run_preprocess 子步骤的按路径拉起由其内部同名双入口处理，
# 不经本名单）。名单与 build_dist.COMPILE_PROTECT 一一对应（守卫锁定）。
TRAIN_ENTRY_SCRIPTS = {
    "train_fine_tune.py": "train_fine_tune",
    "data_preprocess/data_preprocess_for_train/run_preprocess.py":
        "data_preprocess.data_preprocess_for_train.run_preprocess",
    "tools/eval_finetune.py": "tools.eval_finetune",
    "train/train_audio2mouth.py": "train.train_audio2mouth",
    "data_preprocess/data_preprocess_for_train/crop_head_video.py":
        "data_preprocess.data_preprocess_for_train.crop_head_video",
    "data_preprocess/data_preprocess_for_train/mark_occlusion.py":
        "data_preprocess.data_preprocess_for_train.mark_occlusion",
    "data_preprocess/data_preprocess_for_train/prepare_gaze_data.py":
        "data_preprocess.data_preprocess_for_train.prepare_gaze_data",
}


def training_launch_cmd(interpreter: str, realface_dir: str, rel_script: str,
                        argv: list) -> list:
    """训练驱动脚本双入口拉起（compiled_launch_cmd 同判据，训练侧扩展）。

    编译态（脚本同名 .pyd 标记在位——Nuitka loader 无 get_code，按路径拉起
    源码已删的 .py 必败）→ `python -u -c "from <模块> import main; main()"`，
    argv 由 argparse main(argv=None) 经 sys.argv[1:] 吃进（与 serve 面同约定）；
    开发态 → `python -u <realface>/<rel_script>` 源码执行（与历史按路径拉起
    行为一致）。-u 两态都保留：训练子进程 stdout 逐行/进度条实时回显语义不变。
    """
    argv = [str(a) for a in argv]
    p = Path(str(realface_dir)) / rel_script
    if p.with_suffix(".cp312-win_amd64.pyd").is_file():
        module = TRAIN_ENTRY_SCRIPTS[rel_script]
        return [str(interpreter), "-u", "-c",
                f"from {module} import main; main()"] + argv
    return [str(interpreter), "-u", str(p)] + argv


def training_script_present(realface_dir: str, rel_script: str) -> bool:
    """训练驱动脚本存在性判据（预检/发布链前置校验用）：源码 .py 或编译态
    .pyd 任一在位即真——编译发行包源码零残留，判据放宽到 .pyd 标记。"""
    p = Path(str(realface_dir)) / rel_script
    return p.is_file() or p.with_suffix(".cp312-win_amd64.pyd").is_file()
