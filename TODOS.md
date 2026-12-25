# TODOS

（2026-12-21 清空）历史 Deferred Items（2026-12-02 → 12-15 六批次，共 23 条）经用户确认全部解决/不再挂账，本文件清零。清空前快照存于 Captain artifacts（reports/TODOS-snapshot-20261221.md）。

注意：后续 /autoplan 批次的 Eng/CEO 收尾仍会自动向本文件追加 Deferred Items，请勿删除本文件。

## 2026-12-25 手动切换画面独立版块 + 视线修正 off 启动崩溃批（Deferred）

- **fastrag 首启端口竞态**（exit=3 定案，未修）：2026-12-25 09:05 实拍，fastrag 首启（09:04:50 批）uvicorn bind 127.0.0.1:11420 报 winerror 10013（WSAEACCES，非 10048 占用）→ uvicorn sys.exit(3) → 前端「外围程序退出（exit=3）」。与视线修正 off 无关（独立问题，非启动序列连锁）；同日后续重启均正常绑定，自愈。疑因=上一会话 fastrag 孤儿/垂死实例持端口（connect_ex 预检 0.5s 未探活但 bind 被拒）或 Windows 动态端口保留（当日 netsh excludedportrange 不含 11420，重启后可能漂移）。候选修法：_start_fastrag 拉起前按命令行特征清孤儿（stop_fastrag_server 已有能力）+ bind 失败短重试（~3×2s）；或保持现状（自愈型，出现频率低）。
