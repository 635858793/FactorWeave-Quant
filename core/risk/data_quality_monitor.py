"""
数据质量监控器

实现专业级的数据质量监控和验证，确保交易系统中数据的
完整性、准确性、时效性和一致性。

作者: FactorWeave-Quant团队
版本: 1.0
日期: 2024-09-17
"""

import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional, Tuple
from dataclasses import dataclass, field
from enum import Enum
import statistics
from collections import deque

from loguru import logger

class QualityLevel(Enum):
    """数据质量等级"""
    EXCELLENT = "excellent"  # 优秀 (>= 0.95)
    GOOD = "good"           # 良好 (>= 0.85) 
    FAIR = "fair"           # 一般 (>= 0.70)
    POOR = "poor"           # 较差 (>= 0.50)
    CRITICAL = "critical"   # 严重 (< 0.50)

class QualityMetric(Enum):
    """质量指标类型"""
    COMPLETENESS = "completeness"    # 完整性
    ACCURACY = "accuracy"            # 准确性
    TIMELINESS = "timeliness"        # 时效性
    CONSISTENCY = "consistency"      # 一致性
    VALIDITY = "validity"            # 有效性
    UNIQUENESS = "uniqueness"        # 唯一性

@dataclass
class QualityIssue:
    """质量问题"""
    metric: QualityMetric
    severity: str  # "critical", "high", "medium", "low"
    description: str
    value: float
    threshold: float
    recommendation: str
    timestamp: datetime = field(default_factory=datetime.now)

@dataclass
class QualityReport:
    """数据质量报告"""
    overall_score: float
    quality_level: QualityLevel
    metrics: Dict[str, float]
    issues: List[QualityIssue]
    recommendations: List[str]
    data_info: Dict[str, Any]
    timestamp: datetime = field(default_factory=datetime.now)
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        return {
            "overall_score": self.overall_score,
            "quality_level": self.quality_level.value,
            "metrics": __import__('copy').deepcopy(self.metrics),
            "issues": [
                {
                    "metric": issue.metric.value,
                    "severity": issue.severity,
                    "description": issue.description,
                    "value": issue.value,
                    "threshold": issue.threshold,
                    "recommendation": issue.recommendation,
                    "timestamp": issue.timestamp.isoformat()
                }
                for issue in self.issues
            ],
            "recommendations": list(self.recommendations),
            "data_info": __import__('copy').deepcopy(self.data_info),
            "timestamp": self.timestamp.isoformat()
        }

class DataQualityThresholds:
    """数据质量阈值配置"""
    
    def __init__(self):
        # 完整性阈值
        self.completeness_excellent = 0.98
        self.completeness_good = 0.90
        self.completeness_fair = 0.75
        self.completeness_critical = 0.50
        
        # 准确性阈值
        self.accuracy_excellent = 0.99
        self.accuracy_good = 0.95
        self.accuracy_fair = 0.85
        self.accuracy_critical = 0.70
        
        # 时效性阈值（秒）
        self.timeliness_excellent = 30
        self.timeliness_good = 120
        self.timeliness_fair = 300
        self.timeliness_critical = 600
        
        # 一致性阈值
        self.consistency_excellent = 0.95
        self.consistency_good = 0.85
        self.consistency_fair = 0.70
        self.consistency_critical = 0.50
        
        # 异常值检测阈值
        self.outlier_ratio_threshold = 0.05  # 5%异常值
        self.price_change_threshold = 0.20   # 20%价格变化
        self.volume_spike_threshold = 5.0    # 5倍成交量激增

class DataQualityMonitor:
    """
    数据质量监控器
    
    提供全面的数据质量评估和监控功能
    """
    
    def __init__(self, thresholds: DataQualityThresholds = None):
        """
        初始化数据质量监控器
        
        Args:
            thresholds: 质量阈值配置
        """
        self.thresholds = thresholds or DataQualityThresholds()
        self.logger = logger.bind(module="DataQualityMonitor")
        
        # 历史质量记录
        self.quality_history: Dict[str, deque] = {}
        self.max_history_size = 1000
        
        # 质量统计
        self.quality_stats = {
            "total_evaluations": 0,
            "excellent_count": 0,
            "good_count": 0,
            "fair_count": 0,
            "poor_count": 0,
            "critical_count": 0
        }
        
        self.logger.info("数据质量监控器初始化完成")
    
    _KLINE_ALIASES = frozenset({
        "kline", "kdata", "k_data", "ohlc", "ohlcv", "ohlcv_data",
        "historical_kline", "kline_data", "candlestick", "candle", "candles",
        "bar", "bars", "daily", "daily_kline", "day", "intraday",
        "minute", "minute_kline", "stock_kline", "price_history",
        "historical", "history"})
    _QUOTE_ALIASES = frozenset({
        "quote", "quotes", "real_time", "realtime", "real_time_data",
        "tick", "snapshot", "last_price", "real_time_quote",
        "trade_tick", "tick_data", "quote_data"})
    _KNOWN_GENERIC = frozenset({
        "fundamental", "fundamentals", "financial", "financials", "news",
        "order", "orders", "trade", "trades", "position", "positions",
        "account", "generic", "tabular", "market_depth", "order_book",
        "level2_data", "announcement"})

    @classmethod
    def _normalize_data_type(cls, data_type) -> str:
        """类型 strip+别名归一:'kline '/'ohlcv'/'daily' 不得掉进 unknown
        通用口径让全零 OHLC 评 GOOD;未知类型保留原名供降级披露。"""
        _v = getattr(data_type, 'value', data_type)
        _s = str(_v if _v is not None else 'unknown').strip().lower()
        _s = '_'.join(_s.replace('-', ' ').split())
        if _s in cls._KLINE_ALIASES:
            return 'kline'
        if _s in cls._QUOTE_ALIASES:
            return 'quote' if _s not in ('real_time', 'realtime', 'real_time_data') else 'real_time'
        return _s or 'unknown'

    @staticmethod
    def _price_columns(df):
        """大小写不敏感定位 OHLC/价格列,返回 {规范名: 实际列名}。"""
        _out = {}
        try:
            for _c in df.columns:
                _k = str(_c).strip().lower()
                if _k in ('open', 'high', 'low', 'close', 'volume',
                          'price', 'last_price') and _k not in _out:
                    _out[_k] = _c
        except Exception:
            return {}
        return _out

    @classmethod
    def _has_full_ohlc(cls, df) -> bool:
        _cols = cls._price_columns(df)
        return all(_k in _cols for _k in ('open', 'high', 'low', 'close'))

    @classmethod
    def _ohlc_view(cls, df):
        """OHLC 列名规范化视图(大小写变体同口径),无完整 OHLC 返回 None。"""
        _cols = cls._price_columns(df)
        if not all(_k in _cols for _k in ('open', 'high', 'low', 'close')):
            return None
        _ren = {_cols[_k]: _k for _k in _cols}
        return df.rename(columns=_ren)

    def evaluate_data_quality(self, data: Any, data_type: str = "unknown",
                            context: Dict[str, Any] = None) -> QualityReport:
        """
        评估数据质量
        
        Args:
            data: 要评估的数据
            data_type: 数据类型
            context: 额外上下文信息
            
        Returns:
            QualityReport: 质量评估报告
        """
        try:
            context = context or {}
            # 类型别名归一:插件枚举 historical_kline 等曾掉进 unknown 口径,
            # accuracy/validity 硬封顶不触发,全零K线评 0.93 good。
            data_type = self._normalize_data_type(data_type)

            if isinstance(data, pd.DataFrame):
                _rep = self._evaluate_dataframe_quality(data, data_type, context)
            elif isinstance(data, list):
                _rep = self._evaluate_list_quality(data, data_type, context)
            elif isinstance(data, dict):
                _rep = self._evaluate_dict_quality(data, data_type, context)
            else:
                _rep = self._evaluate_generic_quality(data, data_type, context)
            # 空/错误报告也计统计历史;DataFrame及list-of-dicts内层已计,避免双计
            _inner_recorded = (isinstance(data, pd.DataFrame) and not data.empty) or \
                (isinstance(data, list) and bool(data) and all(isinstance(i, dict) for i in data))
            if not _inner_recorded:
                self._update_quality_stats(_rep.quality_level)
                self._record_quality_history(data_type, _rep)
            return _rep
                
        except Exception as e:
            self.logger.error(f"数据质量评估失败: {e}")
            return self._create_error_report(str(e), data_type)
    
    def _evaluate_dataframe_quality(self, df: pd.DataFrame, data_type: str, 
                                   context: Dict[str, Any]) -> QualityReport:
        """评估DataFrame数据质量"""
        metrics = {}
        issues = []
        recommendations = []
        data_type = self._normalize_data_type(data_type)
        # 含完整 OHLC 列按 K 线口径(正价门),声明类型 unknown/拼写变体
        # 不得绕过;声明 quote 时保留 quote 身份门,OHLC 门在 accuracy/
        # validity 内取 min 叠加。无 OHLC 且类型未知=未评估降级封顶。
        _inferred_kline = self._has_full_ohlc(df) and data_type not in (
            'kline', 'quote', 'real_time')
        _unknown_type = (not _inferred_kline and data_type not in (
            'kline', 'quote', 'real_time') and data_type not in self._KNOWN_GENERIC)
        if _inferred_kline:
            data_type = 'kline'

        # 基本信息
        data_info = {
            "type": "DataFrame",
            "shape": df.shape,
            "columns": list(df.columns),
            "dtypes": df.dtypes.to_dict(),
            "memory_usage": df.memory_usage(deep=True).sum(),
            "data_type": data_type,
            "assessed": not _unknown_type,
        }
        if _inferred_kline:
            data_info["inferred_data_type"] = "kline"
            data_info["degraded"] = "data_type_inferred_from_ohlc_columns"
        if _unknown_type:
            data_info["degraded"] = "unknown_data_type_unassessed"
            metrics["assessed"] = 0.0
            issues.append(QualityIssue(
                QualityMetric.VALIDITY, "critical",
                f"未知数据类型未评估: {data_type}", 0.0, 0.5,
                "声明正确 data_type 后重新评估"))

        if df.empty:
            return QualityReport(
                overall_score=0.0,
                quality_level=QualityLevel.CRITICAL,
                metrics={"completeness": 0.0},
                issues=[QualityIssue(
                    QualityMetric.COMPLETENESS, "critical",
                    "DataFrame为空", 0.0, 0.5,
                    "检查数据源连接和查询条件"
                )],
                recommendations=["检查数据源连接", "验证查询参数"],
                data_info=data_info
            )
        
        # 1. 完整性评估
        completeness_score = self._assess_completeness(df)
        metrics["completeness"] = completeness_score
        
        if completeness_score < self.thresholds.completeness_critical:
            issues.append(QualityIssue(
                QualityMetric.COMPLETENESS, "critical",
                f"数据完整性严重不足: {completeness_score:.2%}",
                completeness_score, self.thresholds.completeness_critical,
                "检查数据源质量，考虑更换数据提供商"
            ))
        elif completeness_score < self.thresholds.completeness_fair:
            issues.append(QualityIssue(
                QualityMetric.COMPLETENESS, "high",
                f"数据完整性较低: {completeness_score:.2%}",
                completeness_score, self.thresholds.completeness_fair,
                "增加数据清洗和补全机制"
            ))
        
        # 2. 准确性评估
        accuracy_score = self._assess_accuracy(df, data_type)
        metrics["accuracy"] = accuracy_score
        
        if accuracy_score < self.thresholds.accuracy_critical:
            issues.append(QualityIssue(
                QualityMetric.ACCURACY, "critical",
                f"数据准确性存在严重问题: {accuracy_score:.2%}",
                accuracy_score, self.thresholds.accuracy_critical,
                "立即检查数据来源和处理逻辑"
            ))
        
        # 3. 一致性评估
        consistency_score = self._assess_consistency(df, data_type)
        metrics["consistency"] = consistency_score
        
        if consistency_score < self.thresholds.consistency_critical:
            issues.append(QualityIssue(
                QualityMetric.CONSISTENCY, "high",
                f"数据一致性问题: {consistency_score:.2%}",
                consistency_score, self.thresholds.consistency_critical,
                "检查数据格式和字段映射"
            ))
        
        # 4. 时效性评估:回填无期望截止日时未评估,不编造中性分进综合分
        timeliness_score = self._assess_timeliness(df, context)
        if timeliness_score is None:
            data_info["timeliness"] = "unassessed_backfill_no_expected_end"
        else:
            metrics["timeliness"] = timeliness_score
        
        # 5. 有效性评估
        validity_score = self._assess_validity(df, data_type)
        metrics["validity"] = validity_score
        
        # 6. 唯一性评估(此前维度只在枚举里、从不计算,重复行不扣分)
        uniqueness_score = self._assess_uniqueness(df)
        metrics["uniqueness"] = uniqueness_score

        # 7. 异常检测
        anomaly_score = self._detect_anomalies(df, data_type)
        metrics["anomaly_score"] = anomaly_score
        
        if anomaly_score > self.thresholds.outlier_ratio_threshold:
            issues.append(QualityIssue(
                QualityMetric.VALIDITY, "medium",
                f"检测到异常数据: {anomaly_score:.2%}",
                anomaly_score, self.thresholds.outlier_ratio_threshold,
                "进行异常值处理和数据清洗"
            ))
        
        # 计算综合评分:准确性/有效性硬封顶——整表零价/OHLC倒挂时
        # accuracy=0,加权平均仍可达67-87分蒙混60分门,必须封顶。
        _caps = [accuracy_score, validity_score, uniqueness_score, completeness_score, consistency_score]
        if timeliness_score is not None: _caps.append(timeliness_score)
        if _unknown_type: _caps.append(0.4)  # 未知类型未评估,不给通用满分/GOOD
        overall_score = min([self._calculate_overall_score(metrics)] + _caps)
        quality_level = self._determine_quality_level(overall_score)
        
        # 生成建议
        recommendations = self._generate_recommendations(metrics, issues, data_type)
        
        # 更新统计
        self._update_quality_stats(quality_level)
        
        report = QualityReport(
            overall_score=overall_score,
            quality_level=quality_level,
            metrics=metrics,
            issues=issues,
            recommendations=recommendations,
            data_info=data_info
        )
        
        # 记录历史
        self._record_quality_history(data_type, report)
        
        return report
    
    def _assess_completeness(self, df: pd.DataFrame) -> float:
        """评估数据完整性"""
        if df.empty:
            return 0.0
        
        total_cells = df.shape[0] * df.shape[1]
        non_null_cells = df.count().sum()
        for _c in df.columns:
            non_null_cells -= int(df[_c].apply(lambda x: isinstance(x,str) and not x.strip()).sum())
        
        return non_null_cells / total_cells if total_cells > 0 else 0.0
    
    def _price_gate_score(self, df):
        """价格列正价门:完整 OHLC 按 K 线口径,部分价格列逐列有限正数。
        无价格列返回 None(不叠加);坏行比例扣分,全零价=0。"""
        _view = self._ohlc_view(df)
        if _view is not None:
            return self._assess_kline_accuracy(_view)
        _cols = self._price_columns(df)
        _price = [_cols[_k] for _k in ('open', 'high', 'low', 'close',
                                       'price', 'last_price') if _k in _cols]
        if not _price or len(df) == 0:
            return None
        _bad = pd.Series(False, index=df.index)
        for _c in _price:
            _pv = pd.to_numeric(df[_c], errors='coerce')
            _bad = _bad | ~np.isfinite(_pv.astype(float)) | (_pv <= 0) \
                | df[_c].map(lambda x: isinstance(x, (bool, np.bool_)))
            if str(df[_c].dtype) == 'bool':
                _bad = _bad | df[_c].notna()
        return max(0.0, 1.0 - int(_bad.sum()) / len(df))

    def _assess_accuracy(self, df: pd.DataFrame, data_type: str) -> float:
        """评估数据准确性"""
        accuracy_score = 1.0

        try:
            data_type = self._normalize_data_type(data_type)
            # 根据数据类型进行特定的准确性检查
            if data_type == "kline":
                _view = self._ohlc_view(df)
                accuracy_score = self._assess_kline_accuracy(
                    _view if _view is not None else df)
            elif data_type in ("quote", "real_time"):
                accuracy_score = self._assess_quote_accuracy(df)
            else:
                # 通用准确性检查
                accuracy_score = self._assess_generic_accuracy(df)
            # 含价格列一律叠加正价门:声明类型不得绕过全零价
            _gate = self._price_gate_score(df)
            if _gate is not None:
                accuracy_score = min(accuracy_score, _gate)

        except Exception as e:
            self.logger.warning(f"准确性评估失败: {e}")
            accuracy_score = 0.0  # 评估异常未实测,不给默认分

        return accuracy_score
    
    def _assess_kline_accuracy(self, df: pd.DataFrame) -> float:
        """评估K线数据准确性"""
        accuracy_issues = 0
        total_checks = 0
        
        # 检查必需字段
        required_fields = ['open', 'high', 'low', 'close']
        available_fields = [col for col in required_fields if col in df.columns]
        
        if len(available_fields) < len(required_fields):
            return 0.0  # 缺必需字段=不可评估,不给半分
        
        total_checks = len(df)
        import numpy as _np
        _vals = df[available_fields].apply(pd.to_numeric, errors='coerce')
        _bad = (~_np.isfinite(_vals.astype(float))).any(axis=1) | (_vals <= 0).any(axis=1)
        for _c in available_fields:
            if str(df[_c].dtype)=='bool': _bad = _bad | df[_c].notna()
            else: _bad = _bad | df[_c].map(lambda x: isinstance(x,(bool,_np.bool_)))
        valid_mask = ~_bad
        if valid_mask.any():
            max_oc = _vals.loc[valid_mask, ['open', 'close']].max(axis=1)
            min_oc = _vals.loc[valid_mask, ['open', 'close']].min(axis=1)
            ohlc_issue = (_vals.loc[valid_mask, 'high'] < max_oc) | (_vals.loc[valid_mask, 'low'] > min_oc)
            _bad.loc[valid_mask] = ohlc_issue.values
        accuracy_issues = int(_bad.sum())  # 按行去重,Inf/NaN/零价不重复计数
        return max(0.0, min(1.0, 1.0 - (accuracy_issues / total_checks))) if total_checks > 0 else 0.0
    
    def _assess_quote_accuracy(self, df: pd.DataFrame) -> float:
        """评估行情数据准确性"""
        accuracy_issues = 0
        total_checks = len(df)
        
        if 'price' in df.columns:
            import numpy as _np
            _pv = pd.to_numeric(df['price'], errors='coerce')
            price_issue = (~_np.isfinite(_pv.astype(float))) | (_pv <= 0)
            if str(df['price'].dtype)=='bool':
                price_issue = price_issue | df['price'].notna()
            else:
                price_issue = price_issue | df['price'].map(lambda x: isinstance(x,(bool,_np.bool_)))
        else:
            price_issue = pd.Series(True, index=df.index)
        accuracy_issues += price_issue.sum()

        valid_price_mask = ~price_issue
        if valid_price_mask.any() and 'change_pct' in df.columns:
            change_pct = df.loc[valid_price_mask, 'change_pct']
            import numpy as _np
            _cv = pd.to_numeric(change_pct, errors='coerce')
            change_issue = (~_np.isfinite(_cv.astype(float))) | (_cv.abs() > 20)
            change_issue = change_issue | change_pct.map(lambda x: isinstance(x,(bool,_np.bool_)))
            accuracy_issues += int(change_issue.sum())

        return max(0.0, min(1.0, 1.0 - (accuracy_issues / total_checks))) if total_checks > 0 else 0.0
    
    def _assess_generic_accuracy(self, df: pd.DataFrame) -> float:
        """通用准确性评估"""
        accuracy_score = 1.0
        
        # 检查数值列的合理性
        numeric_columns = df.select_dtypes(include=[np.number]).columns
        if len(df) == 0 or len(numeric_columns) == 0:
            return 0.0  # 无可评估数值列,未实测不给满分
        
        for col in numeric_columns:
            # 检查无穷大和NaN
            _bad = int((~np.isfinite(df[col].to_numpy(dtype=float, na_value=np.nan))).sum())
            if _bad > 0:
                # NaN/Inf按坏行比例扣分,全NaN不得满分
                accuracy_score *= max(0.0, 1.0 - _bad / max(len(df), 1))
            
            # 检查负数（对于应该为正数的字段）
            if col.lower() in ['volume', 'amount', 'quantity']:
                negative_count = int((df[col] < 0).sum())
                if negative_count > 0:
                    accuracy_score *= max(0.0, 1.0 - negative_count / max(len(df),1))
        
        return accuracy_score
    
    def _assess_consistency(self, df: pd.DataFrame, data_type: str) -> float:
        """评估数据一致性"""
        if df is None or len(df) == 0:
            return 0.0
        consistency_score = 1.0
        
        try:
            # 检查数据类型一致性
            for col in df.columns:
                if df[col].dtype == 'object':
                    # 检查字符串长度一致性
                    if col.lower() in ['symbol', 'code']:
                        lengths = df[col].str.len()
                        length_std = lengths.std()
                        if length_std > 2:  # 长度标准差过大
                            consistency_score *= 0.9
            
            # 检查时间序列一致性
            # R285 修复：落库侧列名为 timestamp（historical_kline_data），原仅检查
            # 'datetime' 导致一致性检查对落库数据恒跳过 → consistency 恒 1.0 失真。
            time_col = None
            if 'datetime' in df.columns or df.index.name == 'datetime':
                time_col = df.index if df.index.name == 'datetime' else df['datetime']
            elif 'timestamp' in df.columns:
                time_col = df['timestamp']
            if time_col is not None:
                if len(time_col) > 1:
                    # 检查时间间隔一致性
                    time_diffs = time_col.diff().dropna()
                    if len(time_diffs) > 1:
                        diff_std = time_diffs.std()
                        diff_mean = time_diffs.mean()
                        if diff_std > diff_mean * 0.5:  # 时间间隔不一致
                            consistency_score *= 0.8
            
        except Exception as e:
            self.logger.warning(f"一致性评估失败: {e}")
            consistency_score = 0.0  # 评估异常未实测,不给默认分
        
        return consistency_score
    
    def _assess_uniqueness(self, df: pd.DataFrame) -> float:
        """唯一性:按业务键重复率扣分。

        有时间列时键=symbol(若有)+时间列+frequency/adj_type/data_source
        (若有),同股同日同频同源重复行即重复——整行 duplicated 会漏掉
        同日不同价的冲突重复。无时间列时退化整行重复。异常记0不给满分。
        """
        try:
            if df is None or df.empty:
                return 0.0
            time_col = next((c for c in ('timestamp', 'datetime', 'date', 'time')
                             if c in df.columns), None)
            if time_col is not None:
                keys = [c for c in ('symbol', 'stock_code', 'code', 'ts_code', time_col,
                                    'frequency', 'adj_type', 'data_source')
                        if c in df.columns]
                dup = int(df.duplicated(subset=keys).sum())
            elif isinstance(df.index, pd.DatetimeIndex) or df.index.name in (
                    'timestamp', 'datetime', 'date', 'time'):
                # TET 变换把 datetime 挪进索引:不认索引时常量 OHLCV
                # 整行全判重复,唯一性封顶把好数据误拒在质量门外。
                _work = df.reset_index().rename(
                    columns={df.index.name or 'index': '_time_key'})
                keys = [c for c in ('symbol', 'stock_code', 'code', 'ts_code', '_time_key',
                                    'frequency', 'adj_type', 'data_source')
                        if c in _work.columns]
                dup = int(_work.duplicated(subset=keys).sum())
            else:
                dup = int(df.duplicated().sum())
            return max(0.0, min(1.0, 1.0 - dup / len(df)))
        except Exception as e:
            self.logger.warning(f"唯一性评估失败: {e}")
            return 0.0

    def _assess_timeliness(self, df: pd.DataFrame, context: Dict[str, Any]) -> float:
        """评估数据时效性(多标的拼批按标的分组取最差,一只新鲜不掩盖其余陈旧)"""
        try:
            _id_cols = [c for c in ('symbol','stock_code','code','ts_code') if c in df.columns]
            if len(_id_cols) > 1:
                from core.symbol_identity import identity_conflict as _ic_dq
                for _, _row in df[_id_cols].iterrows():
                    _vals = [v for v in _row.tolist()
                             if v is not None and str(v).strip() not in ('', 'nan', 'None')]
                    if len(_vals) != len(_id_cols) or _ic_dq(_vals):
                        return 0.0
            _keys = _id_cols + [c for c in ('frequency','period','data_source','source','adj_type') if c in df.columns]
            if _keys and not context.get('_timeliness_grouped') and (
                    len(_keys) > 1 or (_id_cols and df[_id_cols[0]].nunique(dropna=False) > 1)):
                _ctx = dict(context); _ctx['_timeliness_grouped'] = True
                _scores = [self._assess_timeliness(g, _ctx)
                           for _, g in df.groupby(_keys, dropna=False)]
                _scores = [s for s in _scores if s is not None]
                return min(_scores) if _scores else None
            current_time = datetime.now()
            # 只认数据自身时间列;context 的 fetch_time 是取数时刻,
            # 此前优先用它算时效,十年前的旧数据刚抓回即 timeliness=1.0。
            time_columns = ['datetime', 'timestamp', 'time', 'date',
                            'trade_date', 'report_date', 'announcement_date']
            # TET 变换把 datetime 挪进索引,索引时间同样是数据自身时间
            _series = [df[col] for col in time_columns if col in df.columns]
            if isinstance(df.index, pd.DatetimeIndex) or df.index.name in time_columns:
                _series.append(pd.Series(df.index))
            _scores=[]; _unassessed=False
            for _s in _series:
                latest_time = _s.max()
                if pd.isna(latest_time):
                    continue
                time_diff = (current_time - pd.to_datetime(latest_time)).total_seconds()
                if time_diff < -300:
                    _scores.append(0.0); continue
                from core.bool_parsing import strict_bool as _sb
                if _sb(context.get('backfill'), default=False):
                    expected = (context.get('expected_end') or context.get('end_date'))
                    if expected is None:
                        _unassessed=True; continue  # 回填无期望截止日=未评估,不编0分封顶
                    _gap = (pd.to_datetime(expected) - pd.to_datetime(latest_time)).days
                    _scores.append(0.0 if _gap < 0 else max(0.0, 1.0 - _gap / 30.0))
                    continue
                _tc = self.thresholds.timeliness_critical
                import math as _m
                if isinstance(_tc,bool) or not isinstance(_tc,(int,float)) or not _m.isfinite(_tc) or _tc<=0:
                    _scores.append(0.0); continue
                _scores.append(max(0.0, min(1.0, 1.0 - min(max(time_diff, 0.0) / _tc, 1.0))))
            if _scores:
                return min(_scores)  # 多时间列冲突取最差,新鲜列不掩盖陈旧列
            if _unassessed:
                return None  # 未评估不进综合分/封顶
            # 无时间字段未评估记0,不冒充高时效
            return 0.0
            
        except Exception as e:
            self.logger.warning(f"时效性评估失败: {e}")
            return 0.0
    
    def _assess_validity(self, df: pd.DataFrame, data_type: str) -> float:
        """评估数据有效性"""
        validity_score = 1.0
        validity_issues = 0
        total_checks = 0
        
        try:
            data_type = self._normalize_data_type(data_type)
            _view = self._ohlc_view(df)
            if _view is not None and data_type == "kline":
                df = _view
            # 根据数据类型进行特定的有效性检查
            if data_type == "kline":
                total_checks = len(df)

                price_cols = [col for col in ['open', 'high', 'low', 'close'] if col in df.columns]
                if len(price_cols) < 4:
                    return 0.0  # 缺OHLC必需列validity不冒充满分
                if price_cols:
                    price_issue = pd.Series(False, index=df.index)
                    for col in price_cols:
                        if str(df[col].dtype)=='bool':
                            price_issue = price_issue | df[col].notna(); continue
                        _pv=pd.to_numeric(df[col],errors='coerce')
                        import numpy as _np3
                        col_issue = df[col].notna() & ((~_np3.isfinite(_pv) | (_pv <= 0))
                            | df[col].map(lambda x: isinstance(x,(bool,_np3.bool_))))  # 无价格硬上限,指数/加密高价合法
                        price_issue = price_issue | col_issue
                    validity_issues += price_issue.sum()

                if 'volume' in df.columns:
                    import numpy as _np2
                    _v = pd.to_numeric(df['volume'], errors='coerce')
                    volume_issue = df['volume'].notna() & ((~_np2.isfinite(_v) | (_v < 0))
                        | df['volume'].map(lambda x: isinstance(x,(bool,_np2.bool_))))
                    validity_issues += volume_issue.sum()
            
            elif data_type in ("quote", "real_time"):
                if 'symbol' not in df.columns or not any(c in df.columns for c in ('price','close','last_price')):
                    return 0.0  # quote缺身份/价格列validity不冒充满分
                total_checks = len(df)

                if 'symbol' in df.columns:
                    combined_pattern = r'^(\d{6}\.(SH|SZ|BJ)|\d{1,5}\.HK|[A-Z]{1,5}\.US)$'
                    symbol_series = df['symbol'].astype(str).str.strip()
                    invalid_symbol = ~symbol_series.str.match(combined_pattern).fillna(False)
                    validity_issues += int(invalid_symbol.sum())

                if 'price' in df.columns:
                    import numpy as _np4
                    _pp=pd.to_numeric(df['price'],errors='coerce')
                    price_issue = df['price'].notna() & ((str(df['price'].dtype)=='bool') | ~_np4.isfinite(_pp) | (_pp <= 0) | df['price'].map(lambda x: isinstance(x,(bool,_np4.bool_))))
                    validity_issues += price_issue.sum()
            
            else:
                # 非K线/行情此前 total_checks=0 恒满分;改查数值列有限性
                import numpy as _np
                _num = df.select_dtypes(include='number')
                total_checks = int(_num.size)
                if total_checks:
                    validity_issues = int((~_np.isfinite(
                        _num.to_numpy(dtype=float, na_value=_np.nan))).sum())
            validity_score = (max(0.0, min(1.0, 1.0 - (validity_issues / total_checks)))
                              if total_checks else 0.0)
            _gate = self._price_gate_score(df)
            if _gate is not None:
                validity_score = min(validity_score, _gate)
            
        except Exception as e:
            self.logger.warning(f"有效性评估失败: {e}")
            validity_score = 0.0  # 评估异常未实测,不给默认分
        
        return validity_score
    
    def _detect_anomalies(self, df: pd.DataFrame, data_type: str) -> float:
        """检测异常数据"""
        try:
            total_anomalies = 0
            total_data_points = len(df)
            
            if total_data_points == 0:
                return 1.0  # 空表未评估按最高异常率,不冒充无异常
            
            # 检测数值列的异常值
            data_type = self._normalize_data_type(data_type)
            if self._has_full_ohlc(df):
                data_type = "kline"
                _v = self._ohlc_view(df)
                if _v is not None:
                    df = _v
            _req=[c for c in ('open','high','low','close','volume') if c in df.columns]
            numeric_columns = df[_req].columns if data_type == "kline" and _req else df.select_dtypes(include=[np.number]).columns
            
            for col in numeric_columns:
                series = df[col].dropna()
                if len(series) < 3:
                    continue
                
                # 使用IQR方法检测异常值
                Q1 = series.quantile(0.25)
                Q3 = series.quantile(0.75)
                IQR = Q3 - Q1
                
                if IQR > 0:
                    lower_bound = Q1 - 1.5 * IQR
                    upper_bound = Q3 + 1.5 * IQR
                    
                    outliers = series[(series < lower_bound) | (series > upper_bound)]
                    total_anomalies += len(outliers)
            
            # 特定于K线数据的异常检测
            if data_type == "kline":
                total_anomalies += self._detect_kline_anomalies(df)
            
            return total_anomalies / (total_data_points * len(numeric_columns)) if numeric_columns.any() else 1.0  # 无数值列未评估
            
        except Exception as e:
            self.logger.warning(f"异常检测失败: {e}")
            return 1.0  # 检测失败按最高异常率, 不冒充无异常
    
    def _detect_kline_anomalies(self, df: pd.DataFrame) -> int:
        """检测K线数据特有的异常"""
        anomaly_count = 0
        
        try:
            # 检查价格跳跃异常
            if 'close' in df.columns and len(df) > 1:
                df_sorted = df.sort_index()
                price_changes = df_sorted['close'].pct_change().abs()
                
                # 检查单日涨跌幅超过阈值的情况
                extreme_changes = price_changes > self.thresholds.price_change_threshold
                anomaly_count += extreme_changes.sum()
            
            # 检查成交量异常
            if 'volume' in df.columns and len(df) > 1:
                volumes = df['volume']
                volume_mean = volumes.mean()
                
                if volume_mean > 0:
                    volume_spikes = volumes > volume_mean * self.thresholds.volume_spike_threshold
                    anomaly_count += volume_spikes.sum()
                    
        except Exception as e:
            self.logger.warning(f"K线异常检测失败: {e}")
        
        return anomaly_count
    
    def _is_valid_symbol(self, symbol: str) -> bool:
        """验证股票代码格式"""
        import re
        
        # A股代码格式：6位数字.市场
        a_stock_pattern = r'^\d{6}\.(SH|SZ|BJ)$'
        
        # 港股代码格式：数字.HK  
        hk_stock_pattern = r'^\d{1,5}\.HK$'
        
        # 美股代码格式：字母.US
        us_stock_pattern = r'^[A-Z]{1,5}\.US$'
        
        return (re.match(a_stock_pattern, symbol) or 
                re.match(hk_stock_pattern, symbol) or
                re.match(us_stock_pattern, symbol)) is not None
    
    def _calculate_overall_score(self, metrics: Dict[str, float]) -> float:
        """计算综合质量评分"""
        # 权重配置
        weights = {
            'completeness': 0.25,
            'accuracy': 0.30,
            'consistency': 0.20,
            'timeliness': 0.15,
            'validity': 0.10
        }
        
        import math as _m
        total_score = 0.0
        total_weight = 0.0
        for metric, weight in weights.items():
            if metric in metrics:
                _v = metrics[metric]
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _m.isfinite(_v):
                    return 0.0  # NaN/Inf指标不进报告历史冒充评分
                total_score += float(_v) * weight
                total_weight += weight
        if 'anomaly_score' in metrics:
            _av = metrics['anomaly_score']
            if isinstance(_av, bool) or not isinstance(_av, (int, float)) or not _m.isfinite(_av):
                return 0.0
            total_score = max(0.0, total_score - float(_av) * 0.1)
        if total_weight <= 0:
            return 0.0
        _score = total_score / total_weight
        return _score if _m.isfinite(_score) else 0.0
    
    def _determine_quality_level(self, score: float) -> QualityLevel:
        """确定质量等级"""
        if score >= 0.95:
            return QualityLevel.EXCELLENT
        elif score >= 0.85:
            return QualityLevel.GOOD
        elif score >= 0.70:
            return QualityLevel.FAIR
        elif score >= 0.50:
            return QualityLevel.POOR
        else:
            return QualityLevel.CRITICAL
    
    def _generate_recommendations(self, metrics: Dict[str, float], 
                                issues: List[QualityIssue], data_type: str) -> List[str]:
        """生成质量改进建议"""
        recommendations = []
        
        # 基于指标的建议
        if metrics.get('completeness', 1.0) < 0.8:
            recommendations.append("增加数据完整性检查和补全机制")
        
        if metrics.get('accuracy', 1.0) < 0.9:
            recommendations.append("加强数据源验证和准确性校验")
        
        if metrics.get('timeliness', 1.0) < 0.8:
            recommendations.append("优化数据获取频率和延迟处理")
        
        if metrics.get('consistency', 1.0) < 0.8:
            recommendations.append("标准化数据格式和字段映射")
        
        # 基于数据类型的建议
        if self._normalize_data_type(data_type) == "kline":
            if metrics.get('accuracy', 1.0) < 0.9:
                recommendations.append("检查K线数据的OHLC逻辑关系")
        
        for _k in ('completeness','accuracy','consistency','validity'):
            if _k not in metrics:
                recommendations.append(f"{_k}未评估,不得判数据质量良好")
        # 基于问题严重性的建议
        critical_issues = [issue for issue in issues if issue.severity == "critical"]
        if critical_issues:
            recommendations.append("立即处理关键质量问题，考虑暂停使用该数据源")
        
        # 通用建议
        if not recommendations:
            recommendations.append("数据质量良好，继续监控和维护")
        
        return recommendations
    
    def _update_quality_stats(self, quality_level: QualityLevel) -> None:
        """更新质量统计"""
        self.quality_stats["total_evaluations"] += 1
        
        level_key = f"{quality_level.value}_count"
        if level_key in self.quality_stats:
            self.quality_stats[level_key] += 1
    
    def _record_quality_history(self, data_type: str, report: QualityReport) -> None:
        """记录质量历史;data_type键数上限防任意键无界"""
        if data_type not in self.quality_history:
            if len(self.quality_history) >= 128:
                data_type = 'other'
            if data_type not in self.quality_history:
                self.quality_history[data_type] = deque(maxlen=self.max_history_size)
        
        import math as _m
        _sc = report.overall_score
        if isinstance(_sc, bool) or not isinstance(_sc, (int, float)) or not _m.isfinite(_sc):
            _sc = 0.0
        self.quality_history[data_type].append({
            "timestamp": report.timestamp,
            "score": float(_sc),
            "level": report.quality_level.value,
            "metrics": __import__('copy').deepcopy(report.metrics)
        })
    
    def _evaluate_list_quality(self, data: List, data_type: str, 
                             context: Dict[str, Any]) -> QualityReport:
        """评估列表数据质量"""
        if not data:
            return QualityReport(
                overall_score=0.0,
                quality_level=QualityLevel.CRITICAL,
                metrics={"completeness": 0.0},
                issues=[QualityIssue(
                    QualityMetric.COMPLETENESS, "critical",
                    "列表为空", 0.0, 0.5,
                    "检查数据源和查询条件"
                )],
                recommendations=["检查数据源连接", "验证查询参数"],
                data_info={"type": "List", "length": 0, "data_type": data_type}
            )
        
        # 转换为DataFrame进行详细分析
        try:
            if all(isinstance(item, dict) for item in data):
                df = pd.DataFrame(data)
                return self._evaluate_dataframe_quality(df, data_type, context)
            else:
                # 简单列表质量评估
                import math as _m
                non_none_count = sum(1 for item in data if item is not None
                                     and not (isinstance(item,(int,float)) and not _m.isfinite(item)))
                completeness = non_none_count / len(data)
                
                _score = completeness * 0.4  # 迭代129: 仅完整性已评估,封顶不冒充FAIR
                return QualityReport(
                    overall_score=_score,
                    quality_level=self._determine_quality_level(_score),
                    metrics={"completeness": completeness, "assessed": 0.0},
                    issues=[QualityIssue(QualityMetric.VALIDITY, "warning",
                            "有效性/时效性未评估", 0.0, 0.5, "结构化数据后详细评估")],
                    recommendations=["将数据结构化以获得更详细的质量评估"],
                    data_info={"type": "List", "length": len(data), "data_type": data_type}
                )
                
        except Exception as e:
            return self._create_error_report(str(e), data_type)
    
    def _evaluate_dict_quality(self, data: Dict, data_type: str, 
                             context: Dict[str, Any]) -> QualityReport:
        """评估字典数据质量"""
        if not data:
            return QualityReport(
                overall_score=0.0,
                quality_level=QualityLevel.CRITICAL,
                metrics={"completeness": 0.0},
                issues=[QualityIssue(
                    QualityMetric.COMPLETENESS, "critical",
                    "字典为空", 0.0, 0.5,
                    "检查数据源"
                )],
                recommendations=["检查数据源连接"],
                data_info={"type": "Dict", "keys": 0, "data_type": data_type}
            )
        
        # 计算完整性
        import math as _m
        non_none_values = sum(1 for value in data.values() if value is not None
                              and not (isinstance(value,(int,float)) and not _m.isfinite(value)))
        completeness = non_none_values / len(data)
        
        overall_score = completeness * 0.4  # 迭代129: 仅完整性已评估封顶
        return QualityReport(
            overall_score=overall_score,
            quality_level=self._determine_quality_level(overall_score),
            metrics={"completeness": completeness, "assessed": 0.0},
            issues=[QualityIssue(QualityMetric.VALIDITY, "warning",
                    "有效性/时效性未评估", 0.0, 0.5, "结构化数据后详细评估")],
            recommendations=["转换为结构化数据以获得更详细的质量分析"],
            data_info={
                "type": "Dict", 
                "keys": len(data), 
                "data_type": data_type,
                "key_names": list(data.keys())
            }
        )
    
    def _evaluate_generic_quality(self, data: Any, data_type: str, 
                                 context: Dict[str, Any]) -> QualityReport:
        """评估通用数据质量"""
        if data is None:
            return QualityReport(
                overall_score=0.0,
                quality_level=QualityLevel.CRITICAL,
                metrics={"completeness": 0.0},
                issues=[QualityIssue(
                    QualityMetric.COMPLETENESS, "critical",
                    "数据为空", 0.0, 0.5,
                    "检查数据源"
                )],
                recommendations=["检查数据获取逻辑"],
                data_info={"type": str(type(data)), "data_type": data_type}
            )
        
        # 基本质量评估
        return QualityReport(
            overall_score=0.0,
            quality_level=QualityLevel.CRITICAL,
            metrics={},
            issues=[QualityIssue(
                QualityMetric.VALIDITY, "critical",
                "未知数据类型未评估,不给及格分",
                0.0, 1.0,
                "提供结构化数据后重新评估"
            )],
            recommendations=["提供更结构化的数据以获得准确的质量评估"],
            data_info={"type": str(type(data)), "data_type": data_type}
        )
    
    def _create_error_report(self, error_message: str, data_type: str) -> QualityReport:
        """创建错误报告"""
        return QualityReport(
            overall_score=0.0,
            quality_level=QualityLevel.CRITICAL,
            metrics={},
            issues=[QualityIssue(
                QualityMetric.VALIDITY, "critical",
                f"质量评估错误: {error_message}",
                0.0, 1.0,
                "检查数据格式和评估逻辑"
            )],
            recommendations=["修复数据质量评估错误"],
            data_info={"type": "error", "data_type": data_type}
        )
    
    def get_quality_statistics(self) -> Dict[str, Any]:
        """获取质量统计信息"""
        total = self.quality_stats["total_evaluations"]
        
        if total == 0:
            return __import__('copy').deepcopy(self.quality_stats)
        
        stats = self.quality_stats.copy()
        stats.update({
            "excellent_rate": stats["excellent_count"] / total,
            "good_rate": stats["good_count"] / total,
            "fair_rate": stats["fair_count"] / total,
            "poor_rate": stats["poor_count"] / total,
            "critical_rate": stats["critical_count"] / total
        })
        
        return stats
    
    def get_quality_trends(self, data_type: str = None, days: int = 7) -> Dict[str, Any]:
        """获取质量趋势分析"""
        if isinstance(days,bool) or not isinstance(days,int) or days<=0 or days>3650:
            return {"error":"days须1-3650正整数","degraded":True}
        trends = {}
        from datetime import timezone as _tz
        _now_aware=datetime.now(_tz.utc)
        cutoff_time = _now_aware - timedelta(days=days)
        def _in_window(_rec):
            _ts=_rec.get("timestamp")
            if not isinstance(_ts,datetime):
                return False
            _ts=_ts if _ts.tzinfo else _ts.replace(tzinfo=_tz.utc)
            return cutoff_time <= _ts <= _now_aware
        
        if data_type:
            data_type = self._normalize_data_type(data_type)
            if data_type not in self.quality_history:
                return {"error":f"未知data_type: {data_type}","degraded":True,"known_types":sorted(self.quality_history)}
            if data_type in self.quality_history:
                recent_records = [r for r in self.quality_history[data_type] if _in_window(r)]
                trends[data_type] = self._analyze_trend(recent_records)
        else:
            for dt, history in self.quality_history.items():
                recent_records = [r for r in history if _in_window(r)]
                trends[dt] = self._analyze_trend(recent_records)
        
        return trends
    
    def _analyze_trend(self, records: List[Dict]) -> Dict[str, Any]:
        """分析质量趋势"""
        if not records:
            return {"trend": "no_data", "message": "没有足够的历史数据"}
        
        import math as _m
        scores = [record["score"] for record in records if isinstance(record.get("score"),(int,float)) and not isinstance(record.get("score"),bool) and _m.isfinite(record["score"])]
        if not scores:
            return {"trend":"unevaluated","current_score":None,"average_score":None,"data_points":0}
        
        if len(scores) < 2:
            return {"trend": "insufficient_data", "current_score": scores[0]}
        
        # 计算趋势
        recent_avg = statistics.mean(scores[-3:]) if len(scores) >= 3 else scores[-1]
        earlier_avg = statistics.mean(scores[:3]) if len(scores) >= 3 else scores[0]
        
        trend_direction = "stable"
        if recent_avg > earlier_avg + 0.05:
            trend_direction = "improving"
        elif recent_avg < earlier_avg - 0.05:
            trend_direction = "degrading"
        
        return {
            "trend": trend_direction,
            "current_score": scores[-1],
            "average_score": statistics.mean(scores),
            "score_range": (min(scores), max(scores)),
            "data_points": len(scores),
            "recent_average": recent_avg,
            "earlier_average": earlier_avg
        }
