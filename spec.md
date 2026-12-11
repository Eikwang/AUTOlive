# Spec：AUTOlive 消息队列四病症——运行时验证与病症②截断根修

## 背景与目标

24h 直播自动播报系统（PowerShell7 + Python runtime312）的消息处理流水线有 4 个反复复发病症，历经多轮修复仍未解决。前序轮次已完成静态修复 H1/H2/H3/H4/H6/H7 并通过单测，但**缺乏运行时证据**确认修复在生产配置下生效。

用户于 2026-11-30 重启系统（PID 24356，13:41:56 启动），生成 `log/log-2026-11-30.txt`（413KB，2004 行，13:42:50–14:11:06，约 28 分钟）和服务端日志 `log/realface_realtime.log`（37 万行）。本 spec 基于这批运行时证据，**逐项判定四病症是否闭合，定位未闭合病症的根因，并给出根修方案**。

目标：让系统恢复正确，四病症全部消失，且修复有运行时证据支撑（不再"打地鼠"）。

## 运行时证据摘要（已采集，无需重跑）

### 修复加载确认
- `[log] 文件日志 sink 已挂载` 1 次、`[debug-point flight]` 133 次、`trunc_risk` 133 次——全部插桩生效。
- 客户端 H3 修复（`pending_early` 默认关）确认生效：`[realface-wait]` 判定分布 = 130 次 seg_done、**5 次轮询超时放行**、**0 次 pending_early**。

### 四病症判定

| 病症 | 判定 | 证据 |
|------|------|------|
| ① 歌毕混乱 | **未复现** | 抽检 13:48:32–13:49:51 歌毕窗口消费序有序（entrance→read_comment→trends→read_comment→comment组）；H1 B 层拦截生效 |
| ② 截断 | **未闭合** | 客户端 22 次 `trunc_risk=True`；服务端今天 **90 次 `Flushed N unplayed speech frames`**（48 次丢 8 帧），dropped 1~8 波动，最大 8 = buffer 深度 |
| ③ trends 几分钟一条 | **部分未闭合** | 68 段 trends，mean gap 8.8s（修复前 60s+/段），但仍有 max 107s、50s、36.5s 大间距——需确认是让位还是 stall |
| ④ 编组穿插 | **未复现** | 全日志扫描未发现同 link 的 `comment,read_comment,comment` 穿插；念白B→答复B 编组完整（link 一致、6 段连续） |

### 病症①④闭合的关键证据
- 念白A（link=rc-...5900「冷不冷」）13:48:32 消费后，其 6 段答复（wav 22-27）在 13:48:52–13:49:13 合成完成入队时，**全部被 H1 B 层拦截丢弃**：`被遗弃链音频迟到入队拦截（link=rc-...5900）——链已 abandon，丢弃`。
- 全日志 143 条 abandon/恒定替换/拦截标记，`[reply-gate] 已 abandon 链孤儿段出队丢弃`（H1 A 层）0 次——B 层已全部拦截，无孤儿段漏到出队侧。
- 结论：H1（孤儿段双侧丢弃）+ H4（歌毕组原子）+ H6/H7（配对门检查/登记侧贯通）在生产配置（read_comment=comment=100，FIFO）下闭合病症①④。

## 病症②截断根因分析（核心）

### 证据链
1. 客户端 22 次 `trunc_risk=True`，全部 `wait_flight=True`，deficit 高度规律 ≈ 0.3s。
2. 0.3s = `AUDIO_TAIL_SILENCE_S`（render_loop.py L116）= `tail_frames = round(0.3 × 25fps) = 8 帧` = 音频缓冲稳态深度（OUTPUT_BUFFER_PLAN.md L812：`_buffer_latency_s() ≈ 0.32s @ 8帧`）。
3. 服务端 `flush_for_new_audio`（output_buffer.py L208-245）丢帧时，只把打了 `seg` 标记的帧计入 `dropped`（L239）。tail 静音帧按设计**不打 seg**（render_loop.py L1227-1233：`is_voice = _lip_idx < self._seg_chunk_total`，tail 帧 `_lip_idx >= total` → 不打 seg）。
4. 但日志报告 `Flushed 8 unplayed speech frames` → **被丢的是打了 seg 的有效语音帧**，不是 tail 静音。
5. 结论：客户端判定 seg_done（`displayed>=produced>=total`）推下段时，frame_buffer 里还有 0-8 帧有效语音帧没被 OutputStreamer 消费完 → 服务端非 cont 模式 `_activate_segment` → `_flush_buffer` → 帧头 `_do_frame_flush` → `flush_for_new_audio` 全丢 → 用户听到末尾缺 0.3s（几个字）。

### displayed 虚高的可疑机制（需诊断确认，禁止盲改）
`seg_chunk_displayed`（service.py L471）= output_streamer 的 `_seg_displayed - _seg_displayed_leftover`（output_buffer.py L454-457）。`_seg_displayed` 在 OutputStreamer 取帧消费时递增（L724）。

候选根因（按可能性排序）：
1. **段切换竞态**：`_activate_segment` 内 L829 `reset_seg_displayed`（立即执行，持 `_audio_lock`）把 `_seg_displayed` 清零，但 L781 `_flush_buffer` 只置标志、真正 flush 在下一渲染帧头（L1201 `_do_frame_flush`）。两者之间 OutputStreamer 可能消费上段残留帧，递增了**下段**的 `_seg_displayed`，而 leftover 未覆盖 → 下段 displayed 虚高 → 提前达标。
2. **cont 模式 leftover 偏小**：L825-826 `_left = prev_total - _disp`，若 `_disp`（reset 前读上段已显）的读取时点偏后（已混入下段消费），`_left` 偏小 → displayed 虚高。
3. **`_seg_chunk_produced`/`total` 与 displayed 不同步**：produced/total 来自 render_loop（每段归零，L818-819），displayed 来自 output_streamer（跨段扣 leftover）。段切换瞬间两者快照不一致，客户端读到"下段 produced>=total 但 displayed 因竞态虚高"。

### 排除的假设
- ~~字段名不匹配~~：service.py L471-475 正确映射 `seg_chunk_displayed/total/produced`，客户端 L317-325 读取正确。
- ~~客户端 H3 未生效~~：pending_early 0 次，确认生效。
- ~~tail 帧被误打 seg~~：render_loop.py L1231 逻辑确认 tail 不打 seg。

## 修复方案（分两阶段，先证后修）

### 阶段 1：插桩采证（必须先做，TRAE-debugger 铁律）
**无运行时证据不改业务逻辑。** 在服务端 flush 执行点加诊断日志，精确确认 dropped>0 时 displayed/total/produced/buffer 的真实值。

**变更文件**：`realface/realtime_serve/render_loop.py`
**变更位置**：`_do_frame_flush`（L1513-1533），在 `dropped = self.frame_buffer.flush_for_new_audio()`（L1523）之后、`if dropped:` 日志（L1527）处，扩展诊断字段。

**诊断内容**（仅 dropped>0 时打印，避免日志洪水）：
```
[RenderLoop] Flushed {dropped} unplayed speech frames | seg#{seg_id} cont={cont} displayed={seg_displayed_count} total={_seg_chunk_total} produced={_seg_chunk_produced} buf_size={frame_buffer._size} leftover={_seg_displayed_leftover}
```
- `seg_displayed_count()`、`_seg_chunk_total`、`_seg_chunk_produced`、`_seg_id`、`_seg_displayed_leftover`（output_streamer）、`frame_buffer` 当前 size。
- 这些值能直接判定：是 displayed 虚高（displayed>=total 但 buf 有 seg 帧）还是 total/produced 偏小。

**验证**：重启服务端+客户端跑 5-10 分钟，grep 新诊断日志，确认 dropped>0 时各字段值，锁定候选根因 1/2/3。

### 阶段 2：基于证据的根修（待阶段 1 证据确认后执行）
根据阶段 1 结果选择修复点（**不预先猜测，避免回归**）：

- **若根因 1（段切换竞态）**：在 `_do_frame_flush` 执行 flush 时，同步让 `reset_seg_displayed` 的 `_seg_displayed` 清零与 flush 原子化——即把 reset 延迟到帧头 flush 之后执行（移到 `_do_frame_flush` 内），消除 reset 与 flush 之间的消费窗口。
- **若根因 2（leftover 偏小）**：在 `_activate_segment` L825 读取 `_disp` 时，持 output_streamer 的锁快照，或改用"段激活时 buffer 内剩余 seg 帧数"作为 leftover 真值。
- **若根因 3（快照不同步）**：service.py `get_status` 中对 total/produced/displayed 加同一把锁快照，或客户端 seg_done 判定增加 `buffer_depth <= tail_frames` 兜底条件（等 buffer 消费到只剩 tail 再放行）。

**客户端兜底（低风险，可与服务端诊断并行，不阻塞）**：在 `_wait_flight_complete`（realface_client.py L284-359）的 seg_done 判定（L330-332）通过后，**增加一个 buffer 排空确认**：继续轮询直到 `buffer_depth <= tail_frames`（约 8）或再等一个 tail 周期（0.3s），确保 frame_buffer 里的上段有效语音帧被消费完再推下段。这是客户端侧的"宁可延迟不截断"兜底，不触碰服务端敏感时钟，风险最低。

### 病症③验证（并行，无需改代码）
提取全日志 trends 段的 `gap_to_prev_s`，对 60s+ 的大间距，回溯期间消费的内容（是否在消费念白/答复/唱歌）。若为合理让位则病症③闭合；若为 stall（队列空转）则需排查 H2 计数泄漏是否仍有残留。

## 验证标准（完成定义）
1. 重启跑 ≥15 分钟，客户端 `trunc_risk=True` 次数降为 0（或仅保留 buffer_depth=None 的服务端超时，需单独处理）。
2. 服务端 `Flushed N unplayed speech frames` 次数降为 0（tail 静音 flush 不计 dropped，应消失）。
3. 病症③：trends 段无 60s+ stall 间隔（让位除外）。
4. 病症①④：回归确认无穿插（已有扫描，复测确认）。
5. 现有单测零回归：`test_post_song_ordering_integration.py` 7/7、`test_copy_yield_no_stall.py` 5/5、`test_read_reply_gate.py` 23/23、`test_realface_wait_flight.py` 13/13。

## 需要用户批准的决策点
1. **是否同意先做阶段 1 诊断（重启服务端加日志跑 5-10 分钟）再修服务端**——这会多一轮重启，但能避免盲改服务端敏感时钟导致的回归（服务端音视频同步是反复修过的高危区）。
2. **是否接受客户端兜底（阶段 2 的 buffer 排空确认）作为并行的低风险修复**——会增加 ~0.3s 段间延迟，但能立即降低截断率，不依赖服务端重启。
3. 病症③的大间距若确认为让位（非 stall），是否接受现状（mean 8.8s 已达标），还是要求进一步压缩最大间距。

## 不在本轮范围
- 服务端 5 次 `buffer_depth=None` 超时（/status 异常）——需单独排查网络/服务端卡顿，本轮先聚焦 17 次 seg_done 虚高导致的截断。
- 清理 `[debug-point flight-timing]` 插桩——待四病症全部运行时确认消失后再做。
