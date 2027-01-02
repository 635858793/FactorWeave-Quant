"""
miniQMT数据源插件

提供miniQMT实时行情数据接入，支持A股、港股、美股等市场。
基于FactorWeave-Quant标准插件模板实现，集成xtdata接口。

功能特性：
- 实时行情推送
- Level-2行情数据
- Tick数据
- K线数据
- 多市场支持

作者: FactorWeave-Quant团队
版本: 1.0.0
日期: 2025-01-16
"""

import asyncio
import json
import time
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional, Callable, Union
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
from loguru import logger

from plugins.templates.standard_data_source_plugin import (
    StandardDataSourcePlugin, PluginConfig,
    PluginConnectionError, PluginDataQualityError
)
from core.plugin_types import AssetType, DataType
from core.data_source_extensions import PluginInfo, HealthCheckResult, ConnectionInfo
from core.cache_freshness import is_fresh_dt

# R246 修复: xtquant (miniQMT) 延迟导入。
# 原顶层 import xtquant.xtdata 会加载原生 .pyd, 触发 0xC0000005 (ACCESS_VIOLATION)
# 原生进程级崩溃, 且无法被 try/except ImportError 捕获, 会拖垮后续所有插件加载。
# 参照 core/trading/interfaces/miniqmt_trading_interface.py 模式, 延迟到首次使用时才导入。

def _src_ts(obj, *keys):
    """解析源行情时间;无源时间返None,不盖当前时间冒充新鲜。"""
    for k in keys:
        try:
            v = obj.get(k) if hasattr(obj,'get') else None
        except Exception:
            v = None
        if v in (None,'',0) or isinstance(v,bool):
            continue
        try:
            if isinstance(v,(int,float)):
                # xtdata timetag 毫秒 epoch
                return datetime.fromtimestamp(v/1000 if v>1e11 else v)
            s=str(v).strip()
            for fmt in ('%Y%m%d%H%M%S','%Y-%m-%d %H:%M:%S','%Y-%m-%dT%H:%M:%S','%H:%M:%S'):
                try:
                    d=datetime.strptime(s,fmt)
                    return d.replace(year=datetime.now().year,month=datetime.now().month,day=datetime.now().day) if fmt=='%H:%M:%S' else d
                except ValueError:
                    continue
            return datetime.fromisoformat(s)
        except Exception:
            continue
    return None

xtdata = None
XTQUANT_AVAILABLE = False
_xtdata_import_attempted = False


def _ensure_xtdata_loaded():
    """延迟加载 xtdata（首次使用时调用），返回 XTQUANT_AVAILABLE 是否可用"""
    global xtdata, XTQUANT_AVAILABLE, _xtdata_import_attempted
    if _xtdata_import_attempted:
        return XTQUANT_AVAILABLE
    _xtdata_import_attempted = True
    try:
        import xtquant.xtdata as xtdata
        XTQUANT_AVAILABLE = True
        logger.info("xtdata (miniQMT) 加载成功")
    except ImportError:
        xtdata = None
        XTQUANT_AVAILABLE = False
        logger.warning("xtquant (miniQMT) 未安装，miniQMT功能不可用")
    return XTQUANT_AVAILABLE


def _pos(v):
    """正价或None:缺失/零价/bool是填充,不得冒充真实报价。"""
    if isinstance(v,bool): return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    import math as _m
    return v if _m.isfinite(v) and v > 0 else None

def _nonneg(v):
    """量/额有限非负或None:bool/NaN/Inf/负数不原样交付,缺失不整条丢。"""
    if isinstance(v,bool) or v is None: return None
    try: v=float(v)
    except (TypeError,ValueError): return None
    import math as _m
    return v if _m.isfinite(v) and v>=0 else None

def _stale_unknown(ts):
    # 无源时间/未来戳(>5s)=新鲜度未知;已知陈旧由_is_stale置stale,不混unknown
    if ts is None: return True
    try:
        return (datetime.now(ts.tzinfo) - ts).total_seconds() < -5
    except Exception:
        return True
def _is_stale(ts, max_age=60):
    """源时间已知且超龄/未来(>5s容差)=陈旧;无源时间是unknown不是stale。"""
    if ts is None:
        return False
    try:
        _age = (datetime.now(ts.tzinfo) - ts).total_seconds()
    except Exception:
        return True
    return _age > max_age or _age < -5

def _annotate_freshness(d):
    _ts = d.get('timestamp')
    d['stale'] = _is_stale(_ts)
    d['stale_unknown'] = _stale_unknown(_ts)
    return d


@dataclass
class MiniQMTConfig(PluginConfig):
    """miniQMT插件配置"""

    def __init__(self):
        super().__init__()

        # miniQMT连接配置
        self.session_id = 0
        self.ip = "127.0.0.1"
        self.port = 58610

        # 数据类型支持
        self.supported_data_types = [
            DataType.REAL_TIME_QUOTE,
            DataType.TICK_DATA,
            DataType.HISTORICAL_KLINE,
            DataType.LEVEL2_DATA
        ]

        # 资产类型支持
        self.supported_asset_types = [
            AssetType.STOCK_A,
            AssetType.STOCK_HK,
            AssetType.STOCK_US,
            AssetType.INDEX,
            AssetType.FUND
        ]

        # 市场配置
        self.market_config = {
            'SH': 'SH',  # 上海
            'SZ': 'SZ',  # 深圳
            'HK': 'HK',  # 香港
            'US': 'US'   # 美国
        }

        # 性能配置
        self.max_symbols_per_subscription = 500
        self.data_buffer_size = 10000
        self.heartbeat_interval = 30
        self.reconnect_interval = 5

        # 缓存配置
        self.enable_cache = True
        self.cache_ttl = 60


class MiniQMTPlugin(StandardDataSourcePlugin):
    """miniQMT数据源插件"""

    # R251 修复: 系统频率 -> xtquant period 映射。
    # xtdata.get_market_data 的 period 合法取值仅为
    # '1m'/'5m'/'15m'/'30m'/'60m'/'1d'/'1w'/'1M'（分钟小写 m，日/周/月为 1d/1w/1M），
    # 而上层（core.plugin_types.Period 枚举）传入的是 '1m'/'5m'/'15m'/'30m'/'1H'/'D'/'W'/'M' 等，
    # 直接透传会导致日/周/月线 ('D'/'W'/'M') 无法被 xtdata 识别。
    # 该映射对已是 xtquant 格式的取值幂等，分钟线行为保持不变。
    _FREQ_MAP = {
        "1m": "1m", "1min": "1m", "1": "1m", "分时": "1m",
        "5m": "5m", "5min": "5m", "5": "5m",
        "15m": "15m", "15min": "15m", "15": "15m",
        "30m": "30m", "30min": "30m", "30": "30m",
        "60m": "60m", "60min": "60m", "60": "60m", "1H": "60m", "1h": "60m",
        "D": "1d", "d": "1d", "daily": "1d", "日线": "1d", "1D": "1d", "1d": "1d",
        "W": "1w", "w": "1w", "weekly": "1w", "周线": "1w", "1W": "1w", "1w": "1w",
        "M": "1M", "m": "1M", "monthly": "1M", "月线": "1M", "1M": "1M",
    }

    def __init__(self):
        super().__init__(
            plugin_id="miniqmt_data_source",
            plugin_name="miniQMT数据源"
        )
        self.config = MiniQMTConfig()

        # 存储插件信息
        self._plugin_info = PluginInfo(
            id="miniqmt_data_source",
            name="miniQMT数据源",
            version="1.0.0",
            author="FactorWeave-Quant团队",
            description="提供miniQMT实时行情数据接入",
            supported_asset_types=list(self.config.supported_asset_types),
            supported_data_types=list(self.config.supported_data_types),
            capabilities={}
        )

        # xtdata连接
        self._xtdata = None
        self._connected = False

        # 订阅管理
        self._subscriptions: Dict[str, List[str]] = {}
        self._callbacks: Dict[str, List[Callable]] = {}

        # 数据缓存: 条目=(fetched_at, value), 读时判TTL, 陈旧不冒充新鲜
        self._quote_cache: Dict[str, Any] = {}
        self._tick_cache: Dict[str, List[Dict]] = {}
        self._kline_cache: Dict[str, Any] = {}
        self.last_error = None

        # 实时数据推送线程
        self._push_thread = None
        self._push_running = False
        self._push_interval = 0.1  # 100ms

        # 性能统计
        self._stats = {
            'total_quotes': 0,
            'total_ticks': 0,
            'last_update_time': None
        }

        self.logger.info("miniQMT数据源插件初始化完成")

    def connect(self) -> bool:
        """连接miniQMT"""
        return self._internal_connect()

    def disconnect(self) -> bool:
        """断开连接"""
        return self._internal_disconnect()

    def is_connected(self) -> bool:
        """检查连接状态:标志+探活新鲜(300s)"""
        if not (self._connected and self._is_connected):
            return False
        from core.cache_freshness import is_fresh_dt as _ifd
        return _ifd(getattr(self, '_probe_ok_at', None), 300)

    def subscribe_realtime_data(self, symbols: List[str], callback: Callable) -> bool:
        """订阅实时数据:未连接不报成功;查subscribe_quote回执才登记。"""
        try:
            self.logger.info(f"订阅实时数据: {symbols}")
            if not symbols or not self._xtdata:
                self.logger.warning("miniQMT未连接或空订阅,拒绝(不假成功)")
                return False

            if len(self._callbacks) + len(set(symbols)) > 5000:
                self.last_error = '订阅标的超上限5000'; return False
            _failed = []
            for symbol in symbols:
                if symbol in self._subscriptions and 'quote' in self._subscriptions[symbol]:
                    cbs = self._callbacks.setdefault(symbol, [])
                    if callback not in cbs:
                        cbs.append(callback)
                    continue  # 迭代127: 已订阅幂等不叠加远端订阅
                seq = self._xtdata.subscribe_quote(
                    stock_code=symbol,
                    period='tick',
                    callback=self._on_quote_update
                )
                # xtquant:成功返回订阅序号(>=0 int);字符串/bool不算回执
                if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
                    self.logger.error(f"miniQMT订阅被拒 {symbol}: {seq!r}")
                    _failed.append(symbol)
                    continue
                cbs = self._callbacks.setdefault(symbol, [])
                if callback not in cbs:
                    cbs.append(callback)
                subs = self._subscriptions.setdefault(symbol, [])
                if 'quote' not in subs:
                    subs.append('quote')

            if not _failed and not self._push_running:
                self._start_push_thread()
            self.last_subscribe_failed = _failed
            return not _failed

        except Exception as e:
            self.logger.error(f"订阅实时数据失败: {e}")
            return False

    def unsubscribe_realtime_data(self, symbols: List[str]) -> bool:
        """取消订阅:先远端确认再清本地;未订阅不报成功。"""
        try:
            self.logger.info(f"取消订阅实时数据: {symbols}")
            if not symbols:
                return False
            known = [s for s in symbols
                     if s in self._subscriptions or s in self._callbacks]
            if not known or len(known) != len(set(symbols)):
                if known:
                    self.logger.warning(f"退订含未知symbol: {set(symbols)-set(known)}")
                else:
                    return False
            _ok = len(known) == len(set(symbols))
            for symbol in known:
                if symbol in self._subscriptions and not self._xtdata:
                    self.logger.error(f"退订时未连接,远端可能残留: {symbol}")
                    _ok = False
                    continue
                if self._xtdata and symbol in self._subscriptions:
                    # 远端抛错则保留本地登记,不假装已退订
                    self._xtdata.unsubscribe_quote(symbol, 'tick')
                    del self._subscriptions[symbol]
                self._callbacks.pop(symbol, None)
            return _ok

        except Exception as e:
            self.logger.error(f"取消订阅实时数据失败: {e}")
            return False

    def get_realtime_quote(self, symbol: str) -> Optional[Dict]:
        """获取实时行情"""
        try:
            if not self._xtdata:
                self.last_error = "miniQMT未连接"
                return None

            # 从缓存获取(读时判TTL, 过期回源)
            if self.config.enable_cache and symbol in self._quote_cache:
                _fetched, _val = self._quote_cache[symbol]
                if _val and is_fresh_dt(_fetched, self.config.cache_ttl) and self._quote_source_fresh(_val):
                    return dict(_val)
                del self._quote_cache[symbol]

            # 从miniQMT获取
            quote_data = self._xtdata.get_market_data(
                stock_list=[symbol],
                period='tick',
                count=1
            )

            _empty = quote_data is None or (hasattr(quote_data, 'empty') and quote_data.empty) or (isinstance(quote_data, dict) and not quote_data)
            if not _empty:
                _src = quote_data.get(symbol, quote_data) if isinstance(quote_data, dict) else quote_data
                quote_dict = self._convert_quote_to_dict(_src, symbol)
                if quote_dict and not self._quote_source_fresh(quote_dict):
                    self.last_error = f"miniQMT源时间陈旧/未知拒绝冒充实时: {symbol}"
                    return None
                if quote_dict:
                    if self.config.enable_cache:
                        self._quote_cache[symbol] = (datetime.now(), quote_dict); self._cap_cache(self._quote_cache)
                    self.last_error = None
                    return dict(quote_dict)
            self.last_error = f"miniQMT无行情数据: {symbol}"
            return None

        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取实时行情失败: {symbol}, {e}")
            return None

    @staticmethod
    def _quote_source_fresh(q, max_age=60):
        # 迭代127: 按源时间判龄,抓取新鲜不掩盖源陈旧
        if not isinstance(q, dict) or q.get('stale_unknown'):
            return False
        _ts = q.get('timestamp')
        if _ts is None:
            return False
        try:
            _dt = _ts if isinstance(_ts, datetime) else datetime.fromisoformat(str(_ts).replace('Z', '+00:00'))
            _age = (datetime.now(_dt.tzinfo) - _dt).total_seconds()
        except Exception:
            return False
        return -5 <= _age <= max_age

    @staticmethod
    def _cap_cache(cache, cap=512):
        """缓存条目上限:超限淘汰最旧(push未开时清理不跑也不无界涨)。"""
        while len(cache) > cap:
            try:
                _oldest = min(cache, key=lambda k: cache[k][0] if isinstance(cache[k], tuple) else datetime.min)
            except Exception:
                _oldest = next(iter(cache))
            del cache[_oldest]

    def get_tick_data(
        self,
        symbol: str,
        start_time: datetime,
        end_time: datetime,
        asset_type: AssetType = None
    ) -> pd.DataFrame:
        """获取tick数据（兼容 EnhancedRealtimeDataManager 接口）"""
        try:
            if not self._xtdata:
                _df = pd.DataFrame(); _df.attrs.update(error='miniqmt_not_connected', stale=True)
                self.last_error = 'miniqmt_not_connected'
                return _df

            # 从缓存获取
            if symbol in self._tick_cache:
                tick_list = self._tick_cache[symbol]

                # 过滤时间范围
                filtered_ticks = [
                    tick for tick in tick_list
                    if start_time <= tick['timestamp'] <= end_time
                ]

                # 部分缓存不冒充全区间: 须覆盖起止两端才可 served(缺口tick不当完整)
                if filtered_ticks and tick_list \
                        and min(t['timestamp'] for t in tick_list) <= start_time \
                        and max(t['timestamp'] for t in tick_list) >= end_time:
                    return pd.DataFrame(filtered_ticks)

            # 从miniQMT获取
            tick_data = self._xtdata.get_market_data(
                stock_list=[symbol],
                period='tick',
                start_time=start_time,
                end_time=end_time
            )

            if tick_data is None or (hasattr(tick_data, 'empty') and tick_data.empty):
                _df = pd.DataFrame(); _df.attrs.update(error='empty_tick', stale=True)
                self.last_error = 'empty_tick'
                return _df
            return tick_data

        except Exception as e:
            self.logger.error(f"获取tick数据失败: {symbol}, {e}")
            self.last_error = str(e)
            _df = pd.DataFrame(); _df.attrs.update(error=str(e), stale=True)
            return _df

    def _validate_kline(self, df, symbol, count=None):
        """K线交付门:错票/未来/NaN-Inf/重复日期/超count整批拒绝,不入缓存。"""
        try:
            import math as _m
            if count is not None and (isinstance(count,bool) or not isinstance(count,int) or not (1<=count<=200000)):
                return 'invalid_count'
            if df is None or not hasattr(df,'empty') or df.empty:
                return 'empty_kline'
            if count is not None and len(df)>count:
                return 'kline_exceeds_count'
            from core.symbol_identity import symbols_match as _sm
            for _c in ('code','symbol','stock_code','ts_code'):
                if _c in df.columns:
                    _vals=[str(v).strip() for v in df[_c]]
                    if any(not v or v.lower() in ('nan','none','nat') or not _sm(v,symbol) for v in _vals):
                        return f'kline_identity_mismatch:{_c}'
            _attrs=getattr(df,'attrs',{}) or {}
            for _k in ('code','symbol','stock_code','ts_code'):
                if _attrs.get(_k) is not None and not _sm(str(_attrs[_k]),symbol):
                    return 'kline_attrs_identity_mismatch'
            if _attrs.get('error') or _attrs.get('degraded') is True or str(_attrs.get('degraded','')).strip().lower() in ('true','1'):
                return 'kline_degraded_attrs'
            for _c in ('open','high','low','close'):
                if _c not in df.columns:
                    return f'kline_missing_{_c}'
                _v=pd.to_numeric(df[_c],errors='coerce')
                if _v.isna().any() or not _v.map(_m.isfinite).all() or (_v<=0).any():
                    return f'kline_bad_{_c}'
            _o=pd.to_numeric(df['open'],errors='coerce');_h=pd.to_numeric(df['high'],errors='coerce')
            _l=pd.to_numeric(df['low'],errors='coerce');_cl=pd.to_numeric(df['close'],errors='coerce')
            if ((_h<_o)|(_h<_cl)|(_l>_o)|(_l>_cl)).any():
                return 'kline_ohlc_relation'
            for _c in ('volume','amount'):
                if _c in df.columns:
                    _v=pd.to_numeric(df[_c],errors='coerce')
                    if _v.isna().any() or not _v.map(_m.isfinite).all() or (_v<0).any():
                        return f'kline_bad_{_c}'
            _dcols=[c for c in ('date','datetime','timestamp','trade_date','time') if c in df.columns]
            _series=[]
            for _c in _dcols:
                _t=pd.to_datetime(df[_c],errors='coerce')
                if _t.isna().any():
                    return f'kline_bad_date:{_c}'
                _series.append(_t)
            if isinstance(df.index,pd.DatetimeIndex):
                if df.index.isna().any():
                    return 'kline_bad_index_date'
                _series.append(pd.Series(df.index,index=df.index))
            if not _series:
                return 'kline_no_date'
            from core.future_gate import axis_has_future as _ahf221
            for _t in _series:
                _tt=_t.dt.tz_localize(None) if getattr(_t.dtype,'tz',None) is not None else _t
                if _ahf221(_t):
                    return 'kline_future_date'
                if _tt.duplicated().any():
                    return 'kline_duplicate_date'
            for _t in _series[1:]:
                _a=_series[0].dt.tz_localize(None) if getattr(_series[0].dtype,'tz',None) is not None else _series[0]
                _b=_t.dt.tz_localize(None) if getattr(_t.dtype,'tz',None) is not None else _t
                if not ((_a==_b)|(_a.dt.normalize()==_b.dt.normalize())).all():
                    return 'kline_date_columns_conflict'
            return None
        except Exception as _e:
            return f'kline_validation_failed:{_e}'

    def get_kline_data(
        self,
        symbol: str,
        period: str = '1d',
        start_time: datetime = None,
        end_time: datetime = None,
        count: int = 100
    ) -> pd.DataFrame:
        """获取K线数据"""
        try:
            if not self._xtdata:
                _df = pd.DataFrame(); _df.attrs.update(error='miniqmt_not_connected', stale=True)
                self.last_error = 'miniqmt_not_connected'
                return _df

            # R251 修复: 系统频率 -> xtquant period 转换（xtdata 不识别 'D'/'W'/'M' 等）
            period = self._FREQ_MAP.get(period, period)

            # 缓存键含全参数, 读时判TTL, 返回副本防毒化
            cache_key = f"{symbol}_{period}_{start_time}_{end_time}_{count}"
            if self.config.enable_cache and cache_key in self._kline_cache:
                _fetched, _val = self._kline_cache[cache_key]
                if is_fresh_dt(_fetched, self.config.cache_ttl) and not self._validate_kline(_val, symbol, count):
                    return _val.copy()
                del self._kline_cache[cache_key]  # 陈旧/毒化缓存不交付

            kline_data = self._xtdata.get_market_data(
                stock_list=[symbol],
                period=period,
                start_time=start_time,
                end_time=end_time,
                count=count
            )
            if isinstance(kline_data, dict):
                kline_data = kline_data.get(symbol)
            _bad_k = self._validate_kline(kline_data, symbol, count) if kline_data is not None else 'empty_kline'
            if not _bad_k:
                if self.config.enable_cache:
                    self._kline_cache[cache_key] = (datetime.now(), kline_data.copy()); self._cap_cache(self._kline_cache)
                self.last_error = None
                return kline_data.copy()
            self.last_error = f"miniQMT K线校验拒绝: {symbol} {_bad_k}"
            _df = pd.DataFrame(); _df.attrs.update(error=self.last_error, stale=True)
            return _df

        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取K线数据失败: {symbol}, {e}")
            _df = pd.DataFrame(); _df.attrs['error'] = str(e); return _df

    def get_level2_data(self, symbol: str) -> Optional[Dict]:
        """获取Level-2数据"""
        try:
            if not self._xtdata:
                return None

            # 订阅Level-2数据
            self._xtdata.subscribe_quote(
                stock_code=symbol,
                period='tick',
                callback=self._on_level2_update
            )

            # 获取Level-2数据
            level2_data = self._xtdata.get_full_tick([symbol])

            if level2_data and not level2_data.empty:
                return self._convert_level2_to_dict(level2_data, symbol)

            return None

        except Exception as e:
            self.logger.error(f"获取Level-2数据失败: {symbol}, {e}")
            return None

    def _on_quote_update(self, data):
        """实时行情更新回调"""
        try:
            for symbol in data:
                quote_dict = self._convert_quote_to_dict(data[symbol], symbol)
                if not quote_dict:
                    continue  # 空转换不入缓存毒化
                if not self._quote_source_fresh(quote_dict):
                    # 陈旧/未知源时间不入缓存不推送,不刷last_update_time冒充新鲜
                    self.logger.warning(f"miniQMT回调报价陈旧/未知拒绝推送: {symbol} stale={quote_dict.get('stale')} stale_unknown={quote_dict.get('stale_unknown')}")
                    continue
                if self.config.enable_cache:
                    import copy as _copy
                    self._quote_cache[symbol] = (datetime.now(), _copy.deepcopy(quote_dict)); self._cap_cache(self._quote_cache)

                # 触发回调
                if symbol in self._callbacks:
                    for callback in self._callbacks[symbol]:
                        try:
                            import copy as _copy
                            callback(_copy.deepcopy(quote_dict))  # 回调改动不毒化缓存/其他回调
                        except Exception as e:
                            self.logger.error(f"行情回调失败: {e}")

                self._stats['total_quotes'] += 1
                self._stats['last_update_time'] = datetime.now()

        except Exception as e:
            self.logger.error(f"处理行情更新失败: {e}")

    def _on_level2_update(self, data):
        """Level-2数据更新回调"""
        try:
            for symbol in data:
                level2_dict = self._convert_level2_to_dict(data[symbol], symbol)
                if not level2_dict or not self._quote_source_fresh(level2_dict):
                    self.logger.warning(f"miniQMT Level2回调陈旧/未知拒绝推送: {symbol}")
                    continue

                # 触发回调(逐个deepcopy,一方改动不污染他人)
                if symbol in self._callbacks:
                    for callback in self._callbacks[symbol]:
                        try:
                            import copy as _copy
                            callback(_copy.deepcopy(level2_dict))
                        except Exception as e:
                            self.logger.error(f"Level-2回调失败: {e}")

        except Exception as e:
            self.logger.error(f"处理Level-2更新失败: {e}")

    def _convert_quote_to_dict(self, quote_data, symbol: str) -> Dict:
        """转换行情数据为字典格式"""
        try:
            if isinstance(quote_data, pd.DataFrame):
                if not quote_data.empty:
                    row = quote_data.iloc[-1]
                    return _annotate_freshness({
                        'symbol': symbol,
                        'last_price': _pos(row.get('lastPrice')),
                        'volume': _nonneg(row.get('volume')),
                        'amount': _nonneg(row.get('amount')),
                        'bid_price': _pos(row.get('bidPrice')),
                        'ask_price': _pos(row.get('askPrice')),
                        'bid_volume': _nonneg(row.get('bidVol')),
                        'ask_volume': _nonneg(row.get('askVol')),
                        'open': _pos(row.get('open')),
                        'high': _pos(row.get('high')),
                        'low': _pos(row.get('low')),
                        'pre_close': _pos(row.get('preClose')),
                        'timestamp': _src_ts(row,'time','timetag','timestamp','datetime'), 'received_at': datetime.now(), 'stale_unknown': _stale_unknown(_src_ts(row,'time','timetag','timestamp','datetime'))
                    })
            elif isinstance(quote_data, dict):
                return _annotate_freshness({
                    'symbol': symbol,
                    'last_price': _pos(quote_data.get('lastPrice')),
                    'volume': _nonneg(quote_data.get('volume')),
                    'amount': _nonneg(quote_data.get('amount')),
                    'bid_price': _pos(quote_data.get('bidPrice')),
                    'ask_price': _pos(quote_data.get('askPrice')),
                    'bid_volume': _nonneg(quote_data.get('bidVol')),
                    'ask_volume': _nonneg(quote_data.get('askVol')),
                    'open': _pos(quote_data.get('open')),
                    'high': _pos(quote_data.get('high')),
                    'low': _pos(quote_data.get('low')),
                    'pre_close': _pos(quote_data.get('preClose')),
                    'timestamp': _src_ts(quote_data,'time','timetag','timestamp','datetime'), 'received_at': datetime.now(), 'stale_unknown': _stale_unknown(_src_ts(quote_data,'time','timetag','timestamp','datetime'))
                })

            return {}

        except Exception as e:
            self.logger.error(f"转换行情数据失败: {e}")
            return {}

    def _convert_level2_to_dict(self, level2_data, symbol: str) -> Dict:
        """转换Level-2数据为字典格式"""
        try:
            if isinstance(level2_data, pd.DataFrame):
                if not level2_data.empty:
                    row = level2_data.iloc[-1]
                    return _annotate_freshness({
                        'symbol': symbol,
                        'bids': [
                            {'price': _pos(row.get(f'bidPrice{i}')), 'volume': _nonneg(row.get(f'bidVol{i}'))}
                            for i in range(1, 6) if _pos(row.get(f'bidPrice{i}')) is not None
                        ],
                        'asks': [
                            {'price': _pos(row.get(f'askPrice{i}')), 'volume': _nonneg(row.get(f'askVol{i}'))}
                            for i in range(1, 6) if _pos(row.get(f'askPrice{i}')) is not None
                        ],
                        'timestamp': _src_ts(row,'time','timetag','timestamp','datetime'), 'received_at': datetime.now(), 'stale_unknown': _stale_unknown(_src_ts(row,'time','timetag','timestamp','datetime'))
                    })

            return {}

        except Exception as e:
            self.logger.error(f"转换Level-2数据失败: {e}")
            return {}

    def _start_push_thread(self):
        """启动数据推送线程"""
        if self._push_running:
            return

        self._push_running = True
        self._push_thread = threading.Thread(target=self._push_loop, daemon=True)
        self._push_thread.start()
        self.logger.info("数据推送线程已启动")

    def _push_loop(self):
        """数据推送循环"""
        while self._push_running:
            try:
                time.sleep(self._push_interval)

                # 定期清理缓存
                self._cleanup_cache()

            except Exception as e:
                self.logger.error(f"数据推送循环异常: {e}")

    def _cleanup_cache(self):
        """清理过期缓存"""
        try:
            now = datetime.now()
            ttl = timedelta(seconds=self.config.cache_ttl)

            # 清理行情/K线缓存(缺时间戳视为过期)
            for _cache in (self._quote_cache, self._kline_cache):
                for _k in [k for k, v in _cache.items()
                           if not isinstance(v, tuple) or now - v[0] > ttl]:
                    del _cache[_k]
            for symbol in self._tick_cache:
                self._tick_cache[symbol] = [
                    tick for tick in self._tick_cache[symbol]
                    if tick.get('timestamp') and timedelta(0) <= now - tick['timestamp'] <= ttl
                ]

        except Exception as e:
            self.logger.error(f"清理缓存失败: {e}")

    @property
    def plugin_info(self) -> PluginInfo:
        """获取插件信息"""
        return __import__('copy').deepcopy(self._plugin_info)

    def get_connection_info(self) -> ConnectionInfo:
        """获取连接信息"""
        from core.cache_freshness import is_fresh_dt as _ifd
        return ConnectionInfo(
            is_connected=bool(self._connected and _ifd(getattr(self, '_probe_ok_at', None), 300)),
            connection_time=self._last_connection_time,
            last_activity=self._stats.get('last_update_time'),
            connection_params={
                'ip': self.config.ip,
                'port': self.config.port,
                'session_id': self.config.session_id
            }
        )

    def get_asset_list(self, asset_type: AssetType, market: str = None) -> List[Dict[str, Any]]:
        """获取资产列表"""
        return self._internal_get_asset_list(asset_type, market)

    def get_kdata(self, symbol: str, freq: str = "D", start_date: str = None,
                  end_date: str = None, count: int = None) -> pd.DataFrame:
        """获取K线数据"""
        return self._internal_get_kdata(symbol, freq, start_date, end_date, count)

    def get_real_time_quotes(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """获取实时行情"""
        return self._internal_get_real_time_quotes(symbols)

    def get_real_time_data(self, symbols: Union[str, List[str]]) -> pd.DataFrame:
        """
        获取实时数据（统一接口，兼容 EnhancedRealtimeDataManager）

        Args:
            symbols: 股票代码或代码列表

        Returns:
            pd.DataFrame: 实时行情数据，symbol 作为普通列而非索引
        """
        if isinstance(symbols, str):
            symbols = [symbols]

        quotes = self._internal_get_real_time_quotes(symbols)
        if not quotes:
            return pd.DataFrame()

        df = pd.DataFrame(quotes)
        if df.empty:
            return df

        if 'symbol' in df.columns:
            df.reset_index(drop=True, inplace=True)
        return df

    def get_version(self) -> str:
        """获取插件版本"""
        return self._plugin_info.version

    def get_description(self) -> str:
        """获取插件描述"""
        return self._plugin_info.description

    def get_author(self) -> str:
        """获取插件作者"""
        return self._plugin_info.author

    def get_capabilities(self) -> Dict[str, Any]:
        """获取插件能力"""
        return {
            'realtime': True,
            'historical': True,
            'level2': False,  # 注：当前 subscribe_realtime_data 返回 tick 数据，如需完整 Level-2 请使用 Level2RealtimePlugin
            'tick': True,
            'multi_market': True,
            'subscription': True,
            'caching': self.config.enable_cache
        }

    def get_supported_asset_types(self) -> List[AssetType]:
        """获取支持的资产类型"""
        return list(self.config.supported_asset_types)  # 副本防活引用

    def get_supported_data_types(self) -> List[DataType]:
        """获取支持的数据类型"""
        return list(self.config.supported_data_types)

    def health_check(self) -> HealthCheckResult:
        """健康检查"""
        try:
            if not self._connected:
                return HealthCheckResult(
                    is_healthy=False,
                    message="未连接到miniQMT",
                    last_check_time=datetime.now()
                )

            # 检查连接状态
            if self._xtdata:
                test_symbol = "000001.SZ"  # 平安银行
                self._quote_cache.pop(test_symbol, None)  # 探活绕缓存, 陈旧不证健康
                quote = self.get_realtime_quote(test_symbol)

                _qts = quote.get('timestamp') if isinstance(quote,dict) else None
                if quote and _qts and is_fresh_dt(_qts, 300):
                    return HealthCheckResult(
                        is_healthy=True,
                        message="miniQMT连接正常",
                        last_check_time=datetime.now(),
                        details={
                            'total_quotes': self._stats['total_quotes'],
                            'last_update': self._stats['last_update_time'].isoformat() if self._stats['last_update_time'] else None
                        }
                    )

            return HealthCheckResult(
                is_healthy=False,
                message="miniQMT连接异常",
                last_check_time=datetime.now()
            )

        except Exception as e:
            return HealthCheckResult(
                is_healthy=False,
                message=f"健康检查失败: {str(e)}",
                last_check_time=datetime.now()
            )

    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        return {
            'connected': self._connected,
            'subscriptions': len(self._subscriptions),
            'callbacks': len(self._callbacks),
            'stats': self._stats.copy()
        }

    def get_plugin_info(self) -> PluginInfo:
        """获取插件信息"""
        return __import__('copy').deepcopy(self._plugin_info)

    _CONFIG_KEYS = frozenset({
        'enabled', 'ip', 'port', 'session_id', 'enable_cache', 'cache_ttl',
        'timeout', 'retry_count', 'max_retries', 'priority', 'weight'})

    def initialize(self, config: Dict[str, Any] = None) -> bool:
        """初始化:未知键拒绝,enabled strict且false返False不复活,
        端口/ttl等域校验,SDK可用且全部校验通过才应用(失败不半应用)。"""
        try:
            if config is None:
                config = {}
            if not isinstance(config, dict):
                self.last_error = f"config_type_invalid:{type(config).__name__}"
                return False
            _unknown = sorted(str(k) for k in config if k not in self._CONFIG_KEYS)
            if _unknown:
                self.last_error = f"config_unknown_keys:{_unknown}"
                self.logger.error(f"miniQMT插件初始化失败: 未知配置键 {_unknown}")
                return False
            from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
            if 'enabled' in config:
                if not _ivb(config['enabled']):
                    self.last_error = "config_enabled_invalid"
                    return False
                _enabled = _sb(config['enabled'], default=False)
            elif getattr(self, '_enabled', True) is False:
                self.last_error = "config_disabled"
                self.logger.warning("miniQMT插件已显式禁用,无参重初始化不复活")
                return False
            else:
                _enabled = True
            if not _enabled:
                self._enabled = False
                self.last_error = "config_disabled"
                self.logger.warning("miniQMT插件配置enabled=false,不初始化")
                return False
            import math as _m
            _staged = {}
            if 'ip' in config:
                _v = config['ip']
                if not isinstance(_v, str) or not _v.strip() or len(_v) > 512 \
                        or any(c.isspace() for c in _v.strip()):
                    self.last_error = "config_ip_invalid"; return False
                _staged['ip'] = _v.strip()
            if 'port' in config:
                _v = config['port']
                if isinstance(_v, bool) or not isinstance(_v, int) or not (1 <= _v <= 65535):
                    self.last_error = "config_port_invalid"; return False
                _staged['port'] = _v
            if 'session_id' in config:
                _v = config['session_id']
                if isinstance(_v, bool) or not isinstance(_v, int) or not (0 <= _v <= 2147483647):
                    self.last_error = "config_session_id_invalid"; return False
                _staged['session_id'] = _v
            if 'enable_cache' in config:
                if not _ivb(config['enable_cache']):
                    self.last_error = "config_enable_cache_invalid"; return False
                _staged['enable_cache'] = _sb(config['enable_cache'])
            if 'cache_ttl' in config:
                _v = config['cache_ttl']
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _m.isfinite(float(_v)) or not (0 <= float(_v) <= 86400):
                    self.last_error = "config_cache_ttl_invalid"; return False
                _staged['cache_ttl'] = float(_v)
            if 'timeout' in config:
                _v = config['timeout']
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _m.isfinite(float(_v)) or not (0 < float(_v) <= 300):
                    self.last_error = "config_timeout_invalid"; return False
                _staged['timeout'] = float(_v)
            for _k in ('retry_count', 'max_retries'):
                if _k in config:
                    _v = config[_k]
                    if isinstance(_v, bool) or not isinstance(_v, int) or not (0 <= _v <= 10):
                        self.last_error = "config_retry_count_invalid"; return False
                    _staged['retry_count'] = _v
            for _k in ('priority', 'weight'):
                if _k in config:
                    _v = config[_k]
                    if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                            or not _m.isfinite(float(_v)):
                        self.last_error = f"config_{_k}_invalid"; return False
                    _staged[_k] = float(_v)
            if not _ensure_xtdata_loaded():
                self.last_error = "xtquant_unavailable"
                self.logger.error("xtquant (miniQMT) 未安装，请先安装: pip install xtquant")
                return False
            for _k, _v in _staged.items():
                if _k in ('priority', 'weight'):
                    setattr(self, f'_plugin_{_k}', _v)
                else:
                    setattr(self.config, _k, _v)
            self._enabled = True
            self.last_error = None
            self.logger.info(f"miniQMT插件配置: {self.config.ip}:{self.config.port}")
            self.logger.info("miniQMT插件初始化完成")
            return True
        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"miniQMT插件初始化失败: {e}")
            return False

    def _internal_connect(self, **kwargs) -> bool:
        """内部连接实现"""
        try:
            if getattr(self, '_enabled', True) is False:
                raise PluginConnectionError("miniQMT插件已显式禁用,不连接复活")
            if not XTQUANT_AVAILABLE:
                raise PluginConnectionError(
                    "xtquant (miniQMT) 未安装，请先安装: pip install xtquant"
                )

            self.logger.info(f"正在连接miniQMT: {self.config.ip}:{self.config.port}")

            connect_result = xtdata.connect(
                path=self.config.ip,
                port=self.config.port
            )

            if connect_result != 0:
                raise PluginConnectionError(f"miniQMT连接失败，错误代码: {connect_result}")

            self._xtdata = xtdata
            self._connected = True
            self._is_connected = True
            self._last_connection_time = datetime.now()
            self._probe_ok_at = self._last_connection_time

            self.logger.info("miniQMT连接成功")
            return True

        except Exception as e:
            self.logger.error(f"miniQMT连接失败: {e}")
            self._connected = False
            self._is_connected = False
            raise PluginConnectionError(f"miniQMT连接失败: {str(e)}")

    def _internal_disconnect(self) -> bool:
        """内部断开连接实现"""
        try:
            if self._push_running:
                self._push_running = False
                if self._push_thread:
                    self._push_thread.join(timeout=5)
                    if self._push_thread.is_alive():
                        # 推送线程未停不得断xtdata后报断开成功:保留连接态可重试
                        self.logger.error("miniQMT推送线程停止未确认,拒绝假断开")
                        return False

            if self._xtdata:
                self._xtdata.disconnect()

            self._connected = False
            self._is_connected = False
            self._quote_cache.clear(); self._tick_cache.clear(); self._kline_cache.clear()
            self.logger.info("miniQMT已断开连接")
            return True

        except Exception as e:
            self.logger.error(f"断开miniQMT连接失败: {e}")
            return False

    def _internal_get_asset_list(self, asset_type: AssetType, market: str = None) -> List[Dict[str, Any]]:
        """内部获取资产列表实现"""
        try:
            _ensure_xtdata_loaded()
            if not self._xtdata:
                return []

            market_code = market or 'SH'
            if market_code in self.config.market_config:
                market_code = self.config.market_config[market_code]

            stock_list = xtdata.get_stock_list_in_sector(market_code)

            if stock_list:
                return [
                    {
                        'symbol': stock,
                        'name': stock,
                        'market': market_code,
                        'asset_type': asset_type.value if hasattr(asset_type, 'value') else str(asset_type)
                    }
                    for stock in stock_list
                ]

            return []

        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取资产列表失败: {asset_type}, {market}, {e}")
            return []

    def _internal_get_kdata(self, symbol: str, freq: str = "D",
                            start_date: str = None, end_date: str = None,
                            count: int = None) -> pd.DataFrame:
        """内部获取K线数据实现"""
        try:
            if not self._xtdata:
                _df = pd.DataFrame(); _df.attrs.update(error='miniqmt_not_connected', stale=True)
                self.last_error = 'miniqmt_not_connected'
                return _df

            # R251 修复: 系统频率 -> xtquant period 转换（xtdata 不识别 'D'/'W'/'M' 等）
            period = self._FREQ_MAP.get(freq, freq)

            cache_key = f"{symbol}_{period}_{start_date}_{end_date}_{count}"
            if self.config.enable_cache and cache_key in self._kline_cache:
                _fetched, _val = self._kline_cache[cache_key]
                if is_fresh_dt(_fetched, self.config.cache_ttl) and not self._validate_kline(_val, symbol, count):
                    return _val.copy()
                del self._kline_cache[cache_key]  # 陈旧/毒化缓存不交付
            kline_data = self._xtdata.get_market_data(
                stock_list=[symbol], period=period,
                start_time=start_date, end_time=end_date, count=count)
            if isinstance(kline_data, dict):
                kline_data = kline_data.get(symbol)
            _bad_k = self._validate_kline(kline_data, symbol, count) if kline_data is not None else 'empty_kline'
            if not _bad_k:
                if self.config.enable_cache:
                    self._kline_cache[cache_key] = (datetime.now(), kline_data.copy()); self._cap_cache(self._kline_cache)
                self.last_error = None
                return kline_data.copy()
            self.last_error = f"miniQMT K线校验拒绝: {symbol} {_bad_k}"
            _df = pd.DataFrame(); _df.attrs.update(error=self.last_error, stale=True)
            return _df
        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取K线数据失败: {symbol}, {e}")
            _df = pd.DataFrame(); _df.attrs['error'] = str(e); return _df

    def _internal_get_real_time_quotes(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """内部获取实时行情实现"""
        try:
            if not self._xtdata:
                return []

            quotes = []
            for symbol in symbols:
                quote = self.get_realtime_quote(symbol)
                if quote:
                    quotes.append(quote)

            return quotes

        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取实时行情失败: {e}")
            return []
