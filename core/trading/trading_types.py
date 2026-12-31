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


_INVALID_EXCHANGE_IDS = {"", "0", "none", "null", "sim", "sim-0"}


def is_valid_exchange_order_id(value) -> bool:
    """真实券商单号判据: 非空且不是占位符 0/None (miniQMT 曾回 "0")。"""
    if value is None or isinstance(value, bool):
        return False
    text = str(value).strip()
    return bool(text) and text.lower() not in _INVALID_EXCHANGE_IDS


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
        # 报单 SUCCESS 必须有真实单号, 否则结果未知 (撤单/查询不走此闸:
        # 调用方以 details.operation='submit' 显式声明, 执行器统一补标)
        if (self.status == ExecutionStatus.SUCCESS
                and self.details.get("operation") == "submit"
                and not self.exchange_order_id):
            self.status = ExecutionStatus.UNKNOWN
            self.error_code = self.error_code or "NO_EXCHANGE_ORDER_ID"
            self.message = (self.message + "（无券商单号, 结果未知, "
                            "禁止按成功处理/重复报单）").strip()
        # 撤单请求受理 != 撤单确认: 无券商已撤回报/查单确认不得 SUCCESS,
        # 否则执行器落 CANCELLED+解冻, 拒撤时双倍仓位风险
        if (self.status == ExecutionStatus.SUCCESS
                and self.details.get("operation") == "cancel"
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
