# -*- coding: UTF-8 -*-
"""发行目录组装脚本（发行改造阶段 E，2026-11-22；发行收尾批次 2026-12-05 T2/T4 改造）。

把 Nuitka 产物（build_nuitka/webui.dist）与运行时资产组装为绿色目录发行包：

    dist/AUTOlive-<VERSION>-portable/
    ├── AUTOlive.exe + Nuitka 依赖（webui.dist 平铺到根）
    ├── ui/  config.example.json  config/  config_templates/
    ├── main.py  utils/  frontend/  danmaku_listener/  webui.py   # 主系统源码
    ├── models/            # 统一模型根（A2 新布局直拷，无 junction）
    │   ├── rvc_assets/    # RVC 训练底模+mute 静音集（2026-12-30 统一模型批次）
    │   └── rvc_cover/     # 翻唱声音模型（原 aicovergen/rvc_models 外部树）
    ├── runtime312/        # 全量解释器（排除 __pycache__）
    ├── apps/              # gpt-sovits + rvc + aicovergen（/XJ 排除 junction；
    │                      #   用户态 logs/自训权重由 prune_apps_user_state 排除）
    └── realface/            # 运行时子集（排除 test_data 1TB / 残留）

关键设计：**发行包不含任何 junction**（zip 无法携带）——junction 清单
（realface/ckpts、apps/gpt-sovits/GPT_SoVITS/pretrained_models、
apps/gpt-sovits/tools/asr/models、
apps/rvc/assets/{hubert,rmvpe,pretrained,pretrained_v2}、apps/rvc/logs/mute、
apps/aicovergen/rvc_models）由 webui.py frozen 引导块首启幂等重建；
注册中心绝对路径解析为第二保障。2026-12-31 起两个历史 junction 退役不再重建
（删除后保持删除）：apps/gpt-sovits/runtime（GSV 解释器链 runtime312 直选）、
apps/aicovergen/mdxnet_models（main.py 直接解析 models/uvr5）。

用法（仓库根）：
    runtime312\\python.exe Scripts\\build_dist.py               # 预检+构建+组装（不含打包）
    runtime312\\python.exe Scripts\\build_dist.py --skip-build   # 复用已有 webui.dist
    runtime312\\python.exe Scripts\\build_dist.py --package      # 打包阶段：清洁度断言→zip→流式切分→逐卷 SHA-256→安装器
    runtime312\\python.exe Scripts\\build_dist.py --zip          # --package 别名（2026-12-05 退役原打包路径）
    runtime312\\python.exe Scripts\\build_dist.py --package --no-installer  # 打包但不构建安装器（4b，2026-12-23）

版本单源：仓库根 VERSION 文件（缺失 fallback "1.0.0"）。
磁盘预检：每阶段入口（组装 main / --package）各查一次，<135GB 早停。
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

def _read_version() -> str:
    """版本单源（2026-12-05 T2）：仓库根 VERSION 文件，缺失/空 fallback 1.0.0。"""
    vf = REPO / "VERSION"
    if vf.is_file():
        v = vf.read_text(encoding="utf-8-sig").strip()
        if v:
            return v
    return "1.0.0"

VERSION = _read_version()
DIST_ROOT = REPO / "dist" / f"AUTOlive-{VERSION}-portable"
NUITKA_DIST = REPO / "build_nuitka" / "webui.dist"

SKIP_BUILD = "--skip-build" in sys.argv
PACKAGE = "--package" in sys.argv or "--zip" in sys.argv  # --zip 别名到 --package（L2 退役）
MAKE_ZIP = False  # 组装 main 不含打包（F2 编排）——打包只走 --package
# 代码保护编译逃生口（2026-12-25 C 项）：开发调试时跳过编译+删源码步骤
SKIP_COMPILE_PROTECT = "--skip-compile-protect" in sys.argv

# 磁盘预检阈值：全程分阶段峰值 ≈110-115G（编译 5.4G → 组装 61G → 冒烟 110G → 打包 110G → 切分 110G），135GB 兜底
DISK_MIN_GB = 135
VOL_SIZE = 8 * 1024**3  # 分卷 8GB（网盘限制可调）
CLEAN_FORBIDDEN = ("config.json", "log", "logs", "data", "cookie", ".nicegui")  # 用户态目录/文件
CLEAN_SUFFIXES = (".bak",)

# 不随包分发的大载荷数据（用户裁决 2026-12-25：不需要分发的数据——
# 每条注明功能后果，装机文档同步；排除只影响交付物副本，不动开发环境）：
# - realface/ckpt_models/WY：WY 角色微调训练产物（权威 ckpt 副本，187MB）
#   ——运行时推理读角色包（models/tuber/<角色>/checkpoint），不读此处；
#   后果=新装机无法"从权威副本恢复 WY 角色包"（tuber/wy 同批排除，用户
#   自训角色后自然有自己的 ckpt_models）
# - realface/pytorch_gaze_redirection/{eyespatch_dataset,img,img1}：视线
#   校正训练数据集（48MB）——运行时 gaze 推理读 realtime_serve/weights/
#   current_model.ckpt（独立随包），训练数据不参与运行
# - models/tuber/wy：默认角色数据包（8.6GB）——后果=新装机无默认数字人角色：
#   realtime_serve 拉起会失败（角色目录不存在），启动链 D-14 降级继续
#   （仅告警不中断），数字人功能待用户自训/部署角色后可用（装机指南已写明）
EXCLUDE_PAYLOAD_DIRS = {
    "realface": ["ckpt_models/WY",
                 "pytorch_gaze_redirection/eyespatch_dataset",
                 "pytorch_gaze_redirection/img",
                 "pytorch_gaze_redirection/img1"],
    "models": ["tuber/wy"],
}

# robocopy 复制清单：(源, 目标, 排除目录, 排除文件)
COPY_ITEMS = [
    ("runtime312", "runtime312", ["__pycache__"], ["*.bak"]),
    ("apps", "apps", ["__pycache__"], ["*.bak"]),
    # realface 运行时子集：test_data 1TB / 训练残留 / junction(ckpts, /XJ) 排除
    #   + 大载荷数据（EXCLUDE_PAYLOAD_DIRS，单点名单）
    ("realface", "realface",
     ["test_data", "__pycache__", "logs", "train_progress", "ckpts",
      *EXCLUDE_PAYLOAD_DIRS["realface"]], ["*.bak"]),
    # models 大载荷数据（tuber/wy 默认角色包——见 EXCLUDE_PAYLOAD_DIRS）
    ("models", "models", ["__pycache__", *EXCLUDE_PAYLOAD_DIRS["models"]], ["*.bak"]),
    ("frontend", "frontend", ["__pycache__"], ["*.bak"]),
    ("utils", "utils", ["__pycache__"], ["*.bak"]),
    ("danmaku_listener", "danmaku_listener", ["__pycache__"], ["*.bak"]),
]
# 根级平铺文件（主系统源码 + 回退保障：runtime312\python.exe webui.py 仍可用）
ROOT_FILES = ["main.py", "webui.py", "config.example.json",
              "Scripts/autolive_entry.py",  # NiceGUI script mode 重执行入口
              "Scripts/migrate_edtalk_to_realface.py",  # 机构包升级迁移（Eng F14：升级文档引用的脚本必须在包内）
              "Scripts/installer/init_shortcuts.ps1",  # ④安装器化 4a：桌面/开始菜单/诊断模式快捷方式初始化（幂等）
              "Scripts/installer/diagnostic_mode.bat",  # ④安装器化 4a：诊断模式启动器（捆绑 runtime/ffmpeg 环境准备 + 源码链回退）
              "Scripts/installer/MicrosoftEdgeWebview2Setup.exe",  # ④安装器化 4a：WebView2 Evergreen Bootstrapper 随包（微软官方再分发，SHA 见 licenses/NOTICE）
              ]
# config/ 运行时目录随包（2026-12-05 ENG-native H1）：utils/config.py:116 启动加载
# config/base.json+platforms/*，GSV 托管默认 -c 指 config/tts_infer_probe.yaml——
# 缺目录=多文件配置静默降级+GSV 拉起即死
ROOT_DIRS = ["config_templates", "config", "licenses"]

# --------------------------------------------------------------- 代码保护编译面 --
# C 项（2026-12-25 用户裁决：目标=代码保护）：暂存副本内 realface 代码以
# Nuitka --module 编译为 .pyd（机器码级保护）后删除源码——开发环境不动。
# 目标=真机试验通过集（D:\AI\_compile_trial 冒烟：serve 25fps /status=200、
# gaze CUDA graph、camera_daemon 持环、fastrag server /docs=200、全 realface
# 零 .py 下九包导入全通；-c 双入口见 utils/realface_realtime/runtime.py）。
# 元组形态：(相对 realface 目标, --include-package 参数或 None=单文件)。
# 训练驱动面（2026-12-25 训练侧批次，用户批准口径"逐脚本入口重构=main(argv)+
# 保留 __main__ 直跑"）：训练页/素材发布链按文件路径拉起的全部脚本已逐脚本
# 入口重构（入口统一 main(argv=None)），随本名单编译——拉起双入口见
# utils/realface_realtime/runtime.py（training_launch_cmd，编译态 -c 直调
# main() / 开发态按文件路径源码执行）。残留源码（如实口径，装机指南同步）：
# train/ 支撑包（trainer_audio2mouth 等被 import 的模块，非按路径拉起）与
# datasets 包仍为源码——训练逻辑本体（fine_tune 包+networks 包）已编译。
# 扫包防护（2026-12-28 AUTO-19）：编译前 _guard_py_named_dirs 清 *.py 名目录——
# 空=警告+跳过（上游训练脚手架残留如 log/eval/eval_main.py，git 不跟踪空目录，
# 部署检出复现 → Nuitka 扫包误当 .py 文件 FATAL "can't open file"）；非空=硬失败。
# 防漂移守卫（2026-12-28 AUTO-20）：guard_protect_list_coverage 在组装前静态
# 断言保护 top 下每个 .py 都被名单覆盖（整包条目/逐文件/登记残留）——往保护
# 目录加新 .py 不同步名单（#39 式遗漏）在编译/校验前即红。
COMPILE_PROTECT = [
    ("realtime_serve", "realtime_serve"),
    ("networks", "networks"),
    ("pytorch_gaze_redirection", "pytorch_gaze_redirection"),
    ("audio.py", None),
    ("hparams.py", None),
    ("demo_EDTalk_A.py", None),
    # fine_tune：--include-package 对此包定位失败（Nuitka，2026-12-25 真机
    # 两次复现）——逐文件编译；空 __init__.py 删除后按命名空间包导入（已验证）
    ("fine_tune/dataset.py", None),
    ("fine_tune/trainer_fine_tune.py", None),
    ("fine_tune/vgg19.py", None),
    # fastrag-python（B 项定性=运行时被调用：知识库服务启动物即此目录源码，
    # 必须随包；一并编译。目录名含连字符不可 import，逐文件方案）
    ("fastrag/fastrag-python/server.py", None),
    ("fastrag/fastrag-python/config.py", None),
    ("fastrag/fastrag-python/config_override.py", None),
    ("fastrag/fastrag-python/fastrag_native.py", None),
    ("fastrag/fastrag-python/query.py", None),
    ("fastrag/fastrag-python/build_index_native.py", None),
    ("fastrag/fastrag-python/api_client.py", None),
    # ---- 训练驱动面（训练页 4 阶段 + run_preprocess 11 子步 + 素材发布链 3 拉起）----
    ("ckpt_paths.py", None),  # 底模 ckpt 命名解析（模型改名批：新名优先/旧名回退）
    ("train_fine_tune.py", None),  # 阶段 2 底模微调（入口 main=argparse+GPU 分发）
    ("tools/eval_finetune.py", None),  # 阶段 3 评估
    ("train/train_audio2mouth.py", None),  # 阶段 4 口型微调（内部训练循环=train_worker）
    # 一键预处理编排 + 11 子步脚本（run_preprocess 以子进程按路径拉起子脚本，
    # 编译态经其内部 launch_step_cmd 双入口 -c 直调）
    ("data_preprocess/data_preprocess_for_train/run_preprocess.py", None),
    ("data_preprocess/data_preprocess_for_train/crop_video_HDTF.py", None),
    ("data_preprocess/data_preprocess_for_train/split_HDTF_video.py", None),
    ("data_preprocess/data_preprocess_for_train/split_HDTF_audio.py", None),
    ("data_preprocess/data_preprocess_for_train/prepare_lmdb.py", None),
    ("data_preprocess/data_preprocess_for_train/get_mel.py", None),
    ("data_preprocess/data_preprocess_for_train/extract_lmdk.py", None),
    ("data_preprocess/data_preprocess_for_train/extract_bbox.py", None),
    ("data_preprocess/data_preprocess_for_train/extract_lip_pose_features.py", None),
    ("data_preprocess/data_preprocess_for_train/prepare_feature_lmdb.py", None),
    ("data_preprocess/data_preprocess_for_train/crop_head_video.py", None),
    ("data_preprocess/data_preprocess_for_train/mark_occlusion.py", None),
    ("data_preprocess/data_preprocess_for_train/prepare_gaze_data.py", None),
    # 2026-12-28 #39 遗漏修复（AUTO-20）：AUTO-18 硬件自适应调度新增脚本漏入名单
    # （run_preprocess import hw_profile；S3FD 批量前向 s3fd_batch 被 crop_head_video/
    # extract_bbox import）→ 暂存残留 → assemble 校验 FAIL；防漂移守卫同类遗漏前置红
    ("data_preprocess/data_preprocess_for_train/hw_profile.py", None),
    ("data_preprocess/data_preprocess_for_train/s3fd_batch.py", None),
]

# 整目录零残留断言覆盖的保护 top（2026-12-25 C 项，AUTO-20 单点化：validate 的
# 反向断言与防漂移守卫共用本元组，防两处口径漂移）。
PROTECTED_TOPS = (
    "realtime_serve",
    "networks",
    "pytorch_gaze_redirection",
    "fine_tune",
    "fastrag/fastrag-python",
    "data_preprocess/data_preprocess_for_train",
)

# 保护 top 内的登记合法残留（AUTO-20）：.py 不入编译名单但允许存在于保护 top
# 下（键=realface 相对路径，值=登记理由）。新增残留必须在此登记，否则防漂移
# 守卫红。当前为空——train/ 支撑包与 datasets 包的登记残留口径在保护 top 之外
# （见名单注记），不落入守卫面；空 __init__.py 不属残留（#31 口径=删后按命名
# 空间包导入，已真机验证）。
_PROTECT_TOP_RESIDUALS: dict = {}


def _guard_py_named_dirs(stage_realface: Path) -> None:
    """*.py 名目录防护（2026-12-28 AUTO-19，1.3.0 打包 FAIL 根因）。

    部署检出曾出现空目录 realface/pytorch_gaze_redirection/log/eval/eval_main.py
    （上游训练脚手架残留；git 不跟踪空目录，开发树无感、检出复现），Nuitka
    --include-package 扫包时把该 *.py 名目录当 Python 文件尝试打开 → FATAL
    "can't open file" rc=2。语义分级：
    - 空 .py 名目录 = 警告 + 跳过清理（组装继续，非 FATAL）；
    - 非空 .py 名目录 = 硬失败（内容未知，不可静默吞），原样保留待人工裁决；
    - 真编译失败（rc!=0）硬失败语义不变（见 compile_protected_sources）。
    """
    if not stage_realface.is_dir():
        return
    hits = sorted(p for p in stage_realface.rglob("*")
                  if p.is_dir() and p.name.lower().endswith(".py"))
    for d in hits:
        rel = d.relative_to(stage_realface)
        if any(d.iterdir()):
            print(f"[compile-protect][FAIL] .py 名目录非空: {rel}"
                  f"（内容未知，不可静默吞；删除或改名后重跑）")
            sys.exit(1)
        print(f"[compile-protect][WARN] 空 .py 名目录已跳过: {rel}"
              f"（上游残留，git 不跟踪空目录；Nuitka 扫包会误当 .py 文件 FATAL）")
        shutil.rmtree(d)


def guard_protect_list_coverage(source_root: Path = None) -> list:
    """编译保护面名单防漂移守卫（2026-12-28 AUTO-20）。

    背景：#39 往保护目录加新 .py（hw_profile.py/s3fd_batch.py）未同步
    COMPILE_PROTECT → 暂存残留 → assemble 末段校验 FAIL（保护面完整性断言
    兜住了，但发现晚于编译）。本守卫对源码树静态断言：PROTECTED_TOPS 每个
    top 下的每个 .py 都被名单覆盖（整包条目 / 逐文件条目 / 登记残留），
    新文件进保护目录不更新名单 → 红（编译/暂存前 fail fast）。

    gitignore 本地目录（fine_tune/networks/fastrag 等）未检出的 top 跳过——
    打包机（部署检出）这些目录在位，守卫在真构建处生效。
    """
    repo = Path(source_root or REPO)
    root = repo / "realface"
    rels = dict(COMPILE_PROTECT)
    listed_files = {f"realface/{rel}" for rel, _pkg in COMPILE_PROTECT}
    problems = []
    for top in PROTECTED_TOPS:
        top_dir = root / top
        if not top_dir.is_dir():
            print(f"[protect-guard][SKIP] realface/{top} 未检出（gitignore 本地目录），跳过")
            continue
        if rels.get(top):  # 整包条目（rel==top 且 pkg 非空）→ --include-package 编译全目录
            continue
        for p in sorted(top_dir.rglob("*.py")):
            rel = p.relative_to(repo).as_posix()
            if rel in listed_files or rel in _PROTECT_TOP_RESIDUALS:
                continue
            problems.append(
                f"保护 top realface/{top} 下未入编译名单的 .py: {rel}"
                f"（进保护目录必同步 COMPILE_PROTECT 或登记 _PROTECT_TOP_RESIDUALS）")
    return problems


def compile_protected_sources(stage_realface: Path, interpreter: Path) -> None:
    """暂存 realface 代码保护编译：Nuitka --module 编译为 .pyd + 删源码。

    每个目标在其所在目录内编译（.pyd 落目标同级——运行拉起 cwd=realface_dir/
    fastrag-python，sys.path 首位即命中）；产物随包、开发环境不动。
    编译前先跑 *.py 名目录防护（_guard_py_named_dirs：空=警告+跳过，非空=硬失败）。
    编译失败=硬失败（保护面残缺不可静默发行；逃生口=--skip-compile-protect）。
    """
    _guard_py_named_dirs(stage_realface)
    for rel, pkg in COMPILE_PROTECT:
        target = stage_realface / rel
        if not target.exists():
            print(f"[compile-protect][FAIL] 目标缺失: realface/{rel}（源码树不完整？）")
            sys.exit(1)
        cmd = [str(interpreter), "-m", "nuitka", "--module"]
        if pkg:
            cmd.append(f"--include-package={pkg}")
        cmd += ["--nofollow-imports", f"--output-dir={target.parent}",
                "--remove-output", str(target)]
        r = subprocess.run(cmd, cwd=str(target.parent))
        if r.returncode != 0:
            print(f"[compile-protect][FAIL] realface/{rel} 编译失败 rc={r.returncode}")
            sys.exit(1)
        # 删源码：目录=删全部 .py（数据文件保留，如 noice.wav/weights/）；
        # 单文件=删 .py 本体；.pyi 签名存根一并清（泄露函数签名面）
        if target.is_dir():
            for p in target.rglob("*.py"):
                p.unlink()
        else:
            target.unlink()
        for p in target.parent.glob("*.pyi"):
            p.unlink()
        print(f"[compile-protect] realface/{rel} -> .pyd（暂存源码已移除）")  # licenses/=随附许可义务（T5）


def robocopy(src: Path, dst: Path, exclude_dirs=None) -> int:
    """robocopy /E /XJ 复制；返回码 0-7 视为成功（1=有新文件）。

    /XD ".git"：全局排除（2026-12-10 冒烟批发现——模型 checkpoint 自带 .git
    pack 只读文件被整目录带入 dist，既增重又炸 rmtree 重建）。"""
    cmd = ["robocopy", str(src), str(dst), "/E", "/XJ", "/MT:16",
           "/NFL", "/NDL", "/NJH", "/NJS", "/NP", "/R:2", "/W:5",
           "/XD", ".git"]
    for d in (exclude_dirs or []):
        cmd += ["/XD", str(src / d)]
    cmd += ["/XF", "*.bak"]  # 开发残留备份文件一律不进包（T4 清洁度）
    print(f"[copy] {src.name} -> {dst}")
    return subprocess.run(cmd).returncode


def disk_guard(stage: str) -> None:
    """磁盘预检（2026-12-05 T2/DL4+ENG-native M1 每阶段入口）：可用空间 <135GB 早停。

    135GB=全程分阶段峰值口径（编译 5.4G → 组装 61G → 冒烟 110G → 打包 110G → 切分 110G）。
    """
    free = shutil.disk_usage(REPO).free
    gb = free / 1024**3
    if gb < DISK_MIN_GB:
        print(f"[disk][FAIL] {stage}：{REPO} 所在盘可用 {gb:.0f}G < {DISK_MIN_GB}G 阈值。")
        print("[disk] 清理路径：删 build_nuitka/（≈5.4G）、dist/（≈55G）、"
              "*.zip 与 *.part*（≈55G）、或换盘组装（-C 指定其他工作目录）。")
        sys.exit(1)
    print(f"[disk][OK] {stage}: {gb:.0f}G 可用 >= {DISK_MIN_GB}G")


def check_dist_cleanliness() -> None:
    """--package 入口 fail-closed 清洁度断言（2026-12-05 ENG-native H3）。

    用户态产物（冒烟/手工启动遗留）混入 dist 会被原样压入交付物——出现即拒绝打包。"""
    problems = []
    if not DIST_ROOT.is_dir():
        print(f"[package][FAIL] dist 缺失: {DIST_ROOT}（先跑组装 main）")
        sys.exit(1)
    for name in CLEAN_FORBIDDEN:
        p = DIST_ROOT / name
        if p.exists():
            problems.append(f"用户态{'目录' if p.is_dir() else '文件'}: {p.relative_to(DIST_ROOT)}")
    for p in DIST_ROOT.rglob("*"):
        if p.is_file() and p.suffix in CLEAN_SUFFIXES:
            problems.append(f"备份残留: {p.relative_to(DIST_ROOT)}")
    # 自训声音模型文件级排除反向断言（ENG-native H2）：models/rvc 内不得有 .pth/.index
    rvc_dir = DIST_ROOT / "models" / "rvc"
    if rvc_dir.is_dir():
        for p in rvc_dir.rglob("*"):
            if p.is_file() and p.suffix in (".pth", ".index"):
                problems.append(f"自训声音模型泄漏: {p.relative_to(DIST_ROOT)}")
    if problems:
        print("[package][FAIL] 清洁度断言未通过（用户态产物混入 dist）：")
        for x in problems:
            print(f"  - {x}")
        print("[package] 清理路径：删除上列 dist 内条目后重跑 --package；"
              "冒烟一律在 dist 的拷贝上做，不在原位跑。")
        sys.exit(1)
    print("[package][OK] 清洁度断言通过")


def trim_selftrained_rvc() -> None:
    """models/rvc 自训声音模型文件级排除（ENG-native H2）：仅该子树删 .pth/.index，
    保留目录骨架与 README；官方底模（hubert/rmvpe）在 apps/rvc/assets 随 apps 走。"""
    rvc_src = REPO / "models" / "rvc"
    rvc_dst = DIST_ROOT / "models" / "rvc"
    if not rvc_dst.is_dir():
        return
    removed = 0
    for p in rvc_dst.rglob("*"):
        if p.is_file() and p.suffix in (".pth", ".index"):
            p.unlink()
            removed += 1
    print(f"[trim] models/rvc 自训模型文件排除 x{removed}（官方底模随 apps/rvc/assets）")


def prune_unused_strict_packages() -> list:
    """运行时净化（④安装器化 4a + 许可裁决①随批卫生动作，2026-12-23）。

    裁剪 runtime312 全量安装里 AUTOlive 零引用的 strict 许可包（GPL/AGPL/LGPL，
    data/license_audit.json strict=true，27 个）与 UNKNOWN 许可包（7 个）——
    **只动 DIST_ROOT 副本，绝不触碰仓库 runtime312 开发环境**。
    依据：data/license_audit.json + 全量 import 复核（AUTO-7，2026-12-22：
    frontend/utils/danmaku_listener/main.py/webui.py 对这些包 import 计数全 0；
    唯一 PyQt5 引用在 apps/gpt-sovits 自带 GUI，hosted 模式不调用——裁剪后 GSV
    自带 GUI 不可手动启动，hosted 推理链不受影响）。
    效果：交付包内 GPL/AGPL/LGPL 义务载体清零（AUTOlive 自身 GPLv3 除外），
    减体积/杀软误报面；将来某包被真实依赖时从本清单回查并补依赖声明。
    """
    audit = REPO / "data" / "license_audit.json"
    if not audit.is_file():
        print("[prune][SKIP] data/license_audit.json 缺失")
        return []
    rows = json.loads(audit.read_text(encoding="utf-8"))["rows"]
    names = sorted({r["name"] for r in rows
                    if r.get("strict") or r.get("license") == "UNKNOWN"})
    # 动态分发保留名单（PR #12 R1 审查修复）：静态 import 面审计漏掉运行期字符串
    # 分发的 provider——argos 离线翻译由 utils/my_translate.py:107 按 provider 字符串
    # 分发到 utils/translate_argos.py:28 延迟 import argostranslate.translate，装了
    # 语言包的机器裁掉即离线翻译直接 import 失败。argostranslate 实际 MIT
    # （audit UNKNOWN 系元数据缺失）。裁剪清单=许可分类 − 本保留名单，新增运行期
    # 分发依赖时必须先在此登记。
    #
    # 2026-12-31 装机三连修：apps/ 内工程（rvc/gpt-sovits/aicovergen）在本
    # runtime 托管运行，其依赖不经 frontend/utils 的 import 面审计（本次审计
    # 盲区即源于此），惰性/传递依赖裁掉后装机直接崩。以下三条均有 traceback
    # 或 import 探针实证：
    # - soxr（LGPL-2.1）：librosa.resample 默认重采样后端，librosa/core/audio.py:15
    #   惰性 import——RVC preprocess.py:72 在 1.3.x 装机实报 ModuleNotFoundError。
    # - praat_parselmouth（GPLv3，模块名 parselmouth）：RVC f0 提取与
    #   infer/modules/vc 相关链、aicovergen main/vc_infer_pipeline 均 import。
    # - ffmpeg_python（audit UNKNOWN；上游 kkroening/ffmpeg-python 声明 Apache-2.0）：
    #   apps/gpt-sovits（my_utils 等）与 apps/rvc infer/modules/vc/modules.py
    #   模块级 `import ffmpeg`——变声入口必经（注释久有"不得裁剪"却从未入
    #   keep 名单，本条为兑现）。
    # 另：strict 裁剪后必须跑 verify_dist_runtime()（dist 真环境探针）——
    # 静态审计对惰性加载永远是漏网之眼。
    KEEP_PACKAGES = frozenset({
        "argostranslate", "soxr", "praat_parselmouth", "ffmpeg_python",
        # frozendict（LGPL-3.0，2026-12-31 训练声音修复批次）：einx 硬依赖——
        # GSV v2ProPlus 语义提取链 3-get-semantic.py → f5_tts/model/backbones/
        # dit.py → x_transformers → einx → frozendict；1.3.2 装机实报
        # ModuleNotFoundError: frozendict（训练声音 GSV 管线必经，traceback
        # 已在打包环境复现实证）。
        "frozendict",
    })
    names = [n for n in names if n not in KEEP_PACKAGES]
    # 模块目录别名（pip 名 ≠ import 目录名的包，1.2.0 裁剪实测残留发现）：pip 安装
    # 目录名与 import 名不一致时，仅按 pip 名裁剪会留下裸模块目录。实测残留：
    # bilibili_api_python→bilibili_api、pymupdf→fitz、ultralytics_thop→thop。
    # 注意 ffmpeg_python→ffmpeg **不得裁剪**（PR #14 R1 审查）：apps/gpt-sovits
    # （TTS.py/my_utils.py/uvr5）与 apps/rvc（audio.py）在 runtime312 内托管运行，
    # 均 `import ffmpeg`——别名只用于"确认归属"，归属确认后仍属 apps 依赖的保留。
    module_aliases = {
        "bilibili_api_python": ["bilibili_api"],
        "pymupdf": ["fitz"],
        "ultralytics_thop": ["thop"],
    }
    site = DIST_ROOT / "runtime312" / "Lib" / "site-packages"
    if not site.is_dir():
        print("[prune][SKIP] dist 内无 runtime312 site-packages（--skip-build 布局变更?）")
        return []
    # 精确名匹配（防误删）：pip 名/下划线名/连字符名三形态 + 对应 dist-info
    # （dist-info 形如 <name>-<version>.dist-info，按 form+'-' 前缀匹配——
    # 绝不做裸前缀匹配：audit 里 "h" 脏名若裸前缀匹配会误删 huggingface_hub）
    forms = {n.lower() for n in names}
    for aliases in module_aliases.values():
        forms |= {a.lower() for a in aliases}
    forms |= {n.replace("-", "_") for n in forms} | {n.replace("_", "-") for n in forms}
    pruned = []
    for p in list(site.iterdir()):
        low = p.name.lower()
        stem, dot, ext = low.partition(".dist-info")
        if dot:
            hit = any(stem.startswith(f + "-") for f in forms)
        else:
            hit = stem in forms
        if hit and (p.is_dir() or p.is_file()):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
            pruned.append(p.name)
    if pruned:
        print(f"[prune][OK] 裁剪 strict/UNKNOWN 未使用包 x{len(pruned)}（仅 dist 副本）: "
              + ", ".join(sorted(pruned)[:40]))
    else:
        print("[prune][WARN] 无匹配裁剪项——核对 audit json 与 site-packages 布局")
    return sorted(pruned)


def prune_apps_user_state(dist_root: Path = None) -> list:
    """apps 用户态/开发态产物排除（2026-12-30 训练声音修复批次）。

    背景：1.3.1 发行包实测混入开发机训练数据（apps/gpt-sovits/logs 6.6GB、
    apps/rvc/logs/rvc_e2e 等），同时 apps/rvc 训练底模（hubert/rmvpe/
    pretrained*/）与 logs/mute 因 junction（robocopy /XJ 不跟随）整目录缺失
    ——"该进的没进、该排的没排"。两类一并治理：
    - 排除（用户态/开发态，训练产物与输出缓存）：apps 下各 logs（mute 除外
      ——mute 已物理收敛到 models/rvc_assets/mute，随 models 走）、
      gpt-sovits hf_download/tf_download 缓存、aicovergen song_output、
      apps/rvc/assets/{weights,indices} 自训模型文件（保留空目录骨架，
      首训/变声进程按 .env 相对路径写入）。
    - rvc_assets 底模实体在 models/rvc_assets（随 COPY_ITEMS models 整目录
      进包），发行包内经首启 junction 重建回指（webui._ensure_junctions）。
    """
    root = dist_root or DIST_ROOT
    removed = []

    def rmtree(rel):
        p = root / rel
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
            removed.append(rel)

    def clear_keep_dir(rel):
        """清空内容、保留目录骨架（运行时按相对路径写入的目录）。

        2026-12-31 修复：目录在开发树不存在（.pth/.index 不进 git，git 不跟踪
        空目录）时 robocopy 不会凭空创建，原实现"not is_dir: return"静默跳过
        ——发行包内 apps/rvc/assets/weights 整目录缺失，RVC train.py 终态
        torch.save("assets/weights/...") 装机实报"Parent directory does not
        exist"。此处改为主动补建骨架目录。"""
        p = root / rel
        if not p.is_dir():
            p.mkdir(parents=True, exist_ok=True)
            removed.append(rel + "（补建骨架）")
            return
        for child in p.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
        removed.append(rel + "/*（保留目录）")

    rmtree("apps/rvc/logs")            # mute 不在 apps（junction /XJ 未复制）；其余=开发训练数据
    rmtree("apps/gpt-sovits/logs")     # GSV 训练中间产物（1.3.1 实测混入 6.6GB）
    # 训练产物目录（训练后自动创建，2026-12-31 用户裁决：不随分发打包）
    rmtree("apps/gpt-sovits/GPT_weights_v2ProPlus")
    rmtree("apps/gpt-sovits/SoVITS_weights_v2ProPlus")
    rmtree("apps/gpt-sovits/hf_download")
    rmtree("apps/gpt-sovits/tf_download")
    rmtree("apps/aicovergen/song_output")
    clear_keep_dir("apps/rvc/assets/weights")   # 自训变声权重（用户态，ENG-native H2 同口径）
    clear_keep_dir("apps/rvc/assets/indices")   # 自训特征索引
    rmtree("apps/rvc/opt")
    # 翻唱共享目录内运行时硬链副本（cover_worker autolive_*，用户态）
    cover = root / "models" / "rvc_cover"
    if cover.is_dir():
        for child in list(cover.iterdir()):
            if child.name.startswith("autolive_"):
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed.append(f"models/rvc_cover/{child.name}")
    if removed:
        print(f"[prune-apps] 用户态/开发态产物排除 x{len(removed)}: " + ", ".join(removed))
    return removed


def verify_dist_runtime(dist_root: Path = None) -> None:
    """dist 真环境运行时探针（2026-12-31，装机三连修随批根治项）。

    背景：strict/UNKNOWN 许可裁剪基于"import 计数审计"，对惰性/传递依赖
    （librosa.resample→soxr 这类）永远看不见——dev 全量在位开发无感，装机
    即 ModuleNotFoundError（1.3.x 实报三例：soxr/parselmouth/ffmpeg）。
    本探针用 dist 自己的 runtime312 把关键链真跑一遍，任何失败构建即红：
    - librosa.resample：soxr 惰性链（resample 真调用，非 import 面）
    - RVC 三件套：preprocess/extract_f0_rmvpe（parselmouth）/vc.modules（ffmpeg）
    - funasr AutoModel 注册链 + faster_whisper（zh/yue 与 en/ja/ko ASR）
    - aicovergen：mdx + vc_infer_pipeline（parselmouth 链）
    修复路径：把缺失包加入 prune_unused_strict_packages 的 KEEP_PACKAGES
    （附证据注释）后重建。"""
    py = (dist_root or DIST_ROOT) / "runtime312" / "python.exe"
    if not py.is_file():
        print("[verify-runtime][SKIP] dist 内无 runtime312（--skip-build 布局变更?）")
        return
    probes = [
        ("librosa.resample（soxr 惰性链）",
         None,
         "import numpy, librosa\n"
         "librosa.resample(numpy.zeros(16000, 'float32'), orig_sr=16000, target_sr=16000 * 5 // 2)"),
        ("RVC 依赖链（parselmouth+ffmpeg+faiss）",
         "apps/rvc",
         "import parselmouth, ffmpeg, soundfile, faiss\n"
         "import infer.lib.rmvpe"),
        ("GSV ASR 标注链（funasr+faster_whisper）",
         None,
         "import funasr, funasr.auto.auto_model, faster_whisper"),
        ("GSV 语义提取链（f5_tts→x_transformers→einx→frozendict）",
         None,
         "import frozendict, einx, x_transformers"),
        ("AICoverGen 翻唱链（parselmouth）",
         "apps/aicovergen/src",
         "import mdx, vc_infer_pipeline"),
    ]
    failures = []
    for label, cwd_rel, code in probes:
        cwd = (dist_root or DIST_ROOT) / cwd_rel if cwd_rel else None
        r = subprocess.run(
            [str(py), "-c", code], cwd=str(cwd) if cwd else None,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=600, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            failures.append((label, r.stderr or r.stdout or f"rc={r.returncode}"))
            print(f"[verify-runtime][FAIL] {label}（rc={r.returncode}）")
            for line in (r.stderr or r.stdout).splitlines():
                if "ModuleNotFoundError" in line or "ImportError" in line:
                    print("    " + line.strip())
        else:
            print(f"[verify-runtime][OK] {label}")
    if failures:
        print("\n[verify-runtime] dist 运行时依赖缺失，构建拒绝发行。")
        print("[verify-runtime] 处置：将缺失包加入 prune_unused_strict_packages 的 "
              "KEEP_PACKAGES（附 traceback 证据注释），重建。")
        for label, _err in failures:
            print(f"  ✗ {label}")
        sys.exit(1)
    print("[verify-runtime][OK] 训练/变声/翻唱/ASR 四链 dist 真环境导入全通")


def assemble() -> None:
    if DIST_ROOT.exists():
        print(f"[assemble] 目标已存在，清空重建: {DIST_ROOT}")
        shutil.rmtree(DIST_ROOT)
    DIST_ROOT.mkdir(parents=True)

    # 1) Nuitka 产物平铺
    if not (NUITKA_DIST / "AUTOlive.exe").exists():
        print(f"[assemble][FAIL] Nuitka 产物缺失: {NUITKA_DIST / 'AUTOlive.exe'}\n"
              f"先执行 Scripts\\build_frontend.py，或加 --skip-build 前先构建")
        sys.exit(1)
    rc = robocopy(NUITKA_DIST, DIST_ROOT, ["__pycache__"])
    if rc > 7:
        print(f"[assemble][FAIL] webui.dist 平铺失败 rc={rc}")
        sys.exit(rc)

    # 2) 大资产 + 源码目录
    guard_problems = guard_protect_list_coverage()
    if guard_problems:
        print("[protect-guard][FAIL] 编译保护面名单防漂移守卫未通过：")
        for p in guard_problems:
            print("  - " + p)
        sys.exit(1)
    for src, dst, excl, _ in COPY_ITEMS:
        rc = robocopy(REPO / src, DIST_ROOT / dst, excl)
        if rc > 7:
            print(f"[assemble][FAIL] {src} 复制失败 rc={rc}")
            sys.exit(rc)

    # 2.1) apps 用户态/开发态产物排除（2026-12-30 训练声音修复批次）
    prune_apps_user_state()

    # 2.2) dist 真环境运行时探针（2026-12-31 装机三连修随批）：strict/UNKNOWN
    # 裁剪对惰性加载传递依赖（soxr 类）静态审计永远看不见——装机才炸。
    # 这里用 dist 自己的 runtime312 跑训练/变声/翻唱/ASR 关键链 import+调用，
    # 任一失败即构建硬失败（fail-closed）。
    verify_dist_runtime()

    # 2.5) 代码保护编译（2026-12-25 C 项：用户裁决目标=代码保护）——
    # 暂存副本 realface 代码 Nuitka 编译+删源码；开发环境不动
    if SKIP_COMPILE_PROTECT:
        print("[compile-protect][SKIP] --skip-compile-protect：realface 保留源码（开发/调试口径）")
    else:
        compile_protected_sources(DIST_ROOT / "realface",
                                  REPO / "runtime312" / "python.exe")

    # 3) 根级文件 / 目录（源路径含子目录时按 basename 平铺到 dist 根）
    for f in ROOT_FILES:
        src = REPO / f
        if src.exists():
            shutil.copy2(src, DIST_ROOT / Path(f).name)
    for d in ROOT_DIRS:
        src = REPO / d
        if src.is_dir():
            shutil.copytree(src, DIST_ROOT / d, ignore=shutil.ignore_patterns("__pycache__"))

    # 4) 自训声音模型排除 + 运行时净化 + 校验 + MANIFEST
    trim_selftrained_rvc()
    pruned_pkgs = prune_unused_strict_packages()
    problems = validate()
    write_manifest(pruned_runtime_packages=pruned_pkgs)
    if problems:
        print("[assemble][FAIL] 校验未通过：")
        for p in problems:
            print("  - " + p)
        sys.exit(1)
    print(f"[assemble][OK] 发行目录就绪: {DIST_ROOT}")


def validate() -> list:
    """结构 + 四链 + config 运行时 + 自训排除反向断言（2026-12-05 T2/ENG-native H1/H2 扩展）。"""
    problems = []
    d = DIST_ROOT

    def need(rel: str, glob_first: str = None):
        p = d / rel
        if not p.exists():
            problems.append(f"缺失: {rel}")
        elif glob_first and not any(p.glob(glob_first)):
            problems.append(f"空目录: {rel}")

    need("AUTOlive.exe")
    need("config.example.json")
    need("logo.ico")  # 2026-12-09 窗口模式：图标三消费单源（ui/ 已随数字人批次退役）
    need("main.py")
    need("frontend", "*.py")
    need("utils", "*.py")
    # ④安装器化 4a：快捷方式初始化 + WebView2 Bootstrapper 随包
    need("init_shortcuts.ps1")
    need("MicrosoftEdgeWebview2Setup.exe")
    # 四链
    need("runtime312", "python.exe")
    need("runtime312", "python312.dll")
    need("apps/gpt-sovits/GPT_SoVITS", "configs")
    need("apps/rvc")
    need("apps/aicovergen")
    if SKIP_COMPILE_PROTECT:
        need("realface/realtime_serve", "*.py")
        need("realface/networks", "*.py")
        need("realface/fastrag")
        # 训练驱动面源码在位（--skip-compile-protect 开发/调试口径）
        need("realface/train_fine_tune.py")
        need("realface/data_preprocess/data_preprocess_for_train/run_preprocess.py")
        need("realface/tools/eval_finetune.py")
        need("realface/train/train_audio2mouth.py")
    else:
        # 代码保护编译面（2026-12-25 C 项 + 训练侧批次）：.pyd 在位 + 源码零残留
        # 反向断言（保护面完整性=发行正确性的一部分；名单单点=COMPILE_PROTECT，
        # 断言直接从名单推导防漂移）。fine_tune 数据文件/weights/noice.wav 等非
        # .py 资产不受影响；train/ 支撑包与 datasets 包为登记残留（见名单注记）。
        for rel, _pkg in COMPILE_PROTECT:
            target = d / "realface" / rel
            if target.is_dir() or target.is_symlink():
                continue  # 目录目标由下方整包零 .py 残留断言覆盖
            need(f"realface/{rel[:-3]}.cp312-win_amd64.pyd")
            if target.exists():
                problems.append(f"编译保护面源码残留: realface/{rel}")
        need("realface/fastrag")
        stubs = [str(p) for p in (d / "realface").rglob("*.pyi")]
        if stubs:
            problems.append(f".pyi 签名存根残留（泄露函数签名面）: {', '.join(stubs[:8])}")
        for top in PROTECTED_TOPS:
            leaked = [str(p) for p in (d / "realface" / top).rglob("*.py")]
            if leaked:
                problems.append(f"编译保护面源码残留: {', '.join(leaked[:8])}")
    # models 统一根（A2 布局；tuber 允许空——M2 裁剪分支合法，manifest 标注 trimmed）
    for sub in ("gpt_sovits", "rvc", "asr", "uvr5", "realface", "tuber",
                "rvc_assets", "rvc_cover", "asr_train"):
        need(f"models/{sub}")
    # RVC 训练底模 + 静音训练集（2026-12-30 训练声音修复批次：junction 外链
    # 曾致 1.3.1 发行包整目录缺失——训练预检"缺失资产"根因；实体在 models/ 随包）
    need("models/rvc_assets/hubert", "hubert_base.pt")
    need("models/rvc_assets/rmvpe", "rmvpe.pt")
    need("models/rvc_assets/pretrained", "D40k.pth")
    need("models/rvc_assets/pretrained_v2", "f0G40k.pth")
    need("models/rvc_assets/pretrained_v2", "f0D40k.pth")
    need("models/rvc_assets/mute/0_gt_wavs", "*.wav")
    need("models/rvc_assets/mute/1_16k_wavs", "*.wav")
    need("models/rvc_assets/mute/3_feature768", "*")
    need("models/rvc_assets/mute/3_feature256", "*")
    # 训练标注 ASR 模型（2026-12-31：junction 外链曾致 1.3.2 发行包整目录缺失，
    # 装机 ASR 标注直接"资产缺失"）——4 个子模型随包，实体在 models/asr_train。
    # 子目录名按关键片段匹配（不带尾部版本数字，防口径漂移）。
    asr_train = d / "models" / "asr_train"
    for frag in ("*paraformer-large*pytorch",
                 "*faster-whisper-large-v3-turbo-ct2*",
                 "*ct-transformer_zh-cn-common-vocab*",
                 "*fsmn_vad_zh-cn-16k-common*"):
        if not (asr_train.is_dir() and any(asr_train.glob(frag))):
            problems.append(f"缺失: models/asr_train/{frag}")
    # junction 目标物理存在（首启重建依赖）
    need("models/realface/Audio2Lip.pt")
    need("models/gpt_sovits/s1v3.ckpt")
    # apps 用户态反向断言（2026-12-30）：开发训练数据不得混入发行包
    for rel in ("apps/rvc/logs", "apps/gpt-sovits/logs", "apps/aicovergen/song_output"):
        if (d / rel).exists():
            problems.append(f"用户态训练数据混入: {rel}")
    for rel in ("apps/rvc/assets/weights", "apps/rvc/assets/indices"):
        p = d / rel
        if p.is_dir() and any(p.iterdir()):
            problems.append(f"自训模型泄漏: {rel}")
    # config/ 运行时目录（ENG-native H1）：启动加载 + GSV 托管 yaml
    need("config/base.json")
    need("config/tts_infer_probe.yaml")
    need("config/platforms", "*")
    # models/rvc 自训排除反向断言（ENG-native H2）在 check_dist_cleanliness 已覆盖组装后域
    for p in problems:
        print(f"  [FAIL] {p}")
    if not problems:
        print("  [OK] 结构/四链/config 校验全部通过")
    return problems


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(64 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_manifest(tuber_trimmed: bool = False, pruned_runtime_packages: list | None = None) -> None:
    """BUILD_MANIFEST.json：版本、来源 commit、体积、文件数、分层 SHA-256、校验时间。

    2026-12-05 T4/ENG-native M3：随包文件路径相对化（source_repo/nuitka_dist 开发机
    绝对路径不进随包文件——完整路径只留构建机侧日志）；+源 commit SHA 与组件版本。
    分层哈希（2026-12-05 用户裁决）：≥10MB 或关键类型逐文件 SHA-256；39 万级小帧图
    （tuber count 序列）只聚合计数/体积——完整性由 zip CRC32+整包/逐卷 SHA-256 承载
    （全量逐文件哈希在该规模下实测 2.5h+，为发版管线的头号耗时项）。
    """
    HASH_MIN_BYTES = 10 * 1024 * 1024
    HASH_EXTS = {".pt", ".ckpt", ".pth", ".yaml", ".yml", ".json", ".exe", ".dll", ".pyd", ".py", ".zip"}
    total, files = 0, 0
    file_hashes = {}
    small_count, small_bytes = 0, 0
    all_files = []
    for root, _, fns in os.walk(DIST_ROOT):
        for fn in fns:
            all_files.append(Path(root) / fn)
    need_hash = []
    for p in all_files:
        try:
            st = p.stat()
        except OSError:
            continue
        files += 1
        total += st.st_size
        if st.st_size >= HASH_MIN_BYTES or p.suffix.lower() in HASH_EXTS:
            need_hash.append(p)
        else:
            small_count += 1
            small_bytes += st.st_size
    for i, p in enumerate(need_hash, 1):
        rel = p.relative_to(DIST_ROOT).as_posix()
        try:
            file_hashes[rel] = _sha256_file(p)
        except OSError as e:
            print(f"[manifest] SHA 跳过 {rel}: {e}")
        if i % 500 == 0:
            print(f"[manifest] 哈希进度 {i}/{len(need_hash)}", flush=(i % 2000 == 0))
    src_commit = ""
    try:
        src_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(REPO),
                                    capture_output=True, text=True).stdout.strip()
    except Exception:
        pass
    manifest = {
        "version": VERSION,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_commit": src_commit,
        "layout": "models/ 统一根 + 首启 junction 重建（zip 无链接）",
        "junctions_first_run": [
            "realface/ckpts -> models/realface",
            "apps/gpt-sovits/GPT_SoVITS/pretrained_models -> models/gpt_sovits",
            "apps/gpt-sovits/tools/asr/models -> models/asr_train",
            "apps/rvc/assets/hubert -> models/rvc_assets/hubert",
            "apps/rvc/assets/rmvpe -> models/rvc_assets/rmvpe",
            "apps/rvc/assets/pretrained -> models/rvc_assets/pretrained",
            "apps/rvc/assets/pretrained_v2 -> models/rvc_assets/pretrained_v2",
            "apps/rvc/logs/mute -> models/rvc_assets/mute",
            "apps/aicovergen/rvc_models -> models/rvc_cover",
        ],
        "tuber_trimmed": tuber_trimmed,
        "pruned_runtime_packages": pruned_runtime_packages or [],
        "total_files": files,
        "total_bytes": total,
        "hash_strategy": {
            "per_file": f">= {HASH_MIN_BYTES // 1024 // 1024}MB 或关键类型（.pt/.ckpt/.pth/.yaml/.json/.exe/.dll/.pyd/.py/.zip）",
            "small_files_agg": {"count": small_count, "bytes": small_bytes,
                                "note": "完整性由 zip CRC32 + 整包/逐卷 SHA-256 承载（装机端 merge_volumes.ps1 校验）"},
        },
        "file_sha256": file_hashes,
        "fallback": "runtime312\\python.exe webui.py",
    }
    out = DIST_ROOT / "BUILD_MANIFEST.json"
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[manifest] {out}（{files} 文件 / {total / 1e9:.2f} GB / 逐文件哈希 {len(file_hashes)} / commit {src_commit[:8] or 'unknown'}）")


def make_zip() -> Path:
    """store 模式打包（大模型不压缩提速）；junction 不可能存在于 dist。"""
    # 显式拼接（2026-11-27 审查修复 #7）：with_suffix 会把版本号尾巴
    # （"…-1.0.0-portable" 的 ".0-portable"）整体当后缀替换掉。
    zpath = DIST_ROOT.parent / (DIST_ROOT.name + ".zip")
    print(f"[zip] {zpath}（STORE 模式）")
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED,
                         allowZip64=True) as zf:
        for root, dirs, fns in os.walk(DIST_ROOT):
            # 目录条目显式写入（2026-12-31 装机修复）：zipfile 只写文件时空目录
            # 全部丢失——apps/rvc/assets/weights 骨架进包即蒸发，装机保存模型
            # "Parent directory does not exist"（1.3.3 实报）。目录条目=
            # 尾部带 "/" 的 ZipInfo，解压即重建空目录。
            dpath = Path(root)
            rel_dir = dpath.relative_to(DIST_ROOT.parent)
            if str(rel_dir) != ".":
                zi = zipfile.ZipInfo(str(rel_dir).replace("\\", "/") + "/")
                zf.writestr(zi, b"")
            for fn in fns:
                p = dpath / fn
                zf.write(p, p.relative_to(DIST_ROOT.parent))
    print(f"[zip][OK] {zpath.stat().st_size / 1e9:.2f} GB")
    return zpath


def split_volumes(zpath: Path) -> list:
    """流式切分（2026-12-05 T4）：边读 zip 边写卷，每卷 SHA-256；返回卷清单。"""
    total = zpath.stat().st_size
    n = (total + VOL_SIZE - 1) // VOL_SIZE
    vols = []
    print(f"[split] {zpath.name} ({total / 1e9:.2f} GB) -> {n} 卷 x {VOL_SIZE / 1024**3:.0f}G")
    with open(zpath, "rb") as f:
        for i in range(n):
            vol = Path(str(zpath) + f".part{i+1:02d}")
            written = 0
            with open(vol, "wb") as out:
                while written < VOL_SIZE:
                    chunk = f.read(min(VOL_SIZE - written, 64 * 1024 * 1024))
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
            vols.append(vol)
            print(f"[split] {vol.name}: {written / 1e9:.2f} GB")
    return vols


def write_volumes_manifest(zpath: Path, vols: list) -> None:
    """volumes manifest：zip 整体 SHA-256 + 每卷 SHA-256（传输损坏定位）。"""
    entries = [{"volume": v.name, "bytes": v.stat().st_size, "sha256": _sha256_file(v)} for v in vols]
    data = {
        "zip": zpath.name,
        "zip_bytes": zpath.stat().st_size,
        "zip_sha256": _sha256_file(zpath),
        "volumes": entries,
        "version": VERSION,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    out = zpath.parent / f"{zpath.stem}.volumes.json"
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[volumes] {out}")


def package() -> None:
    """--package 打包阶段（2026-12-05 T4/CEO-native F2）：清洁度→zip→切分→清单→安装器。"""
    disk_guard("--package")
    check_dist_cleanliness()
    zpath = make_zip()
    vols = split_volumes(zpath)
    write_volumes_manifest(zpath, vols)
    # 切分完成后删除原 zip（分发物=卷+volumes manifest；ENG-native M1：切分期峰值=zip+全量已写卷）
    zpath.unlink()
    # 切分后清理 dist 树与 webui.build（峰值账口径：分发物=卷+volumes manifest，
    # dist 树留着力占 60G；BUILD_MANIFEST 已写入 volumes 流程，装机校验不依赖本地 dist 树）
    shutil.rmtree(DIST_ROOT, ignore_errors=True)
    wb = REPO / "build_nuitka" / "webui.build"
    if wb.exists():
        shutil.rmtree(wb, ignore_errors=True)
        print("[package] webui.build 已清理（增量缓存让位于磁盘空间）")
    # 4b 真安装器（2026-12-23 发行线第二批）：onefile Setup.exe 与分卷同目录分发；
    # 跨卷流式解包在装机端进行（不落合并中间档）。--no-installer 可跳过。
    if "--no-installer" in sys.argv:
        print("[package] --no-installer：跳过安装器构建")
    else:
        disk_guard("--package:installer")
        rc = subprocess.run([sys.executable, str(REPO / "Scripts" / "build_installer.py")],
                            cwd=str(REPO)).returncode
        if rc != 0:
            print("[package][FAIL] 安装器构建失败（分卷本身已就绪；"
                  "可修复后单跑 Scripts\\build_installer.py，或 --no-installer 跳过）")
            sys.exit(rc)
    print(f"[package][OK] 分卷齐备：{len(vols)} 卷 + volumes manifest + Setup 安装器"
          f"（原 zip 与 dist 树已清理，装机端双击安装器完成校验+解压+快捷方式）")


def main():
    t0 = time.time()
    if PACKAGE:
        # --package 打包阶段（独立于组装；F2 编排：冒烟一轮完成后执行）
        package()
        print(f"[build_dist][DONE --package] 总耗时 {(time.time() - t0) / 60:.1f} 分钟")
        return
    disk_guard("main")
    if not SKIP_BUILD:
        rc = subprocess.run([sys.executable, str(REPO / "Scripts" / "build_frontend.py")]).returncode
        if rc != 0:
            print("[build_dist][FAIL] 前端构建失败")
            sys.exit(rc)
    assemble()
    print(f"[build_dist][DONE] 总耗时 {(time.time() - t0) / 60:.1f} 分钟"
          f"（打包阶段另跑 Scripts\\build_dist.py --package）")


if __name__ == "__main__":
    main()