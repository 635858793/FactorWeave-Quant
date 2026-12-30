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
    src=open("core/services/unified_data_manager.py").read()
    assert "不降级换源" in src and "specified_source_failed" in src
    eng=open("core/importdata/import_execution_engine.py").read()
    assert "按实际源落库" in eng
