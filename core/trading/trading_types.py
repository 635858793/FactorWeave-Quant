#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
交易接口类型定义

定义交易接口的基类和相关枚举，避免循环导入
"""

from typing import Dict, Any, Optional
from enum import Enum
from dataclasses import dataclass


class ExecutionStatus(Enum):
    """执行状态"""
    SUCCESS = "success"
    FAILED = "failed"
    PENDING = "pending"
    TIMEOUT = "timeout"
    REJECTED = "rejected"
    # 批次4: 结果未知(已发出但无券商单号/超时)与模拟成交, 绝不冒充 SUCCESS
    UNKNOWN = "unknown"
    SIMULATED = "simulated"


_INVALID_EXCHANGE_IDS = {"", "0", "0.0", "none", "null", "nan", "inf", "-inf", "sim", "sim-0"}

# operation 白名单归一化(iter209):同义词不得绕无单号/撤单确认闸,
# 未知 operation 的 SUCCESS 降 UNKNOWN;只读 query 豁免无单号闸。
_OPERATION_ALIASES = {
    'submit': 'submit', 'order_submit': 'submit', 'submit_order': 'submit',
    'place_order': 'submit', 'order_place': 'submit', 'buy': 'submit',
    'sell': 'submit', 'short': 'submit', 'cover': 'submit',
    'open': 'submit', 'open_long': 'submit', 'open_short': 'submit',
    'close': 'submit', 'close_long': 'submit', 'close_short': 'submit',
    'reduce': 'submit', 'execute': 'submit', 'execute_order': 'submit',
    'cancel': 'cancel', 'cancel_order': 'cancel',
    'order_cancel': 'cancel', 'withdraw': 'cancel',
    'withdraw_order': 'cancel',
    'query': 'query', 'query_order': 'query', 'order_query': 'query',
    'query_status': 'query', 'status': 'query', 'get_order': 'query',
    'check_order': 'query', 'query_fund': 'query',
    'query_positions': 'query', 'fund_query': 'query',
    'position_query': 'query',
}


def is_valid_exchange_order_id(value) -> bool:
    """真实券商单号判据: 非空、非占位符、非模拟前缀、非负数/浮点伪号。"""
    if value is None or isinstance(value, bool) or isinstance(value, float):
        return False
    if isinstance(value, int) and value <= 0:
        return False
    text = str(value).strip()
    low = text.lower()
    if not text or low in _INVALID_EXCHANGE_IDS or low.startswith(("sim-", "sim_", "mock-", "paper-")):
        return False
    import re as _re
    if not _re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', text):
        return False
    if _re.fullmatch(r'\d+([eE][+-]?\d+|_\d+)', text):
        return False
    if text.isdigit() and (len(text) > 20 or int(text) <= 0):
        return False
    return True


@dataclass
class ExecutionResult:
    """执行结果"""
    order_id: str
    status: ExecutionStatus
    message: str = ""
    exchange_order_id: Optional[str] = None
    error_code: Optional[str] = None
    details: Optional[Dict[str, Any]] = None
    # 批次4: 模拟成交显式标记; simulated=True 的 SUCCESS 自动降为 SIMULATED
    simulated: bool = False

    def __post_init__(self):
        if not isinstance(self.order_id, str) or not self.order_id.strip() \
                or self.order_id.strip().lower() in _INVALID_EXCHANGE_IDS:
            raise ValueError("order_id须非空非占位字符串")
        self.order_id = self.order_id.strip()
        if self.message is None:
            self.message = ""
        if not isinstance(self.message, str):
            raise ValueError("message须为字符串")
        if self.error_code is not None:
            if not isinstance(self.error_code, str):
                raise ValueError("error_code须为字符串或None")
            self.error_code = self.error_code.strip() or None
            if self.error_code and self.error_code.lower() in _INVALID_EXCHANGE_IDS:
                self.error_code = None
        if not isinstance(self.status, ExecutionStatus):
            self.status = ExecutionStatus(str(self.status).strip().lower())
        if self.details is not None and not isinstance(self.details, dict):
            raise ValueError("details须为dict,拒绝静默吞掉降级闸标记")
        # 迭代121: 深拷贝 details,不得持有/改写调用方 dict 串单
        self.details = __import__('copy').deepcopy(self.details) \
            if isinstance(self.details, dict) else {}
        if not is_valid_exchange_order_id(self.exchange_order_id):
            self.exchange_order_id = None
        else:
            self.exchange_order_id = str(self.exchange_order_id).strip()
        self.simulated = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.simulated)
        if self.simulated or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.details.get("simulated")):
            self.simulated = True
            self.details["simulated"] = True
            if self.status == ExecutionStatus.SUCCESS:
                self.status = ExecutionStatus.SIMULATED
        _op_raw = self.details.get("operation")
        if isinstance(_op_raw, (bytes, bytearray)):
            try:
                _op_raw = bytes(_op_raw).decode('ascii')
            except UnicodeDecodeError:
                raise ValueError("details.operation bytes须ASCII")
        if _op_raw is not None and not isinstance(_op_raw, str):
            raise ValueError("details.operation须为字符串")
        _op = _op_raw.strip().lower() if isinstance(_op_raw, str) else None
        _op_unknown = False
        if _op is not None:
            if not _op:
                raise ValueError("details.operation不得为空")
            _canon = _OPERATION_ALIASES.get(_op)
            if _canon is None:
                _op_unknown = True
                self.details["operation"] = _op
                self.details["operation_unknown"] = True
            else:
                if _canon != _op:
                    self.details["operation_raw"] = _op
                self.details["operation"] = _canon
                _op = _canon
        # 矛盾标记不得冒充 SUCCESS(iter214 统一 markers_bad 全集):
        # partial/assessed=False/complete=False/failed/timeout/errors/
        # identity_conflict/reconciliation_required/cancelled/
        # result_unknown/degraded/stale/passed=False 等任一冲突降
        # UNKNOWN(结果未知,禁止按成功处理),不构造假成功。
        # 窄豁免(合法不误杀):撤单已确认时 cancelled=True 是预期结果;
        # 查单回报 order_status=partially_filled 时 partial=True 一致。
        if self.status == ExecutionStatus.SUCCESS:
            from core.bool_parsing import strict_bool as _sb_c, \
                is_valid_bool_value as _ivb_c, markers_bad as _mb_c
            _conflicts = []
            if self.error_code:
                _conflicts.append(f"error_code={self.error_code}")
            for _k in ("success", "ok"):
                if _k in self.details and (
                        not _ivb_c(self.details[_k])
                        or not _sb_c(self.details[_k])):
                    _conflicts.append(f"{_k}={self.details[_k]!r}")
            # iter220:status/state/order_status 全别名互核。status/state
            # 是执行维度,任一失败/未知/与另一别名具体状态冲突即降级
            # (旧版只取 status 首值,state=failed 被掩盖);order_status
            # 是订单维度,与执行声明及 operation 交叉核:报单成功却
            # 订单 failed/cancelled、已确认撤单却订单 filled 等冲突
            # 降级。窄豁免保留:查单成功回报订单已撤/已拒是信息而非
            # 查询失败(iter214),已确认撤单回报 cancelled 一致。
            _canon_map = {
                "success": "ok", "succeeded": "ok", "ok": "ok",
                "done": "completed", "completed": "completed",
                "complete": "completed", "filled": "filled",
                "partially_filled": "partially_filled",
                "partial": "partially_filled",
                "partial_filled": "partially_filled",
                "accepted": "submitted", "submitted": "submitted",
                "pending": "pending", "queued": "pending",
                "open": "live", "working": "live", "new": "live",
                "created": "live", "active": "live",
                "cancelled": "cancelled", "canceled": "cancelled",
                "failed": "failed", "failure": "failed",
                "error": "failed", "rejected": "rejected",
                "expired": "expired", "timeout": "timeout",
                "unknown": "unknown",
            }
            _alias_canon = {}
            for _ak in ("status", "state", "order_status"):
                if _ak not in self.details \
                        or self.details.get(_ak) is None:
                    continue
                _av = getattr(self.details[_ak], "value",
                              self.details[_ak])
                if not isinstance(_av, str) or not _av.strip():
                    _conflicts.append(f"{_ak}={self.details[_ak]!r}")
                    continue
                _alias_canon[_ak] = _canon_map.get(
                    _av.strip().lower().replace("-", "_")
                    .replace(" ", "_"))
                if _alias_canon[_ak] is None:
                    _conflicts.append(f"{_ak}={self.details[_ak]!r}")
            _exec_canons = {_alias_canon[_k] for _k in ("status", "state")
                            if _alias_canon.get(_k)}
            _exec_allowed = {"ok", "completed", "filled",
                             "partially_filled", "submitted"}
            for _k in ("status", "state"):
                if _alias_canon.get(_k) \
                        and _alias_canon[_k] not in _exec_allowed:
                    _conflicts.append(
                        f"{_k}={self.details[_k]!r}")
            # 执行别名具体状态互斥(ok 为泛称与任一具体态兼容)
            _exec_specific = _exec_canons - {"ok"}
            if len(_exec_specific) > 1 and _exec_specific != {
                    "completed", "filled"}:
                _conflicts.append(
                    "status_alias_conflict:"
                    + ",".join(sorted(_exec_specific)))
            _ord_canon = _alias_canon.get("order_status")
            if _ord_canon:
                _terminal_bad = {"failed", "rejected", "expired",
                                 "timeout", "cancelled", "unknown"}
                _specific = _exec_specific or (
                    {"ok"} if "ok" in _exec_canons else set())
                _ord_compat = {
                    "ok": None,  # 泛称:由 operation 规则裁定
                    "completed": {"filled", "completed", "cancelled"},
                    "filled": {"filled", "completed"},
                    "partially_filled": {"partially_filled"},
                    "submitted": {"submitted", "pending", "live"},
                }
                _ord_bad = False
                if _ord_canon == "unknown":
                    _ord_bad = True
                elif _op == "cancel" and self.details.get(
                        "cancel_confirmed") is True:
                    _ord_bad = _ord_canon != "cancelled"
                elif _ord_canon in _terminal_bad:
                    # 查单回报终态订单、已确认撤单回报 cancelled
                    # 为一致信息;执行别名已声明具体成功态
                    # (filled/submitted 等)时仍冲突
                    _query_info = _op == "query" and _specific <= {"ok"}
                    _cancel_info = (
                        _op == "cancel" and _ord_canon == "cancelled"
                        and _specific <= {"ok", "completed"})
                    _ord_bad = not (_query_info or _cancel_info)
                elif _op == "cancel":
                    # 撤单未确认后续降 PENDING,订单仍活跃/已成与
                    # 待确认一致,不在此误升 UNKNOWN
                    _ord_bad = False
                else:
                    for _ec in _specific:
                        _allowed_ord = _ord_compat.get(_ec)
                        if _allowed_ord is not None \
                                and _ord_canon not in _allowed_ord:
                            _ord_bad = True
                if _ord_bad:
                    _conflicts.append(
                        f"order_status={self.details['order_status']!r}")
            _check = dict(self.details)
            if _op == "cancel" and _check.get("cancel_confirmed") is True:
                _check.pop("cancelled", None)
                _check.pop("canceled", None)
            if _op == "query" and "partially_filled" in \
                    _alias_canon.values():
                _check.pop("partial", None)
            if _mb_c(_check.get, lambda _k: _k in _check):
                _conflicts.append("markers_bad")
            if _conflicts:
                self.status = ExecutionStatus.UNKNOWN
                self.error_code = self.error_code or "CONFLICTING_SUCCESS_MARKERS"
                self.details["success_conflicts"] = _conflicts
                self.message = (self.message + "（成功状态与冲突标记并存:"
                                + ",".join(_conflicts)
                                + ",结果未知,禁止按成功处理）").strip()
        # 未知 operation 不得 SUCCESS:无法证明是只读查询还是报单/撤单
        if _op_unknown and self.status == ExecutionStatus.SUCCESS:
            self.status = ExecutionStatus.UNKNOWN
            self.error_code = self.error_code or "UNKNOWN_OPERATION"
            self.message = (self.message + "（operation未知, 结果未知, "
                            "禁止按成功处理）").strip()
        # iter214:无 operation 的裸 SUCCESS 一律降 UNKNOWN——无法证明
        # 是报单(须券商单号)/撤单(须确认)/只读查询,exchange_order_id
        # 单独存在也不证明操作类型。合法调用方须显式标 operation
        # (submit/cancel/query,执行器与各接口已补标;模拟 SUCCESS 已
        # 在上方降 SIMULATED 不受此闸)。
        if _op is None and self.status == ExecutionStatus.SUCCESS:
            self.status = ExecutionStatus.UNKNOWN
            self.error_code = self.error_code or "MISSING_OPERATION"
            self.details["operation_missing"] = True
            self.message = (self.message + "（无operation声明, 结果未知, "
                            "禁止按成功处理）").strip()
        # 报单 SUCCESS 必须有真实单号, 否则结果未知 (撤单/查询不走此闸:
        # 调用方以 details.operation='submit' 显式声明, 执行器统一补标)
        if (self.status == ExecutionStatus.SUCCESS
                and _op == "submit"
                and not self.exchange_order_id):
            self.status = ExecutionStatus.UNKNOWN
            self.error_code = self.error_code or "NO_EXCHANGE_ORDER_ID"
            self.message = (self.message + "（无券商单号, 结果未知, "
                            "禁止按成功处理/重复报单）").strip()
        # 撤单请求受理 != 撤单确认: 无券商已撤回报/查单确认不得 SUCCESS,
        # 否则执行器落 CANCELLED+解冻, 拒撤时双倍仓位风险
        if (self.status == ExecutionStatus.SUCCESS
                and _op == "cancel"
                and self.details.get("cancel_confirmed") is not True
                and not self.simulated):
            self.status = ExecutionStatus.PENDING
            self.details["cancel_confirmed"] = False
            self.message = (self.message + "（撤单请求已受理, 未确认, "
                            "禁止按已撤处理/解冻资金）").strip()


class TradingInterface:
    """交易接口基类。

    批次4 fail-closed 身份契约: 接口必须显式声明身份, 模式闸门不再靠
    类名猜测。真实券商接口置 is_real_broker=True (且仅在真实 SDK 会话
    建立后); 模拟接口置 is_simulated=True。两者皆否 = 未知接口, 闸门拒绝。
    基类 connect/login 不再默认 True 假成功。
    """

    is_simulated: bool = False
    is_real_broker: bool = False

    def connect(self) -> bool:
        """连接交易服务器 (子类必须实现, 基类拒绝假成功)"""
        raise NotImplementedError("TradingInterface.connect 未实现")

    def login(self) -> bool:
        """登录交易账户 (子类必须实现, 基类拒绝假成功)"""
        raise NotImplementedError("TradingInterface.login 未实现")

    def disconnect(self):
        """断开交易连接"""
        pass

    def submit_order(self, order) -> ExecutionResult:
        """提交订单"""
        raise NotImplementedError

    def cancel_order(self, order_id: str, exchange_order_id=None) -> ExecutionResult:
        """取消订单"""
        raise NotImplementedError

    def query_order_status(self, order_id: str, exchange_order_id=None) -> ExecutionResult:
        """查询订单状态"""
        raise NotImplementedError

    def query_fund_info(self, account_id: str):
        """查询账户资金信息"""
        raise NotImplementedError

    def query_positions(self, account_id: str):
        """查询账户持仓信息"""
        raise NotImplementedError
