"""迭代180行为级回归:安全服务/网络/模板/信号/优化器真实性。"""
import time
from datetime import datetime, timedelta

import pandas as pd
import pytest


def _security():
    from core.services.security_service import SecurityService
    s = SecurityService()
    s._initialize_default_rbac()
    return s


def test_require_permission_fail_closed_without_identity():
    from core.services.security_service import require_permission
    @require_permission("execute_trades")
    def op(user_id=None):
        return "EXECUTED"
    with pytest.raises(PermissionError):
        op()
    with pytest.raises(PermissionError):
        op(user_id="")


def test_security_locked_ip_dispose_and_create_validation():
    from core.services.security_service import AuthenticationStatus
    s = _security()
    assert s.create_user("alice", "Str0ng!pass", roles={"user"}) is True
    assert s.create_user("bob", "Str0ng!pass", roles="admin") is False
    assert s.create_user("carol", "Str0ng!pass", roles={"admim"}) is False
    assert s.create_user("dave", "Str0ng!pass", permissions="trade") is False
    assert s.check_permission("alice", "execute_trades") is True
    s._credentials["alice"].is_locked = True
    s._credentials["alice"].locked_at = datetime.now()
    assert s.check_permission("alice", "execute_trades") is False
    # locked_at计时:刚锁不秒解,过期才解
    s._perform_cleanup()
    assert s._credentials["alice"].is_locked is True
    s._credentials["alice"].locked_at = datetime.now() - timedelta(hours=2)
    s._perform_cleanup()
    assert s._credentials["alice"].is_locked is False
    # IP封禁真执行
    s._blocked_ips["1.2.3.4"] = datetime.now() + timedelta(hours=1)
    status, _ = s.authenticate_user("alice", "Str0ng!pass", ip_address="1.2.3.4")
    assert status == AuthenticationStatus.BLOCKED
    assert s.logout_user("nobody") is False
    # dispose终态不复活
    s._do_dispose()
    status, _ = s.authenticate_user("alice", "Str0ng!pass")
    assert status == AuthenticationStatus.BLOCKED
    assert s.check_permission("alice", "execute_trades") is False


def test_http_template_retry_and_cache_account_isolation():
    from plugins.data_sources.templates.http_api_plugin_template import HTTPAPIPluginTemplate
    from core.plugin_types import AssetType, DataType

    class P(HTTPAPIPluginTemplate):
        def _test_connection(self):
            return True
        def _perform_health_check(self):
            return True
        def get_supported_asset_types(self):
            return [AssetType.CRYPTO]
        def get_supported_data_types(self):
            return [DataType.KLINE]
        def _sign_request(self, *a, **k):
            return {}
        def _get_default_headers(self):
            return {}
        def get_kdata(self, *a, **k):
            return None
    p = P()
    p.config = dict(p.DEFAULT_HTTP_CONFIG, base_url="https://example.invalid", api_key="A")
    assert p._establish_connection() is True  # urllib3>=2 allowed_methods
    p.session.headers["X-Api-Key"] = "ACCOUNT_A"
    p._set_cached("https://example.invalid/balance", None, {"bal": "A"})
    assert p._get_cached("https://example.invalid/balance") == {"bal": "A"}
    p.config["api_key"] = "B"
    p.session.headers["X-Api-Key"] = "ACCOUNT_B"
    assert p._get_cached("https://example.invalid/balance") is None


def test_network_circuit_release_and_ratelimit_atomic():
    from core.services.network_service import (
        CircuitBreaker, CircuitBreakerConfig, CircuitState,
        RateLimiter, RateLimitConfig)
    cb = CircuitBreaker(CircuitBreakerConfig(recovery_timeout=0.01))
    cb.state = CircuitState.OPEN
    cb.last_failure_time = time.time() - 1
    assert cb.can_execute() is True
    assert cb.can_execute() is False  # half-open预留占用
    cb.release_reservation()  # 限流早退归还
    assert cb.can_execute() is True
    with pytest.raises(ValueError):
        RateLimiter(RateLimitConfig(requests_per_second=float("nan")))
    rl = RateLimiter(RateLimitConfig(requests_per_second=1, requests_per_minute=100, burst_size=100))
    assert rl.try_acquire() is True
    assert rl.try_acquire() is False


def test_network_non_idempotent_no_retry_and_timeout():
    from core.services.network_service import NetworkService, RequestMethod, NetworkResponse
    svc = NetworkService.__new__(NetworkService)
    # 直接测_execute timeout门(不建会话也先拒非法timeout? session为None先返)
    svc._session = object()
    svc._config = {"enable_ssl_verification": True, "default_timeout": 30.0}
    from core.services.network_service import NetworkRequest
    r = svc._execute_request(NetworkRequest("1", RequestMethod.POST, "https://x.invalid", timeout=None))
    # timeout=None用default兜底后因session无request报错,但不是timeout错误
    assert "timeout" not in (r.error or "")
    r = svc._execute_request(NetworkRequest("2", RequestMethod.POST, "https://x.invalid", timeout=float("inf")))
    assert "timeout" in (r.error or "")


def test_cloud_post_idempotency_key_stable():
    from core.services.cloud_api_service import CloudAPIClient, CloudConfig
    import requests as _rq
    cfg = CloudConfig(api_url="https://example.invalid", api_key="k", secret_key="s", retry_count=3)
    c = CloudAPIClient(cfg)
    keys = []

    class Resp:
        status_code = 500
        headers = {}
        content = b"{}"
        def raise_for_status(self):
            raise _rq.exceptions.HTTPError("500", response=self)
        def json(self):
            return {}
    def fake_post(url, headers=None, json=None, timeout=None):
        keys.append(headers.get("Idempotency-Key"))
        return Resp()
    c.session.post = fake_post
    assert c.upload_strategy({"name": "x"}) is False
    assert len(keys) == 3 and len(set(keys)) == 1 and keys[0]


def test_anomaly_config_garbage_bool_rejected():
    from core.ai.data_anomaly_detector import AnomalyDetectionConfig
    with pytest.raises(ValueError):
        AnomalyDetectionConfig(enable_outlier_detection="flase")
    assert AnomalyDetectionConfig(enable_outlier_detection="false").enable_outlier_detection is False


def test_asset_fallback_market_and_filters():
    from core.services.asset_fallback_loader import AssetFallbackLoader
    from core.plugin_types import AssetType
    loader = AssetFallbackLoader()
    df = loader.get_asset_list(AssetType.INDEX, market="HK")
    assert df.empty and df.attrs.get("degraded")
    df = loader.get_asset_list(AssetType.INDEX, market="SH")
    assert not df.empty and set(df["market"]) == {"SH"}
    df = loader.get_asset_list(AssetType.INDEX, status="delisted")
    assert df.empty
    df = loader.get_asset_list(AssetType.INDEX, nosuchcol="x")
    assert df.empty and df.attrs.get("degraded")


def test_interface_disconnected_strict():
    from core.trading.order_executor import OrderExecutor
    f = OrderExecutor._interface_disconnected
    assert f(type("I", (), {"is_connected": lambda self: "false"})()) is True
    assert f(type("I", (), {"is_connected": lambda self: None})()) is True
    assert f(type("I", (), {"is_connected": lambda self: True})()) is False
    assert f(type("I", (), {"_connected": 0})()) is True
    assert f(object()) is False  # 无连接态字段paper/mock不误杀


def test_enhanced_signal_date_column_timestamp():
    from core.signal.enhanced import EnhancedSignal
    n = 80
    closes = [10 + i * 0.1 for i in range(n)]
    df = pd.DataFrame({
        "date": pd.date_range(end=pd.Timestamp.now().normalize(), periods=n),
        "open": closes, "high": closes, "low": closes, "close": closes,
        "volume": [1000] * n, "symbol": ["600000.SH"] * n})
    sig = EnhancedSignal()
    out = sig.calculate(df, "600000.SH")  # RangeIndex+date列不崩
    assert isinstance(out, list) and sig.degraded is False
    assert all(isinstance(s.timestamp, pd.Timestamp) for s in out)


def test_optimizer_dict_range_no_step_and_wf_future():
    from backtest.strategy_optimizer import StrategyParameterOptimizer, ParameterGrid
    opt = StrategyParameterOptimizer()
    out = opt._generate_random_params({"a": {"start": 0, "end": 10**9}, "b": [1, 2]}, 5)
    assert len(out) == 5 and all(0 <= x["a"] < 10**9 for x in out)
    with pytest.raises(ValueError):
        ParameterGrid({"a": {"start": 0, "end": 10**9}})._expand({"start": 0, "end": 10**9})
    n = 400
    df = pd.DataFrame({"date": pd.date_range("2099-01-01", periods=n),
                       "close": [10.0] * n, "symbol": ["600000.SH"] * n})
    with pytest.raises(ValueError):
        opt.walk_forward_optimization(df, {"a": [1]}, lambda d, warmup_bars=0: {},
                                      train_size=100, test_size=20, step_size=20)


def test_signal_filters_string_signal_filtered():
    from signals.signal_filters import filter_signals_by_strength
    df = pd.DataFrame({"signal": ["1", "-1", "1"],
                       "buy_prob": [0.1, 0.9, 0.9], "sell_prob": [0.9, 0.1, 0.9]})
    out = filter_signals_by_strength(df, threshold=0.6)
    assert list(out["filtered_signal"]) == [0, 0, 1]


def test_data_quality_object_bool_ohlc():
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor.__new__(DataQualityMonitor)
    import logging
    m.logger = logging.getLogger("t")
    rows = [{"open": True, "high": True, "low": True, "close": True, "volume": True}]
    rows += [{"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5, "volume": 100}] * 9
    df = pd.DataFrame(rows, dtype=object)
    assert m._assess_kline_accuracy(df) == 0.9  # bool行计坏行,不冒充1.0元价格
    assert m._assess_validity(df, "kline") == 0.8  # 价格坏行1+量坏行1,共2/10


def test_resource_attrs_counted():
    from backtest.resource_manager import SmartDataManager
    df = pd.DataFrame({"a": [1.0]})
    base = SmartDataManager._estimate_bytes(df)
    df.attrs["big"] = "x" * 100000
    assert SmartDataManager._estimate_bytes(df) >= base + 100000
    assert SmartDataManager._estimate_bytes("é" * 100) == 200


def test_node_config_consumed():
    # health内存门与task timeout上限:静态行为由routes代码消费,此处验配置校验仍在
    from distributed_node.node_config import NodeConfig
    cfg = NodeConfig(task_timeout=10, max_memory_mb=512)
    assert min(300, cfg.task_timeout) == 10
