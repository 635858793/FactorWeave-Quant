"""
合规性审计日志系统

实现专业级的合规性支持和审计日志记录，确保交易系统
符合金融监管要求，提供完整的操作追踪和合规报告。

作者: FactorWeave-Quant团队
版本: 1.0
日期: 2024-09-17
"""

import json
import sqlite3
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Any, Optional, Union, Callable
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
import threading
from contextlib import contextmanager

from loguru import logger

from core.database.unified_sqlite_access import UnifiedSQLiteAccess
from core.events.event_bus import get_event_bus

def _dt_to_utc(_dt):
    """归一UTC(iter190):aware按其时区换算,naive按本地时区解释
    (兼容存量naive本地时间),禁止lexical字符串比较假空。"""
    if not isinstance(_dt, datetime):
        raise ValueError(f'须datetime: {_dt!r}')
    # naive.astimezone() 按本地时区解释;aware 按自身偏移换算
    return _dt.astimezone(timezone.utc)


def _utc_iso(_dt) -> str:
    return _dt_to_utc(_dt).isoformat()


def _parse_ts_utc(_raw):
    """解析存量timestamp字符串->(utc_dt|None, was_naive)。
    naive=存量本地时间按本地解释;不可解析返回(None, False)。"""
    if isinstance(_raw, datetime):
        return _dt_to_utc(_raw), _raw.tzinfo is None
    try:
        _dt = datetime.fromisoformat(str(_raw).strip().replace('Z', '+00:00'))
    except Exception:
        return None, False
    return _dt_to_utc(_dt), _dt.tzinfo is None


class EventType(Enum):
    """事件类型"""
    DATA_ACCESS = "data_access"           # 数据访问
    PLUGIN_SWITCH = "plugin_switch"       # 插件切换
    SYSTEM_CONFIG = "system_config"       # 系统配置
    USER_LOGIN = "user_login"             # 用户登录
    DATA_EXPORT = "data_export"           # 数据导出
    ERROR_OCCURRED = "error_occurred"     # 错误发生
    PERFORMANCE_ALERT = "performance_alert" # 性能告警
    SECURITY_EVENT = "security_event"     # 安全事件
    RISK_MONITOR = "risk_monitor"         # 风险监控
    RISK_REDUCE_POSITION = "risk_reduce_position"  # 风险减仓
    RISK_STOP_TRADING = "risk_stop_trading"        # 风险停止交易
    RISK_EMERGENCY_LIQUIDATION = "risk_emergency_liquidation"  # 风险紧急平仓
    ORDER_EXECUTED = "order_executed"     # 订单执行
    ORDER_SUBMITTED = "order_submitted"   # 订单提交
    ORDER_FAILED = "order_failed"         # 订单失败
    ORDER_CANCELLED = "order_cancelled"   # 订单取消
    ORDER_FILLED = "order_filled"         # 订单成交
    TRADING_CIRCUIT_BREAKER = "trading_circuit_breaker"  # 交易熔断

class ComplianceLevel(Enum):
    """合规级别"""
    LOW = "low"           # 低
    MEDIUM = "medium"     # 中
    HIGH = "high"         # 高
    CRITICAL = "critical" # 关键

class AuditLevel(Enum):
    """审计级别"""
    BASIC = "basic"           # 基础审计
    DETAILED = "detailed"     # 详细审计
    COMPREHENSIVE = "comprehensive"  # 全面审计

@dataclass
class ComplianceFlag:
    """合规标志"""
    regulation: str        # 法规名称
    requirement: str       # 具体要求
    compliance_level: ComplianceLevel
    mandatory: bool = True
    description: str = ""

    def __post_init__(self):
        # iter214:level='critical' 字符串落盘 .value 崩溃毒缓存、
        # mandatory='false' 落库 text 恒真——构造期归一,非法拒绝。
        for _f in ('regulation', 'requirement'):
            _v = getattr(self, _f)
            if not isinstance(_v, str) or not _v.strip():
                raise ValueError(f"ComplianceFlag.{_f}须非空字符串: {_v!r}")
            setattr(self, _f, _v.strip())
        if self.description is None:
            self.description = ""
        if not isinstance(self.description, str):
            raise ValueError("ComplianceFlag.description须为字符串")
        if isinstance(self.compliance_level, str):
            _raw = self.compliance_level.strip().lower()
            try:
                self.compliance_level = ComplianceLevel(_raw)
            except ValueError:
                try:
                    self.compliance_level = ComplianceLevel[_raw.upper()]
                except KeyError:
                    raise ValueError(
                        f"ComplianceFlag.compliance_level未知: "
                        f"{self.compliance_level!r}") from None
        if not isinstance(self.compliance_level, ComplianceLevel):
            raise ValueError("ComplianceFlag.compliance_level须ComplianceLevel枚举")
        from core.bool_parsing import strict_bool as _sb_cf, \
            is_valid_bool_value as _ivb_cf
        if not _ivb_cf(self.mandatory):
            raise ValueError(
                f"ComplianceFlag.mandatory须合法bool: {self.mandatory!r}")
        self.mandatory = _sb_cf(self.mandatory)

    def to_dict(self) -> Dict[str, Any]:
        self.__post_init__()  # 构造后篡改复验归一,不输出毒标志
        return {
            'regulation': self.regulation,
            'requirement': self.requirement,
            'compliance_level': self.compliance_level.value,
            'mandatory': self.mandatory,
            'description': self.description,
        }


def _sanitize_compliance_flags(flags, source: str = 'unknown'):
    """标志清单复验(iter214):构造后篡改/绕构造的非法标志逐个隔离为
    CRITICAL invalid 标志,不入队毒化缓存、不崩落盘;合法标志归一后保留。"""
    _out = []
    for _f in flags or []:
        if not isinstance(_f, ComplianceFlag):
            _out.append(ComplianceFlag(
                regulation="INTERNAL",
                requirement=f"compliance_flag_invalid:{source}",
                compliance_level=ComplianceLevel.CRITICAL, mandatory=True,
                description=f"合规标志非ComplianceFlag,已隔离: {type(_f).__name__}"))
            continue
        try:
            _f.__post_init__()
        except Exception as _e:
            _out.append(ComplianceFlag(
                regulation="INTERNAL",
                requirement=f"compliance_flag_invalid:{source}",
                compliance_level=ComplianceLevel.CRITICAL, mandatory=True,
                description=f"合规标志非法已隔离,本记录未完整评估: {_e}"))
            continue
        _out.append(_f)
    return _out

@dataclass
class AuditRecord:
    """审计记录"""
    # 基础信息
    event_id: str
    timestamp: datetime
    event_type: EventType
    
    # 用户和会话信息
    user_id: Optional[str] = None
    session_id: Optional[str] = None
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None
    
    # 数据和操作信息
    resource_type: Optional[str] = None
    resource_id: Optional[str] = None
    operation: Optional[str] = None
    
    # 插件相关
    plugin_id: Optional[str] = None
    from_plugin: Optional[str] = None
    to_plugin: Optional[str] = None
    switch_reason: Optional[str] = None
    
    # 数据访问信息
    data_type: Optional[str] = None
    symbols: Optional[List[str]] = None
    market: Optional[str] = None
    data_size: Optional[int] = None
    
    # 结果和性能
    success: bool = False
    error_message: Optional[str] = None
    response_time_ms: Optional[float] = None
    
    # 合规信息
    compliance_flags: List[ComplianceFlag] = field(default_factory=list)
    sensitive_data_accessed: bool = False
    requires_approval: bool = False
    approved_by: Optional[str] = None
    approval_timestamp: Optional[datetime] = None
    
    # 上下文信息
    context: Dict[str, Any] = field(default_factory=dict)
    request_details: Dict[str, Any] = field(default_factory=dict)


    # 数据完整性
    checksum: Optional[str] = None
    
    def __post_init__(self):
        """后初始化处理"""
        import math as _m
        if not isinstance(self.context, dict) or not isinstance(self.request_details, dict):
            raise ValueError('AuditRecord context/request_details须dict')
        self.context = __import__('copy').deepcopy(self.context)
        self.request_details = __import__('copy').deepcopy(self.request_details)
        if self.compliance_flags is None:
            self.compliance_flags = []
        if isinstance(self.compliance_flags, (str, bytes)) or not isinstance(
                self.compliance_flags, (list, tuple)):
            raise ValueError('AuditRecord compliance_flags须列表')
        # iter214:非法标志隔离为CRITICAL invalid,不毒化记录/缓存
        self.compliance_flags = _sanitize_compliance_flags(
            list(self.compliance_flags), source='audit_record')
        if self.event_id is not None and not isinstance(self.event_id, str):
            raise ValueError('event_id须字符串')
        # iter216:user_id/plugin_id 写入 strip 同口径(查询亦 strip),
        # 带空白写入不再查不到假空;空串归一 None,非字符串拒绝
        for _idf in ('user_id', 'plugin_id'):
            _idv = getattr(self, _idf)
            if _idv is not None:
                if not isinstance(_idv, str):
                    raise ValueError(f'{_idf}须字符串或None')
                setattr(self, _idf, _idv.strip() or None)
        self.checksum = None  # 外部自带校验和不接受,入账重算
        from core.bool_parsing import strict_bool as _sb
        if not isinstance(self.success, bool):
            # 字符串banana等不得静默False;合法集与 strict_bool 一致
            # (yes/no 不在内:'yes' 曾合法却被归一 False),其余拒绝
            if isinstance(self.success,str) and self.success.strip().lower() in ('true','false','1','0'):
                self.success=_sb(self.success)
            else:
                raise ValueError('AuditRecord success须bool')
        if isinstance(self.event_id,str) and not self.event_id.strip():
            self.event_id = ''
        if not self.event_id:
            self.event_id = self._generate_event_id()
        if not isinstance(self.timestamp, datetime):
            raise ValueError('审计timestamp须为datetime')
        if isinstance(self.event_type,str):
            try: self.event_type=EventType(self.event_type)
            except Exception: raise ValueError(f'未知审计event_type: {self.event_type}')
        if not isinstance(self.event_type, EventType):
            raise ValueError('审计event_type须为枚举')
        if self.approval_timestamp is not None:
            if not isinstance(self.approval_timestamp, datetime):
                raise ValueError('approval_timestamp须为datetime')
            _an=datetime.now(self.approval_timestamp.tzinfo) if getattr(self.approval_timestamp,'tzinfo',None) else datetime.now()
            if (self.approval_timestamp-_an).total_seconds()>60:
                raise ValueError('approval_timestamp在未来')
        if True:
            _now = datetime.now(self.timestamp.tzinfo) if getattr(self.timestamp,'tzinfo',None) else datetime.now()
            if (self.timestamp - _now).total_seconds() > 60:
                raise ValueError('审计时间戳在未来,拒绝落盘')
        if self.response_time_ms is not None and (isinstance(self.response_time_ms,bool) or not isinstance(self.response_time_ms,(int,float)) or not _m.isfinite(self.response_time_ms) or self.response_time_ms < 0):
            raise ValueError('response_time_ms须有限非负')
        if self.data_size is not None and (isinstance(self.data_size,bool) or not isinstance(self.data_size,int) or self.data_size < 0):
            raise ValueError('data_size须非负整数')
        if self.symbols is not None:
            if isinstance(self.symbols,(str,bytes)) or not isinstance(self.symbols,(list,tuple)) or any(not isinstance(x,str) or not x.strip() for x in self.symbols):
                raise ValueError('symbols须为非空字符串列表')
            self.symbols = list(self.symbols)
        for _ctx in (self.context, self.request_details):
            if _ctx:
                json.dumps(_ctx, allow_nan=False)  # 非严格JSON拒绝
        
        from core.bool_parsing import strict_bool as _sb
        try: self.success = _sb(self.success)
        except Exception: self.success = False
        from core.bool_parsing import is_valid_bool_value as _ivb
        for _f in ('sensitive_data_accessed','requires_approval'):
            _v = getattr(self, _f)
            # 非法值('banana'/2/None)不得被 strict_bool 静默归一 False:
            # 按需审批/敏感 fail-closed 设 True,合法值才 strict 归一
            setattr(self, _f, _sb(_v) if _ivb(_v) else True)
        if not self.checksum:
            self.checksum = self._calculate_checksum()
    
    def _generate_event_id(self) -> str:
        """生成事件ID"""
        import uuid as _uuid
        return _uuid.uuid4().hex[:32]  # 确定性ID同微秒碰撞丢审计,改唯一ID
    
    def _calculate_checksum(self) -> str:
        """计算记录校验和"""
        # 排除checksum字段本身
        data_dict = asdict(self)
        data_dict.pop('checksum', None)
        
        # 序列化并计算哈希
        data_string = json.dumps(data_dict, sort_keys=True, default=str)
        return hashlib.sha256(data_string.encode()).hexdigest()[:32]
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        result = asdict(self)
        
        # 处理特殊字段
        result['timestamp'] = _utc_iso(self.timestamp)
        result['event_type'] = self.event_type.value
        
        if self.approval_timestamp:
            result['approval_timestamp'] = _utc_iso(self.approval_timestamp)
        
        # 处理合规标志
        result['compliance_flags'] = [flag.to_dict() for flag in self.compliance_flags]
        
        return result

class ComplianceRuleEngine:
    """合规规则引擎"""
    
    def __init__(self):
        """初始化合规规则引擎"""
        self.rules: Dict[str, Callable] = {}
        self.regulations: Dict[str, Dict[str, Any]] = {}
        
        # 初始化默认规则
        self._init_default_rules()
        self._init_regulations()
    
    def _init_default_rules(self) -> None:
        """初始化默认合规规则"""
        self.rules.update({
            "data_access_logging": self._check_data_access_logging,
            "sensitive_data_protection": self._check_sensitive_data_protection,
            "user_authentication": self._check_user_authentication,
            "data_retention": self._check_data_retention,
            "access_control": self._check_access_control
        })
    
    def _init_regulations(self) -> None:
        """初始化法规信息"""
        self.regulations.update({
            "GDPR": {
                "name": "General Data Protection Regulation",
                "jurisdiction": "EU",
                "requirements": [
                    "数据访问记录",
                    "用户同意管理",
                    "数据删除权利",
                    "数据可携权"
                ]
            },
            "SOX": {
                "name": "Sarbanes-Oxley Act",
                "jurisdiction": "US",
                "requirements": [
                    "财务数据完整性",
                    "访问控制",
                    "变更管理",
                    "审计追踪"
                ]
            },
            "CISA": {
                "name": "China Internet Security Administration",
                "jurisdiction": "CN",
                "requirements": [
                    "数据本地化",
                    "敏感信息保护",
                    "安全评估",
                    "数据出境管理"
                ]
            }
        })
    
    def check_compliance(self, record: AuditRecord) -> List[ComplianceFlag]:
        """检查合规性"""
        flags = []
        
        for rule_name, rule_func in list(self.rules.items()):
            try:
                rule_result = rule_func(record)
                # 只认 list[ComplianceFlag]:False/None/生成器/协程
                # (未 await)零 flag 冒充合规一律记 invalid CRITICAL
                import inspect as _ins_cr
                if _ins_cr.isawaitable(rule_result) \
                        or hasattr(rule_result, '__next__') \
                        or hasattr(rule_result, '__anext__'):
                    _close = getattr(rule_result, 'close', None)
                    if callable(_close):
                        try:
                            _close()
                        except Exception:
                            pass
                    rule_result = None
                if not isinstance(rule_result, list) or not all(
                        isinstance(f, ComplianceFlag) for f in rule_result):
                    flags.append(ComplianceFlag(
                        regulation="INTERNAL",
                        requirement=f"rule_result_invalid:{rule_name}",
                        compliance_level=ComplianceLevel.CRITICAL, mandatory=True,
                        description=f"合规规则返回非list[ComplianceFlag],本记录未完整评估: {type(rule_result).__name__}"))
                else:
                    # iter214:构造后篡改的非法标志隔离为CRITICAL
                    # invalid,合法标志归一保留,不入队毒化
                    flags.extend(_sanitize_compliance_flags(
                        rule_result, source=rule_name))
            except Exception as e:
                # 规则崩溃不得等于无标志=账面合规, 记CRITICAL未评估标志
                logger.warning(f"合规规则检查失败 {rule_name}: {e}")
                flags.append(ComplianceFlag(
                    regulation="INTERNAL",
                    requirement=f"rule_check_failed:{rule_name}",
                    compliance_level=ComplianceLevel.CRITICAL,
                    mandatory=True,
                    description=f"合规规则执行失败, 本记录未完整评估: {e}"))
        
        return flags
    
    def _check_data_access_logging(self, record: AuditRecord) -> List[ComplianceFlag]:
        """检查数据访问日志记录"""
        flags = []
        
        if record.event_type == EventType.DATA_ACCESS:
            # 检查是否记录了必要信息
            if not record.user_id:
                flags.append(ComplianceFlag(
                    regulation="SOX",
                    requirement="用户身份识别",
                    compliance_level=ComplianceLevel.HIGH,
                    description="数据访问必须记录用户身份"
                ))
            
            if not record.data_type:
                flags.append(ComplianceFlag(
                    regulation="GDPR",
                    requirement="数据类型记录",
                    compliance_level=ComplianceLevel.MEDIUM,
                    description="必须记录访问的数据类型"
                ))
        
        return flags
    
    def _check_sensitive_data_protection(self, record: AuditRecord) -> List[ComplianceFlag]:
        """检查敏感数据保护"""
        flags = []
        
        if record.sensitive_data_accessed:
            # 检查是否有适当的保护措施
            if not record.requires_approval:
                flags.append(ComplianceFlag(
                    regulation="CISA",
                    requirement="敏感数据访问控制",
                    compliance_level=ComplianceLevel.CRITICAL,
                    description="敏感数据访问需要审批"
                ))
            
            if record.requires_approval and not record.approved_by:
                flags.append(ComplianceFlag(
                    regulation="SOX",
                    requirement="审批记录",
                    compliance_level=ComplianceLevel.HIGH,
                    description="必须记录审批信息"
                ))
        
        return flags
    
    def _check_user_authentication(self, record: AuditRecord) -> List[ComplianceFlag]:
        """检查用户认证"""
        flags = []
        
        if record.event_type == EventType.USER_LOGIN:
            if not record.ip_address:
                flags.append(ComplianceFlag(
                    regulation="SOX",
                    requirement="登录IP记录",
                    compliance_level=ComplianceLevel.MEDIUM,
                    description="必须记录登录IP地址"
                ))
        
        return flags
    
    def _check_data_retention(self, record: AuditRecord) -> List[ComplianceFlag]:
        """检查数据保留"""
        flags = []
        
        # 检查数据保留时间要求
        if record.event_type == EventType.DATA_EXPORT:
            flags.append(ComplianceFlag(
                regulation="GDPR",
                requirement="数据导出记录",
                compliance_level=ComplianceLevel.HIGH,
                mandatory=True,
                description="数据导出必须保留审计记录"
            ))
        
        return flags
    
    def _check_access_control(self, record: AuditRecord) -> List[ComplianceFlag]:
        """检查访问控制"""
        flags = []
        
        if record.event_type == EventType.SYSTEM_CONFIG:
            if not record.user_id:
                flags.append(ComplianceFlag(
                    regulation="SOX",
                    requirement="配置变更授权",
                    compliance_level=ComplianceLevel.CRITICAL,
                    description="系统配置变更必须有授权用户"
                ))
        
        return flags
    
    _BUILTIN_RULES = frozenset({"data_access_logging", "sensitive_data_protection",
                                "user_authentication", "data_retention", "access_control"})

    def add_custom_rule(self, name: str, rule_func: Callable,
                        replace: bool = False) -> None:
        """添加自定义合规规则;内置规则名禁覆盖防账面合规。
        async/生成器规则注册期拒绝(同步引擎不 await,零 flag 假合规);
        同名重注册默认拒绝,显式 replace=True 才覆盖。"""
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"规则名无效: {name!r}")
        _name = name.strip()
        if _name in self._BUILTIN_RULES:
            raise ValueError(f"内置合规规则禁覆盖: {name!r}")
        if not callable(rule_func):
            raise ValueError(f"规则须可调用: {rule_func!r}")
        import inspect as _ins_cr
        _fn = rule_func
        while hasattr(_fn, 'func'):  # functools.partial 解包
            _fn = _fn.func
        if _ins_cr.iscoroutinefunction(_fn) \
                or _ins_cr.isasyncgenfunction(_fn) \
                or _ins_cr.isgeneratorfunction(_fn):
            raise ValueError(f"合规规则须同步函数,async/生成器拒绝: {name!r}")
        from core.bool_parsing import strict_bool as _sb_cr
        if _name in self.rules and not _sb_cr(replace):
            raise ValueError(f"合规规则同名已存在拒绝静默覆盖: {_name!r}(显式replace=True)")
        if _name not in self.rules and len(self.rules) >= 256:
            raise ValueError("合规规则数超上限256")
        self.rules[_name] = rule_func
        logger.info(f"添加自定义合规规则: {name}")

class ComplianceAuditLogger:
    """
    合规性审计日志记录器
    
    提供专业级的审计日志记录和合规性检查功能
    """
    
    def __init__(self, db_path: str = "audit_logs.db", 
                 audit_level: AuditLevel = AuditLevel.DETAILED):
        """
        初始化合规性审计日志记录器
        
        Args:
            db_path: 数据库文件路径
            audit_level: 审计级别
        """
        self.db_path = db_path
        self.db = UnifiedSQLiteAccess.get_instance(db_path)
        if isinstance(audit_level,str):
            try: audit_level=AuditLevel(audit_level)
            except Exception: raise ValueError(f'未知audit_level: {audit_level}')
        if not isinstance(audit_level, AuditLevel):
            raise ValueError('audit_level须为枚举')
        self.audit_level = audit_level
        self.compliance_engine = ComplianceRuleEngine()

        # 线程安全
        self._lock = threading.RLock()

        # 缓存配置
        self.enable_cache = True
        self.cache_size = 1000
        self._record_cache: List[AuditRecord] = []

        # 数据保留配置
        self.retention_days = 2555  # 7年（法规要求）
        self.archive_threshold_days = 365  # 1年后归档

        # EventBus订阅管理
        self._event_bus = get_event_bus()
        self._event_subscriptions = []

        # 初始化数据库
        self._init_database()

        self.logger = logger.bind(module="ComplianceAuditLogger")
        # 真订阅风险/订单事件:此前从未调用,事件永远不进审计(假覆盖)
        self.event_subscription_active = False
        self.event_subscription_error = None
        try:
            if self._event_bus is None:
                raise RuntimeError('event_bus_unavailable')
            self._subscribe_risk_events()
            self._subscribe_order_events()
            self.event_subscription_active = len(self._event_subscriptions) > 0
        except Exception as _se:
            # 部分订阅失败事务回滚:已订阅 handler 不残留冒充覆盖
            try:
                self._unsubscribe_all()
            except Exception:
                pass
            self.event_subscription_active = False
            self.event_subscription_error = str(_se)
            self.logger.error(f"审计事件订阅失败(仅手动记录,不得冒充全覆盖): {_se}")
        self.logger.info("合规性审计日志系统初始化完成")
    
    def _init_database(self) -> None:
        """初始化数据库"""
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS audit_records (
                    event_id TEXT PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    user_id TEXT,
                    session_id TEXT,
                    ip_address TEXT,
                    user_agent TEXT,
                    resource_type TEXT,
                    resource_id TEXT,
                    operation TEXT,
                    plugin_id TEXT,
                    from_plugin TEXT,
                    to_plugin TEXT,
                    switch_reason TEXT,
                    data_type TEXT,
                    symbols TEXT,
                    market TEXT,
                    data_size INTEGER,
                    success BOOLEAN,
                    error_message TEXT,
                    response_time_ms REAL,
                    sensitive_data_accessed BOOLEAN,
                    requires_approval BOOLEAN,
                    approved_by TEXT,
                    approval_timestamp TEXT,
                    context TEXT,
                    request_details TEXT,
                    checksum TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)
            
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS compliance_flags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT,
                    regulation TEXT,
                    requirement TEXT,
                    compliance_level TEXT,
                    mandatory BOOLEAN,
                    description TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (event_id) REFERENCES audit_records (event_id)
                )
            """)
            
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_timestamp ON audit_records (timestamp)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_id ON audit_records (user_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_event_type ON audit_records (event_type)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_plugin_id ON audit_records (plugin_id)")

    def _subscribe_each(self, pairs):
        """逐个订阅逐个登记;任一失败回滚退订本批已订阅,不留未登记handler。
        subscribe回执strict(None=void合法,"false"/False失败)。"""
        _done = []
        try:
            for _evt, _handler in pairs:
                _receipt = self._event_bus.subscribe(_evt, _handler)
                if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                        _receipt, none_ok=True):
                    raise RuntimeError(f'订阅回执失败: {_evt}={_receipt!r}')
                self._event_subscriptions.append((_evt, _handler))
                _done.append((_evt, _handler))
        except Exception:
            for _evt, _handler in reversed(_done):
                try:
                    _ur = self._event_bus.unsubscribe(_evt, _handler)
                    if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                            _ur, none_ok=True):
                        raise RuntimeError(f'回滚退订回执失败: {_evt}={_ur!r}')
                except Exception as _ue:
                    self.last_unsubscribe_error = str(_ue)
                    continue  # 退订未确认保留登记,不假装已回滚
                if (_evt, _handler) in self._event_subscriptions:
                    self._event_subscriptions.remove((_evt, _handler))
            raise

    def _subscribe_risk_events(self):
        self._subscribe_each([
            ('risk.monitor', self._on_risk_monitor),
            ('risk.reduce_position', self._on_risk_reduce_position),
            ('risk.stop_trading', self._on_risk_stop_trading),
            ('risk.emergency_liquidation', self._on_risk_emergency_liquidation),
        ])

    def _subscribe_order_events(self):
        self._subscribe_each([
            ('order.executed', self._on_order_executed),
            ('order_submitted_success', self._on_order_submitted_success),
            ('order_submitted_failed', self._on_order_submitted_failed),
            ('order_filled', self._on_order_filled),
            ('order_partially_filled', self._on_order_partially_filled),
            ('order_cancelled', self._on_order_cancelled),
            ('order_cancel_failed', self._on_order_cancel_failed),
            ('order_terminal_state', self._on_order_terminal_state),
            ('trading_interface_circuit_breaker', self._on_trading_circuit_breaker),
            ('batch_orders_submitted_success', self._on_batch_orders_success),
            ('batch_orders_submitted_failed', self._on_batch_orders_failed),
        ])

    def _on_risk_monitor(self, event):
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.RISK_MONITOR,
            resource_type="risk_alert",
            operation="monitor",
            success=True,
            context={'alert': getattr(event, 'alert', {}), 'timestamp': str(getattr(event, 'timestamp', ''))}
        )
        self._log_record(record)

    def _on_risk_reduce_position(self, event, success=False, detail=None):
        # success 必须由动作回执派生,无回执默认未执行/失败,不得账面恒成功
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.RISK_REDUCE_POSITION,
            resource_type="risk_alert",
            operation="reduce_position",
            success=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(success),
            context={
                'alert': getattr(event, 'alert', {}),
                'reduce_ratio': getattr(event, 'reduce_ratio', 0.5),
                'detail': detail,
                'timestamp': str(getattr(event, 'timestamp', ''))
            }
        )
        self._log_record(record)

    def _on_risk_stop_trading(self, event, success=False, detail=None):
        # success 必须由动作回执派生,无回执默认未执行/失败,不得账面恒成功
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.RISK_STOP_TRADING,
            resource_type="risk_alert",
            operation="stop_trading",
            success=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(success),
            context={
                'alert': getattr(event, 'alert', {}),
                'duration_minutes': getattr(event, 'duration_minutes', 30),
                'detail': detail,
                'timestamp': str(getattr(event, 'timestamp', ''))
            }
        )
        self._log_record(record)

    def _on_risk_emergency_liquidation(self, event, success=False, detail=None):
        # success 必须由动作回执派生,无回执默认未执行/失败,不得账面恒成功
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.RISK_EMERGENCY_LIQUIDATION,
            resource_type="risk_alert",
            operation="emergency_liquidation",
            success=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(success),
            context={
                'alert': getattr(event, 'alert', {}),
                'detail': detail,
                'timestamp': str(getattr(event, 'timestamp', ''))
            }
        )
        self._log_record(record)

    @staticmethod
    def _order_event_outcome(event, allowed_statuses=(), require_fill=False,
                             partial=False, batch=False):
        """订单事件 success 由事件字段派生,不按事件名恒成功(与风险事件同口径)。

        返回 (success, context_extra):status 冲突/error 非空/显式 success=False/
        degraded/fill_quantity<=0或缺失/count 与 order_ids 不符/partial_count>0
        均记 False(或 outcome=partial)并把冲突写进 context。
        """
        import math as _m
        from core.bool_parsing import strict_bool as _sb
        conflicts = []
        def _get(name, default=None):
            if isinstance(event, dict):
                return event.get(name, default)
            return getattr(event, name, default)
        def _has(name):
            return (name in event) if isinstance(event, dict) else hasattr(event, name)
        # status 冲突
        _status = None
        for _n in ('status', 'order_status', 'state', 'execution_status'):
            if _has(_n) and _get(_n) is not None:
                _status = str(getattr(_get(_n), 'value', _get(_n))).strip().lower()
                break
        if _status:
            _fail = {'failed', 'failure', 'error', 'rejected', 'cancelled',
                     'canceled', 'expired', 'unknown', 'timeout'}
            if allowed_statuses and _status not in allowed_statuses:
                conflicts.append(f'status_conflict:{_status}')
            elif not allowed_statuses and _status in _fail:
                conflicts.append(f'status_conflict:{_status}')
        # error 非空
        _err = None
        for _n in ('error', 'error_message', 'failure_reason', 'error_code'):
            _v = _get(_n)
            if _v is not None and str(_v).strip() not in ('', '0', 'None', 'False'):
                _err = str(_v)
                conflicts.append(f'error_present:{_n}')
                break
        # 显式 success=False / degraded / 结算待对账
        if _has('success') and _get('success') is not None and not _sb(_get('success'), default=False):
            conflicts.append('explicit_success_false')
        for _n in ('degraded', 'funds_settlement_pending', 'reconciliation_required'):
            if _has(_n) and _sb(_get(_n), default=False):
                conflicts.append(f'{_n}_true')
        # fill_quantity
        _fill = None
        for _n in ('fill_quantity', 'filled_quantity', 'trade_volume'):
            if _has(_n) and _get(_n) is not None:
                _fill = _get(_n)
                break
        if require_fill:
            if isinstance(_fill, bool) or not isinstance(_fill, (int, float)) \
                    or not _m.isfinite(_fill) or _fill <= 0:
                conflicts.append(f'fill_quantity_invalid:{_fill!r}')
        elif _fill is not None and (isinstance(_fill, bool)
                or not isinstance(_fill, (int, float)) or not _m.isfinite(_fill) or _fill < 0):
            conflicts.append(f'fill_quantity_invalid:{_fill!r}')
        # batch count/order_ids/partial_count
        _partial_count = _get('partial_count')
        if batch:
            _count = _get('count')
            _ids = _get('order_ids')
            if isinstance(_count, bool) or not isinstance(_count, int) or _count <= 0:
                conflicts.append(f'count_invalid:{_count!r}')
            if not isinstance(_ids, (list, tuple)):
                conflicts.append('order_ids_missing_or_not_list')
            else:
                if isinstance(_count, int) and not isinstance(_count, bool) and len(_ids) != _count:
                    conflicts.append(f'count_order_ids_mismatch:{_count}!={len(_ids)}')
                if len(set(map(str, _ids))) != len(_ids):
                    conflicts.append('order_ids_duplicate')
                if any(not str(_i).strip() for _i in _ids):
                    conflicts.append('order_ids_empty_entry')
            if _partial_count is not None:
                if isinstance(_partial_count, bool) or not isinstance(_partial_count, int) or _partial_count < 0:
                    conflicts.append(f'partial_count_invalid:{_partial_count!r}')
                elif _partial_count > 0:
                    conflicts.append(f'partial_count_positive:{_partial_count}')
        elif _partial_count is not None and isinstance(_partial_count, int) \
                and not isinstance(_partial_count, bool) and _partial_count > 0:
            conflicts.append(f'partial_count_positive:{_partial_count}')
        extra = {}
        if _status:
            extra['event_status'] = _status
        if conflicts:
            extra['conflicts'] = conflicts
            extra['outcome'] = 'partial' if (
                partial or any(_c.startswith('partial_count_positive') for _c in conflicts)
                or _status in ('partially_filled', 'partial')) else 'failed'
            if _err:
                extra['event_error'] = _err
            return False, extra
        if partial or _status in ('partially_filled', 'partial'):
            extra['outcome'] = 'partial'
            extra['partial'] = True
        else:
            extra['outcome'] = 'success'
        return True, extra

    def _on_order_executed(self, event):
        _ok, _extra = self._order_event_outcome(
            event, allowed_statuses=('filled', 'partially_filled', 'success',
            'simulated', 'executed', 'submitted', 'accepted'), require_fill=True)
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ORDER_EXECUTED,
            resource_type="order",
            operation="execute",
            success=_ok,
            error_message=_extra.get('event_error'),
            context={**_extra,
                'order_id': getattr(event, 'order_id', ''),
                'stock_code': getattr(event, 'stock_code', ''),
                'order_price': getattr(event, 'order_price', None),
                'order_quantity': getattr(event, 'order_quantity', None),
                'filled_price': getattr(event, 'filled_price', None),
                'asset_type': getattr(event, 'asset_type', ''),
                'account_id': getattr(event, 'account_id', ''),
                'exchange_order_id': getattr(event, 'exchange_order_id', None),
                'simulated': getattr(event, 'simulated', None) is True,
                'timestamp': str(getattr(event, 'timestamp', ''))
            }
        )
        self._log_record(record)

    def _on_order_submitted_success(self, event):
        _ok, _extra = self._order_event_outcome(
            event, allowed_statuses=('submitted', 'success', 'simulated',
            'accepted', 'pending', 'filled', 'partially_filled'))
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ORDER_SUBMITTED,
            resource_type="order",
            operation="submit",
            success=_ok,
            error_message=_extra.get('event_error'),
            context={**_extra,
                'order_id': getattr(event, 'order_id', ''),
                'exchange_order_id': getattr(event, 'exchange_order_id', None),
                'asset_type': getattr(event, 'asset_type', ''),
                'account_id': getattr(event, 'account_id', ''),
                'simulated': getattr(event, 'simulated', None) is True
            }
        )
        self._log_record(record)

    def _on_order_submitted_failed(self, event):
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ORDER_FAILED,
            resource_type="order",
            operation="submit",
            success=False,
            error_message=getattr(event, 'error', ''),
            context={
                'order_id': getattr(event, 'order_id', ''),
                'asset_type': getattr(event, 'asset_type', ''),
                'account_id': getattr(event, 'account_id', '')
            }
        )
        self._log_record(record)

    def _on_order_filled(self, event):
        _ok, _extra = self._order_event_outcome(
            event, allowed_statuses=('filled', 'success', 'simulated'),
            require_fill=True)
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ORDER_FILLED,
            resource_type="order",
            operation="fill",
            success=_ok,
            error_message=_extra.get('event_error'),
            context={**_extra,
                'order_id': getattr(event, 'order_id', ''),
                'fill_price': getattr(event, 'fill_price', 0),
                'fill_quantity': getattr(event, 'fill_quantity', 0),
                'asset_type': getattr(event, 'asset_type', '')
            }
        )
        self._log_record(record)

    def _on_order_partially_filled(self, event):
        _ok, _extra = self._order_event_outcome(
            event, allowed_statuses=('partially_filled', 'partial', 'filled',
            'success', 'simulated'), require_fill=True, partial=True)
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ORDER_FILLED,
            resource_type="order",
            operation="partial_fill",
            success=_ok,
            error_message=_extra.get('event_error'),
            context={**_extra,
                'order_id': getattr(event, 'order_id', ''),
                'fill_price': getattr(event, 'fill_price', 0),
                'fill_quantity': getattr(event, 'fill_quantity', 0),
                'asset_type': getattr(event, 'asset_type', '')
            }
        )
        self._log_record(record)

    def _on_order_cancelled(self, event):
        _ok, _extra = self._order_event_outcome(
            event, allowed_statuses=('cancelled', 'canceled', 'success',
            'simulated', 'partially_cancelled'))
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ORDER_CANCELLED,
            resource_type="order",
            operation="cancel",
            success=_ok,
            error_message=_extra.get('event_error'),
            context={**_extra,
                'order_id': getattr(event, 'order_id', ''),
                'asset_type': getattr(event, 'asset_type', '')
            }
        )
        self._log_record(record)

    def _on_order_cancel_failed(self, event):
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ORDER_FAILED,
            resource_type="order",
            operation="cancel",
            success=False,
            error_message=getattr(event, 'error', ''),
            context={
                'order_id': getattr(event, 'order_id', ''),
                'asset_type': getattr(event, 'asset_type', '')
            }
        )
        self._log_record(record)

    def _on_order_terminal_state(self, event):
        self.logger.info(f"订单终态: order_id={getattr(event, 'order_id', '')}, status={getattr(event, 'status', '')}")

    def _on_trading_circuit_breaker(self, event):
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.TRADING_CIRCUIT_BREAKER,
            resource_type="trading_interface",
            operation="circuit_breaker",
            success=False,
            context={
                'asset_type': getattr(event, 'asset_type', ''),
                'consecutive_failures': getattr(event, 'consecutive_failures', 0)
            }
        )
        self._log_record(record)

    def _on_batch_orders_success(self, event):
        _ok, _extra = self._order_event_outcome(
            event, allowed_statuses=('submitted', 'success', 'simulated',
            'accepted', 'partial'), batch=True)
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ORDER_SUBMITTED,
            resource_type="order",
            operation="batch_submit",
            success=_ok,
            error_message=_extra.get('event_error'),
            context={**_extra,
                'count': getattr(event, 'count', 0),
                'order_ids': getattr(event, 'order_ids', []),
                'simulated': getattr(event, 'simulated', None) is True,
                'simulated_count': getattr(event, 'simulated_count', None),
                'partial_count': getattr(event, 'partial_count', None)
            }
        )
        self._log_record(record)

    def _on_batch_orders_failed(self, event):
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ORDER_FAILED,
            resource_type="order",
            operation="batch_submit",
            success=False,
            context={
                'count': getattr(event, 'count', 0),
                'order_ids': getattr(event, 'order_ids', [])
            }
        )
        self._log_record(record)
    
    @contextmanager
    def _get_connection(self):
        """获取数据库连接"""
        with self.db.get_connection() as conn:
            yield conn
    
    def log_data_access(self, plugin_id: str, data_type: str, user_id: str = None,
                       symbols: List[str] = None, market: str = None,
                       data_size: int = None, response_time_ms: float = None,
                       success: bool = False, error_message: str = None,
                       **context) -> str:
        """
        记录数据访问日志
        
        Args:
            plugin_id: 插件ID
            data_type: 数据类型
            user_id: 用户ID
            symbols: 股票代码列表
            market: 市场
            data_size: 数据大小
            response_time_ms: 响应时间
            success: 是否成功
            error_message: 错误信息
            **context: 其他上下文信息
            
        Returns:
            str: 事件ID
        """
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.DATA_ACCESS,
            user_id=user_id,
            plugin_id=plugin_id,
            data_type=data_type,
            symbols=symbols,
            market=market,
            data_size=data_size,
            response_time_ms=response_time_ms,
            success=success,
            error_message=error_message,
            context=context,
            sensitive_data_accessed=self._is_sensitive_data(data_type, symbols)
        )
        
        return self._log_record(record)
    
    def log_plugin_switch(self, from_plugin: str, to_plugin: str, reason: str,
                          user_id: str = None, success: bool = False, 
                          **context) -> str:
        """
        记录插件切换日志
        
        Args:
            from_plugin: 源插件
            to_plugin: 目标插件
            reason: 切换原因
            user_id: 用户ID
            success: 是否成功
            **context: 其他上下文信息
            
        Returns:
            str: 事件ID
        """
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.PLUGIN_SWITCH,
            user_id=user_id,
            from_plugin=from_plugin,
            to_plugin=to_plugin,
            switch_reason=reason,
            success=success,
            context=context
        )
        
        return self._log_record(record)
    
    def log_system_config(self, operation: str, resource_type: str = None,
                         resource_id: str = None, user_id: str = None,
                         success: bool = False, **context) -> str:
        """
        记录系统配置变更日志
        
        Args:
            operation: 操作类型
            resource_type: 资源类型
            resource_id: 资源ID
            user_id: 用户ID
            success: 是否成功
            **context: 其他上下文信息
            
        Returns:
            str: 事件ID
        """
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.SYSTEM_CONFIG,
            user_id=user_id,
            operation=operation,
            resource_type=resource_type,
            resource_id=resource_id,
            success=success,
            context=context,
            requires_approval=True  # 系统配置变更通常需要审批
        )
        
        return self._log_record(record)
    
    def log_user_login(self, user_id: str, ip_address: str = None,
                      user_agent: str = None, success: bool = False,
                      session_id: str = None, **context) -> str:
        """
        记录用户登录日志
        
        Args:
            user_id: 用户ID
            ip_address: IP地址
            user_agent: 用户代理
            success: 是否成功
            session_id: 会话ID
            **context: 其他上下文信息
            
        Returns:
            str: 事件ID
        """
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.USER_LOGIN,
            user_id=user_id,
            session_id=session_id,
            ip_address=ip_address,
            user_agent=user_agent,
            success=success,
            context=context
        )
        
        return self._log_record(record)
    
    def log_error(self, error_message: str, plugin_id: str = None,
                 user_id: str = None, error_type: str = None,
                 **context) -> str:
        """
        记录错误日志
        
        Args:
            error_message: 错误信息
            plugin_id: 插件ID
            user_id: 用户ID
            error_type: 错误类型
            **context: 其他上下文信息
            
        Returns:
            str: 事件ID
        """
        record = AuditRecord(
            event_id="",
            timestamp=datetime.now(),
            event_type=EventType.ERROR_OCCURRED,
            user_id=user_id,
            plugin_id=plugin_id,
            error_message=error_message,
            success=False,
            context={**context, "error_type": error_type}
        )
        
        return self._log_record(record)
    
    def _log_record(self, record: AuditRecord) -> str:
        """记录审计日志;close后终态拒绝复活,缓存硬上限防DB故障无界"""
        if getattr(self, '_closed', False):
            raise RuntimeError("审计日志已关闭,拒绝写入(须重建实例)")
        try:
            with self._lock:
                if getattr(self, '_closed', False):
                    raise RuntimeError("审计日志已关闭,拒绝写入(须重建实例)")
                if record.event_id:
                    _exist=[r for r in self._record_cache if r.event_id==record.event_id]
                    if _exist:
                        if _exist[0]._calculate_checksum() != record._calculate_checksum():
                            raise RuntimeError(f"审计同ID不同内容拒绝假成功: {record.event_id}")
                        # 未落盘重试须真flush,以落盘结果为准
                        self._flush_cache()
                        if any(r.event_id==record.event_id for r in self._record_cache):
                            raise RuntimeError(f"审计记录落盘失败仍在缓存: {record.event_id}")
                        return record.event_id
                # 构造后被改带空白的 ID 同口径 strip 后再入账
                for _idf2 in ('user_id', 'plugin_id'):
                    _idv2 = getattr(record, _idf2, None)
                    if isinstance(_idv2, str):
                        setattr(record, _idf2, _idv2.strip() or None)
                    elif _idv2 is not None:
                        raise ValueError(f'{_idf2}须字符串或None')
                # 毒记录预检:不可JSON序列化当场拒绝,不入缓存堵死全部审计
                try:
                    json.dumps(record.context, allow_nan=False); json.dumps(record.request_details, allow_nan=False); json.dumps(record.symbols, allow_nan=False)
                except Exception as _je:
                    raise ValueError(f"审计context不可序列化拒绝入队: {_je}") from _je
                # audit_level真生效:BASIC剥离context/request_details明细后落盘
                if self.audit_level == AuditLevel.BASIC:
                    record.context = {'audit_level': 'basic_details_stripped'}
                    record.request_details = {}
                # 合规性检查
                compliance_flags = self.compliance_engine.check_compliance(record)
                if self.audit_level == AuditLevel.COMPREHENSIVE and not record.user_id:
                    compliance_flags = list(compliance_flags) + [ComplianceFlag(
                        regulation="INTERNAL", requirement="comprehensive_user_id",
                        compliance_level=ComplianceLevel.HIGH, mandatory=True,
                        description="全面审计级别要求每条记录带user_id")]
                record.compliance_flags = _sanitize_compliance_flags(
                    compliance_flags, source='log_record')

                # 重新计算校验和（包含合规标志）
                record.checksum = record._calculate_checksum()
                try:
                    with self._get_connection() as _conn:
                        _row=_conn.execute('SELECT checksum FROM audit_records WHERE event_id=?',(record.event_id,)).fetchone()
                    if _row is not None:
                        if _row[0]==record.checksum:
                            return record.event_id
                        raise RuntimeError(f"审计同ID不同内容拒绝假成功: {record.event_id}")
                except RuntimeError:
                    raise
                except Exception:
                    pass
                
                # 缓存记录
                if self.enable_cache:
                    if len(self._record_cache) >= max(self.cache_size * 5, 5000):
                        self.last_flush_error = "audit_cache_full"
                        raise RuntimeError("审计缓存已满(DB持续故障),拒绝无界增长")
                    self._record_cache.append(record)
                    # 合规审计同步落盘:仅进缓存返回成功,崩溃丢近千条
                    self._flush_cache()
                    if any(r.event_id == record.event_id for r in self._record_cache):
                        raise RuntimeError(f"审计记录落盘失败仍在缓存: {record.event_id}")
                else:
                    self._save_record(record)
                
                # 记录合规性警告
                critical_flags = [f for f in compliance_flags if f.compliance_level == ComplianceLevel.CRITICAL]
                if critical_flags:
                    self.logger.warning(f"发现关键合规问题 {record.event_id}: {[f.description for f in critical_flags]}")
                
                return record.event_id
                
        except Exception as e:
            self.logger.error(f"记录审计日志失败: {e}")
            raise
    
    def _save_record(self, record: AuditRecord) -> None:
        """保存记录到数据库"""
        record.compliance_flags = _sanitize_compliance_flags(
            record.compliance_flags, source='save_record')
        with self._get_connection() as conn:
            cursor = conn.cursor()
            
            # 保存主记录
            cursor.execute("""
                INSERT INTO audit_records (
                    event_id, timestamp, event_type, user_id, session_id,
                    ip_address, user_agent, resource_type, resource_id, operation,
                    plugin_id, from_plugin, to_plugin, switch_reason, data_type,
                    symbols, market, data_size, success, error_message,
                    response_time_ms, sensitive_data_accessed, requires_approval,
                    approved_by, approval_timestamp, context, request_details, checksum
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                record.event_id,
                _utc_iso(record.timestamp),  # 统一UTC存储(iter190)
                record.event_type.value,
                record.user_id,
                record.session_id,
                record.ip_address,
                record.user_agent,
                record.resource_type,
                record.resource_id,
                record.operation,
                record.plugin_id,
                record.from_plugin,
                record.to_plugin,
                record.switch_reason,
                record.data_type,
                json.dumps(record.symbols) if record.symbols else None,
                record.market,
                record.data_size,
                record.success,
                record.error_message,
                record.response_time_ms,
                record.sensitive_data_accessed,
                record.requires_approval,
                record.approved_by,
                _utc_iso(record.approval_timestamp) if record.approval_timestamp else None,
                json.dumps(record.context) if record.context else None,
                json.dumps(record.request_details) if record.request_details else None,
                record.checksum
            ))
            
            # 保存合规标志
            for flag in record.compliance_flags:
                cursor.execute("""
                    INSERT INTO compliance_flags (
                        event_id, regulation, requirement, compliance_level,
                        mandatory, description
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    record.event_id,
                    flag.regulation,
                    flag.requirement,
                    flag.compliance_level.value,
                    flag.mandatory,
                    flag.description
                ))
            
            conn.commit()
    
    def _flush_cache(self) -> None:
        """刷新缓存到数据库"""
        if not self._record_cache:
            return
        
        _failed = []
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                for record in list(self._record_cache):
                    try:
                        cursor.execute('SAVEPOINT audit_rec')
                        self._save_record_with_cursor(cursor, record)
                        cursor.execute('RELEASE audit_rec')
                    except Exception as e:
                        try: cursor.execute('ROLLBACK TO audit_rec'); cursor.execute('RELEASE audit_rec')
                        except Exception: pass
                        _dup=False
                        try:
                            _row=cursor.execute('SELECT checksum FROM audit_records WHERE event_id=?',(record.event_id,)).fetchone()
                            _dup=_row is not None and _row[0]==record.checksum
                        except Exception: pass
                        if not _dup:
                            self.logger.error(f"保存缓存记录失败 {record.event_id}: {e}")
                            _failed.append(record)
                conn.commit()
            # 失败记录保留缓存重试,不假装落盘
            self._record_cache = _failed
            self.last_flush_error = (f"{len(_failed)}条审计记录落盘失败" if _failed else None)
        except Exception as e:
            self.logger.error(f"刷新缓存失败: {e}")
            self.last_flush_error = str(e)
    
    def _save_record_with_cursor(self, cursor, record: AuditRecord) -> None:
        """使用游标保存记录"""
        record.compliance_flags = _sanitize_compliance_flags(
            record.compliance_flags, source='save_record')
        cursor.execute("""
            INSERT INTO audit_records (
                event_id, timestamp, event_type, user_id, session_id,
                ip_address, user_agent, resource_type, resource_id, operation,
                plugin_id, from_plugin, to_plugin, switch_reason, data_type,
                symbols, market, data_size, success, error_message,
                response_time_ms, sensitive_data_accessed, requires_approval,
                approved_by, approval_timestamp, context, request_details, checksum
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            record.event_id,
            _utc_iso(record.timestamp),  # 统一UTC存储(iter190)
            record.event_type.value,
            record.user_id,
            record.session_id,
            record.ip_address,
            record.user_agent,
            record.resource_type,
            record.resource_id,
            record.operation,
            record.plugin_id,
            record.from_plugin,
            record.to_plugin,
            record.switch_reason,
            record.data_type,
            json.dumps(record.symbols) if record.symbols else None,
            record.market,
            record.data_size,
            record.success,
            record.error_message,
            record.response_time_ms,
            record.sensitive_data_accessed,
            record.requires_approval,
            record.approved_by,
            _utc_iso(record.approval_timestamp) if record.approval_timestamp else None,
            json.dumps(record.context) if record.context else None,
            json.dumps(record.request_details) if record.request_details else None,
            record.checksum
        ))

        for flag in record.compliance_flags:
            cursor.execute("""
                INSERT INTO compliance_flags (
                    event_id, regulation, requirement, compliance_level,
                    mandatory, description
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (
                record.event_id,
                flag.regulation,
                flag.requirement,
                flag.compliance_level.value,
                flag.mandatory,
                flag.description
            ))
    
    def _is_sensitive_data(self, data_type: str, symbols: List[str] = None) -> bool:
        """判断是否为敏感数据"""
        sensitive_data_types = {
            "portfolio", "position", "trade", "account",
            "balance", "pnl", "risk_metrics"
        }
        if not isinstance(data_type, str) or not data_type.strip():
            return True  # 类型未知按敏感fail-closed
        return data_type.strip().lower() in sensitive_data_types
    
    def query_records(self, start_time: datetime = None, end_time: datetime = None,
                     user_id: str = None, event_type: EventType = None,
                     plugin_id: str = None, limit: int = 1000) -> List[Dict[str, Any]]:
        """
        查询审计记录
        
        Args:
            start_time: 开始时间
            end_time: 结束时间
            user_id: 用户ID
            event_type: 事件类型
            plugin_id: 插件ID
            limit: 限制数量
            
        Returns:
            List[Dict[str, Any]]: 审计记录列表
        """
        if not (isinstance(limit,int) and not isinstance(limit,bool) and limit>0):
            raise ValueError(f'limit须为正整数: {limit!r}')
        # iter214:event_type 枚举归一——'' 不得放宽全查,字符串值/名
        # 归一不崩溃,空/未知/非字符串一律 ValueError。
        if event_type is not None:
            if isinstance(event_type, str):
                _et_raw = event_type.strip().lower()
                if not _et_raw:
                    raise ValueError('event_type空过滤拒绝放宽查询')
                try:
                    event_type = EventType(_et_raw)
                except ValueError:
                    try:
                        event_type = EventType[_et_raw.upper()]
                    except KeyError:
                        raise ValueError(
                            f'未知event_type拒绝: {event_type!r}') from None
            if not isinstance(event_type, EventType):
                raise ValueError(f'event_type须EventType枚举或字符串: {event_type!r}')
        with self._lock:
            self._flush_cache()  # 先落盘,近期记录可查
            # 落盘失败时查询结果不完整, 标记供调用方判读
            self.last_query_incomplete = bool(
                getattr(self, 'last_flush_error', None) or self._record_cache)
        # 时区归一(iter190):窗口naive按本地、aware按偏移统一换UTC;
        # SQL仅用±2天扩窗lexical预筛(兼容存量naive/异偏移字符串),
        # 精确过滤在Python按瞬间比较,禁止lexical假空
        _start_utc = _dt_to_utc(start_time) if start_time is not None else None
        _end_utc = _dt_to_utc(end_time) if end_time is not None else None
        if _start_utc is not None and _end_utc is not None and _end_utc < _start_utc:
            raise ValueError('end_time早于start_time(按UTC瞬间比较)')
        conditions = []
        params = []
        if _start_utc is not None:
            conditions.append("timestamp >= ?")
            params.append((_start_utc - timedelta(days=2)).isoformat())
        if _end_utc is not None:
            conditions.append("timestamp <= ?")
            params.append((_end_utc + timedelta(days=2)).isoformat())
        if user_id is not None:
            if not isinstance(user_id, str) or not user_id.strip():
                raise ValueError('user_id空过滤拒绝放宽查询')
            conditions.append("TRIM(user_id, ' '||char(9)||char(10)||char(13)) = ?")
            params.append(user_id.strip())
        if event_type is not None:
            conditions.append("event_type = ?")
            params.append(event_type.value)
        if plugin_id is not None:
            if not isinstance(plugin_id, str) or not plugin_id.strip():
                raise ValueError('plugin_id空过滤拒绝放宽查询')
            conditions.append("TRIM(plugin_id, ' '||char(9)||char(10)||char(13)) = ?")
            params.append(plugin_id.strip())
        where_clause = " WHERE " + " AND ".join(conditions) if conditions else ""
        # iter217:截断标记按实际总数>返回数决定,不按请求
        # limit>1000 预判(limit=2000但实际1条不得报截断)
        self.last_query_truncated = False
        limit = min(limit, 1000)
        self.last_query_degraded = False
        self.last_query_degraded_reasons = []

        def _mark_degraded(reason):
            self.last_query_degraded = True
            if reason not in self.last_query_degraded_reasons:
                self.last_query_degraded_reasons.append(reason)

        # 有界分批+堆选 top-limit:存量 timestamp 含 naive(本地解释)与
        # 异偏移 aware,lexical 排序 != 瞬间排序,不能把 ORDER BY/LIMIT
        # 直接下推 SQL。改为流式扫描轻列(rowid,timestamp)fetchmany 分批,
        # 按归一 UTC 瞬间在堆里只保留候选窗口;全行只按候选 rowid 分块取,
        # JSON 只解析真正进入 limit 窗口的行——limit 外坏 JSON/naive 行
        # 不得毒化结果或降级标记。窗口内坏 JSON 逐行跳过并标 degraded,
        # 继续向更旧候选回填至 limit(候选耗尽再流式扫下一页)。
        import heapq as _heapq
        records = []
        _examined = 0            # 已进入窗口审查的候选数(含坏 JSON 跳过)
        _total_in_window = None  # 首轮扫描统计的窗口内可解析行数
        _cursor_key = None       # (instant,rowid) 已审查下界,下一页严格更旧
        _buffer = min(limit * 2, 2048)
        with self._get_connection() as conn:
            while len(records) < limit:
                cursor = conn.cursor()
                cursor.execute(
                    f"SELECT rowid, timestamp FROM audit_records {where_clause}",
                    params)
                _heap = []  # (instant,rowid,was_naive) 最小堆保留 top-_buffer
                _count = 0
                while True:
                    _batch = cursor.fetchmany(512)
                    if not _batch:
                        break
                    for _rowid, _raw_ts in _batch:
                        _instant, _was_naive = _parse_ts_utc(_raw_ts)
                        if _instant is None:
                            # 无法定位瞬间/窗口:不能证明在 limit 外,诚实降级
                            if _total_in_window is None:
                                _mark_degraded('unparseable_timestamp')
                            continue
                        if _start_utc is not None and _instant < _start_utc:
                            continue
                        if _end_utc is not None and _instant > _end_utc:
                            continue
                        _count += 1
                        _key = (_instant, _rowid)
                        if _cursor_key is not None and _key >= _cursor_key:
                            continue  # 已审查页,不重复
                        if len(_heap) < _buffer:
                            _heapq.heappush(_heap, (_instant, _rowid, _was_naive))
                        elif _heap and _key > (_heap[0][0], _heap[0][1]):
                            _heapq.heapreplace(_heap, (_instant, _rowid, _was_naive))
                cursor.close()
                if _total_in_window is None:
                    _total_in_window = _count
                if not _heap:
                    break
                _candidates = sorted(_heap, key=lambda _t: (_t[0], _t[1]),
                                     reverse=True)
                # 按候选顺序分块取全行;块内超出 limit 的行不解析 JSON
                for _off in range(0, len(_candidates), 128):
                    if len(records) >= limit:
                        break
                    _chunk = _candidates[_off:_off + 128]
                    _ids = [_c[1] for _c in _chunk]
                    _ph = ",".join("?" * len(_ids))
                    _cur2 = conn.cursor()
                    _cur2.execute(
                        f"SELECT rowid, * FROM audit_records "
                        f"WHERE rowid IN ({_ph})", _ids)
                    _cols = [d[0] for d in _cur2.description]
                    _by_rowid = {}
                    for _row in _cur2.fetchall():
                        _d = dict(zip(_cols, _row))
                        _by_rowid[_d.pop('rowid')] = _d
                    _cur2.close()
                    for _instant, _rowid, _was_naive in _chunk:
                        if len(records) >= limit:
                            break
                        _examined += 1
                        _cursor_key = (_instant, _rowid)
                        record_dict = _by_rowid.get(_rowid)
                        if record_dict is None:
                            _mark_degraded('record_vanished_during_query')
                            continue
                        if _was_naive:
                            # 存量naive按本地解释计入并披露degraded(iter190),
                            # 仅限真正进入窗口的行
                            _mark_degraded(
                                'legacy_naive_timestamp_local_interpreted')
                        _bad_json = False
                        for _jf in ('symbols', 'context', 'request_details'):
                            _jv = record_dict.get(_jf)
                            if not _jv:
                                continue
                            if isinstance(_jv, (dict, list)):
                                continue
                            try:
                                # 严格解析:重复键审计字段计坏JSON降级
                                record_dict[_jf] = __import__('core.strict_json', fromlist=['strict_json_loads']).strict_json_loads(_jv)
                            except Exception:
                                _bad_json = True
                                break
                        if _bad_json:
                            _mark_degraded('invalid_json')
                            continue
                        records.append(record_dict)
                if _examined >= (_total_in_window or 0):
                    break
                _buffer = min(_buffer * 2, 8192)
            # iter217:截断标记按实际总数>返回数决定(limit封顶未
            # 看完/坏JSON跳过少返回均披露;实际1条返回1条不截断)
            self.last_query_truncated = bool(
                _total_in_window is not None
                and _total_in_window > len(records))
            return records
    
    def generate_compliance_report(self, start_time: datetime, end_time: datetime,
                                 regulation: str = None) -> Dict[str, Any]:
        """
        生成合规性报告
        
        Args:
            start_time: 开始时间
            end_time: 结束时间
            regulation: 特定法规
            
        Returns:
            Dict[str, Any]: 合规性报告
        """
        _degraded_reasons = []
        # iter214:regulation='' 不得静默全量——空/非字符串过滤 degraded
        # 拒绝(与 invalid_time_window 同口径,不冒充全量报告)。
        if regulation is not None:
            if not isinstance(regulation, str) or not regulation.strip():
                return {'degraded': True,
                        'degraded_reasons': ['invalid_regulation_filter'],
                        'total_events': None,
                        'pending_records': len(getattr(self, '_record_cache', []) or []),
                        'last_flush_error': getattr(self, 'last_flush_error', None),
                        'regulation_filter': regulation}
            regulation = regulation.strip()
        if not isinstance(start_time, datetime) or not isinstance(end_time, datetime):
            return {'degraded': True, 'degraded_reasons': ['invalid_time_window'],
                    'total_events': None, 'pending_records': len(getattr(self,'_record_cache',[]) or []),
                    'last_flush_error': getattr(self, 'last_flush_error', None)}
        # 时区归一(iter190):naive按本地、aware按偏移换UTC后比瞬间;
        # 混用naive/aware不再lexical/直接比较假空或抛TypeError
        _start_utc, _end_utc = _dt_to_utc(start_time), _dt_to_utc(end_time)
        if _end_utc < _start_utc:
            return {'degraded': True, 'degraded_reasons': ['invalid_time_window'],
                    'total_events': None, 'pending_records': len(getattr(self,'_record_cache',[]) or []),
                    'last_flush_error': getattr(self, 'last_flush_error', None)}
        with self._lock:
            self._flush_cache()
        _lo = (_start_utc - timedelta(days=2)).isoformat()
        _hi = (_end_utc + timedelta(days=2)).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            # iter217:流式聚合——只保留计数/分类/唯一值集合,
            # 不物化全窗口明细行与 event_id 集合;报告字段不变。
            # compliance_flags 靠 JOIN 带回 audit timestamp 逐行
            # 复核窗口瞬间,不再靠全量 ID 集合成员判定。
            def _stream(_cur):
                while True:
                    _batch = _cur.fetchmany(1000)
                    if not _batch:
                        break
                    yield from _batch
            def _succ_kind(_v):
                if isinstance(_v, bool):
                    return 'ok' if _v else 'fail'
                if isinstance(_v, (int, float)) and _v in (0, 1):
                    return 'ok' if _v == 1 else 'fail'
                return 'unknown'  # 2/'true'/None 等非0/1 不静默归类
            cursor.execute(
                "SELECT timestamp, event_type, user_id, plugin_id, success "
                "FROM audit_records WHERE timestamp >= ? AND timestamp <= ?",
                (_lo, _hi))
            _total = _ok = _fail = _unknown_succ = 0
            _users, _plugins = set(), set()
            event_type_stats = {}
            for _ts, _etype, _uid, _pid, _succ in _stream(cursor):
                _instant, _was_naive = _parse_ts_utc(_ts)
                if _instant is None:
                    if 'unparseable_timestamp' not in _degraded_reasons:
                        _degraded_reasons.append('unparseable_timestamp')
                    continue
                if not (_start_utc <= _instant <= _end_utc):
                    continue
                if _was_naive and 'legacy_naive_timestamp_local_interpreted' not in _degraded_reasons:
                    _degraded_reasons.append('legacy_naive_timestamp_local_interpreted')
                _total += 1
                _kind = _succ_kind(_succ)
                if _kind == 'ok':
                    _ok += 1
                elif _kind == 'fail':
                    _fail += 1
                else:
                    _unknown_succ += 1
                if _uid is not None and str(_uid).strip() != '':
                    _users.add(_uid)
                if _pid is not None and str(_pid).strip() != '':
                    _plugins.add(_pid)
                event_type_stats[_etype] = \
                    event_type_stats.get(_etype, 0) + 1
            if _unknown_succ and 'unknown_success_value' not in _degraded_reasons:
                _degraded_reasons.append('unknown_success_value')
            stats = {
                'total_events': _total,
                'successful_events': _ok,
                'failed_events': _fail,
                'unknown_success_events': _unknown_succ,
                'unique_users': len(_users),
                'unique_plugins': len(_plugins),
            }
            _flag_sql = ("SELECT cf.regulation, cf.compliance_level, "
                         "ar.timestamp "
                         "FROM compliance_flags cf "
                         "JOIN audit_records ar ON cf.event_id = ar.event_id "
                         "WHERE ar.timestamp >= ? AND ar.timestamp <= ?")
            _flag_params = [_lo, _hi]
            if regulation:
                _flag_sql += " AND cf.regulation = ?"
                _flag_params.append(regulation)
            cursor.execute(_flag_sql, _flag_params)
            compliance_stats = {}
            for _reg, _lvl, _ts in _stream(cursor):
                _instant, _was_naive = _parse_ts_utc(_ts)
                if _instant is None or not (
                        _start_utc <= _instant <= _end_utc):
                    continue
                compliance_stats.setdefault(_reg, {})[_lvl] = \
                    compliance_stats.setdefault(_reg, {}).get(_lvl, 0) + 1
            return {
                "report_period": {
                    "start_time": _start_utc.isoformat(),
                    "end_time": _end_utc.isoformat()
                },
                "basic_statistics": stats,
                "compliance_statistics": compliance_stats,
                "event_type_statistics": event_type_stats,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "regulation_filter": regulation,
                "degraded": bool(getattr(self, 'last_flush_error', None)
                                 or self._record_cache or _degraded_reasons
                                 or (regulation and not compliance_stats)),
                "degraded_reasons": _degraded_reasons + (['regulation_no_match'] if regulation and not compliance_stats else []),
                "pending_records": len(self._record_cache),
                "last_flush_error": getattr(self, 'last_flush_error', None)
            }
    def cleanup_old_records(self, older_than_days: int = None) -> int:
        """
        清理旧记录
        
        Args:
            older_than_days: 保留天数
            
        Returns:
            int: 删除的记录数
        """
        if older_than_days is None:
            older_than_days = self.retention_days
        import math as _m
        if isinstance(older_than_days,bool) or not isinstance(older_than_days,(int,float)) or not _m.isfinite(float(older_than_days)) or older_than_days<0:
            raise ValueError('older_than_days须为非负数')
        if older_than_days < self.retention_days:
            raise ValueError(f'保留期下限{self.retention_days}天,普通清理不得提前删除审计')
        if older_than_days > 36500:
            raise ValueError('older_than_days超上限36500天拒绝')
        
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=older_than_days)  # UTC瞬间(iter190)
        with self._lock:
            _before = len(self._record_cache)
            self._flush_cache()
            if getattr(self, 'last_flush_error', None) and self._record_cache:
                raise OSError(f'审计落盘失败,中止清理保留未落盘记录: {self.last_flush_error}')
            self._record_cache = [r for r in self._record_cache if _dt_to_utc(r.timestamp) >= cutoff_date]
        
        with self._get_connection() as conn:
            cursor = conn.cursor()
            # 按UTC瞬间判定(iter190):存量naive按本地解释,lexical删除会误删/漏删。
            # lexical 上界(+2天容时区)圈定候选+fetchmany 流式,不全表 fetchall;
            # 删除分批 executemany。
            _hi = (cutoff_date + timedelta(days=2)).isoformat()
            cursor.execute(
                "SELECT event_id, timestamp FROM audit_records "
                "WHERE timestamp < ?", (_hi,))
            _del_ids = []
            deleted_count = 0
            _del_cursor = conn.cursor()  # 独立cursor,删除不打断流式select
            def _flush_del():
                nonlocal deleted_count
                if _del_ids:
                    _del_cursor.executemany(
                        "DELETE FROM compliance_flags WHERE event_id = ?",
                        _del_ids)
                    _del_cursor.executemany(
                        "DELETE FROM audit_records WHERE event_id = ?",
                        _del_ids)
                    deleted_count += len(_del_ids)
                    _del_ids.clear()
            while True:
                _batch = cursor.fetchmany(1000)
                if not _batch:
                    break
                for _eid, _ts in _batch:
                    _instant, _ = _parse_ts_utc(_ts)
                    if _instant is not None and _instant < cutoff_date:
                        _del_ids.append((_eid,))
                        if len(_del_ids) >= 500:
                            _flush_del()
            _flush_del()
            conn.commit()
            self.logger.info(f"清理了 {deleted_count} 条旧审计记录")
            return deleted_count
    
    def verify_integrity(self) -> Dict[str, Any]:
        """验证数据完整性"""
        integrity_issues = []
        
        with self._get_connection() as conn:
            cursor = conn.cursor()
            
            # 检查校验和
            cursor.execute("SELECT COUNT(*) FROM audit_records")  # 迭代129: 不全表物化
            _records_total = cursor.fetchone()[0]
            _checksum_verified = False  # checksum 重算未实现, 不得报 passed
            
            # 检查孤儿记录
            cursor.execute("""
                SELECT COUNT(*) FROM compliance_flags cf
                LEFT JOIN audit_records ar ON cf.event_id = ar.event_id
                WHERE ar.event_id IS NULL
            """)
            orphan_flags = cursor.fetchone()[0]
            
            if orphan_flags > 0:
                integrity_issues.append(f"发现 {orphan_flags} 个孤儿合规标志")
        
        return {
            "integrity_check_time": datetime.now().isoformat(),
            "issues": integrity_issues,
            "checksum_verified": False,
            "records_checked": 0,  # 迭代129: 未逐条校验不冒充checked
            "records_total": _records_total,
            "status": "failed" if integrity_issues else "unverified"
        }
    
    def close(self) -> bool:
        """关闭审计日志记录器; 落盘失败返False不报已关闭"""
        with self._lock:
            _unsub_ok = self._unsubscribe_all()
            self._flush_cache()
            self._closed = True
            if not _unsub_ok:
                self.logger.error("审计日志关闭时退订未确认")
                return False
            if getattr(self, 'last_flush_error', None) or self._record_cache:
                self.logger.error(
                    f"审计日志关闭时仍有{len(self._record_cache)}条记录未落盘: "
                    f"{self.last_flush_error}")
                return False
            self.logger.info("合规性审计日志系统已关闭")
            return True

    def _unsubscribe_all(self) -> bool:
        _failed = []
        for event_type, handler in list(self._event_subscriptions):
            try:
                if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                        self._event_bus.unsubscribe(event_type, handler), none_ok=True):
                    raise RuntimeError('unsubscribe回执未确认')
            except Exception as e:
                _failed.append((event_type, handler))
                self.logger.warning(f"取消订阅失败 {event_type}: {e}")
        self._event_subscriptions = _failed
        if _failed:
            self.last_unsubscribe_error = f'{len(_failed)}项退订失败'
            return False
        return True
        self.logger.info(f"已取消所有EventBus订阅")

# 全局审计日志记录器实例
_audit_logger: Optional[ComplianceAuditLogger] = None

_audit_logger_lock = __import__('threading').Lock()
def get_audit_logger() -> ComplianceAuditLogger:
    """获取全局审计日志记录器"""
    global _audit_logger
    with _audit_logger_lock:
        return _get_audit_logger_locked()

def _get_audit_logger_locked() -> ComplianceAuditLogger:
    global _audit_logger
    if _audit_logger is None or getattr(_audit_logger, '_closed', False):
        _old = _audit_logger
        _audit_logger = ComplianceAuditLogger(
            db_path=getattr(_old, 'db_path', 'audit_logs.db')) if _old is not None else ComplianceAuditLogger()
        if _old is not None and getattr(_old, '_record_cache', None):
            # 关闭失败的待落盘记录转入新实例重试,不永久毒化单例也不丢审计
            _audit_logger._record_cache = list(_old._record_cache) + list(_audit_logger._record_cache)
            _audit_logger.last_flush_error = getattr(_old, 'last_flush_error', None)
            _old._record_cache = []
            try:
                _audit_logger._flush_cache()
            except Exception:
                pass
    return _audit_logger

def audit_log(event_type: EventType):
    """
    审计日志装饰器
    
    Args:
        event_type: 事件类型
    
    Returns:
        装饰器函数
    """
    def decorator(func):
        import inspect as _ins
        if _ins.iscoroutinefunction(func) or _ins.isgeneratorfunction(func) or _ins.isasyncgenfunction(func) or _ins.iscoroutinefunction(getattr(func,'__call__',None)):
            raise TypeError('audit_log不支持async/生成器函数,拒绝未执行假成功审计')
        def wrapper(*args, **kwargs):
            start_time = datetime.now()
            audit_logger = get_audit_logger()
            
            try:
                result = func(*args, **kwargs)
                import inspect as _ins2
                if _ins2.isawaitable(result) or _ins2.isgenerator(result) or _ins2.isasyncgen(result):
                    _c = getattr(result, 'close', None)
                    if callable(_c):
                        try: _c()
                        except Exception: pass
                    raise TypeError('audit_log不支持async/生成器结果,拒绝未执行假成功审计')
                # 回执 strict 判定:error/status=failed/degraded/False/
                # 'false' 不记成功;无标记数据载荷/None(void)算成功。
                # 审计记录失败在下方 except 吞掉,不翻转业务结果。
                _ok = __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                    result, none_ok=True, payload_ok=True)
                
                # 记录成功执行
                response_time = (datetime.now() - start_time).total_seconds() * 1000
                
                try:
                    if event_type == EventType.DATA_ACCESS:
                        audit_logger.log_data_access(
                            plugin_id=kwargs.get('plugin_id', 'unknown'),
                            data_type=kwargs.get('data_type', 'unknown'),
                            user_id=kwargs.get('user_id'),
                            response_time_ms=response_time,
                            success=_ok
                        )
                    else:
                        audit_logger._log_record(AuditRecord(
                            event_id="", timestamp=datetime.now(), event_type=event_type,
                            user_id=kwargs.get('user_id'), plugin_id=kwargs.get('plugin_id'),
                            success=_ok, response_time_ms=response_time,
                            context={"function": func.__name__}))
                except Exception as _ae:
                    audit_logger.last_audit_error = str(_ae)  # 审计失败不翻转业务成败
                return result
                
            except Exception as e:
                try:
                    audit_logger.log_error(
                        error_message=str(e),
                        plugin_id=kwargs.get('plugin_id'),
                        user_id=kwargs.get('user_id')
                    )
                except Exception as _ae:
                    audit_logger.last_audit_error = str(_ae)  # 不掩盖原始异常
                raise
        
        return wrapper
    return decorator
