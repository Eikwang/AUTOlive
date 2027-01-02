# -*- coding: utf-8 -*-
"""
数字人模型统一管理数据层（2026-11-10 架构改造：tuber 角色库）。

用户设计（三轮演进终态）：
- **tuber 角色库**（仓库根 `tuber/`）：**每角色一个子目录**——checkpoint
  权重部署副本（new.pt+audio2lip.pt）+ 推理帧 junction（orifra/count/
  metadata/facemark/gaze_data → data/realface_train/{role}）+ **动作编排
  片段**（orifra/{段} 等同套结构）。**数字人服务/动作编排/模型管理全链
  按此目录消费**。
- **config.realface_realtime.character_dir 语义升级**：从"固定目录名"升级为
  "**当前启用角色**"——画面设置选角色=写此键，编排片段落位/服务启动/
  管理清单全链跟随（训练 A/B/C 三个角色 = tuber 下三个子目录，选 A 则
  编排片段进 tuber/A、服务加载 tuber/A）。
- **部署目标=角色包创建**：训练角色名即包名（训练"小王" → `tuber/小王/`）。
- **ckpt_models 保留为训练产物权威库**（管理区块显示/重部署恢复源）；
  训练收尾自动清中间文件只清 ckpt_models/logs 侧。

2026-12-08 双源口径批次（/autoplan main-autoplan-20261208-165901 终门 rec）：
- **R1**：清单三项状态（底模/口型/GB）改「权威库优先、部署包回退」双源判定；
  权威库缺失但包权重在位=仍可用（显式 authority_missing 标注，禁「无底模」误导）。
- **单源裁决（R7）**：可服务性权威=部署包 tuber/{role}（服务/编排/启动校验
  /切换校验全消费包）；可训练性权威=ckpt_models/{role}（续训/重部署源）。
  四态矩阵（R4）为过渡期护栏，对账后收敛「双全」常态。
- **R3**：删除 fail-closed——任一目标失败即中止后续并完整上报（11-10 事故
  根因=吞错继续删）；预检=角色名校验+双源 *.pt 逐文件独占打开试探（E2：
  win32 CreateFileW share_mode=0，CRT/os.open 探不出普通共享读句柄）。
- **R6/R2⑦/E7**：audit_role_sources 全角色双源审计矩阵（纯函数），含
  代次/ctime 对比列与告警清单——分叉一出现即报警（检测型兜底守卫）。
- **R2①/R7**：backfill_authority_from_package 包→权威库回填核心（幂等，
  E3 单 .pt 不变式防 max(pts) 字典序误删/误选）；evaluate_external_source
  外部全状态源评估（E8：map_location=cpu + weights_only=False 注释留痕）。
- **E4**：validate_role_name 自 pipeline.py 迁入（一处实现四处接入）。

历史演进：2026-11-09 一轮"数据包视角"（用户否决）→ 二轮"角色模型视角
+单包覆盖"→ 三轮（2026-11-10）"tuber 多角色库"。
"""
import ctypes
import filecmp
import os
import re
import shutil
from typing import Dict, List, Optional

from utils.my_log import logger

# 部署数据包的推理子目录（apply_to_digital_human 的 junction 集合；
# E1：同为工作区反向 junction 的检测对象）
_JUNCTION_SUBDIRS = ("orifra", "count", "metadata", "facemark", "gaze_data")

# 权威库回填件统一命名（R2① 定案：checkpoint/ 下唯一 .pt 即
# _latest_ckpt 动态发现对象；手动重部署脚本显式传 ckpt_rel。
# 2026-12-11 uc2a 起包 new.pt=全量 ckpt，回填件随之承载全量结构）
FULL_CKPT_BACKFILL_NAME = "000001.pt"


# ----------------------------------------------------------------------
# 角色名校验（E4：自 utils/train_streamer/pipeline.py 迁入——角色库语义
# 的唯一归属；pipeline.py 改为本模块 re-export，训练表单校验语义不变）
# ----------------------------------------------------------------------

ROLE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
# Windows 保留名（不区分大小写）
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def validate_role_name(role_name: str) -> Optional[str]:
    """校验角色名。返回 None=通过；字符串=拒绝原因（三段式语义）。

    拒绝含路径分隔符/``..`` 的输入（正则白名单天然覆盖）——delete/
    validate_switch/回填/恢复脚本四处同源接入，防目录逃逸。"""
    name = (role_name or "").strip()
    if not name:
        return "problem=角色名为空；cause=上传表单未填写；fix=输入 1-32 位字母/数字/下划线/短横线"
    if name != role_name:
        return "problem=角色名含首尾空格；cause=输入带空白；fix=去除首尾空格后重试"
    if not ROLE_NAME_RE.match(name):
        return ("problem=角色名含非法字符或超长；cause=仅允许字母/数字/下划线/短横线（1-32 位）；"
                "fix=改用合法字符，中文可转拼音")
    if name.upper() in _WINDOWS_RESERVED:
        return f"problem=角色名是 Windows 保留名；cause={name} 为系统保留；fix=换一个名称"
    return None


# ----------------------------------------------------------------------
# 占用探测（E2：win32 CreateFileW dwShareMode=0——独占打开试探。
# CRT/os.open 默认 share-mode=deny-none，msvcrt.locking 只探字节锁，
# 均探不出普通共享读句柄（数字人服务持 new.pt 读句柄的实况））
# ----------------------------------------------------------------------

def _is_file_locked(path: str) -> str:
    """对单个文件做「可删除性」独占试探。返回 ""=可删 / "missing"=不存在 / "locked"=被占用。

    实现语义（E2 定案）：请求 **DELETE 访问权**——DELETE 与「缺
    FILE_SHARE_DELETE 的既有句柄」（python open/CRT 默认形态，数字人服务
    持权重的实况）精确冲突→共享冲突；GENERIC_READ 探不出共享读句柄
    （python open 默认 FILE_SHARE_READ|FILE_SHARE_WRITE，读探针会假放行）。
    分享冲突(32)/权限(5)/其它——一律按占用处理（fail-closed：无法证实
    可删即阻断，宁误报不漏放）。"""
    _DELETE_ACCESS = 0x00010000  # DELETE
    _OPEN_EXISTING = 3
    _FILE_NOT_FOUND = (2, 3)  # ERROR_FILE_NOT_FOUND / ERROR_PATH_NOT_FOUND
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    handle = k32.CreateFileW(str(path), _DELETE_ACCESS, 0, None,
                             _OPEN_EXISTING, 0, None)
    # 失败返回 INVALID_HANDLE_VALUE（c_void_p 下=非 None 的大整数），非 NULL——
    # 只判真值会把失败当成功（假放行），必须显式比对哨兵值
    _INVALID = ctypes.c_void_p(-1).value
    if handle is not None and handle != _INVALID:
        k32.CloseHandle(handle)
        return ""
    err = k32.GetLastError()
    if err in _FILE_NOT_FOUND:
        return "missing"
    return "locked"


def _collect_weight_files(dirs) -> List[str]:
    """收集目录清单下全部 *.pt（R3：逐文件探测，禁目录级假探测）。"""
    out: List[str] = []
    for d in dirs:
        if d and os.path.isdir(d):
            try:
                out += [os.path.join(d, f) for f in os.listdir(d)
                        if f.endswith(".pt")]
            except OSError:
                pass
    return out


def find_workspace_junctions(dataset_dir: str) -> List[str]:
    """E1：数据集根下五类推理子目录中的 junction 路径（工作区→部署包
    反向链接检测）。阶段 1 预处理会就地重写这些目录——junction 存在时
    写路径穿透进部署包（数据毁灭），preflight 据此拒绝。"""
    out: List[str] = []
    if not dataset_dir or not os.path.isdir(dataset_dir):
        return out
    for name in _JUNCTION_SUBDIRS:
        p = os.path.join(dataset_dir, name)
        try:
            if os.path.isjunction(p):
                out.append(p)
        except OSError:
            pass
    return out


def _unlink_junctions(parent: str, names=None) -> List[str]:
    """摘除 parent 下指定子目录中的 junction（os.rmdir 只删链接不删目标）。

    E9：包侧（常规部署 _ensure_serve_data 产物）与工作区侧（R2② 反向
    junction）两条摘链并存非替换——删除链两处都调用本函数。"""
    out: List[str] = []
    if not parent or not os.path.isdir(parent):
        return out
    for name in (names if names is not None else os.listdir(parent)):
        p = os.path.join(parent, name)
        try:
            if os.path.isjunction(p):
                os.rmdir(p)
                out.append(p)
        except OSError as e:
            raise OSError(f"摘除 junction 失败 {p}: {e}") from e
    return out


# ----------------------------------------------------------------------
# 路径解析（既有）
# ----------------------------------------------------------------------

def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _base_path() -> str:
    try:
        from frontend.config.paths import get_base_path
        return str(get_base_path())
    except Exception:
        return _repo_root()


def tuber_root(tuber_root: str = None) -> str:
    """角色库根：models/tuber/（2026-11-22 统一布局，原根级 tuber/）——
    每角色一个子目录（服务/编排/管理全链消费）。显式参数优先，
    缺省委托注册中心 utils/resource_paths（config paths.tuber_root 可覆盖）。"""
    if tuber_root:
        return tuber_root
    try:
        from utils import resource_paths
        return str(resource_paths.tuber_root())
    except Exception:
        return os.path.join(_base_path(), "tuber")


def _character_dir_name(config) -> str:
    """当前启用角色（config.realface_realtime.character_dir，默认 wy）。"""
    ed = (config or {}).get("realface_realtime", {}) or {}
    return str(ed.get("character_dir") or "wy")


# 部署步 junction 的推理数据子目录名（train_streamer._ensure_serve_data 同源）
_SERVE_DATA_DIR_NAMES = ("orifra", "count", "metadata", "facemark", "gaze_data")


def _heal_dangling_serve_dirs(char_dir: str) -> None:
    """悬空 junction 自愈（2027-01-02 用户裁决口径：角色包数据自包含）。

    发行包 tuber/{角色} 的 orifra/count/... 是部署步建的训练产物 junction
    （零拷贝复用 + 重跑预处理自动跟进）——但训练工作区 data/realface_train
    不随发行包走，联接悬空时读=空、写=失败、跨机复制即断链（装机实报：
    发行版复制角色到开发端，启用报"orifra 无素材段"）。悬空联接重建为
    **实体空目录**：素材经动作编排添加后全部落角色包内，包自包含可复制；
    活联接（训练工作区在位）与真目录不动。幂等，每次解析 cheap（5 次 stat）。"""
    for name in _SERVE_DATA_DIR_NAMES:
        link = os.path.join(char_dir, name)
        if os.path.isjunction(link) and not os.path.exists(link):
            try:
                os.rmdir(link)  # 只删联接本身（目标本就不存在）
                os.makedirs(link, exist_ok=True)
            except OSError:
                pass


def resolve_active_character_dir(config, tuber_root_arg: str = None) -> str:
    """当前启用角色的数据包目录：tuber/{启用角色}（解析时顺带悬空自愈）。"""
    path = os.path.join(tuber_root(tuber_root_arg), _character_dir_name(config))
    _heal_dangling_serve_dirs(path)
    return path


def _realface_root() -> str:
    """realface 副本根（ckpt_models/logs/train_progress 训练产物侧仍在此）。"""
    try:
        from frontend.config.paths import get_base_path
        return os.path.join(str(get_base_path()), "realface")
    except Exception:
        return os.path.join(_repo_root(), "realface")


def _train_root(realface_dir: str = None) -> str:
    """训练工作区根（data/realface_train——get_realface_dir 同源约定）。"""
    return os.path.join(os.path.dirname(realface_dir or _realface_root()), "data", "realface_train")


def _dir_size(root: str) -> int:
    """目录字节总量（不跟随 junction——walk 中剔除 junction 子目录）。"""
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not os.path.isjunction(os.path.join(dirpath, d))]
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total


def _find_casefold(parent: str, name: str) -> str:
    """父目录下 casefold 匹配的子目录（角色名两套大小写的历史兜底）。"""
    if not os.path.isdir(parent):
        return ""
    for d in os.listdir(parent):
        if d.casefold() == str(name).casefold() and os.path.isdir(
                os.path.join(parent, d)):
            return os.path.join(parent, d)
    return ""


def _resolve_data_pkg(role: str, tuber_root_arg: str = None) -> str:
    """角色的部署数据包目录（tuber/{casefold role}）。"""
    return _find_casefold(tuber_root(tuber_root_arg), str(role))


# ----------------------------------------------------------------------
# 清单（R1：双源口径）
# ----------------------------------------------------------------------

def list_digital_human_models(config, tuber_root_arg: str = None, realface_dir: str = None) -> Dict[str, List[dict]]:
    """角色清单（双源视角：权威库 ckpt_models ∪ 部署包 tuber ∪ 工作区，
    casefold 归并）。字段：
    - role/model_gb：角色名/模型实体大小（权威库优先，部署包 checkpoint 回退）
    - generator_ok/audio2lip_ok：**双源判定**（权威库或部署包任一在位=可用）
    - authority_ok/pkg_ok：两侧完整权重（底模 .pt+口型 .pt）在位
    - authority_missing：权威库缺失但包权重在（R1：显示可用+缺失标注，
      禁「无底模」误导文案）
    - deploy_pending：权威库在、部署包缺（R4「未部署/需重部署」标注）
    - authority_mtime/pkg_mtime：两侧权重 mtime（E7 代次/ctime 对比列）
    - generation_diverged：双全但权威库早于部署包 new.pt（显示≠在服内容告警）
    - deployed：tuber/{role}/checkpoint/new.pt 在（服务可加载）
    - cleanup_pending/intermediate_count：中间文件量化
    - workspace_exists：训练工作区在
    - current：config.realface_realtime.character_dir 指向（画面设置消费）
    """
    tb_root = tuber_root(tuber_root_arg)
    realface_dir = realface_dir or _realface_root()
    ck_root = os.path.join(realface_dir, "ckpt_models")
    train_root = _train_root(realface_dir)
    current_name = _character_dir_name(config)

    roles: Dict[str, str] = {}  # casefold -> 显示名（tuber 库优先）
    if os.path.isdir(tb_root):
        for d in os.listdir(tb_root):
            if os.path.isdir(os.path.join(tb_root, d)):
                roles.setdefault(d.casefold(), d)
    if os.path.isdir(ck_root):
        for d in os.listdir(ck_root):
            if os.path.isdir(os.path.join(ck_root, d)):
                roles.setdefault(d.casefold(), d)
    for d in (os.listdir(train_root) if os.path.isdir(train_root) else []):
        if os.path.isdir(os.path.join(train_root, d)):
            roles.setdefault(d.casefold(), d)

    out: List[dict] = []
    for key in sorted(roles, key=str.casefold):
        name = roles[key]
        model_dir = _find_casefold(ck_root, name)
        ck_dir = os.path.join(model_dir, "checkpoint") if model_dir else ""
        pts = sorted(f for f in (os.listdir(ck_dir) if os.path.isdir(ck_dir) else [])
                     if f.endswith(".pt"))
        a2l_auth = os.path.isfile(os.path.join(model_dir, "audio2lip.pt")) if model_dir else False
        authority_ok = bool(pts) and a2l_auth

        pkg = _resolve_data_pkg(name, tuber_root_arg)
        pkg_ckpt = os.path.join(pkg, "checkpoint") if pkg else ""
        pkg_new = os.path.isfile(os.path.join(pkg_ckpt, "new.pt")) if pkg_ckpt else False
        pkg_a2l = os.path.isfile(os.path.join(pkg_ckpt, "audio2lip.pt")) if pkg_ckpt else False
        pkg_ok = pkg_new and pkg_a2l
        deployed = bool(pkg) and pkg_new

        if model_dir:
            model_gb = round(_dir_size(model_dir) / 1073741824, 2)
        elif pkg_ckpt:
            model_gb = round(_dir_size(pkg_ckpt) / 1073741824, 2)
        else:
            model_gb = 0.0

        authority_mtime = max(
            (os.path.getmtime(os.path.join(ck_dir, f)) for f in pts),
            default=0.0)
        pkg_mtime = os.path.getmtime(os.path.join(pkg_ckpt, "new.pt")) if pkg_new else 0.0
        generation_diverged = bool(authority_ok and pkg_ok
                                   and pkg_mtime > authority_mtime)

        intermediates = 0
        if ck_dir and os.path.isdir(ck_dir):
            intermediates += max(0, len(pts) - 1)
            intermediates += len([f for f in os.listdir(ck_dir)
                                  if f.startswith("step_") and f.endswith(".jpg")])
            intermediates += len(os.listdir(os.path.join(model_dir, "log"))
                                 ) if os.path.isdir(os.path.join(model_dir, "log")) else 0
        if os.path.isdir(os.path.join(realface_dir, "logs", "Audio2Lip", name)):
            intermediates += 1
        out.append({
            "role": name,
            "model_dir": model_dir,
            "model_gb": model_gb,
            # R1 双源判定：任一源在位=可用
            "generator_ok": bool(pts) or pkg_new,
            "audio2lip_ok": a2l_auth or pkg_a2l,
            "authority_ok": authority_ok,
            "pkg_ok": pkg_ok,
            "authority_missing": (not authority_ok) and pkg_ok,
            "deploy_pending": authority_ok and not deployed,
            "authority_mtime": authority_mtime,
            "pkg_mtime": pkg_mtime,
            "generation_diverged": generation_diverged,
            "deployed": deployed,
            "cleanup_pending": intermediates > 0,
            "intermediate_count": intermediates,
            "workspace_exists": bool(_find_casefold(train_root, name)),
            "current": name.casefold() == current_name.casefold(),
        })
    return {"models": out, "current": current_name}


# ----------------------------------------------------------------------
# 审计矩阵（R2⑦/R6/E7：纯函数，UI/脚本/测试同源消费——E5 落 utils）
# ----------------------------------------------------------------------

def audit_role_sources(config=None, tuber_root_arg: str = None,
                       realface_dir: str = None) -> Dict[str, object]:
    """全角色双源审计矩阵 + 告警清单。

    state 判定：dual（双全）/ package_only（权威库缺失，仅包在——可回填
    对账）/ authority_only（未部署）/ workspace_only（仅有工作区，无权重）。
    generation_diverged（E7）：双全但权威库早于部署包 new.pt——显示与
    在服内容可能不一致，同样告警。"""
    data = list_digital_human_models(config, tuber_root_arg=tuber_root_arg,
                                     realface_dir=realface_dir)
    rows: List[dict] = []
    for m in data["models"]:
        if m["authority_ok"] and m["pkg_ok"]:
            state = "dual"
        elif m["authority_missing"]:
            state = "package_only"
        elif m["deploy_pending"]:
            state = "authority_only"
        else:
            state = "workspace_only"
        rows.append({**m, "state": state})
    alerts: List[str] = []
    for r in rows:
        if r["state"] == "package_only":
            alerts.append(f"角色 {r['role']}：权威库缺失（仅部署包在位）——可用「回填权威库」对账")
        elif r["state"] == "authority_only":
            alerts.append(f"角色 {r['role']}：未部署（权威库在、部署包缺）——需重新部署")
        elif r["state"] == "workspace_only":
            alerts.append(f"角色 {r['role']}：仅有训练工作区（尚无权重）")
        if r["generation_diverged"]:
            alerts.append(f"角色 {r['role']}：代次分叉（权威库早于部署包 new.pt）——显示与在服内容可能不一致")
    return {"roles": rows, "alerts": alerts, "current": data["current"]}


# ----------------------------------------------------------------------
# 回填核心（R2① gen-only 回退分支 / R7 一键对账；全状态源分支见
# Scripts/recover_digital_human_model.py——保留原 iter 名+复制整文件）
# ----------------------------------------------------------------------

def backfill_authority_from_package(role: str, tuber_root_arg: str = None,
                                    realface_dir: str = None,
                                    iter_name: str = FULL_CKPT_BACKFILL_NAME) -> dict:
    """部署包 → 权威库回填（幂等；已存在且字节一致=校验跳过）。

    源：tuber/{role}/checkpoint/new.pt + audio2lip.pt
    目标：realface/ckpt_models/{role}/checkpoint/{iter_name} + audio2lip.pt
    回填件=部署包 new.pt 副本（2026-12-11 uc2a 起为全量 ckpt）——作显示与
    重部署源；E8：全状态源评估分支见 Scripts/recover_digital_human_model.py。
    E3：目标 checkpoint/ 下存在其它 .pt 且目标件不在 → 拒绝执行
    （防 max(pts) 字典序误删/误选；多 .pt 须先人工处置）。
    返回结构化结果，不抛异常。"""
    err = validate_role_name(role)
    if err:
        return {"ok": False, "error": err, "copied": [], "skipped": []}
    role = str(role)
    realface_dir = realface_dir or _realface_root()
    pkg = _resolve_data_pkg(role, tuber_root_arg)
    if not pkg:
        return {"ok": False, "error": f"部署包不存在：tuber/{role}",
                "copied": [], "skipped": []}
    src_new = os.path.join(pkg, "checkpoint", "new.pt")
    if not os.path.isfile(src_new):
        return {"ok": False,
                "error": f"部署包缺 new.pt（缺权重文件，无可回填）：{src_new}",
                "copied": [], "skipped": []}

    model_dir = _find_casefold(os.path.join(realface_dir, "ckpt_models"), role) \
        or os.path.join(realface_dir, "ckpt_models", role)
    dst_ckpt = os.path.join(model_dir, "checkpoint")

    # E3 单 .pt 不变式
    existing_pts = sorted(f for f in (os.listdir(dst_ckpt) if os.path.isdir(dst_ckpt) else [])
                          if f.endswith(".pt"))
    other_pts = [f for f in existing_pts if f != iter_name]
    if other_pts and iter_name not in existing_pts:
        return {"ok": False,
                "error": (f"权威库 checkpoint/ 已存在多个 .pt（{', '.join(other_pts)}）"
                          f"且回填件 {iter_name} 不在——拒绝执行（单 .pt 不变式，"
                          "防代次误选；请先人工处置多余 .pt）"),
                "copied": [], "skipped": []}

    copied: List[str] = []
    skipped: List[str] = []
    try:
        os.makedirs(dst_ckpt, exist_ok=True)
        dst_new = os.path.join(dst_ckpt, iter_name)
        if os.path.isfile(dst_new) and filecmp.cmp(src_new, dst_new, shallow=False):
            skipped.append(dst_new)
        else:
            shutil.copy2(src_new, dst_new)
            copied.append(dst_new)
        src_a2l = os.path.join(pkg, "checkpoint", "audio2lip.pt")
        dst_a2l = os.path.join(model_dir, "audio2lip.pt")
        if os.path.isfile(src_a2l):
            if os.path.isfile(dst_a2l) and filecmp.cmp(src_a2l, dst_a2l, shallow=False):
                skipped.append(dst_a2l)
            else:
                shutil.copy2(src_a2l, dst_a2l)
                copied.append(dst_a2l)
    except OSError as e:
        return {"ok": False, "error": f"回填失败：{e}", "copied": copied,
                "skipped": skipped}
    logger.info(f"[digital-human-models] {role} 权威库回填：copy={len(copied)}"
                f" skip={len(skipped)}（源={pkg}）")
    return {"ok": True, "copied": copied, "skipped": skipped, "model_dir": model_dir}


def evaluate_external_source(src_path: str) -> dict:
    """R2①/E8：评估外部候选源（如 RealFace 旧树 wy_runC checkpoint）。

    torch.load(map_location="cpu", weights_only=False)——cpu 加载不与在服
    GPU 争显存；weights_only=False 因自产工件 dict 含非张量对象（训练
    state），来源为本项目自产（评估≠自动采用，结论交人工/脚本裁决）。
    state 判定：full_state=键集多于 gen（含 optimizer/dis 等——trainer.resume
    可用）；gen_only=仅 gen；unknown=键集异常。iter 取文件名数字段。
    只读评估，不落盘。"""
    import torch  # 延迟 import：仅脚本侧运行时需要
    src_path = str(src_path)
    info: dict = {"path": src_path, "exists": os.path.isfile(src_path)}
    if not info["exists"]:
        return info
    info["size_bytes"] = os.path.getsize(src_path)
    info["mtime"] = os.path.getmtime(src_path)
    m = re.findall(r"(\d{4,})", os.path.basename(src_path))
    info["iter_hint"] = int(m[-1]) if m else None
    try:
        ck = torch.load(src_path, map_location="cpu", weights_only=False)
    except Exception as e:
        info["state"] = "unreadable"
        info["error"] = str(e)
        return info
    keys = sorted(ck.keys()) if isinstance(ck, dict) else []
    info["keys"] = keys
    if keys == ["gen"]:
        info["state"] = "gen_only"
    elif keys:
        info["state"] = "full_state"
    else:
        info["state"] = "unknown"
    return info


# ----------------------------------------------------------------------
# 切换校验 / 清理（既有；validate_switch 接入 E4 校验）
# ----------------------------------------------------------------------

def validate_switch(config, role: str, tuber_root_arg: str = None) -> str:
    """画面设置切换校验（空串=可切换；current 重复启用返回空串）。

    服务消费面=tuber/{role} 角色包（推理帧 junction+checkpoint 权重）。
    2027-01-02 用户裁决（悖论根修）：**orifra 素材段检查迁出选择链**——
    原实现"orifra 无素材段→无法启用"与新角色形成死锁（新训练角色没有
    素材段无法启用，而添加素材又要求角色包在位）。选择时只校验权重面
    （checkpoint/new.pt）；素材段校验迁到启动链
    （frontend.main._start_realface_realtime 拉起前预检，缺段给可行动
    指引：先动作编排添加素材或换角色）。"""
    err = validate_role_name(role)
    if err:
        return err
    current_name = _character_dir_name(config)
    if str(role).casefold() == current_name.casefold():
        return ""
    pkg = _resolve_data_pkg(str(role), tuber_root_arg)
    if not pkg or not os.path.isdir(pkg):
        return (f"角色 {role} 尚未部署推理数据（角色库缺 {role} 包）——"
                "请先完成该角色的训练部署，或在『画面设置』选择其它角色")
    if not os.path.isfile(os.path.join(pkg, "checkpoint", "new.pt")):
        return f"角色 {role} 数据包缺 checkpoint/new.pt（底模权重）——无法启用"
    return ""


def cleanup_training_intermediates(role: str, realface_dir: str = None) -> dict:
    """训练收尾中间文件清理（统一保存语义：角色目录只留最终模型）。

    ① ckpt_models/{role}/checkpoint/：保留 iter 最大的 .pt（最终底模），
       其余中间 iter ckpt 与 step_*.jpg 预览图删除；log/ tfevents 删除
    ② logs/Audio2Lip/{role}/：整删（口型微调时间戳目录/日志/中间 ckpt——
       最终 a2l 已由部署链落位 ckpt_models/{role}/audio2lip.pt）

    现状核实（R2③/E1）：本函数只清 ckpt_models/logs 侧，**不遍历训练
    工作区**（data/realface_train）——工作区反向 junction（R2②）不会经此
    函数穿透部署包。仅在部署成功后调用（失败保留现场供手动兜底）。
    返回 freed_mb/summary，不抛异常。casefold 兜底（数据包 wy ↔ 训练目录 WY）。
    """
    if realface_dir is None:
        realface_dir = _realface_root()
    freed = {"mb": 0.0}
    removed: List[str] = []

    def _rm_file(path: str):
        try:
            size = os.path.getsize(path)
            os.remove(path)
            removed.append(path)
            freed["mb"] += size / 1048576
        except OSError:
            pass

    def _rm_tree(path: str, label: str):
        if not path or not os.path.isdir(path):
            return
        size = _dir_size(path)
        try:
            shutil.rmtree(path)
            removed.append(path)
            freed["mb"] += size / 1048576
        except OSError as e:
            logger.warning(f"[digital-human-models] 清理 {label} 失败: {e}")

    model_dir = _find_casefold(os.path.join(realface_dir, "ckpt_models"), role)
    ck_dir = os.path.join(model_dir, "checkpoint") if model_dir else ""
    if os.path.isdir(ck_dir):
        pts = sorted(f for f in os.listdir(ck_dir) if f.endswith(".pt"))
        for fn in pts[:-1]:  # 最终 iter（排序最大）保留
            _rm_file(os.path.join(ck_dir, fn))
        for fn in os.listdir(ck_dir):
            if fn.startswith("step_") and fn.endswith(".jpg"):
                _rm_file(os.path.join(ck_dir, fn))
        _rm_tree(os.path.join(model_dir, "log"), "tfevents")
    _rm_tree(_find_casefold(os.path.join(realface_dir, "logs", "Audio2Lip"), role),
             "口型微调产物")

    summary = f"{len(removed)} 项"
    logger.info(f"[digital-human-models] {role} 中间文件清理：{summary}"
                f"（释放 {freed['mb']:.0f}MB）")
    return {"ok": True, "removed": removed, "freed_mb": round(freed["mb"], 1),
            "summary": summary}


# ----------------------------------------------------------------------
# 删除（R3：fail-closed + E4 校验 + E2 占用预检 + E9 双摘链）
# ----------------------------------------------------------------------

def delete_digital_human_model(config, role: str, tuber_root_arg: str = None,
                               realface_dir: str = None) -> dict:
    """删除一个角色（全链：tuber 角色包+模型权威库+训练工作区+训练日志残余+进度）。

    **fail-closed（R3）**：任一目标删除失败即中止后续全部删除并完整返回
    错误——不吞错继续删其余目标（2026-11-10 事故根因形态）。删除顺序固定
    （最小价值先删，与 C3 失败注入映射对齐：工作区失败→权威库与部署包保全）：
    预检 → 摘工作区链+摘包链 → 工作区 → 口型日志 → 进度 → 部署包 → 权威库。
    junction 处置（E9）：先 os.rmdir 摘 junction（只删链接不删目标），
    包侧与工作区侧两条并存；再独立 rmtree 目标。
    预检（R3/E2/E4）：①角色名合法性（防目录逃逸）；②双源两侧全部
    *.pt 逐文件独占打开试探——任一占用即阻断（零删除），提示先停服务。
    保护：current 启用中拒绝。返回结构化结果，不抛异常。"""
    role = str(role)
    realface_dir = realface_dir or _realface_root()
    result = {"ok": False, "deleted": [], "unlinked": [], "errors": [],
              "freed_gb": 0.0, "aborted_at": ""}

    def _abort(step: str, msg: str) -> dict:
        result["errors"].append(msg)
        result["error"] = msg
        result["aborted_at"] = step
        result["freed_gb"] = round(freed["gb"], 2)
        logger.error(f"[digital-human-models] 删除角色 {role} 在 {step} 中止（fail-closed）：{msg}"
                     + (f"；已删 {len(result['deleted'])} 项" if result["deleted"] else "；零删除"))
        return result

    freed = {"gb": 0.0}

    def _rmtree_strict(path: str, label: str) -> Optional[str]:
        """rmtree，失败返回错误消息（调用方 abort）。"""
        if not path or not os.path.isdir(path):
            return None
        size = _dir_size(path)
        try:
            shutil.rmtree(path)
        except OSError as e:
            return f"{label}: {e}"
        result["deleted"].append(path)
        freed["gb"] += size / 1073741824
        return None

    # ---- 预检 ----
    err = validate_role_name(role)
    if err:
        return _abort("预检-角色名", err)
    current_name = _character_dir_name(config)
    if role.casefold() == current_name.casefold():
        return _abort("预检-当前启用", "该角色为当前启用（画面设置-数字人角色）——"
                      "请先切换到其它角色后再删除")
    tb_root = tuber_root(tuber_root_arg)
    pkg_pre = _resolve_data_pkg(role, tuber_root_arg)
    model_dir_pre = _find_casefold(os.path.join(realface_dir, "ckpt_models"), role)
    weight_files = _collect_weight_files([
        os.path.join(model_dir_pre, "checkpoint") if model_dir_pre else "",
        os.path.join(pkg_pre, "checkpoint") if pkg_pre else "",
    ])
    locked = [p for p in weight_files if _is_file_locked(p) == "locked"]
    if locked:
        return _abort("预检-占用",
                      f"problem=关键权重被占用，已阻断删除（零删除）；"
                      f"cause={locked[0]} 等 {len(locked)} 个 .pt 正被其它进程持有"
                      f"（数字人实时服务加载中）；fix=先停止数字人服务（画面设置关闭开关"
                      f"或停止程序）后再删除")

    # ---- ② 摘工作区链（R3 固定顺序第一步；os.rmdir 只删链接） ----
    ws_dir = _find_casefold(_train_root(realface_dir), role)
    try:
        result["unlinked"] += _unlink_junctions(ws_dir)
    except OSError as e:
        return _abort("摘工作区链", f"problem=工作区 junction 摘除失败；cause={e}；"
                      "fix=手动删除该 junction 后重试")

    # ---- ③ 摘包链（E9：包侧摘链并存；rmtree 前先摘防误穿透） ----
    if pkg_pre:
        try:
            result["unlinked"] += _unlink_junctions(pkg_pre, _JUNCTION_SUBDIRS)
        except OSError as e:
            return _abort("摘包链", f"problem=角色包 junction 摘除失败；cause={e}；"
                          "fix=手动删除该 junction 后重试")

    # ---- ④ 训练工作区（最小价值先删——失败时部署包与权威库保全，C3 映射） ----
    e = _rmtree_strict(ws_dir, "训练工作区")
    if e:
        return _abort("训练工作区", f"problem=训练工作区删除失败（部署包与权威库已保全）；cause={e}；"
                      "fix=关闭占用后重试")

    # ---- ⑤ 口型微调日志残余 ----
    e = _rmtree_strict(_find_casefold(os.path.join(realface_dir, "logs", "Audio2Lip"), role),
                       "口型微调产物")
    if e:
        return _abort("口型微调产物", f"problem=口型日志删除失败（部署包与权威库已保全）；cause={e}；"
                      "fix=手动清理")

    # ---- ⑥ 训练进度 ----
    e = _rmtree_strict(_find_casefold(os.path.join(realface_dir, "train_progress"), role),
                       "训练进度")
    if e:
        return _abort("训练进度", f"problem=训练进度目录删除失败（部署包与权威库已保全）；cause={e}；"
                      "fix=手动清理")
    p = os.path.join(realface_dir, "train_progress", f"{role}.json")
    if os.path.isfile(p):
        try:
            os.remove(p)
            result["deleted"].append(p)
        except OSError as e:
            return _abort("训练进度", f"problem=训练进度文件删除失败（部署包与权威库已保全）；"
                          f"cause={e}；fix=手动删除 {p}")

    # ---- ⑦ 部署包（可由权威库经部署链重建） ----
    if pkg_pre:
        e = _rmtree_strict(pkg_pre, "角色包")
        if e:
            return _abort("部署包", f"problem=角色包删除失败（权威库已保全）；cause={e}；"
                          "fix=关闭数字人服务释放文件占用后重试")

    # ---- ⑧ 模型权威库（最有价值，最后删） ----
    e = _rmtree_strict(model_dir_pre, "模型目录")
    if e:
        return _abort("权威库", f"problem=权威库删除失败；cause={e}；"
                      "fix=关闭占用后重试（fail-closed：训练产物已保全）")

    ok = not result["errors"]
    result["ok"] = ok
    result["error"] = "" if ok else result["error"]
    result["freed_gb"] = round(freed["gb"], 2)
    result.pop("aborted_at", None) if ok else None
    logger.info(f"[digital-human-models] 删除角色 {role}: 摘链 {len(result['unlinked'])}"
                f" 删 {len(result['deleted'])} 项（释放 {result['freed_gb']:.1f}GB）"
                + (f"，错误 {result['errors']}" if result["errors"] else ""))
    return result
