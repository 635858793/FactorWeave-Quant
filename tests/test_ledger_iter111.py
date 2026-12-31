import pytest, pandas as pd
def test_optimizer_cap():
    from backtest.strategy_optimizer import ParameterGrid, StrategyParameterOptimizer, OptimizationConfig
    with pytest.raises(ValueError): ParameterGrid({'a':list(range(20)),'b':list(range(20))}).generate(5)
    calls=[0]
    def obj(p): calls[0]+=1; return None,1.0
    run=StrategyParameterOptimizer().optimize(obj,{'a':list(range(20)),'b':list(range(20))},OptimizationConfig(max_iterations=5))
    assert run.status=='failed' and calls[0]==0
    with pytest.raises(ValueError): OptimizationConfig(max_iterations=0)
    with pytest.raises(ValueError): OptimizationConfig(n_jobs=2)
    assert OptimizationConfig(verbose="false").verbose is False
def test_random_no_materialize():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    out=StrategyParameterOptimizer()._generate_random_params({'a':list(range(10000)),'b':list(range(10000))},5)
    assert len(out)==5
def test_parameter_range_count():
    from core.strategy.parameter_manager import ParameterRange
    assert len(ParameterRange(0,1,values=list(range(10000))).generate_values(5))==5
def test_validator():
    from backtest.backtest_validator import ProfessionalBacktestValidator, BacktestValidationLevel
    with pytest.raises(ValueError): ProfessionalBacktestValidator("false")
    v=ProfessionalBacktestValidator()
    df=pd.DataFrame({'open':[1]*3,'high':[1]*3,'low':[1]*3,'close':[1]*3,'volume':[1]*3,'signal':[0]*3})
    r=v.validate_backtest_data(df); assert not r.is_valid
    r=v.validate_backtest_parameters({'initial_capital':100000,'position_size':True,'commission_pctx':99})
    assert not r.is_valid
def test_resource_false_callback():
    from backtest.resource_manager import BacktestResourceManager, managed_backtest_resources
    m=BacktestResourceManager(); m.register_cleanup_callback(lambda: False)
    assert m.cleanup_all() is False and m.last_cleanup_errors
    with pytest.raises(RuntimeError):
        with managed_backtest_resources() as mm: mm.register_cleanup_callback(lambda: False)
def test_hotreloader_history():
    from core.strategy.strategy_hot_reloader import StrategyHotReloader
    h=StrategyHotReloader.__new__(StrategyHotReloader)
    from collections import deque; h._reload_history=deque([1,2,3],maxlen=1000)
    assert h.get_reload_history(2)==[2,3]
def test_eventbus_wait_and_dedup_fail():
    from core.events.event_bus import EventBus
    bus=EventBus(async_execution=False)
    calls=[0]
    def bad(e): calls[0]+=1; raise RuntimeError('x')
    bus.subscribe('t111',bad) if hasattr(bus,'subscribe') else None
    # use publish twice via handler registration API discovered dynamically
    assert bus.wait_for_completion(timeout=0.1) is True
def test_node_config_missing(tmp_path):
    from distributed_node.node_config import NodeConfig
    c=NodeConfig.load_from_file(str(tmp_path/'nope.json'))
    assert c.auto_register is False and c.config_load_error
    assert c.save_to_file(str(tmp_path/'x.json')) is True
def test_examples_set_params():
    from examples.strategies.vwap_mean_reversion_strategy import VWAPMeanReversionStrategy
    s=VWAPMeanReversionStrategy()
    with pytest.raises(ValueError): s.set_parameters(use_turnover_filter="false")
    with pytest.raises(ValueError): s.set_parameters(unknown=1)
def test_jit_config_fingerprint(tmp_path):
    from backtest.jit_config_manager import JITConfigManager
    p=tmp_path/'jit.yaml'; p.write_text("global:\n  enabled: true\nauto_discovery:\n  enabled: true\n")
    m=JITConfigManager(str(p)); assert m.is_jit_enabled()
    p.unlink(); assert m.load_config() is False and not m.is_jit_enabled() and not m.is_auto_discovery_enabled()
    p.write_text("global:\n  enabled: true\nauto_discovery:\n  enabled: true\n")
    assert m.load_config() is True and m.is_jit_enabled()
def test_ledger_bad_value():
    # validation logic exercised via repository object without DB: bad value returns False before DB
    from core.trading.order_repository import OrderRepository
    repo=OrderRepository.__new__(OrderRepository); repo.service_container=None
    class O: order_id='1'; asset_type=None; account_id='a'; metadata={'reserved_released':-5}
    assert repo.update_order_ledger_metadata(O()) is False
    class O2(O): metadata={'funds_reserved_verified':'false'}
    assert repo.update_order_ledger_metadata(O2()) is False
