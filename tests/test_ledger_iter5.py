"""迭代5回归: L11冻结结算/持仓同步形态, S7弱密钥, B6旧核心删除, G9假成功。"""
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _account_mgr():
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    mgr._accounts = {}
    mgr._positions = {}
    mgr._account_lock = __import__('threading').RLock()
    mgr._position_lock = __import__('threading').RLock()
    mgr.repository = MagicMock()
    mgr.event_bus = MagicMock()
    mgr.service_container = MagicMock()
    acct = SimpleNamespace(account_id='a1', balance=100000.0,
                           available_balance=90000.0, frozen_balance=10000.0,
                           update_time=None, trading_interface='iface')
    mgr._accounts['a1'] = acct
    return mgr, acct


def test_settle_frozen_cash_refunds_difference():
    mgr, acct = _account_mgr()
    assert mgr.settle_frozen_cash('a1', 10000.0, 9500.0)
    assert acct.frozen_balance == 0.0
    assert acct.available_balance == 90500.0
    assert acct.balance == 90500.0


def test_position_sync_dict_shape_and_clear():
    mgr, acct = _account_mgr()
    mgr.get_account = lambda aid: acct
    iface = MagicMock()
    iface._logged_in = True
    iface.query_positions.return_value = [
        {'symbol': '600519', 'quantity': 100, 'available_quantity': 100,
         'avg_price': 1500.0, 'current_price': 1510.0}]
    mgr._get_trading_interface_for_account = lambda acct: iface
    created = []
    mgr.get_position = lambda pid: mgr._positions.get(pid)
    mgr.create_position = lambda p: created.append(p) or mgr._positions.__setitem__(p.position_id, p) or True
    mgr.update_position = lambda p: mgr._positions.__setitem__(p.position_id, p) or True
    mgr.delete_position = lambda pid: mgr._positions.pop(pid, None) is not None
    assert mgr._sync_positions_internal('a1')
    assert created and created[0].stock_code == '600519'
    assert created[0].quantity == 100
    # 真空仓: 本地持仓清掉, 不报失败
    iface.query_positions.return_value = []
    assert mgr._sync_positions_internal('a1')
    assert mgr._positions == {}
    # 查询失败 None: 不清仓, 报失败
    mgr._positions['a1:600519'] = created[0]
    iface.query_positions.return_value = None
    assert not mgr._sync_positions_internal('a1')
    assert 'a1:600519' in mgr._positions


def test_jwt_weak_env_secret_rejected(monkeypatch, tmp_path):
    monkeypatch.setenv('HIKYUU_JWT_SECRET', 'short')
    from core.services.security_service import SecurityService
    svc = SecurityService.__new__(SecurityService)
    secret = svc._load_or_create_jwt_secret()
    assert secret != 'short' and len(secret) >= 32


def test_legacy_ungated_core_removed():
    src = open('backtest/backtest_optimizer.py', encoding='utf-8').read()
    assert '_vectorized_backtest_core' not in src
    assert '_core_state' in src


def test_gui_no_fake_completion():
    for path, bad in [
        ('gui/widgets/universal_network_config_widget.py', 'QTimer.singleShot(2000, self._test_endpoints_finished)'),
        ('gui/widgets/smart_data_missing_widget.py', 'QTimer.singleShot(2000, self.download_completed)'),
        ('gui/widgets/data_management_widget.py', "task['progress'] + 0.5"),
    ]:
        assert bad not in open(path, encoding='utf-8').read(), path


def test_fund_sync_dict_normalize_and_error_not_fake_success():
    mgr, acct = _account_mgr()
    mgr._fund_infos = {}
    mgr._fund_info_lock = __import__('threading').RLock()
    mgr.get_account = lambda aid: acct
    iface = MagicMock()
    iface.query_fund_info.return_value = {
        'total_asset': 120000.0, 'available_cash': 80000.0,
        'frozen_cash': 10000.0, 'market_value': 30000.0}
    mgr._get_trading_interface_for_account = lambda a: iface
    assert mgr._sync_fund_internal('a1')
    assert mgr._fund_infos['a1'].available_balance == 80000.0
    assert acct.available_balance == 80000.0 and acct.frozen_balance == 10000.0
    iface.query_fund_info.return_value = {'error': '未登录'}
    assert not mgr._sync_fund_internal('a1')
