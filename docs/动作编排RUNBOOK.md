# 动作编排 RUNBOOK（Action Choreography）

> /autoplan 2026-10-21 批次 P1 交付（义务 F3/F4/WP-5/WP-7/C1-1/C5-1/F2 对应章节）
> 2026-10-23 补完批次更新（GAP-1/2/3/4+F1 竞态+模拟触发端点——见文末 §6）
> 完整设计：编排器子图见 `docs/flowchart-detail.md`（只读历史归档，含编排器子图与锚点）+ 主干图 `docs/flowchartTD.md`（动作编排=事件订阅边，2026-10-22 uc4a 裁决）+ `.gstack/tmp/autoplan/action-orchestration-plan.md`
>
> **文档地位声明（DX M1）**：`docs/动作编排设计.md` 为需求讨论**历史存档**（其帧级架构/八端点表/pydantic 模型/switch_mode 三值/repeat_tiers 已被段级实现裁决替代）——本 RUNBOOK 与 `config.example.json` choreography 节 + `utils/orchestration/api.py` 实况为**权威结构**，实施以 autoplan 义务块为准。

## 1. 功能与启用

事件驱动的数字人画面编排：打赏/关键词/点歌 → 片段序列（enter→main→exit）+ 情绪分级。

**启用步骤（方式一：管理页，推荐）**：webui → 数字人-画面设置 → 「动作编排」卡片 →
刷新可用段 → 配规则 → 点「应用」（=校验+热生效+写回 config，序列执行中会拒绝 409；
**初始关闭状态点「应用」启用=worker 热启动（GAP-1 修复），返回体含 worker_started/ready 字段**）。
状态条实时显示执行中规则/步骤/情绪档/计数/降级/重排待执行/步剩余秒（GAP-4）。
配置后可用「模拟触发」（§5）即时验证，无需等待真实礼物。**规则删除（「删除」按钮）
即时生效**：点删除即走应用链（校验+热生效+落盘，main 未启动自动降级窄写 config），
无需再点「应用」（2026-12-21 根修）；规则内容修改与新增仍需点「应用」。

**启用步骤（方式二：手编 config）**：
1. EDTalk realtime_serve 运行中（编排前置 = `is_edtalk_active`，本地播放模式不适用——§3 边界）
2. `config.json` 新增 `choreography` 节（结构见 config.example.json 示例规则）
3. `enable: true` + 重启主进程（**开关生效时机 = 配置装载，与全系统一致，无热更**）
4. 观察启动日志：`[编排] EDTalk 就绪` + `DEFAULT 初始化` + 规则生效/禁用清单

**段名发现**：段名 = EDTalk 角色素材目录名（character_dir 子目录），或 `GET /status` 的 `available_segments`（管理页「刷新可用段」同源）。规则引用不存在的段名 → 该规则 disabled + 资产缺口报告（三段式日志列出缺失清单，义务 F2）。

## 2. 配置速查

| 键 | 缺省 | 说明 |
|---|---|---|
| `enable` | false | 总开关；false = 订阅点短路直通，全链零行为变化 |
| `default_mode` | rotate | single（池首）/ rotate（顺序轮播）/ random（每次恢复打乱下发） |
| `default_segments` | [] | 默认画面段名池；空池 = 不接管默认轮播（EDTalk 自身 --segments 生效） |
| ~~`min_retrigger_s`~~ | — | **已退役**（2026-10-27 R-ceo5）：引擎不消费（去重在上游弹幕层）；旧键读取兼容一代+退役告警 |
| ~~`min_sequence_hold_s`~~ | — | **已退役**（2026-10-27 R-ceo5/uc2a 用户裁决）：触发命中立即切换，无最短保持保护 |
| `step_timeout_s` | 60 | audio 步骤缺省完成上限（F1 看门狗：超时强制推进+降级计数） |
| ~~`reset_after_s`~~ | — | **已退役**（2026-10-31 动作编排审查批次）：计数窗口弃用，触发计次不再随时间衰减（清零仅剩他键打断与配置重存） |
| `rules[].trigger_type` | — | gift / keyword / song / entrance / follow / dynamic_text（T4：入场/关注事件触发，2026-11-01 批次；2026-11-06 三强制拆除——权重=系统优先级 priority_mapping、打断模式=interrupt 配置、无类型节流） |
| `rules[].match` | — | gift=礼物名全等；keyword=子串（NFKC+去空白+casefold 规范化）；song/entrance/follow=可空=任意事件，非空=用户名等值（entrance/follow，username 经 _normalize_text 归一） |
| `rules[].min_price` | 0 | 仅 gift：最低价值门槛，与答谢链 lowest_price 同口径 |
| `rules[].sequence` | — | enter/main/exit 三步：segment+switch_at+duration_s+audio{mode,path} |
| `rules[].emotion_tiers` | 可选 | min_count=「从第 N 次起」下界、严格递增（2026-10-27 用户裁决；示例：档位一 1 次/二 4 次/三 7 次 → 第 1~3 次档一、4~6 次档二、7 次起档三）；未达任何档用规则基础三步；存量 max_count 上界键 load 时等价迁移 |

**关键校验**：无 audio 的步骤必须 `duration_s > 0`（否则规则拒绝启用——拦截单槽 pending 静默跳段，FB-2）。`reaction_segment` 旧键已 deprecated（由编排规则取代，配置面保留不删）。

## 3. 语义与边界声明（必读）

- **完成观测支持 EDTalk 激活场景与 builtin 播放器**（WP-5 + G1 2026-10-28）：EDTalk 观测点 = playback EDTalk push 路径的 `push_full` 返回（单飞行句完成判定）；builtin 观测点 = 播放器完成回调（`_fire_completion` 载荷携带被播条目 type/content，audio_core 注册转发 `on_audio_complete`，A3 死链清理后重新注册）。两路互斥不双报。pygame/外部模式语义不同——该模式下编排器整体禁用。
- **计时起点 = 切换请求被 EDTalk 接受时**（CL-1）：`switch_at=segment_end` 的边界等待会计入实际显示时长（显示时长 ≥ duration_s）。衔接片段（enter 等短素材）建议 segment_end；长段默认池勿用作序列段。
- **file 音轨完成精度**受 `_wait_flight_complete` 启发式限制（EDTalk 完成判定启发式，宁迟勿截）。
- **tts 音轨与周期答谢通道**（WP-3/WP-4）：编排答谢经注入引用复用原生 `_thanks_generate`，E-2 每分钟限流窗口与周期通道全共享。**注意**：`thanks.gift.periodic_trigger.enable=true` 时答谢进周期缓存延后播报，画面按 F1 上限（duration_s 或 60s）推进——语音与画面的同步在该组合下降级为超时驱动。
- **误匹配局限**（CL-2）：完成关联键 = (queue_type, content)+晚于入队时间。他链路同 content 音频可能提前触发完成判定 → 画面略早切换（EDTalk 边界兜底）。
- **手动切段竞争**（WP-7）：webui 手动切段（画面设置页）会覆盖/清除编排 pending（单槽 last-write-wins）——**直播期间勿手动切段**。条件 3 拼接中若旧 exit 的 segment_end 请求尚在 pending，新 enter 请求会覆盖之（旧 exit 丢失，直接入场）——短衔接片段窗口极小，已知边界。

## 3.5 复合转场配置模式（T5：设计文档转场条件3 的达成路径）

**场景**（设计文档女团示例）：A 女跳舞中触发 C 女上场——需要「A 离场同时 C 入场」的复合转场视频，直接接 C 跳舞，不重复播放任何动作。

**配置模式（零代码，纯配置约定）**：
1. 复合视频（「A 离场+C 入场」单素材）配为 **旧规则（A）的 exit 段**；
2. 新规则（C）的 **enter 段省略不配**（enter/exit 为可选过渡片段，2026-10-27 批次）；
3. 打断拼接顺序 = [旧 exit=复合视频, 新 main=C 跳舞]——复合视频播完直接 C 跳舞。

**示例**（config.json choreography.rules 节选）：

```json
{"rule_id": "girl_A", "trigger_type": "gift", "match": "热气球",
 "sequence": {"main": {"segment": "A_跳舞", "switch_at": "segment_end", "duration_s": 30},
              "exit": {"segment": "A离场+C入场_复合", "switch_at": "segment_end", "duration_s": 6}}},
{"rule_id": "girl_C", "trigger_type": "gift", "match": "小星星",
 "sequence": {"main": {"segment": "C_跳舞", "switch_at": "segment_end", "duration_s": 30}}}
```

**已知边界**（§3 手动切段竞争同源）：打断拼接中若旧 exit 的 segment_end 切换请求尚在 pending，新 main 请求会覆盖之（旧 exit 丢失直接入场）——短衔接片段窗口极小；复合视频时长（6s 量级）下基本无感。

## 4. 合规表述与浸泡验收（F3/F4）

**合规假设（标注，2026-10-23 防封归因声明强化——CEO native 发现1）**：事件驱动的互动反馈是"非无人直播"的互动性证据之一。**动作编排=互动反馈与画面多样性手段之一，不承诺防封效果**——平台对录播/数字人的判定涉及画面指纹、报备状态等多因素，编排引擎不改变底层素材像素复用。本节为假设，不承诺平台政策效果。
**平台报备前置检查（CEO native 发现11）**：开播前确认目标平台的数字人/虚拟人报备要求——未报备虚拟人的限流/封禁风险是政策性的，编排功能无法化解。
**浸泡期实测基线指标（CEO native 发现2，实测前采集一周基线数据）**：1) 封禁/限流间隔（对比编排启用前后）2) 平均观看时长 3) 礼物触发互动率（编排序列启动次数/场次人数）。

**浸泡期可观测信号**（P2 投入裁决依据）：
1. 浸泡场次的人均礼物触发编排次数（编排序列启动日志计数 / 场次人数）
2. 主播主观评价（画面是否提升互动氛围、是否被观众注意到）

**浸泡验收清单**（P1 合并后实播验证；2026-10-23 补完批次代码交付，实测仍待执行）：
- [ ] 最小可跑资产集：1 条规则 3 段，完整触发→enter→main→exit→回默认轮播闭环
- [ ] 条件 3 拼接场景：两次不同礼物连发（[旧 exit, 新 enter, 新 main] 拼接顺序可见；触发命中立即切换，无 hold 保护窗——2026-10-27 R-ceo5 退役）
- [ ] 情绪分级：同礼物连发跨档（素材组切换可见）
- [ ] F1 看门狗：移走 file 音频文件复现超时推进（降级日志出现，画面不卡死）
- [ ] 关闭回滚：enable=false 重启 → 全链零行为变化
- [ ] （补完批次新增）热启用链：初始 enable=false → 管理页应用启用 → worker 热启动 → 模拟触发画面切换
- [ ] （T2b 追加 2026-11-01 批次）案例一联动：动态文案「关键词|文案」条目触发→编排画面切换+文案部分照常播放
- [ ] （2026-12-22 批次）闲时文案同格式联动：闲时任务-文案模式「关键词|文案」条目触发→编排画面切换+文案部分照常播报（文案内其它关键词不识别；无竖线条目走既有中枢识别链不变）
- [ ] （2026-12-22 实测根修批次）文案源触发终结回归：文案播完→主线终结→离场回默认（**任意规则类型**，含 keyword 型规则——素材主线时长不再阻塞；回执 qtype=trends_copywriting 与 idle_time_task 两类文案源等价）；连续两条闲时文案第二条不被 `未触发[in_progress]`/`preempt_pending` 卡死至素材播完；关键词命中但序列在播时**不回退**整段文案（防其它关键词误触发他规则）
- [ ] （T2b 追加 2026-11-01 批次；2026-11-06 拆除批次口径更新）entrance/follow 触发：模拟触发入场/关注→编排画面切换/排队→响应率可观测（分母含 queued_full——type_throttled 已随三强制拆除退役）
- [x] ~~（补完批次新增）计数窗口：同礼物跨 reset_after_s 两次触发 → 情绪档回落第 1 档~~（2026-10-31 动作编排审查批次退役：计数窗口参数移除，触发计次不再随时间衰减，清零仅剩他键触发打断）

## 5. 模拟测试（GAP-3：配置后即时验证，无需等待真实礼物）

**管理页方式（推荐）**：「动作编排」卡片 → 模拟触发分区 → 下拉选择已配置规则 → 点「模拟触发」（outline 弱化按钮与「应用」分行）。结果 notify：成功=已启动/已排队；失败=reason+fix 文案（reason 枚举见 decide_trigger docstring：no_match/below_min_price/disabled/queued/queued_full/in_progress——历史 throttled/hold 已退役 R-ceo5；type_throttled 已随 2026-11-06 三强制拆除退役）。

**curl 方式（copy-paste，端口按 config api_port 调整）**：

```bash
# rule_id 形态（推荐）：端点从规则配置合成载荷（gift 规则 total_price:=rule.min_price 恰好满足门槛）
curl -s -X POST http://127.0.0.1:8082/choreography/trigger \
  -H "Content-Type: application/json" \
  -d '{"rule_id": "girl_A_dance"}'
# 预期 200：{"accepted": true, "reason": "accepted", "rule_id": "girl_A_dance", "retry_after_s": null, "code": "accepted", ...}

# 裸 API 形态（total_price 缺省 0=min_price>0 规则不命中，below_min_price 诚实门槛语义）
curl -s -X POST http://127.0.0.1:8082/choreography/trigger \
  -H "Content-Type: application/json" \
  -d '{"trigger_type": "gift", "match_value": "小心心", "gift": {"gift_name": "小心心", "total_price": 0}}'
# 预期 200：{"accepted": false, "reason": "below_min_price", ...}（规则 min_price>0 时）

# 分支预期对照表：
#   200 + accepted=true  + reason=accepted/interrupted/requeued → 画面切换（观察状态条）
#   200 + accepted=false + reason=no_match            → 没有命中启用规则（检查 match/启用状态）
#   200 + accepted=false + reason=below_min_price     → 价值未达门槛（rule_id 形态已合成达标载荷，不会出现）
#   200 + accepted=false + reason=hold{retry_after_s} / in_progress → 序列执行中（等待/观察）
#   200 + accepted=false + reason=disabled            → enable=false 或 worker 未运行（检查配置与启动日志）
#   403  → 非本机来源被拒（编排控制仅限本机；远程控制官方不支持，须自建反代+鉴权）
#   422  → 载荷校验失败（trigger_type 值域外/match_value 超 500 字符/非对象）
#   503  → 编排器未装配（运行系统未启动）

# 查看运行状态（GET 只读，非本机也放行——F6）
curl -s http://127.0.0.1:8082/choreography/status
```

**api_host 暴露面（CEO native 发现12）**：编排控制端点（POST rules/trigger）仅回环来源可用（`ipaddress.is_loopback`，覆盖 127.0.0.0/8 与 ::1，非本机 403）；main API 缺省绑定 `0.0.0.0`（web_server.py:307）——局域网内其他设备可读 GET status 但不能操纵编排；远程控制官方不支持。
**直播中警告（Eng F7）**：模拟触发与真实事件同链路——**直播进行中模拟触发会干扰实时编排状态（计数/hold/节流/序列打断），建议闲时使用**。

## 6. 故障排查

| 症状 | 三段式 |
|---|---|
| 规则未生效 | problem=规则被拒或 disabled；cause=结构校验/段名缺口（见启动日志三段式）；fix=按日志逐条修正 |
| 画面停在序列段不回默认 | problem=恢复轮播重试耗尽；cause=/segment/schedule 连续失败；fix=查 EDTalk 服务后手动切回或重启 |
| 步骤跳得太快 | problem=降级计数增长；cause=切段失败或音频未入队（file 门拦截/文件缺失）；fix=查 play_audio.enable 与文件路径 |
| 编排器无响应 | problem=worker 未启动；cause=enable=false 或 EDTalk 客户端缺失；fix=检查配置与 EDTalk 启用状态 |
| 已启用但状态条显示 worker 未运行 | problem=worker 启动失败或死亡；cause=见启动日志 `[编排] worker 启动失败` 三段式；fix=按日志修复后管理页重新「应用」（热启动） |
| 模拟触发未生效 | problem=模拟触发被拒绝；cause=reason 字段（no_match/below_min_price/queued/queued_full/in_progress/disabled——见 decide_trigger docstring；type_throttled 已退役）；fix=按响应体 fix 字段处置 |
| 修改已有规则不生效/重启回原配置 | problem=规则编辑未落进被编辑规则；cause=序列下拉 on_change 闭包晚绑定（2026-12-21 根修：s=seq 默认参绑定，守卫 test_choreo_user_edits_20261221.py）；fix=升级后重新编辑并应用 |
| 添加素材显示文件名而非填写的段名 | problem=单选填写段名被忽略；cause=段名规划缺「单选且填写=直接使用」分支（2026-12-21 根修：_plan_material_names）；fix=升级后填写素材名即作显示名（支持中文，2026-12-21 三批），界面显示显示名 |
| 删除素材控制台报 slot 已删除 | problem=删除/改类型/重处理确认后控制台 RuntimeError（slot belongs to has been deleted）；cause=操作对话框与反馈原挂素材行操作菜单 slot，清单刷新（8s 心跳/删除后刷新）重渲染销毁该 slot（2026-12-21 三批加固：对话框与后续 UI 操作统一挂素材卡片恒存活 slot）；fix=升级后复现仍报错请回传控制台完整栈 |
| 删除规则后刷新页面规则又出现 | problem=删除未持久化；cause=删除只改页面快照，落盘依赖手动「应用」（2026-12-21 根修：删除即走应用链，守卫 test_choreo_user_edits_20261221.py::test_rule_delete_persists_and_button_has_text）；fix=升级后删除即生效，无需再点「应用」 |

**回滚**：`choreography.enable=false` + 重启（分钟级）；模块隔离，git revert 可整体退役。

## 6.5 关键词规则主线自动循环（kw_loop，2026-12-24 批次，默认开启）

弹幕关键词触发的规则画面此前只播一次主线即离场：回复（LLM comment 链）较长时
TTS 还在合成/音频还在消费，画面已回默认；此时其它规则触发（如礼物答谢）画面
切走而音频仍是弹幕回复——画面与音频错位。本批次给 keyword 触发补上与动态文案
对齐的「主线自动循环 + 切走切回」语义（用户批准方案 A，默认开启，无开关键）。

**语义**（规则触发面）：
- 弹幕关键词触发（comment 源）：主线循环播放直到该条弹幕的回复链（念白+LLM
  回复，reply_link 配对链）**消费完成**再离场回默认；期间更高/同权重 standard
  触发（如礼物）按 resident 让位语义切走挂起，对方播完重播 enter 切回循环主线，
  挂起期间回复消费完则跳过切回直回默认；queue 模式触发照常排队。
- 闲时任务未格式化条目（无竖线，走关键词中枢）触发 keyword 规则：文案内容锚
  （copy_tether 复用），循环至该条文案消费完；格式化条目「关键词|文案」直投
  12-22 批次已具备循环（copy_tether），不变。
- 同规则连发弹幕：循环锚刷新至最新一条回复链，最后一条消费完才终结。
- 歌曲起播命中 song 规则：keyword 循环序列照常挂起切点歌 hold，歌毕切回。

**边界与已知取舍**（直播排障先看这里）：
- LLM 回复关闭/弹幕被违禁词拦截（链无产出）：主线多挂约 step_timeout_s
  （缺省 60s）保险丝后照常离场——不是卡死，是防永循环保险丝。
- 循环主线素材建议口型（lip）开启：lip 关闭素材下音频推送延迟（既有静默窗口
  语义，300s fail-open 上限兜底）。
- 本地问答/积分应答不共享 reply_link，不在循环覆盖内（与既往行为一致）。
- 关键词循环期间原生答谢音频按消息队列插队不变量排在回复链后消费（只有动态
  文案切分段与编排插队音轨可在段间插播）——礼物切走画面可能先静默后出声，
  属既有不变量的固有结果。

**快速验证**：弹幕发关键词→观察画面进规则主线并循环不早退；回复播完→离场回
默认；期间模拟触发礼物→切走礼物→播完切回循环主线。日志锚点：
`[编排] 触发 … 进入序列`（kw_loop）、`[编排] 关键词回复链消费完成，主线循环终结`、
`[编排] … 挂起（…deadline 锚移交挂起态）`、`[编排] 打断者播完，恢复播报画面`。
守卫：tests/test_choreo_kw_loop_20261224.py（18 项）。

## 6.6 编排队列 × 待处理消息队列协同绑定（bind 锚，2026-12-26 批次，默认开启）

用户需求：动作编排规则触发先进入编排队列，**触发该规则的消息开始处理时画面
才开始执行**；旧消息被新消息覆盖时，编排队列对应任务**同步移除**；新消息开始
处理时对应画面规则开始执行。绑定对象=**待处理消息队列**（用户定义纠正：「开始
处理」=消息出队进入处理流程，不是音频进播放队列——gift/entrance/follow 原生
答谢经 `_thanks_generate` 入该队列）。

**语义**（三项用户裁决 2026-12-26）：
- 绑定键 `choreo_link`（cl-N，覆盖型触发 gift/entrance/follow 命中规则时盖章，
  模式同 C3 preempt 令牌）：随触发载荷→pending 条目/活动序列→答谢消息条目→
  播放条目→完成回执全链透传。
- **开始事件**（消息从待处理消息队列出队=合成 worker pop 点）：DEFAULT 态条目
  **出队即启动**（画面在消息处理开始时上屏）；SEQUENCE 态条目**提升至队首**
  （画面次序跟随消息处理次序，不打断当前序列——queue 模式「在队列中管理」）。
- **取消事件**（恒定同类型替换清除未处理旧消息）：编排队列同键条目同步移除
  （幽灵序列根治）；活动序列同键=主线判死提前收场（abandon_reply_link 同构
  镜像）；同键延迟抢占登记一并清除。
- **结束回执**（消息消费完成）：**不挂循环锚**（裁决 a：画面时长保持规则配置
  enter/main/exit 固定值）——唯一用途=消费对账台账；出队重放点命中台账=
  跳过重放（绑定消息已播完而画面还没轮到=静默画面窗口消除）。
- **裁决 b**：编排满额挤低优舍弃的触发，其消息开始处理时不复活画面（舍弃
  语义保持，音频照播=既有「音频无画面」镜像取舍）。

**边界与已知取舍**（直播排障先看这里）：
- 画面次序跟随**消息处理**次序而非**音频消费**次序：双 worker 并行 pop、
  播放队列独立权重序（组原子门/编排插队 480）下仍可能有短暂错位（画面先行
  或音频先行秒级）——用户知情接受（只要求覆盖取消同步+开始同步）。
- 开始事件在 SEQUENCE 态只做队首提升不做打断：若当前序列较长，消息音频可能
  已播完而画面还没轮到（台账短路在重放点兜底，不空屏）。
- 答谢无消息条目场景（E-2 限流丢弃/积分播报抑制/答谢开关关）：无开始事件，
  画面按既有固定时长语义正常走完（与现状一致，无劣化）。
- keyword/dynamic_text/song 不盖章：kw_loop（链锚）/copy_tether（文案锚）/
  点歌（on_song_started+song_deadline_floor）既有锚语义不变。
- 本批同修：Gap A 抢占执行路径补武装 `song_deadline_floor`（AUTO-14 候选③，
  song 抢占序列 hold 保险丝=接管锚+歌曲总时长，不再提前离场再切回）；
  kw_loop 死链短路（候选④，provider 注册时重放点链已死→跳过重放，不进
  60s 保险丝空转）。

**残余缺口处置（2026-12-27 用户批准批次，详见 flowchartTD 机制注记「bind 锚
残余缺口处置」）**：
- 缺口①已修：取消事件再挂 voice 层驱逐/顶替落点——待播放队列规则 2/3 驱逐
  与唱歌期 song_reply_replace 顶替时，被逐/被顶替的 choreo_link 条目补挂
  on_message_cancelled+消费台账（观测键 `voice_evict_bind_cancel`）——静默
  尾巴（画面已在播而音频被删）收口。
- 缺口④(a)已修：助播路由答谢条目剥离 choreo_link（本地外放不驱动画面/口型，
  消除口型空转；编排触发回归引擎时序出队重放；C3 preempt 令牌保留）。
  ④(b)（音频改走数字人通道）经用户裁决不做。
- 缺口③已固化守卫：song hold 态开始事件=队首提升（不切画面、seq 保持
  hold_for_song）——「画面次序跟随消息处理次序」的语义延伸，AUTO-14 预期
  「不被提升改写」经实测否决，用户裁决 2026-12-27 固化现状；幽灵画面由
  D2 取消回执兜底。守卫 tests/test_bind_residual_20261227.py。
- 缺口②维持现状零改动（SEQUENCE 态开始事件只提升不打断，台账短路保证
  不空屏）。

**快速验证**：礼物A→礼物B 连发（queue 模式）→ 观察日志 `取消事件同步移除`
（礼物A 排队条目消失，不再上屏幽灵序列）；礼物消息出队→`开始事件出队即启动/
队首提升`（画面随后上屏，次序=消息处理次序）。日志锚点：`[bind] 盖章 link=`、
`[编排] 开始事件…`、`[编排] 取消事件同步移除/序列判死`、`出队对账短路`。
守卫：tests/test_choreo_bind_link_20261226.py（23 项）。

## 6.7 唱歌模式窗口边界预锁 / 起唱强切记账 / 合成人声门（D1-D3，2026-12-26 批次）

用户 8 点设计裁决的 D1-D3 补齐（机制图注记见 docs/flowchartTD.md「点歌间奏
插播机制」第 9-11 条）。三项同属点歌时间轴，与 bind 锚（§6.6）的对账模式共用。

**D1 窗口边界预锁**：人声起唱前/间奏结束前 `play_audio.song_prelock_s`
（缺省 3s，域 [0,10]）**停止起新借位插播**+收在飞等待（在飞音频播完后不再
起新条目，不打断在播）。作用点：前奏借位循环（_run_intro_borrow_window）、
间奏窗口预检（②b 队首插播/②c 借位扫描）。硬锁语义=不随积压放宽、**高优
豁免（≥80）不适用**——与 interlude_min_consume_s（软兜底，积压自适应可下调
至 1s）并存：软门管「窗口内预算」，预锁管「窗口边界」。

**D2 起唱强切+视为消费完成记账**：到期 song 段推送（起唱/间奏结束切回人声）
时，对其前未消费完的借位/插播条目**条目级丢弃并记账**——不再滞留队列照播
（2026-11-30 §14.5 旧语义退役）。帧锁定播放无打断原语：强切只作用于未出队
条目，在飞音频由 push flush 替换承担（d3 既有语义）。丢弃面保护集：歌段序列
不可丢/文案分段留队（2026-11-24 裁决）/S1 消费中回复组保护。记账单点
`_song_force_cut_account`：report_consumed（Sort 台账）+ choreo_link →
on_message_cancelled（§6.6 取消事件同款：pending 移除+判死，防幽灵序列）+
reply_link → abandon_reply_link（六表联动）。观测键 `song_force_cut_drop`。
与「起播前预算预检」并存：预检第一道，强切兜底。

**D3 合成侧人声门**：_synth_worker 出队判定第二门——人声进行中不出队合成、
待处理消息队列只更新；前奏/间奏/尾奏静音段恢复出队。豁免复用 synth_gate_exempt
单源（song 切片段/权重≥500/念白配对 pending——配对门不得退化为超时驱动）。
副作用策略：间奏积压集中处理，待处理队列普通条目积压超
`play_audio.song_synth_gate_backlog_max`（缺省 12，0=严格门）开闸防饿死；
插队/同权重顶替/恒定替换在人声期照常（插队不变量零改动）。

**边界与已知取舍**：
- 人声期到达的消息等下一个间奏窗口（≥3s 且预算通过即消费）；窗口不足时在
  下一个到期点被 D2 强切丢弃记账——「陈旧消息不跨窗口滞留」是本批设计取向。
- 推理慢于实时（e13 失步方向）时 last_end 低估，人声尾段合成门提前开=回退
  现状行为（多合成不缺合成）。
- 权重≥500 条目人声期可被合成（豁免），若间奏窗口不足同样受 D2 强切记账
  （与队满遗弃同口径——500 是插队位次保证，不是免丢弃保证）。

**快速验证**：点歌后前奏期内发弹幕（前奏剩余 >3s 时插播照常；<3s 日志无新
借位）；人声起唱时观察日志 `起唱强切：未消费插播条目丢弃并记账`；唱歌期间
观察合成 worker 无新 pop（人声段），间奏期集中出队。守卫：
tests/test_song_d1d3_guards_20261226.py（16 项，红→绿基线对账）。

## 7. 2026-12-21 用户实测三问题根修批次
1. **素材段名单选填写生效**（用户报障：填写段名后前端仍显示视频文件名）：
   段名规划提为纯函数 `_plan_material_names`（frontend/ui/tabs/choreography.py），
   补齐「单选且填写=直接使用（清洗为后端白名单 ^[A-Za-z0-9_-]{1,64}$）」分支；
   清洗后为空（纯中文段名——段名即素材目录名，后端不支持）回退文件名派生并 notify 提示
   （同批次后续：纯中文填写改走显示名分层，见批次 5）。
2. **已有规则可修改**（用户报障：修改已有规则点应用显示已保存/已生效，刷新与重启后回到原配置）：
   根因=规则序列四下拉（上场/主线/切换方式/离场）on_change 闭包晚绑定——裸引用
   `seq` 在 `_render_rules` 循环后恒指向末位规则，非末位规则的段修改实际写进末位
   规则，应用提交的是未修改数据（运行中=假生效、落盘=旧值、重启=回原配置）。
   修复=默认参绑定（`s=seq`，沿同函数 r=rule/tr=tier 既有模式）。持久化/热生效/
   重启装载链本身无缺陷（11:26-11:33 写盘审计与重启装载日志实证），修编辑落点即全链通。
3. **热重启异常堆积**（用户报障：每次热重启前端多一条「realface_cam_daemon 外围程序
   退出（exit=15）」）：根因=stop_programs 未按设计注释显式停 cam_daemon，其被
   `_reap_orphan_processes` 按 cmdline 特征（realtime_serve+仓库根路径）收尸误杀
   （psutil kill 在 Windows=TerminateProcess(SIGTERM)→实测退出码 15），死句柄滞留
   my_subprocesses 被监控报「外围程序退出」。修复=cam_daemon 入 stop_programs ②
   计划内停服清单（kill+句柄出表，监控静默——受控退出不再算异常；既有异常条目
   保留不清理，重启清空列表的备选方案未采纳）。
4. **删除规则即时生效**（用户实测：删除后刷新页面规则重现——部署在含批次 1-3 的
   b0ffac29 上复现，独立缺陷）：根因=`_delete_rule` 只对页面快照 `choreo_node`
   pop 并重渲染，持久化完全依赖用户手动点「应用」且无提示。修复=删除按钮改走
   `_delete_rule_and_apply`：先 pop，再 `await _apply_choreography()`（校验+热生效+
   落盘链，main 不可达自动降级窄写），重渲染放应用之后（协程运行在按钮 slot 上下文，
   先重渲染会销毁 slot 使应用链 notify 抛 RuntimeError——探针实测复现）。
   同批次：删除按钮改带文字（`ui.button("删除", icon="delete", ...)`，用户直接 UI 诉求，
   曾仅图标不显眼）；新增规则与档位增删仍走手动「应用」（未列入本批次口径）。
5. **素材显示名/目录名分层**（用户诉求：可用中文命名片段，便于创建规则时识别；
   后台仍需英文字符目录名供系统调用）：
   - 显示名与目录名两层：目录名不变（orifra/ 目录名，英文白名单 ^[A-Za-z0-9_-]{1,64}$，
     规则配置/运行链/热上下线全按目录名）；显示名允许中文（≤64 字符，
     `normalize_display_name` 校验），存素材元数据 sidecar（data/
     realface_materials_meta.json 的 display 字段；None=回退目录名——存量素材
     天然兼容）。
   - 添加链：填写的名字一律作显示名（`_plan_material_displays` 纯函数与目录名规划
     对齐：留空=无显示名、多选=填写名_i、单选=原样）；合法英文名同时用作目录名
     （原语义保持），纯中文填写目录名自动文件名派生（不再拒绝/警告）；
     publish 载荷与后端 `publish_material(display=...)` 直达 sidecar 落盘。
   - 展示链：素材列表行、规则步骤下拉、默认画面池下拉一律显示显示名（tooltip
     保留目录名可溯源），下拉 value 仍为目录名——规则配置与运行链零变化。
   - 删除素材时 sidecar 条目随删（既有 delete 链），显示名一并清理。
6. **素材操作 slot 加固**（用户实测：删除素材后控制台 RuntimeError「The parent
   element this slot belongs to has been deleted.」）：_delete_material/_change_type/
   _reprocess 的对话框与后续 UI 操作原挂素材行操作菜单 item 的 slot 上下文，
   清单刷新重渲染销毁该 slot。加固=三者统一挂素材卡片 default_slot（永不重渲染）。
   取证注记：NiceGUI 3.16 的 ui.notify 走 context.client 出队、不触 slot
   （functions/notify.py），模拟复现（删除窗口内清单刷新+GC 销毁菜单 slot）未能在
   修复前复现该报错——精确根因待用户控制台完整栈回传确认；本加固对「操作期间
   slot 被销毁」一类时序结构性免疫，守卫 test_delete_material_no_slot_error 作
   回归监测。

## 8. AUTO-5 批次：遮挡假嘴根修 + 发布链接通 gaze 数据（2026-12-21 调查→实施）

调查报告（AUTO-5 线程 reports/AUTO-5.md）结论：直播中主播举起产品/衣服挡脸时
realface 输出「假嘴巴」，根因=预处理唯一的无脸信号是「S3FD 未出框 → 全 NaN 关键点」，
遮挡下 dlib 仍回归出 68 点（伪合法帧）进生成器把嘴画在遮挡物上；实测素材
VID20261221085639 遮挡区帧间关键点位移 max=132px（干净素材 p99=11px）。同报告证实
素材发布链从未接预处理步骤 11（prepare_gaze_data）→ 新素材全部缺 gaze_data
（历史缺口，非 PR #3 回归）。

**发布链契约（本批起）**：lip 素材发布 = 步骤10（crop_head_video 拆帧+人脸+关键点，
S3FD conf 落 metadata）+ 遮挡整形（mark_occlusion.py：几何伪合法帧改写全 NaN，
算法单源 realface/realtime_serve/occlusion.py）+ 步骤11（prepare_gaze_data.py：
眨眼/视线预计算 → gaze_data/）。整形与 gaze 失败均降级告警不阻断发布。

**遮挡掩码（推理侧，方案 B）**：服务端段加载时离线计算逐帧可信掩码
（NaN ∪ 几何伪合法：帧间位移阈值 + 段级自适应中位数基准 + 时间中位数偏离，
游程滞回防低头/侧脸误杀），RenderLoop 直通判定查表（零新增每帧分配；
np.bool 每帧 1 字节随段缓存）。直通语义不变：原帧直出 + 音频照常（画外音式），
「短遮挡冻结上一帧」为未来可选项（本轮未做）。阈值环境变量：
REALFACE_OCCL_SHIFT_FLOOR_PX（默认 20）/ REALFACE_OCCL_SHIFT_K_MED（8）/
REALFACE_OCCL_MIN_SUSPECT_RUN（5）。

**预处理正本收编**：realface/data_preprocess/ 恢复 git 受控（上游 RealFace 安装树
逐字节核对；crop_video_HDTF.py 取部署副本较新修复版）——方案 A 后续改动的基线。

**存量回填**：`python Scripts/backfill_gaze_data.py`（幂等；--dry_run 只列缺段）。
部署侧重跑遮挡预处理回填本轮不做——存量由服务端加载期掩码保护。

守卫：tests/test_realface_auto5.py（遮挡掩码形态 8 项 + 接线源级 6 项 +
发布链行为 4 项 + 资源守卫 4 项，先红后绿实测 21 failed → 22 passed）。

### 8.1 Round-2（同日实播复测三残余症状根修）

用户重传遮挡素材后实播：遮挡起点/终点各十余帧假嘴、部分遮挡变形。取证：发布链
正常（mark_occlusion 已跑——facemark NaN 74 = 57 原生 + 17 整形改写，与 dry-run
全量校准精确吻合；metadata 已含 face_conf）；残余根因=几何信号（位移/中位数
偏离）对「dlib 平滑错锁/部分遮挡」双盲，S3FD conf 遮挡区仍 0.97-1.00（conf
判据无效）。修复=遮挡整形新增**同帧皮肤一致性**外观信号（前额 vs 下颌/脸颊
YCrCb 色度距离，逐帧对比抗光照；嘴部开合/口红不影响）+ **NaN 边沿警戒带**
（NaN 游程 ±24 帧内 1.2× 段中位数严判、警戒带帧永不回捞）——实测评测 VID 素材
遮挡起点 126-137、终点 189-198/355-378 全覆盖，7 个干净段（含俯仰姿态漂移段
55）零误杀。已知局限：遮挡物色度接近皮肤（肤色衣物）时判据弱化；嘴部被遮而
下颌/脸颊皮肤全可见且远离 NaN 区的场景本轮不设防（实测素材无此形态）。

发布链可观测性根修：materials 日志原走 loguru 默认 stderr（无文件 sink，发布
链排查零痕迹）——新增独立文件日志 `log/realface_materials_publish.log`
（发布开始/整形与 gaze 成功含统计/降级 ERROR/完成，纯文件追加不依赖 logger
配置）。阈值环境变量新增：REALFACE_OCCL_APPEAR_K（默认 0=全局外观规则关，
仅警戒带）、REALFACE_OCCL_APPEAR_GUARD_K（1.2）、
REALFACE_OCCL_APPEAR_GUARD_W（24）、REALFACE_OCCL_APPEAR_FLOOR（1.0）。

**部署侧操作**：同步本批后对存量遮挡素材重跑一次整形（幂等）——
`runtime312\python.exe realface\data_preprocess\data_preprocess_for_train\mark_occlusion.py --asset_dir models\tuber\wy`
（或重传素材走发布链），重启服务后生效。守卫：tests/test_realface_auto5.py
新增 round-2 六项（警戒带掩码/远端不拦/环境变量启用/警戒带不回捞/无 NaN 零
触发/外观整形行为+发布日志），先红后绿实测 8 failed → 30 passed。
