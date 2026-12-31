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
        self._probe_ok_at = None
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
        self.logger.info(f"尝试连接到 {self.plugin_id} 统一数据服务...")

        try:
            # R248: 原实现仅验证官网首页（首页可达 ≠ 数据接口可用，与 R247 验证标准不一致）。
            # 改为验证真实行情数据接口（ulist.np/get 返回 600000 实时行情）。
            test_url = self.api_endpoints['realtime_quotes']
            params = {'secids': '1.600000', 'fields': 'f2,f3,f4', 'fltt': '2'}
            response = self.session.get(test_url, params=params, timeout=10)

            if response.status_code == 200:
                try:
                    payload = response.json()
                    if payload.get('data'):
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
            if not self._is_connected:
                self.connect()

            # R283: 健康检查升级为数据级验证。原实现仅验证 www.eastmoney.com 首页可达，
            # 数据接口挂了也返回 is_healthy=True → 熔断计数被健康检查持续清零、
            # 不可用数据源永远无法被熔断。复用 connect 的真实行情接口探测
            # （ulist.np/get 返回 600000 实时行情），数据接口不可达视为不健康。
            test_url = self.api_endpoints['realtime_quotes']
            params = {'secids': '1.600000', 'fields': 'f2,f3,f4', 'fltt': '2'}
            response = self.session.get(test_url, params=params, timeout=5)

            if response.status_code == 200:
                try:
                    payload = response.json()
                    if payload.get('data'):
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
                self.logger.warning(f"不支持的数据类型: {query.data_type}")
                return None

        except Exception as e:
            self.logger.error(f"获取数据失败: {e}")
            return None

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
            # 构建请求参数
            symbols_str = ','.join([self._format_symbol(symbol, asset_type) for symbol in symbols])
            params = {
                'fltt': '2',
                'invt': '2',
                'fields': 'f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13,f14,f15,f16,f17,f18',
                'secids': symbols_str
            }

            response = self.session.get(self.api_endpoints['realtime_quotes'], params=params, timeout=10)

            if response.status_code == 200:
                data = response.json()
                if data and 'data' in data and 'diff' in data['data']:
                    return self._parse_realtime_quotes(data['data']['diff'])

        except Exception as e:
            self.logger.error(f"获取实时行情失败: {e}")

        return _empty_marked()

    def _get_level2_data(self, symbols: List[str], asset_type: AssetType) -> List[Dict]:
        """获取Level-2数据"""
        level2_data = []

        for symbol in symbols:
            try:
                params = {
                    'secid': self._format_symbol(symbol, asset_type),
                    'fields1': 'f1,f2,f3,f4',
                    'fields2': 'f51,f52,f53,f54,f55'
                }

                response = self.session.get(self.api_endpoints['level2_data'], params=params, timeout=10)

                if response.status_code == 200:
                    data = response.json()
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

            response = self.session.get(self.api_endpoints['tick_data'], params=params, timeout=15)

            if response.status_code == 200:
                data = response.json()
                if data and 'data' in data:
                    return self._parse_tick_data(data['data'], symbol, start_date, end_date)

        except Exception as e:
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
            code = ''.join(ch for ch in str(symbol) if ch.isdigit())[-6:]
            market = 'SH' if code[:1] in '69' else ('BJ' if code[:1] in '48' or code.startswith('920') else 'SZ')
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
                params=params, timeout=15)
            if response.status_code == 200:
                rows = ((response.json().get('result') or {}).get('data') or [])
                if rows:
                    return self._parse_financial_data(rows, symbol, report_type)
        except Exception as e:
            self.logger.error(f"获取财务报表失败 {symbol}: {e}")
        return []

    # 工具方法
    def _format_symbol(self, symbol: str, asset_type: AssetType) -> str:
        """格式化股票代码为东方财富格式"""
        if asset_type == AssetType.STOCK_A:
            if symbol.startswith('6'):
                return f"1.{symbol}"  # 上海
            elif symbol.startswith(('0', '3')):
                return f"0.{symbol}"  # 深圳
            elif symbol.startswith(('4', '8', '9')):
                return f"2.{symbol}"  # 北京
        return f"1.{symbol}"  # 默认上海

    def _parse_realtime_quotes(self, raw_data: List[Dict]) -> pd.DataFrame:
        """解析实时行情数据"""
        quotes = []

        for item in raw_data:
            quote = {
                'symbol': item.get('f12', ''),
                'name': item.get('f14', ''),
                'price': self._safe_float(item.get('f2')),
                'change': self._safe_float(item.get('f4')),
                'pct_change': self._safe_float(item.get('f3')),
                'volume': self._safe_float(item.get('f5')),
                'amount': self._safe_float(item.get('f6')),
                'high': self._safe_float(item.get('f15')),
                'low': self._safe_float(item.get('f16')),
                'open': self._safe_float(item.get('f17')),
                'pre_close': self._safe_float(item.get('f18')),
                'timestamp': item.get('f124'),
                'received_at': datetime.now().isoformat(),
                'stale_unknown': item.get('f124') is None,
                'source': self.plugin_id
            }
            quotes.append(quote)

        return pd.DataFrame(quotes)

    def _parse_level2_data(self, raw_data: Dict, symbol: str) -> Optional[Dict]:
        """解析Level-2数据"""
        if not raw_data:
            return None

        return {
            'symbol': symbol,
            'timestamp': raw_data.get('f124'),
            'received_at': datetime.now().isoformat(),
            'stale_unknown': raw_data.get('f124') is None,
            'bid_prices': [self._safe_float(raw_data.get(f'f{51+i}')) for i in range(5)],
            'bid_volumes': [self._safe_float(raw_data.get(f'f{61+i}')) for i in range(5)],
            'ask_prices': [self._safe_float(raw_data.get(f'f{71+i}')) for i in range(5)],
            'ask_volumes': [self._safe_float(raw_data.get(f'f{81+i}')) for i in range(5)],
            'source': self.plugin_id
        }

    def _parse_tick_data(self, raw_data: Dict, symbol: str, start_date: datetime, end_date: datetime) -> List[Dict]:
        """解析Tick数据"""
        ticks = []

        if 'klines' in raw_data:
            for kline in raw_data['klines']:
                # 解析tick数据格式
                parts = kline.split(',')
                if len(parts) >= 6:
                    tick_time_str = parts[0]
                    try:
                        tick_time = datetime.strptime(tick_time_str, '%Y-%m-%d %H:%M')
                        if start_date <= tick_time <= end_date:
                            tick = {
                                'symbol': symbol,
                                'timestamp': tick_time.isoformat(),
                                'price': self._safe_float(parts[1]),
                                'volume': self._safe_float(parts[2]),
                                'amount': self._safe_float(parts[3]),
                                'type': 'buy' if float(parts[4]) > 0 else 'sell',
                                'source': self.plugin_id
                            }
                            ticks.append(tick)
                    except ValueError:
                        continue

        return ticks

    def _parse_financial_data(self, raw_data: List[Dict], symbol: str, report_type: str) -> List[Dict]:
        """解析财务数据"""
        financial_records = []

        for record in raw_data:
            parsed_record = {
                'symbol': symbol,
                'report_type': report_type,
                'report_date': str(record.get('REPORT_DATE', ''))[:10],
                # R5: 公告日透传(实测字段 NOTICE_DATE), 缺失为None不编造
                'announcement_date': (str(record['NOTICE_DATE'])[:10]
                                      if record.get('NOTICE_DATE') else None),
                'source': self.plugin_id,
                'update_time': datetime.now().isoformat()
            }

            # 根据报表类型解析字段
            if report_type == 'income_statement':
                parsed_record.update({
                    'total_revenue': self._safe_float(record.get('TOTALOPERATEREVE') or record.get('TOTAL_OPERATE_INCOME')),
                    'net_profit': self._safe_float(record.get('PARENTNETPROFIT') or record.get('NETPROFIT')),
                    'eps': self._safe_float(record.get('EPSJB') or record.get('BASIC_EPS'))
                })
            elif report_type == 'balance_sheet':
                parsed_record.update({
                    'total_assets': self._safe_float(record.get('TOTAL_ASSETS')),
                    'total_liabilities': self._safe_float(record.get('TOTAL_LIABILITIES')),
                    'total_equity': self._safe_float(record.get('TOTAL_EQUITY'))
                })

            financial_records.append(parsed_record)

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

            response = self.session.get(self.api_endpoints['stock_list'], params=params, timeout=15)

            if response.status_code == 200:
                data = response.json()
                if data and 'data' in data and 'diff' in data['data']:
                    return self._parse_stock_list(data['data']['diff'])

        except Exception as e:
            self.logger.error(f"获取股票列表失败: {e}")

        return []

    def _parse_stock_list(self, raw_data: List[Dict]) -> List[Dict]:
        """解析股票列表"""
        stocks = []

        for item in raw_data:
            stock = {
                'symbol': item.get('f12', ''),
                'name': item.get('f14', ''),
                'price': self._safe_float(item.get('f2')),
                'change_pct': self._safe_float(item.get('f3')),
                'volume': self._safe_float(item.get('f5')),
                'amount': self._safe_float(item.get('f6')),
                'source': self.plugin_id
            }
            stocks.append(stock)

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

            response = self.session.get(self.api_endpoints['kline_data'], params=params, timeout=15)

            if response.status_code == 200:
                data = response.json()
                if data and 'data' in data and 'klines' in data['data']:
                    return self._parse_kline_data(data['data']['klines'], symbol, start_date, end_date)

        except Exception as e:
            self.logger.error(f"获取K线数据失败 {symbol}: {e}")

        return _empty_marked()

    def _parse_kline_data(self, klines: List[str], symbol: str, start_date: datetime, end_date: datetime) -> pd.DataFrame:
        """解析K线数据"""
        kline_data = []

        for kline in klines:
            parts = kline.split(',')
            if len(parts) >= 11:
                try:
                    kline_date = datetime.strptime(parts[0], '%Y-%m-%d')
                    if start_date <= kline_date <= end_date:
                        kline_item = {
                            'symbol': symbol,
                            'date': kline_date,
                            'open': self._safe_float(parts[1]),
                            'close': self._safe_float(parts[2]),
                            'high': self._safe_float(parts[3]),
                            'low': self._safe_float(parts[4]),
                            'volume': self._safe_float(parts[5]),
                            'amount': self._safe_float(parts[6]),
                            'source': self.plugin_id
                        }
                        kline_data.append(kline_item)
                except ValueError:
                    continue

        return pd.DataFrame(kline_data)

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
        self.logger.info("分析师评级数据获取功能开发中...")
        return []

    def _get_macro_data(self, indicator_id: str, country: str, start_date: datetime, end_date: datetime) -> List[Dict]:
        """获取宏观数据（占位方法）"""
        self.last_error="not_implemented:宏观数据"; self.logger.warning("宏观数据未实现")
        return []

    def _get_money_flow_data(self, symbol: str, start_date: datetime, end_date: datetime, asset_type: AssetType) -> List[Dict]:
        """获取资金流向数据（占位方法）"""
        self.last_error="not_implemented:资金流向数据"; self.logger.warning("资金流向数据未实现")
        return []
