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
        # 别名/嵌套冲突互核:多处给不同值报错,不取首值静默丢弃
        _vals = []
        for src in (data, cond, notif):
            if not isinstance(src, dict):
                raise ValueError("告警规则conditions/notifications须为dict")
            for k in keys:
                if src.get(k) not in (None, ""):
                    _vals.append(src[k])
        if not _vals:
            return default
        if any(v != _vals[0] for v in _vals[1:]):
            raise ValueError(f"告警规则别名冲突 {keys}: {_vals!r}")
        return _vals[0]

    def _strict_bool(v, default=False):
        if v is None:
            return default
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            _s = v.strip().lower()
            if _s in ("true", "1", "yes", "on"):
                return True
            if _s in ("false", "0", "no", "off"):
                return False
            raise ValueError(f"bool字段非法: {v!r}")
        if isinstance(v, (int, float)):
            if v == 1:
                return True
            if v == 0:
                return False
            raise ValueError(f"bool字段非法: {v!r}")
        raise ValueError(f"bool字段非法: {v!r}")

    def _finite_float(v, default=0.0):
        import math
        if isinstance(v, bool):
            raise ValueError(f"阈值bool拒绝冒充数值: {v!r}")
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"阈值非法: {v!r}")
        if not math.isfinite(f):
            raise ValueError(f"阈值非有限: {v!r}")
        return f

    def _pos_int(v, name, allow_zero=False):
        if isinstance(v, bool):
            raise ValueError(f"{name} bool拒绝")
        try:
            _f = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{name}非法: {v!r}")
        import math as _m
        if not _m.isfinite(_f) or _f != int(_f) or _f < 0 or (_f == 0 and not allow_zero):
            raise ValueError(f"{name}须{'非负' if allow_zero else '正'}整数: {v!r}")
        return int(_f)

    _op = pick("operator", default=">")
    if _op not in (">", ">=", "<", "<=", "==", "!="):
        raise ValueError(f"未知告警operator落库前拒绝: {_op!r}")
    if _strict_bool(pick("sms_notification", "sms_notify", default=False)):
        raise ValueError("短信告警渠道未接入,拒绝保存后以LOG冒充短信通知")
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
        operator=_op,
        threshold_value=_finite_float(pick("threshold_value", default=0)),
        threshold_unit=pick("threshold_unit", default="%"),
        duration=_pos_int(pick("duration", default=60), "duration", allow_zero=False),
        check_interval=_pos_int(pick("check_interval", default=60), "check_interval", allow_zero=False),
        silence_period=_pos_int(pick("silence_period", default=300), "silence_period", allow_zero=True),
        max_alerts=_pos_int(pick("max_alerts", default=10), "max_alerts", allow_zero=False),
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


def reload_engine_from_db(db=None, engine=None) -> Dict[str, Any]:
    """把 DB 全部规则热加载进引擎，返回引擎逐条回执(不再只报条数)。"""
    from core.services.alert_rule_engine import get_alert_rule_engine
    db = db or _get_db()
    engine = engine or get_alert_rule_engine()
    rules = db.load_alert_rules()
    _receipt = engine.reload_rules_sync(rules)
    if not isinstance(_receipt, dict) or 'applied_ids' not in _receipt:
        raise RuntimeError(f"告警引擎热加载回执形态非法: {_receipt!r}")
    _receipt = dict(_receipt); _receipt['total_rules'] = len(rules)
    return _receipt


def _engine_has(engine, rule_id) -> bool:
    _rules = getattr(engine, '_rules', None)
    return isinstance(_rules, dict) and str(rule_id) in _rules


def save_rule_dict_status(data: Dict[str, Any], db_path: Optional[str] = None,
                          engine=None, reload_engine: bool = True) -> Dict[str, Any]:
    """保存规则并区分落库/热加载生效;核对规则id真在引擎才报applied。"""
    from core.services.alert_rule_engine import get_alert_rule_engine
    db = _get_db(db_path)
    rule = dict_to_db_rule(data)
    rule_id = db.save_alert_rule(rule)
    if rule_id is None or isinstance(rule_id, bool) or not isinstance(rule_id, int) or rule_id <= 0:
        logger.error(f"告警规则落库失败: {rule.name}")
        return {"id": None, "saved": False, "applied": False, "error": "落库失败"}
    if reload_engine:
        engine = engine or get_alert_rule_engine()
        try:
            _receipt = reload_engine_from_db(db, engine)
        except Exception as e:
            logger.error(f"告警规则已落库但引擎热加载失败: {e}")
            return {"id": rule_id, "saved": True, "applied": False, "error": str(e)}
        _applied = str(rule_id) in (_receipt.get('applied_ids') or []) and _engine_has(engine, rule_id)
        _failed = _receipt.get('failed') or []
        if not _applied:
            _err = next((f.get('error') for f in _failed
                         if str(f.get('id')) == str(rule_id)), '规则未进入引擎')
            logger.error(f"告警规则已落库但未生效 id={rule_id}: {_err}")
            return {"id": rule_id, "saved": True, "applied": False,
                    "degraded": True, "failed_rules": _failed, "error": _err}
        if _failed:
            return {"id": rule_id, "saved": True, "applied": True,
                    "degraded": True, "failed_rules": _failed,
                    "error": f"本规则已生效,但{len(_failed)}条其他规则热加载失败"}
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
    from core.bool_parsing import receipt_ok
    ok = db.delete_alert_rule(int(rule_id))
    if not receipt_ok(ok):
        return {"deleted": False, "applied": False, "error": "删除失败"}
    from core.services.alert_rule_engine import get_alert_rule_engine
    engine = engine or get_alert_rule_engine()
    try:
        _receipt = reload_engine_from_db(db, engine)
    except Exception as e:
        logger.error(f"告警规则已删除但引擎热加载失败,引擎可能继续触发: {e}")
        return {"deleted": True, "applied": False, "error": str(e)}
    if _engine_has(engine, rule_id):
        return {"deleted": True, "applied": False, "degraded": True,
                "error": "规则仍在引擎中,删除未生效"}
    _failed = _receipt.get('failed') or []
    return {"deleted": True, "applied": True, "degraded": bool(_failed),
            "failed_rules": _failed, "error": None}


def delete_rule(rule_id: int, db_path: Optional[str] = None, engine=None) -> bool:
    st = delete_rule_status(rule_id, db_path, engine)
    return bool(st["deleted"] and st["applied"])
