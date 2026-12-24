# 03 · realface 数字人推理模块（realtime_serve）运行逻辑调查

> 调查范围：`realface/realtime_serve/`（推理服务）、`utils/realface_realtime/`（主系统侧客户端/素材）、`realface/pytorch_gaze_redirection/`、`realface/face_sr/`、`models/realface/`、`frontend/main.py`（拉起与看门狗）。
> 所有结论以**当前代码**为准，逐条附 `文件路径:行号`。文档背景参考 `docs/realface-stutter-fix-report.md`、`docs/审查报告-长直播卡顿根因与不重启方案.md`，但行号与行为均按当前工作区复核。

---

## 一、推理运行方式

### 1.1 进程模型：两个独立进程 + 一个共享内存环

系统侧共拉起 **3 类进程**，全部由 webui（frontend）托管：

| 进程 | 命令 | cwd | 日志 | 证据 |
|---|---|---|---|---|
| 推理服务（重点） | `<runtime312>/python.exe -m realtime_serve.main --character-dir <tuber/角色> --target-fps 25 --buffer-frames 16 --preroll-frames 8 --face-repair adaptive --gaze-correction adaptive --gaze-convergence 0.05 --segments auto --canvas-w/h --host 127.0.0.1 --port <port>` | `realface/` 运行副本根 | `log/realface_realtime.log` | `frontend/main.py:849-921`、`frontend/main.py:957-969` |
| 摄像头守护（L3） | `<runtime312>/python.exe -m realtime_serve.camera_daemon --ring-name autolive_cam_ring` | `realface/` | `log/realface_cam_daemon.log` | `frontend/main.py:927-951` |
| 主系统（消费方） | `<runtime312>/python.exe main.py` | 仓库根 | `log/main.log` | `frontend/main.py:688-692` |

- 拉起开关双检：`visual_body=="realface_realtime"` 且 `realface_realtime.enable`，否则直接跳过 —— `frontend/main.py:718`；同源判定函数 `utils/realface_realtime/helpers.py:14-29`。
- 端口：优先 8000；`probe_identity()` 用 `GET /status` 是否含 `available_segments` 判占用者身份，身份是 realtime_serve 则幂等跳过，是其他服务则 `find_free_port()` 向后扫描到 8100 —— `frontend/main.py:806-824`、`utils/realface_realtime/runtime.py:61-94`。实际端口写 `data/realface_runtime.json`（`runtime.py:44-54`），全部消费方经 `resolve_api_base()` 解析（`runtime.py:97-110`），客户端侧有 60s TTL 缓存（`utils/realface_realtime/realface_client.py:59`、`:245-260`）。
- 服务端启动参数默认值：`--port 8000`、`--host 127.0.0.1`、`--buffer-frames 16`、`--preroll-frames 8`、`--target-fps 25`、`--face-repair/--gaze-correction` 默认 **off**（`realface/realtime_serve/main.py:82-212`、`:524-530`），但 webui 默认以 `adaptive` 启动二者（`frontend/config/settings.py:386-387`、`frontend/main.py:858-863`）。
- 进程启动后 `main()` 走：解析参数 → `_set_timer_resolution(True)` 把 Windows 定时器精度设为 1ms（`main.py:59-67`、`:555`）→ 构造 `RealtimeService`（`main.py:573`）→ `create_api_app`（`:580`）→ `service.start()`（`:583`）→ 阻塞 `uvicorn.run(api_app, host, port)`（`:607-610`）。
- 关闭：SIGINT → `service.stop()`（`main.py:586-591`）。

### 1.2 进程内线程清单（推理服务）

| 线程 | 作用 | 证据 |
|---|---|---|
| uvicorn 事件循环 + FastAPI 线程池 | HTTP 控制面；端点全部是同步 `def`（跑在线程池，不阻塞事件循环） | `realface/realtime_serve/api/app.py:5-7`、`:151` 起 |
| `render-loop`（daemon） | 产帧主循环 `_run` | `render_loop.py:1556-1557`、`:1775` |
| `render-watchdog`（daemon） | 产帧/显示心跳看门狗 | `render_loop.py:1561-1564` |
| `render-slowstack`（daemon，`REALFACE_SLOW_STACK` 默认开） | 单帧 >50ms 抓渲染线程栈 | `render_loop.py:1566-1570`、`:1572-1601` |
| `output-streamer`（daemon） | 唯一输出节拍钟（消费 FrameBuffer → 摄像头 + 音频） | `output_buffer.py:552-560` |
| BatchPreloader 后台线程 | 每批 100 帧的素材滑窗加载 | `sequence_frame_pack.py:452-462` |
| 解码线程池（常驻，4 worker） | `cv2.imread` 并行解码 | `sequence_frame_pack.py:107`、`:183-185` |
| PrefetchLoader worker（单飞） | 段切换 batch0 预取 | `sequence_frame_pack.py:701-830` |
| `realface-payload-prep`（主系统侧，daemon） | 音频载荷预编码 | `realface_client.py:422-423` |
| `realface-stream-fill`（daemon，短命） | immediate 流式激活的剩余口型块续推 | `render_loop.py:2482-2483` |
| `push_full` 处理线程（每次 HTTP 请求新建，daemon） | 整句音频 → Audio2Lip 推理 | `service.py:417-420` |
| GpuTelemetry daemon | nvidia-smi 轮询（≥30s 节流） | `render_loop.py:71-96`、`:1196-1202` |
| sounddevice 回调线程 | 声卡输出 | `audio_player.py:75-86` |

### 1.3 GPU 上下文与加载的模型

全部推理钉在 **单卡 cuda:0**：

- `ModelManager(device='cuda')` —— `realface/realtime_serve/main.py:316-321`；CUDA 不可用直接 `RuntimeError`（`models.py:91-92`）。
- cudnn.benchmark 显式关闭（历史 autotune 单形状 6-19s）、TF32 打开 —— `models.py:100-105`。

| 模型 | 用途 | 权重 | 加载/推理证据 |
|---|---|---|---|
| **Audio2Lip**（口型） | mel → 20 维口型系数，固定 batch 128 | 角色包 `checkpoint/audio2lip.pt`（`sequence_frame_pack.py:1540-1556`） | `models.py:107-119`、`infer_lip models.py:248-263` |
| **Generator**（画面生成） | 256×256 裁剪 + 口型系数 → 渲染帧 | 角色包 `checkpoint/new.pt` | `models.py:121-133`；**CUDA Graph 捕获** `models.py:142-210`（`REALFACE_FORCE_EAGER=1` 跳过，`:156-161`）；replay `models.py:288-295` |
| **GazeCorrector**（眼神修正） | 64×64 眼部 GAN 重绘 + 原生眼贴回 | `realtime_serve/weights/current_model.ckpt`（`config.py:24`） | 构造 `gaze_correction.py:86-92`；`try_capture_graph` `main.py:365-366`、`gaze_correction.py:557-593` |
| **FaceRepair / GPEN**（面部修复） | ONNX Runtime IOBinding 零拷贝 256 修复 | `realtime_serve/weights/facefix256.onnx`（`config.py:27`） | 构造 `face_repair.py:42-149`；warmup 3 次 `:173-193`；`repair_gpu :210-237` |
| AudioProcessor | PCM→mel、静音裁剪、起音 ramp | 无权重 | `render_loop.py:2079`、`:2048-2097` |
| 预计算素材 | orifra/count/metadata/facemark/gaze_data | 角色包四件套 | `sequence_frame_pack.py:1018-1091` |

**关于 s3fd / GFPGAN / face_sr**：
- `models/realface/s3fd/*.pth`、`models/realface/GFPGAN/*` 在实时推理链路中**没有引用**；`face_sr`/GFPGAN 只被离线演示脚本 `realface/demo_EDTalk_A.py:188-189` 使用（`--face_sr` 可选参数 `:245`）。
- 实时链路的"人脸检测"是**预处理期**完成的：素材发布时以子进程跑 `data_preprocess/data_preprocess_for_train/crop_head_video.py`（`utils/realface_realtime/materials.py:560-581`），运行期只读 `facemark` 关键点数组；运行期无 s3fd、无 dlib（`gaze_correction.py:20-21` 注明 "dlib never runs in the realtime loop"）。
- ORT CUDA EP 参数：`('CUDAExecutionProvider', {device_id:0, arena_extend_strategy:'kSameAsRequested', gpu_mem_limit:512MB})` —— `face_repair.py:79-87`；EP 未激活时 `repair_available=False` 锁存（`:110-121`）并整段跳过修复（`:182-193`、`render_loop.py:3058-3060`）。

### 1.4 接口协议（三条通道）

1. **控制/音频：HTTP（FastAPI + uvicorn），仅回环 127.0.0.1**，可选 Bearer token（`api/app.py:112-118`、`main.py:200-220`）。端点（`api/app.py`）：
   - `POST /audio/push`（`:151`）、`POST /audio/push_full`（`:160`）——唯一有效整句通道（`utils/realface_realtime/__init__.py:9`）
   - `POST /output/pause` `/output/resume`（`:176`、`:185`）
   - `POST /segment/switch` `/segment/schedule` `/segment/add` `/segment/remove`（`:197`、`:211`、`:263`、`:277`）
   - `POST /gaze/params` `/repair/params` `/lip/params`（`:227`、`:243`、`:253`）
   - `GET /status`（`:294`）
   - 音频载荷 = base64 的 16kHz 单声道 int16 PCM，上限 10MB（`api/app.py:27`、`:123-133`）。
2. **画面：共享内存 ring（`multiprocessing.shared_memory`）**，非 HTTP、非 WebSocket：
   - 写端 `FrameRingWriter`（推理进程内，`main.py:402-411` 接线，`REALFACE_CAM_DAEMON` 默认 1）
   - 布局 `[4KB header][slot0][slot1]`，双槽交替写、读端永不撕裂；槽按 2560×2560×3 ≈ 19.7MB 固定分配，总约 40MB（`frame_ring.py:33-57`）
   - header 含 `frame_seq / write_slot / width/height / heartbeat / shutdown / generation`（`frame_ring.py:34`、`:122-127`）
   - 读端 `camera_daemon` 轮询 `frame_seq`，无新帧（心跳 >5s 或 shutdown）则**重发上一帧**（`camera_daemon.py:97-120`）
   - 下游 `pyvirtualcam`（backend 显式 `unitycapture`，`camera_daemon.py:28-31`）→ UnityCapture 虚拟摄像头 → OBS。
   - 旧模式（`REALFACE_CAM_DAEMON=0`）退回进程内 `UnityCaptureSender`（`main.py:412-419`、`unity_capture.py:29-80`）。
3. **主系统侧不接收画面**：只读 `/status` 计数（`output_frames`、`buffer_depth`、`seg_*`），见 `realface_client.py:805-822`。

---

## 二、与主系统协作流程

### 2.1 调用链（音频 → 口型 → 画面 → 声音）

```
TTS/歌曲切片 wav 落盘
  → synthesis_manager 入队时 prepare() 后台预编码（realface_client.py:405-455；utils/audio/synthesis_manager.py:1378-1387）
  → playback_manager 播放循环 await realface_client.push_full(path)（utils/audio/playback_manager.py:2041）
      ① 单飞行句阻塞 _wait_flight_complete（realface_client.py:475、:510-511）
      ② POST /audio/push_full（realface_client.py:512-517）
  → api/app.py push_audio_full → service.push_full_audio（api/app.py:160-168；service.py:407-423）
      新建线程 → render_loop.process_full_audio(pcm, immediate)
  → render_loop：静音裁剪/起音 ramp/尾静音/mel（_prepare_segment 2048-2097）
      → Audio2Lip 分块推理（_infer_segment 2115-2147，每块 125 帧、块间 sleep 4ms）
      → _activate_segment 装载（2149-2255）或存 pending（process_full_audio 2298-2332）
  → 渲染线程 _process_frame（2727-3124）：
      取口型系数+640 采样音频块（_next_lip_frame 2516-2568）
      → Generator（CUDA graph）→ GazeCorrector → FaceRepair(GPEN/ORT) → blend贴回 → 画布合成
      → FrameBuffer.put（带 meta，3110-3116）
  → OutputStreamer 25fps 消费（output_buffer.py:717-848）：
      显示帧 → sender=FrameRingWriter.send → 共享内存 → camera_daemon → 虚拟摄像头
      同 tick _topup_audio → AudioPlayer（声卡）（output_buffer.py:776-793、:637-706）
```

客户端创建点：`utils/audio/audio_core.py:153-155` + `register_client`（`realface_client.py:991-993`）。

**画面输出分辨率（显示画面设定，2026-12-24 批次补注，AUTO-10 调查定案）**：
虚拟摄像头设备分辨率=**实际出帧尺寸**（daemon 首帧开摄像头，随 header w/h 变化重开，
`camera_daemon.py:68-91`——无独立"摄像头分辨率"配置）。统一画布政策下出帧恒画布
尺寸=『画面设置-虚拟摄像头』「显示画面」预设（横屏/竖屏 × 1080P/2K 四组合，
`realface_realtime.canvas_w/canvas_h`，缺省 1280×720 历史行为，数字人服务重启生效）；
素材 contain 等比缩放+空白背景填充（`canvas_compositor.py:contain_frame`）。合成层
旁路（构造失败占位/自动旁路）经 `fit_fallback` 保底仍适配画布尺寸，设备分辨率不漂移
（`render_loop._composite_out` 分支）；显式 `--no-composite` 仍原生直出（设备分辨率=
调度首段素材原生尺寸——wy 素材以竖屏为主，此即历史上"启动时有时竖屏"的路径之一；
另一路径=消费端 OBS 保持旧协商格式的滤镜 letterbox 显示，`unity_capture.py:8-14`）。

### 2.2 音画同步机制（帧锁定，无墙钟）

核心设计：**音频位置 ≡ 显示帧位置 ≡ 口型位置**，音频永远等口型，绝不反向（`output_buffer.py:11-19`、`render_loop.py:1141-1148`）。

1. **切块**：`samples_per_frame = 16000 // target_fps = 640`（40ms），整句 PCM 预切成 `chunks[T]`，随帧 `meta` 一起入队 —— `render_loop.py:2089-2096`、`:2788-2790`。
2. **消费节拍**：`OutputStreamer` 是唯一节拍钟，`next_t += interval`，落后时 catch-up 上限 2×（`BACKFILL_MAX_MULTIPLIER`，`output_buffer.py:385`、`:757-770`），尾部 busy-wait 精确定时（`:769-770`）。
3. **显示时推音频**：每 tick 先 `_topup_audio()` 从 `AudioPreBuffer` FIFO 取未来 K 帧（默认 `audio_prebuf_frames=3`，`config.py:31-35`）提前推给 player 垫底；`audio_start` 触发 `player.reset()`（`output_buffer.py:637-706`、`:700-701`）。
4. **音频预缓冲 FIFO**：容量 = `buffer_frames + audio_prebuf_frames + 4`，与帧缓冲同步背压（`main.py:376-379`）；渲染侧每帧 `audio_prebuffer.put(meta, timeout=0.04)`（`render_loop.py:2818-2822`）。
5. **段首直推（默认关）**：`REALFACE_PRIME_BOUNDARY=1` 才在段激活瞬间直推首 K 帧（`render_loop.py:2238-2245`；`output_buffer.py:598-635` 注明代价=声领先口型 ~1 帧；连续流只推 1 帧 `:620`）。
6. **hold 语义**：口型推理落后时该帧不推进、不分配音频块，音频等口型（`render_loop.py:2554-2557`、`:2765-2774`）；同时向 DAC 推静音保活防断流（`:2769-2774`、`:2793-2808`）。
7. **声卡**：sounddevice `OutputStream`，`blocksize = 16000 × block_ms/1000`，`block_ms` 默认 20（`REALFACE_AUDIO_BLOCK_MS` 可调 40，`main.py:429-436`、`audio_player.py:75-86`）；回调缓冲不足时**补零**并计数（`audio_player.py:186-192`）。
8. **DAC 延迟**：回调里以 EMA 估算 `output_latency_s`（`audio_player.py:165-175`），但当前帧锁定方案不依赖它（`:18-20` 注明旧墙钟方案已废弃）。
9. **客户端完成判定**（决定下一句何时推）：
   - 最短飞行 = 上句时长 × `FLIGHT_MARGIN=0.6`（`realface_client.py:45`）
   - 轮询 `/status` 间隔 0.05s，上限 `max(1.0, duration×1.0)`（`:48-49`、`:311-312`）
   - 精确判定：`seg_id ≥ 期望段 ∧ produced ≥ seg_total ∧ displayed ≥ produced`（`:340-349`）
   - `pending_early`（零间隙提前推）**默认关闭**（`:220-243`、`:350-365`）
   - 超时强制放行（fail-open），并打飞行等待告警 + `record_drop('realface_flight_wait')`（`:373-401`）
   - `wait_last_push_displayed()` 复用同一判定，供编排等待"显示完成"回执（`:959-975`；调用 `playback_manager.py:2140`）
10. **段完成度计数**：`_seg_chunk_total`（激活时 `T - tail_frames`）、`_seg_chunk_produced`（产帧）、`_seg_displayed`（显示，带 `seg_id` 归属过滤）—— `render_loop.py:2217-2218`、`:2791-2792`；`output_buffer.py:482-516`。

### 2.3 超时 / 重试 / 降级

| 场景 | 行为 | 证据 |
|---|---|---|
| `GET /status` | timeout 3s，失败返回 `{}` | `realface_client.py:279-290` |
| `POST /audio/push_full` | timeout `max(30, duration+30)`s | `realface_client.py:508` |
| 推送失败 | `failure_count++`、`last_error` 记录、`alarm_error`（60s 模块级冷却），**不重试不抛异常** | `realface_client.py:553-567`、`:717-723` |
| 首次失败 | 额外记"直播将无数字人口型（音频已跳过本地播放）" | `realface_client.py:565-566` |
| 控制面调用（pause/resume/switch/lip/repair/gaze/schedule） | 全部 try/except → `{"ok": False}` 降级，不阻塞主链 | `realface_client.py:781-948` |
| `/output/pause` 成功体无 `ok` 键 | 归一 `ok=True`（曾导致永不 resume 的回归修复） | `realface_client.py:793-800`、`:835-838` |
| 打断闭嘴 | `flush_silence()` 同通道推 0.2s 静音触发服务端 flush 替换 | `realface_client.py:727-779` |
| enable 关断 | push 入口现读 `visual_body`+`enable` 双键，关断即跳过新发送 | `realface_client.py:262-272`、`:482-485` |
| 服务端 HTTP 语义错误 | `NotFoundError/ValidationError/NotEnabledError` → 404/400/409，其余 503 | `api/app.py:135-145` |
| 服务端单帧异常 | 计数 + 限频打印，`≥750` 次（约 30s）停止产帧线程 | `render_loop.py:1796-1811` |
| 服务端素材窗口 miss | 音频不消费、静音保活、重发上一帧（连续 ≥8 后纯静音拍） | `render_loop.py:2848-2895` |
| 客户端健康消费 | 每句飞行期消费一次 `/status`：`degrade_state` 变化→两级告警、`underruns` 增速→观测、`generator_graph` 一次性校验、`pristine_rate_high` 布尔位转发 | `realface_client.py:575-715` |

### 2.4 素材管理（materials.py）与推理端协作

- 发布：后台单飞线程 `_publish_worker`（`materials.py:495-499`）→ 暂存区 `data/realface_materials/<seg>`（`:158-160`，发布前 `shutil.rmtree` 清残留 `:536-537`）→ 子进程预处理 `crop_head_video.py`（`:560-581`）或桩四件套（`:583-597`）→ move 到角色包 `tuber/{角色}`（`:624-637`）→ 写 sidecar 元数据（`:653-678`）→ **服务在跑则 `POST /segment/add` 热上线**（`:686-703`）。
- 删除：`POST /segment/remove` 热卸载（失败也继续删盘，`:826-833`）→ 删盘四件套与暂存目录（`:839-860`）。
- 服务端 `add_segment` 为惰性注册 + 校验四件套，不自动进播放调度（`service.py:352-364`、`sequence_frame_pack.py:1218-1238`）；`remove_segment` 拒绝当前渲染段/调度引用（`service.py:366-393`、`sequence_frame_pack.py:1240-1260`）。

---

## 三、进程调度与管理与卡顿恢复

### 3.1 启动期保护

- 解释器四级链解析（`runtime.py:117-127`）；角色包 `new.pt`/`audio2lip.pt` 缺口预检（`frontend/main.py:783-797`）；训练进行中跳过拉起（`:759-769`）；虚拟摄像头未装则 UAC 自动安装（`:738-756`）。
- 启动宽限：`STARTUP_TIMEOUT_S=120s`（实测就绪约 23s），句柄登记后 `/status` 未监听**不算死亡**（`frontend/main.py:1187-1194`、`:1250-1258`）。

### 3.2 服务端看门狗（进程内）

- **渲染心跳看门狗**（独立线程，`render_loop.py:1627-1703`）：每 5s 采样 `_produced_cycles`，启动豁免 30s，连续 2 次（≥10s）无增量 → `_watchdog_kill` → 打印全线程 Python 栈 + faulthandler（`:1743-1772`）→ `os._exit(52)` 自杀（`:1773`）。
- 同窗还采样 `output_streamer.output_frames`，渲染活着但显示线程冻结（且非 paused）同样自杀（`render_loop.py:1682-1701`）。
- 恢复链：`camera_daemon` 心跳超时转重发（观众侧"口型静止"而非掉线）→ webui 死亡重拉（`render_loop.py:1736-1738`、`camera_daemon.py:97-106`）。
- kill switch：`REALFACE_RENDER_WATCHDOG=0`（`render_loop.py:1650-1651`）。
- **慢帧栈采样**：单帧 >50ms 抓渲染线程栈，限每 2s 一条（`render_loop.py:1572-1601`）。
- **状态打印**：每 5s 一行 FPS/缓冲/underruns/gzoff/fmis/pbd/fbd/ors/aund/afifo/cuda/gpu/degrade/maint + 分位耗时（`render_loop.py:1825-1964`）。

### 3.3 webui 侧看门狗与自动恢复（`frontend/main.py`）

- 调度线程 **15s tick**：`_realface_restart_scheduler_loop`（`frontend/main.py:1531-1561`），内含资源快照（webui RSS 每 60s、显存归属每 5min，`:1543-1556`）。
- `_realface_persistent_tick`（`:1311-1529`）挂三类触发源：
  1. **persistent**：服务端 `degrade_state=='persistent'` → 决策 `_realface_persistent_decision`（`:1140-1176`，无空闲门、成功冷却 1800s、失败冷却 1800s、连败 3 次 halted）。
  2. **死亡重拉**：句柄在场 + 进程已死（`poll()` 退出）或启动卡死 → 决策 `_realface_circuit_decision`（`:1196-1270`），死亡节流 120s（`:1185`）、死亡连击上限 3 → halted 转人工（`:1186`、`:1444-1468`）。
  3. **underrun 熔断**：30min 窗 underrun 增速 ≥1500/h（`UNDERRUN_RATE_RESTART`，`:1182`；最小 span 600s `:1184`）→ 重启（`:1381-1399`、`:1266-1267`）。kill switch `REALFACE_UNDERRUN_RESTART=0`（`:1342-1347`）。
- 执行 `_realface_idle_restart`（`:1073-1132`）：句柄在场先 `terminate`/`taskkill /F /T`（`:1104-1110`）→ 资源泄漏归属快照（webui RSS + PDH 显存 top8，`:1113-1125`）→ 幂等重拉；进程已死则跳过终止直接重拉（`:1097-1103`）；无句柄保守放弃并 `alarm_error`（`:1083-1095`）。
- 空闲自愈重启（T3）：`restart_interval_s` 默认 21600（`settings.py:396`），要求超时 + 无活跃语音段 + 60s 无推送（`_realface_restart_decision :977-1002`）。
- GPEN CUDA EP 事故边沿告警（15s tick 常驻，覆盖零推送盲区）：`_realface_check_repair_ep :1272-1309`。
- 日志：`log/realface_realtime.log`（服务端全 print，`frontend/main.py:957-963`）；告警提示看门狗自杀段为 `WATCHDOG`（`:1463-1466`）。

### 3.4 停止与收尸

- `stop_programs` 五层：托管服务 → `realface_realtime`/`fastrag` → `main` 树 → psutil 孤儿收尸（命令行含仓库根 + `realtime_serve`/`rvc_adapter.py`/`fastrag`）→ 停止后 GPU 显存快照（`frontend/main.py:1860-1903`、`:1905-1932`）。
- `stop_program` 用 `taskkill /F /T /PID`（`:1835-1858`）。
- 注意：②层只停 `realface_realtime` 与 `fastrag` 两个键（`:1887`），**`realface_cam_daemon` 不在该列表**，其回收依赖④层命令行特征收尸（命令行含 `realtime_serve.camera_daemon`，命中 `:1914` 的 `realtime_serve` 标记）。

### 3.5 卡顿恢复逻辑（服务端）

1. **显示侧欠载**：`frame_buffer.get(timeout=0.01)` 拿不到帧 → `underruns++` → 推静音保活（FIFO 也空时）→ 优先发闭口 idle 帧，否则重发 `_last_sent`（`output_buffer.py:809-847`）。
2. **素材 miss**：`peek_frame_ready` 失败 → 不消费音频 chunk、静音 meta 入 FIFO、重发上一帧（连续 <8），`≥8` 后纯静音拍（`render_loop.py:2853-2895`）；单帧磁盘桥 `_bridge_cache` 兜底（`sequence_frame_pack.py:896-900`、`:1343-1373`）。
3. **劣化检测器** `DegradationDetector`（`render_loop.py:170-938`）：5s tick 采样 gen 耗时/缓冲深度/pristine 增速/underrun 增速 → `normal/degraded/persistent` 三态（`:589-648`），参数经 `REALFACE_DEGRADE_*` 注入（`from_env :922-938`）。
4. **帧边界周期维护** `maybe_maintain`（`:655-813`）：默认每 1200s（`REALFACE_MAINTAIN_INTERVAL_S`）在缓冲深度达标的帧边界执行 `torch.cuda.synchronize() + empty_cache()`，每 3 次加 `gc.collect()`（`:750-767`）；深度门分档（0-2 永不 / normal ≥6 / degraded 浅门 ≥3，`:697-718`）、推理在途顺延（`:719-723`）、空转跳过（reserved 未变且无漂移，`:730-743`）、预算门 80ms（`:773-790`）、灰带维护（normal 态 depth 5-6，`:815-860`）。
5. **allocator 注入**：拉起时 `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True,garbage_collection_threshold:0.8`（`frontend/main.py:896-902`）。

---

## 四、性能调度与资源管理（帧率 / 队列 / 背压）

### 4.1 帧率控制

- `--target-fps` **只控输出节拍，不控产帧**：渲染线程"跑多快算多快"（`main.py:8-13`、`:82-87`）。
- 输出节拍：`OutputStreamer` 25fps；落后时 catch-up 上限 `interval/2.0`（`output_buffer.py:385`、`:763-766`）。
- camera_daemon 独立节拍，catch-up 上限 4×（`camera_daemon.py:58-62`）。
- 降帧机制（buffer<4 持续 2s 跳帧）**已默认禁用**，仅保留观测方法（`render_loop.py:1787-1794`、`:3206-3238`）。

### 4.2 队列与容量

| 队列 | 容量 | 证据 |
|---|---|---|
| `FrameBuffer`（帧+meta 环形） | `buffer_frames=16`（可配 1-300），预分配槽位、flush 保留 reserve≤5 | `config.py:29`、`output_buffer.py:41-73`、`main.py:371-374` |
| `AudioPreBuffer`（音频 meta FIFO） | `buffer_frames + audio_prebuf_frames + 4` | `main.py:376-379`、`output_buffer.py:311-360` |
| preroll | `preroll_frames=8`（段激活时 re-arm 到 1） | `config.py:30`、`render_loop.py:2194`、`output_buffer.py:472-480` |
| AudioPlayer 软件缓冲 | 超 4s 强制截断保尾 1s（自愈） | `audio_player.py:111-121` |
| 素材滑窗 | 2 批 × `BATCH_SIZE=100`（约 2×1.1GB orifra + 2×79MB GPU crop + 2×19.6MB pristine） | `sequence_frame_pack.py:91-97`、`:134-144` |
| 音频推送载荷缓存（主系统） | LRU 4 条（约 20MB） | `realface_client.py:34-36`、`:448-450` |
| 计时直方图 | 每段 240 样本 | `render_loop.py:1319-1336`、`:3253-3255` |

### 4.3 背压（backpressure）

1. **客户端 → 服务端**：单飞行句阻塞式背压（`_push_lock` + `_wait_flight_complete`），不丢台词（`realface_client.py:461-464`、`:475`）。
2. **服务端产帧 → 帧缓冲**：`FrameBuffer.put` 满载原为阻塞，现统一 `timeout=0.04`，超时丢帧并计 `fbd`（`render_loop.py:3098-3116`、`:2944-2950`）。
3. **产帧 → 音频预缓冲**：`audio_prebuffer.put(..., timeout=0.04)`，满载丢弃计 `pbd`（`render_loop.py:2813-2822`）——注释明载此处曾是无 timeout 永久死锁点。
4. **显示侧泄压**：player 缓冲已达目标但 FIFO 已满时**强制继续消费**（`output_buffer.py:673-681`）。
5. **声卡侧自愈**：软件缓冲 >4s 截断（`audio_player.py:111-121`）。
6. **暂停**：`_paused` 冻结消费，产线 put 阻塞即天然背压（`output_buffer.py:420-425`、`:723-727`）。
7. **素材供给**：渲染线程 `wait_for_frame(timeout=0.06)` 有限等待 + 后台预取链（`sequence_frame_pack.py:1281-1323`、`render_loop.py:2824-2846`）。

### 4.4 GPU 缓存 / torch 缓存清理

- 周期 `empty_cache`（B 层）见 3.5-4；执行点在渲染线程帧边界，携带耗时/释放量记录（`render_loop.py:746-806`）。
- 维护观测字段全部暴露在 `/status`：`maintain_count/skips/defers/last/shallow_*`（`render_loop.py:903-915`）。
- 显存观测：`/status` 暴露 `alloc_retries / allocated_mb / reserved_mb`（`service.py:480-491`）、`rss_mb / threads / gc_counts`（`:493-504`）、`gpu_telemetry`（`:474-477`）。
- ORT arena 独立于 torch：`gpu_mem_limit=512MB` + `kSameAsRequested`（`face_repair.py:40`、`:84-85`），`torch.cuda.empty_cache()` 不覆盖 ORT 侧。
- CUDA Graph：Generator（`models.py:142-210`）与 Gaze（`gaze_correction.py:557-593`）各捕获一次；失败态 `failed` 显式暴露（`models.py:66-70`、`service.py:509-518`），`REALFACE_FORCE_EAGER=1` 强制 eager（`models.py:156-161`、`gaze_correction.py:562-566`）。
- H2D 传输分块 10 帧/次（约 8MB），避免 79MB 突发抢占 PCIe（`sequence_frame_pack.py:108-111`、`:571-578`）。

---

## 五、缓存与资源释放相关代码事实 + 与已知症状对应的风险点

> 以下均为**客观代码行为描述**，不含修复建议。

### 5.1 缓存 / 资源清单与释放路径

| # | 结构 | 释放/淘汰路径 | 是否只增不减 | 证据 |
|---|---|---|---|---|
| C1 | `CharacterDataPack._segment_cache`（每段 metadata/facemark/gaze_data/文件列表） | **仅** `remove_segment` 时 `pop`；`switch_segment` 不淘汰任何段 | 随段数单调增长，直到显式卸载 | 不淘汰：`sequence_frame_pack.py:1156-1165`；pop：`:1256-1257` |
| C2 | `/status` 段元数据懒加载 | 无 | `service.get_status()` 每次遍历所有段调 `segment_info`，对未加载段触发 `_load_segment`，首次轮询后全部段常驻 | `service.py:621-627`；`sequence_frame_pack.py:1205-1208`、`:1078-1087` |
| C3 | BatchPreloader 双槽缓冲 | 段切换 `_reset_locked` 整体置 `None`（释放旧引用） | 有界（2 批） | `sequence_frame_pack.py:419-431` |
| C4 | 单帧磁盘桥 `_bridge_cache` | 覆盖写 | 单槽有界 | `sequence_frame_pack.py:899-900`、`:1346-1373` |
| C5 | PrefetchLoader `_PrefetchData` | `pop`/`cancel`/`_stale` | 单飞有界 | `sequence_frame_pack.py:748-777` |
| C6 | `_resolution_cache` | 仅 `remove_segment` pop | 随段数增长 | `sequence_frame_pack.py:908`、`:1257` |
| C7 | DegradationDetector 各滑窗 deque、`_baseline_samples` | `_expire` 按时间过期；基线缓冲**上限 60000** | 有界 | `render_loop.py:231-235`、`:319-327`、`:435-439` |
| C8 | 计时直方图 `_timings` | 超 240 弹出 | 有界 | `render_loop.py:3253-3255` |
| C9 | 主系统 `_payload_cache` | LRU 上限 4；push 成功即 `pop` | 有界 | `realface_client.py:448-450`、`:526-527` |
| C10 | AudioPlayer `_buffer` | 播放消费；超 4s 截断；`reset()` 清空（underrun 计数**不随段清零**） | 有界 | `audio_player.py:111-121`、`:133-138` |
| C11 | 临时转码 wav `{name}_realface.wav` | `finally` 中 `os.remove` | 有清理 | `realface_client.py:568-573`、`:437-442` |
| C12 | 素材暂存区 `data/realface_materials/<seg>` | 发布前 `rmtree`、删除素材时 `rmtree`；段背景图**故意保留在暂存区** | 每段一份，按需清理 | `materials.py:536-537`、`:643-647`、`:860` |
| C13 | 离线探针输出 `realtime_serve/gaze_crop_probe_out/`、`gaze_probe_out` | **代码中无清理逻辑** | 落盘即留存（当前目录残留 9 个 jpg + `report.md`） | `gaze_crop_probe.py:136`、`gaze_quality_probe.py:83` |
| C14 | `realface/test_data/_probe_frames/` | 仓库内**无任何代码引用**（全仓 grep 无匹配），当前目录内无文件 | 孤儿目录 | 目录存在；`grep _probe_frames` 全仓 0 命中 |
| C15 | 解码线程池 / 各 daemon 线程 | 常驻（`close()` 仅在服务停止时调 `BatchPreloader.close`） | 有界常驻 | `sequence_frame_pack.py:183-185`、`:409-417`；`service.py:155-169` |
| C16 | 共享内存 ring（约 40MB） | 守护进程长驻持有，推理进程 attach/close 只释放引用 | 常驻不释放 | `frame_ring.py:78-99`、`:173-186` |
| C17 | webui `my_subprocesses` 句柄、`_realface_r4_state`（含 `underrun_samples` 30min 窗） | 停止时 `del`；样本按 cutoff `pop(0)` | 有界 | `frontend/main.py:1856`、`:1384-1388` |

**长播泄漏相关的既有观测代码**（说明该问题已被代码承认）：
- `frontend/main.py:1540-1556`：15s tick 内每 60s 打 webui RSS、每 5min 打 PDH 显存归属，注释记 "2026-12-17 泄漏主诉：内存 10→18GB/显存 10→14GB"。
- `frontend/main.py:1113-1125`：每次自动重拉终止旧进程后打 webui RSS + 显存 top8 归属快照。
- `frontend/main.py:1182`：underrun 重启阈值 500→1500 的注释记 "同步消减重拉链的资源累积（泄漏 12-17 主诉）"。
- `frontend/main.py:896-902`：allocator 配置注入注释记 "长直播累积劣化/碎片"。

### 5.2 与已知症状对应的代码事实

#### 症状 A：画面卡顿

| 事实 | 证据 |
|---|---|
| 素材窗口 miss → 该帧重发上一帧；连续 ≥8 次后改为纯静音拍（画面静止） | `render_loop.py:2853-2895` |
| 段切换/预取未就绪会产生 miss 窗口（`fmiswhy` 分桶观测存在） | `render_loop.py:2857-2861`、`:1927-1938`；`sequence_frame_pack.py:246-266` |
| 显示侧欠载（underrun）→ 重发 `_last_sent` 上一帧（画面迟滞） | `output_buffer.py:809-847` |
| adaptive 门控下缓冲深度不足即**跳过面部修复**（`REPAIR_MIN_BUFFER=6`），该帧无修复直出 | `render_loop.py:1042-1046`、`:3153-3168`、`:3058-3060` |
| ORT 串行锁 0.06s 超时 → 跳过 repair（`ors` 计数） | `render_loop.py:3062-3074` |
| `repair_available` 构造期锁存：CUDA EP 未激活则永久跳过修复路径 | `face_repair.py:110-147`、`render_loop.py:3058-3060` |
| IOBinding 连续 3 次失败 → `_inline_dead` **本进程永久停用修复** | `face_repair.py:239-257` |
| 单帧 >50ms / 产帧停滞 ≥10s → 看门狗自杀 `os._exit(52)`，恢复链中断约 30s | `render_loop.py:1572-1601`、`:1678-1680`、`:1773`；`frontend/main.py:1487-1490` |
| 帧缓冲满载丢帧 `fbd`（显示侧消费停滞时） | `render_loop.py:3098-3116` |

#### 症状 B：声音卡顿 / 撕裂

| 事实 | 证据 |
|---|---|
| 声卡回调缓冲不足 → **补零**（代码注释明写"这就是可听的撕裂/咔哒"），计数 `underrun_callbacks/zero_samples` | `audio_player.py:186-192`、`:142-156` |
| 音频预缓冲 FIFO 满载 → 产帧侧丢弃该帧音频块（`pbd`），产生 40ms 缺口 | `render_loop.py:2813-2822` |
| FIFO 排空（段间/idle/hold 窗口）→ 低水位时推静音保活，否则不推 | `output_buffer.py:683-697`、`:813-825` |
| 默认 `audio_prebuf_frames=3`（120ms）偏薄，代码注释记"句首/streaming fill/生产间隙 >120ms 声卡即补零撕裂"，可用 `REALFACE_AUDIO_PREBUF_FRAMES` 覆盖（0-12） | `main.py:443-454`、`config.py:31-35` |
| `block_ms` 默认 20，注释记本机 Realtek/WASAPI 下 20ms 抖动大（std 3.4ms）、40ms 极稳，可用 `REALFACE_AUDIO_BLOCK_MS` A/B | `main.py:429-436` |
| 段切换 flush 会丢弃未播放的语音帧（`flush_for_new_audio`），计数与诊断打印在位 | `output_buffer.py:246-283`；`render_loop.py:3371-3395` |
| 客户端轮询超时**强制放行** → 下一次 push 触发服务端 flush 替换 → 上句尾可能被截（代码注释自述该因果） | `realface_client.py:50-55`、`:373-375` |
| `pending_early` 关闭后靠 `displayed>=produced` 才放行，代价是段间约一帧 preroll 停顿 | `realface_client.py:220-243`、`:344-349` |
| 音频积压 >4s 截断（丢弃积压头部），可听效果为跳变 | `audio_player.py:111-121` |

#### 症状 C：音画撕裂 / 不同步

| 事实 | 证据 |
|---|---|
| 同步模型为"音频随显示帧走"，DAC 延迟 ≤~40ms 是设计余量 | `output_buffer.py:14-19`、`service.py:669-674` |
| topup 提前推未来 K 帧 → 抖动恢复期"口型短暂冻结但音频连续"（代码自述取舍） | `output_buffer.py:637-646` |
| `REALFACE_PRIME_BOUNDARY=1` 时段首直推 K 帧会造成**声领先口型 ~1 帧**（默认关） | `output_buffer.py:606-612`；`render_loop.py:2238-2245` |
| hold 帧（推理落后）不推进口型但推静音 → 画面口型停、声音继续 | `render_loop.py:2554-2557`、`:2765-2774` |
| 显示序时钟依赖 `_flushed_frames` 记账；flush 必须在帧头执行否则体态前跳 | `render_loop.py:1094-1119`、`:3343-3351` |
| `reset_seg_displayed` 与 flush 的竞态曾导致 displayed 虚高 → 提前推段 → 丢尾音（现有延迟 reset + `seg_id` 归属双保险） | `render_loop.py:2231-2237`；`output_buffer.py:482-516` |

#### 症状 D：眼神修正失败

| 事实 | 证据 |
|---|---|
| 默认以 `adaptive` 启动 → 深度 < `REALFACE_GAZE_MIN_BUFFER`（默认 4）时 `generate=False`，只贴**原生眼**不生成（`gzoff` 计数） | `settings.py:387`；`render_loop.py:3170-3204`、`:3014-3018` |
| 段首宽限 `_gaze_grace`：flush 后 150 帧内强制放行，宽限耗尽回落深度门 | `render_loop.py:3321-3324`、`:3192-3197`、`:1296-1312` |
| 眨眼（EAR 状态机）/检测失败（state=2 或 NaN）→ 该帧不生成，ori 模式只贴原生眼 | `gaze_correction.py:352-405`、`:41-49` |
| `correct()` 内部异常 → 返回未修改 canvas，计 `error_skips`（只打首帧栈） | `gaze_correction.py:241-250` |
| 严格域守卫：形状/设备/NaN/值域任一不符即抛 → 降级 | `gaze_correction.py:256-272` |
| `gaze_data` 缺失或长度不匹配 → 回落实时 landmark 数学（噪声更大） | `sequence_frame_pack.py:1038-1051`、`:959-975` |
| 眼区必须进入 paste-back mask 才能到达最终帧（`eyes_enabled` 联动 mask epoch 失效重算） | `compositor.py:353-379`；`sequence_frame_pack.py:937-952` |
| pristine 眼源窗口 miss → `pristine_fallback` 现场提取并计数（`pristine_rate_high` 告警位） | `sequence_frame_pack.py:977-997`；`render_loop.py:350-367` |
| gaze 与推线并发：`_gpu_render_lock` 默认已退役为 no-op（`REALFACE_GPU_SERIALIZE` 默认 0） | `render_loop.py:1227-1248` |

#### 症状 E：面部修复失败

| 事实 | 证据 |
|---|---|
| `repair_available` 为构造期一次性锁存；CUDA EP 未激活（如 CPU 版 onnxruntime 覆盖）→ 修复整进程跳过，只留 ERROR 日志/告警 | `face_repair.py:110-147`；`main.py:333-340` |
| `REALFACE_REPAIR_STRICT=1` 时构造期直接抛错交死亡重拉链 | `main.py:336-339`；`face_repair.py:142-145` |
| adaptive 模式深度 <6 不修复 | `render_loop.py:3153-3168` |
| `_ort_lock` 忙超时 0.06s → 该帧直出未修复（`ors` 计数持续增长=推线持锁密集） | `render_loop.py:3062-3074`、`:1901-1906` |
| IOBinding 瞬态失败 → 限速 10s 重试、连续 3 次本进程永久停用 | `face_repair.py:38-39`、`:239-257` |
| EP 健康四字段暴露在 `/status`（`repair_provider/repair_available/ep_state/gpu_inline_failed`），前端 15s tick 做事故边沿告警 | `service.py:582-588`；`frontend/main.py:1272-1309` |

#### 症状 F：内存 / 显存泄漏（长时间运行）

| 事实 | 证据 |
|---|---|
| `_segment_cache` 只在显式 `remove_segment` 时淘汰；`switch_segment` 不淘汰其他段 | `sequence_frame_pack.py:1156-1165`、`:1256-1257` |
| `/status` 每次轮询都会把**所有段**的 metadata/facemark/gaze_data 懒加载进内存且不释放 | `service.py:621-627`；`sequence_frame_pack.py:1205-1208` |
| 素材滑窗双槽常驻：约 2×1.1GB（orifra）+ 2×79MB（GPU crop）+ 2×19.6MB（pristine）+ mask/facemark 列表 | `sequence_frame_pack.py:91-97`、`:134-144` |
| GPU 侧仅靠每 1200s 的 `empty_cache` 维护，且受深度门/在途门/空转跳过/预算门多重拦截（正常态 depth<6 或 reserved 未变即跳过） | `render_loop.py:691-743`、`:655-689` |
| `gc.collect()` 每 3 次维护才执行一次，且浅门（degraded 态）跳过 gc；单次超 80ms 本进程停用 gc | `render_loop.py:762-772` |
| ORT 独立 CUDA arena（512MB 上限）不被 `torch.cuda.empty_cache()` 覆盖 | `face_repair.py:40`、`:84-85` |
| 长播累积劣化的兜底是"看门狗自杀 + 自动重拉"，中断约 30s；`persistent` 自动恢复默认启用、失败连击 3 次转人工 | `frontend/main.py:1487-1490`、`:1140-1176`；`settings.py:411` |
| 重拉链本身带来资源累积（代码注释明记），并因此上调 underrun 阈值 500→1500/h | `frontend/main.py:297-301`、`:1182` |
| webui 主进程侧也在做泄漏观测（RSS 每 60s、显存归属每 5min、重拉时快照） | `frontend/main.py:1540-1556`、`:1113-1125` |
| 一次性进程重启的显存/内存回收依赖进程退出（`os._exit(52)` 不做任何清理） | `render_loop.py:1705-1710`、`:1773` |
| 离线探针输出目录无清理逻辑，长期累积落盘文件 | `gaze_crop_probe.py:136`、`gaze_quality_probe.py:83` |

### 5.3 关键 kill switch / 环境变量索引

| 变量 | 作用 | 证据 |
|---|---|---|
| `REALFACE_CAM_DAEMON`（默认 1） | 共享内存 ring + 守护进程 / 内嵌摄像头 | `frontend/main.py:927-928`、`main.py:402` |
| `REALFACE_RENDER_WATCHDOG`（默认 1） | 渲染看门狗 | `render_loop.py:1650` |
| `REALFACE_UNDERRUN_RESTART`（默认 1） | 死亡重拉 + underrun 熔断 | `frontend/main.py:1344` |
| `REALFACE_FORCE_EAGER` | 跳过 CUDA Graph 捕获 | `models.py:157`、`gaze_correction.py:563` |
| `REALFACE_GPU_SERIALIZE`（默认 0，已退役） | 渲染/推线 GPU 段全串行锁 | `render_loop.py:1244-1248` |
| `REALFACE_REPAIR_SERIALIZE`（默认 1） | ORT repair 与 infer_lip 互斥锁 | `render_loop.py:1254-1257` |
| `REALFACE_MISS_RESEND`（默认 1） | 素材 miss 重发（0=旧磁盘回退） | `sequence_frame_pack.py:1271-1276` |
| `REALFACE_DECODE_WORKERS`（默认 4） | 解码线程数 | `sequence_frame_pack.py:107` |
| `REALFACE_BATCH_TIMING` / `REALFACE_SLOW_STACK`（默认 1） | 批次计时 / 慢帧栈 | `sequence_frame_pack.py:117`、`render_loop.py:1215` |
| `REALFACE_AUDIO_BLOCK_MS`（默认 20）/ `REALFACE_AUDIO_PREBUF_FRAMES`（默认 3） | 声卡块 / 垫底帧数 | `main.py:432`、`:447-454` |
| `REALFACE_MAINTAIN_INTERVAL_S`（默认 1200）、`REALFACE_DEGRADE_*`、`REALFACE_GAZE_MIN_BUFFER`（默认 4） | 维护/劣化/视线门参数 | `render_loop.py:922-938`、`:1312`；`frontend/main.py:881-918` |
| `PYTORCH_CUDA_ALLOC_CONF`（拉起时 override） | expandable_segments + gc 阈值 | `frontend/main.py:896-902` |
| `REALFACE_PRIME_BOUNDARY` / `REALFACE_SEAMLESS` / `REALFACE_PENDING_EARLY` | 段首音频直推 / 连续流 / 提前推段 | `render_loop.py:2241`、`:2020-2029`；`realface_client.py:232-234` |
