# 02 · fastrag（系统 LLM 服务）模块运行逻辑调查

> 调查性质：纯代码只读调查，结论均附 `文件路径:行号` 证据。
> 范围：`realface/fastrag/`（服务端）、`utils/gpt_model/fastrag_llm.py`（客户端通道）、
> `utils/handlers/chat_handler.py` / `comment_handler.py`（调用链）、`utils/llm_breaker.py`（熔断）、
> `frontend/main.py`（进程编排）、`utils/gpu_policy.py`（GPU 准入）、`utils/chat_with_file/`（历史遗留）。
>
> **检索提示**：仓库根 `.gitignore:324` 忽略了 `realface/fastrag/`，全仓 ripgrep 默认搜不到该目录，
> 本文中该目录的行号均为直接读取所得。

---

## 一、运行方式

### 1.1 是独立进程，不是进程内调用

| 项 | 事实 | 证据 |
|---|---|---|
| 启动入口 | webui 前端进程用 `subprocess.Popen([解释器, server.py], cwd=fastrag-python)` 拉起独立子进程 | `frontend/main.py:1731-1734` |
| 启动函数 | `AutoliveApp._start_fastrag(config_data)` | `frontend/main.py:1610` |
| 进程句柄 | 存 `self.my_subprocesses["fastrag"] = process`（类级共享 dict） | `frontend/main.py:1735`、`frontend/main.py:379`、`frontend/main.py:414-420` |
| 解释器 | `resolve_interpreter(config_data)` 四级候选链（runtime312/python.exe），缺失则启动失败 | `frontend/main.py:1656-1663` |
| 启动时机 | 「运行系统」→ `run_external_program` → `start_programs` → `_start_fastrag`（外围程序先行，失败降级不阻断主系统） | `frontend/main.py:1998-2002`、`frontend/main.py:641-654` |
| 使能开关 | `config.fastrag.enable=false` 直接返回成功不拉起 | `frontend/main.py:1626-1628` |

**主系统侧只做 HTTP 客户端**：`utils/gpt_model/fastrag_llm.py` 每次请求新建 `aiohttp.ClientSession`
访问 `http://{host}:{port}/query` 与 `/query_stream`（`fastrag_llm.py:138-140`、`215-217`），
不 import 服务端任何模块（`fastrag_llm.py:5-7` 注释明确「本模块不 import 之」）。

> 注：`realface/fastrag/README.md:51-60` 描述的是 **已退役的 Rust 路线**（`server.exe` / `cargo run`）；
> 现行启动物为 python 路线，`frontend/main.py:1611-1615`、`realface/fastrag/fastrag-python/PATCHES.md:47-48`
> 记录了 rust 线（`server.exe`/`src/`/`Config.toml`）已于 2026-10-29 删除，`tests/test_startup_wiring.py:374`
> 断言「启动物不得再是 rust exe」。

### 1.2 服务端进程/线程模型

- 单进程 uvicorn（FastAPI），`workers=1`、`limit_concurrency=50`、`host="127.0.0.1"` 回环绑定
  （`realface/fastrag/fastrag-python/server.py:269-276`）。
- 模型**常驻内存**：`lifespan` 启动时 `fastragNative()` 加载三模型 + `rag.load(INDEX_DIR)` 加载索引，
  关闭时 `torch.cuda.empty_cache()`（`server.py:80-125`）。
- 推理串行化：引擎级 `self._inference_lock = asyncio.Lock()`（`fastrag_native.py:298`），
  `/query` 全程持锁（`fastrag_native.py:670-671`），`/query_stream` **锁横跨整段流式生成**
  （`fastrag_native.py:1095`、声明见 `1076-1078`）——即服务端实际并发度 = 1。
- 流式生成在独立后台线程 `fastrag-stream-gen` 中跑 `llm.generate`，主协程消费 `TextIteratorStreamer`
  （`fastrag_native.py:1135-1145`）。
- HTTP 处理体 `async def`，真正的 CPU/GPU 推理经 `asyncio.to_thread` 下沉
  （`fastrag_native.py:671`、`1101-1102`）。

### 1.3 加载的模型与知识库

| 组件 | 模型 | 配置位置 | 权重体积 |
|---|---|---|---|
| LLM | `Qwen2.5-0.5B-Instruct`（可切 `Qwen2.5-1.5B-Instruct`） | `config.py:21`；env 白名单 `config.py:187-196` | 942 MB / 2944 MB |
| Embedder | `ritrieve_zh_v1`（BERT+Dense，1792 维） | `config.py:22` | 1242 MB + 7 MB |
| Reranker | `mxbai-rerank-base-v2` | `config.py:23` | 942 MB |
| 向量索引 | `kbindex_py/chunk_index.faiss` + `data.json` | `config.py:75-76` | 910 KB / 48 KB |
| 知识库源 | `realface/fastrag/knowledgebase/*.md`（17 个 md） | `config.py:75` | — |

加载代码：`fastrag_native.py:319-494`（Embedder→LLM→Reranker 三段，含 BitsAndBytes 量化分支
`391-421`、`442-474`；加载完打印显存汇总 `490-494`）。

### 1.4 接口协议

**私有 HTTP JSON 协议，非 OpenAI 兼容，无 function calling / tools。**

| 端点 | 请求 | 响应 | 证据 |
|---|---|---|---|
| `GET /health` | — | `{status, chunks, rerank_enabled, llm_quant, reranker_quant, vram_gb}` | `server.py:133-151` |
| `POST /query` | `{question, history?, system_role?}` | `{question, answer, context[], route_mode, references[]}` | `server.py:36-54`、`153-185` |
| `POST /query_stream` | 同上 | SSE：`data:{"delta"}` / `data:{"done":true,"references":[]}` / `data:{"error"}` | `server.py:187-220`、客户端解析 `fastrag_llm.py:224-246` |
| `POST /batch_query` | `["q1",...]`（截断到 5 条） | `{results:[{question,answer}]}` | `server.py:222-246` |
| `POST /clear_cache` | — | `torch.cuda.empty_cache()` 结果 + vram | `server.py:248-260` |

- 鉴权：**无**，仅靠回环绑定 127.0.0.1（`server.py:271`，补丁台账 `PATCHES.md:10`、`:15` 记为「已接受风险先例」）。
- 路由语义：`route_mode="kb"`（rerank top1 ≥ `RERANK_THRESHOLD=0.9`，`config.py:44`）注入资料+贪心解码，
  否则 `"chat"` 无资料+采样（`fastrag_native.py:809-825`）。
- 对照：`custom_llm` 通道才是 OpenAI 兼容（`/chat/completions`、`stream:true`，
  `utils/gpt_model/custom_llm.py:26`、`383`）。

### 1.5 配置优先级链

`env（FASTRAG__*） > config_override.py > config.py 内置默认`
（`config.py:123-131` override 加载、`config.py:133-154` 端口 env、`config.py:157-179` 量化三键 env、
`config.py:182-196` 模型 env；非法值一律 `SystemExit` fail-fast）。
env 由 `frontend/main.py:1705-1720` 注入，前端值域外回退默认并告警（`1707-1718`）。

---

## 二、与主系统协作流程

### 2.1 端到端调用链

```
弹幕/语音/聊天框
  └─ danmaku_listener → DanmakuListenerService._dispatch()          utils/danmaku_consumer.py:537-562
      └─ my_handle.process_data(data, "comment")                    utils/my_handle.py:604-605
          └─ TimerHandler.process_data：限入/去重/遗忘窗口          utils/handlers/timer_handler.py:89-188
              └─ threading.Thread(_dispatch) 异步分发                timer_handler.py:99-100、167-168
                  └─ 按类型串行锁 _dispatch_locks[flag]             timer_handler.py:200-227
                      └─ my_handle.comment_handle → CommentHandler.comment_handle
                                                                 utils/handlers/comment_handler.py:460、670
                          ├─ data_json = {username, content, prompt=build_llm_input(...) }   comment_handler.py:678-684
                          ├─ mark_llm_inflight(reply_link)          comment_handler.py:691
                          ├─ ① 流式：stream_reply_gate(chat_type)   comment_handler.py:696
                          │     └─ llm_stream_reply(...)            comment_handler.py:721-722
                          │           └─ model.stream_resp_sync → Fastrag_LLM.stream_resp → POST /query_stream
                          └─ ② 全文：my_handle.llm_handle(chat_type, data_json)   comment_handler.py:735
                                └─ ChatHandler.llm_handle            chat_handler.py:148
                                      └─ model.get_resp_sync → Fastrag_LLM.get_resp → POST /query
```

语音链路同构：`chat_handler.talk_handle` → `stream_reply_gate`（`chat_handler.py:500`）/ `llm_handle`
（`chat_handler.py:533`）。

动态文案改写链路：`utils/task_scheduler.py:785-811`（预改写线程）与 `915-931`（播放线程）
→ `chat_handler.llm_handle(llm_type, rewrite_data)`，`rewrite_data` 带 `system_role` 键
（`task_scheduler.py:792-798`），`llm_type ∈ {custom_llm, fastrag}`（`task_scheduler.py:786`、`915`）。

### 2.2 通道注册与实例化

- 通道白名单 `chat_type_list = ["custom_llm", "fastrag", "local_qa"]`（`utils/my_handle.py:123`）。
- `config_load()` 注册两通道并注入共享 Config（每请求现读、热切 host/port）：
  `utils/my_handle.py:181-184` → `utils/gpt_model/gpt.py:21-27` → `Fastrag_LLM.__init__`
  （`fastrag_llm.py:34-58`）。
- `chat_type=fastrag` 但 `fastrag.enable=false` 时启动期告警（`my_handle.py:188-191`）。
- `reload_config()` 会重跑 `config_load()` → **重建 Fastrag_LLM 实例**（`my_handle.py:371-379`、
  `gpt.py:26-27`），旧实例 `self.history` 多轮历史随之丢失（`fastrag_llm.py:56-58`）。

### 2.3 请求参数 / 返回值

**客户端通道 `Fastrag_LLM`（`utils/gpt_model/fastrag_llm.py`）**

| 方法 | 语义 | 证据 |
|---|---|---|
| `get_resp(data)` async | `data={"prompt"|"content", system_role?, ...}` → POST `/query` → `str(answer)`；失败返回 `None` | `fastrag_llm.py:124-188` |
| `get_resp_sync(data)` | 同步桥：事件循环在跑则 `ThreadPoolExecutor + asyncio.run`，否则 `loop.run_until_complete` | `fastrag_llm.py:296-308` |
| `stream_resp(data)` async gen | POST `/query_stream`，逐 `delta` yield；`done` 终帧不产出；`error` 帧抛异常；**零产出抛异常** | `fastrag_llm.py:190-263` |
| `stream_resp_sync(data)` | 独立 daemon 线程 `fastrag-stream-pump` 跑 `asyncio.run` + `queue.Queue` 转交 | `fastrag_llm.py:265-294` |

载荷构建 `_build_payload`：`{"question": prompt}`，动态文案带非空 `system_role` 时下发该键；
弹幕链路且已有历史时附 `history`（assistant 条目带 `references[:1]`）（`fastrag_llm.py:106-122`）。
历史裁剪：`history_max_rounds = 1`，成功后记录、超出按 `[-keep:]` 截断（`fastrag_llm.py:57`、`65-75`）。

### 2.4 超时 / 重试 / 熔断

- **超时**：`_QUERY_TIMEOUT = 60` 秒（对齐 custom_llm）——全文链（`fastrag_llm.py:22`、`138`）；
  流式链默认 `timeout=60`（`fastrag_llm.py:190`、`215`）。超时分支打 `LLM_FALLBACK` 日志后返回 `None`/抛异常
  （`fastrag_llm.py:171-175`、`255-259`）。
- **客户端重试**：**无**。单次尝试，失败即 `None` 或抛异常交上层（`fastrag_llm.py:143-188`）。
- **服务端重试**：生成结果无效（空白/与问题重复）时**采样重试一次**，仍无效则兜底话术
  （`fastrag_native.py:890-897`；兜底话术 `config.py:48-49`）。
- **熔断** `utils/llm_breaker.py`（per-channel，`chat_handler.py:93-98` 惰性创建）：
  - 阈值 `BREAKER_FAILURE_THRESHOLD = 3`、开路 `BREAKER_OPEN_SECONDS = 120`（`llm_breaker.py:18-19`）；
  - **首败双权重**：第一次失败 `+2`，故第 2 次失败即开路（`llm_breaker.py:69-71`）；
  - half-open 仅放行一个探测请求（原子 `_probing`，`llm_breaker.py:44-48`）；探测失败重置开路计时（`72-79`）；
  - 开路期直接走本地问答托底，不发 LLM 请求（`chat_handler.py:177-180`）。
- **托底**：`_try_local_qa_fallback` 是熔断开路/模型未初始化/返回空/异常四路径唯一汇入口，
  兼做 LLM 模块 WEBHOOK 报警单点（60s 模块冷却）（`chat_handler.py:110-146`）。

### 2.5 流式 vs 非流式

- **门控** `stream_reply_gate`（`chat_handler.py:236-264`）：`chat_type ∈ {custom_llm, fastrag}`、
  `fastrag.stream_reply` 未显式关闭、翻译未启用「回复/弹幕+回复」、回复模板未启用、
  按键映射非回复型——任一不满足回退全文链。
- **流式链** `llm_stream_reply`（`chat_handler.py:266-326`）：
  - 增量按句末标点分句 `split_stream_sentences`（`chat_handler.py:29-56`），每句过违禁词后立即
    `audio_synthesis_handle` 入队（`chat_handler.py:300-306`）——首句音频延迟从「全文生成完」降到「首句生成完」；
  - 空流按通道失败 `record_failure`，返回 `None` 由调用方回退全文链（`chat_handler.py:307-310`）；
  - 中途异常：已播句保留并返回，零产出才回退（`chat_handler.py:313-326`）；
  - 流式成功/失败的 history 记录策略：流式成功由 `stream_resp` 记录，流中途失败不记录，
    回退全文链成功后由 `get_resp` 记录，防重复（`fastrag_llm.py:250-254`、`159-163`）。
- **回退语义**：流式失败显式抛异常 → 调用方回退全文链（`fastrag_llm.py:195-197`、`260-263`）。

### 2.6 并发与队列控制

| 层级 | 控制 | 证据 |
|---|---|---|
| 弹幕入口队列 | `_BoundedDropQueue`，`QUEUE_MAX_DEFAULT = 500`，溢出按优先级丢弃 | `utils/danmaku_consumer.py:47`、`101-172` |
| 分发线程 | 每条/每窗口起 `threading.Thread(daemon=True)`；同类型串行锁 `_dispatch_locks` | `timer_handler.py:99-100`、`167-168`、`200-206` |
| LLM 全局并发 | `threading.BoundedSemaphore(_LLM_MAX_CONCURRENCY=3)`，槽位等待 `_LLM_ACQUIRE_TIMEOUT_S=30`，超时=饱和降级走托底 | `chat_handler.py:22-23`、`100-108`、`184-187` |
| 熔断 | per-channel 状态机，`threading.Lock` 保护 | `llm_breaker.py:26-48` |
| fastrag 服务端 | `asyncio.Lock` 全程串行（含整段流式）；uvicorn `limit_concurrency=50` | `fastrag_native.py:298/670/1095`；`server.py:275` |
| LLM 在途登记 | `mark_llm_inflight` / `clear_llm_inflight`，TTL 120s 惰性清理 | `utils/audio/queue_manager.py:350-404` |

信号量与熔断的分工（源码注释）：熔断只计失败不节流，信号量防「弹幕风暴 10+ 分发线程并发直发 API」
（`chat_handler.py:18-23`）。

---

## 三、进程调度与管理

### 3.1 创建

- `_start_fastrag` 预检四件：索引双件 `chunk_index.faiss` + `data.json` 同时存在（`frontend/main.py:1635-1646`）、
  `server.py` 存在（`1647-1653`）、解释器存在（`1654-1663`）、端口 1-65535 合法（`1665-1676`）。
- 端口幂等预检：`connect_ex` + `GET /health` 200 → 认为已在运行，跳过重复拉起（`1678-1698`）。
- 拉起：`Popen(..., shell=False, stdout=log_f, stderr=STDOUT, CREATE_NO_WINDOW)`，日志句柄保引用防 GC
  （`1728-1736`）。
- 失败返回 `(False, reason, fix_hint)`，由调用方降级继续并汇总告警（`1622-1624`、`frontend/main.py:641-654`、`2024-2032`）。

### 3.2 监控

- 轮询点：NiceGUI `ui.timer(5.0, _monitor_safe)` → `_monitor_subprocesses()`
  （`frontend/ui/layout.py:1162-1171`）。
- 行为：`proc.poll()` 非 None 即视为退出 → 移出句柄 + 状态条异常 + 弹窗 +
  `alarm_notifier.alarm_error(MODULE_LLM, "知识库服务（fastrag）进程退出…")`
  （`frontend/main.py:2425-2433`、`2469-2473`）。
- **不自动重拉**：`main` 在 `auto_run` 下会自动重拉，fastrag/realface 只告警，注释明确
  「fastrag/realface 为独立进程各自存活，不经 run_external_program 重拉以免双实例」
  （`frontend/main.py:2414-2416`、`2455-2473`）。
- 计划内停服静默：`AutoliveApp._fastrag_planned_stop` 类级标记，置位时跳过告警
  （`frontend/main.py:381-385`、`2456-2460`）。

### 3.3 重启

- `restart_fastrag()`（WebUI「应用并重启 fastrag 服务」按钮）：置计划内标记 → 杀旧 →
  轮询等端口释放（最多 ~8s，0.3s 步进）→ 经 `_start_fastrag` 重新拉起 → `finally` 复位标记；
  启动失败且旧进程已死则清理死句柄（`frontend/main.py:1795-1833`）。
- 触发处经 `asyncio.to_thread` 调用（防阻塞事件循环，`tests/features/test_event_loop_blocking_audit.py:39`）。
- **没有周期性 fastrag 自愈重启**：`_realface_restart_scheduler_loop`（`frontend/main.py:1531-1608`）
  只针对 realface_realtime；fastrag 无对应调度线程。

### 3.4 停止与回收

- `stop_fastrag_server()`（模块级静态方法）：`wmic` 按命令行特征 `like '%fastrag-python%server.py%'`
  精确杀 + `taskkill /F /T`；wmic 缺失回退 PowerShell `Get-CimInstance`（`frontend/main.py:1748-1793`）。
  注释说明：Windows 下 server 持有索引句柄会 `PermissionError`，故按命令行特征杀而非句柄杀（`1751-1754`）。
- `stop_programs()` 四层：托管服务 → 外围（realface/fastrag）→ 主系统树 `taskkill /F /T` →
  孤儿收尸（psutil 按「仓库根路径 + 模块标记（含 `fastrag`）」扫杀）→ 停后 GPU 显存快照
  （`frontend/main.py:1860-1903`、收尸实现 `1905-1930`）。
- 构建索引前主动停服：`frontend/ui/tabs/llm.py:173-176`（置计划内标记 + `stop_fastrag_server`）。

### 3.5 日志

| 日志 | 写法 | 证据 |
|---|---|---|
| 服务端 stdout/stderr | `log/fastrag_server.log`，`open(path, "ab", buffering=0)` 追加，**无轮转**，句柄存 `self._fastrag_log_f` | `frontend/main.py:1725-1736` |
| 每次启动写分隔头 | `"\n===== 启动 {时间} 端口 {port} 路线 python =====\n"` | `frontend/main.py:1729-1730` |
| 主系统侧 LLM 失败 | 稳定前缀 `LLM_FALLBACK`（便于 grep）+ 失败类别 + host:port + 超时阈值 + fix 指引；非预期异常附 `traceback.format_exc(limit=8)` | `fastrag_llm.py:9-12`、`144-188`、`255-263` |
| 熔断事件 | `BREAKER_OPEN 开路/闭合/half-open 探测失败` | `llm_breaker.py:57-59`、`74-77`、`83-85` |
| 服务端自身 | 全部走 `print()`（含每请求计时、完整 prompt 调试回显），依赖 stdout 重定向落盘 | `fastrag_native.py:831`、`860-862`、`1027-1033` |

---

## 四、性能调度与资源管理

### 4.1 GPU/CPU 策略

- `utils/gpu_policy.py` **不管理 fastrag**：其准入门只服务「背景任务（音频训练/翻唱）」，
  判据 = 直播运行中 / RealFace 8000 端口占用 / 空闲显存低于阈值（`gpu_policy.py:99-124`），
  fail-closed（查询失败返回 -1 拒绝入场，`gpu_policy.py:44-66`、`106-116`）。
  fastrag 显存不参与该门的「预留」计算，仅「进程内 TTS 预留」`inproc_tts_reserve_gb=2.0` 被计入
  （`gpu_policy.py:117-123`）。
- fastrag 自身设备策略：`EMBEDDER_DEVICE ∈ {cpu, cuda-fp16, cuda}`（默认 `cuda-fp16`，`config.py:66`），
  LLM/Reranker 走 `device_map="auto"` + 可选 BitsAndBytes 4/8bit（`fastrag_native.py:391-421`、`442-474`）；
  `use_gpu = use_gpu and torch.cuda.is_available()`（`fastrag_native.py:295-296`）。
- 显存观测：`/health` 返回 `vram_gb = torch.cuda.memory_allocated(0)/1024**3`（`server.py:142-150`）；
  加载完打印 已分配/已保留/总量（`fastrag_native.py:490-494`）。
- **显存预算冲突已有实锤记录**：`utils/gpt_sovits_inproc.py:512-517`
  「4080S 16G 装不下『GSV 双实例+fastrag LLM+RealFace+桌面』→ LLM 推理 OOM → 连续 500 → 弹幕无回复」，
  为此退役了 GSV 副实例。

### 4.2 模型常驻与显存

- 三模型在 `lifespan` 启动时一次性加载并常驻（`server.py:96-103`），进程生命周期内不重载、
  不换模型（换模型需重启服务——`frontend/ui/tabs/llm.py` 生成参数区标注「保存后需应用重启」，`llm.py:470`）。
- 量化位由启动 env 决定（`FASTRAG__LLM_QUANT_BITS` / `RERANKER_QUANT_BITS` ∈ {4,8,16}），
  非法值拒绝启动（`config.py:161-179`）。

### 4.3 缓存结构

| 缓存 | 位置 | 增长/清理 |
|---|---|---|
| FAISS 向量索引 + `chunks` 元数据列表 | 服务端 `self.chunk_index` / `self.chunks`（`fastrag_native.py:311-313`） | 启动 `load()` 一次性装载（`1194-1208`），运行期只读；`insert_document` 仅构建脚本用（`610-656`） |
| 内容哈希集合 `_chunk_hashes` | `fastrag_native.py:313`、`1227-1230` | 与索引同生命周期，运行期不增长 |
| LLM/Reranker KV cache | HF `generate` 内部 | **请求路径无任何 `empty_cache`/`gc.collect`**；仅服务关闭（`server.py:119-125`）与手动 `/clear_cache`（`server.py:248-260`） |
| 客户端多轮历史 `Fastrag_LLM.history` | `fastrag_llm.py:56-75` | 有界：`history_max_rounds=1`，超长 `[-keep:]` 截断；**配置热重载时实例重建→清空**（`my_handle.py:371-379`） |
| 服务端历史 | 不存储，随请求 `history` 传入，`trim_history_rounds` 成对裁剪 | `server.py:36-47`、`fastrag_native.py:62`、`712` |
| Prompt | 每请求重建 `_build_messages`（`fastrag_native.py:901-980`） | 无 prompt 缓存 |
| LLM 在途登记 `_llm_inflight` | `queue_manager.py:248` | 有界：显式 pop + 120s TTL 惰性清理（`queue_manager.py:361-368`、`393-401`） |
| 异常环形缓冲 / 观测样本窗 | `frontend/main.py:390`（`deque(maxlen=10)`）、`utils/obs_stats.py:35-41` | 有界 deque |

### 4.4 临时文件与索引构建

- 构建：WebUI「构建索引」→ 后台线程停服 → `subprocess.Popen([interpreter, build_index_native.py])`
  逐行读 stdout 落 log（`frontend/ui/tabs/llm.py:168-213`），完成后提示「重启系统后新索引生效」（`201-202`）。
- 索引写入：`fastragNative.save()` 先写 `chunk_index.faiss` 再写 `data.json`
  （`fastrag_native.py:1173-1192`）——两写间崩溃会留半成品，故启动预检要求双件同在
  （`frontend/main.py:1635-1646`）。
- 加载期双一致性校验（块数一致、维度一致）fail-fast（`fastrag_native.py:1210-1225`）。
- 知识库文档上传为前端直写 `knowledgebase/` 目录，无服务端上传 API
  （`frontend/ui/tabs/llm.py:315-348`、`395-396`）。

---

## 五、缓存/资源释放相关代码事实与潜在风险点（客观描述）

> 仅罗列代码事实与可观察后果，不含修复建议。

### 5.1 服务端（fastrag-python 进程）

1. **请求路径零显存回收**：`fastrag_native.py` 全文与 `server.py` 中，
   `torch.cuda.empty_cache()` 仅出现于 lifespan `finally`（`server.py:121-123`）与
   `/clear_cache` 端点（`server.py:254-256`）。`/query`、`/query_stream` 的每次推理后无
   `empty_cache`、无 `gc.collect()`；torch caching allocator 的 `reserved` 只增不减，
   `/health` 报告的 `vram_gb` 用的是 `memory_allocated`（`server.py:142`）而非 `memory_reserved`。
2. **主系统全仓无 `/clear_cache` 调用点**：仅服务端定义（`server.py:248`）与
   `realface/fastrag/api_client.py:79-83`、`fastrag-python/api_client.py:79-83` 的客户端封装
   （`api_client.py:192` 只在该文件 `__main__` 自测里调用）。即 KV cache 清理在生产链路上不可达。
3. **无运行期健康探测**：`Fastrag_LLM` 模块头明确「不设独立 health 探测（连接拒绝即时失败）」
   （`fastrag_llm.py:9-10`）；`subprocess_health()` 只做 `proc.poll()`（`frontend/main.py:451-462`），
   不发 HTTP `/health`。服务假死（进程在、推理挂起）只能靠 60s 客户端超时暴露。
4. **流式锁横跨整段生成**：`_inference_lock` 在 `query_stream` 进入时获取、整个生成期间持有
   （`fastrag_native.py:1095`，声明 `1076-1078`「禁逐 delta 获取/释放」）。源码注释自述
   「串行化后果（突发弹幕下并发排队、尾部延迟上升）为登记过的行为变化」。
5. **流式断连收尾依赖 15s join**：`finally` 置停止标志后 `thread.join(timeout=15)`，
   超时仅 `print` 警告「后台生成线程未在超时内终止（生成仍在收尾）」
   （`fastrag_native.py:1167-1171`）——线程存活期间仍持有 GPU。
6. **无效答复最多生成两次**：`generate_answer` 先按模式参数生成，无效则改采样参数重生成一次，
   再无效用兜底话术（`fastrag_native.py:890-897`）——单请求最坏 2×`max_new_tokens` 生成时长。
7. **默认开启完整 prompt 调试打印**：`DEBUG_LLM_MESSAGES = True`（`config.py:31`），
   每次生成打印 system/user 全文与生成参数（`fastrag_native.py:1027-1033`），
   且服务端全部日志为 `print()` → 全部经 stdout 进入 `log/fastrag_server.log`。
8. **服务端日志无轮转**：`frontend/main.py:1728` 以 `"ab"` 追加打开，代码中未见轮转/截断逻辑；
   与 #7 叠加时该文件随请求量线性增长。
9. **日志文件句柄在重启时不关闭**：`_start_fastrag` 每次 `open(log_path,"ab")` 并覆盖
   `self._fastrag_log_f = log_f`（`frontend/main.py:1728-1736`），`restart_fastrag`
   （`1795-1833`）与「构建索引」路径（`llm.py:168-213`）再次拉起时旧句柄引用被替换，
   未见 `close()` 调用。
10. **`uvicorn limit_concurrency=50`（`server.py:275`）远大于引擎实际并发 1**：
    超过引擎锁的请求全部在 `async with self._inference_lock` 上排队，队列本身无长度上限与排队超时。

### 5.2 客户端通道（主系统进程内）

11. **每请求新建 `aiohttp.ClientSession`**：全文链 `fastrag_llm.py:138-140`、
    流式链 `215-217`——无连接池复用，长跑下每条弹幕一次完整握手（连接均在 `async with` 内关闭）。
12. **`get_resp_sync` 每次创建并销毁一个 `ThreadPoolExecutor`**
    （`fastrag_llm.py:300-306`，`with ... pool`）；`stream_resp_sync` 每次新建一个
    daemon 线程 `fastrag-stream-pump`（`fastrag_llm.py:287`），线程随生成器耗尽结束。
13. **配置热重载重建通道实例**：`reload_config` → `config_load` → `set_model_config`
    新建 `Fastrag_LLM`（`my_handle.py:371-379`、`gpt.py:26-27`），多轮 `history` 与
    构造期端口快照一并重置；熔断器字典 `_llm_breakers` 与并发信号量挂在 `ChatHandler` 上不随重建
    （`chat_handler.py:71`、`104-108`）。
14. **超时 60s 固定常量**（`fastrag_llm.py:22`），与服务端串行排队叠加：服务端在队列中等待的时间
    计入客户端 60s 预算，弹幕突发时可能在排队阶段即超时。
15. **熔断为固定模块常量**（`llm_breaker.py:18-19`：3 次/120s），首败双权重使其实际开路门槛为
    连续 2 次失败（`llm_breaker.py:71`）；开路期所有请求直走词库托底，恢复只依赖 120s 后单个探测。

### 5.3 进程编排侧

16. **fastrag 崩溃后不自动重启**：监控只告警（`frontend/main.py:2455-2473`），
    与 realface 拥有的 persistent 自愈 / 空闲自愈调度（`frontend/main.py:1149-1267`、`1531-1608`）不同，
    fastrag 无对等的重启决策器；服务退出后 chat_type=fastrag 的请求全部落到
    `LLM_FALLBACK`（连接拒绝）→ 词库托底。
17. **停服依赖命令行特征匹配**：`wmic where commandline like '%fastrag-python%server.py%'`
    与 PowerShell `-like '*fastrag-python*server.py*'`（`frontend/main.py:1758-1761`、`1777-1779`）；
    路径改名/移动后匹配失效时回退分支也失败则只打日志（`1790-1793`），句柄若已丢失则可能残留进程，
    由 `_reap_orphan_processes` 的 `fastrag` 标记兜底（`frontend/main.py:1905-1927`）。
18. **索引构建期间服务被主动杀**：`_run_build_index` 先 `stop_fastrag_server()` 再构建，
    构建完成后**不自动重启服务**，提示需「重启系统后新索引生效」
    （`frontend/ui/tabs/llm.py:173-176`、`201-202`）——该窗口期内 fastrag 通道请求全部失败。
19. **`realface/fastrag/` 整目录被 `.gitignore` 忽略**（`.gitignore:324`，另有 `336-340`
    忽略 exe/target/chekpoint/kbindex/*.log）——服务端源码与模型、索引均不受 git 跟踪，
    版本漂移只能靠 `PATCHES.md` 补丁台账人工对账（`fastrag-python/PATCHES.md:3-15`）。
20. **README 与实际运行物不一致**：`realface/fastrag/README.md:51-60`、`76-88`、`413-431`
    仍描述 Rust `server.exe` / `cargo run` 部署方式，而实际启动物是 python `server.py`
    （`frontend/main.py:1611-1615`、`PATCHES.md:47-48`）。

### 5.4 与「长时间运行内存/显存泄漏」直接相关的既有记录

21. **LLM OOM → 弹幕无回复的实锤注释**：`utils/gpt_sovits_inproc.py:512-517`
    记录 16G 卡上「GSV 双实例+fastrag LLM+RealFace+桌面」显存装不下 → 「LLM 推理 OOM→连续 500→
    弹幕无回复」，处理方式是退役 GSV 副实例。
22. **realface 侧存在空闲自愈重启**（长直播劣化止血，`frontend/main.py:1583-1606`），
    fastrag 侧无同类机制——两者在长直播场景下的资源回收能力不对称。
23. **主进程侧的登记类容器多为有界结构**（异常缓冲 `deque(maxlen=10)`、观测样本 deque、
    `last_username_list` 截断 `[-3:]`（`utils/my_global.py:44`）、`_llm_inflight` TTL 120s
    （`queue_manager.py:361-368`）），未见明显只增不减的主进程容器；
    无界增长面集中在 #7/#8 描述的 **fastrag_server.log 文件** 与 #1 描述的 **torch reserved 显存**。

---

### 附：关键文件索引

| 角色 | 文件 |
|---|---|
| 服务端入口 | `realface/fastrag/fastrag-python/server.py` |
| 推理引擎 | `realface/fastrag/fastrag-python/fastrag_native.py` |
| 服务端配置 | `realface/fastrag/fastrag-python/config.py`、`config_override.py` |
| 索引构建 | `realface/fastrag/fastrag-python/build_index_native.py` |
| 补丁台账 | `realface/fastrag/fastrag-python/PATCHES.md` |
| 客户端通道 | `utils/gpt_model/fastrag_llm.py`、`utils/gpt_model/gpt.py` |
| 调用链/熔断 | `utils/handlers/chat_handler.py`、`utils/handlers/comment_handler.py`、`utils/llm_breaker.py` |
| 分发/限流 | `utils/handlers/timer_handler.py`、`utils/danmaku_consumer.py` |
| 进程编排 | `frontend/main.py`、`frontend/ui/layout.py`、`frontend/ui/tabs/llm.py` |
| GPU 准入 | `utils/gpu_policy.py` |
| 遗留未接线 | `utils/chat_with_file/`（全仓无调用方，`chat_with_file.py:12-13` 仅自引用） |
