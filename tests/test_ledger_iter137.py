"""迭代137 回归测试:覆盖 3d65a917..3db7099d 八个提交核心行为。"""
import sys

import pytest


def test_circuit_reservation_token_ownership():
    # 3d65a917:无预留公开 record 不得推进/回退半开;预留可归还
    from core.risk.enhanced_circuit_breaker import (
        EnhancedCircuitBreaker, CircuitBreakerConfig, CircuitState)
    cb = EnhancedCircuitBreaker('t137a', CircuitBreakerConfig(
        success_threshold=1, minimum_calls=999))
    cb.state = CircuitState.HALF_OPEN
    cb.record_success(0.01)
    assert cb.state == CircuitState.HALF_OPEN  # 无预留成功不关断
    cb.record_failure(RuntimeError('x'))
    assert cb.state == CircuitState.HALF_OPEN  # 无预留失败不重熔断
    assert cb.can_execute() is True
    assert cb._half_open_reserved == 1
    cb.release_reservation()  # 限流拒绝等未执行路径归还名额
    assert cb._half_open_reserved == 0 and cb.half_open_calls == 0
    assert cb.can_execute() is True
    cb.record_success(float('nan'))  # NaN 响应时间消毒,不毒化指标
    assert cb.state == CircuitState.CLOSED
    assert cb._half_open_reserved == 0


def test_iter_orders_contract_rejects_silent_reorder():
    # f17f9199:iter_orders 仅 create_time 升序无 offset,max_total 有界
    from core.trading.order_repository import OrderRepository, OrderQuery
    repo = OrderRepository.__new__(OrderRepository)
    for query, kw in [
        (OrderQuery(sort_order='asc'), dict(max_total=0)),
        (OrderQuery(sort_order='asc'), dict(max_total=True)),
        (OrderQuery(sort_order='asc'), dict(max_total=200001)),
        (OrderQuery(sort_order='desc'), {}),
        (OrderQuery(sort_order='asc', offset=5), {}),
    ]:
        with pytest.raises(ValueError):
            repo.iter_orders(query, **kw)


def test_tdx_discovery_rejects_non_public_servers():
    # 3477266f:在线源服务器须公网 IPv4,私网/回环/域名/bool 端口拒绝
    from core.services.tdx_server_discovery import TdxServerDiscoveryService as T
    assert T._valid_public_server('8.8.8.8', 7709) == ('8.8.8.8', 7709)
    assert T._valid_public_server('127.0.0.1', 7709) is None
    assert T._valid_public_server('192.168.1.1', 7709) is None
    assert T._valid_public_server('10.0.0.1', 7709) is None
    assert T._valid_public_server('evil.example.com', 7709) is None
    assert T._valid_public_server('8.8.8.8', True) is None
    assert T._valid_public_server('8.8.8.8', 70000) is None


def test_label_poisoning_and_preprocess_guards():
    # 5e256789:Inf/非正 close 不生成标签;非法参数拒绝;空序列卡尔曼
    import numpy as np
    import pandas as pd
    from data.data_preprocessing import (
        prepare_features_and_labels, detect_and_handle_outliers,
        simple_kalman_filter)
    df = pd.DataFrame({'close': [10., float('inf'), 12, 13, 14, 15, 16, 17]})
    out, _cols = prepare_features_and_labels(df, future_period=1)
    assert np.isnan(out['close'].iloc[1])  # Inf close 消毒为 NaN
    assert np.isnan(out['target'].iloc[0])  # 未来价 Inf 不造买入标签
    assert np.isnan(out['target'].iloc[1])  # 当期价 Inf 不造标签
    with pytest.raises(ValueError):
        detect_and_handle_outliers(pd.Series([1., 2, 3]), n_sigmas=float('nan'))
    with pytest.raises(ValueError):
        simple_kalman_filter(pd.Series([1., 2]), q=float('inf'))
    assert len(simple_kalman_filter(pd.Series([], dtype=float))) == 0


def test_cache_ttl_never_forever():
    # f20f09a0:CacheableService 默认 TTL 1 天,非法/超大钳制,不永不过期
    from datetime import timedelta
    from core.services.base_service import CacheableService
    svc = CacheableService.__new__(CacheableService)
    captured = {}

    class _FakeCache:
        def set(self, key, value, ttl=None, namespace=None):
            captured[key] = ttl
    svc._unified_cache = _FakeCache()
    svc._namespace = 't137'
    svc.put_to_cache('a', 1)
    assert captured['a'] == timedelta(days=1)
    svc.put_to_cache('b', 1, ttl=float('inf'))
    assert captured['b'] == timedelta(days=1)
    svc.put_to_cache('c', 1, ttl=10 ** 9)
    assert captured['c'] == timedelta(days=30)
    svc.put_to_cache('d', 1, ttl=-5)
    assert captured['d'] == timedelta(days=1)


def test_strategy_import_and_cleanup_guards():
    # c5ae4276:同名重复导入拒绝;cleanup days=0 拒绝清全部
    from core.services.database_service import DatabaseService
    from core.strategy.strategy_database import StrategyDatabaseManager
    svc = DatabaseService.__new__(DatabaseService)
    assert svc.import_strategies([{'name': 'a'}, {'name': 'a'}]) == -1
    assert svc.last_import_strategies_error
    assert svc.import_strategies('not-a-list') == -1
    mgr = StrategyDatabaseManager.__new__(StrategyDatabaseManager)
    with pytest.raises(ValueError):
        mgr.cleanup_old_data(days=0)
    with pytest.raises(ValueError):
        mgr.cleanup_old_data(days=True)


def test_hot_reload_dependency_topology_guards(tmp_path, monkeypatch):
    # c724b4a6:依赖校验(自依赖/重复/字符串拒绝);依赖图 required/conflict
    from core.plugin_hot_reloader import PluginHotReloader
    mod = tmp_path / 'plug137.py'
    mod.write_text('class P:\n    V=1\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop('plug137', None)
    r = PluginHotReloader(backup_dir=str(tmp_path / 'bk'))
    with pytest.raises(ValueError):
        r.register_plugin('self_dep', 'plug137', 'P', dependencies=['self_dep'])
    with pytest.raises(ValueError):
        r.register_plugin('dup_dep', 'plug137', 'P', dependencies=['x', 'x'])
    with pytest.raises(ValueError):
        r.register_plugin('str_dep', 'plug137', 'P', dependencies='x')
    # get_plugin_info 副本不暴露活 instance(防活引用毒化)
    r.register_plugin('p137', 'plug137', 'P')
    from core.plugin_hot_reloader import ReloadStatus
    assert r.reload_plugin('p137', force=True).status == ReloadStatus.SUCCESS
    info = r.get_plugin_info('p137')
    assert info.is_active is True and info.instance is None
    sys.modules.pop('plug137', None)

    from core.strategy.strategy_dependency_manager import (
        StrategyDependencyGraph, StrategyDependency, DependencyType)
    g = StrategyDependencyGraph()
    g.add_dependency(StrategyDependency(
        strategy_name='a', dependency_name='b',
        dependency_type=DependencyType.REQUIRED))
    ok, _order = g.get_execution_order(['a'])  # 缺 required 依赖
    assert ok is False
    ok, order = g.get_execution_order(['a', 'b'])
    assert ok is True and order.index('b') < order.index('a')
    with pytest.raises(ValueError):
        g.add_dependency(StrategyDependency(
            strategy_name='a', dependency_name='c',
            dependency_type='bogus_type'))


def test_gui_metrics_unknown_not_fake_zero():
    # 3db7099d:指标未评估显 --;字符串 'false' 不判健康;NaN 响应时间显 --
    import os
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from gui.dialogs.data_source_plugin_config_dialog import (
        DataSourcePluginConfigDialog)
    dlg = DataSourcePluginConfigDialog('t137_source')
    try:
        assert dlg.total_requests_label.text() == '--'
        assert dlg.success_rate_label.text() == '--'
        assert dlg.health_score_label.text() == '--'
        dlg.on_health_result('false', float('nan'), 'x')
        assert '失败' in dlg.status_label.text()
        assert dlg.response_time_label.text() == '--'
    finally:
        dlg.close()
        dlg.deleteLater()
        app.processEvents()
