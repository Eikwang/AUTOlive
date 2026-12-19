"""
主程序入口
模块化重构后的主程序，调用各个功能模块
"""

import os
import sys
import time
import threading
import traceback
from typing import Optional

# cuDNN v8 计划缓存上限（2026-12-19 主进程内存增长根修）：GSV 声码器卷积的输入
# 形状随每句音频长度变化，PyTorch 默认为 10000 个不同形状各缓存一份执行计划
# （每个约 31KB 宿主内存，Python 层不可见）——每句新增 1~4MB、填满前持续增长
# （7.5 小时遥测主进程 +7GB 的来源）。上限调小后离线复测增长归零、合成耗时不变。
# 必须在首次 cuDNN 卷积之前设置；用户已显式设置时尊重用户值。
os.environ.setdefault("TORCH_CUDNN_V8_API_LRU_CACHE_LIMIT", "128")

# 添加项目根目录到Python路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from utils.my_log import logger
from utils.config import Config
from utils.common import Common
from utils.my_handle import My_handle
import utils.my_global as my_global

# 导入各个模块
from utils.web_server import WebServer, get_web_server
from utils.audio_processor import AudioProcessor, get_audio_processor
from utils.conversation_manager import ConversationManager, get_conversation_manager
from utils.input_handler import InputHandler, get_input_handler
from utils.task_scheduler import TaskScheduler, get_task_scheduler


class MainApplication:
    """主应用程序类"""
    
    def __init__(self, config_path: str = "config.json"):
        """
        初始化主应用程序
        
        Args:
            config_path: 配置文件路径
        """
        self.config_path = config_path
        self.config = None
        self.common = None
        self.my_handle = None
        
        # 各个模块实例
        self.web_server = None
        self.audio_processor = None
        self.conversation_manager = None
        self.input_handler = None
        self.task_scheduler = None
        
        # 初始化状态
        self.is_initialized = False
        self.is_running = False
        self._start_failed = False  # 启动失败标志：main() 据此 os._exit 阻断僵尸（2026-11-03）
        
        logger.info("主应用程序初始化开始")
    
    def initialize(self):
        """初始化应用程序"""
        try:
            # 初始化配置
            self.config = Config(self.config_path)
            logger.info(f"配置文件加载完成: {self.config_path}")
            
            # 初始化通用工具（Common 为无参 mixin 工具类——config 由 My_handle 等调用方自持；2026-10-12 修复签名漂移）
            self.common = Common()
            logger.info("通用工具初始化完成")
            
            # 初始化处理器（My_handle.__init__(config_path) 单参——内部自建 Config/Common 单例；2026-10-12 修复签名漂移）
            self.my_handle = My_handle(self.config_path)
            # uc1 根因修复（/autoplan 批准批次切片 2）：danmaku_consumer._dispatch 经
            # utils.my_global.my_handle 取处理器引用——该模块属性从未被赋值，导致
            # 每条弹幕/礼物/入场消息"my_handle 未就绪，信息丢弃"（弹幕不进对话链）。
            from utils import my_global
            my_global.my_handle = self.my_handle
            logger.info("处理器初始化完成")
            
            # 初始化各个模块
            self._init_modules()
            
            self.is_initialized = True
            logger.info("应用程序初始化完成")
            
        except Exception as e:
            logger.error(f"应用程序初始化失败: {traceback.format_exc()}")
            raise
    
    def _init_modules(self):
        """初始化各个功能模块"""
        # 获取平台标识（整合计划 P2-4：启用房间平台优先，平滑替代旧架构单平台选择；
        # TaskScheduler 以此作为定时任务/闲时任务消息的 platform 语境。
        # active 字段已退役（前端添加即启用，写 enabled）——改按 enabled 判定，
        # 否则永远落 "talk" 兜底，房间平台语境断裂）
        try:
            _dl_rooms = (self.config.get("danmaku_listener") or {}).get("rooms", []) or []
        except Exception:
            _dl_rooms = []
        platform = next((str(r.get("platform")) for r in _dl_rooms
                         if isinstance(r, dict) and r.get("enabled")), "")
        if not platform:
            platform = "talk"  # 旧 config.platform 键已退役（P3-3）——定时任务语境缺省聊天模式
        
        # 初始化Web服务器
        self.web_server = get_web_server(self.config, self.my_handle)
        logger.info("Web服务器模块初始化完成")
        
        # 初始化音频处理器
        self.audio_processor = get_audio_processor(self.config, self.my_handle)
        logger.info("音频处理器模块初始化完成")
        
        # 初始化对话管理器
        self.conversation_manager = get_conversation_manager(self.config, self.common, self.my_handle)
        logger.info("对话管理器模块初始化完成")
        
        # 初始化输入处理器
        self.input_handler = get_input_handler(
            self.config,
            on_start_recording=self._on_start_recording,
            on_stop_recording=self._on_stop_recording
        )
        logger.info("输入处理器模块初始化完成")
        
        # 初始化任务调度器
        self.task_scheduler = get_task_scheduler(self.config, self.common, self.my_handle, platform)
        logger.info("任务调度器模块初始化完成")

        # 深化整合 R-5：GPT-SoVITS 推理进程内化（终门 uc1a）
        # backend=inproc（默认）→ 引擎在 main.py 核心进程内初始化（严禁前端进程调用，显存双份+事件循环阻塞）
        # backend=api → 用户自备外部 api_v2（F11：不拉起不托管，UI 文案明示）；api_v2 托管退役
        # RVC/DanmakuListener 仍走 ManagedProcess 托管（不受本次退役影响）
        try:
            from utils.autolive_paths import AutolivePaths
            self.autolive_paths = AutolivePaths(self.config)
            # R-6：直播运行信号接线（运行面近似=弹幕监听托管健康态；远优于既有恒 False）
            from utils import gpu_policy
            gpu_policy.set_live_flag_source(
                lambda: getattr(self.danmaku_svc, "state", "") == "healthy"
                if getattr(self, "danmaku_svc", None) else False)
            backend = (self.config.get("gpt_sovits", "backend") or "inproc")
            if backend == "inproc":
                # TextPreprocessor 全局副作用落点（Eng P2-3）：cwd=AUTOlive 根
                os.makedirs("音频输出", exist_ok=True)
                from utils.gpt_sovits_inproc import init_engine
                self.gsv_engine = init_engine(self.config, self.autolive_paths)
                self.gsv_engine.start()  # 异步加载（胶囊 loading 态，不阻塞启动）
                # R-5：引擎鸭子接入胶囊区（ManagedProcess 接口，audio_player builtin 先例同款）
                from utils.service_orchestrator import ServiceRegistry
                ServiceRegistry.instance().register(self.gsv_engine)
                logger.info("GPT-SoVITS 进程内引擎初始化已启动（异步加载，backend=inproc）")
                threading.Thread(target=self.gsv_engine.warmup, name="gsv-warmup", daemon=True).start()
            else:
                logger.info("gpt_sovits.backend=api：使用用户自备外部 api_v2（"
                            f"{self.config.get('gpt_sovits', 'api_ip_port')}），AUTOlive 不拉起不托管")
                # 启动就绪门控（2026-11-19 批次）：外部 api_v2 通道后台健康探测——
                # 首次探测成功 → mark_ready("gsv")（快模块线程/弹幕延迟连接的
                # wait_ready 等待点）。api_v2 不拉起不托管（F11），就绪时刻未知；
                # 探测循环直至可达（wait_ready 侧 STARTUP_READY_TIMEOUT_S 超时兜底）。
                def _probe_gsv_api_ready(cfg):
                    import urllib.request as _urllib
                    from utils.readiness import mark_ready
                    _base = str(cfg.get("gpt_sovits", "api_ip_port")
                                or "http://127.0.0.1:9880").rstrip("/")
                    while True:
                        try:
                            with _urllib.urlopen(f"{_base}/docs", timeout=3) as _resp:
                                if _resp.status == 200:
                                    mark_ready("gsv")
                                    return
                        except Exception:
                            pass
                        time.sleep(2.0)
                threading.Thread(target=_probe_gsv_api_ready, args=(self.config,),
                                 name="gsv-api-ready-probe", daemon=True).start()
            # RVC 变声服务（P2-1）：控制面常驻，音频流按需经前端启停。
            # 2026-10-30 变声独立化（用户裁决）：rvc_vc.enabled（二级菜单「变声」
            # 开关，enable_paths.svc 映射）=true 时启动系统同时启动变声；false 不启动。
            # 且变声服务可由前端进程独立托管（进入前端即拉起）——拉起前探活防双实例。
            from utils.rvc_service import (build_rvc_vc_service, rvc_vc_alive,
                                           auto_start_stream)
            if bool(self.config.get("rvc_vc", "enabled")):
                # 2026-11-07 修复（用户实测）：开关语义=**执行变声功能**，
                # "已在线"不再跳过——服务在线但流停着=变声未执行（探活只证进程
                # 不证流）。两分支统一走 auto_start_stream（幂等：流在跑跳过）。
                def _stream_with_alarm(when: str):
                    try:
                        auto_start_stream(self.config)
                    except Exception as stream_err:
                        from utils.alarm_notifier import alarm_error, MODULE_VOICE_CHANGE
                        alarm_error(MODULE_VOICE_CHANGE,
                                    f"变声自动开流失败（{when}）：{stream_err}",
                                    fix_hint="进入变声页手动点「启动变声」；常见原因=保存的设备已拔出/无模型")
                if rvc_vc_alive(self.config, self.autolive_paths):
                    logger.info("RVC 变声服务已在线——开关语义=执行变声，直接开流")
                    threading.Thread(target=_stream_with_alarm, args=("服务已在线",),
                                     name="svc-stream-rvc-vc", daemon=True).start()
                else:
                    rvc_svc = build_rvc_vc_service(self.config, self.autolive_paths)
                    if rvc_svc is not None:
                        def _boot_and_stream():
                            if not rvc_svc.start():
                                from utils.alarm_notifier import alarm_error, MODULE_VOICE_CHANGE
                                alarm_error(MODULE_VOICE_CHANGE,
                                            "变声服务拉起失败（rvc_vc.enabled=true）",
                                            fix_hint="查看 logs/services/rvc-vc.log；进入变声页可手动重试")
                                return
                            _stream_with_alarm("服务拉起后")
                        threading.Thread(target=_boot_and_stream, name="svc-start-rvc-vc", daemon=True).start()
                        logger.info("RVC 变声拉起+自动开流已后台启动（rvc_vc.enabled=true）")
            else:
                logger.info("rvc_vc.enabled=false：启动系统不同时启动变声（变声页仍可配置）")
            # DanmakuListener 弹幕监听（整合计划第二阶段·进程内化）：enabled=true 时进程内启动
            from utils.danmaku_consumer import build_danmaku_listener_service
            self.danmaku_svc = build_danmaku_listener_service(self.config)
            if self.danmaku_svc is not None:
                threading.Thread(target=self.danmaku_svc.start, name="svc-start-danmaku", daemon=True).start()
                logger.info("DanmakuListener 托管服务拉起已后台启动")
            # RealFace 数字人就绪探测（2026-11-19 启动就绪门控批次）：启用时后台轮询
            # realtime_serve /status，首次成功 → mark_ready("realface")（快模块线程/
            # 弹幕延迟连接的门控等待点）。realtime_serve 由前端 start_programs 拉起、
            # RealFace 客户端为 HTTP 通道（无长连）——"连接成功"=首次探测成功。
            try:
                from utils.realface_realtime.helpers import is_realface_active
                if is_realface_active(self.config):
                    _realface_client = getattr(self.my_handle.audio, "realface_client", None)
                    if _realface_client is not None:
                        def _probe_realface_ready(client):
                            from utils.readiness import mark_ready
                            while True:
                                try:
                                    if client.get_status():
                                        mark_ready("realface")
                                        return
                                except Exception:
                                    pass
                                time.sleep(2.0)
                        threading.Thread(target=_probe_realface_ready, args=(_realface_client,),
                                         name="realface-ready-probe", daemon=True).start()
                        logger.info("RealFace 就绪探测已后台启动（就绪前弹幕连接/快模块任务被门控延后）")
            except Exception:
                logger.error(f"RealFace 就绪探测装配失败（不阻断主程序）: {traceback.format_exc()}")
        except Exception:
            logger.error(f"托管服务初始化失败（不阻断主程序）: {traceback.format_exc()}")
    
    def send_chat_message(self, msg_type: str, content: str) -> bool:
        """聊天页按钮统一发送。

        POST core /send（webui /send 同构 payload）——reread/reread_top_priority
        走 reread_handle（手动直通，999 链路），comment 走弹幕链
        （chat_source=chatbox）。
        Returns: 是否成功（失败 notify 由调用方承接）。
        """
        import json as _json
        import urllib.request as _urllib
        cfg = self.config._config
        main_api_ip = "127.0.0.1" if cfg.get("api_ip") == "0.0.0.0" else cfg.get("api_ip", "127.0.0.1")
        main_api_port = cfg.get("api_port", 8000)
        url = f'http://{main_api_ip}:{main_api_port}/send'
        payload = {"type": msg_type, "data": {
            "username": cfg.get("talk", {}).get("username", "主人"),
            "content": content, "chat_source": "chatbox"}}
        try:
            req = _urllib.Request(url, data=_json.dumps(payload).encode('utf-8'),
                                  headers={'Content-Type': 'application/json'})
            with _urllib.urlopen(req, timeout=10) as resp:
                _ = _json.loads(resp.read().decode('utf-8'))
            return True
        except Exception as e:
            logger.error(f"[t10] 发送失败（{msg_type}）：{e}")
            return False

    def _on_start_recording(self):
        """开始录音的回调函数

        流式识别（2026-10-25 方案A）：need_lang=zh 且开关未关闭时创建
        流式会话，录音线程边录边喂（on_chunk=session.feed）；会话不可用
        则置 None，停止回调回退整段转写。
        """
        logger.info("开始录音回调触发")
        self._stream_session = None
        if self.audio_processor:
            from utils.asr_engine import create_streaming_session
            self._stream_session = create_streaming_session(self.config)
            if self._stream_session:
                logger.info("[t10] 流式识别已启用（边说边转写）")
            self.audio_processor.start_recording_thread(
                on_chunk=self._stream_session.feed if self._stream_session else None)

    def _on_stop_recording(self):
        """停止录音的回调函数——T10 语音对话链接通（2026-10-24）：停止后串接
        ASR→对话链（录音 wav → 文字 → conversation_manager.talk_handle →
        LLM/TTS/聊天记录 voice 标记全链复用）。

        流式识别（2026-10-25 方案A）：存在流式会话时直接 final() 取文本
        （说话期间已增量转写，无需写盘+整段推理）；无会话回退整段链。
        """
        logger.info("停止录音回调触发")
        if self.audio_processor:
            self.audio_processor.stop_recording()
        session = getattr(self, "_stream_session", None)
        self._stream_session = None
        if self.conversation_manager:
            if session is not None:
                text = session.final()
                if text:
                    logger.info(f"[t10] 流式语音识别结果：{text}")
                    self.conversation_manager.talk_handle(text)
                else:
                    logger.info("[t10] 流式语音识别无文字输出，本次忽略")
            else:
                wav_path = getattr(self.audio_processor, "last_recording_path", "")
                if wav_path:
                    from utils.asr_engine import transcribe
                    text = transcribe(wav_path, self.config)
                    if text:
                        logger.info(f"[t10] 语音识别结果：{text}")
                        self.conversation_manager.talk_handle(text)
                    else:
                        logger.info("[t10] 语音识别无文字输出，本次忽略")
        if self.conversation_manager:
            self.conversation_manager.stop_do_listen_and_comment_thread_event.set()
    
    def start(self):
        """启动应用程序"""
        if not self.is_initialized:
            self._start_failed = True
            logger.error("应用程序未初始化，无法启动")
            return
        
        try:
            self.is_running = True
            
            # 启动Web服务器
            api_port = self.config.get("api_port") or 8000
            web_port = self.config.get("web_port") or 8080
            self.web_server.start_all(api_port, web_port)
            logger.info(f"Web服务器已启动，API端口: {api_port}, Web端口: {web_port}")
            
            # 启动任务调度器
            self.task_scheduler.start_all()
            logger.info("任务调度器已启动")

            # T4 启动期冒烟自检（/autoplan main-20261031-201249 终门批准批次）：
            # 词表可达/曲源目录/词库桥/串口引用/优先级覆盖——只 warn 不阻断，
            # 后台线程延迟 3s 跑一次（对齐 webui 退役键告知的启动模式）
            _smoke_cfg = self.config
            def _run_startup_smoke():
                try:
                    from utils.startup_smoke import run_startup_smoke
                    run_startup_smoke(_smoke_cfg)
                except Exception:
                    pass  # 冒烟失败绝不阻断启动
            # 2026-11-03 根因修复：threading.Timer 不接受 name kwarg（签名仅
            # interval/function/args/kwargs）——原写法 TypeError 致 start() 整体
            # 失败→主线程结束→futures 全局 _shutdown 置位→进程滞留半死状态
            # （fastrag/GSV 全挂，见 main() os._exit 兜底注释）。Timer 是 Thread
            # 子类：name 于创建后赋值；daemon 化使冒烟线程不阻止进程退出。
            _smoke_timer = threading.Timer(3.0, _run_startup_smoke)
            _smoke_timer.name = "startup-smoke"
            _smoke_timer.daemon = True
            _smoke_timer.start()

            # 启动输入监听
            if self.config.get("talk", "key_listener_enable"):
                self.input_handler.start_listening()
                logger.info("输入监听已启动")
            
            # 是否启用直接运行对话
            if self.config.get("talk", "direct_run_talk"):
                logger.info("直接运行对话模式已启用")
                self.conversation_manager.direct_run_talk()
            
            logger.info("应用程序启动完成")
            
            # 主线程保持运行
            self._main_loop()
            
        except Exception as e:
            self._start_failed = True
            logger.error(f"应用程序启动失败: {traceback.format_exc()}")
            self.stop()
    
    def _main_loop(self):
        """主循环"""
        try:
            while self.is_running:
                time.sleep(1)
                
                # 这里可以添加主循环的逻辑
                # 比如监控各个模块的状态
                
        except KeyboardInterrupt:
            logger.info("收到中断信号，正在停止...")
        except Exception as e:
            logger.error(f"主循环异常: {traceback.format_exc()}")
        finally:
            self.stop()
    
    def stop(self):
        """停止应用程序"""
        logger.info("正在停止应用程序...")
        
        self.is_running = False
        
        # 停止各个模块
        if self.task_scheduler:
            self.task_scheduler.stop_all()
        
        if self.input_handler:
            self.input_handler.stop_listening()
        
        if self.conversation_manager:
            self.conversation_manager.stop_all()
        
        if self.web_server:
            self.web_server.stop_all()

        # 停止托管服务（P1-1）：优雅 terminate→kill，状态条随 ServiceRegistry 清空
        # 2026-11-03：逐服务隔离 try——原整循环单 try 曾被单服务 stop 异常
        # （GptSovitsInproc 无 stop 的 AttributeError）打断，其后服务全部不停
        try:
            from utils.service_orchestrator import ServiceRegistry
            for svc in ServiceRegistry.instance().all():
                try:
                    svc.stop()
                except Exception:
                    logger.error(
                        f"托管服务 {getattr(svc, 'name', type(svc).__name__)} 停止异常: "
                        f"{traceback.format_exc()}")
        except Exception:
            logger.error(f"托管服务停止异常: {traceback.format_exc()}")

        # DanmakuListener 进程内托管关停（整合计划 P1-1：stop_all future 等待→停循环→join）
        danmaku_svc = getattr(self, "danmaku_svc", None)
        if danmaku_svc is not None:
            try:
                danmaku_svc.stop()
            except Exception:
                logger.error("DanmakuListener 关停异常", exc_info=True)

        logger.info("应用程序已停止")
    
    def get_status(self) -> dict:
        """
        获取应用程序状态
        
        Returns:
            dict: 应用程序状态信息
        """
        status = {
            "is_initialized": self.is_initialized,
            "is_running": self.is_running,
            "config_path": self.config_path,
        }
        
        if self.web_server:
            status["web_server"] = "running" if self.web_server else "stopped"
        
        if self.audio_processor:
            status["audio_processor"] = self.audio_processor.get_audio_devices()
        
        if self.conversation_manager:
            status["conversation_manager"] = self.conversation_manager.get_talk_status()
        
        if self.input_handler:
            status["input_handler"] = self.input_handler.get_key_config()
        
        if self.task_scheduler:
            status["task_scheduler"] = self.task_scheduler.get_task_status()
        
        return status


def main():
    """主函数"""
    # 配置文件路径
    config_path = "config.json"
    
    # 检查配置文件是否存在
    if not os.path.exists(config_path):
        logger.error(f"配置文件不存在: {config_path}")
        return

    # 内存诊断（AUTOLIVE_MEM_DIAG=1 / system.mem_diag）：须在引擎等重模块加载前启动追踪
    from utils.mem_diag import maybe_start
    maybe_start(config_path)

    # 创建主应用程序
    app = MainApplication(config_path)
    
    try:
        # 初始化应用程序
        app.initialize()
        
        # 启动应用程序
        app.start()
        
    except Exception as e:
        logger.error(f"应用程序运行失败: {traceback.format_exc()}")
        app.stop()
        sys.exit(1)
    finally:
        # 半死状态阻断（2026-11-03）：启动失败路径 start() 内部吞异常并 stop() 后
        # 正常返回——主线程随 main() 结束会置 concurrent.futures 全局 _shutdown，
        # 进程若被任一非守护线程（TTS 引擎/观测线程等）吊住不退出，将滞留
        # "uvicorn 仍在收单表观运行中、但所有线程池提交永久失败（cannot schedule
        # new futures after interpreter shutdown）"状态——本轮 fastrag(LLM)/
        # GPT-SoVITS(TTS) 全挂的次生根源。启动失败必须显式退出进程让 webui
        # 检测并可重启；正常 Ctrl+C 退出不受影响（_start_failed 仅启动异常/
        # 未初始化两条路径置位）。
        if getattr(app, "_start_failed", False):
            os._exit(1)


if __name__ == "__main__":
    # 打印启动信息
    print("""
    欢迎使用 AUTO-live 直播助手
    系统正在启动中...
    """)
    
    main()
