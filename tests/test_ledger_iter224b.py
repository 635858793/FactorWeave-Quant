"""iter224B 回归:B路12项,复现转预期+合法输入不误杀。"""
import asyncio
import copy
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('TZ', 'Asia/Shanghai')

import pandas as pd
import pytest


@pytest.fixture(scope='module')
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# 1 进度持久化
def test_progress_fake_completed_and_from_dict(tmp_path):
    from core.services.progress_persistence_manager import (
        ProgressDatabase, ProgressStatus, TaskProgress)
    db = ProgressDatabase(str(tmp_path / 'p.db'))
    now = datetime.now().isoformat()
    kw = dict(task_name='x', task_type='y', created_at=now, updated_at=now,
              current_phase='', current_item='')
    bad = TaskProgress(task_id='bad', status=ProgressStatus.COMPLETED,
                       total_items=10, processed_items=999, failed_items=-5,
                       skipped_items=0, progress_percentage=9999, **kw)
    assert db.save_progress(bad) is False
    assert db.load_progress('bad') is None
    future = TaskProgress(
        task_id='fut', status=ProgressStatus.RUNNING, total_items=1,
        processed_items=0, failed_items=0, skipped_items=0,
        progress_percentage=0,
        **{**kw, 'updated_at': (datetime.now() + timedelta(days=1)).isoformat()})
    assert db.save_progress(future) is False
    ok = TaskProgress(task_id='ok', status=ProgressStatus.COMPLETED,
                      total_items=2, processed_items=1, failed_items=0,
                      skipped_items=1, progress_percentage=100.0, **kw)
    assert db.save_progress(ok) is True
    assert db.load_progress('ok').processed_items == 1
    data = ok.to_dict()
    orig = copy.deepcopy(data)
    assert TaskProgress.from_dict(data).task_id == 'ok'
    assert data == orig  # from_dict 不篡改入参
    data['checkpoints'] = [{
        'checkpoint_id': 'c1', 'task_id': 'OTHER', 'timestamp': now,
        'progress_percentage': 0, 'current_item': '', 'processed_count': 0,
        'total_count': 2, 'data_snapshot': {}, 'status': 'running'}]
    with pytest.raises(ValueError):
        TaskProgress.from_dict(data)


# 2 训练数据加载
def _collector(tmp_path):
    from core.services.training_data_collector import TrainingDataCollector
    c = object.__new__(TrainingDataCollector)
    c._dataset_cache = {}
    c._cache_ttl = timedelta(hours=1)
    c._data_storage_path = Path(tmp_path)
    return c


def test_training_load_identity_and_bad_rows(tmp_path):
    meta = {'dataset_id': 'OTHER', 'name': 'x',
            'created_at': '2026-01-01T00:00:00',
            'updated_at': '2026-01-01T00:00:00',
            'feature_columns': ['f', 'f'], 'label_column': 'label',
            'metadata': {}}
    (tmp_path / 'ds1_metadata.json').write_text(json.dumps(meta))
    fut = (datetime.now() + timedelta(days=365)).isoformat()
    (tmp_path / 'ds1.csv').write_text(
        'stock_code,stock_name,label,timestamp,label_end_timestamp,'
        'return_5d,return_20d,market_cap,pe_ratio,pb_ratio,roe,f\n'
        f'600000,x,7,{fut},{fut},inf,0,1,1,1,1,NaN\n')
    assert asyncio.run(_collector(tmp_path).load_dataset('ds1')) is None
    # 合法行 + 未来坏行:好行保留,坏行 degraded 且不标 persisted
    meta.update(dataset_id='ds1', feature_columns=['f'], num_samples=2)
    (tmp_path / 'ds1_metadata.json').write_text(json.dumps(meta))
    (tmp_path / 'ds1.csv').write_text(
        'stock_code,stock_name,label,timestamp,label_end_timestamp,'
        'return_5d,return_20d,market_cap,pe_ratio,pb_ratio,roe,f\n'
        '600000,x,1,2026-01-01T00:00:00,2026-01-20T00:00:00,'
        '0.01,0.1,NaN,10,1,0.1,0.5\n'
        f'600000,x,1,{fut},{fut},0.01,0.1,1,10,1,0.1,0.5\n')
    ds = asyncio.run(_collector(tmp_path).load_dataset('ds1'))
    assert len(ds.samples) == 1 and ds.persisted is False
    assert ds.metadata['_load_degraded'] is True
    assert ds.metadata['_bad_rows'] == 1


# 3 数据脱敏别名
def test_masking_pii_aliases():
    from core.services.data_masking_service import DataMaskingService
    s = DataMaskingService()
    s.initialize()
    out = s.mask_data(
        {'user_phone': '13812345678', 'mobile': '13912345678',
         'user_email': 'a@b.com', 'id_card_number': '110101199001011234',
         'bank_card_no': '6222021234567890', 'phone_count': 3,
         'name': '张三'},
        ['phone', 'email', 'id_card', 'bank_account'])
    assert out['user_phone'] == '138****5678'
    assert out['mobile'] == '139****5678'
    assert out['user_email'] == 'a***@b.com'
    assert out['id_card_number'] == '110101********1234'
    assert out['bank_card_no'] == '6222****7890'
    assert out['phone_count'] == 3 and out['name'] == '张三'
    assert s.mask_value('13812345678', 'mobile') == '138****5678'


# 4 分红
def test_dividend_alias_unsorted_empty_copy():
    from core.services.dividend_data_service import (
        DividendDataService, DividendEvent)
    svc = object.__new__(DividendDataService)
    svc._memory_cache = {}; svc._memory_cache_time = {}
    svc._errors = {}; svc._incomplete = {}
    with pytest.raises(ValueError):
        svc.get_adjustment_factor('', '2026-01-01', '2026-01-03')
    with pytest.raises(ValueError):
        svc.get_dividend_data('000001.SH')  # 身份冲突
    ev = DividendEvent(symbol='600000', announcement_date='2026-01-01',
                       dividend_date='2026-01-10', cash_dividend=1.0,
                       stock_dividend=0.5, stock_split=0.5, split_ratio=0,
                       bonus_shares=0.1, rights_issue_price=None)
    with pytest.raises(ValueError):
        svc._corp_actions([ev])  # 别名冲突
    ev.bonus_shares = 1.0
    prices = pd.Series([20.0, 10.0, 30.0],
                       index=pd.to_datetime(
                           ['2026-01-09', '2026-01-02', '2026-01-05']))
    assert svc._corp_actions([ev], prices)[0].ref_close == 20.0
    svc._akshare = SimpleNamespace(stock_dividend_cnftp=lambda symbol: pd.DataFrame(
        columns=['公告日期', '分红送转日期', '每股现金分红', '每股送股比例',
                 '每股转增比例', '拆股比例', '送转股比例']))
    out = svc._adjust(prices, '600000', 'qfq')
    assert out is not prices and out.tolist() == prices.tolist()


# 5 公告解析
def test_announcement_negative_pct_and_future_date():
    from core.services.announcement_parser import AnnouncementParser
    ap = AnnouncementParser()
    r = ap.parse_announcement(
        '业绩预告', '净利润同比下降 -12.5%，增长 150%，日期 2099年1月1日')
    assert -12.5 in r.key_percentages and 150.0 in r.key_percentages
    assert r.key_metrics['同比增长率'] == -12.5
    assert r.key_dates == [] and r.degraded is True
    r2 = ap.parse_announcement('公告', '毛利率下降至12.5%，日期 2027年6月1日')
    assert r2.key_percentages == [12.5]
    assert len(r2.key_dates) == 1 and r2.degraded is False


# 6 策略模板
def test_strategy_template_validation(tmp_path):
    from core.services.strategy_service import StrategyService, StrategyTemplate
    svc = object.__new__(StrategyService)
    svc._strategy_templates = {}; svc._strategy_groups = {}
    svc._plugin_factories = {'factorweave': object}
    svc._template_store_path = tmp_path / 't.json'
    svc._template_lock = threading.RLock()
    bad = StrategyTemplate(
        template_id='bad', name='', description='d', plugin_type='nope',
        default_parameters={'x': float('nan')},
        parameter_descriptions='notdict',
        created_at=datetime.now() + timedelta(days=365))
    assert svc.create_template(bad) is False
    assert not (tmp_path / 't.json').exists()
    good = StrategyTemplate(template_id='good', name='好模板', description='d',
                            plugin_type='factorweave',
                            default_parameters={'fast': 10},
                            parameter_descriptions={'fast': '快线'})
    assert svc.create_template(good) is True
    text = (tmp_path / 't.json').read_text()
    assert 'NaN' not in text and json.loads(text)['templates'][0]['name'] == '好模板'
    bad_upd = StrategyTemplate(template_id='good', name='x', description='d',
                               plugin_type='factorweave',
                               default_parameters={'x': float('inf')})
    assert svc.update_template('good', bad_upd) is False
    assert svc.get_template('good').name == '好模板'


# 7 热加载
def test_hot_loader_copy_and_callback():
    from core.services.alert_rule_hot_loader import AlertRuleHotLoader
    h = object.__new__(AlertRuleHotLoader)
    h._rules_cache = {}; h._rules_hash = {}; h._update_callbacks = []
    rule = SimpleNamespace(id=1, name='r', threshold=1)
    h._update_rules_cache([rule])
    rule.threshold = 999
    assert h.get_cached_rules()[0].threshold == 1
    with pytest.raises(TypeError):
        h.add_update_callback('notcallable')
    assert h._update_callbacks == []
    h.add_update_callback(lambda rules: True)
    assert len(h._update_callbacks) == 1


# 8 汇率小额
def test_currency_small_amount_not_fake_zero(qapp):
    from gui.tools.currency_converter import CurrencyConverter
    cc = CurrencyConverter()
    cc.from_currency.setCurrentIndex(cc.from_currency.findData('KRW'))
    cc.to_currency.setCurrentIndex(cc.to_currency.findData('USD'))
    cc.from_amount.setValue(0.01)
    cc._convert_currency()
    assert cc.to_amount.text() not in ('0.00', '0')
    assert float(cc.to_amount.text()) > 0
    assert CurrencyConverter._format_value(100.0) == '100.00'
    assert CurrencyConverter._format_value(0.0) == '0.00'


# 9 AI 选股 LLM 解析
def test_ai_llm_strict_schema():
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService)
    ai = object.__new__(AISelectionIntegrationService)

    def fake(content):
        msg = SimpleNamespace(content=content)
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **k: SimpleNamespace(
                choices=[SimpleNamespace(message=msg)]))))

    for content in ('{"risk_level":"moderate","risk_level":"aggressive"}',
                    '{"pe_ratio_max":NaN}', '[1,2]',
                    '{"max_stocks":999999,"pe_ratio_max":-5,"unknown_key":1}',
                    '{"risk_level":"yolo"}'):
        ai._llm_parser = fake(content)
        assert asyncio.run(ai.parse_natural_language('x')) == {}
        assert ai.last_llm_parse_error
    ai._llm_parser = fake('{"pe_ratio_max":20,"risk_level":"moderate",'
                          '"industries":["科技"],"max_stocks":10}')
    out = asyncio.run(ai.parse_natural_language('x'))
    assert out['pe_ratio_max'] == 20.0 and out['risk_level'] == 'moderate'


# 10 趋势预警配置
def test_trend_alert_config_strict_and_degraded(qapp):
    from core.services.database_service import DatabaseService
    db = object.__new__(DatabaseService)

    def conn_of(rows=None, exc=None, capture=None):
        class Conn:
            def execute(self, sql, params=None):
                if capture is not None:
                    capture.append((sql, params))
                if exc:
                    raise exc
                return rows
        @contextmanager
        def gc(name=None):
            yield Conn()
        return gc

    db.get_connection = conn_of(rows=[('{"a":1,"a":2}',)])
    assert db.get_trend_alert_config('k') is None  # 重复键翻转拒绝
    db.get_connection = conn_of(exc=RuntimeError('db down'))
    assert db.get_trend_alert_config('k') is None  # 故障不冒充无配置
    db.get_connection = conn_of(rows=[])
    assert db.get_trend_alert_config('k') == {}  # 无配置
    db.get_connection = conn_of(rows=[('{"a":1}',)])
    assert db.get_trend_alert_config('k') == {'a': 1}
    capture = []
    db.get_connection = conn_of(rows=[], capture=capture)
    assert db.save_trend_alert_config('k', {'x': float('nan')}) is False
    assert capture == []
    assert db.save_trend_alert_config('k', {'x': 1}) is True
    # GUI 调用方:读失败标 degraded,默认值不变形
    from gui.widgets.analysis_tabs.trend_tab import TrendAnalysisTab
    t = TrendAnalysisTab.__new__(TrendAnalysisTab)
    t._database_service = SimpleNamespace(
        get_trend_alert_config=lambda key: None,
        last_trend_alert_config_error='db down')
    assert t._load_alert_settings_from_db_safe()['trend_reversal'] is False
    assert t._trend_config_degraded is True


# 11 依赖解析
def test_dependency_same_name_and_string_node():
    from core.services.dependency_resolver import DependencyResolver
    r = object.__new__(DependencyResolver)
    r._dependency_graph = {}; r._lock = threading.RLock()
    a1 = type('Svc', (), {'__module__': 'm'})
    a2 = type('Svc', (), {'__module__': 'm'})
    r.register_service(a1)
    r.register_service(a2, dependencies=[a1])
    exported = r.export_dependency_graph()
    assert len(exported['services']) == 2  # 同名不丢服务
    assert exported['metadata']['name_collisions'] == ['m.Svc']
    with pytest.raises(TypeError):
        r.register_service('StringSvc')
    with pytest.raises(TypeError):
        r.add_dependency(a1, 'StringSvc')


# 12 工作区导入
def test_workspace_import_strict(tmp_path, qapp):
    from gui.components.modern_ui_components import WorkspaceManager

    class FakeSettings:
        def __init__(self):
            self.v = {}

        def setValue(self, k, v):
            self.v[k] = v

        def value(self, k):
            return self.v.get(k)

    wm = WorkspaceManager(FakeSettings())
    p = tmp_path / 'w.json'
    p.write_text('{"layout":"a","layout":"b"}')
    with pytest.raises(ValueError):
        wm.import_workspace('ws', str(p))
    assert wm.load_workspace('ws') is None
    p.write_text('[1,2,3]')
    with pytest.raises(ValueError):
        wm.import_workspace('ws', str(p))
    p.write_text(json.dumps({'layout': 'grid', 'panels': [1, 2]}))
    assert wm.import_workspace('ws', str(p)) == {'layout': 'grid',
                                                 'panels': [1, 2]}
    assert wm.load_workspace('ws')['layout'] == 'grid'
