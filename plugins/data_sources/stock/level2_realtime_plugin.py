"""
Level-2实时数据源插件（未接入）

新浪/东方财富/腾讯的 wss 端点为臆造、从未验证连通，无可信免费 Level-2 真源，
故三源默认禁用、connect 明示未接入，不冒充可用。待接入券商/miniQMT 等
真实 Level-2 源并实测后，再启用对应配置。
基于FactorWeave-Quant标准插件模板实现，集成WebSocket实时数据推送。

作者: FactorWeave-Quant增强团队
版本: 1.0.0
日期: 2025-09-21
"""

import asyncio
import copy
import json
import time
import websocket
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional, Callable
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
from loguru import logger

from plugins.templates.standard_data_source_plugin import (
    StandardDataSourcePlugin, PluginConfig,
    PluginConnectionError, PluginDataQualityError
)
from core.plugin_types import AssetType, DataType
from core.data_source_extensions import PluginInfo, HealthCheckResult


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

def _nonneg_int(v):
    """量整数或None:缺失/bool/坏值/负数保持None,不填假零。"""
    _f = _nonneg(v)
    return int(_f) if _f is not None else None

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

@dataclass
class Level2Config(PluginConfig):
    """Level-2插件配置"""

    def __init__(self):
        super().__init__()

        # 数据源配置
        self.data_sources = {
            'sina': {
                'ws_url': 'wss://hq.sinajs.cn/wskt',
                'enabled': False,  # 端点未经验证，默认禁用（未接入）
                'priority': 1,
                'timeout': 30,
                'reconnect_interval': 5
            },
            'eastmoney': {
                'ws_url': 'wss://push2.eastmoney.com/api/qt/clist/get',
                'enabled': False,  # 端点未经验证，默认禁用（未接入）
                'priority': 2,
                'timeout': 30,
                'reconnect_interval': 5
            },
            'tencent': {
                'ws_url': 'wss://ws.gtimg.cn/x/kline',
                'enabled': False,  # 端点未经验证，默认禁用（未接入）
                'priority': 3,
                'timeout': 30,
                'reconnect_interval': 5
            }
        }

        # 数据类型支持
        self.supported_data_types = [
            DataType.REAL_TIME_QUOTE,
            DataType.TICK_DATA,
            DataType.ORDER_BOOK,
            DataType.LEVEL2_DATA
        ]

        # 资产类型支持
        self.supported_asset_types = [
            AssetType.STOCK_A,
            AssetType.INDEX,
            AssetType.FUND  # ETF属于基金类型
        ]

        # 性能配置
        self.max_symbols_per_connection = 100
        self.data_buffer_size = 10000
        self.heartbeat_interval = 30


class Level2RealtimePlugin(StandardDataSourcePlugin):
    """Level-2实时数据源插件"""

    def __init__(self):
        super().__init__(
            plugin_id="level2_realtime_plugin",
            plugin_name="Level-2实时数据源"
        )
        self.config = Level2Config()

        # 存储插件信息
        self._plugin_info = PluginInfo(
            id="level2_realtime_plugin",
            name="Level-2实时数据源",
            version="1.0.0",
            author="FactorWeave-Quant增强团队",
            description="Level-2实时行情（未接入：端点未经验证，无可信真源，默认禁用）",
            supported_data_types=[],  # 未接入不宣称
            supported_asset_types=list(self.config.supported_asset_types),
            capabilities={
                # 未接入真源:plugin_info与get_capabilities同源,不宣称可用能力误派任务
                'data_types': [],
                'asset_types': ['stock', 'index', 'etf'],
                'features': [],
                'tick': False, 'level2': False, 'order_book': False,
                'realtime': False, 'not_connected': True,
            }
        )

        # WebSocket连接管理
        self._connections: Dict[str, websocket.WebSocketApp] = {}
        self._connection_status: Dict[str, bool] = {}
        self._subscriptions: Dict[str, List[str]] = {}  # source -> symbols
        self._callbacks: Dict[str, List[Callable]] = {}  # symbol -> callbacks

        # 数据缓存
        self._quote_cache: Dict[str, Dict] = {}
        self._tick_cache: Dict[str, List[Dict]] = {}
        self._order_book_cache: Dict[str, Dict] = {}

        # 线程管理
        self._executor = ThreadPoolExecutor(max_workers=5)
        self._running = False
        self._generation = 0
        self._lock = threading.RLock()

        logger.info("Level-2实时数据源插件初始化完成")

    def get_plugin_info(self) -> PluginInfo:
        """获取插件信息"""
        return __import__('copy').deepcopy(self._plugin_info)

    # 实现StandardDataSourcePlugin的抽象方法
    def get_version(self) -> str:
        """获取插件版本"""
        return "1.0.0"

    def get_description(self) -> str:
        """获取插件描述"""
        return "Level-2实时行情（未接入：端点未经验证，无可信真源，默认禁用）"

    def get_author(self) -> str:
        """获取插件作者"""
        return "FactorWeave-Quant增强团队"

    def get_supported_asset_types(self) -> List[AssetType]:
        """获取支持的资产类型"""
        return list(self.config.supported_asset_types)  # 副本防活引用

    def get_supported_data_types(self) -> List[DataType]:
        """获取支持的数据类型"""
        return []  # 迭代129: 未接入真源不宣称支持防误派

    def get_capabilities(self) -> Dict[str, Any]:
        """获取插件能力（兼容 EnhancedRealtimeDataManager 的能力匹配格式）"""
        base_capabilities = self.plugin_info.capabilities.copy() if self.plugin_info.capabilities else {}
        # 1000轮2批次2: 未接入真源, 能力声明与状态对齐, 禁止冒充可用
        base_capabilities.update({
            'tick': False,
            'level2': False,
            'order_book': False,
            'realtime': False,
            'not_connected': True,
        })
        return base_capabilities

    def _internal_connect(self, **kwargs) -> bool:
        """内部连接实现"""
        return self.connect()

    def _internal_disconnect(self) -> bool:
        """内部断开连接实现"""
        return self.disconnect()

    def _internal_get_asset_list(self, asset_type: AssetType, market: str = None) -> List[Dict[str, Any]]:
        """内部获取资产列表实现"""
        return self.get_asset_list(asset_type, market)

    def _internal_get_kdata(self, symbol: str, freq: str = "D",
                            start_date: str = None, end_date: str = None,
                            count: int = None) -> pd.DataFrame:
        """内部获取K线数据实现"""
        return self.get_kdata(symbol, freq, start_date, end_date, count)

    def _internal_get_real_time_quotes(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """内部获取实时行情实现"""
        quotes = []
        for symbol in symbols:
            quote = self.get_realtime_quote(symbol)
            if quote:
                quotes.append(quote)
        return quotes

    def initialize(self, config: Optional[Dict[str, Any]] = None) -> bool:
        """初始化插件:config真应用(先全量校验再原子赋值),重复初始化先断旧连接。"""
        try:
            logger.info("初始化Level-2实时数据源插件")
            import copy as _copy, math as _math
            from core.bool_parsing import strict_bool as _sb
            new_sources = _copy.deepcopy(self.config.data_sources)
            if config is not None:
                if not isinstance(config, dict):
                    raise ValueError("config须为dict")
                _unknown = set(config) - {'data_sources'}
                if _unknown:
                    raise ValueError(f"未知配置键: {sorted(_unknown)}")
                for sid, override in (config.get('data_sources') or {}).items():
                    if sid not in new_sources or not isinstance(override, dict):
                        raise ValueError(f"未知数据源或配置非dict: {sid}")
                    for k, v in override.items():
                        if k == 'enabled':
                            new_sources[sid][k] = _sb(v, default=False)
                        elif k in ('timeout', 'reconnect_interval', 'priority'):
                            if isinstance(v, bool) or not isinstance(v, (int, float)) or not _math.isfinite(float(v)) or float(v) <= 0:
                                raise ValueError(f"{sid}.{k}须为正有限数: {v!r}")
                            new_sources[sid][k] = v
                        elif k == 'ws_url':
                            if not isinstance(v, str) or not v.startswith(('ws://', 'wss://')):
                                raise ValueError(f"{sid}.ws_url无效: {v!r}")
                            new_sources[sid][k] = v
                        else:
                            raise ValueError(f"未知数据源配置键: {sid}.{k}")
            if self._connections:
                if not self.disconnect():
                    logger.error("重复初始化前断开旧连接未确认,中止")
                    return False
            if getattr(self._executor,'_shutdown',False):
                self._executor = ThreadPoolExecutor(max_workers=5)
            self._generation = getattr(self,'_generation',0)+1
            self.config.data_sources = new_sources
            for source_id in self.config.data_sources:
                self._connection_status[source_id] = False
                self._subscriptions[source_id] = []
            self._is_connected = False
            self._running = True
            logger.info("Level-2实时数据源插件初始化成功")
            return True

        except Exception as e:
            logger.error(f"Level-2实时数据源插件初始化失败: {e}")
            return False

    def health_check(self) -> HealthCheckResult:
        """健康检查"""
        try:
            # 检查连接状态
            from core.bool_parsing import strict_bool as _sb
            _enabled=[k for k,v in self.config.data_sources.items()
                      if isinstance(v,dict) and _sb(v.get('enabled'), default=False)]
            total_sources = len(_enabled)
            from core.cache_freshness import is_fresh_dt as _ifd
            _fresh = _ifd(getattr(self, '_last_connection_verify_time', None), 300)
            connected_sources = sum(1 for k in _enabled
                                    if self._connection_status.get(k) is True) if _fresh else 0

            health_score = connected_sources / total_sources if total_sources > 0 else 0

            details = {
                'total_sources': total_sources,
                'connected_sources': connected_sources,
                'connection_status': self._connection_status.copy(),
                'active_subscriptions': sum(len(symbols) for symbols in self._subscriptions.values()),
                'stale': not _fresh,
            }

            is_healthy = health_score >= 0.5  # 至少50%的数据源可用

            return HealthCheckResult(
                is_healthy=is_healthy,
                score=health_score,
                message=(f"连接状态: {connected_sources}/{total_sources}"
                         + ("（未接入：端点未经验证，默认禁用）" if connected_sources == 0 else "")),
                details=details,
                timestamp=datetime.now()
            )

        except Exception as e:
            logger.error(f"Level-2插件健康检查失败: {e}")
            return HealthCheckResult(
                is_healthy=False,
                score=0.0,
                message=f"健康检查失败: {e}",
                details={},
                timestamp=datetime.now()
            )

    def _test_connection(self) -> bool:
        if not (getattr(self,'_connection_status',None) and any(v is True for v in self._connection_status.values())):
            return False
        from core.cache_freshness import is_fresh_dt as _ifd
        return _ifd(getattr(self, '_last_connection_verify_time', None), 300)
    def connect(self) -> bool:
        """连接数据源"""
        try:
            logger.info("连接Level-2数据源")

            success_count = 0
            for source_id, config in self.config.data_sources.items():
                if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(config.get('enabled'),default=False):
                    if self._connect_websocket(source_id, config):
                        success_count += 1

            if not any(__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(c.get('enabled'),default=False) for c in self.config.data_sources.values()):
                logger.warning("Level-2 未接入：无已启用的真实数据源（端点未经验证），不连接")
                self._is_connected = False
                return False
            # 至少有一个数据源连接成功即可
            connected = success_count > 0
            # R248: 同步基类 _is_connected 状态位，否则继承自
            # StandardDataSourcePlugin.is_connected() 恒返回 False（数据请求被拒）
            self._is_connected = connected
            if connected:
                from datetime import datetime as _dt; self._last_connection_verify_time=_dt.now()
                logger.info(f"Level-2数据源连接成功: {success_count} 个数据源")
            else:
                logger.error("所有Level-2数据源连接失败")

            return connected

        except Exception as e:
            logger.error(f"连接Level-2数据源失败: {e}")
            self._is_connected = False
            return False

    def disconnect(self) -> bool:
        """断开数据源连接"""
        try:
            logger.info("断开Level-2数据源连接")

            # 关闭所有WebSocket连接
            _failed=[]
            for source_id, ws in list(self._connections.items()):
                try:
                    if ws.close() is False: raise RuntimeError('close False')
                    self._connection_status[source_id] = False
                    del self._connections[source_id]
                except Exception as e:
                    _failed.append(source_id); logger.error(f"关闭WebSocket连接失败 {source_id}: {e}")
            if _failed:
                logger.error(f"Level-2断开未确认保留连接: {_failed}"); return False
            self._running = False
            self._is_connected = False
            self._generation = getattr(self,'_generation',0)+1
            self._quote_cache.clear(); self._tick_cache.clear(); self._order_book_cache.clear()

            # 关闭线程池
            self._executor.shutdown(wait=True)

            logger.info("Level-2数据源连接已断开")
            return True

        except Exception as e:
            logger.error(f"断开Level-2数据源连接失败: {e}")
            return False

    def _connect_websocket(self, source_id: str, config: Dict) -> bool:
        """连接WebSocket"""
        try:
            _gen = getattr(self,'_generation',0)
            def on_message(ws, message):
                if _gen != getattr(self,'_generation',0) or self._connections.get(source_id) is not ws:
                    return
                self._handle_websocket_message(source_id, message)

            def on_error(ws, error):
                if self._connections.get(source_id) is not ws: return
                logger.error(f"WebSocket错误 {source_id}: {error}")
                self._connection_status[source_id] = False

            def on_close(ws, close_status_code, close_msg):
                if self._connections.get(source_id) is not ws: return
                logger.warning(f"WebSocket连接关闭 {source_id}: {close_status_code}")
                self._connection_status[source_id] = False
                for _sym in [k for k, v in self._quote_cache.items() if v.get('source') == source_id]:
                    del self._quote_cache[_sym]  # 该源断线报价不再冒充实时

                # 自动重连
                if self._running:
                    self._schedule_reconnect(source_id, config)

            def on_open(ws):
                if self._connections.get(source_id) is not ws: return
                logger.info(f"WebSocket连接已建立: {source_id}")
                self._connection_status[source_id] = True

                # 发送心跳
                self._start_heartbeat(source_id, ws)

            ws_app = websocket.WebSocketApp(
                config['ws_url'],
                on_message=on_message,
                on_error=on_error,
                on_close=on_close,
                on_open=on_open
            )

            self._connections[source_id] = ws_app

            # 在后台线程中运行WebSocket
            self._executor.submit(ws_app.run_forever)

            # 等待连接建立
            time.sleep(2)

            return self._connection_status.get(source_id, False)

        except Exception as e:
            logger.error(f"连接WebSocket失败 {source_id}: {e}")
            return False

    def _handle_websocket_message(self, source_id: str, message: str):
        """处理WebSocket消息:断开/清理后迟到回调拒绝复活"""
        if not getattr(self,'_running',False) or not self._connection_status.get(source_id):
            return
        try:
            # 严格JSON(iter222B):重复键/NaN/Infinity/溢出浮点拒绝,
            # 直传 dict 同样查非有限,不让毒值进报价缓存。
            from core.strict_json import (strict_json_loads as _sj_l2,
                                          reject_nonfinite_values as _rnf_l2)
            if isinstance(message, (str, bytes)):
                if len(message) > 1024 * 1024:
                    logger.error(f"Level2消息超1MiB拒绝: {source_id}")
                    return
                data = _sj_l2(message.decode('utf-8')
                              if isinstance(message, bytes) else message)
            else:
                data = _rnf_l2(message)
            if not isinstance(data, dict):
                logger.error(f"Level2消息须JSON对象拒绝: {source_id} {type(data).__name__}")
                return

            # 根据数据源类型处理消息
            if source_id == 'sina':
                self._handle_sina_message(data)
            elif source_id == 'eastmoney':
                self._handle_eastmoney_message(data)
            elif source_id == 'tencent':
                self._handle_tencent_message(data)

        except Exception as e:
            logger.error(f"处理WebSocket消息失败 {source_id}: {e}")

    def _is_subscribed(self, symbol) -> bool:
        # 迭代121: 未订阅 symbol 不得注入缓存/冒充支持资产
        return (symbol in getattr(self, '_callbacks', {})
                or any(symbol in v for v in
                       getattr(self, '_subscriptions', {}).values()))

    def _cache_quote(self, symbol, quote) -> bool:
        import math as _m
        _lp=quote.get('last_price')
        if isinstance(_lp,bool) or not isinstance(_lp,(int,float)) or not _m.isfinite(_lp) or _lp<=0:
            return False
        for _f in ('volume','turnover'):
            _v=quote.get(_f)
            if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or _v<0):
                return False
        _ts=quote.get('timestamp')
        # 入缓存前统一新鲜门:已知陈旧/未来戳拒绝入缓存;无源时间入缓存
        # 但标stale_unknown披露且不推送回调(get_realtime_quote亦拒绝)
        _unknown = _ts is None or bool(quote.get('stale_unknown'))
        if not _unknown:
            try:
                _age=(datetime.now(_ts.tzinfo)-_ts).total_seconds()
            except Exception:
                return False
            if _age < -5 or _age > 60:
                logger.warning(f"Level2陈旧/未来戳报价拒绝毒化缓存: {symbol} age={_age:.0f}s"); return False
        if not self._is_subscribed(symbol):
            logger.warning(f"Level2未订阅symbol拒绝注入缓存: {symbol}")
            return False
        _old=self._quote_cache.get(symbol)
        if _old is not None:
            _new_ts=quote.get('timestamp'); _old_ts=_old.get('timestamp')
            if _new_ts is not None and _old_ts is not None and _new_ts<=_old_ts:
                return False
            if _new_ts is None and _old_ts is not None:
                return False
        if symbol not in self._quote_cache and len(self._quote_cache) >= 5000:
            logger.error("Level2 quote缓存symbol超上限拒绝新symbol")
            return False
        _stored = __import__('copy').deepcopy(quote)
        _stored['stale'] = False; _stored['stale_unknown'] = _unknown
        self._quote_cache[symbol] = _stored
        return True

    def _handle_sina_message(self, data: Dict):
        """处理新浪数据"""
        try:
            if 'symbol' in data and 'price' in data:
                symbol = data['symbol']

                # 更新实时行情缓存
                if not self._is_subscribed(symbol):
                    logger.warning(f"Level2未订阅symbol拒绝注入缓存: {symbol}")
                    return
                _q = {
                    'symbol': symbol, 'source': 'sina',
                    'timestamp': _src_ts(data,'trade_time','time','timestamp','datetime'), 'received_at': datetime.now(), 'stale_unknown': _stale_unknown(_src_ts(data,'trade_time','time','timestamp','datetime')),
                    'last_price': _pos(data.get('price')),
                    'bid_price': _pos(data.get('bid1')),
                    'ask_price': _pos(data.get('ask1')),
                    'volume': _nonneg_int(data.get('volume')),
                    'turnover': _nonneg(data.get('amount'))
                }
                if not self._cache_quote(symbol, _q):
                    return

                # 如果有tick数据，添加到tick缓存
                if 'trade_time' in data:
                    tick_data = {
                        'symbol': symbol,
                        'timestamp': _src_ts(data,'trade_time','time','timestamp'), 'received_at': datetime.now(),
                        'price': _pos(data.get('price')),
                        'volume': _nonneg_int(data.get('trade_volume')),
                        'direction': data.get('direction')  # 缺失=None披露,不编造中性方向
                    }

                    if symbol not in self._tick_cache:
                        if len(self._tick_cache) >= 5000:
                            logger.error("Level2 tick缓存symbol超上限")
                            return
                        self._tick_cache[symbol] = []

                    self._tick_cache[symbol].append(tick_data)

                    # 限制缓存大小
                    _bs=self.config.data_buffer_size
                    if isinstance(_bs,bool) or not isinstance(_bs,int) or _bs<=0: _bs=10000
                    _bs=min(_bs,100000)
                    if len(self._tick_cache[symbol]) > _bs:
                        self._tick_cache[symbol] = self._tick_cache[symbol][-_bs:]

                # 通知回调函数
                self._notify_callbacks(symbol, 'quote', self._quote_cache[symbol])

        except Exception as e:
            logger.error(f"处理新浪数据失败: {e}")

    def _handle_eastmoney_message(self, data: Dict):
        """处理东方财富数据"""
        try:
            # 东方财富数据格式处理
            if 'data' in data and 'diff' in data['data']:
                for item in data['data']['diff']:
                  try:
                    _bare=str(item.get('f12','') or '').strip()
                    _f13=item.get('f13')
                    _mkt={1:'SH',0:'SZ','1':'SH','0':'SZ'}.get(_f13)
                    if not _bare or _mkt is None: continue
                    from core.symbol_identity import a_share_market_code as _amc
                    _im,_ic=_amc(f"{_bare}.{_mkt}")
                    if _im is None: continue
                    symbol=_bare if self._is_subscribed(_bare) and _im==_mkt else (f"{_bare}.{_mkt}" if self._is_subscribed(f"{_bare}.{_mkt}") else None)
                    # 裸码订阅须与代码段市场一致(000001裸码=深市,f13=1沪市拒绝)
                    if symbol==_bare:
                        _bm,_bc=_amc(_bare)
                        if _bm!=_mkt: continue
                    if symbol:
                        _q = {
                            'symbol': symbol, 'source': 'eastmoney',
                            'timestamp': _src_ts(item,'f124','time','timestamp'), 'received_at': datetime.now(), 'stale_unknown': _stale_unknown(_src_ts(item,'f124','time','timestamp')),
                            'last_price': _pos(item.get('f2')),  # 最新价
                            'bid_price': _pos(item.get('f31')),  # 买一价
                            'ask_price': _pos(item.get('f32')),  # 卖一价
                            'volume': _nonneg_int(item.get('f5')),        # 成交量
                            'turnover': _nonneg(item.get('f6'))     # 成交额
                        }
                        if self._cache_quote(symbol, _q):
                            self._notify_callbacks(symbol, 'quote', self._quote_cache[symbol])
                  except Exception as _ie:
                    logger.warning(f"东财Level2单条坏数据隔离: {_ie}"); continue

        except Exception as e:
            logger.error(f"处理东方财富数据失败: {e}")

    def _handle_tencent_message(self, data: Dict):
        """处理腾讯数据"""
        try:
            # 腾讯数据格式处理
            if 'data' in data:
                for symbol, quote_data in data['data'].items():
                    if not self._is_subscribed(symbol):
                        continue
                    _q = {
                        'symbol': symbol, 'source': 'tencent',
                        'timestamp': _src_ts(quote_data,'30','time','timestamp'), 'received_at': datetime.now(), 'stale_unknown': _stale_unknown(_src_ts(quote_data,'30','time','timestamp')),
                        'last_price': _pos(quote_data.get('3')),   # 最新价
                        'bid_price': _pos(quote_data.get('10')),   # 买一价
                        'ask_price': _pos(quote_data.get('20')),   # 卖一价
                        'volume': _nonneg_int(quote_data.get('6')),         # 成交量
                        'turnover': _nonneg(quote_data.get('37'))     # 成交额
                    }
                    if self._cache_quote(symbol, _q):
                        self._notify_callbacks(symbol, 'quote', self._quote_cache[symbol])

        except Exception as e:
            logger.error(f"处理腾讯数据失败: {e}")

    def _notify_callbacks(self, symbol: str, data_type: str, data: Dict):
        """通知回调函数;陈旧/新鲜度未知报价不推送冒充实时。"""
        if isinstance(data, dict) and (data.get('stale') or data.get('stale_unknown')):
            logger.warning(f"Level2陈旧/未知报价不推送回调: {symbol}")
            return
        try:
            callbacks = self._callbacks.get(symbol, [])
            for callback in callbacks:
                try:
                    # 每回调独立副本:一方改动不污染缓存与他人
                    callback(data_type, symbol, copy.deepcopy(data))
                except Exception as e:
                    logger.error(f"回调函数执行失败: {e}")
        except Exception as e:
            logger.error(f"通知回调函数失败: {e}")

    def _start_heartbeat(self, source_id: str, ws: websocket.WebSocketApp):
        """启动心跳"""
        def heartbeat():
            while self._running and self._connection_status.get(source_id, False):
                try:
                    # 发送心跳消息
                    heartbeat_msg = json.dumps({'type': 'ping', 'timestamp': time.time()}, allow_nan=False)
                    ws.send(heartbeat_msg)
                    time.sleep(self.config.heartbeat_interval)
                except Exception as e:
                    logger.error(f"发送心跳失败 {source_id}: {e}")
                    break

        self._executor.submit(heartbeat)

    def _schedule_reconnect(self, source_id: str, config: Dict):
        """安排重连"""
        def reconnect():
            time.sleep(config['reconnect_interval'])
            if self._running:
                logger.info(f"尝试重连WebSocket: {source_id}")
                self._connect_websocket(source_id, config)

        self._executor.submit(reconnect)

    def subscribe_realtime_data(self, symbols: List[str], callback: Callable) -> bool:
        """订阅实时数据:无已连接源或发送全失败不报成功、不登记callback。"""
        try:
            if isinstance(symbols,(str,bytes)) or not isinstance(symbols,(list,tuple)) or not symbols or len(symbols)>5000 or any(not isinstance(s,str) or not s.strip() for s in symbols):
                self.last_error='symbols须非空字符串列表'; return False
            symbols=list(dict.fromkeys(s.strip() for s in symbols))
            logger.info(f"订阅实时数据: {symbols}")
            connected = [sid for sid in self._connections
                         if self._connection_status.get(sid, False)]
            if not connected:
                logger.warning("Level2无已连接数据源,订阅拒绝(不假成功)")
                return False

            if len(self._callbacks) + len(set(symbols)) > 5000:
                self.last_error = '订阅标的超上限5000'; return False
            _failed = []
            for symbol in symbols:
                sent = False
                for source_id in connected:
                    ws = self._connections[source_id]
                    subscribe_msg = self._build_subscribe_message(source_id, symbol)
                    if not subscribe_msg:
                        continue
                    try:
                        ws.send(subscribe_msg)
                    except Exception as e:
                        logger.error(f"订阅发送失败 {source_id}/{symbol}: {e}")
                        continue
                    sent = True
                    subs = self._subscriptions.setdefault(source_id, [])
                    if symbol not in subs:
                        subs.append(symbol)
                if sent:
                    cbs = self._callbacks.setdefault(symbol, [])
                    if callback not in cbs:
                        cbs.append(callback)
                else:
                    _failed.append(symbol)
            self.last_subscribe_failed = _failed
            return not _failed  # 迭代127: 部分成功不报全成功

        except Exception as e:
            logger.error(f"订阅实时数据失败: {e}")
            return False

    def unsubscribe_realtime_data(self, symbols: List[str]) -> bool:
        """取消订阅: 逐symbol回执;未知/发送失败/断连保留状态待对账,不清假成功。"""
        try:
            if isinstance(symbols,(str,bytes)) or not isinstance(symbols,(list,tuple)) or not symbols or any(not isinstance(s,str) or not s.strip() for s in symbols):
                return False
            symbols=list(dict.fromkeys(s.strip() for s in symbols))
            known = [s for s in symbols
                     if s in self._callbacks
                     or any(s in v for v in self._subscriptions.values())]
            if len(known) != len(set(symbols)):
                logger.warning(f"退订含未知symbol: {set(symbols)-set(known)}")
                # 未知项使整体不完全成功,但已知项仍尝试
            ok = len(known) == len(set(symbols))
            for symbol in known:
                sym_ok = True
                for source_id, ws in list(self._connections.items()):
                    if symbol not in self._subscriptions.get(source_id, []):
                        continue
                    if not self._connection_status.get(source_id, False):
                        sym_ok = False
                        logger.error(f"退订时未连接,服务端订阅可能残留待对账 {source_id}/{symbol}")
                        continue
                    msg = self._build_unsubscribe_message(source_id, symbol)
                    if not msg:
                        sym_ok = False
                        continue
                    try:
                        ws.send(msg)
                    except Exception as e:
                        sym_ok = False
                        logger.error(f"退订发送失败 {source_id}/{symbol}: {e}")
                        continue
                    self._subscriptions[source_id].remove(symbol)
                if sym_ok and not any(symbol in v for v in self._subscriptions.values()):
                    self._callbacks.pop(symbol, None)
                else:
                    ok = False
            self.last_unsubscribe_ok = ok
            return ok
        except Exception as e:
            logger.error(f"取消订阅失败: {e}")
            return False

    def _build_unsubscribe_message(self, source_id: str, symbol: str) -> Optional[str]:
        if source_id == 'sina':
            return json.dumps({'cmd': 'unsubscribe', 'symbol': symbol, 'type': 'level2'})
        if source_id == 'eastmoney':
            return json.dumps({'action': 'unsubscribe', 'code': symbol, 'level': 2})
        if source_id == 'tencent':
            return json.dumps({'req': 'unsubscribe', 'symbol': symbol, 'depth': 10})
        return None

    def _build_subscribe_message(self, source_id: str, symbol: str) -> Optional[str]:
        """构建订阅消息"""
        try:
            if source_id == 'sina':
                return json.dumps({
                    'cmd': 'subscribe',
                    'symbol': symbol,
                    'type': 'level2'
                })
            elif source_id == 'eastmoney':
                return json.dumps({
                    'action': 'subscribe',
                    'code': symbol,
                    'level': 2
                })
            elif source_id == 'tencent':
                return json.dumps({
                    'req': 'subscribe',
                    'symbol': symbol,
                    'depth': 10
                })

            return None

        except Exception as e:
            logger.error(f"构建订阅消息失败: {e}")
            return None

    def get_realtime_quote(self, symbol: str) -> Optional[Dict]:
        """获取实时行情:超60秒未更新的缓存报价视为陈旧,不冒充实时返回None。"""
        try:
            v = self._quote_cache.get(symbol)
            if v is None:
                return None
            # 迭代127: 按源时间判龄,接收新鲜不掩盖源陈旧
            if v.get('stale_unknown'):
                return None
            _src_ts = v.get('timestamp')
            if _src_ts is None:
                return None
            try:
                _ts = _src_ts if isinstance(_src_ts, datetime) else datetime.fromisoformat(str(_src_ts).replace('Z', '+00:00'))
                age = (datetime.now(_ts.tzinfo) - _ts).total_seconds()
            except Exception:
                return None
            if age > 60 or age < -5:
                return None
            out = copy.deepcopy(v)
            out['age_seconds'] = age
            _recv = v.get('received_at')
            out['received_age_seconds'] = (datetime.now() - _recv).total_seconds() if isinstance(_recv, datetime) else None
            out['stale'] = False
            return out
        except Exception as e:
            logger.error(f"获取实时行情失败: {symbol}, {e}")
            return None

    def get_tick_data(self, symbol: str, start_time: datetime, end_time: datetime) -> pd.DataFrame:
        """获取tick数据"""
        try:
            tick_list = self._tick_cache.get(symbol, [])

            # 过滤时间范围
            filtered_ticks = [
                tick for tick in tick_list
                if tick.get('timestamp') is not None and start_time <= tick['timestamp'] <= end_time
            ]

            if not filtered_ticks:
                _e = pd.DataFrame(); _e.attrs['error'] = 'no_data'; _e.attrs['degraded'] = True; return _e

            return pd.DataFrame(filtered_ticks)

        except Exception as e:
            logger.error(f"获取tick数据失败: {symbol}, {e}")
            self.last_error = str(e)
            _empty_df = pd.DataFrame(); _empty_df.attrs['error'] = str(e); return _empty_df

    def get_order_book(self, symbol: str) -> Optional[Dict]:
        """获取订单簿数据"""
        try:
            v = self._order_book_cache.get(symbol)
            if v is None: return None
            if not isinstance(v,dict) or str(v.get('symbol') or '')!=str(symbol): return None
            _ts=v.get('timestamp') or v.get('source_timestamp')
            if not isinstance(_ts,datetime): return None
            _age=(datetime.now(_ts.tzinfo) if _ts.tzinfo else datetime.now())-_ts
            if _age.total_seconds()>60 or _age.total_seconds()<-5: return None
            return copy.deepcopy(v)
        except Exception as e:
            logger.error(f"获取订单簿数据失败: {symbol}, {e}")
            return None

    def get_supported_symbols(self) -> List[str]:
        """获取支持的股票代码列表(已订阅,非缓存注入)"""
        _subs = set(getattr(self, '_callbacks', {}).keys())
        for _v in getattr(self, '_subscriptions', {}).values():
            _subs.update(_v)
        return sorted(_subs)

    def get_asset_list(self, asset_type: AssetType, market: str = None) -> List[Dict[str, Any]]:
        """获取资产列表"""
        try:
            # Level-2插件主要提供实时数据，返回当前订阅的资产
            assets = []
            for symbol in self.get_supported_symbols():
                assets.append({
                    'code': symbol,
                    'name': f"Level-2实时数据-{symbol}",
                    'type': 'stock',
                    'market': 'realtime',
                    'source': 'level2_realtime'
                })
            return assets
        except Exception as e:
            logger.error(f"获取资产列表失败: {e}")
            self.last_error = str(e)
            return []

    def get_kdata(self, symbol: str, freq: str = "D", start_date: str = None,
                  end_date: str = None, count: int = None) -> pd.DataFrame:
        """获取K线数据"""
        try:
            # Level-2插件主要提供实时数据，K线数据需要从其他数据源获取
            logger.warning(f"Level-2插件不提供K线数据，请使用其他数据源获取 {symbol} 的K线数据")
            _e = pd.DataFrame(); _e.attrs['error'] = 'not_implemented'; _e.attrs['degraded'] = True; return _e
        except Exception as e:
            logger.error(f"获取K线数据失败: {e}")
            self.last_error = str(e)
            _empty_df = pd.DataFrame(); _empty_df.attrs['error'] = str(e); return _empty_df

    def cleanup(self):
        """清理资源"""
        try:
            self.disconnect()
            self._quote_cache.clear()
            self._tick_cache.clear()
            self._order_book_cache.clear()
            self._callbacks.clear(); self._subscriptions.clear()
            self._generation = getattr(self,'_generation',0)+1
            self._running=False; self._is_connected=False
            logger.info("Level-2插件资源清理完成")
        except Exception as e:
            logger.error(f"Level-2插件资源清理失败: {e}")

# 插件工厂函数


def create_plugin() -> Level2RealtimePlugin:
    """创建插件实例"""
    return Level2RealtimePlugin()


# 插件元数据
PLUGIN_METADATA = {
    'name': 'Level-2实时数据源',
    'version': '1.0.0',
    'author': 'FactorWeave-Quant增强团队',
    'description': 'Level-2实时行情（未接入：无可信真源，默认禁用）',
    'plugin_class': Level2RealtimePlugin,
    'factory_function': create_plugin,
    'supported_data_types': [],  # 未接入不宣称
    'supported_asset_types': [
        AssetType.STOCK_A,
        AssetType.INDEX,
        AssetType.FUND  # ETF属于基金类型
    ],
    'capabilities': {
        'data_types': [], 'asset_types': ['stock', 'index', 'etf'],
        'features': [], 'not_connected': True
    }
}
