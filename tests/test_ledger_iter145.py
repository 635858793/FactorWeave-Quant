"""迭代145 回归:插件市场身份/基本面旧值/分布式入队历史。"""
import hashlib
import json
import zipfile

import pytest


def _plugin_zip(path, name='Demo', version='1.0.0', pad=0):
    meta = {'name': name, 'version': version, 'description': 'd' * pad}
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('plugin.json', json.dumps(meta))
        z.writestr('main.py', 'X=1\n')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_plugin_info_rejects_bad_rating_and_sha():
    from plugins.plugin_market import PluginInfo
    base = {'metadata': {'name': 'Demo', 'version': '1.0.0'}}
    with pytest.raises(ValueError):
        PluginInfo.from_dict({**base, 'rating': float('nan')})
    with pytest.raises(ValueError):
        PluginInfo.from_dict({**base, 'rating': 'bad'})
    with pytest.raises(ValueError):
        PluginInfo.from_dict({**base, 'file_size': -5})
    with pytest.raises(ValueError):
        PluginInfo.from_dict({**base, 'sha256': 'nothex'})
    ok = PluginInfo.from_dict({**base, 'rating': 4.5, 'sha256': 'a' * 64})
    assert ok.rating == 4.5


def test_plugin_details_identity_checked(monkeypatch):
    from plugins.plugin_market import PluginMarketAPI
    api = PluginMarketAPI.__new__(PluginMarketAPI)
    api.base_url = 'https://example.invalid/plugins'

    class Resp:
        headers = {}
        content = json.dumps({'metadata': {'name': 'Wrong', 'version': '1'}}).encode()

        def raise_for_status(self):
            pass

    class Sess:
        def get(self, *a, **k):
            return Resp()

    api.session = Sess()
    with pytest.raises(Exception):
        api.get_plugin_details('Requested')


def test_installer_identity_and_preserves_local_source(tmp_path):
    from plugins.plugin_market import PluginInstaller
    src = tmp_path / 'demo.zip'
    sha = _plugin_zip(src, name='TotallyDifferent')
    inst = PluginInstaller(str(tmp_path / 'plugins'))
    assert inst.install_plugin(str(src), expected_sha256=sha,
                               expected_name='Demo') is False
    assert src.exists()
    assert inst.install_plugin(str(src), expected_sha256=sha,
                               expected_name='TotallyDifferent') is True
    assert src.exists()  # 本地源文件不删
    assert (tmp_path / 'plugins' / 'TotallyDifferent' / 'plugin.json').exists()


def test_installer_rejects_oversized_metadata(tmp_path):
    from plugins.plugin_market import PluginInstaller
    src = tmp_path / 'big.zip'
    sha = _plugin_zip(src, pad=2 * 1024 * 1024)
    inst = PluginInstaller(str(tmp_path / 'plugins'))
    assert inst.install_plugin(str(src), expected_sha256=sha) is False
    assert src.exists()


def test_enqueue_failure_preserves_completed_history():
    import asyncio
    from distributed_node.task_executor import TaskExecutor
    from distributed_node.api.models import TaskResult, TaskStatus, TaskType

    async def run():
        ex = TaskExecutor()
        ex._store_completed('old', TaskResult(
            task_id='old', status=TaskStatus.COMPLETED, result={'x': 1}))
        with pytest.raises(ValueError):
            ex.enqueue_task('old', TaskType.DATA_IMPORT, {}, priority=99)
        assert ex.get_task_status('old').status == TaskStatus.COMPLETED
        with pytest.raises(ValueError):
            ex.enqueue_task('new', 'data_import', {})
        with pytest.raises(ValueError):
            ex.enqueue_task('   ', TaskType.DATA_IMPORT, {})

    asyncio.run(run())


def test_executor_rejects_zero_workers():
    from distributed_node.task_executor import TaskExecutor

    class Cfg:
        max_workers = 0

    with pytest.raises(ValueError):
        TaskExecutor(Cfg())

def test_account_to_dict_redacts_and_simulation_roundtrip():
    from datetime import datetime
    from core.trading.account_models import Account, AccountStatus
    a = Account(account_id='a1', account_name='n', account_type='stock',
                status=AccountStatus.ACTIVE, balance=0, available_balance=0,
                frozen_balance=0, market_value=0, total_assets=0,
                profit_loss=0, profit_loss_ratio=0,
                create_time=datetime.now(), update_time=datetime.now(),
                user_id='u1', risk_level='normal', ctp_password='secretpw',
                binance_api_key='key123', ctp_use_simulation=True)
    d = a.to_dict()
    assert d['ctp_password'] == '' and d['binance_api_key'] == ''
    assert a.to_storage_dict()['ctp_password'] == 'secretpw'
    b = Account.from_dict(a.to_storage_dict())
    assert b.ctp_use_simulation is True

def test_circuit_breaker_base_exception_releases_reservation():
    from core.risk.enhanced_circuit_breaker import EnhancedCircuitBreaker, CircuitState
    cb = EnhancedCircuitBreaker('t145')
    cb.state = CircuitState.HALF_OPEN
    def boom():
        raise KeyboardInterrupt()
    try:
        cb.call(boom)
    except KeyboardInterrupt:
        pass
    assert cb._half_open_reserved == 0

def test_data_quality_nan_threshold_no_timeliness_full_marks():
    import pandas as pd
    from datetime import datetime, timedelta
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor()
    m.thresholds.timeliness_critical = float('nan')
    df = pd.DataFrame({'datetime': [datetime.now() - timedelta(days=365)], 'close': [1.0]})
    assert m._assess_timeliness(df, {}) == 0.0

def test_enhanced_risk_empty_positions_stale_other_account_rejected():
    from datetime import datetime, timedelta
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor()
    m.update_portfolio_positions([], total_assets=1000000, cash=1000000,
                                 pending_orders=[{'stock_code': '600000', 'value': 900000}],
                                 account_id='other')
    m._positions_synced_at = datetime.now() - timedelta(days=30)
    r = m.check_order_risk({'stock_code': '600000', 'price': 10, 'quantity': 100,
                            'side': 'buy', 'account_id': 'mine'})
    assert r['passed'] is False

def test_unified_engine_string_false_not_enabled():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    e = UnifiedBacktestEngine(use_vectorized_engine='false', auto_select_engine='false')
    assert e.use_vectorized_engine is False and e.auto_select_engine is False

def test_slippage_dict_carries_assessed():
    from core.trading.order_analyzer import SlippageAnalysis
    d = SlippageAnalysis('p', 0, 0, 0, 0, 0, 0, 0, 0).to_dict()
    assert d['assessed'] is False and d['sample_count'] == 0

def test_parameter_categorical_random_not_always_first():
    from core.strategy.parameter_manager import ParameterRange
    pr = ParameterRange(0, 1, values=['a', 'b', 'c', 'd', 'e'])
    vals = {pr.generate_values(1)[0] for _ in range(60)}
    assert len(vals) > 1
    assert pr.generate_values(1, deterministic=True) == ['a']
