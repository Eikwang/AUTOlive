## Deferred Items from /autoplan (2026-12-15) — 三模块深度交叉审查批（main-autoplan-20261215-161358，Eng 收尾自动写入）

1. **WebUI 前端交互层观测消费审计**（P3, M）— 本批 §7 排除项：数字人/编排/音频播放三页的交互层未审（无 UI scope 信号）；观测面消费只核对了数据字段。触发条件：下次触碰三页 UI 或用户报 UI 层问题时随批核对。依赖：无。
2. **TTS 合成上游消费边界核对**（P3, S）— 本批 §7 排除项：synthesis_manager 合成质量/参数链未审（fastrag/S-1 批次已覆盖主链）。触发条件：推送侧排障指向「音频到达播放队列之前」时补审。依赖：无。
3. **RealFace 训练链运行时衔接审计**（P3, S）— 本批 §7 排除项：训练链非运行时路径未审；训练收尾→推理热装载的衔接面（ckpt_models 轮换）未核对。触发条件：训练后首次推理异常时随批核对。依赖：无。
4. **UnityCapture 接口契约文档化**（P3, S）— 本批 §7 排除项：C++ 驱动内部未审，仅核对了 backend 选择逻辑；frame_ring→UnityCapture 的接口契约（分辨率/格式/锁步）无独立文档。触发条件：摄像头输出异常排障或 OBS 侧变更时补建。依赖：无。
5. **edtalk 残余清理核对**（P2, S）— 本批产出物 3 预置候选（P9 实测定案无残树后的收尾）：frontend/config/settings.py 与 Scripts/build_dist.py 两处引用清零；tests/test_realface_rename_completeness.py（守卫）与 Scripts/migrate_edtalk_to_realface.py（迁移工具）标注保留理由；data/edtalk_materials 素材目录归属核对。依赖：审查执行批（本计划批准后随批完成）。

## Deferred Items from /autoplan (2026-12-12) — 长直播数字人卡顿根修批次（main-autoplan-20261212-092432，Eng 阶段挂账）

1. **遥测回放夹具（native Eng F7，P1, M）**——12-11 夜 8601 行真实 FPS 曲线喂 R1-R3 门控/检测决策，提交前断言「本批若在场，11h 时会触发」：验证从「赌下一场直播」变为「提交前可证」，且天然防阈值回归；三次同症状批次未收敛的直接原因即验证回路成本（每轮烧一场 ≥12h 直播）。本批实施期评估最小版（夹具文件+决策回放断言），完整版独立批次。依赖：T1-T3 实施完成。
2. **检测无关 wall-clock 第二触发器（native Eng F2 挂账项，P2, S-M）**——与 detector 状态解耦的粗保险丝（如 underrun 每小时增量超绝对阈值持续 N 分钟→强制恢复）。触发条件：本批实播验收再现 persistent 无恢复。依赖：本批实播验收。
3. **C 层推理链进程内热重建（native Eng F-3 转正载体，P2, M-L）**——呈现承诺（保持最后帧）仅对热重建成立；服务级重启下虚拟摄像头随进程注销、OBS 侧黑屏由 OBS 决定。触发条件：服务级重启机制实播稳定一个版本后评估。依赖：T4 实播稳定。
4. **R7 节拍余量架构评估（P2, L）**——total p50=39.1ms 贴死 40ms 节拍线（零余量设计）：idle 段降低推理频率/分辨率换余量。架构级单独裁决。依赖：R5 物理底因定案后一并评估（若底因=算力墙则优先级升）。
5. **物理底因三处置候选预登记（R5 数据定案后启动，P1 触发, M-L）**——诊断决策树已写死（RUNBOOK）：温度持续 >85°C→散热处置；频率掉档与劣化时段相关→功耗墙/驱动；两者正常→allocator/WDDM 路线（含 PYTORCH_CUDA_ALLOC_CONF 其他碎片化参数调优）。依赖：下次 ≥12h 实播 R5 数据采集。

## Deferred Items from /autoplan (2026-12-09) — 发行第二阶段：图标+窗口化批次（main-autoplan-20261209-095805，CEO/Eng 阶段挂账，Eng 末尾自动写入）

1. **安装器化下一批**（P2, M）——CEO defer #11（快捷方式自动创建）+#12（托盘）合并 native CEO 3.2 排期：快捷方式创建+WebView2 Evergreen 引导+SmartScreen 处置+「启动即最小化控制台」回退预案（native CEO 4.2）——本批落地后每次装机仍是人工流程密集型，支持成本随装机机数线性增长；下一批承接。依赖：本批实机冒烟闭环。
2. **全量 61 既有失败清零专项**（P2, M-L）——native CEO 3.3：61 红基线（2026-12-05 实测）被本批对账引用后不可常态化——分批消化清零，每批验收口径的既有失败集合随清零进度收缩；动工前固化失败用例 ID 清单文件（本批义务）。依赖：无。
3. **关窗确认中文文案**（P3, S）——native Eng F7：pywebview confirm_close 文案硬编码英文（NiceGUI 'closing' 否决事件未桥接，自定义中文确认框不可行）；诉求成立后评估 fork 桥接或上游提案。依赖：本批实装 confirm_close。
4. **任务栏托盘最小化**（P3, L）——CEO defer #12：12 个月理想线组件（无人值守直播的误关保护第二层），随安装器化批次评估。依赖：条目 1。

## Deferred Items from /autoplan (2026-12-08) — 数字人模型管理「无底模」误报与恢复批次（main-autoplan-20261208-165901，Eng 阶段挂账）

1. **wy_runC 旧谱系权重长期处置**（P2, S）——外部 `D:\AI\RealFace\ckpt_models\wy_runC`（035000.pt 614MB + log tfevents）：R2① 仅做评估择优；其长期归属（认领迁入/确认弃用删除）需用户裁决训练谱系后定案。依赖：R2 评估结论。
2. **管理页「重部署」常驻按钮**（P3, M）——CEO 阶段 defer：一次性恢复走 Scripts 脚本+R7 一键回填已覆盖主路径；全量「重部署」（含推理帧重建）待双角色实践验证需求后立项。依赖：本批实播验收。
3. **_dir_size 列表页开销缓存**（P3, S）——Eng Section 4：管理页刷新每角色递归 walk 为既有成本，R6 审计仅 stat 级；角色数增长或刷新卡顿时加 mtime memo。依赖：实播观察。

## Deferred Items from /autoplan (2026-12-05) — 发行收尾批次（main-autoplan-20261205-100410，终门 p1a as-is 批准）

1. **全量测试 61 个既有失败定性**（P2, M）——发行收尾批次全量跑：62 failed/3077 passed（stash 对照=基线 61 failed，**本批零回归**）；已知样本=thanks 系列 3 个+llm.py `_blocking_restart` 断言 1 个；完整名单收集被 pytest-timeout 横幅干扰（某测试有挂死倾向）。行动：复跑收名单（`-rf`+处理 timeout 项）→ 按文件归属各原批次修复。依赖：无（与本批发行收尾无关）。
2. **AUTOlive 自身许可声明裁决**（P2, S）——包内 27 个 GPL/AGPL/LGPL 库（实用面 0 命中，data/license_audit.json）+源码随包分发形态下，AUTOlive 自身的 LICENSE 文件与许可表述（开源/闭源/专有 EULA）需用户裁决——商用发行前定案。见 docs/许可核查清单.md 第四节第 7 项。
3. **测试运行污染 config.json 风险**（P3, S）——第二跑全量出现 pytest-timeout 横幅（挂死倾向），且测试顺序影响失败数（62/61 波动）——疑似共享状态污染（choreo-config-writer 前科同款模式）；定性后修复 conftest 隔离。

## Deferred Items from /autoplan (2026-12-02) — fastrag 生成参数映射缺口根修批次（main-autoplan-20261202-102252，CEO 阶段挂账）

1. **温度/Top-p 全系统零生效键治理**（P2, M）— 口径（CEO 审查 Finding 3 修正）：前端"生成温度/Top-p"为**全系统零生效键**，非"kb 路由死参数"——`LLM_TEMPERATURE/LLM_TOP_P` 唯一消费分支 `if LLM_DO_SAMPLE:`（fastrag_native.py:1001-1003）永不激活（kb 恒贪心，config.py:104 且不在 override 六键），chat 路由恒内置 0.7/0.9，rewrite 路由借用 CHAT_LLM_TEMPERATURE/CHAT_LLM_TOP_P（fastrag_native.py:995-997）。本批根修仅映射长度两键（CHAT_LLM_MAX_NEW_TOKENS/CHAT_MAX_ANSWER_LENGTH）；温度映射被 spec 1 轮否决——会造成动态文案温度 0.7→前端值无验收渗透。**已核实解法路径（CEO 审查 Finding 6 沉淀）**：服务端新增 `REWRITE_LLM_TEMPERATURE=0.7`/`REWRITE_LLM_TOP_P=0.9` 两键替换 995-997 的借用（默认值不变，行为零变化）→ 前端四键全映射一步到位（约 6 行+守卫）。辅助止血：UI 对死参数加禁用标注（半小时级）。依赖：本批实播验收闭环。
2. **fastrag 键集漂移守卫**（P2, S）— （CEO 审查 Finding 1/7）2026-11-20 上游同步加 CHAT_* 五键时前端写入链漏跟即本 bug 引入点；下次上游同步或新增第四路由会重演"服务端加参数套、前端孤岛→实播异常→排障"循环。守卫语义：断言"服务端 config.py 中被 fastrag_native 消费的 LLM 参数键 ⊆ 前端 override 可写键集 ∪ 系统自动设置白名单（DO_SAMPLE 族、REWRITE 族）"——项目已有 TestGraphSemanticDrift（语义漂移守卫）先例，约一个测试函数。同时覆盖上游同步失配风险。依赖：本批实播验收闭环。
3. **前端 fastrag 默认值三处漂移统一 + 输入域校验**（P3, S）— UI 默认 256（frontend/ui/tabs/llm.py:486）、「应用并重启」空值回退 128（llm.py:554）、config.example.json 128 三处不一致；用户清空输入框时写入值与 UI 展示默认不符。**本批映射后波及面扩大（Eng F4）：清空 max_new_tokens 再应用，kb+chat 双路由同落 128（此前 chat 被 256 内置值绝缘）**——归一三处取一（建议全 128 对齐服务端 override 骨架，或全 256 对齐上游）。顺带（Eng F5）：`int(vals[...])` 无域校验（负数/极端值可入），apply 时 `max(16, ...)` 钳位（与流式 fastrag_native.py:1116 口径对齐）。依赖：本批实播验收闭环。

## Deferred Items from /autoplan (2026-12-01) — 多机制共发稳定性批次（main-autoplan-20261201-181300，终门 rec 批准，T1-T5 实施中）

1. **产能路线战略评审**（CEO F2/F10 登记触发条件）（P2, L）— 第五轮实播同类静默症状→触发产能路线评估（云端 TTS/并发池化/全局预算仲裁），不做第六轮同域补丁。依赖：S-1/S-2 实播稳定。
2. **链生命周期状态机单对象化**（ENG H-2，X6 同域）（P3, L）— gate 族注册表达 11 张（本批+abandoned_long/preregistered），`_inline_split_synth` 正长成复合体——链生命周期轮询检查点收敛为单状态对象。依赖：与 X6 状态机化合并评估。
3. **S-7 条件任务**（T-2）（P2, S）— 若实播日志 record_split_account 归因 tts_fail 命中丢分段→单段重试一次或 gap 告警升级。依赖：本批实播日志核对。
4. **症状②错乱取证转下批**（CEO F4）（P2, M）— 本窗口无可取证样本；下一批扩大日志窗口/加取证埋点等待复现，未取证不盲修。

## Deferred Items from /autoplan (2026-12-01) — 唱歌窗口弹幕积压根修批次（main-autoplan-20261201-150905，终门 rec 批准，T1-T5 实施中）

1. **~~song-window-voice-residue（F-4 边界）~~（已随三轮实测反馈根修闭环 2026-12-01）**（P3, S）— 被 `_purge_links_from_voice` 实施闭环（全局消费侧口径配套：恒定替换/message 层顶替被清 links 出锁后同步出队 voice 滞留段，观测桶 replace_voice_purge；锁外调用无嵌套）。

## Deferred Items from /autoplan (2026-11-30) — 队列机制规格对齐批次（main-autoplan-20261130-191409，终门 rec 批准，**T1-T7 已实施 2026-12-01，待实播验收**）

1. **X6 调度内核状态机化全量重写**（P3, XL）— 本批 T2 先落地「文案特殊态状态子机」（可平移独立模块，状态枚举 NORMAL/YIELD/FROZEN 即状态机草案）；X6=把该子机推广到全部消息类型的调度内核。触发条件：本轮收敛后实播仍出新型时序病症，或新增消息类型需特殊态时评估。依赖：本批六病症闭环验收。
2. **X5 A 类 displayed 虚低残留排查**（P3, S）— seg#33 类 displayed 虚高（/status 段切换竞态边缘）在更长窗口复现时，按 spec.md 台账排查方向（`output_streamer._seg_displayed` 递增归属校验）加护。依赖：长时实播复现。
3. **生成侧长度约束/积压降级兜底（终门 uc2b）**（P2, M）— 43/64 段长文案被反复冻结让位后观众可能什么都没听到：在文案/回复生成侧加长度上限或积压超阈值降级为摘要播报，作为队列机制外的产品级兜底。触发条件：本批六病症闭环后实播观察长文案 starvation 感知仍明显时启动。依赖：本批验收。



1. **实施类批次收尾自检：改链必改图核对**（流程挂点，S；CEO native 发现 2）— 每个实施类批次收尾（提交前）自检「本批是否触碰链路语义：拓扑边/节点职责/播放机制/过滤清洁链/编排订阅/采集面」——命中即须同批升级 flowchartTD.md 图头并落注记，不命中显式记录「图面无涉」。What：批次收尾 checklist 增一项。Why：v2.12→v2.13 七天 4+ 批次改链未改图（聚合退役/过滤四连/点歌整批/配置面），追溯成本随漂移量线性增长，本批为第二次同类买单。触发条件：每批次提交前执行；连续两批漏检再升 CI 门禁（测试内嵌图头批次行与最近提交主题比对）。依赖：无。
2. **图头折叠（v2.14 执行）**（S；Eng F1/E7）— v2.13 落盘后图头 7 行（v2.7-v2.13）。v2.14 批次执行折叠：收拢为「变更摘要」单行+git 历史指针，保留守卫断言的最小历史行集（v2.9-v2.13），v2.7/v2.8 两行折出（无断言引用）；**执行折叠的批次须同批更新 tests/test_flowchart_alignment.py 的 test_version_line_present 断言集合**（防 4 断言齐红）。本批（v2.13）不折叠（Eng F1 钉死）。依赖：v2.14 批次触发。

## Deferred Items from /autoplan (2026-11-06) — 三强制拆除批次（main-20261106-113724，终门 rec plan1a）

1. **系统性审计：本地防御 vs 上游管线**（P2, M；CEO native 发现 4）— 「本地防御复制上游保护」已两例实证（2026-11-04 节流注记事实修正+本批三强制拆除：钳0/节流/强制 queue 系基于已证伪前提「无上游去重」的静默防御）。审计编排/播放链内其余不依赖上游状态的本地钳制/节流（注册表式清单：grep 钳制/上限/覆盖类语义逐点判定「上游是否已保护」），确认无第二处同类静默覆盖。触发条件：下次触碰编排/播放链权重或限流语义时顺带执行；或出现第三例同类用户配置被静默覆盖时升 P0。依赖：无。

## Deferred Items from /autoplan (2026-11-05) — 动作编排功能优化批次（main-20261105-170446，CEO/ENG 审查完毕，终门 plan1a 已批准 as-is）

1. **伴奏 seek 对齐**（P2, M）— 高权重打断插播后伴奏与人声精确对齐（d8 首版用「停顿补唱」近似：人声重推剩余段、伴奏不调整）。升级路径=伴奏轨 seek/暂停恢复对齐（uc4 终门选项 (c)，工程量 M；若终门选 (a) 同停则本项失去对象仅余 builtin 整曲 pause 既有语义）。依赖：uc4 终门裁决。
2. **静音段数据文件可视化预览（X2）**（P3, M）— webui 翻唱页显示间奏分布图（.silences.json 可视化）。不阻塞机制上线；单规则先跑通后有实播数据再评估。依赖：d15/d20 落地。
3. **动态文案多规则轮播（X3）**（P3, M）— 多条 dynamic_text 规则轮换长驻（resident 序列轮换）。单规则先跑通，多规则轮换是自然后续。依赖：③999 机制实播稳定。

## Deferred Items from /autoplan (2026-11-04) — 动作编排缺陷修复批次（main-20261104-211016，CEO/ENG 终门 rec 批准，T1-T6 已实施待验收）

1. **启动默认轮播与就绪时序的观感交互**（P3, S；Native CEO F4）— 启动系统后编排器立即接管默认轮播（从片段池开播），用户观感"立刻切换第一个入场"；已确认属正常语义（RestoreDefault 下发，choreographer.py:107-113 用户裁决注释），tooltip 已澄清。**可选后续**：RealFace 就绪延迟起播或渐入过渡——是否需要等实播反馈。依赖：无。
2. **素材 meta sidecar 的 pytest 污染存量善后**（P3, S；T1 实证）— data/realface_materials_meta.json 曾被测试写入 291 条 `_migrated:<tmp路径>` 垃圾键；迁移标记已移 char_dir 本地 marker + 迁移重跑时自动剔除，**若历史文件未触发重跑，可手动删除该文件由下次迁移重建**。依赖：无。

## Deferred Items from /autoplan (2026-11-03) — 一键翻唱整合运行机制治理批次（main-20261103-102228，CEO/ENG/DX 三阶段审查完毕待终门）

1. **P2 机制本体缺陷两项**（P2, M；D-5/spec Q3）— ServiceRegistry.register 同名覆盖不 stop 旧实例子进程 + ManagedProcess 健康检查探 URL 不认进程（utils/service_orchestrator.py:380-382/:296-309）——影响所有 ManagedProcess 用户（gpt_sovits/rvc-vc 共用）。**触发条件：任一托管服务再现孤儿/双拉即升 P0**。依赖：无。
2. **「GPU 服务按需治理」命名批次**（P2, L；native F1）— GPT-SoVITS/rvc-vc/RealFace/AICoverGen 统一按需策略引擎（用才拉/完即退/闲置自退）——12 个月理想态「GPU 服务全部按需」的承接批次，防 Dream State 无归属。依赖：uc1 终门裁决结果；C6 量化数据（rvc-vc 常驻成本基线）为输入。**【2026-11-07 显存残留排查并入】**用户曾报"翻唱后残留 1.5G 显存"：实测排除翻唱（cover.log GPU 前/后快照零 python 进程）+ 用户全流程复查零残留——疑似当时 GSV 等常驻消费者在跑（设计内）或瞬时波动，**未定案**；用户裁决留待办，再现时按既有工具定位：`Scripts/gpu_memory_report.py`（PDH 双路，PID+进程名+MB）+ 停止后自动快照（stop_programs ⑤层）+ 翻唱前/后快照（[cover][GPU前/后]）——冷基线 485~651 MB 全为系统桌面进程，模块排除矩阵见脚本 docstring。
3. **跨进程双拉**（P3, S；ENG-4）— ServiceRegistry 进程内单例，主系统与 webui 注册表互不可见——webui starting 就绪窗内点「启动系统」仍会双拉（后绑定方端口冲突升级）。归入 GPU 治理批次。依赖：条目 2。
4. **webui 事件循环阻塞源确诊可修项**（P2, ?；D-6）— 实施期 /investigate 确诊产出：S 级可修项已按 F2 规则入批顺手修；M 级以上落此（含 alive 复查 to_thread 记名，ENG-12——script mode 重入 __init__ 事件循环线程内同步 urlopen 至多阻塞 2s）。依赖：实施期确诊记录。
5. **erro5.log 类实测日志卫生门禁**（P3, S；native F9）— tests/test_repo_hygiene 风格拦截实测日志快照入库。依赖：无。

## Deferred Items from /autoplan (2026-11-02 r4) — 一键翻唱补刀伴奏对齐+崩溃可诊断(main-20261102-104518/r4,终门 rec 全推荐批准)

1. **pedalboard 原生崩溃根因台账**(P2, M)——四连崩(rc=139×3+0xC0000005,均在 torch 进程上下文)无根因记录;三选项=钉 pedalboard 版本/剔除混响效果(纯直出)/替换音频效果库;**R-2 faulthandler 的首个崩溃栈为决策输入**(0xC0000005 时 Python 栈落 logs/cover_aicovergen_last.log)。零上游 AICoverGen 改动纪律 vs 崩溃常态化的权衡随条目落账(CEO F1/C3)。
2. **SoX 安装**(P3, S)——AICoverGen 阶段 5.5 变调(sox.Transformer,pitch_shift)需要 sox.exe;当前链路恒不传 -pall **无影响**;未来若接 -pall 全曲变调才需要。安装=SoX 装入 `D:\AI\RVC20240604Nvidia
untime\sox\`(main.py:12-14 的 sys.prefix/sox PATH 约定目录,Eng H-1);探测也按此目录(非父进程 PATH)。

## Deferred Items from /autoplan (2026-12-02) — 队列观测面板批次（根修后经用户实测裁决：功能无实际作用，已于 1af83fd0 后整批移除——面板/端点/数据源快照/守卫/导航注册全退役）

1. **UI 面板类批次渲染 smoke 守卫流程纪律**（P2, S）— 第三起"UI 建好、守卫绿、入库，但从未真正渲染过一次正确画面"案例（音频播放页 2026-11-06、数字人下级页 2026-11-11、队列观测面板 2026-11-30 引入→12-02 修复→**同日用户实测裁决无实际作用整批移除**——连根修后的正确实现也未通过用户价值验收：面板形态本身（人工盯只读列表）对用户排障无实际帮助）。流程纪律升级：凡 UI 面板/页面类批次，验收门必含一条渲染级 smoke 守卫 + **用户价值预检（这个面板解决用户哪个实际动作？上线前与用户对齐预期形态）**。依赖：无。
2. **队列积压"可警化"**（P2, S）— 只读面板经用户裁决无实际作用（人工盯列表不解决排障）；积压依旧靠事故发现（S-3 阈值批次动机同源）。实施方向不变：队列积压阈值（复用 S-3 的 30/15s 口径）接入既有 alarm_notifier 六模块告警——"数据找人"而非"人找数据"，本条为队列观测问题的最终正解形态。依赖：无。
3. **控制面 8082 端点契约清单**（P3, S）— /realface_status 等跨进程端点渐增，无注册表即无统一回归面/字段契约/鉴权全景（/queue_observation 随面板移除已退役，不再列入）。实施：一张端点契约清单（端点/字段/鉴权/消费方四列）。依赖：无，下次触碰 web_server.py 时顺带建单。

## Deferred Items from /autoplan (2026-11-02) — 一键翻唱三缺陷修复批次(main-20261102-104518,终门 rec 全推荐批准)

1. **翻唱队列完整轮询面板**(P3, M)——前提更正(Eng F7):页内已有 _poll_task 5s 最小轮询状态卡,T3 的 wait_reason/wait_code 并入即覆盖 80% 感知缺口;完整面板(队列明细/历史/重试操作)**重启条件=G3 实测反馈 wait_reason 并入后仍不足时**。依赖:T3 实播验收。
2. **frontend/ui 全量 `except.*pass` 审计批次**(P2, M)——本批三缺陷的共同放大器=UI 副作用包在 except:pass 静默坏死(G2 AttributeError 被吞/G1 TypeError 被吞/audio_play 永不落盘);本批触及位点已 warning 化,**全量清扫另批**(CEO F1 落账)。
3. **apps/aicovergen 上游漂移登记**(P3, S)——vendored 副本冻结在 rvc-deep-integration E2E 基线,上游模型/修复不自动流入;有 danmaku 上游同步先例,暂无需行动,登记意识(Eng 声部竞争风险节)。

## Deferred Items from /autoplan (2026-11-01) — 动作编排优化完善批次（main-20261101-213220，终门 rec 全推荐批准）

1. **编排效果统计 DB 留存+回看面板**（M-L）— 规则级编排触发/完成/降级计数入 DB 一张表+历史回看面；现状 get_state+P2 状态条仅运行态观测，编排启动日志滚动丢失，无法回答"哪条规则带动互动"。**重启触发条件：T2b 浸泡实测完成且"礼物触发互动率"指标被证明有意义，即启动最小版规则级计数入 DB 一张表（S 级起步）**——防 defer 变永久搁置（CEO F3）。依赖：T2b 实测结果。
2. **场景预设模板库**（P3, M）— 女团/带货/点歌三套编排规则模板 JSON（含复合转场配置示例），一键导入编排卡片——T5 复合转场指引暴露的配置复杂度的模板化解法（CEO F4：模板化比单条连接 gap 更接近 10x）。依赖：T3/T4/T5 落地后按真实配置样例提炼。

## Deferred Items from /autoplan (2026-10-31) — 全面系统架构审查第二轮盘点（main-20261031-201249，终门 rec 全推荐批准）

> 审查报告：docs/架构审查报告-2026-10-31.md（v2 第二轮盘点，前版独立 commit 5150e2f9 保底）。以下为近期档建议登记（d2a 裁决：不落 TODOS 的建议清单是死信）。

1. **~~T1 观测面补齐包~~（已实施 2026-10-31，本轮提交）**（P1, M-L）— 实播指标采集（队列延迟/水位、TTS 吞吐、丢帧、GPU 利用率）+两级队列丢弃计数器（分桶：满载/未识别/999 舍弃/限入/去重，参照监听侧 _BoundedDropQueue.dropped_count 模式）+三报警盲区并入 alarm_notifier（伴奏线程 F6b/闲时发送失败/编排静默窗口 >60s 打点 F6a）。跨阶段共识第一优先——H-3 合成并行化与 D-1 常驻状态条的数据源前提。依赖：无。【落地：utils/obs_stats.py 单点+queue_manager 八丢弃点+消费延迟/TTS 耗时埋点+audio_playback/danmaku_send 两报警模块+get_audio_info 叠加 obs 摘要；守卫 tests/test_obs_t1.py 15 项；全量 1891 passed/0 failed/80 skipped；语义矩阵两行登记；**D-1 状态条 UI 消费与实播采集数值观察留后续批次**】
2. **~~T2 /set_config 加固交付包~~（已实施 2026-10-31，本轮提交）**（P1, M）— 原子写（utils/config.atomic_write_json：临时文件+fsync+os.replace）+路径白名单锚定 config.json（normcase+normpath 归一，越权拒绝）+鉴权门（login.enable=true 时 cookie/X-Auth-Token 校验 401，/set_config+/sys_cmd 双端点；false 放行——绑定默认 127.0.0.1+C6 启动告警承担）+gpu_policy fail-closed（S-2：重试一次→-1→拒绝+alarm，退役 999.0 兜底放行；2026-09-23 #6 的绑定默认收敛已由 C6 批先行完成）。依赖：无。【守卫 tests/test_t2_hardening.py 17 项；语义矩阵窄端点节更新；**实播验收：开启 login 后第三方 set_config 集成须携带会话 cookie 或 X-Auth-Token（外部调用方破坏性变更点）**】
3. **~~T2b 翻译 LRU 缓存+LLM 并发信号量~~（已实施 2026-10-31，本轮提交）**（P2, S-M）— H-1（键=原文+目标语言判定码，容量 512 LRU，失败不缓存，reload 清空——my_translate.trans 四通道共用）+H-2（BoundedSemaphore(3) 槽位准入：熔断后 acquire 开路不占槽/超时 30s 走 local_qa 托底/调用段 finally 释放——常量起步，实播反馈排队常态后可配置化）。依赖：无。【守卫 tests/test_t2b_translate_llm.py 12 项；语义矩阵两行登记；**实播观察：翻译缓存命中率与 LLM 槽位等待日志（"LLM 并发饱和"），排队常态化再谈配置化**】
4. **~~T4 前提表→运行时冒烟断言扩展~~（已实施 2026-11-01，本轮提交）**（P2, M）— 【到期义务闭环：TODOS 2026-10-20 #3】两层落地：①运行期冒烟 utils/startup_smoke.py（启动线程延迟 3s warn 一次不阻断——词表可达 A4 例证/曲源目录/词库桥/串口引用完整/优先级覆盖五检查，main.py 启动编排挂载）；②静态断言 tests/test_premise_smoke.py（生产 type 键面⊆priority_mapping+route 调用面⊆ROUTE_TABLE+报警开关面单源三组，26 条前提表 F1-F26 的"当前仍会静默失效"持续有效子集——大部分断链前提已被 T5-T9/助播/T10 批次闭环，本断言固化方法论防复发）。依赖：无。【守卫 11 项+图对齐回归 22 绿；**实播观察：本机存量 config.json 若缺 local_qa_text 等新键，启动日志将出现"priority_mapping 缺键"提示——按提示补配即可**】
5. **S-5 flaky 测试隔离**（P2, S）— test_voice_profiles.py::test_atomic_write_preserves_other_sections 全量态失败单跑通过（2026-10-31 实测 1f/1875p/80s，commit 6b27c622 脏树态），套件内前序污染，定位 fixture 状态残留。依赖：无。
6. **H-5 产线注册单点化**（P3, S）— timer_handler._dispatch 的 handler_names 映射并入 assistant_router.ROUTE_TABLE 数据驱动表，新增产线从改 3 处收敛为 1 处。依赖：下次触碰 assistant_router/timer_handler 时顺带。



1. **~~Sort 侧显式消费回执 API~~（已完成 2026-10-28 G2）**— v2.6 回传子图（Frame→lineout→|回传|Sort）代码侧现状=编排队列出队重放（choreographer.py pending_queue）+音频队列消费即出清（playback_manager pop/999 释放）；场景2（点歌排队等动态文案播完）行为已闭环。Sort 侧若需显式回执（排序模块维护已消费集/去重窗），需在 playback_manager 完成点加回执接口+Sort 侧消费。
2. **~~编排 queue 单槽→多槽队列~~（已完成 2026-10-28 G3：pending_queue 改多槽 FIFO，PENDING_QUEUE_MAX=5 满额挤最旧，get_state 透出 pending_depth）**— 排队模式现为单槽（后到覆盖先到，最新触发优先）；多规则密集触发且都需保留时升级为 FIFO 多槽。依赖：实播反馈。
3. **avatar 联动 adaptive 值域 UI 归一**（P3, S）— webui 数字人页面部修复/眼神修正当前只有开/关两档，编排侧 _apply_avatar_aux_flags 已透传 on|adaptive|off 三值；webui 补 adaptive 档后联动即全量生效。依赖：数字人页触碰。
4. **~~builtin 内部积压不入队列观测面~~（已完成 2026-10-28）**— get_audio_info 的 wait_play_audio_num 已叠加 audio_player.internal_queue_len()（builtin 内部 audio_json_list 深度，getattr+hasattr 守卫，pygame/未构造不叠加；仅统计语义，门控 is_queue_less_or_greater_than 不受影响）。

## Deferred Items from /autoplan (2026-10-27) — 流程图终版（v2.5）架构对齐批次（用户定稿手改图，代码审查收口）

1. **图注记 .py 锚点体系失效**（P3, S）— 用户 v2.5 终版移除全部图内 .py:行号 锚点注记，TestGraphAnchors 转空集空转（代码符号追责能力失效）；仅图头版本行+纪律行随批次重落盘，编排拓扑改由 TestChoreoTopology 结构断言承担。若需恢复锚点追责，须用户确认后随下一次链路批次在终图重新登记。依赖：用户图注意愿。
2. **闲时真实弹幕发送回执观测**（P3, S）— send_danmu_idle 回执仅 _on_send_done 记日志（danmaku_consumer.py），与 push_full 失败的 alarm_notifier webhook 告警不对等（同 native Eng F6b 同型问题）：直播中闲时发送静默失败无告警。实施：复用 alarm_notifier 既有开关加闲时发送项。依赖：无。
3. **助播本地音频/伴奏节点未入 v2.5 终图**（P3, S）— v2.4 曾有 Backing（R6 双轨伴奏）与助播本地音频节点，用户终版以极简原则裁撤；代码功能保留不受影响。若后续读者需理解伴奏链，以 flowchart-detail.md 历史归档为准。依赖：用户增补意愿。

## Deferred Items from /autoplan (2026-10-26/27) — 助播并行消费线完整化批次（main-20261026-214845，终门 rec 全推荐批准）

1. **助播/数字人播放避让机制**（P3, M）— native CEO 2.1/D9：助播外放与数字人播报同刻重叠=接受的设计属性，本批不实现；若实播重叠投诉成立（D9 验收项）再评估间隙探测/延迟插入。依赖：D9 实播验收结果。
2. **主 local_qa 页 json 格式退役**（P3, S）— CEO defer：本批仅收敛助播侧（助播页 json 选项退役+存量 format=json→text）；主侧同型问题随下次触碰该页处置。依赖：主 local_qa 页触碰。
3. **语音对话（voice）归"聊天"选项路由**（P3, S）— 终门 uc2a 确认本批不归（"聊天"=chatbox 文字消息）；若用户后续确认纳入，路由表加 (talk产线, voice源) 一行即可。依赖：用户提出。
4. **RapidFuzz 备选**（P3, S）— native CEO 4.1：音频侧手搓包含匹配若实现超出预期，RapidFuzz partial_ratio 为已论证备选（否决理由=规模论证非供应链）。依赖：E-T2 实施反馈。
5. **助播独立合成队列**（P3, L）— 触发条件=实播 D9 门槛成立（≥20 条/分钟时助播合成排队 >10s）；届时评估独立通道。归属=下一音频相关批次。依赖：D9 实测。
6. ~~**"两周后回看路由计数"复查动作**（P3, S）~~（2026-10-31 助播审查批次失效关闭：数据源 D11 路由观测面板已按用户裁决退役——纯内存态调试面板且原路决策从不记录，观测核心残缺；产品级成功度量改由聊天记录中助播名发言与运行日志人工评估）

# TODOS.md

## Deferred Items from /autoplan (2026-10-26) — 主干流程图（v2 调整版）对齐批次（main-20261026-153911，终门 rec 批准实施）

1. **详图 flowchart-detail.md:105 字幕"出队时推送"过时注记**（P3, S）— spec R1 I-1 登记：91fb82cd 已把字幕推送点迁至三个开播精确位（playback_manager.py:160-165 注释块为权威），详图 Subtitle 节点仍注"captions_manager.py:164 出队时推送"。本批单文件纪律（只修 flowchartTD.md）不修详图。依赖：详图触碰时处置（注意详图头部自我声明"只读历史归档、不回写"——届时在失真声明处补记或修注记，二选一裁决）。
2. **编排静默窗口等待观测**（P3, S）— native Eng F6a：playback_manager.py:229-237 busy-wait 发生在单音频消费循环内，纯画面窗口异常滞留时最长 300s 背压（答谢/点歌等后续音频级联延迟）；已有 300s 上限（_CHOREO_MUTE_MAX_WAIT）+降级照推+warning 兜底，缺量化观测。实施：等待 >60s 打点日志/并入 alarm_notifier 模块开关。依赖：无。
3. **伴奏线程失败观测**（P3, S）— native Eng F6b：R6 双轨伴奏本地线程（playback_manager.py:204-209）失败仅 logger.warning，与 push_full 失败已有 alarm_notifier webhook 报警不对等，直播中伴奏无声无告警。实施：复用 alarm_notifier 既有开关加伴奏项。依赖：无。

## Deferred Items from /autoplan (2026-10-23) — UI-16 批次（WebUI 功能调整与修复 16 项，终门 rec 批准实施）

1. **~~F-1a 硬编码色值扫描 lint 守卫~~**（P2, S）— 【2026-10-24 已完成（提交 34fcf86c，已推）：tests/features/test_frontend_style_guards.py ——ast 精确提取样式串（跨行/tooltip 误报消除）+裸色值清零断言+Tailwind 调色类禁用；实测抓到 login.py:56 跨行裸色值并修复（var(--text-title)）。】原记录：本批 3 处暗色适配同病根（serial.py:83 bg-blue-100 硬编码 Tailwind 调色类）。
2. **~~F-1b 配置参数唯一渲染断言守卫~~**（P2, S）— 【2026-10-24 已完成（提交 34fcf86c，已推）：同文件 TestF1bUniqueBindings——ast 提取 _auto_save 字面量 keys 跨 tab 重复检测+SHARED_BINDING_WHITELIST（realface_realtime 三键有意共享）+白名单腐化自检+历史三修复点防回退。摸底修正两误判（var 回退合法/button 默认值非键）。】原记录：本批三个同类 bug（字幕打印双开关/答谢双最低价/动态模板重复条目）=同一参数多处渲染。
3. **~~任务 12 丢数据风险根修欠账~~（已完成 2026-10-24，实施"组绑定+丢段可见面"根修）**— 缺陷机制实锤：play_audio.text_split_enable 切分的长回复 N 段逐条入队，与其它源竞争下队满丢弃（message_queue:213/音频规则 2 取代组首/规则 4 舍弃/未识别丢弃）——UI-16 R7 免责段按用户明令删除后该失效模式失去用户可见面。落地（Design 3.3 原文不可得，按 TODOS 根修方向的可见面分支实施）：①synthesis_manager 切分循环注入 split_group 组绑定（id=type+time_ns/seq/total）+入队前容量预检 warning（段数>余量即告警，fix 指引调大上限或关闭切分）②put_to_queue 组绑定透传音频条目 ③queue_manager 四丢弃/取代点统一 `_split_group_note` 组上下文附注+丢段 log info→warning（第几段/共几段，长回复缺句可定位）。"实际合成时长切分"候选（段长上限强制切分）暂不实施——split_sentences 短句合并已控段长下限，上限场景（无标点超长句）由 TTS 侧 text_split_method 兜底；若实播仍见单段过长再评估。守卫 2 项入 test_ui16_batch.py（TestTask12SplitGroupTrace）。

## Deferred Items from /autoplan (2026-10-23) — 点歌模式重构批次（R0-R13 义务块，用户预授权直接实施）

1. **CP-2 完整最近播放去重**（P3, S）— CEO defer：同歌最小冷却已随 2026-10-31 点歌审查批次退役（choose_song.song_cooldown_s 三键全链移除，防刷屏由限入/去重/优先级队列承担）；完整去重=跨会话记忆最近 N 首不重复，防长直播周期性重复。依赖：点歌功能实播稳定后。
2. **CP-6 歌曲列表 JSON 导入导出**【2026-10-23 已实施：choose_song.py 导出（download gift_song_map.json）+导入（粘贴对话框+归一判重校验+表格重建）】（P3, S）— CEO defer：gift_song_map 表格编辑已可用；批量导入导出（粘贴 JSON）在歌曲数 >20 时才有价值。依赖：无。
3. **供给源抽象（text-to-song 替代曲线）**（P3, M）— native CEO 战略备注：歌曲供给接口已是"歌名→音频文件"，架构可替换；竞品用生成式秒级出歌时本方案分钟级翻唱显旧。登记防下次做新内容类型时重写触发面；同时"礼物→内容"通用触发引擎（歌曲为第一内容源）同属此抽象。依赖：无。

## Deferred Items from /autoplan (2026-10-22) — 日志功能全链移除批次（main-20261022-180708，终门 rec 批准实施）

1. **DB 驱动弹幕历史查看面意向**（P3, M-L）— CEO F2b/DX d3a：日志功能全链退役后，内容史（弹幕/回复原文）唯一留存通道=database 入库（实测默认值 comment_enable/entrance_enable/gift_enable 全 true，两配置源一致——内容史默认已在 DB 留存）；但 DB 无用户查看面，"弹幕历史在哪看"目前只能 SQL 回答。被拆除的「日志」导航位是黄金位，未来可改造为 DB 驱动的历史页（弹幕/回复/礼物流水+过滤）。登记为特性意向，触发条件=用户提出内容史查看需求时优先于此设计。依赖：无（database 入库已在运行）。
2. **local_qa.py:43 标签「弹幕日志类型」命名债**【2026-10-23 已修复：标签改「存储格式」】（P3, S）— Eng F3（日志移除批 T9 预登记例外）：该标签绑定 `local_qa.text.type`（本地问答存储格式选择），与已退役的 comment_log_type（弹幕日志）无关，系历史命名撞名；docs/系统审查任务.md:553 已记载"应为'存储格式'"。下次触碰 local_qa 页时改标签为「存储格式」。依赖：local_qa 页触碰。
3. **validate_enable_paths 文档串失准**【2026-10-23 已修正：docstring 诚实化为"仅测试面调用"，附启动接线指引】（P3, S）— Eng F7：enable_paths.py:35-38 文档串称"启动即响"，实测该函数仅测试面调用（无运行时启动调用点）。修正文档串或补启动接线，二选一。依赖：无。
4. **features.json show_card 死块**【2026-10-23 已清理：show_card 全块（common_config/llm/tts/visual_body）删除——零消费者独立清理，收官批依赖解除】（P3, S）— R2 C2（日志移除批 NOT in scope 登记）：`config/features/features.json:1128` `webui.show_card.log=true` 为零消费者死键（show_card 全块 frontend/utils 零代码引用），随「混合配置文件收官」批次整体清理。依赖：混合配置文件收官批。

## Deferred Items from /autoplan (2026-10-22) — 字幕打印功能审查批次（main-20261022-162614，终门 rec 批准实施）

1. **copywriting 变速死配置清理**【2026-10-23 核实已闭环：A3 批次已完成 UI 移除+features.json audio_random_speed.copywriting 死键清除（核实 audio_random_speed 节已空），台账过时】（P3, S）— CEO defer：`audio_random_speed.copywriting` 节仅前端 UI 有配置（audio_play.py:148-150），代码无读取点（全仓仅 playback_manager 读 normal 节，A2 批次后连 normal 也退役）——UI 开关误导用户。建议：设置页移除该节配置或后端补语义。依赖：音频播放页下次触碰。
2. **~~TODOS #9 失准台账修正~~**（P3, S）— 【2026-10-24 台账清洗闭环：本条即修正记录本身，措辞已按 spec N2 修正（tests/features 45 文件在库，git ls-files 核对）——修正动作完成，条目退役。】spec 第 2 轮 N2：#9 原文「.gitignore:286 使 42+ 测试文件不入库」已过时——实测 .gitignore:290 根锚定 `/test_*.py` 不匹配 tests/（:291 `!tests/` 反选），tests/features 86 文件在库。修正本条目措辞，防误导。依赖：无。
3. **字幕差异化方向登记**（P3, M）— native 1.2+4.3+5.1 合并：字幕的 10x 价值=与弹幕/数字人/计费链路联动（弹幕问答上字幕、礼物计价信息上屏、数字人状态联动样式），而非继续追求孤立时序精度；平台自带 AI 字幕（抖音/B站直播伴侣）成熟后自建字幕差异化只剩联动能力。下次字幕相关规划先读此条。依赖：无。
4. **builtin「无 speed 语义」假设失效条件 + :413 退役顺带项**【2026-10-23 已退役：builtin_play_center rate=speed×framerate 折算移除（恒 framerate）——A2 语义固化，防未来误透传致 keep_time 漂移；假设仍成立（playback_manager 条目重建硬编码 1 已核实）】（P3, S）— native 2.3+Eng A1：CaptionsManager keep_time 取文件时长依赖「builtin 条目 speed 恒 1」——失效条件=playback_manager 条目重建处（:152/:165 一带）speed 硬编码 1 被改为透传 synth_speed（届时 builtin_play_center.py:413 残留的采样率折算会生效，真实播放时长偏离文件时长 speed 倍）。下次触碰播放链路时：①确认该假设仍成立 ②顺带退役 :413 折算残留。依赖：播放链路触碰。
5. **RealFace「公共段后移=同步改善」推断收口**（P3, S）— native 2.4：对 pygame/外部模式公共段后移贴近开播成立；RealFace 走数字人生成链路（音频→驱动→虚拟摄像头），改善幅度未证。随 R10-② 实测一并收口（见第 9 条）。依赖：第 9 条。
6. **「实际播放者统一推送」替代方案评估**（P3, M）— native 4.1：本批 F3 已为 builtin 采用播放器回调推送（正确架构方向）；更内聚方案=谁实际开播谁推送+公共段仅兜底无回调能力的播放器（该方案下 F2 门控的 RealFace 短路补丁不需要存在）。升级触发条件：下次触碰播放链路时重估（含 RealFace 原生回调可用性）。依赖：播放链路触碰。
7. **外部模式移除触发条件**（P3, S）— native 4.2：audio_player/audio_player_v2 外部模式保留（沿 2026-09-25 §7 兼容承诺），但与「不得回退外接 API」红线并存的混淆成本随时间累积。触发条件：下次触碰 captions_manager 时顺带评估移除（配合 sunset 判据，见 2026-09-25 节 #1）。依赖：captions_manager 触碰。
8. **999 让位窗口绕过 E-4 暂停同步**【2026-10-23 核实已闭环：_wait_loop 让位分支已同置 pause_event+续播 clear（E-4 注记完整），台账描述过时】（P3, S）— Eng E1：builtin_play_center 让位分支（:258-266 一带）只 stop_stream 不置 pause_event——`get_status().paused=False`，CaptionsManager 的字幕挂起判定（E-4）在让位窗口失效，字幕继续走 keep_time 而音频已停，续播回退 1 秒后偏移=挂起时长。A7×E-4 批次交界缝隙。修复方向：让位分支同置 pause_event，或 get_status 增加 suspended 态并把字幕挂起判定纳入。依赖：A7 机制下次触碰。
9. **R10-② RealFace 字幕偏移实测【阻塞待测】**（P1, S）— 义务 R10-②（本批次完成定义项，M1 离线替代路径）：**阻塞原因**=实测需 RealFace 实时推理服务在线（启动 RealFace serve+虚拟摄像头链路），实施窗口内未满足。**复测条件**=RealFace 模式开播任意一次直播/手动拉起推理服务后，运行 `python Scripts/smoke_builtin_captions.py --captions`（check_realface_offset 段）人工比对字幕 message 到达与 RealFace 开口偏移，判据 <0.5s（冒烟脚本已锚定；自动化断言为既有 TODO 桩）。实测完成后据实更新 2026-09-25 节 #2「RealFace 回调驱动字幕」条件触发状态，并收口第 5 条推断。依赖：RealFace 实时推理服务可用。

## Deferred Items from /autoplan (2026-10-22) — 系统流程审查批次（新版 flowchartTD 对齐，main-20261022-161815，终门 rec 全推荐批准）

1. **~~UC-2 写库/过滤顺序实施（终门 uc2a 批准，唯一裁决实施的 UC）**（P2, M）— 【2026-10-23 已实施：TODOS 处理批次——comment_handler+chat_handler 双链过滤链上移至写库前（违禁弹幕不入库，写库内容=过滤后弹幕），tests/test_uc2_write_order.py 7 断言双链覆盖；chat_handler 为实施中发现的第二写库点（D-20 矩阵捕获）；前置 comment_handler 在飞改动已随 354a3cff 落地；落地即闭环 2026-10-20 节 #2 写库/过滤顺序语义决策】按新版流程图裁决：违禁词过滤链（prohibitions_handle/comment_check_and_replace/lang_filter_pass/纯符号过滤）移到 danmu 写库 INSERT 之前（utils/handlers/comment_handler.py，黑名单拦截已在写库前），违禁弹幕不入库。**模板三要素**：①双链两侧测试（弹幕链 comment_handler+测试链 processing_manager 若涉写库）②D-20 参数生效语义矩阵核对 database.comment_enable 全部读取点 ③pytest 全量绿回归（基线 776 passed）。**前置**：comment_handler.py 在飞改动（音频播放批次）落地。落地后闭环本文件 2026-10-20 节 #2（写库/过滤顺序语义决策）。注意数据分析历史口径：旧数据含违禁原文、新数据不含；DB 层敏感（2026-10-22 弹幕计价批次刚 7 表元重定基）。依赖：comment_handler 在飞改动落地。 【已实施：UC-2 批次（31708ac1）comment_handler+chat_handler 双链过滤上移写库前——2026-10-24 台账清洗闭环】
2. **UC-1/3/4/5 图侧修正已并入本批 T2 主干图修正任务**（无独立待办）— 终门 uc1a/uc3a/uc4a/uc5a 全部为图修正（图改回独立语义/入队前翻译/订阅边/互斥两路+字幕从属），随 T2 实施闭环；主干图头部加版本行+四态图例+"改图必开批次"约定。依赖：无（本批实施）。

## Deferred Items from /autoplan (2026-10-22) — 基础功能版块审查与修复批次

1. **WebUI LLM 通道"测试连接"按钮**【2026-10-23 已落地：llm 页 fastrag 卡「测试问答」按钮——POST /query 真实契约试连（四态反馈），health 探测旁】（P3, S）— 配置 fastrag 后故障首见于真实弹幕且只能翻日志（DX native medium）；一次性手动试连（POST /query 或 local_qa_match 试匹配）与 R2-2 方案 a（不轮询）裁决不冲突。依赖：无。
2. **~~熔断首连败停顿窗口降档~~（已完成 2026-10-24）**— 落地"首超时计双次"候选：LLMBreaker.record_failure 首败双权重（锁内原子，恰一线程从 0 出发）——2 次失败即开路，最长停顿从 3×超时降至 2×超时；偶发抖动误开路由 half-open 120s 探测兜底。测试+2（首败双权重/成功复位后再挂起），并发计数断言同步（THRESHOLD×2+1）。"对已判失败通道降档超时"候选弃置（需跨层透传 timeout 至模型类，S 变 M，收益边际）。
3. **TTHW 正式度量**（P3, M）— 配置改动→生效验证的自动化度量；与 2026-10-11 O2 DX 埋点项（TODOS DanmakuListener v0.7.0 节）合并推进。依赖：O2。
4. **~~gpt_sovits 引擎懒启动评估~~（已完成 2026-10-24，评估结论=维持无条件启动，不实施）**— 三条理由：①显存诉求已有更彻底的正解=backend=api 外置模式（AUTOlive 进程零占用+显存天然隔离，懒启动只是"不用时不占"，api 模式全程不占）②首调延迟不可接受——模型加载 10~60s 级，懒启动下直播首条弹幕 TTS 卡死等待或静默失败，与 G8 拒绝条件启动同一逻辑（合成测试页/翻唱/字幕均为无弹幕场景的调用面）③空闲回收引入直播中途 TTS 断供窗口+引擎状态机（loading/ready/red/胶囊区）复杂化，收益不抵风险。若未来显存压力实测成为主要矛盾，优先演进方向=api 外置引导文案（backend=api 一键迁移）而非懒启动。
5. **fastrag /query 集成冒烟**（P3, S）— Fastrag_LLM 契约经 mock HTTP 单测（no_claim=provider acceptance），真实服务契约漂移靠注释锚定人工核对；补 enable=true 且端口可达时跑一例真实 /query 的可选冒烟。依赖：fastrag 服务实跑环境。
6. **动态文案页存量 chatgpt llm_type 值展示不生效**【2026-10-23 已处置：存量非 custom_llm 值加载时 ui.notify 警告提示（展示保留+语义明示）】（P3, S）— trends_copywriting.py:33 存量值 'chatgpt' 入 options 展示，但 task_scheduler.py:374 强制回退 custom_llm（ENG 既有债）；前端选项收敛或后端提示。依赖：无。


## Deferred Items from /autoplan (2026-10-22) — 弹幕监听模块审查与优化批次

1. **存量 gift 表口径迁移工具**（P3, M）— gift/integral 表历史行单位混杂（抖音/快手/小红书/视频号低 10 倍、B站连击少计、虎牙在线路径恒 0），本批不迁移；重算能力以因子常量文档化保留（原始币值÷因子=元，因子表在引擎代码+docs/danmaku_contract/mapping.md 双记载）。榜单侧已加口径切换说明行（data_analysis.py subtext）。迁移需用户裁决历史口径语义后启动。依赖：无。
2. **~~上游 DanmakuListener 同步（有截止）~~**（P2, M）— 【2026-10-24 已完成：replay 至上游提交 4f4f32a+749768c（已推 origin/main）——G1-G6 元口径+词表分离+2 项移植测试+2 项上游旧断言元口径更新+7 张对照表删除收编；上游全量 763 passed/0 failed。临时事实源状态解除，下次同步无冲掉风险。】原记录：本批受管副本 7 张价格表元重定基+4 引擎修复+未命中告警（台账见 docs/danmaku_module.md 礼物计价批次节，G1-G6）。截止条件=下次从 D:\AI\DanmakuListener 同步受管副本前必须完成 replay。依赖：无。
3. **B站及同类平台连击复发少计 + fixture 采集**（P2, S）— B站 gift_count=num 本条语义与消费者差值去重不匹配（连击/重复少计）；快手 comboCount 跨 burst 复位场景同类（以实测为准）。修复需 combo_total_num 真实样本语义验证——先采集 B站真实连击 SEND_GIFT 原始样本存 fixture（tests/fixtures），再做计数语义对齐。交付说明已显式标注该残留（native CEO F1 终门 uc1a 裁决）。依赖：真实直播间样本采集。
4. **contract v2 unit-tagged 备选**（P3, S）— gift_value 契约演进方向：载荷带单位标签字段（unit-tagged）替代发射点换算常量，消除 7 处漂移点（native CEO F6）。依赖：上游契约变更窗口。

## Deferred Items from 门1验证 (2026-10-21) — 清理批次 pytest 既有失败

1. **test_t5_key_mapping 5 项既有失败**（P2, S）— 【2026-10-21 已修复，提交 9d6eedf4：TestMatching 4 项 key_trigger_type 置"无"隔离 key 分支环境依赖；serial 测试 monkeypatch get_serial_manager 模拟缺依赖；纯测试侧修复产品零改动，全套 735/73/0】TestMatching×4（test_danmu_similarity_trigger_copywriting/test_reply_contains_trigger/test_gift_exact_match/test_start_cmd_stripped）+ TestSerialSafety::test_serial_send_requires_pyserial。现象：key 模式走真实 pyautogui 按键分支（pyautogui 已装），audio_synthesis_handle mock 未被调用；serial 测试期望 pyserial 缺失降级但 pyserial 已装。根因方向：测试设计依赖"pyautogui/pyserial 缺失"环境或 mock 边界未覆盖真按键分支，与清理无关（git stash HEAD 对比同败，留痕 .gstack/tmp/autoplan/batch1-verify.md）。依赖：无。

## Deferred Items from /autoplan (2026-10-21) — 死代码清理批次（批准实施，rec）

1. **批次 1b：utils/*.backup 退役**（P2, S）— 【2026-10-21 已执行完成：diff 验证 PASS（留痕 .gstack/tmp/autoplan/batch1-verify.md）+ 用户执行确认后删除 utils/audio.py.backup、utils/db.py.backup、utils/my_handle.py.backup 三件；删除后门4 import 探测 PASS，git 零影响（未跟踪文件）。至此 2026-10-20 第 4 条与 C 组第 8 条彻底闭环】backup diff 验证曾确认 T5 按键映射已迁 feature_handler.py、T6 答谢三通道已迁 timer_handler.py，46 个独有函数逐一核对无迁移缺失。依赖：无（已完成）。
2. **仓库卫生门禁**（P2, M）— 【2026-10-21 已交付：tests/test_repo_hygiene.py（backup 后缀拦截进 pytest 门）+ Scripts/check_batch_gates.py（批次验证门模板：门1 pytest/门2 pyautogui 两态白名单/门4 import 探测+反向断言，--skip-pytest 快查），提交随本批】将本批 grep 门推广为批次验证模板（pyautogui 式两态白名单+git grep 全跟踪扫描+活模块 import 探测）；backup/*.bak 类后缀进 lint 拦截（CI/本地 pre-commit 均可）。来源：CEO 审查 F1"一次性清理无防再脏机制"。依赖：无。
3. **~~.github/ 上游 issue 模板退役评估**（P3, S）— 【2026-10-21 已执行：config.yml 指向上游 Ikaros 仓库品牌错位，solo 仓库无协作者 issue 场景，.github/ISSUE_TEMPLATE 四件已退役删除。依赖：无。 【已执行删除（2026-10-21 清理批次，git 现状核对）——2026-10-24 台账清洗闭环】
4. **log/ vs logs/ 双日志目录合并评估**（P3, M）— 【2026-10-21 评估完成，裁决不合并：两目录语义不同非重复——log/=弹幕/聊天运行日志（my_handle.py:238 comment 日志写入点），logs/=训练/服务日志体系（RVC spike filelist 硬编码 logs/mute、test_train_pipeline.py:400 断言 logs/Audio2Lip 布局契约、train_rvc_pipeline 预建目录），合并将破坏训练管线布局契约+测试断言+上游兼容。依赖：无（已闭环）。
5. **Scripts 诊断工具归档注释统一**（P3, S）— 【2026-10-21 已执行：三工具头部核对——diagnose/smoke 已含用途+用法+前置语义达标，bench_fastrag_latency 补前置+用法行；文档路径引用零改动。依赖：无。
6. **~~specs/ 历史计划档案归档标注**（P3, S）— 【2026-10-21 已执行：specs/integration/ 10 份 md 加"已归档历史档案"头部（2026-10-21 批次标注+现行事实以 docs/ 与代码为准）；install/ 为 bat/txt 可执行工件不加头（破坏执行性）。依赖：无。 【已执行：specs/integration/ 10 份 md 头部标注核对在位（2026-10-21 批次）——2026-10-24 台账清洗闭环】
7. **DX-R3 注记**（P3, S）— Scripts/半自动/ 已于 2026-10-21 清理批次删除，conda 环境名分裂问题（specs/技术栈.md autolive vs 脚本 ai_vtb）仅剩文档侧；统一方案收敛为"文档示例改 ai_vtb"或在下次动 conda 环境时一并处理。

## Deferred Items from /autoplan (2026-10-20) — 主线流程图审查（图-码对齐+断链登记）

1. **~~T10 语音对话链接通~~**（P2, L）— 【2026-10-24 已实施（提交 46ae0483，已推 origin/main）：ASR 引擎适配层 utils/asr_engine.py 新建（对齐 apps/gpt-sovits/tools/asr/ 既有实现——本地 faster-whisper-large-v3-turbo 零下载+HF 镜像+混合语言路由（中文检测→FunASR paraformer 回退））；record_audio 重构标志式（单击 Q 开始/S 停止交互模型对齐）；main.py 停止录音→ASR→talk_handle 串接；do_listen_and_comment 连续模式填充（VAD→ASR→唤醒→对话链）。守卫 45→50 项全绿；全量 1004 passed/0 failed。**全链手动实测待用户**（按 Q 说话→S 停止→[语音] 记录+数字人开口；direct_run_talk=true 即连续模式）】原记录：conversation_manager.py:221-240 do_listen_and_comment 为空框架（循环体仅 sleep），audio_listen 无调用者，ASR（funasr/whisper）未接入对话链。触发条件锚定：T5-T9 断链批次落地后下一批。
2. **写库/过滤顺序语义决策**（P3, S）— 现状弹幕原文先写 danmu 表（comment_handler.py:255-260）后过违禁词过滤（:272-288），数据分析读到含违禁词原文。变更影响数据分析口径，需用户裁决：保持现状（入库原文）vs 写库前过滤 vs 入库+标记列。**与下方 A4 交叉**：badwords 文件缺失期间违禁词过滤全链失效，写库内容=未过滤原文。依赖：无。
3. **前提表→运行时冒烟断言**（P2, M）— 26 条 F 前提（流程图-代码对照表，docs/flowchart-detail.md Review record 0A 节〔2026-10-22 起随详图归档迁移〕）转化为运行期可验证检查（开关存在/路径可达/出边有消费端），把流程审计投入复利化；含 ENG E-1 队列深度/丢弃计数可观测。**A1-A4 实测错误即"冒烟断言"价值的直接例证**（代码在位≠实际生效：违禁词文件缺失过滤静默失效、变声链配置残留每弹幕刷错）。依赖：图 v2 调整版对齐完成后。【2026-10-26 进展（/autoplan main-20261026-153911 终门批准）：最小断言切片已随图侧修正批次实施——tests/test_flowchart_alignment.py（播放分流结构断言×2+图锚点符号 lint+图头守卫，防假绿抽查通过）；本条目的完整前提表转断言仍待实施，**下一改链/图对齐批次必须含本条实施**（可检查到期承诺，native CEO F1/F3/F5——不留开放式 defer）】
4. **~~my_handle.py.backup 退役清理**（P3, S）— 【2026-10-21 已由清理批次 1b 接管，diff 验证通过，见上方 2026-10-21 节第 1 条；删除仍待用户实测确认】T5-T9 断链迁移完成后，backup 文件（含 key_mapping_handle:2225/答谢:3077-3137 等唯一实现副本）使命结束；确认迁移完整后删除或归档。依赖：T5-T9 批次验收。 【utils/*.backup 三件与 my_handle.py.backup 均已删（1b 批次+清理批次，git 现状核对无 .backup 文件）——2026-10-24 台账清洗闭环】
5. **~~"改链必改图"纪律全仓库推广**（P3, S）— 已作为 T5-T9 批次门禁（每任务 Verify 含图更新）；推广为全仓库轻量流程：改消息链/播放链代码的提交须同步检查 docs/flowchartTD.md 对应节点/边。依赖：T1/T2 修图完成后生效。 【已推广：docs/flowchartTD.md 头部纪律行+批次门禁实践（T5-T9 起）——2026-10-24 台账清洗闭环】【2026-10-26 订正：发现 docs/flowchartTD.md 头部纪律行丢失（疑 autoplan restore 整文件回滚所致），随图头元数据 C7 重落盘（v2.1 图头三行）并加 tests/test_flowchart_alignment.py 图头断言防复发——/autoplan main-20261026-153911 native Eng F2；restore 恢复后须核对图头三行在位】
6. **~~流程图与实测发现的交叉注记**（P3, S）— 下方 A 组实测错误对流程图四态标注的影响：F8 过滤链在 badwords 缺失期间应标"实际失效"（代码在位但文件缺失）；变声通道 so_vits_svc（synthesis_manager.py:278-301）每弹幕触发 ConnectionRefused 说明播放链存在图中未画的变声分支且其配置处于残留开启态。T2 修图时一并消化。 【已随 T2 主干图 v2 对齐批次消化（0cf3b0de，13+1 差异闭环）——2026-10-24 台账清洗闭环】

## Deferred Items from 环境实测 (2026-10-20) — 系统审查批次实测修复轮（用户指示：先记录，架构调整后统一修复）

### A 组：弹幕链刷屏错误（每条弹幕触发，真实直播间实测发现）

1. **so_vits_svc 变声链每弹幕 ConnectionRefused**（P2, S）— 【2026-10-22 已闭环：实时变声重构批次（/autoplan main-20261022-190418 终门 rec 批准）A-6 退役根治——voice_change/so_vits_svc_api 方法体退役+调用点直通入队+config so_vits_svc 节归档，主流程不再有任何变声分支；变声=独立 rvc-vc 流程（见 docs/rvc-vc-troubleshooting.md）】实测：每条弹幕音频合成后触发 `synthesis_manager.voice_change → so_vits_svc_api`，连接失败报错刷屏（`so_vits_svc合成失败，请检查配置`）；疑似 config 残留变声开启但服务不存在，或触发条件缺陷（不应无条件走变声链）。修复=查明触发条件（config 开关/调用点判定）+关闭残留开关或修条件。注意与 RVC 翻唱链的关系辨析（变声 vs 翻唱两链）。
2. **多音字.txt 相对路径 Errno 2**【2026-10-23 已修复：打开点=编译后 .pyd 内部（源码不可改），多音字.txt（91B）落仓库根供相对 cwd 命中；apps/gpt-sovits/ 原件保留】（P2, S）— TTS 前处理多音字词典以相对路径打开（`[Errno 2] No such file or directory: '多音字.txt'`），工作目录依赖：非仓库根启动即失效。修复=路径改为相对仓库根锚定（utils.autolive_paths 语义）或确认词典文件入库位置。
3. **autolive 写弹幕日志 'NoneType' .get 失败**（P2, S）— 【2026-10-22 已闭环：日志功能全链移除批次（/autoplan main-20261022-180708 终门 rec 批准）根治——根因=comment_log 键在三配置源中不存在，comment_handler.write_to_comment_log :225 `.get("comment_log")` 返回 None → :228 None.get AttributeError，每回复刷 2 行 error；随日志功能整体退役，write_to_comment_log 方法+两调用点+my_handle 包装+启动建文件全链删除，弹幕日志噪音清零】原记录：数据库写入路径某 dict 为 None（`写入弹幕日志失败：'NoneType' object has no attribute 'get'` 每弹幕报），弹幕日志功能实际失效。修复=定位 None 来源（大概率 config 节缺失未兜底）。
4. **data/badwords.txt 违禁词文件缺失**【2026-10-23 核实已闭环：data/badwords.txt 已存在（70631 行，git 已跟踪），Errno 2 消除】（P2, S）— config `badwords.path=data/badwords.txt` 指向文件不存在，每次弹幕 Errno 2，违禁词过滤实际未生效。修复=补文件（含违禁拼音表 data/违禁拼音.txt 同查）或 config 判空跳过。

### B 组：批次收尾验证项

5. **P25 多参考音频音色人耳判定**（P2, S）— 合成已出音频（`out/gpt_sovits_inproc_*.wav`），用户试听确认多参考音色质量即裁决（spike 收尾）。
6. **P26 双语速时长对比**（P3, S）— synth_speed 透传链路已通；跑 synth(1.0) vs synth(2.0) 时长对比验证生效性（spike 收尾，pydub 回退已保底）。
7. **gptsovits S1/S2 两断言存量失败**【2026-10-23 核实已闭环：test_gptsovits_deep_integration 13 passed（历史批次已修），台账过时】（P3, S）— test_gptsovits_deep_integration.py 两项失败；config 键恢复实验已否定键假设，待查（引擎 mock 态/单测环境 GPU 依赖方向）。

### C 组：批次遗留小项

8. **~~utils/*.backup 文件处置**（P3, S）— 【2026-10-21 已由清理批次 1b 接管（diff 验证通过，删除待用户实测确认，见 2026-10-21 节第 1 条）】删除批后遗留的备份文件清点与删除。 【已删（1b 批次执行完成，git 现状核对）——2026-10-24 台账清洗闭环】
9. **~~D-15 首启"更新移除项"告知 UI~~（已完成 2026-10-24）**— frontend/main.py 落地 `_RETIRED_CONFIG_KEYS` 退役键面清单（metahuman_stream 节/game 节/audio_player.priority_mapping/filter.lang_filter 四键面）+`_notify_retired_config_keys`（首启 timer 2.5s 扫描存量命中→notify warning+log 一次性告知，标志 webui.retired_keys_notice_shown 防重复；notify 失败不设标志下轮再试）。迁移/清理职责仍归 _ensure_defaults 各迁移点（本项只做可见面）。守卫 2 项入 test_ui16_batch.py（TestD15RetiredKeysNotice）。
10. **~~v2 backend=api 兜底数据链退役评估~~（已完成 2026-10-24，评估+实施）**— 评估结论：①兜底开关语义保留（inproc 异常逃逸口+回滚通道，my_tts inproc 异常文案已引用）②兜底数据链为死功能实锤——UI 参数卡（v2_api_0821/WebTTS 等）已随切片 3 退役且 config gpt_sovits 节（example+实盘）无任何旧 API 子节存量，backend=api 时 `data[data["type"]]` 必 KeyError 静默失败。随键迁移实施：my_tts.gpt_sovits_api 旧六分支（gradio_0322/api/api_0322/api_0706/v2_api_0821/webtts+file_to_data_url 死函数）退役为 v2 兜底单通道——请求体从 gpt_sovits.params 白名单（UI 唯一存活参数面）+data 运行时值装配（与 _gpt_sovits_inproc 同源，测试链 config 直读兜底）；synthesis_manager 弹幕链 data 构造同步清理死透传键。test_async_refactor gradio executor 断言随语义平移（run_in_executor 退役→to_thread）。守卫 3 项入 test_ui16_batch.py（TestV2FallbackSingleChannel）。

## Deferred Items from /autoplan (2026-10-15) — RealFace 全面整合（正式接入批次）

1. **片段编排能力**（P2, L）— 用户指示保留待办：realtime_serve 段播放调度增强（含 reaction_segment 弹幕→切段联动——配置键/UI/switch_segment 方法在但无回复分发点调用方，前端调查发现缺口）。依赖：本期推理模块托管+热切落地后评估。
2. **训练断点续训增强**（P2, M）— 步骤级重跑（进度文件+start_stage）已兜底，本项为编排层状态记录增强（迭代级 checkpoint resume）。train_fine_tune/train_audio2mouth 原生支持 resume_ckpt，主要工作=编排层状态机。依赖：本期训练链路稳定。
3. **多角色管理/训练队列**（P3, L）— 单角色全链路先落地；多角色需角色目录约定（名称派生表扩展）与训练排队 UI。依赖：第 2 条。
4. **音频感知段边界切换**（P3, M）— 上游 RealFace TODOS 既有项：播完当前音频再切段（替代按片段周期切）。依赖：上游音频播放优化。
5. **EMBEDDING v0 缺口登记项**（P3, M）— 上游已登记：多角色 load_character/事件推送/参数持久化/gaze·repair off→on 懒初始化。依赖：上游演进。
6. **解释器副本内 venv 方案评估**（P2, M）— F3 结构债带日期承诺（2026-Q1 前）：评估在 AUTOlive/realface 内建 venv 或首启引导创建，消除对 D:\AI\RealFace\runtime312 的残余耦合。依赖：本期"唯一副本"纪律落地稳定后。
7. **GPU 时间片方案**（P3, M）— F7 长期缓解：训练与直播的时间片调度（错峰自动化/资源预留），当前靠双向互斥+错峰引导。依赖：多角色队列。
8. **训练四阶段接口化**（P3, M）— F2/F12 架构注记：preprocess→底模→评估→口型的可插拔接口，未来换口型引擎（MuseTalk/LatentSync 等快变量）时前端与编排复用。推理侧已有 EMBEDDING v0 契约，训练侧补齐等价边界。依赖：本期训练管线稳定运行一个版本。
9. **虚拟摄像头选型分析**（P3, S）— F10：UnityCapture vs OBS Virtual Camera/pyvirtualcam/共享内存对比登记，以 F6 脆弱性（DirectShow 老滤镜+单读者）为重评触发条件。本期胜出理由=集成成本最低。
1. **~~词表分离上游化 PR~~**（P2, S）— 【2026-10-24 已完成：随 replay 提交 4f4f32a 收编进上游（settings.send_blocked_keywords 字段+wiring SendGuard 换源+test_send_guard_keywords 回归测试随行移植），已推上游 origin/main。每轮重放债消除。】原记录：AUTOlive 的 send_blocked_keywords 分离提回上游 DanmakuListener 收编后永久消除该补丁的每轮重放债。依赖：v0.8.0 同步落地后执行。

## Deferred Items from /autoplan (2026-10-14) — DanmakuListener v0.8.0 模块更新

1. **~~词表分离上游化 PR**（P2, S）— AUTOlive 的 send_blocked_keywords 词表分离（8926b9fe）是通用需求而非 AUTOlive 特有，提回上游 D:\AI\DanmakuListener 收编后永久消除该补丁的每轮重放债（v0.7.0→v0.8.0 已重放两次）。依赖：v0.8.0 同步落地后执行；落点=上游 wiring.py SendGuard 构造处支持 settings.send_blocked_keywords + 上游测试；同时维护 docs/danmaku_module.md 本地补丁台账作为未上游化期间的核对清单。 【2026-10-24 随 replay 收编进上游（4f4f32a），同日台账清洗闭环】

## Deferred Items from /autoplan (2026-10-12) — 改动盘点与文档刷新

1. **全面测试执行**（P1, M）— 整合浪潮（76 提交）后的系统级验证。**退出标准**：全链路冒烟通过（冷启动+弹幕监听+对话链+数字人+字幕）+ tests/features 29 文件入库裁决完成。测试入口清单见 [docs/开发记录/2026-10-12_整合阶段改动盘点.md](docs/开发记录/2026-10-12_整合阶段改动盘点.md)「全面测试准备清单」节。依赖：无（本批文档已就绪）。
2. **CHANGELOG.md 创建**（P2, S）— 盘点报告是一次性快照，持续记录需机制。**触发时机：下个整合批次落地时**，以该批盘点报告为底稿建 Keep-a-Changelog 格式。
3. **PNG 架构图**（P3, S）— README/拓扑文档的 ASCII 图已覆盖信息；渲染图需图形工具链。依赖：无。
4. **各整合项目模块级独立文档**（P3, M）— 音频三项目/RealFace/字幕播放器各建 docs/ 模块文档（弹幕已有 danmaku_module.md 范本）；盘点报告已承担浓缩角色。依赖：全面测试完成后按实测反馈写。
5. **上游季度分诊巡检**（P3, S）— hard fork 独立演进后仍需季度 diff 分诊（Ikaros-521/AI-Vtuber 上游），决定取舍并记录漂移成本。依赖：无；随季度窗口执行。

## Deferred Items from /autoplan (2026-09-24) — RealFace 功能集成

1. **训练产物→推理服务自动接线**（P2, M）— CEO 阶段延期：训练主播产出 audio2lip ckpt 后自动替换实时推理角色权重。依赖：本期训练链路（train_streamer pipeline）落地并稳定。落地时注意 ckpt 格式（audio2lip 单独键 vs 完整格式，见 RealFace 记忆「部署注意」）。
2. **多角色管理/训练队列**（P3, L）— CEO 阶段延期：单角色全链路先落地；多角色需角色目录约定与训练排队 UI。依赖：第 1 条。
3. **训练断点续训**（P2, M）— CEO 阶段延期：长训练（底模微调+口型微调累计 ~15h）中断后从最近 checkpoint 恢复；当前为步骤级失败即停。train_fine_tune/train_audio2mouth 原生支持 resume_ckpt，主要工作是编排层的状态记录与 UI。

## Deferred Items from /autoplan (2026-09-24) — 项目更名为 AUTOlive

1. **conda 环境名文档-脚本分裂统一**（P3, S）— DX 阶段发现（DX-R3）：specs/技术栈.md 的 conda 示例用 `autolive`（改名后为 `autolive`），而 Scripts/半自动/1.创建虚拟环境.bat 实际创建 `ai_vtb` 环境——上游既有的文档/脚本不一致，改名后依然存在。统一方案二选一：文档示例改 `ai_vtb` 对齐脚本（零风险），或脚本+文档统一改名并重建环境（破坏性，需用户重装环境）。依赖：无；建议在下次动 conda 环境时顺手处理。

## Deferred Items from /autoplan (2026-09-23) — 前端导航栏增强 + 菜单重排

1. **启停操作日志回显到前端日志区**（P3, S-M）— CEO 阶段 cherry-pick C3：ui.notify + logger 已覆盖反馈闭环，日志区回显属增强非缺口。依赖：前端日志区数据通道形态。
2. **~~main.py 子进程退出监控（崩溃自动复位 running_flag）~~**（P2, S-M）— 【2026-10-24 闭环：D1 批次（2026-10-19）已实现 _monitor_subprocesses（frontend/main.py:851——main 死亡复位 running_flag+异常环形缓冲+notify+auto_run 自动重拉+训练显存互斥）但**零调用点**（wiring 缺口，本轮 grep 核实）；本轮补挂载 ui.timer(5.0)（layout.py 系统按钮段，slot 内 notify 安全+异常防护）。CEO 备注的深夜黑场防护达成。】原记录：后端无子进程退出监控，子进程崩溃后 running_flag 恒 True（启动按钮持续禁用）。恢复路径=WebUI「重启」按钮。
3. **/sys_cmd 重启语义统一**（P3, S）— native voice 发现3：D-02 后并存两套「重启」语义（WebUI 按钮 = 系统级 stop+run；/sys_cmd restart = webui 自重启 os.execl）。本批在 /sys_cmd 处理函数补注释标注差异；语义统一/废弃旧自重启待后续裁决，防止语义分叉固化为永久债务。
4. **重启确认记忆**（P3, S）— 设计审查发现9：auto_run 部署下重启是日用高频操作，每次过确认框有摩擦。v1 维持 C2 确认（防误触裁决不翻案）；后续可加「本次会话不再询问」记忆选项。
5. **前端 ARIA/屏幕阅读器增强**（P3, S）— 设计审查 Pass 6：Quasar 自带基础 ARIA 兜底；确认对话框的屏幕阅读器语义、导航区 landmark 标注待增强。依赖：本批落地后随 /design-review 实测评估。
6. **webui 网络暴露面收敛**（P2, S）— eng 审查安全附注：webui 默认绑定 0.0.0.0（main.py L874）且 /sys_cmd 的 run/stop/restart/factory 无鉴权——局域网任意主机可启停系统/覆写配置；本批新按钮使该能力显性化。建议：默认绑定改 127.0.0.1 或为 /sys_cmd 加 token。依赖：与使用场景确认（是否需要局域网访问）。
3. **~~running_flag check-then-act 竞态窗口~~**（P3, S）— 【2026-10-24 已修复（本轮）：running_flag setter 加类级 threading.Lock（UI executor 线程与 /sys_cmd async endpoint 并发启停的 TOCTOU 收口；读侧 bool 原子读不加锁）。原 F10 行号 L278/L284 为旧快照——现代码写点已收敛至 frontend/main.py property（575/593/645/656/876/893）。】
8. **config.json.bak 缺失致 factory 必炸**【2026-10-23 核实已闭环：ensure_config_backup 已双进程幂等接线（frontend/main.py:83/:182），台账过时】（P3, S）— eng F11：/sys_cmd factory 依赖根目录 config.json.bak，仓库当前不存在该文件，恢复出厂必失败。与「重启按钮是恢复路径」叙事相邻，修复 = 生成/维护该备份或移除 factory 入口。
9. **~~测试资产入库**（P2, S）— 实施发现：.gitignore:286 的 `test_*.py` 规则使整个测试套件（42+ 文件）不进版本库——改写后的 test_task_16_new.py 也无法提交，测试改动在协作间丢失。建议：收窄该规则（如仅忽略报告文件）并把 tests/features 入库。 【已完成：.gitignore 收窄+tests/features 45 文件在库（git ls-files 核对）——2026-10-24 台账清洗闭环】

10. **functions[].enabled 僵尸数据退役**【2026-10-23 已实施：layout.py 3 处僵尸写入清理（:823 function_items/:1060 搜索结果/:1152 存储点——下游仅读 tab_key 已核实），test_task_17 迁移断言同步更新；config functions[] 已空】（P3, S）— batch2 CEO native 发现6：二级开关迁移后该字段退出消费，43 个 enabled 全 True 与实际业务状态不符，遗留误导。后续以 migrate 脚本一次性删除或注释 deprecated（确认 validate_integration 等无依赖）。

## Deferred Items from /autoplan (2026-09-22) — runtime312 启动脚本切换

1. **~~api_old.py 与 flask_socketio 处置**（P3, S）— 旧 API 入口是否保留/归档；flask_socketio 仅其使用（runtime312 未装）。全仓库依赖审计发现，非两 webui 入口所需。 【api_old.py/webui-bak.py 已随 2026-10-07 P3 退役批次删除（git 现状核对）——2026-10-24 台账清洗闭环】
2. **users.pth 注入升级为整合正式议题**（P2, S）— runtime312 的 `Lib\site-packages\users.pth` 硬编码注入 6 个 GPT-SoVITS 路径进所有进程，存在模块遮蔽风险；启动脚本 sys.path 断言只是临时保险，应从源头移除或收编管理。
3. **RealFace 目录硬耦合的结构性解耦**（P3, M）— AUTOlive 启动命脉指向 `D:\AI\RealFace\runtime312`，RealFace 挪动/重装即断；环境复制/软链/搬迁方案待评估。启动预检已缓解。
4. **~~UC-1 裁决联动**（P2, —）— 【已裁决 2026-09-22：B 带警告切换】1.bat 已照新模板改写并带警告头；webui-bak.py 的 nicegui 3.x 适配债保持挂起（与下方第 1 条 2026-09-02 项合并推进）。2 周退役线时复核是否升级为归档。UC-2 已裁决采纳导入守卫（zhipu.py/gemini.py 已落地），google-genai 迁移（选项②）未排期。 【webui-bak.py 已退役（2 周退役线完成，git 现状核对）；UC-2 导入守卫已落地——2026-10-24 台账清洗闭环】

5. **utils/__init__.py 惰性化（PEP 562 `__getattr__`）**（P2, M）— 当前巨石顶层导入链（web_server→my_handle→gpt→zhipu/gemini）使可选 LLM 通道包成为所有入口的硬依赖，本次两类启动阻断皆源于此。守卫只是止血，惰性化才是根因修复；否则下一个可选通道包还会复现同类阻断。（Eng A1，2026-09-22）

## Deferred Items from /autoplan (2026-09-02) — 六项目统一环境整合

1. **gradio/pydantic 版本 API 差异适配**（P1, M）— 统一环境里 gradio 只能装一个版本、AUTOlive 需从 pydantic 1.x 适配 2.x。待统一环境落地后作为"后期适配"第一优先。阻塞：统一环境补装完成。
2. **uv 化重建单一可复现环境**（P2, L）— 用 pyproject+lock 替代 conda+裸 pip 的 379+ 包混合环境（conda 导出 requirements 不可靠）。待统一环境稳定运行 1-2 个月后评估。
3. **opencv 三变体收敛为 opencv-contrib-python**（P3, S）— 当前 opencv-python/-contrib/-headless 并存互覆盖；收敛需先冒烟 RealFace 推理链。
4. **开发/测试依赖与运行依赖分文件**（P3, M）— 统一环境稳定后整理。
5. **start_all.bat 顶层编排一键启动**（P2, M）— 弹幕→中枢→TTS→数字人全链路一键拉起+健康检查；与 UC-1（编排优先还是环境优先）裁决联动。

## Deferred Items from /autoplan (2026-08-31)

### From CEO Phase
1. **自定义布局支持** — 需要新的配置系统和 UI 组件，超出当前优化范围
2. **配置导入导出功能** — 独立功能，与布局优化无关
3. **拖拽重排功能** — 复杂交互，需要仔细设计

### From Design Phase
4. **高级动画效果** — 复杂交互， defer to future iteration
5. **实时预览功能** — 复杂功能，需要新的架构

### From Eng Phase
6. **虚拟滚动优化** — 性能优化，当列表很大时需要
7. **单元测试覆盖** — 测试基础设施，需要补充配置页面和集成测试

## Priority Notes
- P1 tasks (简化导航栏、优化卡片设计、改进配置页面) are IN SCOPE and ready for implementation
- P2 tasks (搜索功能、主题切换、过渡动画) are IN SCOPE and ready for implementation
- P3 tasks (颜色字体统一、响应式布局、加载状态) are IN SCOPE and ready for implementation
- All items above are DEFERRED and should be addressed in future iterations

## Deferred Items from /autoplan (2026-09-25) — audio_player/captions_printer 整合

1. **外部播放器模式 sunset**（P3, S）— CEO F4：audio_player/audio_player_v2 外部模式在 builtin 稳定运行一个版本后从 UI 选项与 HTTP 客户端移除。移除判据：builtin 连续一个版本无 P1/P2 缺陷 + 用户确认不再使用外部服务。依赖：本期 builtin 落地并稳定。
2. **RealFace 回调驱动字幕**（P3, M）— CEO F3/R10 条件触发：仅当首日冒烟实测 RealFace 模式字幕偏移明显（系统性超前 >500ms）时启动——让 RealFace 端在开口时回调触发字幕显示，替代本地 dequeue 推送。依赖：RealFace 契约是否提供音频开始播放回调端点。

## Deferred Items from /autoplan (2026-09-25) — 音频三项目整合

1. **训练完成后自动切换生产声音档案**（P2, S）— CEO 阶段延期：训练声音页产出档案后自动切换 TTS 生产声音。依赖：P2-4 voice_profiles 选择器落地。运行中换模机制定案后再评估自动化。
2. **翻唱预生成热门歌单**（P3, M）— CEO 阶段延期：提前生成常用曲目避免直播等待。依赖：P3-2 翻唱链路稳定运行。

## P3 退役批次执行记录（2026-10-07，提交 efdee3b7）

用户实测通过（配置期登录/房间管理/关键词全链路）后执行：utils/platforms/ 12 模块、根目录旧资产（api_old.py/webui-bak.py/main.py.backup/proto+pb2/protobuf//直播ws脚本/启动程序1.bat/dy2.py）、config.json 旧平台节（bilibili/twitch/ordinaryroad_barrage_fly/platform/room_display_id）全部删除；test_config platform 断言（独立 fixture）不受影响；main.py TaskScheduler fallback 改 'talk'。177 项测试全绿。

## Deferred Items from /autoplan (2026-09-27) — DanmakuListener 弹幕监听整合

1. **差异化假设书面化与付费理由验证**（P2, M）— CEO 原生声部发现 5.1：壁垒=整合体验+稳定性运营+合规自托管，需书面化并经阶段 0 客户验证是真实付费理由。依赖：阶段 0 客户校验（本整合 P1 并行项，用 listen --replay demo.jsonl 链路演示）。
2. **draft 平台固定校准节拍**（P3, S）— CEO 原生声部发现 5.2：为虎牙/快手/视频号 draft 状态设每平台两周抓包校准槽位，客户参与追赶优先级排序。依赖：组件侧（DanmakuListener）协作节奏约定。

## Deferred Items from /autoplan (2026-10-06) — DanmakuListener 进程内整合

1. **S7 多房间对话链扩展（2026-10-07 用户裁定语义变更：多房间全监听全互动已实现——活跃概念退役，本条收敛为多房间消息归账/答谢计费的精细化）**（P2, L）— Bridge 原生支持多房间监听（已落地：非活跃房间仅计数+行内明示"仅监听不互动"），但 my_handle 对话链为单直播间架构——多房间全量互动需产品级设计（消息路由/答谢计费/开播状态机多房间化）。rooms[].active 显式指定为正交扩展点。
2. **S9 商用合规与隔离形态重评**（P1, M）— 商用签约前置：① 重新评估进程内隔离形态（引擎硬崩溃会带走数字人——回退方案 B：修复 serve 接线的托管子进程，见整合计划第 3 节 A/B/C 决策记录）；② 专用监听账号体系（严禁客户主账号）；③ web_console 无鉴权面复核。个人使用阶段不受阻。
3. **~~realface_realtime 配置加载失败~~（已修复 2026-10-12）**——根因=通用配置页 visual_body select options 漏列合法运行态值 realface_realtime（RealFace 整合设置）；common_config.py visual_body_options 已补该选项。
4. **~~NiceGUI 3.16 "消息超过 WebSocket 大小限制"断联~~（已修复 2026-10-12）**——根因=nicegui/nicegui.py:52 硬编码 AsyncServer 无 buffer 配置通道（默认 1MB）；frontend/main.py 启动前猴补 socketio.AsyncServer 传 max_http_buffer_size=10MB（python-engineio snake_case 参数，实证 eio.max_http_buffer_size=10485760 生效）；NiceGUI 升级开放官方透传后移除补丁。

## Deferred Items from /autoplan (2026-10-11) — DanmakuListener v0.7.0 发送整合

1. **~~O1 AUTOlive UI 呈现 ENGINE_STATUS 登录事件~~（已完成 2026-10-12）**——engine 事件通知文案落地（danmaku_login.py _NOTIFY_TEXT 补 "engine" 条目，detail 全文透出 login.first_login 等登录引导）；事件流透出与 notify 映射此前已在位。
2. **O2 原生发送按钮+批量队列节奏**（P2, M）— **第一阶段已落地（2026-10-12，用户指令提前开工）**：AUTOlive webui 平台配置页"弹幕发送"卡（在听房间下拉+token 本机缓存+发送/对账按钮，回执四态呈现）；控制面 POST /danmaku/send + /danmaku/send-results + /danmaku/send-status（进程内直调管线，鉴权同组件 Bearer 语义）；同批修复两个进程内 wiring 缺口（组件 settings 从 config.json 灌 [send] 键+ws_token_file；web.app 全局 _bridge 对齐 AutoliveBridge——缺一则发送恒 503/ROOM_NOT_LISTENED）。端到端验证：401→dry_run→对账全通。**剩余（触发条件=浸泡两周无异常）**：批量发送队列节奏+原生 UI 批量形态（开工前重校 send_min_interval_seconds；批量同公告发多房间需契约层 room 维度或错峰发送——R39 全局去重会误杀同秒同内容第二条）。
3. **~~F6 指南 vs 实测修正 checklist 沉淀+季度同步窗口~~（已完成 2026-10-12）**——docs/danmaku_upgrade_checklist.md：前置判据+六类失真实录（键表漏列/依赖声明失真/文件清单漏列/表述过时/示例误导/大小写失真）+数据迁移纪律+升级验证顺序+季度窗口约定。
4. **DX 埋点（TTHW 自动度量）**（P3, S）— POLISH 裁决不强加；随 O2 原生发送层考虑。
5. **契约层 room 维度扩展**（P3, M）— R39 去重的根治方案（上游契约变更）；O2 批量场景开工前评估。依赖：上游协作。

## Deferred Items from /design-review (2026-10-15) — RealFace 整合三页面视觉审查

1. **uploader 空列表黑色死区**【2026-10-23 已修复：layout.py inject_global_styles 全局 CSS——空列表 min-height 收敛+empty 隐藏】（polish, S）— NiceGUI ui.upload 空态文件列表渲染为黑色矩形（训练页/llm 页两处）；改全局 .q-uploader 样式影响面超本批，单独任务处理（如空态高度收敛+虚线框提示）。
2. **长值输入框截断无省略号**【2026-10-23 已修复：全局 .q-field__native text-overflow ellipsis】（polish, S）— 知识库目录等长路径值在固定宽度输入框被硬裁剪（如 `realface/fastrag/knowledgeba…`），无 ellipsis 视觉提示；统一输入框 text-overflow 行为。
3. **侧边栏主题切换按钮语义歧义**【2026-10-23 已修复：按钮文本改动作语义「切换到浅色/深色模式」（初始+toggle 两处对齐）】（polish, S，存量非本批）— label 显示当前模式（深色模式下显示"深色模式"）而点击执行切换，状态/动作语义混用；建议改为"切换到浅色模式"式动作文案。
4. **三段式错误前缀 UI 格式化**（note, M）— `problem=/cause=/fix=` 机器格式直出用户界面（训练校验/摄像头重测等本批多处一致，属 /autoplan 义务口径）；如需人话排版另立任务统一改渲染层。
5. **间距/字号令牌 Tab 层零引用**（仓库级既有债, M）— /design-review 子代理审计：三 Tab 文件对 --spacing-*/--font-size-* 零引用、全内联 px，与 tts/train_voice/svc 老基线一脉相承；系统性收敛属全局任务（本批数值多贴近档位、视觉不发散，不构成回归）。
6. **三段式消息渲染面与覆盖面裁决**（M）— train/llm 走 toast、visual_body 落行内标签双通道并存，且同类错误约半数为自由文本（"获取失败/服务未连接"）；与延期项 4（三段式 UI 格式化）合并：统一渲染通道+格式化+覆盖清单。

## Deferred Items from E2E 出画排障 (2026-10-16) — RealFace 推理整合收官

1. **~~全量测试套件 149 项存量失败（features 历史验收测试漂移）~~（已完成 2026-10-20）**— 门禁 A 批次（74b932d1）150 失败→0：asyncio.run 根因修复×4+独立路径防竞争+按现行功能现实重写/退役过期断言，最终套件 619 passed + 72 retired skip。
2. **虚拟摄像头"已安装"态无重装/改名入口**（P3, S）— visual_body 摄像头卡仅在未安装态渲染安装按钮；改名/重装需手动 regsvr32。旧安装 dll 指向 D:\AI\RealFace\UNITYC~1（仍有效），清理该目录前须先重装（安装件在 realface/UnityCapture-master/Install/）。
3. **test_cover_queue GPU 环境依赖**【2026-10-23 核实已闭环：test_cover_queue 6 passed（GPU 断言已 mock 化），台账过时】（P3, S）— test_gpu_policy_returns_tuple 断言拒绝理由含"显存"，realtime_serve 运行时显存被占导致失败；测试应 mock GPU 查询或标注 needs-idle-gpu。
4. **~~test_rvc_rc_integration GPU 门 patch 脱链挂死~~（已修 2026-11-07）**— 全量实跑 35 分钟卡 5%：patch 的是 is_background_task_allowed 而 _process 实调 background_task_gate（平行包装不在调用链）→ 真实显存判定泄漏（显存余量 <4GB 时 _stop.wait(30) 无限循环，历史绿=当时显存空闲）；同文件两处另修 _gpu_compute_snapshot 快照对 fake_popen 捕获的污染（c17293e2 快照新增的 subprocess 调用在 patch 环境同被劫持覆盖 cmds）。防御面：pytest.ini 全局 --timeout=180 --timeout_method=thread（挂死 180s 切断+栈 dump）。**遗留观察项**：test_gptsovits_deep_integration.py:82/102 的 is_background_task_allowed patch 同样无效（train_voice_pipeline 模块级 import 绑定脱链）——当前绿=准入被 fake _run 链覆盖不触发，无害；未来触碰训练链测试时一并改 patch train_voice_pipeline 命名空间。

## Deferred Items from /autoplan (2026-10-22) — 音频播放功能审查批次（CEO/Eng 两阶段收官，待 Phase 4 终门）

1. **~~reread_top_priority 生产端接线~~（已完成 2026-10-24）**— 三层接线全落：①弹幕链生产（comment_handle 弹幕链加复读触发段：top_priority_keywords 命中→reread_handle(type="reread_top_priority")→999 权重映射→暂停-续播；普通 keywords→type="reread"，命中即 return 不走 LLM；词表 str/list 双形态）②前端 UI（filter_config 新增"复读触发"卡：enable 开关+两词表 textarea split_lines；settings._ensure_defaults 补 reread 节 defaults——此前 config 无此节 enable 恒 None→复读整体死链）③聊天页按钮接线（talk.py 三按钮 on_click→main.py send_chat_message POST core /send，payload chat_source=chatbox；layout 透传 chat_send_callback）。守卫 5 项入 test_ui16_batch.py（TestRereadProductionChain）。999 暂停-续播真实触发待实播浸泡（A7 E2E 依赖项解除）。
2. **闲时任务清零功能重建评估**【2026-10-23 收口：评估结论=死链确认（/callback 仅日志、wait_play_audio_num 恒 0），移除零损失；未来需要闲时清零语义走进程内直查 get_audio_info，不恢复 HTTP 回调】（P3, S）— info_to_callback 参数移除（A3）后其声称用途"闲时清零"核实为已死链（/callback 端点仅日志、wait_play_audio_num 恒 0 从未写入），移除零功能损失；若未来需要闲时清零语义，应走进程内直查（get_audio_info）而非 HTTP 回调。依赖：无。


## Deferred Items from /autoplan (2026-10-27) — 数字人服务器与动作编排「画面输出」批次（main-20261027-120103，终门 rec 批准 gate_rev2）

1. **X4 编排状态条计数档位观测**（P3, S）— CEO 0F 延后：状态条显示当前计数档位/触发次数（轮换位置可见）；lip_mode 当前值观测已由 R-eng9 纳入本批（get_state 透出）。依赖：本批实施后。
2. **audio_mode 全量退役清理**（P2, S）— R-ceo7 锚点（CEO cycle-2 F6 期限化）：触发条件=存量规则全部重存 **或本批上线后 30 天**（以先到者为准）；届时移除旧谓词分支与 file 音轨兼容读，删除退役告警。依赖：本批实施。
3. **编排静默窗口 busy-wait 观测**（P3, S）— 既有条目（2026-10-26 批 #2）与本批 R-eng10 交叉：R-ceo4 窗口长度改由素材时长接替后，_CHOREO_MUTE_MAX_WAIT 300s 上限随 T5 复核对齐；等待 >60s 打点并入 alarm_notifier。依赖：T5 实施。
4. **合成层缺陷升级槽位**（条件性，P1-条件触发）— R-ceo1 探针任务（uc1b）证伪判据②：若 blend 产物含完整背景而出画仅头部=服务端/桥接缺陷成立，登记修复任务（本批不含修复，合成层 A 方案不受影响）。依赖：uc1b 探针实测。

## Deferred Items from /autoplan (2026-10-29) — fastrag 内部化整合批次

1. **~~rust 备用时效复检点~~（已执行 2026-10-29：用户裁决 rust 线弃用，server.exe/src/Config.toml/kbindex 等盘上删除，去留问题随删除终结）**— 原：python 侧持续演化而 rust 停滞，备份半衰期约 6 个月。
2. **流式门控按通道键迁移评估**（P3, S）— fastrag 流式开关当前保守复用 custom_llm.stream_reply（跨通道控制，无 fastrag 侧独立键，语义矩阵已注明怪癖）。若未来出现"开 custom_llm 流式但关 fastrag 流式"的真实需求，评估新增 fastrag.stream_reply 键+gate 读取迁移。依赖：本批 T3 落地+需求实证。
3. **fastrag 构建按钮解释器分叉收编核验**（P3, S）— T4 将构建按钮 llm.py:159 切到 resolve_interpreter 消除与启动路径的解析分叉（Eng A1）；实施后核验构建链在解释器挪位场景下的行为与启动链一致。依赖：本批 T4。

## Deferred from /autoplan 2026-11-10 — 点歌间奏插播三缺陷修复批次

1. **d15 契约字面值修订**（P3, S）— vocal_silences.py docstring 与 d15 裁决条款字面记载 threshold_db:-40/min_silence_s:3，本批改为 -20/0.3 后属契约文档漂移；修订 docstring 与相关文档引用。依赖：本批实施落地。
2. **音频链路进程隔离（类级决策债）**（P2, M）— 主进程单 GIL 承载合成/播放/消费全链的第 4 次实例级修补（音频页断联 to_thread/测试挂死 GPU 门/伴奏断续子进程化）；触发条件=下一次同类主进程阻塞事故即立项隔离批次；backing_player 薄入口为可复用第一步。依赖：实播反馈。
3. **webui 静音参数面板**（P3, M）— threshold_db/min_silence_s/min_interlude_s 可视化调参（choose_song tab），本批以 config 键 choose_song.min_interlude_s 兜底可调。依赖：本批落地+用户调参需求。
4. **插播伴奏 ducking**（P3, M）— 插播答谢时伴奏音量闪避（音量包络），提升插播听感。依赖：实播反馈。
5. **切片导出 wav 直切/增量导出**（P3, S）— 段数 10-25 放大合成线程 mp3 export 阻塞窗口（1-3s），触发条件=实播观测点歌频繁致答谢延迟可感知（song_gap_wait 桶）。依赖：实播数据。
## Deferred from /autoplan 2026-12-09 — 长直播 RealFace 劣化探针+自愈批次

1. **c4 WebUI 重启间隔可配界面**（P3, M）— restart_interval_s 等 5 个新键暂以 config 键兜底可调；可视化面板须过用户价值预检（queue-observation 面板教训：只读盯列表≠排障工具）。依赖：本批 T1-T4 落地+实播验证后，按实际调参需求评估。

## Deferred from /autoplan 2026-12-10 — 长直播不重启四层方案批次

1. **C 层热重建（数据门控）**（P2, M）——persistent 且 B 层维护无效时立项：帧边界暂停产帧→重建 ModelManager/GazeCorrector（重捕获 graph，eager 兜底在库）+ORT 会话→empty_cache→恢复续产。**前置=实测模型重载+graph 重捕获耗时**（决定蓄能缓冲扩容量与静音窗长度）。依赖：12h 浸泡数据（degrade_state=persistent 反复出现即立项）。
2. **F4 微加固：gaze 域守卫回读融合**（P3, S）——_validate_input 两次回读融合为一次 abs().max()（NaN/inf 传播到 max 单同步兼查有限性与值域），省 ~0.5-1ms/帧常量开销。依赖：本批实施后按 gen 基线收益评估。

## Deferred Items from /autoplan (2026-12-10) — 长直播残留修复批次（main-autoplan-20261210-170104，审查中）
1. **推理独立 CUDA stream/切片**（P3, L）— T3b 释锁后仍存在 GPU 争抢（串行化靠 `_infer_lock`）；切片/独立 stream 是 M1 欠载的真解。**重启触发器=gen95 每小时漂移率在 T2 修复后不降（≈+4%/h 基线）**，非笼统 persistent 复现。依赖：本批实播漂移数据。
2. **消除级杠杆：预热输出管线/双缓冲交叉激活**（P3, M）— 「每句激活→缓冲归零」的结构性土壤（CEO 发现 1；视线症状已两次复发）。**触发=第三次复发即立项**。上游关联：97% 冷激活源于客户端推送调度（上句播完才推），同条留痕。依赖：实播复发观察。

## Deferred Items from /autoplan (2026-12-15) — RealFace 音画卡顿终局修复批（main run 20261214-134122 系列后续，验收通过后残余）
1. **段切换批0冷启动首帧 60ms 等待窗**（P3, S）——桥接已接管后续帧（fmis=0），仅每次切换首帧 wait p99≈66ms=用户余量内"3-4 次轻微卡顿"。彻底消除需调度器切换路径预热下一段批0（PrefetchLoader 对 47 段调度表的定向预热）；注意调度 tick 在渲染线程帧头，禁同步加载。依赖：若用户对轻微卡顿仍敏感再立项。
2. **诊断探针降档**（P3, S）——`[WaitStall]`（2s 限频）/`[MissOutside]`（25 次限频）/fmiswhy/aund/apb/afifo 已常驻且开销极小；观察 2-4 周无新类别后可将 [WaitStall]/[MissOutside] 打印改 /status 计数（零日志噪声）。依赖：稳定运行期。
3. **REALFACE_AUDIO_BLOCK_MS 默认值评估**（P3, S）——40ms 块实测回调抖动 std 0.14ms（20ms 块 3.4ms），B 轮体感更稳；若长播验证无副作用，默认值切 40 并写入 RUNBOOK。依赖：一次 ≥4h 长播对照。
