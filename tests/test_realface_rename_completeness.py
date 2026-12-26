# -*- coding: utf-8 -*-
"""RealFace 更名完整性守卫（autoplan main-autoplan-20261211-161023 T5，2026-12-11）。

锁定（Eng F1 高项）：活跃面零 `edtalk` 残留——**大小写不敏感**扫描（混合大小写
变体不漏网），allowlist=与 T1 替换脚本共同消费的「排除与保留清单」（路径级）。

扫描面=git 跟踪文件 ∪ 未跟踪非忽略文本文件；排除类：
- ③上游层（realface/ 内 upstream 代码——内容零改写，含 EDTalk 算法名/上游模型
  文件名/上游作者路径=预期保留）；
- 历史记录（CHANGELOG/specs/审查报告/开发记录/debug 笔记/fork 内历史 plan 文档
  ——uc1a 终门裁决保留原文）；
- 署名（docs/许可核查清单.md——EDTalk 上游许可署名，更名不解除许可义务）；
- 血统台账（realface/FORK_LEDGER.md——上游血统引用行保留，活跃行已手工更新）。

自指豁免面（Eng F13，文件级豁免+结构断言）：copy_realface.py（SOURCE_ROOT 上游
源目录+demo_EDTalk_A.py 上游文件名行）、Scripts/migrate_edtalk_to_realface.py
（脚本名即迁移语义）、本文件与迁移测试（旧键名=测试输入数据）。
"""
import ctypes
import io
import json
import os
import subprocess
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 与 T1 替换脚本同源的排除类（.gstack/tmp/autoplan/t1_replace.py 快照）
EXCLUDE_EXACT = {
    'realface/audio.py', 'realface/demo_EDTalk_A.py', 'realface/hparams.py',
    'realface/train_fine_tune.py', 'realface/FORK_LEDGER.md',
    'CHANGELOG.md', 'debug-msg-queue-ordering.md',
    '审查报告-长直播卡顿根因与不重启方案.md',
    'docs/架构审查报告-2026-10-31.md',
    'docs/许可核查清单.md',
    'data/migration_models_layout_report.json',
    'data/migration_realface_layout_report.json',
    'docs/队列机制调查报告-20261121.md',
    'realface/realtime_serve/GAZE_CORRECTION_PLAN.md',
    'realface/realtime_serve/GAZE_TIMING_PLAN.md',
    'realface/realtime_serve/OUTPUT_BUFFER_PLAN.md',
    'realface/realtime_serve/SEGMENT_SCHEDULER_PLAN.md',
    'realface/realtime_serve/PERFORMANCE_REPORT.md',
    # 自指豁免（Eng F13）：脚本名/测试输入即旧名语义
    'Scripts/migrate_edtalk_to_realface.py',
    'tests/test_realface_rename_completeness.py',
    # 2026-12-26 对账补收（#32 ckpt 改名批交互）：ckpt_paths.py=升级兼容
    # 解析单点——旧名令牌即其映射数据本体（#31/#32 零旧名守卫的「活引用
    # 白名单仅 ckpt_paths.py」同语义）；test_ckpt_rename.py=旧名测试输入
    # 数据（与迁移脚本/迁移测试豁免同构）。
    'realface/ckpt_paths.py',
    'tests/test_ckpt_rename.py',
}
EXCLUDE_PREFIX = (
    'realface/networks/', 'realface/datasets/', 'realface/train/', 'realface/fine_tune/',
    'realface/data_preprocess/', 'realface/face_detection/', 'realface/face_sr/',
    'realface/pytorch_gaze_redirection/', 'realface/UnityCapture-master/',
    'realface/test_data/', 'realface/ckpts', 'realface/ckpt_models', 'realface/logs/',
    'realface/train_progress/', 'specs/', 'docs/开发记录/',
    'docs/队列机制病症分诊表',
)

# 行级保留（Eng F13 结构断言载体：豁免文件内合法旧名必须命中这些形态）
COPY_SCRIPT = os.path.join(_ROOT, 'Scripts', 'copy_realface.py')


def _iter_scan_files():
    tracked = subprocess.run(['git', 'ls-files'], capture_output=True, cwd=_ROOT,
                             encoding='utf-8', errors='replace').stdout.splitlines()
    others = subprocess.run(['git', 'ls-files', '--others', '--exclude-standard'],
                            capture_output=True, cwd=_ROOT,
                            encoding='utf-8', errors='replace').stdout.splitlines()
    seen = set()
    for f in [x.replace('\\', '/') for x in tracked + others if x.strip()]:
        if f in seen:
            continue
        seen.add(f)
        if f in EXCLUDE_EXACT or f.startswith(EXCLUDE_PREFIX):
            continue
        p = os.path.join(_ROOT, f.replace('/', os.sep))
        try:
            if os.path.getsize(p) > 8 * 1024 * 1024:
                continue
            raw = open(p, 'rb').read()
        except OSError:
            continue
        for enc in ('utf-8', 'gbk'):
            try:
                yield f, raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue  # binary skip


def _protected_line(path, line):
    """行级保留谓词（镜像 T1 替换脚本 protected_line——两份清单共同消费）。"""
    if path == 'Scripts/copy_realface.py':
        return ('SOURCE_ROOT' in line or 'demo_EDTalk_A.py' in line
                or 'EDTalk 一键复制' in line)  # 上游血统 banner（边界表保留）
    if path == 'Scripts/build_dist.py':
        # 上游 demo 文件名引用（打包 ROOT_FILES 清单/导入清理名单，2026-12-25
        # compile-protect 批新增）——与 copy_realface.py 的 demo_EDTalk_A.py
        # 豁免同语义：上游血统引用行保留，非命名漂移
        return 'demo_EDTalk_A' in line
    if path == 'frontend/config/settings.py':
        # T3 迁移区域整域豁免（Eng F13）：edtalk 令牌=迁移输入数据；结构断言
        # 由 test_settings_edtalk_only_in_migration_region 承载（区域外零残留）
        return 'edtalk' in line.lower()
    if path == 'TODOS.md':
        # 残余清理核对待办行（12-14 音画卡顿终局批登记）：讨论「清理 edtalk
        # 残余」的待办本体必然含该词——清理工作项自引用，与迁移脚本文件名
        # 豁免同语义（更名语义本体）；非命名漂移。
        return 'edtalk 残余清理核对' in line
    return False


def test_rename_completeness_zero_residual():
    """Eng F1（high）：活跃面大小写不敏感零 edtalk 残留（allowlist 制）。"""
    residuals = []
    for f, text in _iter_scan_files():
        # 自引用豁免：迁移脚本文件名（更名语义本体）在任意文件中的引用
        text = text.replace('migrate_edtalk_to_realface', '')
        lines = [ln for ln in text.splitlines() if not _protected_line(f, ln)]
        if 'edtalk' in '\n'.join(lines).lower():
            residuals.append(f)
    assert residuals == [], (
        f'活跃面存在 edtalk 残留（大小写不敏感）——须入映射矩阵/排除与保留清单或修复：{residuals[:10]}')


def test_copy_script_retention_literals_structured():
    """Eng F13 结构断言：copy_realface.py 的 SOURCE_ROOT 上游行与 demo_EDTalk_A.py
    上游文件名行必须保留（上游重复制链完整性，不变量 6）——文件级豁免不得腐化。"""
    with io.open(COPY_SCRIPT, encoding='utf-8') as f:
        src = f.read()
    assert 'SOURCE_ROOT' in src and r'D:\AI\EDTalk' in src, 'SOURCE_ROOT 上游源目录行丢失'
    assert 'demo_EDTalk_A.py' in src, '上游文件名 demo_EDTalk_A.py 清单项丢失'
    # 目标路径必须已更名（目的地随目录层更名）
    assert 'TARGET_ROOT' in src and '"realface"' in src.replace("'", '"'), 'TARGET_ROOT 未随更名'


def test_gitignore_sync_no_untracked_realface_data():
    """Eng F10：改名后 git status 不得出现 models/realface/**、data/realface_train/
    等未忽略路径（否则 20GB 数据一次 git add -A 入库）。"""
    out = subprocess.run(['git', 'status', '--porcelain'], capture_output=True, cwd=_ROOT,
                         encoding='utf-8', errors='replace').stdout
    bad = [l for l in out.splitlines()
           if l.startswith('??') and ('models/realface' in l or 'data/realface' in l
                                      or l.strip() == 'config.json')]
    assert bad == [], f'存在未忽略的更名数据路径/在产配置：{bad}'
    # config.json 必须 check-ignore（Eng F11：含密钥/webhook）
    r = subprocess.run(['git', 'check-ignore', 'config.json'], capture_output=True, cwd=_ROOT)
    assert r.returncode == 0, '/config.json 未被 .gitignore 忽略（敏感泄漏面）'


def test_config_json_zero_edtalk_residual():
    """R3 F-2 兜底：用户在产 config.json 迁移后零 edtalk 残留（T3 代码层迁移已执行）。"""
    cfg = os.path.join(_ROOT, 'config.json')
    if not os.path.exists(cfg):
        import pytest
        pytest.skip('无在产 config.json（干净环境）')
    text = io.open(cfg, encoding='utf-8').read()
    assert 'edtalk' not in text.lower(), 'config.json 仍含 edtalk——T3 迁移未执行或枚举外键残留'


def test_baseline_ids_reference_existing_files():
    """基线键匹配守卫（Eng F10）：_baseline_known_failures.json 的用例 ID 所在
    测试文件必须存在（防更名后基线静默失配）。"""
    bf = os.path.join(_ROOT, 'tests', '_baseline_known_failures.json')
    with io.open(bf, encoding='utf-8') as f:
        data = json.load(f)
    ids = data if isinstance(data, list) else data.get('known_failures') or list(data.keys())
    missing_files = set()
    for item in ids:
        s = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        for tok in s.replace('::', '::').split('::'):
            if tok.endswith('.py'):
                if not os.path.exists(os.path.join(_ROOT, 'tests', tok)) and \
                   not os.path.exists(os.path.join(_ROOT, tok)):
                    missing_files.add(tok)
    assert missing_files == set(), f'基线引用的测试文件不存在（更名失配）：{missing_files}'


def test_dist_manifest_contains_migrate_script():
    """Eng F14：迁移脚本必须进发行包 ROOT_FILES（升级文档引用的文件必须在目标机存在）。"""
    with io.open(os.path.join(_ROOT, 'Scripts', 'build_dist.py'), encoding='utf-8') as f:
        src = f.read()
    assert 'Scripts/migrate_edtalk_to_realface.py' in src, \
        'build_dist ROOT_FILES 缺迁移脚本（机构包升级路径断裂）'
    assert os.path.exists(os.path.join(_ROOT, 'Scripts', 'migrate_edtalk_to_realface.py'))


def test_junction_topology_post_migration():
    """T4 后置：junction 拓扑与更名后磁盘态一致（T7 冒烟的自动化前置）。"""
    ckpts = os.path.join(_ROOT, 'realface', 'ckpts')
    if not os.path.exists(ckpts):
        pytest.skip(
            '环境缺项：realface/ckpts junction 为装机拓扑（首启 webui.py '
            '_ensure_junctions 重建，zip 不携带链接）——fresh worktree 无 '
            'models/realface 目标，重建无意义；部署机/装机树有效')
    attr = ctypes.windll.kernel32.GetFileAttributesW(ckpts)
    assert attr & 0x400, 'realface/ckpts 非 reparse point'
    assert os.path.realpath(ckpts).casefold().endswith('models\\realface'), \
        f'ckpts 目标未随更名：{os.path.realpath(ckpts)}'
    # 权威库/部署包/底模三处在位
    assert os.path.isdir(os.path.join(_ROOT, 'realface', 'ckpt_models', 'WY', 'checkpoint'))
    assert os.path.isdir(os.path.join(_ROOT, 'models', 'realface'))


# ---------- T3 config 迁移函数单测（Eng F10：fresh/仅旧/双键/重入/备份） ----------

def _mk_cfg(tmp_path, body):
    p = tmp_path / 'config.json'
    p.write_text(body, encoding='utf-8', newline='')
    return p


def _load_settings(p):
    sys.path.insert(0, _ROOT)
    from frontend.config.settings import Settings
    return Settings(str(p))


def test_migrate_fresh_no_old_keys_noop(tmp_path):
    """fresh（无旧键）→ 零改动 no-op。"""
    body = '{"realface_realtime": {"enable": true}, "visual_body": "realface_realtime"}'
    p = _mk_cfg(tmp_path, body)
    _load_settings(p)
    assert p.read_text(encoding='utf-8') == body  # 字节不变


def test_migrate_old_keys_text_level(tmp_path):
    """仅旧键 → 文本级迁移（键序/格式零漂移）+ visual_body 值同步。"""
    body = ('{\n  "visual_body": "edtalk_realtime",\n'
            '  "edtalk_realtime": {"enable": true},\n'
            '  "paths": {"edtalk_ckpts": ""}\n}')
    p = _mk_cfg(tmp_path, body)
    _load_settings(p)
    out = p.read_text(encoding='utf-8')
    assert '"realface_realtime"' in out and '"edtalk_realtime"' not in out
    assert '"realface_ckpts"' in out and '"edtalk_ckpts"' not in out
    assert '"visual_body": "realface_realtime"' in out
    assert out.index('"visual_body"') < out.index('"realface_realtime"')  # 键序保持
    backups = list(tmp_path.glob('config.json.bak_realface_*'))
    assert len(backups) == 1 and 'edtalk_realtime' in backups[0].read_text(encoding='utf-8')


def test_migrate_dual_key_new_wins(tmp_path):
    """Eng F5②：双键并存 → 新键优先删旧键（JSON-aware 兜底路径）。"""
    body = ('{"visual_body": "realface_realtime", '
            '"realface_realtime": {"enable": true, "buffer_frames": 24}, '
            '"edtalk_realtime": {"enable": false, "buffer_frames": 8}}')
    p = _mk_cfg(tmp_path, body)
    s = _load_settings(p)
    out = json.loads(p.read_text(encoding='utf-8'))
    assert 'edtalk_realtime' not in out
    assert out['realface_realtime']['enable'] is True  # 新键值保留（旧键删除而非覆盖）
    assert out['realface_realtime']['buffer_frames'] == 24
    assert s._config['realface_realtime']['buffer_frames'] == 24


def test_migrate_idempotent_rerun(tmp_path):
    """重入幂等：迁移后二次 load 零改动。"""
    body = '{"visual_body": "edtalk_realtime", "edtalk_realtime": {"enable": true}}'
    p = _mk_cfg(tmp_path, body)
    _load_settings(p)
    after_first = p.read_text(encoding='utf-8')
    _load_settings(p)
    assert p.read_text(encoding='utf-8') == after_first
    assert list(tmp_path.glob('config.json.bak_realface_*'))  # 仍只有一个备份
    assert len(list(tmp_path.glob('config.json.bak_realface_*'))) == 1


def test_migrate_broken_json_hard_fail_semantics(tmp_path):
    """损坏 JSON → 硬失败保留损坏副本（load 既有语义不被迁移路径吞掉）。"""
    p = _mk_cfg(tmp_path, '{"edtalk_realtime": {"enable": true}} broken')
    with __import__('pytest').raises(RuntimeError, match='配置文件解析失败'):
        _load_settings(p)
    assert p.read_text(encoding='utf-8').startswith('{')  # 原件未被迁移改写
    assert list(tmp_path.glob('config.corrupt-*')), '损坏副本未保留'


def test_settings_edtalk_only_in_migration_region():
    """结构断言（Eng F13）：settings.py 的 edtalk 令牌只允许出现在 T3 迁移
    代码区（_REALFACE_KEY_TOKENS → _migrate_realface_keys 方法体）内。"""
    with io.open(os.path.join(_ROOT, 'frontend', 'config', 'settings.py'),
                 encoding='utf-8') as f:
        src = f.read()
    start = src.index('def load(')
    end = src.index('def save(', start)
    region, outside = src[start:end], src[:start] + src[end:]
    assert 'edtalk' in region.lower(), '迁移区域丢失（守卫基准漂移）'
    assert 'edtalk' not in outside.lower(), \
        'settings.py 迁移区域外存在 edtalk 残留（超范围自指豁免）'
