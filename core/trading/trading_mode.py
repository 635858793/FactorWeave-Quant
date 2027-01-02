#!/usr/bin/env python3
"""
交易模式管理模块

提供统一的交易模式枚举、上下文管理和模式感知能力
支持回测、模拟交易、实盘交易三种模式的无缝切换
"""

from enum import Enum
from dataclasses import dataclass, field
from typing import Dict, Any, Optional
from datetime import datetime
import copy as _copy


class TradingMode(Enum):
    """交易模式枚举"""
    
    BACKTEST = "backtest"
    """回测模式：使用历史数据，完整计算，无性能压力"""
    
    PAPER = "paper"
    """模拟交易模式：使用实时数据，但不实际下单"""
    
    LIVE = "live"
    """实盘模式：使用实时数据，实际下单，性能敏感"""
    
    @property
    def is_backtest(self) -> bool:
        """是否为回测模式"""
        return self == TradingMode.BACKTEST
    
    @property
    def is_live(self) -> bool:
        """是否为实盘模式（包含模拟和实盘）"""
        return self in (TradingMode.PAPER, TradingMode.LIVE)
    
    @property
    def is_real_trading(self) -> bool:
        """是否为真实交易（仅实盘）"""
        return self == TradingMode.LIVE
    
    def get_description(self) -> str:
        """获取模式描述"""
        descriptions = {
            TradingMode.BACKTEST: "回测模式 - 使用历史数据，完整计算",
            TradingMode.PAPER: "模拟交易 - 实时数据，虚拟下单",
            TradingMode.LIVE: "实盘交易 - 实时数据，真实下单"
        }
        return descriptions.get(self, "未知模式")


_BOOL_KEYS = ('enable_lookahead','enable_auto_trading','enable_risk_control',
              'enable_logging','risk_check_enabled','use_realtime_data',
              'performance_critical','use_incremental','use_full_data')
_RATIO_KEYS = ('commission_rate','slippage','stop_loss','take_profit',
               'trailing_stop','position_ratio','single_stock_ratio')
_INT_KEYS = ('max_positions','lot_size')

_KNOWN_CONFIG_KEYS = frozenset(
    set(_BOOL_KEYS) | set(_RATIO_KEYS) | set(_INT_KEYS) |
    {'data_delay', 'symbol', 'mode', '_source', '_strategy',
     'start_date', 'end_date', 'enable_lookahead'})
_NONE_OK_KEYS = frozenset({'symbol', 'start_date', 'end_date', 'mode'})


def _validate_mode_config(config):
    """已知布尔键strict归一、数值键有限范围校验。
    未知键(含远键)拒绝假应用;显式None对数值/布尔键拒绝,不绕默认值。"""
    import math as _m
    from core.bool_parsing import strict_bool as _sb
    _unknown = set(config) - _KNOWN_CONFIG_KEYS
    if _unknown:
        raise ValueError(f'ModeContext未知配置键拒绝假应用: {sorted(map(str, _unknown))}')
    for _k, _v in config.items():
        if _v is None and _k not in _NONE_OK_KEYS:
            raise ValueError(f'ModeContext配置{_k}显式None拒绝绕默认值')
    from core.bool_parsing import is_valid_bool_value as _ivb
    for _k in _BOOL_KEYS:
        if _k in config and config[_k] is not None:
            # 安全开关非法值不得静默关风控:enable_risk_control/
            # risk_check_enabled 非法 fail-closed 默认 True(显式 false 才关)
            _safety = _k in ('enable_risk_control', 'risk_check_enabled')
            config[_k] = _sb(config[_k], default=_safety) if _ivb(config[_k]) else _safety
    config['enable_lookahead'] = False  # 未来函数永关
    for _k in _RATIO_KEYS:
        if _k in config and config[_k] is not None:
            _v = config[_k]
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or not _m.isfinite(_v) or not (0 <= _v <= 1):
                raise ValueError(f'ModeContext配置{_k}须有限[0,1]: {_v!r}')
    for _k in _INT_KEYS:
        if _k in config and config[_k] is not None:
            _v = config[_k]
            if isinstance(_v, bool) or not isinstance(_v, int) or _v <= 0:
                raise ValueError(f'ModeContext配置{_k}须正整数: {_v!r}')
    if 'symbol' in config and config['symbol'] is not None:
        _sym = config['symbol']
        from core.symbol_identity import is_valid_identity_value as _iiv_sym
        if not _iiv_sym(_sym) or any(_c.isspace() for _c in _sym.strip()):
            raise ValueError(f'ModeContext配置symbol须非空非占位字符串: {_sym!r}')
        config['symbol'] = _sym.strip()
    for _sk in ('_source', '_strategy'):
        if _sk in config and config[_sk] is not None:
            _sv = config[_sk]
            if not isinstance(_sv, str) or not _sv.strip():
                raise ValueError(f'ModeContext配置{_sk}须非空字符串: {_sv!r}')
            # 来源系统所有:外部声明一律标注未验证,不得编造实测来源;
            # 系统内置文案(默认参数/继承Paper)原样保留
            if not _sv.startswith(('默认参数(', '继承Paper Trading',
                                   '未验证来源声明:')):
                config[_sk] = f'未验证来源声明: {_sv.strip()}'
    # 日期类型规范化:date/datetime/ISO/YYYMMDD统一ISO日期字符串
    for _dk in ('start_date', 'end_date'):
        if _dk in config and config[_dk] is not None:
            _dv = config[_dk]
            from datetime import date as _date_cls, datetime as _dt_cls
            if isinstance(_dv, bool):
                raise ValueError(f'ModeContext配置{_dk}日期类型非法: {_dv!r}')
            if isinstance(_dv, _dt_cls):
                config[_dk] = _dv.date().isoformat()
            elif isinstance(_dv, _date_cls):
                config[_dk] = _dv.isoformat()
            elif isinstance(_dv, int):
                _ds = str(_dv)
                if len(_ds) != 8:
                    raise ValueError(f'ModeContext配置{_dk}须YYYYMMDD: {_dv!r}')
                try:
                    config[_dk] = _dt_cls.strptime(_ds, '%Y%m%d').date().isoformat()
                except Exception:
                    raise ValueError(f'ModeContext配置{_dk}非法日历日期: {_dv!r}')
            elif isinstance(_dv, str):
                _ds = _dv.strip()
                if _ds.isdigit() and len(_ds) == 8:
                    try:
                        config[_dk] = _dt_cls.strptime(_ds, '%Y%m%d').date().isoformat()
                    except Exception:
                        raise ValueError(f'ModeContext配置{_dk}非法日历日期: {_dv!r}')
                else:
                    try:
                        config[_dk] = _dt_cls.fromisoformat(_ds).date().isoformat()
                    except Exception:
                        raise ValueError(f'ModeContext配置{_dk}不可解析日期: {_dv!r}')
            else:
                raise ValueError(f'ModeContext配置{_dk}日期类型非法: {type(_dv).__name__}')
    if 'data_delay' in config and config['data_delay'] is not None:
        _v = config['data_delay']
        if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                or not _m.isfinite(_v) or _v < 0:
            raise ValueError(f'ModeContext配置data_delay须有限非负: {_v!r}')
    return config


@dataclass
class ModeContext:
    """
    交易模式上下文
    
    封装当前交易模式及其相关配置，提供模式感知能力
    """
    
    mode: TradingMode
    """当前交易模式"""
    
    config: Dict[str, Any] = field(default_factory=dict)
    """模式相关配置"""
    
    start_time: datetime = field(default_factory=datetime.now)
    """模式启动时间"""
    
    metadata: Dict[str, Any] = field(default_factory=dict)
    """元数据（用于扩展）"""

    def __post_init__(self):
        if not isinstance(self.mode, TradingMode):
            raise ValueError(f'ModeContext.mode须TradingMode枚举: {self.mode!r}')
        if not isinstance(self.config, dict):
            raise ValueError('ModeContext.config须dict')
        if not isinstance(self.metadata, dict):
            raise ValueError('ModeContext.metadata须dict')
        self.metadata=_copy.deepcopy(self.metadata)
        self.config = _validate_mode_config(_copy.deepcopy(self.config))
        _cm=self.config.get('mode')
        if _cm is not None:
            _cmv=_cm.value if isinstance(_cm,TradingMode) else str(_cm)
            if _cmv!=self.mode.value:
                raise ValueError(f'ModeContext config.mode与mode冲突: {_cmv!r} vs {self.mode.value!r}')
        # metadata保留键互核:不得用metadata伪造mode/type/is_live/symbol/日期
        _md = self.metadata
        for _rk in ('mode', 'trading_mode'):
            if _rk in _md and _md[_rk] is not None:
                if not isinstance(_md[_rk], (TradingMode, str)):
                    raise ValueError(f'ModeContext metadata.{_rk}类型非法: {_md[_rk]!r}')
                _mv = _md[_rk].value if isinstance(_md[_rk], TradingMode) else str(_md[_rk]).strip().lower()
                if _mv != self.mode.value:
                    raise ValueError(f'ModeContext metadata.{_rk}与mode冲突: {_md[_rk]!r} vs {self.mode.value!r}')
        if 'type' in _md and _md['type'] is not None:
            _type_ok = {'backtest': ('backtest',), 'paper': ('paper', 'paper_trading'),
                        'live': ('live', 'live_trading')}[self.mode.value]
            if not isinstance(_md['type'], str) or str(_md['type']).strip().lower() not in _type_ok:
                raise ValueError(f"ModeContext metadata.type与mode冲突: {_md['type']!r} vs {self.mode.value!r}")
        for _bk, _expect in (('is_live', self.mode.is_live),
                             ('is_real_trading', self.mode.is_real_trading),
                             ('is_backtest', self.mode.is_backtest)):
            if _bk in _md and _md[_bk] is not None:
                from core.bool_parsing import strict_bool as _sb_md, is_valid_bool_value as _ivb_md
                if not _ivb_md(_md[_bk]) or _sb_md(_md[_bk]) != _expect:
                    raise ValueError(f'ModeContext metadata.{_bk}与mode冲突: {_md[_bk]!r}')
        # metadata-only 保留键独立校验:config 无对应键时也不得放行
        # symbol=12345/占位、未来/倒置日期(迭代207)
        if 'symbol' in _md and _md['symbol'] is not None:
            from core.symbol_identity import is_valid_identity_value as _iiv_md
            if not _iiv_md(_md['symbol']):
                raise ValueError(
                    f"ModeContext metadata.symbol须非空非占位字符串: {_md['symbol']!r}")
            _md['symbol'] = _md['symbol'].strip()
            if self.config.get('symbol') is not None \
                    and _md['symbol'] != str(self.config.get('symbol')).strip():
                raise ValueError('ModeContext metadata.symbol与config.symbol冲突')
        _md_dates = {}
        for _dk in ('start_date', 'end_date'):
            if _dk in _md and _md[_dk] is not None:
                _probe = _validate_mode_config({_dk: _md[_dk]})
                _md_dates[_dk] = _probe[_dk]
                _md[_dk] = _probe[_dk]
                if self.config.get(_dk) is not None \
                        and _probe[_dk] != self.config.get(_dk):
                    raise ValueError(f'ModeContext metadata.{_dk}与config冲突')
        from datetime import date as _date_md
        for _dk, _dv in _md_dates.items():
            if datetime.fromisoformat(str(_dv)[:19]).date() > _date_md.today():
                raise ValueError(f'ModeContext metadata.{_dk}未来日期拒绝: {_dv!r}')
        _eff_sd = _md_dates.get('start_date', self.config.get('start_date'))
        _eff_ed = _md_dates.get('end_date', self.config.get('end_date'))
        if _eff_sd and _eff_ed and str(_eff_sd) > str(_eff_ed):
            raise ValueError('ModeContext start_date>end_date倒置拒绝(metadata)')
        if 'enable_lookahead' in _md and _md['enable_lookahead'] not in (None, False, 0, 'false', '0'):
            raise ValueError('ModeContext metadata.enable_lookahead未来函数永关')
        _sd,_ed=self.config.get('start_date'),self.config.get('end_date')
        from datetime import date as _date
        _parsed={}
        for _k,_v in (('start_date',_sd),('end_date',_ed)):
            if _v is not None:
                try: _parsed[_k]=datetime.fromisoformat(str(_v)[:19]).date()
                except Exception: raise ValueError(f'ModeContext {_k}不可解析: {_v!r}')
                if _parsed[_k]>_date.today():
                    raise ValueError(f'ModeContext {_k}未来日期拒绝: {_v!r}')
        if 'start_date' in _parsed and 'end_date' in _parsed and _parsed['start_date']>_parsed['end_date']:
            raise ValueError('ModeContext start_date>end_date倒置拒绝')
        if isinstance(self.start_time, str):
            try:
                self.start_time = datetime.fromisoformat(self.start_time.strip())
            except Exception:
                raise ValueError(f'ModeContext.start_time不可解析: {self.start_time!r}')
        from datetime import date as _date_st
        if isinstance(self.start_time, _date_st) and not isinstance(self.start_time, datetime):
            self.start_time = datetime(self.start_time.year, self.start_time.month, self.start_time.day)
        if not isinstance(self.start_time, datetime):
            raise ValueError(f'ModeContext.start_time须datetime: {self.start_time!r}')
        _now=datetime.now(self.start_time.tzinfo) if getattr(self.start_time,'tzinfo',None) else datetime.now()
        if (self.start_time-_now).total_seconds()>300:
            raise ValueError('ModeContext.start_time未来拒绝')
    
    @classmethod
    def create_backtest(cls, 
                       start_date: Optional[str] = None,
                       end_date: Optional[str] = None,
                       **kwargs) -> 'ModeContext':
        """
        创建回测模式上下文
        
        Args:
            start_date: 回测开始日期
            end_date: 回测结束日期
            **kwargs: 其他配置
            
        Returns:
            回测模式上下文
        """
        config = {
            'start_date': start_date,
            'end_date': end_date,
            'use_full_data': True,
            'enable_lookahead': False,
            'data_delay': 0,
        }
        config.update(kwargs)
        _validate_mode_config(config)
        return cls(
            mode=TradingMode.BACKTEST,
            config=config,
            metadata={'type': 'backtest'}
        )
    
    @classmethod
    def create_paper(cls,
                    symbol: Optional[str] = None,
                    **kwargs) -> 'ModeContext':
        """
        创建模拟交易上下文
        
        Args:
            symbol: 交易标的
            **kwargs: 其他配置
            
        Returns:
            模拟交易上下文
        """
        config = {
            'symbol': symbol,
            'use_realtime_data': True,
            'enable_auto_trading': False,
            'risk_check_enabled': True,
            'commission_rate': 0.0003,
            'slippage': 0.0001,
            'stop_loss': 0.05,
            'take_profit': 0.12,
            'trailing_stop': 0.03,
            'position_ratio': 0.30,
            'single_stock_ratio': 0.15,
            'max_positions': 5,
            'lot_size': 100,
            '_strategy': 'MA5/MA20金叉死叉+止损止盈+仓位风控',
            '_source': '默认参数(未经验证,不得当实测绩效)',
        }
        _user_source = kwargs.pop('_source', None)
        kwargs.pop('_strategy', None)
        config.update(kwargs)
        if _user_source is not None:
            config['_source'] = _user_source  # _validate 标注未验证
        _validate_mode_config(config)
        return cls(
            mode=TradingMode.PAPER,
            config=config,
            metadata={'type': 'paper_trading'}
        )
    
    @classmethod
    def create_live(cls,
                   symbol: Optional[str] = None,
                   **kwargs) -> 'ModeContext':
        """
        创建实盘交易上下文
        
        Args:
            symbol: 交易标的
            **kwargs: 其他配置
            
        Returns:
            实盘交易上下文
        """
        config = {
            'symbol': symbol,
            'use_realtime_data': True,
            'enable_auto_trading': True,
            'risk_check_enabled': True,
            'performance_critical': True,
            'use_incremental': True,
            'commission_rate': 0.0003,
            'slippage': 0.0001,
            'stop_loss': 0.05,
            'take_profit': 0.12,
            'trailing_stop': 0.03,
            'position_ratio': 0.30,
            'single_stock_ratio': 0.15,
            'max_positions': 5,
            'lot_size': 100,
            '_source': '默认参数(未经验证,不得当实测绩效)',
        }
        _user_source = kwargs.pop('_source', None)
        kwargs.pop('_strategy', None)
        config.update(kwargs)
        if _user_source is not None:
            config['_source'] = _user_source  # _validate 标注未验证
        _validate_mode_config(config)
        return cls(
            mode=TradingMode.LIVE,
            config=config,
            metadata={'type': 'live_trading'}
        )
    
    def is_backtest(self) -> bool:
        """是否为回测模式"""
        return self.mode.is_backtest
    
    def is_live(self) -> bool:
        """是否为实盘模式（包含模拟和实盘）"""
        return self.mode.is_live
    
    def is_real_trading(self) -> bool:
        """是否为真实交易（仅实盘）"""
        return self.mode.is_real_trading
    
    def get_config(self, key: str, default: Any = None) -> Any:
        """获取配置项"""
        return _copy.deepcopy(self.config.get(key, default))  # 活引用防毒化
    
    def set_config(self, key: str, value: Any) -> None:
        """设置配置项(未来函数永关/布尔归一/数值校验,失败不落)"""
        if key not in _KNOWN_CONFIG_KEYS:
            raise ValueError(f'ModeContext未知配置键拒绝假应用: {key!r}')
        _probe = _validate_mode_config({key: _copy.deepcopy(value)})
        _new_cfg = _copy.deepcopy(self.config); _new_cfg[key]=_probe[key]
        # 整表复核:mode冲突/start-end跨字段/未来日期,失败不落
        ModeContext(mode=self.mode, config=_new_cfg, start_time=self.start_time, metadata=self.metadata)
        self.config = _new_cfg
    
    def get_metadata(self, key: str, default: Any = None) -> Any:
        """获取元数据"""
        return _copy.deepcopy(self.metadata.get(key, default))
    
    def set_metadata(self, key: str, value: Any) -> None:
        """设置元数据(保留键互核,失败不落)"""
        _new_md = _copy.deepcopy(self.metadata)
        _new_md[key] = _copy.deepcopy(value)
        ModeContext(mode=self.mode, config=_copy.deepcopy(self.config),
                    start_time=self.start_time, metadata=_new_md)
        self.metadata = _new_md
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'mode': self.mode.value,
            'config': _copy.deepcopy(self.config),
            'start_time': self.start_time.isoformat(),
            'metadata': _copy.deepcopy(self.metadata)
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'ModeContext':
        """从字典创建。config 非 dict 静默变 {} 会让 live 上下文假恢复
        成默认配置;顶层未知键忽略同理掩盖损坏存档,一律 raise。"""
        if not isinstance(data, dict):
            raise ValueError(f'ModeContext.from_dict 须 dict,收到{type(data).__name__}')
        _unknown = set(data) - {'mode', 'config', 'start_time', 'metadata'}
        if _unknown:
            raise ValueError(f'ModeContext 未知顶层键拒绝假恢复: {sorted(map(str, _unknown))}')
        if 'config' in data and not isinstance(data['config'], dict):
            raise ValueError(
                f"ModeContext config 须 dict,收到{type(data['config']).__name__}拒绝静默变空")
        if 'metadata' in data and not isinstance(data['metadata'], dict):
            raise ValueError(
                f"ModeContext metadata 须 dict,收到{type(data['metadata']).__name__}")
        mode = TradingMode(data['mode'])
        _cfg = _copy.deepcopy(data.get('config', {}))
        _validate_mode_config(_cfg)
        data = {**data, 'config': _cfg}
        context = cls(
            mode=mode,
            config=_copy.deepcopy(data.get('config', {})),
            metadata=_copy.deepcopy(data.get('metadata', {}))
        )
        if 'start_time' not in data:
            raise ValueError('start_time缺失拒绝冒充新鲜上下文')
        try:
            context.start_time = datetime.fromisoformat(data['start_time'])
        except Exception as e:
            raise ValueError(f"start_time解析失败拒绝冒充新鲜上下文: {data['start_time']!r}") from e
        from datetime import timedelta as _td, timezone as _tz
        _now = datetime.now(_tz.utc) if context.start_time.tzinfo else datetime.now()
        if context.start_time > _now+_td(seconds=60):
            raise ValueError('start_time未来戳拒绝')
        return context


class ModeAwareMixin:
    """
    模式感知混入类
    
    为策略、引擎等组件提供模式感知能力
    """
    
    def __init__(self, *args, **kwargs):
        self._mode_context: Optional[ModeContext] = None
        super().__init__(*args, **kwargs)
    
    @property
    def mode_context(self) -> Optional[ModeContext]:
        """获取模式上下文(副本,外部改写不得毒化模式面)"""
        return __import__('copy').deepcopy(self._mode_context)
    
    @mode_context.setter
    def mode_context(self, context: ModeContext) -> None:
        """设置模式上下文:非 ModeContext 拒绝(不留半状态);
        回调失败回滚旧上下文,不得已切 LIVE 后报错。"""
        if context is not None and not isinstance(context, ModeContext):
            raise TypeError(
                f'mode_context须ModeContext或None: {type(context).__name__}')
        _prev = getattr(self, '_mode_context', None)
        self._mode_context = __import__('copy').deepcopy(context)
        _snapshot = __import__('copy').deepcopy(self._mode_context)
        try:
            # iter214:回调只拿深拷贝,不得拿到内部活上下文把纸面改
            # 实盘/开 enable_lookahead;回调内篡改内部引用亦回滚快照。
            self._on_mode_changed(__import__('copy').deepcopy(self._mode_context))
        except Exception:
            self._mode_context = _prev
            raise
        if self._mode_context != _snapshot:
            self._mode_context = _snapshot

    def set_mode_context(self, context: ModeContext) -> None:
        """设置模式上下文（方法形式，兼容旧接口）"""
        self.mode_context = context

    @property
    def trading_mode(self) -> Optional[TradingMode]:
        """获取当前交易模式"""
        return self._mode_context.mode if self._mode_context else None
    
    def is_backtest_mode(self) -> bool:
        """是否为回测模式"""
        return self._mode_context.is_backtest() if self._mode_context else False
    
    def is_live_mode(self) -> bool:
        """是否为实盘模式"""
        return self._mode_context.is_live() if self._mode_context else False
    
    def is_real_trading_mode(self) -> bool:
        """是否为真实交易模式"""
        return self._mode_context.is_real_trading() if self._mode_context else False
    
    def get_mode_config(self, key: str, default: Any = None) -> Any:
        """获取模式配置"""
        if self._mode_context:
            return self._mode_context.get_config(key, default)
        return default
    
    def _on_mode_changed(self, new_context: ModeContext) -> None:
        """
        模式切换回调
        
        子类可重写此方法以响应模式变化
        
        Args:
            new_context: 新的模式上下文
        """
        pass


def get_mode_description(mode: TradingMode) -> str:
    """
    获取模式描述
    
    Args:
        mode: 交易模式
        
    Returns:
        模式描述字符串
    """
    return mode.get_description()


def create_mode_context(mode_str: str, **kwargs) -> ModeContext:
    """
    根据字符串创建模式上下文
    
    Args:
        mode_str: 模式字符串 ('backtest', 'paper', 'live')
        **kwargs: 配置参数
        
    Returns:
        模式上下文
    """
    mode_map = {
        'backtest': ModeContext.create_backtest,
        'paper': ModeContext.create_paper,
        'live': ModeContext.create_live,
    }
    
    if mode_str not in mode_map:
        raise ValueError(f"未知的交易模式：{mode_str}，支持的：{list(mode_map.keys())}")
    
    return mode_map[mode_str](**kwargs)


# 导出常用符号
__all__ = [
    'TradingMode',
    'ModeContext',
    'ModeAwareMixin',
    'get_mode_description',
    'create_mode_context',
]
