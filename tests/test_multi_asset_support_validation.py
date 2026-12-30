"""Multi-asset support smoke test.

Was a 0-byte placeholder. Now verifies the account model round-trips
the multi-asset fields (institution/interface types) it was named for.
"""
from datetime import datetime

from core.trading.account_models import (
    Account, AccountStatus, InstitutionType, TradingInterfaceType)


def test_account_multi_asset_fields_round_trip():
    account = Account(
        account_id="SMOKE001", account_name="smoke",
        account_type="stock", status=AccountStatus.ACTIVE,
        balance=1.0, available_balance=1.0, frozen_balance=0.0,
        market_value=0.0, total_assets=1.0, profit_loss=0.0,
        profit_loss_ratio=0.0, create_time=datetime.now(),
        update_time=datetime.now(),
        institution_type=InstitutionType.BROKER,
        trading_interface_type=TradingInterfaceType.XTP_PRO)
    restored = Account.from_dict(account.to_dict())
    assert restored.institution_type is InstitutionType.BROKER
    assert restored.trading_interface_type is TradingInterfaceType.XTP_PRO
