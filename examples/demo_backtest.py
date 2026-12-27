"""5-minute demo, no GUI/ML/broker: python examples/demo_backtest.py
Synthetic data only; demonstrates causal execution + limit/suspension/T+1
gating + adjustment factors. Not investment advice, not real performance."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from datetime import date, timedelta
from core.quant_rules import CorpAction, adjustment_factors, tradeability

prices = [10, 10.5, 11.55, 11.55, 10.4, 10.9, 11.2]  # day3 limit-up, day4 suspended-ish
volumes = [1000, 1200, 900, 0, 1500, 1300, 1100]
signal = [0, 1, 0, -1, 0, 1, 0]  # known at close, executed next bar
cash, pos, buy_day = 100000.0, 0.0, -1
for i, (p, v) in enumerate(zip(prices, volumes)):
    sig = signal[i-1] if i else 0
    t = tradeability("600000", p, prices[i-1] if i else None, v)
    if sig == 1 and pos == 0 and t.can_buy:
        pos = cash / p; cash = 0; buy_day = i; print(f"day{i} BUY {pos:.0f}@{p}")
    elif sig == -1 and pos > 0 and t.can_sell and i > buy_day:
        cash = pos * p; pos = 0; print(f"day{i} SELL @{p} cash={cash:.0f}")
    elif sig != 0:
        print(f"day{i} signal {sig} blocked: {t.reason or 't_plus_1'}")
print(f"final equity={cash + pos*prices[-1]:.0f} (synthetic)")
dates = [date(2026,1,1)+timedelta(days=i) for i in range(5)]
acts = [CorpAction(date(2026,1,3), cash_per_share=0.5, bonus_ratio=0.5, ref_close=15.0)]
print("HFQ factors", [round(f,4) for f in adjustment_factors(dates, acts, 'hfq')])
print("QFQ factors", [round(f,4) for f in adjustment_factors(dates, acts, 'qfq')])
