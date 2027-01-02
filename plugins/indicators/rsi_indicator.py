"""
RSI指标插件示例（V2 接口）

- 不再使用旧装饰器/旧接口
- 使用 V2 接口：core.indicator_strategy_extensions.IIndicatorPluginV2
- 配置以 JSON 统一管理
"""

import numpy as np
import pandas as pd
from typing import Dict, Any, Optional
from PyQt5.QtWidgets import QWidget, QFormLayout, QSpinBox, QDoubleSpinBox

from core.indicator_strategy_extensions import IIndicatorPluginV2
from core.data_source_extensions import PluginInfo
from core.plugin_types import PluginType

def _validate_indicator_input(data):
    """身份(大小写/别名)/日期列与索引互核/attrs降级门;返回 close 实际列名。
    complete 垃圾值 fail-closed:未评估不得默认完整出指标。"""
    import re as _re
    def _canon(c):
        if not isinstance(c, str):
            return c
        _k = _re.sub(r'[^0-9a-z\u4e00-\u9fff]', '', c.strip().lower())
        return {'symbol': 'symbol', 'code': 'code', 'stockcode': 'stock_code',
                'tscode': 'ts_code', 'ticker': 'ticker',
                'securitycode': 'stock_code', 'date': 'date',
                'datetime': 'datetime', 'tradedate': 'trade_date',
                'tradingdate': 'trade_date', 'timestamp': 'timestamp',
                'reportdate': 'report_date', 'announcedate': 'announce_date',
                'announcementdate': 'announcement_date',
                'disclosuredate': 'disclosure_date', '日期': 'date',
                '报告期': 'report_date', 'close': 'close',
                'closingprice': 'close', '收盘': 'close',
                '收盘价': 'close'}.get(_k, c)
    from core.symbol_identity import validate_identity_columns as _vic, identity_conflict as _ic
    _vic(data)
    _id_cols = [c for c in data.columns
                if _canon(c) in ('symbol', 'code', 'stock_code', 'ts_code', 'ticker')]
    _id_vals = []
    for _c in _id_cols:
        _raw = list(data[_c])
        if any(v is None or str(v).strip() in ('', 'nan', 'None', 'NaN', '<NA>')
               for v in _raw):
            raise ValueError(f'指标身份列{_c}含空身份行,拒绝串号')
        _uniq = list(dict.fromkeys(str(v).strip() for v in _raw))
        if len(_uniq) != 1:
            raise ValueError(f'指标身份列{_c}多标的面板,拒绝串联计算: {_uniq[:5]!r}')
        _id_vals.append(_uniq[0])
    if _id_vals and _ic(_id_vals):
        raise ValueError(f'指标身份列互斥,拒绝串号: {_id_vals!r}')
    if data.index.has_duplicates or not data.index.is_monotonic_increasing:
        raise ValueError("指标数据索引重复/非单调,拒绝串联计算")
    from core.future_gate import axis_has_future as _ahf221
    if isinstance(data.index, pd.DatetimeIndex) and _ahf221(data.index):
        raise ValueError("指标数据含未来时间戳,拒绝计算")
    _attrs = getattr(data, 'attrs', {}) or {}
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    for _k in ('degraded', 'partial', 'stale', 'is_degraded'):
        if _k in _attrs and _attrs[_k] is not None and (not _ivb(_attrs[_k]) or _sb(_attrs[_k])):
            raise ValueError(f"指标输入attrs标记{_k}降级/未评估,拒绝计算")
    if _attrs.get('error'):
        raise ValueError(f"指标输入attrs带error,拒绝计算: {_attrs.get('error')}")
    if str(_attrs.get('status') or '').strip().lower() in ('degraded', 'partial', 'stale', 'error', 'failed'):
        raise ValueError("指标输入attrs status降级,拒绝计算")
    if 'complete' in _attrs and _attrs['complete'] is not None and \
            (not _ivb(_attrs['complete']) or not _sb(_attrs['complete'])):
        raise ValueError("指标输入attrs complete非真/未评估,拒绝计算")
    _date_canon = ('date', 'datetime', 'trade_date', 'timestamp', 'report_date',
                   'announce_date', 'announcement_date', 'disclosure_date')
    _parsed_dates = {}
    for _c in data.columns:
        if _canon(_c) in _date_canon and len(data):
            _parsed = pd.to_datetime(data[_c], errors='coerce')
            if _parsed.isna().any():
                raise ValueError(f"指标日期列{_c}含无效日期,拒绝计算")
            _idx = pd.DatetimeIndex(_parsed)
            _naive = _idx.tz_localize(None) if _idx.tz is not None else _idx
            if not _naive.is_monotonic_increasing or (
                    _naive.has_duplicates
                    and not isinstance(data.index, pd.DatetimeIndex)):
                raise ValueError(f"指标日期列{_c}重复/非单调(降序),拒绝串联计算")
            from core.future_gate import axis_has_future as _ahf221
            if _ahf221(_parsed, date_only=_c in ('date','trade_date')):
                raise ValueError(f"指标日期列{_c}含未来日期,拒绝计算")
            _parsed_dates[_c] = _naive.normalize()
    _date_vals = list(_parsed_dates.values())
    for _other in _date_vals[1:]:
        if (_other != _date_vals[0]).any():
            raise ValueError("指标日期别名列冲突,拒绝计算")
    if _date_vals and isinstance(data.index, pd.DatetimeIndex) and len(data):
        _didx = data.index.tz_localize(None) if data.index.tz is not None else data.index
        if (_didx.normalize() != _date_vals[0]).any():
            raise ValueError("指标日期列与DatetimeIndex冲突,拒绝计算")
    _close_cols = [c for c in data.columns if _canon(c) == 'close']
    if len(_close_cols) != 1:
        raise ValueError(f"指标须恰一close列(大小写/别名): {_close_cols!r}")
    return _close_cols[0]

class RSIIndicatorPlugin(IIndicatorPluginV2):
    """RSI 指标插件（V2）"""

    def __init__(self):
        self._config: Dict[str, Any] = {
            'period': 14,
            'overbought_level': 70.0,
            'oversold_level': 30.0
        }
        self._initialized: bool = False
        self.plugin_type = PluginType.INDICATOR

    def get_plugin_info(self) -> PluginInfo:
        return PluginInfo(
            id="indicator.rsi",
            name="RSI指标",
            version="2.0.0",
            description="相对强弱指标(RSI)，用于判断超买超卖状态",
            author="FactorWeave 团队",
            supported_asset_types=[],
            supported_data_types=[],
            capabilities={
                "indicators": ["RSI"],
                "parameters": ["period", "overbought_level", "oversold_level"],
                "signal_types": ["overbought", "oversold", "neutral"],
                "real_time_support": True
            }
        )

    def get_config_schema(self) -> Dict[str, Any]:
        return {
            'type': 'object',
            'properties': {
                'period': {'type': 'integer', 'minimum': 2, 'maximum': 100, 'default': 14, 'title': 'RSI周期'},
                'overbought_level': {'type': 'number', 'minimum': 50.0, 'maximum': 90.0, 'default': 70.0, 'title': '超买水平'},
                'oversold_level': {'type': 'number', 'minimum': 10.0, 'maximum': 50.0, 'default': 30.0, 'title': '超卖水平'}
            },
            'required': ['period', 'overbought_level', 'oversold_level'],
            'additionalProperties': False
        }

    def validate_config(self, config: Dict[str, Any]) -> bool:
        try:
            if set(config) - {'period', 'overbought_level', 'oversold_level'}:
                return False
            period = config.get('period', 14)
            if isinstance(period, bool) or not isinstance(period, int):
                return False
            overbought = config.get('overbought_level', 70.0)
            oversold = config.get('oversold_level', 30.0)
            if any(isinstance(v, bool) or not isinstance(v, (int, float))
                   for v in (overbought, oversold)):
                return False
            overbought, oversold = float(overbought), float(oversold)
            if not (2 <= period <= 100):
                return False
            if not (50.0 <= overbought <= 90.0):
                return False
            if not (10.0 <= oversold <= 50.0):
                return False
            if overbought <= oversold:
                return False
            return True
        except Exception:
            return False

    def initialize(self, config: Dict[str, Any]) -> bool:
        try:
            merged = {**self._config, **(config or {})}
            if not self.validate_config(merged):
                self._initialized=False  # 重初始化失败不留陈旧参数冒充已应用
                return False
            self._config = merged
            self._initialized = True
            return True
        except Exception:
            self._initialized = False  # 异常重初始化不留旧参数可算
            return False

    def shutdown(self) -> None:
        self._initialized = False

    def calculate(self, data: pd.DataFrame, **params) -> Dict[str, pd.Series]:
        if not self._initialized:
            raise RuntimeError("RSI 指标未初始化")
        unknown=set(params)-{'period','overbought_level','oversold_level'}
        if unknown: raise ValueError(f'未知参数: {sorted(unknown)}')
        _merged = {**self._config, **params}
        if not self.validate_config(_merged):
            raise ValueError(f"RSI参数非法/超上限: {_merged}")
        period = _merged['period']
        if len(data) < period + 1:
            raise ValueError(f"数据长度不足，需要至少{period + 1}个数据点")
        _close_col = _validate_indicator_input(data)
        _close_raw = data[_close_col]
        if _close_raw.dtype == bool or (_close_raw.dtype == object and any(isinstance(v, bool) for v in _close_raw)):
            raise ValueError("指标close bool非法")
        _close_v = _close_raw.astype(float)
        if not np.isfinite(_close_v.values).all() or (_close_v <= 0).any():
            raise ValueError("指标close非有限/非正,拒绝计算")
        from core.indicators.indicators_algorithm import calc_rsi
        _rsi = calc_rsi(data[_close_col].astype(float), period)
        _signal = pd.Series('neutral', index=_rsi.index, dtype=object)
        _signal[_rsi >= _merged['overbought_level']] = 'overbought'
        _signal[_rsi <= _merged['oversold_level']] = 'oversold'
        _signal[_rsi.isna()] = None
        return {'rsi': _rsi, 'signal': _signal}

    def create_config_widget(self, parent: Optional[QWidget] = None) -> QWidget:
        widget = QWidget(parent)
        layout = QFormLayout(widget)
        period_spinbox = QSpinBox()
        period_spinbox.setRange(2, 100)
        period_spinbox.setValue(self._config['period'])
        overbought_spinbox = QDoubleSpinBox()
        overbought_spinbox.setRange(50.0, 90.0)
        overbought_spinbox.setSingleStep(1.0)
        overbought_spinbox.setValue(self._config['overbought_level'])
        oversold_spinbox = QDoubleSpinBox()
        oversold_spinbox.setRange(10.0, 50.0)
        oversold_spinbox.setSingleStep(1.0)
        oversold_spinbox.setValue(self._config['oversold_level'])
        layout.addRow("RSI周期:", period_spinbox)
        layout.addRow("超买水平:", overbought_spinbox)
        layout.addRow("超卖水平:", oversold_spinbox)

        def on_change():
            new_cfg = {
                'period': period_spinbox.value(),
                'overbought_level': overbought_spinbox.value(),
                'oversold_level': oversold_spinbox.value()
            }
            if self.validate_config(new_cfg):
                self._config.update(new_cfg)
            else:
                for _spin,_k in ((period_spinbox,'period'),(overbought_spinbox,'overbought_level'),(oversold_spinbox,'oversold_level')):
                    _spin.blockSignals(True); _spin.setValue(self._config[_k]); _spin.blockSignals(False)
        period_spinbox.valueChanged.connect(on_change)
        overbought_spinbox.valueChanged.connect(on_change)
        oversold_spinbox.valueChanged.connect(on_change)
        return widget
