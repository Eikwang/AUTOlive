# -*- coding: utf-8 -*-
"""磁盘态迁移：EDTalk→RealFace 更名批次（autoplan main-autoplan-20261211-161023 T4）。

迁移项（幂等可重入）：
  1. models/edtalk/            → models/realface/
  2. data/edtalk_train/        → data/realface_train/
  3. data/edtalk_runtime.json  → data/realface_runtime.json
  4. data/edtalk_materials_meta.json → data/realface_materials_meta.json
  5. junction 重建（Eng F7 枚举式）：扫 models/ data/ realface/ 树全部指向
     旧目标（models/edtalk、data/edtalk_train）的 reparse point，逐个在
     新目标重建；未知目标悬挂 junction 记报告 ERROR 非静默。

前置自检（S2/GAP）：数字人服务未运行（8000/8080/8082 探活，任一在线即拒）。
--reverse：反向迁移（回滚可逆性——S9）。报告：data/migration_realface_layout_report.json。
"""
import argparse
import ctypes
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time

_THIS = os.path.abspath(__file__)
_PARENT = os.path.dirname(_THIS)


def _resolve_repo_root() -> str:
    """安装根解析：仓库 Scripts/ 布局与发行包根平铺布局双兼容（Eng F14）。

    仓库内：Scripts/x.py → 父目录即仓库根。发行包：build_dist ROOT_FILES 按
    basename 平铺到包根，脚本与 AUTOlive.exe/runtime312 同级——安装根=脚本
    所在目录（此前固定取祖父目录，包内解析到盘根，升级命令必败）。"""
    for candidate in (_PARENT, os.path.dirname(_PARENT)):
        if (os.path.isdir(os.path.join(candidate, 'models'))
                and (os.path.isfile(os.path.join(candidate, 'AUTOlive.exe'))
                     or os.path.isdir(os.path.join(candidate, 'runtime312')))):
            return candidate
    return os.path.dirname(_PARENT)


REPO = _resolve_repo_root()

PAIRS = [
    ('models/edtalk', 'models/realface'),
    ('data/edtalk_train', 'data/realface_train'),
    ('data/edtalk_runtime.json', 'data/realface_runtime.json'),
    ('data/edtalk_materials_meta.json', 'data/realface_materials_meta.json'),
]
JUNCTION_SCAN_ROOTS = ('models', 'data', 'realface')
OLD_TARGET_FRAGMENTS = ('models/edtalk', 'data/edtalk_train')
REPORT_PATH = 'data/migration_realface_layout_report.json'

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(errors='replace')


def is_reparse(p):
    try:
        return bool(ctypes.windll.kernel32.GetFileAttributesW(p) & 0x400)
    except Exception:
        return False


def junction_target(p):
    """读 junction 目标（ DEVICE_PATH ；退化用 realpath）。"""
    try:
        import winreg  # noqa: F401
    except Exception:
        pass
    try:
        import subprocess
        r = subprocess.run(['fsutil', 'reparsepoint', 'query', p],
                           capture_output=True, encoding='utf-8', errors='replace')
        for line in (r.stdout or '').splitlines():
            if 'DEVICE_PATH' in line or '目标' in line:
                v = line.split(':', 1)[1].strip()
                if v:
                    return v
    except Exception:
        pass
    try:
        return os.path.realpath(p)
    except Exception:
        return None


def services_running():
    """前置自检：数字人服务在线探测（8000=realtime_serve/8080=webui/8082=控制面）。"""
    busy = []
    for port in (8000, 8080, 8082):
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=1):
                busy.append(port)
        except OSError:
            pass
    return busy


def scan_junctions():
    """枚举扫描根下全部 reparse point（Eng F7：枚举式，非重推导）。"""
    found = []
    for root in JUNCTION_SCAN_ROOTS:
        rp = os.path.join(REPO, root)
        if not os.path.isdir(rp):
            continue
        for dirpath, dirnames, _ in os.walk(rp, topdown=True):
            for d in list(dirnames):
                full = os.path.join(dirpath, d)
                if is_reparse(full):
                    tgt = junction_target(full)
                    found.append({'path': os.path.relpath(full, REPO), 'target': tgt})
                    dirnames.remove(d)  # 不深入 junction 内部
    return found


def migrate(reverse=False):
    report = {'time': time.strftime('%Y-%m-%d %H:%M:%S'), 'direction': 'realface' if not reverse else 'edtalk',
              'renamed': [], 'skipped': [], 'junctions_rebuilt': [], 'junctions_error': [], 'ok': True}

    busy = services_running()
    if busy:
        report['ok'] = False
        report['error'] = f'数字人服务运行中（端口 {busy}）——先停止服务再迁移（RUNBOOK：停服→更名→迁移→起服）'
        return report

    pairs = [(os.path.join(REPO, new), os.path.join(REPO, old)) if reverse
             else (os.path.join(REPO, old), os.path.join(REPO, new))
             for old, new in PAIRS]
    for src, dst in pairs:
        if os.path.exists(dst):
            report['skipped'].append(f'{dst}（目标已在，幂等跳过）')
            continue
        if not os.path.exists(src):
            report['skipped'].append(f'{src}（源不存在，幂等跳过）')
            continue
        os.rename(src, dst)
        report['renamed'].append(f'{src} → {dst}')

    # junction 重建：枚举现存 reparse point，目标含旧片段→重建到新目标
    frag_pairs = [('models/edtalk', 'models/realface'), ('data/edtalk_train', 'data/realface_train')]
    if reverse:
        frag_pairs = [(n, o) for o, n in frag_pairs]
    for j in scan_junctions():
        tgt = (j['target'] or '').replace('/', '\\')
        hit = None
        for old_f, new_f in frag_pairs:
            of = old_f.replace('/', '\\')
            nf = new_f.replace('/', '\\')
            if of in tgt:
                hit = tgt.replace(of, nf, 1)
                break
        if hit is None:
            if not os.path.exists(tgt):
                report['junctions_error'].append(
                    f"{j['path']} → {tgt}（悬挂且非本批旧目标——人工处置，不静默）")
            continue  # 目标正常且与本批无关
        full = os.path.join(REPO, j['path'])
        if not is_reparse(full):
            report['junctions_error'].append(f"{j['path']}（预期 junction 但已非 reparse point——跳过重建）")
            continue
        try:
            os.rmdir(full)  # junction 移除不触及目标（Windows reparse 语义）
        except OSError as e:
            report['junctions_error'].append(f"{j['path']}（移除失败：{e}）")
            continue
        os.makedirs(os.path.dirname(full), exist_ok=True)
        subprocess.run(['cmd', '/c', 'mklink', '/J', full, hit], capture_output=True)
        report['junctions_rebuilt'].append(f"{j['path']} → {hit}")

    # 期望 junction 缺失重建（幂等：中断残留自愈——首次跑在 mklink 前中断即此态）
    expected = [('realface/ckpts', 'models/realface')] if not reverse else \
               [('realface/ckpts', 'models/edtalk')]
    for rel, tgt in expected:
        full = os.path.join(REPO, rel.replace('/', os.sep))
        tgt_abs = os.path.join(REPO, tgt.replace('/', os.sep))
        if os.path.exists(full):
            continue
        if not os.path.isdir(tgt_abs):
            report['junctions_error'].append(f'{rel}（期望重建但目标 {tgt} 不存在）')
            continue
        os.makedirs(os.path.dirname(full), exist_ok=True)
        subprocess.run(['cmd', '/c', 'mklink', '/J', full, tgt_abs], capture_output=True)
        report['junctions_rebuilt'].append(f'{rel} → {tgt}（期望缺失重建）')

    # 迁移末自检（Eng F9①）：磁盘态与代码期望一致
    checks = []
    for _, new in (PAIRS if not reverse else [(n, o) for o, n in PAIRS]):
        checks.append((new, os.path.exists(os.path.join(REPO, new))))
    report['self_check'] = {k: v for k, v in checks}
    report['ok'] = all(report['self_check'].values()) and not report['junctions_error']

    os.makedirs(os.path.dirname(os.path.join(REPO, REPORT_PATH)), exist_ok=True)
    with io.open(os.path.join(REPO, REPORT_PATH), 'w', encoding='utf-8') as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--reverse', action='store_true', help='反向迁移（回滚 realface→edtalk）')
    ap.add_argument('--scan-only', action='store_true', help='仅枚举 junction 现状')
    args = ap.parse_args()
    if args.scan_only:
        print(json.dumps(scan_junctions(), ensure_ascii=False, indent=2))
        return
    r = migrate(reverse=args.reverse)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    sys.exit(0 if r.get('ok') else 1)


if __name__ == '__main__':
    main()
