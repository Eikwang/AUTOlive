"""
配置管理模块
负责加载和管理应用程序配置
"""
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Dict, Optional


class Settings:
    """配置管理类"""

    def __init__(self, config_path: str):
        """
        初始化配置管理器

        Args:
            config_path: 配置文件路径
        """
        self.config_path = Path(config_path)
        self._config: Dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        """加载配置文件。

        文件不存在 = 首次运行，空配置合法；
        存在但解析失败 = 硬失败（保留损坏副本供人工恢复），
        禁止静默降级为空配置（空配置一旦被 save 落盘会毁掉用户全部配置）。
        """
        if not self.config_path.exists():
            self._config = {}
            return
        try:
            self._migrate_realface_keys()
            with open(self.config_path, 'r', encoding='utf-8') as f:
                self._config = json.load(f)
        except Exception as e:
            backup = self.config_path.with_name(
                f"{self.config_path.stem}.corrupt-{int(time.time())}{self.config_path.suffix}"
            )
            try:
                shutil.copy2(self.config_path, backup)
            except Exception:
                backup = "（副本保留失败）"
            raise RuntimeError(
                f"配置文件解析失败：{e}。已保留损坏副本：{backup}。"
                f"请修复或恢复 {self.config_path} 后重新启动（ refusing to start with empty config）。"
            ) from e

    # ------------------------------------------------------------------
    # EDTalk→RealFace 更名迁移（2026-12-11 autoplan 批次 T3，幂等可重入）。
    # 写入机制钉死（Eng F2）：**文本级节改名**（对齐 norestart 先例——防 JSON
    # 往返键序/格式漂移破坏在产文件可审查性）：仅替换带引号的 JSON 令牌
    # （键名与 visual_body 值同为 "edtalk_realtime" 串），其余字节零改动。
    # 备份先行（config.json.bak_realface_* 模式；已存在不覆盖最早备份）；
    # 原子写（tmp+os.replace）；迁移后零残留兜底（枚举外残留→warning 列出，
    # 不硬失败启动）。
    # ------------------------------------------------------------------
    _REALFACE_KEY_TOKENS = (
        ('"edtalk_realtime"', '"realface_realtime"'),
        ('"edtalk_ckpts"', '"realface_ckpts"'),
        ('"edtalk_materials"', '"realface_materials"'),
    )

    def _migrate_realface_keys(self) -> None:
        try:
            raw = self.config_path.read_text(encoding='utf-8')
        except UnicodeDecodeError:
            return  # 非 UTF-8 配置（罕见）——留给人工，不误伤
        if 'edtalk' not in raw.lower():
            return  # 幂等：无旧键即 no-op
        # 实施期机制定案（Eng F2 二选一）：主路径=文本级节改名（norestart 先例）；
        # 双键并存（新旧同名节都在）→ JSON-aware 兜底（新键优先删旧键——Eng F5②，
        # 盲目文本替换会造成重复键由后者覆盖=旧值复活）。备份在两种路径下都先落。
        has_new = '"realface_realtime"' in raw
        has_old = '"edtalk_realtime"' in raw
        migrated = raw
        json_aware = has_new and has_old
        if json_aware:
            try:
                cfg = json.loads(raw)
                cfg.pop('edtalk_realtime', None)
                paths = cfg.get('paths')
                if isinstance(paths, dict):
                    paths.pop('edtalk_ckpts', None)
                cfg.pop('edtalk_materials', None)
                migrated = json.dumps(cfg, ensure_ascii=False, indent=2)
            except Exception:
                json_aware = False  # 解析失败退回文本级（保守）
        if not json_aware:
            for old, new in self._REALFACE_KEY_TOKENS:
                migrated = migrated.replace(old, new)
        if migrated == raw:
            # 有 edtalk 残留但非已知键令牌形态（枚举外）——告警兜底不硬失败
            from utils.my_log import logger
            logger.warning(
                f"config.json 含枚举外 edtalk 残留（迁移跳过，人工核对）："
                f"{self.config_path}")
            return
        # 备份命名=完整文件名形（config.json.bak_realface_*——对齐 .gitignore
        # config.json.bak_* 忽略模式；stem 形 config.bak_* 不匹配会成未跟踪泄漏面）
        backup = self.config_path.with_name(
            f"{self.config_path.name}.bak_realface_{int(time.time())}")
        if not backup.exists():
            shutil.copy2(self.config_path, backup)
        tmp = self.config_path.with_name(f"{self.config_path.stem}.migrate-tmp{self.config_path.suffix}")
        tmp.write_text(migrated, encoding='utf-8', newline='')
        os.replace(str(tmp), str(self.config_path))
        try:
            from utils.my_log import logger
            logger.info(f"config.json EDTalk→RealFace 键迁移完成"
                        f"（{'json-aware 双键' if json_aware else 'text-level'}；备份：{backup.name}）")
        except Exception:
            pass
        # 零残留兜底（R3 F-2）：枚举外残留告警
        residual = migrated.lower().count('edtalk')
        if residual:
            from utils.my_log import logger
            logger.warning(f"config.json 迁移后仍有 {residual} 处 edtalk 残留（枚举外，人工核对）")

    def save(self) -> None:
        """保存配置到文件（原子写：tmp + os.replace；异常上抛，不吞）。

        E-F6：写失败时调用方（开关处理器）需要感知以回滚 UI 状态，
        静默吞异常会造成「开关已翻转 + 假成功提示 + 重启回滚」事故。

        写者分配矩阵（Eng F-ENG-2 critical，2026-10-06；R2 实测修正）：danmaku_listener 节
        的磁盘回读**仅在 main.py 可达时执行**（运行期窄端点是该节的活跃写者——防本进程
        旧快照覆盖其写入）。main.py 不可达时本进程是该节唯一写者——直接 dump 内存
        （R2 首版无条件回读会把 set_config 刚写入内存的新值用磁盘旧值覆盖回滚——
        实测导致房间/关键词/开关全部"保存后消失"）。

        choreography 节（2026-11-04 实测三批）：**无条件整节磁盘回读（enable 也是）**。
        该节磁盘写者=main 编排端点（applied/realface_unreachable）+webui 降级窄写
        （main 不可达时）+二级菜单开关单键窄写（narrow_write_choreography_enable）
        ——三者都直接落盘；webui 内存该节只是进页快照（含 enable），任何一次全量
        save dump 都会用旧快照覆盖磁盘新值（实测「点应用保存成功→切二级菜单开关
        →重启后编排配置全部还原」）。整节回读同时完成内存对齐；开关新值由窄写
        先落盘，回读不吞（写者矩阵：webui 侧对该节零整节写入面）。
        """
        if not self._config:
            raise RuntimeError("内存配置为空，拒绝落盘（防止覆盖既有配置）")
        # 耗时观测（2026-11-04 实测三批）：save 在 socketio handler 内同步执行，
        # 曾报「保存后页面重启（点击无响应→回初始页）」——干净环境未复现，埋点
        # 取证（含 _main_reachable TCP 探测 + 两节磁盘回读）。>2s 阻塞即断连级。
        import time as _time
        _t0 = _time.perf_counter()
        # 写者分配矩阵（Eng F-ENG-2；R2 实测修正）：danmaku_listener 节磁盘回读
        # 仅在 main.py 可达时执行（运行期窄端点是该节活跃写者——防旧快照覆盖）。
        # main.py 不可达时本进程是该节唯一写者——直接 dump 内存。
        # （首版无条件回读会把 set_config 刚写入内存的新值用磁盘旧值覆盖——
        #   实测导致房间/关键词/开关全部"保存后消失"；第二版缩进错位使 dump
        #   整体丢失、save 变 no-op——本版为最终形态，含回归测试双用例。）
        if self._main_reachable():
            try:
                with open(self.config_path, 'r', encoding='utf-8') as f:
                    disk = json.load(f)
                if isinstance(disk, dict) and isinstance(disk.get("danmaku_listener"), dict):
                    self._config["danmaku_listener"] = disk["danmaku_listener"]
            except FileNotFoundError:
                pass
            except Exception:
                from utils.my_log import logger
                logger.warning("danmaku_listener 节磁盘回读失败——按内存快照落盘", exc_info=True)
        # choreography 节保护（2026-11-04 实测三批，写者矩阵见 docstring）：
        # 无条件整节磁盘回读（enable 也是——内存节整体只是快照）
        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                disk_ch = json.load(f).get("choreography")
            if isinstance(disk_ch, dict):
                self._config["choreography"] = disk_ch
        except FileNotFoundError:
            pass
        except Exception:
            from utils.my_log import logger
            logger.warning("choreography 节磁盘回读失败——按内存快照落盘", exc_info=True)
        # voice_profiles 节保护（2027-01-02 装机实报根修，与 choreography 同款
        # 无条件整节磁盘回读）：该节磁盘写者=训练管线导出步
        # （utils.voice_profiles._atomic_update 文件级写，1-1 成功训练两次
        # 写入档案 DW 有日志实证），webui 内存节零写入面——不回读则任何一次
        # 全量 save 都用旧快照抹掉训练刚写入的档案，TTS/点歌/翻唱模型列表
        # 全部空白（装机实报「训练页有模型、功能页无模型」）。
        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                disk_vp = json.load(f).get("voice_profiles")
            if isinstance(disk_vp, dict):
                self._config["voice_profiles"] = disk_vp
        except FileNotFoundError:
            pass
        except Exception:
            from utils.my_log import logger
            logger.warning("voice_profiles 节磁盘回读失败——按内存快照落盘", exc_info=True)
        tmp_path = self.config_path.with_suffix(
            self.config_path.suffix + f".tmp{os.getpid()}"
        )
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(self._config, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.config_path)
        except Exception:
            try:
                if tmp_path.exists():
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise
        finally:
            _elapsed = _time.perf_counter() - _t0
            if _elapsed > 2.0:
                from utils.my_log import logger
                logger.warning(
                    f"[配置保存] 耗时 {_elapsed:.2f}s（>2s——同步保存阻塞事件循环，"
                    f"main 可达性探测与节回读在 handler 线程执行，需排查磁盘/进程锁）")

    def narrow_write_choreography_enable(self, enable: bool) -> None:
        """choreography.enable 单键窄写（2026-11-04 实测三批）。

        写者矩阵：该节磁盘权威（main 编排端点/降级窄写为整节写者），save 全量
        dump 已回读保护——本进程整节写入面为零。二级菜单启用开关的单键变更
        走此处：读磁盘节 → 仅改 enable → tmp+os.replace 原子写回。异常上抛
        （调用方 set_config 回滚内存+UI）。"""
        with open(self.config_path, 'r', encoding='utf-8') as f:
            disk = json.load(f)
        node = disk.get("choreography")
        if not isinstance(node, dict):
            node = {}
        try:
            from utils.my_log import logger
            logger.info(f"[choreography] 写盘审计（二级菜单开关窄写）："
                        f"enable {node.get('enable')}→{bool(enable)}（其余键保持磁盘值）")
        except Exception:
            pass
        node["enable"] = bool(enable)
        disk["choreography"] = node
        tmp_path = self.config_path.with_suffix(
            self.config_path.suffix + f".tmp{os.getpid()}"
        )
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(disk, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.config_path)
        except Exception:
            try:
                if tmp_path.exists():
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def narrow_write_danmaku_enabled(self, enable: bool) -> None:
        """danmaku_listener.enabled 单键窄写（2026-11-17 前端布局全面调整批次）。

        背景：弹幕监听总开关（原"平台配置"页内「启用监听」）迁至二级菜单后，
        二级菜单开关经 set_config 落盘。写者矩阵（Eng F-ENG-2）：main.py 可达时
        本进程 save() 全量 dump 会对 danmaku_listener 节做整节磁盘回读——webui
        直写该节的新值会被吞（假保存）。故二级菜单开关的单键变更走此处：
        读磁盘节 → 仅改 enabled → tmp+os.replace 原子写回。写法对齐
        narrow_write_choreography_enable 先例；异常上抛（调用方 set_config
        回滚内存+UI）。开关=配置意图（重启系统后生效），运行态由
        /danmaku/status 轮询胶囊承担。"""
        with open(self.config_path, 'r', encoding='utf-8') as f:
            disk = json.load(f)
        node = disk.get("danmaku_listener")
        if not isinstance(node, dict):
            node = {}
        try:
            from utils.my_log import logger
            logger.info(f"[danmaku_listener] 写盘审计（二级菜单开关窄写）："
                        f"enabled {node.get('enabled')}→{bool(enable)}（其余键保持磁盘值）")
        except Exception:
            pass
        node["enabled"] = bool(enable)
        disk["danmaku_listener"] = node
        tmp_path = self.config_path.with_suffix(
            self.config_path.suffix + f".tmp{os.getpid()}"
        )
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(disk, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.config_path)
        except Exception:
            try:
                if tmp_path.exists():
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _main_reachable(self) -> bool:
        """main.py 控制面可达性探测（TCP 10ms；无 HTTP 依赖）。api_port 为 main.py FastAPI 端口。"""
        import socket
        try:
            port = int(self.get("api_port", default=8000))
        except Exception:
            port = 8000
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            return False

    def get(self, *keys: str, default: Any = None) -> Any:
        """
        获取配置值
        
        Args:
            *keys: 配置键路径（支持多级键）
            default: 默认值
            
        Returns:
            配置值，如果不存在则返回默认值
        """
        result = self._config
        for key in keys:
            if isinstance(result, dict):
                result = result.get(key, default)
            else:
                return default
        return result
    
    def set(self, *keys: str, value: Any) -> None:
        """
        设置配置值
        
        Args:
            *keys: 配置键路径（支持多级键）
            value: 要设置的值
        """
        if not keys:
            return

        config = self._config
        for key in keys[:-1]:
            if isinstance(config, list):
                # 列表下标键（如 schedule[0].enable → ("schedule","0","enable")）：
                # 定时任务等 list 结构配置的字段落盘此前在此 TypeError 被上层
                # 吞掉，UI 改动永不持久化（schedule.py 存量单任务保存丢失根因）
                try:
                    idx = int(key)
                except ValueError:
                    return
                if 0 <= idx < len(config):
                    config = config[idx]
                else:
                    return
            else:
                if not isinstance(config, dict):
                    return
                if key not in config:
                    config[key] = {}
                config = config[key]

        if isinstance(config, list):
            try:
                idx = int(keys[-1])
            except ValueError:
                return
            if 0 <= idx < len(config):
                config[idx] = value
        elif isinstance(config, dict):
            config[keys[-1]] = value
    
    def update(self, data: Dict[str, Any]) -> None:
        """
        更新配置
        
        Args:
            data: 要更新的配置数据
        """
        self._deep_update(self._config, data)
    
    def _deep_update(self, base: Dict, update: Dict) -> Dict:
        """深度更新字典"""
        for key, value in update.items():
            if isinstance(value, dict) and key in base and isinstance(base[key], dict):
                self._deep_update(base[key], value)
            else:
                base[key] = value
        return base


# 全局配置实例
_config_instance: Optional[Settings] = None


# 新配置节默认值（RealFace功能集成计划 §4.1.4：init 时 ensure-default，
# 加载后补写缺失键并落盘，防 get 返回 None）。
# 注意：此处只补"缺失键"，不覆盖用户已配置的值。
_REALFACE_REALTIME_DEFAULTS: Dict[str, Any] = {
    # 2026-10-26 配置面收敛：api_ip_port/port/interpreter_path/segments 均为
    # 系统内部量（utils/realface_realtime/runtime.py 自动解析+记忆；端口被占自动
    # 切换；段调度并入动作编排页），不再入默认表；存量键一次性告知后可手动删除。
    "enable": False,
    "character_dir": "wy",
    "target_fps": 25,
    "buffer_frames": 16,
    "preroll_frames": 8,
    "face_repair": "adaptive",
    "gaze_correction": "adaptive",
    "gaze_convergence": 0.05,
    # 长直播劣化探针+自愈（2026-12-09 批次；2026-12-10 四层方案 d1' 终门裁决翻转）：
    # 2026-12-13 L3 解耦后重新启用（见 run2 根治批）——空闲重启零观感。
    # restart_interval_s=T3 空闲自愈重启——**默认 0 禁用**（F2 忙直播无 60s 空闲
    # 窗口自愈永不触发 + F1 服务进程独占虚拟摄像头/音频，重启即 OBS 空窗）；
    # 保留手动兜底（画面设置页重启）。degrade_* 四键=检测器参数（REALFACE_DEGRADE_*
    # 注入）。maintain_interval_s=B 层帧边界周期维护（REALFACE_MAINTAIN_INTERVAL_S
    # 注入，d1a 终门=20min 常开；0=禁用）——忙直播可执行的 WDDM 防护。
    "restart_interval_s": 21600,  # 2026-12-13 L3 解耦后重新启用（run2 根治批 Phase 3——空闲重启零观感）
    "maintain_interval_s": 1200,
    "degrade_window_s": 600,
    "degrade_gen_ratio": 1.5,
    "degrade_underrun_ratio": 0.3,
    "degrade_cooldown_s": 1800,
    # persistent 自动恢复（2026-12-12 根修批次 R4，autoplan rec 批准）：服务端
    # degrade_state=persistent 时自动重启服务（native F-3 定案默认机制=服务级
    # 重启，复用 _realface_idle_restart 机械；失败退避 1800s/连续 3 次停自动
    # 转人工 native F-2）。**默认启用**（native L-3 定案）——persistent 态无
    # 自愈路径时只能人工重启（12h 实测 08:42-09:05 persistent 144 行零干预）。
    # 禁用四件套：settings（本键）+config（realface_realtime 节同键）+内联回退
    # （main.py cfg 读取 try/except 默认 True）+RUNBOOK（persistent 处置节）。
    # 中断预算 ~30s（实测就绪 23s+余量）+在途断句音频丢弃，显式接受；
    # 呈现写实「OBS 源掉线+字幕链路告知」（虚拟摄像头随进程注销，native F-3）。
    "persistent_auto_restart": True,
    # R2/R3/R6 新参数（2026-12-12 根修批次；服务端 from_env 读取并钳制——
    # drift 钳 ≥1.0/gen_p95 钳 ≥2.0/pristine 钳 ≥100 且 0=禁用）
    "maintain_drift_ratio": 1.2,
    "degrade_gen_p95_ratio": 3.5,
    "pristine_fallback_alert_rate": 1500,
}

_FASTRAG_DEFAULTS: Dict[str, Any] = {
    "enable": False,
    "port": 11420,
    "stream_reply": True,        # fastrag 流式输出开关（2026-10-29 用户裁决独立键）
    "llm_quant_bits": 16,        # LLM 量化：4=INT4 / 8=INT8 / 16=BF16（启动 env 注入）
    "reranker_quant_bits": 16,   # Reranker 量化：4/8/16（同上）
    "embedder_device": "cuda-fp16",    # Embedder 设备：cpu / cuda-fp16 / cuda（同上；2026-11-20 对齐上游默认）
    # 对话模型（2026-11-25 用户裁决：推理配置暴露模型选择）——值=chekpoint/
    # 下模型目录名（服务端相对路径拼装）；白名单域校验（P8 env 注入）
    "llm_model": "Qwen2.5-0.5B-Instruct",
    # 对话人设与生成参数（2026-10-30 修复回答规则重启丢失：UI『应用并重启』
    # 时写回此节作为回显真源；服务端运行态真源仍为 fastrag-python
    # config_override.py——P2 补丁优先级 override > 本默认，语义不变）
    # 2026-11-20 整合对齐批次：骨架默认对齐上游 dev（老王人设 + 多行 8 规则
    # 块逐字一致，含 {max_answer_length} 占位符——0.5B 模型规则遵从性强，
    # 精简规则会拉低追问/接地质量；UI 模板页 textarea 多行回显）。
    "template": {
        "system_role": "你叫老王，你是一位专业、友好的线上销售，现在正在进行直播工作，在直播间为客户答疑解惑。",
        "answer_rules": "\n1.你必须完全沉浸在你的人设中！像真人一样用流畅生动的语气回答问题。\n2.使用中文自然语句进行口语化回答、不能包含任何特殊字符或类似表格、列表等书面格式。\n3.严禁使用任何AI或机器人的套话！不要复述用户的问题，不要输出开场白和问候语。\n4.直接给出答案；内容要简洁，尽量不超过{max_answer_length}字。\n5.如果提供了`参考资料`，必须完全基于参考资料的内容进行回答，`参考资料`中的信息永远优先于你自己的知识。\n6.在存在`参考资料`时，不要在回答中包含'根据参考资料'、'资料显示'等声明。\n7.如果没有提供`参考资料`,可以根据`对话历史`中的`来源`信息，并结合你自己的知识自然回答。\n8.当问题涉及时间、日期，直接使用`时间信息`里的信息回答。\n",
        "temperature": 0.3,
        "top_p": 0.9,
        "max_new_tokens": 256,
        "max_answer_length": 80,
    },
}

# DanmakuListener 整合（2026-09-27 计划 G6/DX）：弹幕监听组件配置节
_DANMAKU_LISTENER_DEFAULTS: Dict[str, Any] = {
    "enabled": False,                       # 总开关：false 时托管不启动、前端操作禁用
    "component_root": "danmaku_listener",   # 组件副本目录（copy_danmaku.py 复制范式；COPY_MANIFEST.json 版本戳）
    "login_entry": True,                    # NEEDS_LOGIN 扫码弹窗常驻入口
    "web_console": False,                   # 组件浏览器控制台调试通道（默认关；无鉴权仅本机，勿长开）
    "web_console_port": 8080,               # web_console 端口（8080 占用检测，EADDRINUSE 事件环报错）
    "queue_maxsize": 500,                   # 业务队列上限（可覆盖运行参数——DX 5.1 逃生门）
    "stall_threshold_seconds": 60,          # 收流停滞判定阈值（生命信号——P2-0 ②）
    "cookie_dir": "cookie",                 # 登录态目录（必须落 danmaku_listener/ 之外——copy_danmaku.py 重跑 rmtree）
    "platforms": {                          # 12 平台启用开关（就绪梯度默认 B站/斗鱼/抖音）
        "bilibili": True,
        "douyu": True,
        "douyin": True,
        "huya": False,
        "kuaishou": False,
        "taobao": False,
        "1688": False,
        "meituan": False,
        "xiaohongshu": False,
        "pdd": False,
        "jd": False,
        "wechat_channels": False,
    },
    "rooms": [],                            # 房间权威源 [{platform, room_id, enabled}]（active 已退役——添加即启用）
    "keywords": [],                         # 屏蔽关键词权威源（仅过滤 DANMU）
    "keyword_filter_enabled": True,         # 关键词过滤总开关
}

# audio_player/captions_printer 整合（2026-09-25 计划 §4.5/§5.4/R7）
# A5/F-4（2026-10-22 审查批次）：priority_mapping 收敛单源至 filter.priority_mapping——
# 本默认表不再携带优先级映射（audio_player.priority_mapping 配置节退役，运行时
# 合并迁移见 utils/audio/audio_core.Audio.__init__ 的 _merge_legacy_priority_mapping）。
_AUDIO_PLAYER_DEFAULTS: Dict[str, Any] = {
    "device_index": -1,
    "queue_max": 50,
    "audio_interval": 0,
    "random_audio_interval": {"enable": False, "min": 0.1, "max": 3},
    # api_ip_port 仅外部服务模式（audio_player/audio_player_v2）使用，保留兼容
}

_WEB_CAPTIONS_PRINTER_DEFAULTS: Dict[str, Any] = {
    "keep_time_align_audio": True,
    "queue_max": 100,
    "show_mode": "1",
    "single_char_show_time": 80,
    "gradient_show_time": 500,
    "hide_time": 1000,
    "show_over_hide_time": 2000,
    "bg_color": "rgba(0,0,0,0.6)",
    "body_bg_color": "none",
    "font_color": "#FFFFFF",
    "subtitle_font_family": "Microsoft YaHei",
    "subtitle_font_size": 24,
    "subtitle_font_weight": "bold",
    "subtitle_webkit_text_stroke": 0,
    "subtitle_stroke_color": "#000000",
    "subtitle_bg_width": 400,
    "subtitle_bg_height": 60,
}


def _ensure_defaults(config: "Settings") -> None:
    """补写新增配置节的缺失键（只补缺失，不覆盖既有值）并落盘。"""
    changed = False
    cfg = config._config

    # metahuman_stream 驱动退役归一化（2026-10-22 批次 G2/A3）：
    # 存量 visual_body=metahuman_stream → realface_realtime 并 log 告知
    if cfg.get("visual_body") == "metahuman_stream":
        cfg["visual_body"] = "realface_realtime"
        changed = True
        try:
            from utils.base import logger
            logger.warning(
                "visual_body=metahuman_stream 已弃用（2026-10-22 批次退役）——已自动迁移为 "
                "realface_realtime；如需回看请查发布说明。metahuman_stream 配置节不再读取")
        except Exception:
            pass
    # metahuman_stream 配置节退役（不再读取；保留于存量文件不影响运行）

    if "realface_realtime" not in cfg:
        cfg["realface_realtime"] = dict(_REALFACE_REALTIME_DEFAULTS)
        changed = True
    else:
        for key, value in _REALFACE_REALTIME_DEFAULTS.items():
            if key not in cfg["realface_realtime"]:
                cfg["realface_realtime"][key] = value
                changed = True
    if "fastrag" not in cfg:
        cfg["fastrag"] = dict(_FASTRAG_DEFAULTS)
        changed = True
    else:
        for key, value in _FASTRAG_DEFAULTS.items():
            if key not in cfg["fastrag"]:
                cfg["fastrag"][key] = value
                changed = True
    if "danmaku_listener" not in cfg:
        cfg["danmaku_listener"] = dict(_DANMAKU_LISTENER_DEFAULTS)
        changed = True
    else:
        for key, value in _DANMAKU_LISTENER_DEFAULTS.items():
            if key not in cfg["danmaku_listener"]:
                cfg["danmaku_listener"][key] = value
                changed = True
        # platforms 子字典逐键补齐（新增平台不丢开关）
        plats = cfg["danmaku_listener"].get("platforms")
        if not isinstance(plats, dict):
            plats = {}
            cfg["danmaku_listener"]["platforms"] = plats
            changed = True
        for key, value in _DANMAKU_LISTENER_DEFAULTS["platforms"].items():
            if key not in plats:
                plats[key] = value
                changed = True
    if "audio_player" not in cfg:
        cfg["audio_player"] = dict(_AUDIO_PLAYER_DEFAULTS)
        changed = True
    else:
        for key, value in _AUDIO_PLAYER_DEFAULTS.items():
            if key not in cfg["audio_player"]:
                cfg["audio_player"][key] = value
                changed = True
    if "web_captions_printer" not in cfg:
        cfg["web_captions_printer"] = dict(_WEB_CAPTIONS_PRINTER_DEFAULTS)
        changed = True
    else:
        for key, value in _WEB_CAPTIONS_PRINTER_DEFAULTS.items():
            if key not in cfg["web_captions_printer"]:
                cfg["web_captions_printer"][key] = value
                changed = True
        # 整合后内置化：外部服务地址键退役（计划 §5.4）
        if "api_ip_port" in cfg["web_captions_printer"]:
            del cfg["web_captions_printer"]["api_ip_port"]
            changed = True
    # custom_llm OpenAI-compatible 收敛（C4，2026-10）：旧 url/headers/body/data_analysis
    # → base_url/model/api_key（S2 裁决：响应解析固定 OpenAI schema，不留求值后门）。
    # 运行时（utils 侧 Custom_LLM.__init__）有同函数内存迁移兜底；此处负责磁盘落盘。
    from utils.gpt_model.custom_llm import migrate_legacy_config
    _llm_section = cfg.get("custom_llm")
    _migrated, _migrated_changed = migrate_legacy_config(
        _llm_section if isinstance(_llm_section, dict) else None
    )
    if _migrated_changed:
        cfg["custom_llm"] = _migrated
        changed = True

    # 念弹幕周期触发已退役（2026-10-31 念弹幕审查批次）：R10/EV-1g 的
    # periodic_time 合并迁移逻辑随之删除——read_comment 节已无 periodic_trigger
    # 子节，即时入队取代定时回放；存量 periodic_trigger 子节由
    # _RETIRED_CONFIG_KEYS 告知后可删

    # reread 节默认（2026-10-30 过滤审查批次）：复读触发配置组退役——弹幕关键词
    # 触发复读整体移除（reread_handle 收口为手动直通，不读配置），默认注入与
    # 存量节补齐逻辑随退役删除；存量 reread 节由 _RETIRED_CONFIG_KEYS 告知后可删

    # 助播触发类型 v2 迁移（/autoplan main-20261026-214845 D3/E-E6，终门 uc1a）：
    # comment→ai_chat（改名）；reread/reread_top_priority→chat（归拢"聊天"，
    # 勾过复读的用户自动获得聊天勾选，功能不丢失）；local_qa_audio/
    # image_recognition_schedule/key_mapping→删除（用户原文"移除"）。
    # 幂等：含 v2 值或无旧键时零改动；未配置 type 的用户=空集（行为零变化，
    # 不注入默认勾选）。助播文本匹配格式 json→text 一并收敛（F6 实证同一
    # 管道行加载器，行为等价）。
    _aa = cfg.get("assistant_anchor") if isinstance(cfg.get("assistant_anchor"), dict) else None
    if isinstance(_aa, dict) and isinstance(_aa.get("type"), list):
        _old_type_set = set(str(v) for v in _aa["type"])
        if _old_type_set & {"comment", "reread", "reread_top_priority",
                            "local_qa_audio", "image_recognition_schedule", "key_mapping"}:
            _new_type = []
            for _t in _aa["type"]:
                _ts = str(_t)
                if _ts == "comment":
                    _mapped = "ai_chat"
                elif _ts in ("reread", "reread_top_priority"):
                    _mapped = "chat"
                elif _ts in ("local_qa_audio", "image_recognition_schedule", "key_mapping"):
                    continue  # 用户原文"移除"
                else:
                    _mapped = _ts
                if _mapped not in _new_type:
                    _new_type.append(_mapped)
            _aa["type"] = _new_type
            changed = True
            try:
                from utils.base import logger
                logger.warning(
                    "assistant_anchor.type 已迁移为 v2 枚举（comment→ai_chat、"
                    "reread/reread_top_priority→chat、local_qa_audio/"
                    "image_recognition_schedule/key_mapping 移除）——详见发布说明")
            except Exception:
                pass
    if isinstance(_aa, dict):
        _aa_text = _aa.get("local_qa") if isinstance(_aa.get("local_qa"), dict) else None
        _aa_fmt = _aa_text.get("text") if isinstance(_aa_text, dict) else None
        if isinstance(_aa_fmt, dict) and _aa_fmt.get("format") == "json":
            _aa_fmt["format"] = "text"
            changed = True

    # 主 local_qa 收敛迁移（/autoplan main-20261026-214845 终门 rec 后续项）：
    # ① 存储格式键退役——local_qa.text.type 与遗留顶层 local_qa.format 均无
    #    消费（F6：json/text 历来同一加载器；键面原与匹配代码读取的顶层键分裂）；
    # ② 顶层 local_qa.file_path/similarity 遗留值迁入 text.* 子节（UI/匹配代码
    #    统一读子节；仅子节缺键时回填，不覆盖既有值）；
    # ③ 音频档位键补默认（UI 档位下拉，缺失=相似度匹配）。
    _lq = cfg.get("local_qa") if isinstance(cfg.get("local_qa"), dict) else None
    if isinstance(_lq, dict):
        _lq_text = _lq.get("text") if isinstance(_lq.get("text"), dict) else None
        if _lq_text is not None and "type" in _lq_text:
            del _lq_text["type"]
            changed = True
        if "format" in _lq:
            del _lq["format"]
            changed = True
        if _lq_text is None:
            _lq_text = {}
            _lq["text"] = _lq_text
        for _lk in ("file_path", "similarity", "username_max_len"):
            if _lk in _lq and _lk not in _lq_text:
                _lq_text[_lk] = _lq[_lk]
                changed = True
        _lq_audio = _lq.get("audio") if isinstance(_lq.get("audio"), dict) else None
        if _lq_audio is not None and "type" not in _lq_audio:
            _lq_audio["type"] = "相似度匹配"
            changed = True

    # thanks 三通道周期触发已退役（2026-10-31 答谢审查批次）：答谢三通道
    # （entrance/gift/follow）的 periodic_time 合并迁移逻辑随之删除——即时
    # 分发+E-2 限流取代定时回放，config 不再有 thanks.<type>.periodic_trigger
    # 子节，存量节由 _RETIRED_CONFIG_KEYS 告知后可删

    # ================================================================
    # 残缺 config 愈合（AUTO-24 现象②取证根因，2026-12-30）：
    # 本函数只补自己认识的节；config.json 若由「前端先写出」（诊断模式源码链
    # 首启跳过 example 复制）则只有 6 节——webui.function_groups（前端导航/
    # 内容区唯一数据源，缺=空壳页「没有完整前端」）与 play_audio.out_path
    # （my_tts 消费点，缺=TypeError）等 example 全量节静默缺失。此处按
    # config.example.json 补齐缺失的顶层节（只补缺失，用户既有值零触碰；
    # 节内键不深合并——已删退役键不复活）。webui 结构键（function_groups/
    # config_items）属前端硬依赖，stub 的 webui 节缺它们时单独补。
    # ================================================================
    _config_path = getattr(config, "config_path", None)  # 存根形态（测试）无路径→跳过
    if _config_path:
        _example_path = Path(_config_path).parent / "config.example.json"
        if _example_path.is_file():
            try:
                _example = json.loads(_example_path.read_text(encoding="utf-8"))
            except Exception as _ex_err:
                _example = None
                try:
                    from utils.my_log import logger as _ex_logger
                    _ex_logger.warning(f"config.example.json 读取失败（缺省补全跳过）：{_ex_err}")
                except Exception:
                    pass
            if isinstance(_example, dict):
                for _section, _defaults in _example.items():
                    if not isinstance(_defaults, dict) or _section in cfg:
                        continue
                    cfg[_section] = json.loads(json.dumps(_defaults))  # 深拷贝
                _webui_cfg = cfg.get("webui")
                if isinstance(_webui_cfg, dict):
                    _example_webui = _example.get("webui") or {}
                    for _struct_key in ("function_groups", "config_items"):
                        if _struct_key not in _webui_cfg and _struct_key in _example_webui:
                            _webui_cfg[_struct_key] = json.loads(
                                json.dumps(_example_webui[_struct_key]))

    if changed:
        try:
            config.save()
        except Exception as e:
            # 落盘失败不阻塞启动（内存中默认值已生效），但要可见
            try:
                from utils.my_log import logger
                logger.error(f"新配置节默认值落盘失败（内存中已生效）：{e}")
            except Exception:
                pass


def get_config() -> Settings:
    """获取全局配置实例"""
    global _config_instance
    if _config_instance is None:
        raise RuntimeError("配置尚未初始化，请先调用 init_config()")
    return _config_instance


def init_config(config_path: str) -> Settings:
    """
    初始化全局配置

    Args:
        config_path: 配置文件路径

    Returns:
        配置实例
    """
    global _config_instance
    _config_instance = Settings(config_path)
    _ensure_defaults(_config_instance)
    return _config_instance


def get_function_groups() -> list:
    """
    获取功能分组列表

    Returns:
        功能分组列表
    """
    config = get_config()
    return config.get("webui", "function_groups", default=[])
