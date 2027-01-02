# -*- coding: utf-8 -*-
"""
训练主播一键全链路编排（RealFace功能集成计划 §5.2）

步骤模型（4 大阶段，Eng 修正：预处理以 run_preprocess.py 为唯一事实来源）：
  1. 预处理编排 —— 调用 RealFace 自带 run_preprocess.py（PIPELINE_STEPS=11 步，
     含 prepare_gaze_data；继承其幂等/失败即停/--steps 步骤选择）
  2. 底模微调 —— train_fine_tune.py（--only_fine_tune_dec，默认 30000 iter）
  3. 评估 —— tools/eval_finetune.py（解析 eval_results.jsonl 机器可读输出；
     全自动模式（2027-01-02 用户裁决）：不过门槛不再交互确认/停止，指标照常
     归档并落日志，链路自动进入口型微调，结论附到完成通知）
  4. 口型微调 —— train/train_audio2mouth.py（Audio2Mouth 定稿配方参数）

设计要点：
- 后台线程执行（webui 进程内），子进程 stdout 逐行回显 + 落盘
- 每完成一步写进度文件 train_progress/<角色>.json（损坏按无进度处理）
- base_dir 锁文件（PID+时间戳）跨会话互斥；启动前磁盘余量预检（native E4）
- webui 重启边界如实声明：当前步骤子进程独立存活跑完，编排线程死亡，
  后续步骤需人工从断点重跑（进度文件给出断点）
- 任一步失败即停；停止按钮终止当前子进程
"""
import json
import os
import shutil
import stat
import subprocess
import threading
import time
import traceback
from typing import Optional

from utils.my_log import logger
from utils import alarm_notifier
from utils.realface_realtime.runtime import (  # noqa: F401  (编译保护双入口)
    training_launch_cmd,
    training_script_present,
)

# 模块级训练状态（frontend/main.py start_programs 检测训练中标志用）
training_running = False
training_role: str | None = None  # 最近训练角色（D2/D20：启动拦截弹窗读进度用）


def notify_train_result(success: bool, message: str, *, stop_requested: bool = False,
                        deploy_failed: bool = False) -> None:
    """训练主播结果推送（报警重构 2026-10-26；2026-10-31 审查批次扩展）。

    完成=进度通知（非错误报警，评估门槛结论附注）；失败=报警；用户主动停止
    不发（有意操作，训练页已有呈现）；部署失败=报警（训练本身完成，但产物
    未应用到数字人服务，需手动兜底——审查目标②分级修复）。
    2027-01-02 全自动裁决：评估不过门槛不再停止/报警，结论仅附完成通知。
    """
    if stop_requested:
        return
    if deploy_failed:
        alarm_notifier.alarm_error(
            alarm_notifier.MODULE_TRAIN_STREAMER,
            message or "训练完成但自动部署失败",
            fix_hint="手动兜底：将 ckpt_models/<角色>/checkpoint/ 最新 .pt 全量部署为"
                     "角色包 checkpoint/new.pt（训练页重新部署或重跑阶段 4；全量件含 gen 键"
                     "直接可用，详见训练页日志部署段）")
    elif success:
        alarm_notifier.alarm_notice(
            alarm_notifier.MODULE_TRAIN_STREAMER, message or "训练完成")
    else:
        alarm_notifier.alarm_error(
            alarm_notifier.MODULE_TRAIN_STREAMER, message or "训练未完成",
            fix_hint="详见训练页日志定位失败步骤")


def get_realface_dir() -> str:
    """RealFace 运行副本目录（AUTOlive/realface）。"""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "realface")


def get_interpreter(config_data: dict) -> str:
    """训练子进程解释器——与服务拉起链同源候选链（2026-11-09 用户实报根修）。

    此前本函数对已退役键 interpreter_path 硬编码外部兜底
    D:\\AI\\RealFace\\runtime312\\python.exe（.get 默认值）——runtime312 物理迁入
    仓库根后该键清空，get 落默认值必指向不存在路径（迁移批只改了服务拉起链
    runtime.resolve_interpreter，训练链漏改=双代码路径陷阱再现）。现委托同源
    候选链：legacy 键（存在才采纳）→ 运行时记忆 → 仓库根 runtime312 →
    外部兜底；全缺失返回空串（preflight 三段式报错）。
    """
    from utils.realface_realtime.runtime import resolve_interpreter
    return resolve_interpreter(config_data)


def resolve_character_dir_name(config_data: dict) -> str:
    """部署目标角色包目录名——与 frontend/main.py 启动参数、
    materials.resolve_character_dir 同源：默认 wy，存量自定义值仍生效
    （character_dir 已于 2026-10-31 画面设置批次退役为内部量）。

    2026-10-31 审查修复 F2：此前部署 fallback 取 role_name，与服务默认
    wy 两源不一致——character_dir 键退役删除后，训练产物会部署到
    realface/<角色名>/ 而服务加载的是 wy，训练结果永不生效。
    """
    ed_cfg = (config_data.get("realface_realtime", {}) or {})
    return str(ed_cfg.get("character_dir") or "wy")


def pid_alive(pid: int) -> bool:
    """跨平台进程存活探测（只查询、不触碰目标进程）。

    Windows 下禁用 os.kill(pid, 0)：其非 CTRL 信号实现是
    OpenProcess(PROCESS_ALL_ACCESS)+TerminateProcess——"探测"即杀死
    同用户进程、对高权限进程（如 explorer）权限拒绝误报不存在。
    2026-10-15 修复：psutil 优先，缺失时 ctypes 仅申请查询权限。"""
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except ImportError:
        pass
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False  # 打不开=不存在；无权场景按不存在放行（宁可漏拦不误杀）
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# 评估门槛（RealFace RUNBOOK §单角色微调，底模校准值）
EVAL_THRESHOLDS = {
    "pose_mae": 11.1,       # 姿势 MAE ≤ 11.1px
    "paste_proxy": 3.6,     # 贴回代理 ≤ 3.6px
    "bg_ssim_drop": 0.02,   # 背景 SSIM 降幅 ≤ 0.02
    "mouth_ratio": (0.8, 1.25),  # 开合比 0.8-1.25
}

# 口型微调默认配方（终门 uc2b：epoch 默认 2；义务块"默认值单一事实源表"——
# 配置键/默认/范围/生效时机：train_streamer.fine_tune_iter 默认 50000 范围 1000-1000000；
# epoch 默认 2 范围 1-10；batch_size 默认 4 范围 1-32；lr_schedule 默认三段值；amp 默认开）
AUDIO2MOUTH_DEFAULTS = {
    "preload_features": True,
    "epoch": 2,
    "batch_size": 4,
    "lr_schedule": "0.001,0.001,0.0001",
    "lip_dim_weight": 5.0,
    "mouth_vgg_weight": 0.2,
    "vgg_weight": 0.2,
    "vgg_sparse_freq": 50,
    "smooth_weight": 0.2,
    "audio_encoder_unfreeze_from": 9,
    "audio_encoder_lr_mult": 0.1,
    "amp": True,
}

# 底模微调默认（R3：实践推荐 50000；训练高级参数暴露义务）
FINE_TUNE_DEFAULTS = {
    "iter": 50000,
}

# 高级参数范围校验（Eng F-E8：非法值拒绝，不进子进程命令行）
PARAM_RANGES = {
    "iter": (1000, 1000000, int),
    "epoch": (1, 10, int),
    "batch_size": (1, 32, int),
}

# 角色名校验（design D4：角色名直接成为目录名，非法输入会炸落盘）
# E4（2026-12-08 批次）：实现迁入 utils/digital_human_models.py（角色库语义
# 唯一归属，一处实现四处接入：训练表单/delete/validate_switch/回填脚本）——
# 此处 re-export 保持既有 import 面兼容。
from utils.digital_human_models import (  # noqa: F401  (re-export)
    validate_role_name,
    find_workspace_junctions,  # E1：阶段 1 × 工作区反向 junction 互斥检测
)


def build_audio2mouth_args(form: dict) -> list:
    """dict(DEFAULTS) 全量合并再覆盖表单值（rvc-e2e 学习：漏键=KeyError），
    组装口型微调命令行参数。范围校验失败抛 ValueError（Eng F-E8）。"""
    merged = dict(AUDIO2MOUTH_DEFAULTS)
    for key in ("epoch", "batch_size", "lr_schedule", "amp"):
        if key in form and form[key] is not None:
            merged[key] = form[key]
    for key, (lo, hi, typ) in PARAM_RANGES.items():
        if key in merged:
            try:
                v = typ(merged[key])
            except (TypeError, ValueError):
                raise ValueError(f"problem={key} 参数非法；cause=值 {merged[key]!r} 不是 {typ.__name__}；fix=恢复默认或输入 {lo}-{hi}")
            if not (lo <= v <= hi):
                raise ValueError(f"problem={key} 超出范围；cause={v} 不在 {lo}-{hi}；fix=输入 {lo}-{hi} 内的值")
            merged[key] = v
    args = ["--preload_features"] if merged["preload_features"] else []
    args += ["--epoch", str(merged["epoch"]),
             "--batch_size", str(merged["batch_size"]),
             "--lr_schedule", str(merged["lr_schedule"]),
             "--lip_dim_weight", str(merged["lip_dim_weight"]),
             "--mouth_vgg_weight", str(merged["mouth_vgg_weight"]),
             "--vgg_weight", str(merged["vgg_weight"]),
             "--vgg_sparse_freq", str(merged["vgg_sparse_freq"]),
             "--smooth_weight", str(merged["smooth_weight"]),
             "--audio_encoder_unfreeze_from", str(merged["audio_encoder_unfreeze_from"]),
             "--audio_encoder_lr_mult", str(merged["audio_encoder_lr_mult"])]
    if merged["amp"]:
        args.append("--amp")
    return args


class TrainPipeline:
    """一键全链路训练编排器（每角色一个实例）。"""

    STAGE_NAMES = ["预处理编排(11子步)", "底模微调", "评估", "口型微调"]

    def __init__(self, config_data: dict, video_dir: str, role_name: str,
                 on_log=None, on_complete=None, on_confirm_needed=None,
                 start_stage: int = 1, stages=None):
        """
        Args:
            config_data: config.json 全量字典
            video_dir: 用户输入的原始视频文件夹路径（含 original_videos 子目录）
            role_name: 角色名（默认取文件夹名）
            on_log: 日志行回调 fn(line: str, stage_idx: int|None)
            on_complete: 完成回调 fn(success: bool, message: str)
            on_confirm_needed: 评估确认回调 fn()——UI 弹"仍要继续"确认框后调
                self.confirm_continue() / self.confirm_stop()
            start_stage: 起始阶段（1-4，步骤级重跑；stages 未传时按
                "从 start_stage 连续跑到 4" 生成——2026-10-15 前的语义）
            stages: 要执行的阶段集合（2026-10-15 UI 流程多选：任意子集，
                如 {3,4}=跳过预处理与底模直接评估+口型微调；None=沿用
                start_stage 连续语义）
        """
        self.config_data = config_data
        self.video_dir = os.path.abspath(video_dir)
        self.role_name = role_name
        self.on_log = on_log or (lambda line, stage=None: None)
        self.on_complete = on_complete or (lambda ok, msg: None)
        self.on_confirm_needed = on_confirm_needed or (lambda: None)
        self.start_stage = max(1, min(4, start_stage))
        self.stages = set(int(s) for s in stages) if stages else set(range(self.start_stage, 5))
        self.stages = {s for s in self.stages if 1 <= s <= 4}

        self.realface_dir = get_realface_dir()
        self.interpreter = get_interpreter(config_data)
        # 高级参数：dict(DEFAULTS) 全量合并再覆盖表单值（义务块"训练高级参数暴露"；
        # epoch 终门 uc2b 默认 2；iter R3 实践推荐 50000）
        _ts = (config_data.get("train_streamer", {}) or {})
        self.iter_count = int(_ts.get("fine_tune_iter", FINE_TUNE_DEFAULTS["iter"]) or FINE_TUNE_DEFAULTS["iter"])
        self.a2m_form = {
            "epoch": _ts.get("epoch", AUDIO2MOUTH_DEFAULTS["epoch"]),
            "batch_size": _ts.get("batch_size", AUDIO2MOUTH_DEFAULTS["batch_size"]),
            "lr_schedule": _ts.get("lr_schedule", AUDIO2MOUTH_DEFAULTS["lr_schedule"]),
            "amp": bool(_ts.get("amp", AUDIO2MOUTH_DEFAULTS["amp"])),
        }
        # 训练数据根（上传落点义务：config.train_streamer.data_root）
        self.data_root = _ts.get("data_root") or os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "data", "realface_train")
        # 训练开始墙钟（ETA/总耗时义务）
        self._t_start: float | None = None
        self._stage_t0: float | None = None
        # 显存清理状态（DX F-5/Eng F-E13/F-E14）
        self._vram_baseline_gb: float | None = None
        self._cleanup_timed_out = False
        self._final_message = ""
        self._eval_verdict_note = ""  # 评估门槛结论（全自动模式：附完成通知，不再阻断）
        # 部署结果状态（UI 完成通知分级与推送分级消费，2026-10-31 审查修复 F4）
        self._deploy_ran = False
        self._deploy_ok = False
        self._deploy_msg = ""

        self._process: subprocess.Popen | None = None
        self._last_proc: subprocess.Popen | None = None
        self._stop_requested = False
        self.confirm_event = threading.Event()
        self.confirm_decision = None  # None/"continue"/"stop"
        self.current_stage = 0
        self._finished = False  # 实例级完成标志（UI _poll 判定用；跨模块 training_running 是值绑定不可靠）
        self._log_file = None
        # UI 轮询状态标志（train_streamer 页面消费）
        self._completed_ok = False
        self._confirm_pending = False
        self._confirm_dialog_shown = False

        global training_running

    # ---------- 路径与状态 ----------

    @property
    def progress_path(self) -> str:
        return os.path.join(self.realface_dir, "train_progress", f"{self.role_name}.json")

    @property
    def lock_path(self) -> str:
        return os.path.join(self.realface_dir, "train_progress", f".lock-{self.role_name}")

    def _log(self, line: str, stage=None):
        """日志回显 + 落盘（log/train_streamer/<日期>-<角色>.log）。"""
        self.on_log(line, stage if stage is not None else self.current_stage)
        try:
            if self._log_file is None:
                log_dir = os.path.join(os.path.dirname(self.realface_dir), "log", "train_streamer")
                os.makedirs(log_dir, exist_ok=True)
                self._log_file = open(
                    os.path.join(log_dir, f"{time.strftime('%Y%m%d')}-{self.role_name}.log"),
                    "a", encoding="utf-8",
                )
            self._log_file.write(line + "\n")
            self._log_file.flush()
        except Exception:
            pass

    def _write_progress(self, stage: int, status: str):
        """写进度文件（native F6：断点步号来源；损坏按无进度处理）。
        Eng F-E12：写入原子化（临时文件+rename），读者扩展到任意页面+拦截弹窗。"""
        try:
            os.makedirs(os.path.dirname(self.progress_path), exist_ok=True)
            elapsed_s = round(time.time() - self._t_start, 1) if self._t_start else None
            data = {
                "role": self.role_name,
                "video_dir": self.video_dir,
                # done=该阶段已完成→completed=stage；其余（running/failed）=stage-1
                "completed_stage": stage if status == "done" else stage - 1,
                "current_stage": stage,
                "status": status,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "elapsed_s": elapsed_s,
            }
            tmp = self.progress_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.progress_path)  # 原子替换（Eng F-E12）
        except Exception as e:
            logger.warning(f"进度文件写入失败（不阻塞训练）：{e}")

    @staticmethod
    def read_progress(role_name: str) -> dict | None:
        """读取进度文件（静态方法；损坏返回 None）。"""
        path = os.path.join(get_realface_dir(), "train_progress", f"{role_name}.json")
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    # ---------- 前置校验 ----------

    def preflight(self) -> str | None:
        """启动前校验。返回错误消息（None=通过）。三段式语义（D7）。"""
        global training_running
        if training_running:
            return "problem=已有训练任务在进行中；cause=防重入保护；fix=等待当前训练完成或先停止它"
        # 角色名校验（design D4：目录名安全性；实现已迁 utils/digital_human_models）
        name_err = validate_role_name(self.role_name)
        if name_err:
            return name_err
        # E1（Eng F1）：阶段 1 × 工作区反向 junction 互斥——预处理会就地重写
        # 五类推理子目录，junction 存在时写路径穿透进部署包（数据毁灭）。
        # fail-closed：拒绝并提示摘链（恢复脚本 --remove-links 或手动删除链接）。
        if 1 in self.stages:
            links = find_workspace_junctions(self.video_dir)
            if links:
                return (f"problem=工作区数据目录存在 {len(links)} 个 junction（如 {os.path.basename(links[0])}）；"
                        f"cause=阶段 1 预处理将就地重写这些目录，写路径会穿透 junction 破坏部署包数据；"
                        f"fix=先运行 Scripts/recover_digital_human_model.py --remove-links 摘链"
                        f"（或手动删除链接目录后重试）")
        if not self.video_dir or not os.path.isdir(self.video_dir):
            return f"problem=视频目录不存在；cause={self.video_dir}；fix=检查路径或重新上传视频"
        if not os.path.isdir(os.path.join(self.video_dir, "original_videos")):
            return (
                f"problem=目录中未找到 original_videos 子目录。"
                f"cause=原始视频需放入 <目录>\\original_videos\\ 下；"
                f"fix=按 RealFace 数据集处理流程组织目录后重试"
            )
        if not os.path.exists(self.interpreter):
            return (
                f"problem=解释器不存在：{self.interpreter or '（候选链全缺失）'}。"
                f"cause=仓库根 runtime312 与运行时记忆均无可用解释器（候选链已尽）；"
                f"fix=确认仓库根 runtime312\\python.exe 在位（python Scripts/migrate_runtime_check.py --dry-run 校验迁移）；"
                f"或在 realface_runtime.json 记忆一个可用解释器路径"
            )
        # 运行副本存在性：源码 .py 或编译态 .pyd 任一在位（2026-12-25 训练驱动
        # 编译批：发行包内预处理/训练驱动脚本为零源码 .pyd 形态）
        if not training_script_present(
                self.realface_dir,
                "data_preprocess/data_preprocess_for_train/run_preprocess.py"):
            return (
                f"problem=RealFace 运行副本缺失：{self.realface_dir}。"
                f"cause=尚未执行复制；fix=运行 Scripts/copy_realface.py 一键复制脚本"
            )
        # 双向互斥组合判据（Eng F-E2：端口活性+子进程注册表+启动标志，任一为真即拦截）
        conflict = self._check_gpu_conflict()
        if conflict:
            return conflict
        # 跨会话互斥锁（native E4：PID+时间戳；Eng F-E3：陈旧锁自动恢复；
        # 存活探测用 pid_alive——Windows 下 os.kill(pid,0) 语义是 TerminateProcess）
        if os.path.exists(self.lock_path):
            try:
                with open(self.lock_path, encoding="utf-8") as f:
                    lock = json.load(f)
                pid = lock.get("pid")
                alive = bool(pid) and pid_alive(pid)
                if alive:
                    return (f"problem=该角色已有训练进程运行（PID {pid}，开始于 {lock.get('time')}）；"
                            f"cause=锁文件指向存活进程；fix=等待完成或停止该训练；确认无进程可手动删除 {self.lock_path}")
                logger.warning(f"[{self.role_name}] 检测到陈旧训练锁（PID {pid} 已不存在），已自动恢复")
                os.remove(self.lock_path)
            except Exception as e:
                return f"problem=锁文件读取失败；cause={e}；fix=可手动删除 {self.lock_path} 后重试"
        # 磁盘余量预检（native E4：拆帧产物巨大，建议 ≥50GB）
        try:
            free_gb = shutil.disk_usage(self.video_dir).free / (1024 ** 3)
            if free_gb < 50:
                return (
                    f"problem=磁盘剩余空间不足（{free_gb:.0f}GB < 50GB）。"
                    f"cause=预处理拆帧产物巨大（wy 基准 63055 clips）；fix=清理磁盘后重试"
                )
        except Exception as e:
            logger.warning(f"磁盘余量检测失败（不阻塞）：{e}")
        return None

    def _check_gpu_conflict(self) -> str | None:
        """双向互斥组合判据（Eng F-E2）：反向（主系统运行中→拦训练）。
        组合判据=RealFace 端口活性+主系统子进程注册表，任一为真即拦截。

        2026-10-15 修复：首条判据原误用 is_realface_active——那是**配置意图**
        判定（用户选择了 RealFace 驱动且 enable=True），并非运行状态，导致用户
        未启动系统也被拦"实时推理服务正在运行"（实测：8000 无监听、GPU 空闲
        仍被拦）。配置开关≠进程在跑（同 danmaku 监听开关语义教训），改为端口
        活性探测——与训练主播 tab 层 _check_gpu_conflict 同款判据。"""
        # 1) 端口活性（真实运行状态探测）
        try:
            import requests as _requests
            port = (self.config_data.get("realface_realtime", {}) or {}).get("port", 8000)
            r = _requests.get(f"http://127.0.0.1:{port}/status", timeout=1)
            if r.status_code == 200:
                return ("problem=实时推理服务正在运行；cause=16GB 显存下训练与推理不可并存"
                        "（GPU 显存冲突）；fix=先在画面设置页停止实时推理，再启动训练")
        except Exception:
            pass
        # 2) 主系统子进程注册表（frontend/main.py my_subprocesses 非空即有子进程；
        #    webui 进程内为模块缓存，注册表真实有效）
        try:
            from frontend.main import my_subprocesses
            alive = [n for n, p in (my_subprocesses or {}).items()
                     if getattr(p, "poll", lambda: None)() is None]
            if alive:
                return (f"problem=主系统子进程运行中（{','.join(alive[:3])}）；"
                        f"cause=显存可能被占用（16GB 卡训练与推理不可并存）；"
                        f"fix=先停止主系统再启动训练")
        except ImportError:
            pass
        return None

    # ---------- 子进程执行 ----------

    def _run_step(self, cmd: list, stage: int, cwd: str | None = None) -> bool:
        """执行一个子进程步骤：逐行回显、失败即停。返回 True=成功。"""
        if self._stop_requested:
            return False
        self._log(f"[步骤 {stage}/4] {' '.join(cmd[:6])}…", stage)
        self._log(f"[步骤 {stage}/4] 开始：{self.STAGE_NAMES[stage - 1]}", stage)
        try:
            # PYTHONIOENCODING：Windows 中文环境子进程 stdout 非 tty 默认 cp936，
            # 父进程按 utf-8 逐行解码必乱码（2026-10-15 用户实测）——统一强制
            # 子进程 UTF-8 输出（子进程内部再起的子进程继承 env）
            _env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            # 二进制模式读（2026-11-09 用户实报死锁根修）：预处理/训练脚本大量
            # 使用 tqdm 进度条（\r 刷新、无换行，stderr 合并进管道）——原
            # readline 按行读永远等不到行尾，tqdm 写满管道缓冲（~64KB）后
            # 父子进程互等死锁（实测 22.mp4 写到 6% 后 22 分钟零输出全灭）。
            # 改为按块消费：\r 与 \n 都算行分隔——进度条实时可见，死锁解除。
            self._process = subprocess.Popen(
                cmd, cwd=cwd or self.realface_dir, shell=False,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, env=_env,
                # 不弹控制台窗口（2027-01-02 用户实报：每阶段弹空窗干扰）——
                # 输出已走管道逐行回显，窗口本就无内容可看
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._last_proc = self._process

            def _iter_chunks(stream):
                while True:
                    chunk = stream.read(512)
                    if not chunk:
                        return
                    yield chunk

            buf = b""
            for chunk in _iter_chunks(self._process.stdout):
                buf += chunk
                if len(buf) > 1 << 20:  # 单行超 1MB 防护（防无分隔符刷屏撑爆内存）
                    self._log(buf.decode("utf-8", errors="replace")[-2000:], stage)
                    buf = b""
                    continue
                *lines, buf = buf.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
                for ln in lines:
                    text = ln.decode("utf-8", errors="replace").rstrip()
                    if text:
                        self._log(text, stage)
            if buf.strip():  # 收尾：进程退出前无换行的最后一行
                self._log(buf.decode("utf-8", errors="replace").rstrip(), stage)
            code = self._process.wait()
            self._process = None
            if self._stop_requested:
                self._log(f"[步骤 {stage}/4] 用户停止", stage)
                return False
            if code != 0:
                self._log(
                    f"[步骤 {stage}/4] 失败（exit {code}）。problem=步骤执行失败；"
                    f"cause=见上方日志；fix=根据错误日志处理后从本步重跑", stage)
                return False
            self._log(f"[步骤 {stage}/4] 完成：{self.STAGE_NAMES[stage - 1]}", stage)
            return True
        except Exception as e:
            self._log(f"[步骤 {stage}/4] 异常：{traceback.format_exc()}", stage)
            self._process = None
            return False

    # ---------- 显存清理（义务块"步骤间显存清理"；DX F-5 超时+Eng F-E13/F-E14 边界） ----------

    # 显存回落轮询超时（秒）——超时转"清理失败"态，不死锁用户
    VRAM_POLL_TIMEOUT_S = 120

    def _cleanup_after_step(self, proc: subprocess.Popen | None, stage: int) -> None:
        """阶段完成后清理子进程树并确认训练树显存清零。

        范式移植自 train_voice_pipeline（义务块）：taskkill /F /T 杀子进程树
        + 显存确认轮询。2026-11-09 用户实报根修：判定从"总量回落基线"改为
        "**训练树 PID 归属**"（PDH 探针，任务管理器同源）——taskkill 后
        WDDM 驱动层显存回收延迟（实测 >120s，PDH 复查无进程残留、显存最终
        自行回落）与外部进程显存波动（安卓虚拟机/浏览器）都会污染总量判定，
        误判"残留"阻断编排。现语义：训练树 PID 从 PDH 消失=清零放行（总量
        高为外部占用，日志说明不阻断）；PDH 不可用回退总量判定（原行为）。
        超时/降级路径（DX F-5/Eng F-E14）：轮询超时→"清理失败"态三段式提示
        +强制解除出口标志；nvidia-smi/PDH 不可用→仅 taskkill+日志，不阻塞。"""
        from utils.gpu_probe import pdh_memory_pids

        tree_pids: set = set()
        if proc is not None and proc.poll() is None:
            # taskkill 前收集树 PID（psutil children——杀完即查不到）
            try:
                import psutil
                tree_pids.add(proc.pid)
                for c in psutil.Process(proc.pid).children(recursive=True):
                    tree_pids.add(c.pid)
            except Exception:
                tree_pids.add(proc.pid)
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, timeout=15)
                self._log(f"[清理] 子进程树 {proc.pid} 已终止（{len(tree_pids)} PID）", stage)
            except Exception as e:
                self._log(f"[清理] taskkill 失败（继续轮询）：{e}", stage)

        def _tree_alive() -> Optional[bool]:
            """训练树 PID 是否仍占显存：True=残留 / False=清零 / None=PDH 不可用。"""
            rows = pdh_memory_pids()
            if rows is None:
                return None
            return bool(tree_pids & {p for p, _ in rows})

        t0 = time.time()
        alive_last: Optional[bool] = None
        while time.time() - t0 < self.VRAM_POLL_TIMEOUT_S:
            alive_last = _tree_alive()
            if alive_last is None:
                # PDH 不可用——回退总量基线判定（原行为，Eng F-E14 降级路径）
                used = self._query_vram_gb()
                if used is None:
                    self._log("[清理] 显存探测均不可用，跳过轮询（仅进程清理）", stage)
                    return
                baseline_gb = self._vram_baseline_gb
                if baseline_gb is None or used <= baseline_gb + 0.5:
                    self._log(f"[清理] 显存已回落基线（{used:.1f}GB）", stage)
                    return
                time.sleep(3)
                continue
            if not alive_last:
                # 训练树 PID 已从显存清单消失=清零——总量高为外部进程，不阻断
                self._log(f"[清理] 训练树 {len(tree_pids)} PID 显存已清零"
                          f"（{time.time()-t0:.0f}s）", stage)
                return
            time.sleep(5)
        # 超时（DX F-5：清理失败态+强制解除出口，不死锁用户）
        hint = (f"训练树 PID {sorted(tree_pids)} 仍占显存"
                if alive_last else "训练树状态未知（PDH 轮询异常）")
        self._log(
            f"[清理][失败] problem={hint}，超过 {self.VRAM_POLL_TIMEOUT_S}s 未清零；"
            f"cause=子进程树未被终结或驱动未回收其显存；"
            f"fix=手动 taskkill 残留 python 进程，或点击『强制解除并继续』（警告：显存可能未释放，"
            f"启动主系统可能失败）", stage)
        self._cleanup_timed_out = True

    def force_release_mutex(self) -> None:
        """『强制解除并继续』出口（DX F-5）：用户显式确认后解除清理失败态。"""
        self._cleanup_timed_out = False
        self._log("[清理] 用户已确认强制解除显存互斥（Eng F-E13 警告：显存可能未释放）")

    def _query_vram_gb(self) -> float | None:
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                capture_output=True, timeout=10, text=True)
            if out.returncode != 0:
                return None
            return float(out.stdout.strip().splitlines()[0]) / 1024.0
        except Exception:
            return None

    def _sample_vram_baseline(self) -> None:
        """训练开始前采样显存基线（Eng F-E14：基线非 0）。"""
        self._vram_baseline_gb = self._query_vram_gb()
        self._log(f"[基线] 训练前显存占用 {self._vram_baseline_gb if self._vram_baseline_gb is not None else '未知（降级）'}GB")

    def _latest_ckpt(self) -> str:
        """底模微调最后产物（相对 realface_dir 的路径）。

        训练循环 0 起计数，终点保存编号为 iter_count-1（实测 iter=20000
        产物为 019999.pt，无 020000.pt）——动态取最大编号文件，不硬编码
        off-by-one；目录缺失/为空时退回旧假设路径，让前置校验/下游报出
        明确的文件缺失信息。"""
        ckpt_dir = os.path.join(self.realface_dir, "ckpt_models", self.role_name, "checkpoint")
        try:
            pts = [f for f in os.listdir(ckpt_dir) if f.endswith(".pt")]
        except OSError:
            pts = []
        if pts:
            return f"ckpt_models/{self.role_name}/checkpoint/{max(pts)}"
        return f"ckpt_models/{self.role_name}/checkpoint/{self.iter_count:06d}.pt"

    def run(self):
        """执行全链路训练。阻塞调用——请放后台线程。"""
        global training_running, training_role
        self.confirm_decision = None
        self.confirm_event.clear()
        success = False
        message = ""
        try:
            err = self.preflight()
            if err:
                self._log(f"[前置校验] {err}")
                # 不在此处调 on_complete——finally 统一调用（否则与 L626 区
                # 重复，UI 收到两条"=== 结束 ==="，2026-10-15 修复）
                message = err
                return
            # 前置校验通过后才置运行标志（2026-10-15 防重入自锁修复：原先
            # 先置 True 再 preflight，而 preflight 首条判据就是 training_running
            # ——每次启动训练必被自己拦住"已有训练任务在进行中"）
            training_running = True
            training_role = self.role_name

            # 获取锁
            os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
            with open(self.lock_path, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "time": time.strftime("%Y-%m-%d %H:%M:%S")}, f)

            self._log(f"=== 训练开始：角色 {self.role_name}，目录 {self.video_dir}，执行阶段 {sorted(self.stages)} ===")
            t0 = time.time()
            self._t_start = t0
            self._sample_vram_baseline()

            # 底模产物前置校验（阶段 3/4 依赖；2026-10-15：硬编码
            # {iter_count:06d} 曾致 020000.pt 找不到、评估静默空过、
            # 口型微调深处才报 FileNotFoundError——现动态发现+提前拦截）
            self._ckpt_rel = None
            # 底模产物前置校验：仅续训场景（本次不含阶段 2）才要求产物已
            # 存在——全新全流程（含阶段 2）产物尚未产出，此处校验会把一键
            # 训练必拦成"底模产物缺失"（2026-10-31 审查修复 F1）
            if (self.stages & {3, 4}) and 2 not in self.stages:
                self._ckpt_rel = self._latest_ckpt()
                if not os.path.exists(os.path.join(self.realface_dir, self._ckpt_rel)):
                    stage_hit = min(self.stages & {3, 4})
                    message = (f"problem=底模微调产物缺失；cause={self._ckpt_rel} 不存在"
                               f"（阶段 2 未完成或产物目录异常）；"
                               f"fix=先执行底模微调（勾选阶段 2）或检查 "
                               f"ckpt_models/{self.role_name}/checkpoint/ 目录")
                    self._log(f"[前置校验] {message}")
                    self._write_progress(stage_hit, "failed")
                    return

            # ---- 阶段 1：预处理编排 ----
            if 1 in self.stages:
                self.current_stage = 1
                self._write_progress(1, "running")
                # 双入口拉起（2026-12-25 训练驱动编译批）：编译态 -c 直调 main()，
                # 开发态按文件路径源码执行（-u 保留，回显语义不变）
                cmd = training_launch_cmd(
                    self.interpreter, self.realface_dir,
                    "data_preprocess/data_preprocess_for_train/run_preprocess.py",
                    ["--base_dir", self.video_dir])
                ok = self._run_step(cmd, 1)
                self._cleanup_after_step(self._last_proc, 1)
                if not ok or self._cleanup_timed_out:
                    message = "预处理失败，详见日志" if not ok else "预处理后显存清理失败（可强制解除后重跑下一阶段）"
                    self._write_progress(1, "failed")
                    return
                self._write_progress(1, "done")

            # ---- 阶段 2：底模微调 ----
            if 2 in self.stages:
                self.current_stage = 2
                self._write_progress(2, "running")
                # --datapath 语义=预处理产物根（train_fine_tune 在其下找 count/
                # 子目录；facemark 取其同级目录）——原传 role_name 相对名在
                # realface cwd 下不存在必 FileNotFoundError（2026-10-15 实测）
                cmd = training_launch_cmd(
                    self.interpreter, self.realface_dir,
                    "train_fine_tune.py",
                    ["--datapath", self.video_dir,
                     "--exp_name", self.role_name,
                     "--only_fine_tune_dec",
                     "--iter", str(self.iter_count)])
                ok = self._run_step(cmd, 2)
                self._cleanup_after_step(self._last_proc, 2)
                if not ok or self._cleanup_timed_out:
                    message = "底模微调失败，详见日志" if not ok else "底模微调后显存清理失败（可强制解除后重跑下一阶段）"
                    self._write_progress(2, "failed")
                    return
                # 底模产物动态发现（阶段 3/4 与部署依赖；off-by-one 实测
                # 终点保存编号=iter-1，动态取最大编号不硬编码）；缺失即拦，
                # 不进评估静默空过/口型微调深处报错（2026-10-31 审查修复 F1）
                self._ckpt_rel = self._latest_ckpt()
                if not os.path.exists(os.path.join(self.realface_dir, self._ckpt_rel)):
                    message = (
                        f"problem=底模微调产物缺失；cause={self._ckpt_rel} 不存在"
                        f"（阶段 2 子进程未产出权重）；"
                        f"fix=检查训练日志 ckpt_models/{self.role_name}/checkpoint/ 输出")
                    self._log(f"[校验] {message}", 2)
                    self._write_progress(2, "failed")
                    return
                self._write_progress(2, "done")

            # ---- 阶段 3：评估 ----
            if 3 in self.stages:
                self.current_stage = 3
                self._write_progress(3, "running")
                eval_out = "tools/eval_results"
                # --datapath 同阶段 2 语义=产物根（eval_finetune 同样在其下找 count/）
                cmd = training_launch_cmd(
                    self.interpreter, self.realface_dir,
                    "tools/eval_finetune.py",
                    ["--cand-ckpt", self._ckpt_rel,
                     "--datapath", self.video_dir,
                     "--out-dir", eval_out])
                if not self._run_step(cmd, 3):
                    message = "评估执行失败，详见日志"
                    self._write_progress(3, "failed")
                    return
                metrics = self._parse_eval_results(os.path.join(self.realface_dir, eval_out))
                # D12：评估指标摘要（确认框展示具体数字，不盲选）
                self._last_eval_summary = {
                    "candidate": metrics.get("candidate") or {},
                    "base": metrics.get("base") or {},
                    "verdict": None,
                }
                verdict = self._judge_eval(metrics)
                self._last_eval_summary["verdict"] = verdict
                self._cleanup_after_step(self._last_proc, 3)
                if verdict is not None and 4 in self.stages:
                    # 全自动（2027-01-02 用户裁决）：评估不过门槛不再交互确认/
                    # 默认停止——训练流程无人值守，用户不可能守在电脑前。指标
                    # 照常归档 eval_results.jsonl 并落日志，链路自动进入口型
                    # 微调；门槛结论记入 _eval_verdict_note 附到完成通知，由
                    # 用户事后决定是否重训。确认框与 confirm_continue/stop API
                    # 保留（兼容）但不再触发。
                    self._log(f"[评估] 未过门槛（{verdict}）——全自动模式：继续口型微调"
                              f"（指标已归档 tools/eval_results/eval_results.jsonl，完成通知附结论）")
                    self._eval_verdict_note = f"评估未过门槛：{verdict}"
                elif verdict is not None:
                    self._log(f"[评估] 未过门槛且所选阶段不含口型微调——直接停止：{verdict}")
                    message = f"评估未过门槛已停止：{verdict}"
                    self._write_progress(3, "failed")
                    return
                self._write_progress(3, "done")

            # ---- 阶段 4：口型微调 ----
            if 4 in self.stages:
                self.current_stage = 4
                self._write_progress(4, "running")
                try:
                    a2m_args = build_audio2mouth_args(self.a2m_form)
                except ValueError as ve:
                    message = f"problem=高级参数校验失败；{ve}"
                    self._log(f"[口型微调] {message}", 4)
                    self._write_progress(4, "failed")
                    return
                # --data_path 同语义=产物根（Audio2LipDataset 在其下找
                # lmdb_features/ 与 lmdb/，均为阶段 1 产物）
                cmd = training_launch_cmd(
                    self.interpreter, self.realface_dir,
                    "train/train_audio2mouth.py",
                    ["--data_path", self.video_dir,
                     "--resume_ckpt", self._ckpt_rel,
                     "--audio2lip_ckpt", "ckpts/Audio2Lip.pt",
                     "--exp_name", self.role_name] + a2m_args)
                ok = self._run_step(cmd, 4)
                self._cleanup_after_step(self._last_proc, 4)
                if not ok or self._cleanup_timed_out:
                    message = "口型微调失败，详见日志" if not ok else "口型微调后显存清理失败（可强制解除后重试部署）"
                    self._write_progress(4, "failed")
                    return
                self._write_progress(4, "done")

            elapsed = time.time() - t0
            # ---- checkpoint 自动部署（义务块：评估通过/用户确认继续两路径均部署；
            #      DX F-4：失败三段式+产物保留+手动兜底指引） ----
            deploy_ok = False
            deploy_msg = ""
            if self.stages & {2, 4}:
                # 有训练产物（底模 ckpt 或口型产物）才部署；纯评估跑完无新 ckpt
                self._deploy_ran = True
                try:
                    # 部署=角色包创建（2026-11-10 tuber 角色库改造）：按角色名
                    # 建 tuber/{role} 包（checkpoint+推理帧 junction），多角色
                    # 并存——启用哪个角色由画面设置的 character_dir 决定。
                    # 2027-01-02 装机修复：改走 runtime312 子进程（实现原样
                    # 复用）——进程内 import torch 校验 gen 键在冻结主程序必败。
                    deploy_msg = self._deploy_via_subprocess()
                    deploy_ok = True
                    self._log(f"[部署] {deploy_msg}", 4)
                    # 统一保存语义（2026-11-09 用户设计）：最终模型落位后自动
                    # 清训练中间文件（中间 iter ckpt/预览图/tfevents/口型微调
                    # 时间戳目录）——避免占用磁盘；部署失败不清理（保留现场）。
                    try:
                        from utils.digital_human_models import (
                            cleanup_training_intermediates)
                        cr = cleanup_training_intermediates(self.role_name)
                        self._log(f"[清理] 训练中间文件已清除（{cr['summary']}，"
                                  f"释放 {cr['freed_mb']:.0f}MB）——角色目录仅保留最终模型", 4)
                    except Exception as ce:
                        self._log(f"[清理][跳过] 中间文件清理失败（不影响训练结果）：{ce}", 4)
                except Exception as de:
                    self._log(
                        f"[部署][失败] problem=checkpoint 自动部署失败；cause={de}；"
                        f"fix=检查上方日志；手动兜底：将 ckpt_models/{self.role_name}/checkpoint/"
                        f"最新 .pt 全量部署为角色包 checkpoint/new.pt"
                        f"（全量件含 gen 键直接可用，不丢失）", 4)
                    deploy_msg = f"自动部署失败：{de}"
            else:
                self._log("[部署] 所选阶段无训练产物（仅评估），跳过自动部署")
            # 部署结果落实例状态（UI 分级呈现 + finally 推送分级，F4）
            self._deploy_ok = deploy_ok
            self._deploy_msg = deploy_msg

            stage_times = ""
            self._log(f"=== 训练完成：产物 ckpt_models/{self.role_name}/checkpoint/（总耗时 {elapsed/3600:.1f}h，"
                      f"部署{'成功' if deploy_ok else '失败（手动兜底可用）'}）===")
            message = (f"训练完成（总耗时 {elapsed/3600:.1f} 小时）。"
                       f"{'已自动部署，重启实时推理后生效。' if deploy_ok else deploy_msg}")
            verdict_note = getattr(self, "_eval_verdict_note", "")
            if verdict_note:
                message += f"；{verdict_note}（指标详见训练日志与 tools/eval_results/eval_results.jsonl）"
            self._completed_ok = True
            self._final_message = message  # D2/D17：完成通知+状态卡尾部呈现
            success = True
            self.on_complete(True, message)
        except Exception as e:
            logger.error(traceback.format_exc())
            message = f"训练编排异常：{e}"
            # on_complete 统一由 finally 调用（避免双调）
        finally:
            self._finished = True  # UI _poll 据此走"训练结束"分支（置位先于按钮恢复判定）
            self._final_message = message or "训练未完成"
            self.current_stage = 0
            try:
                if os.path.exists(self.lock_path):
                    os.remove(self.lock_path)
            except Exception:
                pass
            if self._log_file:
                try:
                    self._log_file.close()
                except Exception:
                    pass
                self._log_file = None
            training_running = False
            # 报警重构（2026-10-26）：训练主播结果推送（完成=通知/失败=报警/主动停止不发；
            # 部署失败=报警——训练完成但产物未应用到数字人服务，2026-10-31 审查修复 F4）
            notify_train_result(success, message, stop_requested=self._stop_requested,
                                deploy_failed=bool(self._deploy_ran) and not self._deploy_ok)
            if not success:
                self.on_complete(False, message or "训练未完成")

    # ---------- 评估解析 ----------

    def _parse_eval_results(self, out_dir: str) -> dict:
        """解析 eval_results.jsonl（机器可读输出，Eng 义务②）。

        实际结构（eval_finetune.py 实测）：每行一个 JSON，含 role 字段
        （base=底模对照行 / candidate=候选行），指标嵌套在 metrics 内。
        返回 {"base": {...}, "candidate": {...}} 两个 metrics 字典。
        """
        parsed = {"base": {}, "candidate": {}}
        path = os.path.join(out_dir, "eval_results.jsonl")
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        role = row.get("role", "candidate")
                        metrics = row.get("metrics") or {}
                        if role in parsed and metrics:
                            parsed[role] = metrics  # 取最后一行（最新）
                    except json.JSONDecodeError:
                        continue
        except Exception as e:
            self._log(f"[评估] 结果文件读取失败：{e}")
        self._log(f"[评估] base 指标：{json.dumps(parsed['base'], ensure_ascii=False)}")
        self._log(f"[评估] candidate 指标：{json.dumps(parsed['candidate'], ensure_ascii=False)}")
        return parsed

    def _judge_eval(self, parsed: dict) -> str | None:
        """按门槛判定评估结果（RealFace RUNBOOK §单角色微调）。

        实测字段（eval_results.jsonl metrics 嵌套）：
        - pose_keep_mae_px ≤ 11.1（姿势保持）
        - paste_proxy_mae_px ≤ 3.6（贴回代理）
        - 背景 SSIM 降幅：base.bg_ssim - candidate.bg_ssim ≤ 0.02
        - lip_open_ratio_vs_ref ∈ [0.8, 1.25]（开合比）

        返回 None=通过（或无法解析——交人工判断）；字符串=未过门槛原因。
        """
        cand = parsed.get("candidate") or {}
        base = parsed.get("base") or {}
        if not cand:
            self._log("[评估] 未解析到指标——交由用户人工判断（门槛参考：姿势MAE≤11.1px、贴回≤3.6px、背景SSIM降幅≤0.02、开合比0.8-1.25）")
            return "未解析到评估指标"
        reasons = []
        mae = cand.get("pose_keep_mae_px")
        if mae is not None and float(mae) > EVAL_THRESHOLDS["pose_mae"]:
            reasons.append(f"姿势MAE {mae:.2f} > {EVAL_THRESHOLDS['pose_mae']}")
        paste = cand.get("paste_proxy_mae_px")
        if paste is not None and float(paste) > EVAL_THRESHOLDS["paste_proxy"]:
            reasons.append(f"贴回代理 {paste:.2f} > {EVAL_THRESHOLDS['paste_proxy']}")
        cand_ssim = cand.get("bg_ssim")
        base_ssim = base.get("bg_ssim")
        if cand_ssim is not None and base_ssim is not None:
            drop = float(base_ssim) - float(cand_ssim)
            if drop > EVAL_THRESHOLDS["bg_ssim_drop"]:
                reasons.append(f"背景SSIM降幅 {drop:.3f} > {EVAL_THRESHOLDS['bg_ssim_drop']}")
        ratio = cand.get("lip_open_ratio_vs_ref")
        if ratio is not None and not (EVAL_THRESHOLDS["mouth_ratio"][0] <= float(ratio) <= EVAL_THRESHOLDS["mouth_ratio"][1]):
            reasons.append(f"开合比 {ratio:.2f} 超出 {EVAL_THRESHOLDS['mouth_ratio']}")
        return "；".join(reasons) if reasons else None

    # ---------- 用户确认与停止 ----------

    def confirm_continue(self):
        """评估"仍要继续"确认（UI 回调）。"""
        self.confirm_decision = "continue"
        self.confirm_event.set()

    def confirm_stop(self):
        """评估确认框选择停止。"""
        self.confirm_decision = "stop"
        self.confirm_event.set()

    def stop(self):
        """停止训练：终止当前子进程，编排按失败即停收尾。"""
        self._stop_requested = True
        self.confirm_decision = "stop"
        self.confirm_event.set()
        if self._process and self._process.poll() is None:
            try:
                self._process.terminate()
                logger.info(f"训练子进程 {self._process.pid} 已终止（用户停止）")
            except Exception as e:
                logger.error(f"终止训练子进程失败：{e}")

    # ---------- 应用到数字人（训练→开播接线，A1 映射已验证） ----------

    @staticmethod
    def _find_latest_a2l_ckpt(realface_dir: str, role_name: str) -> str | None:
        """口型微调最新产物路径（部署用），无则 None。

        实际布局（2026-10-16 实测）：logs/Audio2Lip/<角色>/<运行时间戳
        YYYYMMDD_HHMM>/checkpoint/<iter:06d>.pt——按时间戳目录倒序取最新、
        其 checkpoint 下最大编号；兼容旧布局 Audio2Lip/<角色>/ 直下
        （历史冒烟验证时的假设，原部署因此一直'未找到口型微调产物'）。"""
        root = os.path.join(realface_dir, "logs", "Audio2Lip", role_name)
        if os.path.isdir(root):
            date_dirs = sorted(
                d for d in os.listdir(root)
                if os.path.isdir(os.path.join(root, d)))
            for d in reversed(date_dirs):  # 最新时间戳优先
                ck = os.path.join(root, d, "checkpoint")
                if os.path.isdir(ck):
                    pts = sorted(f for f in os.listdir(ck) if f.endswith(".pt"))
                    if pts:
                        return os.path.join(ck, pts[-1])
        legacy = os.path.join(realface_dir, "Audio2Lip", role_name)
        if os.path.isdir(legacy):
            for r, _, files in os.walk(legacy):
                pts = sorted(f for f in files if f.endswith(".pt"))
                if pts:
                    return os.path.join(r, pts[-1])
        return None

    # realtime_serve 角色包必需的数据子目录（sequence_frame_pack.CharacterDataPack
    # 启动即查：orifra/count/metadata/facemark 任一缺失 FileNotFoundError）；
    # gaze_data 可选（--gaze-correction off 时不需要）
    _SERVE_DATA_DIRS = ("orifra", "count", "metadata", "facemark")
    _SERVE_DATA_OPTIONAL = ("gaze_data",)

    @staticmethod
    def _norm_link_path(p: str) -> str:
        """联接目标路径归一（Windows mklink /J 读回可能带 \\\\?\\ 前缀）。"""
        p = str(p or "").strip()
        if p.startswith("\\\\?\\"):
            p = p[4:]
        return os.path.normcase(os.path.normpath(p))

    @staticmethod
    def _is_reparse_link(path: str) -> bool:
        """目录联接/符号链接探测。

        注意 os.path.islink 对 junction（IO_REPARSE_TAG_MOUNT_POINT）返回
        False（只认 SYMBOL_LINK tag），不能用它判联接——用 os.lstat 的
        st_reparse_tag 判（2026-10-31 审查修复 F3 实测踩坑）。
        """
        try:
            st = os.lstat(path)
        except OSError:
            return False
        tag = getattr(st, "st_reparse_tag", 0)
        return tag in (stat.IO_REPARSE_TAG_MOUNT_POINT, stat.IO_REPARSE_TAG_SYMLINK)

    @staticmethod
    def _ensure_serve_data(char_root: str, role_name: str) -> str:
        """补齐角色包的推理数据子目录（NTFS junction 到训练产物，零拷贝）。

        整合断层（2026-10-16 实测）：部署只落模型权重（new.pt/audio2lip.pt），
        realtime_serve 启动第 1 步就因 "orifra directory not found" 崩溃且
        print 输出丢失无人看见——角色包还需要预处理数据。训练产物根
        data/realface_train/<角色>/ 有全套，目录联接引入并随训练重跑自动更新。
        已存在且指向本次角色数据的联接、真目录不动。

        跨角色重对齐（2026-10-31 审查修复 F3）：character_dir 为固定角色包
        （默认 wy），训练新角色部署时已有联接若指向旧角色数据，新权重配旧
        脸数据必渲染错配——联接目标非本次角色数据时自动重建（os.rmdir 只删
        联接本身不删目标数据）；真目录（用户手工资产）保持不动。

        Raises:
            FileNotFoundError: 必需子目录在训练产物中缺失（三段式）。
            RuntimeError: 联接创建/重对齐失败（三段式）。
        """
        data_root = os.path.join(
            os.path.dirname(get_realface_dir()), "data", "realface_train", role_name)
        if not os.path.isdir(data_root):
            raise FileNotFoundError(
                f"problem=训练产物数据根不存在；cause={data_root}；"
                f"fix=先完成阶段 1 预处理（或核对角色名大小写）")
        linked, skipped, realigned = [], [], []
        for name in TrainPipeline._SERVE_DATA_DIRS + TrainPipeline._SERVE_DATA_OPTIONAL:
            link = os.path.join(char_root, name)
            target = os.path.join(data_root, name)
            if TrainPipeline._is_reparse_link(link):
                # 联接：指向本次角色数据→跳过；指向旧角色数据→重建对齐
                try:
                    cur = TrainPipeline._norm_link_path(os.readlink(link))
                except OSError:
                    cur = ""
                if cur == TrainPipeline._norm_link_path(target):
                    skipped.append(name)
                    continue
                try:
                    os.rmdir(link)  # 只删联接本身，不删目标数据
                    realigned.append(name)
                except OSError as oe:
                    raise RuntimeError(
                        f"problem=数据联接重对齐失败（{name}）；cause={oe}；"
                        f"fix=手动删除旧联接 {link} 后重新部署")
            elif os.path.exists(link):
                skipped.append(name)  # 真目录（用户手工资产）不动
                continue
            if not os.path.isdir(target):
                if name in TrainPipeline._SERVE_DATA_OPTIONAL:
                    skipped.append(name)  # gaze_data 缺失仅提示（gaze 可关）
                    continue
                raise FileNotFoundError(
                    f"problem=训练产物缺少 {name}/ 子目录；cause={target}；"
                    f"fix=重新执行阶段 1 预处理")
            r = subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                               capture_output=True, text=True)
            if r.returncode != 0 or not os.path.isdir(link):
                raise RuntimeError(
                    f"problem=数据目录联接创建失败（{name}）；"
                    f"cause={(r.stderr or r.stdout or '').strip()[:200]}；"
                    f"fix=手动运行 cmd /c mklink /J \"{link}\" \"{target}\"")
            linked.append(name)
        if not linked and not realigned:
            return f"推理数据子目录已齐全（{', '.join(skipped)}）"
        parts = []
        if linked:
            parts.append(f"推理数据联接：{', '.join(linked)} ← data/realface_train/{role_name}")
        if realigned:
            parts.append(f"跨角色重对齐：{', '.join(realigned)} ← data/realface_train/{role_name}")
        msg = "；".join(parts)
        if skipped:
            msg += f"（已有：{', '.join(skipped)}）"
        return msg

    # 部署互斥（Eng F6：防 deploy-vs-deploy 并发；回填链目标=权威库且临时名唯一，
    # 与本链按构造隔离，不在此锁内）
    _deploy_lock = threading.Lock()

    @staticmethod
    def _validate_full_ckpt_gen_key(cand_path: str):
        """gen 键 fail-closed 校验（T8/R3 F-7/Eng F12）。

        默认 weights_only=True 严格读键集（全量训练 ckpt=张量+原生容器应过严格
        模式）；严格失败且源件在自产白名单（ckpt_models 权威库）内 → 整载
        weights_only=False 回退（预期路径而非异常——训练态含非常规容器时严格
        模式拒载，与运行时加载端 models.py 同信任级）；白名单外 → 拒绝。
        """
        import torch

        try:
            return torch.load(cand_path, map_location="cpu", weights_only=True, mmap=True)
        except Exception:
            pass
        norm_parts = os.path.normpath(cand_path).casefold().split(os.sep)
        if "ckpt_models" in norm_parts:
            return torch.load(cand_path, map_location="cpu", weights_only=False)
        raise ValueError(
            f"Checkpoint 含非常规对象且不在自产白名单（ckpt_models）内，拒绝部署：{cand_path}")

    def _deploy_via_subprocess(self) -> str:
        """部署=runtime312 子进程（2027-01-02 装机修复，与 RVC 特征索引同模式）。

        apply_to_digital_human 进程内 `import torch` 做 gen 键 fail-closed
        校验——torch 在 build_frontend.py NOFOLLOW 重依赖排除名单，冻结主
        程序内 import 必败（1.3.3 装机实报"自动部署失败 Module 'torch' was
        actively excluded..."）。实现原样复用：utils/streamer_deploy.py 调
        同一 staticmethod，单一事实源不动；磁盘空间/原子换入/互斥锁校验
        全部保留。"""
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "streamer_deploy.py")
        cmd = [self.interpreter, "-u", script, self.role_name,
               str(self.iter_count), self._ckpt_rel or "-"]
        proc = subprocess.run(
            cmd, cwd=self.realface_dir, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=900,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = (proc.stdout or "").strip()
        for ln in out.splitlines():
            if ln.strip():
                self._log(f"[部署] {ln.strip()}", 4)
        if proc.returncode != 0:
            tail = ((proc.stderr or "") or out).strip()[-800:]
            raise RuntimeError(f"部署子进程未正常完成（rc={proc.returncode}）：{tail}")
        lines = [ln for ln in out.splitlines() if ln.strip()]
        return lines[-1] if lines else "部署完成"

    @staticmethod
    def apply_to_digital_human(role_name: str, character_dir: str = "",
                               iter_count: int = 30000,
                               ckpt_rel: str | None = None) -> str:
        """把训练产物应用到实时推理（打通"训练→开播"最后一公里）。

        2026-11-10 用户架构改造：部署目标=**tuber 角色库按角色名建包**——
        训练角色名即包名（训练"小王" → `tuber/小王/`），每角色一个数据包
        （checkpoint 权重部署副本+推理帧 junction+编排片段），多角色并存、
        画面设置按角色切换。character_dir 参数保留兼容旧调用但不再消费
        （部署目标由 role_name 决定）。

        映射（2026-09-24 迷你冒烟 strict 加载验证通过；2026-10-16 补数据联接；
        2026-12-11 终门 uc2a 改全量直部署）：
        - ckpt_models/<角色>/checkpoint/<最新>.pt **全量 ckpt 原子部署**
          → tuber/<角色>/checkpoint/new.pt（加载端读 ['gen'] 键，全量件直接兼容；
          移除 gen-only 提取环节——用户实测全量件推理质量更优，机制归档 T11）
        - 口型微调产物 audio2lip ckpt → tuber/<角色>/checkpoint/audio2lip.pt
          + ckpt_models/<角色>/audio2lip.pt（统一落位权威副本）
        - 推理数据子目录 orifra/count/metadata/facemark(+gaze_data)
          junction ← data/realface_train/<角色>/（缺了服务启动第 1 步即崩）

        Args:
            role_name: 训练角色名（=角色包目录名）
            character_dir: 已废弃（保留兼容旧调用签名；部署目标由 role_name 决定）
            iter_count: 底模微调 iter（定位产物文件名；ckpt_rel 未传时的旧假设）
            ckpt_rel: 底模产物相对 realface_dir 的路径（动态发现，优先于 iter_count 假设）

        Returns:
            成功消息；失败抛异常（调用方 catch 后 notify）。
        """
        import torch

        from utils.digital_human_models import tuber_root

        realface_dir = get_realface_dir()
        char_root = os.path.join(tuber_root(), role_name)
        ckpt_dir = os.path.join(char_root, "checkpoint")
        os.makedirs(ckpt_dir, exist_ok=True)

        # 1) 全量 ckpt 原子部署（2026-12-11 终门 uc2a：移除 gen-only 提取；
        #    仅自产 ckpt 校验，native S2）
        cand_path = (os.path.join(realface_dir, ckpt_rel) if ckpt_rel else
                     os.path.join(realface_dir, "ckpt_models", role_name, "checkpoint", f"{iter_count:06d}.pt"))
        if not os.path.exists(cand_path):
            raise FileNotFoundError(f"训练产物不存在：{cand_path}")
        cand = TrainPipeline._validate_full_ckpt_gen_key(cand_path)
        if not isinstance(cand, dict) or "gen" not in cand:
            raise ValueError(f"产物缺少 gen 键（非本编排器自产 ckpt？）：{cand_path}")

        # 空间预检（Eng F6：全量件 ≈3x gen-only，空间不足给明确报错）
        src_size = os.path.getsize(cand_path)
        _free = shutil.disk_usage(ckpt_dir).free
        if _free < int(src_size * 1.2):
            raise OSError(
                f"磁盘空间不足：部署全量 ckpt 需 ≥{src_size * 1.2 / 1048576:.0f}MB 可用，"
                f"仅剩 {_free / 1048576:.0f}MB（目标 {ckpt_dir}）")

        # 原子部署（R1 C2/Eng F6）：唯一临时名 → copy → os.replace 换入；
        # try/finally 清理临时件；PermissionError=报错即失败（旧件完好，不自动重试——
        # 服务持锁下自动重试注定再败），由操作员停服后重跑（R3 F-5）
        if not TrainPipeline._deploy_lock.acquire(blocking=False):
            raise RuntimeError("已有部署在进行中（部署互斥），请等待其完成后重试")
        new_pt_path = os.path.join(ckpt_dir, "new.pt")
        tmp_path = os.path.join(ckpt_dir, f".new.pt.tmp-{os.getpid()}-{int(time.time() * 1000)}")
        try:
            shutil.copy2(cand_path, tmp_path)
            try:
                os.replace(tmp_path, new_pt_path)
            except PermissionError as e:
                raise PermissionError(
                    f"部署换入失败（数字人服务运行中持有 new.pt 句柄，旧部署件完好无损）：{e}；"
                    f"请停止数字人服务后重新部署") from e
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            TrainPipeline._deploy_lock.release()

        # 2) 口型权重：统一落位优先（2026-11-09 用户设计：ckpt_models/{role}/
        #    audio2lip.pt=权威副本——中间文件清理会删 logs/Audio2Lip 时间戳目录，
        #    权威副本是部署链的唯一长期源）→ 数据包 checkpoint/audio2lip.pt
        #    （get_model_paths 约定：checkpoint/ 下 audio2lip.pt + new.pt 并排）。
        a2l_src = None
        unified_first = os.path.join(realface_dir, "ckpt_models", role_name, "audio2lip.pt")
        if os.path.isfile(unified_first):
            a2l_src = unified_first
        else:
            a2l_src = TrainPipeline._find_latest_a2l_ckpt(realface_dir, role_name)
        if a2l_src:
            a2l_dst = os.path.join(ckpt_dir, "audio2lip.pt")
            shutil.copy2(a2l_src, a2l_dst)
            unified = os.path.join(realface_dir, "ckpt_models", role_name, "audio2lip.pt")
            if os.path.abspath(a2l_src) != os.path.abspath(unified):
                os.makedirs(os.path.dirname(unified), exist_ok=True)
                shutil.copy2(a2l_src, unified)
            a2l_msg = f"口型权重 {a2l_src} → {a2l_dst}"
        else:
            a2l_msg = "未找到口型微调产物（audio2lip.pt 保持不变）"

        # 3) 推理数据子目录（2026-10-16 断层修复）：orifra/count/metadata/
        #    facemark(+gaze_data) junction 自训练产物——缺了 realtime_serve
        #    启动第 1 步即崩（orifra directory not found）
        data_msg = TrainPipeline._ensure_serve_data(char_root, role_name)

        return (
            f"已部署到角色库 tuber/{role_name}（全量 ckpt 原子部署 → {new_pt_path}；{a2l_msg}；{data_msg}）。"
            f"在『画面设置-数字人角色』选择 {role_name} 并重启服务后生效"
        )
