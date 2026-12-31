# -*- coding: UTF-8 -*-
"""AUTOlive WebUI 入口。

源码模式：runtime312\\python.exe webui.py（开发链 start_autolive.bat，不动）。
frozen 模式：Nuitka standalone 的 AUTOlive.exe——main() 前执行引导块
（cwd 归位 / NiceGUI 存储 / PATH 前插 / 文件日志 / 端口预检 / 首启零配置）。
"""
import multiprocessing
import sys
import os
import shutil
import socket
import time
import traceback
from pathlib import Path

# 尖刀 T1 实证（spike v3/v4）：Nuitka frozen 的 native 窗口 spawn 子进程重入主模块时
# __name__ == "__parents_main__"——freeze_support() 必须是第一个可执行语句，最前拦截。
multiprocessing.freeze_support()

WEBUI_PORT = 8086


def _tcp_free(host: str, port: int) -> bool:
    """TCP bind 试探：端口可绑定视为空闲（TIME_WAIT 等亦放行）。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
            return True
    except OSError:
        return False


def _fatal_port(base: Path) -> None:
    """端口被占三段式报错：说明 + 处置 + 提示，弹窗后退出。"""
    msg = (
        f"AUTOlive 启动失败：端口 {WEBUI_PORT} 已被占用。\n\n"
        f"处置方法（任选其一）：\n"
        f"1. 关闭已运行的 AUTOlive 窗口后重试；\n"
        f"2. 在任务管理器结束占用端口的进程；\n"
        f"3. 检查是否已有另一个 AUTOlive 实例在运行。\n\n"
        f"诊断：以管理员运行  netstat -ano | findstr :{WEBUI_PORT}"
    )
    print(msg, file=sys.stderr)
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, msg, "AUTOlive", 0x10)  # MB_ICONERROR
    except Exception:
        pass
    sys.exit(1)


def _ensure_junctions(base: Path) -> None:
    """首启幂等重建目录 junction（发行改造阶段 E 配套，2026-11-22）。

    zip 无法携带 junction——发行包不含链接，此处首启重建：
    - realface/ckpts → models/realface（RealFace 脚本相对路径约定）
    - apps/gpt-sovits/GPT_SoVITS/pretrained_models → models/gpt_sovits
    - apps/gpt-sovits/tools/asr/models → models/asr_train（2026-12-31：
      训练标注 ASR 模型——1.3.2 外链 junction 断链致装机"资产缺失"）
    - apps/rvc/assets/{hubert,rmvpe,pretrained,pretrained_v2} → models/rvc_assets/*
      （2026-12-30 统一模型批次：RVC 训练底模，1.3.1 曾因 junction /XJ 缺失）
    - apps/rvc/logs/mute → models/rvc_assets/mute（RVC 训练必需静音集）
    - apps/aicovergen/rvc_models → models/rvc_cover（翻唱声音模型统一目录）
    不再重建（2026-12-31 统一主环境/统一模型批次后无消费方，用户删除后不会回来）：
    - apps/gpt-sovits/runtime（GSV 解释器链 runtime312 直选）
    - apps/aicovergen/mdxnet_models（main.py 直接解析 models/uvr5）
    失败仅告警不阻断（注册中心绝对路径解析为第二保障）。"""
    import _winapi

    links = [
        (base / "realface" / "ckpts", base / "models" / "realface"),
        (base / "apps" / "gpt-sovits" / "GPT_SoVITS" / "pretrained_models",
         base / "models" / "gpt_sovits"),
        (base / "apps" / "gpt-sovits" / "tools" / "asr" / "models",
         base / "models" / "asr_train"),
        (base / "apps" / "rvc" / "assets" / "hubert", base / "models" / "rvc_assets" / "hubert"),
        (base / "apps" / "rvc" / "assets" / "rmvpe", base / "models" / "rvc_assets" / "rmvpe"),
        (base / "apps" / "rvc" / "assets" / "pretrained", base / "models" / "rvc_assets" / "pretrained"),
        (base / "apps" / "rvc" / "assets" / "pretrained_v2", base / "models" / "rvc_assets" / "pretrained_v2"),
        (base / "apps" / "rvc" / "logs" / "mute", base / "models" / "rvc_assets" / "mute"),
        (base / "apps" / "aicovergen" / "rvc_models", base / "models" / "rvc_cover"),
    ]
    for link, target in links:
        if link.exists() or link.is_symlink():
            continue  # 已存在（junction/真实目录）→ 幂等跳过
        if not target.exists():
            print(f"[bootstrap] junction 目标缺失，跳过: {target}", file=sys.stderr)
            continue
        try:
            link.parent.mkdir(parents=True, exist_ok=True)  # apps/rvc/logs 等发行包内可能整目录被裁
            _winapi.CreateJunction(str(target), str(link))
            print(f"[bootstrap] 已重建 junction: {link.name} -> {target.name}")
        except OSError as e:
            print(f"[bootstrap] junction 创建失败（不阻断）: {link} - {e}",
                  file=sys.stderr)


def _resolve_webui_port(cfg_path: Path) -> int:
    """轻解析 config.json 的 webui.port（2026-11-27 审查修复 #10）：json 直读，
    不走 Settings 完整校验链（bootstrap 期依赖未就绪）；异常/越界 fallback
    8086。示例配置 port 为字符串（"8086"），str→int 容错。"""
    try:
        import json
        node = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        port = int(str((node.get("webui") or {}).get("port") or 8086))
        return port if 0 < port < 65536 else 8086
    except Exception:
        return 8086


def _is_frozen() -> bool:
    return "__compiled__" in globals() or getattr(sys, "frozen", False)


def bootstrap_shared(base: Path) -> None:
    """frozen 与源码链共用引导（幂等；NiceGUI script-mode 重入安全）。

    2026-12-30（AUTO-24 现象②取证根因）：此前这些步骤全在 bootstrap_frozen
    里——「诊断模式」源码链 `runtime312\\python.exe webui.py` 首启**全部跳过**：
    无 config.json 时不复制 example → 前端 _ensure_defaults 只生成 6 节残缺
    config（webui.function_groups/play_audio 等全缺）→ 前端导航空渲染
    （「浏览器没有完整前端」）+ my_tts out_path None 崩溃。源码链（诊断模式）
    与 frozen 链从引导起同权。"""

    # 1) 首启零配置：无 config.json 时以 example 复制（存在即不动——重入/二次
    #    启动零写入，用户值绝不覆盖）
    cfg, example = base / "config.json", base / "config.example.json"
    if not cfg.exists() and example.exists():
        shutil.copyfile(example, cfg)
        print(f"[bootstrap] 首启零配置: example 复制 → config.json ({cfg})",
              file=sys.stderr)

    # 2) NiceGUI 存储目录（ui storage 显式锚定，防用户目录漂移）
    os.environ.setdefault("NICEGUI_STORAGE_PATH", str(base / ".nicegui"))

    # 3) 首启 junction 重建（zip 不携带链接，见 _ensure_junctions）
    _ensure_junctions(base)

    # 4) 文件日志 sink（双击启动崩溃可见；源码链原有控制台日志不受影响）。
    #    loguru 同进程单例——script-mode 页面重连 runpy 重执行本文件时
    #    以 logger 宿主标记防重复 add（每重入翻倍即日志风暴）。
    try:
        from loguru import logger as _loguru
        if not getattr(_loguru, "_autolive_file_sink_installed", False):
            log_dir = base / "log"
            log_dir.mkdir(exist_ok=True)
            _loguru.add(str(log_dir / "webui.log"),
                        rotation="10 MB", retention=10, encoding="utf-8",
                        enqueue=True, backtrace=True, diagnose=False)
            _loguru._autolive_file_sink_installed = True
        # 4.1) 诊断模式详细 sink（2026-12-31 诊断日志批次）：诊断启动器
        #      （diagnostic_mode.bat 源码链）置 AUTOLIVE_DIAGNOSTIC=1 时加装
        #      DEBUG 全量、带 模块:函数:行号+线程/进程 定位的独立文件——
        #      webui.log 简洁口径不动，排查 BUG 用诊断文件对照时间线。
        #      训练管线步骤输出另落 log/train/（utils/pipeline_run_log）。
        from utils.diagnostic_log import is_diagnostic_mode, install_diagnostic_sink
        if is_diagnostic_mode():
            diag_path = install_diagnostic_sink(base / "log")
            if diag_path:
                print(f"[bootstrap] 诊断模式：详细日志 → {diag_path}", file=sys.stderr)
    except Exception:
        pass


def bootstrap_frozen():
    """frozen（Nuitka standalone）专属引导块——源码模式直接返回。

    共用步骤（零配置复制/存储锚定/junction/文件日志）已提取至
    bootstrap_shared，frozen 与源码链都执行；本块只保留 frozen 专属
    机制。全部动作在 import frontend.main 之前完成（避免 NiceGUI/前端
    初始化读到漂移的 cwd 或未就绪的 config）。"""
    if not _is_frozen():
        return
    base = Path(sys.executable).parent.resolve()

    # 0) 禁控制台下 stdout/stderr 进程内兜底（Eng F2 承重项：nicegui core.stop_and_exit
    #    在 os._exit 前 flush sys.stdout——None 时 AttributeError 使退出永不执行=关窗不死）。
    #    首选 Nuitka --force-stdout-spec（构建旗标，父+子进程同时生效，尖刀已证探针落盘）；
    #    此处 devnull 重定向为规格文件缺失时的二选一保险，守卫断言二者至少其一在位。
    for _std in ("stdout", "stderr"):
        if getattr(sys, _std) is None:
            try:
                setattr(sys, _std, open(os.devnull, "w", encoding="utf-8"))
            except Exception:
                pass

    # 0.5) frozen 态全局兜底钩子（Eng F8）：一处覆盖 webui.main except 路径（loguru
    #      不走 stderr）、预检→bind 端口竞态、asyncio/uvicorn 未处理异常全部——
    #      MessageBox 呈现后退出，杜绝无控制台下的无声死亡。
    if not getattr(sys, "_autolive_excepthook_installed", False):
        def _autolive_hook(t, v, tb):
            try:
                from loguru import logger as _lg
                _lg.error("frozen 致命异常: {}", "".join(traceback.format_exception(t, v, tb)))
            except Exception:
                pass
            try:
                import ctypes
                msg = "".join(traceback.format_exception(t, v, tb))[-1200:]
                ctypes.windll.user32.MessageBoxW(None, msg, "AUTOlive", 0x10)  # MB_ICONERROR
            except Exception:
                pass
            sys.__excepthook__(t, v, tb)
        sys.excepthook = _autolive_hook
        sys._autolive_excepthook_installed = True

    # 1) cwd 归位（快捷方式/双击启动的工作目录漂移）
    if Path.cwd() != base:
        os.chdir(base)

    # 2) PATH 前插 runtime312 子目录（对齐 start_autolive.bat 21-22 行）
    rt = base / "runtime312"
    # ffmpeg\bin 必须先于 Library\bin：ffmpeg 只保留 runtime312\ffmpeg\bin 一份
    for sub in ("", "Scripts", "ffmpeg\\bin", "Library\\bin"):
        p = rt / sub
        if p.is_dir():
            os.environ["PATH"] = str(p) + os.pathsep + os.environ.get("PATH", "")

    # 2.5) 共用引导（零配置复制/NiceGUI 存储/junction/文件日志）——
    #      AUTO-24 起源码链（诊断模式）同跑；frozen 链行为不变
    bootstrap_shared(base)

    # 3) 端口预检（2026-11-27 审查修复 #10）：读 config.json 的 webui.port
    #    再预检——原硬编码 8086 与用户改配置后的实际监听端口脱节（预检白过/
    #    误报）。置于零配置复制之后，首启也能读到 example 携带的端口。
    global WEBUI_PORT
    cfg = base / "config.json"  # 零配置复制已在 bootstrap_shared 完成
    WEBUI_PORT = _resolve_webui_port(cfg)
    # 宽限重试（Eng F1）：重启路径新实例与旧实例 1.0s os._exit 定时存在竞态，端口
    # 短暂占用属预期——约 3s 宽限后再判 fatal（双击与重启两条路径共用此防线）。
    for _attempt in range(4):
        if _tcp_free("127.0.0.1", WEBUI_PORT):
            break
        time.sleep(1.0)
    else:
        _fatal_port(base)

    # 4) NiceGUI script mode 重执行入口重定向（2026-11-23 T1 冒烟修复）：
    #    ui.run 未传 root 时 NiceGUI 每次页面连接 runpy.run_path(sys.argv[0])
    #    重建全局 UI——frozen 下 sys.argv[0]=exe（二进制）必炸 null bytes。
    #    dist 内附带无 bootstrap 的纯入口源文件，重定向后与源码模式同构。
    entry = base / "autolive_entry.py"
    if entry.is_file():
        sys.argv[0] = str(entry)


if __name__ == "__main__":
    # 尖刀 T1 实证：frozen native spawn 子进程重入主模块 __name__=="__parents_main__"，
    # 必须跳过 bootstrap——否则端口预检撞父进程已占端口 → _fatal_port 弹窗拉死窗口。
    # 源码态 import webui（门禁/测试）同样跳过（bootstrap 源码态本就直通，行为等价）。
    bootstrap_frozen()
    # AUTO-24：源码链（诊断模式 runtime312\python.exe webui.py）此前完全无引导
    # （零配置复制/文件日志/存储锚定全缺）；frozen 链的共用步骤已在其
    # bootstrap_frozen 内执行，此处仅补源码链。
    if not _is_frozen():
        bootstrap_shared(Path(__file__).parent.resolve())

# 确保项目根目录在 Python 路径中（源码模式；frozen 下包已内嵌）
project_root = Path(__file__).parent
sys.path.insert(0, str(project_root))

# 导入并运行模块化应用
from frontend.main import AutoliveApp
from utils.my_log import logger

def main():
    """主函数"""
    try:
        app = AutoliveApp()
        app.run()
    except Exception as e:
        logger.error(f"应用程序启动失败: {e}")
        import traceback
        logger.error(traceback.format_exc())
        sys.exit(1)

if __name__ == "__main__":
    main()
