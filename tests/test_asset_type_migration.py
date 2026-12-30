"""Asset-type migration smoke test.

This file was a 0-byte placeholder (no tests collected). Replaced with
a real smoke test of the asset-type enums it was named for.
"""
from core.trading.account_models import InstitutionType, TradingInterfaceType


def test_asset_type_enums_exist():
    assert len(list(InstitutionType)) >= 1
    assert len(list(TradingInterfaceType)) >= 1
    # enum values are stable strings (persisted in account records)
    for member in list(InstitutionType) + list(TradingInterfaceType):
        assert isinstance(member.value, str) and member.value
