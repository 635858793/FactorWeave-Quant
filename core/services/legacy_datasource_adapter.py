from loguru import logger
"""
传统数据源适配器

将基于DataSource基类的传统数据源（东方财富、新浪、同花顺等）
适配为符合IDataSourcePlugin接口的插件，以便集成到TET数据管道中。
"""

import pandas as pd
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime
from abc import ABC

from ..data_source_extensions import IDataSourcePlugin, PluginInfo, HealthCheckResult, ConnectionInfo
from ..plugin_types import AssetType, DataType
# 注: 代码库无 DataSource 基类（原 from ..data_source import DataSource
# 为悬空 import，模块整体不可导入）。legacy_source 按鸭子类型使用。


class LegacyDataSourceAdapter(IDataSourcePlugin):
    """
    传统数据源适配器

    将基于DataSource基类的传统数据源适配为IDataSourcePlugin接口
    """

    def __init__(self, legacy_source: Any, source_id: str):
        """
        初始化适配器

        Args:
            legacy_source: 传统数据源实例
            source_id: 数据源标识
        """
        self.legacy_source = legacy_source
        self.source_id = source_id

        # 映射传统数据源类型到新的资产类型 - 支持多资产类型
        self._asset_type_mapping = {
            'eastmoney': [
                AssetType.STOCK_A, AssetType.STOCK_B, AssetType.STOCK_H,
                AssetType.INDEX, AssetType.FUND, AssetType.BOND
            ],
            'sina': [AssetType.STOCK_A],
            'tonghuashun': [AssetType.STOCK_A]
        }

        # 支持的数据类型
        self._supported_data_types = [
            DataType.HISTORICAL_KLINE,
            DataType.REAL_TIME_QUOTE,
            DataType.ASSET_LIST
        ]

    @property
    def plugin_info(self) -> PluginInfo:
        """获取插件信息"""
        return PluginInfo(
            id=self.source_id,
            name=f"传统数据源-{self.source_id}",
            version="1.0.0",
            description=f"传统{self.source_id}数据源的适配器",
            author="FactorWeave-Quant Team",
            supported_asset_types=list(self._asset_type_mapping.get(self.source_id, [AssetType.STOCK_A])),
            supported_data_types=list(self._supported_data_types),
            capabilities={
                "markets": ["SH", "SZ"],
                "frequencies": ["1m", "5m", "15m", "30m", "60m", "D", "W", "M"],
                # 能力按实际方法实测,不无条件自报双True派错请求
                "real_time_support": any(hasattr(self.legacy_source, m) for m in ('get_real_time_quotes','get_quote')),
                "historical_data": any(hasattr(self.legacy_source, m) for m in ('get_kdata','get_historical_data'))
            }
        )

    @staticmethod
    def _receipt_ok(result) -> bool:
        from core.bool_parsing import strict_bool
        if isinstance(result, dict):
            return 'success' in result and strict_bool(result.get('success'))
        return strict_bool(result)

    def connect(self, **kwargs) -> bool:
        """连接数据源"""
        try:
            if hasattr(self.legacy_source, 'connect'):
                result = self._receipt_ok(self.legacy_source.connect())
                if result:
                    logger.info(f"传统数据源 {self.source_id} 连接成功")
                else:
                    logger.warning(f"传统数据源 {self.source_id} 连接失败")
                return result
            else:
                logger.warning(f"传统数据源 {self.source_id} 无connect方法,连接未验证")
                return False
        except Exception as e:
            logger.error(f"传统数据源 {self.source_id} 连接异常: {e}")
            return False

    def disconnect(self) -> bool:
        """断开连接"""
        try:
            if hasattr(self.legacy_source, 'disconnect'):
                result = self._receipt_ok(self.legacy_source.disconnect())
                if result:
                    logger.info(f"传统数据源 {self.source_id} 断开连接")
                else:
                    logger.warning(f"传统数据源 {self.source_id} 断开未确认")
                return result
            else:
                logger.warning(f"传统数据源 {self.source_id} 无disconnect方法,断开未验证")
                return False
        except Exception as e:
            logger.error(f"传统数据源 {self.source_id} 断开连接异常: {e}")
            return False

    def is_connected(self) -> bool:
        """检查连接状态"""
        try:
            if hasattr(self.legacy_source, 'is_connected'):
                _v = self.legacy_source.is_connected()
                return self._receipt_ok(_v) if isinstance(_v, dict) else __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(_v)
            elif hasattr(self.legacy_source, '_running'):
                return __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.legacy_source._running)
            else:
                # 无连接检查方法:未知不假设连接
                return False
        except Exception as e:
            logger.error(f"检查传统数据源 {self.source_id} 连接状态异常: {e}")
            return False

    def get_connection_info(self) -> ConnectionInfo:
        """获取连接信息"""
        return ConnectionInfo(
            is_connected=self.is_connected(),
            connection_time=None,  # 无实测,不编造
            last_activity=None,
            connection_params={
                'source_type': str(self.legacy_source.source_type) if hasattr(self.legacy_source, 'source_type') else 'unknown',
                'adapter_type': 'legacy'
            }
        )

    def health_check(self) -> HealthCheckResult:
        """健康检查"""
        try:
            is_healthy = self.is_connected()
            return HealthCheckResult(
                is_healthy=is_healthy,
                message="传统数据源健康" if is_healthy else "传统数据源不健康",
                response_time=None,
                timestamp=datetime.now()
            )
        except Exception as e:
            return HealthCheckResult(
                is_healthy=False,
                message=f"健康检查异常: {str(e)}",
                response_time=None,
                timestamp=datetime.now()
            )

    def get_asset_list(self, asset_type: AssetType, market: str = None) -> List[Dict[str, Any]]:
        """获取资产列表"""
        try:
            # 尝试调用传统数据源的股票列表方法
            if hasattr(self.legacy_source, 'get_stock_list'):
                stock_list = self.legacy_source.get_stock_list(market=market)
                if isinstance(stock_list, pd.DataFrame):
                    return stock_list.to_dict('records')
                elif isinstance(stock_list, list):
                    return stock_list
                else:
                    return []
            elif hasattr(self.legacy_source, 'get_all_stocks'):
                stock_list = self.legacy_source.get_all_stocks()
                if isinstance(stock_list, pd.DataFrame):
                    return stock_list.to_dict('records')
                elif isinstance(stock_list, list):
                    return stock_list
                else:
                    return []
            else:
                # 返回空列表，表示不支持股票列表获取
                logger.debug(f"传统数据源 {self.source_id} 不支持获取股票列表")
                return []
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"传统数据源 {self.source_id} 获取资产列表异常: {e}")
            return []

    def get_kdata(self, symbol: str, freq: str = "D", start_date: str = None,
                  end_date: str = None, count: int = None) -> pd.DataFrame:
        """获取K线数据"""
        try:
            # 尝试调用传统数据源的K线数据方法
            if hasattr(self.legacy_source, 'get_kdata'):
                return self.legacy_source.get_kdata(
                    symbol=symbol,
                    freq=freq,
                    start_date=start_date,
                    end_date=end_date,
                    count=count
                )
            elif hasattr(self.legacy_source, 'get_historical_data'):
                return self.legacy_source.get_historical_data(
                    symbol=symbol,
                    start_date=start_date,
                    end_date=end_date
                )
            else:
                logger.warning(f"传统数据源 {self.source_id} 不支持获取K线数据")
                self.last_error = 'unsupported_kdata'
                _e = pd.DataFrame(); _e.attrs['error'] = 'unsupported_kdata'; return _e
        except Exception as e:
            logger.error(f"传统数据源 {self.source_id} 获取K线数据异常: {e}")
            self.last_error = str(e)
            _empty_df = pd.DataFrame(); _empty_df.attrs['error'] = str(e); return _empty_df

    def get_real_time_quotes(self, symbols: List[str]) -> pd.DataFrame:
        """获取实时行情"""
        try:
            # 尝试调用传统数据源的实时行情方法
            if hasattr(self.legacy_source, 'get_real_time_quotes'):
                quotes = self.legacy_source.get_real_time_quotes(symbols)
                if isinstance(quotes, pd.DataFrame):
                    return quotes
                elif isinstance(quotes, dict):
                    return pd.DataFrame([quotes])
                else:
                    self.last_error = 'invalid_quotes_type'
                    _e = pd.DataFrame(); _e.attrs['error'] = 'invalid_quotes_type'; return _e
            elif hasattr(self.legacy_source, 'get_quote'):
                # 单个股票行情获取
                quotes_list = []
                _failed = []
                for symbol in symbols:
                    try:
                        quote = self.legacy_source.get_quote(symbol)
                        if quote:
                            quotes_list.append(quote)
                        else:
                            _failed.append(symbol)
                    except Exception as e:
                        logger.warning(f"获取 {symbol} 实时行情失败: {e}")
                        _failed.append(symbol)
                        continue
                _df = pd.DataFrame(quotes_list)
                if _failed:
                    _df.attrs['partial'] = True
                    _df.attrs['failed_symbols'] = _failed
                return _df
            else:
                logger.warning(f"传统数据源 {self.source_id} 不支持获取实时行情")
                self.last_error = 'unsupported_real_time'
                _e = pd.DataFrame(); _e.attrs['error'] = 'unsupported_real_time'; return _e
        except Exception as e:
            logger.error(f"传统数据源 {self.source_id} 获取实时行情异常: {e}")
            self.last_error = str(e)
            _empty_df = pd.DataFrame(); _empty_df.attrs['error'] = str(e); return _empty_df

    def get_supported_frequencies(self) -> List[str]:
        """获取支持的频率列表"""
        return ["1m", "5m", "15m", "30m", "60m", "D", "W", "M"]

    def get_supported_markets(self) -> List[str]:
        """获取支持的市场列表"""
        return ["SH", "SZ"]

    def validate_symbol(self, symbol: str, asset_type: AssetType = None) -> bool:
        from core.symbol_identity import a_share_market_code
        return a_share_market_code(symbol)[0] is not None

    def normalize_symbol(self, symbol: str, asset_type: AssetType = None) -> str:
        """标准化:身份校验后返裸码;冲突/未知返''不补零造票。"""
        from core.symbol_identity import a_share_market_code
        return a_share_market_code(symbol)[1]

    def get_config_schema(self) -> Dict[str, Any]:
        """获取配置模式"""
        return {
            'type': 'object',
            'properties': {
                'timeout': {
                    'type': 'integer',
                    'minimum': 1,
                    'maximum': 60,
                    'default': 30,
                    'title': '请求超时时间(秒)'
                }
            }
        }

    def validate_config(self, config: Dict[str, Any]) -> Tuple[bool, str]:
        """验证配置：转发底层，无底层实现则明示不支持"""
        fn = getattr(self.legacy_source, 'validate_config', None)
        if fn is None:
            return False, "底层数据源不支持配置验证"
        result = fn(config)
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if isinstance(result, tuple):
            if len(result) != 2:
                return False, f"底层validate_config回执元组长度非法: {len(result)}"
            _ok, _msg = result
            if not _ivb(_ok):
                return False, f"底层validate_config成功标记歧义拒绝: {_ok!r}"
            return bool(_sb(_ok)), ("" if _msg is None else str(_msg))
        if isinstance(result, dict):
            from core.bool_parsing import receipt_ok as _rok
            return bool(_rok(result)), str(result.get('error') or result.get('message') or "")
        if not _ivb(result):
            return False, f"底层validate_config回执歧义拒绝: {result!r}"
        return bool(_sb(result)), ""

    def update_config(self, config: Dict[str, Any]) -> bool:
        """更新配置：转发底层，无底层实现返回False不空转假成功"""
        fn = getattr(self.legacy_source, 'update_config', None)
        if fn is None:
            logger.warning(f"传统数据源 {self.source_id} 不支持配置更新，未应用")
            return False
        return bool(__import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(fn(config)))

    def get_statistics(self) -> Dict[str, Any]:
        """获取统计信息"""
        return {
            "total_requests": None,  # 适配器未计数,未知不编0
            "successful_requests": None,
            "failed_requests": None,
            "average_response_time": None,
            "last_request_time": None,
            "uptime": None,
            "adapter_type": "legacy",
            "source_id": self.source_id
        }
