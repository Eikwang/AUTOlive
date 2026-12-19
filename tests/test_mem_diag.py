"""
主进程内存诊断（utils/mem_diag）测试
"""

import os
import shutil
import tempfile
import threading
import tracemalloc
import unittest


class TestMemDiag(unittest.TestCase):
    """测试内存诊断开关、采样报告与增长归因"""

    def setUp(self):
        """测试前准备：隔离环境变量与模块启动状态"""
        self.tmp_dir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.tmp_dir, "config.json")
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write("{}")
        self._env_flag = os.environ.pop("AUTOLIVE_MEM_DIAG", None)
        self._env_first = os.environ.pop("AUTOLIVE_MEM_DIAG_FIRST_S", None)
        from utils import mem_diag
        self.mod = mem_diag
        self.mod._started = False
        if tracemalloc.is_tracing():
            tracemalloc.stop()

    def tearDown(self):
        """测试后清理：停止追踪、还原环境变量与启动状态"""
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        for name, value in (("AUTOLIVE_MEM_DIAG", self._env_flag),
                           ("AUTOLIVE_MEM_DIAG_FIRST_S", self._env_first)):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.mod._started = False
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _set_config(self, value) -> None:
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write('{"system": {"mem_diag": %s}}' % ("true" if value is True else str(value).lower()))

    def test_disabled_by_default(self):
        """默认关闭：无环境变量、无配置键时不启用"""
        self.assertFalse(self.mod.enabled(self.config_path))
        self.assertFalse(self.mod.maybe_start(self.config_path))
        self.assertFalse(tracemalloc.is_tracing())

    def test_enabled_by_env(self):
        """环境变量 AUTOLIVE_MEM_DIAG=1 启用"""
        os.environ["AUTOLIVE_MEM_DIAG"] = "1"
        self.assertTrue(self.mod.enabled(self.config_path))
        os.environ["AUTOLIVE_MEM_DIAG"] = "0"
        self.assertFalse(self.mod.enabled(self.config_path))

    def test_enabled_by_config(self):
        """config.json 的 system.mem_diag=true 启用；false 不启用"""
        self._set_config(False)
        self.assertFalse(self.mod.enabled(self.config_path))
        self._set_config(True)
        self.assertTrue(self.mod.enabled(self.config_path))

    def test_maybe_start_starts_tracing_once(self):
        """启用后启动追踪与采样线程，且幂等"""
        os.environ["AUTOLIVE_MEM_DIAG"] = "1"
        os.environ["AUTOLIVE_MEM_DIAG_FIRST_S"] = "3600"
        self.assertTrue(self.mod.maybe_start(self.config_path))
        self.assertTrue(tracemalloc.is_tracing())
        self.assertTrue(any(t.name == "mem-diag" for t in threading.enumerate()))
        n_threads = threading.active_count()
        self.assertFalse(self.mod.maybe_start(self.config_path))  # 已启动：幂等不重复
        self.assertEqual(threading.active_count(), n_threads)

    def test_report_growth_attribution(self):
        """报告落盘；两次采样间新增的 Python 对象按 文件:行号 归因"""
        tracemalloc.start(1)
        out_path = os.path.join(self.tmp_dir, "log", "mem_diag_test.log")
        snapshot, proc, _vm = self.mod._write_report(out_path, 1, None, {}, {})
        self.assertTrue(os.path.isfile(out_path))
        retained = bytearray(4 * 1024 * 1024)  # noqa: F841 —— 模拟采样间新增驻留对象
        self.mod._write_report(out_path, 2, snapshot, proc, _vm)
        with open(out_path, "r", encoding="utf-8") as f:
            text = f.read()
        self.assertIn("===== mem-diag #2", text)
        self.assertIn("tracemalloc: current=", text)
        self.assertIn("threads: ", text)
        self.assertIn("--- top 15 by size now ---", text)
        self.assertIn("vm_private: class committedMB residentMB count", text)
        # 新增 4MB 对象应被归因到本测试文件
        self.assertIn("+4.00MB", text)
        self.assertIn("test_mem_diag.py:", text.split("--- growth since previous")[1])

    def test_proc_metrics_available(self):
        """进程指标可读（private/ws 字段存在）"""
        metrics = self.mod._proc_metrics()
        self.assertIn("private_mb", metrics)
        self.assertGreater(metrics["private_mb"], 0)


if __name__ == "__main__":
    unittest.main()
