"""
R237-D P2 业务监控 ORPHAN_PUB 治理 - 14 个 P2 事件集中订阅方 (2026-07-30)

> **任务**: 治理 14 项 P2 业务监控 ORPHAN_PUB 字符串事件 (R235-A §2.2 P2 候选)
> **强约束**: R8 §8.1 8 铁律 + R85 §10 假修复鉴别 4 步法 + R104 §12 5 铁律
>           + R222 3 层 ORPHAN 治理 (业务方 + 启动期 + fallback) + R231 §13 4 铁律
> **模板**: R236-D P0 治理 + R142 P0-4 集中订阅注册表 + R203-A 字符串字面量集中订阅块
>
> **业务场景**:
> - 14 P2 业务监控事件 (账户/持仓/资金/批量订单/订单告警/订单持久化)
> - 5 项 P2 候选实际有 GUI 订阅 (account_created/updated/deleted/position_created/fund_updated) → 已排除
> - 1 项已 R195-B 订阅 (order_save_failed) → 排除
> - 实际 P2 ORPHAN_PUB 数量: 14 项 (R237 R+1 round 4 源验证 100% 命中)
>
> **R222 3 层架构**:
> 1. **业务方** (本模块): R237P2EventHandlers._SUBSCRIPTION_REGISTRY + subscribe_all()
> 2. **启动期** (event_coordinator.py): 集中订阅块 `_subscribe_p2_events()`
> 3. **fallback 端**: OrphanMonitor (R189-H) 启动期 scan() 检测 ORPHAN 链路
"""

from loguru import logger
from typing import Any, Dict, List, Optional, Tuple, Callable
from core.events import EventBus, get_event_bus


# ==============================================================================
# 14 P2 ORPHAN_PUB 事件清单 (R235-A §2.2 + R237 R+1 round 4 源验证识别)
# ==============================================================================

# 集中订阅注册表 (R142 P0-4 模板 + R203-A 字符串字面量集中订阅块)
_SUBSCRIPTION_REGISTRY: Dict[str, str] = {
    # 账户生命周期 (4 项, 排除 account_created/updated/deleted 已有 GUI 订阅)
    "account_saved":            "_handle_account_saved",
    "accounts_saved":           "_handle_accounts_saved",
    "accounts_refreshed":       "_handle_accounts_refreshed",
    "account_status_changed":   "_handle_account_status_changed",

    # 持仓/资金生命周期 (5 项, 排除 position_created/fund_updated 已有 GUI 订阅)
    "position_deleted":         "_handle_position_deleted",
    "position_saved":           "_handle_position_saved",
    "fund_info_saved":          "_handle_fund_info_saved",
    "cash_frozen":              "_handle_cash_frozen",
    "cash_unfrozen":            "_handle_cash_unfrozen",

    # 批量订单/告警 (4 项)
    "batch_orders_created":     "_handle_batch_orders_created",
    "batch_orders_cancelled":   "_handle_batch_orders_cancelled",
    "all_active_orders_cancelled": "_handle_all_active_orders_cancelled",
    "order_alert":              "_handle_order_alert",

    # 订单持久化 (1 项)
    "order_saved":              "_handle_order_saved",
}


class R237P2EventHandlers:
    """
    R237 P2 业务监控 ORPHAN_PUB 治理 - 14 个 P2 事件 handler 集中类

    职责: 接收 14 项 P2 业务监控事件, 记录审计日志 + 推 UI 状态栏

    强约束:
    - R8 §8.1 #7 持久化失败仅 warning 不抛
    - R51 §7.1 #5 严禁静默, logger 必须 exc_info=True
    - R231 §13.4 class_name 限定 (本类所有 _handle_xxx 方法均归 R237P2EventHandlers 类)
    """

    def __init__(self, main_window_coordinator: Any = None):
        """
        初始化 R237P2EventHandlers.

        Args:
            main_window_coordinator: 主窗口协调器 (可选, 用于 UI 状态栏推送)
        """
        self._main_window_coordinator = main_window_coordinator
        self._disposed = False
        logger.info(f"R237P2EventHandlers 初始化完成 (14 个 P2 handler)")

    # ==========================================================================
    # 账户生命周期 (4 项)
    # ==========================================================================

    def _handle_account_saved(self, event) -> None:
        """P2-01: account_saved - 账户持久化"""
        try:
            _p = self._payload(event)
            account_id = (_p or {}).get("account_id", "")
            if self._event_failed(_p) or not self._valid_id(account_id):
                self._fail_status("账户保存", _p); return
            logger.info(f"[R237P2] 账户持久化: account_id={account_id}")
            self._push_status("info", f"账户已保存: {account_id}")
        except Exception as e:
            logger.error(f"[R237P2] _handle_account_saved 失败: {e}", exc_info=True)

    def _handle_accounts_saved(self, event) -> None:
        """P2-02: accounts_saved - 账户批量保存"""
        try:
            _p = self._payload(event)
            _state, _c, _why = self._reconcile_counts(
                _p, 'total', ('success', 'failed', 'pending', 'unknown'),
                required=('success',))
            if _state == 'empty':
                self._push_status("warning", "账户批量保存为空集:无账户保存")
                logger.warning(f"[R237P2] 账户批量保存空集: {_p!r}"); return
            if _state != 'ok':
                self._push_status("error",
                    f"账户批量保存未完成/未知({_why}): 成功{_c.get('success')} "
                    f"失败{_c.get('failed')} 待确认{_c.get('pending')} "
                    f"未知{_c.get('unknown')}/总{_c.get('total')},请核查")
                logger.error(f"[R237P2] 账户批量保存未对账: {_why} {_p!r}"); return
            logger.info(f"[R237P2] 账户批量保存: total={_c['total']}")
            self._push_status("info", f"已保存 {_c['total']} 个账户")
        except Exception as e:
            logger.error(f"[R237P2] _handle_accounts_saved 失败: {e}", exc_info=True)

    def _handle_accounts_refreshed(self, event) -> None:
        """P2-03: accounts_refreshed - 账户列表重载"""
        try:
            _p = self._payload(event)
            count = (_p or {}).get("count")
            if not isinstance(_p, dict) or not _p or self._event_failed(_p) \
                    or not self._valid_count(count):
                self._push_status("error", "账户列表重载未完成/未知:计数无效,请核查")
                logger.error(f"[R237P2] 账户列表重载未确认: {_p!r}"); return
            if count == 0:
                self._push_status("warning", "账户列表重载为空集:0个账户,请核查")
                logger.warning("[R237P2] 账户列表重载空集"); return
            logger.info(f"[R237P2] 账户列表重载: count={count}")
            self._push_status("info", f"已重载 {count} 个账户")
        except Exception as e:
            logger.error(f"[R237P2] _handle_accounts_refreshed 失败: {e}", exc_info=True)

    def _handle_account_status_changed(self, event) -> None:
        """P2-04: account_status_changed - 账户状态变化"""
        try:
            _p = self._payload(event)
            account_id = (_p or {}).get("account_id", "")
            old_status = (_p or {}).get("old_status", "")
            new_status = (_p or {}).get("new_status", "")
            if self._event_failed(_p) or not self._valid_id(account_id) \
                    or not str(new_status).strip():
                self._fail_status("账户状态变化", _p); return
            logger.warning(f"[R237P2] 账户状态变化: {account_id} {old_status} → {new_status}")
            self._push_status("warning", f"账户 {account_id} 状态: {old_status} → {new_status}")
        except Exception as e:
            logger.error(f"[R237P2] _handle_account_status_changed 失败: {e}", exc_info=True)

    # ==========================================================================
    # 持仓/资金生命周期 (5 项)
    # ==========================================================================

    def _handle_position_deleted(self, event) -> None:
        """P2-05: position_deleted - 持仓删除"""
        try:
            _p = self._payload(event)
            position_id = (_p or {}).get("position_id", "")
            if self._event_failed(_p) or not self._valid_id(position_id):
                self._fail_status("持仓删除", _p); return
            logger.info(f"[R237P2] 持仓删除: position_id={position_id}")
            self._push_status("warning", f"持仓已删除: {position_id}")
        except Exception as e:
            logger.error(f"[R237P2] _handle_position_deleted 失败: {e}", exc_info=True)

    def _handle_position_saved(self, event) -> None:
        """P2-06: position_saved - 持仓持久化"""
        try:
            _p = self._payload(event)
            position_id = (_p or {}).get("position_id", "")
            if self._event_failed(_p) or not self._valid_id(position_id):
                logger.error(f"[R237P2] 持仓保存事件失败/身份无效: {_p!r}"); return
            logger.info(f"[R237P2] 持仓持久化: position_id={position_id}")
            # 不推 UI (持久化是后台操作, 不打扰用户)
        except Exception as e:
            logger.error(f"[R237P2] _handle_position_saved 失败: {e}", exc_info=True)

    def _handle_fund_info_saved(self, event) -> None:
        """P2-07: fund_info_saved - 资金信息保存"""
        try:
            _p = self._payload(event)
            account_id = (_p or {}).get("account_id", "")
            if self._event_failed(_p) or not self._valid_id(account_id):
                logger.error(f"[R237P2] 资金保存事件失败/身份无效: {_p!r}"); return
            logger.info(f"[R237P2] 资金信息保存: account_id={account_id}")
            # 不推 UI (后台操作)
        except Exception as e:
            logger.error(f"[R237P2] _handle_fund_info_saved 失败: {e}", exc_info=True)

    def _handle_cash_frozen(self, event) -> None:
        """P2-08: cash_frozen - 资金冻结"""
        try:
            _p = self._payload(event)
            account_id = (_p or {}).get("account_id", "")
            amount = (_p or {}).get("amount")
            if self._event_failed(_p) or not self._valid_id(account_id) \
                    or not self._valid_amount(amount):
                self._fail_status("资金冻结", _p); return
            logger.warning(f"[R237P2] 资金冻结: account_id={account_id} amount={amount}")
            self._push_status("warning", f"资金已冻结: {account_id} 金额 {amount}")
        except Exception as e:
            logger.error(f"[R237P2] _handle_cash_frozen 失败: {e}", exc_info=True)

    def _handle_cash_unfrozen(self, event) -> None:
        """P2-09: cash_unfrozen - 资金解冻"""
        try:
            _p = self._payload(event)
            account_id = (_p or {}).get("account_id", "")
            amount = (_p or {}).get("amount")
            if self._event_failed(_p) or not self._valid_id(account_id) \
                    or not self._valid_amount(amount):
                self._fail_status("资金解冻", _p); return
            logger.info(f"[R237P2] 资金解冻: account_id={account_id} amount={amount}")
            self._push_status("info", f"资金已解冻: {account_id} 金额 {amount}")
        except Exception as e:
            logger.error(f"[R237P2] _handle_cash_unfrozen 失败: {e}", exc_info=True)

    # ==========================================================================
    # 批量订单/告警 (4 项)
    # ==========================================================================

    def _handle_batch_orders_created(self, event) -> None:
        """P2-10: batch_orders_created - 批量下单"""
        try:
            _p = self._payload(event)
            _state, _c, _why = self._reconcile_counts(
                _p, 'total', ('success', 'failed', 'pending', 'unknown'),
                required=('success', 'failed'))
            if _state == 'empty':
                self._push_status("warning", "批量下单为空集:无订单提交")
                logger.warning(f"[R237P2] 批量下单空集: {_p!r}"); return
            if _state != 'ok':
                self._push_status("error",
                    f"批量下单未完成/未知({_why}): 成功{_c.get('success')} "
                    f"失败{_c.get('failed')} 待确认{_c.get('pending')} "
                    f"未知{_c.get('unknown')}/总{_c.get('total')},请核查")
                logger.error(f"[R237P2] 批量下单未对账: {_why} {_p!r}"); return
            logger.info(f"[R237P2] 批量下单完成: {_c['success']}/{_c['total']}")
            self._push_status("info", f"批量下单已完成: 成功{_c['success']}/{_c['total']}")
        except Exception as e:
            logger.error(f"[R237P2] _handle_batch_orders_created 失败: {e}", exc_info=True)

    def _handle_batch_orders_cancelled(self, event) -> None:
        """P2-11: batch_orders_cancelled - 批量撤单"""
        try:
            _p = self._payload(event)
            _count = (_p or {}).get('count')
            _ids = (_p or {}).get('order_ids')
            _ids_ok = (isinstance(_ids, (list, tuple))
                       and all(self._valid_id(_i) for _i in _ids)
                       and len(set(_ids)) == len(_ids))
            if not isinstance(_p, dict) or not _p \
                    or not self._valid_count(_count) or not _ids_ok \
                    or len(_ids) != _count:
                self._push_status("error",
                    "批量撤单未完成/未知:count与order_ids不对账,请核查")
                logger.error(f"[R237P2] 批量撤单未对账: {_p!r}"); return
            # 附带 total/failed/pending/unknown 时一并对账
            if any(_k in _p for _k in ('total', 'failed', 'pending', 'unknown')):
                _p2 = dict(_p); _p2.setdefault('success', _count)
                _state, _c, _why = self._reconcile_counts(
                    _p2, 'total', ('success', 'failed', 'pending', 'unknown'),
                    required=('success',))
                if _state != 'ok':
                    self._push_status("error",
                        f"批量撤单未完成/未知({_why}): 已撤{_count} "
                        f"失败{_c.get('failed')} 待确认{_c.get('pending')} "
                        f"未知{_c.get('unknown')}/总{_c.get('total')},请核查")
                    logger.error(f"[R237P2] 批量撤单未对账: {_why} {_p!r}"); return
            elif self._event_failed(_p):
                self._push_status("error", "批量撤单未完成/未知:失败标记,请核查")
                logger.error(f"[R237P2] 批量撤单失败标记: {_p!r}"); return
            if _count == 0:
                self._push_status("warning", "批量撤单为空集:无订单撤销")
                logger.warning("[R237P2] 批量撤单空集"); return
            logger.info(f"[R237P2] 批量撤单完成: {_count}")
            self._push_status("warning", f"批量撤单已完成: {_count}单")
        except Exception as e:
            logger.error(f"[R237P2] _handle_batch_orders_cancelled 失败: {e}", exc_info=True)

    def _handle_all_active_orders_cancelled(self, event) -> None:
        """P2-12: all_active_orders_cancelled - 紧急平仓"""
        try:
            _p = self._payload(event)
            _state, _c, _why = self._reconcile_counts(
                _p, 'total', ('cancelled', 'failed', 'pending', 'unknown'),
                required=('cancelled',))
            if _state == 'empty':
                self._push_status("warning",
                    "紧急撤单:无活跃订单(空集,未撤任何订单)")
                logger.warning("[R237P2] 紧急撤单空集:无活跃订单"); return
            if _state != 'ok':
                self._push_status("error",
                    f"紧急撤单未全部确认/未知({_why}): 已撤{_c.get('cancelled')} "
                    f"失败{_c.get('failed')} 待确认{_c.get('pending')} "
                    f"未知{_c.get('unknown')}/总{_c.get('total')},请立即核查")
                logger.error(f"[R237P2] 紧急撤单未全确认: {_why} {_p!r}"); return
            logger.error(f"[R237P2] 紧急平仓: 所有活跃订单已撤单 {_c['cancelled']}/{_c['total']}")
            self._push_status("error",
                f"紧急平仓: 所有活跃订单已撤单({_c['cancelled']}/{_c['total']})")
        except Exception as e:
            logger.error(f"[R237P2] _handle_all_active_orders_cancelled 失败: {e}", exc_info=True)

    def _handle_order_alert(self, event) -> None:
        """P2-13: order_alert - 订单告警"""
        try:
            _p = self._payload(event) or {}
            alert_type = _p.get("alert_type", "")
            message = _p.get("message", "")
            level = str(_p.get("level", "warning")).strip().lower()
            if level not in ('info', 'warning', 'error', 'critical'):
                level = 'warning'
            if _p.get('_identity_conflict') or not str(message).strip():
                self._fail_status("订单告警", _p); return
            logger.warning(f"[R237P2] 订单告警: type={alert_type} message={message}")
            self._push_status(level, f"订单告警: {message}")
        except Exception as e:
            logger.error(f"[R237P2] _handle_order_alert 失败: {e}", exc_info=True)

    # ==========================================================================
    # 订单持久化 (1 项)
    # ==========================================================================

    def _handle_order_saved(self, event) -> None:
        """P2-14: order_saved - 订单持久化"""
        try:
            _p = self._payload(event)
            order_id = (_p or {}).get("order_id", "")
            if self._event_failed(_p) or not self._valid_id(order_id):
                logger.error(f"[R237P2] 订单保存事件失败/身份无效: {_p!r}"); return
            logger.info(f"[R237P2] 订单持久化: order_id={order_id}")
            # 不推 UI (后台操作)
        except Exception as e:
            logger.error(f"[R237P2] _handle_order_saved 失败: {e}", exc_info=True)

    # ==========================================================================
    # 辅助方法
    # ==========================================================================

    # ---- 校验辅助:失败事件不得推成功措辞 ----
    def _payload(self, event):
        """合并 dict/.data/属性三源;同字段多源冲突标 _identity_conflict,
        不静默取 data。返回 dict 或 None(事件形态无效)。"""
        if event is None:
            return None
        sources = []
        if isinstance(event, dict):
            sources.append(event)
        else:
            _data = getattr(event, 'data', None)
            if isinstance(_data, dict):
                sources.append(_data)
            _attrs = {k: getattr(event, k) for k in
                      ('account_id', 'position_id', 'order_id', 'total',
                       'count', 'success', 'failed', 'cancelled', 'amount',
                       'error', 'errors', 'status', 'ok', 'degraded',
                       'partial', 'old_status', 'new_status', 'level',
                       'message', 'alert_type', 'available_balance',
                       'frozen_balance', 'order_ids', 'pending', 'unknown')
                      if hasattr(event, k)}
            if _attrs:
                sources.append(_attrs)
            if not sources:
                return None
        merged = {}
        for src in sources:
            for k, v in src.items():
                if k in merged and merged[k] != v:
                    merged['_identity_conflict'] = k
                elif k not in merged:
                    merged[k] = v
        return merged

    def _reconcile_counts(self, payload, total_key, part_keys, required=()):
        """批量计数对账:空载荷/非整数计数/缺必填计数=未知;
        success+failed+pending+unknown!=total、pending/unknown>0、
        failed>0、失败标记=未完成;total=0=空集。返回(state,counts,why),
        state∈ok/empty/incomplete/unknown,仅 ok 可推成功措辞。"""
        _counts = {total_key: None}
        for _k in part_keys:
            _counts[_k] = None
        if not isinstance(payload, dict) or not payload:
            return 'unknown', _counts, '空载荷'
        if payload.get('_identity_conflict'):
            return 'unknown', _counts, '身份冲突'
        _aliases = {'total': ('total', 'total_count'),
                    'success': ('success', 'success_count'),
                    'failed': ('failed', 'failed_count'),
                    'pending': ('pending', 'pending_count'),
                    'unknown': ('unknown', 'unknown_count'),
                    'cancelled': ('cancelled', 'cancelled_count')}
        for _k in (total_key,) + tuple(part_keys):
            _vals = [payload[_a] for _a in _aliases.get(_k, (_k,))
                     if _a in payload and payload[_a] is not None]
            if not _vals:
                if _k == total_key or _k in required:
                    return 'unknown', _counts, f'缺计数{_k}'
                _counts[_k] = 0
                continue
            if any(not self._valid_count(_v) for _v in _vals):
                return 'unknown', _counts, f'非整数计数{_k}={_vals!r}'
            if len(set(_vals)) > 1:
                return 'unknown', _counts, f'计数别名冲突{_k}={_vals!r}'
            _counts[_k] = _vals[0]
        _total = _counts[total_key]
        _parts_sum = sum(_counts[_k] for _k in part_keys)
        if _parts_sum != _total:
            return 'incomplete', _counts, '计数不对账'
        if _counts.get('pending', 0) > 0 or _counts.get('unknown', 0) > 0:
            return 'incomplete', _counts, '待确认'
        if _counts.get('failed', 0) > 0:
            return 'incomplete', _counts, '部分失败'
        if self._event_failed(payload):
            return 'incomplete', _counts, '失败标记'
        if _total == 0:
            return 'empty', _counts, '空集'
        return 'ok', _counts, ''

    @staticmethod
    def _event_failed(payload) -> bool:
        """成功标记互核:身份冲突/error/degraded/partial/status失败/
        success|ok 为假或计数语境 success<total、failed>0 均失败。"""
        if not isinstance(payload, dict) or payload.get('_identity_conflict'):
            return True
        from core.bool_parsing import _negative_marker_bad as _nmb, strict_bool as _sb
        for _k in ('error', 'errors', 'error_code', 'failed_reason'):
            if _k in payload and _nmb(payload.get(_k)):
                return True
        for _k in ('degraded', 'partial', 'stale'):
            if _k in payload and payload.get(_k) is not None \
                    and _nmb(payload.get(_k)):
                return True
        _status = payload.get('status')
        if _status is not None:
            _sv = str(getattr(_status, 'value', _status)).strip().lower()
            if _sv not in ('ok', 'success', 'succeeded', 'done', 'completed',
                           'active', 'saved', 'deleted', 'cancelled',
                           'created', 'updated', 'refreshed', 'frozen',
                           'unfrozen', 'submitted'):
                return True
        for _k in ('success', 'ok'):
            if _k in payload:
                _v = payload[_k]
                if isinstance(_v, bool):
                    if not _v:
                        return True
                elif isinstance(_v, int):
                    # 计数语境:success 计数须与 total 勾稽
                    _total = payload.get('total')
                    if _v < 0 or (isinstance(_total, int)
                                  and not isinstance(_total, bool)
                                  and _v < _total):
                        return True
                elif not _sb(_v):
                    return True
        _failed = payload.get('failed')
        if isinstance(_failed, int) and not isinstance(_failed, bool) \
                and _failed > 0:
            return True
        if _failed is True:
            return True
        return False

    @staticmethod
    def _valid_id(v) -> bool:
        return isinstance(v, str) and bool(v.strip()) \
            and not any(c.isspace() for c in v.strip())

    @staticmethod
    def _valid_count(v) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0

    @staticmethod
    def _valid_amount(v) -> bool:
        import math as _m
        return not isinstance(v, bool) and isinstance(v, (int, float)) \
            and _m.isfinite(v) and v >= 0

    def _fail_status(self, what, payload):
        logger.error(f"[R237P2] {what}事件失败/身份冲突,不推成功措辞: {payload!r}")
        self._push_status("error", f"{what}失败或未确认,请核查")

    def _extract_field(self, event, field_name: str, default=None):
        """
        兼容 dataclass / .data 字典 / dict 三种事件格式
        (R8 §8.1 #4 字符串事件 payload 同步到 .data 字典)
        """
        if event is None:
            return default
        if isinstance(event, dict):
            return event.get(field_name, default)
        # dataclass 事件
        if hasattr(event, "data") and isinstance(event.data, dict):
            return event.data.get(field_name, default)
        # 直接属性
        return getattr(event, field_name, default)

    def _push_status(self, level: str, message: str) -> None:
        """推 UI 状态栏 (R86 P0-4 模板)"""
        if self._main_window_coordinator is None:
            return
        try:
            if hasattr(self._main_window_coordinator, "show_message"):
                self._main_window_coordinator.show_message(message, level=level)
        except Exception:
            # UI 失败不影响业务 (R8 §8.1 #7 失败仅 warning 不抛)
            pass

    def subscribe_all(self, event_bus: EventBus) -> int:
        """
        业务方: 一次性订阅所有 P2 事件 (R222 3 层架构业务方层)

        Args:
            event_bus: EventBus 实例

        Returns:
            成功订阅的事件数
        """
        if self._disposed:
            logger.warning("[R237P2] 已 dispose, 跳过 subscribe_all")
            return 0

        if getattr(self,'_event_bus',None) is not None and self._event_bus is not event_bus and getattr(self,'_subscribed',None):
            logger.warning("[R237P2] 已订阅旧bus,换bus须先dispose,拒绝假报数"); return 0
        self._event_bus = event_bus
        if not hasattr(self,'_subscribed') or self._subscribed is None: self._subscribed=[]
        _done={_n for _n,_h in self._subscribed}
        success_count = len(self._subscribed)
        for event_name, handler_name in _SUBSCRIPTION_REGISTRY.items():
            if event_name in _done: continue
            handler = getattr(self, handler_name, None)
            if handler is None:
                logger.warning(f"[R237P2] handler 不存在: {handler_name}")
                continue
            try:
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(event_bus.subscribe(event_name, handler), none_ok=True):
                    raise RuntimeError('subscribe回执失败')
                self._subscribed.append((event_name,handler)); success_count += 1
            except Exception as e:
                logger.error(f"[R237P2] 订阅 {event_name} 失败: {e}", exc_info=True)

        logger.info(f"[R237P2] 业务方订阅完成: {success_count}/{len(_SUBSCRIPTION_REGISTRY)}")
        return success_count

    def dispose(self) -> bool:
        """退订全部订阅;失败保留返False。"""
        if self._disposed:
            return True
        _bus=getattr(self,'_event_bus',None); _errors=[]
        for _name,_h in list(getattr(self,'_subscribed',[])):
            try:
                if _bus is None: raise RuntimeError('event_bus缺失')
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_bus.unsubscribe(_name,_h), none_ok=True): raise RuntimeError('unsubscribe回执失败')
                self._subscribed.remove((_name,_h))
            except Exception as e: _errors.append(f"{_name}:{e}")
        if _errors:
            logger.error(f"[R237P2] dispose未完成: {_errors}"); return False
        self._disposed = True
        logger.info("[R237P2] dispose 完成"); return True


def register_r237_p2_handlers(event_bus: EventBus, main_window_coordinator: Any = None) -> R237P2EventHandlers:
    """
    工厂函数: 创建 R237P2EventHandlers 实例并一次性订阅

    Args:
        event_bus: EventBus 实例
        main_window_coordinator: 主窗口协调器 (可选)

    Returns:
        R237P2EventHandlers 实例
    """
    handler = R237P2EventHandlers(main_window_coordinator=main_window_coordinator)
    _count = handler.subscribe_all(event_bus)
    if _count < len(_SUBSCRIPTION_REGISTRY):
        # 订阅不全显式失败:回滚已订阅,不返半覆盖 handler 冒充全覆盖
        handler.dispose()
        raise RuntimeError(
            f'R237P2订阅不全 {_count}/{len(_SUBSCRIPTION_REGISTRY)},拒绝交付handler')
    return handler
