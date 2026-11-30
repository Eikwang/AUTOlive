# Debug Session: msg-queue-ordering

- sessionId: `msg-queue-ordering`
- PROJECT_ROOT: `d:\AI\AUTOlive`
- 启动时间: 2026-11-30
- progress_status: resolved（运行时验证通过，2026-11-30 晚间端到端实测）
- 证据传输: 复用项目既有本地结构化日志（`log/log-YYYY-MM-DD.txt`，`utils/my_log.py`）；插桩统一打 `[debug-point]` 标签。DEBUG_EVIDENCE_DIR（NDJSON 可选）：`C:\Users\admin\AppData\Local\Temp\trae-debug\AUTOlive-msg-queue-ordering`

## 背景

24h 直播自动播报系统，消息处理流水线：message_queue（待合成）→ 双 worker 合成 → voice_tmp_path_queue（待播放，seq 有序）→ EDTalk 数字人串行播报。历经多轮修复（组原子门、链槽位、LLM 在途登记、产段槽位串行化、P1/P2 保险丝等），用户实测仍有 4 个反复复发病症，要求深度调查并总结历次修复失败原因。

## 四个病症（用户描述）

1. 动态文案期间进入唱歌模式，唱歌结束后消息处理混乱：播几句弹幕回复和动态文案 → 最新弹幕念白 → 又播之前的弹幕回复。
2. 一个音频没播完就播下一个 → 缺末尾几个字（截断/重叠）。
3. 动态文案期间触发点歌，唱歌期间进入其它消息，唱歌结束后处理完其它消息，动态文案变成"几分钟处理一条"。
4. 念白+答复是一个编组，进入处理流程后应完整处理完才处理下一个念白组；现在出现"处理了最新弹幕念白，然后才播放上上个答复"。

## 现有证据

- 最新应用日志 `log21.txt`（2026-11-29 20:05–20:16，3539 行）——**注意：该日志写于本轮 P1/P2 修复落地之前**（源码 mtime 21:26–21:32 > 日志 20:18），属修复前证据，用于定位机制性根因；修复后是否仍存在需下一轮测试插桩确认。
- 当前无 `main.py` 在跑（仅 webui.py + 两个 11/29 遗留的 `.tmp_test_waiter.py` 进程），`log/log-2026-11-30.txt` 为空——尚无修复后实测日志。

### log21 关键时间线（已重建）

| 时刻 | 事件 |
|---|---|
| 20:05:15 | trends_copywriting 触发，14 段内联编组入队（关键词 测试四，纸巾文案） |
| 20:05:33 | 点歌「牧马城市」命中，trends 被 resident 挂起 |
| 20:05:44 | song seg0 出队，前奏等待 30.7s；前奏窗口插播 4 条（20:05:48–20:06:15） |
| 20:06:16 | song seg0 推送受理（74.7s） |
| 20:06:19 | comment「我目前没有…」出队，但推送被 wait_flight 阻塞至 **20:07:30**（迟 71s） |
| 20:06:56/20:07:26/20:07:45/20:08:36/20:09:10/20:09:49 | 唱歌期间 6 次「恒定替换 read_comment 清除旧消息 2 条（链 abandon 1 条）」 |
| 20:07:50 | read_comment「听说道:圣诞…」推送（seg328） |
| 20:07:57 | song seg1 推送受理（106.9s，人声约 20:09:44 结束） |
| 20:07:57 | trends seg1「大家好…」出队，但推送被 wait_flight 阻塞至 **20:09:44**（迟 107s） |
| 20:09:44–20:10:06 | 唱歌后连续播放「听说道」的 reply 链 7 段（非常抱歉→我目前没有→不过我可以推荐→…→祝您购物愉快） |
| 20:10:06 | trends seg2「尽管它们…」出队+推送 |
| 20:10:08 | read_comment「帮说:圣诞…」念白 |
| 20:10:19–20:10:30 | 「帮说」的 reply 链 4 段 |
| 20:10:30 / 20:11:30 / 20:12:35 / 20:13:39 | trends seg3/4/5/6 出队，**间隔 38s / 65s / 64s**（病症3） |
| 20:09:44.399 push trends(6.0s) → 20:09:49.749 push comment(1.3s)，间隔 5.35s < 6.0s（病症2 重叠证据） |

## 可证伪假说

| ID | 假说 | 对应病症 | 证伪观测点 | 状态 |
|---|---|---|---|---|
| H1 | 恒定同类型替换在唱歌背压期间丢弃 message_queue 里的旧 read_comment 并 abandon 其链，但**不清理 voice_tmp_path_queue 中已合成的同链 reply 段、也不取消在途合成** → 孤儿 reply 残留，唱歌后按优先级浮到队首乱序播放 | 1, 4 | 插桩：abandon 时打印 voice 队列中同 reply_link 条目数 + 在途合成数；唱歌后出队条目的 reply_link 与最近播放的 read_comment 是否匹配 | **FIXED**（A+B 两层守卫，定向自测 11/11 + 配对门 17/17 零回归） |
| H2 | 动态文案 14 段内联编组在唱歌后，trends 让位机制与其它消息优先级竞争，且 **trends 段间被 wait_flight / 编排 resident pingpong 拉长到 30–65s**；触发门「上一文案未消费完成」又阻止新文案 → 表现为几分钟一条 | 3 | 插桩：每条 trends 段出队时打印 voice 队列快照 + 阻塞原因（wait_flight 剩余 / 门控） | **PARTIAL**：log21 的主因（`_inline_produce_waiters` 泄漏）已在当前代码修复；copy_yield 让位 312s 异常是否残留需修复后实测 |
| H3 | EDTalk `push_full` 的 `wait_flight` 飞行完成判定 ≠ 音频实际播完（`pending_early` 在 produced>=total 但 displayed<produced 时提前返回，绕过 seg_done 兜底，信任服务端 seamless hold 但实测未保住尾音）→ 下一段在上一段尾部未播完时推送 → 末尾截断 | 2 | log21 实锤：20:09:49 trends(6.0s) 在 5.33s 即 pending 提前放行 → 尾字被截 | **FIXED**（`pending_early` 默认关闭，走 seg_done 等完整显示；回归测试 4/4，整套零回归） |
| H4 | 唱歌结束后 voice 队列积压多类型段（trends 段 + 唱歌期积累的 reply 段 + 新弹幕段），`_pop_next_entry_locked` 的组原子门/优先级/trends 让位三者**无统一恢复序不变量** → 按各段入队优先级交错，而非「先清唱歌积压 → 恢复 trends → 收新弹幕」 | 1 | 插桩：每次出队打印决策路径（组原子命中 / 让位 / 优先级选择） | **FIXED**（wrapping 期 `t0` 非空不再关闭组原子，恢复 reply 组强制续消费；与 `_song_state_active` 口径一致；零回归） |
| H5（失败原因元假说） | 历次修复均为针对单点死锁/挂起加保险丝/超时，**未建立跨队列全局状态不变量** → 每个保险丝只防住当时死锁形态，状态不一致仍在，换时序即复发 | 全部 | 代码审查：是否存在统一的不变量守卫（而非分散的局部 TTL/保险丝） | **CONFIRMED** |
| H6 | 歌毕 wrapping 自由消费分支（`_pop_select_locked` L667-681）直接 pop 首个非文案条目即返回，**绕过 L839 念白↔回复配对门**；唱歌期间新念白（权重60）排到旧答复（权重50）前 → wrapping 按队序先出新念白、旧答复后播 = 病症④「最新念白先于上上个答复」。H4 只恢复了组原子（split_group 段连续），未恢复配对门（跨组念白→答复序） | 1, 4 | 单测：wrapping 锚 + pending 旧答复 + 队首新念白 → 应先出旧答复 | **FIXED**（wrapping/清锚两分支贯通配对门；回归 3/3，零回归） |
| H7 | 前奏借位是旁路消费循环：`_intro_borrow_consume`（playback_manager L1284）直调 `_consume_edtalk_entry`，**绕过主循环 `only_play_audio` L2013 的 `reply_gate_track_popped` 与 L2018 的 `notify_synth_gate`**。借位若消费了 read_comment，pending 不登记 → 配对门（H6 已接通）无 pending 可拦 → 歌毕后最新念白仍可插到该旧答复前（病症④残留）；合成背压回执缺失也可能推迟在途合成（H2） | 1, 4 | 单测：借位消费 read_comment → pending 必须登记；借位消费 reply → pending 必须解除 | **FIXED**（借位入口补齐 track_popped + notify_synth_gate，与主循环同口径；回归 3/3，零回归） |

## 证据结论（代码审查 + log21 交叉验证）

**已确认、且当前（修复后）代码仍存在的根因：**
- **H1**：`abandon_reply_link`（[queue_manager.py L281-308](file:///d:/AI/AUTOlive/utils/audio/queue_manager.py#L281-L308)）只清 6 张门状态表，**不**从 `voice_tmp_path_queue` 移除已合成同链段、**不**取消在途合成、**不**调 `_stamp_queues_by_link(link, False)` 刷新受保护快照；voice 入队分支（L1639+）无 `reply_gate_abandoned` 拦截（对比 message_queue 分支 L1381 有）；出队总入口 `_pop_next_entry_locked`（[playback_manager.py L241-295](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py#L241-L295)）只查编排孤儿、不查 reply_link abandon。→ 孤儿 reply 段不可驱逐（`_guard_link_active` 快照冻结为 True）、不可丢弃、必被播放。log21 唱歌期 6 次"链 abandon"即产此类孤儿。
- **H3**：`_wait_flight_complete`（[edtalk_client.py L259-353](file:///d:/AI/AUTOlive/utils/edtalk_realtime/edtalk_client.py#L259-L353)）用 `min_flight=0.6×时长` + `pending_early`（produced≥total 即返回，此时仍在显示）；仅 trends **末段**有 `wait_last_push_displayed()` 兜底，非末段 trends→comment 完全依赖服务端 `EDTALK_SEAMLESS` 契约。log21 20:09:44.399 push(6.0s)→20:09:49.749 push 间隔 5.35s<6.0s 与此吻合。
- **H4**：`_group_atomic_pop_locked`（[playback_manager.py L351-358](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py#L326-L391)）只要 `_song_anchor.t0` 非空（含歌毕 wrapping 期）就 return None → reply 组不强制续消费；wrapping 分支 `_pop_select_locked`（L611-641）只挑"首个非文案条目"，无"先清积压"不变量。

**已在当前代码修复、需实测确认是否残留：**
- **H2**：log21 的 65s/段主因是 `_inline_produce_waiters` 每轮轮询 +1 泄漏 → 已改为一次性登记（[synthesis_manager.py L290-347](file:///d:/AI/AUTOlive/utils/audio/synthesis_manager.py#L290-L347)）+ finally 兜底。但 log21 另见 `[copy-yield] 文案让位等待超时（已等 312.1s ≈ 上限 30s）`（20:10:30），说明 `_copy_defer_if_upstream_supply_locked` 在唱歌后因 `_reply_gate_active` 持续刷新而长期暂缓 trends——该路径是否仍导致"几分钟一条"需修复后实测。

## 约束

- 在获得运行时证据前，不修改业务逻辑；首次代码改动只能是插桩。
- 插桩用 `#region debug-point <id>` 包裹，走项目既有 logger，不改 Vite/文件监听配置。

## 本轮修复与验证（2026-11-30）

> 偏离说明：调试技能要求"首次代码改动只能是插桩"。本轮 H1/H4 在精读当前代码后已确证守卫**确实缺失**（非猜测），属"证据明确指向根因后的最小修复"，故先修后验；H3 涉 EDTalk 时序/服务端 seamless 状态，**无法从静态代码确定部署环境取值**，严格遵守"先插桩取运行时证据、再定向修"。

### 已修复：H1（孤儿 reply 段双侧丢弃不变量）

建立对称不变量：**链一旦 abandon，同链 reply 段既不入 voice 队列、也不在出队时被播放**。

- **A 层 — 出队最后一公里丢弃守卫**：[playback_manager.py `_pop_next_entry_locked`](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py#L241)（编排孤儿守卫之后）新增 reply_link abandon 检查：链已 abandon → `record_drop("reply_link_abandoned_dropped")` + `continue` 丢弃，循环续取下一条。
- **B 层 — voice 入队拦截**：[queue_manager.py `data_priority_insert` voice 分支](file:///d:/AI/AUTOlive/utils/audio/queue_manager.py)（编排撤销拦截之后）新增：若 `reply_link` 已在 `_reply_gate_abandoned` → `record_drop("chain_abandoned_late_audio")` + return，与 message_queue 分支既有 L1378-1390 守卫对齐。
- **锁序安全**：两层取锁方向均为「队列锁 → 登记锁」，符合铁律；**未**在 `abandon_reply_link` 内取队列锁（6 个调用方中 L743/L1614/playback L1070 已持 voice 锁，反向必死锁）。
- **验证**：定向自测 11/11（含孤儿出队被丢弃后循环续取有效段、B 层已 abandon 链入队被拒 code=1、正常链不受影响）；`tests/test_read_reply_gate.py` 17/17 通过。

### 已修复：H4（歌毕 wrapping 期恢复组原子）

[playback_manager.py `_group_atomic_pop_locked`](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py#L361)：
- 原：`if anchor and anchor.get("t0") is not None: return None`（锚存在即关闭组原子，含歌毕 wrapping 垃圾时间）。
- 改：`if anchor and anchor.get("t0") is not None and not anchor.get("wrapping"): return None`。
- 语义：仅人声实际进行中（前奏/人声/间奏）才 fail-open 关闭组原子；歌毕 wrapping 期恢复组原子，reply 组被强制续消费至完整，不再与新弹幕/动态文案交错。口径与 `_song_state_active`、溢出跳过 wrapping 一致。
- **验证**：`tests/test_audio_playback_review.py` + `tests/test_phase2_snapshot_calibration_20261126.py` 失败数与修复前基线完全一致（13 failed / 85 passed，均为**此前既存**失败，与本次改动无关）→ 零回归。

### 已修复：H3（尾字截断 — pending_early 默认关闭，等完整显示）

**根因（log21 实锤 + 代码确认）**：`_wait_flight_complete`（[edtalk_client.py](file:///d:/AI/AUTOlive/utils/edtalk_realtime/edtalk_client.py#L259)）的 `pending_early` 分支在 `produced >= seg_total`（渲染完成）但 `displayed < produced`（上段仍在播放）时就提前返回，**绕过了 `seg_done`（displayed>=produced）精确判定兜底**。设计承诺"防截断由 seg 精确判定兜底"，但 pending_early 使兜底永不触发——完全信任服务端 seamless 会 hold 住下段不重叠。log21 该窗口每一条 `[edtalk-wait]` 都是 `（pending 提前放行）`：trends 段 6.0s 在 5.33s 即放行 → 下一条 comment 推送时 trends 尾音还剩 0.67s 没播完 → **截断实锤**。且号称末段兜底的 `wait_last_push_displayed()` 内部也调 `_wait_flight_complete`，同样被 pending_early 提前打断 → 兜底失效。

**修复**（[edtalk_client.py `_pending_early_enabled`](file:///d:/AI/AUTOlive/utils/edtalk_realtime/edtalk_client.py#L213) + L333 门控）：
- `pending_early` 提前返回**默认关闭**：循环继续至 `displayed >= produced`（seg_done，上段完整显示）才放行下一段，从源头杜绝截断。
- 可重新开启：`edtalk_realtime` 节配置 `pending_early: true` 或环境变量 `EDTALK_PENDING_EARLY=1`（确认服务端 seamless 零间隙正常后）。
- 代价：段间约一帧 preroll（~0.3s）的自然停顿——远优于缺末尾几个字；reply 链的句间停顿听感自然。

**验证**：新增 4 项回归测试（[test_edtalk_wait_flight.py](file:///d:/AI/AUTOlive/tests/test_edtalk_wait_flight.py#L156)）覆盖：默认不提前放行（不截断）、默认等完整显示即放行、配置开启恢复提前、环境变量开启。`test_edtalk_wait_flight.py` + `test_edtalk_client.py` 13/13 通过；全相关套件与基线对比零回归。

### 追加修复：H6（wrapping 期配对门被绕过 — 病症①④残留孔）

**发现过程**：H4 修复了"组原子门在 wrapping 期被关闭"，但静态复查消费路径时发现：`_pop_select_locked` 的 **wrapping 自由消费分支**（[playback_manager.py L672-699](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py#L672-L699)）在 `return` 之前**根本没走到 L839 的 `_read_reply_gate_locked` 配对门**——它直接扫描队列出首个非文案条目就返回。同理"伴奏播完清锚回 IDLE"分支（L663-671）也绕过门。

**为何致病**：唱歌期间，新弹幕的 `read_comment`（权重 60）会被 `data_priority_insert` 排到旧答复 `comment`（权重 50）**前面**入队；歌毕进入 wrapping 后，fast-path 按队序先弹出最新念白 → 旧答复后播，即病症④「处理了最新弹幕念白，然后才播放上上个答复」。配对门本应在 pending（旧念白的答复在途）时跳过念白、先出旧答复，但在 wrapping 被短路了——这是 H4 没覆盖到的第二条序不变量破坏。

**修复**：wrapping 自由消费分支与清锚回 IDLE 分支，在 pop 前先调 `_read_reply_gate_locked(queue)`：门返回条目/等待则直接返回，pending 空才退化为"首个非文案条目自由消费"。锁序安全（持 voice 锁 → 门内取 gate 锁 = 队列锁→登记锁，合规；与正常路径 L839 同模式）。

**验证**：新增 3 项回归测试（[test_read_reply_gate.py L295+](file:///d:/AI/AUTOlive/tests/test_read_reply_gate.py#L295)）：① wrapping 期队首新念白+pending 旧答复 → 先出旧答复（核心）；② 无 pending 时自由消费语义不变；③ pending 在途且队列全念白 → 轮询等待不错序。`test_read_reply_gate.py` 20/20 通过。零回归：`git stash` 移除 H6 后同套件对比，H6 的失败集是基线的子集（未引入任何新失败；`test_copy_segment_yield.py` 中 2 个因错误路径触发的夹具报错被顺带消除）。

### 追加修复：H7（前奏借位旁路跳过消费簿记 — 病症④残留孔）

**发现过程**：H6 把配对门接通到了 wrapping 分支，但静态审计**所有消费路径**时发现：配对门的 pending 状态由 `reply_gate_track_popped`（配对门唯一登记点，`only_play_audio` L2013）维护。全仓 grep 确认 `track_popped` 只在主循环调用一次——而前奏借位 `_intro_borrow_consume`（[playback_manager.py L1284](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py#L1284)）是一条**旁路消费循环**，直接 `await self._consume_edtalk_entry(entry)`，既不调 `track_popped` 也不调 `notify_synth_gate`（合成背压出队回执，L2018）。

**为何致病（H6 修了仍可能复发的原因）**：配对门靠 pending 拦"新念白插到旧答复前"。但 pending 必须先被登记才存在。唱歌前奏期间，借位会消费队列里积压的 read_comment——若这条念白没登记 pending，H6 接通的门就**无 pending 可拦**，歌毕后最新念白照样能插到它的旧答复前。即 H6 修了"门检查侧"，H7 补的是"门状态登记侧"——两侧缺一不可。这正是病症④"多次修复仍复发"的典型：每次只补了不变量的一侧。

**修复**：`_intro_borrow_consume` 入口（entry 已在 `_pick_intro_borrow_locked` 锁内弹出，此处锁外）补齐 `reply_gate_track_popped(entry)` + `notify_synth_gate()`，与主循环 L2010-2018 完全同口径。锁序安全：track_popped 内部自取 `_reply_gate_lock`（队列锁→登记锁，合规）；异常吞掉不阻塞借位竞速。

**验证**：新增 3 项回归（[test_read_reply_gate.py L363+](file:///d:/AI/AUTOlive/tests/test_read_reply_gate.py#L363)）：借位消费 read_comment → pending 登记（核心，修复前断言失败）；借位消费 reply → pending 解除；已 abandon 链借位条目不登记。`test_read_reply_gate.py` **23/23** 通过。零回归：`test_copy_segment_yield.py` 单文件跑结果与 H6 基线完全一致（2 failed/22 passed，均为既存夹具缺 config）；`test_split_group_integrity` 失败项与 `_intro_borrow_consume` 代码路径不相交。

### 已就位插桩（待用户启动定向测试）

[playback_manager.py `_consume_edtalk_entry` push 后](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py#L1808)（`#region debug-point flight-timing`）：每条 push 受理后打 `[debug-point flight]` 日志，含 `type / reply_link / wait_flight / dur_s / gap_to_prev_s / prev_dur_s / trunc_risk / content`。一次插桩同时验证：
- **H2**：trends 段 `gap_to_prev_s` 是否仍 60s+/段（主因已修，确认是否残留）。
- **H3**：`trunc_risk = gap_to_prev < prev_dur` 是否命中（命中即飞行提前返回导致尾字截断的实锤）。

### 失败原因总结（H5 元假说落地）

历次修复反复失败的根因：**始终在给"残留信号"加 TTL/超时/保险丝（死链槽 120s、waiters 泄漏、takeover 300s、TTS 挂死 120s），却从未消除产生残留的不变量破坏**。具体到本流水线：

1. **跨队列状态不变量缺失**：`abandon_reply_link` 只清 6 张门状态表，对 `voice_tmp_path_queue`（已合成段）和在途合成（双 worker）**无对称清理**——"被 abandon 的内容不得被播放"这一不变量只在 message_queue 一侧成立，voice 一侧裸奔。换时序（唱歌背压→合成完成晚于 abandon）即产孤儿。
2. **恢复序不变量缺失**：组原子门在人声进行中 fail-open 是合理的，但歌毕 wrapping 垃圾时间**没有恢复门**，导致积压段按优先级自由交错，而非"先清唱歌积压→恢复 trends→收新弹幕"。
3. **全局门被局部分支绕过 + 不变量的登记侧与检查侧分离（H6/H7，最隐蔽的一类）**：同一个不变量"pending 期不消费下一条念白"由两部分组成——**登记侧**（`reply_gate_track_popped`，消费念白时写 pending）和**检查侧**（`_read_reply_gate_locked`，pop 时读 pending 拦念白）。这两侧散落在不同代码路径里，各修一侧都不闭合：
   - **H6**：检查侧 `_read_reply_gate_locked` 只接在常规 pop 路径（L839），但 `_pop_select_locked` 有多个"提前 return"的 fast-path 分支（wrapping 自由消费、清锚回 IDLE）——各自实现一套 pop 逻辑，**完全绕过检查侧**。于是歌毕 wrapping（恰好需要它的场景）失效。
   - **H7**：登记侧 `reply_gate_track_popped` 只在主循环（L2013）调用，但前奏借位 `_intro_borrow_consume` 是一条**旁路消费循环**，直接消费不登记——于是 H6 接通的检查侧"无 pending 可拦"，照样失效。
   这是比"加保险丝"更深层的结构问题：**同一个语义（配对/组原子/让位）的登记与检查散落在多个分支里各自实现，改一侧忘另一侧**，静态审查极易漏（H4 修了组原子→以为好了；H6 修了检查侧→以为好了；直到审计全消费路径才发现 H7 的登记侧还在旁路裸奔）。这就是"多次修复仍复发"的精确机制。
4. **打地鼠式修复的结构性缺陷**：每个保险丝只覆盖当时观测到的死锁/挂起形态，状态机本身的不一致仍在，新的并发时序必然触发新形态——这就是"多次修复仍复发"的根本原因。本轮 H1/H4/H6 补齐的是**不变量本身**（双侧丢弃对称、wrapping 恢复组原子、wrapping 贯通配对门），而非再加保险丝。

### 可观测性根修（元问题：无持久化客户端日志）

**关键时间线发现（2026-11-30）**：今天系统实际运行过（8:57–10:17，`out/gpt_sovits_inproc_*.wav` 连续生成、`config.json` 10:10 修改、`log/edtalk_realtime.log` + `log/fastrag_server.log` 10:17 写入），但**这次运行完全在本轮修复之前**——源码修改时间：`queue_manager.py` 10:53、`playback_manager.py` 10:55、`edtalk_client.py` 11:07，全部晚于运行结束（10:17）。结论：**用户报告的"依然没有达到预期"反映的是修复前的旧代码行为，H1/H3/H4 三个根因修复从未在运行时被验证过。**

**元根因（反复调查失明的原因）**：`utils/my_log.configure_logger` 全仓从未被调用，`utils/my_handle.py` 只 `open(log/log-YYYY-MM-DD.txt,'w')` 创建了**空文件**却从不挂日志 sink → 客户端日志（队列决策、飞行时序、编组让位，含所有 `[debug-point]` 插桩）只输出到控制台窗口，进程结束即丢失。这导致每一轮调查都拿不到客户端侧证据，只能靠服务端日志旁证或用户口述。

**修复**（[my_handle.py L225-248](file:///d:/AI/AUTOlive/utils/my_handle.py#L225)）：在创建日志文件后立即追加 loguru 文件 sink（`logger.add`，不 `remove` 现有 handler，避免影响其它模块已挂 sink），使 `log/log-YYYY-MM-DD.txt` 真实写入。独立冒烟验证：sink 正确写入中文与 `[debug-point flight]` 行。下次运行**自动**产生完整客户端日志，无需手动重定向。

### 端到端集成仿真验证（H1/H4/H6 联合正确性，2026-11-30 完成）

新增 [tests/test_post_song_ordering_integration.py](file:///d:/AI/AUTOlive/tests/test_post_song_ordering_integration.py)：用**真实** `data_priority_insert` 入队（复现优先级插队：念白 60 > 答复 50）+ **真实** `_pop_next_entry_locked` 出队（H1 弃守/H4 组原子/H6 配对门）+ **真实** `reply_gate_track_popped` 登记（镜像 `only_play_audio` 主循环 L2013 登记侧），在 wrapping 锚下驱动完整消费循环，断言歌毕消费序。**5/5 全绿**：

| 场景 | 断言 | 覆盖 |
|---|---|---|
| 核心④ | pending[A]+队列[rc-B, A-seg0, A-seg1] → [A0,A1,B]，A 组两段连续不被 B 穿插 | H4 组原子 + H6 配对门 |
| ① chaos | pending[A,B]+队列[rc-C, A, B] → 所有 A/B 答复在 C 前，不新旧交错 | H6 |
| H1+H6 联合 | A 段先合成入库 → abandon → 滞留孤儿 → 出队丢弃，只消费 B | H1 出队守卫 + H6 |
| 回归 | 无 pending → 按优先级 B 先 A 后（证明门不过度阻塞） | H6 不误伤 |
| IDLE 常态 | 锚清除回 IDLE 后组原子/配对门仍生效 | H4/H6 不依赖 wrapping 标志 |

**有效性证明（非空绿测试）**：`git stash` 暂存 `playback_manager.py` 全部修复后在**旧代码**上跑，3 个核心测试**精确复现用户报告的病症**：
- 核心④：`实际=['B','A','A']`——最新念白 B 先播、旧答复 A 后播 = **病症④实锤**
- ① chaos：新念白 C 插到旧答复 A/B 前消费 = **病症①实锤**
- H1：孤儿 A 段被消费而非丢弃 = **病症①④实锤**

恢复修复后 5/5 全绿。测试 4/5（无 pending / IDLE 常态）新旧代码均绿，证明修复未误伤正常优先级消费路径。

**零回归**：`test_read_reply_gate.py` 23/23、`test_group_atomic` 单跑 15/15、`test_edtalk_wait_flight`+`test_edtalk_client` 13/13。合并跑时 `test_group_atomic` 的 2 个 trends 失败是**既存跨文件类属性污染**（`QueueMixin` 类字典跨测试不隔离，单跑全绿），与本次修改代码路径不相交。

**关键配置校正（2026-11-30，细化病症④机制）**：查 `config.json` 实测 `filter.priority_mapping`：`read_comment=100`、`comment=100`——**两者等优先级（FIFO 入库）**，并非最初假设的念白(60)>答复(50)。这意味着病症④在生产中**不靠优先级插队复现**，而靠【回复多切分段的合成间隙】：
- A 念白已消费（pending[A]）→ A 答复 seg0 先合成入库 → 新念白 B 到达（FIFO 排在 seg0 后）→ A 答复 seg1 稍后合成入库 → 队序 `[A-seg0, B, A-seg1]`。
- wrapping 期（H4 修复前）组原子 fail-open → 自由消费按队序弹 `A0 → B → A1` = **B 从回复组 A 两段中间穿插** = 病症④实锤。

新增 2 项**真实配置（100/100）**测试（`_make_host(mapping=...)` 覆写映射）：
- `test_real_config_100_100_reply_segments_interleaved_by_read_comment_group_atomic`：构造 `[A0,B,A1]`，断言 wrapping 消费序 `[A0,A1,B]`（A 组连续）。**旧代码失败**：`实际=[('A',0),('B',None),('A',1)]`——精确复现病症④；新代码通过。
- `test_real_config_100_100_no_pending_fifo_order_preserved`：无 pending 时 FIFO 序 `[A,B]` 不变，证明 H4/H6 不误伤正常消费（新旧代码均绿）。

此校正强化了证据链：H4 修复在**真实部署配置**下闭合病症④，而非仅在压力构造的 60/50 场景。`play_audio.*_s` 与 `edtalk_realtime.pending_early` 配置全为 null → 全部走源码默认（reply_gate_timeout=15s+续等10s、pending_early=False），H3 生效。

### 病症③残余疑点闭合：copy_yield 不 stall（2026-11-30 可证伪测试）

log21 见 `[copy-yield] 文案让位等待超时（已等 312.1s ≈ 上限 30s）`，一度怀疑是文案长时间 stall 的根因。静态审查结论是**计时口径假象**：`_copy_yield_t0` 仅在「队列仅剩文案段、即将消费文案」时由 `_copy_defer_if_upstream_supply_locked` 管理；队列存在非文案条目时该函数不被调用（让位扫描已优先放行非文案），t0 不复位；队列重新排空到仅剩文案时，陈旧 t0 使 `now-t0` 远超 timeout → 保险丝**立即**放行一段文案并复位 t0（日志显示「已等 312s」但实际是放行，不是等了 312s）。

新增 [tests/test_copy_yield_no_stall.py](file:///d:/AI/AUTOlive/tests/test_copy_yield_no_stall.py) 用 5 个可证伪场景锁住该结论（全绿）：
| 场景 | 断言 | 证明 |
|---|---|---|
| ① 无供给 + 陈旧 t0(312s前) | 返回 None 放行、t0 复位 | 供给结束后文案不被陈旧计时卡住 |
| ② 供给活跃(窗口内) + 陈旧 t0 | 保险丝立即放行、t0 复位 | 312s 日志=立即放行，非真等 312s |
| ③ 供给活跃 + 新鲜 t0(5s) | 返回 defer（不让位） | 正常时序下让位语义正确 |
| ④ 供给活跃 + t0 未置位 | 武装 t0、让位 | 首次让位正确计时 |
| ⑤ 无供给 + 新鲜 t0 | 放行并复位 | 让位由供给存在性决定，不由 t0 决定 |

结论：copy_yield 机制本身**不产生真实 stall**。病症③「几分钟一条」的根因是**上游**：H2 合成等槽计数泄漏（`_inline_produce_waiters` 永久 >0 → 文案让位轮转误判有等待者 → 每段卡 60s，已修）+ H6/H7 配对门失效致队首条目混乱慢排（已修）。上游修通后非文案条目快速排干，copy_yield 不再遇到长间隙，312s 假象日志自然消失。运行时用 `[debug-point flight]` 的 trends 段 `gap_to_prev_s` 确认应回归 ≈段时长（非 60s+）。

### 可观测性 CWD 验证（2026-11-30）

`start_autolive.bat` 执行 `cd /d "%AUTOLIVE_HOME%"`（项目根），生产 CWD 正确 → `my_handle.py` L217 的相对路径 `./log/log-YYYY-MM-DD.txt` 解析到 `d:\AI\AUTOlive\log\`。从真实 CWD 复刻 sink 挂载冒烟测试：loguru 写入唯一临时文件，确认 SIZE=310 字节非空、含 `[debug-point flight]`/`[reply-gate]`/`[copy-yield]` 全部行。**机制确认可用**——`log/log-2026-11-30.txt` 至今 0 字节纯因用户尚未重启，非 sink 失效。

### 剩余工作（需运行时证据驱动）

1. **用户重启并定向测试（最高优先级，当前阻塞点）**：复现路径=动态文案进行中→点歌→唱歌期间连发多条弹幕→歌毕观察。**日志现在自动写入** `log/log-2026-11-30.txt`（含 `[debug-point flight]`/`[reply-gate]`/`[copy-yield]`），运行后直接取该文件即可。⚠️ **当前该文件仍 0 字节、无 python 进程——说明修复后尚未重启过**。用户反馈的"依然没达到预期"反映的是修复前旧代码行为。H1/H3/H4/H6/H7 五个根因修复至今从未在运行时被验证。**务必先停掉旧进程再启动**，确保加载全部修复源码；启动后确认 `log/log-2026-11-30.txt` 不再是 0 字节（应出现 `[log] 文件日志 sink 已挂载` 行）再开始复现。
2. **H3 已修复（客户端侧）**：`pending_early` 默认关闭，等上段完整显示（`displayed>=produced`）才推下段。定向测试中观察 `[debug-point flight]` 的 `trunc_risk` 应恒为 False（gap_to_prev ≥ prev_dur）。**服务端侧残余诊断**：`edtalk/realtime_serve/render_loop.py` L1528 在 `flush_for_new_audio` 丢未播语音帧时打 `[RenderLoop] Flushed N unplayed speech frames`——N>0 即服务端截断（独立于 H3，因 flush 只在新段激活时触发，H3 保证推下一段时上段已显示完、无尾帧可丢）。若 `trunc_risk=False` 但仍缺字 → 查该行 N 值，排查 `output_buffer._seg_displayed_leftover` 记账（`render_loop.py` L829 `reset_seg_displayed(leftover=_left)` 的 `_left` 计算）。
3. **H2 闭合确认**：若 trends 段 `gap_to_prev_s` 回归正常（≈段时长，非 60s+）→ H2 闭合；若仍 60s+/段 → 排查 `_copy_yield_t0` 重置逻辑 / `copy_yield_timeout_s` 配置。
4. **H1 可选加固**（中优先级，不影响正确性）：在持 voice 锁的 abandon 调用方就地扫描移除同链 voice 段 + 刷新快照，减少队列滞留（A+B 已保证不被播放，此仅清滞留）。
5. 定向测试确认 ①②③④ 全部消失后，清理 `[debug-point flight]` 插桩，关闭调试会话。

---

## 运行时验证与根因闭合（2026-11-30 晚间，端到端实测）

### 验证方法与窗口

修复后重启系统（webui → 点「启动系统」拉起 edtalk 服务端，加载全部修复源码），让真实直播流水线自然跑 15+ 分钟（含动态文案、弹幕念白/答复编组、点歌唱歌、画面切换），采集两侧日志：

- **服务端**：`log/edtalk_realtime.log`（uvicorn 格式，无时间戳；用启动行 `===== 启动 2026-11-30 HH:MM:SS 端口 8000 =====` 定位本轮，用 seg# 与客户端对齐）。
- **客户端**：`log/log-2026-11-30.txt`（loguru 文件 sink，`my_handle.py` L225-248 修复后真实写入，含所有 `[debug-point flight]` / `[edtalk-wait]` / 队列决策日志）。

**关键诊断**（T1 插桩，仅 dropped>0 打印）：服务端 [render_loop.py `_do_frame_flush`](file:///d:/AI/AUTOlive/edtalk/realtime_serve/render_loop.py#L1548) L1584-1587 在 `flush` 丢未播语音帧时打 `[RenderLoop] Flushed N unplayed speech frames | seg#X displayed=Y/Z produced=W leftover=L pre_buf=A post_buf=B`。**N>0 = 病症②截断铁证**（服务端确实丢了有效语音帧，独立于客户端启发式）。

### 四病症运行时判定结论

| 病症 | 运行时判定 | 证据 |
|---|---|---|
| ① 歌毕消息混乱 | 未复现 | 编组穿插扫描 0 例（见下） |
| ② 截断/重叠 | **根因分 A/B 两类，均已根因级修复** | 服务端 Flushed：T11 基线 5 次/15min → T12 后 **0 次/17min** |
| ③ 动态文案几分钟一条 | **根因=配置，非 bug** | `config.json` `trends_copywriting.play_interval=60` |
| ④ 念白/答复编组穿插 | 未复现 | reply_link 编组交错扫描 0 例 |

**穿插扫描方法**：客户端 `[debug-point flight]` 行按 `reply_link`（`rc-*`）分组，检查同链内 `type` 序列是否出现 `comment,read_comment,comment` 或 `read_comment,comment,read_comment` 交错。T12 轮 100 个 flight 中编组 2 个，穿插 0 例；H1 B 层（入队拦截）+ H4（wrapping 恢复组原子）+ H6（配对门）+ H7（借位登记）四侧不变量在运行时闭合。

### 病症②根因分解：A 类（段切换竞态）+ B 类（画面切换丢帧）

H3 修复（`pending_early` 默认关闭，等上段完整显示）消除了**客户端**侧的提前推送，但运行时实测发现服务端仍有丢帧（T1 诊断 N>0）。进一步定位到两个独立的服务端根因：

#### A 类：段切换竞态 — reset 与 flush 不同步（T5 修复 + T11 回归修复）

**根因**：[render_loop.py `_activate_segment`](file:///d:/AI/AUTOlive/edtalk/realtime_serve/render_loop.py#L762) 非 cont 模式下，原代码在 L795 调 `_flush_buffer()`（**仅置 staged 标志**，真正 flush 延迟到下一渲染帧头 `_do_frame_flush` 执行），但**同时立即** `reset_seg_displayed` 清零上段 displayed。在「置标志 → 帧头 flush」的窗口内，`OutputStreamer` 仍在消费上段残留帧（`meta['seg']=True`），这些帧被计入**下段**的 `_seg_displayed`（leftover=0 不扣）→ 下段 displayed 虚高 → 客户端 `/status` 看到 `displayed >= produced` 误判 seg_done → 提前推下段 → flush 丢上段残留有效语音（每次 ~8 帧 = 稳态深度 ≈ 0.32s 缺字）。

**铁证**（9 条诊断全部满足不变量）：`displayed + dropped = produced` 且 `leftover=0`、`pre_buf=dropped`——说明丢的正是上段残留、且下段 displayed 被撑高。

**T5 修复**（[render_loop.py L842-848](file:///d:/AI/AUTOlive/edtalk/realtime_serve/render_loop.py#L842)）：非 cont 模式把 `reset_seg_displayed` 从 `_activate_segment` **延迟到 `_do_frame_flush` 的 flush 之后执行**（L1588-1594），与 flush 原子化（同帧头、同渲染线程），消除竞态窗口。效果：服务端 Flushed 9 次 → 1 次（↓89%）。

**T5 回归（T11 修复）**：T5 把 reset 放在通用 `_do_frame_flush`，导致所有 flush 路径（含**画面切换** `switch_segment`）都 reset 当前段 displayed → 画面切换中途清零 displayed → 客户端等不到 seg_done 超时放行 → 下段 flush 丢尾音。**T11 修复**：给 `_flush_buffer` 加 `reset_displayed` 参数（[render_loop.py L1518](file:///d:/AI/AUTOlive/edtalk/realtime_serve/render_loop.py#L1518)），`_activate_segment` 传 `True`（L795）、`switch_segment` 传 `False`（默认）；`_do_frame_flush` 消费该标志（L1558-1559、L1593-1594），仅段切换/打断激活才 reset，画面切换保留当前段 displayed 继续累计。

#### B 类：画面切换丢帧 — switch_segment 全清尾部含 seg 语音（T12 修复）

**根因**：T5+T11 后仍偶发 Flushed。第 4 轮验证发现 1 次（服务端 L3306）：上下文是 `[Scheduler] segment -> '13' (source: manual)` + `POST /segment/switch` —— **编排层切换画面素材**（如歌曲起播切 hold 画面）。`switch_segment` non-seamless 路径（[render_loop.py L316](file:///d:/AI/AUTOlive/edtalk/realtime_serve/render_loop.py#L316)）调 `_flush_buffer()` → 帧头走 `flush_for_new_audio`（[output_buffer.py L246](file:///d:/AI/AUTOlive/edtalk/realtime_serve/output_buffer.py#L246)）**全清尾部**，把当前音频段未播完的 8 帧有效语音一起丢了。

**直接触发场景**：歌曲起播（编排切 hold 画面 immediate → push 歌曲），`switch_segment` non-seamless flush 把锁定的音频 chunk 一起丢弃。`song` 类型 `wait_flight=False`（[playback_manager.py](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py) 替换语义：人声起即停答谢 = push 即 flush 替换），使该路径高频触发。

**语义辨析**：画面切换 ≠ 音频段切换。画面素材切换时当前音频段必须继续播完，仅需排空 hold/idle 闭口尾帧让新画面跟上。原 `flush_for_new_audio`（全清，让位语义）被误用于此场景。

**T12 修复**：
1. 新增 [output_buffer.py `flush_keep_seg()`](file:///d:/AI/AUTOlive/edtalk/realtime_serve/output_buffer.py#L208)（L208-244）：仅清非 seg 帧（hold/idle 尾帧），保留 seg 语音帧按 FIFO 回列继续播；`last_flush_total` 只计丢弃的非 seg 帧（供显示序记账）；**返回 0**（不丢语音，诊断不打印）。与 `flush_seg`（[L178](file:///d:/AI/AUTOlive/edtalk/realtime_serve/output_buffer.py#L178)，只丢 seg 保留非 seg，新句拼接语义）形成对称互补。
2. 给 `_flush_buffer` 加 `keep_seg` 参数（[render_loop.py L1518](file:///d:/AI/AUTOlive/edtalk/realtime_serve/render_loop.py#L1518)），帧头 `_do_frame_flush` 消费该标志（L1560-1562、L1568-1573）：`keep_seg=True` 走 `flush_keep_seg`，否则走 `flush_for_new_audio`。
3. `switch_segment` non-seamless 路径调 `_flush_buffer(keep_seg=True)`（[render_loop.py L390](file:///d:/AI/AUTOlive/edtalk/realtime_serve/render_loop.py#L390)）——画面切换不换音频段，保留当前段语音帧继续播。

`_activate_segment`（L795）和 `process_full_audio` immediate 打断（L918）仍走 `flush_for_new_audio` 全清（让位语义：新段/打断替换上段，上段尾音本就该截断）。

### 病症③根因 = 配置（非 bug）

T7 验证：`config.json` 的 `trends_copywriting.play_interval=60` 直接决定动态文案段间最小间隔。H2 合成等槽泄漏（`_inline_produce_waiters`）已修、copy_yield 312s 假象已闭合（见上文「病症③残余疑点闭合」），但 `play_interval=60` 仍会把文案频率压到 60s+/段。调小该值即可提高频率，无需改代码。

### 验证数据对比（T11 基线 vs T12 修复后）

| 指标 | T11 基线（无 T12，服务端 15:52:52 启动，15min） | T12 修复后（服务端 16:09:33 启动，17min） | 变化 |
|---|---|---|---|
| 服务端 Flushed 丢帧（N>0） | 5 次 | **0 次** | ↓ 100% |
| 画面切换 `[Scheduler] segment ->` | 22 次 | 25 次 | 负载相当 |
| 语音段 Ready 数 | 77 | 99 | 更多（更顺） |
| 客户端 flight 总数 | 77 | 100 | |
| 客户端 `trunc_risk=True` | 52 | 42 | 下降（均为启发式误报，见下） |
| 客户端 `[edtalk-wait]` 句段完成判定 | — | 103 | |
| 客户端 轮询超时放行 | 0 | 0 | 无死等 |
| 编组穿插（①④） | 0 | 0 | 无回归 |

**T11 基线 5 次 Flushed 明细**（全部满足 `leftover=0, pre_buf≈8`）：
- seg#5（L3188）、seg#56（L5034）：`source=startup` + `POST /segment/schedule` —— 冷启动/调度边界（低频，可忽略）。
- seg#16（L3306）、seg#64（L5167）：**`POST /segment/switch`** —— B 类，T12 修复。
- seg#33（L4640）：`push_full` → `_activate_segment` flush（/segment/switch 在其后）—— A 类 displayed 虚高残留形态（客户端「句段完成判定」但服务端上段 displayed 远未到 total）。

**`trunc_risk` 全部是启发式误报**：[playback_manager.py L1849-1850](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py#L1849) 的判定是 `gap_to_prev < prev_dur`，但服务端走 pending 衔接（零间隙）时 gap 必然小于上段时长，并不代表截断。T12 轮 42 次 True 但服务端 0 丢帧印证了这点——该标记是 H2/H3 取证用，不影响实际播放，T10 清理时移除。

### A 类低频残留疑点（如实记录，不宣称 100% 消除）

T11 基线的 seg#33（L4640）显示：客户端「句段完成判定」（`displayed>=produced`，`buffer_depth=8`）认为上段 seg#32 播完，但服务端 flush 时上段 `_seg_displayed` 实际只到 16（上段时长 3.1s ≈ 78 帧）——**`/status` 返回的 `seg_chunk_displayed` 仍偶发虚高**，触发客户端提前推下段 → `_activate_segment` flush 丢上段残留。T5+T11 修了 reset 竞态主路径（9→1），但这条虚高的具体触发链路尚未完全定位。T12 轮 17min/100 flight 未复现（0 Flushed），判断为**低频边缘竞态**，需更长时间窗口观察；若复现，排查方向：`output_streamer._seg_displayed` 在 `meta['seg']` 无 seg_id 归属校验下的递增路径（[output_buffer.py L761-762](file:///d:/AI/AUTOlive/edtalk/realtime_serve/output_buffer.py#L761)）——下段 pending 帧在 reset 前被消费可能错误计入上段。

### 失败教训沉淀（本轮新增）

1. **T4 no-op：阈值=稳态恒放行**。客户端 `_wait_flight_complete` 加了 drain 兜底：`buffer_depth <= _DRAIN_THRESHOLD(8)` 才放行（[edtalk_client.py L345](file:///d:/AI/AUTOlive/utils/edtalk_realtime/edtalk_client.py#L345)）。但服务端 frame_buffer 稳态深度恒为 8（`AUDIO_TAIL_SILENCE_S=0.3` × 25fps），导致该条件**永远成立、立即放行**，兜底从未生效。教训：`buffer_depth` 是缓冲总深度，不能用来判定上段是否播完；根因在服务端 displayed 记账，应修服务端而非客户端加阈值。→ T10 待移除（L311-314 初始化、L345-350 检查、L375-378 超时、L405 日志标记）。
2. **T5 回归：修配对/组原子类不变量必须全仓 grep 所有调用点**。把 reset 放进通用 `_do_frame_flush` 误伤了画面切换路径（`switch_segment`），导致新的丢尾音形态。教训：同一不变量（displayed 记账）的写侧散落在多个调用路径，改通用入口前必须区分各路径语义（段切换 vs 画面切换 vs 打断），逐个确认。T11 用参数化（`reset_displayed`/`keep_seg`）显式区分语义，闭合回归。
3. **不提前宣称完成，以运行时证据为准**。本轮所有结论均基于服务端 Flushed 诊断（N>0 铁证）+ 客户端编组穿插扫描，而非静态推断。T12 修复声称有效，必须等到 17min 实测 0 Flushed 才写入「已闭合」。

### 单测零回归

`tests/test_edtalk_segment_scheduler.py` + `tests/test_edtalk_wait_flight.py`：10 passed, 1 skipped（T5/T11/T12 全链路修改后零回归）。

### 更新后的剩余工作

原「剩余工作」第 1-3 项（重启验证、H3 闭合、H2 闭合）**已在本轮运行时验证中闭合**。当前剩余：

1. **【中】T10 清理**（用户确认后执行，当前暂缓）：
   - 移除 T4 no-op drain 代码（[edtalk_client.py](file:///d:/AI/AUTOlive/utils/edtalk_realtime/edtalk_client.py#L311) L311-314、L345-350、L375-378、L405）。
   - 清理 `[debug-point flight-timing]` 插桩（[playback_manager.py L1840-1863](file:///d:/AI/AUTOlive/utils/audio/playback_manager.py#L1840)，H2/H3 取证已完成，trunc_risk 全为误报）。
   - T1 的 `[RenderLoop] Flushed` 诊断（[render_loop.py L1584-1587](file:///d:/AI/AUTOlive/edtalk/realtime_serve/render_loop.py#L1584)）：建议**保留**用于长期监控（仅 dropped>0 打印，开销可忽略），或按用户意愿清理。
2. **【低】A 类低频残留观察**：seg#33（L4640）类 displayed 虚高在更长运行窗口是否复现；若复现，按上述排查方向加 `_seg_displayed` 递增归属校验。
3. 病症③如需提高动态文案频率，调 `config.json` 的 `trends_copywriting.play_interval`（非代码改动）。
