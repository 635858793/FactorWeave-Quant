"""Walk-forward purge + temporal split guards (plain-python runnable)."""
import pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

def test_no_shuffle_temporal_splits():
    # 行为化: 日期切分+purge真跑, train标签窗末端<test首日
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from core.services.auto_training_pipeline import AutoTrainingPipeline
    base = datetime(2026, 1, 1)
    samples = [SimpleNamespace(timestamp=base + timedelta(days=i),
                               label_end_timestamp=base + timedelta(days=i + 5))
               for i in range(50)]
    ds = SimpleNamespace(samples=samples)
    train_idx, test_idx, basis = AutoTrainingPipeline._temporal_split_indices(ds)
    assert basis == 'temporal_oos'
    test_start = min(samples[i].timestamp for i in test_idx)
    assert all(samples[i].label_end_timestamp < test_start for i in train_idx)
    assert all(samples[i].timestamp >= test_start for i in test_idx)
    # CV分折同样purge
    for tr, te in AutoTrainingPipeline._temporal_cv_splits(ds):
        ts = min(samples[i].timestamp for i in te)
        assert all(samples[i].label_end_timestamp < ts for i in tr)

def test_walkforward_purge_and_validation():
    # 真跑WF:factory记录train/test切片,purge间隔恰为5根;非法参数抛错
    import pandas as pd
    import pytest
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    from tests.test_wf_warmup_udm_pit_survivorship import _wf_data, _metrics
    seen = []
    def factory(data, warmup_bars=0):
        seen.append((data.index[0], data.index[-1], len(data), warmup_bars))
        return lambda params: (_metrics(0.01), 0.01)
    opt = StrategyParameterOptimizer()
    data = _wf_data(100)
    res = opt.walk_forward_optimization(
        data, {"x": [1]}, factory, train_size=40, test_size=10,
        step_size=10, purge_bars=5, warmup_bars=0)
    assert res["windows"]
    # 首窗train切片:40-5=35根,末根=idx34;test首根=idx40,间隔5根purge
    train_calls = [c for c in seen if c[2] == 35]
    assert train_calls and train_calls[0][1] == data.index[34]
    assert res["windows"][0].test_start == data.index[40]
    with pytest.raises(ValueError):
        opt.walk_forward_optimization(
            data, {"x": [1]}, factory, train_size=40, test_size=10,
            step_size=0, purge_bars=5, warmup_bars=0)
    with pytest.raises(ValueError):
        opt.walk_forward_optimization(
            data, {"x": [1]}, factory, train_size=40, test_size=10,
            step_size=10, purge_bars=40, warmup_bars=0)

if __name__ == "__main__":
    tests=[(n,f) for n,f in sorted(globals().items()) if n.startswith("test_")]
    for n,f in tests: f(); print("PASS",n)
    print(f"{len(tests)}/{len(tests)} PASS")
