# 01 - GPT-SoVITS 推理模块运行逻辑调查

- **调查日期**：2026-12-18
- **调查范围**：GPT-SoVITS 推理（非训练）链路 —— 引擎运行方式、与主系统协作、进程/资源管理、缓存与资源释放相关代码事实
- **调查方法**：全仓源码静态追踪（只读），关键结论均附 `文件路径:行号`；运行期目录计数为 2026-12-18 实测
- **代码布局**：
  - GSV 运行副本：`apps/gpt-sovits/`（`GPT_SoVITS/` 内层包 + `api_v2.py` + `tools/`），由 `utils/autolive_paths.py:200-203` 解析（`paths.gpt_sovits_root`，config 实配 `D:\AI\AUTOlive\apps\gpt-sovits`）
  - 仓库根 `GPT_SoVITS/` 目录当前仅含 `configs/` 一个子目录（2026-12-18 实测），推理代码不在其中
  - 背景资料：`docs/GSV流式输出参数调查报告-2026-12-18.md`（本报告以代码为准，独立复核）

---

## 一、推理运行方式

### 1.1 两种运行形态与开关

| 形态 | 触发条件 | 进程模型 | 接口协议 |
|---|---|---|---|
| **进程内 inproc（默认，当前生效）** | `config.gpt_sovits.backend` 缺省或 `"inproc"`（`main.py:140-141`） | 与主系统 **同进程**，无子进程、无端口 | Python 函数调用 + 主进程 FastAPI 控制面 |
| 外部 api_v2（`backend="api"`） | 用户显式设置（`main.py:153-154`） | 独立进程，AUTOlive **不拉起不托管**（F11） | HTTP（127.0.0.1:9880） |

- 开关读取与分支：`main.py:140-154`。当前 `config.json` 无 `gpt_sovits.backend` 键 → 走 inproc；`audio_synthesis_type="gpt_sovits"`、`gpt_sovits.stream_reply.enable=true`、`play_audio.out_path="out"`（config.json 实测值）。
- api_v2 形态下主系统只做后台健康探测（`main.py:155-174`，`GET <api_ip_port>/docs` 每 2s 轮询，首次 200 → `mark_ready("gsv")`）。
- **托管构造器 `utils/gpt_sovits_service.py:24-104` 已无任何代码调用点**（全仓 grep 仅剩 `docs/`、`specs/` 文档引用），属退役死代码；其内容为：命令 `paths.gpt_sovits_python api_v2.py -p <port> -a 127.0.0.1 -c <yaml>`（`:54-60`）、就绪后预热 POST `/tts`（`:62-90`）、`ManagedProcess` 封装与 `/docs` 健康探测（`:92-103`）。

### 1.2 inproc 引擎（当前实际推理通路）

- **单例与初始化**：`utils/gpt_sovits_inproc.py:508-527`（`init_engine`/`get_engine`，模块级 `_engine`，注释明示 2026-12-18 双实例已退役）。`main.py:144-151` 在核心进程调 `init_engine(...)` → `engine.start()` 异步加载，并把引擎以鸭子类型注册进 `ServiceRegistry`（`main.py:148-149`），另起 `gsv-warmup` 线程做预热（`main.py:151`）。
- **线程模型**：加载走 `threading.Thread(target=self._load, daemon=True, name="gsv-inproc-load")`（`gpt_sovits_inproc.py:310-311`）；无子进程、无监听端口。
- **状态机**：`uninitialized/loading/ready/error`（`gpt_sovits_inproc.py:44-48`），对胶囊映射 `starting/healthy/red/stopped`（`:98-103`）；状态变更回调 `_set_state`（`:142-151`）。
- **模型加载**：`_load`（`:313-334`）→ `_build_tts`（`:293-299`）→ `_import_tts`（`:215-239`）注入 6 条 `sys.path`（`autolive_paths.gpt_sovits_pythonpath_entries`，`utils/autolive_paths.py:228-237`）并把 `TTS_Config.save_configs` monkeypatch 为 no-op（`:237`）→ `_build_tts_config`（`:172-211`）以 dict 构造 `TTS_Config`（禁止指向上游 yaml，`:209-211`）+ 路径 `isabs+exists` 预检（`:191-196`）。
- **加载的模型**（v2ProPlus 四件套 + SV，`gpt_sovits_inproc.py:324`）：
  - T2S（GPT）权重 `apps/gpt-sovits/GPT_weights_v2ProPlus/wy-e20.ckpt`、SoVITS 权重 `.../SoVITS_weights_v2ProPlus/wy_e10_s1450.pth`（config.json `gpt_sovits.params` 实配）
  - BERT `chinese-roberta-wwm-ext-large`、CNHuBERT `chinese-hubert-base`（缺省注册中心 `models/gpt_sovits/`，`gpt_sovits_inproc.py:164-170`）
  - 上游 `_init_models` 顺序：t2s → vits → bert → cnhuhbert（`apps/gpt-sovits/GPT_SoVITS/TTS_infer_pack/TTS.py:496-503`）；SV 模型在 `init_vits_weights` 内按版本惰性加载（`TTS.py:523-527` → `init_sv_model` `:708-711`）；vocoder 仅 v3/v4（`TTS.py:575-585`、`:639-697`），当前 v2ProPlus 不涉及；超分 AP_BWE 仅 `super_sampling` 时（`TTS.py:698-706`、`:1535`）。
  - 设备/精度：`device=cuda`、`is_half=true`（`gpt_sovits_inproc.py:198-208`，config.json params 实配）。
- **推理接口协议 = 进程内函数调用**：`GptSovitsInproc.synthesize(text, params, out_path, on_chunk)`（`gpt_sovits_inproc.py:395-460`），内部 `self._tts.run({"text": ..., **params})` 生成器逐块消费（`:430-445`），**互斥锁包住整个生成器消费过程**（`:423`，`_lock` 定义于 `:77`）。无 HTTP、无 WebSocket、无跨进程音频传输——音频以**文件路径**返回。
- **控制面 HTTP（挂在主进程 FastAPI，端口 8082）**：`register_tts_routes`（`gpt_sovits_inproc.py:532-593`）提供 `GET /tts/status`（`:539-548`）、`POST /tts/reload`（`:550-556`）、`POST /tts/preview`（`:558-593`）；挂接点 `utils/web_server.py:249-255`；主进程 API 服务器为 uvicorn 跑在 **daemon 线程**（`web_server.py:392-401`），监听 `config.api_ip=127.0.0.1`、`api_port=8082`（config.json 实测）。
- **前端跨进程合成测试**：`POST /tts/synthesize`（`web_server.py:337-359`）→ `audio_synthesis_use_local_config`（`utils/audio/synthesis_manager.py:1320-1357`）。

### 1.3 外部 api_v2 服务器（备用形态，代码事实）

- **入口脚本**：`apps/gpt-sovits/api_v2.py`；参数 `-a/--bind_addr`（默认 `127.0.0.1`）、`-p/--port`（默认 `9880`）、`-c/--tts_config`、`-rt`（realtime_serve 推送地址，默认 `http://127.0.0.1:9881`）（`api_v2.py:222-231`）。
- **进程/线程**：`uvicorn.run(..., workers=1, timeout_keep_alive=5, backlog=2048)`（`api_v2.py:875-888`）——**单进程单 worker**；Windows 下设 `WindowsSelectorEventLoopPolicy`（`:186-187`）。
- **模型加载时机**：模块导入即 `TTS_Config(config_path)` + `TTS(tts_config)`（`:250-253`），随后 CUDA 检测→切 GPU+半精度（`:256-271`）。
- **接口协议**：HTTP。`GET/POST /tts`（`:750-803`、`:833-836`）、`GET /healthz` 内存/队列指标（`:725-739`）、`GET /control?command=restart|exit`（`:742-747`，restart 用 `os.execl` 自重启 `:463-468`）、`GET /set_refer_audio|/set_gpt_weights|/set_sovits_weights`（`:839-872`）。
- **请求/响应契约**：`delivery`（0=返回音频 /1=推送 realtime_serve）、`response_format`（0=wav /1=base64 JSON）、`streaming_mode`（`:560-570`、`:646-711`、响应矩阵 docstring `:56-64`）；`req["return_fragment"] = bool(streaming_mode)`（`:570`）。
- **并发控制**：`InferenceGate` 信号量 `max_active=1` + 有界等待队列 `max_waiting=2`，满则 503 `QUEUE_FULL`（`:295-347`、`:574-580`）；由 `GPT_TTS_MAX_CONCURRENCY`/`GPT_QUEUE_DEPTH` 环境变量控制（`:240-241`）。
- **内存监控**：`MemoryMonitor` 常驻采样（`:203`、`:357-372`），`tracemalloc` 常开（`tools/memory_probe.py:59-69`），`GPT_MEM_WATCHDOG_ACTION=gc|restart`（`:245-246`，restart 需外部监督进程）。
- **配套压测工具**：`apps/gpt-sovits/tools/soak_test.py:1-17`（RSS 有界断言）、`tools/memory_leak_test.py:13-45`（循环打 `/tts` 观察内存）。

---

## 二、与主系统协作流程

### 2.1 调用链（弹幕 → GSV → 播放/数字人）

```
弹幕/LLM/编排产出文案
 → handler 层 my_handle.audio_synthesis_handle        utils/my_handle.py:391-392
   → AudioHandler.audio_synthesis_handle              utils/handlers/audio_handler.py:58-108
     → My_handle.audio.audio_synthesis(data_json)     utils/handlers/audio_handler.py:108
 → SynthesisMixin.audio_synthesis：入队「等待合成消息」 utils/audio/synthesis_manager.py:927-1112
 → 双合成 worker 出队                                  utils/audio/synthesis_manager.py:63-69, 149-158
   → my_play_voice                                    utils/audio/synthesis_manager.py:1360
     → async with _synth_gpu_sem: tts_handle          utils/audio/synthesis_manager.py:1443-1444
       → tts_handle（gpt_sovits 分支）                 utils/audio/synthesis_manager.py:1191-1279
         → my_tts.gpt_sovits_api                      utils/audio_handle/my_tts.py:343-350
           → _gpt_sovits_inproc（参数装配）            utils/audio_handle/my_tts.py:116-205
             → asyncio.to_thread(engine.synthesize)   utils/audio_handle/my_tts.py:245-246 / 253
               → GptSovitsInproc.synthesize（互斥锁）  utils/gpt_sovits_inproc.py:395-460
                 → self._tts.run({...}) 生成器         utils/gpt_sovits_inproc.py:430
                   → 上游 TTS.run                     apps/gpt-sovits/.../TTS_infer_pack/TTS.py:1044
```

- **返回值回传（音频如何传回）**：合成产物落盘为 wav 文件，链上只传**路径字符串**。
  - 非流式：`synthesize` 整段拼接写 `out_path` 并 `return out_path`（`gpt_sovits_inproc.py:446-454`）→ `tts_handle` 写入 `message["result"]["audio_path"]`（`synthesis_manager.py:1290-1294`）→ `my_play_voice` 取 `resp_json["result"]["audio_path"]`（`:1445-1446`）→ `put_to_queue` 组条目入「待播放音频列表」（`:1415-1436`）。
  - 流式（`gpt_sovits.stream_reply.enable=true`，当前实配）：`tts_handle` 注入 `data["_on_segment"]`（`synthesis_manager.py:1256-1277`）→ `_gpt_sovits_inproc` 构造 `_seg_writer`，注入 `merged["return_fragment"]=True`（`my_tts.py:222-242`）→ 每个切分片段独立写 `out/<stem>_seg{i}.wav` 并同步回调 `sink(seg_path, idx)`（`my_tts.py:231-242`）→ sink 内直接 `data_priority_insert("待播放音频列表", entry)`（`synthesis_manager.py:1256-1262`）；返回首段路径（`my_tts.py:247`）。`tts_handle` 用 `segment_paths` 清单标记流式，`my_play_voice` 据此**跳过 put_to_queue 防双播**（`synthesis_manager.py:1295-1298`、`:1468-1480`）。
- **控制面/观测**：`/tts/status` 暴露 `state/error/inferencing/last_synth_ms/last_first_chunk_ms`（`gpt_sovits_inproc.py:539-548`）；`readiness` 键 `"gsv"` 在 `_load` 置 READY 时放行（`gpt_sovits_inproc.py:330-331`），warmup 完成二次幂等置位（`:482-483`）；快模块（定时任务）入口 `wait_ready` 阻塞至就绪或 180s 超时（`utils/readiness.py:36`、`utils/task_scheduler.py:308-320`）。

### 2.2 请求参数（inproc 通道）

- **白名单**：`_INPROC_PARAM_KEYS = (text_lang, ref_audio_path, aux_ref_audio_paths, prompt_text, prompt_lang, text_split_method, speed_factor)`（`my_tts.py:106-109`）——`top_k/top_p/temperature/batch_size/seed/parallel_infer` 等**不透传**，由引擎默认值取（`my_tts.py:101-105` 注释）。
- **装配顺序**：`config.gpt_sovits.params`（事实来源）→ `data` 运行时值（`my_tts.py:148-152`）。语言由 `tts_handle` 映射（自动识别 → `lang_check`；`need_lang` 覆盖，`synthesis_manager.py:1210-1241`）。
- **多参考/ref_free**：`normalize_ref_paths`/`normalize_prompt_texts`/`build_inproc_refs`（`utils/audio_handle/tts_params.py:173-255`），首行=主参考、其余进 `aux_ref_audio_paths`，`ref_free` 在装配层消化为 `prompt_text=""`（`:242-244`）。
- **运行时语速**：`data["speed"]` → `merged["speed_factor"]`（`my_tts.py:189-195`）；随机语速源 `audio_random_speed`（`synthesis_manager.py:1125-1147`）。
- **文本前端**：`apply_text_fixes` 念法纠正（`my_tts.py:201-205`）；多音字改由引擎词典 `多音字.txt` 处理（`my_tts.py:197-200` 注释）。
- **配置热同步**：每次合成入口 mtime 门控重载 config.json（`synthesis_manager.py:39-49`），webui 改参下一条即生效。

### 2.3 超时 / 重试 / 失败降级

| 环节 | 行为 | 证据 |
|---|---|---|
| 引擎加载等待 | loading 态合成请求轮询等待就绪，**上限 300s**，超时抛 `EngineNotReadyError` | `gpt_sovits_inproc.py:371`、`:373-393`、`:415-422` |
| 单次合成本身 | **无超时**（`synthesize` 内只有锁与生成器消费，无 timeout/watchdog） | `gpt_sovits_inproc.py:423-460` |
| `MY_TTS.timeout=60` | 仅用于 `download_audio` HTTP 下载，与 inproc 合成无关 | `my_tts.py:29`、`:70-99` |
| P25 降级重试 | 多参考/ref_free 合成失败 → **降级单参考重试一次**（一次性告警） | `my_tts.py:252-286` |
| 引擎 error/red 态 | 直接 `return None`，提示看胶囊日志手动重载 | `my_tts.py:142-145` |
| 合成失败 | `tts_handle` 捕获 → `result.code=-1`（`synthesis_manager.py:1305-1311`）→ `my_play_voice` 记失败日志 + `alarm_notifier.alarm_error(MODULE_TTS, ...)`（`:1456-1466`），并推进保序闸 `_synth_order_done`（`:1465`） |
| 启动门控超时 | `STARTUP_READY_TIMEOUT_S=180`，超时强制放行一次性告警 | `readiness.py:36`、`:70-95` |
| backend=api 通道 | 后台探测线程循环至 `/docs` 可达（`main.py:159-174`）；api_v2 侧失败契约 `delivery=1` 推送 50s deadline、重试 2 次退避 1s/2s（`api_v2.py:80-85` docstring） |

### 2.4 队列与并发控制

- **两级队列**：`Audio.message_queue`（待合成）与 `voice_tmp_path_queue`（待播放），均为**类属性列表** + `threading.Lock/Condition`（`utils/audio/audio_core.py:43-49`）；入队统一 `data_priority_insert`（`utils/audio/queue_manager.py:1522`）。
- **双 worker 并行合成**：`message_queue_thread` 起 2 个 `_synth_worker`（`synthesis_manager.py:63-69`），空队列 50ms 异步轮询（`:61`、`:86-95`）。worker 线程由 `audio_core.py:86` 以 `threading.Thread(...)`（**未设 daemon**）+ `asyncio.run` 启动。
- **三层并发上限**：
  1. 合成背压门 `synth_gate`（待播放队列深度 ≥ `play_audio.synth_gate_depth`（实配 4）则暂停 pop；`queue_manager.py:1028-1119`、worker 侧 `synthesis_manager.py:149-160`）；
  2. GPU 信号量 `SynthesisMixin._synth_gpu_sem = asyncio.Semaphore(2)`，在 `tts_handle` 调用前获取（`synthesis_manager.py:56`、`:1443-1444`）；
  3. **引擎级互斥锁 `_lock`**：单实例下两 worker 的 GSV 合成被串行化（`gpt_sovits_inproc.py:77`、`:423`；注释见 `synthesis_manager.py:71-74`「双 worker 共用单引擎，合成被互斥锁串行化」）。
- **编组/保序**：全文切分改为编组占位 + `_inline_split` 内联逐段合成（`synthesis_manager.py:1095-1112`、`:258-285`），产段槽位 CAS 串行（同时仅一个编组产段，`:342-433`，300s 心跳接管）；入队保序闸 `_synth_seq_alloc/_synth_order_done/_synth_order_wait`（`queue_manager.py:977-1024`，调用点 `synthesis_manager.py:1420-1435`）。
- **队列满载规则**：等待合成/待播放两队列有满载驱逐与豁免（配对成员、切分组保护等，`queue_manager.py:196-240`、`:503-531`）。

---

## 三、进程调度与管理

### 3.1 拓扑与日志重定向

```
start_autolive.bat（:17-26，runtime312\python.exe webui.py，日志 logs/webui_launcher.log）
  → webui.py / frontend/main.py（NiceGUI 前端，端口 8086）
    → _start_main_system：subprocess.Popen([runtime_python, main.py])，
      stdout/stderr → logs/main.log，CREATE_NO_WINDOW   frontend/main.py:656-698
      （日志句柄保引用防 GC 关闭：:693）
    → 外围：realface_realtime / fastrag 子进程（frontend/main.py:630-654）
    → main.py 核心进程内：GSV inproc 引擎 + FastAPI 8082 + 合成/播放线程
```

- **GSV 推理无独立进程**（inproc）：模型、合成、控制面全部在 `main.py` 进程内（`main.py:140-151`）。前端进程禁止初始化引擎（`gpt_sovits_inproc.py:8-10` 模块头硬约束），否则显存双份。
- **停止链**：`MainApplication.stop` 遍历 `ServiceRegistry` 逐服务 `svc.stop()`（逐服务 try 隔离，`main.py:418-431`）→ 引擎鸭子接口 `stop()` 卸载引用 + `torch.cuda.empty_cache()` + 置 `uninitialized`（`gpt_sovits_inproc.py:117-132`）。注释明示「TTS 引擎内部线程为第三方实现不强杀」（`:120-122`）。
- **启动失败阻断僵尸**：`main()` 的 `finally` 中 `_start_failed` 为真则 `os._exit(1)`（`main.py:499-508`），防止非守护线程（TTS 引擎/观测线程）吊住半死进程。

### 3.2 ManagedProcess 通用托管机制（api_v2 历史路径 / RVC 等现役服务共用）

实现于 `utils/service_orchestrator.py`：

- **拉起**：端口占用探测 + 归因（本系统残留 → 自动 `terminate/kill` 清理重试；外部进程 → `PortConflictError` 三要素）（`:151-192`）；`subprocess.Popen(command, cwd, env, stdout=log_f, stderr=STDOUT, CREATE_NO_WINDOW)`（`:210-219`），**子进程 stdout/stderr 落 `logs/services/<name>.log`**（`:131-133`），日志尾查询 `tail_log`（`:291-301`）。
- **就绪判定**：`start_ready_timeout_s=120s` 轮询健康检查，就绪后 `fail_count=0`、启动监控线程、异步执行 `warmup` 钩子（`:227-249`、`:241-242`、`:251-255`）。
- **监控/重启**：独立监控线程 `svc-monitor-<name>`，30s 周期健康轮询；子进程死亡或健康失败 → `fail_count+1` → 自动 `_auto_restart`（Windows 下 `taskkill /F /T` 树杀后重拉，`:357-373`）；连续失败 ≥ `crash_loop_max=3` → `red` 停止自动重拉（`:375-384`）；`manual_restart` 清零计数（`:284-289`）。
- **回收**：`stop()` 先停监控线程（join 3s），Windows 走 `taskkill /F /T` **树杀**防孤儿（`:257-282`）；监控线程创建幂等（`:320-334`，注释记录曾因无条件重建导致线程增殖）。
- **注册表**：`ServiceRegistry.register` 同名重复注册先停旧实例再覆盖（防孤儿，`:403-417`）。
- **日志/进程收尸**：`frontend/main.py:1860-1895` 四层停止（托管服务 → 外围 → 主系统树 `taskkill /F /T` → psutil 按命令行特征扫孤儿）；`stop_program` 单进程树杀（`:1835-1858`）。**`api_v2.py` 不在收尸标记内**（用户自备进程，F11 不拉起不托管，`frontend/main.py:1906-1911`）。

### 3.3 与 GSV 相关的进程管理现状（客观事实）

- inproc 模式下**没有** GSV 子进程的创建/监控/重启/回收：崩溃自愈靠上游 `TTS.run` 异常路径重置并重载模型（`TTS.py:1439-1484`）；引擎 `error` 态只能由胶囊「重新加载模型」按钮 `manual_restart()` → `switch_model("","")` 恢复（`gpt_sovits_inproc.py:109-115`）。
- `gpt_sovits_service.py`（子进程托管构造）已无调用点，但文件仍在（见 1.1）。
- `start_autolive.bat:40-48` 仍在轮询 **9880 端口**（旧托管 api_v2 端口）判定「GPT-SoVITS 就绪」，inproc 模式下该端口无服务 → 每次启动固定等待 90s 后打印 WARN 再继续（`:61-64`）。

---

## 四、性能调度与资源管理

### 4.1 GPU/CPU 使用策略

- **背景任务（训练/翻唱）准入门**：`utils/gpu_policy.py:99-145` —— 命中「直播运行中 / RealFace 端口 8000 占用 / 空闲显存 < 阈值」任一即拒绝；`vram_reserve_gb=4.0`，**进程内 TTS 引擎就绪时再加 `inproc_tts_reserve_gb=2.0`**（`:117-123`、`:127-136`），理由是同进程内训练 OOM 会拖死 inproc TTS（`:130-133` 注释）。
- **显存查询 fail-closed**：`nvidia-smi` 两次尝试失败 → 返回 -1 → 拒绝准入并告警（`gpu_policy.py:44-66`、`:106-116`）。
- **引擎就绪判定**：`_inproc_engine_ready()` 读 `get_engine().state`（`gpu_policy.py:148-155`，注入点 `main.py:136-139`）。
- **显存归属诊断**：`utils/gpu_probe.py` —— PDH `GPU Process Memory(*)\Local Usage` 按 PID 归属（`:27-101`，Windows WDDM 下 nvidia-smi per-process 显存 N/A 的替代路）、整卡温度（`:117-138`）、双路报告（`:141-152`）。
- **单实例策略的由来**：2026-12-18 D′ 双实例退役——4080S 16G 装不下「GSV 双实例 + fastrag LLM + RealFace + 桌面」→ LLM 推理 OOM（`gpt_sovits_inproc.py:511-517`）；合成并行度回归单实例互斥串行，首响体验由流式分段承担（同处注释、`my_tts.py:135-137`）。
- **CPU**：合成在 `asyncio.to_thread`（默认线程池）执行（`my_tts.py:245-246`、`:253`），事件循环不被阻塞；双 worker 并行语义仅对无锁引擎（edge-tts 等）保留（`synthesis_manager.py:71-74`）。

### 4.2 模型缓存与常驻内存

- **引擎常驻**：`GptSovitsInproc._tts` 长期持有 TTS 实例（`gpt_sovits_inproc.py:80`），模型常驻显存直至 `stop()`/换模。
- **上游 prompt 缓存**：`TTS.prompt_cache`（`TTS.py:479-489`）缓存参考音频语义码/频谱/参考文本特征；`_get_ref_spec` 把参考 `raw_audio` 放到 `device`（GPU）（`TTS.py:811-815`）；多参考 `refer_spec` 列表随 `aux_ref_audio_paths` 变更重建（`TTS.py:1155-1166`）。
- **重采样变换 LRU**：`resample_transform_dict` 上限 `GPT_RESAMPLE_LRU`（默认 8），带锁（`TTS.py:49-71`）。
- **换模 = 实例重建式事务**：新 `TTS` 构建成功才 swap，失败保持旧实例；成功后 `del prev` + `torch.cuda.empty_cache()`（`gpt_sovits_inproc.py:336-366`）。
- **BERT 特征清理**：每次 `get_bert_feature` 前 `_cleanup_bert_cache()`、后 `_cleanup_bert_objects()`（`TextPreprocessor.py:230-249`、`:260-298`，含 3 轮 `gc.collect()+empty_cache()+synchronize()`）。

### 4.3 临时音频文件的创建与清理

| 产物 | 创建 | 清理 |
|---|---|---|
| `out/gpt_sovits_inproc_<ts>.wav`（非流式主文件） | `my_tts.py:207-208`（输出目录 = `play_audio.out_path="out"`，`my_tts.py:37-41`） | **未见运行期删除点**（见 §5-6） |
| `out/<stem>_seg{i}.wav`（流式分段） | `my_tts.py:226-236` | **未见删除点** |
| `out/tmp_<ts>.wav`（播放器转码中间文件） | `builtin_play_center.py:691-694` | 播放终态 `_finish_cleanup` 删除（`:529-541`）；启动清扫遗留 `tmp_*.wav`（`:285-297`） |
| 点歌切片目录 `.../seg_XX.mp3` | `synthesis_manager.py:741-757`、`:834-853` | 末段播完 `rmtree`（`playback_manager.py:252-263`）；超 1h mtime 兜底清扫 `_purge_stale_song_segments`（`synthesis_manager.py:643`、`:700-714`） |
| 伴奏临时 wav | `playback_manager.py:150-151` | finally 删除（`:201-205`） |
| RealFace 推送用临时 wav | `_ensure_wav_riff` 转换产生 | `finally os.remove(wav_path)`（`realface_client.py:437-442`、`:568-573`） |
| `音频输出/inproc_warmup.wav`、`preview_<ts>.wav` | `gpt_sovits_inproc.py:471`、`:588` | 未见删除点 |
| `音频输出/tts-out.txt`（切分结果） | 每次合成**覆写**（`TextPreprocessor.py:76-84`） | 覆写式，不累积 |

- 目录保障：`main.py:142-143` 启动 `os.makedirs("音频输出")`；`builtin_play_center.py:693` 播放前建输出目录。
- **2026-12-18 实测**：`out/` 共 203 个文件、约 74.6 MB，抽样全部为 `gpt_sovits_inproc_*_seg*.wav`（最近写入 15:46）；`音频输出/` 4 个文件。
- 仓库根 `tmp/` 目录未在 utils 合成链中出现（grep 无 `"tmp"` 目录拼接命中）。

### 4.4 显存清理（empty_cache）调用点

| 位置 | 触发时机 |
|---|---|
| `gpt_sovits_inproc.py:126-131` | `stop()` 卸载引擎后 |
| `gpt_sovits_inproc.py:357-362` | 换模 swap 后 |
| `TTS.py:1434-1437` | **每次 `run()` 完成收尾**（`empty_cache + gc.collect`，流式/非流式均执行） |
| `TTS.py:1404-1430` | 非流式分支中间张量清理（`del` 列表 + `empty_cache + synchronize + gc`）——位于 `if not return_fragment:` 块内 |
| `TTS.py:1439-1484` | `run()` 异常路径：yield 静音 → `clear_cache()` → t2s/vits/vocoder `cpu()+del` → `empty_cache()` → 重新 `init_t2s_weights/init_vits_weights` → 重抛 |
| `TTS.py:1489-1500` | `empty_cache()/clear_cache()` 定义（`gc.collect + torch.cuda.empty_cache`） |
| `TextPreprocessor.py:264-269`、`:293-298`、`:333-338` | BERT 特征计算前后/`cleanup()`（含 `synchronize`） |
| `TTS.py:646`、`:667` | vocoder 版本切换时 |
| `realface/realtime_serve/render_loop.py:752`、`:829` 等 | RealFace 服务侧自维护（非 GSV，列此仅作对照） |

---

## 五、缓存 / 资源释放相关代码事实与潜在风险点（客观罗列，不含修复方案）

1. **非流式合成的内存峰值**：`chunks` 列表累积全部音频 → `np.concatenate` 再复制一份（`gpt_sovits_inproc.py:427-449`），长文本合成期间同时持有两份整段 PCM。
2. **流式路径跳过上游中间张量清理**：`TTS.py` 的「立即清理中间张量」块（`:1404-1430`）位于 `if not return_fragment:`（`:1387`）之内，`return_fragment=True` 时该块不执行；仅保留每次收尾的 `empty_cache+gc`（`:1434-1437`）。当前实配 `stream_reply.enable=true` → 生产链常走该分支。
3. **`TTS.run` 异常自愈会重建模型，但引擎状态不回退**：异常路径 `del t2s_model/vits_model` 后重新 `init_*_weights`（`TTS.py:1450-1484`），重载失败仅 `print("模型重置失败")`（`:1481-1482`）；而 `GptSovitsInproc` 的状态只在 `_load`/`switch_model` 变更（`gpt_sovits_inproc.py:313-334`、`:336-366`），合成异常后 `state` 仍为 `ready`（`:455-458` 仅重抛不改状态）——失败后的引擎健康度仅能从日志/`last_synth_ms` 观察。
4. **单次合成无超时**：`synthesize` 的 `with self._lock`（`gpt_sovits_inproc.py:423-460`）没有看门狗；若上游生成器挂起，锁被长期持有，后续所有合成（弹幕链、`/tts/preview` `:588-593`、warmup `:471-478`、换模 `:342-366`）全部排队等待，无超时释放路径。唯一带超时的是加载等待 300s（`:371`）。
5. **`stop()` 不终止第三方线程**：`GptSovitsInproc.stop` 仅置 `_stop_requested`、清引用、`empty_cache`（`gpt_sovits_inproc.py:117-132`），docstring 明示「TTS 引擎内部线程为第三方实现不强杀」（`:120-122`）。
6. **合成产物磁盘只增不减**：`out/` 下 `gpt_sovits_inproc_*.wav` 与 `*_seg*.wav` 无运行期删除点——builtin 播放器只删自己转码的 `tmp_*.wav`（`builtin_play_center.py:529-541`），RealFace 只删转换产生的临时 wav（`realface_client.py:437-442`、`:568-573`），点歌切片的清扫不覆盖 GSV 产物（`synthesis_manager.py:700-714` 按切片目录名过滤）。实测 203 文件/74.6MB（2026-12-18）。
7. **`音频输出/` 下 warmup/preview 产物同样无删除点**（`gpt_sovits_inproc.py:471`、`:588`）；`tts-out.txt` 为覆写不累积（`TextPreprocessor.py:76-84`）。
8. **类级共享容器**：`Audio.message_queue`/`voice_tmp_path_queue` 为类属性列表（`audio_core.py:43-49`）；`QueueMixin` 携带十余张类级 dict —— `_reply_gate_pending/abandoned/active/consume_active/extended/abandoned_long`、`_split_group_active`、`_reply_group_preregistered`、`_llm_inflight`、`_chain_slot`、`_inline_groups_inflight`、`_inline_produce_beat`（`queue_manager.py:196-285`）。多数带 TTL 惰性清扫（`_sweep_reply_gate_stale` `:287-309`；`mark_reply_group_active` 内清扫 `:477-483`；`_mark_split_group_active` 内清扫 `:516-526`；`_chain_slot` 由 worker 循环清理 `synthesis_manager.py:104-131`），`_inline_groups_inflight`/`_inline_produce_beat` 由编组 finally 清除（`synthesis_manager.py:279-280`、`:434-444`）；`_reply_group_preregistered` 由 `_cleanup_preregistered`/abandon 清（`synthesis_manager.py:309-314`、`queue_manager.py:341-343`）。
9. **上游 `prompt_cache` 恒驻**：参考频谱、`raw_audio`（GPU 张量）、`prompt_semantic`、`bert_features` 等长期挂在实例上（`TTS.py:479-489`、`:804-880`），仅在换参考音频/换模时被覆盖。
10. **有界缓存对照**：重采样 LRU 上限 8（`TTS.py:52-70`）、RealFace push 载荷缓存 LRU（`realface_client.py:443-450`）、`resample` 锁保护跨线程（`TTS.py:49`）。
11. **inproc 路径无内存监控**：`MemoryMonitor`/`tracemalloc`/`/healthz` RSS 指标仅存在于 api_v2 进程（`api_v2.py:203`、`:357-372`、`:725-739`；`memory_probe.py:59-69`）；inproc 的 `/tts/status` 只暴露状态与耗时字段（`gpt_sovits_inproc.py:539-548`），主进程无 GSV 内存/显存采样点。
12. **并发结构事实**：2 个合成 worker × `Semaphore(2)` × 引擎单实例互斥锁，实际 GSV 并发 = 1（`synthesis_manager.py:56`、`:63-69`、`:1443-1444`；`gpt_sovits_inproc.py:77`、`:423`）；测试链 `/tts/synthesize`、`/tts/preview`、warmup 与弹幕链共用同一把锁，可互相排队。
13. **启动竞态与门控上限**：加载等待 300s（`gpt_sovits_inproc.py:371`）、启动就绪门控 180s（`readiness.py:36`）、`start_autolive.bat` 对 9880 的 90s 探测（`start_autolive.bat:40-48`）——三处超时口径互不相同。
14. **历史崩点已源码化守卫**：空语种分段 `torch.cat([])` 崩溃守卫移入 fork 源码（`TextPreprocessor.py:55` `_autolive_empty_seg_guard`、`:209-213` 全空段兜底、`:223-229` 空输入守卫）；运行时 monkeypatch 方案已判死并删除（`gpt_sovits_inproc.py:285-291` 注释）。
15. **一次性告警/观测标志（不增长的类级 bool/float）**：`MY_TTS._ref_fallback_warned`、`_legacy_prompt_mismatch_warned`（`my_tts.py:112-114`）、`SynthesisMixin._disk_config_mtime_seen`（`synthesis_manager.py:37`）。
16. **合成 worker 线程非 daemon**：`audio_core.py:86-89` 以 `threading.Thread(...)`（未传 `daemon=True`）+ `asyncio.run` 启动合成/播放两个循环；`main.py:499-508` 注释记录了非守护线程曾吊住进程、需 `os._exit(1)` 阻断的历史。
17. **api_v2 形态下的进程治理缺口（代码事实）**：`backend="api"` 时 AUTOlive 不拉起、不托管、不收尸（`main.py:153-154`、`frontend/main.py:1906-1911`），`gpt_sovits_service.py` 托管构造器无调用点——该形态下进程的存活/重启/日志全部依赖外部配置（api_v2 自身提供 `/control?command=restart` 与 `GPT_MEM_WATCHDOG_ACTION=restart`，`api_v2.py:245-246`、`:463-468`）。
