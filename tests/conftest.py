# -*- coding: UTF-8 -*-
"""
pytest configuration file
Provides common test fixtures and utility functions
"""

import pytest
import sys
import os
import json
import tempfile
import shutil
import types
from pathlib import Path
from unittest.mock import Mock, patch, MagicMock
from datetime import datetime, timedelta

# Add project root to Python path
sys.path.insert(0, str(Path(__file__).parent.parent))

# Import project modules
from utils.config import Config
from utils.db import SQLiteDB


@pytest.fixture(scope="session")
def project_root():
    """Project root directory"""
    return Path(__file__).parent.parent


@pytest.fixture(scope="session")
def test_data_dir(project_root):
    """Test data directory"""
    test_data = project_root / "test_data"
    test_data.mkdir(exist_ok=True)
    return test_data


@pytest.fixture
def config_path():
    """Configuration file path"""
    return "config.json"


@pytest.fixture
def sample_config():
    """Sample configuration"""
    return {
        "platform": "talk",
        "chat_type": "custom_llm",
        "room_display_id": "278333",
        "llm": {
            "provider": "openai",
            "model": "gpt-3.5-turbo",
            "api_key": "test-key"
        },
        "tts": {
            "provider": "edge-tts",
            "voice": "zh-CN-XiaoxiaoNeural"
        }
    }


@pytest.fixture
def temp_config_file(sample_config, tmp_path):
    """Temporary configuration file"""
    config_file = tmp_path / "test_config.json"
    with open(config_file, 'w', encoding='utf-8') as f:
        json.dump(sample_config, f, ensure_ascii=False, indent=2)
    return str(config_file)


@pytest.fixture
def config_instance(temp_config_file):
    """Configuration instance"""
    return Config(temp_config_file)


@pytest.fixture
def temp_db_file(tmp_path):
    """Temporary database file"""
    db_file = tmp_path / "test.db"
    return str(db_file)


@pytest.fixture
def db_instance(temp_db_file):
    """Database instance"""
    db = SQLiteDB(temp_db_file)
    yield db
    # Cleanup: close all connections
    while not db.connection_pool.empty():
        try:
            conn = db.connection_pool.get_nowait()
            conn.close()
        except:
            break


@pytest.fixture
def sample_db_data():
    """Sample database data"""
    return {
        "users": [
            {"id": 1, "name": "test_user1", "score": 100},
            {"id": 2, "name": "test_user2", "score": 200},
            {"id": 3, "name": "test_user3", "score": 150}
        ],
        "questions": [
            {"id": 1, "question": "What is AI?", "answer": "Artificial Intelligence"},
            {"id": 2, "question": "What is Python?", "answer": "Programming language"}
        ]
    }


@pytest.fixture
def mock_logger():
    """Mock logger"""
    with patch('utils.logger.logger') as mock:
        yield mock


@pytest.fixture
def sample_text():
    """Sample text data"""
    return {
        "chinese": "Hello, World! This is a test text.",
        "english": "Hello, World! This is a test text.",
        "mixed": "Hello World",
        "empty": "",
        "special_chars": "!@#$%^&*()_+-=[]{}|;':\",./<>?",
        "long": "This is a long text. " * 100
    }


@pytest.fixture
def sample_audio_file(tmp_path):
    """Sample audio file path"""
    audio_file = tmp_path / "test_audio.wav"
    # Create an empty audio file for testing
    audio_file.touch()
    return str(audio_file)


@pytest.fixture
def sample_image_file(tmp_path):
    """Sample image file path"""
    image_file = tmp_path / "test_image.jpg"
    # Create an empty image file for testing
    image_file.touch()
    return str(image_file)


@pytest.fixture
def mock_requests():
    """Mock requests library"""
    with patch('requests.get') as mock_get, \
         patch('requests.post') as mock_post:
        yield {
            'get': mock_get,
            'post': mock_post
        }


@pytest.fixture
def sample_api_response():
    """Sample API response"""
    return {
        "success": {
            "status": 200,
            "data": {"message": "success"},
            "headers": {"Content-Type": "application/json"}
        },
        "error": {
            "status": 500,
            "data": {"error": "Internal Server Error"},
            "headers": {"Content-Type": "application/json"}
        },
        "timeout": {
            "status": 408,
            "data": {"error": "Request Timeout"},
            "headers": {"Content-Type": "application/json"}
        }
    }


@pytest.fixture
def sample_datetime():
    """Sample datetime"""
    return {
        "now": datetime.now(),
        "past": datetime.now() - timedelta(days=7),
        "future": datetime.now() + timedelta(days=7),
        "format": "%Y-%m-%d %H:%M:%S"
    }


@pytest.fixture(autouse=True)
def setup_test_environment():
    """Automatically setup test environment"""
    # Setup before test
    os.environ["TESTING"] = "true"
    os.environ["LOG_LEVEL"] = "DEBUG"

    yield

    # Cleanup after test
    os.environ.pop("TESTING", None)
    os.environ.pop("LOG_LEVEL", None)


@pytest.fixture(autouse=True)
def _isolate_choreo_config_writer(tmp_path, monkeypatch):
    """纵深防御（2026-11-05 调查批次）：choreography 端点写者
    orchestration.api._write_choreography_section 的 _config_path() 默认返回
    cwd 相对路径——pytest cwd=项目根=真实 config.json。任何无隔离的
    POST /choreography/rules 测试（applied=True 分支）都会用测试固件整节
    覆盖生产配置（实测事故：girl_A 固件覆盖用户编排规则，写者指纹=
    test_choreography_completion.py::test_rules_endpoint_non_loopback_403_
    with_allow，全字段与 _cfg_node(enable=False) 逐键吻合）。

    测试会话内一律重定向 tmp；个别测试可再自行 monkeypatch 覆盖本默认
    （monkeypatch 栈式生效，测试内 setattr 优先）。"""
    from utils.orchestration import api as choreo_api
    monkeypatch.setattr(choreo_api, "_config_path",
                        lambda: str(tmp_path / "config.json"))
    yield


_MISSING = object()
_STUB_RISK_MODULES = ("torch", "cv2")


def make_torch_stub():
    """T7b（2026-12-15）完备 torch stub 工厂（单源）——供无 torch 主环境
    测试经 stub import realface 渲染域模块使用。

    收口背景：choreo_t6_yield/gaze_gate 各自塞的 stub 形态不一（前者只有
    Tensor，后者 else 分支按测试序补属性）——全量序中 render_loop 模块缓存
    绑定先到的不完备 stub，产品代码 torch.zeros（render_loop.py:2297 immediate
    路径）AttributeError 偶发红（epoch 测试三轮递进才定位）。
    工厂给出 render_loop 常见 API 面（zeros/Tensor/float32/cat/from_numpy/
    cuda 系）——多余键无害（测试专用 stub）；真 torch 在场（runtime312）时
    不经此工厂（sys.modules 已有真模块，注入守卫分支不触发）。"""
    stub = types.ModuleType("torch")
    stub.Tensor = object
    stub.float32 = "float32"
    # zeros 返回 list（支持切片赋值 lip_all[0:_first]=lip0——gaze immediate
    # 路径断言链的形态依赖；_FakeTensor 同语义）
    stub.zeros = lambda *a, **k: [0.0] * (a[0] if a else 0)
    stub.cat = lambda seq, dim=0: list(seq)
    stub.from_numpy = lambda arr: list(arr)
    stub.is_available = lambda: False
    stub.cuda = types.SimpleNamespace(
        is_available=lambda: False, empty_cache=lambda: None,
        synchronize=lambda: None, memory_stats=lambda: {},
        memory_reserved=lambda: 0)
    return stub


@pytest.fixture(autouse=True)
def _restore_stub_risk_modules():
    """T7b 污染治理（2026-12-15）：sys.modules 窄域快照恢复。

    现存裸注入（无恢复）5 处：test_choreo_t6_yield.py:209/213、
    test_realface_gaze_gate.py:41/48、test_rvc_realtime_service.py:28——
    torch/cv2 stub 进程级留存击穿后续测试的 pytest.importorskip
    （实证：gaze_gate 先跑→train_streamer 7 项 FAILED 化——stub 被当作
    真 torch 导入，torch.save 报 AttributeError；全量 41 failed 中 7 项
    即此泄漏次生）。

    本 fixture 每测试 teardown 恢复两键原状（快照无则删、有则还原）：
    - 单跑行为不变（同文件后续测试重新走「not in sys.modules」注入守卫
      分支；render_loop 等已 import 模块走模块缓存，绑定不重算）；
    - runtime312 真模块场景恢复为真模块键映射（else 补属性分支在真 torch
      场景因属性已存在实际零注入，无对象级污染需要撤销）。
    新增 stub 注入一律优先 monkeypatch.setitem（自动恢复）；本 fixture
    为裸注入兜底。"""
    saved = {m: sys.modules.get(m, _MISSING) for m in _STUB_RISK_MODULES}
    yield
    for m in _STUB_RISK_MODULES:
        cur = saved[m]
        if cur is _MISSING:
            mod = sys.modules.get(m)
            # 只删动态 stub（无 __file__）。真模块（有 __file__，如 runtime312
            # 的 torch）测试内合法 lazy import 必须保留——删键会迫使下一次
            # import 重执行 torch/__init__，C 扩展层 TORCH_LIBRARY 双重注册
            # 直接 RuntimeError（2026-12-25 实证：gsv_empty_segment_guard
            # module fixture 4 ERROR 全源于此，standalone 单文件可复现）。
            if mod is not None and getattr(mod, "__file__", None) is None:
                sys.modules.pop(m, None)
        else:
            sys.modules[m] = cur


@pytest.fixture(scope="session", autouse=True)
def _provision_test_config(project_root):
    """首启零配置镜像（webui.py bootstrap #5 同语义，2026-12-25 批）。

    config.json 为用户在产配置（.gitignore /config.json，不入库）——fresh
    worktree/CI 树缺该文件时，装机守卫类测试（webui 功能分组/ASR talk 键/
    enable 路径/ums_api 随附配置）原本只能靠测试中途写者意外生成一份缺省
    config 才"绿"（实测：全量 run 中途 init_config 落盘，先红后绿假象）。
    会话开始时缺文件则以 config.example.json 复制落位（生产首启行为），
    使上述测试运行在真实的新装机状态上；文件在场（部署机）一律不动。"""
    cfg = project_root / "config.json"
    example = project_root / "config.example.json"
    if not cfg.exists() and example.exists():
        shutil.copyfile(example, cfg)
    yield


def pytest_collection_finish(session):
    """T7b 污染治理（2026-12-15）：收集期注入兜底清理。

    test_rvc_realtime_service.py 顶层 `try import torch except: 塞 stub` 在
    pytest **收集阶段**（import 测试模块时）即入 sys.modules——per-test
    恢复 fixture 管不到收集期，全量序中后续文件的 pytest.importorskip
    被 stub 击穿（四文件合并实证：gaze_gate+rvc 先收集→train_streamer
    7 项 FAILED 化；两文件无 rvc 时同序 SKIP ✓）。

    仅清除动态 stub（types.ModuleType 动态创建=无 __file__）；真模块
    （runtime312 的 torch/cv2）不动。删除键映射不影响已 import 模块的
    绑定（rvc 自身引用不受损），后续 importorskip 恢复真实探测语义。"""
    for m in _STUB_RISK_MODULES:
        mod = sys.modules.get(m)
        if mod is not None and getattr(mod, "__file__", None) is None:
            del sys.modules[m]


# T7b 第二刀（2026-12-15）：QueueMixin/PlaybackMixin 类级登记表 autouse 清理。
# 单跑绿全量红的机制之一：跨文件残留的类态（_reply_gate_active/_abandoned/
# _split_group_active/消费回执环形窗等）改变后续文件的判定输入（12-05
# deferred#3 先例的延续）。clear() 而非重新赋值（保留对象身份——实例方法
# 可能持有类 dict 直接引用）；锁对象不清理（不可换）；TTL/常量不动。
# 二分实证补录：song_reply 3 项全量红的键源=_reply_gate_consume_active
# （R-A 消费侧活表，723 行 _discard_stale_replies_for_song 豁免单源）——
# 首版清单漏收；_llm_inflight/_inline_produce_waiters/_synth_inflight/
# 两个 *_alarm_last 冷却戳同步补齐。
_QUEUE_CLASS_STATE_DICTS = (
    "_consumed_receipts", "_consumed_by_type", "_consumed_mono_by_type",
    "_cancelled_choreo_steps", "_reply_gate_pending", "_reply_gate_abandoned",
    "_reply_gate_active", "_split_group_active", "_reply_gate_extended",
    "_reply_gate_abandoned_long", "_reply_group_preregistered",
    "_reply_gate_consume_active", "_llm_inflight",
    "_inline_groups_inflight", "_inline_produce_beat",
)
_QUEUE_CLASS_STATE_RESETS = {
    "_consumed_total": 0, "_inline_produce_slot": None,
    "_inline_produce_waiters": 0, "_synth_inflight": 0,
}


@pytest.fixture(autouse=True)
def _reset_queue_class_state():
    """每个测试从干净类态开始（与隔离单跑语义一致）。"""
    from utils.audio.queue_manager import QueueMixin
    from utils.audio.playback_manager import PlaybackMixin
    for attr in _QUEUE_CLASS_STATE_DICTS:
        getattr(QueueMixin, attr).clear()
    for attr, val in _QUEUE_CLASS_STATE_RESETS.items():
        setattr(QueueMixin, attr, val)
    PlaybackMixin._song_timing_alarm_last.clear()
    PlaybackMixin._gate_timeout_alarm_last = 0.0
    yield


@pytest.fixture
def capture_logs(caplog):
    """Capture log output"""
    import logging
    with caplog.at_level(logging.DEBUG):
        yield caplog


# Mark slow tests
def pytest_configure(config):
    """Configure pytest"""
    config.addinivalue_line(
        "markers", "slow: mark test as slow running"
    )
    config.addinivalue_line(
        "markers", "integration: mark test as integration test"
    )
    config.addinivalue_line(
        "markers", "unit: mark test as unit test"
    )
    config.addinivalue_line(
        "markers", "database: mark test as database test"
    )


# Test report hook
def pytest_runtest_makereport(item, call):
    """Custom test report"""
    if call.when == "call":
        # Record test execution time
        duration = call.duration
        if duration > 1.0:  # Tests taking more than 1 second
            item.user_properties.append(("slow_test", True))