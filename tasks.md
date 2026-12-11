# Tasks：病症②截断根修 + 四病症运行时闭环验证

## 阶段 1：插桩采证（先证后修）

- [ ] **T1** 在 `realface/realtime_serve/render_loop.py` 的 `_do_frame_flush`（L1513）扩展 `Flushed` 诊断日志：dropped>0 时打印 `seg_id / cont / displayed / total / produced / buf_size / leftover`。仅 dropped>0 打印，避免日志洪水。
- [ ] **T2** 重启服务端 + 客户端，跑 5-10 分钟，生成新日志（客户端 `log/log-*.txt` + 服务端 `log/realface_realtime.log`）。

## 阶段 2：根因锁定与修复

- [ ] **T3** 分析 T2 诊断日志：对每次 `Flushed N unplayed`，核对 `displayed vs total`、`produced vs total`、`buf_size`、`leftover`，锁定 spec 中候选根因 1/2/3。
- [ ] **T4** 客户端兜底（低风险，可与 T3 并行）：在 `utils/realface_realtime/realface_client.py` `_wait_flight_complete`（L284）的 seg_done 判定（L330-332）通过后，增加 buffer 排空确认——继续轮询至 `buffer_depth <= 8`（tail_frames）或额外等 0.3s，再放行推下段。
- [ ] **T5** 服务端根修（待 T3 证据）：根据锁定的根因，修 `_activate_segment`/`_do_frame_flush`/`reset_seg_displayed` 的竞态或 leftover 记账（spec 阶段 2 三个分支）。

## 阶段 3：验证闭环

- [ ] **T6** 重启跑 ≥15 分钟，验证：客户端 `trunc_risk=True` → 0；服务端 `Flushed N unplayed` → 0。
- [ ] **T7** 病症③验证：扫描全日志 trends 段 `gap_to_prev_s`，对 60s+ 间距回溯期间消费内容，判定让位 vs stall。
- [ ] **T8** 病症①④回归：全量扫描 `read_comment`→`comment` 编组，确认无同 link 穿插。
- [ ] **T9** 单测零回归：`test_post_song_ordering_integration.py`、`test_copy_yield_no_stall.py`、`test_read_reply_gate.py`、`test_realface_wait_flight.py`。
- [ ] **T10** 更新 `debug-msg-queue-ordering.md`：写入运行时验证章节 + 病症②根因结论 + 失败原因总结更新。

## 阻塞/依赖
- T2 依赖用户重启系统。
- T5 依赖 T3 的诊断证据（禁止盲改服务端时钟）。
- T4 独立，可先行降低截断率。
