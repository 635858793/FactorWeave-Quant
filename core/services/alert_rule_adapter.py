# -*- coding: utf-8 -*-
"""告警规则适配层：GUI dict -> DB AlertRule -> 引擎 AlertRule。

此前 AlertRuleDialog 只 emit dict、无人消费（菜单零入口、规则建不了）。
本模块把三段接起来：对话框 dict 适配为 db.models 的 AlertRule 落库，
再经 AlertRuleEngine.reload_rules_sync 热加载进引擎评估。
"""
from typing import Any, Dict, List, Optional

from loguru import logger


def dict_to_db_rule(data: Dict[str, Any]):
    """对话框 dict（扁平+嵌套 conditions/notifications 两种形态）-> DB AlertRule"""
    from db.models.alert_config_models import AlertRule as DbAlertRule

    cond = data.get("conditions") or {}
    notif = data.get("notifications") or {}

    def pick(*keys, default=None):
        for src in (data, cond, notif):
            for k in keys:
                if src.get(k) not in (None, ""):
                    return src[k]
        return default

    def _strict_bool(v, default=False):
        if v is None:
            return default
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes", "on")
        if isinstance(v, (int, float)):
            return v == 1
        return default

    def _finite_float(v, default=0.0):
        import math
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"阈值非法: {v!r}")
        if not math.isfinite(f):
            raise ValueError(f"阈值非有限: {v!r}")
        return f

    if data.get("id") and pick("enabled") is None:
        raise ValueError("编辑已有告警规则缺失enabled,拒绝默认启用复活")
    name = str(pick("name", default="") or "").strip()
    if not name:
        raise ValueError("告警规则名称不能为空")
    return DbAlertRule(
        id=data.get("id") or None,
        name=name,
        rule_type=pick("rule_type", "type", default="系统资源"),
        priority=pick("priority", default="中"),
        enabled=_strict_bool(pick("enabled", default=True)),
        description=pick("description", default="") or "",
        metric_name=pick("metric_name", "metric_type", default="") or "",
        operator=pick("operator", default=">"),
        threshold_value=_finite_float(pick("threshold_value", default=0)),
        threshold_unit=pick("threshold_unit", default="%"),
        duration=int(pick("duration", default=60) or 60),
        check_interval=int(pick("check_interval", default=60) or 60),
        silence_period=int(pick("silence_period", default=300) or 300),
        max_alerts=int(pick("max_alerts", default=10) or 10),
        email_notification=_strict_bool(pick("email_notification", "email_notify", default=False)),
        sms_notification=_strict_bool(pick("sms_notification", "sms_notify", default=False)),
        webhook_notification=_strict_bool(pick("webhook_notification", "webhook_notify", default=False)),
        dingtalk_notification=_strict_bool(pick("dingtalk_notification", "dingtalk_notify", default=False)),
        desktop_notification=_strict_bool(pick("desktop_notification", "desktop_notify", default=True)),
        sound_notification=_strict_bool(pick("sound_notification", "sound_notify", default=False)),
        email_recipients=pick("email_recipients", default="") or "",
        sms_recipients=pick("sms_recipients", default="") or "",
        webhook_url=pick("webhook_url", default="") or "",
        dingtalk_webhook_url=pick("dingtalk_webhook_url", default="") or "",
        message_template=pick("message_template", default="") or "",
    )


def db_rule_to_dict(rule) -> Dict[str, Any]:
    """DB AlertRule -> 对话框可回填的 dict"""
    from dataclasses import asdict
    return asdict(rule)


def _get_db(db_path: Optional[str] = None):
    from db.models.alert_config_models import AlertConfigDatabase, get_alert_config_database
    return AlertConfigDatabase(db_path) if db_path else get_alert_config_database()


def reload_engine_from_db(db=None, engine=None) -> int:
    """把 DB 全部规则热加载进引擎，返回规则数"""
    from core.services.alert_rule_engine import get_alert_rule_engine
    db = db or _get_db()
    engine = engine or get_alert_rule_engine()
    rules = db.load_alert_rules()
    engine.reload_rules_sync(rules)
    return len(rules)


def save_rule_dict_status(data: Dict[str, Any], db_path: Optional[str] = None,
                          engine=None, reload_engine: bool = True) -> Dict[str, Any]:
    """保存规则并区分落库/热加载生效;热加载失败applied=False不报生效"""
    db = _get_db(db_path)
    rule = dict_to_db_rule(data)
    rule_id = db.save_alert_rule(rule)
    if rule_id is None:
        logger.error(f"告警规则落库失败: {rule.name}")
        return {"id": None, "saved": False, "applied": False, "error": "落库失败"}
    if reload_engine:
        try:
            reload_engine_from_db(db, engine)
        except Exception as e:
            logger.error(f"告警规则已落库但引擎热加载失败: {e}")
            return {"id": rule_id, "saved": True, "applied": False, "error": str(e)}
    logger.info(f"告警规则已保存并生效: {rule.name} (id={rule_id})")
    return {"id": rule_id, "saved": True, "applied": True, "error": None}


def save_rule_dict(data: Dict[str, Any], db_path: Optional[str] = None,
                   engine=None, reload_engine: bool = True) -> Optional[int]:
    return save_rule_dict_status(data, db_path, engine, reload_engine)["id"]


def list_rule_dicts(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    db = _get_db(db_path)
    return [db_rule_to_dict(r) for r in db.load_alert_rules()]


def delete_rule_status(rule_id: int, db_path: Optional[str] = None, engine=None) -> Dict[str, Any]:
    """删除规则;热加载失败时引擎仍可能触发,applied=False明示"""
    db = _get_db(db_path)
    ok = db.delete_alert_rule(int(rule_id))
    if not ok:
        return {"deleted": False, "applied": False, "error": "删除失败"}
    try:
        reload_engine_from_db(db, engine)
    except Exception as e:
        logger.error(f"告警规则已删除但引擎热加载失败,引擎可能继续触发: {e}")
        return {"deleted": True, "applied": False, "error": str(e)}
    return {"deleted": True, "applied": True, "error": None}


def delete_rule(rule_id: int, db_path: Optional[str] = None, engine=None) -> bool:
    st = delete_rule_status(rule_id, db_path, engine)
    return bool(st["deleted"] and st["applied"])
