"""迭代200行为回归:衍生品账本/平仓豁免/乘数/SMTP/脱敏/复权/cron。"""
import math
from datetime import datetime

import pandas as pd
import pytest


def test_masking_compound_fields_and_strings():
    from core.services.data_masking_service import DataMaskingService
    svc = DataMaskingService()
    out = svc.mask_data(
        {"db_password": "s3cret", "author": "alice", "token_count": 3,
         "note": '{"password":"abc123"}',
         "hdr": "Authorization: Basic dXNlcjpwYXNz",
         "url": "https://x.test/cb#access_token=tok123"},
        ["password"])
    assert "s3cret" not in str(out)
    assert "abc123" not in str(out)
    assert "dXNlcjpwYXNz" not in str(out)
    assert "tok123" not in str(out)
    assert out["author"] == "alice"
    assert out["token_count"] == 3


def test_cron_full_range_dow_is_restricted_or():
    from core.services.cron_match import matches
    # dom=1 与 dow=0-6 双受限 -> 标准 cron OR, 任意日都应命中
    assert matches("0 0 1 * 0-6", datetime(2027, 1, 15, 0, 0))
    assert matches("0 0 * * *", datetime(2027, 1, 15, 0, 0))
    assert not matches("0 0 1 * *", datetime(2027, 1, 15, 0, 0))


def test_smtp_starttls_verified_context():
    import ssl
    from core.services.smtp_tls import starttls_verified

    class FakeServer:
        def __init__(self):
            self.ctx = None
        def starttls(self, context=None):
            self.ctx = context

    srv = FakeServer()
    starttls_verified(srv)
    assert isinstance(srv.ctx, ssl.SSLContext)
    assert srv.ctx.verify_mode == ssl.CERT_REQUIRED
    assert srv.ctx.check_hostname is True


def test_preprocessing_returns_use_adj_close():
    from data.data_preprocessing import _return_price_series
    df = pd.DataFrame({"close": [20, 20, 10, 10],
                       "adj_close": [10, 10, 10, 10]})
    series, basis = _return_price_series(df)
    assert list(series) == [10, 10, 10, 10]  # 除权日不造 -50%
    assert "adj" in str(basis)


def test_lot_size_prefix_codes():
    from core.cost_model import lot_for_code
    assert lot_for_code('600000') == (100, 100)   # 沪主板
    assert lot_for_code('000001') == (100, 100)   # 深主板
    assert lot_for_code('300001') == (100, 100)   # 创业板
    assert lot_for_code('688001') == (200, 1)     # 科创板最低200、1股递增
    assert lot_for_code('920799') == (100, 1)     # 北交所最低100、1股递增
    assert lot_for_code('430047') == (100, 1)
