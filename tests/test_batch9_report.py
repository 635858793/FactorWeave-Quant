import json
from datetime import datetime,timedelta
from types import SimpleNamespace
def test_risk_rows_not_hardcoded(tmp_path):
    from core.risk_exporter import RiskExporter
    e=RiskExporter(str(tmp_path));rows={r[0]:r for r in e._risk_rows({'var_95':9,'sharpe_ratio':-1})}
    assert rows['VaR(95%)'][4]=='超阈值' and rows['夏普比率'][4]=='负收益风险'
    assert rows['最大回撤'][1]=='无数据'
    h=e.export_report({'var_95':9,'alerts':[{'message':'<script>x</script>'}]},'html')
    assert '<script>x' not in open(h).read()
def test_order_slippage_direction_and_efficiency():
    from core.trading.order_analyzer import OrderAnalyzer
    from core.trading.order_models import OrderType,OrderStatus
    now=datetime.now()
    def o(t,fp,q=100,fq=100):
        return SimpleNamespace(order_type=t,order_status=OrderStatus.FILLED,order_price=10.0,filled_price=fp,
            order_quantity=q,filled_quantity=fq,fill_ratio=fq/q,total_value=10*q,filled_value=fp*fq,
            commission=1,create_time=now,execute_time=now)
    orders=[o(OrderType.BUY,11),o(OrderType.SELL,11),o(OrderType.BUY,10,100,0)]
    a=OrderAnalyzer.__new__(OrderAnalyzer)
    a.repository=SimpleNamespace(query_orders=lambda q:orders)
    s=a.analyze_slippage();assert abs(s.avg_slippage-0)<1e-9 and abs(s.avg_abs_slippage-0.1)<1e-9
    v=a.analyze_volume();assert v.buy_volume==100 and v.sell_volume==100 and v.buy_sell_ratio==1
    e=a.analyze_order_execution();assert abs(e.avg_fill_ratio-2/3)<1e-9
    a.repository=SimpleNamespace(query_orders=lambda q:[])
    assert a.analyze_order_efficiency().overall_rating=='无数据'
def test_quality_trend_predict():
    from core.services.quality_report_generator import QualityReportGenerator
    g=QualityReportGenerator.__new__(QualityReportGenerator)
    assert g._calculate_trend([0.5,0.5,0.5])==('stable',0.0)
    pred,ci=g._predict_next_score([0.9,0.95,1.0,1.05])
    assert pred==1.0 and ci[0]<=pred<=ci[1]
