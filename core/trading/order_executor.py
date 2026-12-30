"""
订单执行器

负责订单执行与接口对接
"""

import os
import threading
from loguru import logger
from datetime import datetime
from typing import Optional, Dict, Any, List
from enum import Enum
from dataclasses import dataclass

from core.trading.order_models import Order, OrderFill, OrderType, OrderStatus, OrderCategory
from core.trading.order_repository import OrderRepository, get_order_repository
from core.containers import ServiceContainer
from core.events import get_event_bus
from core.events.event_bus import EventBus
from core.plugin_types import AssetType
from core.trading.trading_types import ExecutionResult, ExecutionStatus, TradingInterface
# 注意：真实交易接口（XTP/CTP/miniQMT）不在模块级导入，改为延迟到实际使用/连接时加载，
# 避免模块导入链加载 C 扩展 (.pyd) 触发原生崩溃 (0xC0000005)。

from core.trading.account_models import TradingInterfaceType, Account
from typing import Optional


class MockTradingInterface(TradingInterface):
    """模拟交易接口 - 整合真实计算链路（AccountManager + TradingEngine）"""

    # R255-P0: Mock 接口标记 (模式闸门放行依据: _is_mock_interface=True → 不拦截)
    _is_mock_interface = True
    is_simulated = True
    is_real_broker = False
    _simulation_mode = True

    def __init__(self, service_container=None, event_bus=None):
        self._orders: Dict[str, Order] = {}
        self._order_counter = 0
        self._connected = True
        self._logged_in = True

        self._service_container = service_container
        # HVD-241-P1-B: event_bus or → is not None (EventBus __len__ falsy 陷阱, R240-P0-007)
        self._event_bus = event_bus if event_bus is not None else get_event_bus()
        self._trading_engine = None
        self._account_manager = None
        self._fill_records: List[Dict[str, Any]] = []

        self._init_real_components()

    def _init_real_components(self):
        if self._service_container:
            try:
                from core.trading.account_manager import AccountManager
                self._account_manager = self._service_container.resolve(AccountManager)
                logger.info("MockTradingInterface: 使用真实AccountManager")
            except Exception as e:
                self._account_manager = None
                logger.warning(f"MockTradingInterface: AccountManager不可用，使用默认值: {e}")

            try:
                from core.trading_engine import TradingEngine
                self._trading_engine = TradingEngine(self._service_container, self._event_bus)
                logger.info("MockTradingInterface: 使用真实TradingEngine计算链路")
            except Exception as e:
                self._trading_engine = None
                logger.warning(f"MockTradingInterface: TradingEngine初始化失败，使用默认计算: {e}")

    def connect(self) -> bool:
        self._connected = True
        return True

    def login(self) -> bool:
        self._logged_in = True
        return True

    def disconnect(self):
        self._logged_in = False
        self._connected = False

    def submit_order(self, order: Order) -> ExecutionResult:
        """提交订单（整合真实计算：滑点 + 手续费 + TradingEngine同步）"""
        try:
            self._order_counter += 1
            exchange_order_id = f"SIM-EXC{self._order_counter:08d}"

            commission_pct, slippage_pct = self._get_trading_config(order)
            asset_type = getattr(order, 'asset_type', None)
            is_sell = order.order_type.value in ('sell', 'short')
            is_buy = not is_sell

            order_category = getattr(order, 'order_category', None)
            order_category_value = getattr(order_category, 'value', '') if order_category else ''
            is_market_order = (order_category_value.upper() == 'MARKET')

            if is_market_order:
                spread_pct = 0.001
                if is_buy:
                    filled_price = order.order_price * (1.0 + spread_pct + slippage_pct)
                else:
                    filled_price = order.order_price * (1.0 - spread_pct - slippage_pct)
            else:
                if is_sell:
                    filled_price = order.order_price * (1.0 - slippage_pct)
                else:
                    filled_price = order.order_price * (1.0 + slippage_pct)

            # 计算手续费
            if self._trading_engine and asset_type:
                commission = self._trading_engine._calculate_cost(
                    filled_price, order.order_quantity, is_buy=is_buy, asset_type=asset_type
                )
            else:
                commission = filled_price * order.order_quantity * commission_pct

            # 记录成交信息到 TradingEngine 内置交易日志
            fill_record = {
                'fill_id': f"FILL_{exchange_order_id}",
                'order_id': order.order_id,
                'stock_code': order.stock_code,
                'fill_price': round(filled_price, 4),
                'fill_quantity': order.order_quantity,
                'commission': round(commission, 4),
                'fill_time': datetime.now(),
                'slippage_pct': slippage_pct,
                'commission_pct': commission_pct,
            }
            self._fill_records.append(fill_record)
            order.filled_price = filled_price
            order.commission = commission

            if self._trading_engine:
                try:
                    from core.trading_engine import TradingSignal, SignalType
                    signal = TradingSignal(
                        symbol=order.stock_code,
                        signal_type=SignalType.BUY if is_buy else SignalType.SELL,
                        timestamp=datetime.now(),
                        price=filled_price,
                        volume=order.order_quantity,
                        asset_type=asset_type,
                    )
                    self._trading_engine.signals.append(signal)
                    logger.info(f"MockTradingInterface: 已同步订单到TradingEngine: {order.order_id}")
                except Exception as e:
                    logger.warning(f"MockTradingInterface: TradingEngine同步失败: {e}")

            self._orders[order.order_id] = order

            logger.info(
                f"MockTradingInterface: 订单提交 | {order.order_id} -> {exchange_order_id} | "
                f"请求价={order.order_price:.4f} 成交价={filled_price:.4f} "
                f"滑点={slippage_pct:.4%} 佣金={commission:.4f}"
            )

            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.SIMULATED,
                message=f"模拟成交（未真实下单, 滑点调整: {filled_price:.4f}）",
                exchange_order_id=exchange_order_id,
                simulated=True,
                details={
                    'filled_price': filled_price,
                    'commission': commission,
                    'slippage_pct': slippage_pct,
                    'commission_pct': commission_pct,
                    'operation': 'submit',
                    'simulated': True,
                }
            )

        except Exception as e:
            logger.error(f"模拟提交订单失败: {e}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.FAILED,
                message=f"订单提交失败: {str(e)}",
                error_code="SUBMIT_FAILED"
            )

    def _get_trading_config(self, order=None):
        commission_pct = 0.0003
        slippage_pct = 0.0001

        try:
            if self._trading_engine and order and hasattr(order, 'asset_type') and order.asset_type:
                commission_pct = self._trading_engine.commission_rates.get(
                    order.asset_type, self._trading_engine.commission_rate
                )
        except Exception as e:
            logger.debug(f"获取资产类型佣金费率失败: {e}")

        try:
            from core.trading.trading_mode import ModeContext
            paper_ctx = ModeContext.create_paper()
            slippage_pct = paper_ctx.config.get('slippage', 0.0001)
            commission_pct = paper_ctx.config.get('commission_rate', commission_pct)
        except Exception as e:
            logger.debug(f"获取模拟交易滑点配置失败: {e}")

        return commission_pct, slippage_pct

    def get_fill_records(self) -> List[Dict[str, Any]]:
        """获取Mock交易成交记录（模拟TradingEngine日志）"""
        return self._fill_records.copy()

    def cancel_order(self, order_id: str) -> ExecutionResult:
        """取消订单（模拟）"""
        try:
            if order_id in self._orders:
                logger.info(f"模拟取消订单: {order_id}")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.SIMULATED,
                    message="模拟撤单（未真实下单/撤单）",
                    simulated=True,
                    details={'operation': 'cancel', 'simulated': True},
                )
            else:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单不存在",
                    error_code="ORDER_NOT_FOUND"
                )

        except Exception as e:
            logger.error(f"模拟取消订单失败: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"订单取消失败: {str(e)}",
                error_code="CANCEL_FAILED"
            )

    def query_order_status(self, order_id: str) -> ExecutionResult:
        """查询订单状态（模拟）"""
        try:
            if order_id in self._orders:
                order = self._orders[order_id]
                logger.debug(f"模拟查询订单状态: {order_id} -> {order.order_status.value}")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.SIMULATED,
                    message="模拟查询（本地记录, 非券商回报）",
                    simulated=True,
                    details={'order_status': order.order_status.value,
                             'operation': 'query', 'simulated': True}
                )
            else:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单不存在",
                    error_code="ORDER_NOT_FOUND"
                )

        except Exception as e:
            logger.error(f"模拟查询订单状态失败: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"查询失败: {str(e)}",
                error_code="QUERY_FAILED"
            )

    def query_fund_info(self, account_id: str):
        """查询账户资金信息（整合真实AccountManager）"""
        try:
            from core.trading.account_models import FundInfo

            if self._account_manager:
                account = self._account_manager.get_account(account_id or 'default')
                if account:
                    fund_info = self._account_manager.get_fund_info(account_id or 'default')
                    if fund_info:
                        logger.info(f"MockTradingInterface: 使用真实AccountManager查询资金: {account_id}")
                        return fund_info
                    logger.info(f"MockTradingInterface: 使用真实AccountManager查询资金（从Account构建）: {account_id}")
                    return FundInfo(
                        account_id=account_id or 'default',
                        total_balance=account.balance + account.frozen_balance,
                        available_balance=account.available_balance,
                        frozen_balance=account.frozen_balance,
                        market_value=account.market_value,
                        total_assets=account.total_assets,
                        profit_loss=account.profit_loss,
                        profit_loss_ratio=account.profit_loss_ratio,
                        margin_used=0.0,
                        margin_available=account.available_balance,
                        maintenance_margin=account.maintenance_margin,
                        update_time=datetime.now()
                    )

            logger.warning("MockTradingInterface: AccountManager不可用，使用默认资金值(模拟)")
            return FundInfo(
                metadata={'is_simulated': True, 'source': 'mock_default'},
                account_id=account_id,
                total_balance=1000000.0,
                available_balance=500000.0,
                frozen_balance=0.0,
                market_value=500000.0,
                total_assets=1000000.0,
                profit_loss=0.0,
                profit_loss_ratio=0.0,
                margin_used=0.0,
                margin_available=500000.0,
                maintenance_margin=0.0,
                update_time=datetime.now()
            )
        except Exception as e:
            logger.error(f"模拟查询资金信息失败: {e}")
            return None

    def query_positions(self, account_id: str):
        """查询账户持仓信息（整合真实AccountManager）"""
        try:
            if self._account_manager:
                positions = self._account_manager.get_account_positions(account_id or 'default')
                logger.info(f"MockTradingInterface: 使用真实AccountManager查询持仓: {account_id}, 持仓数={len(positions)}")
                return positions

            logger.warning("MockTradingInterface: AccountManager不可用, 返回None表示查询失败(不冒充空仓)")
            return None
        except Exception as e:
            logger.error(f"模拟查询持仓信息失败: {e}")
            return None


class OrderExecutor:
    """订单执行器"""

    # R238-D-001 修复: 类级默认 _disposed (R235-D 标杆模式, 防御 __new__ 绕过 __init__)
    _disposed = False

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        # R238-D-001 修复: _disposed 标志 (R78 铁律 #6 幂等短路)
        self._disposed = False
        self.service_container = service_container
        self.event_bus = event_bus

        self.repository: OrderRepository = None
        self.trading_interface: TradingInterface = None
        
        self._trading_interfaces: Dict[AssetType, TradingInterface] = {}
        self._account_interface_cache: Dict[str, TradingInterface] = {}

        # R255-P0 模式闸门: 默认 paper, 绝不默认 live (真实资金安全铁律)
        self._trading_mode = 'paper'

        # R258-P0: 风控开关 (默认开, 资金安全铁律)。
        # enable_risk_control 由 trading_service.set_mode 经 _sync_order_executor_trading_mode
        # (trading_service.py:357-374) 联动下发; 关闭时 _pre_trade_risk_check 快速放行。
        self._risk_control_enabled = True

        # R269-D2: 风控熔断暂停标志 (由 RiskEventSubscriber 在 stop_trading/紧急平仓
        # 事件时置位, 之后 _pre_trade_risk_check 拦截所有新订单)
        self._halted = False

        # 批次4 幂等: 已报单键 (order_id / account+client_order_id) 与
        # 已处理成交键 (fill_id), 防重复 submit / 重复 fill 双记账。
        # 内存注册表 + 订单状态机 + 落盘 fills 查询三层 (重启后靠状态机
        # 与落盘 fill_id 兜底, 见 handle_order_fill)。
        self._submitted_keys = set()
        self._seen_fill_ids = set()

        self._initialize()

        logger.info("订单执行器初始化完成")

    def _initialize(self):
        """初始化"""
        # R272-FIX: 改用模块级懒单例 (get_order_repository), 消除与
        # order_service/monitor/analyzer 的独立 OrderCache 割裂。
        # 此前直接 OrderRepository(...) 构造 → 独立缓存实例, executor 写穿
        # 自己的缓存, order_service 等走单例缓存读, 存在 300s TTL 陈旧读
        # (test_order_management_integration.test_06 实证: DB 已 CANCELLED,
        # 缓存滞留 SUBMITTED)。同 R255-P2 治理模式。
        self.repository = get_order_repository(self.service_container, self.event_bus)

        # 注册不同资产类型的交易接口
        self._register_trading_interfaces()

        # 默认交易接口：优先使用已注册的真实交易接口（XTP/CTP），不再默认实例化模拟接口
        if self._trading_interfaces:
            first_asset_type = next(iter(self._trading_interfaces))
            self.trading_interface = self._trading_interfaces[first_asset_type]
            logger.info(f"默认交易接口: {first_asset_type.value}（真实交易接口）")
        else:
            self.trading_interface = None
            logger.warning("未配置真实交易接口，下单功能不可用")

    def _register_trading_interfaces(self):
        """注册不同资产类型的交易接口"""
        # R255-P0 Mock 保护层: HIKYUU_TRADING_MOCK=1/true (测试/沙箱环境) 时
        # 追加注册 MockTradingInterface, 供测试与仿真走模拟成交, 不触真实接口
        self._mock_enabled = os.environ.get('HIKYUU_TRADING_MOCK', '').lower() in ('1', 'true')
        # 延迟导入真实交易接口（避免模块导入链加载 C 扩展 SDK；导入失败仅跳过对应接口）
        try:
            from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
        except ImportError:
            XTPProTradingInterface = None
            logger.warning("XTP Pro 交易接口不可用，跳过注册")
        try:
            from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
        except ImportError:
            CTPTradingInterface = None
            logger.warning("CTP 交易接口不可用，跳过注册")

        # 注册股票交易接口（XTP Pro）
        if XTPProTradingInterface is not None:
            self._trading_interfaces[AssetType.STOCK_A] = XTPProTradingInterface()
            self._trading_interfaces[AssetType.STOCK_B] = XTPProTradingInterface()
            self._trading_interfaces[AssetType.STOCK_H] = XTPProTradingInterface()
            self._trading_interfaces[AssetType.STOCK_US] = XTPProTradingInterface()
            self._trading_interfaces[AssetType.STOCK_HK] = XTPProTradingInterface()

        # 注册期货交易接口（CTP）
        if CTPTradingInterface is not None:
            self._trading_interfaces[AssetType.FUTURES] = CTPTradingInterface()

        # 注册期权交易接口（CTP）
        if CTPTradingInterface is not None:
            self._trading_interfaces[AssetType.OPTION] = CTPTradingInterface()
        
        # 加密货币/外汇/债券/商品/指数/基金/权证等资产类型暂无可用的真实交易接口，
        # 不再无条件注册模拟接口（模拟接口会干扰真实场景），待接入真实接口后按需注册。
        # 已移除: CRYPTO/FOREX/BOND/COMMODITY/INDEX/FUND/WARRANT → MockTradingInterface()

        # R255-P0: Mock 保护层 (仅 HIKYUU_TRADING_MOCK=1/true 时追加注册, 不替换真实接口)
        if self._mock_enabled:
            try:
                self._trading_interfaces[AssetType.FUND] = MockTradingInterface(
                    self.service_container, self.event_bus)
                self._trading_interfaces[AssetType.CRYPTO] = MockTradingInterface(
                    self.service_container, self.event_bus)
                logger.info("Mock 保护层: 已注册 MockTradingInterface (HIKYUU_TRADING_MOCK)")
            except Exception as e:
                logger.warning(f"Mock 保护层注册失败: {e}")

        logger.info("交易接口注册完成")

        # 交易接口健康状态跟踪
        self._interface_health: Dict[AssetType, Dict[str, Any]] = {}
        self._interface_failover_map: Dict[AssetType, List[AssetType]] = {}  # 故障转移映射
        self._max_retry_count = 3  # 最大重试次数
        self._retry_delay_ms = 500  # 重试延迟（毫秒）

        # 初始化所有交易接口
        self._initialize_trading_interfaces()

    def _initialize_trading_interfaces(self):
        """初始化所有交易接口，记录健康状态"""
        # 先从账户管理器获取账户信息
        self._load_account_info_to_interfaces()
        
        # 然后初始化所有交易接口
        for asset_type, interface in self._trading_interfaces.items():
            health_info = {
                "connected": False, 
                "logged_in": False, 
                "last_error": None, 
                "retry_count": 0,
                "last_health_check": None,
                "consecutive_failures": 0,  # 连续失败次数
                "circuit_breaker": False,  # 熔断状态
                "total_requests": 0,
                "failed_requests": 0
            }
            try:
                if interface.connect():
                    logger.info(f"{asset_type.value} 交易接口连接成功")
                    health_info["connected"] = True
                    if interface.login():
                        logger.info(f"{asset_type.value} 交易接口登录成功")
                        health_info["logged_in"] = True
                    else:
                        logger.warning(f"{asset_type.value} 交易接口登录失败")
                        health_info["last_error"] = "登录失败"
                else:
                    logger.warning(f"{asset_type.value} 交易接口连接失败")
                    health_info["last_error"] = "连接失败"
            except Exception as e:
                logger.error(f"{asset_type.value} 交易接口初始化失败: {e}")
                health_info["last_error"] = str(e)
            
            self._interface_health[asset_type] = health_info
        
        # 设置故障转移映射（当主接口失败时，切换到备用接口）
        self._setup_failover_mapping()

    def _load_account_info_to_interfaces(self):
        """从账户管理器加载账户信息到交易接口"""
        try:
            # 延迟导入交易接口类（用于 isinstance 判断，避免模块导入链加载 C 扩展 SDK）
            from core.trading.interfaces.xtp_trading_interface import XTPTradingInterface
            from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
            from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
            from core.trading.account_manager import AccountManager
            
            account_manager = self.service_container.resolve(AccountManager)
            accounts = account_manager.get_all_accounts()
            
            for account in accounts:
                # 获取账户对应的资产类型
                asset_type = self._get_asset_type_for_account(account)
                
                if asset_type and asset_type in self._trading_interfaces:
                    trading_interface = self._trading_interfaces[asset_type]
                    
                    # 根据交易接口类型初始化账户信息
                    if account.trading_interface_type == TradingInterfaceType.XTP_PRO:
                        if isinstance(trading_interface, XTPProTradingInterface):
                            trading_interface.account_id = account.xtp_account_id
                            trading_interface.password = account.xtp_password
                            trading_interface.server_address = account.xtp_server_address
                            trading_interface.trade_server = account.xtp_server_address
                            trading_interface.quote_server = account.xtp_server_address
                            logger.info(f"使用账户信息初始化XTP Pro接口: {account.account_id}, 机构: {account.institution_name}")
                    elif account.trading_interface_type == TradingInterfaceType.CTP:
                        if isinstance(trading_interface, CTPTradingInterface):
                            trading_interface.broker_id = account.ctp_broker_id
                            trading_interface.investor_id = account.ctp_investor_id
                            trading_interface.password = account.ctp_password
                            trading_interface.trade_front = account.ctp_trade_front
                            trading_interface.quote_front = account.ctp_quote_front
                            trading_interface.app_id = account.ctp_app_id
                            trading_interface.auth_code = account.ctp_auth_code
                            trading_interface.product_info = account.ctp_product_info
                            logger.info(f"使用账户信息初始化CTP接口: {account.account_id}, 机构: {account.institution_name}")
                    elif account.trading_interface_type == TradingInterfaceType.XTP:
                        if isinstance(trading_interface, XTPTradingInterface):
                            trading_interface.account_id = account.xtp_account_id
                            trading_interface.password = account.xtp_password
                            trading_interface.server_address = account.xtp_server_address
                            logger.info(f"使用账户信息初始化XTP接口: {account.account_id}, 机构: {account.institution_name}")
                    else:
                        logger.debug(f"账户 {account.account_id} 使用模拟交易接口或自定义接口")
            
        except Exception as e:
            logger.error(f"加载账户信息到交易接口失败: {e}")
    def _get_asset_type_for_account(self, account):
        """根据账户获取对应的资产类型"""
        # 这里可以根据账户的股票代码前缀或其他信息判断资产类型
        # 暂时默认返回STOCK_A
        from core.plugin_types import AssetType
        return AssetType.STOCK_A
    
    def _setup_failover_mapping(self):
        """设置故障转移映射"""
        # 股票接口失败时，尝试使用模拟接口
        self._interface_failover_map[AssetType.STOCK_A] = [AssetType.FUND]  # 备用接口
        self._interface_failover_map[AssetType.STOCK_HK] = [AssetType.STOCK_A]  # 港股失败尝试A股接口
        self._interface_failover_map[AssetType.STOCK_US] = [AssetType.STOCK_A]  # 美股失败尝试A股接口
    
    def check_interface_health(self, asset_type: AssetType) -> Dict[str, Any]:
        """
        检查交易接口健康状态
        
        Args:
            asset_type: 资产类型
            
        Returns:
            健康状态信息
        """
        if asset_type not in self._interface_health:
            return {"connected": False, "error": "接口未初始化"}
        
        health = self._interface_health[asset_type]
        interface = self._trading_interfaces.get(asset_type)
        
        if not interface:
            health["connected"] = False
            health["last_error"] = "接口对象不存在"
            return health
        
        # 如果处于熔断状态，尝试恢复
        if health.get("circuit_breaker") and health.get("consecutive_failures", 0) >= self._max_retry_count:
            logger.warning(f"{asset_type.value} 接口处于熔断状态，尝试恢复连接")
            self._try_reconnect_interface(asset_type)
        
        from datetime import datetime
        health["last_health_check"] = datetime.now().isoformat()
        return health
    
    def _try_reconnect_interface(self, asset_type: AssetType):
        """
        尝试重新连接交易接口
        
        Args:
            asset_type: 资产类型
        """
        health = self._interface_health[asset_type]
        interface = self._trading_interfaces.get(asset_type)
        
        if not interface:
            logger.error(f"无法重新连接：{asset_type.value} 接口对象不存在")
            return
        
        try:
            logger.info(f"尝试重新连接 {asset_type.value} 交易接口...")
            health["retry_count"] += 1
            
            # 尝试重新连接和登录
            if interface.connect():
                health["connected"] = True
                if interface.login():
                    health["logged_in"] = True
                    health["consecutive_failures"] = 0
                    health["circuit_breaker"] = False
                    logger.info(f"{asset_type.value} 接口重新连接成功")
                else:
                    logger.warning(f"{asset_type.value} 接口重新登录失败")
            else:
                logger.error(f"{asset_type.value} 接口重新连接失败")
                health["consecutive_failures"] += 1
                
                # 如果连续失败次数过多，触发熔断
                if health["consecutive_failures"] >= self._max_retry_count:
                    health["circuit_breaker"] = True
                    logger.error(f"{asset_type.value} 接口连续失败 {self._max_retry_count} 次，触发熔断")
                    self.event_bus.publish('trading_interface_circuit_breaker',
                        asset_type=asset_type.value,
                        consecutive_failures=health["consecutive_failures"]
                    )
                    
        except Exception as e:
            logger.error(f"重新连接 {asset_type.value} 接口异常: {e}")
            health["last_error"] = str(e)
            health["consecutive_failures"] += 1
    def _get_trading_interface(self, asset_type: AssetType) -> TradingInterface:
        """根据资产类型获取对应的交易接口（带健康检查和故障转移）"""
        # 先检查健康状态
        health = self.check_interface_health(asset_type)
        
        # 如果主接口不可用，尝试故障转移
        if not health.get("connected") or not health.get("logged_in"):
            if health.get("circuit_breaker"):
                logger.warning(f"{asset_type.value} 接口处于熔断状态，尝试故障转移")
            
            # 尝试使用备用接口
            failover_list = self._interface_failover_map.get(asset_type, [])
            for backup_asset_type in failover_list:
                backup_health = self.check_interface_health(backup_asset_type)
                if backup_health.get("connected") and backup_health.get("logged_in"):
                    logger.info(f"使用备用接口: {backup_asset_type.value} 替代 {asset_type.value}")
                    return self._trading_interfaces.get(backup_asset_type)
            
            logger.error(f"所有接口都不可用: {asset_type.value}")
            return None
        
        return self._trading_interfaces.get(asset_type)

    def get_trading_interface(self, asset_type: AssetType) -> Optional[TradingInterface]:
        """公开: 根据资产类型获取交易接口 (薄封装, 消除跨类私有属性访问)

        R254-P1: account_manager 等外部组件经 OrderService 委托本方法获取接口,
        不再直接访问 _trading_interfaces 私有属性; 接口字段初始化已由
        _load_account_info_to_interfaces (order_executor.py:440-489) 内部负责,
        调用方无需再改写接口字段。健康检查仅记录状态 (容错, 不阻断返回)。

        Args:
            asset_type: 资产类型

        Returns:
            TradingInterface: 交易接口实例, 未注册该资产类型时返回 None
        """
        try:
            self.check_interface_health(asset_type)
        except Exception as e:
            logger.debug(f"交易接口健康检查异常(不影响获取): {asset_type}, 错误: {e}")
        return self._trading_interfaces.get(asset_type)

    def _validate_order_integrity(self, order: Order) -> Optional[str]:
        """
        验证订单对象的完整性
        Args:
            order: 订单对象
        Returns:
            Optional[str]: 如果验证失败返回错误信息，否则返回 None
        """
        try:
            # 验证必要字段
            required_fields = {
                'order_id': order.order_id,
                'strategy_id': order.strategy_id,
                'asset_type': order.asset_type,
                'stock_code': order.stock_code,
                'order_type': order.order_type,
                'order_category': order.order_category,
                'order_price': order.order_price,
                'order_quantity': order.order_quantity,
                'order_status': order.order_status,
                'create_time': order.create_time,
                'update_time': order.update_time,
                'account_id': order.account_id
            }
            for field_name, field_value in required_fields.items():
                if field_value is None:
                    return f"必要字段 {field_name} 为 None"
            # 验证数据类型和值
            if not isinstance(order.order_price, (int, float)) or order.order_price <= 0:
                return f"订单价格无效: {order.order_price}"
            if not isinstance(order.order_quantity, int) or order.order_quantity <= 0:
                return f"订单数量无效: {order.order_quantity}"
            if not isinstance(order.stock_code, str) or len(order.stock_code) == 0:
                return f"股票代码无效: {order.stock_code}"
            # 验证账号ID
            if order.account_id == "default":
                logger.warning(f"订单 {order.order_id} 的 account_id 为 'default'，可能导致账号解析失败")
            # 验证策略ID
            if order.strategy_id == "default":
                logger.warning(f"订单 {order.order_id} 的 strategy_id 为 'default'，可能导致账号解析失败")
            logger.debug(f"订单完整性验证通过: {order.order_id}")
            return None
        except Exception as e:
            logger.error(f"验证订单完整性时发生异常: {e}")
            import traceback
            logger.error(f"错误堆栈:\n{traceback.format_exc()}")
            return f"验证异常: {str(e)}"
    def _resolve_account_for_order(self, order: Order) -> Optional[Account]:
        """
        解析订单使用的账号（三级优先级）
        Args:
            order: 订单对象
        Returns:
            Account: 账号对象，如果无法解析则返回 None
        """
        try:
            from core.trading.account_manager import AccountManager
            from core.trading.strategy_manager import StrategyManager
            account_manager = self.service_container.resolve(AccountManager)
            # StrategyManager 可选: 未注册时订单显式账户仍须可解析
            try:
                strategy_manager = self.service_container.resolve(StrategyManager)
            except Exception:
                strategy_manager = None
            logger.debug(f"开始解析订单账号: order_id={order.order_id}, account_id={order.account_id}, strategy_id={order.strategy_id}")
            # 优先级1：订单级别
            if order.account_id and order.account_id != "default":
                account = account_manager.get_account(order.account_id)
                if account:
                    logger.info(f"使用订单指定的账号: {account.account_id}")
                    return account
                else:
                    logger.warning(f"订单指定的账号不存在: {order.account_id}")
                    logger.warning(f"订单详细信息: order_id={order.order_id}, stock_code={order.stock_code}")
            # 优先级2：策略级别
            if order.strategy_id and order.strategy_id != "default":
                strategy = strategy_manager.get_strategy(order.strategy_id) if strategy_manager else None
                if strategy and strategy.default_account_id:
                    account = account_manager.get_account(strategy.default_account_id)
                    if account:
                        logger.info(f"使用策略的默认账号: {account.account_id} (策略: {strategy.strategy_id})")
                        return account
                    else:
                        logger.warning(f"策略的默认账号不存在: {strategy.default_account_id} (策略: {strategy.strategy_id})")
                else:
                    logger.warning(f"策略不存在或没有默认账号: {order.strategy_id}")
            # 批次4 错账户修复: 禁止降级第一个账户下单。订单账户
            # default/不存在且策略无显式默认账户 → 拒绝, 不猜账户。
            logger.error(
                f"订单账户无法解析且禁止降级首账户: order={order.order_id} "
                f"account_id={order.account_id!r} strategy_id={order.strategy_id!r}")
            return None
        except Exception as e:
            logger.error(f"解析订单账号失败: {e}")
            logger.error(f"订单ID: {order.order_id}")
            import traceback
            logger.error(f"错误堆栈:\n{traceback.format_exc()}")
            return None

    def halt_trading(self, reason: str = "", duration_minutes=None) -> None:
        """风控熔断: 暂停开仓受理; 平仓走豁免通道永不拦截 (批次7)。

        duration_minutes 给定时到期自动恢复; 不给时须人工 resume_trading。
        """
        from datetime import timedelta
        self._halted = True
        self._halt_reason = reason
        self._halt_until = (datetime.now() + timedelta(minutes=float(duration_minutes))
                            if duration_minutes else None)
        logger.critical(f"风控熔断已触发, 暂停开仓 (平仓豁免): {reason}"
                        + (f", {duration_minutes}分钟后自动恢复" if duration_minutes else ", 待人工恢复"))

    def resume_trading(self) -> None:
        """人工解除风控熔断, 恢复开仓受理。"""
        if getattr(self, '_halted', False):
            self._halted = False
            self._halt_until = None
            logger.info("风控熔断已人工解除, 恢复订单受理")

    def is_halted(self) -> bool:
        """查询熔断状态; 到期自动恢复 (批次7, 旧版熔断无恢复路径)。"""
        if not getattr(self, '_halted', False):
            return False
        until = getattr(self, '_halt_until', None)
        if until is not None and datetime.now() >= until:
            self._halted = False
            self._halt_until = None
            logger.info("风控熔断到期, 自动恢复开仓受理")
            return False
        return True

    def _closing_position(self, order):
        """平仓核验: 返回 (is_closing, available_qty, error)。

        sell 须有多头可用量 (available_quantity 已剔除当日买入=T+1),
        cover 须有空头可用量; 卖量>可用量不是平仓 (超卖/开空),
        不得走豁免通道。持仓数据不可用返回 error, 调用方按模式处置。
        """
        from core.quant_rules import is_closing_order
        if not is_closing_order(getattr(order, 'order_type', None)):
            return False, 0, None
        side = str(getattr(getattr(order, 'order_type', None), 'value',
                           getattr(order, 'order_type', ''))).lower()
        try:
            from core.trading.account_manager import AccountManager
            account_manager = self.service_container.try_resolve(AccountManager)
            if account_manager is None:
                account_manager = self.service_container.resolve(AccountManager)
            positions = account_manager.get_account_positions(order.account_id) or []
        except Exception as e:
            return False, 0, f"持仓数据不可用: {e}"
        want_short = side == 'cover'
        for pos in positions:
            if getattr(pos, 'stock_code', None) != order.stock_code:
                continue
            pos_side = str(getattr(getattr(pos, 'side', None), 'value',
                                   getattr(pos, 'side', 'long'))).lower()
            if want_short != (pos_side == 'short'):
                continue
            avail = getattr(pos, 'available_quantity', None)
            if avail is None:
                avail = (0 if getattr(self, '_trading_mode', 'paper') == 'live'
                         else getattr(pos, 'quantity', 0))
            return True, int(avail or 0), None
        return True, 0, None

    def _closing_exempt_check(self, order, available_qty: int) -> Dict[str, Any]:
        """平仓豁免通道: 只查数量/T+1可用量/涨跌停 (批次7)。

        熔断、资金、集中度、止损/止盈触发均不得拦截平仓——
        旧版四重拦截把亏损持仓锁死在仓内。
        """
        warnings = []
        if order.order_quantity <= 0:
            return {'passed': False, 'reason': f"订单数量无效: {order.order_quantity}",
                    'warnings': warnings, 'error_code': 'INVALID_QUANTITY'}
        if order.order_price <= 0:
            return {'passed': False, 'reason': f"订单价格无效: {order.order_price}",
                    'warnings': warnings, 'error_code': 'INVALID_PRICE'}
        if order.order_quantity > available_qty:
            return {'passed': False,
                    'reason': (f"平仓量{order.order_quantity}超过可用持仓{available_qty}"
                               "(含T+1当日买入不可卖), 拒绝超卖"),
                    'warnings': warnings, 'error_code': 'CLOSING_QTY_EXCEEDS_AVAILABLE'}
        meta = getattr(order, 'metadata', None) or {}
        prev_close = meta.get('prev_close')
        if prev_close:
            from core.quant_rules import tradeability
            side = str(getattr(getattr(order, 'order_type', None), 'value', '')).lower()
            t = tradeability(order.stock_code, order.order_price,
                             prev_close=float(prev_close),
                             is_st=bool(meta.get('is_st', False)))
            # 跌停卖不出/涨停买不回是市场状态, 如实拒绝并标注, 不冒充已平仓
            if side == 'sell' and not t.can_sell and t.reason == 'limit_down':
                return {'passed': False, 'reason': '跌停无法卖出平仓',
                        'warnings': warnings, 'error_code': 'LIMIT_DOWN'}
            if side == 'cover' and not t.can_buy and t.reason == 'limit_up':
                return {'passed': False, 'reason': '涨停无法买入平空',
                        'warnings': warnings, 'error_code': 'LIMIT_UP'}
        else:
            warnings.append("prev_close缺失, 未查涨跌停")
        return {'passed': True, 'reason': '平仓豁免通道', 'warnings': warnings,
                'closing_exempt': True}

    def emergency_liquidate(self, reason: str = "", account_id: str = None) -> Dict[str, Any]:
        """紧急平仓: 为全部可用持仓生成平仓单并提交 (批次7)。

        旧版只撤单+熔断不卖, 持仓原样锁死。现: 多头生成 SELL、
        空头生成 COVER, 量=available_quantity (T+1可用), 价=现价;
        现价缺失的持仓如实跳过登记, 不编造价格。平仓单走豁免通道,
        熔断状态下仍可提交。
        """
        import uuid
        result = {'orders': [], 'submitted': 0, 'skipped': []}
        try:
            from core.trading.account_manager import AccountManager
            account_manager = self.service_container.try_resolve(AccountManager)
            if account_manager is None:
                account_manager = self.service_container.resolve(AccountManager)
            accounts = ([account_manager.get_account(account_id)] if account_id
                        else account_manager.get_all_accounts())
            for account in [a for a in accounts if a]:
                positions = account_manager.get_account_positions(account.account_id) or []
                for pos in positions:
                    _avail = getattr(pos, 'available_quantity', None)
                    if _avail is None and getattr(self, '_trading_mode', 'paper') == 'live':
                        result['skipped'].append(
                            {'stock_code': pos.stock_code, 'reason': '可用量未知(live不假设全可卖)'})
                        continue
                    avail = int(_avail if _avail is not None
                                else getattr(pos, 'quantity', 0) or 0)
                    price = float(getattr(pos, 'current_price', 0) or 0)
                    if avail <= 0:
                        result['skipped'].append(
                            {'stock_code': pos.stock_code, 'reason': '可用量为0(T+1或已冻结)'})
                        continue
                    if price <= 0:
                        result['skipped'].append(
                            {'stock_code': pos.stock_code, 'reason': '现价缺失, 不编造平仓价'})
                        continue
                    side = str(getattr(getattr(pos, 'side', None), 'value',
                                       getattr(pos, 'side', 'long'))).lower()
                    order = Order(
                        order_id=f"EMERG-{uuid.uuid4().hex[:12]}",
                        strategy_id='emergency_liquidation',
                        asset_type=getattr(pos, 'asset_type', AssetType.STOCK_A),
                        stock_code=pos.stock_code,
                        order_type=OrderType.COVER if side == 'short' else OrderType.SELL,
                        order_category=OrderCategory.LIMIT,
                        order_price=price, order_quantity=avail,
                        order_status=OrderStatus.PENDING,
                        create_time=datetime.now(), update_time=datetime.now(),
                        account_id=account.account_id,
                        metadata={'emergency_liquidation': True, 'reason': reason})
                    exec_result = self.submit_order(order)
                    result['orders'].append(
                        {'order_id': order.order_id, 'stock_code': pos.stock_code,
                         'quantity': avail, 'price': price,
                         'status': str(getattr(getattr(exec_result, 'status', None),
                                               'value', getattr(exec_result, 'status', '')))})
                    result['submitted'] += 1
            logger.critical(f"紧急平仓已生成{result['submitted']}笔平仓单, "
                            f"跳过{len(result['skipped'])}笔: {reason}")
        except Exception as e:
            logger.critical(f"紧急平仓生成失败: {e}")
            result['error'] = str(e)
        return result

    def _pre_trade_risk_check(self, order: Order) -> Dict[str, Any]:
        """
        交易前风控预检查（P0-2修复）
        
        在订单提交前进行风控检查，确保符合风控规则
        
        Args:
            order: 订单对象
            
        Returns:
            Dict[str, Any]: 包含 'passed' 和 'reason' 的检查结果
        """
        try:
            _is_live = getattr(self, '_trading_mode', 'paper') == 'live'
            # 批次7 平仓豁免通道: 熔断/资金/集中度/止损触发四重拦截
            # 曾全拦卖出, 把亏损持仓锁死。卖量<=可用持仓的平仓只查
            # 数量/T+1/涨跌停, 其余风控一律不拦。
            _closing, _avail, _closing_err = self._closing_position(order)
            if _closing and _closing_err is None:
                return self._closing_exempt_check(order, _avail)
            if _closing_err is not None and _is_live:
                return {'passed': False,
                        'reason': f'实盘平仓持仓核验失败, 拒绝报单: {_closing_err}',
                        'warnings': [], 'error_code': 'POSITION_UNVERIFIED'}
            # 熔断只拦开仓 (含超卖/开空), 即使风控开关关闭也不放行开仓
            if self.is_halted():
                return {'passed': False, 'reason': '风控熔断中, 已暂停开仓受理(平仓豁免)', 'warnings': [], 'error_code': 'RISK_HALTED'}

            # R258-P0: 风控开关 (trading_service.set_mode 经 set_trading_mode 联动下发)。
            # 关闭时快速放行, 不执行任何风控检查 (backtest 显式关闭用, 默认开启)
            if not getattr(self, '_risk_control_enabled', True):
                # 批次4: live 禁止关风控放行 (set_trading_mode 本已强制开启,
                # 此处防属性被绕过后 fail-open)
                if _is_live:
                    return {'passed': False, 'reason': '实盘模式风控被禁用, 拒绝报单',
                            'warnings': [], 'error_code': 'RISK_CONTROL_DISABLED_LIVE'}
                return {'passed': True, 'reason': '风控已禁用 (enable_risk_control=False)', 'warnings': []}

            result = {'passed': True, 'reason': '', 'warnings': []}
            
            try:
                from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
                # R252-F1: 使用 try_resolve 而非 resolve —— EnhancedRiskMonitor 未注册时
                # resolve 会抛 ValueError 导致所有订单被风控误拒, try_resolve 失败返回 None 跳过增强风控
                risk_monitor = self.service_container.try_resolve(EnhancedRiskMonitor)
                # 批次4: live 风控不可用 = 拒绝 (paper 仍降级基础检查)
                if _is_live and not (risk_monitor and hasattr(risk_monitor, 'check_order_risk')):
                    return {'passed': False, 'reason': '实盘增强风控不可用, 拒绝报单',
                            'warnings': [], 'error_code': 'RISK_MONITOR_UNAVAILABLE'}

                if risk_monitor and hasattr(risk_monitor, 'check_order_risk'):
                    # R268-F1: 同步账户实时持仓 → 集中度检查数据源。
                    # 不打通则 _current_positions 恒空 → 集中度限制永不执行。
                    if not self._sync_positions_to_risk_monitor(risk_monitor, order.account_id) and _is_live:
                        return {'passed': False, 'reason': '实盘持仓同步风控失败, 拒绝报单',
                                'warnings': [], 'error_code': 'POSITION_SYNC_FAILED'}
                    risk_result = risk_monitor.check_order_risk(order)
                    _warns = risk_result.get('warnings') or []
                    result['warnings'].extend(_warns)
                    if _is_live and any('concentration_unknown' in str(w) for w in _warns):
                        return {'passed': False, 'reason': '实盘集中度分母未知, 拒绝开仓',
                                'warnings': result['warnings'],
                                'error_code': 'CONCENTRATION_UNKNOWN'}
                    if not risk_result.get('passed', False):  # 缺字段拒绝,不默认放行
                        result['passed'] = False
                        result['reason'] = risk_result.get('reason', '风控检查未通过')
                        logger.warning(f"风控检查拒绝订单: {order.order_id}, 原因: {result['reason']}")
                        return result
                        
            except ImportError:
                if _is_live:
                    return {'passed': False, 'reason': '实盘增强风控不可用, 拒绝报单',
                            'warnings': [], 'error_code': 'RISK_MONITOR_UNAVAILABLE'}
                logger.debug("EnhancedRiskMonitor不可用，跳过高级风控检查")
            except Exception as e:
                # 批次4: live 风控异常拒绝; paper 降级基础检查 (R252-F1)
                if _is_live:
                    logger.critical(f"实盘高级风控异常, 拒绝报单: {order.order_id}, 错误: {e}")
                    return {'passed': False, 'reason': f'实盘风控检查异常, 拒绝报单: {e}',
                            'warnings': [], 'error_code': 'RISK_CHECK_FAILED'}
                logger.warning(f"高级风控检查异常，降级跳过（不阻断交易）: {order.order_id}, 错误: {e}")
            
            try:
                from core.trading.account_manager import AccountManager
                account_manager = self.service_container.resolve(AccountManager)
                
                # 批次4 错账户: default/不存在账户禁止跳过资金检查后
                # 降级首账户; 策略显式默认账户在 _resolve 阶段处理,
                # 但风控必须针对最终账户 —— 此处订单账户无效即拒绝,
                # 调用方须先把显式账户写入订单。
                if not order.account_id or order.account_id == "default":
                    return {'passed': False,
                            'reason': '订单账户未指定(default), 禁止猜账户报单',
                            'warnings': [], 'error_code': 'ACCOUNT_NOT_SPECIFIED'}
                account = account_manager.get_account(order.account_id)
                if not account:
                    return {'passed': False,
                            'reason': f'订单账户不存在: {order.account_id}',
                            'warnings': [], 'error_code': 'ACCOUNT_NOT_FOUND'}
                if True:
                        order_value = order.order_price * order.order_quantity
                        
                        # R268-F4: 修复资金检查 fail-open —— 原 `and account.available_cash` 使
                        # 可用资金为 0/None 时跳过校验 (0 资金也可下单)。0 → 拒绝, None → 告警。
                        # R273-F1: 原 hasattr(account, 'available_cash') 恒 False (真实 Account
                        # dataclass 仅有 available_balance, account_models.py:72) → 校验整体跳过。
                        # 现双字段兼容: 属性存在 → 直接用 (None = 资金未知 → 告警);
                        # 属性不存在 → 回退 available_balance (真实 Account 路径)。
                        if hasattr(account, 'available_cash'):
                            available_funds = account.available_cash
                        else:
                            available_funds = getattr(account, 'available_balance', None)
                        if available_funds is None:
                            if _is_live:
                                return {'passed': False,
                                        'reason': '实盘账户可用资金未知, 拒绝报单',
                                        'warnings': [], 'error_code': 'FUNDS_UNKNOWN'}
                            result['warnings'].append("账户可用资金未知，无法校验资金充足性")
                        elif order_value > available_funds:
                            result['passed'] = False
                            result['reason'] = f"资金不足: 需要{order_value:.2f}, 可用{available_funds:.2f}"
                            return result
                        
                        if hasattr(account, 'position_limit') and account.position_limit:
                            # R268-F4: get_positions_by_account 在 AccountManager 中不存在
                            # (account_manager.py:604 实际方法为 get_account_positions) →
                            # AttributeError 被下方 :821 捕获 → 误拒所有设置了 position_limit 的账户。
                            positions = account_manager.get_account_positions(account.account_id)
                            if len(positions) >= account.position_limit:
                                result['warnings'].append(f"持仓数量接近限制: {len(positions)}/{account.position_limit}")
                                
            except Exception as e:
                logger.critical(f"账户风控检查异常，订单被拒绝: {order.order_id}, 错误: {e}")
                return {'passed': False, 'reason': f'账户风控检查异常，订单被拒绝: {str(e)}', 'warnings': [], 'error_code': 'RISK_CHECK_FAILED'}
            
            if order.order_quantity <= 0:
                result['passed'] = False
                result['reason'] = f"订单数量无效: {order.order_quantity}"
                return result
            
            if order.order_price <= 0:
                result['passed'] = False
                result['reason'] = f"订单价格无效: {order.order_price}"
                return result
            # 集成核心风控模块 - 止损/止盈检查 (P0-4修复 + R269-D3 止损空转 + R270 止盈融入)
            try:
                from core.risk_control import RiskControlStrategy
                risk_ctrl = RiskControlStrategy()
                entry_price = self._get_avg_entry_price(order.account_id, order.stock_code)
                if getattr(self, '_entry_lookup_failed', False):
                    # 取数失败 != 无持仓: 实盘止损门不得静默消失
                    if _is_live:
                        return {'passed': False, 'reason': '实盘持仓入场价未知, 拒绝开仓',
                                'warnings': [], 'error_code': 'POSITION_UNKNOWN'}
                    result['warnings'].append('持仓入场价未知, 止损止盈检查未评估(paper)')
                if entry_price is not None and entry_price > 0:
                    position = self._get_position(order.account_id, order.stock_code)
                    if getattr(self, '_position_lookup_failed', False) and _is_live:
                        return {'passed': False, 'reason': '实盘持仓数量未知, 拒绝开仓',
                                'warnings': [], 'error_code': 'POSITION_UNKNOWN'}
                    # R269-D3: 修复止损检查空转 —— 原 stop_loss_levels 唯一填充点
                    # calculate_stop_loss (risk_control.py:135) 全库零调用 → 恒空 →
                    # check_stop_loss_trigger (risk_control.py:163-165) 恒放行。
                    # 此处先填充动态止损价 (PositionRiskMonitor 自适应优先, 降级保守值)。
                    if position != 0:
                        self._fill_stop_loss_level(risk_ctrl, order, entry_price, position, result['warnings'])
                    triggered, reason = risk_ctrl.check_stop_loss_trigger(
                        asset=order.stock_code,
                        position=position,
                        entry_price=entry_price,
                        current_price=order.order_price,
                        current_time=order.create_time
                    )
                    if triggered:
                        result['passed'] = False
                        result['reason'] = f"风控止损触发: {reason}"
                        return result
                    # R270: 止盈检查 (对称于止损, 激活 AdaptiveTakeProfit 生产消费)
                    if position != 0:
                        self._fill_take_profit_level(risk_ctrl, order, entry_price, position, result['warnings'])
                    tp_triggered, tp_reason = risk_ctrl.check_take_profit_trigger(
                        asset=order.stock_code,
                        position=position,
                        entry_price=entry_price,
                        current_price=order.order_price,
                        current_time=order.create_time
                    )
                    if tp_triggered:
                        result['passed'] = False
                        result['reason'] = f"风控止盈触发: {tp_reason}"
                        return result
            except ImportError:
                if _is_live:
                    return {'passed': False, 'reason': '实盘止损风控不可用, 拒绝开仓',
                            'warnings': [], 'error_code': 'RISK_MONITOR_UNAVAILABLE'}
                logger.debug("RiskControlStrategy不可用，跳过止损/止盈风控检查")
            except Exception as e:
                if _is_live:
                    return {'passed': False, 'reason': f'实盘止损风控异常, 拒绝开仓: {e}',
                            'warnings': [], 'error_code': 'RISK_CHECK_FAILED'}
                logger.warning(f"风控止损/止盈检查异常(paper降级): {e}")
            from core.quant_rules import risk_limits as _rl
            max_order_value = _rl('live')['max_single_order_value']
            order_value = order.order_price * order.order_quantity
            if order_value > max_order_value:
                # 单笔上限硬拒(此前只警告,paper无硬上限);平仓已在函数头豁免
                return {'passed': False,
                        'reason': f'单笔订单金额超上限: {order_value:.2f} > {max_order_value:.2f}',
                        'warnings': result['warnings'],
                        'error_code': 'MAX_SINGLE_ORDER_VALUE'}
            
            if result['warnings']:
                logger.info(f"订单风控检查通过但有警告: {order.order_id}, 警告: {result['warnings']}")
            else:
                logger.debug(f"订单风控检查通过: {order.order_id}")
            
            return result
            
        except Exception as e:
            logger.critical(f"交易前风控检查异常，订单被拒绝: {order.order_id}, 错误: {e}")
            return {'passed': False, 'reason': f'风控检查异常，订单被拒绝: {str(e)}', 'warnings': [], 'error_code': 'RISK_CHECK_FAILED'}
    def _fill_stop_loss_level(self, risk_ctrl, order, entry_price: float, position: float, warnings=None) -> None:
        """R269-D3: 为 check_stop_loss_trigger 填充动态止损价 (修复止损空转)。

        优先使用 PositionRiskMonitor (AdaptiveStopLoss 五路融合, 需 K 线行情,
        数据不可用时降级固定比例); 组件不可用时降级 RiskControlStrategy 保守计算。
        仅填充不阻断 —— 填充失败由 check_stop_loss_trigger 固定比例兜底。
        """
        try:
            stop_price = None
            try:
                from core.trading.position_risk_monitor import PositionRiskMonitor
                monitor = None
                try:
                    if self.service_container is not None:
                        monitor = self.service_container.try_resolve(PositionRiskMonitor)
                except Exception:
                    monitor = None
                if monitor is None:
                    monitor = PositionRiskMonitor(self.service_container)
                stop_price = monitor.get_dynamic_stop_price(
                    stock_code=order.stock_code,
                    current_price=entry_price,
                    position=position,
                )
                if warnings is not None and getattr(monitor,'last_degraded',None):
                    warnings.append(f"动态止损降级({monitor.last_degraded}), 组件={getattr(monitor,'last_components',[])}")
            except Exception as e:
                logger.debug(f"自适应止损不可用, 降级 RiskControlStrategy: {e}")
            if stop_price is None or stop_price <= 0:
                # 降级: 保守默认波动率 (calculate_stop_loss risk_metrics 有缺省兜底)
                stop_price = risk_ctrl.calculate_stop_loss(
                    asset=order.stock_code,
                    price=entry_price,
                    position=position,
                    risk_metrics={}  # 缺指标走5%保守分支, 不编造vol/beta冒充保守,
                )
            if stop_price and stop_price > 0:
                risk_ctrl.stop_loss_levels[order.stock_code] = float(stop_price)
        except Exception as e:
            logger.warning(f"填充止损水平失败(将由 check_stop_loss_trigger 兜底): {e}")

    def _fill_take_profit_level(self, risk_ctrl, order, entry_price: float, position: float, warnings=None) -> None:
        """R270: 为 check_take_profit_trigger 填充动态止盈价 (激活 AdaptiveTakeProfit 能力)。

        优先使用 PositionRiskMonitor.get_dynamic_take_profit (需 K 线行情,
        数据不可用时降级固定比例); 组件不可用时降级 RiskControlStrategy 保守计算。
        仅填充不阻断 —— 填充失败由 check_take_profit_trigger 固定比例兜底。
        """
        try:
            tp_price = None
            try:
                from core.trading.position_risk_monitor import PositionRiskMonitor
                monitor = None
                try:
                    if self.service_container is not None:
                        monitor = self.service_container.try_resolve(PositionRiskMonitor)
                except Exception:
                    monitor = None
                if monitor is None:
                    monitor = PositionRiskMonitor(self.service_container)
                tp_price = monitor.get_dynamic_take_profit(
                    stock_code=order.stock_code,
                    current_price=entry_price,
                    position=position,
                )
                if warnings is not None and getattr(monitor,'last_degraded',None):
                    warnings.append(f"动态止盈降级({monitor.last_degraded}), 组件={getattr(monitor,'last_components',[])}")
            except Exception as e:
                logger.debug(f"自适应止盈不可用, 降级 RiskControlStrategy: {e}")
            if tp_price is None or tp_price <= 0:
                # 降级: 保守默认波动率 (calculate_take_profit risk_metrics 有缺省兜底)
                tp_price = risk_ctrl.calculate_take_profit(
                    asset=order.stock_code,
                    price=entry_price,
                    position=position,
                    risk_metrics={}  # 缺指标走5%保守分支, 不编造vol/beta冒充保守,
                )
            if tp_price and tp_price > 0:
                risk_ctrl.take_profit_levels[order.stock_code] = float(tp_price)
        except Exception as e:
            logger.warning(f"填充止盈水平失败(将由 check_take_profit_trigger 兜底): {e}")

    def _pending_exposures(self, account_id):
        """L10 在途委托未成交余量敞口: 只计SUBMITTED/PARTIALLY的
        买入/开空余量, pending卖单不抵扣(可撤可失败不保守)。"""
        try:
            out = []
            for o in self.repository.get_active_orders(account_id) or []:
                st = str(getattr(o.order_status, 'value', o.order_status)).lower()
                if st not in ('submitted', 'partially_filled'):
                    continue
                side = str(getattr(o.order_type, 'value', o.order_type)).lower()
                if side in ('sell', 'cover', 'close', 'close_long',
                            'close_short', 'reduce'):
                    continue
                remain = int(o.order_quantity or 0) - int(o.filled_quantity or 0)
                if remain <= 0:
                    continue
                if not o.order_price:
                    # 在途余量价格未知=敞口未知, 跳过会低估集中度假放行
                    raise ValueError(f"在途委托价格未知: {o.stock_code}")
                v = remain * float(o.order_price)
                out.append({'stock_code': o.stock_code,
                            'value': -v if side == 'short' else v})
            return out
        except Exception as e:
            # 异常返回空=在途敞口清零, 集中度低估假放行; 上抛由同步层判失败
            logger.warning(f"在途敞口计算失败: {e}")
            raise

    def _sync_positions_to_risk_monitor(self, risk_monitor, account_id: str) -> bool:
        """同步持仓+总资产+现金到风控监控器 (集中度分母含现金, 批次7)。

        返回是否同步成功; live 同步失败由调用方拒绝开仓 (旧版静默
        降级跳过, 集中度数据源恒空=限制永不执行)。
        """
        try:
            if not account_id or not hasattr(risk_monitor, 'update_portfolio_positions'):
                return False
            from core.trading.account_manager import AccountManager
            account_manager = self.service_container.try_resolve(AccountManager)
            if not account_manager:
                return False
            positions = account_manager.get_account_positions(account_id) or []
            account = account_manager.get_account(account_id)
            def _f(v):
                try:
                    return float(v or 0)
                except (TypeError, ValueError):
                    return 0.0
            total_assets = _f(getattr(account, 'total_assets', 0)) if account else 0.0
            cash = _f(getattr(account, 'available_balance', 0)) if account else 0.0
            risk_monitor.update_portfolio_positions([
                {
                    'stock_code': p.stock_code,
                    'quantity': p.quantity,
                    'price': (p.current_price or p.open_price
                              or getattr(p, 'cost_price', None)),
                    'side': str(getattr(getattr(p, 'side', None), 'value',
                                        getattr(p, 'side', 'long'))).lower(),
                }
                for p in positions
            ], total_assets=total_assets or None, cash=cash,
                pending_orders=self._pending_exposures(account_id))
            return True
        except Exception as e:
            logger.warning(f"同步持仓到风控监控器失败: {e}")
            return False

    def _get_trading_interface_for_account(self, account: Account) -> Optional[TradingInterface]:
        """
        根据账号获取交易接口（带缓存）
        Args:
            account: 账号对象
        Returns:
            TradingInterface: 交易接口，如果无法获取则返回 None
        """
        try:
            # 检查缓存(命中须复查连接态,已断开接口不得复用下单)
            if account.account_id in self._account_interface_cache:
                cached = self._account_interface_cache[account.account_id]
                if self._interface_disconnected(cached):
                    logger.warning(f"账户 {account.account_id} 缓存交易接口已断开,注销")
                    self.clear_trading_interface(account.account_id)
                    return None
                return cached
            # 创建交易接口
            trading_interface = self._create_trading_interface_for_account(account)
            if trading_interface:
                # 缓存交易接口
                self._account_interface_cache[account.account_id] = trading_interface
                logger.info(f"为账号 {account.account_id} 创建并缓存交易接口")
            return trading_interface
        except Exception as e:
            logger.error(f"获取账号 {account.account_id} 的交易接口失败: {e}")
            return None
    def _create_trading_interface_for_account(self, account: Account) -> Optional[TradingInterface]:
        """
        为账号创建交易接口
        Args:
            account: 账号对象
        Returns:
            TradingInterface: 交易接口，如果无法创建则返回 None
        """
        try:
            # 延迟导入交易接口类（避免模块导入链加载 C 扩展 SDK；导入失败由外层 except 兜底返回 None）
            from core.trading.interfaces.xtp_trading_interface import XTPTradingInterface
            from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
            from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface

            trading_interface_type = account.trading_interface_type

            if trading_interface_type == TradingInterfaceType.MOCK:
                logger.warning(f"账号 {account.account_id} 配置为模拟交易接口(MOCK)，已弃用模拟接口，下单功能不可用")
                return None

            elif trading_interface_type == TradingInterfaceType.XTP:
                interface = XTPTradingInterface()
                interface.account_id = account.xtp_account_id
                interface.password = account.xtp_password
                interface.server_address = account.xtp_server_address

            elif trading_interface_type == TradingInterfaceType.XTP_PRO:
                interface = XTPProTradingInterface()
                interface.account_id = account.xtp_account_id
                interface.password = account.xtp_password
                interface.server_address = account.xtp_server_address

            elif trading_interface_type == TradingInterfaceType.CTP:
                interface = CTPTradingInterface()
                interface.broker_id = account.ctp_broker_id
                interface.investor_id = account.ctp_investor_id
                interface.password = account.ctp_password
                interface.trade_front = account.ctp_trade_front
                interface.quote_front = account.ctp_quote_front
                interface.app_id = account.ctp_app_id
                interface.auth_code = account.ctp_auth_code
                interface.product_info = account.ctp_product_info

            elif trading_interface_type == TradingInterfaceType.MINIQMT:
                from core.trading.interfaces.miniqmt_trading_interface import MiniQMTConfig, MiniQMTTradingInterface
                config = MiniQMTConfig()
                config.account_id = account.miniqmt_account_id if hasattr(account, 'miniqmt_account_id') else account.account_id
                config.password = account.miniqmt_password if hasattr(account, 'miniqmt_password') else ""
                config.ip = account.miniqmt_ip if hasattr(account, 'miniqmt_ip') else "127.0.0.1"
                config.port = account.miniqmt_port if hasattr(account, 'miniqmt_port') else 58610
                config.userdata_path = getattr(account, 'miniqmt_userdata_path', '') or ''
                config.session_id = int(getattr(account, 'miniqmt_session_id', 0) or 0)
                interface = MiniQMTTradingInterface(config)

            else:
                logger.warning(f"未知的交易接口类型: {trading_interface_type.value}，无法创建交易接口")
                return None

            # 初始化交易接口
            try:
                if interface.connect():
                    logger.info(f"账号 {account.account_id} 的交易接口连接成功")
                    if interface.login():
                        logger.info(f"账号 {account.account_id} 的交易接口登录成功")
                    else:
                        logger.warning(f"账号 {account.account_id} 的交易接口登录失败")
                else:
                    logger.warning(f"账号 {account.account_id} 的交易接口连接失败")
            except Exception as e:
                logger.error(f"账号 {account.account_id} 的交易接口初始化失败: {e}")

            return interface

        except Exception as e:
            logger.error(f"为账号 {account.account_id} 创建交易接口失败: {e}")
            return None

    # ---------- 批次4: 接口身份 / 结果归一 / 状态映射 ----------
    @staticmethod
    def _interface_identity(trading_interface) -> str:
        """显式身份契约判读 (is True 才认, MagicMock 属性不算数):
        'simulated' / 'real' / 'unknown'。不再靠类名猜真实接口。"""
        if trading_interface is None:
            return 'unknown'
        if (getattr(trading_interface, 'is_simulated', False) is True
                or getattr(trading_interface, '_is_mock_interface', False) is True
                or getattr(trading_interface, '_simulation_mode', False) is True):
            return 'simulated'
        if getattr(trading_interface, 'is_real_broker', False) is True:
            return 'real'
        return 'unknown'

    def _mode_gate_error(self, trading_interface) -> Optional[str]:
        """模式闸门 fail-closed: live 只放真实券商; 非 live 只放显式模拟;
        未知身份一律拒绝。返回 None=放行, 否则拒绝原因。"""
        identity = self._interface_identity(trading_interface)
        mode = getattr(self, '_trading_mode', 'paper')
        if mode == 'live':
            if identity != 'real':
                return (f"实盘模式拒绝{identity}接口报单"
                        f"({type(trading_interface).__name__}), 仅真实券商接口可报单")
            return None
        if identity == 'real':
            return "非实盘模式禁止真实接口下单（需显式切换实盘模式）"
        if identity == 'unknown':
            return (f"接口身份未知({type(trading_interface).__name__}), "
                    "未声明 is_simulated/is_real_broker, fail-closed 拒绝")
        return None

    @staticmethod
    def _normalize_submit_result(order, result, identity: str) -> ExecutionResult:
        """报单结果归一: 模拟→SIMULATED+SIM-标记; SUCCESS 无真实单号→
        UNKNOWN; 模拟接口回 SUCCESS 一律降 SIMULATED。"""
        if result is None:
            return ExecutionResult(
                order_id=order.order_id, status=ExecutionStatus.UNKNOWN,
                message="接口无返回, 结果未知, 禁止重复报单",
                error_code="NO_RESULT", details={"operation": "submit"})
        details = dict(getattr(result, 'details', None) or {})
        details.setdefault('operation', 'submit')
        simulated = (identity == 'simulated'
                     or getattr(result, 'simulated', False) is True
                     or details.get('simulated') is True)
        status = result.status
        exchange_id = getattr(result, 'exchange_order_id', None)
        from core.trading.trading_types import is_valid_exchange_order_id
        if not is_valid_exchange_order_id(exchange_id):
            exchange_id = None
        if simulated:
            details['simulated'] = True
            if status == ExecutionStatus.SUCCESS:
                status = ExecutionStatus.SIMULATED
            if exchange_id and not str(exchange_id).startswith('SIM-'):
                exchange_id = f"SIM-{exchange_id}"
        elif status == ExecutionStatus.SUCCESS and not exchange_id:
            status = ExecutionStatus.UNKNOWN
        return ExecutionResult(
            order_id=result.order_id or order.order_id, status=status,
            message=result.message or "",
            exchange_order_id=exchange_id,
            error_code=(getattr(result, 'error_code', None)
                        or ("NO_EXCHANGE_ORDER_ID"
                            if status == ExecutionStatus.UNKNOWN else None)),
            details=details, simulated=simulated)

    def _apply_submit_result(self, order, account, result) -> None:
        """结果→订单状态映射: PENDING/TIMEOUT/UNKNOWN 保持 SUBMITTED
        (结果未定, 禁止标 REJECTED 后重报); REJECTED/FAILED 才终态。"""
        order.update_time = datetime.now()
        order.metadata = dict(order.metadata or {})
        if result.exchange_order_id:
            order.metadata['exchange_order_id'] = result.exchange_order_id
        order.metadata['account_id'] = account.account_id
        order.metadata['simulated'] = bool(getattr(result, 'simulated', False))
        # execution_boundary 生产接线: 回执分类落盘, UI 按此渲染不冒充
        try:
            from core.execution_boundary import receipt_for_result
            receipt = receipt_for_result(order, result)
            order.metadata['execution_boundary'] = receipt.status.value
            order.metadata['execution_label'] = receipt.user_label
        except Exception as e:
            logger.warning(f"execution_boundary 回执分类失败: {e}")
            order.metadata['execution_boundary'] = 'not_submitted'
        if result.status in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED,
                             ExecutionStatus.PENDING, ExecutionStatus.TIMEOUT,
                             ExecutionStatus.UNKNOWN):
            order.order_status = OrderStatus.SUBMITTED
            order.execute_time = datetime.now()
            if result.status in (ExecutionStatus.PENDING, ExecutionStatus.TIMEOUT,
                                 ExecutionStatus.UNKNOWN):
                order.error_message = result.message
                order.error_code = result.error_code
        elif result.status == ExecutionStatus.REJECTED:
            order.order_status = OrderStatus.REJECTED
            order.error_message = result.message
            order.error_code = result.error_code
        else:  # FAILED
            order.order_status = OrderStatus.FAILED
            order.error_message = result.message
            order.error_code = result.error_code

    def _submit_gate(self, order) -> Optional[ExecutionResult]:
        """状态机+幂等闸门: 仅 PENDING 可报; 同 order/client 键重复拒绝。"""
        if order.order_status != OrderStatus.PENDING:
            return ExecutionResult(
                order_id=order.order_id, status=ExecutionStatus.FAILED,
                message=(f"订单状态 {order.order_status.value} 不可重复报单"
                         "（幂等闸门）"),
                error_code="DUPLICATE_SUBMIT",
                details={"operation": "submit",
                         "existing_status": order.order_status.value})
        keys = {f"order:{order.order_id}"}
        client_id = (getattr(order, 'client_order_id', None)
                     or (order.metadata or {}).get('client_order_id'))
        if client_id:
            keys.add(f"client:{order.account_id}:{client_id}")
        import threading as _th
        lock = getattr(self, '_submitted_keys_lock', None)
        if lock is None:
            lock = self._submitted_keys_lock = _th.Lock()
        with lock:  # check-add原子,防并发双报
            seen = getattr(self, '_submitted_keys', None)
            if seen is None:
                seen = self._submitted_keys = set()
            if keys & seen:
                return ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.FAILED,
                    message="重复报单被幂等闸门拒绝（client_order_id/order_id 已报）",
                    error_code="DUPLICATE_SUBMIT",
                    details={"operation": "submit"})
            seen |= keys
            order.metadata['_submit_keys'] = sorted(keys)
        return None

    def _release_submit_keys(self, order) -> None:
        """报单前失败(未发出)释放占键,合法重试不被误杀;已发出/未知不释放。"""
        keys = (order.metadata or {}).pop('_submit_keys', None)
        if not keys:
            return
        lock = getattr(self, '_submitted_keys_lock', None)
        seen = getattr(self, '_submitted_keys', set())
        if lock is not None:
            with lock:
                seen -= set(keys)
        else:
            seen -= set(keys)

    def submit_order(self, order: Order) -> ExecutionResult:
        """提交订单 (批次4 fail-closed: 账户/风控/接口身份/结果归一)"""
        try:
            logger.info(f"开始提交订单: {order.order_id} ({order.asset_type.value})")

            validation_error = self._validate_order_integrity(order)
            if validation_error:
                logger.error(f"订单完整性验证失败: {order.order_id} - {validation_error}")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"订单完整性验证失败: {validation_error}",
                    error_code="ORDER_VALIDATION_FAILED"
                )

            # 状态机+幂等闸门 (SUBMITTED 等状态禁止再 submit)
            gate = self._submit_gate(order)
            if gate is not None:
                logger.warning(f"幂等闸门拒绝: {order.order_id} - {gate.message}")
                return gate

            # 先解析显式账户 (订单账户或策略显式默认账户, 禁止首账户降级),
            # 写回订单后风控针对最终账户检查
            account = self._resolve_account_for_order(order)
            if not account:
                self._release_submit_keys(order)
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message="无法解析订单使用的账号（禁止降级首账户）",
                    error_code="ACCOUNT_NOT_FOUND"
                )
            order.account_id = account.account_id

            risk_check_result = self._pre_trade_risk_check(order)
            if not risk_check_result['passed']:
                logger.warning(f"交易前风控检查未通过: {order.order_id} - {risk_check_result['reason']}")
                self._release_submit_keys(order)
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"风控检查未通过: {risk_check_result['reason']}",
                    error_code=risk_check_result.get('error_code', 'RISK_CHECK_FAILED')
                )

            # L9 资金冻结预留: 买入开仓报单前原子冻结 价*量+预估费用,
            # 防批量/并发重复通过同一可用资金。冻结失败即拒绝。
            reserve_error = self._reserve_order_funds(order, account)
            if reserve_error:
                self._release_submit_keys(order)
                return ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.FAILED,
                    message=reserve_error, error_code="FUNDS_RESERVE_FAILED")
            trading_interface = self._get_trading_interface_for_account(account)
            if not trading_interface:
                self._release_reserved_funds(order)
                self._release_submit_keys(order)
                logger.error(f"无法获取账号 {account.account_id} 的交易接口")
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"无法获取账号 {account.account_id} 的交易接口",
                    error_code="INTERFACE_NOT_FOUND"
                )

            gate_error = self._mode_gate_error(trading_interface)
            if gate_error:
                self._release_reserved_funds(order)
                self._release_submit_keys(order)
                logger.error(f"订单 {order.order_id} 被模式闸门拦截: {gate_error}")
                order.order_status = OrderStatus.REJECTED
                order.error_message = gate_error
                order.update_time = datetime.now()
                self.repository.update_order(order)
                return ExecutionResult(
                    order_id=order.order_id,
                    status=ExecutionStatus.FAILED,
                    message=gate_error,
                    error_code="MODE_BLOCKED"
                )

            health = self._interface_health.get(order.asset_type)
            if health:
                health["total_requests"] = health.get("total_requests", 0) + 1

            # 报单前落 SUBMITTED: 落盘失败拒绝报单(迭代71 P0: 此前不查返回值,
            # DB故障时库中仍PENDING,重启/重试可重复报单)
            order.order_status = OrderStatus.SUBMITTED
            order.update_time = datetime.now()
            if not self._persist_order(order):
                order.order_status = OrderStatus.PENDING
                self._release_reserved_funds(order)
                self._release_submit_keys(order)
                return ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.FAILED,
                    message="报单前状态落盘失败,拒绝报单防重复下单",
                    error_code="PERSIST_FAILED",
                    details={"degraded": True, "reconciliation_required": True})

            identity = self._interface_identity(trading_interface)
            try:
                raw_result = trading_interface.submit_order(order)
            except Exception as e:
                # 已发出与否未知: UNKNOWN, 保持 SUBMITTED, 禁止重报
                logger.error(f"接口报单异常, 结果未知: {order.order_id} - {e}")
                raw_result = ExecutionResult(
                    order_id=order.order_id, status=ExecutionStatus.UNKNOWN,
                    message=f"报单异常结果未知: {e}",
                    error_code="SUBMIT_EXCEPTION",
                    details={"operation": "submit"})
            result = self._normalize_submit_result(order, raw_result, identity)
            self._apply_submit_result(order, account, result)
            if not self._persist_order(order):
                result.details = {**(result.details or {}), 'degraded': True,
                                  'persist_pending': True,
                                  'reconciliation_required': True}
                result.message = (result.message + "（报单后落盘失败,待对账,禁止重报）").strip()

            if result.status in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                if health:
                    health["consecutive_failures"] = 0
                logger.info(
                    f"订单报单结果: {order.order_id} status={result.status.value} "
                    f"simulated={result.simulated} -> {result.exchange_order_id}, "
                    f"账号: {account.account_id}")
                # order.executed 只在真实成交记账时发布, 报单受理不冒充成交
                self.event_bus.publish('order_submitted_success',
                    order_id=order.order_id,
                    exchange_order_id=result.exchange_order_id,
                    asset_type=order.asset_type.value,
                    account_id=account.account_id,
                    simulated=result.simulated,
                )
            else:
                if health and result.status in (ExecutionStatus.FAILED,
                                                ExecutionStatus.REJECTED):
                    health["failed_requests"] = health.get("failed_requests", 0) + 1
                    health["consecutive_failures"] = health.get("consecutive_failures", 0) + 1
                    health["last_error"] = result.message
                    if health["consecutive_failures"] >= self._max_retry_count:
                        health["circuit_breaker"] = True
                        logger.error(f"{order.asset_type.value} 接口连续失败 {health['consecutive_failures']} 次，触发熔断")
                        self.event_bus.publish('trading_interface_circuit_breaker',
                            asset_type=order.asset_type.value,
                            consecutive_failures=health["consecutive_failures"]
                        )
                logger.error(f"订单报单未成功: {order.order_id} status={result.status.value} - {result.message}, 账号: {account.account_id}")
                self.event_bus.publish('order_submitted_failed',
                    order_id=order.order_id,
                    error=result.message,
                    asset_type=order.asset_type.value,
                    account_id=account.account_id
                )
                if result.status in (ExecutionStatus.FAILED, ExecutionStatus.REJECTED):
                    self._release_reserved_funds(order)
                    self.repository.update_order(order)
            return result

        except Exception as e:
            logger.error(f"提交订单异常: {e}")
            return ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.FAILED,
                message=f"提交订单异常: {str(e)}",
                error_code="EXECUTION_ERROR"
            )

    def submit_orders_batch(self, orders: List[Order]) -> List[ExecutionResult]:
        """批量提交订单 (逐单走单笔 fail-closed 全链, 不预置 SUBMITTED)"""
        try:
            logger.info(f"开始批量提交订单: {len(orders)} 个订单")
            if not orders:
                return []
            results = [self.submit_order(order) for order in orders]
            success_orders = [r for r in results if r.status in
                              (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED)]
            failed_orders = [r for r in results if r not in success_orders]
            if success_orders:
                self.event_bus.publish('batch_orders_submitted_success',
                    count=len(success_orders),
                    order_ids=[r.order_id for r in success_orders]
                )
            if failed_orders:
                self.event_bus.publish('batch_orders_submitted_failed',
                    count=len(failed_orders),
                    order_ids=[r.order_id for r in failed_orders]
                )
            logger.info(f"批量订单提交完成: 成功 {len(success_orders)}, 失败 {len(failed_orders)}")
            return results
        except Exception as e:
            logger.error(f"批量提交订单异常: {e}")
            return [ExecutionResult(
                order_id=order.order_id,
                status=ExecutionStatus.FAILED,
                message=f"批量提交异常: {str(e)}",
                error_code="BATCH_EXECUTION_ERROR"
            ) for order in orders]

    def cancel_order(self, order_id: str) -> ExecutionResult:
        """取消订单"""
        try:
            logger.info(f"开始取消订单: {order_id}")

            # 1. 获取订单（遍历所有数据池）
            order = self.repository.get_order(order_id, asset_type=None, use_cache=False)
            if not order:
                logger.error(f"订单取消失败: {order_id} - 订单不存在，可能原因：")
                logger.error(f"  1. 订单创建时保存失败但ID已生成")
                logger.error(f"  2. 订单被保存到了错误的数据池")
                logger.error(f"  3. 订单已被删除")
                logger.error(f"  4. 数据库事务问题导致订单未持久化")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="订单不存在",
                    error_code="ORDER_NOT_FOUND"
                )

            # 2. 检查订单状态
            if order.is_completed:
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message=f"订单已完成，不能取消",
                    error_code="ORDER_COMPLETED"
                )

            # 部分成交可撤剩余量 (A股规则; 此前直接拒绝)

            # 4. 获取交易接口: 账户缓存优先 (R256-P0: 与 submit 路径对齐,
            #    connect_ctp_account 注入的已登录实例), 未命中回退注册接口
            account = self._resolve_account_for_order(order)
            trading_interface = self._get_trading_interface_for_account(account) if account else None
            if trading_interface is None:
                trading_interface = self._get_trading_interface(order.asset_type)

            # R252-F6: 无可用交易接口时显式返回, 避免 None.cancel_order 抛 AttributeError
            if trading_interface is None:
                logger.error(f"取消订单失败: {order_id} - 无可用交易接口")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="无可用交易接口，无法撤销订单",
                    error_code="NO_TRADING_INTERFACE"
                )

            # 批次4: 撤单同样过身份闸门 (live 模拟接口撤单=假撤单)
            gate_error = self._mode_gate_error(trading_interface)
            if gate_error:
                return ExecutionResult(
                    order_id=order_id, status=ExecutionStatus.FAILED,
                    message=gate_error, error_code="MODE_BLOCKED")

            # 5. 提交取消请求
            _ex_id = (order.metadata or {}).get('exchange_order_id')
            try:
                import inspect as _insp
                if 'exchange_order_id' in _insp.signature(
                        trading_interface.cancel_order).parameters:
                    result = trading_interface.cancel_order(
                        order_id, exchange_order_id=_ex_id)
                else:
                    result = trading_interface.cancel_order(order_id)
            except TypeError:
                result = trading_interface.cancel_order(order_id)
            if (self._interface_identity(trading_interface) == 'simulated'
                    and result.status == ExecutionStatus.SUCCESS):
                result.status = ExecutionStatus.SIMULATED
                result.simulated = True
            # 接口忘标 operation 也兜底: 真实撤单 SUCCESS 无确认一律降 PENDING
            if (result.status == ExecutionStatus.SUCCESS
                    and not result.simulated
                    and (result.details or {}).get('cancel_confirmed') is not True):
                result.status = ExecutionStatus.PENDING
                result.details = {**(result.details or {}),
                                  'operation': 'cancel',
                                  'cancel_confirmed': False}
                result.message = (result.message +
                                  "（撤单未确认, 禁止按已撤处理）").strip()

            # 6. 处理取消结果 (模拟撤单只改本地状态, 已显式标记)
            if result.status == ExecutionStatus.PENDING:
                # 撤单未确认: 不落终态、不解冻、不发终态事件, 等回报/查单确认
                order.metadata = {**(order.metadata or {}),
                                  'cancel_requested': True,
                                  'cancel_confirmed': False}
                order.update_time = datetime.now()
                self.repository.update_order(order)
                self.event_bus.publish('order_cancel_requested',
                    order_id=order_id, account_id=order.account_id,
                    asset_type=order.asset_type.value)
                logger.info(f"撤单请求已受理未确认: {order_id}")
                return result
            if result.status in (ExecutionStatus.SUCCESS, ExecutionStatus.SIMULATED):
                order.order_status = OrderStatus.CANCELLED
                order.update_time = datetime.now()

                # 先解冻再落盘: reserved_released 台账须随订单持久化
                unfreeze_ok = self._unfreeze_order_funds(order)
                persist_ok = self._persist_order(order)
                if not persist_ok:
                    # 迭代71: 终态未落盘不发终态事件,防DB复活活跃单重复撤/解冻
                    result.details = {**(result.details or {}), 'degraded': True,
                                      'persist_pending': True,
                                      'reconciliation_required': True}
                    result.message = (result.message + "（撤单确认但终态落盘失败,待对账）").strip()
                    return result
                if not unfreeze_ok:
                    result.details = {**(result.details or {}),
                                      'funds_settlement_pending': True,
                                      'reconciliation_required': True,
                                      'degraded': True}
                    result.message = (result.message +
                                      "（撤单已确认但资金解冻失败,待对账）").strip()

                logger.info(f"订单取消成功: {order_id} ({order.asset_type.value})")

                # 发布订单终态事件，通知清理资源
                self.event_bus.publish('order_terminal_state',
                    order_id=order_id,
                    status=OrderStatus.CANCELLED.value
                )

                self.event_bus.publish('order_cancelled',
                    order_id=order_id,
                    account_id=order.account_id,
                    asset_type=order.asset_type.value
                )

                return result
            else:
                logger.error(f"订单取消失败: {order_id} ({order.asset_type.value}) - {result.message}")

                self.event_bus.publish('order_cancel_failed',
                    order_id=order_id,
                    error=result.message,
                    asset_type=order.asset_type.value
                )

                return result

        except Exception as e:
            logger.error(f"取消订单异常: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"取消订单异常: {str(e)}",
                error_code="EXECUTION_ERROR"
            )

    def query_order_status(self, order_id: str) -> ExecutionResult:
        """查询订单状态"""
        try:
            # R252-F6: 未配置真实交易接口时 (self.trading_interface=None) 显式返回,
            # 避免 None.query_order_status 抛 AttributeError 被误判为订单状态异常
            order = self.repository.get_order(order_id)
            _iface = self.trading_interface
            if order is not None:
                _acct = self._resolve_account_for_order(order)
                _resolved = (self._get_trading_interface_for_account(_acct)
                             if _acct else None)
                if _resolved is not None:
                    _iface = _resolved
            # None 闸门在账户接口解析之后: 默认接口缺失但账户缓存
            # 有可用接口(miniQMT)时仍可查单对账
            if _iface is None:
                logger.warning(f"无可用交易接口，无法查询订单状态: {order_id}")
                return ExecutionResult(
                    order_id=order_id,
                    status=ExecutionStatus.FAILED,
                    message="无可用交易接口，无法查询订单状态",
                    error_code="QUERY_ERROR"
                )
            _ex_id = ((order.metadata or {}).get('exchange_order_id')
                      if order is not None else None)
            try:
                import inspect as _insp
                if 'exchange_order_id' in _insp.signature(
                        _iface.query_order_status).parameters:
                    result = _iface.query_order_status(
                        order_id, exchange_order_id=_ex_id)
                else:
                    result = _iface.query_order_status(order_id)
            except TypeError:
                result = _iface.query_order_status(order_id)

            if result.status == ExecutionStatus.SUCCESS:
                if order:
                    # L11 对账先于状态迁移: 累计成交量增量记账,
                    # 否则先置终态后 handle_order_fill 终态闸拒绝补记。
                    _cum = (result.details or {}).get('filled_quantity')
                    _avg = (result.details or {}).get('avg_price')
                    if _cum is not None:
                        try:
                            _cum_i = int(_cum)
                        except (TypeError, ValueError):
                            _cum_i = -1
                        _delta = _cum_i - int(order.filled_quantity or 0)
                        if _cum_i < 0 or _cum_i > order.order_quantity:
                            logger.warning(
                                f"查单累计成交量异常, 不记账: {order_id} cum={_cum!r}")
                        elif _delta > 0:
                            _prev_q = int(order.filled_quantity or 0)
                            _prev_v = float(order.filled_price or 0) * _prev_q
                            _inc_price = None
                            if _avg and float(_avg) > 0:
                                _inc_price = (float(_avg) * _cum_i
                                              - _prev_v) / _delta
                            if _inc_price and _inc_price > 0:
                                self.handle_order_fill(
                                    order_id, _inc_price, _delta,
                                    fill_id=f"query:{_ex_id or order_id}:{_cum_i}")
                                order = self.repository.get_order(order_id) or order
                            else:
                                # 量>0但均价缺失/异常: 不编价, 标记待对账
                                order.metadata = dict(order.metadata or {})
                                order.metadata['reconcile_pending'] = {
                                    'cum_filled': _cum_i, 'avg_price': _avg}
                                self.repository.update_order(order)
                                logger.warning(
                                    f"查单成交量{_cum_i}但均价不可用, 待对账: {order_id}")
                if order and 'order_status' in result.details:
                    new_status = OrderStatus(result.details['order_status'])
                    # 成交量未对平不静默终态(filled但量不足/待对账)
                    if (new_status == OrderStatus.FILLED
                            and int(order.filled_quantity or 0)
                            < order.order_quantity):
                        logger.warning(
                            f"查单报filled但本地成交量"
                            f"{order.filled_quantity}/{order.order_quantity}, "
                            f"不置终态待对账: {order_id}")
                        return result
                    if order.order_status != new_status:
                        if not order.can_transition_to(new_status):
                            logger.warning(
                                f"非法订单状态迁移已拦截: {order_id} "
                                f"{order.order_status.value}->{new_status.value}")
                        else:
                            order.order_status = new_status
                            order.update_time = datetime.now()
                            if not self._persist_order(order):
                                result.details = {**(result.details or {}),
                                                  'degraded': True, 'persist_pending': True,
                                                  'reconciliation_required': True}
                                logger.error(f"查单终态落盘失败待对账: {order_id}")
                                return result
                            logger.info(f"订单状态更新: {order_id} -> {new_status.value}")
                            if new_status in (OrderStatus.CANCELLED,
                                              OrderStatus.REJECTED,
                                              OrderStatus.EXPIRED,
                                              OrderStatus.FAILED):
                                if not self._unfreeze_order_funds(order):
                                    result.details = {**(result.details or {}),
                                                      'funds_settlement_pending': True,
                                                      'reconciliation_required': True,
                                                      'degraded': True}
                                self._persist_order(order)

            return result

        except Exception as e:
            logger.error(f"查询订单状态异常: {e}")
            return ExecutionResult(
                order_id=order_id,
                status=ExecutionStatus.FAILED,
                message=f"查询订单状态异常: {str(e)}",
                error_code="QUERY_ERROR"
            )

    def handle_order_fill(self, order_id: str, fill_price: float,
                          fill_quantity: int, fill_id: str = None) -> bool:
        # per-order 锁: 并发查单/回报读同一本地量双计增量
        _locks = self.__dict__.setdefault('_fill_locks', {})
        _guard = self.__dict__.setdefault('_fill_locks_guard', threading.Lock())
        with _guard:
            _lock = _locks.setdefault(order_id, threading.RLock())
        with _lock:
            return self._handle_order_fill_locked(
                order_id, fill_price, fill_quantity, fill_id)

    def _handle_order_fill_locked(self, order_id: str, fill_price: float,
                          fill_quantity: int, fill_id: str = None) -> bool:
        """处理订单成交 (批次4 去重: fill_id 内存+落盘双查, 超量/终态拒绝)。

        无 fill_id 的旧调用无法跨重启去重, 仅靠状态机+超量闸兜底;
        券商回报接入时必须传 fill_id (成交编号)。
        返回True=已记账(勿重试,含待对账降级,见last_fill_result);
        False=未记账/去重。已落盘后异常不得报False诱发重试双计。
        """
        _booked_fill_id = None
        try:
            logger.info(f"处理订单成交: {order_id} - 价格: {fill_price}, 数量: {fill_quantity}, fill_id={fill_id}")
            if (isinstance(fill_quantity, bool) or not isinstance(fill_quantity, int)
                    or fill_quantity <= 0 or not (fill_price and fill_price > 0)):
                logger.error(f"成交参数无效: qty={fill_quantity!r} price={fill_price!r}")
                return False
            seen = getattr(self, '_seen_fill_ids', None)
            if seen is None:
                seen = self._seen_fill_ids = set()
            if fill_id and fill_id in seen:
                logger.warning(f"重复成交回报已去重: fill_id={fill_id}")
                return False

            order = self.repository.get_order(order_id)
            if not order:
                logger.error(f"订单不存在: {order_id}")
                return False
            if order.order_status in (OrderStatus.FILLED, OrderStatus.CANCELLED,
                                      OrderStatus.REJECTED, OrderStatus.EXPIRED,
                                      OrderStatus.FAILED):
                logger.warning(f"终态订单拒绝成交记账: {order_id} {order.order_status.value}")
                return False
            if order.filled_quantity + fill_quantity > order.order_quantity:
                logger.error(
                    f"成交超量拒绝: {order_id} 已成交{order.filled_quantity}"
                    f"+{fill_quantity} > 委托{order.order_quantity}")
                return False
            # 落盘去重 (重启后内存注册表为空时靠此)
            if fill_id:
                try:
                    existing = self.repository.get_order_fills(order_id, order.asset_type, raise_on_error=True) or []
                    if any(getattr(fl, 'fill_id', None) == fill_id for fl in existing):
                        seen.add(fill_id)
                        logger.warning(f"落盘已存在成交, 去重: fill_id={fill_id}")
                        return False
                except Exception as e:
                    logger.error(f"落盘成交去重查询失败, 拒绝记账防重复: {e}"); return False

            # 加权均价 (此前直接覆盖 filled_price, 部分成交均价失真)
            prev_qty = order.filled_quantity
            if prev_qty > 0 and order.filled_price:
                order.filled_price = (
                    (order.filled_price * prev_qty + fill_price * fill_quantity)
                    / (prev_qty + fill_quantity))
            else:
                order.filled_price = fill_price
            # L7 成交费用走 CostModel 单源(最低5/印花卖出/过户双边),
            # 部分成交按累计成交额算目标费用减已收, 防逐笔最低佣金高估。
            side = str(getattr(order.order_type, 'value', order.order_type)).lower()
            is_sell = side in ('sell', 'close_long', 'short', 'open_short')
            cum_value = (order.filled_price * (prev_qty + fill_quantity)
                         if prev_qty > 0 else fill_price * fill_quantity)
            try:
                from core.cost_model import CostModel
                target = CostModel(
                    commission_pct=self._get_commission_rate()).fees(
                    cum_value, is_sell=is_sell).total
            except Exception:
                target = cum_value * self._get_commission_rate()
            fill_commission = max(0.0, target - float(order.commission or 0))
            fill = OrderFill(
                fill_id=fill_id or self.repository.generate_fill_id(),
                order_id=order_id,
                stock_code=order.stock_code,
                fill_price=fill_price,
                fill_quantity=fill_quantity,
                fill_time=datetime.now(),
                commission=fill_commission
            )
            # 先落 fill 再更新订单: 此前先记账后落盘, 落盘失败订单已
            # 记账, 重试双计/超量误拒。fill 落盘成功后重试靠 fill_id 去重。
            saved = self.repository.save_order_fill(fill, order.asset_type)
            if saved is False:
                logger.error(f"成交落盘失败: {fill.fill_id}")
                return False
            seen.add(fill.fill_id)
            _booked_fill_id = fill.fill_id
            order.commission = float(order.commission or 0) + fill_commission
            order.filled_quantity += fill_quantity
            order.update_time = datetime.now()
            order.order_status = (OrderStatus.FILLED
                                  if order.filled_quantity >= order.order_quantity
                                  else OrderStatus.PARTIALLY_FILLED)
            if self.repository.update_order(order) is False:
                logger.error(f"成交已落盘但订单更新失败, 待对账: {order_id} {fill.fill_id}")
                self.last_fill_result = {'status': 'booked_pending_reconciliation',
                                         'fill_id': fill.fill_id, 'degraded': True,
                                         'reason': 'order_update_failed'}
                return True  # 已记账勿重试,待对账
            # L11 成交结算: 买入扣冻结预留片(差额退可用), 卖出款入可用。
            # 此前成交只记账不结算, 冻结永久泄漏、卖出款不入账。
            settled_ok = self._settle_fill_funds(order, fill_price, fill_quantity,
                                    fill_commission, prev_qty)
            self.event_bus.publish('order.executed',
                order_id=order_id, account_id=order.account_id,
                stock_code=order.stock_code,
                filled_price=fill_price, filled_quantity=fill_quantity,
                funds_settlement_pending=not settled_ok,
                degraded=not settled_ok,
                asset_type=order.asset_type.value, timestamp=datetime.now())

            logger.info(f"订单成交处理完成: {order_id} ({order.asset_type.value}) - 已成交: {order.filled_quantity}/{order.order_quantity}")
            if order.order_status == OrderStatus.FILLED:
                self.event_bus.publish('order_terminal_state',
                    order_id=order_id, status=OrderStatus.FILLED.value)
                self.event_bus.publish('order_filled',
                    order_id=order_id, account_id=order.account_id,
                    fill_price=fill_price,
                    fill_quantity=fill_quantity, asset_type=order.asset_type.value)
            else:
                self.event_bus.publish('order_partially_filled',
                    order_id=order_id, account_id=order.account_id,
                    fill_price=fill_price,
                    fill_quantity=fill_quantity, asset_type=order.asset_type.value)
            self.last_fill_result = {'status': 'booked', 'fill_id': fill.fill_id,
                                     'degraded': not settled_ok}
            return True
        except Exception as e:
            logger.error(f"处理订单成交异常: {e}")
            if _booked_fill_id:
                self.last_fill_result = {'status': 'booked_pending_reconciliation',
                                         'fill_id': _booked_fill_id, 'degraded': True,
                                         'reason': str(e)}
                return True  # 已落盘记账,报False会诱发重试双计
            self.last_fill_result = {'status': 'not_booked', 'degraded': False, 'reason': str(e)}
            return False

    def set_trading_interface(self, trading_interface: TradingInterface,
                              account_id: Optional[str] = None):
        """设置交易接口 (R255-P0: 支持按账户注入, 双实例打通)

        Args:
            trading_interface: 交易接口实例
            account_id: 可选账户ID, 提供时同时写入账户接口缓存,
                        下单路径 _get_trading_interface_for_account 优先复用
        """
        if trading_interface is None:
            # 显式注销:此前直接 return 无法清除已注入接口
            self.clear_trading_interface(account_id)
            return
        self.trading_interface = trading_interface
        if account_id:
            self._account_interface_cache[account_id] = trading_interface
            logger.info(f"交易接口已更新并注入账户缓存: {account_id}")
        else:
            logger.info("交易接口已更新")

    @staticmethod
    def _interface_disconnected(iface) -> bool:
        """真实券商接口连接态复查;无连接态字段的 paper/mock 不误杀"""
        for name in ('is_connected', 'is_logged_in'):
            fn = getattr(iface, name, None)
            if callable(fn):
                try:
                    if fn() is False:
                        return True
                except Exception:
                    return True
        for name in ('_connected', '_logged_in'):
            if hasattr(iface, name) and getattr(iface, name) is False:
                return True
        return False

    def _persist_order(self, order) -> bool:
        """落盘并登记待重试(迭代71: 落盘失败不得假装已持久化)。
        失败订单进 _persist_pending_orders, retry_persist_pending 可补写;
        内存状态保留,禁止据此重报/重复解冻。"""
        pending = self.__dict__.setdefault('_persist_pending_orders', {})
        if order.metadata and order.metadata.get('persist_pending'):
            order.metadata = {k: v for k, v in order.metadata.items()
                              if k != 'persist_pending'}
        try:
            ok = self.repository.update_order(order) is not False
        except Exception as e:
            logger.error(f"订单落盘异常 {order.order_id}: {e}")
            ok = False
        if ok:
            pending.pop(order.order_id, None)
        else:
            order.metadata = {**(order.metadata or {}),
                              'persist_pending': True,
                              'reconciliation_required': True}
            pending[order.order_id] = order
            logger.error(f"订单落盘失败待对账: {order.order_id} status={order.order_status}")
        return ok

    def retry_persist_pending(self) -> dict:
        """补写落盘失败订单,返回 {order_id: bool}"""
        pending = self.__dict__.setdefault('_persist_pending_orders', {})
        return {oid: self._persist_order(o) for oid, o in list(pending.items())}

    def clear_trading_interface(self, account_id: Optional[str] = None) -> bool:
        """注销已注入交易接口(账户缓存+默认接口),断开后防复用"""
        removed = False
        cached = None
        if account_id and account_id in self._account_interface_cache:
            cached = self._account_interface_cache.pop(account_id)
            removed = True
        if self.trading_interface is not None and (
                account_id is None or cached is not None
                and self.trading_interface is cached):
            self.trading_interface = None
            removed = True
        if removed:
            logger.info(f"交易接口已注销: account={account_id}")
        return removed

    # R255-P0 模式闸门 (真实资金安全): 默认 paper, 仅显式 set_trading_mode('live') 放行
    def set_trading_mode(self, mode: str, enable_risk_control: Optional[bool] = None) -> None:
        """设置交易模式 ('live'/'paper'/'backtest'), 未知模式回退 paper (绝不默认 live)

        R258-P0: 联动风控开关 _risk_control_enabled —— live/paper 强制开启 (资金安全铁律),
        backtest 由调用方显式 enable_risk_control 决定 (缺省保持当前值, 默认 True)。
        """
        normalized = str(mode or '').strip().lower()
        if normalized in ('live', 'paper', 'backtest'):
            self._trading_mode = normalized
            # 风控开关联动: live/paper 强制 True (资金安全铁律); backtest 显式值优先
            if normalized in ('live', 'paper'):
                self._risk_control_enabled = True
            elif enable_risk_control is not None:
                self._risk_control_enabled = bool(enable_risk_control)
            logger.info(
                f"交易模式设置为: {normalized}, 风控={self._risk_control_enabled}")
        else:
            self._trading_mode = 'paper'
            self._risk_control_enabled = True
            logger.warning(f"未知交易模式 {mode!r}, 回退为 paper (禁止实盘)")

    def get_trading_mode(self) -> str:
        """获取当前交易模式 (默认 'paper')"""
        return getattr(self, '_trading_mode', 'paper')

    def _is_real_trading_interface(self, trading_interface) -> bool:
        """真实券商接口判读 (批次4: 显式身份契约, 不再靠类名子串;
        改名/子类真实接口只要声明 is_real_broker=True 即被闸门识别,
        未声明身份的接口在 _mode_gate_error 处 fail-closed 拒绝)。"""
        return self._interface_identity(trading_interface) == 'real'

    def _get_position(self, account_id: str, stock_code: str) -> int:
        self._position_lookup_failed = False
        try:
            from core.trading.account_manager import AccountManager
            account_manager = self.service_container.resolve(AccountManager)
            positions = account_manager.get_account_positions(account_id)
            for pos in positions:
                if pos.stock_code == stock_code:
                    if pos.side.value == 'short':
                        return -pos.quantity
                    return pos.quantity
            return 0
        except Exception as e:
            self._position_lookup_failed = True
            logger.warning(f"获取持仓数量失败: {e}")
            return 0

    def _get_avg_entry_price(self, account_id: str, stock_code: str) -> Optional[float]:
        self._entry_lookup_failed = False
        try:
            from core.trading.account_manager import AccountManager
            account_manager = self.service_container.resolve(AccountManager)
            positions = account_manager.get_account_positions(account_id)
            for pos in positions:
                if pos.stock_code == stock_code:
                    return pos.cost_price if pos.cost_price else pos.open_price
            return None
        except Exception as e:
            self._entry_lookup_failed = True
            logger.warning(f"获取平均入场价失败: {e}")
            return None

    def _get_commission_rate(self) -> float:
        """获取手续费率（从配置读取，默认万三）"""
        try:
            from core.config import config_manager
            trading_cfg = config_manager.get('trading', {})
            return trading_cfg.get('commission_rate', 0.0003)
        except Exception as e:
            logger.warning(f"读取佣金率配置失败，回退默认 0.0003，成本测算可能偏差: {e}")
            return 0.0003

    def _reserve_order_funds(self, order, account) -> Optional[str]:
        """买入开仓冻结预留; 返回错误信息或 None。卖出/平仓不冻结。"""
        side = str(getattr(order.order_type, 'value', order.order_type)).lower()
        if side not in ('buy', 'open_long', 'long'):
            return None
        if (order.metadata or {}).get('reserved_amount'):
            return None  # 已预留, 防重复冻结
        try:
            from core.cost_model import CostModel
            value = float(order.order_price) * int(order.order_quantity)
            fees = CostModel(commission_pct=self._get_commission_rate()).fees(value, is_sell=False)
            amount = value + fees.total
            from core.trading.account_manager import AccountManager
            mgr = self.service_container.try_resolve(AccountManager) \
                if hasattr(self.service_container, 'try_resolve') else None
            if mgr is None or not hasattr(mgr, 'freeze_cash'):
                if getattr(self, '_trading_mode', 'paper') == 'live':
                    return "实盘资金冻结不可用, 拒绝报单"
                order.metadata = {**(order.metadata or {}), 'reserved_amount': 0.0,
                                  'reserve_skipped': 'account_manager_unavailable_paper'}
                return None
            if not mgr.freeze_cash(account.account_id, amount):
                return f"资金冻结失败: 需要{amount:.2f}(含预估费用{fees.total:.2f})"
            order.metadata = {**(order.metadata or {}), 'reserved_amount': amount,
                              'reserved_released': 0.0}
            return None
        except Exception as e:
            if getattr(self, '_trading_mode', 'paper') == 'live':
                return f"实盘资金冻结异常, 拒绝报单: {e}"
            logger.warning(f"paper资金冻结异常, 跳过预留: {e}")
            return None

    def _mark_funds_pending(self, order, reason: str) -> None:
        order.metadata = {**(order.metadata or {}),
                          'funds_settlement_pending': True,
                          'reconciliation_required': True,
                          'funds_pending_reason': reason}
        if not self._persist_order(order):
            logger.error("资金待对账标记落盘失败,已登记待补写")

    def _settle_fill_funds(self, order, fill_price, fill_quantity,
                           fill_commission, prev_filled) -> bool:
        try:
            if not order.account_id or order.account_id == 'default':
                return True
            from core.trading.account_manager import AccountManager
            mgr = self.service_container.try_resolve(AccountManager) \
                if hasattr(self.service_container, 'try_resolve') else None
            if mgr is None:
                self._mark_funds_pending(order, 'account_manager_unavailable')
                return False
            side = str(getattr(order.order_type, 'value', order.order_type)).lower()
            value = float(fill_price) * int(fill_quantity)
            if side in ('buy', 'open_long', 'long'):
                meta = dict(order.metadata or {})
                reserved = float(meta.get('reserved_amount') or 0)
                released = float(meta.get('reserved_released') or 0)
                settled = float(meta.get('reserved_settled') or 0)
                remaining = max(0.0, reserved - released - settled)
                if remaining <= 0:
                    return True
                if prev_filled + fill_quantity >= order.order_quantity:
                    slice_amt = remaining
                else:
                    slice_amt = min(remaining, reserved * fill_quantity
                                    / max(1, order.order_quantity))
                if hasattr(mgr, 'settle_frozen_cash') and mgr.settle_frozen_cash(
                        order.account_id, slice_amt, value + fill_commission):
                    meta['reserved_settled'] = settled + slice_amt
                    order.metadata = meta
                    # 迭代71: 结算台账落盘失败返False带降级,防重启重复结算
                    return self._persist_order(order)
                self._mark_funds_pending(order, 'settle_frozen_cash_failed')
                return False
            elif side in ('sell', 'close_long', 'short', 'open_short'):
                if hasattr(mgr, 'update_available_balance') and mgr.update_available_balance(
                        order.account_id, value - fill_commission):
                    return True
                self._mark_funds_pending(order, 'update_available_balance_failed')
                return False
            return True
        except Exception as e:
            logger.warning(f"成交资金结算失败, 待对账: {e}")
            self._mark_funds_pending(order, f'settle_exception:{e}')
            return False

    def _release_reserved_funds(self, order, fraction: float = 1.0) -> bool:
        """只释放本单预留的未释放部分; 无预留记录绝不解冻(防挪用他单冻结)。"""
        try:
            meta = order.metadata or {}
            reserved = float(meta.get('reserved_amount') or 0)
            released = float(meta.get('reserved_released') or 0)
            remaining = max(0.0, reserved - released)
            amount = remaining * max(0.0, min(1.0, fraction))
            if amount <= 0 or not order.account_id or order.account_id == 'default':
                return True
            from core.trading.account_manager import AccountManager
            mgr = self.service_container.try_resolve(AccountManager) \
                if hasattr(self.service_container, 'try_resolve') else None
            if mgr is None or not hasattr(mgr, 'unfreeze_cash'):
                self._mark_funds_pending(order, 'unfreeze_unavailable')
                return False
            if mgr.unfreeze_cash(order.account_id, amount):
                order.metadata = {**meta, 'reserved_released': released + amount}
                return True
            self._mark_funds_pending(order, 'unfreeze_cash_failed')
            return False
        except Exception as e:
            logger.warning(f"释放预留资金失败: {e}")
            self._mark_funds_pending(order, f'unfreeze_exception:{e}')
            return False

    def _unfreeze_order_funds(self, order) -> bool:
        """解冻订单对应的冻结资金"""
        try:
            account_id = getattr(order, 'account_id', None)
            if not account_id or account_id == 'default':
                return True
            unfilled = max(0, order.order_quantity - order.filled_quantity)
            fraction = unfilled / order.order_quantity if order.order_quantity else 0
            ok = self._release_reserved_funds(order, fraction=fraction)
            logger.info(f"订单取消，释放预留: account={account_id}, 未成交比例={fraction:.2%}")
            return ok
        except Exception as e:
            logger.warning(f"解冻订单资金失败: {e}")
            self._mark_funds_pending(order, f'unfreeze_exception:{e}')
            return False

    # R238-D-001 修复: 4 链 dispose (R233 §13.4 业务核心 P0 必修 + R78 铁律 #6 幂等短路)
    def dispose(self) -> None:
        """释放订单执行器资源"""
        if self._disposed:
            return
        self._disposed = True

        try:
            # 1. 释放全部交易接口连接 (XTPProTradingInterface ×5 + CTP ×2 + Mock ×7)
            for asset_type, interface in list(self._trading_interfaces.items()):
                try:
                    if interface is not None and hasattr(interface, 'disconnect'):
                        interface.disconnect()
                except Exception as e:
                    # key 形态异常时日志格式化不得逃出内层 except 阻断其余释放
                    label = getattr(asset_type, 'value', asset_type)
                    logger.warning(f"{label} 交易接口释放失败: {e}")

            # 2. 释放默认交易接口 (MockTradingInterface, 不在 _trading_interfaces 中)
            if self.trading_interface is not None and hasattr(self.trading_interface, 'disconnect'):
                try:
                    self.trading_interface.disconnect()
                except Exception as e:
                    logger.warning(f"默认交易接口释放失败: {e}")

            # 3. 清空接口缓存与健康跟踪
            self._trading_interfaces.clear()
            self._account_interface_cache.clear()
            self._interface_health.clear()
            self._interface_failover_map.clear()

            # 4. 清空子组件引用
            self.repository = None
            self.trading_interface = None

            logger.info("订单执行器资源已释放")
        except Exception as e:
            logger.warning(f"订单执行器释放失败: {e}")
        finally:
            # 异常路径也必须清缓存/引用, 不得半释放
            for cache in (getattr(self, '_trading_interfaces', None),
                          getattr(self, '_account_interface_cache', None),
                          getattr(self, '_interface_health', None),
                          getattr(self, '_interface_failover_map', None)):
                if isinstance(cache, dict):
                    cache.clear()
            self.repository = None
            self.trading_interface = None
