"""
MACD指标插件示例（V2 接口）

与系统的新插件框架对齐：
- 不再使用旧装饰器/旧接口
- 使用 V2 接口：core.indicator_strategy_extensions.IIndicatorPluginV2
- 配置以 JSON 统一管理
"""

import numpy as np
import pandas as pd
from typing import Dict, Any, Optional

from PyQt5.QtWidgets import QWidget, QFormLayout, QSpinBox

from core.indicator_strategy_extensions import IIndicatorPluginV2
from core.data_source_extensions import PluginInfo
from core.plugin_types import PluginType

class MACDIndicatorPlugin(IIndicatorPluginV2):
    """MACD 指标插件（V2）"""

    def __init__(self):
        self._config: Dict[str, Any] = {
            'fast_period': 12,
            'slow_period': 26,
            'signal_period': 9
        }
        self._initialized: bool = False
        self.plugin_type = PluginType.INDICATOR

    def get_plugin_info(self) -> PluginInfo:
        return PluginInfo(
            id="indicator.macd",
            name="MACD指标",
            version="2.0.0",
            description="移动平均收敛发散指标(MACD)，用于分析趋势与信号",
            author="FactorWeave 团队",
            supported_asset_types=[],
            supported_data_types=[],
            capabilities={
                "indicators": ["MACD", "MACD_SIGNAL", "MACD_HIST"],
                "parameters": ["fast_period", "slow_period", "signal_period"],
                "real_time_support": True
            }
        )

    def get_config_schema(self) -> Dict[str, Any]:
        return {
            'type': 'object',
            'properties': {
                'fast_period': {
                    'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 12, 'title': '快速EMA周期'
                },
                'slow_period': {
                    'type': 'integer', 'minimum': 1, 'maximum': 200, 'default': 26, 'title': '慢速EMA周期'
                },
                'signal_period': {
                    'type': 'integer', 'minimum': 1, 'maximum': 50, 'default': 9, 'title': '信号线EMA周期'
                }
            },
            'required': ['fast_period', 'slow_period', 'signal_period'],
            'additionalProperties': False
        }

    def validate_config(self, config: Dict[str, Any]) -> bool:
        try:
            if set(config) - {'fast_period', 'slow_period', 'signal_period'}:
                return False
            _vals = [config.get(k, d) for k, d in
                     (('fast_period', 12), ('slow_period', 26), ('signal_period', 9))]
            if any(isinstance(v, bool) or not isinstance(v, int) for v in _vals):
                return False
            fast_period, slow_period, signal_period = _vals
            if not (1 <= fast_period <= 100):
                return False
            if not (1 <= slow_period <= 200):
                return False
            if not (1 <= signal_period <= 50):
                return False
            if fast_period >= slow_period:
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
            return False

    def shutdown(self) -> None:
        self._initialized = False

    def calculate(self, data: pd.DataFrame, **params) -> Dict[str, pd.Series]:
        if not self._initialized:
            raise RuntimeError("MACD 指标未初始化")
        unknown=set(params)-{'fast_period','slow_period','signal_period'}
        if unknown: raise ValueError(f'未知参数: {sorted(unknown)}')
        _merged = {**self._config, **params}
        if not self.validate_config(_merged):
            raise ValueError(f"MACD参数非法/超上限: {_merged}")
        fast_period = _merged['fast_period']
        slow_period = _merged['slow_period']
        signal_period = _merged['signal_period']
        if len(data) < slow_period:
            raise ValueError(f"数据长度不足，需要至少{slow_period}个数据点")
        # 身份/时序门:多标的面板串联计算拒绝,重复/未来索引拒绝
        from core.symbol_identity import validate_identity_columns as _vic
        _vic(data)
        if data.index.has_duplicates or not data.index.is_monotonic_increasing:
            raise ValueError("指标数据索引重复/非单调,拒绝串联计算")
        if isinstance(data.index, pd.DatetimeIndex) and len(data) and \
                data.index.max() > pd.Timestamp.now(tz=data.index.tz) + pd.Timedelta(hours=1):
            raise ValueError("指标数据含未来时间戳,拒绝计算")
        # attrs降级门+全日期别名列未来门:降级/未来数据不计算冒充正常指标
        _attrs = getattr(data, 'attrs', {}) or {}
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        for _k in ('degraded', 'partial', 'stale', 'is_degraded'):
            if _k in _attrs and _attrs[_k] is not None and (not _ivb(_attrs[_k]) or _sb(_attrs[_k])):
                raise ValueError(f"指标输入attrs标记{_k}降级,拒绝计算")
        if _attrs.get('error'):
            raise ValueError(f"指标输入attrs带error,拒绝计算: {_attrs.get('error')}")
        if str(_attrs.get('status') or '').strip().lower() in ('degraded', 'partial', 'stale', 'error', 'failed'):
            raise ValueError("指标输入attrs status降级,拒绝计算")
        if 'complete' in _attrs and _attrs['complete'] is not None and not _sb(_attrs['complete'], default=True):
            raise ValueError("指标输入attrs complete=False,拒绝计算")
        for _dc in ('date', 'datetime', 'trade_date', 'timestamp', 'report_date',
                    'announce_date', 'announcement_date', 'disclosure_date', '日期', '报告期'):
            if _dc in data.columns and len(data):
                _parsed = pd.to_datetime(data[_dc], errors='coerce')
                if _parsed.isna().any():
                    raise ValueError(f"指标日期列{_dc}含无效日期,拒绝计算")
                _max = _parsed.max()
                _now = pd.Timestamp.now(tz=getattr(_parsed.dtype, 'tz', None))
                if _max > _now + pd.Timedelta(hours=1):
                    raise ValueError(f"指标日期列{_dc}含未来日期,拒绝计算")
        _close_raw = data['close']
        if _close_raw.dtype == bool or (_close_raw.dtype == object and any(isinstance(v, bool) for v in _close_raw)):
            raise ValueError("指标close bool非法")
        _close_v = _close_raw.astype(float)
        if not np.isfinite(_close_v.values).all() or (_close_v <= 0).any():
            raise ValueError("指标close非有限/非正,拒绝计算")
        from core.indicators.indicators_algorithm import calc_macd
        macd_line,signal_line,histogram=calc_macd(data['close'].astype(float),fast_period,slow_period,signal_period)
        return {'macd':macd_line,'signal':signal_line,'histogram':histogram}

    def _calculate_ema(self, prices: pd.Series, period: int) -> pd.Series:
        alpha = 2.0 / (period + 1)
        ema = pd.Series(index=prices.index, dtype=float)
        ema.iloc[period-1] = prices.iloc[:period].mean()
        for i in range(period, len(prices)):
            ema.iloc[i] = alpha * prices.iloc[i] + (1 - alpha) * ema.iloc[i-1]
        return ema

    # 可选：保留示例中的简易配置小部件（不影响新接口）
    def create_config_widget(self, parent: Optional[QWidget] = None) -> QWidget:
        widget = QWidget(parent)
        layout = QFormLayout(widget)
        fast_spin = QSpinBox()
        fast_spin.setRange(1, 100)
        fast_spin.setValue(self._config['fast_period'])
        slow_spin = QSpinBox()
        slow_spin.setRange(1, 200)
        slow_spin.setValue(self._config['slow_period'])
        signal_spin = QSpinBox()
        signal_spin.setRange(1, 50)
        signal_spin.setValue(self._config['signal_period'])
        layout.addRow("快速EMA周期:", fast_spin)
        layout.addRow("慢速EMA周期:", slow_spin)
        layout.addRow("信号线EMA周期:", signal_spin)

        def on_change():
            new_cfg = {
                'fast_period': fast_spin.value(),
                'slow_period': slow_spin.value(),
                'signal_period': signal_spin.value()
            }
            if self.validate_config(new_cfg):
                self._config.update(new_cfg)
            else:
                # 非法回滚控件显示,不假应用
                for _spin,_k in ((fast_spin,'fast_period'),(slow_spin,'slow_period'),(signal_spin,'signal_period')):
                    _spin.blockSignals(True); _spin.setValue(self._config[_k]); _spin.blockSignals(False)
        fast_spin.valueChanged.connect(on_change)
        slow_spin.valueChanged.connect(on_change)
        signal_spin.valueChanged.connect(on_change)
        return widget
