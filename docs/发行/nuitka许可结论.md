# Nuitka 许可结论（T0a 第一道门，2026-12-05）

## 结论

**AUTOlive.exe（Nuitka 4.3.5 standalone 编译产物）可随发行包闭源商业分发，无需将 AUTOlive 源码置于 AGPLv3。**

## 依据（所钉版本 Nuitka 4.3.5，runtime312 site-packages 实存许可文本）

| 文本 | 关键条款 | 结论 |
|---|---|---|
| `LICENSE.txt`（AGPLv3 全文） | Nuitka 编译器本体为 AGPLv3 | 编译器工具本体 AGPLv3——**不随包分发**（只随包分发编译产物） |
| `LICENSE-RUNTIME.txt`（Runtime Library Exception 1.0） | §Purpose：允许 "compilation of non-AGPL (including proprietary) Python programs to use ... the header files and runtime libraries covered by this Exception, **without the requirement that the resulting executable or library be licensed under the AGPLv3**" | 编译产物（Target Code=AUTOlive.exe）不受 AGPLv3 约束 |
| `LICENSE-RUNTIME.txt` §49-50 | "This Exception only applies to the *output* of the Compilation Process (the Target Code)" | Exception 覆盖面=产物 exe，清晰无歧义 |
| `NOTICE.txt` | Copyright (c) 2008-2026 Kay Hayen；曾 Apache 2.0 → relicense AGPLv3+proprietary | 署名义务来源 |

## 裁决规则（按 T0a 定义）

- **本结论=「只需随附许可文本」分支**：AUTOlive.exe 随包分发合法，义务=licenses/ 目录附带 Nuitka 三份许可文本（LICENSE.txt/LICENSE-RUNTIME.txt/NOTICE.txt，T5 落地）。
- **强制回退 PyInstaller 的触发条件**（未来）：①Nuitka 大版本变更且 Runtime Library Exception 被移除/收紧；②发行包需要分发 Nuitka 编译器本体（当前路线不含）；③随包含 Nuitka 插件的 AGPL 部分且 Exception 不覆盖。三者任一出现→重开 T0a。
- **PyInstaller 降级预案保留**（风险节）：MIT 许可无此风险面，但当前结论下无需启用。

## 参数化面 spike（骨架级验证）

frozen 语义不依赖 Nuitka 专有特性：
- `frontend/config/paths.py:22` frozen 判定=`__compiled__ in globals() or getattr(sys, "frozen", False)`——`sys.frozen` 是 PyInstaller/Nuitka 双兼容标记，`__compiled__` 是 Nuitka 专属但被 `or` 兜底
- `webui.py bootstrap_frozen:96` 同款双标记判定
- junction 重建/路径注册中心/解释器候选链全部走文件系统与注册中心，与编译器无关
- **骨架结论**：换 PyInstaller 只需 build_frontend.py 换编译命令（`--standalone` 语义等价）+`__compiled__` 判定侧无碍（`sys.frozen` 兜底），参数化面可替换性成立，spike 通过。

## 附带义务（进 T5 清单）

1. licenses/ 目录附 Nuitka LICENSE.txt + LICENSE-RUNTIME.txt + NOTICE.txt 三份全文
2. About/关于页署名 "Nuitka (c) Kay Hayen" （署名清单已含三项目，增补 Nuitka）
3. 本结论的版本边界：Nuitka 4.3.5 实存文本核验；升级 Nuitka 时重跑本核查
