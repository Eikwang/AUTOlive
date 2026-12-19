# -*- coding: UTF-8 -*-
"""主进程 cuDNN v8 计划缓存上限守卫测试（2026-12-19 主进程内存增长根修）。

GSV 声码器卷积形状随每句音频长度变化，PyTorch 默认缓存 10000 个形状的执行计划
（每个约 31KB 宿主内存），是主进程常驻内存持续增长的来源。main.py 在导入工具
模块前把 TORCH_CUDNN_V8_API_LRU_CACHE_LIMIT 调小。
"""
import os
import subprocess
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_KEY = "TORCH_CUDNN_V8_API_LRU_CACHE_LIMIT"


def _read_main_src() -> str:
    with open(os.path.join(_ROOT, "main.py"), "r", encoding="utf-8") as f:
        return f.read()


class TestCudnnPlanCacheLimit(unittest.TestCase):
    """测试 cuDNN 计划缓存上限的设置位置、默认值与用户覆盖"""

    def test_set_before_utils_imports(self):
        """环境变量必须在首个 utils 模块导入之前设置（torch 延迟导入也不保险）"""
        src = _read_main_src()
        pos_set = src.find(f'"{_KEY}"')
        pos_first_utils = src.find("from utils")
        self.assertGreater(pos_set, 0)
        self.assertGreater(pos_first_utils, 0)
        self.assertLess(pos_set, pos_first_utils)

    def test_uses_setdefault_with_small_limit(self):
        """默认 128（远小于 PyTorch 默认 10000），且尊重用户已设置的值"""
        src = _read_main_src()
        self.assertIn(f'os.environ.setdefault("{_KEY}", "128")', src)

    def test_importing_main_applies_default(self):
        """导入 main.py 后未显式设置时取默认值 128"""
        env = dict(os.environ)
        env.pop(_KEY, None)
        env["PYTHONIOENCODING"] = "utf-8"
        code = (f"import os; import main; print(os.environ.get('{_KEY}'))")
        out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, env=env,
                             capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-800:])
        self.assertEqual(out.stdout.strip().splitlines()[-1], "128")

    def test_user_override_respected(self):
        """用户显式设置的值不被覆盖"""
        env = dict(os.environ)
        env[_KEY] = "7"
        env["PYTHONIOENCODING"] = "utf-8"
        code = (f"import os; import main; print(os.environ.get('{_KEY}'))")
        out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, env=env,
                             capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-800:])
        self.assertEqual(out.stdout.strip().splitlines()[-1], "7")


if __name__ == "__main__":
    unittest.main()
