#!/usr/bin/env python3
"""
统一数据质量监控器

整合所有现有的DataQualityMonitor实现，提供统一的数据质量检测、评估和监控服务
对标Bloomberg Terminal、Wind万得等专业软件的数据质量标准
"""

import sqlite3
import pandas as pd
import numpy as np
import threading
import time
import json
from typing import Dict, List, Any, Optional, Tuple, Callable, Union
from datetime import datetime, date, timedelta
from dataclasses import dataclass, field, asdict
from decimal import Decimal
from pathlib import Path
from enum import Enum
from loguru import logger
from core.bool_parsing import strict_bool

# 导入相关模块
from ..data.unified_quality_models import (
    DataQuality, QualityDimension, QualityCheckStatus, QualityIssueLevel,
    UnifiedDataQualityMetrics, QualityIssue, QualityDimensionScore,
    QualityProfile, get_default_quality_profiles
)
from ..data_validator import ValidationLevel, ValidationResult
from ..importdata.task_status_manager import TaskStatus, get_task_status_manager
from ..database.unified_sqlite_access import UnifiedSQLiteAccess

# 使用统一模型中的枚举
QualityCheckType = QualityDimension  # 兼容性别名

# 使用统一模型中的数据结构
@dataclass
class QualityCheckResult:
    """质量检查结果"""
    check_type: QualityCheckType
    score: float                      # 0.0-1.0
    passed: bool
    issues: List[QualityIssue] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)
    execution_time: float = 0.0

# 使用统一质量报告
UnifiedQualityReport = UnifiedDataQualityMetrics

class QualityRuleEngine:
    """质量规则引擎"""

    def __init__(self):
        self.rules: Dict[str, Dict[str, Any]] = {}
        self._load_default_rules()

    def _load_default_rules(self):
        """加载默认质量规则"""
        # K线数据规则
        self.rules['kline'] = {
            'required_columns': ['open', 'high', 'low', 'close', 'volume'],
            'numeric_columns': ['open', 'high', 'low', 'close', 'volume', 'amount'],
            'price_range': {'min': 0.01, 'max': 10000},
            'volume_range': {'min': 0, 'max': 1e12},
            'ohlc_logic': True,  # open <= high, low <= close等逻辑检查
            'date_format': '%Y-%m-%d',
            'completeness_threshold': 0.95,
            'accuracy_threshold': 0.90
        }

        # 基本面数据规则
        self.rules['fundamental'] = {
            'required_columns': ['symbol', 'report_date', 'total_revenue'],
            'numeric_columns': ['total_revenue', 'net_income', 'total_assets'],
            'date_columns': ['report_date', 'announce_date'],
            'completeness_threshold': 0.85,
            'accuracy_threshold': 0.90
        }

        # 实时行情规则
        self.rules['realtime'] = {
            'required_columns': ['symbol', 'price', 'volume', 'timestamp'],
            'numeric_columns': ['price', 'volume', 'change', 'change_pct'],
            'timeliness_threshold': 300,  # 5分钟内
            'completeness_threshold': 0.98,
            'accuracy_threshold': 0.95
        }

    def get_rules(self, data_type: str) -> Dict[str, Any]:
        """获取规则(迭代71: 深拷贝,防调用方update永久污染默认规则假通过)"""
        import copy as _copy
        return _copy.deepcopy(self.rules.get(data_type, self.rules.get('kline', {})))

    def add_custom_rule(self, data_type: str, rule_name: str, rule_config: Dict[str, Any]):
        """添加自定义规则"""
        if data_type not in self.rules:
            self.rules[data_type] = {}
        self.rules[data_type][rule_name] = rule_config

class UnifiedDataQualityMonitor:
    """
    统一数据质量监控器

    功能特性：
    1. 统一的质量检测标准和评估指标
    2. 多维度数据质量检查（完整性、准确性、一致性、及时性等）
    3. 智能质量规则引擎
    4. 实时质量监控和告警
    5. 质量趋势分析和报告
    6. 自动质量修复建议
    7. 与专业软件对标的质量标准
    """

    _DIMENSION_WEIGHTS = {
        QualityCheckType.COMPLETENESS: 0.25,
        QualityCheckType.ACCURACY: 0.25,
        QualityCheckType.CONSISTENCY: 0.15,
        QualityCheckType.TIMELINESS: 0.15,
        QualityCheckType.VALIDITY: 0.10,
        QualityCheckType.UNIQUENESS: 0.05,
        QualityCheckType.INTEGRITY: 0.03,
        QualityCheckType.CONFORMITY: 0.02
    }

    def __init__(self, db_path: Optional[str] = None, enable_persistence: bool = True,
                 enable_real_time_monitoring: bool = True):
        """
        初始化统一数据质量监控器

        Args:
            db_path: 数据库路径
            enable_persistence: 是否启用持久化
            enable_real_time_monitoring: 是否启用实时监控
        """
        # 数据库配置(enable_*="false"不得真值强转启用)
        self.db_path = Path(db_path or "data/unified_quality_monitor.sqlite")
        self.enable_persistence = strict_bool(enable_persistence)
        self._persistence_requested = self.enable_persistence
        self._persistence_init_failed = False
        self.last_history_error = None
        self.last_history_degraded = False
        self.last_error = None
        self._disposed = False
        self._db_lock = threading.Lock()

        # 质量规则引擎
        self.rule_engine = QualityRuleEngine()

        # 监控配置
        self.enable_real_time_monitoring = strict_bool(enable_real_time_monitoring)
        self._monitoring_active = False
        self._monitoring_status = 'idle'  # idle/running/degraded_no_targets/degraded_error/disposed
        self._monitoring_targets: Dict[str, Dict[str, Any]] = {}
        self._monitoring_targets_lock = threading.Lock()
        self._last_monitoring_check = None
        self._last_monitoring_error = None
        self._monitoring_thread = None
        self._monitoring_lock = threading.Lock()

        # 质量检查器注册表
        self._quality_checkers: Dict[QualityCheckType, Callable] = {
            QualityCheckType.COMPLETENESS: self._check_completeness,
            QualityCheckType.ACCURACY: self._check_accuracy,
            QualityCheckType.CONSISTENCY: self._check_consistency,
            QualityCheckType.TIMELINESS: self._check_timeliness,
            QualityCheckType.VALIDITY: self._check_validity,
            QualityCheckType.UNIQUENESS: self._check_uniqueness,
            QualityCheckType.INTEGRITY: self._check_integrity,
            QualityCheckType.CONFORMITY: self._check_conformity
        }

        # 质量监听器
        self._quality_listeners: List[Callable[[UnifiedQualityReport], None]] = []
        self._listener_lock = threading.Lock()

        # 质量缓存
        self._quality_cache: Dict[str, UnifiedQualityReport] = {}
        self._cache_lock = threading.Lock()
        self._cache_ttl = 300  # 5分钟缓存

        # 统计信息
        self._stats = {
            'total_checks': 0,
            'passed_checks': 0,
            'failed_checks': 0,
            'critical_issues_found': 0,
            'average_score': None,
            'assessed_checks': 0,
            'unassessed_checks': 0
        }

        # 初始化数据库
        if self.enable_persistence:
            self._init_database()

        # 获取任务状态管理器
        self.task_status_manager = get_task_status_manager()

        logger.info(f"统一数据质量监控器初始化完成 - 持久化: {'启用' if enable_persistence else '禁用'}")

    def _init_database(self):
        """初始化数据库"""
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                # 质量报告表
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS quality_reports (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        data_source TEXT NOT NULL,
                        table_name TEXT NOT NULL,
                        check_timestamp TIMESTAMP NOT NULL,
                        total_records INTEGER NOT NULL,
                        overall_score REAL NOT NULL,
                        quality_level TEXT NOT NULL,
                        null_records INTEGER DEFAULT 0,
                        duplicate_records INTEGER DEFAULT 0,
                        invalid_records INTEGER DEFAULT 0,
                        critical_issues INTEGER DEFAULT 0,
                        high_issues INTEGER DEFAULT 0,
                        medium_issues INTEGER DEFAULT 0,
                        low_issues INTEGER DEFAULT 0,
                        check_results TEXT,  -- JSON格式存储检查结果
                        recommendations TEXT,  -- JSON格式存储建议
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

                # 质量问题表
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS quality_issues (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        report_id INTEGER NOT NULL,
                        check_type TEXT NOT NULL,
                        issue_level TEXT NOT NULL,
                        message TEXT NOT NULL,
                        field_name TEXT,
                        record_count INTEGER DEFAULT 0,
                        percentage REAL DEFAULT 0.0,
                        recommendation TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (report_id) REFERENCES quality_reports (id)
                    )
                """)

                # 质量趋势表
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS quality_trends (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        data_source TEXT NOT NULL,
                        table_name TEXT NOT NULL,
                        metric_date DATE NOT NULL,
                        avg_score REAL NOT NULL,
                        check_count INTEGER NOT NULL,
                        issue_count INTEGER NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(data_source, table_name, metric_date)
                    )
                """)

                # 创建索引
                conn.execute("CREATE INDEX IF NOT EXISTS idx_reports_source_table ON quality_reports(data_source, table_name)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_reports_timestamp ON quality_reports(check_timestamp)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_issues_report ON quality_issues(report_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_trends_source_date ON quality_trends(data_source, metric_date)")

            logger.info(f"质量监控数据库初始化完成: {self.db_path}")

        except Exception as e:
            logger.error(f"初始化质量监控数据库失败: {e}")
            self.enable_persistence = False
            self._persistence_init_failed = True

    def check_data_quality(self, data: pd.DataFrame, data_source: str,
                           table_name: str, data_type: str = "kline",
                           custom_rules: Optional[Dict[str, Any]] = None) -> UnifiedDataQualityMetrics:
        """
        执行完整的数据质量检查

        Args:
            data: 待检查的数据
            data_source: 数据源名称
            table_name: 表名
            data_type: 数据类型
            custom_rules: 自定义规则

        Returns:
            UnifiedQualityReport: 统一质量报告
        """
        start_time = time.time()
        if getattr(self, '_disposed', False):
            _err = UnifiedDataQualityMetrics(
                data_source=data_source, table_name=table_name,
                check_timestamp=datetime.now(),
                total_records=len(data) if data is not None else 0)
            _err.quality_level = DataQuality.ERROR
            _err.degraded = True
            _err.recommendations = ["monitor_disposed: 监控器已关闭,拒绝复活检查"]
            return _err
        try:
            logger.info(f"开始数据质量检查: {data_source}.{table_name} ({len(data)} 条记录)")

            # 创建质量报告
            report = UnifiedDataQualityMetrics(
                data_source=data_source,
                table_name=table_name,
                check_timestamp=datetime.now(),
                total_records=len(data)
            )

            # 获取质量规则
            rules = self.rule_engine.get_rules(data_type)
            if custom_rules:
                rules.update(custom_rules)

            # 执行各项质量检查
            for check_type, checker_func in self._quality_checkers.items():
                try:
                    check_result = checker_func(data, rules, data_type)
                    report.check_results[check_type] = check_result

                    # 添加问题到报告
                    for issue in check_result.issues:
                        report.add_issue(issue)

                except Exception as e:
                    logger.error(f"质量检查失败 {check_type.value}: {e}")
                    # 创建错误检查结果
                    error_issue = QualityIssue(
                        issue_id=f"error_{check_type.value}_{int(time.time())}",
                        dimension=check_type,
                        level=QualityIssueLevel.CRITICAL,
                        title="质量检查错误",
                        description=f"检查过程出错: {str(e)}"
                    )

                    error_result = QualityCheckResult(
                        check_type=check_type,
                        score=0.0,
                        passed=False,
                        issues=[error_issue]
                    )
                    report.check_results[check_type] = error_result
                    report.add_issue(error_issue)

            # 添加维度评分:未知(details.unknown)记SKIPPED不进分母,
            # 综合分按coverage封顶(对齐enhanced:未知=None/coverage封顶)
            _total_w = sum(self._DIMENSION_WEIGHTS.get(ct, 0.1)
                           for ct in report.check_results) or 1.0
            _known_w = 0.0
            for check_type, result in report.check_results.items():
                weight = self._DIMENSION_WEIGHTS.get(check_type, 0.1)
                _unknown = bool((result.details or {}).get('unknown')) or \
                    result.score is None or isinstance(result.score, bool) or \
                    result.score != result.score or abs(result.score) == float('inf')
                if not _unknown:
                    _known_w += weight
                report.add_dimension_score(
                    dimension=check_type,
                    score=0.0 if _unknown else result.score,
                    weight=weight,
                    message=f"{check_type.value}未评估" if _unknown else f"{check_type.value}检查完成",
                    details=result.details,
                    status=QualityCheckStatus.SKIPPED if _unknown else QualityCheckStatus.COMPLETED
                )
            report.coverage = _known_w / _total_w if _total_w else 0.0
            # 阈值统一:与模型层MIN_COVERAGE=0.5对齐,覆盖<0.5整体未评估(None)
            if report.coverage < UnifiedDataQualityMetrics.MIN_COVERAGE \
                    or report.overall_score is None:
                report.overall_score = None
                report.quality_level = DataQuality.UNKNOWN
                report.degraded = True
            else:
                report.overall_score = Decimal(str(max(0.0, min(1.0,
                    float(report.overall_score) * report.coverage))))
                report.quality_level = DataQuality.from_score(float(report.overall_score))
                if report.coverage < 1.0:
                    report.degraded = True

            # 统计基础信息
            report.total_fields = int(len(data.columns)) if hasattr(data, 'columns') else 0
            report.null_records = int(data.isnull().sum().sum())
            report.duplicate_records = int(data.duplicated().sum())

            # 生成建议
            report.recommendations = self._generate_recommendations(report)

            # 更新统计
            self._update_stats(report)

            # 保存报告:落库失败标persistence_failed/degraded不静默
            if self._persistence_init_failed:
                report.persistence_failed = True
                report.degraded = True
                report.recommendations.append("persistence_failed: 质量库初始化失败,报告未落库")
            elif self.enable_persistence:
                if not self._save_quality_report(report):
                    report.persistence_failed = True
                    report.degraded = True
                    if not any('persistence_failed' in r for r in report.recommendations):
                        report.recommendations.append("persistence_failed: 质量报告落库失败")

            # 缓存报告
            import hashlib as _hl, json as _json, uuid as _uuid
            _fp = _hl.sha256(_json.dumps(
                {'t': data_type, 'r': custom_rules, 'n': len(data),
                 'c': list(getattr(data, 'columns', []))},
                sort_keys=True, default=str).encode()).hexdigest()[:12]
            cache_key = f"{data_source}_{table_name}_{data_type}_{_fp}"
            import copy as _c
            with self._cache_lock:
                self._quality_cache[cache_key] = _c.deepcopy(report)  # 只留最新,汇总不被历史稀释
                while len(self._quality_cache) > 200:
                    self._quality_cache.pop(next(iter(self._quality_cache)))

            # 通知监听器(副本,外部改分不毒化缓存汇总)
            import copy as _c
            self._notify_quality_listeners(_c.deepcopy(report))

            execution_time = time.time() - start_time
            _score_txt = f"{report.overall_score:.3f}" if report.overall_score is not None else "未评估"
            logger.info(f"数据质量检查完成: {data_source}.{table_name}, "
                        f"评分: {_score_txt}, "
                        f"等级: {report.quality_level.value}, "
                        f"耗时: {execution_time:.2f}s")

            return report

        except Exception as e:
            logger.error(f"数据质量检查失败: {e}")
            # 返回错误报告
            error_report = UnifiedDataQualityMetrics(
                data_source=data_source,
                table_name=table_name,
                check_timestamp=datetime.now(),
                total_records=len(data) if data is not None else 0
            )
            error_report.recommendations = [f"质量检查过程出错: {str(e)}"]
            error_report.quality_level = DataQuality.ERROR
            error_report.degraded = True
            return error_report

    # ==================== 质量检查器实现 ====================

    # ---------- 维度检查共用工具 ----------
    @staticmethod
    def _time_series_map(data):
        """全部时间列+DatetimeIndex逐列解析;RangeIndex不得1970冒充。"""
        out = {}
        for col in data.columns:
            _lc = str(col).lower()
            if ('time' in _lc or 'date' in _lc or 'timestamp' in _lc
                    or pd.api.types.is_datetime64_any_dtype(data[col])):
                out[str(col)] = pd.to_datetime(data[col], errors='coerce')
        if isinstance(data.index, pd.DatetimeIndex):
            out['__index__'] = pd.Series(data.index, index=data.index)
        return out

    @staticmethod
    def _bool_mask(series):
        return series.map(lambda x: isinstance(x, (bool, np.bool_)))

    @staticmethod
    def _numeric_invalid_mask(series):
        """元素级invalid:bool/NaN/Inf/非数值字符串全计。"""
        _num = pd.to_numeric(series, errors='coerce')
        _finite = _num.map(lambda x: x == x and abs(x) != float('inf'))
        return (~_finite) | UnifiedDataQualityMonitor._bool_mask(series), _num

    def _check_completeness(self, data: pd.DataFrame, rules: Dict[str, Any],
                            data_type: str) -> QualityCheckResult:
        """检查数据完整性:非有限计不完整,缺必需列进分母封顶。"""
        if data is None or len(data) == 0 or data.size == 0:
            return QualityCheckResult(check_type=QualityCheckType.COMPLETENESS, score=0.0, passed=False, issues=[], details={'message': '无数据, 未评估', 'unknown': True})
        issues = []; details = {}
        total_cells = int(data.size)
        incomplete = 0; nonfinite_cells = 0
        for column in data.columns:
            _s = data[column]
            _null = _s.isnull()
            _inf = pd.Series(False, index=data.index)
            _num = pd.to_numeric(_s, errors='coerce')
            # 原值非空但数值化为Inf(数值列或'inf'字符串)计非有限不完整
            _inf = (~_null) & _num.map(lambda x: x == x and abs(x) == float('inf'))
            nonfinite_cells += int(_inf.sum())
            incomplete += int((_null | _inf).sum())
        required_columns = rules.get('required_columns', []) or []
        missing_columns = [c for c in required_columns if c not in data.columns]
        # 缺列的整列单元格进分母封顶,不再缺列仍1.0
        effective_total = total_cells + len(missing_columns) * len(data)
        score = max(0.0, (effective_total - incomplete - len(missing_columns) * len(data)) / effective_total) if effective_total else 0.0
        details.update({'total_cells': total_cells, 'null_cells': int(data.isnull().sum().sum()),
                        'nonfinite_cells': nonfinite_cells, 'incomplete_cells': incomplete,
                        'missing_columns': missing_columns, 'completeness_rate': score,
                        'coverage': (len(required_columns) - len(missing_columns)) / len(required_columns) if required_columns else None})
        if missing_columns:
            issues.append(QualityIssue(
                issue_id=f"missing_cols_{int(time.time())}", dimension=QualityCheckType.COMPLETENESS,
                level=QualityIssueLevel.CRITICAL, title="缺少必需列",
                description=f"缺少必需列: {', '.join(map(str, missing_columns))}",
                recommendation="检查数据源配置和字段映射"))
        if nonfinite_cells:
            issues.append(QualityIssue(
                issue_id=f"nonfinite_cells_{int(time.time())}", dimension=QualityCheckType.COMPLETENESS,
                level=QualityIssueLevel.HIGH, title=f"非有限值计不完整: {nonfinite_cells} 格",
                description="Inf/-Inf不是完整数据", record_count=nonfinite_cells,
                recommendation="处理非有限值后重检"))
        threshold = rules.get('completeness_threshold', 0.95)
        for column in data.columns:
            null_rate = data[column].isnull().sum() / len(data)
            if null_rate > (1 - threshold):
                issues.append(QualityIssue(
                    issue_id=f"null_rate_{column}_{int(time.time())}", dimension=QualityCheckType.COMPLETENESS,
                    level=QualityIssueLevel.CRITICAL if null_rate > 0.5 else QualityIssueLevel.HIGH,
                    title="空值率过高", description=f"列 '{column}' 空值率过高: {null_rate:.2%}",
                    field_name=str(column), record_count=int(data[column].isnull().sum()),
                    percentage=float(null_rate * 100), recommendation=f"检查 '{column}' 列的数据采集和处理逻辑"))
        return QualityCheckResult(check_type=QualityCheckType.COMPLETENESS, score=float(score),
                                  passed=bool(score >= threshold and not missing_columns),
                                  issues=issues, details=details)

    def _check_accuracy(self, data: pd.DataFrame, rules: Dict[str, Any],
                        data_type: str) -> QualityCheckResult:
        """检查数据准确性:NaN/Inf/bool元素级计invalid,全NaN OHLC不得满分。"""
        if data is None or len(data) == 0:
            return QualityCheckResult(check_type=QualityCheckType.ACCURACY, score=0.0, passed=False, issues=[], details={'message': '无数据, 未评估', 'unknown': True})
        issues = []; details = {}; accuracy_scores = []
        numeric_columns = rules.get('numeric_columns', []) or []
        present = [c for c in numeric_columns if c in data.columns]
        if not present:
            return QualityCheckResult(check_type=QualityCheckType.ACCURACY, score=0.0, passed=False,
                                      issues=[], details={'message': '无可查数值列,准确性未评估', 'unknown': True, 'coverage': 0.0})
        for column in numeric_columns:
            if column not in data.columns:
                if column not in (rules.get('required_columns') or []):
                    continue  # 可选列缺失不罚,coverage披露
                accuracy_scores.append(0.0)  # 缺必需数值列封顶,不跳过冒充满分
                issues.append(QualityIssue(
                    issue_id=f"accuracy_missing_{column}_{int(time.time())}", dimension=QualityCheckType.ACCURACY,
                    level=QualityIssueLevel.HIGH, title=f"数值列缺失无法核准确性: {column}",
                    description=f"列 '{column}' 缺失", field_name=str(column),
                    recommendation="补齐数值列后重检"))
                continue
            invalid_mask, numeric_data = self._numeric_invalid_mask(data[column])
            if data_type == 'kline' and column in ['open', 'high', 'low', 'close']:
                _pr = rules.get('price_range', {}) or {}
                invalid_mask = invalid_mask | (numeric_data < _pr.get('min', 0.01)) | (numeric_data > _pr.get('max', 10000))
            elif column in ('volume', 'amount'):
                invalid_mask = invalid_mask | (numeric_data < 0)
            invalid_count = int(invalid_mask.sum())
            if invalid_count:
                issues.append(QualityIssue(
                    issue_id=f"accuracy_invalid_{column}_{int(time.time())}", dimension=QualityCheckType.ACCURACY,
                    level=QualityIssueLevel.HIGH, title=f"列 '{column}' 无效元素: {invalid_count} 条",
                    description=f"列 '{column}' 含NaN/Inf/bool/非数值/越界共 {invalid_count} 条",
                    field_name=str(column), record_count=invalid_count,
                    percentage=invalid_count / len(data) * 100,
                    recommendation=f"检查 '{column}' 列的数据格式和范围"))
            accuracy_scores.append(max(0.0, 1.0 - invalid_count / len(data)))
        if data_type == 'kline' and strict_bool(rules.get('ohlc_logic', False), default=False) or (data_type == 'kline' and rules.get('ohlc_logic') is True):
            ohlc = ['open', 'high', 'low', 'close']
            if all(c in data.columns for c in ohlc):
                _nums = {c: pd.to_numeric(data[c], errors='coerce') for c in ohlc}
                _bad = pd.Series(False, index=data.index)
                for c in ohlc:
                    _m, _ = self._numeric_invalid_mask(data[c]); _bad = _bad | _m
                _finite_rows = ~_bad
                _logic = pd.Series(False, index=data.index)
                _logic.loc[_finite_rows] = (
                    (_nums['high'] < _nums['low']) | (_nums['high'] < _nums['open']) |
                    (_nums['high'] < _nums['close']) | (_nums['low'] > _nums['open']) |
                    (_nums['low'] > _nums['close']))[_finite_rows]
                _bad_rows = int((_bad | _logic).sum())
                if _bad_rows:
                    issues.append(QualityIssue(
                        issue_id=f"ohlc_invalid_{int(time.time())}", dimension=QualityCheckType.ACCURACY,
                        level=QualityIssueLevel.HIGH, title=f"OHLC无效/逻辑错误: {_bad_rows} 条",
                        description="含NaN/Inf/bool或high/low逻辑冲突的行计invalid",
                        record_count=_bad_rows, recommendation="检查OHLC数据的逻辑一致性"))
                accuracy_scores.append(max(0.0, 1.0 - _bad_rows / len(data)))
        overall = float(np.mean(accuracy_scores)) if accuracy_scores else 0.0
        details.update({'accuracy_scores': accuracy_scores, 'overall_accuracy': overall,
                        'coverage': len(present) / len(numeric_columns) if numeric_columns else 0.0})
        return QualityCheckResult(check_type=QualityCheckType.ACCURACY, score=overall,
                                  passed=bool(overall >= rules.get('accuracy_threshold', 0.90)),
                                  issues=issues, details=details)

    def _check_consistency(self, data: pd.DataFrame, rules: Dict[str, Any],
                           data_type: str) -> QualityCheckResult:
        """一致性:无时间列记unknown/0披露;全时间列逐列+互核。"""
        if data is None or len(data) == 0:
            return QualityCheckResult(check_type=QualityCheckType.CONSISTENCY, score=0.0, passed=False, issues=[], details={'message': '无数据, 未评估', 'unknown': True})
        issues = []; details = {}
        tmap = self._time_series_map(data)
        if not tmap:
            return QualityCheckResult(
                check_type=QualityCheckType.CONSISTENCY, score=0.0, passed=False,
                issues=[QualityIssue(issue_id=f"consistency_no_time_{int(time.time())}",
                                     dimension=QualityCheckType.CONSISTENCY, level=QualityIssueLevel.MEDIUM,
                                     title="无时间列一致性未评估", description="无date/timestamp列且索引非DatetimeIndex,不给满分",
                                     recommendation="补时间列后重检")],
                details={'message': '无时间列,一致性未知', 'unknown': True, 'coverage': 0.0})
        bad = pd.Series(False, index=data.index); per_col = {}
        for name, ts in tmap.items():
            ts = pd.Series(ts.values, index=data.index)
            nat = ts.isna()
            desc_steps = pd.Series(False, index=data.index)
            if len(ts) > 1:
                _d = ts.diff()
                desc_steps.iloc[1:] = (_d.iloc[1:] < pd.Timedelta(0)).values
            per_col[name] = {'nat': int(nat.sum()), 'descending_steps': int(desc_steps.sum())}
            if nat.any():
                issues.append(QualityIssue(issue_id=f"consistency_nat_{name}_{int(time.time())}",
                    dimension=QualityCheckType.CONSISTENCY, level=QualityIssueLevel.HIGH,
                    title=f"时间列不可解析/NaT: {name}", description=f"{name} 有 {int(nat.sum())} 条NaT",
                    field_name=name, record_count=int(nat.sum()), recommendation="修复日期格式后重检"))
            if desc_steps.any():
                issues.append(QualityIssue(issue_id=f"consistency_desc_{name}_{int(time.time())}",
                    dimension=QualityCheckType.CONSISTENCY, level=QualityIssueLevel.MEDIUM,
                    title=f"时间序列降序: {name}", description=f"{name} 有 {int(desc_steps.sum())} 处降序",
                    field_name=name, record_count=int(desc_steps.sum()), recommendation="对数据按时间排序并核来源"))
            bad = bad | nat | desc_steps
        # 全时间列互核:同行日期不一致计bad(日期粒度归一,容忍date午夜 vs timestamp日内)
        names = list(tmap)
        mismatch = pd.Series(False, index=data.index)
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                a = pd.Series(tmap[names[i]].values, index=data.index)
                b = pd.Series(tmap[names[j]].values, index=data.index)
                both = a.notna() & b.notna()
                mismatch = mismatch | (both & (a.dt.normalize() != b.dt.normalize()))
        if mismatch.any():
            issues.append(QualityIssue(issue_id=f"consistency_cross_{int(time.time())}",
                dimension=QualityCheckType.CONSISTENCY, level=QualityIssueLevel.HIGH,
                title="时间列互核不一致", description=f"多时间列同行日期冲突 {int(mismatch.sum())} 行",
                record_count=int(mismatch.sum()), recommendation="核对各时间列来源与口径"))
            bad = bad | mismatch
        details.update({'per_time_column': per_col, 'cross_mismatch_rows': int(mismatch.sum()),
                        'bad_rows': int(bad.sum()), 'coverage': 1.0})
        if all(pd.Series(v.values).isna().all() for v in tmap.values()):
            details['unknown'] = True
            return QualityCheckResult(check_type=QualityCheckType.CONSISTENCY, score=0.0, passed=False, issues=issues, details=details)
        score = max(0.0, 1.0 - int(bad.sum()) / len(data))
        details['consistency_score'] = score
        return QualityCheckResult(check_type=QualityCheckType.CONSISTENCY, score=float(score),
                                  passed=bool(score >= 0.8), issues=issues, details=details)

    def _check_timeliness(self, data: pd.DataFrame, rules: Dict[str, Any],
                          data_type: str) -> QualityCheckResult:
        """及时性:全时间列取最差,按行年龄分布,NaT/未来计0行。"""
        if data is None or len(data) == 0:
            return QualityCheckResult(check_type=QualityCheckType.TIMELINESS, score=0.0, passed=False, issues=[], details={'message': '无数据, 未评估', 'unknown': True})
        issues = []; details = {}
        tmap = self._time_series_map(data)
        if not tmap:
            return QualityCheckResult(check_type=QualityCheckType.TIMELINESS, score=0.0, passed=False, issues=[],
                                      details={'message': '未找到时间列，及时性未知', 'unknown': True, 'coverage': 0.0})
        threshold = rules.get('timeliness_threshold', 1440)
        try:
            threshold = float(threshold)
            if not (threshold > 0) or threshold == float('inf'):
                raise ValueError
        except Exception:
            threshold = 1440.0; details['threshold_invalid_defaulted'] = True
        now = pd.Timestamp.now()
        per_col = {}; scores = []
        for name, ts0 in tmap.items():
            ts = pd.Series(ts0.values, index=data.index)
            _tz = getattr(ts.dtype, 'tz', None)
            _now = pd.Timestamp.now(tz=_tz) if _tz is not None else now
            nat = ts.isna(); future = ts.notna() & (ts > _now + pd.Timedelta(minutes=1))
            delay_min = (_now - ts).dt.total_seconds() / 60.0
            per_row = (1.0 - delay_min / threshold).clip(lower=0.0, upper=1.0)
            per_row[nat | future] = 0.0
            col_score = float(per_row.mean()) if len(per_row) else 0.0
            scores.append(col_score)
            _valid_delay = delay_min[ts.notna() & ~future]
            per_col[name] = {'score': col_score, 'nat': int(nat.sum()), 'future': int(future.sum()),
                             'stale_rows': int((delay_min > threshold).sum()),
                             'median_age_minutes': float(_valid_delay.median()) if len(_valid_delay) else None,
                             'p90_age_minutes': float(_valid_delay.quantile(0.9)) if len(_valid_delay) else None,
                             'latest': ts.max().isoformat() if ts.notna().any() else None}
            if future.any() or nat.any():
                issues.append(QualityIssue(issue_id=f"timeliness_bad_{name}_{int(time.time())}",
                    dimension=QualityCheckType.TIMELINESS, level=QualityIssueLevel.HIGH,
                    title=f"时间列含未来/NaT: {name}",
                    description=f"{name} 未来 {int(future.sum())} 条、NaT {int(nat.sum())} 条,计入时效分母",
                    field_name=name, record_count=int((future | nat).sum()),
                    recommendation="核对时间来源"))
        score = min(scores) if scores else 0.0  # 全列取最差,不被首列掩盖
        details.update({'per_time_column': per_col, 'threshold_minutes': threshold,
                        'timeliness_score': score, 'coverage': 1.0})
        if all(v['nat'] == len(data) for v in per_col.values()):
            details['unknown'] = True; score = 0.0
        elif score < 0.8:
            issues.append(QualityIssue(issue_id=f"data_stale_{int(time.time())}",
                dimension=QualityCheckType.TIMELINESS, level=QualityIssueLevel.MEDIUM,
                title="数据时效不足(按行年龄)", description=f"最差时间列按行时效分 {score:.2f},阈值 {threshold} 分钟",
                recommendation="检查数据更新频率和采集流程"))
        return QualityCheckResult(check_type=QualityCheckType.TIMELINESS, score=float(score),
                                  passed=bool(score >= 0.8 and not details.get('unknown')),
                                  issues=issues, details=details)

    def _check_validity(self, data: pd.DataFrame, rules: Dict[str, Any],
                        data_type: str) -> QualityCheckResult:
        """有效性:统一isfinite(不限int64/float64)+价格域+object bool拒。"""
        if data is None or len(data) == 0 or len(data.columns) == 0:
            return QualityCheckResult(check_type=QualityCheckType.VALIDITY, score=0.0, passed=False, issues=[], details={'message': '无数据, 未评估', 'unknown': True})
        issues = []; details = {}; scores = []
        price_cols = {'open', 'high', 'low', 'close', 'price'}
        for column in data.columns:
            s = data[column]; invalid = s.isnull().copy()
            _lc = str(column).lower()
            if _lc in price_cols or _lc in ('volume', 'amount') or pd.api.types.is_numeric_dtype(s) or _lc in (rules.get('numeric_columns') or []):
                _m, _num = self._numeric_invalid_mask(s)
                invalid = invalid | _m
                if _lc in price_cols:
                    _pr = rules.get('price_range', {}) or {}
                    invalid = invalid | (_num <= 0) | (_num > _pr.get('max', 10000))
                if _lc in ('volume', 'amount'):
                    invalid = invalid | (_num < 0)
            elif s.dtype == object:
                invalid = invalid | s.map(lambda x: isinstance(x, (bool, np.bool_)) or (isinstance(x, str) and not x.strip()))
            elif pd.api.types.is_datetime64_any_dtype(s):
                invalid = invalid | s.isna()
            inv = int(invalid.sum())
            if inv:
                issues.append(QualityIssue(issue_id=f"validity_invalid_{column}_{int(time.time())}",
                    dimension=QualityCheckType.VALIDITY, level=QualityIssueLevel.HIGH,
                    title=f"列 '{column}' 无效值: {inv} 条",
                    description=f"列 '{column}' 含空/NaN/Inf/bool/价格域外共 {inv} 条",
                    field_name=str(column), record_count=inv,
                    percentage=inv / len(data) * 100, recommendation=f"处理 '{column}' 列无效值"))
            scores.append(max(0.0, 1.0 - inv / len(data)))
        overall = float(np.mean(scores)) if scores else 0.0
        details.update({'validity_scores': scores, 'overall_validity': overall, 'coverage': 1.0})
        return QualityCheckResult(check_type=QualityCheckType.VALIDITY, score=overall,
                                  passed=bool(overall >= 0.9), issues=issues, details=details)

    def _check_uniqueness(self, data: pd.DataFrame, rules: Dict[str, Any],
                          data_type: str) -> QualityCheckResult:
        """唯一性:业务键(symbol+时间)冲突计入score,不只整行重复。"""
        if data is None or len(data) == 0:
            return QualityCheckResult(check_type=QualityCheckType.UNIQUENESS, score=0.0, passed=False, issues=[], details={'message': '无数据, 未评估', 'unknown': True})
        issues = []; details = {}
        full_dup = int(data.duplicated().sum())
        dup_counts = {'full_row': full_dup}
        # 业务键:身份列+全部时间列(+索引时间)+频率/复权等
        id_cols = [c for c in ('symbol', 'code', 'stock_code', 'ts_code') if c in data.columns]
        time_cols = [c for c in data.columns if 'time' in str(c).lower() or 'date' in str(c).lower()
                     or pd.api.types.is_datetime64_any_dtype(data[c])]
        extra = [c for c in ('frequency', 'period', 'adj_type', 'data_source') if c in data.columns]
        key_cols = id_cols + time_cols + extra
        if key_cols and (id_cols or time_cols):
            _df = data.copy()
            if isinstance(data.index, pd.DatetimeIndex) and not time_cols:
                _df['__index_time__'] = data.index; key_cols = key_cols + ['__index_time__']
            biz_dup = int(_df.duplicated(subset=key_cols).sum())
            dup_counts['business_key'] = biz_dup
            details['business_key_columns'] = key_cols
            if biz_dup:
                issues.append(QualityIssue(issue_id=f"business_key_dup_{int(time.time())}",
                    dimension=QualityCheckType.UNIQUENESS, level=QualityIssueLevel.HIGH,
                    title=f"业务键冲突重复: {biz_dup} 条",
                    description=f"业务键 {key_cols} 重复 {biz_dup} 条(同标的同时间多行)",
                    record_count=biz_dup, percentage=biz_dup / len(data) * 100,
                    recommendation="按业务键去重或核冲突来源"))
        for column in (rules.get('unique_columns') or []):
            if column in data.columns:
                d = int(data.duplicated(subset=[column]).sum())
                dup_counts[f'unique:{column}'] = d
                if d:
                    issues.append(QualityIssue(issue_id=f"key_duplicate_{column}_{int(time.time())}",
                        dimension=QualityCheckType.UNIQUENESS, level=QualityIssueLevel.HIGH,
                        title=f"关键字段 '{column}' 存在重复: {d} 条",
                        description=f"关键字段 '{column}' 应唯一", field_name=str(column),
                        record_count=d, recommendation=f"确保 '{column}' 字段的唯一性"))
        worst = max(dup_counts.values()) if dup_counts else 0
        if full_dup and worst == full_dup:
            issues.append(QualityIssue(issue_id=f"duplicate_records_{int(time.time())}",
                dimension=QualityCheckType.UNIQUENESS,
                level=QualityIssueLevel.HIGH if full_dup / len(data) > 0.05 else QualityIssueLevel.MEDIUM,
                title=f"发现重复记录: {full_dup} 条", description="整行重复",
                record_count=full_dup, percentage=full_dup / len(data) * 100,
                recommendation="去除或合并重复记录"))
        score = max(0.0, 1.0 - worst / len(data))
        details.update({'duplicate_count': worst, 'duplicate_counts': dup_counts,
                        'duplicate_rate': worst / len(data), 'coverage': 1.0})
        return QualityCheckResult(check_type=QualityCheckType.UNIQUENESS, score=float(score),
                                  passed=bool(score >= 0.95), issues=issues, details=details)


    def _check_integrity(self, data: pd.DataFrame, rules: Dict[str, Any],
                         data_type: str) -> QualityCheckResult:
        """检查数据完整性（引用完整性、结构完整性和业务规则完整性）"""
        if data is None or len(data) == 0:
            return QualityCheckResult(check_type=QualityCheckType.INTEGRITY, score=0.0, passed=False, issues=[], details={'message': '无数据, 未评估', 'unknown': True})
        issues = []
        details = {}
        integrity_checks = []

        required_columns = rules.get('required_columns', [])
        available_columns = [col for col in required_columns if col in data.columns]
        if required_columns:
            column_ratio = len(available_columns) / len(required_columns)
            integrity_checks.append(column_ratio)
            details['column_integrity'] = column_ratio
            if column_ratio < 1.0:
                missing = set(required_columns) - set(available_columns)
                issues.append(QualityIssue(
                    issue_id=f"integrity_missing_cols_{int(time.time())}",
                    dimension=QualityCheckType.INTEGRITY,
                    level=QualityIssueLevel.HIGH if column_ratio < 0.8 else QualityIssueLevel.MEDIUM,
                    title=f"数据结构不完整: 缺少 {len(missing)} 个字段",
                    description=f"缺少必需字段: {', '.join(missing)}",
                    recommendation="检查数据源字段映射配置"
                ))
        # 无required_columns规则:未查不进分母,不append(1.0)冒充满分
        foreign_keys = rules.get('foreign_keys', {}) or {}
        fk_checks = []
        for fk_column, reference_info in foreign_keys.items():
            if fk_column in data.columns:
                ref_data = reference_info.get('data')
                ref_column = reference_info.get('column')
                if ref_data is not None and ref_column is not None:
                    valid_values = set(ref_data[ref_column].dropna().unique())
                    actual_values = set(data[fk_column].dropna().unique())
                    if valid_values:
                        invalid_refs = actual_values - valid_values
                        if actual_values and valid_values:
                            fk_integrity = 1.0 - (len(invalid_refs) / len(actual_values))
                            fk_checks.append(fk_integrity)
                            if invalid_refs:
                                issues.append(QualityIssue(
                                    issue_id=f"integrity_fk_{fk_column}_{int(time.time())}",
                                    dimension=QualityCheckType.INTEGRITY,
                                    level=QualityIssueLevel.HIGH,
                                    title=f"外键引用完整性违反: 列 '{fk_column}'",
                                    description=f"列 '{fk_column}' 存在 {len(invalid_refs)} 个值未在引用表中找到",
                                    field_name=fk_column,
                                    record_count=len(invalid_refs),
                                    recommendation=f"验证 '{fk_column}' 列的引用数据完整性"
                                ))
        if fk_checks:
            integrity_checks.append(np.mean(fk_checks))
        details['foreign_key_checks'] = fk_checks

        business_rules = rules.get('business_rules', []) or []
        rule_checks = []
        for rule in business_rules:
            rule_name = rule.get('name', 'unknown_rule')
            rule_expr = rule.get('expression')
            if rule_expr and callable(rule_expr):
                try:
                    rule_result = rule_expr(data)
                    if isinstance(rule_result, bool):
                        rule_score = 1.0 if rule_result else 0.0
                    elif isinstance(rule_result, float):
                        rule_score = max(0.0, min(1.0, rule_result)) if rule_result==rule_result and abs(rule_result)!=float('inf') else 0.0  # NaN规则分不冒充满分
                    else:
                        rule_score = 0.0  # 返回类型非法记0,不冒充满分
                    rule_checks.append(rule_score)
                    if rule_score < 1.0:
                        issues.append(QualityIssue(
                            issue_id=f"integrity_rule_{rule_name}_{int(time.time())}",
                            dimension=QualityCheckType.INTEGRITY,
                            level=QualityIssueLevel.MEDIUM if rule_score > 0.5 else QualityIssueLevel.HIGH,
                            title=f"业务规则违反: {rule_name}",
                            description=f"业务规则 '{rule_name}' 检查未通过，评分 {rule_score:.2f}",
                            recommendation=rule.get('recommendation', f"检查业务规则 '{rule_name}' 的完整性")
                        ))
                except Exception as e:
                    rule_checks.append(0.0)
                    issues.append(QualityIssue(
                        issue_id=f"integrity_rule_error_{rule_name}_{int(time.time())}",
                        dimension=QualityCheckType.INTEGRITY,
                        level=QualityIssueLevel.MEDIUM,
                        title=f"业务规则执行失败: {rule_name}",
                        description=f"业务规则 '{rule_name}' 执行出错: {str(e)}",
                        recommendation="修复业务规则定义"
                    ))
        if rule_checks:
            integrity_checks.append(np.mean(rule_checks))
        details['business_rule_checks'] = rule_checks

        numeric_columns = rules.get('numeric_columns', []) or []
        structural_valid = True
        _structural_checked = any(c in data.columns for c in numeric_columns)
        for col in numeric_columns:
            if col in data.columns:
                if not np.issubdtype(data[col].dtype, np.number):
                    structural_valid = False
                    issues.append(QualityIssue(
                        issue_id=f"integrity_dtype_{col}_{int(time.time())}",
                        dimension=QualityCheckType.INTEGRITY,
                        level=QualityIssueLevel.MEDIUM,
                        title=f"列类型不符合预期: '{col}'",
                        description=f"列 '{col}' 应为数值类型，实际为 {data[col].dtype}",
                        field_name=col,
                        recommendation=f"确保 '{col}' 列为正确的数值类型"
                    ))
        if _structural_checked:
            integrity_checks.append(1.0 if structural_valid else 0.0)
        # coverage:适用类别中真查了几类;未查不进分母,低coverage记未评估
        _applicable = sum([bool(required_columns), bool(foreign_keys),
                           bool(business_rules), bool(numeric_columns)])
        _checked = len(integrity_checks)
        _coverage = (_checked / _applicable) if _applicable else 0.0
        details['coverage'] = _coverage
        details['checked_categories'] = _checked
        details['applicable_categories'] = _applicable
        if not integrity_checks or _coverage < 0.5:
            details['unknown'] = True
            details['message'] = 'integrity规则覆盖不足,未评估不给满分'
            return QualityCheckResult(check_type=QualityCheckType.INTEGRITY, score=0.0,
                                      passed=False, issues=issues, details=details)
        integrity_score = float(np.mean(integrity_checks)) * _coverage  # coverage封顶
        passed = integrity_score >= 0.9
        details['integrity_score'] = integrity_score
        details['checks_composition'] = {
            'column_integrity': details.get('column_integrity'),
            'foreign_keys': float(np.mean(fk_checks)) if fk_checks else None,
            'business_rules': float(np.mean(rule_checks)) if rule_checks else None,
            'structural_valid': (1.0 if structural_valid else 0.0) if _structural_checked else None
        }

        return QualityCheckResult(
            check_type=QualityCheckType.INTEGRITY,
            score=integrity_score,
            passed=passed,
            issues=issues,
            details=details
        )

    def _check_conformity(self, data: pd.DataFrame, rules: Dict[str, Any],
                          data_type: str) -> QualityCheckResult:
        """检查数据符合性（格式、标准等）"""
        if data is None or len(data) == 0:
            return QualityCheckResult(check_type=QualityCheckType.CONFORMITY, score=0.0, passed=False, issues=[], details={'message': '无数据, 未评估', 'unknown': True})
        issues = []
        details = {}
        conformity_scores = []

        # 检查日期格式符合性
        date_columns = rules.get('date_columns', [])
        date_format = rules.get('date_format', '%Y-%m-%d')

        for column in date_columns:
            if column in data.columns:
                try:
                    pd.to_datetime(data[column], format=date_format, errors='raise')
                    conformity_scores.append(1.0)
                except ValueError:
                    # 计算格式错误率
                    valid_dates = pd.to_datetime(data[column], errors='coerce').notna().sum()
                    total_dates = len(data) - data[column].isnull().sum()
                    conformity_rate = valid_dates / total_dates if total_dates > 0 else 0
                    conformity_scores.append(conformity_rate)

                    if conformity_rate < 0.9:
                        issues.append(QualityIssue(
                            issue_id=f"date_format_{column}_{int(time.time())}",
                            dimension=QualityCheckType.CONFORMITY,
                            level=QualityIssueLevel.MEDIUM,
                            title=f"列 '{column}' 日期格式不符合标准: {(1-conformity_rate):.2%}",
                            description=f"列 '{column}' 有 {(1-conformity_rate):.2%} 的数据不符合日期格式 {date_format}",
                            field_name=column,
                            recommendation=f"标准化 '{column}' 列的日期格式为 {date_format}"
                        ))

        # 检查数值精度符合性
        precision_rules = rules.get('precision_rules', {})
        for column, precision in precision_rules.items():
            if column in data.columns and data[column].dtype in ['float64']:
                # 检查小数位数是否符合要求
                decimal_places = data[column].astype(str).str.split('.').str[1].str.len()
                over_precision = (decimal_places > precision).sum()

                if over_precision > 0:
                    issues.append(QualityIssue(
                        issue_id=f"precision_{column}_{int(time.time())}",
                        dimension=QualityCheckType.CONFORMITY,
                        level=QualityIssueLevel.LOW,
                        title=f"列 '{column}' 精度超出标准: {over_precision} 条",
                        description=f"列 '{column}' 有 {over_precision} 条记录的小数位数超过 {precision} 位标准",
                        field_name=column,
                        recommendation=f"调整 '{column}' 列的精度为 {precision} 位小数"
                    ))

        # 计算总体符合性得分
        overall_conformity = float(np.mean(conformity_scores)) if conformity_scores else 0.0
        passed = overall_conformity >= 0.9 and bool(conformity_scores)
        details['conformity_scores'] = conformity_scores
        details['overall_conformity'] = overall_conformity
        details['coverage'] = 1.0 if conformity_scores else 0.0
        if not conformity_scores:
            details['unknown'] = True
            details['message'] = '无符合性规则可查,未评估'

        return QualityCheckResult(
            check_type=QualityCheckType.CONFORMITY,
            score=overall_conformity,
            passed=passed,
            issues=issues,
            details=details
        )

    # ==================== 辅助方法 ====================

    def _calculate_overall_score(self, check_results: Dict[QualityCheckType, QualityCheckResult]) -> float:
        """计算综合质量评分"""
        if not check_results:
            return 0.0

        weighted_score = 0.0
        total_weight = 0.0

        for check_type, result in check_results.items():
            weight = self._DIMENSION_WEIGHTS.get(check_type, 0.1)
            weighted_score += result.score * weight
            total_weight += weight

        return weighted_score / total_weight if total_weight > 0 else 0.0

    def _determine_quality_level(self, score: float) -> DataQuality:
        """确定质量等级"""
        if score >= 0.95:
            return DataQuality.EXCELLENT
        elif score >= 0.85:
            return DataQuality.GOOD
        elif score >= 0.70:
            return DataQuality.FAIR
        else:
            return DataQuality.POOR

    def _generate_recommendations(self, report: UnifiedQualityReport) -> List[str]:
        """生成质量改进建议"""
        recommendations = []

        # 基于问题级别生成建议
        if report.critical_issues > 0:
            recommendations.append("立即处理严重质量问题，这些问题可能影响数据的基本可用性")

        if report.high_issues > 0:
            recommendations.append("优先处理高级质量问题，以提升数据准确性和可靠性")

        if report.overall_score is None:
            recommendations.append("覆盖不足,整体质量未评估,补齐维度后重检")
        elif report.overall_score < 0.7:
            recommendations.append("数据质量较差，建议全面检查数据采集和处理流程")

        # 基于具体检查结果生成建议
        for check_result in report.check_results.values():
            for issue in check_result.issues:
                if issue.recommendation and issue.recommendation not in recommendations:
                    recommendations.append(issue.recommendation)

        # 通用建议
        if report.null_records > report.total_records * 0.1:
            recommendations.append("空值率较高，建议完善数据采集逻辑或增加数据验证")

        if report.duplicate_records > 0:
            recommendations.append("存在重复数据，建议实施数据去重策略")

        return recommendations[:10]  # 限制建议数量

    def _update_stats(self, report: UnifiedQualityReport):
        """更新统计:未评估(overall=None)不进通过/失败/平均分分母。"""
        self._stats['total_checks'] += 1
        self._stats['critical_issues_found'] += report.critical_issues
        _score = report.overall_score
        if _score is None or isinstance(_score, bool):
            self._stats['unassessed_checks'] = self._stats.get('unassessed_checks', 0) + 1
            return
        try:
            _score = float(_score)
        except (TypeError, ValueError):
            self._stats['unassessed_checks'] = self._stats.get('unassessed_checks', 0) + 1
            return
        if _score != _score or abs(_score) == float('inf') or not (0.0 <= _score <= 1.0):
            self._stats['unassessed_checks'] = self._stats.get('unassessed_checks', 0) + 1
            return
        if _score >= 0.8:
            self._stats['passed_checks'] += 1
        else:
            self._stats['failed_checks'] += 1
        _n = self._stats.get('assessed_checks', 0) + 1
        self._stats['assessed_checks'] = _n
        _avg = self._stats.get('average_score')
        self._stats['average_score'] = _score if _avg is None else (_avg * (_n - 1) + _score) / _n

    def _save_quality_report(self, report: UnifiedQualityReport) -> bool:
        """保存质量报告;字段dimension/title,序列化default,失败返False标degraded。"""
        if not self.enable_persistence:
            return True
        if getattr(report, 'overall_score', None) is None:
            logger.warning("质量报告未评估(overall=None),不落库冒充0分")
            return False
        try:
            def _ser(v):
                if hasattr(v, 'value'):
                    return v.value
                if isinstance(v, Decimal):
                    return float(v)
                if isinstance(v, (datetime, date)):
                    return v.isoformat()
                return str(v)
            _check_json = json.dumps({
                getattr(k, 'value', str(k)): {
                    'score': getattr(v, 'score', None), 'passed': getattr(v, 'passed', None),
                    'details': getattr(v, 'details', {}),
                    'issues': [i.to_dict() for i in getattr(v, 'issues', [])],
                } for k, v in (report.check_results or {}).items()
            }, ensure_ascii=False, default=_ser)
            with self._db_lock:
                db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
                with db.get_connection() as conn:
                    cursor = conn.execute("""
                        INSERT INTO quality_reports (
                            data_source, table_name, check_timestamp, total_records,
                            overall_score, quality_level, null_records, duplicate_records,
                            invalid_records, critical_issues, high_issues, medium_issues,
                            low_issues, check_results, recommendations
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, [
                        report.data_source, report.table_name,
                        report.check_timestamp.isoformat() if isinstance(report.check_timestamp, datetime) else str(report.check_timestamp),
                        int(report.total_records), float(report.overall_score), report.quality_level.value,
                        int(report.null_records), int(report.duplicate_records), int(report.invalid_records),
                        int(report.critical_issues), int(report.high_issues), int(report.medium_issues),
                        int(report.low_issues), _check_json,
                        json.dumps(report.recommendations, ensure_ascii=False, default=_ser)
                    ])
                    report_id = cursor.lastrowid
                    issue_params = []
                    _seen = set()
                    _all_issues = list(report.issues or [])
                    for _cr in (report.check_results or {}).values():
                        _all_issues.extend(getattr(_cr, 'issues', []) or [])
                    for issue in _all_issues:
                        if id(issue) in _seen:
                            continue
                        _seen.add(id(issue))
                        issue_params.append([
                            report_id,
                            getattr(getattr(issue, 'dimension', None), 'value', str(getattr(issue, 'dimension', ''))),
                            getattr(getattr(issue, 'level', None), 'value', str(getattr(issue, 'level', ''))),
                            f"{getattr(issue, 'title', '')}: {getattr(issue, 'description', '')}",
                            getattr(issue, 'field_name', None), int(getattr(issue, 'record_count', 0) or 0),
                            float(getattr(issue, 'percentage', 0.0) or 0.0),
                            getattr(issue, 'recommendation', None)])
                    if issue_params:
                        conn.executemany("""
                            INSERT INTO quality_issues (
                                report_id, check_type, issue_level, message,
                                field_name, record_count, percentage, recommendation
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """, issue_params)
            return True
        except Exception as e:
            logger.error(f"保存质量报告失败: {e}")
            report.persistence_failed = True
            report.degraded = True
            return False

    def _notify_quality_listeners(self, report: UnifiedQualityReport):
        """通知质量监听器"""
        with self._listener_lock:
            for listener in self._quality_listeners:
                try:
                    listener(report)
                except Exception as e:
                    logger.error(f"质量监听器执行失败: {e}")

    # ==================== 公共API方法 ====================

    def add_quality_listener(self, listener: Callable[[UnifiedQualityReport], None]):
        """添加质量监听器;shutdown后拒绝复活"""
        if getattr(self, '_disposed', False):
            return False
        with self._listener_lock:
            self._quality_listeners.append(listener)
        return True

    def remove_quality_listener(self, listener: Callable[[UnifiedQualityReport], None]):
        """移除质量监听器"""
        with self._listener_lock:
            if listener in self._quality_listeners:
                self._quality_listeners.remove(listener)

    def get_quality_history(self, data_source: str, table_name: str,
                            days: int = 30) -> List[Dict[str, Any]]:
        """获取质量历史记录:DB异常返[]但标 degraded/last_error,与真无历史可区分。"""
        if isinstance(days,bool) or not isinstance(days,int) or not (1<=days<=3650):
            raise ValueError(f'days须整数[1,3650]: {days!r}')
        if not self.enable_persistence:
            if getattr(self, '_persistence_init_failed', False):
                self.last_history_error = 'persistence_init_failed'
                self.last_history_degraded = True
                self.last_error = self.last_history_error
            else:  # 主动禁用持久化=真无历史,不误标 degraded
                self.last_history_error = None
                self.last_history_degraded = False
                self.last_error = None
            return []
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.execute("""
                    SELECT * FROM quality_reports
                    WHERE data_source = ? AND table_name = ?
                    AND check_timestamp >= datetime('now', ?)
                    ORDER BY check_timestamp DESC LIMIT 10000
                """, [data_source, table_name, f'-{days} days'])

                rows = [dict(row) for row in cursor.fetchall()]
            self.last_history_error = None
            self.last_history_degraded = False
            self.last_error = None
            return rows

        except Exception as e:
            logger.error(f"获取质量历史失败: {e}")
            self.last_history_error = str(e)
            self.last_history_degraded = True
            self.last_error = str(e)
            return []

    def get_quality_trends(self, data_source: str, table_name: str,
                           days: int = 30) -> Dict[str, Any]:
        """获取质量趋势分析"""
        history = self.get_quality_history(data_source, table_name, days)

        if not history:
            return {'data_source': data_source, 'table_name': table_name,
                    'period_days': days, 'check_count': 0, 'raw_count': 0,
                    'invalid_count': 0, 'average_score': None, 'min_score': None,
                    'max_score': None, 'score_trend': 'unknown',
                    'latest_score': None, 'timestamps': [], 'scores': [],
                    'error': getattr(self, 'last_history_error', None),
                    'degraded': bool(getattr(self, 'last_history_degraded', False))}

        def _valid_score(v):
            if isinstance(v, bool) or v is None:
                return None
            try:
                fv = float(v)
            except (TypeError, ValueError, OverflowError):
                return None
            return fv if fv == fv and abs(fv) != float('inf') and 0.0 <= fv <= 1.0 else None
        _pairs = [(_valid_score(r.get('overall_score')), r.get('check_timestamp'))
                  for r in history if isinstance(r, dict)]
        _valid = [(s, t) for s, t in _pairs if s is not None]
        scores = [s for s, _ in _valid]
        timestamps = [t for _, t in _valid]
        if len(scores) < 2:
            _trend = 'unknown'  # 样本不足/NaN不落stable冒充平稳
        elif scores[0] > scores[-1]:
            _trend = 'improving'
        elif scores[0] < scores[-1]:
            _trend = 'declining'
        else:
            _trend = 'stable'
        return {
            'data_source': data_source,
            'table_name': table_name,
            'period_days': days,
            'check_count': len(scores),
            'raw_count': len(history),
            'invalid_count': len(history) - len(scores),
            'average_score': float(np.mean(scores)) if scores else None,
            'min_score': min(scores) if scores else None,
            'max_score': max(scores) if scores else None,
            'score_trend': _trend,
            'latest_score': scores[0] if scores else None,
            'timestamps': timestamps,
            'scores': scores,
            'error': getattr(self, 'last_history_error', None),
            'degraded': bool(getattr(self, 'last_history_degraded', False))
        }

    def get_statistics(self) -> Dict[str, Any]:
        """获取监控统计信息"""
        return self._stats.copy()

    def get_quality_summary(self) -> Dict[str, Any]:
        """五维质量汇总:排除未评估报告;assessed须有已评估报告且其非stale。"""
        with self._cache_lock:
            reports = list(self._quality_cache.values())
        dims = ('completeness', 'accuracy', 'consistency', 'timeliness', 'validity')
        if not reports:
            return {'overall_score': None, **{d: None for d in dims},
                    'assessed': False, 'report_count': 0, 'total_report_count': 0,
                    'unassessed_count': 0, 'stale': False}
        def _score_or_none(v):
            if isinstance(v, bool) or v is None:
                return None
            try:
                fv = float(v)
            except (TypeError, ValueError, OverflowError):
                return None
            return fv if fv == fv and abs(fv) != float('inf') and 0.0 <= fv <= 1.0 else None
        assessed_reports = [r for r in reports
                            if _score_or_none(getattr(r, 'overall_score', None)) is not None]
        _now = datetime.now()
        _ages = []
        for r in assessed_reports:
            _ts = getattr(r, 'check_timestamp', None)
            try:
                _ages.append((_now - _ts).total_seconds()
                             if isinstance(_ts, datetime) and _ts.tzinfo is None else None)
            except Exception:
                _ages.append(None)
        _stale = any(a is None or a < -60 or a > 86400 for a in _ages)
        if not assessed_reports:
            return {'overall_score': None, **{d: None for d in dims},
                    'assessed': False, 'report_count': 0,
                    'total_report_count': len(reports),
                    'unassessed_count': len(reports), 'stale': False}
        out = {'assessed': not _stale, 'stale': _stale,
               'report_count': len(assessed_reports),
               'total_report_count': len(reports),
               'unassessed_count': len(reports) - len(assessed_reports),
               'oldest_age_seconds': max([a for a in _ages if a is not None], default=None)}
        out['overall_score'] = (sum(float(r.overall_score) for r in assessed_reports)
                                / len(assessed_reports))
        for d in dims:
            vals = []
            for r in assessed_reports:
                for dim, score in (getattr(r, 'dimension_scores', {}) or {}).items():
                    if getattr(dim, 'value', str(dim)) != d:
                        continue
                    _st = str(getattr(getattr(score, 'status', None), 'value',
                                      getattr(score, 'status', '')) or '').lower()
                    _det = getattr(score, 'details', None) or {}
                    if _st in ('skipped', 'unknown') or (isinstance(_det, dict) and _det.get('unknown')):
                        continue
                    _v = _score_or_none(getattr(score, 'score', score))
                    if _v is not None:
                        vals.append(_v)
            out[d] = sum(vals) / len(vals) if vals else None
        return out

    def register_monitoring_target(self, name: str, data_or_callable,
                                   data_source: str = "monitor", table_name: str = "target",
                                   data_type: str = "kline") -> bool:
        """注册实时监控目标:DataFrame或返回DataFrame的callable,loop真跑检查。"""
        if getattr(self, '_disposed', False) or not name:
            return False
        with self._monitoring_targets_lock:
            self._monitoring_targets[str(name)] = {
                'data': data_or_callable, 'data_source': data_source,
                'table_name': table_name, 'data_type': data_type}
        return True

    def get_monitoring_status(self) -> Dict[str, Any]:
        with self._monitoring_targets_lock:
            _n = len(self._monitoring_targets)
        return {'active': self._monitoring_active, 'status': self._monitoring_status,
                'disposed': getattr(self, '_disposed', False), 'targets': _n,
                'degraded': self._monitoring_status.startswith('degraded'),
                'last_check': self._last_monitoring_check,
                'last_error': self._last_monitoring_error}

    def start_real_time_monitoring(self, interval_seconds: int = 300):
        """启动实时监控;interval域[1,86400],无目标标degraded不假报实时。"""
        if getattr(self, '_disposed', False):
            self._monitoring_status = 'disposed'; return False
        if not self.enable_real_time_monitoring:
            logger.warning("实时监控未启用"); return False
        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float)) \
                or interval_seconds != interval_seconds or abs(interval_seconds) == float('inf') \
                or not (1 <= interval_seconds <= 86400):
            self._monitoring_status = 'degraded_invalid_interval'
            self._last_monitoring_error = f'interval须[1,86400]: {interval_seconds!r}'
            logger.warning(self._last_monitoring_error); return False
        with self._monitoring_lock:
            if self._monitoring_active:
                logger.warning("实时监控已在运行"); return False
            self._monitoring_active = True
            with self._monitoring_targets_lock:
                _has = bool(self._monitoring_targets)
            self._monitoring_status = 'running' if _has else 'degraded_no_targets'
            self._monitoring_thread = threading.Thread(
                target=self._monitoring_loop, args=(float(interval_seconds),),
                daemon=True, name="QualityMonitor")
            self._monitoring_thread.start()
        logger.info(f"实时质量监控已启动，检查间隔: {interval_seconds}秒, 状态:{self._monitoring_status}")
        return True

    def stop_real_time_monitoring(self):
        """停止实时质量监控"""
        with self._monitoring_lock:
            if not self._monitoring_active:
                return False
            self._monitoring_active = False
            _t = self._monitoring_thread
        # 锁外join:loop可能正跑检查回调,持锁join易死锁/假停
        if _t and _t.is_alive() and _t is not threading.current_thread():
            _t.join(timeout=5)
        if _t and _t.is_alive():
            logger.error("实时质量监控线程未真停")
            self._monitoring_active = True
            return False
        self._monitoring_status = 'idle'
        logger.info("实时质量监控已停止")
        return True

    def _monitoring_loop(self, interval_seconds: int):
        """监控循环:真对注册目标跑check_data_quality;无目标degraded披露。"""
        while self._monitoring_active and not getattr(self, '_disposed', False):
            try:
                with self._monitoring_targets_lock:
                    targets = dict(self._monitoring_targets)
                if not targets:
                    self._monitoring_status = 'degraded_no_targets'
                else:
                    self._monitoring_status = 'running'
                    for _name, _t in targets.items():
                        if not self._monitoring_active:
                            break
                        _data = _t['data']() if callable(_t['data']) else _t['data']
                        if _data is not None:
                            self.check_data_quality(_data, _t['data_source'],
                                                    _t['table_name'], _t['data_type'])
                    self._last_monitoring_check = datetime.now().isoformat()
                    self._last_monitoring_error = None
                # 分片sleep使stop及时生效,不忙循环
                _waited = 0.0
                while self._monitoring_active and _waited < interval_seconds:
                    time.sleep(min(0.5, interval_seconds - _waited)); _waited += 0.5
            except Exception as e:
                logger.error(f"质量监控循环出错: {e}")
                self._monitoring_status = 'degraded_error'
                self._last_monitoring_error = str(e)
                time.sleep(min(60, max(1, interval_seconds)))

    def shutdown(self) -> bool:
        """关闭监控器:_disposed终态闸,未真停返False不置disposed。"""
        try:
            if self._monitoring_active and self.stop_real_time_monitoring() is False:
                return False
            self._disposed = True
            self._monitoring_status = 'disposed'
            with self._listener_lock:
                self._quality_listeners.clear()
            with self._cache_lock:
                self._quality_cache.clear()
            with self._monitoring_targets_lock:
                self._monitoring_targets.clear()
            logger.info("统一数据质量监控器已关闭"); return True
        except Exception as e:
            logger.error(f"关闭质量监控器失败: {e}"); return False

# 全局单例实例
_unified_quality_monitor: Optional[UnifiedDataQualityMonitor] = None
_monitor_lock = threading.Lock()

def get_unified_quality_monitor() -> UnifiedDataQualityMonitor:
    """获取全局统一质量监控器实例"""
    global _unified_quality_monitor

    if _unified_quality_monitor is None or getattr(_unified_quality_monitor, '_disposed', False):
        with _monitor_lock:
            if _unified_quality_monitor is None or getattr(_unified_quality_monitor, '_disposed', False):
                _unified_quality_monitor = UnifiedDataQualityMonitor()

    return _unified_quality_monitor

def initialize_unified_quality_monitor(db_path: Optional[str] = None,
                                       enable_persistence: bool = True,
                                       enable_real_time_monitoring: bool = True) -> UnifiedDataQualityMonitor:
    """初始化全局统一质量监控器"""
    global _unified_quality_monitor

    with _monitor_lock:
        if _unified_quality_monitor is not None:
            _unified_quality_monitor.shutdown()

        _unified_quality_monitor = UnifiedDataQualityMonitor(
            db_path=db_path,
            enable_persistence=enable_persistence,
            enable_real_time_monitoring=enable_real_time_monitoring
        )

    return _unified_quality_monitor

