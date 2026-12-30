import json, os, stat
from core.api_security import SecurityMiddleware as M
from core.services.external_alert_config_persistence import ExternalAlertConfigPersistence

def test_quota_no_cliff():
    body=json.dumps({"portfolio_data":{str(i):{"data":[1]*5000} for i in range(199)}}).encode()
    assert M._meter_units("/api/backtest", body) >= 199

def test_alert_export_redacted_and_0600(tmp_path):
    p=ExternalAlertConfigPersistence(str(tmp_path))
    assert p.save_channel_config("webhook",{"webhook_url":"https://x/?access_token=SECRET","password":"pw"})
    assert stat.S_IMODE(os.stat(p.config_file).st_mode)==0o600
    out=tmp_path/"exp.json"; assert p.export_config(str(out))
    txt=out.read_text(); assert "SECRET" not in txt and "pw" not in txt
    assert p.delete_channel_config("webhook")
    assert not list(p.backup_dir.glob("*.json"))

def test_specified_source_fail_closed_source():
    # 指定源失败真跑:空df+溯源attrs,不降级调用get_kdata换源
    from types import SimpleNamespace
    from core.services.unified_data_manager import UnifiedDataManager
    mgr = UnifiedDataManager.__new__(UnifiedDataManager)
    mgr._get_cached_data = lambda k: None
    def _boom(**k):
        raise RuntimeError("plugin down")
    mgr._uni_plugin_manager = SimpleNamespace(get_kline_data=_boom)
    def _no_fallback(*a, **k):
        raise AssertionError("指定源失败不得降级换源")
    mgr.get_kdata = _no_fallback
    out = mgr.get_kdata_from_source("600519", data_source="sina_plugin")
    assert out.empty
    assert out.attrs["fallback_reason"] == "specified_source_failed"
    assert out.attrs["actual_source"] is None
    assert out.attrs["requested_source"] == "sina_plugin"
