#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
风险规则管理器
负责风险告警规则的存储、管理和执行
"""

import json
from core.cache_freshness import is_fresh_dt
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any
from pathlib import Path
from dataclasses import dataclass, asdict
from loguru import logger

from .database.unified_sqlite_access import UnifiedSQLiteAccess

@dataclass
class RiskRule:
    """风险规则数据类"""
    id: Optional[int] = None
    name: str = ""
    rule_type: str = "VaR风险"
    priority: str = "中"
    enabled: bool = True
    description: str = ""

    # 触发条件
    metric_name: str = "VaR(95%)"
    operator: str = ">"
    threshold_value: float = 80.0
    threshold_unit: str = "%"
    duration: int = 60

    # 高级设置
    check_interval: int = 60
    silence_period: int = 300
    max_alerts: int = 10

    # 通知设置（默认值：桌面和声音通知启用，其他禁用）
    email_notification: bool = False
    sms_notification: bool = False
    desktop_notification: bool = True
    sound_notification: bool = True
    webhook_notification: bool = False
    dingtalk_notification: bool = False
    message_template: str = ""
    email_recipients: str = ""
    sms_recipients: str = ""
    webhook_url: str = ""
    dingtalk_webhook_url: str = ""

    # 元数据
    created_at: str = ""
    updated_at: str = ""
    last_triggered: str = ""
    trigger_count: int = 0
    # CAS 版本:0=未从库加载的旧构造(无版本信息),>=1 为库中版本
    version: int = 0

@dataclass
class RiskAlert:
    """风险告警记录"""
    id: Optional[int] = None
    rule_id: int = 0
    rule_name: str = ""
    metric_name: str = ""
    metric_value: float = 0.0
    threshold_value: float = 0.0
    alert_level: str = "中"
    message: str = ""
    status: str = "active"  # active, acknowledged, resolved
    created_at: str = ""
    acknowledged_at: str = ""
    resolved_at: str = ""
    
    # 通知配置字段（从规则复制）
    email_notification: bool = False
    sms_notification: bool = False
    desktop_notification: bool = True
    sound_notification: bool = True
    webhook_notification: bool = False
    dingtalk_notification: bool = False
    email_recipients: str = ""
    sms_recipients: str = ""
    webhook_url: str = ""
    dingtalk_webhook_url: str = ""

class RiskRuleManager:
    _RULE_COLUMNS = (
        'id', 'name', 'rule_type', 'priority', 'enabled', 'description',
        'metric_name', 'operator', 'threshold_value', 'threshold_unit',
        'duration', 'check_interval', 'silence_period', 'max_alerts',
        'email_notification', 'sms_notification', 'desktop_notification',
        'sound_notification', 'webhook_notification',
        'dingtalk_notification', 'message_template', 'email_recipients',
        'sms_recipients', 'webhook_url', 'dingtalk_webhook_url',
        'created_at', 'updated_at', 'last_triggered', 'trigger_count',
        'version')
    _ALERT_COLUMNS = (
        'id', 'rule_id', 'rule_name', 'metric_name', 'metric_value',
        'threshold_value', 'alert_level', 'message', 'status',
        'created_at', 'acknowledged_at', 'resolved_at')
    """风险规则管理器"""

    def __init__(self, db_path: str = 'data/factorweave_system.sqlite'):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()
        self._active_alerts = {}  # 活跃告警缓存
        self._last_check_time = {}  # 上次检查时间

    def _init_tables(self):
        """初始化数据库表"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()

                # 创建风险规则表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS risk_rules (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL UNIQUE,
                        rule_type TEXT NOT NULL,
                        priority TEXT DEFAULT '中',
                        enabled BOOLEAN DEFAULT 1,
                        description TEXT DEFAULT '',
                        
                        metric_name TEXT NOT NULL,
                        operator TEXT NOT NULL,
                        threshold_value REAL NOT NULL,
                        threshold_unit TEXT DEFAULT '%',
                        duration INTEGER DEFAULT 60,
                        
                        check_interval INTEGER DEFAULT 60,
                        silence_period INTEGER DEFAULT 300,
                        max_alerts INTEGER DEFAULT 10,
                        
                        email_notification BOOLEAN DEFAULT 1,
                        sms_notification BOOLEAN DEFAULT 0,
                        desktop_notification BOOLEAN DEFAULT 1,
                        sound_notification BOOLEAN DEFAULT 1,
                        webhook_notification BOOLEAN DEFAULT 0,
                        dingtalk_notification BOOLEAN DEFAULT 0,
                        message_template TEXT DEFAULT '',
                        email_recipients TEXT DEFAULT '',
                        sms_recipients TEXT DEFAULT '',
                        webhook_url TEXT DEFAULT '',
                        dingtalk_webhook_url TEXT DEFAULT '',
                        
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        last_triggered TEXT DEFAULT '',
                        trigger_count INTEGER DEFAULT 0,
                        version INTEGER DEFAULT 1
                    )
                ''')

                # 创建风险告警表
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS risk_alerts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        rule_id INTEGER NOT NULL,
                        rule_name TEXT NOT NULL,
                        metric_name TEXT NOT NULL,
                        metric_value REAL NOT NULL,
                        threshold_value REAL NOT NULL,
                        alert_level TEXT NOT NULL,
                        message TEXT NOT NULL,
                        status TEXT DEFAULT 'active',
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        acknowledged_at TEXT DEFAULT '',
                        resolved_at TEXT DEFAULT '',
                        FOREIGN KEY (rule_id) REFERENCES risk_rules (id)
                    )
                ''')

                # 创建索引
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_risk_rules_enabled ON risk_rules(enabled)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_risk_alerts_status ON risk_alerts(status)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_risk_alerts_created ON risk_alerts(created_at)')

                # 数据库迁移：添加新字段（如果不存在）
                self._migrate_database(db)

            logger.info("风险规则数据表初始化完成")

        except Exception as e:
            logger.error(f"初始化风险规则数据表失败: {e}")

    def _migrate_database(self, db: UnifiedSQLiteAccess) -> None:
        """数据库迁移：添加新字段"""
        try:
            with db.get_connection() as conn:
                # 获取 risk_rules 表的列信息
                cursor = conn.cursor()
                cursor.execute("PRAGMA table_info(risk_rules)")
                columns = [column[1] for column in cursor.fetchall()]
                
                # 添加新字段（如果不存在）
                # 旧 schema 缺列全补(ADD COLUMN 追加表尾,读取按列名
                # 映射,不得按固定下标错位)
                new_columns = {
                    'rule_type': "TEXT DEFAULT ''", 'priority': "TEXT DEFAULT '中'",
                    'enabled': 'BOOLEAN DEFAULT 1', 'description': "TEXT DEFAULT ''",
                    'metric_name': "TEXT DEFAULT ''", 'operator': "TEXT DEFAULT '>'",
                    'threshold_value': 'REAL DEFAULT 0',
                    'threshold_unit': "TEXT DEFAULT '%'",
                    'duration': 'INTEGER DEFAULT 60',
                    'check_interval': 'INTEGER DEFAULT 60',
                    'silence_period': 'INTEGER DEFAULT 300',
                    'max_alerts': 'INTEGER DEFAULT 10',
                    'email_notification': 'BOOLEAN DEFAULT 0',
                    'sms_notification': 'BOOLEAN DEFAULT 0',
                    'desktop_notification': 'BOOLEAN DEFAULT 1',
                    'sound_notification': 'BOOLEAN DEFAULT 1',
                    'webhook_notification': 'BOOLEAN DEFAULT 0',
                    'dingtalk_notification': 'BOOLEAN DEFAULT 0',
                    'message_template': "TEXT DEFAULT ''",
                    'email_recipients': "TEXT DEFAULT ''",
                    'sms_recipients': "TEXT DEFAULT ''",
                    'webhook_url': "TEXT DEFAULT ''",
                    'dingtalk_webhook_url': "TEXT DEFAULT ''",
                    'created_at': "TEXT DEFAULT ''",
                    'updated_at': "TEXT DEFAULT ''",
                    'last_triggered': "TEXT DEFAULT ''",
                    'trigger_count': 'INTEGER DEFAULT 0',
                    'version': 'INTEGER DEFAULT 1',
                }
                
                for column_name, column_def in new_columns.items():
                    if column_name not in columns:
                        try:
                            cursor.execute(f'ALTER TABLE risk_rules ADD COLUMN {column_name} {column_def}')
                            logger.info(f"已添加新字段: {column_name}")
                        except Exception as e:
                            if "duplicate column name" not in str(e):
                                logger.warning(f"添加字段 {column_name} 失败: {e}")
                
        except Exception as e:
            logger.warning(f"数据库迁移失败: {e}")

    def _normalize_rule(self, rule):
        from core.bool_parsing import strict_bool as _sb
        for _f in ('enabled','email_notification','sms_notification','desktop_notification',
                   'sound_notification','webhook_notification','dingtalk_notification'):
            setattr(rule, _f, _sb(getattr(rule,_f,False)))
        if rule.message_template:
            rule.message_template.format(rule_name='x',metric='x',value='1',threshold='1',time='t')
        if isinstance(rule.duration,bool) or not isinstance(rule.duration,(int,float)) or rule.duration!=rule.duration or abs(rule.duration)==float('inf') or rule.duration<0:
            raise ValueError('duration须有限非负秒')
        import math as _m
        if not isinstance(rule.metric_name,str) or not rule.metric_name.strip():
            raise ValueError('metric_name须非空')
        if rule.operator not in ('>','>=','<','<=','==','!='):
            raise ValueError('operator不在白名单')
        for _f,_lo in (('threshold_value',None),('check_interval',0),('silence_period',0)):
            _v=getattr(rule,_f,None)
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or (_lo is not None and _v<_lo):
                raise ValueError(f'{_f}须有限数值')
        if isinstance(rule.max_alerts,bool) or not isinstance(rule.max_alerts,int) or rule.max_alerts<0:
            raise ValueError('max_alerts须非负整数')
        if isinstance(rule.trigger_count,bool) or not isinstance(rule.trigger_count,int) or rule.trigger_count<0:
            raise ValueError('trigger_count须非负整数')
        _ver = getattr(rule, 'version', 0)
        if isinstance(_ver,bool) or not isinstance(_ver,int) or _ver<0:
            raise ValueError('version须非负整数(0=未加载旧构造)')
        return rule

    @staticmethod
    def _ensure_version_column(cursor):
        """旧库兼容:version 列缺失时补列(默认1),不丢旧数据。"""
        cursor.execute("PRAGMA table_info(risk_rules)")
        _cols = [c[1] for c in cursor.fetchall()]
        if _cols and 'version' not in _cols:
            cursor.execute(
                'ALTER TABLE risk_rules ADD COLUMN version INTEGER DEFAULT 1')

    def add_rule(self, rule: RiskRule) -> bool:
        """添加风险规则"""
        try:
            self._normalize_rule(rule)
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                self._ensure_version_column(cursor)

                cursor.execute('''
                    INSERT INTO risk_rules (
                        name, rule_type, priority, enabled, description,
                        metric_name, operator, threshold_value, threshold_unit, duration,
                        check_interval, silence_period, max_alerts,
                        email_notification, sms_notification, desktop_notification,
                        sound_notification, webhook_notification, dingtalk_notification,
                        message_template, email_recipients, sms_recipients,
                        webhook_url, dingtalk_webhook_url, version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                ''', (
                    rule.name, rule.rule_type, rule.priority, rule.enabled, rule.description,
                    rule.metric_name, rule.operator, rule.threshold_value, rule.threshold_unit, rule.duration,
                    rule.check_interval, rule.silence_period, rule.max_alerts,
                    rule.email_notification, rule.sms_notification, rule.desktop_notification,
                    rule.sound_notification, rule.webhook_notification, rule.dingtalk_notification,
                    rule.message_template, rule.email_recipients, rule.sms_recipients,
                    rule.webhook_url, rule.dingtalk_webhook_url
                ))

                rule.id = cursor.lastrowid
                rule.version = 1
                cursor.execute(
                    'SELECT updated_at FROM risk_rules WHERE id = ?',
                    (rule.id,))
                _row = cursor.fetchone()
                if _row:
                    rule.updated_at = _row[0] or ''

                logger.info(f"风险规则已添加: {rule.name}")
                return True

        except Exception as e:
            if "UNIQUE constraint failed" in str(e):
                logger.error(f"风险规则名称已存在: {rule.name}")
            else:
                logger.error(f"添加风险规则失败: {e}")
            return False

    def update_rule(self, rule: RiskRule) -> bool:
        """更新风险规则(CAS 防陈旧副本复活已停用规则)。

        稳妥方案:version 列 CAS 为主(updated_at 秒级精度同秒
        变更不可分,不作唯一条件)。从库加载的副本带 version,
        与库中不一致即冲突返 False;更新成功 version+1 并回填
        副本,可连续更新。旧构造(version=0,如 GUI 对话框重构
        丢失版本)兼容:enabled 与库中不同拒绝,启停须走
        set_rule_enabled 专用方法;带 updated_at 时另作 CAS
        互核。触发计数更新不 bump version,不使编辑副本失效。
        """
        try:
            self._normalize_rule(rule)
            if isinstance(rule.id, bool) or not isinstance(rule.id, int):
                logger.error(f"rule.id须int拒绝: {rule.id!r}")
                self.last_update_error = 'invalid_rule_id'
                return False
            from core.bool_parsing import strict_bool as _sb_upd
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                self._ensure_version_column(cursor)
                cursor.execute(
                    'SELECT enabled, version, updated_at '
                    'FROM risk_rules WHERE id = ?', (rule.id,))
                _cur = cursor.fetchone()
                if _cur is None:
                    logger.warning(f"未找到要更新的风险规则: {rule.id}")
                    self.last_update_error = 'rule_not_found'
                    return False
                _db_enabled, _db_version, _db_updated = _cur
                if not isinstance(_db_version, int) or isinstance(_db_version, bool) or _db_version < 1:
                    _db_version = 1
                _in_version = getattr(rule, 'version', 0) or 0
                if _in_version > 0 and _in_version != _db_version:
                    logger.warning(
                        f"风险规则版本冲突拒绝陈旧副本: id={rule.id} "
                        f"副本version={_in_version} 库version={_db_version}")
                    self.last_update_error = 'version_conflict'
                    return False
                if getattr(rule, 'updated_at', '') and _db_updated \
                        and str(rule.updated_at) != str(_db_updated):
                    logger.warning(
                        f"风险规则updated_at冲突拒绝陈旧副本: id={rule.id}")
                    self.last_update_error = 'updated_at_conflict'
                    return False
                if _in_version == 0 and _sb_upd(rule.enabled) != _sb_upd(_db_enabled):
                    logger.warning(
                        "无版本副本不接受enabled变更,须走set_rule_enabled: "
                        f"id={rule.id}")
                    self.last_update_error = 'enabled_change_requires_set_rule_enabled'
                    return False
                cursor.execute('''
                    UPDATE risk_rules SET
                        name = ?, rule_type = ?, priority = ?, enabled = ?, description = ?,
                        metric_name = ?, operator = ?, threshold_value = ?, threshold_unit = ?, duration = ?,
                        check_interval = ?, silence_period = ?, max_alerts = ?,
                        email_notification = ?, sms_notification = ?, desktop_notification = ?,
                        sound_notification = ?, webhook_notification = ?, dingtalk_notification = ?,
                        message_template = ?, email_recipients = ?, sms_recipients = ?,
                        webhook_url = ?, dingtalk_webhook_url = ?,
                        updated_at = CURRENT_TIMESTAMP,
                        version = version + 1
                    WHERE id = ? AND version = ?
                ''', (
                    rule.name, rule.rule_type, rule.priority, rule.enabled, rule.description,
                    rule.metric_name, rule.operator, rule.threshold_value, rule.threshold_unit, rule.duration,
                    rule.check_interval, rule.silence_period, rule.max_alerts,
                    rule.email_notification, rule.sms_notification, rule.desktop_notification,
                    rule.sound_notification, rule.webhook_notification, rule.dingtalk_notification,
                    rule.message_template, rule.email_recipients, rule.sms_recipients,
                    rule.webhook_url, rule.dingtalk_webhook_url,
                    rule.id, _db_version
                ))
                if cursor.rowcount != 1:
                    logger.warning(f"风险规则CAS更新冲突: {rule.id}")
                    self.last_update_error = 'version_conflict'
                    return False
                cursor.execute(
                    'SELECT version, updated_at FROM risk_rules WHERE id = ?',
                    (rule.id,))
                _row = cursor.fetchone()
                if _row:
                    rule.version = _row[0]
                    rule.updated_at = _row[1] or ''
                self.last_update_error = None
                logger.info(f"风险规则已更新: {rule.name}")
                return True
        except Exception as e:
            logger.error(f"更新风险规则失败: {e}")
            self.last_update_error = str(e)
            return False

    def set_rule_enabled(self, rule_id: int, enabled,
                         expected_version: int = None) -> bool:
        """专用启停:原子改 enabled 并 bump version。

        expected_version 给定时 CAS 互核,冲突返 False。
        """
        if isinstance(rule_id, bool) or not isinstance(rule_id, int):
            logger.error(f"rule_id须int拒绝: {rule_id!r}"); return False
        from core.bool_parsing import strict_bool as _sb_en, \
            is_valid_bool_value as _vb_en
        if not _vb_en(enabled):
            logger.error(f"enabled须严格bool拒绝: {enabled!r}"); return False
        if expected_version is not None and (
                isinstance(expected_version, bool)
                or not isinstance(expected_version, int)
                or expected_version < 1):
            logger.error(f"expected_version须正整数: {expected_version!r}")
            return False
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                self._ensure_version_column(cursor)
                if expected_version is None:
                    cursor.execute(
                        'UPDATE risk_rules SET enabled = ?, '
                        'version = version + 1, '
                        'updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                        (1 if _sb_en(enabled) else 0, rule_id))
                else:
                    cursor.execute(
                        'UPDATE risk_rules SET enabled = ?, '
                        'version = version + 1, '
                        'updated_at = CURRENT_TIMESTAMP '
                        'WHERE id = ? AND version = ?',
                        (1 if _sb_en(enabled) else 0, rule_id,
                         expected_version))
                if cursor.rowcount != 1:
                    self.last_update_error = 'version_conflict_or_not_found'
                    return False
                self.last_update_error = None
                return True
        except Exception as e:
            logger.error(f"风险规则启停失败: {e}")
            self.last_update_error = str(e)
            return False

    def delete_rule(self, rule_id: int) -> bool:
        """删除风险规则"""
        if isinstance(rule_id, bool) or not isinstance(rule_id, int):
            logger.error(f"rule_id须int拒绝bool/字符串: {rule_id!r}"); return False
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()

                # 删前确认规则存在:不存在不得先删孤儿告警带副作用
                cursor.execute('SELECT id FROM risk_rules WHERE id = ?', (rule_id,))
                if cursor.fetchone() is None:
                    logger.warning(f"未找到要删除的风险规则: {rule_id}")
                    return False
                cursor.execute('DELETE FROM risk_alerts WHERE rule_id = ?', (rule_id,))
                cursor.execute('DELETE FROM risk_rules WHERE id = ?', (rule_id,))
                if cursor.rowcount != 1:
                    conn.rollback()
                    logger.warning(f"删除风险规则行数异常回滚: {rule_id} rowcount={cursor.rowcount}")
                    return False
                conn.commit()
                if True:
                    logger.info(f"风险规则已删除: {rule_id}")
                    return True
                else:
                    logger.warning(f"未找到要删除的风险规则: {rule_id}")
                    return False

        except Exception as e:
            logger.error(f"删除风险规则失败: {e}")
            return False

    def get_rule(self, rule_id: int) -> Optional[RiskRule]:
        """获取单个风险规则"""
        if isinstance(rule_id, bool) or not isinstance(rule_id, int):
            logger.error(f"rule_id须int拒绝bool/字符串: {rule_id!r}"); return None
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                self._ensure_version_column(cursor)

                cursor.execute(f"SELECT {', '.join(self._RULE_COLUMNS)} FROM risk_rules WHERE id = ?", (rule_id,))
                row = cursor.fetchone()

                if row:
                    return self._row_to_rule(row)
                return None

        except Exception as e:
            logger.error(f"获取风险规则失败: {e}")
            return None

    def get_all_rules(self, enabled_only: bool = False) -> List[RiskRule]:
        """获取所有风险规则"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                self._ensure_version_column(cursor)

                from core.bool_parsing import strict_bool as _sb_only
                _cols = ', '.join(self._RULE_COLUMNS)
                if _sb_only(enabled_only):
                    cursor.execute(f"SELECT {_cols} FROM risk_rules WHERE enabled IN (1, '1', 'true', 'True', 'TRUE') ORDER BY priority DESC, name")
                else:
                    cursor.execute(f'SELECT {_cols} FROM risk_rules ORDER BY priority DESC, name')

                rows = cursor.fetchall()
                return [self._row_to_rule(row) for row in rows]

        except Exception as e:
            # 规则库故障不得清成无规则/无告警: 上抛由 check_rules 标记
            logger.error(f"获取风险规则列表失败: {e}")
            raise

    def check_rules(self, risk_metrics: Dict[str, float]) -> List[RiskAlert]:
        """检查风险规则并生成告警"""
        alerts = []
        current_time = datetime.now()
        self.last_unknown_count = 0  # 每轮清零再计数, 不永久警告
        self.last_capped_count = 0

        try:
            enabled_rules = self.get_all_rules(enabled_only=True)

            for rule in enabled_rules:
                # 检查是否需要检查这个规则
                last_check = self._last_check_time.get(rule.id, datetime.min)
                if is_fresh_dt(last_check, rule.check_interval, now=current_time):
                    continue

                # 检查规则条件(None=指标缺失/异常未知,计数告警不冒充无告警)
                _cond = self._check_rule_condition(rule, risk_metrics)
                if _cond is None:
                    # unknown不更新成功检查时间,下轮立即重试,不进check_interval fail-open窗口
                    self.last_unknown_count = getattr(self, 'last_unknown_count', 0) + 1
                    self.__dict__.setdefault('_condition_since',{}).pop(rule.id,None)
                    logger.warning(f"风险规则 {rule.id} 指标 {rule.metric_name} 缺失/异常,未评估")
                    continue
                if not _cond:
                    self.__dict__.setdefault('_condition_since',{}).pop(rule.id,None)
                self._last_check_time[rule.id] = current_time
                if _cond and getattr(rule,'duration',0):
                    _since=self.__dict__.setdefault('_condition_since',{})
                    _first=_since.setdefault(rule.id,current_time)
                    if (current_time-_first).total_seconds() < float(rule.duration):
                        self._last_check_time.pop(rule.id,None)
                        continue
                if _cond:
                    # 检查静默期
                    if self._is_in_silence_period(rule):
                        continue

                    # 检查最大告警次数( capped显式计数,不与真无告警混同)
                    if rule.max_alerts is None or rule.trigger_count is None or rule.trigger_count >= rule.max_alerts:
                        self.last_capped_count = getattr(self, 'last_capped_count', 0) + 1
                        logger.warning(f"风险规则 {rule.id} 已达最大告警次数,本次触发被抑制(capped)")
                        continue

                    # 生成告警
                    alert = self._create_alert(rule, risk_metrics)
                    if alert is None:
                        self.last_unknown_count = getattr(self, 'last_unknown_count', 0) + 1
                        self._last_check_time.pop(rule.id, None)
                    if alert:
                        alerts.append(alert)
                        if self._save_alert_and_trigger(alert, rule):
                            pass
                        else:
                            # 迭代71: 落盘失败不消耗静默/次数,标降级待重试
                            alert.status = 'persist_failed'
                            self.last_alert_persist_error = rule.id
                            pending = self.__dict__.setdefault('_pending_alerts', [])
                            if len(pending) < 1000:
                                pending.append(alert)
                            else:
                                self.last_alert_persist_error = f'{rule.id}:pending_full'

            self.last_check_error = None
            return alerts

        except Exception as e:
            logger.error(f"检查风险规则失败: {e}")
            self.last_check_error = str(e)  # 与真无告警区分,消费者可查
            return []

    def _check_rule_condition(self, rule: RiskRule, risk_metrics: Dict[str, float]):
        """检查规则条件:True/False/None(指标缺失或异常=未知)。
        缺失默认0会让>规则永不触发、<规则恒误报。"""
        try:
            if rule.metric_name not in risk_metrics or risk_metrics[rule.metric_name] is None:
                return None
            metric_value = risk_metrics[rule.metric_name]
            threshold = rule.threshold_value
            import math as _math
            if isinstance(metric_value, bool) or isinstance(threshold, bool):
                return None
            try:
                _mv, _th = float(metric_value), float(threshold)
            except (TypeError, ValueError):
                return None
            if not (_math.isfinite(_mv) and _math.isfinite(_th)):
                return None  # NaN/Inf未评估,不冒充已查未触发
            metric_value, threshold = _mv, _th

            if rule.operator == ">":
                return metric_value > threshold
            elif rule.operator == ">=":
                return metric_value >= threshold
            elif rule.operator == "<":
                return metric_value < threshold
            elif rule.operator == "<=":
                return metric_value <= threshold
            elif rule.operator == "==":
                return abs(metric_value - threshold) < 0.001
            elif rule.operator == "!=":
                return abs(metric_value - threshold) >= 0.001

            return None  # 未知算子未评估,不冒充已查未触发

        except Exception as e:
            logger.error(f"检查规则条件失败: {e}")
            return None

    def _is_in_silence_period(self, rule: RiskRule) -> bool:
        """检查是否在静默期内"""
        if not rule.last_triggered:
            return False

        try:
            last_triggered = datetime.fromisoformat(rule.last_triggered)
            if last_triggered > datetime.now() + timedelta(minutes=5):
                return False  # 未来last_triggered不延长静默
            silence_end = last_triggered + timedelta(seconds=rule.silence_period)
            is_in_silence = datetime.now() < silence_end
            if is_in_silence:
                remaining = (silence_end - datetime.now()).total_seconds()
                logger.debug(f"规则 {rule.name} 在静默期内，剩余 {remaining:.0f} 秒")
            return is_in_silence
        except (ValueError, TypeError) as e:
            logger.error(f"解析时间失败: {e}, last_triggered={rule.last_triggered}")
            return False
        except Exception as e:
            logger.error(f"检查静默期失败: {e}")
            return False

    def _create_alert(self, rule: RiskRule, risk_metrics: Dict[str, float]) -> Optional[RiskAlert]:
        """创建告警记录"""
        try:
            _raw = risk_metrics.get(rule.metric_name)
            if isinstance(_raw, bool) or _raw is None:
                return None
            metric_value = float(_raw)
            import math as _m
            if not _m.isfinite(metric_value):
                return None

            # 生成告警消息
            message = rule.message_template or f"风险指标 {rule.metric_name} 当前值 {metric_value:.2f}{rule.threshold_unit}，{rule.operator} 阈值 {rule.threshold_value:.2f}{rule.threshold_unit}"

            # 替换消息模板中的变量
            try:
                message = message.format(
                    rule_name=rule.name,
                    metric=rule.metric_name,
                    value=f"{metric_value:.2f}{rule.threshold_unit}",
                    threshold=f"{rule.threshold_value:.2f}{rule.threshold_unit}",
                    time=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                )
            except Exception:
                message = f"风险指标 {rule.metric_name} 当前值 {metric_value:.2f}{rule.threshold_unit}，{rule.operator} 阈值 {rule.threshold_value:.2f}{rule.threshold_unit}" 

            alert = RiskAlert(
                rule_id=rule.id,
                rule_name=rule.name,
                metric_name=rule.metric_name,
                metric_value=metric_value,
                threshold_value=rule.threshold_value,
                alert_level=rule.priority,
                message=message,
                status="active",
                created_at=datetime.now().isoformat(),
                
                # 从规则复制通知配置
                email_notification=rule.email_notification,
                sms_notification=rule.sms_notification,
                desktop_notification=rule.desktop_notification,
                sound_notification=rule.sound_notification,
                webhook_notification=rule.webhook_notification,
                dingtalk_notification=rule.dingtalk_notification,
                email_recipients=rule.email_recipients,
                sms_recipients=rule.sms_recipients,
                webhook_url=rule.webhook_url,
                dingtalk_webhook_url=rule.dingtalk_webhook_url
            )

            return alert

        except Exception as e:
            logger.error(f"创建告警记录失败: {e}")
            return None

    def _save_alert(self, alert: RiskAlert) -> bool:
        """保存告警记录"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()

                cursor.execute('''
                    INSERT INTO risk_alerts (
                        rule_id, rule_name, metric_name, metric_value, threshold_value,
                        alert_level, message, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    alert.rule_id, alert.rule_name, alert.metric_name, alert.metric_value,
                    alert.threshold_value, alert.alert_level, alert.message, alert.status,
                    alert.created_at
                ))

                alert.id = cursor.lastrowid

                return True

        except Exception as e:
            logger.error(f"保存告警记录失败: {e}")
            return False

    def _save_alert_and_trigger(self, alert: RiskAlert, rule: RiskRule) -> bool:
        """告警落库与触发计数单事务:更新失败回滚告警,防超max_alerts重复告警。"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    INSERT INTO risk_alerts (
                        rule_id, rule_name, metric_name, metric_value, threshold_value,
                        alert_level, message, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (alert.rule_id, alert.rule_name, alert.metric_name, alert.metric_value,
                      alert.threshold_value, alert.alert_level, alert.message, alert.status,
                      alert.created_at))
                alert.id = cursor.lastrowid
                cursor.execute('''
                    UPDATE risk_rules SET
                        last_triggered = ?,
                        trigger_count = trigger_count + 1
                    WHERE id = ?
                ''', (datetime.now().isoformat(), rule.id))
                if cursor.rowcount != 1:
                    conn.rollback()
                    self.last_trigger_update_error = f'rule_rowcount={cursor.rowcount}'
                    return False
                conn.commit()
                return True
        except Exception as e:
            logger.error(f"告警落库/触发计数事务失败: {e}")
            self.last_trigger_update_error = str(e)
            return False

    def _update_rule_trigger_info(self, rule: RiskRule) -> bool:
        """更新规则触发信息;失败返False并记录,不吞错。"""
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    UPDATE risk_rules SET
                        last_triggered = ?,
                        trigger_count = trigger_count + 1
                    WHERE id = ?
                ''', (datetime.now().isoformat(), rule.id))
                if cursor.rowcount != 1:
                    self.last_trigger_update_error = f'rule_rowcount={cursor.rowcount}'
                    return False
                return True
        except Exception as e:
            logger.error(f"更新规则触发信息失败: {e}")
            self.last_trigger_update_error = str(e)
            return False

    def get_alerts(self, status: str = None, limit: int = 100) -> List[RiskAlert]:
        """获取告警记录"""
        if isinstance(limit,bool) or not isinstance(limit,int) or not 1<=limit<=10000:
            raise ValueError('limit须1..10000整数,LIMIT-1全量拒绝')
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()

                if status:
                    cursor.execute(
                        f"SELECT {', '.join(self._ALERT_COLUMNS)} FROM risk_alerts WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                        (status, limit)
                    )
                else:
                    cursor.execute(
                        f"SELECT {', '.join(self._ALERT_COLUMNS)} FROM risk_alerts ORDER BY created_at DESC LIMIT ?",
                        (limit,)
                    )

                rows = cursor.fetchall()
                return [self._row_to_alert(row) for row in rows]

        except Exception as e:
            logger.error(f"获取告警记录失败: {e}")
            return None  # 故障与真无告警区分

    def acknowledge_alert(self, alert_id: int) -> bool:
        """确认告警"""
        if isinstance(alert_id, bool) or not isinstance(alert_id, int):
            return False
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()

                cursor.execute('''
                    UPDATE risk_alerts SET
                        status = 'acknowledged',
                        acknowledged_at = ?
                    WHERE id = ? AND status = 'active'
                ''', (datetime.now().isoformat(), alert_id))

                return cursor.rowcount > 0

        except Exception as e:
            logger.error(f"确认告警失败: {e}")
            return False

    def resolve_alert(self, alert_id: int) -> bool:
        """解决告警"""
        if isinstance(alert_id, bool) or not isinstance(alert_id, int):
            return False
        try:
            db = UnifiedSQLiteAccess.get_instance(str(self.db_path))
            with db.get_connection() as conn:
                cursor = conn.cursor()

                cursor.execute('''
                    UPDATE risk_alerts SET
                        status = 'resolved',
                        resolved_at = ?
                    WHERE id = ? AND status IN ('active', 'acknowledged')
                ''', (datetime.now().isoformat(), alert_id))

                return cursor.rowcount > 0

        except Exception as e:
            logger.error(f"解决告警失败: {e}")
            return False

    @staticmethod
    def _row_dict(row, columns):
        """按列名映射:dict/sqlite Row 用键名, tuple 按显式 SELECT
        列序;旧 schema 迁移追加表尾不得固定下标错位。"""
        if isinstance(row, dict):
            return dict(row)
        keys = getattr(row, 'keys', None)
        if callable(keys):
            try:
                return {k: row[k] for k in keys()}
            except Exception:
                pass
        return {c: (row[i] if len(row) > i else None)
                for i, c in enumerate(columns)}

    def _row_to_rule(self, row) -> RiskRule:
        """将数据库行转换为RiskRule对象(按列名,不按物理列序)"""
        from core.bool_parsing import strict_bool as _sb
        d = self._row_dict(row, self._RULE_COLUMNS)
        def _g(k, default=None):
            v = d.get(k, default)
            return default if v is None and default is not None else v
        _tc = d.get('trigger_count')
        return RiskRule(
            id=d.get('id'), name=_g('name', ''), rule_type=_g('rule_type', ''),
            priority=_g('priority', ''), enabled=_sb(d.get('enabled')),
            description=_g('description', ''), metric_name=_g('metric_name', ''),
            operator=_g('operator', ''), threshold_value=d.get('threshold_value'),
            threshold_unit=_g('threshold_unit', ''), duration=d.get('duration'),
            check_interval=d.get('check_interval'),
            silence_period=d.get('silence_period'), max_alerts=d.get('max_alerts'),
            email_notification=_sb(d.get('email_notification')),
            sms_notification=_sb(d.get('sms_notification')),
            desktop_notification=_sb(d.get('desktop_notification')),
            sound_notification=_sb(d.get('sound_notification')),
            webhook_notification=_sb(d.get('webhook_notification')),
            dingtalk_notification=_sb(d.get('dingtalk_notification')),
            message_template=_g('message_template', '') or '',
            email_recipients=_g('email_recipients', '') or '',
            sms_recipients=_g('sms_recipients', '') or '',
            webhook_url=_g('webhook_url', '') or '',
            dingtalk_webhook_url=_g('dingtalk_webhook_url', '') or '',
            created_at=_g('created_at', '') or '',
            updated_at=_g('updated_at', '') or '',
            last_triggered=_g('last_triggered', '') or '',
            trigger_count=(int(_tc) if isinstance(_tc, int)
                           and not isinstance(_tc, bool) and _tc >= 0
                           else (0 if _tc is None else None)),
            # 坏计数=None未知,capped抑制不冒充0
            version=(d.get('version') if isinstance(d.get('version'), int)
                     and not isinstance(d.get('version'), bool)
                     and d.get('version') >= 1 else 1)
        )

    def _row_to_alert(self, row) -> RiskAlert:
        """将数据库行转换为RiskAlert对象(按列名)"""
        d = self._row_dict(row, self._ALERT_COLUMNS)
        return RiskAlert(
            id=d.get('id'), rule_id=d.get('rule_id'),
            rule_name=d.get('rule_name') or '', metric_name=d.get('metric_name') or '',
            metric_value=d.get('metric_value'),
            threshold_value=d.get('threshold_value'),
            alert_level=d.get('alert_level') or '',
            message=d.get('message') or '', status=d.get('status') or '',
            created_at=d.get('created_at') or '',
            acknowledged_at=d.get('acknowledged_at') or '',
            resolved_at=d.get('resolved_at') or ''
        )

# 全局实例
_risk_rule_manager = None

def get_risk_rule_manager() -> RiskRuleManager:
    """获取风险规则管理器实例"""
    global _risk_rule_manager
    if _risk_rule_manager is None:
        _risk_rule_manager = RiskRuleManager()
    return _risk_rule_manager
