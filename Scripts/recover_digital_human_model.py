# -*- coding: utf-8 -*-
"""数字人角色权威库恢复/审计工具（R2 批次 2026-12-08；/autoplan
main-autoplan-20261208-165901 终门 rec 批准）。

**核心逻辑全部在 utils/digital_human_models.py**（E5：audit_role_sources /
backfill_authority_from_package / evaluate_external_source 纯函数路径参数化）——
本脚本仅 CLI 包装；UI 与测试同源调用，禁止反向 import Scripts/。

用法（仓库根，runtime312 解释器）：
    python Scripts/recover_digital_human_model.py --audit-all
    python Scripts/recover_digital_human_model.py --dry-run
    python Scripts/recover_digital_human_model.py --execute
    python Scripts/recover_digital_human_model.py --remove-links
    python Scripts/recover_digital_human_model.py --execute --role WY \
        --source D:\\AI\\RealFace\\ckpt_models\\wy_runC\\checkpoint\\035000.pt

子命令语义（R2 定案）：
  --audit-all     全角色双源审计矩阵（权威库/包权重/工作区/口型权重四列
                  +代次/ctime 对比列 E7+告警清单）
  --dry-run       恢复预演：源评估结论+回填/junction 计划清单，不落盘
  --execute       执行恢复（源评估择优→回填→工作区反向 junction；幂等）
  --remove-links  仅摘工作区侧 junction（阶段 1 重训前置，E1 配套）

顺序门（R2⑧，fail-closed）：--execute 前自检 delete_digital_human_model 已含
工作区摘链实现（源码断言 _unlink_junctions + validate_role_name）——R3 未合入
即拒绝执行，防「先建 junction 后被旧删除链穿毁」的毁灭窗口（Eng F4）。

**阶段 2-4 只读核实记录（R2⑨）**：训练编排阶段 2/3/4 仅以 --datapath 读
count/orifra 等（utils/train_streamer/pipeline.py 阶段命令构造，写入面仅
ckpt_models/ 与 logs/）——工作区反向 junction 下的五目录在续训（不含阶段 1）
中为只读消费；阶段 1 含就地重写，由 preflight junction 检测（E1）拒绝。

**包内五目录来源判定（R2⑨）**：models/tuber/wy/{orifra,count,metadata,
facemark,gaze_data} 为真实目录（2026-12-08 PowerShell LinkType 实证，非
junction）；段目录结构（orifra/{段}/count/帧序列）与 data/realface_train 训练
产物布局同构（2026-11-04 部署批次产物，mtimes 早于 11-10 重训）——判定为
训练代数据的部署副本。续训质量折损可能：若其帧参数与外部原始数据集处理
代次不一致，续训起点质量可能低于原训练；判定方法=对比段目录结构与数量
（--dry-run 输出）与外部 D:\\AI\\RealFace\\wy 数据集结构。
"""
import argparse
import inspect
import json
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")  # GBK 控制台安全输出（✔/✖/⚠）

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import digital_human_models as dhm  # noqa: E402
from utils.my_log import logger  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_ROLE = "WY"
# 外部候选源默认位置（R2①；REALFACE_EXT_CKPT 环境变量可覆盖——测试注入用）
DEFAULT_EXT_DIR = r"D:\AI\RealFace\ckpt_models\wy_runC\checkpoint"


def _load_config() -> dict:
    p = os.path.join(REPO_ROOT, "config.json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _order_gate() -> bool:
    """R2⑧ 顺序门：delete 实现须已含工作区摘链+角色名校验（R3 合入标志）。"""
    src = inspect.getsource(dhm.delete_digital_human_model)
    ok = "_unlink_junctions" in src and "validate_role_name" in src
    if not ok:
        print("✗ 顺序门未过：delete_digital_human_model 缺工作区摘链实现（R3 未合入？）"
              "——拒绝执行恢复（fail-closed，防旧删除链穿毁 junction 目标）")
    return ok


def _find_external_source() -> str:
    env = os.environ.get("REALFACE_EXT_CKPT")
    if env and os.path.isfile(env):
        return env
    d = DEFAULT_EXT_DIR
    if os.path.isdir(d):
        pts = [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".pt")]
        if pts:
            return max(pts, key=os.path.getmtime)
    return ""


def _print_audit(cfg, args):
    audit = dhm.audit_role_sources(cfg, tuber_root_arg=args.tuber_root,
                                   realface_dir=args.realface_dir)
    header = (f"{'角色':<10}{'状态':<14}{'权威库底模':<10}{'权威库口型':<10}"
              f"{'包new.pt':<9}{'包口型':<8}{'GB':>6}{'工作区':<8}"
              f"{'权威库mtime':<20}{'包mtime':<20}")
    print(header)
    print("-" * len(header))
    for r in audit["roles"]:
        print(f"{r['role']:<10}{r['state']:<14}"
              f"{'✔' if r['authority_ok'] else '✖':<10}"
              f"{'✔' if os.path.isfile(r.get('model_dir', '') + '/audio2lip.pt') else '✖':<10}"
              f"{'✔' if r['pkg_ok'] else '✖':<9}"
              f"{'✔' if r['pkg_ok'] else '✖':<8}"
              f"{r['model_gb']:>6}{r['workspace_exists'] and '在' or '缺':<8}"
              f"{(r['authority_mtime'] and __import__('time').strftime('%Y-%m-%d %H:%M', __import__('time').localtime(r['authority_mtime']))) or '-':<20}"
              f"{(r['pkg_mtime'] and __import__('time').strftime('%Y-%m-%d %H:%M', __import__('time').localtime(r['pkg_mtime']))) or '-':<20}")
    print()
    if audit["alerts"]:
        print("告警：")
        for a in audit["alerts"]:
            print(f"  ⚠ {a}")
    else:
        print("告警：无（全角色双源一致）")
    return audit


def _plan_recover(role, cfg, args):
    """源评估择优（E8 定案规则）+ 回填/junction 计划。返回 (choice, plan dict)。"""
    ext = args.source or _find_external_source()
    pkg = dhm._resolve_data_pkg(role, args.tuber_root)
    if not pkg:
        print(f"✗ 部署包不存在：tuber/{role}（无回填源）")
        return None, {}
    pkg_new_mtime = os.path.getmtime(os.path.join(pkg, "checkpoint", "new.pt")) \
        if os.path.isfile(os.path.join(pkg, "checkpoint", "new.pt")) else 0.0
    choice, reason, ev = "gen_only", "", {}
    if ext:
        ev = dhm.evaluate_external_source(ext)
        if ev.get("state") == "full_state":
            if ev.get("mtime", 0) >= pkg_new_mtime:
                choice = "full_state"
                reason = (f"全状态源不早于部署导出件（源 {ev.get('iter_hint')} 代/"
                          f"mtime {ev.get('mtime', 0):.0f} ≥ 包 {pkg_new_mtime:.0f}）"
                          "——采用全状态回填（trainer.resume 可用）")
            else:
                reason = ("全状态源早于部署导出件（可能旧代次）——回退 gen-only 回填"
                          "（防续训起点回退；如确认需旧代次请显式 --execute --source）")
        elif ev.get("state") == "gen_only":
            reason = "外部源仅含 gen 键（等同部署件）——回退 gen-only 回填"
        else:
            reason = f"外部源不可用（state={ev.get('state')}）——回退 gen-only 回填"
    else:
        reason = "未发现外部候选源——gen-only 回填（包权重）"
    plan = {
        "role": role, "pkg": pkg, "choice": choice, "reason": reason,
        "ext": ext, "eval": ev,
        "dst_ckpt_dir": os.path.join(
            args.realface_dir or dhm._realface_root(), "ckpt_models", role, "checkpoint"),
        "junction_targets": {},
    }
    for sub in dhm._JUNCTION_SUBDIRS:
        target = os.path.join(pkg, sub)
        if os.path.isdir(target):
            plan["junction_targets"][sub] = target
    return choice, plan


def _execute_recover(role, cfg, args):
    choice, plan = _plan_recover(role, cfg, args)
    if not plan:
        return 1
    print(f"择优结论：{plan['reason']}")
    dst_ckpt = plan["dst_ckpt_dir"]
    # E3 单 .pt 不变式（全状态分支名=原 iter 名，代次可见）
    if choice == "full_state":
        iter_name = os.path.basename(plan["ext"])
        existing = [f for f in (os.listdir(dst_ckpt) if os.path.isdir(dst_ckpt) else [])
                    if f.endswith(".pt") and f != iter_name]
        if existing:
            print(f"✗ 单 .pt 不变式：{dst_ckpt} 已存在 {', '.join(existing)}——"
                  "拒绝回填（防 max(pts) 字典序误删/误选；请先人工处置）")
            return 1
        os.makedirs(dst_ckpt, exist_ok=True)
        import shutil
        dst = os.path.join(dst_ckpt, iter_name)
        if not (os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(plan["ext"])):
            shutil.copy2(plan["ext"], dst)
            print(f"✓ 全状态回填：{plan['ext']} → {dst}")
        else:
            print(f"⏭ 幂等跳过：{dst} 已存在且一致")
        pkg_a2l = os.path.join(plan["pkg"], "checkpoint", "audio2lip.pt")
        if os.path.isfile(pkg_a2l):
            dst_a2l = os.path.join(os.path.dirname(dst_ckpt), "audio2lip.pt")
            shutil.copy2(pkg_a2l, dst_a2l)
            print(f"✓ 口型权重回填：{pkg_a2l} → {dst_a2l}")
    else:
        r = dhm.backfill_authority_from_package(role, tuber_root_arg=args.tuber_root,
                                                realface_dir=args.realface_dir)
        if not r["ok"]:
            print(f"✗ gen-only 回填失败：{r['error']}")
            return 1
        if r["copied"]:
            print(f"✓ gen-only 回填：copy={len(r['copied'])} skip={len(r['skipped'])}")
        else:
            print("⏭ 幂等跳过：权威库已与部署包一致")

    # 工作区反向 junction（幂等；真目录=手工资产不动）
    ws_root = dhm._train_root(args.realface_dir)
    ws_role = dhm._find_casefold(ws_root, role) or os.path.join(ws_root, role)
    import _winapi
    for sub, target in plan["junction_targets"].items():
        link = os.path.join(ws_role, sub)
        if os.path.isjunction(link):
            print(f"⏭ junction 已在：{link} → {target}")
            continue
        if os.path.exists(link):
            print(f"⚠ {link} 为真实目录（手工资产）——不动，跳过")
            continue
        os.makedirs(ws_role, exist_ok=True)
        _winapi.CreateJunction(target, link)
        print(f"✓ 反向 junction：{link} → {target}")
    print("质量提示（R2⑨）：包内五目录判定为训练代数据的部署副本；若与外部原始"
          "数据集处理代次不一致，续训起点质量可能低于原训练——续训前请核对 "
          "--dry-run 输出的段目录结构。")
    return 0


def main():
    ap = argparse.ArgumentParser(description="数字人角色权威库恢复/审计工具（R2）")
    ap.add_argument("--audit-all", action="store_true", help="全角色双源审计矩阵")
    ap.add_argument("--dry-run", action="store_true", help="恢复预演（不落盘）")
    ap.add_argument("--execute", action="store_true", help="执行恢复")
    ap.add_argument("--remove-links", action="store_true",
                    help="仅摘工作区侧 junction（阶段 1 重训前置）")
    ap.add_argument("--role", default=DEFAULT_ROLE)
    ap.add_argument("--source", default="", help="显式全状态源路径（035000.pt 等）")
    ap.add_argument("--tuber-root", default=None)
    ap.add_argument("--realface-dir", default=None)
    ap.add_argument("--workspace-root", default=None)
    args = ap.parse_args()
    cfg = _load_config()
    role = args.role

    if args.audit_all:
        _print_audit(cfg, args)
        return 0

    if args.remove_links:
        ws_root = args.workspace_root or dhm._train_root(args.realface_dir)
        ws_role = dhm._find_casefold(ws_root, role) or os.path.join(ws_root, role)
        links = dhm.find_workspace_junctions(ws_role)
        if not links:
            print(f"工作区无 junction（{ws_role}）——无需摘链")
            return 0
        for p in links:
            os.rmdir(p)
            print(f"✓ 已摘：{p}")
        return 0

    if args.dry_run or args.execute:
        err = dhm.validate_role_name(role)
        if err:
            print(f"✗ {err}")
            return 1
        if args.execute and not _order_gate():
            return 1
        choice, plan = _plan_recover(role, cfg, args)
        if not plan:
            return 1
        print(f"择优结论：{plan['reason']}")
        print("回填计划：")
        for k, v in plan["junction_targets"].items():
            print(f"  junction {os.path.join(dhm._train_root(args.realface_dir), role, k)} → {v}")
        if choice == "full_state":
            print(f"  copy {plan['ext']} → {plan['dst_ckpt_dir']}\\{os.path.basename(plan['ext'])}"
                  "（全状态，trainer.resume 可用）")
        else:
            print(f"  copy 包 checkpoint/new.pt → {plan['dst_ckpt_dir']}\\{dhm.FULL_CKPT_BACKFILL_NAME}"
                  "（包 new.pt 副本=全量 ckpt，仅显示与重部署源）")
        print(f"  copy 包 checkpoint/audio2lip.pt → {os.path.dirname(plan['dst_ckpt_dir'])}\\audio2lip.pt")
        if args.dry_run:
            print("（--dry-run：未落盘）")
            return 0
        return _execute_recover(role, cfg, args)

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
