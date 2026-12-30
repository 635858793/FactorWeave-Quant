import sys
import os
from unittest.mock import MagicMock

# R256-P2: 测试专用占位符密钥 (仅测试进程, 不污染 .env; 参照 web/backend/config/settings.py:146-171 双闸)
# ENCRYPTION_KEY 由 Fernet.generate_key() 生成 (32-byte url-safe base64, 已实测 Fernet() 可解析)
os.environ.setdefault('JWT_SECRET_KEY', 'test-secret-key-r256-0123456789abcdef')
os.environ.setdefault('ENCRYPTION_KEY', 'gPvOPsE3pSmGEU9mC7r2AHrVToBWYgCbqFsxSUJiz_M=')

os.environ.setdefault('MPLBACKEND', 'Agg')

# R4: matplotlib Qt backend offscreen 真实可导入; mock 致 FigureCanvas=MagicMock,
# level2/order_book 面板 addWidget 假 error。移除 mock。
_QT_MOCK_MODULES = []

_GUI_MOCK_MODULES = [
    # R258-P0: 移除 'gui' / 'gui.utils' / 'gui.utils.responsive_helper' 三行 ——
    # 实证 responsive_helper.py:27-31 无 QApplication 时安全返回 1.0 (offscreen 安全),
    # gui/__init__.py 为惰性 __getattr__ 导入 (gui/__init__.py:13-23), gui/utils/__init__.py 为空。
    # mock 顶层包会阻断真实子模块导入 (mock 无 __path__), 导致响应式工具不可测且
    # r25x 系列文件 collection 阶段 pop mock 后行为不一致 (R258 交叉验证实证)。
    # R261-c5: 移除 'gui.dialogs' 顶层 mock —— BaseDialog 构造路径不触碰
    # QApplication/desktop (base_dialog.py:133-144 构造, desktop 仅 showEvent:249 触发),
    # 允许真实子模块导入以支持真实 GUI 实例化测试 (tests/gui/test_base_dialog_real.py)。
    # 以下子模块经 R261-c5 独立进程实证存在硬问题, 保留/回退 mock:
    #  - strategy_manager_dialog: 模块级重依赖 (core.services.*/gui.components.*), 未纳入真实测试
    #  - intelligent_model_selection_dialog: 模块级硬导入 gui.widgets.intelligent_model_selection.* (L27-29)
    #  - plugin_manager_dialog_unified: PluginManagerDialogUnified 构造创建并 start QTimer (L582-590)
    #  - ai_prediction_config_dialog / account_management_dialog / distributed_node_monitor_dialog /
    #    distributed_service_monitor_dialog: 模块级 import 缺陷 (NameError: BaseDialog/QDialog 未定义)
    #  - data_management_dialog_unified / webgpu_status_dialog / indicator_selection_dialog /
    #    system_optimizer_dialog / model_training_dialog:
    #    导入/实例化触发 Qt 硬崩溃 (0xC0000005/0xC0000409)
    #  - llm_config_dialog: 默认构造抛 AttributeError (llm_config_service 为 None)
    'gui.dialogs.strategy_manager_dialog',
    'gui.dialogs.intelligent_model_selection_dialog',
    'gui.dialogs.plugin_manager_dialog_unified',
    'gui.dialogs.ai_prediction_config_dialog',
    'gui.dialogs.account_management_dialog',
    'gui.dialogs.distributed_node_monitor_dialog',
    'gui.dialogs.distributed_service_monitor_dialog',
    'gui.dialogs.data_management_dialog_unified',
    'gui.dialogs.webgpu_status_dialog',
    'gui.dialogs.indicator_selection_dialog',
    'gui.dialogs.system_optimizer_dialog',
    'gui.dialogs.model_training_dialog',
    'gui.dialogs.llm_config_dialog',
    # R3: 移除 gui.widgets 整包 mock —— MagicMock 无 __path__ 阻断真实子模块
    # 导入 ('gui.widgets' is not a package), 致 strategy_components/ui_improvements
    # 等约98条旧测试假失败。offscreen 下真实模块可导入; 确有硬崩溃的子模块
    # 应单点 mock 并注明, 不再整包 mock。
    'gui.widgets.trading_panel',
    # R4: order_book_widget offscreen 真实可导入, 移除 mock
    # 1000轮2批次1: backtest_widget/performance.tabs/main_window_coordinator 真实可导入, 移除 mock (mock 致假通过测试 return False 被掩盖)
    'core.ui',
    'core.ui.panels',
    'core.ui.panels.base_panel',
    'core.ui.panels.left_panel',
    'core.ui.panels.middle_panel',
    'core.ui.panels.right_panel',
    'core.ui.panels.bottom_panel',
    'core.ui.widgets',
]

for _mod in _QT_MOCK_MODULES + _GUI_MOCK_MODULES:
    if _mod not in sys.modules:
        _mock = MagicMock()
        _mock.__name__ = _mod
        _mock.__file__ = f'<mock:{_mod}>'
        sys.modules[_mod] = _mock

import pytest
import tempfile
import shutil
from unittest.mock import patch
from typing import Generator, Dict, Any
import sqlite3
import pandas as pd
from datetime import datetime, timedelta

pytest_plugins = ('pytest_asyncio',)


@pytest.fixture(scope='session')
def temp_dir():
    """临时目录 fixture"""
    temp = tempfile.mkdtemp()
    yield temp
    shutil.rmtree(temp, ignore_errors=True)


@pytest.fixture(scope='session')
def mock_config(temp_dir) -> Dict[str, Any]:
    """模拟配置 fixture"""
    return {
        'database': {
            'path': temp_dir,
            'duckdb_path': os.path.join(temp_dir, 'market_data.duckdb'),
            'sqlite_path': os.path.join(temp_dir, 'hikyuu.db'),
        },
        'trading': {
            'default_account': 'test_account',
            'risk_level': 'medium',
        },
        'logging': {
            'level': 'DEBUG',
            'format': '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        },
    }


@pytest.fixture
def mock_service_container():
    """模拟服务容器 fixture"""
    container = MagicMock()
    container.resolve = MagicMock(return_value=MagicMock())
    return container


@pytest.fixture
def mock_event_bus():
    """模拟事件总线 fixture"""
    event_bus = MagicMock()
    event_bus.publish = MagicMock()
    event_bus.subscribe = MagicMock()
    event_bus.unsubscribe = MagicMock()
    return event_bus


@pytest.fixture
def sample_account_data() -> Dict[str, Any]:
    """示例账户数据 fixture"""
    return {
        'account_id': 'test_account_001',
        'account_name': '测试账户',
        'account_type': 'simulated',
        'status': 'active',
        'balance': 100000.0,
        'available_balance': 100000.0,
        'frozen_balance': 0.0,
        'market_value': 0.0,
        'total_assets': 100000.0,
        'profit_loss': 0.0,
        'profit_loss_ratio': 0.0,
        'create_time': datetime.now().isoformat(),
        'update_time': datetime.now().isoformat(),
        'user_id': 'test_user',
    }


@pytest.fixture
def sample_stock_data() -> Dict[str, Any]:
    """示例股票数据 fixture"""
    return {
        'code': '600000',
        'name': '浦发银行',
        'market': 'SH',
        'industry': '银行',
        'list_date': '1999-11-10',
        'status': 'active',
    }


@pytest.fixture
def sample_kline_data() -> pd.DataFrame:
    """示例K线数据 fixture"""
    dates = pd.date_range(start='2024-01-01', periods=100, freq='D')
    return pd.DataFrame({
        'trade_date': dates,
        'open': [10.0 + i * 0.1 for i in range(100)],
        'high': [10.5 + i * 0.1 for i in range(100)],
        'low': [9.5 + i * 0.1 for i in range(100)],
        'close': [10.2 + i * 0.1 for i in range(100)],
        'volume': [1000000 + i * 1000 for i in range(100)],
        'amount': [10000000 + i * 10000 for i in range(100)],
    })


@pytest.fixture
def sample_market_data() -> Dict[str, Any]:
    """示例行情数据 fixture"""
    return {
        'date': datetime(2024, 1, 15),
        'index_code': '600000',
        'index_name': '浦发银行',
        'open': 10.2,
        'high': 10.5,
        'low': 10.0,
        'close': 10.3,
        'volume': 1500000,
        'amount': 15000000,
        'change': 0.15,
        'change_pct': 1.5,
    }


@pytest.fixture
def sample_order_data():
    """示例订单数据 fixture"""
    from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus
    from core.plugin_types import AssetType
    
    now = datetime.now()
    return Order(
        order_id='ORDER_20240115_001',
        strategy_id='STRAT_001',
        asset_type=AssetType.STOCK_A,
        stock_code='600000',
        order_type=OrderType.BUY,
        order_category=OrderCategory.LIMIT,
        order_price=10.2,
        order_quantity=1000,
        order_status=OrderStatus.PENDING,
        create_time=now,
        update_time=now,
        user_id='test_user',
        account_id='test_account_001',
    )


@pytest.fixture
def temp_sqlite_db(temp_dir):
    """临时 SQLite 数据库 fixture"""
    db_path = os.path.join(temp_dir, 'test_db.sqlite')
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS accounts (
            account_id TEXT PRIMARY KEY,
            name TEXT,
            account_type TEXT,
            capital REAL,
            status TEXT,
            data TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS stocks (
            code TEXT PRIMARY KEY,
            name TEXT,
            market TEXT,
            industry TEXT,
            list_date TEXT,
            status TEXT
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS kline (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            stock_code TEXT,
            period TEXT,
            trade_date TEXT,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume INTEGER,
            amount REAL
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS market (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT,
            trade_date TEXT,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume INTEGER,
            amount REAL,
            change_pct REAL
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            category TEXT,
            value REAL,
            timestamp INTEGER,
            metadata TEXT
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            account_id TEXT,
            symbol TEXT,
            side TEXT,
            order_type TEXT,
            price REAL,
            quantity INTEGER,
            status TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    ''')

    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def mock_duckdb_operations():
    """模拟 DuckDB 操作 fixture"""
    operations = MagicMock()
    operations.insert_stock_info = MagicMock(return_value=True)
    operations.update_stock_info = MagicMock(return_value=True)
    operations.delete_stock_info = MagicMock(return_value=True)
    operations.insert_kline_data = MagicMock(return_value=True)
    operations.delete_kline_data = MagicMock(return_value=True)
    operations.insert_market_data = MagicMock(return_value=True)
    operations.update_market_data = MagicMock(return_value=True)
    operations.delete_market_data = MagicMock(return_value=True)
    return operations


@pytest.fixture
def sample_risk_metrics() -> Dict[str, Any]:
    """示例风险指标 fixture"""
    return {
        'sharpe_ratio': 1.5,
        'max_drawdown': 0.15,
        'volatility': 0.2,
        'beta': 1.1,
        'alpha': 0.05,
        'var_95': 0.02,
        'sortino_ratio': 2.0,
    }


@pytest.fixture
def mock_logger():
    """模拟日志记录器 fixture"""
    logger = MagicMock()
    logger.debug = MagicMock()
    logger.info = MagicMock()
    logger.warning = MagicMock()
    logger.error = MagicMock()
    logger.critical = MagicMock()
    return logger


@pytest.fixture
def app_config():
    """应用配置 fixture"""
    return {
        'app_name': 'Hikyuu UI Test',
        'version': '1.0.0',
        'debug': True,
        'log_level': 'DEBUG',
    }


def pytest_configure(config):
    """Pytest 配置钩子"""
    config.addinivalue_line(
        'markers', 'slow: marks tests as slow (deselect with \'-m "not slow"\')'
    )
    config.addinivalue_line(
        'markers', 'integration: marks tests as integration tests'
    )


def pytest_collection_modifyitems(config, items):
    """测试项目修改钩子"""
    for item in items:
        if 'slow' in item.name.lower():
            item.add_marker(pytest.mark.slow)
        if 'integration' in item.name.lower():
            item.add_marker(pytest.mark.integration)


@pytest.fixture
def mock_crypto_utils():
    """模拟加密工具 fixture"""
    with patch('core.utils.crypto_utils.CryptoUtils') as mock:
        mock.encrypt = MagicMock(return_value='encrypted_data')
        mock.decrypt = MagicMock(return_value='{"key": "value"}')
        mock.generate_key = MagicMock(return_value='test_key_32_bytes_long_')
        yield mock


@pytest.fixture
def mock_database_service(temp_sqlite_db):
    """模拟数据库服务 fixture"""
    service = MagicMock()
    service.get_connection = MagicMock(return_value=temp_sqlite_db)
    service.execute_query = MagicMock(return_value=[])
    service.execute_update = MagicMock(return_value=1)
    return service


@pytest.fixture
def cleanup_temp_files(temp_dir):
    """清理临时文件 fixture"""
    yield
    for file in os.listdir(temp_dir):
        file_path = os.path.join(temp_dir, file)
        try:
            if os.path.isfile(file_path):
                os.remove(file_path)
        except Exception:
            pass


def pytest_runtest_setup(item):
    """每个测试前设置"""
    pass


def pytest_runtest_teardown(item, nextitem):
    """每个测试后清理"""
    pass


@pytest.fixture(scope='module')
def test_module():
    """测试模块 fixture"""
    class TestModule:
        def __init__(self):
            self.setup_complete = False
            self.test_data = {}

        def setup(self):
            self.setup_complete = True

        def add_test_data(self, key, value):
            self.test_data[key] = value

        def get_test_data(self, key):
            return self.test_data.get(key)

    module = TestModule()
    yield module


# R5: session级 QApplication(offscreen),widget测试单独跑不再abort/顺序依赖
import pytest as _pytest

@_pytest.fixture(scope='session', autouse=True)
def _qapp_session():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    try:
        from PyQt5.QtWidgets import QApplication
    except Exception:
        yield None
        return
    app = QApplication.instance() or QApplication([])
    yield app


# 1000轮2批次1: 旧测试以 return True/False 表成败, pytest 忽略返回值致假通过。
# 钩子将 return False 判为失败; 异步测试让行给 asyncio 插件/默认处理。
import inspect as _inspect


def pytest_pyfunc_call(pyfuncitem):
    testfunction = pyfuncitem.obj
    if _inspect.iscoroutinefunction(testfunction):
        return None
    funcargs = pyfuncitem.funcargs
    testargs = {arg: funcargs[arg] for arg in pyfuncitem._fixtureinfo.argnames}
    result = testfunction(**testargs)
    if result is not None and result is not True:
        # return False/0/元组/dict/数值 都是旧打印式判定, pytest 忽略即假通过
        raise AssertionError(
            f"{pyfuncitem.nodeid}: test returned {result!r} "
            "(legacy print-style check; use assert)")
    return True
