#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Eastmoney Unified Data Plugin
东方财富统一数据源插件

整合东方财富的所有数据类型，包括：
- 实时行情数据 (Level-2, Tick, 订单簿)
- 历史K线数据
- 基本面数据 (财务报表、公司公告、分析师评级)
- 宏观经济数据
- 资金流向数据

通过data_type参数统一获取不同类型的数据，简化插件管理。

作者: FactorWeave-Quant Team
版本: 1.0.0
日期: 2024
"""

import requests
import json
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional, Union
import pandas as pd

def _empty_marked(reason="empty"):
    _d=pd.DataFrame(); _d.attrs["error"]=reason; _d.attrs["degraded"]=True; return _d
from loguru import logger

from core.data_source_extensions import IDataSourcePlugin, PluginInfo, HealthCheckResult, ConnectionInfo
from core.plugin_types import AssetType, DataType, PluginType
from core.tet_data_pipeline import StandardQuery, StandardData
from plugins.http_response_cap import response_json_capped

logger = logger.bind(module=__name__)


class EastmoneyUnifiedPlugin(IDataSourcePlugin):
    """
    东方财富统一数据源插件
    支持通过data_type参数获取不同类型的数据
    """

    def __init__(self, plugin_id: str = "eastmoney_unified"):
        self.plugin_id = plugin_id
        self.logger = logger.bind(plugin_id=self.plugin_id)

        self._is_connected = False
        self._disconnected = False  # 显式断开墓碑,健康检查不得自动复活
        self._probe_ok_at = None
        self.last_error = None
        self.last_partial = False
        self._last_activity = None
        self.session = requests.Session()

        # 设置通用请求头
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Referer': 'https://www.eastmoney.com/',
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'
        })

        # 统一的API端点配置
        self.api_endpoints = {
            # 实时行情相关
            'realtime_quotes': 'https://push2.eastmoney.com/api/qt/ulist.np/get',
            'level2_data': 'https://push2.eastmoney.com/api/qt/stock/details/get',
            'tick_data': 'https://push2.eastmoney.com/api/qt/stock/fflow/kline/get',

            # 历史数据相关
            'kline_data': 'https://push2his.eastmoney.com/api/qt/stock/kline/get',
            'stock_list': 'https://push2.eastmoney.com/api/qt/clist/get',

            # 基本面数据相关
            'financial_statements': 'https://emweb.securities.eastmoney.com/PC_HSF10/BusinessAnalysis/PageAjax',
            'company_announcements': 'https://np-anotice-stock.eastmoney.com/api/security/ann',
            'analyst_ratings': 'https://reportapi.eastmoney.com/report/list',

            # 宏观数据相关
            'macro_data': 'https://datacenter-web.eastmoney.com/api/data/v1/get',

            # 资金流向相关
            'money_flow': 'https://push2.eastmoney.com/api/qt/stock/fflow/daykline/get'
        }

        # WebSocket连接配置
        self.websocket_url = "wss://wss.eastmoney.com/websocket"
        self.websocket_connection = None

        self.logger.info(f"{self.plugin_id} 统一插件初始化完成。")

    @property
    def plugin_info(self) -> PluginInfo:
        return PluginInfo(
            id=self.plugin_id,
            name="Eastmoney Unified Data Plugin",
            description="东方财富统一数据源插件，支持所有数据类型",
            version="1.0.0",
            author="FactorWeave-Quant Team",
            supported_asset_types=[AssetType.STOCK_A, AssetType.FUND, AssetType.BOND, AssetType.INDEX],
            supported_data_types=[
                DataType.REAL_TIME_QUOTE, DataType.LEVEL2_DATA, DataType.TICK_DATA,
                DataType.HISTORICAL_KLINE, DataType.ASSET_LIST,
                DataType.FINANCIAL_STATEMENT
            ],
            capabilities={
                'features': [
                    'realtime_data', 'historical_data', 'fundamental_data'
                ]
            }
        )

    def connect(self, **kwargs) -> bool:
        self._disconnected = False
        self.logger.info(f"尝试连接到 {self.plugin_id} 统一数据服务...")

        try:
            # R248: 原实现仅验证官网首页（首页可达 ≠ 数据接口可用，与 R247 验证标准不一致）。
            # 改为验证真实行情数据接口（ulist.np/get 返回 600000 实时行情）。
            test_url = self.api_endpoints['realtime_quotes']
            params = {'secids': '1.600000', 'fields': 'f2,f3,f4,f12', 'fltt': '2'}
            response = self.session.get(test_url, params=params, timeout=10, stream=True, allow_redirects=False)

            if response.status_code == 200:
                try:
                    payload = response_json_capped(response)
                    _diff=((payload.get('data') or {}).get('diff') or []) if isinstance(payload,dict) else []
                    _row=_diff[0] if _diff and isinstance(_diff[0],dict) else {}
                    try: _f2=float('nan') if isinstance(_row.get('f2'),bool) else float(_row.get('f2'))
                    except (TypeError,ValueError): _f2=float('nan')
                    if str(_row.get('f12'))=='600000' and _f2==_f2 and abs(_f2)!=float('inf') and _f2>0:
                        self._is_connected = True
                        self._probe_ok_at = datetime.now()
                        self._last_activity = self._probe_ok_at
                        self.logger.info(f"成功连接到 {self.plugin_id} 统一数据服务。")
                        return True
                except ValueError:
                    pass
                self.logger.error("数据接口响应格式异常")
                return False
            else:
                self.logger.error(f"连接测试失败: HTTP {response.status_code}")
                return False

        except Exception as e:
            self.logger.error(f"连接失败: {e}")
            return False

    def disconnect(self) -> bool:
        self.logger.info(f"尝试断开 {self.plugin_id} 统一数据服务...")

        if self.websocket_connection:
            try:
                self.websocket_connection.close()
                self.websocket_connection = None
            except Exception as e:
                self.logger.warning(f"关闭WebSocket连接失败: {e}"); return False

        self.session.close()
        self.session = requests.Session()
        self._is_connected = False
        self._disconnected = True
        self.logger.info(f"已从 {self.plugin_id} 统一数据服务断开。")
        return True

    def is_connected(self) -> bool:
        if not self._is_connected:
            return False
        from core.cache_freshness import is_fresh_dt
        return is_fresh_dt(getattr(self, '_probe_ok_at', None), 300)

    def get_connection_info(self) -> ConnectionInfo:
        return ConnectionInfo(
            is_connected=self.is_connected(),
            connection_time=getattr(self, '_probe_ok_at', None),
            last_activity=getattr(self, '_last_activity', None),
            connection_params={'base_url': 'https://www.eastmoney.com'},
            error_message=None if self._is_connected else '未连接'
        )

    def health_check(self) -> HealthCheckResult:
        try:
            if getattr(self,'_disconnected',False):
                return HealthCheckResult(is_healthy=False, message="已显式断开,不自动复活")
            if not self._is_connected:
                self.connect()

            # R283: 健康检查升级为数据级验证。原实现仅验证 www.eastmoney.com 首页可达，
            # 数据接口挂了也返回 is_healthy=True → 熔断计数被健康检查持续清零、
            # 不可用数据源永远无法被熔断。复用 connect 的真实行情接口探测
            # （ulist.np/get 返回 600000 实时行情），数据接口不可达视为不健康。
            test_url = self.api_endpoints['realtime_quotes']
            params = {'secids': '1.600000', 'fields': 'f2,f3,f4,f12', 'fltt': '2'}
            response = self.session.get(test_url, params=params, timeout=5, stream=True, allow_redirects=False)

            if response.status_code == 200:
                try:
                    payload = response_json_capped(response)
                    _diff=((payload.get('data') or {}).get('diff') or []) if isinstance(payload,dict) else []
                    _row=_diff[0] if _diff and isinstance(_diff[0],dict) else {}
                    try: _f2=float('nan') if isinstance(_row.get('f2'),bool) else float(_row.get('f2'))
                    except (TypeError,ValueError): _f2=float('nan')
                    if str(_row.get('f12'))=='600000' and _f2==_f2 and abs(_f2)!=float('inf') and _f2>0:
                        self._is_connected = True
                        self._probe_ok_at = datetime.now()
                        self._last_activity = self._probe_ok_at
                        return HealthCheckResult(is_healthy=True, message="连接正常")
                except ValueError:
                    pass
                return HealthCheckResult(is_healthy=False, message="数据接口响应格式异常")
            return HealthCheckResult(is_healthy=False, message=f"HTTP错误: {response.status_code}")

        except Exception as e:
            return HealthCheckResult(is_healthy=False, message=f"健康检查失败: {e}")

    def get_data(self, query: StandardQuery) -> Union[List[Dict], pd.DataFrame, None]:
        """
        统一数据获取接口
        根据data_type参数调用相应的数据获取方法
        """
        self.logger.info(f"通过统一接口获取数据: {query.symbol} - {query.data_type.value}")

        try:
            if getattr(self,'_disconnected',False):
                self.last_error='disconnected'; return _empty_marked('disconnected')
            if not self._is_connected:
                self.connect()

            if query.data_type == DataType.REAL_TIME_QUOTE:
                return self._get_realtime_quotes([query.symbol], query.asset_type)

            elif query.data_type == DataType.LEVEL2_DATA:
                return self._get_level2_data([query.symbol], query.asset_type)

            elif query.data_type == DataType.TICK_DATA:
                return self._get_tick_data(query.symbol, query.start_date, query.end_date, query.asset_type)

            elif query.data_type == DataType.ORDER_BOOK:
                return self._get_order_book_data([query.symbol], query.asset_type)

            elif query.data_type == DataType.HISTORICAL_KLINE:
                return self._get_kline_data(query.symbol, query.extra_params.get('period', 'daily'), query.start_date, query.end_date, query.asset_type)

            elif query.data_type == DataType.ASSET_LIST:
                return self._get_stock_list(query.asset_type)

            elif query.data_type == DataType.FINANCIAL_STATEMENT:
                return self._get_financial_statements(query.symbol, query.extra_params.get('report_type', 'income_statement'), query.extra_params.get('periods', 4), query.asset_type)

            elif query.data_type == DataType.ANNOUNCEMENT:
                return self._get_company_announcements(query.symbol, query.extra_params.get('announcement_type'), query.start_date, query.end_date)

            elif query.data_type == DataType.ANALYST_RATING:
                return self._get_analyst_ratings(query.symbol, query.start_date, query.end_date)

            elif query.data_type == DataType.MACRO_ECONOMIC:
                return self._get_macro_data(query.extra_params.get('indicator_id'), query.extra_params.get('country', 'CN'), query.start_date, query.end_date)

            elif query.data_type == DataType.FUND_FLOW:
                return self._get_money_flow_data(query.symbol, query.start_date, query.end_date, query.asset_type)

            else:
                self.last_error=f'not_implemented:{query.data_type}'
                self.logger.warning(f"不支持的数据类型: {query.data_type}")
                return _empty_marked(self.last_error)

        except Exception as e:
            self.last_error=str(e)
            self.logger.error(f"获取数据失败: {e}")
            return _empty_marked(str(e))

    def get_real_time_quotes(self, symbols: List[str]) -> pd.DataFrame:
        return self._get_realtime_quotes(symbols, AssetType.STOCK_A)

    def get_asset_list(self, asset_type: AssetType) -> List[Dict]:
        return self._get_stock_list(asset_type)

    def get_kdata(self, symbol: str, period: str, start_date: datetime, end_date: datetime, asset_type: AssetType) -> pd.DataFrame:
        return self._get_kline_data(symbol, period, start_date, end_date, asset_type)

    # 实时数据获取方法
    def _get_realtime_quotes(self, symbols: List[str], asset_type: AssetType) -> pd.DataFrame:
        """获取实时行情数据"""
        try:
            if isinstance(symbols,(str,bytes)) or not isinstance(symbols,(list,tuple)) or not symbols or len(symbols)>500:
                self.last_error='symbols须1..500列表'; return _empty_marked(self.last_error)
            symbols=list(dict.fromkeys(symbols))
            symbols_str = ','.join([self._format_symbol(symbol, asset_type) for symbol in symbols])
            params = {
                'fltt': '2',
                'invt': '2',
                'fields': 'f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13,f14,f15,f16,f17,f18,f124',
                'secids': symbols_str
            }
            response = self.session.get(self.api_endpoints['realtime_quotes'], params=params, timeout=10, stream=True, allow_redirects=False)
            if response.status_code == 200:
                data = response_json_capped(response)
                if data and 'data' in data and 'diff' in data['data']:
                    return self._parse_realtime_quotes(data['data']['diff'], symbols, asset_type)
            self.last_error=f'http_{response.status_code}'
        except Exception as e:
            self.last_error=str(e); self.logger.error(f"获取实时行情失败: {e}")
        return _empty_marked(getattr(self,'last_error',None) or 'empty')

    def _get_level2_data(self, symbols: List[str], asset_type: AssetType) -> List[Dict]:
        """获取Level-2数据"""
        level2_data = []
        if isinstance(symbols, (str, bytes)) or not isinstance(symbols, (list, tuple)) or not symbols or len(symbols) > 500:
            self.last_error = 'symbols须1..500列表'; return []
        for symbol in symbols:
            try:
                params = {
                    'secid': self._format_symbol(symbol, asset_type),
                    'fields1': 'f1,f2,f3,f4,f57,f58,f124',
                    'fields2': ','.join(f'f{i}' for i in list(range(51,56))+list(range(61,66))+list(range(71,76))+list(range(81,86)))
                }

                response = self.session.get(self.api_endpoints['level2_data'], params=params, timeout=10, stream=True, allow_redirects=False)

                if response.status_code == 200:
                    data = response_json_capped(response)
                    if data and 'data' in data:
                        level2_item = self._parse_level2_data(data['data'], symbol)
                        if level2_item:
                            level2_data.append(level2_item)

            except Exception as e:
                self.logger.error(f"获取Level-2数据失败 {symbol}: {e}")

        return level2_data

    def _get_tick_data(self, symbol: str, start_date: datetime, end_date: datetime, asset_type: AssetType) -> List[Dict]:
        """获取Tick数据"""
        try:
            params = {
                'secid': self._format_symbol(symbol, asset_type),
                'fields1': 'f1,f2,f3,f7',
                'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58',
                'lmt': '1000'  # 限制返回数量
            }

            response = self.session.get(self.api_endpoints['tick_data'], params=params, timeout=15, stream=True, allow_redirects=False)

            if response.status_code == 200:
                data = response_json_capped(response)
                if isinstance(data, dict) and isinstance(data.get('data'), dict):
                    return self._parse_tick_data(data['data'], symbol, start_date, end_date)
                self.last_error = 'tick_payload_invalid'
            else:
                self.last_error = f'http_{response.status_code}'
        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取Tick数据失败 {symbol}: {e}")
        return []

    # 基本面数据获取方法
    def _get_financial_statements(self, symbol: str, report_type: str, periods: int, asset_type: AssetType) -> List[Dict]:
        """财务主要指标(东财 datacenter RPT_F10_FINANCE_MAINFINADATA)。

        R5 实测: 原 BusinessAnalysis/PageAjax 无 'data' 键且无 NOTICE_DATE,
        本路径恒返回[]。datacenter 接口真实返回 REPORT_DATE+NOTICE_DATE
        (2026-12-29 以 600519.SH 实测字段存在), 公告日透传供 PIT 使用。
        """
        try:
            if report_type not in ('income_statement','balance_sheet','cash_flow'):
                self.last_error=f'unknown_report_type:{report_type}'; return []
            if isinstance(periods,bool) or not isinstance(periods,int) or not (1<=periods<=40):
                self.last_error='periods须1..40整数'; return []
            from core.symbol_identity import a_share_market_code
            market, code = a_share_market_code(symbol)
            if market is None:
                self.last_error=f'invalid_symbol:{symbol}'; return []
            params = {
                'type': 'RPT_F10_FINANCE_MAINFINADATA',
                'sty': 'APP_F10_MAINFINADATA',
                'quoteColumns': '',
                'filter': f'(SECUCODE="{code}.{market}")',
                'p': '1', 'ps': str(max(int(periods), 1)),
                'sr': '-1', 'st': 'REPORT_DATE',
                'source': 'HSF10', 'client': 'PC',
            }
            response = self.session.get(
                'https://datacenter.eastmoney.com/securities/api/data/get',
                params=params, timeout=15, stream=True, allow_redirects=False)
            if response.status_code == 200:
                _payload = response_json_capped(response)
                rows = ((_payload.get('result') or {}).get('data') or []) if isinstance(_payload, dict) else []
                if isinstance(rows, list) and len(rows) > periods:
                    self.last_partial = True
                    rows = rows[:periods]
                    _out = self._parse_financial_data(rows, symbol, report_type)
                    for _r in _out:
                        _r['partial'] = True; _r['degraded'] = True; _r['truncated'] = True
                    return _out
                if rows:
                    return self._parse_financial_data(rows, symbol, report_type)
        except Exception as e:
            self.logger.error(f"获取财务报表失败 {symbol}: {e}")
        return []

    # 工具方法
    def _format_symbol(self, symbol: str, asset_type: AssetType) -> str:
        """格式化为东财 secid:身份门校验,禁止猜市场/默认沪市/保留后缀。"""
        from core.symbol_identity import a_share_market_code, parse_symbol
        _mkt, _code = a_share_market_code(symbol)
        if _mkt is None:
            # 指数等代码段与市场不一致但后缀明确时按后缀(000001.SH 上证指数)
            _pm, _pc = parse_symbol(symbol)
            if asset_type == AssetType.INDEX and _pm in ('SH','SZ','BJ') and len(_pc)==6 and _pc.isdigit():
                _mkt, _code = _pm, _pc
            else:
                raise ValueError(f'东财标的身份无效拒绝猜市场: {symbol!r}')
        return f"{ {'SH':'1','SZ':'0','BJ':'2'}[_mkt] }.{_code}"

    def _parse_realtime_quotes(self, raw_data: List[Dict], requested=None, asset_type=None) -> pd.DataFrame:
        """解析实时行情:身份/市场互核,坏价坏量剔除,缺失/额外标partial。"""
        from core.symbol_identity import a_share_market_code, symbols_match
        quotes=[]; _bad=0; _seen=set()
        if isinstance(raw_data, list) and len(raw_data) > 5000:
            _bad += len(raw_data) - 5000; raw_data = raw_data[:5000]
        _mkt_id={'1':'SH','0':'SZ','2':'BJ'}
        for item in raw_data or []:
            if not isinstance(item,dict): _bad+=1; continue
            _code=str(item.get('f12') or '').strip()
            _fm=_mkt_id.get(str(item.get('f13')).strip()) if item.get('f13') is not None else None
            _mkt,_bare=a_share_market_code(_code)
            if _mkt is None or (_fm and _fm!=_mkt):
                _bad+=1; continue
            _sym=f"{_bare}.{_mkt}"
            if requested and not any(symbols_match(_sym,r) for r in requested):
                _bad+=1; continue
            _price=self._safe_float(item.get('f2')); _vol=self._safe_float(item.get('f5')); _amt=self._safe_float(item.get('f6'))
            if _price is None or _price<=0 or (_vol is not None and _vol<0) or (_amt is not None and _amt<0):
                _bad+=1; continue
            _ts=item.get('f124')
            _stale=True
            if _ts is not None:
                try:
                    _t=float(_ts)
                    import time as _time
                    _stale=not (0 <= _time.time()-_t < 86400)
                    if _t> _time.time()+3600: _bad+=1; continue
                except (TypeError,ValueError): _ts=None
            _seen.add(_bare)
            quotes.append({'symbol':_sym,'code':_bare,'market':_mkt,'name':item.get('f14',''),
                'price':_price,'change':self._safe_float(item.get('f4')),'pct_change':self._safe_float(item.get('f3')),
                'volume':_vol,'amount':_amt,'high':self._safe_float(item.get('f15')),'low':self._safe_float(item.get('f16')),
                'open':self._safe_float(item.get('f17')),'pre_close':self._safe_float(item.get('f18')),
                'timestamp':_ts,'received_at':datetime.now().isoformat(),'stale_unknown':_stale,'source':self.plugin_id})
        df=pd.DataFrame(quotes)
        _missing=[]
        if requested:
            for r in requested:
                _m,_c=a_share_market_code(r)
                if _c not in _seen: _missing.append(str(r))
        if _bad or _missing:
            df.attrs['partial']=True; df.attrs['degraded']=True
            df.attrs['bad_rows']=_bad; df.attrs['missing_symbols']=_missing
            self.last_partial=True
        if df.empty:
            df.attrs['error']='no_valid_quotes'; df.attrs['degraded']=True
        return df

    def _parse_level2_data(self, raw_data: Dict, symbol: str) -> Optional[Dict]:
        """解析Level-2:身份别名互核/零价交叉乱序/时间戳校验,全空拒绝。"""
        if not isinstance(raw_data, dict) or not raw_data:
            self.last_error = 'level2_empty'; return None
        from core.symbol_identity import a_share_market_code, symbols_match
        _mkt, _code = a_share_market_code(symbol)
        if _mkt is None:
            self.last_error = f'invalid_symbol:{symbol}'; return None
        _expected = f'{_code}.{_mkt}'
        for _k in ('f57', 'code', 'symbol', 'SECUCODE', 'SECURITY_CODE', 'stock_code', 'ts_code'):
            _v = raw_data.get(_k)
            if _v is not None and str(_v).strip() not in ('', '-'):
                if not symbols_match(str(_v).strip(), _expected):
                    self.last_error = f'level2_identity_conflict:{_k}={_v!r}!={_expected}'
                    return None
        def _levels(f_start, alias):
            _vals = [self._safe_float(raw_data.get(f'f{f_start+i}')) for i in range(5)]
            _alias = raw_data.get(alias)
            if _alias is not None:
                if not isinstance(_alias, (list, tuple)) or len(_alias) > 5:
                    raise ValueError(f'level2_alias_invalid:{alias}')
                _av = [self._safe_float(x) for x in _alias] + [None] * (5 - len(_alias))
                for _x, _y in zip(_vals, _av):
                    if _x is not None and _y is not None and _x != _y:
                        raise ValueError(f'level2_alias_conflict:{alias}')
                _vals = [_x if _x is not None else _y for _x, _y in zip(_vals, _av)]
            return _vals
        try:
            _bids = _levels(51, 'bid_prices'); _bidv = _levels(61, 'bid_volumes')
            _asks = _levels(71, 'ask_prices'); _askv = _levels(81, 'ask_volumes')
        except ValueError as e:
            self.last_error = str(e); return None
        if any(v is not None and v < 0 for v in _bids + _bidv + _asks + _askv):
            self.last_error = 'level2_negative_value'; return None
        # 零价=空档位归一None;零价带量=坏盘口拒绝
        for _prices, _vols in ((_bids, _bidv), (_asks, _askv)):
            for _i in range(5):
                if _prices[_i] == 0:
                    if _vols[_i]:
                        self.last_error = 'level2_zero_price_with_volume'; return None
                    _prices[_i] = None
                if _prices[_i] is None and _vols[_i]:
                    self.last_error = 'level2_volume_without_price'; return None
        if all(v is None for v in _bids + _asks):
            self.last_error = 'level2_empty_book'; return None
        _bid_seq = [v for v in _bids if v is not None]
        _ask_seq = [v for v in _asks if v is not None]
        if _bid_seq != sorted(_bid_seq, reverse=True) or _ask_seq != sorted(_ask_seq):
            self.last_error = 'level2_price_order_invalid'; return None
        if _bid_seq and _ask_seq and _bid_seq[0] >= _ask_seq[0]:
            self.last_error = 'level2_crossed_book'; return None
        _ts = raw_data.get('f124', raw_data.get('timestamp'))
        _ts_alias = raw_data.get('timestamp')
        if raw_data.get('f124') is not None and _ts_alias is not None and str(raw_data['f124']) != str(_ts_alias):
            self.last_error = 'level2_timestamp_alias_conflict'; return None
        _stale_unknown = True; _ts_bad = False
        if _ts is not None:
            try:
                import time as _time, math as _m
                _tf = float(_ts)
                if isinstance(_ts, bool) or not _m.isfinite(_tf) or _tf <= 0 or _tf > _time.time() + 300:
                    _ts_bad = True
                else:
                    _stale_unknown = False
            except (TypeError, ValueError):
                _ts_bad = True
        _partial = any(v is None for v in _bids + _bidv + _asks + _askv) or _ts_bad or _stale_unknown
        if _partial:
            self.last_partial = True
        return {
            'symbol': _expected,
            'partial': _partial, 'degraded': _partial,
            'timestamp': _ts if not _ts_bad else None,
            'received_at': datetime.now().isoformat(),
            'stale_unknown': _stale_unknown,
            'bid_prices': _bids, 'bid_volumes': _bidv,
            'ask_prices': _asks, 'ask_volumes': _askv,
            'source': self.plugin_id
        }

    def _parse_tick_data(self, raw_data: Dict, symbol: str, start_date: datetime, end_date: datetime) -> List[Dict]:
        """解析Tick:身份/价格量额非负有限/方向/时间单调重复校验,坏行计数披露。"""
        from core.symbol_identity import a_share_market_code, symbols_match
        _mkt, _code = a_share_market_code(symbol)
        if _mkt is None or not isinstance(raw_data, dict):
            self.last_error = f'invalid_symbol_or_payload:{symbol}'; return []
        _expected = f'{_code}.{_mkt}'
        for _k in ('code', 'f57', 'symbol', 'SECUCODE', 'SECURITY_CODE'):
            _v = raw_data.get(_k)
            if _v is not None and str(_v).strip() not in ('', '-'):
                if not symbols_match(str(_v).strip(), _expected):
                    self.last_error = f'tick_identity_conflict:{_k}={_v!r}'
                    return []
        _klines = raw_data.get('klines')
        if not isinstance(_klines, list):
            self.last_error = 'tick_missing_klines'; return []
        _bad = 0
        if len(_klines) > 1000:
            _bad += len(_klines) - 1000; _klines = _klines[:1000]
        ticks = []; _seen = set(); _prev = None; _now = datetime.now()
        for kline in _klines:
            parts = str(kline).split(',')
            if len(parts) < 5:
                _bad += 1; continue
            _dt = None
            for _fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S'):
                try:
                    _dt = datetime.strptime(parts[0].strip(), _fmt); break
                except ValueError:
                    pass
            if _dt is None or _dt > _now + timedelta(minutes=5):
                _bad += 1; continue
            if start_date and _dt < start_date:
                continue
            if end_date and _dt > end_date:
                continue
            if _dt in _seen or (_prev is not None and _dt < _prev):
                _bad += 1; continue
            _price = self._safe_float(parts[1])
            _vol = self._safe_float(parts[2])
            _amt = self._safe_float(parts[3])
            _dir = self._safe_float(parts[4])
            if (_price is None or _price <= 0 or _vol is None or _vol < 0
                    or _amt is None or _amt < 0 or _dir is None):
                _bad += 1; continue
            _seen.add(_dt); _prev = _dt
            ticks.append({
                'symbol': _expected, 'timestamp': _dt.isoformat(),
                'price': _price, 'volume': _vol, 'amount': _amt,
                'type': 'buy' if _dir > 0 else ('sell' if _dir < 0 else 'unknown'),
                'source': self.plugin_id})
        if _bad:
            self.last_partial = True
            self.last_error = f'tick_bad_rows:{_bad}'
            for _t in ticks:
                _t['partial'] = True; _t['degraded'] = True; _t['bad_rows'] = _bad
        if not ticks:
            self.last_error = getattr(self, 'last_error', None) or 'no_valid_ticks'
        return ticks

    def _parse_financial_data(self, raw_data: List[Dict], symbol: str, report_type: str) -> List[Dict]:
        """解析财务数据"""
        financial_records = []

        from core.symbol_identity import a_share_market_code, symbols_match
        _mkt,_code=a_share_market_code(symbol)
        if _mkt is None:
            self.last_error=f'invalid_symbol:{symbol}'; return []
        _today=datetime.now().date()
        _bad_fin=0
        if isinstance(raw_data, list) and len(raw_data) > 1000:
            _bad_fin += len(raw_data) - 1000; raw_data = raw_data[:1000]
        for record in raw_data or []:
            if not isinstance(record,dict): _bad_fin+=1; continue
            _ids=[str(record.get(_k)).strip() for _k in
                  ('SECUCODE','SECURITY_CODE','code','symbol','stock_code','ts_code')
                  if record.get(_k) is not None and str(record.get(_k)).strip() not in ('','-')]
            if not _ids or any(not symbols_match(_v, f'{_code}.{_mkt}') for _v in _ids):
                _bad_fin+=1; continue
            # 日期别名互核
            for _a,_b in (('REPORT_DATE','report_date'),('NOTICE_DATE','announcement_date')):
                if record.get(_a) and record.get(_b) and str(record[_a])[:10] != str(record[_b])[:10]:
                    _bad_fin+=1; break
            else:
                pass
            if any(record.get(_a) and record.get(_b) and str(record[_a])[:10] != str(record[_b])[:10]
                   for _a,_b in (('REPORT_DATE','report_date'),('NOTICE_DATE','announcement_date'))):
                continue
            _rd=str(record.get('REPORT_DATE') or '')[:10]
            _ad=str(record.get('NOTICE_DATE') or '')[:10]
            try:
                if not _rd or datetime.strptime(_rd,'%Y-%m-%d').date()>_today: continue
                if _ad and datetime.strptime(_ad,'%Y-%m-%d').date()>_today: continue
            except ValueError: continue
            parsed_record = {
                'symbol': f'{_code}.{_mkt}',
                'report_type': report_type,
                'report_date': str(record.get('REPORT_DATE', ''))[:10],
                # R5: 公告日透传(实测字段 NOTICE_DATE), 缺失为None不编造
                'announcement_date': (str(record['NOTICE_DATE'])[:10]
                                      if record.get('NOTICE_DATE') else None),
                'source': self.plugin_id,
                'update_time': datetime.now().isoformat()
            }

            if report_type not in ('income_statement','balance_sheet','cash_flow'):
                self.last_error=f'unknown_report_type:{report_type}'; return []
            # 根据报表类型解析字段
            def _alias_val(*_keys):
                _vals=[self._safe_float(record.get(_k)) for _k in _keys
                       if record.get(_k) is not None and str(record.get(_k)).strip() not in ('','-','--')]
                _present=[_v for _v in _vals]
                if any(_v is None for _v in _present):
                    return None, True
                if _present and any(_v != _present[0] for _v in _present[1:]):
                    return None, True
                return (_present[0] if _present else None), False
            _alias_bad=False
            if report_type == 'income_statement':
                for _out,_keys in (('total_revenue',('TOTALOPERATEREVE','TOTAL_OPERATE_INCOME')),
                                   ('net_profit',('PARENTNETPROFIT','NETPROFIT')),
                                   ('eps',('EPSJB','BASIC_EPS'))):
                    _v,_bad_a=_alias_val(*_keys)
                    parsed_record[_out]=_v; _alias_bad=_alias_bad or _bad_a
            elif report_type == 'balance_sheet':
                parsed_record.update({
                    'total_assets': self._safe_float(record.get('TOTAL_ASSETS')),
                    'total_liabilities': self._safe_float(record.get('TOTAL_LIABILITIES')),
                    'total_equity': self._safe_float(record.get('TOTAL_EQUITY'))
                })

            _metrics=[v for k,v in parsed_record.items()
                      if k in ('total_revenue','net_profit','eps','total_assets','total_liabilities','total_equity')]
            if _alias_bad or not _metrics or all(v is None for v in _metrics):
                parsed_record['partial']=True; parsed_record['degraded']=True
                parsed_record['degraded_reason']='financial_alias_conflict' if _alias_bad else 'financial_all_metrics_empty'
                self.last_partial=True
            financial_records.append(parsed_record)
        if _bad_fin:
            self.last_partial=True
            self.last_error=f'financial_bad_rows:{_bad_fin}'
            for _r in financial_records:
                _r['partial']=True; _r['degraded']=True; _r['bad_rows']=_bad_fin
        return financial_records

    def _safe_float(self, value) -> Optional[float]:
        """安全转换为浮点数"""
        try:
            if value is None or value == '' or value == '--' or isinstance(value, bool):
                return None
            _v = float(value)
            import math as _m
            return _v if _m.isfinite(_v) else None
        except (ValueError, TypeError):
            return None

    def _get_stock_list(self, asset_type: AssetType) -> List[Dict]:
        """获取股票列表"""
        if asset_type != AssetType.STOCK_A:
            self.last_error=f'asset_list_not_implemented:{asset_type}'; return []
        try:
            params = {
                'pn': '1',
                'pz': '5000',
                'po': '1',
                'np': '1',
                'fltt': '2',
                'invt': '2',
                'fid': 'f3',
                'fs': 'm:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23',
                'fields': 'f12,f14,f2,f3,f4,f5,f6'
            }

            response = self.session.get(self.api_endpoints['stock_list'], params=params, timeout=15, stream=True, allow_redirects=False)

            if response.status_code == 200:
                data = response_json_capped(response)
                if data and 'data' in data and 'diff' in data['data']:
                    _diff=data['data']['diff']
                    if isinstance(_diff,list) and len(_diff)>5000: _diff=_diff[:5000]
                    _rows=self._parse_stock_list(_diff)
                    _total=(data.get('data') or {}).get('total')
                    if len(data['data']['diff'])>=5000 or (isinstance(_total,(int,float)) and _total>len(_rows)):
                        self.last_partial=True; self.last_error='stock_list_truncated_partial'
                        for _r in _rows: _r['partial']=True; _r['degraded']=True
                    return _rows
            self.last_error=f'http_{response.status_code}'
        except Exception as e:
            self.last_error=str(e); self.logger.error(f"获取股票列表失败: {e}")
        return []

    def _parse_stock_list(self, raw_data: List[Dict]) -> List[Dict]:
        """解析股票列表"""
        stocks = []
        if isinstance(raw_data, list) and len(raw_data) > 5000:
            self.last_partial = True; raw_data = raw_data[:5000]
        from core.symbol_identity import a_share_market_code
        for item in raw_data or []:
            if not isinstance(item,dict): continue
            _mkt,_code=a_share_market_code(item.get('f12'))
            if _mkt is None: continue
            _price=self._safe_float(item.get('f2')); _vol=self._safe_float(item.get('f5')); _amt=self._safe_float(item.get('f6'))
            if (_price is not None and _price<0) or (_vol is not None and _vol<0) or (_amt is not None and _amt<0): continue
            stocks.append({'symbol':f'{_code}.{_mkt}','code':_code,'market':_mkt,'name':item.get('f14',''),
                'price':_price,'change_pct':self._safe_float(item.get('f3')),'volume':_vol,'amount':_amt,'source':self.plugin_id})

        return stocks

    def _get_kline_data(self, symbol: str, period: str, start_date: datetime, end_date: datetime, asset_type: AssetType) -> pd.DataFrame:
        """获取K线数据实现"""
        try:
            # 周期映射（支持系统标准格式别名：'D'/'1m'/'60m' 等，'m' 归一化为月线，分钟线标准键为 '1m'/'5m'/...）
            period_map = {
                'D': '101',
                'd': '101',
                'W': '102',
                'w': '102',
                'M': '103',
                'm': '103',
                'daily': '101',
                'weekly': '102',
                'monthly': '103',
                '1m': '1',
                '5m': '5',
                '15m': '15',
                '30m': '30',
                '60m': '60',
                '1H': '60',      # Period.MIN60 枚举值（R275 补齐，防静默降级日线）
                '1h': '60',
                '1min': '1',
                '5min': '5',
                '15min': '15',
                '30min': '30',
                '60min': '60'
            }

            if period not in period_map:
                return _empty_marked('unknown_period')
            klt = period_map[period]

            params = {
                'secid': self._format_symbol(symbol, asset_type),
                'klt': klt,
                'fqt': '1',
                'lmt': '1000',
                'end': '20500101',
                'iscca': '1',
                'fields1': 'f1,f2,f3,f4,f5,f6,f7,f8',
                'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61'
            }

            response = self.session.get(self.api_endpoints['kline_data'], params=params, timeout=15, stream=True, allow_redirects=False)

            if response.status_code == 200:
                data = response_json_capped(response)
                if data and 'data' in data and 'klines' in data['data']:
                    _resp_code=str((data['data'] or {}).get('code') or '').strip()
                    from core.symbol_identity import a_share_market_code as _amc
                    _m,_c=_amc(symbol)
                    if _resp_code and _c and _resp_code!=_c:
                        self.last_error=f'kline_identity_mismatch:{_resp_code}!={_c}'
                        return _empty_marked(self.last_error)
                    _kl=data['data']['klines']
                    _kl_trunc=isinstance(_kl,list) and len(_kl)>1000
                    _df=self._parse_kline_data(_kl[:1000] if _kl_trunc else _kl, symbol, start_date, end_date)
                    if _kl_trunc or (isinstance(_kl,list) and len(_kl)>=1000):
                        _df.attrs['partial']=True; _df.attrs['truncated']=True; _df.attrs['degraded']=True
                    return _df

        except Exception as e:
            self.logger.error(f"获取K线数据失败 {symbol}: {e}")

        return _empty_marked()

    def _parse_kline_data(self, klines: List[str], symbol: str, start_date: datetime, end_date: datetime) -> pd.DataFrame:
        """解析K线:分钟/日线时间、身份、OHLC/量额、重复/未来整批校验。"""
        from core.symbol_identity import a_share_market_code
        _mkt,_code=a_share_market_code(symbol)
        if _mkt is None:
            return _empty_marked(f'invalid_symbol:{symbol}')
        rows=[]; _bad=0; _seen=set()
        if isinstance(klines, list) and len(klines) > 10000:
            _bad += len(klines) - 10000; klines = klines[:10000]
        _now=datetime.now()
        for kline in klines or []:
            parts=str(kline).split(',')
            if len(parts)<7:
                _bad+=1; continue
            _dt=None
            for _fmt in ('%Y-%m-%d %H:%M','%Y-%m-%d %H:%M:%S','%Y-%m-%d'):
                try: _dt=datetime.strptime(parts[0].strip(),_fmt); break
                except ValueError: pass
            if _dt is None:
                _bad+=1; continue
            if start_date and _dt < (start_date.replace(hour=0,minute=0,second=0,microsecond=0) if _dt.hour==0 and _dt.minute==0 else start_date):
                continue
            if end_date and _dt > end_date:
                # 日线 end_date 当日包含
                if not (_dt.hour==0 and _dt.minute==0 and _dt.date()<=end_date.date()):
                    continue
            if _dt>_now:
                _bad+=1; continue
            if _dt in _seen:
                _bad+=1; continue
            _o,_c,_h,_l=[self._safe_float(parts[i]) for i in (1,2,3,4)]
            _v,_a=self._safe_float(parts[5]),self._safe_float(parts[6])
            if any(x is None or x<=0 for x in (_o,_c,_h,_l)) or _h<max(_o,_c) or _l>min(_o,_c) or (_v is not None and _v<0) or (_a is not None and _a<0):
                _bad+=1; continue
            _seen.add(_dt)
            rows.append({'symbol':f'{_code}.{_mkt}','date':_dt,'open':_o,'close':_c,'high':_h,'low':_l,'volume':_v,'amount':_a,'source':self.plugin_id})
        df=pd.DataFrame(rows)
        if _bad:
            df.attrs['partial']=True; df.attrs['degraded']=True; df.attrs['bad_rows']=_bad
        if df.empty:
            df.attrs['error']='no_valid_klines'; df.attrs['degraded']=True
        return df

    # 占位方法，用于其他数据类型
    def _get_order_book_data(self, symbols: List[str], asset_type: AssetType) -> List[Dict]:
        """获取订单簿数据（占位方法）"""
        self.last_error="not_implemented:订单簿数据"; self.logger.warning("订单簿数据未实现")
        return []

    def _get_company_announcements(self, symbol: str, announcement_type: Optional[str], start_date: Optional[datetime], end_date: Optional[datetime]) -> List[Dict]:
        """获取公司公告（占位方法）"""
        self.last_error="not_implemented:公司公告数据"; self.logger.warning("公司公告数据未实现")
        return []

    def _get_analyst_ratings(self, symbol: str, start_date: Optional[datetime], end_date: Optional[datetime]) -> List[Dict]:
        """获取分析师评级（占位方法）"""
        self.last_error="not_implemented:分析师评级数据"; self.logger.warning("分析师评级数据未实现")
        return []

    def _get_macro_data(self, indicator_id: str, country: str, start_date: datetime, end_date: datetime) -> List[Dict]:
        """获取宏观数据（占位方法）"""
        self.last_error="not_implemented:宏观数据"; self.logger.warning("宏观数据未实现")
        return []

    def _get_money_flow_data(self, symbol: str, start_date: datetime, end_date: datetime, asset_type: AssetType) -> List[Dict]:
        """获取资金流向数据（占位方法）"""
        self.last_error="not_implemented:资金流向数据"; self.logger.warning("资金流向数据未实现")
        return []
