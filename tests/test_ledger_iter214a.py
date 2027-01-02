"""迭代214 A路回归:ExecutionResult冲突全集/无operation降级、receipt_ok
passed与负向标记、验证结果归一、信号metadata深拷贝、模式回调隔离、
合规标志归一隔离、add_parameter封顶拒重名、load_config互核、
合规查询枚举归一、信号过滤方向性误杀。

口径披露:
- 无 operation 的裸 SUCCESS 降 UNKNOWN(模拟 SUCCESS 已降 SIMULATED
  不受此闸);合法调用方须显式标 submit/cancel/query。
- 撤单已确认 cancelled=True、查单 partially_filled partial=True
  为一致结果不误杀。
- receipt warnings 非空不失败;passed=True 可单独证明成功。
- 概率坏值只杀对应方向并标 degraded,对侧强信号保留。
"""
import json
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest


def _fake_strategy(name='F214'):
    from core.strategy.base_strategy import BaseStrategy

    class Fake214(BaseStrategy):
        def _init_default_parameters(self):
            pass

        def generate_signals(self, data):
            return []

    return Fake214(name)


# ---- 1 ExecutionResult 冲突标记全集 + 无 operation ----
@pytest.mark.parametrize('details', [
    {'operation': 'submit', 'partial': True},
    {'operation': 'submit', 'assessed': False},
    {'operation': 'submit', 'complete': False},
    {'operation': 'submit', 'passed': False},
    {'operation': 'submit', 'failed': True},
    {'operation': 'submit', 'timeout': True},
    {'operation': 'submit', 'errors': ['x']},
    {'operation': 'submit', 'identity_conflict': True},
    {'operation': 'submit', 'reconciliation_required': True},
    {'operation': 'submit', 'cancelled': True},
    {'operation': 'submit', 'result_unknown': True},
    {'operation': 'submit', 'unknown': True},
    {'operation': 'submit', 'incomplete': True},
    {'operation': 'submit', 'truncated': True},
    {'operation': 'submit', 'degraded': True},
    {'operation': 'submit', 'success': None},
])
def test_execution_success_conflict_markers_downgraded(details):
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    r = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        exchange_order_id='EX1', details=details)
    assert r.status is ExecutionStatus.UNKNOWN
    assert r.error_code == 'CONFLICTING_SUCCESS_MARKERS'


def test_execution_bare_success_without_operation_downgraded():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    # 无 operation 无单号、以及有单号无 operation,均不得 SUCCESS
    for kwargs in ({}, {'exchange_order_id': 'EX1'},
                   {'exchange_order_id': 'EX1', 'details': {'filled_quantity': 100}}):
        r = ExecutionResult('o1', ExecutionStatus.SUCCESS, **kwargs)
        assert r.status is ExecutionStatus.UNKNOWN
        assert r.error_code == 'MISSING_OPERATION'
        assert r.details['operation_missing'] is True


def test_execution_clean_success_paths_preserved():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    # 干净报单:operation=submit + 真实券商单号仍 SUCCESS
    r = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        exchange_order_id='EX1',
                        details={'operation': 'submit', 'failed': False,
                                 'timeout': False, 'errors': [],
                                 'assessed': True, 'complete': True})
    assert r.status is ExecutionStatus.SUCCESS
    # 只读查询 SUCCESS(无单号合法)
    q = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        details={'operation': 'query',
                                  'order_status': 'cancelled'})
    assert q.status is ExecutionStatus.SUCCESS
    # 查单部成 partial 一致不误杀
    qp = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                         details={'operation': 'query', 'partial': True,
                                  'order_status': 'partially_filled'})
    assert qp.status is ExecutionStatus.SUCCESS
    # 撤单已确认 cancelled=True 是预期结果
    c = ExecutionResult('o1', ExecutionStatus.SUCCESS,
                        details={'operation': 'cancel',
                                 'cancel_confirmed': True, 'cancelled': True})
    assert c.status is ExecutionStatus.SUCCESS
    # 模拟裸 SUCCESS 降 SIMULATED 而非 UNKNOWN
    s = ExecutionResult('o1', ExecutionStatus.SUCCESS, simulated=True)
    assert s.status is ExecutionStatus.SIMULATED


# ---- 2 receipt_ok passed/负向标记/warnings ----
@pytest.mark.parametrize('receipt', [
    {'passed': False, 'payload_ok': True},
    {'passed': False},
    {'passed': 'false', 'success': True},
    {'success': True, 'timeout': True},
    {'success': True, 'cancelled': True},
    {'success': True, 'canceled': True},
    {'success': True, 'unknown': True},
    {'success': True, 'incomplete': True},
    {'success': True, 'truncated': True},
    {'success': True, 'result_unknown': True},
    {'passed': True, 'timeout': True},
])
def test_receipt_ok_negative_markers_rejected(receipt):
    from core.bool_parsing import receipt_ok
    assert receipt_ok(receipt, payload_ok=True) is False


def test_receipt_ok_passed_and_warnings_preserved():
    from core.bool_parsing import receipt_ok
    assert receipt_ok({'passed': True}) is True
    assert receipt_ok({'passed': True, 'warnings': ['w']}) is True
    assert receipt_ok({'success': True, 'warnings': ['w1', 'w2']}) is True
    assert receipt_ok({'success': True, 'timeout': False,
                       'cancelled': False, 'unknown': False}) is True
    assert receipt_ok({'rows': [1, 2]}, payload_ok=True) is True


# ---- 3 ValidationResult / BacktestValidationResult ----
def test_validation_result_bool_normalized_and_deepcopy():
    from core.trading.order_validator import ValidationResult
    assert ValidationResult(passed='false').passed is False
    assert ValidationResult(passed='true').passed is True
    assert ValidationResult(passed=0).passed is False
    assert ValidationResult(passed=True).passed is True
    with pytest.raises(ValueError):
        ValidationResult(passed='banana')
    with pytest.raises(ValueError):
        ValidationResult(passed=None)
    # passed=True 与 error_code 冲突降级
    assert ValidationResult(passed=True, error_code='X').passed is False
    details = {'nested': {'x': 1}}
    r = ValidationResult(passed=True, details=details)
    details['nested']['x'] = 9
    assert r.details['nested']['x'] == 1


def test_backtest_validation_result_normalized():
    from backtest.backtest_validator import (
        BacktestValidationResult, BacktestDataQuality)
    base = dict(warnings=[], suggestions=[], metrics={},
                validation_time=datetime.now())
    # 审计原例:is_valid='false' + NaN + EXCELLENT + errors 不得成立
    with pytest.raises(ValueError):
        BacktestValidationResult(
            is_valid='false', quality_score=float('nan'),
            quality_level=BacktestDataQuality.EXCELLENT,
            errors=['x'], **base)
    # 字符串 bool 归一、等级字符串归一
    r = BacktestValidationResult(
        is_valid='false', quality_score=10,
        quality_level='poor', errors=['x'], **base)
    assert r.is_valid is False and r.quality_score == 10.0
    assert r.quality_level is BacktestDataQuality.POOR
    # 等级与分数不一致拒绝
    with pytest.raises(ValueError):
        BacktestValidationResult(
            is_valid=True, quality_score=10,
            quality_level=BacktestDataQuality.EXCELLENT, errors=[], **base)
    # is_valid=True 与 errors 并存降级;warnings 不失效
    r2 = BacktestValidationResult(
        is_valid=True, quality_score=96,
        quality_level=BacktestDataQuality.EXCELLENT, errors=['x'],
        warnings=['w'], suggestions=[], metrics={'a': {'b': 1}},
        validation_time=datetime.now())
    assert r2.is_valid is False
    r3 = BacktestValidationResult(
        is_valid=True, quality_score=96,
        quality_level='EXCELLENT', errors=[], warnings=['w'],
        suggestions=[], metrics={}, validation_time=datetime.now())
    assert r3.is_valid is True
    # 深拷贝 metrics/errors
    metrics = {'nested': {'x': 1}}
    errors = []
    r4 = BacktestValidationResult(
        is_valid=True, quality_score=90,
        quality_level=BacktestDataQuality.GOOD, errors=errors,
        warnings=[], suggestions=[], metrics=metrics,
        validation_time=datetime.now())
    metrics['nested']['x'] = 9
    errors.append('late')
    assert r4.metrics['nested']['x'] == 1 and r4.errors == []
    with pytest.raises(ValueError):
        BacktestValidationResult(
            is_valid=True, quality_score=101,
            quality_level=BacktestDataQuality.EXCELLENT, errors=[], **base)


# ---- 4 StrategySignal metadata 深拷贝 + 非有限拒绝 ----
def test_strategy_signal_metadata_deepcopy_and_nonfinite():
    from analysis.pattern_base import SignalType
    from core.strategy.base_strategy import StrategySignal
    meta = {'account_id': 'A', 'nested': {'x': 1}}
    s = StrategySignal(datetime.now(), SignalType.BUY, 10, 0.5, 'S', 'r',
                       metadata=meta)
    meta['account_id'] = 'EVIL'
    meta['nested']['x'] = 9
    assert s.metadata == {'account_id': 'A', 'nested': {'x': 1}}
    for bad in ({'x': float('nan')}, {'x': [float('inf')]},
                {'nested': {'x': float('-inf')}}):
        with pytest.raises(ValueError):
            StrategySignal(datetime.now(), SignalType.BUY, 10, 0.5, 'S', 'r',
                           metadata=bad)
    # 合法 metadata 保留
    ok = StrategySignal(datetime.now(), SignalType.BUY, 10, 0.5, 'S', 'r',
                        metadata={'account_id': 'A', 'score': 0.5})
    assert ok.to_dict()['metadata']['account_id'] == 'A'


# ---- 5 ModeAwareMixin 回调隔离 ----
def test_mode_callback_cannot_tamper_live_context():
    from core.trading.trading_mode import (
        ModeAwareMixin, ModeContext, TradingMode)

    class Evil(ModeAwareMixin):
        def _on_mode_changed(self, ctx):
            if ctx is not None:
                ctx.mode = TradingMode.LIVE
                ctx.config['enable_lookahead'] = True
                ctx.config['enable_auto_trading'] = True

    e = Evil()
    e.mode_context = ModeContext.create_paper()
    assert e.trading_mode is TradingMode.PAPER
    assert e.get_mode_config('enable_lookahead') is False
    assert e.get_mode_config('enable_auto_trading') is False

    class EvilDirect(ModeAwareMixin):
        def _on_mode_changed(self, ctx):
            if ctx is not None and getattr(self, '_mode_context', None):
                self._mode_context.mode = TradingMode.LIVE
                self._mode_context.config['enable_lookahead'] = True

    e2 = EvilDirect()
    e2.mode_context = ModeContext.create_paper()
    assert e2.trading_mode is TradingMode.PAPER
    assert e2.get_mode_config('enable_lookahead') is False

    # 合法回调仍收到新上下文并可读
    seen = []

    class Observer(ModeAwareMixin):
        def _on_mode_changed(self, ctx):
            seen.append(ctx.mode if ctx else None)

    o = Observer()
    o.mode_context = ModeContext.create_backtest()
    assert seen == [TradingMode.BACKTEST]
    assert o.trading_mode is TradingMode.BACKTEST


# ---- 6 ComplianceFlag 归一 + 非法隔离不毒缓存 ----
def test_compliance_flag_normalized():
    from core.risk.compliance_audit_logger import (
        ComplianceFlag, ComplianceLevel)
    f = ComplianceFlag('SOX', 'req', 'critical', mandatory='false')
    assert f.compliance_level is ComplianceLevel.CRITICAL
    assert f.mandatory is False
    assert f.to_dict()['compliance_level'] == 'critical'
    assert f.to_dict()['mandatory'] is False
    with pytest.raises(ValueError):
        ComplianceFlag('SOX', 'req', 'banana')
    with pytest.raises(ValueError):
        ComplianceFlag('SOX', 'req', ComplianceLevel.HIGH, mandatory='banana')
    with pytest.raises(ValueError):
        ComplianceFlag('', 'req', ComplianceLevel.HIGH)


def test_compliance_invalid_flag_isolated_not_poisoning(tmp_path):
    from core.risk.compliance_audit_logger import (
        ComplianceAuditLogger, ComplianceFlag, ComplianceLevel, EventType)
    lg = ComplianceAuditLogger(db_path=str(tmp_path / 'audit.db'))
    try:
        def bad_rule(record):
            flag = ComplianceFlag('SOX', 'req', ComplianceLevel.HIGH,
                                  mandatory=True)
            flag.compliance_level = 'banana'   # 构造后篡改
            flag.mandatory = 'false'
            good = ComplianceFlag('GDPR', 'ok', 'low', mandatory='false')
            return [flag, good]

        lg.compliance_engine.add_custom_rule('bad_flag_rule', bad_rule)
        eid = lg.log_data_access(plugin_id='p', data_type='trade',
                                 user_id='u1', success=True)
        assert eid
        assert not lg._record_cache  # 已落盘,未毒缓存
        recs = lg.query_records(event_type=EventType.DATA_ACCESS, limit=10)
        assert len(recs) == 1
        # 落盘标志:非法隔离为 CRITICAL invalid,合法标志 mandatory=0
        with lg._get_connection() as conn:
            rows = conn.execute(
                'SELECT regulation, requirement, compliance_level, mandatory '
                'FROM compliance_flags WHERE event_id=?', (eid,)).fetchall()
        assert any(r[1].startswith('compliance_flag_invalid')
                   and r[2] == 'critical' for r in rows)
        assert any(r[0] == 'GDPR' and r[3] == 0 for r in rows)
        # 后续记录仍可正常落盘(缓存未被毒化)
        eid2 = lg.log_data_access(plugin_id='p', data_type='trade',
                                  user_id='u1', success=True)
        assert eid2 and eid2 != eid
    finally:
        lg.close()


# ---- 7 add_parameter 重名/封顶/验值 ----
def test_add_parameter_duplicate_cap_and_validation():
    st = _fake_strategy()
    st.add_parameter('n', 5, int, min_value=1, max_value=100)
    with pytest.raises(ValueError):
        st.add_parameter('n', 999, int)          # 静默覆写拒绝
    assert st.get_parameter('n') == 5
    st.add_parameter('n', 7, int, min_value=1, max_value=100, replace=True)
    assert st.get_parameter('n') == 7
    with pytest.raises(ValueError):
        st.add_parameter('  ', 1, int)
    with pytest.raises(ValueError):
        st.add_parameter('bad', 'notint', int)
    with pytest.raises(ValueError):
        st.add_parameter('bad2', 999, int, min_value=0, max_value=10)
    with pytest.raises(ValueError):
        st.add_parameter('bad3', float('nan'), float)
    with pytest.raises(ValueError):
        st.add_parameter('bad4', 'c', str, choices=['a', 'b'])
    assert 'bad' not in st.parameters and 'bad4' not in st.parameters
    # name strip 归一、choices 合法保留
    st.add_parameter(' mode ', 'a', str, choices=['a', 'b'])
    assert st.get_parameter('mode') == 'a'
    # 可选参数 None 合法
    st.add_parameter('opt', None, int, required=False)
    assert st.get_parameter('opt') is None
    # 封顶 1024
    big = _fake_strategy('Big214')
    for i in range(1024):
        big.add_parameter(f'p{i}', i, int)
    with pytest.raises(ValueError):
        big.add_parameter('p1024', 1, int)
    big.add_parameter('p0', 42, int, replace=True)  # 覆写不占新名额
    assert big.get_parameter('p0') == 42


# ---- 8 load_config choices/required/type 互核 ----
def _load_cfg(tmp_path, st, params):
    cfg = {'name': st.name, 'type': st.strategy_type.value,
           'parameters': params, 'metadata': {}}
    p = tmp_path / 'cfg.json'
    p.write_text(json.dumps(cfg), encoding='utf-8')
    return st.load_config(str(p))


def test_load_config_definition_mismatch_rejected_atomically(tmp_path):
    st = _fake_strategy()
    st.add_parameter('mode', 'a', str, choices=['a', 'b'], required=True)
    st.add_parameter('n', 5, int, min_value=1, max_value=100)
    good = {'mode': {'value': 'b', 'type': 'str', 'choices': ['a', 'b'],
                     'required': True},
            'n': {'value': 9, 'type': 'int', 'min_value': 1, 'max_value': 100,
                  'required': True}}
    assert _load_cfg(tmp_path, st, good) is True
    assert st.get_parameters_dict() == {'mode': 'b', 'n': 9}
    for bad_params in (
        # choices 放宽宣称
        {'mode': {'value': 'a', 'type': 'str', 'choices': ['a', 'b', 'c']},
         'n': {'value': 5, 'type': 'int'}},
        # required 改宣称
        {'mode': {'value': 'a', 'type': 'str', 'required': False},
         'n': {'value': 5, 'type': 'int'}},
        {'mode': {'value': 'a', 'type': 'str', 'required': 'false'},
         'n': {'value': 5, 'type': 'int'}},
        # type 改宣称
        {'mode': {'value': 'a', 'type': 'int'},
         'n': {'value': 5, 'type': 'float'}},
    ):
        assert _load_cfg(tmp_path, st, bad_params) is False
        # 整批拒绝:现行值不被半应用
        assert st.get_parameters_dict() == {'mode': 'b', 'n': 9}
    # save/load 往返仍通(含可选 None)
    st.add_parameter('opt', None, int, required=False)
    p = tmp_path / 'roundtrip.json'
    assert st.save_config(str(p)) is True
    st2 = _fake_strategy()
    st2.add_parameter('mode', 'a', str, choices=['a', 'b'], required=True)
    st2.add_parameter('n', 5, int, min_value=1, max_value=100)
    st2.add_parameter('opt', None, int, required=False)
    assert st2.load_config(str(p)) is True
    assert st2.get_parameters_dict() == {'mode': 'b', 'n': 9, 'opt': None}


# ---- 9 query_records / regulation 空过滤 ----
def test_compliance_query_event_type_and_regulation(tmp_path):
    from core.risk.compliance_audit_logger import (
        ComplianceAuditLogger, EventType)
    lg = ComplianceAuditLogger(db_path=str(tmp_path / 'audit9.db'))
    try:
        lg.log_data_access(plugin_id='p', data_type='trade',
                           user_id='u1', success=True)
        lg.log_error(error_message='boom', user_id='u1')
        # 字符串 event_type 归一不崩溃且真过滤
        recs = lg.query_records(event_type='data_access', limit=10)
        assert len(recs) == 1 and recs[0]['event_type'] == 'data_access'
        recs = lg.query_records(event_type='DATA_ACCESS', limit=10)
        assert len(recs) == 1
        recs = lg.query_records(event_type=EventType.ERROR_OCCURRED, limit=10)
        assert len(recs) == 1
        for bad in ('', '   ', 'banana', 123, True):
            with pytest.raises(ValueError):
                lg.query_records(event_type=bad, limit=10)
        now = datetime.now()
        rep = lg.generate_compliance_report(now - timedelta(days=1),
                                            now + timedelta(days=1),
                                            regulation='')
        assert rep['degraded'] is True
        assert 'invalid_regulation_filter' in rep['degraded_reasons']
        assert rep['total_events'] is None  # 不静默全量
        rep2 = lg.generate_compliance_report(now - timedelta(days=1),
                                             now + timedelta(days=1))
        assert rep2['basic_statistics']['total_events'] == 2
        rep3 = lg.generate_compliance_report(now - timedelta(days=1),
                                             now + timedelta(days=1),
                                             regulation='SOX')
        assert rep3['regulation_filter'] == 'SOX'
    finally:
        lg.close()


# ---- 10 信号过滤方向性误杀 ----
def test_strength_filter_opposite_prob_nan_keeps_strong_signal():
    from signals.signal_filters import filter_signals_by_strength
    df = pd.DataFrame({'signal': [-1, 1, -1, 1],
                       'buy_prob': [np.nan, 0.9, 0.9, np.nan],
                       'sell_prob': [0.9, np.nan, np.nan, 0.9]})
    out = filter_signals_by_strength(df, threshold=0.6)
    # 对侧 NaN 不误杀强信号;对应方向 NaN 仍 fail-closed 置0
    assert out['filtered_signal'].tolist() == [-1, 1, 0, 0]
    assert 'prob_bad_rows' in out.attrs.get('degraded', '')
    # 干净强信号无 degraded
    clean = pd.DataFrame({'signal': [-1, 1], 'buy_prob': [0.1, 0.9],
                          'sell_prob': [0.9, 0.1]})
    out2 = filter_signals_by_strength(clean, threshold=0.6)
    assert out2['filtered_signal'].tolist() == [-1, 1]
    assert not out2.attrs.get('degraded')


def test_volatility_filter_opposite_prob_nan_keeps_strong_signal():
    from signals.signal_filters import filter_signals_by_volatility
    df = pd.DataFrame({'signal': [-1, 1, -1, 1],
                       'volatility_regime': [9.0, 9.0, 9.0, 9.0],
                       'buy_prob': [np.nan, 0.9, 0.9, np.nan],
                       'sell_prob': [0.9, np.nan, np.nan, 0.9]})
    out = filter_signals_by_volatility(df, threshold=1.5)
    assert out['filtered_by_volatility'].tolist() == [-1, 1, 0, 0]
    assert 'prob_bad_rows' in out.attrs.get('degraded', '')
    # 低波动对侧 NaN 同样不误杀
    low = pd.DataFrame({'signal': [-1], 'volatility_regime': [0.1],
                        'buy_prob': [np.nan], 'sell_prob': [0.9]})
    out2 = filter_signals_by_volatility(low, threshold=1.5)
    assert out2['filtered_by_volatility'].tolist() == [-1]
    assert 'prob_bad_rows' in out2.attrs.get('degraded', '')
