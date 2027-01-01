import math
def test_halt_overflow():
    from core.trading.order_executor import OrderExecutor
    o=OrderExecutor.__new__(OrderExecutor); o._halted=False
    o.halt_trading('t', duration_minutes=1e15)
    assert o._halted is True and o._halt_until is None
def test_short_lock_min():
    from core.stop_loss import AdaptiveStopLoss
    import pandas as pd
    s=AdaptiveStopLoss(params={'profit_lock':0.05,'min_stop_loss':0.01,'max_stop_loss':0.5})
    df=pd.DataFrame({'close':[100.0]*30,'high':[101.0]*30,'low':[99.0]*30,'volume':[1000]*30})
    out=s._select_stop_price(90.0,{'fixed':99.0},{'position':-100,'entry_price':100.0},-1)
    assert out is None or out<=95.0+1e-9
def test_order_cache_get():
    from core.trading.order_cache import OrderCache
    from types import SimpleNamespace
    c=OrderCache()
    o=SimpleNamespace(order_id='OID1',asset_type='stock',account_id='A1',order_status='submitted',filled_quantity=0,order_quantity=100,order_price=10.0,filled_price=0,stock_code='600000',metadata={},update_time=None,strategy_id='s')
    assert c.set(o) is True
    assert c.get('OID1') is not None
    assert c.exists('OID1') is True
    assert c.get_by_asset_type('stock') 
    assert c.delete('OID1') is True and c.size()==0
def test_mode_context_no_lookahead():
    from core.trading.trading_mode import ModeContext
    from datetime import datetime
    ctx=ModeContext.from_dict({'mode':'backtest','config':{'enable_lookahead':True,'enable_auto_trading':'false'},'start_time':datetime.now().isoformat(),'metadata':{}})
    assert ctx.config['enable_lookahead'] is False
    assert ctx.config['enable_auto_trading'] is False
    ctx.set_config('enable_lookahead',True); assert ctx.config['enable_lookahead'] is False
def test_summarize_degraded():
    from core.risk_metrics import summarize_returns
    out=summarize_returns([0.01,-0.005]*50+[float('nan')]*100)
    assert out['degraded'] is True and out['coverage']==0.5
def test_baostock_identity_date():
    from plugins.data_sources.stock.baostock_plugin import BaostockPlugin
    p=BaostockPlugin.__new__(BaostockPlugin)
    assert p._convert_to_standard_symbol('bj.920799') is None
    assert p._convert_to_standard_symbol('sh.600000')=='600000.SH'
    assert p._format_date('garbage2026-13-45xyz') is None
    assert p._format_date('2026-02-30') is None
def test_dedup_fingerprint_collision():
    from core.services.alert_deduplication_service import AlertMessage, AlertLevel
    from datetime import datetime
    a=AlertMessage(id='1',level=list(AlertLevel)[0],category='risk:600000',message='msg',source='s',timestamp=datetime.now(),metadata={})
    b=AlertMessage(id='2',level=list(AlertLevel)[0],category='risk',message='600000:msg',source='s',timestamp=datetime.now(),metadata={})
    assert a.get_fingerprint()!=b.get_fingerprint()
def test_custom_indicator_template_escape():
    from plugins.indicators.custom_indicators_plugin import CustomIndicatorsPlugin
    p=CustomIndicatorsPlugin.__new__(CustomIndicatorsPlugin)
    assert p.save_indicator_template('../escape') is False
def test_routing_not_in_fail_closed():
    from core.services.routing_rule_manager import RoutingRuleManager, RuleOperator
    mgr=RoutingRuleManager.__new__(RoutingRuleManager)
    # 直接调用条件求值若存在
    fn=getattr(mgr,'_evaluate_condition',None) or getattr(mgr,'evaluate_condition',None)
    if fn is None:
        import core.services.routing_rule_manager as m
        assert RuleOperator.NOT_IN_LIST.value=='not_in_list'
    else:
        assert fn('x',RuleOperator.NOT_IN_LIST,'notalist') is False
def test_data_loader_panel_fill():
    import pandas as pd, numpy as np
    from data.data_loader import handle_missing_data
    df=pd.DataFrame({'symbol':['A','B'],'feat':[1.0,np.nan]})
    out=handle_missing_data(df)
    assert pd.isna(out['feat'].iloc[1])
