# Tasks：病症②截断根修 + 四病症运行时闭环验证

> **状态注记（2026-12-21 补记）**：本清单为 2026-11-30 修复会话的事后清单，T1–T10 已随各批次实质完成；勾选与结论补记于 2026-12-21（核实报告见 AUTO-2，证据：文件行号 / commit / 12-20 实播日志 grep）。

## 阶段 1：插桩采证（先证后修）

- [x] **T1** 在 `realface/realtime_serve/render_loop.py` 的 `_do_frame_flush`（L1513）扩展 `Flushed` 诊断日志：dropped>0 时打印 `seg_id / cont / displayed / total / produced / buf_size / leftover`。仅 dropped>0 打印，避免日志洪水。
  - ✅ 8a93658e（11-30）落地（现 render_loop.py L3518–3541）。实际字段为 seg#/displayed/total/produced/leftover/pre_buf/post_buf（比 spec 更精确，buf_size 拆为前后快照），未打 cont 字段（唯一偏差，不影响诊断效力）。建议保留作长期监控。
- [x] **T2** 重启服务端 + 客户端，跑 5-10 分钟，生成新日志（客户端 `log/log-*.txt` + 服务端 `log/realface_realtime.log`）。
  - ✅ 11-30 起多轮采证（debug 文档 L212–217 记载 11-30 两轮）；最新 12-20 19:12 一轮：客户端 `log/log-2026-12-20.txt`（11702 条 `[realface-wait]`、2092 次句段完成判定、仅 2 次轮询超时）+ 服务端 0 条 Flushed。

## 阶段 2：根因锁定与修复

- [x] **T3** 分析 T2 诊断日志：对每次 `Flushed N unplayed`，核对 `displayed vs total`、`produced vs total`、`buf_size`、`leftover`，锁定 spec 中候选根因 1/2/3。
  - ✅ 结论见 spec.md「病症②根因分析」+ debug-msg-queue-ordering.md L232–287 A/B 类分解。**候选 1（段切换竞态）证实为主根因**（铁证：displayed+dropped=produced 且 leftover=0、pre_buf=dropped）；候选 2/3 残留形态由 seg_id 段归属记账统一闭环。
- [x] **T4** 客户端兜底（低风险，可与 T3 并行）：在 `utils/realface_realtime/realface_client.py` `_wait_flight_complete`（L284）的 seg_done 判定（L330-332）通过后，增加 buffer 排空确认——继续轮询至 `buffer_depth <= 8`（tail_frames）或额外等 0.3s，再放行推下段。
  - ✅ 已实施 → 实测 no-op（稳态深度恒 8 = AUDIO_TAIL_SILENCE_S 阈值，条件恒成立恒放行，兜底从未生效）→ 781aa59f（12-11）按 T10 计划移除，由服务端 seg_id 归属记账根修取代。现 realface_client.py L344–347 注释即证据；教训沉淀于 debug 文档 L289–293。
- [x] **T5** 服务端根修（待 T3 证据）：根据锁定的根因，修 `_activate_segment`/`_do_frame_flush`/`reset_seg_displayed` 的竞态或 leftover 记账（spec 阶段 2 三个分支）。
  - ✅ 两阶段落地：8a93658e（T5 reset 延迟至 flush 后原子执行，render_loop.py L3542–3551；T11 `_flush_buffer` 加 reset_displayed 参数防画面切换误 reset；T12 `flush_keep_seg()` 保留 seg 语音帧）+ 781aa59f（seg_id 归属记账终修：显示计数按段归属，leftover 偏移退役，37min 验证 0 Flushed）。

## 阶段 3：验证闭环

- [x] **T6** 重启跑 ≥15 分钟，验证：客户端 `trunc_risk=True` → 0；服务端 `Flushed N unplayed` → 0。
  - ✅ T12 后 17min 服务端 0 Flushed（debug 文档 L265–276 对比表）；trunc_risk=True 42 次经查全为启发式误报（pending 零间隙衔接必然 gap<prev_dur），插桩已随 781aa59f 取证清理移除；781aa59f 37min 0 Flushed、0 超时；12-20 最新实播复 grep 同样 0 Flushed。
- [x] **T7** 病症③验证：扫描全日志 trends 段 `gap_to_prev_s`，对 60s+ 间距回溯期间消费内容，判定让位 vs stall。
  - ✅ 根因 = `config.json` `trends_copywriting.play_interval=60`（配置，非 bug，调配置即可）；copy_yield 312s 超时证实为计时口径假象（debug 文档 L181–194、L261–263），test_copy_yield_no_stall.py 5 场景锁死。旁证：65c04caa 12/18 实拍确认供给层无长等待，6685c368 进一步根修素材供给停顿。
- [x] **T8** 病症①④回归：全量扫描 `read_comment`→`comment` 编组，确认无同 link 穿插。
  - ✅ spec.md 判定表（①未复现：歌毕窗口消费序有序 + H1 B 层拦截实锤；④未复现：念白B→答复B 编组 6 段连续）+ debug 文档 L230（T12 轮 100 flight、编组 2、穿插 0）；H1/H4/H6/H7 四侧不变量运行时闭合。
- [x] **T9** 单测零回归：`test_post_song_ordering_integration.py`、`test_copy_yield_no_stall.py`、`test_read_reply_gate.py`、`test_realface_wait_flight.py`。
  - ✅ 四文件 45 passed（runtime312 解释器，2026-12-21 复测）。注意：系统 python（3.14）无 pytest，须用 `D:\AI\AUTOlive\runtime312\python.exe -m pytest`。
- [x] **T10** 更新 `debug-msg-queue-ordering.md`：写入运行时验证章节 + 病症②根因结论 + 失败原因总结更新。
  - ✅ 运行时验证与根因闭合章节（L210–308）、病症② A/B 类根因结论、失败教训沉淀（L289–293：T4 no-op、T5 回归、不提前宣称完成）均已写入。
  - 📌 遗留小缺口：781aa59f（12-11 seg_id 终修、pending_early 重开、T4 移除）未回写本文档，L303–307「剩余工作」第 2 条「A 类低频残留观察」实际已闭环——后续触碰该文档时补一轮回写即可。

## 阻塞/依赖
- ~~T2 依赖用户重启系统。~~ 已完成（多轮采证）。
- ~~T5 依赖 T3 的诊断证据（禁止盲改服务端时钟）。~~ 已按 T3 证据落地。
- ~~T4 独立，可先行降低截断率。~~ 已实施并证实 no-op，被服务端根修取代后移除。
