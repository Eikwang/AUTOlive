# -*- coding: UTF-8 -*-
"""AUTOlive 增量更新器（发行线第二批 4d，2026-12-23）。

面向已装机用户的更新向导——下载更新包（UPDATE_MANIFEST.json + 更新 zip/
分卷）后双击本更新器即可：停服探测 → 版本校验 → 包校验 → 备份 → 落盘
→ 读回校验；失败自动回滚到更新前状态。

运行形态：
- GUI（Nuitka onefile 编译为 AUTOlive-<toV>-Update.exe，双击）：tkinter 向导；
- CLI（构建机冒烟/诊断）：python updater.py --cli --src <更新包目录>
  --target <安装目录> [--verify-only] [--allow-running]

核心逻辑在 updater_core.py（UI 与逻辑分离——守卫测试直驱核心层），
路径安全/SHA-256/跨卷 reader 与安装器共用同一核心组件。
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
    note = ("AUTOlive 更新器启动失败诊断\n"
            "（双击无响应时把本文件发给支持人员）\n\n"
            + "".join(traceback.format_exception(exc)).strip() + "\n")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    for lp in (_exe_base_dir() / ("updater_startup_error_" + stamp + ".log"),
               Path(tempfile.gettempdir())
               / ("AUTOlive-updater_startup_error_" + stamp + ".log")):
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
    print(f"[update][FAIL] tkinter 初始化失败：{_tk_exc}（诊断：{_lp}）")
    sys.exit(3)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    import updater_core as core  # noqa: E402
except Exception as _core_exc:  # noqa: BLE001 —— import 期失败必须可诊断（R1 实证）
    _lp = _startup_diag_log(_core_exc)
    print(f"[update][FAIL] 核心组件加载失败：{_core_exc}（诊断：{_lp}）")
    sys.exit(3)

APP_TITLE = "AUTOlive 更新器"


# ------------------------------------------------------------------ CLI --

def run_cli(args) -> int:
    """无头更新/校验（构建机冒烟与装机诊断共用入口）。args 已含 cli/src/target。"""
    src = Path(args.src).resolve()
    target = Path(args.target).resolve() if args.target else None
    try:
        manifest = core.load_manifest(core.find_pack(src))
        print(f"[update] AUTOlive {manifest['from_versions'][0]} → "
              f"{manifest['to_version']}（{len(manifest['files'])} 个变更文件，"
              f"{manifest['total_bytes'] / 1e9:.2f} GB）")
        if args.verify_only:
            bad = core.verify_pack(src, manifest, on_volume=lambda i, n, name, st:
                                   print(f"  [{i + 1}/{n}] {name}: {st}"))
            if bad:
                print("[update][FAIL] 以下更新包文件损坏或缺失：" + "、".join(bad))
                return 1
            print("[update][OK] 更新包校验通过（未应用）")
            return 0
        if target is None:
            print("[update][FAIL] --target 必填（应用模式）")
            return 2
        result = core.apply(src, target,
                            on_log=lambda m: print(f"[update] {m}"),
                            on_volume=lambda i, n, name, st:
                            print(f"  [{i + 1}/{n}] {name}: {st}"),
                            on_extract=lambda f, ft, b, bt:
                            print(f"\r[update] 落盘 {f}/{ft} 文件 "
                                  f"{b / 1e9:.2f}/{bt / 1e9:.2f} GB    ",
                                  end="", flush=True),
                            on_verify=lambda i, n:
                            print(f"\r[update] 读回校验 {i}/{n}    ",
                                  end="", flush=True),
                            allow_running=args.allow_running)
        print(f"\n[update][OK] 更新完成：{result['from_version']} → "
              f"{result['to_version']}（{result['target']}）")
        if result.get("backup_dir"):
            print(f"[update] 备份保留在 {result['backup_dir']}——确认新版运行正常后可删除。")
        return 0
    except core.UpdateError as e:
        print(f"\n[update][FAIL] {e}")
        return 1


# ------------------------------------------------------------------ GUI --

class UpdaterApp:
    """三页向导：欢迎/选目录 → 进度 → 结果。应用线程 + UI 队列。"""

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

    def _autodetect_src(self) -> tuple:
        """分卷自动发现（单文件形态解包目录首位）：命中=清单在场+逐卷齐全；
        缺卷如实报缺哪卷，不静默降级手动页（与安装器同口径，#23）。"""
        # 首位候选=onefile 解包目录（__file__ 所在处）——单文件自包含形态的
        # 内嵌载荷（UPDATE_MANIFEST.json + update.zip 随解包落此，随进程清理）。
        for cand in (Path(__file__).resolve().parent,
                     _exe_base_dir(),
                     Path.home() / "Downloads", Path.home() / "Desktop"):
            try:
                mp = core.find_pack(cand)
                if not mp:
                    continue
                m = core.load_manifest(mp)
                return cand, core.missing_volumes(cand, m)
            except core.UpdateError:
                continue
            except OSError:
                continue
        return None, []

    def _build_welcome(self):
        self.page = tk.Frame(self.root, padx=16, pady=12)
        self.page.pack(fill="both", expand=True)
        version_txt = "AUTOlive 增量更新器"
        if self.src_dir is not None:
            try:
                m = core.load_manifest(core.find_pack(self.src_dir))
                version_txt = (f"AUTOlive {m['from_versions'][0]} → {m['to_version']} 增量更新"
                               f"（{len(m['files'])} 个变更文件）")
            except core.UpdateError:
                pass
        tk.Label(self.page, text=version_txt,
                 font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
        tk.Label(self.page, justify="left", anchor="w", text=(
            "开始前请确认：已完全退出 AUTOlive（含托盘）。\n"
            "更新器将自动完成：停服探测 → 校验 → 备份 → 应用 → 读回校验。\n"
            "如更新中断或失败，会自动回滚到更新前状态，可放心重试。"
        )).pack(anchor="w", pady=(6, 10))

        self.src_var = tk.StringVar(value=str(self.src_dir or ""))
        self.src_lbl = None
        if self.src_dir is not None and not self.src_missing:
            # 更新数据已定位：免选页——用户只选安装目录；保留「更改」入口防呆。
            if self.src_dir == Path(__file__).resolve().parent:
                loc_txt = "更新数据已内置于本程序（单文件形态，无需另下数据包）"
            else:
                loc_txt = f"已自动定位更新包：{self.src_dir}"
            self.src_lbl = tk.Label(self.page, justify="left", anchor="w",
                                    foreground="#207020", text=loc_txt)
            self.src_lbl.pack(anchor="w")
            row = tk.Frame(self.page)
            row.pack(fill="x", pady=2)
            tk.Button(row, text="更改更新包位置…",
                      command=self._pick_src).pack(anchor="w")
        else:
            if self.src_dir is not None and self.src_missing:
                tk.Label(self.page, justify="left", anchor="w",
                         foreground="#b02020",
                         text="已定位到更新包目录，但缺少文件："
                              + "、".join(self.src_missing)
                              + "\n请补齐后重试，或手动定位完整目录。"
                         ).pack(anchor="w")
            else:
                tk.Label(self.page, justify="left", anchor="w",
                         foreground="#b02020",
                         text="未在本程序旁找到更新数据（单文件形态应自带；"
                              "同目录分发需含 UPDATE_MANIFEST.json + zip），"
                              "请手动定位更新包目录。"
                         ).pack(anchor="w")
            row = tk.Frame(self.page)
            row.pack(fill="x", pady=2)
            tk.Label(row, text="更新包目录：").pack(side="left")
            tk.Entry(row, textvariable=self.src_var, width=48).pack(side="left", padx=4)
            tk.Button(row, text="浏览…", command=self._pick_src).pack(side="left")

        row2 = tk.Frame(self.page)
        row2.pack(fill="x", pady=(6, 2))
        tk.Label(row2, text="安装目录：").pack(side="left")
        self.dst_var = tk.StringVar(value=core.DEFAULT_INSTALL_DIR)
        tk.Entry(row2, textvariable=self.dst_var, width=48).pack(side="left", padx=4)
        tk.Button(row2, text="浏览…", command=self._pick_dst).pack(side="left")

        self.info_lbl = tk.Label(self.page, text="", justify="left", anchor="w",
                                 foreground="#555555")
        self.info_lbl.pack(anchor="w", pady=(6, 2))
        self.src_var.trace_add("write", lambda *_: self._refresh_info())
        self.dst_var.trace_add("write", lambda *_: self._refresh_info())
        self._refresh_info()

        btns = tk.Frame(self.page)
        btns.pack(fill="x", pady=(10, 0))
        self.start_btn = tk.Button(btns, text="开始更新", width=14,
                                   command=self._start, state="disabled")
        self.start_btn.pack(side="right")
        self.root.after(200, self._validate_welcome)

    def _pick_src(self):
        d = filedialog.askdirectory(title="选择更新包所在目录")
        if d:
            self.src_var.set(d)

    def _pick_dst(self):
        d = filedialog.askdirectory(title="选择 AUTOlive 安装目录（如 C:\\AUTOlive）")
        if d:
            self.dst_var.set(d)

    def _refresh_info(self):
        if getattr(self, "src_lbl", None) is not None:
            self.src_lbl.config(
                text=(f"已自动定位更新包：{self.src_var.get() or '（未定位）'}"
                      if self.src_var.get() != str(Path(__file__).resolve().parent)
                      else "更新数据已内置于本程序（单文件形态）"))
        try:
            m = core.load_manifest(core.find_pack(self.src_var.get()))
            ok, need, free = core.check_space(self.dst_var.get(), m)
            self.info_lbl.config(text=(
                f"需要 ≈{need / 1e9:.1f} GB ｜ 目标盘可用 {free / 1e9:.1f} GB ｜ "
                f"变更 {len(m['files'])} 文件，删除 {len(m['deletions'])} 文件"
                + ("" if ok else "　⚠ 空间不足，请清理磁盘")),
                foreground="#b02020" if not ok else "#555555")
        except Exception:
            self.info_lbl.config(text="（待选择含 UPDATE_MANIFEST.json 的更新包目录）",
                                 foreground="#555555")

    def _validate_welcome(self):
        if not self._welcome_active:
            return
        ok = True
        try:
            m = core.load_manifest(core.find_pack(self.src_var.get()))
            if core.missing_volumes(self.src_var.get(), m):
                ok = False   # 缺件不得开跑——精确提示重下/补齐
            if m.get("volumes") is None and                     not (Path(self.src_var.get()) / m["zip"]).is_file():
                ok = False   # 单 zip 形态：zip 缺失同缺卷（缺件不开跑）
            if not self.dst_var.get().strip():
                ok = False
        except core.UpdateError:
            ok = False
        except OSError:
            ok = False
        self.start_btn.config(state="normal" if ok else "disabled")
        self.root.after(400, self._validate_welcome)

    def _start(self):
        src = Path(self.src_var.get())
        dst = Path(self.dst_var.get())
        self._welcome_active = False
        if not dst.is_dir():
            self._welcome_active = True
            messagebox.showerror(APP_TITLE, f"安装目录不存在：{dst}")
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
        self.cancel_btn = tk.Button(self.page, text="取消更新", command=self._cancel)
        self.cancel_btn.pack(anchor="e")
        self.closing = False
        self.root.protocol("WM_DELETE_WINDOW", self._on_close_request)

    def _on_close_request(self):
        """进度页关窗保护：应用进行中不可直接销毁——先取消并等回滚走完，
        否则半成品安装会让下次更新被版本锚误拒。"""
        if self.closing:
            return
        if self.worker is None or not self.worker.is_alive():
            self.root.destroy()
            return
        self.closing = True
        self.cancel.set()
        try:
            self.cancel_btn.config(state="disabled")
            self.phase_lbl.config(text="正在取消并回滚，请勿关闭窗口…")
        except tk.TclError:
            pass
        self.root.after(300, self._wait_worker_close)

    def _wait_worker_close(self):
        if self.worker is not None and self.worker.is_alive():
            self.root.after(300, self._wait_worker_close)
            return
        self.root.destroy()

    def _cancel(self):
        self.cancel.set()
        self.cancel_btn.config(state="disabled")
        self._log("正在取消…（将自动回滚到更新前状态）")

    def _work(self, src: Path, dst: Path):
        try:
            core.apply(src, dst,
                       on_log=lambda m: self.ui_queue.put(("log", m)),
                       on_volume=self._on_volume,
                       on_extract=self._on_extract,
                       on_verify=lambda i, n: self.ui_queue.put(
                           ("stat", f"读回校验 {i}/{n}")),
                       cancel=self.cancel)
            self.ui_queue.put(("done", None))
        except core.UpdateError as e:
            self.ui_queue.put(("fail", str(e)))
        except Exception as e:  # noqa: BLE001 —— 向导兜底：任何异常都以可读页收场
            self.ui_queue.put(("fail", f"更新过程出现未预期错误：{e}"))

    def _on_volume(self, idx: int, total: int, name: str, state: str):
        self.ui_queue.put(("phase", f"更新包校验（{idx + 1}/{total}）"))
        self.ui_queue.put(("log", f"  [{idx + 1}/{total}] {name}: {state}"))
        self.ui_queue.put(("bar", idx / total if total else 0))

    def _on_extract(self, files: int, total_files: int, done: int, total: int):
        self.ui_queue.put(("phase", "应用更新文件…"))
        self.ui_queue.put(("stat", f"{files}/{total_files} 文件　"
                                   f"{done / 1e9:.2f} / {total / 1e9:.2f} GB"))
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
        if getattr(self, "closing", False):
            self.root.destroy()
            return
        self.bar["value"] = 1000
        self.phase_lbl.config(text="更新完成")
        self.stat_lbl.config(text="")
        self.cancel_btn.destroy()
        btns = tk.Frame(self.page)
        btns.pack(fill="x", pady=(8, 0))
        tk.Button(btns, text="完成", width=12, command=self.root.destroy).pack(side="right")
        tk.Button(btns, text="打开安装目录", width=14,
                  command=lambda: __import__("os").startfile(self.dst_var.get())
                  ).pack(side="right", padx=6)
        self._log("更新完成。可从桌面快捷方式启动 AUTOlive。")

    def _finish_fail(self, message: str):
        if getattr(self, "closing", False):
            self.root.destroy()
            return
        self.phase_lbl.config(text="更新未完成", foreground="#b02020")
        self.stat_lbl.config(text="")
        self.cancel_btn.destroy()
        btns = tk.Frame(self.page)
        btns.pack(fill="x", pady=(8, 0))
        tk.Button(btns, text="关闭", width=12, command=self.root.destroy).pack(side="right")
        self._log(message)
        messagebox.showerror(APP_TITLE, message)


def main():
    parser = argparse.ArgumentParser(description="AUTOlive 增量更新器")
    parser.add_argument("--cli", action="store_true",
                        help="无头模式（构建机冒烟/装机诊断）")
    parser.add_argument("--src", help="更新包所在目录")
    parser.add_argument("--target", help="安装目录（--cli 应用模式必填）")
    parser.add_argument("--verify-only", action="store_true",
                        help="仅校验更新包，不应用")
    parser.add_argument("--allow-running", action="store_true",
                        help="跳过停服探测（仅限构建机冒烟）")
    args = parser.parse_args()
    if args.cli:
        if not args.src:
            print("[update][FAIL] --cli 需要 --src（更新包所在目录）")
            sys.exit(2)
        sys.exit(run_cli(args))
    try:
        root = tk.Tk()
        UpdaterApp(root)
        root.mainloop()
    except Exception as e:  # noqa: BLE001 —— 无控制台形态：启动异常必须可诊断
        lp = _startup_diag_log(e)
        print(f"[update][FAIL] 更新器启动失败：{e}（诊断：{lp}）")
        sys.exit(3)


if __name__ == "__main__":
    main()
