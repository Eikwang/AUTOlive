# Changelog

AUTOlive 变更日志（Keep a Changelog 格式，随批次更新）。
项目无独立版本号（直接 main 落地），以日期批次为节奏锚点。

## [Unreleased]

### 2026-12-31（装机三连修：ASR 标注模型随包 + 环境裁剪三包保留 + GSV 训练产物排除）

- **装机训练失败（ASR 标注"资产缺失"）根修**：`apps/gpt-sovits/tools/asr/models`
  是指向外部 GSV 安装树（`D:\AI\GPT-SoVITS\...`）的 junction——发行包 /XJ 不
  跟随，装机上 ASR 标注链（tools/asr/funasr_asr.py、fasterwhisper_asr.py 的
  相对路径）必炸（1.3.2 装机实测，手动拷贝目录才通）。实体收敛统一根
  `models/asr_train/`（paraformer-large-zh + faster-whisper-large-v3-turbo-ct2
  + punc_ct + fsmn-vad 共 ~2.8GB；junction 重指），首启 junction 重建清单
  与 validate 断言、build_dist manifest 同步；`docs/发行/发版流程.md` 台账更新。
- **装机训练失败（librosa→soxr 惰性缺包）根修**：`soxr` 是 librosa.resample
  默认重采样后端（librosa/core/audio.py:15 惰性 import），静态 import 审计
  看不见，license 审计 strict=True（LGPL-2.1）被裁——装机 preprocess.py:72
  实报 ModuleNotFoundError。同类探针再抓出两个：
  `praat_parselmouth`（GPLv3，RVC f0 提取/融合链必经）、
  `ffmpeg_python`（webui 变声 infer/modules/vc/modules.py 模块级 import；
  审计 UNKNOWN、上游 kkroening/ffmpeg-python 声明 Apache-2.0——注释里
  "不得裁剪"却从未入保留名单，本批兑现）。三者加入
  `build_dist.prune_unused_strict_packages` 的 KEEP_PACKAGES（附证据注释）。
- **随批根治项：dist 真环境探针** `build_dist.verify_dist_runtime()`——
  prune 之后用 dist 自己的 runtime312 跑四条关键链
  （librosa.resample 真调用 / RVC 依赖链 / funasr+faster_whisper /
  aicovergen），失败即构建硬失败。此类"惰性传递依赖"问题以后在打包期即红，
  不会再漏到装机现场。
- **GSV 训练产物排除**（2026-12-31 用户裁决）：`apps/gpt-sovits/{GPT,SoVITS}_weights_v2ProPlus`
  为训练输出目录（训练后自动创建），发行组装 `prune_apps_user_state` 排除、
  validate 反向断言。

### 2026-12-31（历史 junction 退役与遗留产物清理——统一调用逻辑收尾）

- **apps/gpt-sovits/runtime（junction→runtime312）删除**：GSV 解释器候选链
  2026-12-30 起已 runtime312 直选，该 junction 与主环境同物、无消费方——
  已从链与 webui 首启重建清单中移除（删除后不再自动重建），测试断言同步更新。
- **apps/aicovergen/mdxnet_models（junction→models/uvr5）删除**：
  aicovergen/src/main.py 模块加载时直接解析统一目录 models/uvr5
  （含 model_data.json 探测，BASE_DIR/mdxnet_models 仅作独立运行兜底），
  junction 从重建清单移除。
- **1.18GB 遗留临时文件清理**：apps/gpt-sovits/1791895001.8266754.pth 为
  GSV save 链（utils.py:70 `my_save`：`torch.save(fea, f"{ttime()}.pth")` 后
  shutil.move 目标路径）在训练中断时遗留在 cwd 的临时 checkpoint
  （文件名时间戳=文件 mtime=2026-10-13 20:36:41，pickle 内为 SoVITS G 权重）。
  权威导出（SoVITS_weights_v2ProPlus/{wy,dw}_e10_s*.pth）在场，孤儿删除，
  回收 1.18GB。

### 2026-12-30（训练声音发行版修复 + GSV 统一主环境 + 语音模型目录统一）

- **发行版 RVC 训练资产缺失根修**：1.3.1 分卷包实测确认 `apps/rvc/assets/{hubert,rmvpe,pretrained_v2}`
  与 `apps/rvc/logs/mute` 整目录缺失（指向 `D:\AI\RVC20240604Nvidia` 的 junction，
  组装 `robocopy /XJ` 不跟随）——训练预检"缺失资产"与 mute 缺失的直接根因；
  `apps/aicovergen/{rvc_models,mdxnet_models}` 外链 junction 同批缺失（断链）。
  根治：官方底模与 mute 物理收敛到 `models/rvc_assets/`（hubert/rmvpe/pretrained/
  pretrained_v2/mute），翻唱声音模型收敛到 `models/rvc_cover/`（原外部 AICoverGen
  树）；`apps/rvc/assets/*`、`apps/rvc/logs/mute`、`apps/aicovergen/rvc_models|
  mdxnet_models` 改 junction 回指 models/（发行包首启 `webui._ensure_junctions`
  幂等重建，清单扩至 10 条）；aicovergen hubert_base.pt/rmvpe.pt 改从统一目录
  取（去重，rvc_models 内副本兜底）。build_dist 新增 `prune_apps_user_state`：
  排除 1.3.1 误混入的开发训练数据（apps/gpt-sovits/logs 6.6GB、apps/rvc/logs/
  rvc_e2e 等）与自训 weights/indices（保留目录骨架）、models/rvc_cover/autolive_*
  硬链副本；validate 新增 rvc_assets/mute/rvc_cover 存在性断言 + 用户态反向断言。
- **GSV 统一主环境**：`resource_paths.gpt_sovits_python` 候选链改为
  runtime312 直选（原 apps/gpt-sovits/runtime 优先——发行包内 junction 同环境
  但语义分叉）；config.json 钉死的失效 `D:\AI\runtime312-clone\python.exe` 覆盖键
  已清空。GSV 训练/推理/托管服务统一走主环境 runtime312。
- **守卫**：test_interpreter_resolution / test_frozen_semantics 候选链与
  junction 重建用例同步更新（26+75 用例全绿）；发版流程排除项台账同步。

### 2026-12-30（诊断模式引导补全 + my_tts 空路径崩溃根修——AUTO-24）

- **现象②根修（真机崩溃）**：全新安装「诊断模式」启动即报
  `my_tts.py TypeError ... NoneType`——诊断模式=源码链
  `runtime312\python.exe webui.py`，而 webui.py 的引导块（首启零配置
  example→config.json 等）此前 frozen-only，源码链首启全部跳过 → 前端
  _ensure_defaults 只写出 6 节残缺配置（play_audio/webui.function_groups
  等整节缺失）。三层收敛：① webui.py 抽出 `bootstrap_shared`（零配置复制/
  NiceGUI 存储/junction/文件日志 sink），源码链 `__main__` 同跑（幂等，
  script-mode 页面重连 runpy 重执行安全）；② `my_tts.py` play_audio.out_path
  读取边界安全缺省（对齐 builtin 播放器 "out" 先例 + INFO 说明 + 建目录），
  显式配置原样使用；③ 前端 `_ensure_defaults` 残缺 config 愈合——缺失顶层节
  按 config.example.json 补齐（用户既有值零触碰、已删退役键不复活），
  webui 节缺 function_groups/config_items 结构键时单独补。
- **现象①根修（前端不全，与②同根）**：前端导航/内容区唯一数据源
  webui.function_groups——残缺 config 下渲染为空壳页。修复后诊断模式与
  桌面入口同为完整系统；装机指南明确「诊断模式无需另开桌面程序，也不要
  同时开（同占 8086）」，并把诊断模式的文件日志（log/webui.log）补齐。
- **现象③（仅记录）**：退役键提示 realface_realtime.character_dir 属
  「可删除」告知语义，不改代码；提示面噪音评估=发行 example 仍随包携带
  该键（每次新装都会提示一次），收敛与否挂 TODOS 待裁决。
- **守卫**：新增 tests/test_webui_source_bootstrap.py（源码链引导 6 例）、
  tests/test_config_stub_heal.py（愈合 4 例）、
  tests/test_my_tts_out_path_boundary.py（out_path 边界 8 例）——18 例
  先红后绿（其中暴露愈合写者对无路径桩形态的自伤，已改 getattr 防御跳过）；
  全量回归对账 junction 前置（3866 过 0 失败）。VERSION 未动。

### 2026-12-29（更新器版本门槛根修批——AUTO-23：任意旧版均可更新至最新）

- **根修**（用户裁决 2026-12-29：升级更新不得限制已有版本）：真机 1.2.2
  被 1.3.0 包以「本更新包适用于 1.2.1」拦截——旧门槛=装机端 version ∈
  from_versions（updater_core.target_state），而 from_versions=构建期
  release_anchors 最近发行窗（1.2.2 未落锚即被拒）。新语义：当前版本 <
  更新包目标一律放行（任意旧版可更新，含跨多版次直跳）；当前 == 目标 →
  「无需重复应用」幂等拒绝；当前 > 目标 → 拒绝降级并明示（不静默）。
  比较用数值元组（version_cmp，短段补零对齐），1.2.10/1.2.2 类字符串序
  陷阱消除；from_versions 降级为展示/追溯元数据。
- **顺带修复**：旧门槛下「当前版本 ∈ from_versions 且 == to_version」的
  重装会误判为可应用（already=False 直接进应用链）——新口径 current ==
  to_version 一律走幂等/修复模式分支。
- **守卫**：tests/test_updater_core.py 版本门槛矩阵先红后绿（1.0.0/1.2.1/
  1.2.2/1.2.10/1.3.0/2.0.0 各态：放行/已是最新/拒绝降级 + version_cmp
  单测 + 跨版次直跳端到端 1.2.2→1.3.0 + apply 降级拒绝）；迁移缺口
  （树对树 diff 包跨版次应用的残留文件语义）如实列明、另批处理。VERSION
  不动。

### 2026-12-29（发行管线收口批——AUTO-22：更新包单文件终态 + 发版菜单冒烟开关）

- **更新包单文件终态**（用户裁决 2026-12-29，对齐 #28/a3ceb065 单文件自包含
  设计）：菜单链构建收口后把 dist 内 UPDATE_MANIFEST.json/update.zip 散件移出
  归档至 build_release_logs/<run>/update_payload/——升级产物只剩单文件
  `AUTOlive-<版本>-Update.exe`（载荷内嵌，用户只下载一个程序即可升级）；
  verify-only 与嵌入核验链路不变。
- **发版菜单冒烟开关**：一个开关同时控制冒烟一轮（含人工确认）与打包后
  冒烟二轮；缺省=跳过（用户偏好），交互菜单选项 1/3 运行时询问并把答案
  记忆到 build_release_logs/smoke_pref.json 供下轮缺省沿用；CLI
  `--skip-smoke` / `--run-smoke` 显式优先（一次性覆盖，不改写记忆）；
  无人值守（--menu）不发问按记忆裁决。跳过时清洁度门+validate+manifest
  等非冒烟断言照跑。
- **守卫**：tests/test_release_menu_build.py 新增 14 项（开关缺省/记忆/CLI
  双向优先/记忆不改写、跳过态零子进程零输入、开启态二轮管线保留、
  单文件收口散件移出+仓库 dist 副本清理+幂等、收口接线与文案口径），
  先红后绿；.gitignore 收编 build_release_logs/；发行文档（发版流程/
  装机指南）单文件口径与冒烟开关同步。VERSION 不动。

### 2026-12-27（realface 预处理 LMDB 1TB 预分配修复批——AUTO-17）

- **根因修复**：prepare_lmdb.py 写出端 `lmdb.open(map_size=1024**4)` 固定 1TB——
  Windows 下 LMDB 把 data.mdb 预分配到完整 map_size（实际数据远小于此），
  用户做 1.3.0 发版打包时被磁盘预检拦下。改为按真实输入体量动态估算
  （主口径=元数据总帧数×抽样实测 JPEG 帧大小×1.5；元数据/抽样不可用回退
  源 mp4 总大小×4；下限 128MB），对齐 prepare_feature_lmdb._estimate_map_size
  既有先例；cv2 改延迟导入（无 cv2 守卫环境走回退口径）。
- **写满防御**：MapFullError（put 与 commit 两阶段）转明确 RuntimeError——
  注明不静默截断、未提交事务已回滚、扩容建议（新 CLI 参数
  `--map_size_scale`，默认 1.0）；写出端收敛（extract_*.py 等训练态读取端
  readonly 无 map_size，Windows 不预分配，不受影响、不改）。
- **守卫**：tests/test_prepare_lmdb_map_size.py 9 项（先红后绿：估算口径
  小/大样本+主口径注入探针+回退、MapFullError 防御与无残留、真实 mp4
  小样本 CLI 冒烟：data.mdb 1TB→128MB 下限、键数齐全 23）；文档
  数据集处理流程.md 步骤 5 同步口径。VERSION 不动。

### 2026-12-27（bind 锚残余缺口处置批——voice 层取消挂点/助播答谢剥离盖章/SONG_HOLD 固化）

- **缺口①**：取消事件再挂 voice 层驱逐/顶替落点——待播放队列规则 2/3 驱逐
  与唱歌期 song_reply_replace 顶替时，被逐/被顶替的 choreo_link 条目补挂
  on_message_cancelled（pending 移除+判死+清延迟抢占）+消费台账（视为消费
  完成），静默尾巴（画面已在播而音频被删）收口；观测键
  `voice_evict_bind_cancel`；reply_link abandon 由驱逐方既有逻辑承担不重复。
- **缺口④(a)**：助播路由答谢条目剥离 choreo_link（本地外放不驱动画面/口型，
  消除口型空转；编排触发回归引擎时序出队重放；C3 preempt 令牌保留）；
  ④(b) 经用户裁决不做。
- **缺口③**：SONG_HOLD 态开始事件语义固化守卫——song hold 画面保持
  （hold_for_song 不变、不切画面），队首提升重排 pending=「画面次序跟随
  消息处理次序」（§6.6）语义延伸；AUTO-14 预期「不被提升改写」经实测否决，
  用户裁决 2026-12-27 固化现状；幽灵画面由 D2 取消回执兜底。缺口②维持现状。
- **守卫**：tests/test_bind_residual_20261227.py 9 项（先红后绿：红基线
  5 failed→落地后全绿）；图头 v2.13.8 + RUNBOOK §6.6 残余缺口处置节同步。
- **改动面**：queue_manager.py（_bind_cancel_receipt+规则 2/3 锁外收尾挂点+
  song_reply_replace 收口）、event_handler.py（_thanks_generate 助播分支
  剥离 choreo_link）、docs、tests。

### 2026-12-26（唱歌模式 D1-D3 补齐批——窗口预锁/起唱强切记账/合成人声门）

- **D1 窗口边界预锁**：人声起唱前/间奏结束前 `song_prelock_s`（缺省 3s，
  新增配置面 play_audio.song_prelock_s）硬锁——前奏借位循环与间奏窗口预检
  在剩余 < 预锁值时停止起新借位插播+收在飞等待（在飞音频播完后不再起新
  条目，不打断在播）。硬锁不随积压放宽、高优豁免（≥80）不适用。
- **D2 起唱强切+视为消费完成记账**：到期 song 段推送时对其前未消费借位/
  插播条目条目级丢弃并记账（report_consumed+choreo_link 取消回执判死+
  reply_link abandon），不再滞留队列照播（2026-11-30 §14.5 旧语义退役）。
  帧锁定播放无打断原语——强切只作用于未出队条目，在飞音频由 push flush
  替换承担。丢弃面保护集镜像队满遗弃（歌段/文案分段/S1 回复组）。
- **D3 合成侧人声门**：_synth_worker 出队判定第二门——人声段不出队合成、
  待处理消息队列只更新，前奏/间奏/尾奏静音段恢复出队；豁免复用
  synth_gate_exempt 单源（song 切片段/权重≥500/配对 pending）；积压超
  song_synth_gate_backlog_max（缺省 12）开闸防饿死。插队不变量零改动。
- **守卫**：tests/test_song_d1d3_guards_20261226.py 16 项（先红后绿）+
  test_song_interlude_sync 到期语义随 D2 裁决更新；图头 v2.13.7 +
  RUNBOOK §6.7 同步。
- **改动面**：playback_manager.py（预锁常量与三处窗口判定/强切丢弃与记账
  单点/人声门判定）、synthesis_manager.py（worker 出队门与第二门合取）、
  config.example.json（两个新键）。

### 2026-12-26（队列协同批——编排队列×待处理消息队列协同绑定 bind 锚）

- **bind 锚（用户三项裁决落地）**：gift/entrance/follow 触发命中规则时向载荷
  盖章 `choreo_link`（模式同 C3 preempt 令牌），随答谢条目入待处理消息队列
  （答谢本经 `data_priority_insert` 入该队列——AUTO-14 报告「绕过消息队列」
  表述经代码复核纠正）全链透传至播放条目与完成回执。**开始事件**（消息出队
  进入处理流程=合成 worker pop 点，非音频进播放队列——用户定义纠正）：
  DEFAULT 态条目出队即启动、SEQUENCE 态队首提升（画面次序跟随消息处理次序，
  queue 模式「在队列中管理」）；**取消事件**（恒定同类型替换）：pending 同键
  条目同步移除（幽灵序列根治）+活动序列判死（abandon_reply_link 同构镜像）
  +清延迟抢占登记。**结束回执仅作消费对账台账**（裁决 a：不挂循环锚，画面
  时长保持规则配置；出队重放点命中台账=跳过重放防静默画面）。裁决 b：编排
  满额舍弃的触发不复活画面。
- **kw_loop 死链短路（AUTO-14 候选④）**：重放点 provider 判死（链已消费完/
  废弃）→跳过重放，不再进 60s 保险丝空转（F7 根治；provider 未注册=既有语义）。
- **song_deadline_floor 抢占路径补武装（AUTO-14 候选③）**：Gap A 抢占执行的
  seq 此前无 floor 键（仅 start/interrupt/yield 三启动点武装）——song 抢占
  序列 hold 保险丝无歌曲时长下限、歌音频排队时提前离场再切回（画面跳两次）。
- **改动面**：choreographer.py（盖章/pending 与 seq 留痕/三事件引擎方法+门面/
  出队重放提取 `_replay_pending_entry`+对账短路/floor 补武装）、
  synthesis_manager.py（pop 点开始上报+`_build_play_entry` 键透传）、
  queue_manager.py（恒定替换返回形状统一二元组+bind 键收集+出锁取消上报）、
  playback_manager.py/builtin_play_center.py/audio_core.py（完成回执带
  choreo_link 三路透传）、event_handler.py（gift/entrance/follow 答谢
  extra_fields 透传）。
- **文档同步**：flowchartTD.md 图头 v2.13.6（AudioList→Compile 开始/取消两
  反馈边）+ RUNBOOK §6.6；守卫 tests/test_choreo_bind_link_20261226.py
  （23 项，先红后绿：改前 17 失败/改后全绿）；全量回归零新增失败。

### 2026-12-26（动作编排机制调查文档批——审查前机制总览地图）

- **新增 docs/动作编排机制调查-20261226.md**（纯文档，零代码改动）：动作编排
  「审查前的机制总览地图」——把分散在 RUNBOOK/队列机制调查报告/flowchartTD/
  模块运行逻辑调查/ 的编排机制收敛为审查者视角的单一入口文档，每节引用既有
  文档与代码锚点（`文件:行号`，基准 HEAD ecb486dc）。八节：功能全景（编排层
  介于消息消费与 realface 画面输出之间）；六种触发机制（gift/keyword/song/
  entrance/follow/dynamic_text 入口·判定·载荷·配置键 + COPY_SOURCE_QTYPES
  单源）；序列与画面生命周期（resident/copy_tether/kw_loop 三锚、让位挂起
  切回、插队不变量、保险丝体系、mute_window/lip 联动）；素材与命名（段名/
  显示名/目录名分层、发布链 AUTO-5 契约、主线片段选择框）；协作模块清单
  （danmaku_listener/LLM/GSV/音频队列消费链/realface render_loop/cam_daemon/
  积分·本地问答/闲时任务/答谢链——接口·数据流·依赖方向）；配置键地图
  （choreography 节全键 + 退役键 + 协作面键）；已知边界与历史病灶（四病史、
  PR #1-#3/#6/#7/#24/#26 缺陷类别、当前非缺陷清单）；审查建议入口（七类
  高风险面供制定审查计划）。
- **.gitignore 白名单补一行**：`docs/*` 显式豁免新文档（沿既有 docs 允许清单
  惯例）。

### 2026-12-25（底模 ckpt 改名批——realface.pt / lippose.pt）

- **模型改名（用户裁决，脱离上游命名）**：`models/realface/EDTalk.pt →
  realface.pt`、`EDTalk_lip_pose.pt → lippose.pt`（EDTalk-V.pt/Audio2Lip.pt
  不在范围）。全链引用面清点后统一改走新名：`train_fine_tune.py
  --resume_ckpt` 默认值、`extract_lip_pose_features.py` 底模查找与报错文案、
  `demo_EDTalk_A.py --model_path` 默认值（入库文件）；`tools/eval_finetune.py
  --base-ckpt` 默认值（承接 #31 的更名遗留修复，一并落到新名）、
  `train/trainer_audio2mouth.py` SyncNet 回退默认、`train/train_audio2mouth.py
  --syncnet_ckpt` help 示例、`train/diagnose_*.py --gen_ckpt` 默认（运行副本
  gitignored 文件，修于开发树副本）。
- **升级兼容（新名优先、旧名回退）**：新增 `realface/ckpt_paths.py`
  （`RENAMED_CKPTS` 映射单点 + `resolve_ckpt` 解析：请求新名而磁盘仅旧名→
  回退旧名并告警；显式旧名请求且新名在位→改用新名；双缺原样返回让下游报
  明确缺失）——已部署副本磁盘旧名文件不丢模型，发行包下次全量打包自然带
  新名；ckpt_paths.py 入 `COMPILE_PROTECT` 编译面（validate 自动推导断言）。
- **磁盘改名**：开发/部署副本 `D:\AI\AUTOlive\models\realface\` 两文件已
  改名（未跟踪载荷，普通 mv）；工作树经 ckpts junction 同源生效。
- **守卫**：tests/test_ckpt_rename.py 新增 3 项（解析四态+映射表锁定 /
  真机磁盘新名探针 / 全链零旧名断言——活引用白名单仅 ckpt_paths.py，历史
  记录类文档豁免，运行副本 gitignored 文件 best-effort 扫描）；冒烟=训练链
  ckpt 存在性+底模加载探针。文档同步：发版流程三层纪律（上游层模型文件名
  例外裁决）、装机指南新增第十四节（旧版升级兼容口径）、CHANGELOG。

### 2026-12-25（训练驱动脚本编译保护批——入口重构+双模式启动器）

- **训练驱动面纳入编译保护（#30 遗留面收口，用户批准口径）**：训练页/素材
  发布链按文件路径拉起的全部脚本——`train_fine_tune.py`、一键预处理编排
  `run_preprocess.py` + 预处理 11 子步脚本 12 个、`tools/eval_finetune.py`、
  `train/train_audio2mouth.py`（后者与 eval_finetune 为运行副本未入库文件，
  已同步改于开发树 D:\AI\AUTOlive\realface）——逐脚本入口重构：脚本逻辑包进
  `main(argv=None)`（argparse 构造与退出码语义零变化），保留 `__main__` 直跑
  入口（开发版 `python xxx.py` 用法不变）；`tools/eval_finetune.py` 同步
  `main(argv)` 化；`train_audio2mouth.py` 内部训练循环更名 `train_worker`
  （与 CLI main 区分，行为零变化）并补脚本目录 sys.path（编译态 -c 直调下
  `util` 包解析）。`COMPILE_PROTECT` 名单扩 16 项（单点不变），
  `build_dist.validate` 断言改为从名单推导（单文件 .pyd 在位+源码零残留+
  .pyi 存根清零；`--skip-compile-protect` 时回源码断言）。
- **训练页/素材发布链启动器双模式**：`runtime.training_launch_cmd`（与 #30
  serve 面 `compiled_launch_cmd` 同判据）：编译态（同名 .pyd 标记在位）→
  `python -u -c "from <模块> import main; main()"` 直调；开发态 → 按文件路径
  源码执行（-u 与 stdout 逐行/进度条回显语义不变）。接入点=`train_streamer
  pipeline` 四阶段拉起 + `realface_realtime/materials` 三拉起
  （crop_head_video/mark_occlusion/prepare_gaze_data）；`run_preprocess` 的
  11 个子步骤在编译态经其内部 `launch_step_cmd` 同款 -c 直调子脚本 main()；
  pipeline preflight 的运行副本存在性判据放宽到「源码 .py 或 .pyd 任一在位」。
- **守卫**：tests/test_compile_protect.py 扩 4 项（训练驱动面名单覆盖/
  启动器入口名单⊆编译名单/双模式决策/存在性双态）；tests/
  test_train_entry_equivalence.py 新增（16 脚本逐一「源码直跑==模块调用
  同参数同退出码」+run_preprocess --dry_run 功能探针）；tests/
  test_train_pipeline.py 扩预检双态 3 项（编译态不误报副本缺失/源码态等价/
  双缺仍拦截）。基线对照：聚焦子集 9 项既有失败（环境性）零新增。
- **真机验收**：编译态（.pyd 在位）训练页一键训练链四阶段走通（短训练冒烟，
  TrainPipeline 原生编排：预处理 11 步→底模微调 4 iter→评估→口型微调 2 epoch
  →自动部署 tuber/smokerole+数据联接成功）；另做零源码试验（编译名单单文件
  源码全删复刻发行包态）：run_preprocess 11 子步全部经 `-c` 直调跑通 +
  train_fine_tune 4 iter 跑通。
- **顺手根修（冒烟发现，既有缺陷）**：`tools/eval_finetune.py --base-ckpt`
  默认值指向不存在的 `ckpts/RealFace_lip_pose.pt`（EDTalk→RealFace 更名时
  底模文件未更名）——训练页阶段 3 评估自更名以来必败；默认值对齐真实底模
  `ckpts/EDTalk_lip_pose.pt`（该文件为运行副本未入库文件，修于开发树副本）。
- 文档同步：发版流程阶段 1.5（名单/入口适配/残留口径/代价）、装机指南
  附录 A1（训练驱动脚本明文→全编译，残留=train/ 支撑包与 datasets）。

### 2026-12-25（预存测试失败清理批：worktree 全量 60 failed + 4 errors → 0 failed / 0 errors 三连跑全绿）

- **收口结果**：fresh worktree 环境（runtime312 解释器）全量回归从
  60 failed + 4 errors（2026-12-25 run1 实测，全部预存失败）收口为
  **0 failed / 0 errors**，3 次连跑同集（3714 passed / 112 skipped，每条
  skip 带 reason）。新基线口径与装机环境缺项清单入 docs/开发环境搭建.md §6，
  对账基线 tests/_baseline_known_failures.json 置空集。
- **测试环境三纪律收口（conftest，52955e11/T7b 延续）**：①首启零配置镜像
  ——会话起 root 无 config.json 时以 config.example.json 复制落位（webui.py
  bootstrap #5 同语义；原先全量 run 中途由 init_config 写者意外生成缺省
  config 造成「先红后绿」假象，实测 config.json 在 84% 进度处才落盘）；
  ②config.json 写者隔离——task_02/task_08 的 init_config 写者改落 tmp 模板
  副本，cwd 相对真实 config.json 零写面；③torch/cv2 快照恢复不再回删真模块
  ——lazy import 的真 torch 被删键后二次 import 会 TORCH_LIBRARY 双重注册崩
  （gsv module fixture 4 errors 实证，单文件可复现）。
- **幽灵模块污染根治（test_r2_tray_17）**：_run_start_tray 裸
  `del sys.modules['frontend*']` + sys.path 插入不还原，frontend.main 被
  换成新副本——后续测试 monkeypatch（如 test_status_bar 报警桩）全脱靶，
  全量序 test_monitor_peripheral_death_module_alarm 稳定红（单文件绿）。
  改快照恢复后身份稳定，脱靶消失（幽灵类同构教训，2026-10-29 gsv 先例）。
- **db 连接池线程泄漏根治（utils/db.py）**：每 SQLiteDB 实例派生一个
  while True 永不退出的清理线程，全量套件累计 2600+ 残留守护线程，
  teardown 期与 pytest 输出捕获竞态偶发挂死（pytest-timeout 180s 全进程
  杀，run2/run5 两证，同坠 test_integral_window_semantics teardown）。
  根修：`_stop_cleaner` 事件 + close_all 置位自然退出；收尾日志移出
  `_lock` 临界区消解锁序交叉。附带全量耗时 9:15 → 5:01。
- **环境缺项 skip 收口（每条带 reason，装机产物不入库）**：fastrag-python
  vendored 源（test_fastrag_stream 4 类 + FastragSystemRole）、apps/gpt-sovits
  GSV fork 源（gsv 守卫 5 项）、apps/rvc fork i18n、faster-whisper 本地模型、
  realface/ckpts 装机 junction、config.json 部署现值快照（alloc 现值守卫）
  ——fresh worktree skip，装机环境实跑。
- **真缺陷修复两例**：①config.example.json 系统设置组残留两个死入口
  （local_dir_endpoint/config_template，tab_mapping 已无对应页）——漂移
  守卫（test_task_07_new TestDriftGuard）改指部署模板后实锤，删除对齐；
  ②test_train_pipeline 解释器回退链测试补候选链尾桩（外部 D:\AI\RealFace
  装机路径桩定为临时文件，回退逻辑照常全链走真）；test_rename_completeness
  allowlist 补 build_dist.py 的 demo_EDTalk_A 上游文件名引用行（上游血统
  语义，与 copy_realface.py 豁免同性质）；test_integral_pre_dedup 首条播报
  竞态收口（晚到的异步挂载点结果污染 clear 后断言）。
- 验证：全量 3 连跑 0 failed / 0 errors（run6/7/8）；批前红基线 run1 全量
  留档对照（60 failed + 4 errors 清单逐条定性归组）；auto_review 额度不可用，
  验证=守卫+回归对账。
线修正 off 启动崩溃根修批）

- **视线修正 off → exit=52 根修（实测定案）**：`realface_realtime.gaze_correction=off`
  启动 → `gaze_corrector=None` → `'gpre'` 计时键永不写入 → 渲染线程 5s FPS
  节拍段 `_timing_summary` 直取下标 KeyError('gpre') → 渲染线程整体死亡
  （帧熔断只护 `_process_frame`，不护节拍段）→ 产帧停滞 → T1 心跳看门狗
  ~35s 后 `os._exit(52)`（用户表象：「外围程序退出（exit=52）」，2026-12-25
  09:04:50 批实拍）。根修：`_timing_summary` 读端 `.get` 容错（未写入键
  静默跳过）+ `__init__` 预登记 `'gpre'`（与 694009de d2h/blend/ccomp 同
  约定双保险）；连带覆盖 `gaze_eye_source='rendered'` 同族缺键面。同批修复
  `_watchdog_kill` 的 `faulthandler.dump_traceback(limit=)` 非法 kwarg
  （TypeError 被吞 → C 扩展挂死点的 C 帧栈诊断面丢失——本次实拍全线程栈
  系 `sys._current_frames()` 路径所救）。gaze on→off 热切无此问题（off 热切
  409 拒绝，语义不变）。
- **手动切换画面独立版块（用户需求）**：『数字人 → 画面设置』「手动切换
  画面」自推理配置卡拆出为独立卡片；片段名称文本输入框改为选择框——选项=
  动作编排素材库「主线」片段（webui `/realface_materials` 清单 type 严格
  过滤，8s 心跳+签名比对防折叠），显示名/目录名分层沿用 #3 约定（下拉显示
  中文显示名、提交目录名）；`/segment/switch` 提交链与 F7 编排互锁确认弹窗
  不变；无持久化键（原输入框为临时态，存量无迁移面）。
- **fastrag exit=3 定案（未修，挂账 TODOS）**：2026-12-25 09:05 实拍 fastrag
  首启 uvicorn bind 11420 报 winerror 10013 → sys.exit(3)。与视线修正 off
  无关（独立问题，非启动序列连锁）；同日后续重启均正常绑定自愈；疑因=
  上一会话孤儿实例持端口或 Windows 动态端口保留漂移，候选修法挂 TODOS.md。
- 守卫：tests/test_render_watchdog.py +3（gpre 登记/_timing_summary 容错/
  faulthandler kwarg 源级守卫，runtime312 段先红后绿 15 绿；RealFace 守卫
  子集 127 绿）；tests/test_visual_body_manual_segment_card.py 4 项 +
  tests/features/test_visual_body_ui_smoke.py 构建冒烟（对 HEAD 先红后绿）；
  全量回归对照（主环境基线 58 failed/3454 passed → 改后 58/3458，零新增，
  1 例 time-sensitive 冷却抖动 4 连跑复核排除）；auto_review 组织额度不可用，
  验证=守卫+回归对账。

### 2026-12-24（画面输出：显示画面预设——横屏/竖屏 × 1080P/2K 统一画布分辨率批次）

- **显示画面预设（用户定案，AUTO-10 调查转实施）**：『数字人 → 画面设置 →
  虚拟摄像头』卡新增「显示画面」下拉——横屏/竖屏 × 1080P/2K 四组合
  （1920×1080 / 2560×1440 / 1080×1920 / 1440×2560）+「默认」；设定落
  `realface_realtime.canvas_w/canvas_h`（后端已消费键单一来源，启动编排经
  `--canvas-w/h` 下发），**数字人服务重启生效**；缺省=1280×720 历史行为
  （存量部署零突变）。设定后虚拟摄像头输出恒按设定分辨率：素材 contain
  等比缩放、空白区域背景填充（不拉伸）；合成层旁路帧经 `fit_fallback`
  保底仍适配画布尺寸——设备分辨率不随素材原生尺寸漂移（横竖屏忽变+
  清晰度劣化病灶路径根修）。
- **旁路保底（行为取舍，AUTO-10 证据定案）**：合成层 disabled（构造失败
  占位/连续 150 帧自动旁路）出帧经 `CanvasCompositor.fit_fallback` 最小
  contain 适配（深色底、无段配置），`/status` `composite.fallback` 计数
  可观测；显式 `--no-composite` 仍原生直出（上游语义保留）；realtime_serve
  构造失败降级为 enabled=False 占位而非 None（直出漂移路径封堵）。
- **2K 性能先证**：合成层逐帧实测 1280×720≈3.9ms / 1920×1080≈0-10.7ms /
  **2560×1440≈13.0-13.9ms**（素材恰为画布尺寸时直通豁免≈0ms），均在
  40ms@25fps 输出节拍线内；实测方法与边界见 RUNBOOK「显示画面」节。
- 守卫：tests/test_display_output_config.py 22 项先红后绿（四预设画布尺寸/
  旁路保底适配/pristine/stats fallback 计数/ring 2K 容量/前端预设表+落盘
  接线+重启提示+合成禁用告警/启动链缺省 1280×720 回退守卫）；全量回归
  对照基线零新增（auto_review 组织额度不可用，验证=守卫+回归对账）；
  文档 RUNBOOK「显示画面」节 + 模块调查 03 补注 + 参数生效语义矩阵补行
  （flowchart 链路结构零变化不改图）。

### 2026-12-24（动作编排：关键词规则主线自动循环延长——kw_loop 批次）

- **kw_loop 锚**：弹幕关键词触发（reply_link 链锚，comment_handler 识别中枢前
  生成的念白+LLM 回复配对链 id 经 keyword_hub→on_keyword 透传）的规则序列主线
  自动循环至回复链消费完成再离场回默认——修复「长回复画面早退→礼物答谢画面
  vs 弹幕回复音频错位」（用户实测洗洁精案例）；闲时未格式化条目触发 keyword
  规则复用 copy_tether 文案内容锚；格式化直投 12-22 批次已具备循环不变。
- **终结判定**：on_audio_complete 新增 reply_link 参数（RealFace
  _notify_choreo_complete / builtin _fire_completion→audio_core 双路透传）——
  链回执（comment/read_comment）命中锚+reply_link_alive provider 判死（两队列
  无链残留 ∪ _llm_inflight ∪ 念白配对 pending ∪ 播放器内部/在播条目）→
  copy_done 登记主线终结；保险丝+链活跃双防线防早退/永循环（R-3 同构）。
- **让位/切回**：kw_loop 序列具名状态归 RESIDENT——更高/同权重 standard 触发
  按 resident 让位语义切走挂起（挂起锚 anchor_kind=keyword+链锚），对方播完
  重播 enter 切回循环主线；挂起期链消费完跳过切回直回默认（⑦-B 同构）；
  keyword 锚挂起期新 dynamic_text 不重定向锚（copy 锚既有 resident_updated
  语义不变）；歌曲起播 RC2 对 kw_loop 同样挂起切回。
- **不变量**：音频队列零改动（插队不变量构造性保持）；copy_tether/resident
  既有语义零变化；无 reply_link 触发（模拟触发/旧调用）行为与现状一致。
- 守卫：tests/test_choreo_kw_loop_20261224.py 18 项先红后绿（挂锚/循环不早退/
  消费完离场/链回执过滤/锚刷新/保险丝收尾+provider 续期/礼物切走切回/queue
  模式不破坏/挂起期消费完跳切回/挂起不重定向/闲时未格式化/载荷透传）；
  文档 flowchartTD v2.13.5 + RUNBOOK §6.5。

### 2026-12-24（发行线收官批：发版菜单——管线编排入口）

- **发版菜单**：Scripts\build_release_menu.bat（GB18030+CRLF 薄启动器，
  与 diagnostic_mode.bat 同编码纪律）+ Scripts\release_menu.py（编排层）——
  选项 1 完整发行版（组装→冒烟一轮含窗口可见性/8086 断言→打包分卷+安装器→
  冒烟二轮分卷校验+跨卷抽样≥24）/ 2 增量更新包（基线 diff→pack-builder→更新器
  exe→verify-only）/ 3 完整+增量（增量自动排在打包前——--package 会删组装树）/ Q。
- 复用不复制：只编排既有管线脚本；日志落 build_release_logs\<时间戳>\，
  失败给日志指引并暂停；参数透传 --menu/--skip-build/--skip-smoke/--baseline/--out。
- 守卫：tests/test_release_menu_build.py 20 项（bat 编码纪律/接线、参数解析、
  菜单分支调用序列 mock、上次发行版探测、基线解析、冒烟工具面），
  pre-batch main 上 17 error+3 fail（先红）后全绿。
- 文档：装机指南「附：开发者构建入口」节；发版流程顶部指向菜单入口。

### 2026-12-23（发行线第二批·批 3：4e 托盘最小化——关窗≠退出，托盘常驻）

- **托盘常驻**：native 模式下父进程挂 pythonnet WinForms NotifyIcon（零新增依赖），
  菜单「显示 AUTOlive」恢复窗口、「退出 AUTOlive…」中文确认后经 WindowProxy.destroy 
  → closed 事件 → 既有 stop_and_exit 收尸链（无新停服路径）；双击图标恢复窗口，
  首启气泡提示（图标复用 logo.ico 两态分流，专用线程消息泵不阻塞主进程）。
- **关窗语义**：close_to_tray（默认开）→ 关窗=隐藏进托盘、无确认弹窗；子进程侧 
  patch _NativeWindowProcessCapture.run 装 closing 否决（window.native.Hide() 直调 
  + return False——pywebview 包装 hide 在 FormClosing 内嵌套 Invoke 死锁，尖刀实证禁用）。
  显式关闭该键 → 旧语义（关窗=退出，确认弹窗保留）；托盘启动失败自动回退旧语义
  （绝不出现「隐藏却无托盘」孤儿态）；浏览器回退模式零变化。
- **挂账闭环**：「关窗确认英文弹窗」按托盘语义消解——确认仅在托盘显式退出时出现且为中文。
- **尖刀实证**（AUTO-8 §2.3 两不确定点）：WebView2 closing 否决全链（否决/隐藏/show 
  复现/二次否决/destroy）+ NotifyIcon（图标/中文菜单/气泡/消息泵/干净退出）均 PASS。
- **守卫**：tests/test_window_mode_build.py 扩 9 项（语义分流/否决接线/禁用嵌套 hide/
  回退兜底/菜单中文/destroy 链复用/泵 daemon/lazy CLR），修复前 main 上 9 红后绿。
- **构建配置**：ctypes 显式收编（--include-module=ctypes）——pythonnet/clr 收编后 frozen
  启动报 Nuitka_ImportHardModuleEntry ctypes 硬导入失败（真机实证），显式 include 修复。
- **真机验收**（frozen exe，2026-12-24）：①托盘模式 E2E 全过——窗口在/8086 在→关窗
  隐藏+句柄存活+服务存活+进程存活（关窗≠退出）+托盘启用日志；②close_to_tray=false
  回归全过——关窗弹确认框、确认后优雅退出（15s 内收尸链走完、端口释放）。

### 2026-12-23（发行线第二批·批 2：4d 增量更新——update.zip 更新包 + 更新器 Update.exe）

- **更新包构建器**（Scripts\build_update_pack.py）：两棵 dist 树全量逐文件 SHA-256 diff
  → STORE 压缩 AUTOlive-<toV>-update.zip + UPDATE_MANIFEST.json
  （format autolive-update-manifest/1：from_versions/to_version/逐文件 sha256+bytes/删除清单/zip_sha256）；
  超 7GB 自动切分 .partNN + *.update.volumes.json（复用安装器 VolumeSpanReader 装机端读回）。
- **更新器**（Scripts\updater\updater.py，tkinter 三页向导 + --cli）：find_pack → 清单结构校验
  → 包体 SHA-256 校验 → 目标版本锚校验（BUILD_MANIFEST ∈ from_versions）→ 在服探测
  （端口 + 进程双查，运行中拒绝）→ 空间预检 → 变更文件备份（update_backup_*+BACKUP_MANIFEST）
  → 落盘（与安装器共用 _safe_target）→ 逐文件哈希读回 → 删除清单 + 空目录修剪；失败自动回滚。
- **构建器配套**：Scripts\build_updater.py（Nuitka onefile AUTOlive-<toV>-Update.exe，
  requireAdministrator manifest 默认，--no-uac 冒烟勿分发）；与批 1 安装器同形态。
- **范围守卫**：触及 runtime312/\ 或 models\ → 拒绝并明示「请走全量包」；
  变更总量超 15GB → FULL-PACK REQUIRED 拒绝（该版次改走全量包）；from==to 版本拒绝。
- **验证**：tests/test_update_pack.py 8 项 + tests/test_updater_core.py 12 项全绿
  （版本不匹配/缺 manifest/已更新/在服/损坏包/哈希失败回滚/逃逸条目等三类负向先红后绿实证）；
  1.2.0 真分卷 56.33G/384742 文件解包基线 → 假想 1.2.1 全链实跑（见 PR 验收记录）。
- **文档**：装机指南增「三、增量更新」节；发版流程增「增量更新包」节 + 守卫门两行。

### 2026-12-23（发行线第二批·批 1：④安装器化 4b——真安装器 Setup.exe + 跨卷流式解包）

- **真安装器**：Scripts/installer/ 自研 Nuitka 安装器（installer.py 核心 + GUI 向导
  + installer.cmd 壳），产物 `AUTOlive-<V>-Setup.exe` 带 requireAdministrator
  manifest（分发必带）；装机端全程不落合并中间档，无注册表，卸载语义=删目录。
  `--no-uac` 仅构建机免 UAC 冒烟变体，勿分发。
- **跨卷流式解包**：分卷 zip（merge_volumes.ps1 交付物）装机端由安装器内
  MultiVolumeZipReader 流式读取——顺序读 part01..partNN + volumes.json 校验，
  跨卷条目无需合并落盘；merge_volumes.ps1 原样保留为高级/排障回退路径。
- **管线挂接**：build_dist `--package` 阶段挂接安装器构建（Scripts/build_installer.py），
  产出 Setup.exe 与分卷同目录；发版流程增「阶段 3.5 安装器冒烟」（--verify-only
  校验链 + 跨卷抽样解包 ≥24 条目）与守卫门两行（reader 守卫 / 装机端全链）。
- **验证**：1.2.0 真分卷 7 卷 56.4G 抽样解包 24/24 条目成功（1.6s）；守卫测试
  tests/test_installer_volume_reader.py 17 项 + tests/test_dist_release_guards.py 绿。

### 2026-12-23（发行 1.2.0 重新发行：④安装器化批随包，#12 738617f3）

- **版本升号** 1.1.1 → 1.2.0（有功能性质的包变更）：④安装器化 4a 随包——快捷方式
  初始化脚本（init_shortcuts.ps1，桌面/开始菜单/诊断模式三 lnk）、WebView2
  Evergreen Bootstrapper 随包（webview2_missing 弹窗一键安装）、SmartScreen 首启
  三步图解、**运行时净化**（dist 副本裁剪 27 strict + 7 UNKNOWN 零引用包，
  裁剪清单见 BUILD_MANIFEST.pruned_runtime_packages；交付包内 GPL/AGPL/LGPL
  义务载体清零——许可裁决①维持 GPLv3，2026-12-23 用户定案，商用走服务收费）。
- 诊断模式 = diagnostic_mode.bat（捆绑 runtime/ffmpeg 环境前插 + KMP 开关 +
  源码链 webui.py，最小化控制台）。

### 2026-12-23（④安装器化批 4a：快捷方式/WebView2 随包引导/SmartScreen 图解/运行时净化）

- **快捷方式自动创建**：包根新增 `init_shortcuts.ps1`（幂等可重入）——桌面 +
  开始菜单「AUTOlive」主程序快捷方式 + 「AUTOlive 诊断模式」（最小化控制台承载
  `runtime312\python.exe webui.py` 源码链回退，native CEO 4.2 预案落地；与主程序
  共用配置/模型）。装机指南「四、首次启动」改写为含初始化步骤的六步流程。
- **WebView2 Evergreen Bootstrapper 随包**：`MicrosoftEdgeWebview2Setup.exe`
  （微软官方 fwlink，2,001,120 字节，SHA-256 `8d44f412…9639309` 守卫锚定）进
  build_dist ROOT_FILES 平铺到包根；`_offer_bundled_webview2_install`：webview2_missing
  时弹窗「是否立即运行随包安装器」→ 是则拉起 `/install`（装完重启恢复窗口），
  拒绝/无包降级原提示弹窗；licenses/ 增微软再分发 NOTICE。离线机器指南记
  Standalone 获取方式。
- **SmartScreen 首启三步图解**：装机指南 FAQ #1 改为逐步处置 + 分发前置提示要求
  随发说明；代码签名证书（OV/EV 费用与主体）记为可选裁决挂账，本批不动。
- **运行时净化（许可裁决①随批卫生动作）**：build_dist 新增
  `prune_unused_strict_packages`——按 data/license_audit.json 裁剪 dist 副本中
  AUTOlive 零引用的 27 个 strict（GPL/AGPL/LGPL）+ 7 个 UNKNOWN 未使用包
  （精确名三形态+dist-info 匹配，绝不做前缀匹配防 "h" 脏名误删
  huggingface_hub；只动 dist 副本不碰开发环境），裁剪清单写入
  BUILD_MANIFEST.pruned_runtime_packages 供回查。效果：交付包内 GPL/AGPL/LGPL
  义务载体清零（AUTOlive 自身 GPLv3 除外）。已知取舍：apps/gpt-sovits 自带 GUI
  （唯一 PyQt5 引用处）在裁剪后不可手动启动，hosted 推理链不受影响。
- **Scripts/installer/build_install_package.md** 标注已被 build_dist 管线取代
  （首版决策记录保留）。
- 守卫 +6：init_shortcuts 语义、Bootstrapper SHA 锚定+ROOT_FILES 接线、prune
  精确匹配（含 "h" 陷阱防误删）、弹窗引导三场景（mock Win32/子进程）。

### 2026-12-22（发行 1.1.1 重新发行：native 窗口根修，#10 ca79d551）

1.1.0 装机实测（目标机=开发机，WebView2 在位）：8086 可进、**无独立窗口**、双
AUTOlive.exe 存活、日志零报错。根修与守卫：

- **根因**：config.json `webui.port` 是字符串 `"8086"`，frontend/main.py run()
  直读未收敛 → `ui.run(port="8086")` → nicegui native 窗口子进程
  `helpers.is_port_open` 的 `socket.connect((host, "8086"))` 在 Nuitka frozen
  环境抛 `TypeError`（str 不可作整数；源码 getaddrinfo 路径容忍 str，开发期
  从不暴露）→ 异常被吞、子进程永久卡端口等待循环（py-spy 钉死该行、无 CLR
  加载）→ `webview.create_window` 永不执行。
- **修复**：`_coerce_webui_port`（str→int 收敛，异常/越界回退 8086）+ run()
  调用点收敛；守卫 test_coerce_webui_port（映射矩阵+调用点源码断言）。
- **同批（#10 前序提交）**：native 预检回退态用户可见化——frozen 回退态弹一次
  可行动 MessageBox（webview2_missing/webview_missing/precheck_error 三类文案，
  含 Evergreen Runtime 下载链接）+ webview2_missing 日志修复指引；装机指南
  环境要求表补 WebView2 行、FAQ #8 弹窗行为、#9 双进程设计说明。
- **冒烟盲区补上**：发版流程冒烟一轮新增「窗口可见性断言」——不得只看
  「native 窗口模式启用」日志行，必须 EnumWindows/MainWindowTitle 实证可见
  （修复版装机目录实测：`title='AUTOlive' vis=True rect=(290,290)-(1756,1206)`）。
- 1.1.0 分卷含缺陷 exe，由本版 1.1.1 取代（旧分卷留存）。

### 2026-12-22（闲时文案实测根修批次：文案源序列终结与规则类型解耦）

- **用户实测根修（log 实证 2026-12-22 10:25-10:35）**：闲时文案「关键词|文案」
  触发 keyword 型规则后画面规则"永不完成"——后续触发全部
  `未触发[in_progress]`（同规则 main 未完成）或 `preempt_pending`（无缝主线
  保护登记抢占）。根因三层：
  1. **主因（编排存量缺口，动态文案 T3 路径 keyword 型规则同样存在）**：
     文案消费终结机制（copy_done，"文案播完→主线终结→离场回默认"）只在
     dynamic_text 型规则（resident 序列）生效——keyword 型规则被文案触发
     序列非 resident，主线按素材全时长播放（实测配置 main=491.64s 长视频，
     阻塞一切触发 8 分钟）。
  2. **次因（闲时路径新缺口）**：copy_done 回执识别链硬编码
     `qtype=="trends_copywriting"`（on_audio_complete 两处门、
     copy_pipeline_alive、copy_groups_pending、resident 挂起回执续期）——
     闲时文案回执 qtype=`idle_time_task` 不被识别，即使 dynamic_text 型
     规则被闲时文案触发，也只能靠 60s 保险丝收尾。
  3. **三因（本批直投分支缺陷）**：关键词命中但 main 未完成/无缝保护
     （in_progress/preempt_pending）也触发整段文案回退——整段文案含其它
     关键词会误触发他规则（log 实证 10:27:02：关键词命中 new_rule
     in_progress 后回退误匹配「测试一」登记抢占）。
- **修复**：
  - `utils/orchestration/choreographer.py`：文案源触发（dynamic_text）启动的
    序列挂 `copy_tether`——copy_done 终结与规则类型解耦（keyword 型规则被
    文案触发同样按「文案播完→主线终结→离场」收尾）；`resident` 让位/抢占
    语义零变化（copy_tether 为独立新增锚，_start_sequence/_interrupt_sequence/
    _suspend_hold_for 三启动点统一挂锚；resident_copy 完成对齐锚注入与
    刷新同步放宽到 copy_tether 序列）；主线循环扩展到 copy_tether 序列。
  - **`COPY_SOURCE_QTYPES` 单源常量**：文案源队列类型
    （trends_copywriting + idle_time_task）收编全部回执识别门
    （on_audio_complete/copy_pipeline_alive/copy_groups_pending/挂起回执
    续期）；新增文案源在此登记，禁止各判定点再写死单类型。
  - `utils/handlers/event_handler.py` + `utils/task_scheduler.py`（动态文案
    同语义同步修复）：编排直投改判定细分版 `on_dynamic_text_reason`，
    **仅 no_match 回退整段文案**；in_progress/preempt_pending 不回退。
- **守卫测试**：`tests/test_choreo_copy_tether_termination_20261222.py` 17 项
  （copy_tether 挂锚与规则类型解耦/闲时回执识别与主线终结/B1 结构条件保持/
  循环扩展与保险丝收尾/copy_pipeline_alive 与 copy_groups_pending 单源收编）；
  闲时文案消费链守卫补 in_progress/preempt_pending 不回退 2 项。

### 2026-12-22（闲时文案「关键词|文案」接入批次）

- **闲时任务-文案模式接入「关键词|文案」指定识别**（与动态文案 T3 同格式同语义，
  示例 `水杯|这款水杯的容量是550ml.比水壶还大`）：首个半角/全角竖线为分隔符，
  关键词侧 NFKC+去空白，多竖线首个生效。格式化条目指定关键词直投动作编排
  （`on_dynamic_text` 关键词优先，未命中回退整段文案匹配），**不再进关键词识别
  中枢**（文案内其它关键词不识别，防误触发）；文案部分照常播报。编排
  no_match/未启用/异常只影响画面，文案照常入播放链（正交声明）。
- **解析单源化**：动态文案 `_split_kw_copy` 闭包提升为模块级
  `utils/task_scheduler.py: split_kw_copy`，动态文案与闲时文案模式共用同一实现
  （防两处独立实现漂移——本仓库键集漂移先例教训）。闲时链在变量替换与 brackets
  随机段之后拆分：`[a|b]` 随机段竖线不误拆。
- **向下兼容**：无竖线/关键词空/文案空 → 整条文案照旧走既有 idle_time_task 源
  中枢识别链，存量配置行为零变化。
- **守卫测试**：`tests/test_idle_kw_copy_split.py` 24 项（解析单源守卫、do_task
  派发拆分、brackets 不误拆、消费链 hub 跳过/关键词直投/未命中回退/正交降级、
  端到端）；动态文案既有 T3 守卫 test_t9_dynamic_copy.py 21 项全绿。
- **文档与图**：flowchartTD v2.13.3 新增 Idle→|关键词直投·格式化条目|→Compile 边
  （改链必改图）；动作编排 RUNBOOK 浸泡验收清单补同格式联动项；参数生效语义矩阵
  闲时任务行补 ⑤b 格式语义；闲时文案列表 UI 补格式提示 tooltip。

### 2026-12-10（发行第二阶段：桌面图标+主程序窗口化，commit b0038432）

- **图标三消费单源**：`--windows-icon-from-ico=logo.ico`（exe 资源）+ `ui.run`
  favicon 参数兼浏览器 favicon 与 Windows native 窗口图标（ui_run.py），一文件单源。
- **frozen 态 native 窗口**（pywebview+pythonnet）：`_resolve_native_mode` 纯函数
  预检式回退 fail-closed（import webview + WebView2 注册表双查）；控制台退役
  （`--windows-console-mode=disable` + `--force-stdout/stderr-spec`，窗口子进程
  stderr 为唯一诊断源）+ `sys.excepthook` MessageBoxW + stdout devnull 兜底。
- **spawn 重入双保险**：freeze_support 最前 + bootstrap_frozen 进 `__main__` 守卫；
  窗口 watcher Process 子类模块级定义（spawn unpickle 拒绝闭包类）。
- **重启路径重做**：Popen 新实例→destroy 主窗口→正常退出链收尸；端口预检 3s
  宽限重试防双击/重启竞态；三处 Popen CREATE_NO_WINDOW（禁控制台后黑窗根修）；
  主系统 stdout 落盘 log/main.log；on_shutdown 收尸条件化（仅 frozen+native）。
- **构建管线**：nofollow 防洪闸扩展 torchvision/sklearn（nicegui 惰性导入在 conda
  环境拖入 torch 家族 8.2GB，尖刀实测收窄到 762MB）；verify_dist 新增
  Python.Runtime/WebView2Loader rglob 断言 + ui/ 退役反向断言；robocopy /XD .git。
- **守卫**：tests/test_window_mode_build.py 34 项绿 + Scripts/spike_native.py
  可复现验证工具。

### 2026-12-08（发行版收尾批次：端到端打包管线+验证守卫+许可收口+发行文档，commit 3e655f4b，autoplan main-autoplan-20261205-100410 终门 p1a 批准）

- **版本单源**：仓库根 VERSION 文件（build_dist.py 自动读取，缺失 fallback 1.0.0）。
- **打包管线**（Scripts/build_dist.py + finalize_dist.py + license_audit.py +
  merge_volumes.ps1）：config/ 运行时目录随包（缺目录=多文件配置静默降级+GSV
  拉起即死，validate 增三断言）；models/rvc 自训声音模型文件级排除+反向断言；
  磁盘预检每阶段入口（<135GB 早停）；`--package` 打包阶段清洁度 fail-closed
  （config.json/log*/data/cookie/.nicegui/*.bak 出现即拒绝）→zip store→流式切分
  8GB/卷→逐卷 SHA-256→volumes manifest；BUILD_MANIFEST 分层哈希（≥10MB 或关键
  类型逐文件 86923 个，小帧图聚合——39 万文件全量哈希实测 2.5h+ 不可用）。
- **守卫**：tests/test_dist_release_guards.py 9 项（编译面泄漏/example 干净度/
  体积清单基线/切分合并纯逻辑）；冒烟两轮全绿（一轮 dist 拷贝干净环境首启
  bootstrap 8 步；二轮装机端合并+tar 解压实测）；2026-12-08 机构目标机器装机
  启动实测通过（北极星达成）。
- **配置净化**：config.example.json 39 处开发机残留→0（paths/模型键/voice_profiles/
  代理/房间号占位化）。
- **许可收口**：licenses/ 7 份随包（GSV/RVC/AICoverGen MIT + Nuitka
  AGPLv3/LICENSE-RUNTIME/NOTICE + Python PSF）；Scripts/license_audit.py 607 包
  盘点（27 strict 实用面 0 命中，data/license_audit.json 随包）；VB-Cable 定案
  不随包走装机指南引导下载；docs/发行/ 成文（装机指南/发版流程/nuitka许可结论/
  tuber资产确认清单）。剩余：AUTOlive 自身许可声明待用户裁决（许可核查清单
  第四节第 7 项）。

### 2026-10-27（助播并行消费线完整化批次，/autoplan main-20261026-214845 终门 rec 批准）

- **T0 主匹配器热修（独立先行提交 19df2ca6）**：`Common.calculate_similarity`
  此前从未存在——find_answer/find_similar_answer 调用恒 AttributeError 被吞，
  主知识库文本匹配运行时 100% 失败（完美命中也 None；chat_type=local_qa 全量
  未命中、LLM 托底静默失效）。新增归一化相似度+精确短路；find_answer/
  find_similar_answer 合并单实现（两函数体本完全相同）。守卫 13 项。
- **触发类型 v2**：`assistant_anchor.type` 收敛为十项合法值（AI对话=原 comment
  改名、聊天=新增（含聊天页消息与复读内容——复读归拢，勾选后复读走助播外放
  不再抢占数字人、未勾选维持 999 原链）、念弹幕/礼物/入场/关注/定时任务/
  闲时任务/积分/点歌）；本地问答-音频/图像识别定时任务/按键映射移除。存量
  type 经 settings._ensure_defaults 幂等迁移（comment→ai_chat、reread/
  reread_top_priority→chat、三项删除；未配置=空集行为零变化）。
- **十生产端真实路由**：新增 `utils/handlers/assistant_router.py` 中央路由助手
  （数据驱动路由表 (产线,来源)→勾选键；此前 14 选项仅 song 一项接线）——
  comment LLM 回复、复读、答谢三件、定时任务、闲时任务 text 类、积分（先行
  判定不被 AI对话 误捕获）、念弹幕回放、聊天页 chatbox 消息、主 KB 命中产线
  （来源勾选时改判助播）、点歌文案（R4 收编）全部接线，勾选即生效。
- **助播知识库闭环**（此前 local_qa 配置零消费）：音频匹配（标题三级归一：
  精确→包含→相似度；档位映射 包含关系=①+②/相似度匹配=①+②+③）→文本匹配
  （一问一答 TXT 单格式：`问题|答案`，[1|2] 随机括号兼容切分）→主 KB（门控）→
  LLM 原链；匹配器升级 jieba 分词混合评分（max(字符, 词集 Jaccard×长度惩罚)，
  词条加载时预分词随 mtime 缓存；jieba 不可用自动降级纯字符）。
- **助播音色接线**（此前 audio_synthesis_type 零消费）：助播消息按
  assistant_anchor.audio_synthesis_type 合成（连字符值规范化 edge-tts→edge_tts，
  非法/空回落主链音色告警一次）；音色下拉对齐主链选项集。
- **UI 修复与观测**：触发类型 checkbox 补落盘（原实现无 _auto_save 无
  on_value_change，勾选重启即失效——F2）；文本匹配格式下拉退役 json 项（F6
  实证两格式同一加载器，存量迁移 text）；路由观测面板（最近决策+累计计数，
  新增只读端点 GET /assistant_anchor/route-stats）。
- **实施中发现并顺带修复**：①`local_qa_render` 调用不存在的 random_bracket_value
  （实际为 brackets_text_randomize）——[1|2] 随机语法自始静默失效（F11）；②
  念弹幕缓冲 task_data["read_comment"] 零生产者（timer 回放永远空转）——恢复
  弹幕链生产者（过滤后弹幕入缓冲，上限 500）。③主 local_qa 阈值标定：混合
  评分语料分布 high 0.727-0.909 / miss 0.000-0.429，example 默认 0.8→0.6
  （存量用户显式值不动）。
- 守卫：tests/test_assistant_anchor_routing.py 64 项（路由矩阵/冲突组合/来源
  矩阵/KB 适用集/音色回落/迁移幂等/加载器对抗样本/音频三档/生产点穷尽性 ast
  扫描 D12/checkbox 落盘/性能冒烟 1000 词条<50ms）+ test_matcher_hotfix.py
  13 项。实播验收清单：高并发（≥20 条/分钟）重叠可接受度+助播合成排队 ≤10s
  门槛+复读勾选前后对照。

### 2026-10-26（字幕打印配置优化批次）

- **字幕时长对齐音频有效性审查**：确认 keep_time_align_audio 全链路有效——builtin
  （开播回调载荷三键含 voice_path）/EDTalk/外部播放器/pygame 四推送路径均携带
  voice_path，`_compute_timing` 取实际音频时长（max(音频时长, 自动估算) 保底）且
  start_delay=0（对齐开播）；soundfile 缺失或读失败降级自动估算（既有 M5 语义）。
- **字幕页地址输入移除**：桌面字幕窗口可直接被 OBS 窗口捕捉，无需手拼地址——
  参数卡移除地址回显/复制/浏览器源指引（/captions 网页本身保留，不受影响）。
- **桌面窗口连接状态字隐藏**：连接成功后状态栏自动隐藏（原常驻「已连接」绿字
  会被 OBS 窗口捕捉拍到）；状态栏仅承载连接中/断开/未开启等异常态。守卫 2 项。
- **样式配置下拉化**：字体/字重/文字颜色改下拉（固定常见项，防自由文本写坏
  样式值）；字幕背景色+页面背景色合并为「背景色」（同值双写 bg_color/
  body_bg_color——字幕条底与窗口/页面底统一；透明=none，桌面窗口回退绿幕底
  利于色键抠像）；新增「描边色」（subtitle_stroke_color，网页
  -webkit-text-stroke 颜色；桌面窗口 tk 不支持描边，仅网页生效）。存量配置经
  _ensure_defaults 自动补键。

### 2026-10-24（第二批：待办收尾批次）

- **reread_top_priority 生产端接线**（TODOS 音频批次节 #1）：弹幕链复读触发段
  （高优词表→999 暂停-续播/普通词表→原队列，命中不走 LLM）+filter_config 复读触发卡
  （enable+双词表）+settings reread 节 defaults（此前 config 无此节复读整体死链）+
  聊天页三按钮接线（发送/直接复读/直接复读-插队首→POST core /send）。守卫 5 项。
- **LLM 熔断首连败停顿窗口降档**（TODOS 基础功能节 #2）：LLMBreaker 首败双权重
  （2 次失败即开路，最长停顿 3×超时→2×超时；half-open 探测兜底误开路）。
- **D-15 首启退役键面告知**（TODOS 基础功能节 #9）：`_RETIRED_CONFIG_KEYS` 四键面
  扫描→首启 notify+log 一次性告知（标志防重复）。守卫 2 项。
- **任务 12 长回复切分丢数据根修**（TODOS 音频批次节）：切分段 split_group 组绑定+
  入队前容量预检 warning+四丢弃/取代点组上下文附注（info→warning，丢段可定位）。
  守卫 2 项。
- **v2 backend=api 兜底数据链收敛**（TODOS 基础功能节 #10 评估落地）：死功能实锤
  （UI 参数卡退役+config 无子节存量）——旧六分支退役为 v2 兜底单通道（params
  白名单装配，与 inproc 同源）+synthesis_manager 死透传键清理。
- **gpt_sovits 引擎懒启动评估**（TODOS 基础功能节 #4）：结论=维持无条件启动不实施
  （显存诉求正解=backend=api 外置；首调 10~60s 延迟不可接受；回收致 TTS 断供窗口）。

### 2026-10-24

- **T10 语音对话链接通**（46ae0483）：ASR 引擎适配层（`utils/asr_engine.py`，对齐项目既有
  funasr/fasterwhisper 实现——本地 faster-whisper-large-v3-turbo 零下载+HF 镜像+混合语言路由
  （中文检测→FunASR paraformer 回退））；录音重构为标志式（单击 Q 开始/S 停止交互模型）；
  main.py 停止录音→ASR→对话链串接；`do_listen_and_comment` 连续模式填充（VAD→唤醒→对话链）。
  守卫 50 项，全量 1004 passed。
- **F-1a/F-1b 前端守卫**（34fcf86c）：`test_frontend_style_guards.py`——ast 样式守卫
  （裸色值清零+Tailwind 调色类禁用，实测抓到 login.py:56 跨行漏网）+跨 tab 参数唯一渲染
  断言（白名单制，edtalk_realtime 三键登记）。全量 1009 passed。
- **上游 DanmakuListener replay**（上游 4f4f32a+749768c，已推上游 origin/main）：礼物计价元口径
  G1-G6+发送屏蔽词词表分离回放上游；2 项上游旧断言元口径更新；7 张旧对照表删除收编。
  上游全量 763 passed。临时事实源状态解除。
- **UI-16 四轮验收**（947bed33/05b42620/67b44e04/46056116）：16 项界面调整与修复——暗色适配
  组件类级全修（hint-callout 令牌类）+聊天页 P1 加载崩溃修复+动态文案现代化（fastrag 通道+
  文案直输+存量迁移）+念弹幕/答谢周期合并+过滤开关迁移（D-24 防呆保留）+双页退役+聊天记录
  语义修正（chat_source 来源标记，弹幕链过滤）+落盘归一化透传修复+存量损坏文本自动重组。
  守卫 0→45 项。
- **svc 排障批**（9db4c5e2）：变声页签服务就绪自愈（枚举失败自愈+行动指引）。

### 2026-10-23

- **点歌模式上下级流程接入重构**（99d53dd5）：礼物驱动点歌+gift_song_map 断链接线+四文案
  助播路由+双轨播放。
- **TODOS 待办处理批次**（31708ac1）：UC-2 写库顺序双链实施（违禁弹幕不入库）+实测修复+
  前端卫生，20 项处置。

### 2026-10-22

- **实时变声重构**（354a3cff）：主流程变声退役+独立设备到设备（rvc-vc）+gui_v1 参数全集对齐。
- **动作编排补完**（713ad508）：热启用死路修复+计数窗口+模拟触发端点+观测补全。
- **音频播放审查批次**（1f10f1bc/c917a5dc）：队列四规则+999 暂停续播+变速迁移收尾。
- **字幕打印审查批次**（99680070）：F1 改名+F2 门控收尾+F3 开播回调独立注册点。
- **主干图 v2 分层对齐**（0cf3b0de）：13 差异终门裁决修正+详图归档。
- **弹幕监听模块批次**（34f70bbc）：平台配置页发送行内化+礼物计价元口径归一。
- **基础功能版块**（94acf03c）：LLM 三通道+托底熔断+语言过滤+模板接线+metahuman 退役。
- **日志功能全链退役**（ac8f1e53）：log_config 配置面+三配置源+双写入链+T8 漂移守卫。

### 2026-10-21

- **死代码清理批次**（f0aa2976/24ea2aaf/81d7b6d2）：24 对象移除+仓库卫生门禁+批次验证门模板。
- **断链批次收官**（2ec9ddd2/4075754c/1deb6d75/426204c6/c13ade20）：T5 按键映射/T7 黑名单/
  T8 闲时任务/T9 动态文案/T6 答谢生产端全恢复。
- **动作编排器落地**（12606cad/81dfe182）：事件驱动画面序列+情绪分级+管理页。

### 2026-10-20

- **流程图审查批次**（8c62f397）：T1-T3 图-码对齐重绘+lint 门禁（主干图对齐起点）。

## 历史批次索引

2026-09-24～2026-10-19 的整合浪潮（项目更名 AUTOlive/EDTalk 整合/DanmakuListener 进程内化/
音频三项目/GPT-SoVITS 深化/RVC 深化/实时变声等）见 `docs/开发记录/2026-10-12_整合阶段改动盘点.md`
与 git log；批次审查记录见 `~/.gstack/projects/Eikwang-AUTOlive/`。
