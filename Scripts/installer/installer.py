# -*- coding: UTF-8 -*-
"""AUTOlive 安装器（发行线第二批 4b，2026-12-23）。

面向普通用户的装机向导——下载全部分卷后双击本安装器即可完成：
选目录 → 逐卷 SHA-256 校验（损坏精确指明重下哪卷）→ 跨卷流式解压
（不落合并中间档）→ 自动创建桌面/开始菜单/诊断模式快捷方式。

运行形态：
- GUI（Nuitka onefile 编译为 AUTOlive-<V>-Setup.exe，双击）：tkinter 向导；
- CLI（装机支持诊断/自动化冒烟）：python installer.py --cli --src <分卷目录>
  --target <安装目录> [--verify-only] [--no-shortcuts]

核心逻辑在 installer_core.py（UI 与逻辑分离——守卫测试直驱核心层）。
卸载语义：无注册表安装器，卸载 = 删除安装目录（装机指南写明）。
"""
import argparse
import queue
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

# ---------------------------------------------------- 启动诊断兜底 --
# 控制台禁用的单文件形态里，启动异常无处可去（1.2.1 双击无响应教训：
# tkinter import 期 ImportError → 静默 exit=1）。诊断处理器必须先于
# tkinter import 就位；落盘走持久位——Nuitka onefile 实测 sys.frozen
# 不存在、sys.executable/__file__ 都指向随进程消失的临时解包目录，只有
# sys.argv[0] 保留原始 exe 路径；文件名带时间戳，多次失败不互覆。

def _exe_base_dir() -> Path:
    """原始 exe 所在目录（持久位）：onefile 下用 sys.argv[0]，源码跑用 __file__。"""
    try:
        p = Path(sys.argv[0]).resolve()
        if p.suffix.lower() == ".exe" and p.is_file():
            return p.parent
    except OSError:
        pass
    return Path(__file__).resolve().parent


def _startup_diag_log(exc: BaseException) -> str:
    note = ("AUTOlive 安装器启动失败诊断\n"
            "（双击无响应时把本文件发给支持人员）\n\n"
            + "".join(traceback.format_exception(exc)).strip() + "\n")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    for lp in (_exe_base_dir() / ("installer_startup_error_" + stamp + ".log"),
               Path(tempfile.gettempdir())
               / ("AUTOlive-installer_startup_error_" + stamp + ".log")):
        try:
            lp.write_text(note, encoding="utf-8")
            return str(lp)
        except OSError:
            continue
    return "（诊断文件写入失败）\n" + note


try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except Exception as _tk_exc:  # noqa: BLE001 —— 1.2.1 根因正是这一步
    _lp = _startup_diag_log(_tk_exc)
    print(f"[setup][FAIL] tkinter 初始化失败：{_tk_exc}（诊断：{_lp}）")
    sys.exit(3)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import installer_core as core  # noqa: E402

APP_TITLE = "AUTOlive 安装器"


# ------------------------------------------------------------------ CLI --

def run_cli(args) -> int:
    """无头安装/校验（装机支持诊断与自动化冒烟共用入口）。args 已含 cli/src/target。"""
    src = Path(args.src).resolve()
    target = Path(args.target).resolve() if args.target else None
    try:
        manifest_path = core.find_manifest(src)
        manifest = core.load_manifest(manifest_path)
        version = core.manifest_version(manifest)
        print(f"[setup] AUTOlive {version}（{len(manifest['volumes'])} 卷，"
              f"{manifest['zip_bytes'] / 1e9:.2f} GB）")
        if args.verify_only:
            bad = core.verify_volumes(src, manifest, on_volume=lambda i, n, name, st:
                                      print(f"  [{i + 1}/{n}] {name}: {st}"))
            if bad:
                print("[setup][FAIL] 以下分卷损坏或缺失：" + "、".join(bad))
                return 1
            print("[setup][OK] 逐卷校验全部通过（未解压）")
            return 0
        if target is None:
            print("[setup][FAIL] --target 必填（解压模式）")
            return 2
        result = core.install(src, target,
                              on_log=lambda m: print(f"[setup] {m}"),
                              on_volume=lambda i, n, name, st:
                              print(f"  [{i + 1}/{n}] {name}: {st}"),
                              on_extract=lambda f, ft, b, bt:
                              print(f"\r[setup] 解压 {f}/{ft} 文件 "
                                    f"{b / 1e9:.2f}/{bt / 1e9:.2f} GB",
                                    end="", flush=True) if b < bt else print(
                                  f"\r[setup] 解压 {f}/{ft} 文件 "
                                  f"{b / 1e9:.2f}/{bt / 1e9:.2f} GB    "),
                              do_shortcuts=not args.no_shortcuts)
        print(f"[setup][OK] 安装完成：{result['target']}（{result['files']} 文件）"
              + ("" if result["shortcuts_ok"] else "（快捷方式创建失败，详见上方日志）"))
        return 0
    except core.InstallError as e:
        print(f"[setup][FAIL] {e}")
        return 1


# ------------------------------------------------------------------ GUI --

class InstallerApp:
    """三页向导：欢迎/选目录 → 进度 → 结果。安装线程 + UI 队列。"""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.resizable(False, False)
        self.cancel = threading.Event()
        self.worker: threading.Thread | None = None
        self.ui_queue: queue.Queue = queue.Queue()
        self.src_dir, self.src_missing = self._autodetect_src()
        self._welcome_active = True
        self._build_welcome()
        self.root.after(100, self._poll_queue)

    # —— 分卷自动发现：安装器 exe 同目录 → 常见下载目录
    # 命中口径=清单在场且逐卷齐全（缺卷如实报缺哪卷，不静默降级手动页）。
    def _autodetect_src(self) -> tuple:
        for cand in (_exe_base_dir(),   # onefile 下 __file__/executable 都是临时解包目录
                     Path.home() / "Downloads", Path.home() / "Desktop"):
            try:
                mp = core.find_manifest(cand)
                if not mp:
                    continue
                m = core.load_manifest(mp)
                return cand, core.missing_volumes(cand, m)
            except core.InstallError:
                continue
            except OSError:
                continue
        return None, []

    def _build_welcome(self):
        self.page = tk.Frame(self.root, padx=16, pady=12)
        self.page.pack(fill="both", expand=True)
        version_txt = "AUTOlive 离线安装器"
        if self.src_dir is not None:
            try:
                m = core.load_manifest(core.find_manifest(self.src_dir))
                version_txt = f"AUTOlive {core.manifest_version(m)} 离线安装器"
            except core.InstallError:
                pass
        tk.Label(self.page, text=version_txt, font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
        tk.Label(self.page, justify="left", anchor="w", text=(
            "开始前请确认：全部分卷（.part01 …）与 .volumes.json 清单已在同一目录。\n"
            "安装器将自动完成：逐卷校验 → 解压 → 创建桌面/开始菜单快捷方式。"
        )).pack(anchor="w", pady=(6, 10))

        self.src_var = tk.StringVar(value=str(self.src_dir or ""))
        self.src_lbl = None
        if self.src_dir is not None and not self.src_missing:
            # 数据包已自动定位（与安装器同目录分发）：免选页——用户只需选
            # 安装位置；保留「更改」入口防呆（用户实测交互口径）。
            self.src_lbl = tk.Label(self.page, justify="left", anchor="w",
                                    foreground="#207020",
                                    text=f"已自动定位数据包：{self.src_dir}")
            self.src_lbl.pack(anchor="w")
            row = tk.Frame(self.page)
            row.pack(fill="x", pady=2)
            tk.Button(row, text="更改数据包位置…",
                      command=self._pick_src).pack(anchor="w")
        else:
            row = tk.Frame(self.page)
            row.pack(fill="x", pady=2)
            tk.Label(row, text="分卷目录：").pack(side="left")
            tk.Entry(row, textvariable=self.src_var, width=48).pack(side="left", padx=4)
            tk.Button(row, text="浏览…", command=self._pick_src).pack(side="left")
        # 数据包健康提示随当前所选目录动态刷新（R1 审查实证：启动快照会过期，
        # 「更改」到缺卷/无效目录时开始键禁用却无诊断）——未找到/清单缺失/
        # 缺卷（精确列名）都在此红字显示，健康即清空。
        self.warn_lbl = tk.Label(self.page, justify="left", anchor="w",
                                 foreground="#b02020", text="")
        self.warn_lbl.pack(anchor="w", pady=(2, 0))

        row2 = tk.Frame(self.page)
        row2.pack(fill="x", pady=(6, 2))
        tk.Label(row2, text="安装到：").pack(side="left")
        self.dst_var = tk.StringVar(value=core.DEFAULT_INSTALL_DIR)
        tk.Entry(row2, textvariable=self.dst_var, width=48).pack(side="left", padx=4)
        tk.Button(row2, text="浏览…", command=self._pick_dst).pack(side="left")

        self.space_lbl = tk.Label(self.page, text="", justify="left", anchor="w",
                                  foreground="#555555")
        self.space_lbl.pack(anchor="w", pady=(6, 2))
        self.src_var.trace_add("write", lambda *_: self._refresh_space())
        self.dst_var.trace_add("write", lambda *_: self._refresh_space())
        self._refresh_space()

        btns = tk.Frame(self.page)
        btns.pack(fill="x", pady=(10, 0))
        self.start_btn = tk.Button(btns, text="开始安装", width=14,
                                   command=self._start, state="disabled")
        self.start_btn.pack(side="right")
        self.root.after(200, self._validate_welcome)

    def _pick_src(self):
        d = filedialog.askdirectory(title="选择分卷所在目录")
        if d:
            self.src_var.set(d)

    def _pick_dst(self):
        d = filedialog.askdirectory(title="选择安装目录（建议短根路径，如 C:\\AUTOlive）")
        if d:
            self.dst_var.set(d)

    def _payload_status(self) -> str:
        """当前所选数据包目录的健康提示（""=健康）——按 src_var 实算而非
        启动快照：缺卷精确列名、清单缺失/目录不可读给第一行原因。"""
        s = self.src_var.get()   # 原始值实算——strip 会让「空格前缀路径」显示健康
        if not s:
            return ("未在安装程序同级目录找到分卷"
                    "（需含 .volumes.json 清单），请手动定位分卷目录。")
        try:
            m = core.load_manifest(core.find_manifest(s))
        except core.InstallError as e:
            return str(e).splitlines()[0]
        except OSError:
            return "所选目录不可读。"
        miss = core.missing_volumes(s, m)
        if miss:
            return ("缺少分卷：" + "、".join(miss)
                    + "——只需重下所列卷，补齐后即可继续。")
        return ""

    def _refresh_space(self):
        if getattr(self, "warn_lbl", None) is not None:
            self.warn_lbl.config(text=self._payload_status())
        if getattr(self, "src_lbl", None) is not None:
            self.src_lbl.config(
                text=f"已自动定位数据包：{self.src_var.get() or '（未定位）'}")
        try:
            m = core.load_manifest(core.find_manifest(self.src_var.get()))
            ok, need, free = core.check_space(self.dst_var.get(), m)
            self.space_lbl.config(text=(
                f"需要 ≈{need / 1e9:.0f} GB ｜ 目标盘可用 {free / 1e9:.0f} GB ｜ "
                f"{len(m['volumes'])} 个分卷，共 {m['zip_bytes'] / 1e9:.2f} GB"
                + ("" if ok else "　⚠ 空间不足，请更换安装目录或清理磁盘")),
                foreground="#b02020" if not ok else "#555555")
        except Exception:
            self.space_lbl.config(text="（待选择含 .volumes.json 清单的分卷目录）",
                                  foreground="#555555")

    def _validate_welcome(self):
        if not self._welcome_active:
            return
        ok = True
        try:
            m = core.load_manifest(core.find_manifest(self.src_var.get()))
            if core.missing_volumes(self.src_var.get(), m):
                ok = False   # 缺卷不得开跑——精确提示重下哪卷，装到一半才断更伤
            if not self.dst_var.get().strip():
                ok = False
        except core.InstallError:
            ok = False
        except OSError:
            ok = False
        self.start_btn.config(state="normal" if ok else "disabled")
        self.root.after(400, self._validate_welcome)

    def _start(self):
        src = Path(self.src_var.get())
        dst = Path(self.dst_var.get())
        self._welcome_active = False
        try:
            dst.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self._welcome_active = True
            messagebox.showerror(APP_TITLE, f"无法创建安装目录：{e}")
            return
        self.page.destroy()
        self._build_progress()
        self.worker = threading.Thread(
            target=self._work, args=(src, dst), daemon=True)
        self.worker.start()

    def _build_progress(self):
        self.page = tk.Frame(self.root, padx=16, pady=12)
        self.page.pack(fill="both", expand=True)
        self.phase_lbl = tk.Label(self.page, text="准备中…",
                                  font=("Microsoft YaHei UI", 11, "bold"))
        self.phase_lbl.pack(anchor="w")
        self.bar = ttk.Progressbar(self.page, length=460, maximum=1000)
        self.bar.pack(anchor="w", pady=8)
        self.stat_lbl = tk.Label(self.page, text="", anchor="w", justify="left")
        self.stat_lbl.pack(anchor="w")
        self.log_box = tk.Text(self.page, height=12, width=70, state="disabled",
                               font=("Consolas", 9))
        self.log_box.pack(anchor="w", pady=(8, 4))
        self.cancel_btn = tk.Button(self.page, text="取消安装", command=self._cancel)
        self.cancel_btn.pack(anchor="e")

    def _cancel(self):
        self.cancel.set()
        self.cancel_btn.config(state="disabled")
        self._log("正在取消…（当前文件写完后停止）")

    def _work(self, src: Path, dst: Path):
        try:
            core.install(src, dst,
                         on_log=lambda m: self.ui_queue.put(("log", m)),
                         on_volume=self._on_volume,
                         on_extract=self._on_extract,
                         cancel=self.cancel)
            self.ui_queue.put(("done", None))
        except core.InstallError as e:
            self.ui_queue.put(("fail", str(e)))
        except Exception as e:  # noqa: BLE001 —— 向导兜底：任何异常都以可读页收场
            self.ui_queue.put(("fail", f"安装过程出现未预期错误：{e}"))

    def _on_volume(self, idx: int, total: int, name: str, state: str):
        self.ui_queue.put(("phase", f"第 1/3 步：逐卷校验（{idx + 1}/{total}）"))
        self.ui_queue.put(("log", f"  [{idx + 1}/{total}] {name}: {state}"))
        self.ui_queue.put(("bar", idx / total))

    def _on_extract(self, files: int, total_files: int, done: int, total: int):
        self.ui_queue.put(("phase", "第 2/3 步：解压安装文件…"))
        self.ui_queue.put(("stat", f"{files}/{total_files} 文件　{done / 1e9:.2f} / {total / 1e9:.2f} GB"))
        self.ui_queue.put(("bar", done / total if total else 0))

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "phase":
                    self.phase_lbl.config(text=payload)
                elif kind == "stat":
                    self.stat_lbl.config(text=payload)
                elif kind == "bar":
                    self.bar["value"] = payload * 1000
                elif kind == "done":
                    self._finish_ok()
                elif kind == "fail":
                    self._finish_fail(payload)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _log(self, msg: str):
        self.log_box.config(state="normal")
        self.log_box.insert("end", msg + "\n")
        self.log_box.see("end")
        self.log_box.config(state="disabled")

    def _finish_ok(self):
        self.bar["value"] = 1000
        self.phase_lbl.config(text="安装完成")
        self.stat_lbl.config(text="")
        self.cancel_btn.destroy()
        btns = tk.Frame(self.page)
        btns.pack(fill="x", pady=(8, 0))
        tk.Button(btns, text="完成", width=12, command=self.root.destroy).pack(side="right")
        tk.Button(btns, text="打开安装目录", width=14,
                  command=lambda: __import__("os").startfile(self.dst_var.get())
                  ).pack(side="right", padx=6)
        self._log("安装完成。可从桌面快捷方式启动 AUTOlive。")

    def _finish_fail(self, message: str):
        self.phase_lbl.config(text="安装未完成", foreground="#b02020")
        self.stat_lbl.config(text="")
        self.cancel_btn.destroy()
        btns = tk.Frame(self.page)
        btns.pack(fill="x", pady=(8, 0))
        tk.Button(btns, text="关闭", width=12, command=self.root.destroy).pack(side="right")
        self._log(message)
        messagebox.showerror(APP_TITLE, message)


def main():
    parser = argparse.ArgumentParser(description="AUTOlive 安装器")
    parser.add_argument("--cli", action="store_true",
                        help="无头模式（装机支持诊断/自动化冒烟）")
    parser.add_argument("--src", help="分卷所在目录")
    parser.add_argument("--target", help="安装目录（--cli 解压模式必填）")
    parser.add_argument("--verify-only", action="store_true", help="仅逐卷校验，不解压")
    parser.add_argument("--no-shortcuts", action="store_true", help="不创建快捷方式")
    args = parser.parse_args()
    if args.cli:
        if not args.src:
            print("[setup][FAIL] --cli 需要 --src（分卷所在目录）")
            sys.exit(2)
        sys.exit(run_cli(args))
    try:
        root = tk.Tk()
        InstallerApp(root)
        root.mainloop()
    except Exception as e:  # noqa: BLE001 —— 无控制台形态：启动异常必须可诊断
        lp = _startup_diag_log(e)
        print(f"[setup][FAIL] 安装器启动失败：{e}（诊断：{lp}）")
        sys.exit(3)


if __name__ == "__main__":
    main()
