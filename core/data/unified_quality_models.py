#!/usr/bin/env python3
"""
统一数据质量模型定义

整合所有数据质量相关的数据模型和枚举定义，确保质量指标的一致性和完整性
对标Bloomberg Terminal、Wind万得等专业软件的质量标准
"""

from dataclasses import dataclass, field
from datetime import datetime, date, timedelta, timezone
from typing import Optional, List, Dict, Any, Union
from decimal import Decimal
from enum import Enum
import json
import math as _math
import copy as _copy

def _finite_number(value):
    """有限非bool数值(float)或None;Decimal/numpy标量可,字符串不可。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, (int, float)):
        return float(value) if _math.isfinite(value) else None
    if type(value).__module__.startswith('numpy') and type(value).__name__ not in ('bool_', 'bool'):
        try:
            _f = float(value)
            return _f if _math.isfinite(_f) else None
        except (TypeError, ValueError, OverflowError):
            return None
    return None

def _valid_unit_score(value):
    _f = _finite_number(value)
    return _f if (_f is not None and 0.0 <= _f <= 1.0) else None

class DataQuality(Enum):
    """
    数据质量等级枚举

    对标专业金融软件的质量分级标准：
    - Bloomberg Terminal: AAA/AA/A/BBB/BB/B/CCC等级
    - Wind万得: 优秀/良好/一般/较差等级
    - Refinitiv Eikon: High/Medium/Low质量等级
    """
    EXCELLENT = "excellent"     # 优秀 (>0.95) - 对标AAA级
    GOOD = "good"              # 良好 (0.85-0.95) - 对标AA级
    FAIR = "fair"              # 一般 (0.70-0.85) - 对标A级
    POOR = "poor"              # 较差 (<0.70) - 对标BBB级以下
    UNKNOWN = "unknown"        # 未知 - 未进行质量评估
    ERROR = "error"            # 错误 - 质量检查过程出错

    @classmethod
    def from_score(cls, score: float) -> 'DataQuality':
        """根据评分确定质量等级;域外/非有限/bool/非数值一律UNKNOWN不冒充等级"""
        _s = _valid_unit_score(score)
        if _s is None:
            return cls.UNKNOWN
        score = _s
        if score >= 0.95:
            return cls.EXCELLENT
        elif score >= 0.85:
            return cls.GOOD
        elif score >= 0.70:
            return cls.FAIR
        else:
            return cls.POOR

    def get_score_range(self) -> tuple:
        """获取质量等级对应的评分范围"""
        ranges = {
            self.EXCELLENT: (0.95, 1.0),
            self.GOOD: (0.85, 0.95),
            self.FAIR: (0.70, 0.85),
            self.POOR: (0.0, 0.70),
            self.UNKNOWN: (0.0, 0.0),
            self.ERROR: (-1.0, -1.0)
        }
        return ranges.get(self, (0.0, 0.0))

    def get_color_code(self) -> str:
        """获取质量等级对应的颜色代码（用于UI显示）"""
        colors = {
            self.EXCELLENT: "#28a745",  # 绿色
            self.GOOD: "#17a2b8",       # 蓝色
            self.FAIR: "#ffc107",       # 黄色
            self.POOR: "#dc3545",       # 红色
            self.UNKNOWN: "#6c757d",    # 灰色
            self.ERROR: "#343a40"       # 深灰色
        }
        return colors.get(self, "#6c757d")

    def get_description(self) -> str:
        """获取质量等级描述"""
        descriptions = {
            self.EXCELLENT: "数据质量优秀，可直接用于关键业务决策",
            self.GOOD: "数据质量良好，适合大多数分析场景",
            self.FAIR: "数据质量一般，建议谨慎使用并进行额外验证",
            self.POOR: "数据质量较差，不建议用于重要分析",
            self.UNKNOWN: "数据质量未知，需要进行质量评估",
            self.ERROR: "质量检查过程出错，无法确定数据质量"
        }
        return descriptions.get(self, "未知质量等级")

class QualityDimension(Enum):
    """质量维度枚举"""
    COMPLETENESS = "completeness"       # 完整性
    ACCURACY = "accuracy"              # 准确性
    CONSISTENCY = "consistency"        # 一致性
    TIMELINESS = "timeliness"         # 及时性
    VALIDITY = "validity"             # 有效性
    UNIQUENESS = "uniqueness"         # 唯一性
    INTEGRITY = "integrity"           # 完整性（引用完整性）
    CONFORMITY = "conformity"         # 符合性

class QualityCheckStatus(Enum):
    """质量检查状态"""
    PENDING = "pending"               # 待检查
    RUNNING = "running"               # 检查中
    COMPLETED = "completed"           # 已完成
    FAILED = "failed"                # 检查失败
    SKIPPED = "skipped"              # 已跳过

class QualityIssueLevel(Enum):
    """质量问题级别"""
    CRITICAL = "critical"             # 严重问题 - 影响数据基本可用性
    HIGH = "high"                    # 高级问题 - 影响数据准确性
    MEDIUM = "medium"                # 中级问题 - 影响数据质量
    LOW = "low"                      # 低级问题 - 轻微影响
    INFO = "info"                    # 信息提示 - 仅供参考

    def get_priority_score(self) -> int:
        """获取优先级评分（用于排序）"""
        scores = {
            self.CRITICAL: 5,
            self.HIGH: 4,
            self.MEDIUM: 3,
            self.LOW: 2,
            self.INFO: 1
        }
        return scores.get(self, 0)

@dataclass
class QualityDimensionScore:
    """质量维度评分"""
    dimension: QualityDimension
    score: float                      # 0.0-1.0
    weight: float = 1.0              # 权重
    status: QualityCheckStatus = QualityCheckStatus.PENDING
    message: str = ""
    details: Dict[str, Any] = field(default_factory=dict)
    check_time: datetime = field(default_factory=datetime.now)

    def __post_init__(self):
        if isinstance(self.dimension, str):
            self.dimension = QualityDimension(self.dimension)
        if not isinstance(self.dimension, QualityDimension):
            raise ValueError(f"dimension须QualityDimension: {self.dimension!r}")
        _s = _valid_unit_score(self.score)
        if _s is None:
            raise ValueError(f"维度分须有限非bool 0..1: {self.score!r}")
        self.score = _s
        _w = _finite_number(self.weight)
        if _w is None or _w <= 0:
            raise ValueError(f"维度权重须有限非bool正数: {self.weight!r}")
        self.weight = _w
        if isinstance(self.status, str):
            self.status = QualityCheckStatus(self.status)
        if not isinstance(self.status, QualityCheckStatus):
            raise ValueError(f"status须QualityCheckStatus: {self.status!r}")
        if not isinstance(self.message, str):
            raise ValueError("message须字符串")
        if not isinstance(self.details, dict):
            raise ValueError("details须dict")
        self.details = _copy.deepcopy(self.details)
        if not isinstance(self.check_time, datetime):
            raise ValueError("check_time须datetime")
        _now = datetime.now(timezone.utc) if self.check_time.tzinfo else datetime.now()
        _ct = self.check_time.astimezone(timezone.utc) if self.check_time.tzinfo else self.check_time
        if _ct > _now + timedelta(seconds=60):
            raise ValueError(f"check_time不得为未来: {self.check_time!r}")

    @property
    def assessed_score(self):
        """非COMPLETED维度未评估:None与真0分区分。"""
        return self.score if self.status == QualityCheckStatus.COMPLETED else None

    @property
    def weighted_score(self):
        """加权评分;非COMPLETED未评估返None,真0分与未评估区分。"""
        if self.status != QualityCheckStatus.COMPLETED:
            return None
        return self.score * self.weight

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'dimension': self.dimension.value,
            'score': self.assessed_score,
            'weight': self.weight,
            'status': self.status.value,
            'message': self.message,
            'details': _copy.deepcopy(self.details),
            'check_time': self.check_time.isoformat(),
            'weighted_score': self.weighted_score
        }

@dataclass
class QualityIssue:
    """质量问题详情"""
    issue_id: str
    dimension: QualityDimension
    level: QualityIssueLevel
    title: str
    description: str
    field_name: Optional[str] = None
    record_count: int = 0
    percentage: float = 0.0
    recommendation: Optional[str] = None
    fix_suggestion: Optional[str] = None
    impact_assessment: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.now)
    resolved_at: Optional[datetime] = None
    is_resolved: bool = False

    def __post_init__(self):
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if not isinstance(self.issue_id, str) or not self.issue_id.strip():
            raise ValueError("issue_id须非空字符串")
        if isinstance(self.dimension, str):
            self.dimension = QualityDimension(self.dimension)
        if isinstance(self.level, str):
            self.level = QualityIssueLevel(self.level)
        if not isinstance(self.dimension, QualityDimension) or not isinstance(self.level, QualityIssueLevel):
            raise ValueError("dimension/level须对应枚举")
        if isinstance(self.record_count, bool) or not isinstance(self.record_count, int) or self.record_count < 0:
            raise ValueError(f"record_count须非负整数: {self.record_count!r}")
        _p = _finite_number(self.percentage)
        if _p is None or not (0.0 <= _p <= 100.0):
            raise ValueError(f"percentage须有限0..100: {self.percentage!r}")
        self.percentage = _p
        if not _ivb(self.is_resolved):
            raise ValueError(f"is_resolved须布尔: {self.is_resolved!r}")
        self.is_resolved = _sb(self.is_resolved)
        for _f in ('title', 'description'):
            if not isinstance(getattr(self, _f), str) or not getattr(self, _f).strip():
                raise ValueError(f"{_f}须非空字符串")
        for _f in ('field_name', 'recommendation', 'fix_suggestion',
                   'impact_assessment'):
            _v = getattr(self, _f)
            if _v is not None and not isinstance(_v, str):
                raise ValueError(f"{_f}须字符串或None")
        if not isinstance(self.created_at, datetime):
            raise ValueError("created_at须datetime")
        if self.resolved_at is not None and not isinstance(self.resolved_at, datetime):
            raise ValueError("resolved_at须datetime或None")
        def _not_future(_t, _name):
            _now = datetime.now(timezone.utc) if _t.tzinfo else datetime.now()
            _tt = _t.astimezone(timezone.utc) if _t.tzinfo else _t
            if _tt > _now + timedelta(seconds=60):
                raise ValueError(f"{_name}不得为未来: {_t!r}")
        _not_future(self.created_at, 'created_at')
        if self.resolved_at is not None:
            _not_future(self.resolved_at, 'resolved_at')
        if self.is_resolved and self.resolved_at is None:
            raise ValueError("已解决须resolved_at,不编造解决时间")
        if not self.is_resolved and self.resolved_at is not None:
            raise ValueError("未解决不得带resolved_at")
        if self.resolved_at is not None:
            if (self.created_at.tzinfo is None) != (self.resolved_at.tzinfo is None):
                raise ValueError("created_at/resolved_at时区不一致")
            if self.resolved_at < self.created_at:
                raise ValueError("resolved_at早于created_at")

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'issue_id': self.issue_id,
            'dimension': self.dimension.value,
            'level': self.level.value,
            'title': self.title,
            'description': self.description,
            'field_name': self.field_name,
            'record_count': self.record_count,
            'percentage': self.percentage,
            'recommendation': self.recommendation,
            'fix_suggestion': self.fix_suggestion,
            'impact_assessment': self.impact_assessment,
            'created_at': self.created_at.isoformat(),
            'resolved_at': self.resolved_at.isoformat() if self.resolved_at else None,
            'is_resolved': self.is_resolved,
            'priority_score': self.level.get_priority_score()
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'QualityIssue':
        """从字典创建"""
        return cls(
            issue_id=data['issue_id'],
            dimension=QualityDimension(data['dimension']),
            level=QualityIssueLevel(data['level']),
            title=data['title'],
            description=data['description'],
            field_name=data.get('field_name'),
            record_count=data.get('record_count', 0),
            percentage=data.get('percentage', 0.0),
            recommendation=data.get('recommendation'),
            fix_suggestion=data.get('fix_suggestion'),
            impact_assessment=data.get('impact_assessment'),
            created_at=datetime.fromisoformat(data['created_at']),
            resolved_at=datetime.fromisoformat(data['resolved_at']) if data.get('resolved_at') else None,
            is_resolved=data.get('is_resolved', False)
        )

@dataclass
class UnifiedDataQualityMetrics:
    """
    统一数据质量指标模型

    整合所有质量相关指标，提供完整的质量评估结果
    对标专业金融软件的质量报告格式
    """
    # 基本信息
    data_source: str                    # 数据源名称
    table_name: str                     # 表名
    schema_name: Optional[str] = None   # 模式名
    metric_date: date = field(default_factory=date.today)

    # 数据统计
    total_records: int = 0              # 总记录数
    total_fields: int = 0               # 总字段数
    null_records: int = 0               # 空值记录数
    duplicate_records: int = 0          # 重复记录数
    invalid_records: int = 0            # 无效记录数

    # 维度评分
    dimension_scores: Dict[QualityDimension, QualityDimensionScore] = field(default_factory=dict)

    # 综合评分
    overall_score: Optional[Decimal] = None    # 综合评分;None=未评估(无完成维度/覆盖不足)
    quality_level: DataQuality = DataQuality.UNKNOWN

    # 质量问题
    issues: List[QualityIssue] = field(default_factory=list)

    # 各维度原始检查结果(键为QualityDimension,值为检查器结果对象);
    # 此前字段缺失致check_data_quality恒崩、落库永不执行
    check_results: Dict[Any, Any] = field(default_factory=dict)
    coverage: float = 0.0          # 已评估维度权重占比,未知不冒充已评估
    degraded: bool = False
    persistence_failed: bool = False

    # 统计汇总
    critical_issues: int = 0
    high_issues: int = 0
    medium_issues: int = 0
    low_issues: int = 0
    info_issues: int = 0

    # 趋势信息
    previous_score: Optional[Decimal] = None
    score_trend: Optional[str] = None   # "improving", "declining", "stable"

    # 建议和行动项
    recommendations: List[str] = field(default_factory=list)
    action_items: List[str] = field(default_factory=list)

    # 元数据
    check_timestamp: datetime = field(default_factory=datetime.now)
    check_duration: float = 0.0         # 检查耗时（秒）
    checker_version: str = "1.0"        # 检查器版本
    rule_version: str = "1.0"           # 规则版本

    def __post_init__(self):
        """后处理初始化:键值dimension互核、coverage/degraded校验后重算综合分"""
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if not isinstance(self.data_source, str) or not self.data_source.strip():
            raise ValueError("data_source须非空字符串")
        if not isinstance(self.table_name, str) or not self.table_name.strip():
            raise ValueError("table_name须非空字符串")
        for _f in ('total_records','total_fields','null_records','duplicate_records','invalid_records'):
            _v = getattr(self, _f)
            if isinstance(_v, bool) or not isinstance(_v, int) or _v < 0:
                raise ValueError(f"{_f}须非负整数: {_v!r}")
        if not isinstance(self.dimension_scores, dict):
            raise ValueError("dimension_scores须dict")
        _norm = {}
        for _k, _v in self.dimension_scores.items():
            _dim = QualityDimension(_k) if isinstance(_k, str) else _k
            if not isinstance(_dim, QualityDimension):
                raise ValueError(f"dimension_scores键非法: {_k!r}")
            if not isinstance(_v, QualityDimensionScore):
                raise ValueError(f"dimension_scores值须QualityDimensionScore: {_v!r}")
            if _v.dimension != _dim:
                raise ValueError(f"dimension_scores键值dimension不一致: {_dim} vs {_v.dimension}")
            if _dim in _norm:
                raise ValueError(f"dimension_scores重复维度: {_dim}")
            _norm[_dim] = _copy.deepcopy(_v)  # 断活引用,外部改不污染指标
        self.dimension_scores = _norm
        _cov = _valid_unit_score(self.coverage)
        if _cov is None:
            raise ValueError(f"coverage须有限非bool 0..1: {self.coverage!r}")
        self.coverage = _cov
        for _f in ('degraded', 'persistence_failed'):
            if not _ivb(getattr(self, _f)):
                raise ValueError(f"{_f}须布尔: {getattr(self, _f)!r}")
            setattr(self, _f, _sb(getattr(self, _f)))
        if self.previous_score is not None:  # 无条件校验,不因overall未评估放行坏值
            _ps = _valid_unit_score(self.previous_score)
            if _ps is None:
                raise ValueError(f"previous_score须有限非bool 0..1: {self.previous_score!r}")
            self.previous_score = Decimal(str(_ps))
        if not isinstance(self.check_timestamp, datetime):
            raise ValueError(f"check_timestamp须datetime: {self.check_timestamp!r}")
        _now = datetime.now(timezone.utc) if self.check_timestamp.tzinfo else datetime.now()
        _ts = self.check_timestamp.astimezone(timezone.utc) if self.check_timestamp.tzinfo else self.check_timestamp
        if _ts > _now + timedelta(seconds=60):
            raise ValueError(f"check_timestamp不得为未来: {self.check_timestamp!r}")
        _dur = _finite_number(self.check_duration)
        if _dur is None or _dur < 0:
            raise ValueError(f"check_duration须有限非bool非负: {self.check_duration!r}")
        self.check_duration = _dur
        # 计数勾稽:duplicate/invalid为记录数<=total;null可为单元格数<=total*fields
        for _f in ('duplicate_records', 'invalid_records'):
            if getattr(self, _f) > self.total_records:
                raise ValueError(f"{_f}不得超过total_records")
        if self.null_records > self.total_records * max(1, self.total_fields):
            raise ValueError("null_records超过total_records*total_fields勾稽上限")
        if not isinstance(self.check_results, dict):
            raise ValueError("check_results须dict")
        # check_results 规范键去重:'completeness' 与枚举同键冲突拒绝
        _cr_norm = {}
        for _k, _v in self.check_results.items():
            _ck = _k
            if isinstance(_k, str):
                try:
                    _ck = QualityDimension(_k)
                except ValueError:
                    _ck = _k
            if _ck in _cr_norm:
                raise ValueError(f"check_results重复规范键: {_k!r}")
            _cr_norm[_ck] = _v
        self.check_results = _copy.deepcopy(_cr_norm)
        for _f in ('issues', 'recommendations', 'action_items'):
            _v = getattr(self, _f)
            if _v is None:
                _v = []
            if isinstance(_v, (str, bytes, dict)) or not isinstance(_v, (list, tuple)):
                raise ValueError(f"{_f}须list,拒绝{type(_v).__name__}拆字/拆键")
            setattr(self, _f, _copy.deepcopy(list(_v)))
        if any(not isinstance(i, QualityIssue) for i in self.issues):
            raise ValueError("issues须QualityIssue列表")
        _issue_ids = [i.issue_id for i in self.issues]
        if len(set(_issue_ids)) != len(_issue_ids):
            raise ValueError("issues重复issue_id拒绝")
        for _f in ('recommendations', 'action_items'):
            if any(not isinstance(x, str) for x in getattr(self, _f)):
                raise ValueError(f"{_f}须字符串列表")
        if self.schema_name is not None and not isinstance(self.schema_name, str):
            raise ValueError("schema_name须字符串或None")
        if not isinstance(self.metric_date, date) or isinstance(self.metric_date, datetime):
            raise ValueError("metric_date须date")
        if self.metric_date > date.today():
            raise ValueError(f"metric_date不得为未来: {self.metric_date!r}")
        self._update_issue_counts()
        self._calculate_overall_score()
        self._determine_quality_level()
        self._calculate_trend()

    def _update_issue_counts(self):
        """更新问题统计"""
        self.critical_issues = sum(1 for issue in self.issues if issue.level == QualityIssueLevel.CRITICAL)
        self.high_issues = sum(1 for issue in self.issues if issue.level == QualityIssueLevel.HIGH)
        self.medium_issues = sum(1 for issue in self.issues if issue.level == QualityIssueLevel.MEDIUM)
        self.low_issues = sum(1 for issue in self.issues if issue.level == QualityIssueLevel.LOW)
        self.info_issues = sum(1 for issue in self.issues if issue.level == QualityIssueLevel.INFO)

    # 覆盖率低于此值总分未评估:少数维度高分不得冒充整体优秀
    MIN_COVERAGE = 0.5

    def _calculate_overall_score(self):
        """计算综合评分;无COMPLETED或覆盖<50% => None未评估+degraded。"""
        self._recalculate_coverage()
        _done = [s for s in self.dimension_scores.values()
                 if s.status == QualityCheckStatus.COMPLETED]
        if not _done or self.coverage < self.MIN_COVERAGE:
            self.overall_score = None
            self.degraded = True
            return
        _tw = sum(Decimal(str(s.weight)) for s in _done)
        self.overall_score = (sum(Decimal(str(s.weighted_score)) for s in _done) / _tw
                              if _tw > 0 else None)
        if self.coverage < 1.0:
            self.degraded = True

    def _determine_quality_level(self):
        """确定质量等级;总分未评估=UNKNOWN,不以序列化分冒充等级。"""
        if self.overall_score is None:
            self.quality_level = DataQuality.UNKNOWN
            return
        self.quality_level = DataQuality.from_score(float(self.overall_score))

    def _recalculate_coverage(self):
        _total = sum(s.weight for s in self.dimension_scores.values())
        _done = sum(s.weight for s in self.dimension_scores.values()
                    if s.status == QualityCheckStatus.COMPLETED)
        self.coverage = (_done / _total) if _total > 0 else 0.0

    def _calculate_trend(self):
        """计算趋势;overall/previous任一未评估趋势=None,不冒充stable。"""
        if self.previous_score is None or self.overall_score is None:
            self.score_trend = None
            return
        if True:
            diff = self.overall_score - self.previous_score
            if abs(diff) < Decimal('0.01'):  # 差异小于1%认为稳定
                self.score_trend = "stable"
            elif diff > 0:
                self.score_trend = "improving"
            else:
                self.score_trend = "declining"

    def add_dimension_score(self, dimension: QualityDimension, score: float,
                            weight: float = 1.0, message: str = "",
                            details: Optional[Dict[str, Any]] = None,
                            status: QualityCheckStatus = QualityCheckStatus.COMPLETED):
        """添加维度评分;未知维度传SKIPPED,不进综合分分母冒充已评估"""
        _s = _valid_unit_score(score)
        if _s is None:
            _s = 0.0
            status = QualityCheckStatus.SKIPPED
        if isinstance(dimension, str):
            dimension = QualityDimension(dimension)
        dimension_score = QualityDimensionScore(
            dimension=dimension,
            score=_s,
            weight=weight,
            status=status,
            message=message,
            details=details or {}
        )
        self.dimension_scores[dimension] = _copy.deepcopy(dimension_score)
        self._calculate_overall_score()
        self._determine_quality_level()
        self.score_trend = None
        self._calculate_trend()

    def add_issue(self, issue: QualityIssue):
        """添加质量问题:校验+deepcopy断活引用+回执,重复id拒绝。"""
        if not isinstance(issue, QualityIssue):
            return {'success': False, 'error': 'invalid_issue_type'}
        if any(i.issue_id == issue.issue_id for i in self.issues):
            return {'success': False, 'error': 'duplicate_issue_id',
                    'issue_id': issue.issue_id}
        self.issues.append(_copy.deepcopy(issue))
        self._update_issue_counts()
        return {'success': True, 'issue_id': issue.issue_id}

    def get_issues_by_level(self, level: QualityIssueLevel) -> List[QualityIssue]:
        """根据级别获取问题列表(deepcopy,改返回值不污染内部)"""
        if isinstance(level, str):
            level = QualityIssueLevel(level)
        return _copy.deepcopy(
            [issue for issue in self.issues if issue.level == level])

    def get_issues_by_dimension(self, dimension: QualityDimension) -> List[QualityIssue]:
        """根据维度获取问题列表(deepcopy)"""
        if isinstance(dimension, str):
            dimension = QualityDimension(dimension)
        return _copy.deepcopy(
            [issue for issue in self.issues if issue.dimension == dimension])

    def get_critical_issues(self) -> List[QualityIssue]:
        """获取严重问题列表"""
        return self.get_issues_by_level(QualityIssueLevel.CRITICAL)

    def get_high_priority_issues(self) -> List[QualityIssue]:
        """获取高优先级问题列表(deepcopy,改返回值不污染内部)"""
        return _copy.deepcopy(
            [issue for issue in self.issues
             if issue.level in [QualityIssueLevel.CRITICAL, QualityIssueLevel.HIGH]])

    def get_unresolved_issues(self) -> List[QualityIssue]:
        """获取未解决问题列表(deepcopy)"""
        return _copy.deepcopy(
            [issue for issue in self.issues if not issue.is_resolved])

    def resolve_issue(self, issue_id: str):
        """标记问题为已解决并回执:未知id明确失败不假成功,
        已解决幂等不覆盖 resolved_at。"""
        if not isinstance(issue_id, str) or not issue_id.strip():
            return {'success': False, 'error': 'invalid_issue_id'}
        for issue in self.issues:
            if issue.issue_id == issue_id:
                if issue.is_resolved:
                    return {'success': True, 'issue_id': issue_id,
                            'already_resolved': True,
                            'resolved_at': (issue.resolved_at.isoformat()
                                            if issue.resolved_at else None)}
                issue.is_resolved = True
                issue.resolved_at = datetime.now()
                return {'success': True, 'issue_id': issue_id,
                        'already_resolved': False,
                        'resolved_at': issue.resolved_at.isoformat()}
        return {'success': False, 'error': 'issue_not_found',
                'issue_id': issue_id}

    def get_summary(self) -> Dict[str, Any]:
        """获取质量摘要"""
        return {
            'data_source': self.data_source,
            'table_name': self.table_name,
            'total_records': self.total_records,
            'overall_score': float(self.overall_score) if self.overall_score is not None else None,
            'assessed': self.overall_score is not None,
            'quality_level': self.quality_level.value,
            'quality_description': self.quality_level.get_description(),
            'issues_summary': {
                'total': len(self.issues),
                'critical': self.critical_issues,
                'high': self.high_issues,
                'medium': self.medium_issues,
                'low': self.low_issues,
                'info': self.info_issues,
                'unresolved': len(self.get_unresolved_issues())
            },
            'dimension_scores': {
                dim.value: {'score': score.assessed_score, 'status': score.status.value}
                for dim, score in self.dimension_scores.items()
            },
            'trend': self.score_trend,
            'coverage': self.coverage,
            'degraded': self.degraded,
            'persistence_failed': self.persistence_failed,
            'check_timestamp': self.check_timestamp.isoformat(),
            'recommendations_count': len(self.recommendations)
        }

    def to_dict(self) -> Dict[str, Any]:
        """转换为完整字典"""
        return {
            'data_source': self.data_source,
            'table_name': self.table_name,
            'schema_name': self.schema_name,
            'metric_date': self.metric_date.isoformat(),
            'total_records': self.total_records,
            'total_fields': self.total_fields,
            'null_records': self.null_records,
            'duplicate_records': self.duplicate_records,
            'invalid_records': self.invalid_records,
            'dimension_scores': {
                dim.value: score.to_dict() for dim, score in self.dimension_scores.items()
            },
            'overall_score': float(self.overall_score) if self.overall_score is not None else None,
            'assessed': self.overall_score is not None,
            'quality_level': self.quality_level.value,
            'issues': [issue.to_dict() for issue in self.issues],
            'critical_issues': self.critical_issues,
            'high_issues': self.high_issues,
            'medium_issues': self.medium_issues,
            'low_issues': self.low_issues,
            'info_issues': self.info_issues,
            'previous_score': float(self.previous_score) if self.previous_score is not None else None,
            'score_trend': self.score_trend,
            'recommendations': _copy.deepcopy(self.recommendations),
            'action_items': _copy.deepcopy(self.action_items),
            'check_timestamp': self.check_timestamp.isoformat(),
            'check_duration': self.check_duration,
            'checker_version': self.checker_version,
            'rule_version': self.rule_version,
            'coverage': self.coverage,
            'degraded': self.degraded,
            'persistence_failed': self.persistence_failed,
            'check_results': {
                getattr(k, 'value', str(k)): (
                    _copy.deepcopy(v) if isinstance(v, dict) else {
                        'score': getattr(v, 'score', None),
                        'passed': getattr(v, 'passed', None),
                        'details': _copy.deepcopy(getattr(v, 'details', {})),
                    }) for k, v in (self.check_results or {}).items()
            }
        }

    def to_json(self) -> str:
        """转换为JSON字符串"""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, default=str, allow_nan=False)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'UnifiedDataQualityMetrics':
        """从字典创建;重算综合分并恢复coverage/degraded/persistence_failed/check_results"""
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if not isinstance(data, dict):
            raise ValueError("quality metrics data须dict")
        for _req in ('check_timestamp', 'data_source', 'table_name', 'metric_date'):
            if data.get(_req) is None:
                raise ValueError(f"quality metrics missing {_req}")
        _os = None
        if data.get('overall_score') is not None:
            _os = _valid_unit_score(data['overall_score'])
            if _os is None:
                raise ValueError(f"quality overall_score须有限非bool 0..1: {data['overall_score']!r}")
        _prev = None
        if data.get('previous_score') is not None:
            _prev = _valid_unit_score(data['previous_score'])
            if _prev is None:
                raise ValueError("previous_score域外")
            _prev = Decimal(str(_prev))
        metrics = cls(
            data_source=data['data_source'],
            table_name=data['table_name'],
            schema_name=data.get('schema_name'),
            metric_date=(data['metric_date'] if isinstance(data['metric_date'], date)
                         and not isinstance(data['metric_date'], datetime)
                         else date.fromisoformat(str(data['metric_date']))),
            total_records=data.get('total_records', 0),
            total_fields=data.get('total_fields', 0),
            null_records=data.get('null_records', 0),
            duplicate_records=data.get('duplicate_records', 0),
            invalid_records=data.get('invalid_records', 0),
            overall_score=Decimal(str(_os)) if _os is not None else None,
            previous_score=_prev,
            score_trend=data.get('score_trend'),
            recommendations=_copy.deepcopy(data.get('recommendations', [])),
            action_items=_copy.deepcopy(data.get('action_items', [])),
            check_timestamp=(data['check_timestamp'] if isinstance(data['check_timestamp'], datetime)
                             else datetime.fromisoformat(str(data['check_timestamp']))),
            check_duration=data.get('check_duration', 0.0),
            checker_version=data.get('checker_version', '1.0'),
            rule_version=data.get('rule_version', '1.0')
        )
        # 恢复维度评分:键与值内dimension互核,分/权重经构造校验
        dimension_scores_data = data.get('dimension_scores', {})
        if not isinstance(dimension_scores_data, dict):
            raise ValueError("dimension_scores须dict")
        for dim_name, score_data in dimension_scores_data.items():
            dimension = QualityDimension(dim_name) if isinstance(dim_name, str) else dim_name
            if dimension in metrics.dimension_scores:
                raise ValueError(f"dimension_scores重复维度: {dimension}")
            if not isinstance(score_data, dict):
                raise ValueError(f"dimension {dim_name} score_data须dict")
            _inner = score_data.get('dimension')
            if _inner is not None:
                _inner_dim = QualityDimension(_inner) if isinstance(_inner, str) else _inner
                if _inner_dim != dimension:
                    raise ValueError(f"dimension键值不一致: {dim_name} vs {_inner}")
            if score_data.get('status') is None or score_data.get('check_time') is None:
                raise ValueError(f"dimension {dim_name} missing status/check_time")
            if 'score' not in score_data:
                raise ValueError(f"dimension {dim_name} missing score")
            _st = (QualityCheckStatus(score_data['status'])
                   if isinstance(score_data['status'], str) else score_data['status'])
            if score_data['score'] is None and _st == QualityCheckStatus.COMPLETED:
                raise ValueError(f"dimension {dim_name} COMPLETED score不得缺失")
            metrics.dimension_scores[dimension] = QualityDimensionScore(
                dimension=dimension,
                score=score_data['score'] if score_data['score'] is not None else 0.0,
                weight=score_data.get('weight', 1.0),
                status=QualityCheckStatus(score_data['status']) if isinstance(score_data['status'], str) else score_data['status'],
                message=score_data.get('message', ''),
                details=_copy.deepcopy(score_data.get('details', {})),
                check_time=(score_data['check_time'] if isinstance(score_data['check_time'], datetime)
                            else datetime.fromisoformat(str(score_data['check_time'])))
            )
        _issues_raw = data.get('issues', []) or []
        if isinstance(_issues_raw, (str, bytes, dict)) or not isinstance(_issues_raw, (list, tuple)):
            raise ValueError("issues须list")
        for issue_data in _issues_raw:
            if not isinstance(issue_data, dict):
                raise ValueError("issues项须dict")
            _new_issue = QualityIssue.from_dict(_copy.deepcopy(issue_data))
            if any(i.issue_id == _new_issue.issue_id for i in metrics.issues):
                raise ValueError(f"issues重复issue_id: {_new_issue.issue_id}")
            metrics.issues.append(_new_issue)
        # coverage按维度重算不信任序列化值;degraded取或(部分覆盖强制降级)
        if data.get('coverage') is not None and _valid_unit_score(data['coverage']) is None:
            raise ValueError(f"coverage须有限非bool 0..1: {data['coverage']!r}")
        metrics._recalculate_coverage()
        for _f in ('degraded', 'persistence_failed'):
            if _f in data and data[_f] is not None:
                if not _ivb(data[_f]):
                    raise ValueError(f"{_f}须布尔: {data[_f]!r}")
                setattr(metrics, _f, bool(getattr(metrics, _f)) or _sb(data[_f]))
        _cr = data.get('check_results', {})
        if _cr is None:
            _cr = {}
        if not isinstance(_cr, dict):
            raise ValueError("check_results须dict")
        _restored_cr = {}
        for _k, _v in _cr.items():
            try:
                _key = QualityDimension(_k) if isinstance(_k, str) else _k
            except ValueError:
                _key = _k
            if _key in _restored_cr:
                raise ValueError(f"check_results重复规范键: {_k!r}")
            _restored_cr[_key] = _copy.deepcopy(_v)
        metrics.check_results = _restored_cr
        # 重算综合分/等级/趋势(不信任序列化overall_score冒充;无维度=未评估)
        metrics._calculate_overall_score()
        metrics._update_issue_counts()
        metrics._determine_quality_level()
        metrics.score_trend = None
        metrics._calculate_trend()
        return metrics

    @classmethod
    def from_json(cls, json_str: str) -> 'UnifiedDataQualityMetrics':
        """从JSON字符串创建:严格JSON重复键/NaN拒绝。"""
        from core.strict_json import strict_json_loads as _sj213
        data = _sj213(json_str)
        return cls.from_dict(data)

@dataclass
class QualityBenchmark:
    """质量基准"""
    name: str
    description: str
    dimension: QualityDimension
    target_score: float             # 目标评分
    minimum_score: float            # 最低评分
    weight: float = 1.0            # 权重
    industry_standard: Optional[str] = None  # 行业标准
    created_at: datetime = field(default_factory=datetime.now)

    def __post_init__(self):
        if isinstance(self.dimension, str):
            self.dimension = QualityDimension(self.dimension)
        for _f in ('target_score', 'minimum_score'):
            _v = _valid_unit_score(getattr(self, _f))
            if _v is None:
                raise ValueError(f"{_f}须有限非bool 0..1: {getattr(self, _f)!r}")
            setattr(self, _f, _v)
        if self.minimum_score > self.target_score:
            raise ValueError("minimum_score不得大于target_score")
        _w = _finite_number(self.weight)
        if _w is None or _w <= 0:
            raise ValueError(f"weight须有限非bool正数: {self.weight!r}")
        self.weight = _w
        for _f in ('name', 'description'):
            if not isinstance(getattr(self, _f), str) or not getattr(self, _f).strip():
                raise ValueError(f"{_f}须非空字符串")
        if self.industry_standard is not None and not isinstance(self.industry_standard, str):
            raise ValueError("industry_standard须字符串或None")
        if not isinstance(self.created_at, datetime):
            raise ValueError("created_at须datetime")

    def is_met(self, score: float) -> bool:
        """检查是否达到基准;域外分不达标"""
        _s = _valid_unit_score(score)
        return _s is not None and _s >= self.target_score

    def is_acceptable(self, score: float) -> bool:
        """检查是否可接受;域外分不可接受"""
        _s = _valid_unit_score(score)
        return _s is not None and _s >= self.minimum_score

@dataclass
class QualityProfile:
    """质量配置文件"""
    profile_name: str
    description: str
    data_type: str                  # 数据类型 (kline, fundamental, etc.)
    benchmarks: List[QualityBenchmark] = field(default_factory=list)
    dimension_weights: Dict[QualityDimension, float] = field(default_factory=dict)
    custom_rules: Dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)

    def __post_init__(self):
        for _f in ('profile_name', 'description', 'data_type'):
            if not isinstance(getattr(self, _f), str) or not getattr(self, _f).strip():
                raise ValueError(f"{_f}须非空字符串")
        if not isinstance(self.dimension_weights, dict):
            raise ValueError("dimension_weights须dict")
        _norm = {}
        for _k, _v in self.dimension_weights.items():
            _dim = QualityDimension(_k) if isinstance(_k, str) else _k
            if not isinstance(_dim, QualityDimension):
                raise ValueError(f"dimension_weights键非法: {_k!r}")
            if _dim in _norm:
                raise ValueError(f"dimension_weights重复维度: {_dim}")
            _w = _finite_number(_v)
            if _w is None or _w < 0:
                raise ValueError(f"维度权重须有限非bool非负: {_v!r}")
            _norm[_dim] = _w
        if _norm and sum(_norm.values()) <= 0:
            raise ValueError("维度权重和须为正")
        self.dimension_weights = _norm
        _benchmarks = self.benchmarks if self.benchmarks is not None else []
        if isinstance(_benchmarks, (str, bytes, dict)) \
                or not isinstance(_benchmarks, (list, tuple)):
            raise ValueError("benchmarks须list")
        if any(not isinstance(b, QualityBenchmark) for b in _benchmarks):
            raise ValueError("benchmarks须QualityBenchmark列表")
        _names = [b.name for b in _benchmarks]
        if len(set(_names)) != len(_names):
            raise ValueError("benchmarks重复name拒绝")
        _dim_names = [(b.dimension, b.name) for b in _benchmarks]
        if len(set(_dim_names)) != len(_dim_names):
            raise ValueError("benchmarks重复维度+name拒绝")
        self.benchmarks = _copy.deepcopy(list(_benchmarks))
        if self.custom_rules is not None and not isinstance(self.custom_rules, dict):
            raise ValueError("custom_rules须dict")
        self.custom_rules = _copy.deepcopy(self.custom_rules or {})
        for _f in ('created_at', 'updated_at'):
            if not isinstance(getattr(self, _f), datetime):
                raise ValueError(f"{_f}须datetime")

    def get_dimension_weight(self, dimension: QualityDimension) -> float:
        """获取维度权重"""
        if isinstance(dimension, str):
            dimension = QualityDimension(dimension)
        return self.dimension_weights.get(dimension, 1.0)

    def add_benchmark(self, benchmark: QualityBenchmark):
        """添加基准:校验+deepcopy+回执,重复name拒绝不静默追加。"""
        if not isinstance(benchmark, QualityBenchmark):
            return {'success': False, 'error': 'invalid_benchmark_type'}
        if any(b.name == benchmark.name for b in self.benchmarks):
            return {'success': False, 'error': 'duplicate_benchmark_name',
                    'name': benchmark.name}
        self.benchmarks.append(_copy.deepcopy(benchmark))
        self.updated_at = datetime.now()
        return {'success': True, 'name': benchmark.name,
                'dimension': benchmark.dimension.value}

    def get_benchmarks_by_dimension(self, dimension: QualityDimension) -> List[QualityBenchmark]:
        """根据维度获取基准(deepcopy)"""
        if isinstance(dimension, str):
            dimension = QualityDimension(dimension)
        return _copy.deepcopy(
            [b for b in self.benchmarks if b.dimension == dimension])

# 预定义质量配置文件
def get_default_quality_profiles() -> Dict[str, QualityProfile]:
    """获取默认质量配置文件"""
    profiles = {}

    # K线数据质量配置
    kline_profile = QualityProfile(
        profile_name="kline_data_quality",
        description="K线数据质量标准配置",
        data_type="kline",
        dimension_weights={
            QualityDimension.COMPLETENESS: 0.25,
            QualityDimension.ACCURACY: 0.25,
            QualityDimension.CONSISTENCY: 0.20,
            QualityDimension.TIMELINESS: 0.15,
            QualityDimension.VALIDITY: 0.10,
            QualityDimension.UNIQUENESS: 0.05
        }
    )

    # 添加K线数据基准
    kline_profile.add_benchmark(QualityBenchmark(
        name="completeness_benchmark",
        description="K线数据完整性基准",
        dimension=QualityDimension.COMPLETENESS,
        target_score=0.95,
        minimum_score=0.90,
        industry_standard="Bloomberg Terminal"
    ))

    kline_profile.add_benchmark(QualityBenchmark(
        name="accuracy_benchmark",
        description="K线数据准确性基准",
        dimension=QualityDimension.ACCURACY,
        target_score=0.98,
        minimum_score=0.95,
        industry_standard="Wind万得"
    ))

    profiles["kline"] = kline_profile

    # 基本面数据质量配置
    fundamental_profile = QualityProfile(
        profile_name="fundamental_data_quality",
        description="基本面数据质量标准配置",
        data_type="fundamental",
        dimension_weights={
            QualityDimension.COMPLETENESS: 0.20,
            QualityDimension.ACCURACY: 0.30,
            QualityDimension.CONSISTENCY: 0.25,
            QualityDimension.TIMELINESS: 0.15,
            QualityDimension.VALIDITY: 0.10
        }
    )

    profiles["fundamental"] = fundamental_profile

    # 实时行情数据质量配置
    realtime_profile = QualityProfile(
        profile_name="realtime_data_quality",
        description="实时行情数据质量标准配置",
        data_type="realtime",
        dimension_weights={
            QualityDimension.TIMELINESS: 0.35,
            QualityDimension.ACCURACY: 0.25,
            QualityDimension.COMPLETENESS: 0.20,
            QualityDimension.VALIDITY: 0.15,
            QualityDimension.CONSISTENCY: 0.05
        }
    )

    profiles["realtime"] = realtime_profile

    return profiles

# 兼容性别名（保持向后兼容）
DataQualityMetrics = UnifiedDataQualityMetrics
