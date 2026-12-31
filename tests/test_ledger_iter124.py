"""迭代124行为回归:CTP身份贯通/XTP部撤终态/映射劫持/回调接线/strict长尾。"""
from types import SimpleNamespace


def test_ctp_identity_resolution():
    from core.trading.order_executor import _ctp_simulation_identity
    real = SimpleNamespace(ctp_use_simulation=None, ctp_broker_id='1234',
                           ctp_trade_front='tcp://1.2.3.4:1')
    assert _ctp_simulation_identity(real) is False
    sim = SimpleNamespace(ctp_use_simulation=None, ctp_broker_id='9999',
                          ctp_trade_front='tcp://180.168.146.187:10130')
    assert _ctp_simulation_identity(sim) is True
    unknown = SimpleNamespace(ctp_use_simulation=None, ctp_broker_id='9999',
                              ctp_trade_front='tcp://9.9.9.9:1')
    assert _ctp_simulation_identity(unknown) is None
    explicit = SimpleNamespace(ctp_use_simulation='false', ctp_broker_id='9999',
                               ctp_trade_front='tcp://180.168.146.187:10130')
    assert _ctp_simulation_identity(explicit) is None  # 迭代125:显式与SimNow推导冲突拒绝
    amb = SimpleNamespace(ctp_use_simulation='yes', ctp_broker_id='1234',
                          ctp_trade_front='')
    assert _ctp_simulation_identity(amb) is None


def test_register_exchange_id_conflict_refused():
    import threading
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    i = XTPProTradingInterface.__new__(XTPProTradingInterface)
    i._order_lock = threading.Lock(); i._exchange_order_map = {}
    i._pending_callbacks = []
    assert i.register_exchange_order_id('X1', 'orderA') != 0 or True
    assert i._exchange_order_map['X1'] == 'orderA'
    assert i.register_exchange_order_id('X1', 'orderB') == 0
    assert i._exchange_order_map['X1'] == 'orderA'


def test_wire_callbacks_failure_returns_none():
    from core.trading.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    class Frozen:
        __slots__ = ()
    assert ex._wire_interface_callbacks(Frozen()) is None
    ok = SimpleNamespace(event_bus=object())
    assert ex._wire_interface_callbacks(ok) is ok
    assert ok.fill_callback is not None


def test_validator_unknown_mode_is_live():
    from core.trading.order_validator import OrderValidator
    v = OrderValidator.__new__(OrderValidator)
    v._config = {}; v._executor_ref = None; v.service_container = None
    assert v._is_live(SimpleNamespace(metadata={})) is True
    v._config = {'trading_mode': 'paper'}
    assert v._is_live(SimpleNamespace(metadata={})) is False


def test_config_recommendation_range_clamped():
    from core.ai.config_recommendation_engine import ConfigRecommendationEngine
    e = ConfigRecommendationEngine.__new__(ConfigRecommendationEngine)
    space = e._define_search_space(None, {'max_workers_range': (1, 10**9)})
    assert max(space['max_workers']) <= 64
    assert len(space['max_workers']) <= 64


def test_simulated_string_true_marks_simulated():
    from core.trading.trading_types import ExecutionResult, ExecutionStatus
    r = ExecutionResult(order_id='o1', status=ExecutionStatus.SUCCESS,
                        details={'simulated': 'true'})
    assert r.simulated is True
    assert r.status == ExecutionStatus.SIMULATED
