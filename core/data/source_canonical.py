"""数据源溯源 canonical 归一：同一源短名/显示名/plugin_id 统一为 plugin_id。

存量 DB 短名行与全 id 行并存会因 data_source 在主键内产生重复行；
新写入与降级判定必须先归一。未知源原样返回（不编造映射）。
"""
_ALIASES = {
    "tongdaxin": "data_sources.stock.tongdaxin_plugin",
    "通达信": "data_sources.stock.tongdaxin_plugin",
    "通达信股票数据源": "data_sources.stock.tongdaxin_plugin",
    "akshare": "data_sources.stock.akshare_plugin",
    "eastmoney": "data_sources.stock.eastmoney_plugin",
    "东方财富": "data_sources.stock.eastmoney_plugin",
    "sina": "data_sources.stock.sina_plugin",
    "新浪": "data_sources.stock.sina_plugin",
    "baostock": "data_sources.stock.baostock_plugin",
    "yahoo": "examples.yahoo_finance_datasource",
    "Yahoo Finance": "examples.yahoo_finance_datasource",
    "yahoo_finance": "examples.yahoo_finance_datasource",
    "yahoo_finance_plugin": "examples.yahoo_finance_datasource",
    "yahoo_finance_datasource": "examples.yahoo_finance_datasource",
    "datasource.yahoo_finance": "examples.yahoo_finance_datasource",
    "examples.yahoo_finance_datasource": "examples.yahoo_finance_datasource",
    "data_sources.stock.yahoo_plugin": "examples.yahoo_finance_datasource",
    "level2": "data_sources.stock.level2_realtime_plugin",
    "tencent": "data_sources.stock.tencent_plugin",
    "腾讯": "data_sources.stock.tencent_plugin",
    "miniqmt": "data_sources.stock.miniqmt_plugin",
    "coinbase": "data_sources.crypto.coinbase_plugin",
    "huobi": "data_sources.crypto.huobi_plugin",
    "binance": "data_sources.crypto.binance_plugin",
    "okx": "data_sources.crypto.okx_plugin",
    "tushare": "data_sources.stock.tushare_plugin",
    "AKShare数据源插件": "data_sources.stock.akshare_plugin",
    "东方财富股票数据源插件": "data_sources.stock.eastmoney_plugin",
    "东方财富股票数据源": "data_sources.stock.eastmoney_plugin",
    "新浪股票数据源": "data_sources.stock.sina_plugin",
    "通达信股票数据源插件": "data_sources.stock.tongdaxin_plugin",
    "腾讯股票数据源": "data_sources.stock.tencent_plugin",
    # 真实 plugin_id/id 别名对齐既有 canonical(不改存量主键值)
    "data_sources.tongdaxin_plugin": "data_sources.stock.tongdaxin_plugin",
    "tongdaxin_stock_plugin": "data_sources.stock.tongdaxin_plugin",
    "data_sources.eastmoney_plugin": "data_sources.stock.eastmoney_plugin",
    "eastmoney_stock": "data_sources.stock.eastmoney_plugin",
    "data_sources.sina_plugin": "data_sources.stock.sina_plugin",
    "data_sources.tencent_plugin": "data_sources.stock.tencent_plugin",
    "tencent_stock_plugin": "data_sources.stock.tencent_plugin",
    "miniqmt_data_source": "data_sources.stock.miniqmt_plugin",
    "level2_realtime_plugin": "data_sources.stock.level2_realtime_plugin",
}


def canonical_source(name):
    if name is None:
        return name
    # NaN 制造伪源 'nan' 入库: fail-closed 返回 None
    try:
        if name != name:
            return None
    except Exception:
        pass
    if not name:
        return name
    s = str(name).strip()
    if s.lower() in ("nan", "none", "null", ""):
        return None
    return _ALIASES.get(s, _ALIASES.get(s.lower(), s))


def same_source(a, b):
    return bool(a and b) and canonical_source(a) == canonical_source(b)
