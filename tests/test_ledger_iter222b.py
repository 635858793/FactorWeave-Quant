"""iter222B 回归:B路 P1x6+P2+Yahoo安全默认,复现转预期+合法不误杀。"""
import json
import os
from datetime import datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('TZ', 'Asia/Shanghai')

import pandas as pd
import pytest
from fastapi import HTTPException


def _past_dates(n=5):
    _end = pd.Timestamp.now().normalize() - pd.Timedelta(days=1)
    return [str(d.date()) for d in pd.date_range(end=_end, periods=n)]


def _rows(code='600000.SH', signal=1, **extra):
    _out = []
    for _i, _d in enumerate(_past_dates()):
        _r = {'date': _d, 'close': 10.0 + _i, 'signal': signal,
              'code': code}
        _r.update(extra)
        _out.append(_r)
    return _out


# ---- P1-1 单股回测 ----
def _fake_single_engine(monkeypatch, result):
    import api_server as api

    class _Engine:
        def __init__(self, **kw):
            pass

        def run_backtest(self, **kw):
            return dict(result)

    monkeypatch.setattr(api, 'UnifiedBacktestEngine', _Engine)
    monkeypatch.setattr(api, '_mark_compute_started', lambda req: None)
    return api


def test_p1_1_single_identity_all_columns(monkeypatch):
    api = _fake_single_engine(monkeypatch, {'final_equity': 110000.0})
    # ts_code 与 code 冲突:此前 break 只核首列放行
    with pytest.raises(HTTPException) as _e:
        api.run_backtest({'data': _rows(ts_code='000001.SZ'),
                          'code': '600000.SH'})
    assert _e.value.status_code == 400
    # 请求别名冲突
    with pytest.raises(HTTPException):
        api.run_backtest({'data': _rows(), 'code': '600000.SH',
                          'ts_code': '000001.SZ'})
    # 空身份行
    _bad = _rows()
    _bad[2]['code'] = ''
    with pytest.raises(HTTPException):
        api.run_backtest({'data': _bad, 'code': '600000.SH'})
    # 合法不误杀
    _ok = api.run_backtest({'data': _rows(ts_code='600000.SH'),
                            'code': '600000'})
    assert _ok['result'] == 'success'


def test_p1_1_single_engine_state_and_empty_signal(monkeypatch):
    api = _fake_single_engine(monkeypatch, {'status': 'failed',
                                           'error': 'boom'})
    with pytest.raises(HTTPException) as _e:
        api.run_backtest({'data': _rows(), 'code': '600000.SH'})
    assert _e.value.status_code == 422

    api = _fake_single_engine(monkeypatch, {'degraded': True,
                                           'final_equity': 1.0})
    _out = api.run_backtest({'data': _rows(), 'code': '600000.SH'})
    assert _out['result'] == 'degraded' and _out['degraded'] is True

    api = _fake_single_engine(monkeypatch, {'final_equity': 100000.0})
    _out = api.run_backtest({'data': _rows(signal=0), 'code': '600000.SH'})
    assert _out['result'] == 'degraded'
    assert 'empty_signal_no_coverage' in _out['degraded_reasons']


# ---- P1-2 组合回测 ----
def _fake_portfolio(monkeypatch, final=1100000.0, degraded=False):
    import api_server as api
    import backtest.unified_backtest_engine as ube

    class _Engine:
        def run_portfolio_backtest(self, **kw):
            _idx = pd.DatetimeIndex(_past_dates())
            return {
                'portfolio_result': pd.DataFrame({
                    'portfolio_value': [1000000.0] * 4 + [final],
                    'portfolio_returns': [0.0, 0.01, 0.01, 0.01, 0.01],
                }, index=_idx),
                'portfolio_metrics': {}, 'weights': kw['weights'],
                'warnings': [], 'degraded': degraded,
                'dropped_symbols': [], 'stale_bars': {},
                'unfilled_trades': 0, 'total_costs': 0.0,
            }

    monkeypatch.setattr(ube, 'create_portfolio_backtest_engine',
                        lambda level=None: _Engine())
    monkeypatch.setattr(api, '_mark_compute_started', lambda req: None)
    return api


def _portfolio_params(weights, data=None):
    return {'portfolio_mode': True,
            'portfolio_data': data or {
                '600000.SH': _rows('600000.SH'),
                '000001.SZ': _rows('000001.SZ')},
            'portfolio_weights': weights}


def test_p1_2_portfolio_weights_identity_time_nan(monkeypatch):
    api = _fake_portfolio(monkeypatch)
    # 缺权重集合
    with pytest.raises(HTTPException):
        api.run_backtest(_portfolio_params({'600000.SH': 0.5}))
    # 总和 >1 杠杆
    with pytest.raises(HTTPException):
        api.run_backtest(_portfolio_params(
            {'600000.SH': 0.8, '000001.SZ': 0.8}))
    # 规范化重复数据键
    with pytest.raises(HTTPException):
        api.run_backtest(_portfolio_params(
            {'600000': 0.5, '600000.SH': 0.5},
            data={'600000': _rows('600000'),
                  '600000.SH': _rows('600000.SH')}))
    # 行内身份与 key 冲突
    with pytest.raises(HTTPException):
        api.run_backtest(_portfolio_params(
            {'600000.SH': 0.5, '000001.SZ': 0.5},
            data={'600000.SH': _rows('000001.SZ'),
                  '000001.SZ': _rows('000001.SZ')}))
    # 未来 bar
    _fut = _rows('600000.SH')
    _fut[-1]['date'] = str((pd.Timestamp.now()
                            + pd.Timedelta(days=30)).date())
    with pytest.raises(HTTPException):
        api.run_backtest(_portfolio_params(
            {'600000.SH': 0.5, '000001.SZ': 0.5},
            data={'600000.SH': _fut, '000001.SZ': _rows('000001.SZ')}))
    # NaN close 部分坏 bar -> degraded 外层披露
    _nan = _rows('600000.SH')
    _nan[1]['close'] = float('nan')
    _out = api.run_backtest(_portfolio_params(
        {'600000': 0.4, '000001.SZ': 0.4},
        data={'600000.SH': _nan, '000001.SZ': _rows('000001.SZ')}))
    assert _out['result'] == 'degraded'
    assert any('bad_close' in r for r in _out['degraded_reasons'])
    # 合法:权重总和 0.8 余现金不误杀
    _ok = api.run_backtest(_portfolio_params(
        {'600000.SH': 0.4, '000001.SZ': 0.4}))
    assert _ok['result'] == 'success'
    assert _ok['metrics']['cash_weight'] == pytest.approx(0.2)


def test_p1_2_portfolio_final_equity_finite_and_degraded(monkeypatch):
    api = _fake_portfolio(monkeypatch, final=float('nan'))
    with pytest.raises(HTTPException) as _e:
        api.run_backtest(_portfolio_params(
            {'600000.SH': 0.5, '000001.SZ': 0.5}))
    assert _e.value.status_code == 422
    api = _fake_portfolio(monkeypatch, degraded=True)
    _out = api.run_backtest(_portfolio_params(
        {'600000.SH': 0.5, '000001.SZ': 0.5}))
    assert _out['result'] == 'degraded'


# ---- P1-3 分析接口 ----
def _fake_analysis(monkeypatch, result):
    import api_server as api
    import core.containers as containers

    class _Svc:
        async def analyze_stock(self, **kw):
            return dict(result)

    class _Container:
        def get_service(self, name):
            return _Svc()

    monkeypatch.setattr(api, 'AnalysisService', object)
    monkeypatch.setattr(api, '_ensure_bootstrapped', lambda: None)
    monkeypatch.setattr(api, '_mark_compute_started', lambda req: None)
    monkeypatch.setattr(containers, 'get_service_container',
                        lambda: _Container())
    return api


def _analysis_ok(**extra):
    _r = {'stock_code': '600000.SH', 'ts_code': '600000.SH',
          'status': 'ok', 'stale': False,
          'as_of': str(pd.Timestamp.now().date()),
          'indicators': {'rsi': 50.0},
          'technical_summary': {'trend': 'up'}}
    _r.update(extra)
    return _r


def test_p1_3_analysis_identity_status_stale_asof(monkeypatch):
    api = _fake_analysis(monkeypatch, _analysis_ok())
    _ok = api.run_analysis({'stock_code': '600000',
                            'analysis_type': 'technical'})
    assert _ok['result'] == 'success'
    for _bad in (_analysis_ok(ts_code='000001.SZ'),
                 _analysis_ok(status='failed'),
                 _analysis_ok(stale=True),
                 _analysis_ok(as_of=str(
                     (pd.Timestamp.now() + pd.Timedelta(days=3)).date())),
                 _analysis_ok(as_of='2020-01-01')):
        api = _fake_analysis(monkeypatch, _bad)
        _out = api.run_analysis({'stock_code': '600000.SH',
                                 'analysis_type': 'technical'})
        assert _out['result'] == 'degraded', _bad


def test_p1_3_analysis_request_kline_gate(monkeypatch):
    api = _fake_analysis(monkeypatch, _analysis_ok())
    _fut = _rows()
    _fut[-1]['date'] = str((pd.Timestamp.now()
                            + pd.Timedelta(days=10)).date())
    with pytest.raises(HTTPException):
        api.run_analysis({'stock_code': '600000.SH',
                          'analysis_type': 'technical',
                          'kline_data': _fut})
    with pytest.raises(HTTPException):
        api.run_analysis({'stock_code': '600000.SH',
                          'analysis_type': 'technical',
                          'kline_data': _rows('000001.SZ')})
    with pytest.raises(HTTPException):
        api.run_analysis({'stock_code': '600000.SH',
                          'ts_code': '000001.SZ',
                          'analysis_type': 'technical'})


# ---- P2 股票列表时间别名 + _json_safe ----
def test_p2_stock_list_time_alias_and_json_safe(monkeypatch):
    import api_server as api
    _df = pd.DataFrame([{'code': '600000.SH', 'name': 'x',
                         'market': 'SH'}])
    _today = str(pd.Timestamp.now().date())
    _df.attrs.update({'as_of': _today, 'fetched_at': '2020-01-01'})
    monkeypatch.setattr(api, 'data_manager',
                        SimpleNamespace(get_stock_list=lambda: _df))
    with pytest.raises(HTTPException) as _e:
        api.get_stock_list()
    assert _e.value.status_code == 503
    _df2 = pd.DataFrame([{'code': '600000.SH', 'name': 'x',
                          'market': 'SH'}])
    _df2.attrs.update({'as_of': _today, 'fetched_at': _today})
    monkeypatch.setattr(api, 'data_manager',
                        SimpleNamespace(get_stock_list=lambda: _df2))
    assert api.get_stock_list()[0]['code'] == '600000.SH'

    _cyc = {'a': 1}
    _cyc['self'] = _cyc
    assert api._json_safe(_cyc) == {'a': 1, 'self': None}
    _deep = _cur = {}
    for _i in range(60):
        _cur['n'] = {}
        _cur = _cur['n']
    assert api._json_safe(_deep) is not None  # 不爆栈
    assert api._json_safe({'x': float('inf')}) == {'x': None}


# ---- P1-4 分布式回测 ----
def _distributed_setup(monkeypatch, kdata, engine_result):
    import core.containers as containers
    import backtest.unified_backtest_engine as ube
    import backtest.strategy.signal_generator as sg
    from core.services.distributed_service import DistributedTaskScheduler

    class _StockSvc:
        _initialized = True

        def get_kdata(self, code, period='D', count=365):
            return kdata.copy()

    class _Container:
        def resolve(self, cls):
            return _StockSvc()

    class _Engine:
        def run_backtest(self, **kw):
            return engine_result

        def get_metrics_summary(self):
            return {'sharpe': 1.0}

    class _SigGen:
        def generate_signals(self, df, strategy, params):
            df = df.copy()
            df['signal'] = 1
            return df

    monkeypatch.setattr(containers, 'get_service_container',
                        lambda: _Container())
    monkeypatch.setattr(ube, 'UnifiedBacktestEngine', _Engine)
    monkeypatch.setattr(sg, 'SignalGenerator', _SigGen)
    _sched = DistributedTaskScheduler.__new__(DistributedTaskScheduler)
    _task = SimpleNamespace(task_data={
        'stock_code': '600000.SH', 'strategy': 'MA', 'period': '1y'})
    _node = SimpleNamespace(node_id='n1')
    return _sched, _task, _node


def _kdata_df(n=10, **extra):
    _end = pd.Timestamp.now().normalize() - pd.Timedelta(days=1)
    _idx = pd.date_range(end=_end, periods=n)
    _df = pd.DataFrame({'close': [10.0 + i * 0.1 for i in range(n)],
                        'code': ['600000.SH'] * n}, index=_idx)
    for _k, _v in extra.items():
        _df[_k] = _v
    return _df


def test_p1_4_distributed_engine_failure_and_gates(monkeypatch):
    _s, _t, _n = _distributed_setup(
        monkeypatch, _kdata_df(), {'status': 'failed', 'error': 'boom'})
    assert _s._execute_backtest_task(_t, _n)['status'] == 'failed'

    _s, _t, _n = _distributed_setup(
        monkeypatch, _kdata_df(), {'degraded': True, 'final_equity': 1})
    _out = _s._execute_backtest_task(_t, _n)
    assert _out['status'] == 'degraded' and _out['degraded'] is True

    _bad_id = _kdata_df(ts_code=['000001.SZ'] * 10)
    _s, _t, _n = _distributed_setup(monkeypatch, _bad_id, {'ok': True})
    assert _s._execute_backtest_task(_t, _n)['status'] == 'invalid_data'

    _fut = _kdata_df()
    _fut.index = pd.date_range(
        start=pd.Timestamp.now().normalize() + pd.Timedelta(days=1),
        periods=10)
    _s, _t, _n = _distributed_setup(monkeypatch, _fut, {'ok': True})
    assert _s._execute_backtest_task(_t, _n)['status'] == 'invalid_data'

    _attrs = _kdata_df()
    _attrs.attrs['degraded'] = True
    _s, _t, _n = _distributed_setup(monkeypatch, _attrs, {'ok': True})
    assert _s._execute_backtest_task(_t, _n)['status'] == 'degraded'

    _s, _t, _n = _distributed_setup(monkeypatch, _kdata_df(), {'ok': True})
    assert _s._execute_backtest_task(_t, _n)['status'] == 'completed'


def test_p1_4_distributed_return_cap(monkeypatch):
    _s, _t, _n = _distributed_setup(
        monkeypatch, _kdata_df(n=6000), {'ok': True})
    _out = _s._execute_backtest_task(_t, _n)
    assert len(_out['result']['backtest_data']) == 5000
    assert _out['truncated']['backtest_data']['total'] == 6000
    assert _out['status'] == 'degraded'


# ---- P1-5 Level2 严格 JSON ----
def test_p1_5_level2_strict_json():
    from plugins.data_sources.stock.level2_realtime_plugin import (
        Level2RealtimePlugin)
    _p = Level2RealtimePlugin.__new__(Level2RealtimePlugin)
    _p._running = True
    _p._connection_status = {'sina': True}
    _p._callbacks = {'600000': [lambda *a: None]}
    _p._subscriptions = {}
    _p._quote_cache = {}
    _p._tick_cache = {}
    _p.config = SimpleNamespace(data_buffer_size=100)
    _now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    for _bad in (
            '{"symbol":"600000","symbol":"000001","price":10}',
            '{"symbol":"600000","price":NaN}',
            '{"symbol":"600000","price":Infinity}',
            '{"symbol":"600000","price":1e999}'):
        _p._handle_websocket_message('sina', _bad)
        assert _p._quote_cache == {}
    _p._handle_websocket_message(
        'sina', {'symbol': '600000', 'price': float('nan')})
    assert _p._quote_cache == {}
    _p._handle_websocket_message('sina', json.dumps(
        {'symbol': '600000', 'price': 10.5, 'time': _now}))
    assert _p._quote_cache['600000']['last_price'] == 10.5


# ---- P1-6 插件配置导入 ----
def test_p1_6_plugin_config_import(tmp_path):
    # conftest 将该模块 mock 掉,按文件真加载验证导入逻辑
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location(
        'gui.dialogs.plugin_manager_dialog_unified_real222',
        'gui/dialogs/plugin_manager_dialog_unified.py')
    _mod = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    Dlg = _mod.PluginManagerDialogUnified

    def _write(name, text):
        _f = tmp_path / name
        _f.write_text(text, encoding='utf-8')
        return str(_f)

    with pytest.raises(ValueError):
        Dlg._load_config_file(_write(
            'dup.json', '{"a":{"enabled":true},"a":{"enabled":false}}'))
    with pytest.raises(ValueError):
        Dlg._load_config_file(_write('nan.json', '{"a":{"x":NaN}}'))
    with pytest.raises(ValueError):
        Dlg._load_config_file(_write(
            'big.json', '{"a":{"x":"' + 'y' * (1024 * 1024) + '"}}'))
    with pytest.raises(ValueError):
        Dlg._load_config_file(_write(
            'bool.json', '{"a":{"enabled":"yes"}}'))
    _cfg = Dlg._load_config_file(_write(
        'ok.json', '{"a":{"enabled":"false","nested":{"is_active":"1"}}}'))
    assert _cfg['a']['enabled'] is False
    assert _cfg['a']['nested']['is_active'] is True


# ---- P2 行业截断/深拷贝 ----
class _FakeCache:
    def __init__(self):
        self.store = {}

    def get(self, key, default=None, namespace=None):
        return self.store.get((namespace, key), default)

    def set(self, key, value, ttl=None, namespace=None):
        self.store[(namespace, key)] = value
        return True


def _industry_service(manager):
    from core.services.industry_service import IndustryService
    _svc = IndustryService.__new__(IndustryService)
    _svc._industry_manager = manager
    _svc._manager_error = None
    _svc._industries_cache = {}
    _svc.last_query_error = None
    _svc.last_partial = False
    _svc.last_truncated_count = 0
    _svc._unified_cache = _FakeCache()
    _svc._namespace = 'industry_service'
    _svc._cache_hits = _svc._cache_misses = 0
    _svc._cache_write_failures = 0
    _svc.last_cache_error = None
    _svc._disposed = False
    _svc._ensure_initialized = lambda: None
    _svc._event_bus = SimpleNamespace(publish=lambda e: None)
    return _svc


def test_p2_industry_truncation_partial_deepcopy():
    _src = [{'code': 'BK1', 'name': '银行'}]

    class _Mgr:
        last_fetch_error = None

        def get_industry_list(self, source):
            return _src

        def get_industry_stocks_batch(self, codes, source):
            return {c: [{'code': '600000'}] for c in codes}

    _svc = _industry_service(_Mgr())
    _out = _svc.get_industry_list()
    _out[0]['name'] = '毒化'
    _src[0]['name'] = '源头改动'
    assert _svc.get_industry_list()[0]['name'] == '银行'

    _codes = [f'BK{i}' for i in range(513)]
    _res = _svc.get_industry_stocks_batch(_codes)
    assert len(_res) == 512
    assert _svc.last_partial is True
    assert _svc.last_truncated_count == 1
    assert 'partial_truncated' in _svc.last_query_error


# ---- P2 base 缓存 ----
def test_p2_base_cache_write_receipt_empty_hit():
    from core.services.base_service import CacheableService
    _svc = CacheableService.__new__(CacheableService)
    _svc._disposed = False
    _svc._namespace = 'test'
    _svc._cache_hits = _svc._cache_misses = 0
    _svc._cache_write_failures = 0
    _svc.last_cache_error = None
    _svc._unified_cache = None
    assert _svc.put_to_cache('k', []) is False
    assert _svc.get_cache_stats()['cache_write_failures'] == 1
    assert _svc.get_cache_stats()['hit_rate'] is None

    _cache = _FakeCache()
    _svc._unified_cache = _cache
    assert _svc.put_to_cache('empty', []) is True
    assert _svc.get_from_cache('empty') == []
    assert _svc._cache_hits == 1  # 空结果命中不计 miss
    assert _svc.put_to_cache('none', None) is True
    assert _svc.get_from_cache('none') is None
    assert _svc._cache_hits == 2  # 缓存 None 与 miss 区分
    assert _svc.get_from_cache('missing') is None
    assert _svc._cache_misses == 1

    class _RejectCache(_FakeCache):
        def set(self, *a, **kw):
            return False

    _svc._unified_cache = _RejectCache()
    assert _svc.put_to_cache('x', 1) is False


# ---- P2 GUI 监控 / AI 置信度 / 数据源健康 ----
def _qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_p2_gui_monitor_nan_inf():
    _qapp()
    from gui.widgets.enhanced_trading_monitor_widget import (
        PositionMonitorWidget, RiskMonitorWidget)
    _pos = SimpleNamespace(
        symbol='600000', quantity=float('nan'), avg_price=float('inf'),
        current_price=float('nan'), market_value=float('inf'),
        unrealized_pnl=float('nan'), timestamp=None)
    _pf = SimpleNamespace(
        positions=[_pos], market_value=float('nan'),
        total_profit_loss=float('inf'), total_profit_loss_pct=float('nan'),
        total_assets=float('nan'), available_cash=float('nan'))
    _w = PositionMonitorWidget()
    _w.update_positions(_pf)
    assert _w.total_market_value_label.text() == '--'
    assert _w.position_table.item(0, 5).text() == '--'
    _r = RiskMonitorWidget()
    _r._check_risk_warnings(_pf, {})
    _texts = [_r.warning_list.item(i).text()
              for i in range(_r.warning_list.count())]
    assert any('未评估' in t for t in _texts)
    assert not any('无风险警告' in t for t in _texts)


def test_p2_ai_confidence_range():
    from gui.widgets.ai_features_control_panel import (
        PredictionResult, _resolve_confidence, _valid_confidence)
    assert _valid_confidence(1.5) is None
    assert _valid_confidence(-0.1) is None
    assert _valid_confidence(0.8) == 0.8
    assert _resolve_confidence({'score': 0.9, 'confidence': 0.1}) is None
    assert _resolve_confidence({'score': 0.9, 'confidence': 0.9}) == 0.9
    _p = PredictionResult(model_name='m', prediction_type='t',
                          result='x', confidence=2.0)
    assert _p.confidence is None


def test_p2_data_source_health_binary_time():
    from gui.widgets.data_source_status_widget import (
        _health_score_of, _health_status_of, _health_time_of)
    _healthy = SimpleNamespace(is_healthy=True)
    assert _health_score_of(_healthy) is None  # 二值不冒充 1.0 分
    assert _health_status_of(_healthy) == 'healthy'
    assert _health_time_of(_healthy) is None  # 不冒充 now
    assert _health_score_of({'health_score': 0.5}) == 0.5
    assert _health_score_of({'health_score': 1.5}) is None
    assert _health_status_of({}) == 'unknown'
    assert _health_status_of({'health_status': 'false'}) == 'error'


# ---- P2 repository 别名 ----
def test_p2_repository_alias():
    from core.data.repository import (
        _alias_identity_value, _convert_stock_items)
    assert _alias_identity_value(
        {'code': '600000.SH', 'ts_code': ''},
        ('code', 'ts_code')) == (None, True)
    assert _alias_identity_value(
        {'symbol': '600000'}, ('code', 'symbol'))[0] == '600000'
    _out, _dropped = _convert_stock_items([
        {'code': '600000.SH', 'ts_code': '', 'name': 'x', 'market': 'SH'},
        {'code': '600001.SH', 'name': 'a', 'stock_name': 'b',
         'market': 'SH'},
        {'symbol': '600002.SH', 'name': 'c', 'exchange': 'SH'},
    ])
    assert [s.code for s in _out] == ['600002.SH']
    assert len(_dropped) == 2


def test_p2_repository_batch_alias_only_and_indices():
    from core.data.repository import MarketRepository, StockRepository
    _calls = []

    class _DM:
        def update_stock(self, code, data):
            _calls.append((code, data))
            return True

        def get_market_indices(self):
            return [{'code': '000001.SH', 'symbol': '399001.SZ'}]

    _repo = StockRepository.__new__(StockRepository)
    _repo.data_manager = _DM()
    _repo._stock_cache = {}
    from loguru import logger
    _repo.logger = logger
    _ok, _fail = _repo.batch_update_stocks(
        [{'symbol': '600000.SH', 'name': '浦发'}])
    assert (_ok, _fail) == (1, 0)
    assert _calls[0][0] == '600000.SH'

    _mrepo = MarketRepository.__new__(MarketRepository)
    _mrepo.data_manager = _DM()
    _mrepo.logger = logger
    _mrepo._explicitly_disconnected = False
    _mrepo.is_connected = lambda: True
    assert _mrepo.get_market_indices() == []
    assert _mrepo.last_market_indices_error


# ---- P2 model_training 时间别名 ----
def test_p2_model_training_time_alias():
    from core.services.model_training_service import (
        ModelTrainingService, _validate_time_aliases)
    _dates = _past_dates(3)
    _ok = pd.DataFrame({'date': _dates,
                        'trade_date': _dates,
                        'close': [1.0, 2.0, 3.0]})
    assert _validate_time_aliases(_ok) is not None
    _conflict = pd.DataFrame({'date': _dates,
                              'trade_date': [_dates[0], _dates[1],
                                             '2020-01-01']})
    with pytest.raises(ValueError):
        _validate_time_aliases(_conflict)
    _future = pd.DataFrame({'date': [_dates[0], str(
        (pd.Timestamp.now() + pd.Timedelta(days=5)).date())]})
    with pytest.raises(ValueError):
        _validate_time_aliases(_future)
    _dup = pd.DataFrame({'date': [_dates[0], _dates[0]]})
    with pytest.raises(ValueError):
        _validate_time_aliases(_dup)

    _svc = ModelTrainingService.__new__(ModelTrainingService)
    _bad = pd.DataFrame({
        'date': _dates, 'trade_date': ['2020-01-01'] * 3,
        'open': [1.0] * 3, 'high': [1.0] * 3, 'low': [1.0] * 3,
        'close': [1.0] * 3})
    assert _svc._convert_to_dataframe(_bad) is None
    _good = _bad.copy()
    _good['trade_date'] = _dates
    assert _svc._convert_to_dataframe(_good) is not None


# ---- Yahoo 安全默认(口径待确认) ----
def test_yahoo_cleanup_terminal_and_empty_contract():
    _qapp()
    from plugins.data_sources.stock_international.yahoo_finance_plugin import (
        YahooFinanceDataSourcePlugin)
    _p = YahooFinanceDataSourcePlugin()
    assert _p.initialize() is True
    _p.cleanup()
    assert _p.initialize() is False  # 无参不复活
    assert _p.initialize({'enabled': True}) is True
    # 空结果契约
    _p._fetch_daily_data = lambda symbol, **kw: pd.DataFrame()
    _p.last_error = None
    _df = _p.fetch_data('AAPL', 'stock_daily')
    assert _df.empty and _df.attrs['status'] == 'empty'
    assert _df.attrs['degraded'] is True
    # degraded 数据不清 last_error
    _deg = pd.DataFrame({'close': [1.0]})
    _deg.attrs['degraded'] = True
    _p._fetch_daily_data = lambda symbol, **kw: _deg
    _p.last_error = None
    _out = _p.fetch_data('MSFT', 'stock_daily')
    assert _out.attrs['degraded'] is True
    assert _p.last_error
    # 未初始化实时数据逐标的披露不返 {}
    _p.cleanup()
    _res = _p.get_real_time_data(['AAPL'])
    assert _res['AAPL']['error'] and _res['AAPL']['price'] is None
