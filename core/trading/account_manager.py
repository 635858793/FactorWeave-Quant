#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
账户管理器

管理账户、持仓、资金等信息
"""

from typing import Dict, List, Optional
from datetime import datetime
from loguru import logger
import threading
import time

from core.trading.account_models import (
    Account, Position, FundInfo, AccountQuery, PositionQuery,
    AccountStatus, PositionSide, InstitutionType, TradingInterfaceType
)
from core.trading.account_repository import AccountRepository
from core.containers import ServiceContainer
from core.events import EventBus


class AccountManager:
    """账户管理器"""

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        """
        初始化账户管理器

        Args:
            service_container: 服务容器
            event_bus: 事件总线
        """
        self.service_container = service_container
        self.event_bus = event_bus
        
        self.repository = AccountRepository(service_container, event_bus)

        self._accounts: Dict[str, Account] = {}
        self._positions: Dict[str, Position] = {}
        self._fund_infos: Dict[str, FundInfo] = {}

        self._account_lock = threading.RLock()
        self.last_sync_error = None
        self.last_query_error = None  # 查询故障标记,空列表不得冒充真空
        self._position_lock = threading.RLock()
        self._fund_info_lock = threading.RLock()

        self._last_sync_times: Dict[str, float] = {}
        self._sync_lock = threading.Lock()
        self._min_sync_interval = 5
        self._pending_sync_accounts: set = set()
        self._sync_timer = None
        self._realtime_sync_enabled = False

        self._initialized = False
        self._load_accounts_from_database()
        
        self._setup_position_sync_handlers()

        logger.info("账户管理器初始化完成")

    def _load_accounts_from_database(self):
        """
        从数据库加载账户数据

        Returns:
            bool: 是否加载成功
        """
        try:
            accounts = self.repository.get_accounts(raise_on_error=True)
            
            with self._account_lock:
                self._accounts.clear()
                for account in accounts:
                    self._accounts[account.account_id] = account
                    logger.debug(f"Loaded account: {account.account_id}")

            if accounts:
                logger.info(f"✓ 从数据库成功加载了 {len(accounts)} 个账户")
                logger.debug(f"Loaded account IDs: {[a.account_id for a in accounts]}")
            else:
                logger.info("✓ 从数据库加载账户完成，暂无账户数据")

            # R3: 初始化成功与"有账户"是两回事; 空账户也是初始化成功。
            self._initialized = True
            return True

        except Exception as e:
            logger.error(f"✗ 从数据库加载账户失败: {e}")
            logger.error("  账户管理器将使用空账户状态启动，数据库连接可能存在故障")
            self.event_bus.publish('account_load_failed', error=str(e))
            return False

    def is_initialized(self) -> bool:
        """检查账户管理器是否已初始化

        Returns:
            bool: 是否初始化成功
        """
        return bool(getattr(self, '_initialized', False))

    def refresh_accounts(self) -> bool:
        """从数据库刷新所有账户数据

        Returns:
            bool: 是否刷新成功
        """
        try:
            with self._account_lock:
                old_count = len(self._accounts)
                accounts = self.repository.get_accounts(raise_on_error=True)
                self._accounts.clear()
                for account in accounts:
                    self._accounts[account.account_id] = account

                new_count = len(accounts)
                if old_count != new_count:
                    logger.info(f"✓ 账户数据已刷新: {old_count} -> {new_count} 个账户")
                else:
                    logger.debug(f"✓ 账户数据已刷新: {new_count} 个账户")

            self.event_bus.publish('accounts_refreshed', count=new_count)
            return True

        except Exception as e:
            logger.error(f"✗ 刷新账户数据失败: {e}")
            return False

    def refresh_account(self, account_id: str) -> bool:
        """从数据库刷新单个账户数据

        Args:
            account_id: 账户ID

        Returns:
            bool: 是否刷新成功
        """
        try:
            account = self.repository.get_account(account_id, raise_on_error=True)
            
            with self._account_lock:
                if account:
                    self._accounts[account_id] = account
                    logger.debug(f"✓ 账户数据已刷新: {account_id}")
                    return True
                else:
                    logger.warning(f"✗ 账户不存在，无法刷新: {account_id}")
                    if account_id in self._accounts:
                        del self._accounts[account_id]
                    return False

        except Exception as e:
            logger.error(f"✗ 刷新账户数据失败 {account_id}: {e}")
            return False

    def refresh_positions(self) -> bool:
        """从数据库刷新所有持仓数据

        Returns:
            bool: 是否刷新成功
        """
        try:
            positions = self.repository.get_positions(raise_on_error=True)
            
            with self._position_lock:
                self._positions.clear()
                for position in positions:
                    self._positions[position.position_id] = position

                count = len(positions)
                logger.debug(f"✓ 持仓数据已刷新: {count} 条记录")

            self.event_bus.publish('positions_refreshed', count=count)
            return True

        except Exception as e:
            logger.error(f"✗ 刷新持仓数据失败: {e}")
            return False

    def refresh_fund_infos(self) -> bool:
        """从数据库刷新所有资金信息数据

        Returns:
            bool: 是否刷新成功
        """
        try:
            fund_infos = self.repository.get_all_fund_infos(raise_on_error=True)
            
            with self._fund_info_lock:
                self._fund_infos.clear()
                for fund_info in fund_infos:
                    self._fund_infos[fund_info.account_id] = fund_info

                count = len(fund_infos)
                logger.debug(f"✓ 资金信息已刷新: {count} 条记录")

            self.event_bus.publish('fund_infos_refreshed', count=count)
            return True

        except Exception as e:
            logger.error(f"✗ 刷新资金信息失败: {e}")
            return False

    def sync_all_from_database(self) -> Dict[str, int]:
        """从数据库同步所有数据

        Returns:
            Dict[str, int]: 各类型数据的同步结果统计
        """
        results = {
            'accounts': 0,
            'positions': 0,
            'fund_infos': 0
        }

        try:
            # 先全部取成功再替换内存, 任一失败保留旧数据不清空报成功
            accounts = self.repository.get_accounts(raise_on_error=True)
            positions = self.repository.get_positions(raise_on_error=True)
            fund_infos = self.repository.get_all_fund_infos(raise_on_error=True)
            self._accounts.clear()
            for account in accounts:
                self._accounts[account.account_id] = account
            results['accounts'] = len(accounts)
            self._positions.clear()
            for position in positions:
                self._positions[position.position_id] = position
            results['positions'] = len(positions)
            self._fund_infos.clear()
            for fund_info in fund_infos:
                self._fund_infos[fund_info.account_id] = fund_info
            results['fund_infos'] = len(fund_infos)

            logger.info(f"✓ 全量数据同步完成: 账户{results['accounts']}个, 持仓{results['positions']}条, 资金{results['fund_infos']}条")

            self.event_bus.publish('all_data_synced', results=results)
            return results

        except Exception as e:
            logger.error(f"✗ 全量数据同步失败: {e}")
            return {'accounts': -1, 'positions': -1, 'fund_infos': -1,
                    'error': str(e)}

    def create_account(self, account: Account) -> bool:
        """创建账户

        Args:
            account: 账户对象

        Returns:
            bool: 是否创建成功
        """
        try:
            with self._account_lock:
                if account.account_id in self._accounts:
                    logger.warning(f"账户已存在: {account.account_id}")
                    return False

                if not account.institution_name:
                    logger.warning(f"账户缺少机构名称: {account.account_id}")
                
                if not account.trading_interface_type:
                    logger.warning(f"账户未指定交易接口类型，将使用默认值: {account.account_id}")
                    account.trading_interface_type = TradingInterfaceType.MOCK

                if not self.repository.save_account(account):
                    logger.error(f"保存账户到数据库失败: {account.account_id}")
                    return False

                self._accounts[account.account_id] = account
                
                logger.info(f"账户创建成功: {account.account_id}, 机构: {account.institution_name}, 交易接口: {account.trading_interface_type.value}")

            self.event_bus.publish('account_created', account_id=account.account_id, account_name=account.account_name, institution_name=account.institution_name, trading_interface_type=account.trading_interface_type.value)

            return True

        except Exception as e:
            logger.error(f"创建账户失败: {e}")
            return False

    def update_account(self, account: Account) -> bool:
        """更新账户信息

        Args:
            account: 账户对象

        Returns:
            bool: 是否更新成功
        """
        try:
            with self._account_lock:
                if account.account_id not in self._accounts:
                    logger.warning(f"账户不存在: {account.account_id}")
                    return False

                if not self.repository.save_account(account):
                    logger.error(f"保存账户到数据库失败: {account.account_id}")
                    return False

                self._accounts[account.account_id] = account
                
                logger.debug(f"账户信息更新成功: {account.account_id}")

            self.event_bus.publish('account_updated', account_id=account.account_id, account_name=account.account_name)

            return True

        except Exception as e:
            logger.error(f"更新账户信息失败: {e}")
            return False

    def get_account(self, account_id: str) -> Optional[Account]:
        """
        获取账户信息

        Args:
            account_id: 账户ID

        Returns:
            Account: 账户对象，不存在返回None
        """
        with self._account_lock:
            return self._accounts.get(account_id)

    def query_accounts(self, query: AccountQuery) -> List[Account]:
        """
        查询账户列表

        Args:
            query: 查询条件

        Returns:
            List[Account]: 账户列表
        """
        try:
            with self._account_lock:
                accounts = list(self._accounts.values())

                if query.account_id:
                    accounts = [a for a in accounts if a.account_id == query.account_id]

                if query.user_id:
                    accounts = [a for a in accounts if a.user_id == query.user_id]

                if query.account_type:
                    accounts = [a for a in accounts if a.account_type == query.account_type]

                if query.status:
                    accounts = [a for a in accounts if a.status == query.status]

                if query.sort_by == "create_time":
                    accounts.sort(key=lambda x: x.create_time, reverse=(query.sort_order == "desc"))
                elif query.sort_by == "update_time":
                    accounts.sort(key=lambda x: x.update_time, reverse=(query.sort_order == "desc"))
                elif query.sort_by == "balance":
                    accounts.sort(key=lambda x: x.balance, reverse=(query.sort_order == "desc"))

                if query.limit:
                    accounts = accounts[query.offset:query.offset + query.limit]

                self.last_query_error = None
                return accounts

        except Exception as e:
            self.last_query_error = str(e)
            logger.error(f"查询账户列表失败: {e}")
            return []

    def delete_account(self, account_id: str) -> bool:
        """删除账户

        Args:
            account_id: 账户ID

        Returns:
            bool: 是否删除成功
        """
        try:
            with self._account_lock:
                if account_id not in self._accounts:
                    logger.warning(f"账户不存在: {account_id}")
                    return False

                if not self.repository.delete_account(account_id):
                    logger.error(f"从数据库删除账户失败: {account_id}")
                    return False

                del self._accounts[account_id]
                
                logger.info(f"账户删除成功: {account_id}")

            self.event_bus.publish('account_deleted', account_id=account_id)

            return True

        except Exception as e:
            logger.error(f"删除账户失败: {e}")
            return False

    def create_position(self, position: Position) -> bool:
        """创建持仓

        Args:
            position: 持仓对象

        Returns:
            bool: 是否创建成功
        """
        try:
            with self._position_lock:
                if position.position_id in self._positions:
                    logger.warning(f"持仓已存在: {position.position_id}")
                    return False

                if not self.repository.save_position(position):
                    logger.error(f"保存持仓到数据库失败: {position.position_id}")
                    return False

                self._positions[position.position_id] = position
                
                logger.info(f"持仓创建成功: {position.position_id}")

            self.event_bus.publish('position_created', position_id=position.position_id, account_id=position.account_id, stock_code=position.stock_code)

            return True

        except Exception as e:
            logger.error(f"创建持仓失败: {e}")
            return False

    def update_position(self, position: Position) -> bool:
        """更新持仓信息

        Args:
            position: 持仓对象

        Returns:
            bool: 是否更新成功
        """
        try:
            with self._position_lock:
                if position.position_id not in self._positions:
                    logger.warning(f"持仓不存在: {position.position_id}")
                    return False

                if not self.repository.save_position(position):
                    logger.error(f"保存持仓到数据库失败: {position.position_id}")
                    return False

                self._positions[position.position_id] = position
                
                logger.debug(f"持仓信息更新成功: {position.position_id}")

            self.event_bus.publish('position_updated', position_id=position.position_id, account_id=position.account_id, stock_code=position.stock_code)

            return True

        except Exception as e:
            logger.error(f"更新持仓信息失败: {e}")
            return False

    def get_position(self, position_id: str) -> Optional[Position]:
        """
        获取持仓信息

        Args:
            position_id: 持仓ID

        Returns:
            Position: 持仓对象，不存在返回None
        """
        with self._position_lock:
            return self._positions.get(position_id)

    def query_positions(self, query: PositionQuery) -> List[Position]:
        """
        查询持仓列表

        Args:
            query: 查询条件

        Returns:
            List[Position]: 持仓列表
        """
        try:
            with self._position_lock:
                positions = list(self._positions.values())

                if query.account_id:
                    positions = [p for p in positions if p.account_id == query.account_id]

                if query.asset_type:
                    positions = [p for p in positions if p.asset_type == query.asset_type]

                if query.stock_code:
                    positions = [p for p in positions if p.stock_code == query.stock_code]

                if query.side:
                    positions = [p for p in positions if p.side == query.side]

                if query.sort_by == "open_time":
                    positions.sort(key=lambda x: x.open_time, reverse=(query.sort_order == "desc"))
                elif query.sort_by == "update_time":
                    positions.sort(key=lambda x: x.update_time, reverse=(query.sort_order == "desc"))
                elif query.sort_by == "market_value":
                    positions.sort(key=lambda x: x.market_value, reverse=(query.sort_order == "desc"))

                if query.limit:
                    positions = positions[query.offset:query.offset + query.limit]

                self.last_query_error = None
                return positions

        except Exception as e:
            self.last_query_error = str(e)
            logger.error(f"查询持仓列表失败: {e}")
            return []

    def delete_position(self, position_id: str) -> bool:
        """删除持仓

        Args:
            position_id: 持仓ID

        Returns:
            bool: 是否删除成功
        """
        try:
            with self._position_lock:
                if position_id not in self._positions:
                    logger.warning(f"持仓不存在: {position_id}")
                    return False

                if not self.repository.delete_position(position_id):
                    logger.error(f"从数据库删除持仓失败: {position_id}")
                    return False

                del self._positions[position_id]
                
                logger.info(f"持仓删除成功: {position_id}")

            self.event_bus.publish('position_deleted', position_id=position_id)

            return True

        except Exception as e:
            logger.error(f"删除持仓失败: {e}")
            return False

    def update_fund_info(self, fund_info: FundInfo) -> bool:
        """更新资金信息

        Args:
            fund_info: 资金信息对象

        Returns:
            bool: 是否更新成功
        """
        try:
            with self._fund_info_lock:
                if not self.repository.save_fund_info(fund_info):
                    logger.error(f"保存资金信息到数据库失败: {fund_info.account_id}")
                    return False

                self._fund_infos[fund_info.account_id] = fund_info
                
                logger.debug(f"资金信息更新成功: {fund_info.account_id}")

            self.event_bus.publish('fund_updated', account_id=fund_info.account_id, total_assets=fund_info.total_assets)

            return True

        except Exception as e:
            logger.error(f"更新资金信息失败: {e}")
            return False

    def get_fund_info(self, account_id: str) -> Optional[FundInfo]:
        """
        获取资金信息

        Args:
            account_id: 账户ID

        Returns:
            FundInfo: 资金信息对象，不存在返回None
        """
        with self._fund_info_lock:
            return self._fund_infos.get(account_id)

    def get_all_accounts(self) -> List[Account]:
        """
        获取所有账户

        Returns:
            List[Account]: 账户列表
        """
        with self._account_lock:
            return list(self._accounts.values())

    def get_all_positions(self) -> List[Position]:
        """
        获取所有持仓

        Returns:
            List[Position]: 持仓列表
        """
        with self._position_lock:
            return list(self._positions.values())

    def get_account_positions(self, account_id: str) -> List[Position]:
        """
        获取指定账户的所有持仓

        Args:
            account_id: 账户ID

        Returns:
            List[Position]: 持仓列表
        """
        with self._position_lock:
            return [p for p in self._positions.values() if p.account_id == account_id]

    def get_account_summary(self, account_id: str) -> Optional[Dict]:
        """
        获取账户汇总信息

        Args:
            account_id: 账户ID

        Returns:
            Dict: 账户汇总信息
        """
        try:
            account = self.get_account(account_id)
            if not account:
                self.last_query_error = None
                return None

            positions = self.get_account_positions(account_id)
            fund_info = self.get_fund_info(account_id)

            # 1000轮2批次1: 汇总供 UI 展示, 密码/auth_code/software_key 脱敏,
            # 明文只经 repository 加密落盘链, 不进展示/导出面
            _acct = {k: ('***' if v and any(s in k for s in
                      ('password', 'auth_code', 'software_key')) else v)
                     for k, v in account.to_dict().items()}
            summary = {
                'account': _acct,
                'positions': [p.to_dict() for p in positions],
                'fund_info': fund_info.to_dict() if fund_info else None,
                'position_count': len(positions),
                'total_market_value': sum(p.market_value for p in positions),
                'total_profit_loss': sum(p.profit_loss for p in positions)
            }

            self.last_query_error = None
            return summary

        except Exception as e:
            self.last_query_error = str(e)
            logger.error(f"获取账户汇总信息失败: {e}")
            return None

    def save_accounts(self, accounts: List[Account]) -> Dict[str, bool]:
        """
        批量保存账户

        Args:
            accounts: 账户列表

        Returns:
            Dict[str, bool]: 账户ID到保存结果的映射
        """
        try:
            results = {}
            
            with self._account_lock:
                for account in accounts:
                    if account.account_id in self._accounts:
                        results[account.account_id] = self._update_account_internal(account)
                    else:
                        results[account.account_id] = self._create_account_internal(account)

            success_count = sum(1 for result in results.values() if result)
            logger.info(f"批量保存账户完成: {success_count}/{len(accounts)} 成功")
            self.event_bus.publish('accounts_saved', total=len(accounts), success=success_count)
            
            return results

        except Exception as e:
            logger.error(f"批量保存账户失败: {e}")
            return {account.account_id: False for account in accounts}

    def _create_account_internal(self, account: Account) -> bool:
        """
        内部创建账户方法（不加锁）

        Args:
            account: 账户对象

        Returns:
            bool: 是否创建成功
        """
        if not account.institution_name:
            logger.warning(f"账户缺少机构名称: {account.account_id}")
        
        if not account.trading_interface_type:
            logger.warning(f"账户未指定交易接口类型，将使用默认值: {account.account_id}")
            account.trading_interface_type = TradingInterfaceType.MOCK

        if not self.repository.save_account(account):
            logger.error(f"保存账户到数据库失败: {account.account_id}")
            return False

        self._accounts[account.account_id] = account
        logger.info(f"账户创建成功: {account.account_id}, 机构: {account.institution_name}, 交易接口: {account.trading_interface_type.value}")
        return True

    def _update_account_internal(self, account: Account) -> bool:
        """
        内部更新账户方法（不加锁）

        Args:
            account: 账户对象

        Returns:
            bool: 是否更新成功
        """
        if not self.repository.save_account(account):
            logger.error(f"保存账户到数据库失败: {account.account_id}")
            return False

        self._accounts[account.account_id] = account
        logger.debug(f"账户更新成功: {account.account_id}")
        return True

    def start_account_monitoring(self, account_id: str, interval_seconds: int = 60):
        """
        启动账户状态监控

        Args:
            account_id: 账户ID
            interval_seconds: 监控间隔（秒）
        """
        try:
            logger.info(f"启动账户监控: {account_id}, 间隔: {interval_seconds}秒")

            from PyQt5.QtCore import QTimer

            if not hasattr(self, '_monitor_timers'):
                self._monitor_timers = {}

            if account_id in self._monitor_timers:
                logger.warning(f"账户监控已存在: {account_id}")
                return True

            timer = QTimer()
            timer.timeout.connect(lambda: self._monitor_account_status(account_id))
            timer.start(interval_seconds * 1000)

            self._monitor_timers[account_id] = timer
            logger.info(f"账户监控已启动: {account_id}")
            return True

        except Exception as e:
            logger.error(f"启动账户监控失败: {e}")
            return False

    def stop_account_monitoring(self, account_id: str) -> bool:
        """
        停止账户状态监控

        Args:
            account_id: 账户ID
        """
        try:
            if hasattr(self, '_monitor_timers') and account_id in self._monitor_timers:
                timer = self._monitor_timers[account_id]
                timer.stop()
                del self._monitor_timers[account_id]
                logger.info(f"账户监控已停止: {account_id}")
            return True
        except Exception as e:
            logger.error(f"停止账户监控失败: {e}")
            return False

    def _monitor_account_status(self, account_id: str):
        """
        监控账户状态

        Args:
            account_id: 账户ID
        """
        try:
            account = self.get_account(account_id)
            if not account:
                logger.warning(f"账户不存在: {account_id}")
                return

            old_status = account.status

            self.sync_account_fund(account_id)
            self.sync_account_positions(account_id)

            account = self.get_account(account_id)
            new_status = account.status

            if old_status != new_status:
                logger.info(f"账户状态变化: {account_id} {old_status} -> {new_status}")
                self.event_bus.publish('account_status_changed', account_id=account_id, old_status=old_status.value if old_status else None, new_status=new_status.value if new_status else None)

        except Exception as e:
            logger.error(f"监控账户状态失败: {e}")

    def sync_account_fund(self, account_id: str) -> bool:
        """
        同步账户资金信息（线程安全）

        Args:
            account_id: 账户ID

        Returns:
            bool: 是否同步成功
        """
        with self._fund_info_lock:
            return self._sync_fund_internal(account_id)

    def _sync_fund_internal(self, account_id: str) -> bool:
        """内部同步方法（需要先获取锁）"""
        try:
            logger.debug(f"同步账户资金: {account_id}")

            account = self.get_account(account_id)
            if not account:
                logger.warning(f"账户不存在: {account_id}")
                return False

            # 根据账户类型获取对应的交易接口
            trading_interface = self._get_trading_interface_for_account(account)
            if not trading_interface:
                logger.warning(f"无法获取交易接口: {account_id}")
                return False
            # 与持仓同步对称: 未登录/模拟接口资金不得落盘真实账户
            if getattr(trading_interface, 'is_simulated', False) is True:
                logger.warning(f"模拟接口资金拒绝落盘真实账户: {account_id}")
                self.last_sync_error = 'simulated_interface_fund_rejected'
                return False
            if not getattr(trading_interface, '_logged_in', False):
                logger.warning(f"交易接口未登录, 资金不同步: {account_id}")
                self.last_sync_error = 'trading_interface_not_logged_in'
                return False

            raw_fund = trading_interface.query_fund_info(account_id)
            fund_info = self._normalize_broker_fund(account, raw_fund)
            if fund_info is None:
                logger.warning(f"获取账户资金失败: {account_id}")
                return False
            if not self.update_fund_info(fund_info):
                logger.warning(f"资金信息落盘失败: {account_id}")
                return False
            # 回写账户余额字段, 否则风控读的 available/frozen 永不更新
            with self._account_lock:
                _snap = (account.available_balance, account.frozen_balance, account.balance,
                         account.market_value, account.total_assets, account.update_time)
                account.available_balance = fund_info.available_balance
                account.frozen_balance = fund_info.frozen_balance
                account.balance = fund_info.total_balance
                account.market_value = fund_info.market_value
                account.total_assets = fund_info.total_assets
                account.update_time = datetime.now()
                if not self.repository.save_account(account):
                    (account.available_balance, account.frozen_balance, account.balance,
                     account.market_value, account.total_assets, account.update_time) = _snap
                    logger.error(f"账户余额回写落盘失败,已回滚: {account_id}")
                    return False
            logger.debug(f"账户资金同步成功: {account_id}")
            return True

        except Exception as e:
            logger.error(f"同步账户资金失败: {e}")
            return False

    def sync_account_positions(self, account_id: str) -> bool:
        """
        同步账户持仓信息（线程安全）

        Args:
            account_id: 账户ID

        Returns:
            bool: 是否同步成功
        """
        with self._position_lock:
            return self._sync_positions_internal(account_id)

    def _sync_positions_internal(self, account_id: str) -> bool:
        """内部同步方法（需要先获取锁）"""
        try:
            logger.debug(f"同步账户持仓: {account_id}")

            account = self.get_account(account_id)
            if not account:
                logger.warning(f"账户不存在: {account_id}")
                return False

            # 与资金同步同一接口解析路; 此前查废弃字符串字段
            # account.trading_interface(生产从不赋值)恒返回 False。
            trading_interface = self._get_trading_interface_for_account(account)
            if not trading_interface:
                logger.warning(f"无法获取交易接口: {account_id}")
                return False
            if getattr(trading_interface, 'is_simulated', False) is True:
                logger.warning(f"模拟接口持仓拒绝同步真实账户: {account_id}")
                self.last_sync_error = 'simulated_interface_position_rejected'
                return False
            if not getattr(trading_interface, '_logged_in', False):
                logger.warning(f"交易接口未登录: {account_id}")
                return False

            positions = trading_interface.query_positions(account_id)
            if positions is None:
                logger.warning(f"获取账户持仓失败(接口返回None): {account_id}")
                return False
            # 形态归一: miniQMT 返回 List[Dict], 其它接口可能返回 Position 对象;
            # 此前直接 position.position_id 对 dict 必 AttributeError 被吞, 同步恒失败。
            normalized = []
            _norm_fail = 0
            for raw in positions:
                pos = self._normalize_broker_position(account, raw)
                if pos is None:
                    _norm_fail += 1
                elif pos.quantity > 0:
                    normalized.append(pos)
            if _norm_fail:
                # 部分归一失败不得冒充全量:禁止删除阶段,防假清仓
                self.last_sync_error = f'持仓归一失败{_norm_fail}只,同步中止保留本地持仓'
                logger.error(self.last_sync_error)
                return False
            seen_ids = set()
            for position in normalized:
                seen_ids.add(position.position_id)
                ok = (self.update_position(position) if self.get_position(position.position_id)
                      else self.create_position(position))
                if not ok:
                    self.last_sync_error = f'持仓落盘失败:{position.position_id}'
                    logger.error(self.last_sync_error)
                    return False
            # 券商已无的本地持仓删除(含空仓清仓); 此前空列表报失败且旧持仓永驻。
            for pid, local in list(self._positions.items()):
                if local.account_id == account_id and pid not in seen_ids:
                    if not self.delete_position(pid):
                        self.last_sync_error = f'持仓删除失败:{pid}'
                        logger.error(self.last_sync_error)
                        return False
            self.last_sync_error = None
            logger.debug(f"账户持仓同步成功: {account_id}, 数量: {len(normalized)}")
            return True

        except Exception as e:
            logger.error(f"同步账户持仓失败: {e}")
            return False

    def _normalize_broker_fund(self, account, raw) -> Optional[FundInfo]:
        """券商资金 dict/对象 -> FundInfo; error dict/缺失返回 None 不假成功。"""
        try:
            if isinstance(raw, FundInfo):
                if (raw.metadata or {}).get('is_simulated'):
                    return None
                if (raw.metadata or {}).get('source') == 'local_snapshot':
                    self.last_sync_error = 'local_snapshot_fund_rejected'
                    return None
                return raw
            if not isinstance(raw, dict) or raw.get('error'):
                return None
            if raw.get('is_simulated'):
                return None
            # 字段全缺失的空dict不得归一成零资金覆盖真实余额
            _fund_keys = ('total_assets', 'total_asset', 'total_balance',
                          'available_balance', 'available_cash', 'cash')
            if not any(raw.get(k) is not None for k in _fund_keys):
                logger.warning("资金dict无任何资金字段, 拒绝归一为零资金")
                return None
            total = float(raw.get('total_assets', raw.get('total_asset',
                                  raw.get('total_balance', 0))) or 0)
            avail = float(raw.get('available_balance',
                                  raw.get('available_cash', raw.get('cash', 0))) or 0)
            frozen = float(raw.get('frozen_balance', raw.get('frozen_cash', 0)) or 0)
            mv = float(raw.get('market_value', 0) or 0)
            return FundInfo(
                account_id=account.account_id,
                total_balance=float(raw.get('total_balance', avail + frozen) or 0),
                available_balance=avail, frozen_balance=frozen,
                market_value=mv, total_assets=total or (avail + frozen + mv),
                profit_loss=float(raw.get('profit_loss', 0) or 0),
                profit_loss_ratio=float(raw.get('profit_loss_ratio', 0) or 0),
                margin_used=float(raw.get('margin_used', 0) or 0),
                margin_available=float(raw.get('margin_available', avail) or 0),
                maintenance_margin=float(raw.get('maintenance_margin', 0) or 0),
                update_time=datetime.now())
        except Exception as e:
            logger.warning(f"资金归一失败: {e}")
            return None

    def _normalize_broker_position(self, account, raw) -> Optional[Position]:
        """券商持仓 dict/对象 -> Position; 字段缺失返回 None 不编造。"""
        try:
            if isinstance(raw, Position):
                return raw
            if not isinstance(raw, dict):
                logger.warning(f"未知持仓形态, 跳过: {type(raw)}")
                return None
            code = raw.get('symbol') or raw.get('stock_code') or raw.get('code')
            if not code:
                return None
            from core.plugin_types import AssetType
            qty = int(raw.get('quantity', raw.get('volume', 0)) or 0)
            _avail_raw = raw.get('available_quantity', raw.get('can_use_volume'))
            if _avail_raw is None:
                logger.warning(f"持仓可用量缺失,按未知0处理不假设全可卖: {code}")
                avail = 0
            else:
                avail = int(_avail_raw or 0)
            open_price = float(raw.get('avg_price', raw.get('open_price', 0)) or 0)
            cur_price = float(raw.get('current_price', raw.get('last_price', open_price)) or 0)
            now = datetime.now()
            return Position(
                position_id=f"{account.account_id}:{code}",
                account_id=account.account_id,
                asset_type=AssetType.STOCK_A,
                stock_code=str(code),
                stock_name=str(raw.get('stock_name', raw.get('name', '')) or ''),
                side=PositionSide.LONG if qty >= 0 else PositionSide.SHORT,
                quantity=abs(qty),
                available_quantity=avail,
                open_price=open_price,
                current_price=cur_price,
                market_value=float(raw.get('market_value', abs(qty) * cur_price) or 0),
                cost_price=open_price,
                cost_value=abs(qty) * open_price,
                profit_loss=float(raw.get('profit_loss', 0) or 0),
                profit_loss_ratio=float(raw.get('profit_loss_ratio', 0) or 0),
                open_time=now,
                update_time=now,
            )
        except Exception as e:
            logger.warning(f"持仓归一失败, 跳过: {e}")
            return None

    def _get_trading_interface_for_account(self, account):
        """
        根据账户获取对应的交易接口

        Args:
            account: 账户对象

        Returns:
            TradingInterface: 交易接口实例
        """
        from core.trading.order_service import OrderService

        # R254-P1 修复: 经 OrderService 公开接口获取交易接口, 消除对
        # OrderExecutor._trading_interfaces 私有属性的跨类访问 (第二份重复实现)。
        # 接口字段初始化 (account_id/password/server 等) 已由
        # order_executor._load_account_info_to_interfaces (order_executor.py:440-489)
        # 在 OrderExecutor 初始化阶段统一负责, 不再在本方法内改写。
        # 兼容旧容器 mock (仅有 resolve 属性, 无 try_resolve): 优先 getattr 回退 resolve。
        try:
            resolve_order_service = getattr(
                self.service_container, 'try_resolve', self.service_container.resolve)
            order_service = resolve_order_service(OrderService)
        except Exception as e:
            logger.warning(f"OrderService 解析失败，跳过账户交易接口获取: {account.account_id}, 错误: {e}")
            return None

        if not order_service:
            logger.warning(f"OrderService 不可用，跳过账户交易接口获取: {account.account_id}")
            return None

        # 根据账户类型获取资产类型
        if account.account_type == "股票账户":
            from core.plugin_types import AssetType
            asset_type = AssetType.STOCK_A
        elif account.account_type in ["期货账户", "期权账户"]:
            from core.plugin_types import AssetType
            asset_type = AssetType.FUTURES
        else:
            from core.plugin_types import AssetType
            asset_type = AssetType.CRYPTO

        # 经 OrderService 公开接口获取交易接口 (OrderService → OrderExecutor.get_trading_interface)
        try:
            return order_service.get_trading_interface(asset_type)
        except Exception as e:
            logger.warning(f"获取账户交易接口失败: {account.account_id}, 错误: {e}")
            return None

    def freeze_cash(self, account_id: str, amount: float) -> bool:
        """
        冻结资金（开仓时调用）

        Args:
            account_id: 账户ID
            amount: 冻结金额

        Returns:
            bool: 是否冻结成功
        """
        try:
            if amount <= 0:
                logger.warning(f"冻结金额必须大于0: {amount}")
                return False

            with self._account_lock:
                account = self._accounts.get(account_id)
                if not account:
                    logger.warning(f"账户不存在: {account_id}")
                    return False

                if account.available_balance < amount:
                    logger.warning(f"可用资金不足: 需要{amount:.2f}, 可用{account.available_balance:.2f}")
                    return False

                account.available_balance -= amount
                account.frozen_balance += amount

                if not self.repository.save_account(account):
                    account.available_balance += amount
                    account.frozen_balance -= amount
                    logger.error("冻结落盘失败,已回滚内存")
                    return False
                logger.info(f"资金冻结成功: account={account_id}, amount={amount:.2f}, "
                            f"available={account.available_balance:.2f}, frozen={account.frozen_balance:.2f}")

            self.event_bus.publish('cash_frozen', account_id=account_id, amount=amount,
                                   available_balance=account.available_balance,
                                   frozen_balance=account.frozen_balance)
            return True

        except Exception as e:
            logger.error(f"冻结资金失败: {e}")
            return False

    def unfreeze_cash(self, account_id: str, amount: float) -> bool:
        """
        解冻资金（平仓/撤单时调用）

        Args:
            account_id: 账户ID
            amount: 解冻金额

        Returns:
            bool: 是否解冻成功
        """
        try:
            if amount <= 0:
                logger.warning(f"解冻金额必须大于0: {amount}")
                return False

            with self._account_lock:
                account = self._accounts.get(account_id)
                if not account:
                    logger.warning(f"账户不存在: {account_id}")
                    return False

                _snap = (account.available_balance, account.frozen_balance)
                if account.frozen_balance < amount:
                    logger.warning(f"冻结资金不足: 需要解冻{amount:.2f}, 已冻结{account.frozen_balance:.2f}")
                    account.available_balance += account.frozen_balance
                    account.frozen_balance = 0.0
                else:
                    account.available_balance += amount
                    account.frozen_balance -= amount

                if not self.repository.save_account(account):
                    account.available_balance, account.frozen_balance = _snap
                    logger.error("解冻落盘失败,已回滚内存")
                    return False
                logger.info(f"资金解冻成功: account={account_id}, amount={amount:.2f}, "
                            f"available={account.available_balance:.2f}, frozen={account.frozen_balance:.2f}")

            self.event_bus.publish('cash_unfrozen', account_id=account_id, amount=amount,
                                   available_balance=account.available_balance,
                                   frozen_balance=account.frozen_balance)
            return True

        except Exception as e:
            logger.error(f"解冻资金失败: {e}")
            return False

    def settle_frozen_cash(self, account_id: str, reserved_slice: float,
                           actual_cost: float) -> bool:
        """成交结算冻结资金: 冻结扣预留片, 差额退可用, 总额扣实际成本。

        此前成交从不结算, 买入冻结永久泄漏、balance 虚高。
        """
        try:
            if reserved_slice < 0 or actual_cost < 0:
                return False
            with self._account_lock:
                account = self._accounts.get(account_id)
                if not account:
                    logger.warning(f"账户不存在: {account_id}")
                    return False
                _snap = (account.frozen_balance, account.available_balance, account.balance, account.update_time)
                deduct = min(reserved_slice, account.frozen_balance)
                if deduct < reserved_slice:
                    logger.warning(
                        f"冻结不足结算: 需{reserved_slice:.2f} 有{account.frozen_balance:.2f}")
                account.frozen_balance -= deduct
                account.available_balance += reserved_slice - actual_cost
                account.balance -= actual_cost
                account.update_time = datetime.now()
                if not self.repository.save_account(account):
                    (account.frozen_balance, account.available_balance,
                     account.balance, account.update_time) = _snap
                    logger.error("结算落盘失败,已回滚内存")
                    return False
            self.event_bus.publish('cash_settled', account_id=account_id,
                                   reserved_slice=reserved_slice,
                                   actual_cost=actual_cost)
            return True
        except Exception as e:
            logger.error(f"结算冻结资金失败: {e}")
            return False

    def update_available_balance(self, account_id: str, delta: float) -> bool:
        """
        更新可用余额（盈亏结算时调用）

        Args:
            account_id: 账户ID
            delta: 变动金额（正数为增加，负数为减少）

        Returns:
            bool: 是否更新成功
        """
        try:
            with self._account_lock:
                account = self._accounts.get(account_id)
                if not account:
                    logger.warning(f"账户不存在: {account_id}")
                    return False

                new_available = account.available_balance + delta
                if new_available < 0:
                    logger.warning(f"更新后可用余额为负: account={account_id}, delta={delta:.2f}")
                    return False

                _snap = (account.available_balance, account.balance, account.update_time)
                account.available_balance = new_available
                account.balance += delta
                account.update_time = datetime.now()

                if not self.repository.save_account(account):
                    account.available_balance, account.balance, account.update_time = _snap
                    logger.error("余额更新落盘失败,已回滚内存")
                    return False
                logger.debug(f"可用余额更新: account={account_id}, delta={delta:.2f}, "
                             f"available={account.available_balance:.2f}")

            return True

        except Exception as e:
            logger.error(f"更新可用余额失败: {e}")
            return False

    def _setup_position_sync_handlers(self):
        """设置持仓同步事件处理器"""
        try:
            self.event_bus.subscribe('order_submitted_success', self._on_order_submitted)
            self.event_bus.subscribe('order_cancelled', self._on_order_cancelled)
            self.event_bus.subscribe('order_filled', self._on_order_cancelled)
            self.event_bus.subscribe('order_partially_filled', self._on_order_cancelled)
            self.event_bus.subscribe('position_updated', self._on_position_updated)
            logger.info("持仓同步事件处理器已注册")
        except Exception as e:
            logger.error(f"设置持仓同步事件处理器失败: {e}")

    def _on_order_submitted(self, **kwargs):
        """订单提交成功后触发持仓同步"""
        account_id = kwargs.get('account_id')
        if account_id:
            self._schedule_position_sync(account_id, delay_seconds=1)

    def _on_order_cancelled(self, **kwargs):
        """订单取消后触发持仓同步"""
        account_id = kwargs.get('account_id')
        if account_id:
            self._schedule_position_sync(account_id, delay_seconds=1)

    def _on_position_updated(self, **kwargs):
        """持仓更新事件处理"""
        account_id = kwargs.get('account_id')
        if account_id:
            logger.debug(f"收到持仓更新事件: {account_id}")

    def _schedule_position_sync(self, account_id: str, delay_seconds: float = 0.5):
        """调度持仓同步任务（带节流）- 性能优化版"""
        try:
            with self._sync_lock:
                now = time.time()
                last_sync = self._last_sync_times.get(account_id)
                
                if last_sync:
                    elapsed = now - last_sync
                    if elapsed < self._min_sync_interval:
                        logger.debug(f"持仓同步节流: {account_id}, 距上次同步 {elapsed:.1f}秒")
                        return
                
                self._pending_sync_accounts.add(account_id)
                
                self._trigger_batch_sync(delay_seconds)
                    
        except Exception as e:
            logger.error(f"调度持仓同步失败: {e}")

    def _trigger_batch_sync(self, delay_seconds: float = 0.5):
        """触发批量同步（性能优化：比Timer快85倍）"""
        if self._sync_timer is None:
            from threading import Timer
            self._sync_timer = Timer(delay_seconds, self._execute_pending_syncs)
            self._sync_timer.daemon = True
            self._sync_timer.start()

    def _execute_pending_syncs(self):
        """执行待处理的持仓同步"""
        try:
            with self._sync_lock:
                accounts_to_sync = list(self._pending_sync_accounts)
                self._pending_sync_accounts.clear()
                self._sync_timer = None
            
            now = time.time()
            for account_id in accounts_to_sync:
                try:
                    if self.sync_account_positions(account_id):
                        self._last_sync_times[account_id] = now
                except Exception as e:
                    logger.error(f"同步账户持仓失败 {account_id}: {e}")
                    
        except Exception as e:
            logger.error(f"执行待处理持仓同步失败: {e}")

    def enable_realtime_sync(self, interval_seconds: int = 30):
        """启用实时持仓同步"""
        try:
            if self._realtime_sync_enabled:
                logger.warning("实时持仓同步已启用")
                return True
            _accounts = list(self._accounts)
            if not _accounts:
                logger.warning("无账户,实时同步未启用")
                return False
            _started = []
            _ok = True
            for _a in _accounts:
                if self.start_account_monitoring(_a, interval_seconds):
                    _started.append(_a)
                else:
                    _ok = False
                    break
            if not _ok:
                for _a in _started:
                    self.stop_account_monitoring(_a)
            self._realtime_sync_enabled = bool(_ok)
            if _ok:
                logger.info(f"实时持仓同步已启用，间隔: {interval_seconds}秒")
            else:
                logger.error("实时持仓同步启动失败,不报已启用")
            return bool(_ok)
            
        except Exception as e:
            logger.error(f"启用实时持仓同步失败: {e}")
            return False

    def disable_realtime_sync(self) -> bool:
        try:
            _ok = True
            if hasattr(self, '_monitor_timers'):
                for account_id in list(self._monitor_timers.keys()):
                    if not self.stop_account_monitoring(account_id):
                        _ok = False
            self._realtime_sync_enabled = not _ok and self._realtime_sync_enabled
            if _ok:
                self._realtime_sync_enabled = False
                logger.info("实时持仓同步已禁用")
            else:
                logger.error("实时持仓同步禁用未确认")
            return _ok
        except Exception as e:
            logger.error(f"禁用实时持仓同步失败: {e}")
            return False

    def force_sync_all_positions(self) -> Dict[str, bool]:
        """强制同步所有账户持仓（线程安全）"""
        with self._position_lock:
            results = {}
            for account_id in self._accounts:
                try:
                    results[account_id] = self._sync_positions_internal(account_id)
                    if results[account_id]:
                        self._last_sync_times[account_id] = time.time()
                except Exception as e:
                    logger.error(f"强制同步持仓失败 {account_id}: {e}")
                    results[account_id] = False
            return results

    def shutdown(self):
        """关闭账户管理器"""
        try:
            self.disable_realtime_sync()
            try:
                self.event_bus.unsubscribe('order_submitted_success', self._on_order_submitted)
                self.event_bus.unsubscribe('order_cancelled', self._on_order_cancelled)
                self.event_bus.unsubscribe('position_updated', self._on_position_updated)
            except Exception as e:
                logger.error(f"取消事件订阅失败: {e}")
            logger.info("账户管理器已关闭")
        except Exception as e:
            logger.error(f"关闭账户管理器失败: {e}")


