#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CTP行情接口实现 - 基于ctpbee

CTP（综合交易平台）行情接口，支持期货和期权行情订阅
使用ctpbee框架实现真正的CTP通信
"""

from __future__ import annotations

from typing import Dict, Optional, List, Set, Callable, Any
from datetime import datetime
from decimal import Decimal
from dataclasses import dataclass, field
from loguru import logger
import threading
import time

from core.trading.interfaces.ctp_config import CTPConfig, get_ctp_config

try:
    from ctpbee import CtpBee, CtpbeeApi
    from ctpbee.constant import TickData, ContractData, BarData
    CTP_AVAILABLE = True
except (ImportError, OSError):
    CTP_AVAILABLE = False
    logger.warning("ctpbee未安装，请安装: pip install ctpbee")

try:
    from core.events import EventBus, EVENT_BUS_AVAILABLE
except ImportError:
    EVENT_BUS_AVAILABLE = False
    logger.warning("EventBus不可用，将使用基本模式")


@dataclass
class CTPMarketData:
    """CTP行情数据"""
    symbol: str
    exchange: str
    last_price: float
    pre_close: float
    open_price: float
    high_price: float
    low_price: float
    volume: int
    turnover: float
    bid_price1: float
    bid_volume1: int
    ask_price1: float
    ask_volume1: int
    update_time: str
    update_millisec: int
    trading_day: str
    action_day: str = ""
    datetime: datetime = None


class MarketDataApi(CtpbeeApi if CTP_AVAILABLE else object):
    """行情数据API处理器 - 继承CtpbeeApi"""

    def __init__(self, name: str, parent: 'CTPMarketInterface' = None):
        if CTP_AVAILABLE:
            super().__init__(name)
        self.parent = parent
        self._generation = getattr(parent, '_session_generation', 0)  # 迭代129: 捕获会话世代
        self._contracts: Dict[str, ContractData] = {}

    def _stale(self):
        return (self.parent is None
                or getattr(self.parent, '_session_generation', 0) != self._generation
                or (getattr(self.parent, '_api', None) is not None and self.parent._api is not self))

    def on_init(self, init: bool) -> None:
        """初始化完成回调"""
        logger.info(f"CTP行情API初始化完成: {init}")
        if self._stale(): return  # 旧会话迟到init不确认新会话登录
        if self.parent:
            self.parent._on_api_init(init)

    def on_tick(self, tick: TickData) -> None:
        """行情数据回调"""
        try:
            if self._stale(): return
            if self.parent:
                self.parent._on_tick_data(tick)
        except Exception as e:
            logger.error(f"处理行情数据失败: {e}")

    def on_contract(self, contract: ContractData) -> None:
        """合约信息回调"""
        try:
            if self._stale(): return
            if (contract.local_symbol in self._contracts
                    or len(self._contracts) < 20000):
                self._contracts[contract.local_symbol] = __import__('copy').deepcopy(contract)
            else:
                logger.error(f"CTP合约表超上限拒绝新合约: {contract.local_symbol}")
                return
            if self.parent:
                self.parent._on_contract_data(contract)
        except Exception as e:
            logger.error(f"处理合约信息失败: {e}")

    def on_realtime(self) -> None:
        """实时回调"""
        pass

    def get_contract(self, local_symbol: str) -> Optional[ContractData]:
        """获取合约信息(深拷贝,防改写内部表)"""
        return __import__('copy').deepcopy(self._contracts.get(local_symbol))


class CTPMarketInterface:
    """CTP行情接口 - 基于ctpbee实现"""

    def __init__(self, config: CTPConfig = None, event_bus: EventBus = None):
        """
        初始化CTP行情接口

        Args:
            config: CTP配置对象，如果为None则使用默认配置
            event_bus: 事件总线，用于发布行情事件
        """
        import copy as _copy
        self.config = _copy.deepcopy(config) if config else get_ctp_config()  # iter178
        self.event_bus = event_bus

        self._connected = False
        self._logged_in = False
        self._market_data: Dict[str, CTPMarketData] = {}
        self._subscriptions: Set[str] = set()
        self._data_lock = threading.RLock()
        self._contracts: Dict[str, ContractData] = {}

        self._app: Optional[CtpBee] = None
        self._api: Optional[MarketDataApi] = None
        self._init_complete = False
        self._session_generation = 0
        self._login_timeout = 10.0  # 等待初始化回调秒数,超时不冒充已登录

        logger.info(f"初始化CTP行情接口: {self.config.broker_id}/{self.config.investor_id} (模拟环境: {self.config.use_simulation})")

    @property
    def broker_id(self) -> str:
        """期货公司代码"""
        return self.config.broker_id

    @broker_id.setter
    def broker_id(self, value: str):
        """设置期货公司代码"""
        if getattr(self, '_logged_in', False):
            raise RuntimeError('已登录禁止改broker_id身份,先disconnect')
        self.config.broker_id = value

    @property
    def investor_id(self) -> str:
        """投资者代码"""
        return self.config.investor_id

    @investor_id.setter
    def investor_id(self, value: str):
        """设置投资者代码"""
        if getattr(self, '_logged_in', False):
            raise RuntimeError('已登录禁止改investor_id身份,先disconnect')
        self.config.investor_id = value

    @property
    def password(self) -> str:
        """密码"""
        return self.config.password

    @password.setter
    def password(self, value: str):
        """设置密码"""
        if getattr(self, '_logged_in', False):
            raise RuntimeError('已登录禁止改password身份,先disconnect')
        self.config.password = value

    @property
    def trade_front(self) -> str:
        """交易前置地址"""
        return self.config.trade_front

    @trade_front.setter
    def trade_front(self, value: str):
        """设置交易前置地址"""
        if getattr(self, '_logged_in', False):
            raise RuntimeError('已登录禁止改trade_front身份,先disconnect')
        self.config.trade_front = value

    @property
    def quote_front(self) -> str:
        """行情前置地址"""
        return self.config.quote_front

    @quote_front.setter
    def quote_front(self, value: str):
        """设置行情前置地址"""
        if getattr(self, '_logged_in', False):
            raise RuntimeError('已登录禁止改quote_front身份,先disconnect')
        self.config.quote_front = value

    @property
    def app_id(self) -> str:
        """应用ID"""
        return self.config.app_id

    @app_id.setter
    def app_id(self, value: str):
        """设置应用ID"""
        if getattr(self, '_logged_in', False):
            raise RuntimeError('已登录禁止改app_id身份,先disconnect')
        self.config.app_id = value

    @property
    def auth_code(self) -> str:
        """认证码"""
        return self.config.auth_code

    @auth_code.setter
    def auth_code(self, value: str):
        """设置认证码"""
        if getattr(self, '_logged_in', False):
            raise RuntimeError('已登录禁止改auth_code身份,先disconnect')
        self.config.auth_code = value

    @property
    def product_info(self) -> str:
        """产品信息"""
        return self.config.product_info

    @product_info.setter
    def product_info(self, value: str):
        """设置产品信息"""
        if getattr(self, '_logged_in', False):
            raise RuntimeError('已登录禁止改product_info身份,先disconnect')
        self.config.product_info = value

    def connect(self) -> bool:
        """
        连接CTP行情服务器

        Returns:
            bool: 连接是否成功
        """
        try:
            logger.info("正在连接CTP行情服务器...")

            if not CTP_AVAILABLE:
                logger.error("ctpbee未安装，无法连接CTP行情服务器，请安装: pip install ctpbee")
                return False

            if not self._validate_config():
                logger.error("CTP配置参数不完整")
                return False

            if not self.config.quote_front:
                logger.error("CTP行情前置地址未配置")
                return False

            if getattr(self,'_app',None) is not None:
                if not self.disconnect():
                    return False
            self._create_app()

            logger.info(f"连接CTP行情前置: {self.config.quote_front}")
            return True

        except Exception as e:
            logger.error(f"连接CTP行情服务器失败: {e}")
            self._connected = False
            return False

    def login(self) -> bool:
        """
        登录CTP行情账户

        Returns:
            bool: 登录是否成功
        """
        try:
            logger.info("正在登录CTP行情账户...")

            if not self._app:
                logger.error("CTP应用未创建，请先调用connect()")
                return False

            if not CTP_AVAILABLE:
                logger.error("ctpbee未安装，无法登录CTP行情账户")
                return False

            if self._logged_in and getattr(self,'_init_complete',False) is True:
                return True
            self._init_complete = False
            self._start_app()
            _deadline = time.time() + self._login_timeout
            while not self._init_complete and time.time() < _deadline:
                time.sleep(0.05)
            if not self._init_complete:
                self._connected = False
                self._logged_in = False
                logger.error("CTP行情初始化回调超时,未登录")
                return False
            self._connected = True
            self._logged_in = True
            logger.info("CTP行情账户登录成功(初始化回调已确认)")
            return True

        except Exception as e:
            logger.error(f"登录CTP行情账户失败: {e}")
            self._logged_in = False
            return False

    def disconnect(self) -> bool:
        """断开CTP行情连接; stop失败保留引用/订阅返False可重试。"""
        logger.info("正在断开CTP行情连接...")
        if self._app:
            try:
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self._app.stop(), none_ok=True):
                    logger.error("停止CTP行情应用返回失败,保留引用待重试")
                    return False
            except Exception as e:
                logger.error(f"停止CTP行情应用失败,保留引用待重试: {e}")
                return False
        self._logged_in = False
        self._connected = False
        self._init_complete = False
        self._session_generation = getattr(self,'_session_generation',0)+1
        self._contracts.clear()
        self._subscriptions.clear()
        with self._data_lock:
            self._market_data.clear()
        self._app = None
        self._api = None
        logger.info("CTP行情连接已断开")
        return True

    def subscribe_quote(self, symbols: List[str]) -> bool:
        """
        订阅行情

        Args:
            symbols: 合约代码列表（格式：rb2506.SHFE）

        Returns:
            bool: 订阅是否成功
        """
        try:
            logger.info(f"订阅CTP行情: {symbols}")

            if not self._logged_in:
                logger.error("未登录CTP行情账户")
                return False

            if not self._api:
                logger.error("CTP API未初始化")
                return False

            if not CTP_AVAILABLE:
                logger.warning("ctpbee未安装，无法订阅真实行情")
                return False

            if isinstance(symbols, (str, bytes)) or not symbols:
                logger.error('subscribe_quote symbols须非空列表,字符串逐字订阅拒绝')
                return False
            symbols = list(dict.fromkeys(symbols))
            if any(not isinstance(x, str) or not x.strip() for x in symbols):
                return False
            _ok = 0
            with self._data_lock:
                for symbol in symbols:
                    try:
                        self._api.action.subscribe(symbol)
                        self._subscriptions.add(symbol)  # 成功后才登记
                        _ok += 1
                    except Exception as e:
                        logger.warning(f"订阅合约失败: {symbol}, {e}")
            logger.info(f"CTP行情订阅成功: {_ok}/{len(symbols)} 个合约")
            return _ok > 0 and _ok == len(symbols)

        except Exception as e:
            logger.error(f"订阅CTP行情失败: {e}")
            return False

    def unsubscribe_quote(self, symbols: List[str]) -> bool:
        """
        取消订阅行情

        Args:
            symbols: 合约代码列表

        Returns:
            bool: 取消订阅是否成功
        """
        try:
            logger.info(f"取消订阅CTP行情: {symbols}")

            if not self._api or not CTP_AVAILABLE:
                logger.warning("CTP API不可用,退订未确认")
                return False
            if isinstance(symbols, (str, bytes)) or not symbols:
                logger.error('subscribe_quote symbols须非空列表,字符串逐字订阅拒绝')
                return False
            symbols = list(dict.fromkeys(symbols))
            if any(not isinstance(x, str) or not x.strip() for x in symbols):
                return False
            _ok = 0
            with self._data_lock:
                for symbol in symbols:
                    try:
                        _unsub = getattr(self._api.action, 'unsubscribe', None)
                        if _unsub is None:
                            raise RuntimeError('unsubscribe not supported by api')
                        _unsub(symbol)
                        self._subscriptions.discard(symbol)
                        self._market_data.pop(symbol, None)  # iter178 退订清缓存
                        _ok += 1
                    except Exception as e:
                        logger.warning(f"退订合约失败: {symbol}, {e}")
            logger.info(f"CTP行情取消订阅成功: {_ok}/{len(symbols)} 个合约")
            return _ok > 0 and _ok == len(symbols)

        except Exception as e:
            logger.error(f"取消订阅CTP行情失败: {e}")
            return False

    def get_quote(self, symbol: str) -> Optional[CTPMarketData]:
        """
        获取行情数据

        Args:
            symbol: 合约代码

        Returns:
            CTPMarketData: 行情数据，如果不存在则返回 None
        """
        try:
            if not self._logged_in:
                return None
            with self._data_lock:
                _q = self._market_data.get(symbol)
            if _q is None:
                return None
            import math as _m
            if isinstance(_q.last_price,bool) or not _m.isfinite(_q.last_price) or _q.last_price <= 0:
                return None
            _dt = getattr(_q,'datetime',None)
            if _dt is None:
                self.last_quote_stale = symbol
                return None  # 无源时间不得冒充新鲜
            _age = (datetime.now() - _dt).total_seconds()
            if _age < -60 or _age > 300:
                self.last_quote_stale = symbol
                return None
            import copy as _copy
            return _copy.deepcopy(_q)
        except Exception as e:
            logger.error(f"获取CTP行情数据失败: {e}")
            return None

    def get_all_quotes(self) -> Dict[str, CTPMarketData]:
        """
        获取所有行情数据

        Returns:
            Dict[str, CTPMarketData]: 行情数据字典
        """
        try:
            if not getattr(self,'_logged_in',False):
                self.last_quotes_error = 'not_logged_in'; return {}
            with self._data_lock:
                import copy as _copy
                _now = datetime.now()
                _out = {}
                for _sym, _q in self._market_data.items():
                    _dt = getattr(_q, 'datetime', None)
                    _price = getattr(_q, 'last_price', None)
                    if _dt is None or _price is None:
                        continue
                    try:
                        _age = (_now - _dt).total_seconds()
                        if _age < -60 or _age > 300:
                            continue
                        import math as _mm
                        if isinstance(_price,bool) or not _mm.isfinite(float(_price)) or float(_price) <= 0:
                            continue
                    except Exception:
                        continue
                    _out[_sym] = _copy.deepcopy(_q)
                return _out

        except Exception as e:
            logger.error(f"获取所有CTP行情数据失败: {e}")
            self.last_quotes_error = str(e)
            return {}

    def get_contract(self, symbol: str) -> Optional[Any]:
        """获取合约信息"""
        import copy as _copy
        return _copy.deepcopy(self._contracts.get(symbol))

    def _validate_config(self) -> bool:
        """验证配置参数"""
        if not self.config.broker_id:
            logger.error("broker_id未配置")
            return False
        if not self.config.investor_id:
            logger.error("investor_id未配置")
            return False
        if not self.config.password:
            logger.error("password未配置")
            return False
        return True

    def _create_app(self):
        """创建CtpBee应用"""
        if not CTP_AVAILABLE:
            return

        app_name = f"market_{self.config.investor_id}_{int(time.time())}"
        self._app = CtpBee(app_name, __name__)

        config = {
            "CONNECT_INFO": {
                "userid": self.config.investor_id,
                "password": self.config.password,
                "brokerid": self.config.broker_id,
                "md_address": self.config.quote_front,
                "td_address": self.config.trade_front or "",
                "appid": self.config.app_id or "market_app",
                "auth_code": self.config.auth_code or "",
                "product_info": self.config.product_info or ""
            },
            "INTERFACE": "ctp",
            "TD_FUNC": False,
            "MD_FUNC": True
        }

        self._app.config.from_mapping(config)

        self._api = MarketDataApi("market_api", self)
        self._app.add_extension(self._api)

        logger.info(f"CTP应用创建成功: {app_name}")

    def _start_app(self):
        """启动CTP应用"""
        if self._app:
            self._app.start()
            time.sleep(1)

    def _on_api_init(self, init: bool):
        """API初始化回调"""
        from core.bool_parsing import strict_bool as _sb
        try:
            init = _sb(init)
        except Exception:
            init = False
        self._init_complete = init
        if init:
            logger.info("CTP行情API初始化完成")
            self._on_connected()
        else:
            self._connected = False
            self._logged_in = False
            logger.warning("CTP行情API初始化失败")

    def _on_tick_data(self, tick: TickData):
        """处理行情数据"""
        if getattr(self,'_app',None) is None:
            self.last_error='stale_session_tick'; return
        try:
            # iter178: 未订阅tick不得注入缓存;字段全校验
            _sym = getattr(tick,'local_symbol',None)
            if not isinstance(_sym,str) or not _sym.strip():
                return
            with self._data_lock:
                _subs = set(getattr(self,'_subscriptions',set()) or set())
            if _sym not in _subs and _sym.split('.')[0] not in _subs:
                self.last_error='unsubscribed_tick_dropped'; return
            import math as _mv
            def _num(v, lo=None, allow_zero=True):
                if isinstance(v,bool) or not isinstance(v,(int,float)) or not _mv.isfinite(v):
                    return False
                if lo is not None and (v < lo if allow_zero else v <= lo):
                    return False
                return True
            for _f in ('pre_close','open_price','high_price','low_price'):
                _v=getattr(tick,_f,None)
                if _v is not None and _v != 0 and not _num(_v,0,False):
                    logger.warning(f"CTP tick {_f}非法丢弃: {_sym} {_v!r}"); return
            _hi,_lo=getattr(tick,'high_price',None),getattr(tick,'low_price',None)
            if _hi and _lo and _hi < _lo:
                logger.warning(f"CTP tick high<low丢弃: {_sym}"); return
            for _f in ('volume','turnover','bid_volume_1','ask_volume_1'):
                _v=getattr(tick,_f,None)
                if _v is not None and not _num(_v,0):
                    logger.warning(f"CTP tick {_f}非法丢弃: {_sym} {_v!r}"); return
            _bid,_ask=getattr(tick,'bid_price_1',None),getattr(tick,'ask_price_1',None)
            for _v in (_bid,_ask):
                if _v is not None and _v != 0 and not _num(_v,0,False):
                    logger.warning(f"CTP tick盘口价非法丢弃: {_sym}"); return
            if _bid and _ask and _bid > _ask:
                logger.warning(f"CTP tick盘口交叉丢弃: {_sym}"); return
            _td=str(getattr(tick,'trading_day','') or '')
            if _td:
                try:
                    from datetime import datetime as _dtc, timedelta as _tdc
                    _parsed=_dtc.strptime(_td,'%Y%m%d')
                    if _parsed > _dtc.now()+_tdc(days=7):
                        logger.warning(f"CTP tick交易日未来丢弃: {_sym} {_td}"); return
                except ValueError:
                    logger.warning(f"CTP tick交易日非法丢弃: {_sym} {_td}"); return
            ctp_data = CTPMarketData(
                symbol=tick.local_symbol,
                exchange=tick.exchange.value if hasattr(tick.exchange, 'value') else str(tick.exchange),
                last_price=tick.last_price,
                pre_close=tick.pre_close,
                open_price=tick.open_price,
                high_price=tick.high_price,
                low_price=tick.low_price,
                volume=tick.volume,
                turnover=tick.turnover,
                bid_price1=tick.bid_price_1,
                bid_volume1=tick.bid_volume_1,
                ask_price1=tick.ask_price_1,
                ask_volume1=tick.ask_volume_1,
                update_time=str(tick.datetime.time()) if tick.datetime else "",
                update_millisec=0,
                trading_day=tick.trading_day or "",
                datetime=tick.datetime
            )

            import math as _m
            _tdt = getattr(tick, 'datetime', None)
            if _tdt is None:
                logger.warning(f"CTP tick无源时间丢弃: {tick.local_symbol}"); return
            try:
                _now = datetime.now(_tdt.tzinfo) if getattr(_tdt,'tzinfo',None) else datetime.now()
                if (_tdt - _now).total_seconds() > 60:
                    logger.warning(f"CTP tick未来时间丢弃防毒化: {tick.local_symbol} {_tdt}"); return
            except Exception:
                logger.warning(f"CTP tick时间异常丢弃: {tick.local_symbol}"); return
            if isinstance(tick.last_price,bool) or not isinstance(tick.last_price,(int,float)) or not _m.isfinite(tick.last_price) or tick.last_price <= 0:
                logger.warning(f"CTP tick价格非法丢弃: {tick.local_symbol} {tick.last_price!r}")
                return
            with self._data_lock:
                _prev = self._market_data.get(tick.local_symbol)
                if _prev is not None and getattr(_prev,'datetime',None) and tick.datetime and tick.datetime < _prev.datetime:
                    logger.warning(f"CTP tick乱序旧价丢弃: {tick.local_symbol}"); return
                if (tick.local_symbol in self._market_data
                        or len(self._market_data) < 20000):
                    self._market_data[tick.local_symbol] = ctp_data
                else:
                    logger.error(f"CTP行情表超上限拒绝新合约: {tick.local_symbol}")
                    return

            logger.debug(f"CTP行情更新: {tick.local_symbol} 价格={tick.last_price:.2f}")

            if self.event_bus and EVENT_BUS_AVAILABLE:
                try:
                    self.event_bus.publish(
                        'market.quote_updated',
                        symbol=tick.local_symbol,
                        price=tick.last_price,
                        volume=tick.volume,
                        timestamp=tick.datetime
                    )
                except Exception as e:
                    logger.error(f"发布行情更新事件失败: {e}")

        except Exception as e:
            logger.error(f"处理CTP行情数据失败: {e}")

    def _on_contract_data(self, contract: ContractData):
        """处理合约信息"""
        try:
            if contract.local_symbol not in self._contracts and len(self._contracts) >= 20000:
                logger.error(f"CTP合约表超上限拒绝: {contract.local_symbol}"); return
            self._contracts[contract.local_symbol] = __import__('copy').deepcopy(contract)
            logger.debug(f"收到合约信息: {contract.local_symbol}")

            if self.event_bus and EVENT_BUS_AVAILABLE:
                try:
                    self.event_bus.publish(
                        'market.contract_received',
                        symbol=contract.local_symbol,
                        exchange=contract.exchange.value if hasattr(contract.exchange, 'value') else str(contract.exchange),
                        size=contract.size
                    )
                except Exception as e:
                    logger.error(f"发布合约信息事件失败: {e}")

        except Exception as e:
            logger.error(f"处理合约信息失败: {e}")

    def _on_connected(self):
        """连接成功回调"""
        try:
            logger.info("CTP行情服务器连接成功回调")

            if self.event_bus and EVENT_BUS_AVAILABLE:
                try:
                    self.event_bus.publish(
                        'market.connected',
                        interface_type='CTP',
                        server=self.config.quote_front
                    )
                except Exception as e:
                    logger.error(f"发布连接成功事件失败: {e}")

        except Exception as e:
            logger.error(f"处理CTP连接成功回调失败: {e}")

    def _on_disconnected(self):
        """连接断开回调"""
        try:
            logger.warning("CTP行情服务器连接断开回调")

            self._connected = False
            self._logged_in = False

            if self.event_bus and EVENT_BUS_AVAILABLE:
                try:
                    self.event_bus.publish(
                        'market.disconnected',
                        interface_type='CTP'
                    )
                except Exception as e:
                    logger.error(f"发布连接断开事件失败: {e}")

        except Exception as e:
            logger.error(f"处理CTP连接断开回调失败: {e}")
