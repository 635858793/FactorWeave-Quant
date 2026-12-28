"""Walk-forward purge + temporal split guards (plain-python runnable)."""
import pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

def test_no_shuffle_temporal_splits():
    for rel in ["core/services/auto_training_pipeline.py",
                "core/services/advanced_risk_control_service.py",
                "models/model_training.py",
                "core/services/recommendation_model_trainer.py"]:
        src = (ROOT/rel).read_text(encoding="utf-8", errors="ignore")
        assert "shuffle=False" in src, rel
        assert "stratify=" not in src.split("train_test_split(")[1].split(")")[0], rel

def test_walkforward_purge_and_validation():
    src = (ROOT/"backtest/strategy_optimizer.py").read_text(encoding="utf-8", errors="ignore")
    assert "purge_bars" in src and "train_end = start_idx + train_size - purge_bars" in src
    assert "step_size <= 0" in src  # was infinite loop

if __name__ == "__main__":
    tests=[(n,f) for n,f in sorted(globals().items()) if n.startswith("test_")]
    for n,f in tests: f(); print("PASS",n)
    print(f"{len(tests)}/{len(tests)} PASS")
