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
    """'2026年11月份' -> ('2026-11', date(2026,11,30))；
    '2026年第1-3季度'/'2026年第1季度' -> ('2026-Q3', date(2026,9,30))"""
    raw = str(raw).strip()
    m = re.match(r"(\d{4})年(\d{1,2})月份", raw)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        last_day = calendar.monthrange(year, month)[1]
        return f"{year:04d}-{month:02d}", date(year, month, last_day)
    m = re.match(r"(\d{4})年第(?:\d+-)?(\d)季度", raw)
    if m:
        year, quarter = int(m.group(1)), int(m.group(2))
        month = quarter * 3
        last_day = calendar.monthrange(year, month)[1]
        return f"{year:04d}-Q{quarter}", date(year, month, last_day)
    raise ValueError(f"无法解析宏观数据周期: {raw!r}")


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
    _by_period={}
    for _, row in df.iterrows():
        value = row[spec["column"]]
        if value is None or isinstance(value,bool):
            continue
        try:
            period, period_end = _parse_period(row[period_col], spec["frequency"])
            numeric = float(value)
            import math as _m
            if not _m.isfinite(numeric) or period_end > date.today():
                continue
        except (ValueError, TypeError) as e:
            logger.warning(f"跳过无法解析的宏观记录 {row[period_col]!r}: {e}")
            continue
        release_date = period_end + timedelta(days=spec["release_lag_days"])
        _by_period[period] = {
            # 管理器字段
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
            "confidence_level": 0.9,  # 发布日为保守估计，非官方发布日
            # model_converters 校验字段
            "indicator_code": f"CN_{indicator_type.upper()}",
            "indicator_name": spec["name"],
            "data_date": period_end.isoformat(),
            "category": spec["category"],
            "data_source": "akshare:eastmoney",
        }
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
