# RealFace 实时推理服务运行手册

## 重要语义变更（2026-09-02）

`--target-fps` 现在**只控制最终向虚拟摄像头的输出帧率**，不再限制渲染生产速度。

- 旧行为：`RenderLoop` 以 target_fps 节拍生产并直接发送。
- 新行为：`RenderLoop` 全速渲染入 `FrameBuffer`；`OutputStreamer` 以 target_fps 消费并输出。
- 结果：输出更稳定，角色动作速度不再随生产抖动而变（不再"快放"）。

## Generator CUDA Graph

启动时 Generator 前向被捕获为 CUDA Graph（日志 `==> Generator CUDA Graph captured (fp32)`）。每帧推理从上百次逐层 kernel launch 变为一次图重放，消除 GPU 层间空转。捕获失败自动回退 eager 推理（日志 `capture failed`）。要求输入形状固定 1×3×256×256（本服务恒定满足）。

## 启动参数

| 参数 | 默认值 | 单位 | 说明 |
|------|--------|------|------|
| `--target-fps` | 25 | fps | 仅约束摄像头输出帧率 |
| `--buffer-frames` | 16 | 帧 | 输出缓冲容量；每帧约 11MB @ 1440×2560。加大可吸收更长尖峰串，但不能弥补平均产能不足 |
| `--preroll-frames` | 8 | 帧 | 启动/新段后需预填充的帧数；必须 ≤ buffer-frames |
| `--batch-size` | 100 | 帧 | 角色素材预加载批次 |
| `--no-face-repair` | 默认 | - | 关闭面部修复（推荐，输出最流畅） |
| `--face-repair on` | - | - | 每帧修复。已改为 **GPU 内联（IOBinding 零拷贝）**，消除了每帧两次 GPU↔CPU 往返；但 GPU 推理本身 ~6-7ms 仍在，产能紧张时仍建议关闭 |
| `--face-repair adaptive` | - | - | 自适应：仅当输出缓冲深度 ≥6 帧（产能有余量）时修复，紧张时自动跳过。GPU 内联模式下推荐此项 |
| `--gaze-correction` | off | - | 视线纠正三态：裸 flag=on（向后兼容）、off/on/adaptive。开启后 **compositor mask 扩展双眼区域**——输出眼睛变为 Generator 渲染的纠正眼（off 时为原视频原生眼）。**运行时可热切**：`POST /gaze/params`（off 启动后无法热开，409） |
| `--gaze-convergence` | 0.05 | [-1,1] | 收敛角。素材人物坐姿/朝向不同时可调整；负值发散。**运行时热更**：`POST /gaze/params {"convergence": x}` 下一帧生效（覆盖 CLI 值，重启后失效） |
| `--gaze-ckpt` | weights/current_model.ckpt | 路径 | gaze 生成器权重 |
| `--no-unitycapture` | - | - | 无虚拟摄像头时仍可运行；OutputStreamer 正常 pacing |
| `--gen-fp16` | 关闭 | - | 开启 Generator fp16 推理。**默认关闭**：实测在 RTX 4080 SUPER 上慢于 fp32+TF32（TF32 已覆盖 Ada 的大部分半精度收益，autocast 只剩 cast 开销） |
| `--segments` | 不传 | 段名列表 | **段播放调度**（见下方调度章节） |
| `--host` | 127.0.0.1 | 地址 | **默认回环绑定**（E4 安全默认）。远程消费需显式 `--host 0.0.0.0` 并强烈建议同时设 `--api-token`；从旧版本升级且依赖 0.0.0.0 直连的部署需同步改启动参数 |
| `--api-token` | 无 | 字符串 | 设置后全路由要求 `Authorization: Bearer <token>`（401）；进程内 facade 调用无需 token |

## 显示画面（统一画布分辨率设定，2026-12-24 批次）

用户侧入口：WebUI『数字人 → 画面设置 → 虚拟摄像头』卡「显示画面」下拉。四预设 =
**横屏/竖屏 × 1080P/2K**（1920×1080 / 2560×1440 / 1080×1920 / 1440×2560）+「默认」。

- **配置键**：`realface_realtime.canvas_w` / `canvas_h`（与 `--canvas-w/h` 同源单一来源）；
  `composite_enabled`（合成层总开关，须为 true 设定才生效——false 时 UI 显式告警）。
- **生效语义：需重启（数字人服务重启即可，不必整机重启）**——canvas 在启动编排时
  经 `--canvas-w/h` 下发（frontend/main.py），运行中热改不生效。缺省=**1280×720
  （历史行为，存量部署零突变）**。
- **输出承诺**：合成层启用时出帧**恒设定画布尺寸**（全会话单一分辨率，逐段重建
  退役——R-ceo9 政策）；摄像头发送守护进程首帧即按设定尺寸打开摄像头，设备分辨率
  全会话稳定（AUTO-10 调查：设备分辨率=出帧尺寸，随帧自适应）。素材统一 contain
  等比缩放进画布、空白区域背景填充（默认深色底/段背景/直播间默认背景图），不拉伸。
- **旁路保底（2026-12-24 行为取舍）**：合成层 disabled（构造失败占位/连续 150 帧
  异常自动旁路）时，出帧经 `fit_fallback` **仍适配到画布尺寸**（无背景最小 contain
  适配，深色底）——设备分辨率不随素材原生尺寸漂移（漂移=横竖屏忽变+清晰度劣化的
  病灶路径）。旁路态可观测：`/status` → `composite.fallback` 计数 +
  `composite.auto_bypassed`；`fit_fallback` 自身失败才末级直出（显式
  `--no-composite` 仍是原生直出，上游语义保留）。
- **2K 性能边界（实测，RTX 4080 SUPER 主机 CPU 路径，numpy/cv2）**：合成层逐帧成本
  1280×720 画布 ≈3.9ms、1920×1080 ≈0（画布尺寸帧直通豁免）~10.7ms（竖屏素材
  contain）、**2560×1440 ≈13.0-13.9ms**；素材帧恰为画布尺寸时直通豁免 ≈0ms
  （1440×2560 竖屏 2K + 原生 1440×2560 素材=零成本）。均在 40ms@25fps 输出节拍线
  内；混合比例素材在 2K 横屏画布按最坏 ~14ms/帧计入渲染尾延迟。
- **ring 容量**：槽按最大 2560×2560 分配（frame_ring.MAX_SLOT_BYTES），四预设全兼容。

## 段播放调度（--segments）

三种模式：

```bash
# 默认（不传）：第一个段无限循环（与历史行为一致）
python -m realtime_serve.main --character-dir wy

# 指定列表：按给定顺序循环（段名 = orifra/ 下目录实际名称，支持中文）
python -m realtime_serve.main --character-dir wy --segments 1 55

# 自动：全部段按自然排序循环（"6"排在"11"前，数字段按数值比较）
python -m realtime_serve.main --character-dir wy --segments auto
```

- 每段播完一遍（total_frames/fps 秒）自动切下一段；**边界切换为帧级续接**（M8：不清缓冲、不重布防 preroll，旧段尾帧按序播完接新段）。`POST /segment/switch` 默认 `at=immediate` 为硬切（flush 全弃 + preroll 重布防，≤0.3s 不连续）；`at=segment_end` 入队边界无缝切换。
- ⚠️ 已知边界语义限制（待办，见 `TODOS.md`「音频感知的段边界切换」）：当前边界按**片段循环周期**判定——音频播到一半切段会保持音频继续、画面跳新段。计划改为"音频合成+播放完毕后才切"，待音频播放功能优化后处理。
- **启动即从调度首段开播**：`--segments 22 55` 启动后直接播 '22'（不再先播角色默认段一整轮）；调度首段分辨率与默认段不同时，摄像头在启动阶段重建到新段分辨率。
- 段名区分大小写，以 `orifra/` 下目录实际名称为准（可用 `/status` 的 `available_segments` 查看）。
- 手动 `POST /segment/switch` 仍可用：切到序列内段 → 调度从该段继续循环；切到序列外段 → 调度挂起（`/status` `position: -1`），切回序列内段恢复。
- 启动校验：段不存在、orifra 目录为空、段首帧不可读 → fail-fast 并给出原因。
- 混合分辨率（各段分辨率不同）→ 仅 `[INFO]` 提示，按各段**原生分辨率直出**，见下节。
- "auto" 是保留字；真有名为 auto 的段时请重命名目录（或仅用 /segment/switch 手动切）。

### 混合分辨率直出

各段分辨率不同（如 1440x2560 与 1080x1080 混排）时不再缩放输出：

- 段切换时 `UnityCaptureSender.update_resolution()` 关闭并按新段原生尺寸重建虚拟摄像头（pyvirtualcam 帧尺寸在创建时固定，重建是唯一途径）。
- 已在传输的个别过渡帧/重建失败时按摄像头尺寸缩放兜底（限频 `[WARN]`，10s 一次）——若持续出现该告警说明重建失败，输出退化为缩放模式。
- 消费端注意：Unity Capture 滤镜（DH-Live 定制版）在**连接时**协商分辨率；不重连时滤镜按等比缩放+黑边适配新段画面（DH-Live 版滤镜每帧读取实际尺寸、接受任意分辨率）。要让摄像头以实际分辨率输出，消费端重连一次（或重启拉流端）即可。

## 控制面（API 与嵌入）

运行时控制统一走进程内 facade（`realtime_serve/service.py` 的 `RealtimeService`，嵌入契约见 `realtime_serve/EMBEDDING.md`）；HTTP 是它的薄壳。语义错误响应统一三段式 `{"problem","cause","fix"}`；状态码分层：422=请求体 schema、400=语义、404=段不存在、409=启动未启用、413=载荷超限、503=未就绪。

### 快速开始（5 命令）

```bash
# 1. 启动（默认回环绑定；日志出现 "API server running" 即就绪中）
python -m realtime_serve.main --character-dir wy --target-fps 25 --face-repair on --gaze-correction on

# 2. 看状态——就绪判据：preroll_state=complete 且 current_segment 非空
curl http://127.0.0.1:8000/status

# 3. 推一句 TTS 音频（16kHz 单声道 int16，base64）——唇形随音频动
python push_audio.py some_tts.wav     # 或 POST /audio/push_full {"pcm_base64": "..."}

# 4. 切段：立即硬切（≤0.3s）；at=segment_end 则边界帧级无缝
curl -X POST http://127.0.0.1:8000/segment/switch -H "Content-Type: application/json" -d "{\"segment\": \"22\", \"at\": \"segment_end\"}"

# 5. gaze 角度热更（下一帧生效）与修复门控热切
curl -X POST http://127.0.0.1:8000/gaze/params -H "Content-Type: application/json" -d "{\"convergence\": 0.08}"
curl -X POST http://127.0.0.1:8000/repair/params -H "Content-Type: application/json" -d "{\"mode\": \"adaptive\"}"
```

### 端点一览

| 端点 | 作用 | 备注 |
|---|---|---|
| `POST /audio/push` | 流式音频分块 | 16kHz int16；10MB 上限（413） |
| `POST /audio/push_full` | 整句 TTS（推荐，唇形最稳） | 异步推理，展示时点开播 |
| `POST /segment/switch` | 切段 | `at=segment_end` 为 last-write-wins 队列；immediate 会清除挂起 |
| `POST /segment/schedule` | 运行时改播放调度 | 默认不打断当前段（边界生效）；`align=true` 立即对齐 sequence[0] |
| `POST /gaze/params` | gaze 角度/门控热更 | 启动 off 时 409（`gaze_capable=false`） |
| `POST /repair/params` | 面部修复门控热切 | 启动 off 时热开 409（`repair_capable=false`） |
| `GET /status` | 状态快照 | **只增不改**；新增字段见下表 |

### 嵌入（AI-Vtuber）

对接清单见 AI-Vtuber 仓 `specs/integration/RealFace实时推理服务对接纪要.md`；方法面契约、三拓扑矩阵与版本规则见 `realtime_serve/EMBEDDING.md`。

### 参数换算

- `buffer-frames=16`（默认）→ 约 176MB 内存，吸收深度 0.64s。
- `buffer-frames=8` → 约 88MB，吸收深度 0.32s。
- `buffer-frames=300`（上限）→ 约 3.3GB，吸收深度 12s（不推荐：只对"平均产能 ≥ 25fps"才有意义）。

## 状态字段（GET /status）

| 字段 | 含义 |
|------|------|
| `production_fps` | 渲染生产速度 |
| `output_fps` | 摄像头输出目标帧率 |
| `fps` | `output_fps` 的兼容别名（已弃用） |
| `buffer_depth` | 当前缓冲深度 |
| `underruns` | 输出端欠载重发计数 |
| `preroll_state` | `prerolling` / `complete` |
| `buffer_full_warn` | 缓冲持续满（检查摄像头消费端） |
| `segment_sequence` | 调度信息 `{mode, position, sequence}`；`position: -1` = 手动切到序列外、调度暂停 |
| `pending_switch` | 挂起的 segment_end 切换目标（无挂起则无此字段） |
| `prefetch` | 无缝切换预取状态 `{state: idle\|loading\|ready\|discarded, segment}` |
| `gaze_params` | gaze 参数回显 `{convergence, mode, smooth_alpha}`（当前生效值） |
| `gaze_capable` / `repair_capable` | 组件是否已构造——false 时对应热切端点返回 409 |
| `repair_mode` | 面部修复当前门控（off/on/adaptive） |
| `camera_resolution` | 虚拟摄像头当前输出分辨率（段切换时自动重建） |
| `runtime_s` | 服务运行秒数（2026-12-09 批次 T1；长直播劣化观测） |
| `degrade_state` | 劣化检测器状态 `normal` / `degraded`（触发，主进程转发告警+空闲窗口自动 empty_cache 试验）/ `persistent`（试验后仍劣化，升级告警）/ `off`（检测器禁用） |
| `degrade_baseline_ms` | 已固定的 gen p50 基线（未固定为 null；基线=首个样本后 30min 窗固定不滚动） |
| `degrade_reason` | 最近一次状态变化的判据描述 |
| `degrade_empty_cache_count` | 空闲窗口 empty_cache 试验执行次数 |

## 长直播劣化探针与空闲自愈重启（2026-12-09 批次）

**背景**：12h 实测服务进程连续运行 7-8h 后 CUDA 推理链路累积劣化（gen p50
+38%、gaze +28% 单调上升后期加速）→ FrameBuffer 耗尽（underrun）→ 画面
迟缓 + 音频撕裂/慢放。重启即恢复（累积型）。本批交付=劣化可见 + 试验性
缓解 + 空闲自愈，全部复用既有结构。

**配置键（config.json `realface_realtime` 节）**：

| 键 | 默认 | 含义 |
|----|------|------|
| `restart_interval_s` | **0（禁用）** | T3 空闲自愈重启——**2026-12-10 退役为手动兜底**（F2：忙直播无 60s 空闲窗口自愈永不触发；F1：服务进程独占虚拟摄像头/音频，重启即 OBS 空窗）；画面设置页可手动重启 |
| `maintain_interval_s` | 1200（20min） | **B 层帧边界周期维护**（d1a 终门=常开；0=禁用）：缓冲深度≥6 时空闲帧边界执行 synchronize+empty_cache（每 3 次加 gc，实测超 80ms 自动停用）——忙直播可执行的 WDDM 防护，移植自训练侧先例。**2026-12-10 本批 T2 修订**：空转跳过仅 normal 态生效（degraded/persistent 强制执行——稳态推流 allocator 平台期不再误判空闲，修复 S1 实测 4.7h 维护饿死）；推理在途（`_push_inference_busy`）顺延一拍，独立计数 `maintain_defers` |
| `gaze_min_buffer_s` | —（环境变量 `REALFACE_GAZE_MIN_BUFFER`，默认 4） | **视线门阈值分离**（2026-12-10 本批 T3a）：grace 清除后 adaptive 视线门的放行线（repair 门维持 6 不动）——深度 4-5 时生产 ≈22.8ms<40ms 自持；段首脆弱区与句中震荡不再关视线。深度 3↔4 边界的开关抖动为**已知形态**（gzoff 可观测；滞回双常量缓行） |
| `degrade_window_s` | 600 | 劣化检测滑窗（秒） |
| `degrade_gen_ratio` | 1.5 | gen p50 触发倍数（超基线 ×1.5） |
| `degrade_underrun_ratio` | 0.3 | buffer:0 占比触发阈值（服务端 5s 采样口径） |
| `degrade_cooldown_s` | 1800 | 试验后冷却（秒） |

**告警语义（两级）**：`degraded` 触发点发一次「检测到劣化」告警 → B 层
帧边界周期维护（20min 一次，不依赖空闲窗口）→ 每次维护登记观察窗，10min
观察窗内仍劣化 → 升级「持续劣化」告警（=未来 C 层热重建的数据门）；恢复为
info 不告警。告警经主进程 realface_client 轮询 `/status` 的 `degrade_state`
变化转发 alarm_notifier（服务进程不引主进程依赖）。**2026-12-10 本批 T1
根修**：滑窗 gen p50 改为全局排序后取中位（旧实现取时间中点单样本=推送
争抢尖峰帧 → S1 实测误报 degraded 卡死 4.2h）；正向守卫保证真劣化仍触发。

**FPS 行观测位（2026-12-10 本批新增，追加式）**：
- `gzoff:N`——视线门 adaptive 拒绝帧累计（`gaze_mode='off'` 帧不计）；健康
  直播增速应趋零，持续增长=深度长期低于 4（查 GPU 负载/争抢）。
- `gzab:N`——推送纪元作废/改存累计（T3b 释锁守卫）；常态应为 0（客户端
  飞行等待串行化推送），增长=并发推送竞态发生（观测无损语义：改存 pending）。
- `df:N`（maint 标签旁）——维护在途顺延计数（`maintain_defers`，独立于
  maint_skips）；持续增长=推理长期占用 GPU，维护被持续让位（2am 排障：
  区分「合理顺延」与「标志泄漏」——泄漏形态为 df 高涨且维护 count 停涨）。

**长直播漂移判据（C 层立项机械触发，2026-12-10 本批）**：T2 修复后实播
`gen95` 每小时漂移率应较 2026-12-10 场次基线（约 +4%/h）显著压平——**维护
按设计频度执行而漂移不降，即为 C 层热重建的立项证据**（TODOS #401）。
**适用界**：本批复测验收界定 ≤6h 场次；>6h 长场由漂移判据+C 层触发条件承接。

**空闲重启窗口判定（fail-safe，默认禁用）**：无活跃语音段（`/status
seg_chunk_total` 为 0）且 60s 内无推送（主系统 `/realface_status` last_push_time）
且服务已运行超 `restart_interval_s`——任一判定失败宁可不重启。**2026-12-10
四层方案裁决：默认 0 禁用**——忙直播判定链永不满足（F2），且重启造成设备
重建空窗（F1）；长直播稳定性改由 A 层 allocator 配置 + B 层帧边界维护承担。

**画面空窗说明（N1）**：空闲重启期间虚拟摄像头重建，OBS 侧预计黑帧/冻结
1-3s——**仅在空闲时段执行（无语音播放），对直播听感无影响**；首次长直播请
观察一次重启的 OBS 表现并记录（如超出预期将 `restart_interval_s` 调大或置 0）。

**运维建议（2026-12-10 四层方案）**：`maintain_interval_s` 保持默认常开
（20min 帧边界维护）；启动日志确认两 graph 捕获成功（`Generator CUDA Graph
captured`——失败会告警，eager 兜底可运行但有性能代价）；`/status
alloc_retries` 持续增长或 `degrade_state=persistent`（维护无效）→ 检查散热
（`utils/gpu_probe.gpu_temperature()`）与显存残留
（`Scripts/gpu_memory_report.py`）；persistent 反复出现即为 C 层热重建的
立项依据（另批实施）。

## persistent 自动恢复（2026-12-12 根修批次 R4）

**触发**：服务端检测器 `degrade_state=persistent`（观察窗到期任一触发源未
解除）→ 主进程 60s tick 自动执行服务级重启（复用空闲自愈机械，**不带空闲
门**——persistent 必在句中）。**默认启用**（`persistent_auto_restart: true`，
settings+config realface_realtime 节双键；置 false 禁用）。

**中断预算（显式接受）**：~30s（实测就绪 23s+余量）+在途断句音频丢弃。
**呈现写实**：虚拟摄像头随服务进程注销，OBS 侧表现为「源掉线」+黑屏（由
OBS 决定）+字幕链路告知——**不承诺最后帧**（native F-3：进程内热重建才能
保帧，热重建 DEFER 于 TODOS）。建议 OBS 侧配置「源掉线时保持黑屏不报错弹窗」。

**失败退避（native F-2）**：成功后冷却 1800s；失败冷却 ≥1800s；**连续 3 次
失败停止自动重试**并 alarm_error 转人工（处理完成后画面设置页手动重启即
复位）。无存活句柄（服务非本 webui 拉起）保守放弃并 alarm_error（native F-5）。
决策独立于 `restart_interval_s`（T3 默认 0 禁用不影响 R4）。

**诊断决策树（物理底因定案，native F1 判据写死）**：结合 `/status
gpu_telemetry`（R5 观测）——
1. 温度持续 **>85°C**（与劣化时段相关）→ 散热处置（清灰/风道/降功耗墙）；
2. 频率掉档（clock_mhz 显著低于基线）与劣化时段相关、温度正常 → 功耗墙/
   驱动路线（驱动回滚/供电检查）；
3. 温度与频率均正常 → allocator/WDDM 路线（含 PYTORCH_CUDA_ALLOC_CONF
   其他碎片化参数调优——garbage_collection_threshold 等）。
三处置候选已预登记 TODOS（R5 数据定案后启动对应批次）。

## GPU 物理观测（2026-12-12 根修批次 R5）

`/status gpu_telemetry`（与 FPS 行 `gpu:` 标签同源缓存）：独立 daemon 线程
轮询 nvidia-smi（≥30s 节流+子进程 timeout 2s+失败 fail-open——**渲染线程
零 spawn**）。字段：`temperature_c/clock_mhz/power_w/fan_percent/
utilization_percent/memory_used_mb`（设备级）+`per_process_memory`（每进程
仅显存；**WDDM 下 per-process 利用率不可得**——11-07 显存残留批次实证，
N/A 显式留空=合法降级）+`age_s`（缓存时效）+`last_error`。轮询失败时 FPS 行
显示 `gpu:n/a`，`/status` 字段缺省——观测不成为新劣化源。

## pristine 增速观测（2026-12-12 根修批次 R6）

`/status pristine_rate_high` 布尔位+`pristine_rate_40min`（服务端 5s tick
内部计算 40min 窗增速——句频消费在深夜零推送期是盲区，恰是事发时段）。
阈值 `REALFACE_PRISTINE_FALLBACK_ALERT_RATE`（默认 1500 次/40min，健康值
~260 的 ~6 倍；**0=禁用**，钳 ≥100）；解除迟滞=回落 <750（阈值/2，防边界
振荡）。主进程桥按状态变化转发告警（变更触发天然去重）。增速超阈=预加载
批次供给变慢前兆——结合 gpu_telemetry 判定是否散热/IO 劣化。

## REALFACE_* 环境键登记表（2026-12-12 批次；语义+拟合来源+预期寿命）

| 键 | 默认 | 钳制 | 拟合来源 | 预期寿命 |
|----|------|------|----------|----------|
| `REALFACE_DEGRADE_GEN_P95_RATIO` | 3.5 | ≥2.0 | 12-11 夜 12h 单场（健康 1.8-2.7×/事发 3.8×-22×） | 物理底因定案后复核 |
| `REALFACE_MAINTAIN_DRIFT_RATIO` | 1.2 | ≥1.0 | 同上（早期劣化带 1.0×-1.5×） | 同上 |
| `REALFACE_PRISTINE_FALLBACK_ALERT_RATE` | 1500/40min | ≥100；0=禁用 | 同上（健康 ~260/后期 3000-4000） | 同上 |
| `REALFACE_MAINTAIN_INTERVAL_S` | 1200 | ≥0（0=禁用） | 2026-12-10 四层方案 | 长期（WDDM 防护） |
| `REALFACE_DEGRADE_WINDOW_S` | 600 | ≥60 | 2026-12-09 劣化批次 | 长期 |
| `REALFACE_RENDER_WATCHDOG` | 1 | 0=禁用 | 2026-12-14 挂死双案（T1 渲染心跳看门狗） | C 层热重建定案后复核 |
| `REALFACE_UNDERRUN_RESTART` | 1 | 0=禁用 | 同上（T2 前端死亡重拉+熔断） | 同上 |
| `REALFACE_FORCE_EAGER` | 0 | 1=跳过 graph 捕获 | 同上（T3 graph 挂起嫌疑回退开关） | 根因实锤后定去留 |
| `REALFACE_GPU_SERIALIZE` | 0（12-16 终审退役） | 1=重启互斥 | 2026-12-14 四案并发挂死引入；**12-16 5h 实拍证伪其挂死关联+实证帧时尾部代价**（underrun 540/h 三症状同根） | 永久保留开关 |

**验收注记（native F-12/F-8）**：degraded 触发提前（buffer 缓降占比 ≥0.9
即告警）**≠验收失败**——buffer 5-6 区间=已 degraded 被管理（维护浅门 ≥3
+预算门兜底）；验收看 underrun 增速与末段 FPS/buffer，不看「零 degraded」。

## 渲染线程去磁盘化（2026-12-12 run2 批次 R1'-R7'）

**不变量**：渲染线程**像素数据路径零同步读盘**——get_frame 窗口 miss 返回
None 组件（契约不变），产线侧重发（帧带当帧 audio_meta 重入 frame_buffer）。
切换事务元数据（_load_segment）与启动期（load_initial）豁免。
**kill switch**：`REALFACE_MISS_RESEND=0` 退回旧 disk fallback 行为（排障用，
禁用四件套先例；守卫按开关启用态断言）。

**重发路径机制**（native F1 三条规定+native F2 背压）：
- miss 帧 audio_meta 产线侧照常入 prebuffer（音频时间线与像素解耦）；
  重入帧带 pixel-only 标志、显示侧对其跳过 prebuffer pop
- filler 帧（_last_idle_frame 闭口/_last_rendered_frame 句中）零 prebuffer pop
- 重发帧 audio_start 置 False（防 audio_player.reset 爆音）
- 重入 put bounded timeout ≤40ms——满载放弃转静默兜底；连续 miss ≥8（0.3s）
  纯兜底模式停止重入，ensure_loaded 命中后恢复
- miss 判定=orifra or cropped is None（mask=None 合法不触发）

**新观测字段（FPS 行+/status）**：
- `fmis:{重发累计}/{连续 miss}`——增速=预加载供给跟不上消费（对齐段切换/
  高分辨率段/磁盘状态判读）；连续 ≥8=纯兜底模式激活
- `switch_cold_paths`（/status）——冷切计数+等待时长分布（native F3/F8：
  ≤60ms 上界+可中断+单列口径防污染 totP99）
- `maintain_gray_skips/runs/overrun/disabled`（/status）——灰色带维护观测
  （buffer 5-6 区间 2h 零维护实证的修复面）

**R7' 段切换预热**：pending/scheduler 两条切换路径已接入 prefetched（M15
PrefetchLoader）——切换零冷启动窗口；未就绪时渲染线程帧头内联等待 ≤60ms
（可中断）超时硬切+重发。

**R6' 降帧档位**：buffer<4 持续 2s 激活/≥6 持续 5s 恢复（迟滞防 4-5 震荡
翻转）——跳过视觉产帧保音频节拍（平滑降质而非卡顿）；自适应分辨率（720p
段降载）=评估项。

**R4' gzoff 定案结论（2026-12-12 实测 8h 数据）**：第二进程 gzoff 7213 增量
中 74% 发生在正常水位（buffer≥4）——**非 gz_min_buffer 门单一驱动**，
结构性缺陷候选（升终门另批）；26% 低水位增量与 underrun 段相关（果非因）。

## underrun 增速门（2026-12-13 紧急根修批 R4''）

**定案**：渲染线程磁盘 IO 假说被实播证伪（fmis=0 全程命中），gen p50/p95 门在 +18% 劣化幅度下全部不触发（检测器恒 normal 而用户已感知卡顿）——**underrun 增速为主判据**（对齐用户感知）。

**机制**：/status `underrun_rate_high`+`underrun_rate_per_hour`——服务端 5s tick 计算 30min 窗增速，≥500/h 触发（REALFACE_DEGRADE_UNDERRUN_RATE env 钳 ≥50 且 0=禁用），回落 <250 解除（迟滞）。触发源 `underrun_rate` 进检测器源集合——观察窗未解除 → persistent → R4 自动恢复重启（前批已就绪机制接通）。

**背景**：三次实播 underrun 34566/26769/2950 而检测器恒 normal；gen p50 仅 +18% 远低于 1.5× 门——劣化幅度与检测阈值错配是盲区根因。CUDA 累积劣化根治=C 层热重建（TODOS）或本门驱动自动重启。

## 渲染心跳看门狗+前端补盲熔断（2026-12-14 实播五连败根修批 T1/T2）

**根因定案**（2026-12-14 双案日志实锤）：渲染线程**无声挂死于 C 扩展内部**（CUDA
graph replay / ORT repair——Python 层全部锁/队列/等待路径均有时限，排除法穷尽；
torch CUDA 调用无超时面）。挂死后链式后果：FPS 停 → buffer 耗尽 → 显示线程
underrun 风暴（`+106~118/50s`，画面定格）→ **进程内全部检测（采样/统计/R4''
增速门）挂在渲染线程上同死 = 服务端检测全盲**（degrade 恒 normal，persistent
永不触发）。两次实播均为冷启动 ~1 分钟内死亡（Ready seg#N 语音激活+推理线程
并发期间）；重启电脑无效 = 非残留状态污染。

**T1 渲染心跳看门狗**（服务端，render_loop.py）：
- `_produced_cycles`：产帧循环计数（含 miss 帧——线程活着必增；正常 25fps
  每 5s 采样增量 ≥100）
- 独立 watchdog 线程（`render-watchdog`）：每 5s 采样；30s 启动豁免后连续
  2 次无增量（≥10s）→ 判定挂死 → **os._exit(52) 自杀**（立即终止，不触碰
  挂死的 CUDA 状态）；自杀前 `faulthandler.dump_traceback` 打印全线程栈
  （挂死点唯一指纹——C 扩展层挂死 Python 层无异常无日志）
- 恢复链：camera_daemon 心跳超时 5s 转重发（OBS 零观感，L3 既定）→ webui
  死亡重拉（T2，~30s 就绪）
- kill switch：`REALFACE_RENDER_WATCHDOG=0` 禁用

**exit=52 指纹扩记（2026-12-25 实拍）**：看门狗杀进程 ≠ 必然 C 扩展挂死——
渲染线程 `_run` 的 5s FPS 节拍段若抛出未捕获异常会**直接杀死渲染线程**
（帧熔断只护 `_process_frame`，不护节拍段），产帧停滞同样触发 os._exit(52)。
实拍案例：`realface_realtime.gaze_correction=off` 启动 → `gaze_corrector=None`
→ `'gpre'` 计时键永不写入 → `_timing_summary` 读端 KeyError('gpre') → 渲染
线程死 → ~35s 后看门狗自杀（前端表象=「外围程序退出（exit=52）」，时间
≈启动后 35s）。根修：`_timing_summary` 读端 `.get` 容错 + `__init__` 预登记
`'gpre'`；同批修复 `_watchdog_kill` 的 `faulthandler.dump_traceback(limit=)`
非法 kwarg（TypeError 被吞致 C 帧栈诊断面丢失——本案例全线程栈系
`sys._current_frames()` 路径所救）。排查口径：exit=52 先看 self 杀日志前的
`Exception in thread Thread-7 (_run)`——有 Python 异常栈=节拍段回归缺陷，
无栈=C 扩展挂死原判据。

**T2 前端补盲熔断**（webui，frontend/main.py R4 tick 扩展）：
- **死亡重拉**：`_realface_probe_service` 曾活→死翻转 + 句柄在场（本 webui
  拉起）→ 重拉；`_realface_idle_restart` 改造——进程已死（poll 退出）跳过
  终止直接重拉（原「保守放弃」让看门狗自杀后的恢复静默落空）
- **underrun 熔断**：30min 窗增速 ≥500/h（R4'' 服务端同语义；渲染线程死时
  /status 仍可达、underruns 累计暴涨——前端唯一能看见的画面定格实证）。
  重启后新进程 underruns 归零，跨重启样本差为负 → 自愈不误触
- 退避/上限/转人工复用 R4 persistent 记账（同一状态池防双链互搏：成功冷却
  1800s、失败冷却 1800s、3 次失败 halted+alarm）
- kill switch：`REALFACE_UNDERRUN_RESTART=0` 禁用

**T3 eager 回退开关**（诊断/根治验证双用途）：
- `REALFACE_FORCE_EAGER=1`：跳过 Generator 与 gaze 的 CUDA graph 捕获（退
  eager 推理）——WDDM 下 graph replay 与并发推理线程存在驱动级挂起嫌疑；
  若开启后看门狗不再触发 = graph replay 挂起实锤根治；代价 = gen 耗时上升
  （启动日志 `Generator CUDA Graph captured` 缺失即生效；**历史实测 eager
  gen p50 21-34ms/p99 120ms——25fps 不可承受，仅诊断用**）

**GPU 渲染互斥（2026-12-14 引入 → **2026-12-16 5h 实拍终审退役**）**：
- 引入依据「四案挂死全在语音激活+双线程 GPU 并发期」——**已被案 5 全线程栈证伪**
  （真凶=音频预缓冲死锁，`8ff06379` 三层护栏根治）
- 退役依据（5h 实拍曲线，`92346`-`98935` 行段）：锁的实测代价=推线持锁窗口
  排队 → 渲染帧时 **p95 尾部 18→41.7ms** → 25fps 节拍下 buffer 持续漏损
  （underrun **240→840/h 加速**、熔断 1148/h 反复触发）→ **三症状同根**：
  声音撕裂（player 断粮）/画面卡顿（重发）/眼神修正失效（gzoff 门恒拒
  buffer 贴线）；gen/gaze/repair p50 全程稳定（11/10/6.5ms）证明无渐进劣化
- 终态：默认 no-op（退役）；`REALFACE_GPU_SERIALIZE=1` 可重启互斥（保留
  可逆）；退役后预期 gen p95 回 ~12ms、underrun 归零、gzoff 停、眼神修正恢复
- 伴生诊断强化（保留）：watchdog 自杀前 `sys._current_frames()` 抓全线程
  Python 栈（print+flush 强制落盘）；faulthandler 双路保留（异常不吞）

**ORT arena 固定（2026-12-14 三轮实拍削弱后保留）**：
- `arena_extend_strategy=kSameAsRequested`+`gpu_mem_limit=512MB`+warmup
  3 次稳态——启动期 arena 扩张的 cudaMalloc 与推线并发分配窗口收敛；
  80s 挂死案（arena 已稳态期）削弱本假说但配置无害保留

**验收要点**：下次实播若发生挂死，日志应出现 `[RenderLoop] WATCHDOG:`（含
线程栈）→ webui 日志 `[realface-restart] 服务进程已死——跳过终止直接重拉`
→ ~30s 后恢复画面（观众零观感）。若 1 小时内 ≥2 次自动恢复 → 开
`REALFACE_FORCE_EAGER=1` 再测（graph 挂起验证）。

## 摄像头解耦+商用级分层架构（2026-12-13 根治批次 L3，autoplan rec 批准）

**架构**：推理进程（可重启，CUDA 劣化归零）与摄像头发送守护进程（长驻，持有
pyvirtualcam 句柄）通过共享内存 ring（`autolive_cam_ring`，双槽交替+seq 单调）
传输帧——**推理进程重启零观感**（守护进程重发上一帧，OBS 持续有信号）。

**组件**：
- `frame_ring.py`：FrameRingWriter（推理侧 sender 接口同款）/FrameRingReader
  （守护侧）——双槽交替+generation（分辨率变化重开摄像头）+心跳+shutdown
- `camera_daemon.py`：守护进程入口（`python -m realtime_serve.camera_daemon`）——
  由主系统托管（`realface_cam_daemon`，先于推理启动；推理重启不触及）
- 推理侧接入：`REALFACE_CAM_DAEMON=1`（默认）→sender=FrameRingWriter；
  =0 回退内嵌 UnityCaptureSender（旧模式）

**分层防御**：L1 观测（fmis/switch_cold_paths/gpu_telemetry/underrun_rate）
→L2 止血（underrun 增速门→persistent→R4 自动重启——解耦后零观感）→L3 解耦
（本节）→L4 错峰定期重启（restart_interval_s=6h 重新启用）→L5 CUDA allocator
诊断（TODOS）。

**运维**：守护进程日志 `log/realface_cam_daemon.log`；推理重启期间守护日志
出现"写侧心跳超时——转重发模式"（预期）+恢复时"写侧心跳恢复"。

## 常见问题与处置

### 画面卡顿 / underruns 持续增加

1. 看 `production_fps`：
   - 若长期 < `output_fps` → 产能不足，考虑关闭 `--no-face-repair` 或降低 `--target-fps`。
   - 若 `production_fps` 正常但 `underruns` 增加 → 检查 UnityCapture / OBS 是否消费变慢。
2. 临时降级：设置 `--buffer-frames=1` 回到近旧行为。

### 启动后摄像头黑屏数秒

这是正常的 preroll 等待。默认 4 帧 ≈ 0.16s。需要更快启动可设 `--preroll-frames=0`（但会牺牲启动平滑度）。

### 推音频后嘴型延迟

- **同步机制（2026-09-03 重构：消费端帧锁定）**：音频按 640 采样/帧切片随帧出，
  OutputStreamer 在**展示该帧的时刻**推给播放器——音频位置 ≡ 展示帧位置 ≡ 唇形
  位置（按构造锁定）。口型领先量 = DAC 延迟（~20-40ms ≤ 100ms），**绝不滞后**。
- 推理未就绪时音频自动等待（HOLD：闭嘴、不分配音频块），推理补上后从断点继续
  推进——不跳帧、不重复。
- 旧墙钟追音频机制（elapsed + `_buffer_latency_s`/`_output_latency` 补偿）已删除。
- 若仍感觉不同步：检查音频输出设备延迟是否异常（`AudioPlayer.output_latency_s`
  平滑值，正常 < 0.1s）；underrun 重发帧不推音频属预期（音画同步停顿）。
- 音频感知的段边界切换（播完当前音频再切）为待办，见 `TODOS.md`。

### 无摄像头模式测试

```bash
python -m realtime_serve.main --character-dir test_data/wy --no-unitycapture
```

输出 pacing 和音频触发仍正常工作，只是不向摄像头送帧。

### 视线纠正（gaze）排查

开启命令：

```bash
python -m realtime_serve.main --character-dir wy --target-fps 25 --gaze-correction on
```

| 现象 | 诊断 | 对策 |
|------|------|------|
| 启动报 "gaze checkpoint not found" | 权重路径错误 | 检查 `--gaze-ckpt` 路径，或去掉 flag 用默认 off |
| 眼睛无变化且 `gaze_frames.nan_skips` 持续增长 | 资产 facemark 全 NaN（Windows safe_mode 预处理产物） | 不带 `--safe_mode` 重跑预处理步骤 10 |
| 眼睛偶尔不修正（`blink_skips` 增长） | 正常眨眼旁路 | 无需处理；素材本身眨眼少则该计数低 |
| `gaze_graph: eager` | CUDA Graph 捕获失败（已回退 eager，略慢 ~1ms） | 无需处理；性能敏感时检查驱动 |
| 开 gaze 后 repair 触发率下降 | 两者共享 buffer 余量门控（adaptive） | 对比 `gaze_frames.corrected` 与 `/status` repair 指标；必要时 gaze 用 on、repair 用 off 明确优先级 |

架构说明：纠正作用于 **Generator 输出**（rendered 256，GPU 内联）——输入端纠正会被 Generator 重绘
抹除（probe 实测 1.8x 噪声 vs rendered 端 29x）。mask 双眼区域随 `--gaze-correction` 开关自动启用/回退。

### 快速开始（跳过 preroll 的测试捷径）

```bash
python -m realtime_serve.main --character-dir test_data/wy --preroll-frames=0
```

## 单角色微调（Generator）操作手册（2026-09-04，wy2 验证通过）

> 完整计划与根因分析见 `FINE_TUNE_FIX_PLAN.md`。wy1（旧配置）失败的教训与 wy2 成功的配方都在这里。

### 成功配方（wy2 实测，全指标过评估门槛）

```bash
python train_fine_tune.py --datapath wy --exp_name wy2 --only_fine_tune_dec --iter 30000
# 新默认已内置: lr 1e-4 / batch 4 / 四路采样(near±64 60%+self 10%+far 30%) /
# held-out 末10%剔除 / 嘴区加权 vgg·l1 ×4 / GAN 全图 / ortho 0
```

**选型**：训练后用评估定版，不要默认取最后一个 ckpt —— D 过 14k 步即饱和，20k-40k 指标几乎持平，wy2 定版 `030000.pt`（40k 略差）。

### 语义备忘（为什么是这些参数）

- **`--only_fine_tune_dec` 是主模式**：冻结 enc/fc/direction 保住 Audio2Lip 接口与 pose 解耦。`lip_space/pose_space` 余弦损失在冻结配置下梯度为零（死代码）— 别照搬底模 step2 的损失清单。
- **同帧自对 10% 是解耦的关键**：推理时 pose alpha 来自 source 自身（`render_loop.py:727`），训练必须显式覆盖这个恒等条件，否则 dec 的 pose 响应被重写 → 姿势漂移 → 贴回错位。
- **GAN 不加权是结构决定的**：全图 Discriminator 单 logit 输出，无空间维度可加权；嘴区裁剪送 D 会破坏底模 dis 感受野。
- **背景权重固定 1.0**：背景锚定压制 direction 膨胀；降背景权重会反噬背景 SSIM 门槛。

### 评估流程（训练完必须跑，别凭目测定版）

```bash
python tools/eval_finetune.py --cand-ckpt ckpt_models/<exp>/checkpoint/<iter>.pt --num-frames 100
```
门槛（底模校准值见 `FINE_TUNE_FIX_PLAN.md` 第 4 节）：姿势 MAE ≤ 11.1px、贴回代理 ≤ 3.6px、背景 SSIM 降幅 ≤ 0.02、开合比 0.8-1.25。基线噪声底 ~0.3px。

### 训练环境判读

- **显存悬崖**：step 耗时突然 ×3 阶跃（如 782ms→2535ms）= WDDM 溢出共享内存指纹，不是线性变慢。batch≤4-6 安全区（batch4 实测 5.79GB only_dec / 12.03GB 三路编码），batch=8 禁区（15.05GB 贴 16GB 上限，大概率是历史崩溃的真凶）。
- **D 饱和**：d loss 趋零（<0.001）从某步持续 → 对抗项失效，训练进入平台期，更长训练无收益。
- **只加载自产 ckpt**：`torch.load(weights_only=False)`（ckpt 内嵌 args Namespace）是 pickle RCE 面 — 不要加载外部来源的 ckpt。
- runtime312 环境的 tensorboard 曾出现"dist-info 在、包目录失"的半安装 — 修复：`python -m pip install --force-reinstall --no-deps tensorboard`。

### 时间盒

batch4 + 4080S：50k iter 计划约 5-6h；D 饱和后（~15-20k）进入平台期，30k 是经济截断点。若评估不过门槛：先查 `--gan_weight 0` 消融（D 过拟合干扰），仍不过再启动 cross_recon 锚定（计划 T6，需 `data_preprocess/mouth_transplant.py` 嘴部移植管线）。

## 回滚

本阶段改动集中在 `realtime_serve/output_buffer.py` 和渲染管线。若需要回退，可用 git revert 最近一次提交。


## 视线纠正眼源切换（GAZE_TIMING_PLAN，2026-09-21）

- `--gaze-eye-source ori|rendered`（默认 ori）：两种模式都在面部修复**之前**
  贴回（最终门裁决 2：全脸统一修复——纠正后的眼睛随整脸进 GPEN，眼与嘴鼻
  同一遍锐化）；ori=眼源为 orifra 原生眼，rendered=legacy Route C' 自纠正
  （行为回滚路径 D，逐位复现旧管线）。
- 运行时热切：`POST /gaze/params {"eye_source": "rendered"}`（无需重启）。
- bypass 不变式：gaze on（ori）时眨眼/门关帧贴未修正原生眼——最终眼永远原生源。
- 观测：`GET /status` → `gaze_params.eye_source`、`gaze_frames.pristine_fallback`
  （预载窗口未命中、眼源走就地降级的帧数；持续增长 = 预载追不上，检查磁盘/并发）。
- 排查：ori 模式下眼色不对 → 先查 pristine 通道序（单测 U10）；接缝可见 →
  `eye_source=rendered` 复测分流定位；均不达标 → 回退 D（rendered）或 off。
- 质量验收协议：对比视频必须在生产混合域出片（T6），不得用离线 probe 域替代批准。

## 人脸修复 GPU EP 健康（GPEN / onnxruntime，2026-12-14 autoplan 七轮终审）

**背景**：providers 误传裸 dict 会被 onnxruntime **静默拒回 CPU**（不抛异常），
GPEN 单帧从 ~6ms 退化到 ~59ms，在 adaptive 门下周期性吃穿 40ms 帧预算，表现为
启动即卡 / CPU 90% / 帧率不达标。修复后任何"GPU 没生效"都不应再以卡顿显形。

- **启动机读哨兵**（stdout，三处于此共用同一数据源）：
  `[FACE_REPAIR_SELFCHECK] {...JSON...}`，字段 `ort_version / torch_cuda /
  ort_ep_offered / gpu_mem_limit / provider / ep_state / repair_available /
  iobinding_active / gpu_inline_failed`。
  - 正常：`provider=CUDAExecutionProvider, ep_state=ok, repair_available=true,
    iobinding_active=true`，且全日志 **0 条** `EP Error` / `GPU inline failed` /
    `GPU-inline 瞬态失败`。
  - 事故（有 GPU 却回退）：`ep_state=inactive_accident` → 主进程 15s 常驻
    tick 发一次 ERROR + webui 画面页红色横幅；修复自动停用（**不卡、仅不锐化**）。
  - 预期（本机无 GPU）：`ep_state=unavailable_expected`，仅 info。
- **环境变量**：`REALFACE_REPAIR_STRICT=1` —— 有 CUDA 但 EP 未激活时构造期硬
  失败（交 readiness/死亡重拉链）；默认 0=不中断直播。
- **/status 字段**：`repair_mode / repair_capable / repair_provider /
  repair_available / gpu_inline_ready / cuda_available / repair_ep_state /
  gpu_inline_failed`（additive，旧客户端不受影响）。
- **装机/升级强制冒烟**（用服务同款解释器 runtime312，模型路径已自动锚定）：
  `runtime312\python.exe Scripts\check_gpen_gpu_ep.py` → 期望 `RESULT: PASS`、
  `repair_gpu ≈ 6-7ms/帧`、形态矩阵 `tuple→CUDA`、`bare_dict→CPU!!`。
  装机批处理/他机验收必须执行并留存该输出。
- **运行期自愈**：IOBinding 瞬态失败→本帧直出未修复 GPU 帧，10s 限速重试，
  连续 3 次本进程永久停用修复（`GPU-inline 连续 3 次失败`，交看门狗/自动重拉），
  绝不回退 CPU 推理；`gpu_inline_failed` 计数观测，不单独触发事故告警。

**量化验收（取稳态 ≥10min，排除启动预热前 2min）**
- 硬门：`underruns` 不爬升；缓冲 `buffer depth` 稳定 ≥5；显示节拍稳 25fps；
  快速手动切段+连推语音时 `fmis` 不成簇爬升；`repair` 行 **p95 ≈ 7-8ms**
  （直接证明 EP 生效，事故态为 ~66ms）。
- 记录项（非硬门）：`total` p95 在修复后尾部叠加合理值 **42-48ms**——稳态由
  "均值 ~29-31ms < 40 + adaptive 深度门吸收单帧尾部"保证，**不要**把
  total p95≤40 当硬门（会造成假阴性误判）。
- **≥4h 零人工干预仅代表本次 GPU 回归修复通过**，不等于长播（5h+ 累积劣化
  G10）根治；G10 的 C 层 CUDA 上下文热重建仍在 TODOS。
- 若 T0 后快速切段 fmis 仍成簇（连续 miss≈0.3-0.5s 定格），是独立的解码窗口
  问题（与 GPEN 无关），另立批次评估 decode workers/段预取，本链不调解码参数。

## 守卫测试基线（2026-12-15 审查批 T4——分段命令，主环境/runtime312 双段）

**背景**：RealFace 守卫子集（7 文件）依赖 cv2 等 runtime312 依赖，主 anaconda
环境收集即错（ModuleNotFoundError）；且 pytest.ini 含中文注释，GBK 默认环境
裸跑 `python -m pytest` 直接 UnicodeDecodeError 崩溃。基线必须按下述两段执行
（实测口径：主环境 3162 passed + 91 known-failed 家族见审查报告；
runtime312 子集 99 passed 全绿）。

```bash
# 段1：主环境全量（PYTHONUTF8=1 必须——pytest.ini 中文注释 GBK 裸跑即崩；
# --continue-on-collection-errors 跳过 runtime312-only 文件的收集错误。
# T7b（2026-12-15）后主环境全量口径：真红=0，残余 failed 仅为顺序污染
# 待治理项+importorskip 前的收集错误）
PYTHONUTF8=1 python -m pytest -q --continue-on-collection-errors

# 段2：RealFace 守卫子集（runtime312 解释器；T7b 扩 status_contract/
# train_streamer/gsv_empty_segment_guard 后全绿口径）
PYTHONUTF8=1 runtime312/python.exe -m pytest tests/test_render_no_disk.py tests/test_realface_repair_failsafe.py tests/test_realface_batch_wrap.py tests/test_realface_degrade_detector.py tests/test_realface_gpu_telemetry.py tests/test_realface_maintenance.py tests/test_render_watchdog.py tests/test_realface_gaze_gate.py tests/test_realface_status_contract.py -q
```

**注意**：
- 全量失败数受测试间顺序污染影响（±5 波动；单跑全绿的家族清单见
  docs/三模块底层审查报告-2026-12-15.md §3.5 T7）——回归判定以**隔离单跑**
  为准，全量口径仅作参考。
- 段2 文件清单追加新守卫时同步本节（当前含 gaze_gate 共 8 文件）。


## 音频供给层立项验收纪要（2026-12-18，用户体感确认）

**结论**：消息处理消费全程无长时间等待——立项核心目标达成；GSV 双实例（D′）确认为错误决策并已退役（e8d49784）。

**验收数据**：
- fastrag LLM：500 错误 **0**（D′ 退役前连续 500/OOM）、成功响应 40 次——弹幕回复恢复
- 显存：合计 11.3GB（GSV 单实例 6.2 + fastrag 2.8 + RealFace 1.7）——余量健康
- RealFace 渲染：FPS 25 恒定、underrun 62、aund 0（撕裂根除维持）、WATCHDOG 0
- GSV 合成：首块 p50 1.7-2.2s（单实例形态）

**最终根因链**（三层递进，全部实拍定案）：
1. **动态文案 LLM 改写串在关键路径**（1500 token=17-55s 静默期）→ 方案 A 预改写线程+缓冲（f7bea563）根治
2. **GSV 双实例显存饱和 → fastrag LLM OOM**（14.7GB/16GB=92%）→ D′ 退役（e8d49784）
3. **保序闸 seq 死区**（早退路径+inline 占位不推进 done）→ 全路径 done 推进+占位跳过（67a058a0+6a30e97e）根修，实拍保序超时 22→7→**0**

**16GB 显存预算表**（GPU 密集立项前置检查单）：GSV 单实例 ~5.6GB + fastrag LLM 4.2GB + RealFace 1.7GB + 桌面 ~1GB = **稳态 ~12.5GB，余 3.5GB 给推理峰值**；任何新增 GPU 组件（+2GB 级）立项前必须过本表。
