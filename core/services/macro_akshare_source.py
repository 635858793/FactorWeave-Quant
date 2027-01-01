# -*- coding: utf-8 -*-
"""AkShare 宏观数据源（中国）。

真实来源：AkShare 转发的东方财富宏观数据（国家统计局口径）。
只接已实测可用的指标：CPI / PPI / PMI / GDP / M2。
失业率接口实测超时，未接入（不编数据）。

PIT 说明：AkShare 不提供发布日期。release_date 为保守估计
（参考期结束 + 滞后天数，滞后取比统计局实际发布更晚的值，
宁可晚可用、不可未来泄漏），并以 release_date_estimated=True 明示。
初次回填拿到的是最新修订值，历史 vintage 需靠后续抓取的
revision 记录逐步积累（见 MacroEconomicDataManager._save_indicators_to_db）。
"""
import calendar
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List

from loguru import logger

# indicator_type -> (akshare函数, 值列, 单位, 频率, 发布滞后天数(保守), 中文名, 分类)
INDICATOR_SPECS: Dict[str, Dict[str, Any]] = {
    "cpi": dict(func="macro_china_cpi", column="全国-同比增长", unit="%",
                frequency="monthly", release_lag_days=15,
                name="居民消费价格指数同比", category="CPI"),
    "ppi": dict(func="macro_china_ppi", column="当月同比增长", unit="%",
                frequency="monthly", release_lag_days=15,
                name="工业生产者出厂价格指数同比", category="PPI"),
    "pmi": dict(func="macro_china_pmi", column="制造业-指数", unit="指数",
                frequency="monthly", release_lag_days=5,
                name="制造业采购经理指数", category="PMI"),
    "gdp": dict(func="macro_china_gdp", column="国内生产总值-同比增长", unit="%",
                frequency="quarterly", release_lag_days=25,
                name="国内生产总值累计同比", category="GDP"),
    "money_supply": dict(func="macro_china_money_supply_em",
                         column="货币和准货币(M2)-同比增长", unit="%",
                         frequency="monthly", release_lag_days=20,
                         name="M2货币供应量同比", category="货币供应量"),
}

SUPPORTED_INDICATORS = tuple(INDICATOR_SPECS.keys())


def _parse_period(raw: str, frequency: str):
    """周期格式须与spec频率一致:monthly只认月份串,quarterly只认季度串,
    串台/越界月份季度抛错,不猜。"""
    raw = str(raw).strip()
    if frequency == "monthly":
        m = re.fullmatch(r"(\d{4})年(\d{1,2})月份", raw)
        if not m:
            raise ValueError(f"月度指标周期格式不符: {raw!r}")
        year, month = int(m.group(1)), int(m.group(2))
        if not 1 <= month <= 12:
            raise ValueError(f"月份越界: {raw!r}")
        last_day = calendar.monthrange(year, month)[1]
        return f"{year:04d}-{month:02d}", date(year, month, last_day)
    if frequency == "quarterly":
        m = re.fullmatch(r"(\d{4})年第(?:(\d+)-)?(\d)季度", raw)
        if not m:
            raise ValueError(f"季度指标周期格式不符: {raw!r}")
        year, quarter = int(m.group(1)), int(m.group(3))
        if m.group(2) and int(m.group(2)) != 1:
            raise ValueError(f"累计季度起始须为1: {raw!r}")
        if not 1 <= quarter <= 4:
            raise ValueError(f"季度越界: {raw!r}")
        month = quarter * 3
        last_day = calendar.monthrange(year, month)[1]
        return f"{year:04d}-Q{quarter}", date(year, month, last_day)
    raise ValueError(f"未知宏观频率: {frequency!r}")

_VALUE_RANGES = {"pmi": (0.0, 100.0), "cpi": (-50.0, 100.0),
                 "ppi": (-50.0, 100.0), "gdp": (-50.0, 100.0),
                 "money_supply": (-50.0, 100.0)}

def fetch_macro_records(indicator_type: str, country: str = "CN") -> List[Dict[str, Any]]:
    """抓取单个指标的全部历史记录（升序）。源不可用时抛 RuntimeError，不编数据。"""
    if country != "CN":
        raise ValueError(f"AkShare 宏观源仅支持 CN，不支持 {country}（未接入，不编数据）")
    spec = INDICATOR_SPECS.get(indicator_type)
    if spec is None:
        raise ValueError(
            f"AkShare 宏观源未接入指标 {indicator_type}，已接入: {list(INDICATOR_SPECS)}")
    try:
        import akshare as ak
    except ImportError as e:
        raise RuntimeError(f"akshare 未安装，宏观源不可用: {e}") from e
    func = getattr(ak, spec["func"], None)
    if func is None:
        raise RuntimeError(f"akshare 无接口 {spec['func']}，宏观源不可用")
    try:
        df = func()
    except Exception as e:
        raise RuntimeError(f"AkShare 宏观接口 {spec['func']} 抓取失败: {e}") from e
    if df is None or len(df) == 0:
        raise RuntimeError(f"AkShare 宏观接口 {spec['func']} 返回空数据")
    period_col = df.columns[0]
    if spec["column"] not in df.columns:
        raise RuntimeError(
            f"AkShare 宏观接口 {spec['func']} 列结构变化，缺 {spec['column']}，现有 {list(df.columns)}")

    records: List[Dict[str, Any]] = []
    _by_period = {}
    _bad = []
    _lo, _hi = _VALUE_RANGES.get(indicator_type, (-1e9, 1e9))
    for _, row in df.iterrows():
        value = row[spec["column"]]
        if value is None or isinstance(value, bool):
            _bad.append(f"{row[period_col]!r}:值缺失/bool")
            continue
        try:
            period, period_end = _parse_period(row[period_col], spec["frequency"])
            numeric = float(value)
            import math as _m
            if not _m.isfinite(numeric):
                raise ValueError("值非有限")
            if not _lo <= numeric <= _hi:
                raise ValueError(f"值超指标值域[{_lo},{_hi}]: {numeric}")
        except (ValueError, TypeError) as e:
            _bad.append(f"{row[period_col]!r}:{e}")
            continue
        if period_end > date.today():
            continue  # 未结束周期不入(非坏数据)
        if period in _by_period:
            if _by_period[period]["value"] != numeric:
                _bad.append(f"{period}:同周期冲突值 {_by_period[period]['value']} vs {numeric}")
            continue  # 完全重复去重,冲突已记incomplete不keep-last静默
        release_date = period_end + timedelta(days=spec["release_lag_days"])
        _by_period[period] = {
            "indicator_type": indicator_type,
            "country": country,
            "value": numeric,
            "period": period,
            "period_end": period_end.isoformat(),
            "frequency": spec["frequency"],
            "unit": spec["unit"],
            "source": "akshare:eastmoney",
            "release_date": datetime(release_date.year, release_date.month, release_date.day),
            "release_date_estimated": True,
            "revision": 0,
            "is_preliminary": False,
            "is_revised": False,
            "confidence_level": 0.9,
            "indicator_code": f"CN_{indicator_type.upper()}",
            "indicator_name": spec["name"],
            "data_date": period_end.isoformat(),
            "category": spec["category"],
            "data_source": "akshare:eastmoney",
        }
    if _bad:
        raise RuntimeError(
            f"AkShare 宏观 {indicator_type} 数据incomplete拒绝部分冒充完整: "
            f"{len(_bad)}行坏/冲突 { _bad[:5] }")
    records=list(_by_period.values())
    records.sort(key=lambda r: r["period_end"])
    logger.info(f"AkShare 宏观 {indicator_type} 抓取 {len(records)} 条"
                f"（{records[0]['period']} ~ {records[-1]['period']}）" if records
                else f"AkShare 宏观 {indicator_type} 无有效记录")
    return records


class AkShareMacroSource:
    """适配 MacroEconomicDataManager 插件接口的 AkShare 宏观源。"""

    plugin_id = "akshare_macro"

    async def get_economic_indicator(self, indicator_type: str, country: str,
                                     start_date=None, end_date=None,
                                     frequency: str = None) -> List[Dict[str, Any]]:
        # AkShare 接口返回全历史，日期过滤由管理器按 period_end/as_of 做
        return fetch_macro_records(indicator_type, country)
