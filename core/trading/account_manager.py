#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
账户管理器

管理账户、持仓、资金等信息
"""

from typing import Dict, List, Optional
from datetime import datetime, timedelta
from loguru import logger
import threading
import copy
import math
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
            positions = self.repository.get_positions(raise_on_error=True)
            fund_infos = self.repository.get_all_fund_infos(raise_on_error=True)
            with self._account_lock, self._position_lock, self._fund_info_lock:
                self._accounts.clear(); self._positions.clear(); self._fund_infos.clear()
                for account in accounts:
                    self._accounts[account.account_id] = account
                for _p in positions:
                    if _p.account_id in self._accounts:
                        self._positions[_p.position_id] = _p
                for _f in fund_infos:
                    if _f.account_id in self._accounts:
                        self._fund_infos[_f.account_id] = _f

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
            self._publish_safe('account_load_failed', error=str(e))
            return False

    def is_initialized(self) -> bool:
        """检查账户管理器是否已初始化

        Returns:
            bool: 是否初始化成功
        """
        from core.bool_parsing import strict_bool as _sb_am
        return _sb_am(getattr(self, '_initialized', False))

    def refresh_accounts(self) -> bool:
        """从数据库刷新所有账户数据

        Returns:
            bool: 是否刷新成功
        """
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: refresh_accounts')
            return False
        try:
            import time as _t; _snap = _t.time()
            accounts = self.repository.get_accounts(raise_on_error=True)
            with self._account_lock:
                old_count = len(self._accounts)
                self._accounts = self._merge_newer(
                    self._accounts, {a.account_id: a for a in accounts}, _snap)
                new_count = len(self._accounts)
                if old_count != new_count:
                    logger.info(f"✓ 账户数据已刷新: {old_count} -> {new_count} 个账户")
                else:
                    logger.debug(f"✓ 账户数据已刷新: {new_count} 个账户")

            self._publish_safe('accounts_refreshed', count=new_count)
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: refresh_account')
            return False
        try:
            account = self.repository.get_account(account_id, raise_on_error=True)
            
            with self._account_lock:
                if account:
                    _old = self._accounts.get(account_id)
                    if _old is not None:
                        self._accounts[account_id] = self._merge_newer(
                            {account_id:_old},{account_id:account})[account_id]
                    else:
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: refresh_positions')
            return False
        try:
            import time as _t; _snap=_t.time()
            positions = self.repository.get_positions(raise_on_error=True)
            
            with self._account_lock:
                _known=set(self._accounts)
            _kept=[p for p in positions if p.account_id in _known]
            if len(_kept)!=len(positions): logger.warning(f"刷新持仓过滤孤儿行 {len(positions)-len(_kept)} 条")
            with self._position_lock:
                # 迭代101: 锁外快照整表覆盖可抹掉刚落盘的变更, 按update_time合并保留较新
                self._positions=self._merge_newer(self._positions,{p.position_id:p for p in _kept},_snap)
                count = len(_kept)
                logger.debug(f"✓ 持仓数据已刷新: {count} 条记录")

            self._publish_safe('positions_refreshed', count=count)
            return True

        except Exception as e:
            logger.error(f"✗ 刷新持仓数据失败: {e}")
            return False

    def refresh_fund_infos(self) -> bool:
        """从数据库刷新所有资金信息数据

        Returns:
            bool: 是否刷新成功
        """
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: refresh_fund_infos')
            return False
        try:
            import time as _t; _snap=_t.time()
            fund_infos = self.repository.get_all_fund_infos(raise_on_error=True)
            
            with self._account_lock:
                _known=set(self._accounts)
            _kept=[f for f in fund_infos if f.account_id in _known]
            if len(_kept)!=len(fund_infos): logger.warning(f"刷新资金过滤孤儿行 {len(fund_infos)-len(_kept)} 条")
            with self._fund_info_lock:
                self._fund_infos=self._merge_newer(self._fund_infos,{f.account_id:f for f in _kept},_snap)
                count = len(_kept)
                logger.debug(f"✓ 资金信息已刷新: {count} 条记录")

            self._publish_safe('fund_infos_refreshed', count=count)
            return True

        except Exception as e:
            logger.error(f"✗ 刷新资金信息失败: {e}")
            return False

    def sync_all_from_database(self) -> Dict[str, int]:
        """从数据库同步所有数据

        Returns:
            Dict[str, int]: 各类型数据的同步结果统计
        """
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: sync_all_from_database')
            return {'accounts': -1, 'positions': -1, 'fund_infos': -1, 'error': 'shutdown'}
        results = {
            'accounts': 0,
            'positions': 0,
            'fund_infos': 0
        }

        try:
            import time as _t; _snap=_t.time()
            accounts = self.repository.get_accounts(raise_on_error=True)
            positions = self.repository.get_positions(raise_on_error=True)
            fund_infos = self.repository.get_all_fund_infos(raise_on_error=True)
            _na={a.account_id:a for a in accounts}
            _np={p.position_id:p for p in positions if p.account_id in _na}
            _nf={f.account_id:f for f in fund_infos if f.account_id in _na}
            with self._account_lock, self._position_lock, self._fund_info_lock:
                # 迭代101: 取数期间并发freeze已落盘时快照陈旧, 整表覆盖
                # 会把内存打回未冻结致同一份钱冻两次。按update_time合并。
                self._accounts=self._merge_newer(self._accounts,_na,_snap)
                self._positions=self._merge_newer(self._positions,_np,_snap)
                self._fund_infos=self._merge_newer(self._fund_infos,_nf,_snap)
                _na,_np,_nf=self._accounts,self._positions,self._fund_infos
            results['accounts']=len(_na); results['positions']=len(_np); results['fund_infos']=len(_nf)

            logger.info(f"✓ 全量数据同步完成: 账户{results['accounts']}个, 持仓{results['positions']}条, 资金{results['fund_infos']}条")

            self._publish_safe('all_data_synced', results=results)
            return results

        except Exception as e:
            logger.error(f"✗ 全量数据同步失败: {e}")
            return {'accounts': -1, 'positions': -1, 'fund_infos': -1,
                    'error': str(e)}

    def _publish_safe(self, event_name, **kwargs):
        """落盘/内存提交后的通知发布:异常只记标记,不翻转已提交操作的成败,
        防调用方误以为失败重试双计。返回发布回执或None。"""
        try:
            receipt = self.event_bus.publish(event_name, **kwargs)
            from core.bool_parsing import receipt_delivered as _rd
            if not _rd(receipt):
                self.last_publish_error = f"{event_name}: receipt={receipt!r}"
            elif receipt is False:
                self.last_publish_error = f"{event_name}: publish_rejected"
            else:
                self.last_publish_error = None
            return receipt
        except Exception as e:
            self.last_publish_error = f"{event_name}: {e}"
            logger.error(f"事件发布失败(操作已提交不翻转): {event_name}: {e}")
            return None

    @staticmethod
    def _merge_newer(old: dict, new: dict, snapshot_ts: float = None) -> dict:
        import time as _time
        _now = _time.time()
        def _ts(o):
            v = getattr(o, 'update_time', None) or getattr(o, 'updated_at', None)
            try:
                _v = v.timestamp() if hasattr(v, 'timestamp') else float(v or 0)
            except Exception:
                return 0.0
            if _v != _v or _v > _now + 60:
                return 0.0  # 未来时间戳不参与胜负,不得压制真实更新
            return _v
        def _terminal(o):
            st = getattr(o, 'status', None)
            return str(getattr(st, 'value', st) or '').lower() in ('closed', 'deleted')
        out = dict(new)
        for k, v in (old or {}).items():
            if k in out:
                if _terminal(out[k]) and not _terminal(v):
                    continue  # DB终态单调优先,旧active快照不得复活
                if _terminal(v) and not _terminal(out[k]):
                    out[k] = v
                elif _ts(v) > _ts(out[k]):
                    out[k] = v
            elif snapshot_ts is not None and _ts(v) > snapshot_ts and not _terminal(v):
                out[k] = v  # 快照取数期间新建,不整表合并丢弃假空
        return out

    def create_account(self, account: Account) -> bool:
        """创建账户

        Args:
            account: 账户对象

        Returns:
            bool: 是否创建成功
        """
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: create_account')
            return False
        try:
            account=copy.deepcopy(account)  # 不改调用方对象
            import math as _m
            for _f in ('available_balance','total_balance','frozen_balance'):
                _v = getattr(account, _f, None)
                if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v)):
                    logger.error(f"账户余额非法拒绝创建: {_f}")
                    return False
            with self._account_lock:
                if account.account_id in self._accounts:
                    logger.warning(f"账户已存在: {account.account_id}")
                    return False
                # 迭代101: 只查内存时DB已有账户被INSERT OR REPLACE整体
                # 覆盖余额/凭据/归属。DB层查存在性与user_id。
                try:
                    _db_acct = self.repository.get_account(account.account_id, raise_on_error=True)
                except Exception as _de:
                    logger.error(f"创建账户前DB存在性查询失败拒绝: {_de}")
                    return False
                if _db_acct is not None:
                    logger.warning(f"账户已存在于DB, 拒绝覆盖创建: {account.account_id}")
                    return False

                if not account.institution_name:
                    logger.warning(f"账户缺少机构名称: {account.account_id}")
                
                if not account.trading_interface_type:
                    logger.warning(f"账户未指定交易接口类型，将使用默认值: {account.account_id}")
                    account.trading_interface_type = TradingInterfaceType.MOCK

                if not self._save_account_safe(account):
                    logger.error(f"保存账户到数据库失败: {account.account_id}")
                    return False

                self._accounts[account.account_id] = copy.deepcopy(account)
                
                logger.info(f"账户创建成功: {account.account_id}, 机构: {account.institution_name}, 交易接口: {account.trading_interface_type.value}")

            self._publish_safe('account_created', account_id=account.account_id, account_name=account.account_name, institution_name=account.institution_name, trading_interface_type=account.trading_interface_type.value)
            if getattr(self, '_realtime_sync_enabled', False):
                if not self.start_account_monitoring(account.account_id, getattr(self, '_monitor_interval_seconds', 30)):
                    # 账户已落盘入内存,监控失败是降级不是创建失败:
                    # 返False会让调用方重试撞"账户已存在"
                    self.last_create_account_error = f"monitoring_start_failed:{account.account_id}"
                    logger.error(f"新账户监控启动失败,实时同步覆盖不全(账户已创建): {account.account_id}")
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: update_account')
            return False
        try:
            import math as _m
            _money_fields = ('balance', 'available_balance',
                             'frozen_balance', 'market_value',
                             'total_assets', 'profit_loss',
                             'profit_loss_ratio', 'total_balance')
            for _f in _money_fields:
                if hasattr(account, _f):
                    _v = getattr(account, _f)
                    if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v)):
                        logger.error(f"账户余额非法拒绝更新: {_f}")
                        return False
            with self._account_lock:
                if account.account_id not in self._accounts:
                    logger.warning(f"账户不存在: {account.account_id}")
                    return False
                _cur = self._accounts[account.account_id]
                if str(getattr(getattr(_cur,'status',None),'value',getattr(_cur,'status',''))).lower() == 'closed':
                    logger.error(f"已关闭账户拒绝更新复活: {account.account_id}")
                    return False

                # 整行LWW防陈旧快照回滚资金:余额/市值/盈亏/metadata/
                # user_id/create_time/status以内存现值为准合并,
                # 配置字段才接受传入值(对话框快照不得抹冻结)
                # 传入状态/余额与现值不同却被静默忽略返True=假成功,显式拒绝
                for _f in ('status',):
                    _iv=getattr(account,_f,None); _cv=getattr(_cur,_f,None)
                    _iv=getattr(_iv,'value',_iv); _cv=getattr(_cv,'value',_cv)
                    if _iv is not None and _iv != _cv:
                        logger.error(f"update_account不接受{_f}变更须走专用方法: {account.account_id}")
                        return False
                # 余额类与现值不同显式拒绝:此前静默忽略返True假成功,
                # 调用方以为新余额已生效。资金变更须走资金同步/
                # update_fund_info,配置更新须带现值快照。
                for _f in _money_fields:
                    if not hasattr(account, _f):
                        continue
                    # total_balance 是 balance 别名:现值取同名字段,
                    # 缺失时与 balance 互核
                    _cv = getattr(_cur, _f, getattr(_cur, 'balance', None)
                                  if _f == 'total_balance' else None)
                    if not hasattr(_cur, _f) and _f != 'total_balance':
                        continue
                    if _f == 'total_balance' and not hasattr(_cur, _f) \
                            and not hasattr(_cur, 'balance'):
                        continue
                    _iv = getattr(account, _f)
                    if _iv is None or _cv is None:
                        if _iv is not _cv:
                            logger.error(f"update_account不接受{_f}变更(现值{_cv!r}->传入{_iv!r})须走资金同步: {account.account_id}")
                            return False
                        continue
                    if isinstance(_cv, bool) or not isinstance(_cv, (int, float)) \
                            or not _m.isfinite(_cv) \
                            or not _m.isclose(float(_iv), float(_cv),
                                              rel_tol=1e-9, abs_tol=1e-9):
                        logger.error(f"update_account不接受{_f}变更(现值{_cv!r}->传入{_iv!r})须走资金同步: {account.account_id}")
                        return False
                _merged = copy.deepcopy(account)
                for _f in ('balance','available_balance','frozen_balance','market_value',
                           'total_assets','profit_loss','profit_loss_ratio',
                           'metadata','user_id','create_time','status',
                           'trading_day','margin_ratio','maintenance_margin'):
                    if hasattr(_cur, _f):
                        setattr(_merged, _f, copy.deepcopy(getattr(_cur, _f)))
                if not self._save_account_safe(_merged):
                    logger.error(f"保存账户到数据库失败: {account.account_id}")
                    return False

                self._accounts[account.account_id] = copy.deepcopy(_merged)
                
                logger.debug(f"账户信息更新成功: {account.account_id}")

            self._publish_safe('account_updated', account_id=account.account_id, account_name=account.account_name)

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
            _a = self._accounts.get(account_id)
            return copy.deepcopy(_a) if _a is not None else None  # 活引用隔离,外部改动不毒化内部状态

    def query_accounts(self, query: AccountQuery) -> List[Account]:
        """
        查询账户列表

        Args:
            query: 查询条件

        Returns:
            List[Account]: 账户列表
        """
        try:
            if not isinstance(query, AccountQuery):
                self.last_query_error = f'query须AccountQuery: {type(query).__name__}'; return []
            try:
                query.validate()  # 空身份/坏枚举不得扩大为全表
            except Exception as _ve:
                self.last_query_error = str(_ve); return []
            if query.limit is not None and (isinstance(query.limit, bool) or not isinstance(query.limit, int) or not (1 <= query.limit <= 10000)):
                self.last_query_error = f'limit非法: {query.limit!r}'; return []
            if isinstance(query.offset, bool) or not isinstance(query.offset, int) or not (0 <= query.offset <= 200000):
                self.last_query_error = f'offset非法: {query.offset!r}'; return []
            if query.sort_by not in (None, '', 'create_time', 'update_time', 'balance'):
                self.last_query_error = f'sort_by未知: {query.sort_by!r}'; return []
            if query.sort_order not in (None, 'asc', 'desc'):
                self.last_query_error = f'sort_order未知: {query.sort_order!r}'; return []
            with self._account_lock:
                accounts = list(self._accounts.values())

                if query.account_id is not None:
                    accounts = [a for a in accounts if a.account_id == query.account_id]

                if query.user_id is not None:
                    accounts = [a for a in accounts if a.user_id == query.user_id]

                if query.account_type is not None:
                    accounts = [a for a in accounts if getattr(a.account_type,'value',a.account_type) == getattr(query.account_type,'value',query.account_type)]

                if query.status is not None:
                    accounts = [a for a in accounts if getattr(a.status,'value',a.status) == getattr(query.status,'value',query.status)]

                if query.sort_by == "create_time":
                    accounts.sort(key=lambda x: x.create_time, reverse=(query.sort_order == "desc"))
                elif query.sort_by == "update_time":
                    accounts.sort(key=lambda x: x.update_time, reverse=(query.sort_order == "desc"))
                elif query.sort_by == "balance":
                    accounts.sort(key=lambda x: x.balance, reverse=(query.sort_order == "desc"))

                accounts = accounts[query.offset:query.offset + (query.limit if query.limit is not None else 5000)]
                accounts = copy.deepcopy(accounts)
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: delete_account')
            return False
        try:
            with self._account_lock:
                if account_id not in self._accounts:
                    logger.warning(f"账户不存在: {account_id}")
                    return False

                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.repository.delete_account(account_id)):
                    logger.error(f"从数据库删除账户失败: {account_id}")
                    return False

                del self._accounts[account_id]
                # 级联清内存持仓/资金/监控,同ID重建不得继承旧仓旧资金
                with self._position_lock:
                    for _pid in [k for k, v in self._positions.items()
                                 if getattr(v, 'account_id', None) == account_id]:
                        del self._positions[_pid]
                with self._fund_info_lock:
                    self._fund_infos.pop(account_id, None)
                self.stop_account_monitoring(account_id)
                
                logger.info(f"账户删除成功: {account_id}")

            self._publish_safe('account_deleted', account_id=account_id)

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
            if getattr(self, '_shutdown', False):
                logger.warning("账户管理器已关闭,拒绝创建持仓"); return False
            with self._account_lock, self._position_lock:  # 锁序account->position,防删账户竞态复活孤儿仓
                _acct = self._accounts.get(position.account_id)
                if _acct is None or str(getattr(_acct.status,'value',_acct.status)).lower() not in ('active',):
                    logger.warning(f"持仓账户不存在/状态异常拒绝创建: {position.account_id}")
                    return False
                if position.position_id in self._positions:
                    logger.warning(f"持仓已存在: {position.position_id}")
                    return False

                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.repository.save_position(position)):
                    logger.error(f"保存持仓到数据库失败: {position.position_id}")
                    return False

                self._positions[position.position_id] = copy.deepcopy(position)
                
                logger.info(f"持仓创建成功: {position.position_id}")

            self._publish_safe('position_created', position_id=position.position_id, account_id=position.account_id, stock_code=position.stock_code)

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
            if getattr(self, '_shutdown', False):
                logger.warning("账户管理器已关闭,拒绝更新持仓"); return False
            with self._account_lock, self._position_lock:
                _acct = self._accounts.get(position.account_id)
                if _acct is None or str(getattr(_acct.status,'value',_acct.status)).lower() not in ('active',):
                    logger.warning(f"持仓账户不存在/状态异常拒绝更新: {position.account_id}")
                    return False
                if position.position_id not in self._positions:
                    logger.warning(f"持仓不存在: {position.position_id}")
                    return False
                _cur_pos = self._positions[position.position_id]
                if _cur_pos.account_id != position.account_id:
                    logger.warning("持仓更新不得变更account_id(移仓拒绝)")
                    return False
                # 身份不可变:stock_code 规范化后同股才放行(裸码/
                # 后缀合并,错市场不合并),side/asset_type 变更拒绝
                def _sym_key(_v):
                    from core.symbol_identity import canonical_key as _ck, \
                        a_share_market_code as _amc
                    _k = _ck(_v)
                    if _k is None:
                        return None
                    if '.' not in _k:
                        _mkt, _code = _amc(_v)
                        if _mkt:
                            return f'{_code}.{_mkt}'
                    return _k
                _cur_key = _sym_key(getattr(_cur_pos, 'stock_code', None))
                _new_key = _sym_key(getattr(position, 'stock_code', None))
                if _cur_key is None or _new_key is None or _cur_key != _new_key:
                    logger.warning(f"持仓更新不得变更stock_code: {getattr(_cur_pos,'stock_code',None)!r}->{getattr(position,'stock_code',None)!r}")
                    return False
                for _f in ('side', 'asset_type'):
                    _iv = getattr(position, _f, None)
                    _cv = getattr(_cur_pos, _f, None)
                    _iv = str(getattr(_iv, 'value', _iv) or '').strip().lower()
                    _cv = str(getattr(_cv, 'value', _cv) or '').strip().lower()
                    if not _iv or not _cv or _iv != _cv:
                        logger.warning(f"持仓更新不得变更{_f}: {_cv!r}->{_iv!r}")
                        return False
                # 陈旧 LWW 拒绝:update_time 须 datetime 且不早于现值
                _new_t = getattr(position, 'update_time', None)
                _cur_t = getattr(_cur_pos, 'update_time', None)
                if not isinstance(_new_t, datetime):
                    logger.warning(f"持仓update_time须datetime拒绝: {_new_t!r}")
                    return False
                if isinstance(_cur_t, datetime):
                    try:
                        _stale = _new_t < _cur_t
                    except TypeError:
                        logger.warning("持仓update_time时区不兼容拒绝")
                        return False
                    if _stale:
                        logger.warning("陈旧持仓更新拒绝覆盖新数据")
                        return False

                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.repository.save_position(position)):
                    logger.error(f"保存持仓到数据库失败: {position.position_id}")
                    return False

                self._positions[position.position_id] = copy.deepcopy(position)
                
                logger.debug(f"持仓信息更新成功: {position.position_id}")

            self._publish_safe('position_updated', position_id=position.position_id, account_id=position.account_id, stock_code=position.stock_code)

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
            _p = self._positions.get(position_id)
            return copy.deepcopy(_p) if _p is not None else None

    def query_positions(self, query: PositionQuery) -> List[Position]:
        """
        查询持仓列表

        Args:
            query: 查询条件

        Returns:
            List[Position]: 持仓列表
        """
        try:
            if not isinstance(query, PositionQuery):
                self.last_query_error = f'query须PositionQuery: {type(query).__name__}'; return []
            try:
                query.validate()
            except Exception as _ve:
                self.last_query_error = str(_ve); return []
            with self._position_lock:
                if query.limit is not None and (isinstance(query.limit, bool) or not isinstance(query.limit, int) or not (0 <= query.limit <= 200000)):
                    self.last_query_error = f'limit非法: {query.limit!r}'; return []
                if isinstance(query.offset, bool) or not isinstance(query.offset, int) or not (0 <= query.offset <= 200000):
                    self.last_query_error = f'offset非法: {query.offset!r}'; return []
                if query.sort_by not in (None, '', 'open_time', 'update_time', 'market_value'):
                    self.last_query_error = f'sort_by未知: {query.sort_by!r}'; return []
                if query.sort_order not in (None, 'asc', 'desc'):
                    self.last_query_error = f'sort_order未知: {query.sort_order!r}'; return []
                positions = list(self._positions.values())

                if query.account_id is not None:
                    positions = [p for p in positions if p.account_id == query.account_id]

                if query.asset_type is not None:
                    positions = [p for p in positions if getattr(p.asset_type,'value',p.asset_type) == getattr(query.asset_type,'value',query.asset_type)]

                if query.stock_code is not None:
                    positions = [p for p in positions if p.stock_code == query.stock_code]

                if query.side is not None:
                    positions = [p for p in positions if getattr(p.side,'value',p.side) == getattr(query.side,'value',query.side)]

                if query.sort_by == "open_time":
                    positions.sort(key=lambda x: x.open_time, reverse=(query.sort_order == "desc"))
                elif query.sort_by == "update_time":
                    positions.sort(key=lambda x: x.update_time, reverse=(query.sort_order == "desc"))
                elif query.sort_by == "market_value":
                    positions.sort(key=lambda x: x.market_value, reverse=(query.sort_order == "desc"))

                positions = positions[query.offset:query.offset + (query.limit if query.limit is not None else 5000)]
                positions = copy.deepcopy(positions)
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: delete_position')
            return False
        try:
            with self._position_lock:
                if position_id not in self._positions:
                    logger.warning(f"持仓不存在: {position_id}")
                    return False

                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.repository.delete_position(position_id)):
                    logger.error(f"从数据库删除持仓失败: {position_id}")
                    return False

                del self._positions[position_id]
                
                logger.info(f"持仓删除成功: {position_id}")

            self._publish_safe('position_deleted', position_id=position_id)

            return True

        except Exception as e:
            logger.error(f"删除持仓失败: {e}")
            return False

    def update_fund_info(self, fund_info: FundInfo, _force_restore: bool = False) -> bool:
        """更新资金信息

        Args:
            fund_info: 资金信息对象

        Returns:
            bool: 是否更新成功
        """
        try:
            if getattr(self, '_shutdown', False):
                logger.warning("账户管理器已关闭,拒绝更新资金"); return False
            with self._account_lock, self._fund_info_lock:  # 检查与落盘同临界区,防删账户后复活资金行
                _acct = self._accounts.get(fund_info.account_id)
                if _acct is None or str(getattr(_acct.status,'value',_acct.status)).lower() not in ('active',):
                    logger.warning(f"资金信息账户不存在/状态异常拒绝: {fund_info.account_id}")
                    return False
                # update_time 须 datetime:字符串/None/数值不得绕
                # 陈旧门覆盖资金(无时间戳=新鲜度未知)
                if not isinstance(getattr(fund_info, 'update_time', None),
                                  datetime):
                    logger.warning(f"资金update_time须datetime拒绝: {getattr(fund_info,'update_time',None)!r}")
                    return False
                _old_fund = self._fund_infos.get(fund_info.account_id)
                if _old_fund is not None:
                    _old_t = getattr(_old_fund, 'update_time', None)
                    if not isinstance(_old_t, datetime):
                        if _force_restore is not True:
                            logger.warning("现存资金update_time非datetime,新鲜度未知拒绝覆盖")
                            return False
                    else:
                        try:
                            _cmp = (fund_info.update_time > _old_t) - \
                                   (fund_info.update_time < _old_t)
                        except TypeError:
                            logger.warning("资金update_time时区不兼容拒绝")
                            return False
                        _content_fields = (
                            'total_balance', 'available_balance',
                            'frozen_balance', 'market_value',
                            'total_assets', 'profit_loss',
                            'profit_loss_ratio', 'margin_used',
                            'margin_available', 'maintenance_margin',
                            'metadata')
                        _diff = any(
                            getattr(fund_info, _f, None)
                            != getattr(_old_fund, _f, None)
                            for _f in _content_fields)
                        if _cmp < 0 or (_cmp == 0 and _diff):
                            # 陈旧或等时异内容覆盖拒绝;等时同内容
                            # 幂等放行。force 仅内部回滚专用+审计。
                            if _force_restore is not True:
                                logger.warning(
                                    "陈旧/等时异内容资金信息拒绝覆盖"
                                    if _cmp == 0 else
                                    "陈旧资金信息拒绝覆盖新数据")
                                return False
                            self.last_fund_restore_audit = {
                                'account_id': fund_info.account_id,
                                'reason': 'force_restore_rollback',
                                'restored_update_time': str(fund_info.update_time),
                                'overwritten_update_time': str(_old_t)}
                            logger.warning(f"资金回滚force-restore: {self.last_fund_restore_audit}")
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.repository.save_fund_info(fund_info)):
                    logger.error(f"保存资金信息到数据库失败: {fund_info.account_id}")
                    return False

                self._fund_infos[fund_info.account_id] = copy.deepcopy(fund_info)
                
                logger.debug(f"资金信息更新成功: {fund_info.account_id}")

            self._publish_safe('fund_updated', account_id=fund_info.account_id, total_assets=fund_info.total_assets)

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
            _f = self._fund_infos.get(account_id)
            return copy.deepcopy(_f) if _f is not None else None

    def get_all_accounts(self) -> List[Account]:
        """
        获取所有账户

        Returns:
            List[Account]: 账户列表
        """
        with self._account_lock:
            return copy.deepcopy(list(self._accounts.values()))

    def get_all_positions(self) -> List[Position]:
        """
        获取所有持仓

        Returns:
            List[Position]: 持仓列表
        """
        with self._position_lock:
            return copy.deepcopy(list(self._positions.values()))

    def get_account_positions(self, account_id: str) -> List[Position]:
        """
        获取指定账户的所有持仓

        Args:
            account_id: 账户ID

        Returns:
            List[Position]: 持仓列表
        """
        with self._position_lock:
            return copy.deepcopy([p for p in self._positions.values() if p.account_id == account_id])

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
            def _desens(obj):
                _sens = ('password','auth_code','software_key','api_key','secret',
                         'passphrase','private_key','token','credential','private')
                if isinstance(obj, dict):
                    return {k: ('***' if v and any(x in str(k).lower() for x in _sens)
                                else _desens(v)) for k, v in obj.items()}
                if isinstance(obj, (list, tuple)):
                    return [_desens(v) for v in obj]
                return obj
            summary = {
                'account': _desens(account.to_dict()),
                'positions': _desens([p.to_dict() for p in positions]),
                'fund_info': _desens(fund_info.to_dict()) if fund_info else None,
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: save_accounts')
            return {getattr(a, 'account_id', ''): False for a in (accounts or [])}
        try:
            results = {}
            
            _seen=set()
            with self._account_lock:
                for account in accounts:
                    if account.account_id in _seen:
                        results[account.account_id] = False
                        continue
                    _seen.add(account.account_id)
                    if account.account_id in self._accounts:
                        results[account.account_id] = self._update_account_internal(account)
                    else:
                        results[account.account_id] = self._create_account_internal(account)

            success_count = sum(1 for result in results.values() if result)
            logger.info(f"批量保存账户完成: {success_count}/{len(accounts)} 成功")
            self._publish_safe('accounts_saved', total=len(accounts), success=success_count)
            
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
        import math as _m
        for _f in ('available_balance','total_balance','frozen_balance','balance','market_value','total_assets'):
            _v = getattr(account, _f, None)
            if _v is not None and (isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _m.isfinite(_v)):
                logger.error(f"账户余额非法拒绝创建: {_f}"); return False
        # 批量保存不得绕过创建保护:DB已有账户拒绝覆盖创建
        try:
            if self.repository.get_account(account.account_id, raise_on_error=True) is not None:
                logger.error(f"账户已存在于DB拒绝覆盖创建: {account.account_id}"); return False
        except Exception as e:
            logger.error(f"创建前DB查询失败拒绝: {e}"); return False
        account = copy.deepcopy(account)  # 不改调用方对象/不存活引用
        if not account.institution_name:
            logger.warning(f"账户缺少机构名称: {account.account_id}")
        if not account.trading_interface_type:
            logger.warning(f"账户未指定交易接口类型，将使用默认值: {account.account_id}")
            account.trading_interface_type = TradingInterfaceType.MOCK
        if not self._save_account_safe(account):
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
        import math as _m
        for _f in ('available_balance','total_balance','frozen_balance','balance','market_value','total_assets'):
            _v = getattr(account, _f, None)
            if _v is not None and (isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _m.isfinite(_v)):
                logger.error(f"账户余额非法拒绝更新: {_f}"); return False
        account = copy.deepcopy(account)
        _cur = self._accounts.get(account.account_id)
        if _cur is None:
            logger.error(f"账户不存在拒绝整行更新: {account.account_id}"); return False
        if str(getattr(getattr(_cur,'status',None),'value',getattr(_cur,'status',''))).lower() in ('closed','frozen','inactive'):
            # 状态/余额以现值为准,批量保存不得复活冻结/关闭账户
            for _f in ('status','balance','available_balance','frozen_balance','market_value','total_assets','profit_loss','profit_loss_ratio','metadata','user_id','create_time','trading_day','margin_ratio','maintenance_margin'):
                if hasattr(_cur,_f): setattr(account,_f,copy.deepcopy(getattr(_cur,_f)))
        else:
            for _f in ('balance','available_balance','frozen_balance','market_value','total_assets','profit_loss','profit_loss_ratio','metadata','user_id','create_time','status','trading_day','margin_ratio','maintenance_margin'):
                if hasattr(_cur,_f): setattr(account,_f,copy.deepcopy(getattr(_cur,_f)))
        if not self._save_account_safe(account):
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: start_account_monitoring')
            return False
        try:
            if account_id not in self._accounts:
                logger.warning(f"账户不存在,监控未启动: {account_id}")
                return False
            if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float)) or not math.isfinite(interval_seconds) or interval_seconds <= 0:
                return False
            from PyQt5.QtCore import QTimer
            if not hasattr(self, '_monitor_timers'):
                self._monitor_timers = {}
            _existing = self._monitor_timers.get(account_id)
            if _existing is not None and _existing.isActive():
                return True
            timer = QTimer()
            timer.timeout.connect(lambda: self._monitor_account_status(account_id))
            timer.start(max(1000,int(interval_seconds * 1000)))  # 零间隔忙循环防护,最小1秒
            if not timer.isActive():
                return False
            self._monitor_timers[account_id] = timer
            self._monitor_interval_seconds = interval_seconds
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
            if not account:
                return
            new_status = account.status

            if old_status != new_status:
                logger.info(f"账户状态变化: {account_id} {old_status} -> {new_status}")
                self._publish_safe('account_status_changed', account_id=account_id, old_status=old_status.value if old_status else None, new_status=new_status.value if new_status else None)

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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: sync_account_fund')
            return False
        # 迭代118: 券商查询锁外执行,卡住不冻结全部账户读写;
        # 应用阶段才持 account->fund 锁序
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
            if getattr(trading_interface, 'is_real_broker', False) is not True:
                # 身份契约与OrderExecutor一致:模拟/未知接口资金不得落盘真实账户
                logger.warning(f"非真实券商接口资金拒绝落盘真实账户: {account_id}")
                self.last_sync_error = 'non_real_broker_fund_rejected'
                return False
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(trading_interface, '_logged_in', False)) is not True:
                logger.warning(f"交易接口未登录, 资金不同步: {account_id}")
                self.last_sync_error = 'trading_interface_not_logged_in'
                return False

            _gen0 = getattr(trading_interface, '_session_generation', None)
            _bound0 = getattr(trading_interface, 'bound_account_id', None)
            raw_fund = trading_interface.query_fund_info(account_id)
            fund_info = self._normalize_broker_fund(account, raw_fund)
            if fund_info is None:
                logger.warning(f"获取账户资金失败: {account_id}")
                return False
            # assessed=False 字段保留旧值不假零覆写(CTP市值/盈亏未评估)
            _assessed = {}
            if isinstance(raw_fund, dict):
                _assessed = {k: raw_fund.get(k) for k in
                             ('market_value_assessed', 'profit_assessed')}
            elif isinstance(raw_fund, FundInfo):
                _md = raw_fund.metadata or {}
                _assessed = {k: _md.get(k) for k in
                             ('market_value_assessed', 'profit_assessed')}
            with self._account_lock, self._fund_info_lock:
                # 迭代127: 查询与应用间世代/绑定/身份/账户存在复核防串号落盘
                if (getattr(trading_interface, '_session_generation', None) != _gen0
                        or getattr(trading_interface, 'bound_account_id', None) != _bound0
                        or getattr(trading_interface, 'is_real_broker', False) is not True
                        or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(trading_interface, '_logged_in', False)) is not True
                        or self.get_account(account_id) is None):
                    self.last_sync_error = 'sync_identity_changed_during_query'
                    return False
                return self._apply_synced_fund(account_id, fund_info, _assessed)

        except Exception as e:
            logger.error(f"同步账户资金失败: {e}")
            return False

    def _apply_synced_fund(self, account_id, fund_info, _assessed=None) -> bool:
        try:
            _old_fund = self.get_fund_info(account_id)
            from core.bool_parsing import strict_bool as _sb_fund
            def _unassessed(_k):
                _v = (_assessed or {}).get(_k)
                return _v is not None and not _sb_fund(_v)
            if _old_fund is not None and _assessed:
                if _unassessed('market_value_assessed'):
                    fund_info.market_value = _old_fund.market_value
                if _unassessed('profit_assessed'):
                    fund_info.profit_loss = _old_fund.profit_loss
            if not self.update_fund_info(fund_info):
                logger.warning(f"资金信息落盘失败: {account_id}")
                return False
            # 回写内部账户余额字段(get_account是深拷贝,改它不回写=内存永久陈旧)
            with self._account_lock:
                _internal = self._accounts.get(account_id)
                if _internal is None:
                    logger.error(f"账户同步中消失: {account_id}"); return False
                # iter222: 快照含metadata(day_start写入在落盘前,
                # 回滚不恢复会留假日初基准掩盖/误报日亏损)
                _snap = (_internal.available_balance, _internal.frozen_balance, _internal.balance,
                         _internal.market_value, _internal.total_assets, _internal.update_time,
                         copy.deepcopy(getattr(_internal, 'metadata', None)))
                # 日初权益写入方:当日首次同步以同步前总资产为日初基准
                # (含浮亏口径),此前只有读取方恒走已实现
                try:
                    from core.quant_rules import market_now as _mn
                    _today = _mn().strftime('%Y-%m-%d')
                    _meta = dict(getattr(_internal, 'metadata', None) or {})
                    if str(_meta.get('day_start_date') or '') != _today:
                        _base = _internal.total_assets
                        if not (isinstance(_base,(int,float)) and not isinstance(_base,bool) and _base==_base and abs(_base)!=float('inf') and _base>0):
                            _base = fund_info.total_assets
                        if isinstance(_base,(int,float)) and _base==_base and abs(_base)!=float('inf') and _base>0:
                            _meta['day_start_equity'] = float(_base)
                            _meta['day_start_date'] = _today
                            _internal.metadata = _meta
                except Exception as _de:
                    logger.warning(f"日初权益写入失败: {_de}")
                _internal.available_balance = fund_info.available_balance
                _internal.frozen_balance = fund_info.frozen_balance
                _internal.balance = fund_info.total_balance  # balance=含冻结总余额,total_balance派生同值不另加frozen
                _internal.market_value = fund_info.market_value
                _internal.total_assets = fund_info.total_assets
                _internal.update_time = (_snap[5] if (_assessed and (_unassessed('market_value_assessed') or _unassessed('profit_assessed')) and _old_fund is not None) else (getattr(fund_info,'update_time',None) or _snap[5]))
                if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.repository.save_account(copy.deepcopy(_internal))):
                    (_internal.available_balance, _internal.frozen_balance, _internal.balance,
                     _internal.market_value, _internal.total_assets, _internal.update_time,
                     _internal.metadata) = _snap
                    # 资金已落盘而账户失败=部分应用: 回滚旧资金(无旧则清内存并标记)
                    if _old_fund is not None:
                        self.last_sync_error = 'fund_rollback_failed' if not self.update_fund_info(_old_fund, _force_restore=True) else self.last_sync_error
                    else:
                        with self._fund_info_lock:
                            self._fund_infos.pop(account_id, None)
                        self.last_sync_error = 'fund_persisted_account_failed_no_prior'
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: sync_account_positions')
            return False
        # 迭代118: 券商查询锁外,应用阶段持 account->position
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
            if getattr(trading_interface, 'is_real_broker', False) is not True:
                logger.warning(f"非真实券商接口持仓拒绝同步真实账户: {account_id}")
                self.last_sync_error = 'non_real_broker_position_rejected'
                return False
            if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(trading_interface, '_logged_in', False)) is not True:
                logger.warning(f"交易接口未登录: {account_id}")
                self.last_sync_error = 'trading_interface_not_logged_in'
                return False

            _gen0 = getattr(trading_interface, '_session_generation', None)
            _bound0 = getattr(trading_interface, 'bound_account_id', None)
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
                if position.position_id in seen_ids:
                    self.last_sync_error = f'券商持仓重复行拒绝同步:{position.position_id}'
                    logger.error(self.last_sync_error)
                    return False
                seen_ids.add(position.position_id)
            with self._account_lock, self._position_lock:
                if (getattr(trading_interface, '_session_generation', None) != _gen0
                        or getattr(trading_interface, 'bound_account_id', None) != _bound0
                        or getattr(trading_interface, 'is_real_broker', False) is not True
                        or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(trading_interface, '_logged_in', False)) is not True
                        or self.get_account(account_id) is None):
                    self.last_sync_error = 'sync_identity_changed_during_query'
                    return False
                return self._apply_synced_positions(account_id, normalized, seen_ids)

        except Exception as e:
            logger.error(f"同步账户持仓失败: {e}")
            return False

    def _apply_synced_positions(self, account_id, normalized, seen_ids) -> bool:
        try:
            # 应用前快照:中途失败回滚,不留新旧混合快照
            _snapshot = {pid: copy.deepcopy(pos) for pid, pos in self._positions.items()
                         if pos.account_id == account_id}
            def _rollback():
                # 回滚逐项查返回值:失败不得静默,本地持仓可能已不一致待对账
                _rb_fail = []
                for pid in list(self._positions):
                    if self._positions[pid].account_id == account_id and pid not in _snapshot:
                        if not self.delete_position(pid):
                            _rb_fail.append(pid)
                for pid, pos in _snapshot.items():
                    _ok = (self.update_position(copy.deepcopy(pos))
                           if pid in self._positions
                           else self.create_position(copy.deepcopy(pos)))
                    if not _ok:
                        _rb_fail.append(pid)
                if _rb_fail:
                    self.last_sync_error = f'持仓同步回滚失败待对账:{_rb_fail}'
                    logger.error(self.last_sync_error)
            for position in normalized:
                _existing = self.get_position(position.position_id)
                if _existing is not None:
                    position.open_time = _existing.open_time  # 同步不重置开仓时间
                else:
                    # 旧裸码 position_id 迁移到规范键:同股同向本地仓
                    # 继承 open_time,随后旧 id 在删除阶段清掉不拆仓
                    for _local in list(self._positions.values()):
                        if _local.account_id == account_id and \
                                self._canonical_position_code(
                                    _local.stock_code) == \
                                self._canonical_position_code(
                                    position.stock_code) and \
                                str(getattr(_local.side, 'value',
                                            _local.side)).lower() == \
                                str(getattr(position.side, 'value',
                                            position.side)).lower() and \
                                str(getattr(_local.asset_type, 'value',
                                            _local.asset_type)).lower() == \
                                str(getattr(position.asset_type, 'value',
                                            position.asset_type)).lower():
                            position.open_time = _local.open_time
                            break
                ok = (self.update_position(position) if _existing
                      else self.create_position(position))
                if not ok:
                    self.last_sync_error = f'持仓落盘失败已回滚:{position.position_id}'
                    logger.error(self.last_sync_error)
                    _rollback()
                    return False
            # 券商已无的本地持仓删除(含空仓清仓); 此前空列表报失败且旧持仓永驻。
            for pid, local in list(self._positions.items()):
                if local.account_id == account_id and pid not in seen_ids:
                    if not self.delete_position(pid):
                        self.last_sync_error = f'持仓删除失败已回滚:{pid}'
                        logger.error(self.last_sync_error)
                        _rollback()
                        return False
            self.last_sync_error = None
            logger.debug(f"账户持仓同步成功: {account_id}, 数量: {len(normalized)}")
            return True

        except Exception as e:
            logger.error(f"同步账户持仓失败: {e}")
            return False

    @staticmethod
    def _stale_or_local(mapping) -> bool:
        """stale/source(local*)判定:dict与对象metadata同口径,
        stale="true"字符串同样拒绝,不只认is True。"""
        if not isinstance(mapping, dict):
            return False
        from core.bool_parsing import strict_bool as _sb_stale
        if _sb_stale(mapping.get('stale')):
            return True
        _src = str(mapping.get('source') or '').strip().lower()
        return _src == 'local_snapshot' or _src.startswith('local')

    @staticmethod
    def _finite_or_raise(v, default=0.0):
        """券商金额归一:bool/非有限抛错拒绝,不毒化落盘;None取default。"""
        import math as _m
        if v is None:
            return float(default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not _m.isfinite(v):
            raise ValueError(f"非有限/非法金额: {v!r}")
        return float(v)

    @classmethod
    def _alias_numeric(cls, raw, names, tol=0.01):
        """数值别名互核:并存须等值(容差内),冲突抛错整批拒绝。

        旧逻辑 raw.get(a, raw.get(b)) 取首值,total_assets 与
        total_asset 冲突时静默用首值落盘;且首键为 None 时不回退
        次键。无任一别名返回 None,由调用方决定缺失口径。"""
        _present = [(k, raw[k]) for k in names
                    if k in raw and raw[k] is not None]
        if not _present:
            return None
        _vals = [cls._finite_or_raise(v) for _, v in _present]
        if max(_vals) - min(_vals) > tol + 1e-9 * max(1.0, abs(max(_vals))):
            raise ValueError(
                f'别名字段冲突拒绝归一: {[(k, v) for k, v in _present]!r}')
        return _vals[0]

    _BROKER_TIME_ALIASES = ('update_time', 'updated_at', 'timestamp')

    @classmethod
    def _broker_time_aliases(cls, source):
        """券商时间别名全列解析(iter221):update_time/updated_at/
        timestamp 任一出现即须可解析,不得只认 update_time 让
        一年前的 timestamp 被盖 now 冒新鲜。dict 读键、对象读
        属性;值支持 datetime/ISO字符串/epoch秒(或毫秒)。
        返回 (有效时间或None, 是否任一别名出现);形态非法抛
        ValueError。有效时间取各别名最旧者(保守不冒新鲜),
        归一为本地 naive datetime。"""
        _vals = []
        for _k in cls._BROKER_TIME_ALIASES:
            if isinstance(source, dict):
                if _k not in source or source[_k] is None:
                    continue
                _v = source[_k]
            else:
                if not hasattr(source, _k):
                    continue
                _v = getattr(source, _k)
                if _v is None:
                    continue
            if isinstance(_v, datetime):
                _dt = _v
            elif isinstance(_v, str) and _v.strip():
                try:
                    _dt = datetime.fromisoformat(
                        _v.strip().replace('Z', '+00:00'))
                except ValueError:
                    raise ValueError(f'{_k}非法: {_v!r}') from None
            elif isinstance(_v, (int, float)) \
                    and not isinstance(_v, bool) \
                    and math.isfinite(_v) and _v > 0:
                _epoch = float(_v) / 1000.0 if _v > 4102444800 else float(_v)
                try:
                    _dt = datetime.fromtimestamp(_epoch)
                except (OverflowError, OSError, ValueError):
                    raise ValueError(f'{_k}非法: {_v!r}') from None
            else:
                raise ValueError(f'{_k}非法: {_v!r}')
            if _dt.tzinfo is not None:
                _dt = _dt.astimezone().replace(tzinfo=None)
            _vals.append(_dt)
        if not _vals:
            return None, False
        # 每列别名逐一过陈旧/未来门:任一列一年前/未来即整批
        # 拒绝,不得被另一列新鲜时间洗白
        _now = datetime.now()
        for _dt in _vals:
            _age = (_now - _dt).total_seconds()
            if _age < -60 or _age > 900:
                raise ValueError(
                    f'broker_snapshot_stale_or_future: age={_age:.0f}s')
        return min(_vals), True

    @staticmethod
    def _stale_unknown_sentinel(now=None):
        """缺时间哨兵:now-901s 刚过陈旧门——不冒新鲜、LWW
        不覆盖更新的真实快照,又保留后续同步更新能力。"""
        return (now or datetime.now()) - timedelta(seconds=901)

    @staticmethod
    def _simulated_marker_bad(mapping) -> bool:
        """模拟标记判定:顶层/metadata 的 is_simulated/simulated
        为真或形态歧义(非合法bool)即拒绝;合法 False 放行。"""
        if not isinstance(mapping, dict):
            # 空 metadata 不误杀;非空非 dict 形态不明拒绝
            if mapping is None:
                return False
            if isinstance(mapping, (str, list, tuple, dict)) \
                    and len(mapping) == 0:
                return False
            return True
        from core.bool_parsing import strict_bool, is_valid_bool_value
        for _k in ('is_simulated', 'simulated'):
            if _k in mapping and mapping[_k] is not None:
                if not is_valid_bool_value(mapping[_k]) or \
                        strict_bool(mapping[_k]):
                    return True
        return False

    @staticmethod
    def _broker_identity_bad(raw, account, accept_user=False) -> bool:
        """顶层+metadata 的 account_id/owner_id/user_id 互核。

        任一非空身份与本户不一致即整批拒绝(异户行不得落盘);
        资金行 accept_user 时 user_id/owner_id 等于账户 user_id
        亦合法(内部 dict 的 user_id 本就不同于 account_id)。"""
        _accept = {str(account.account_id).strip()}
        if accept_user:
            _uid = getattr(account, 'user_id', None)
            if _uid is not None and str(_uid).strip():
                _accept.add(str(_uid).strip())
        for _src in (raw, raw.get('metadata') if isinstance(raw, dict)
                     else None):
            if not isinstance(_src, dict):
                continue
            for _k in ('account_id', 'owner_id', 'user_id'):
                _v = _src.get(_k)
                if _v is None or (isinstance(_v, str) and not _v.strip()):
                    continue
                if isinstance(_v, bool) or str(_v).strip() not in _accept:
                    return True
        return False

    @staticmethod
    def _canonical_position_code(code) -> str:
        """持仓身份规范键:600000/600000.SH/SH600000 同键,裸码按
        代码段补市场;非 A 股裸码保持原样。position_id 用此键,
        同股别名行不再拆仓、同步去重能识别重复行。"""
        from core.symbol_identity import canonical_key, a_share_market_code
        _k = canonical_key(code)
        if _k is None:
            return str(code).strip().upper()
        if '.' not in _k:
            _mkt, _bare = a_share_market_code(code)
            if _mkt:
                return f'{_bare}.{_mkt}'
        return _k

    def _normalize_broker_fund(self, account, raw) -> Optional[FundInfo]:
        """券商资金 dict/对象 -> FundInfo; error dict/缺失返回 None 不假成功。"""
        try:
            if isinstance(raw, FundInfo):
                if raw.account_id and raw.account_id != account.account_id:
                    logger.warning("资金对象账户不匹配拒绝归一")
                    return None
                if self._simulated_marker_bad(raw.metadata) or \
                        self._simulated_marker_bad(
                            {'is_simulated': getattr(raw, 'is_simulated', None),
                             'simulated': getattr(raw, 'simulated', None)}):
                    self.last_sync_error = 'simulated_fund_rejected'
                    return None
                _md=raw.metadata or {}
                if isinstance(_md, dict) and self._broker_identity_bad(
                        {'metadata': _md}, account, accept_user=True):
                    self.last_sync_error = 'broker_fund_account_mismatch'
                    return None
                if self._stale_or_local(_md) or self._stale_or_local({'stale': getattr(raw, 'stale', None), 'source': getattr(raw, 'source', None)}):
                    self.last_sync_error = 'stale_or_local_fund_rejected'
                    return None
                for _f in ('total_balance','available_balance','frozen_balance',
                           'market_value','total_assets','profit_loss','margin_used','margin_available','maintenance_margin'):
                    self._finite_or_raise(getattr(raw, _f, None))
                if any(getattr(raw,_f,0) < 0 for _f in ('total_balance','available_balance','frozen_balance','market_value','total_assets','margin_used','margin_available','maintenance_margin')):
                    logger.warning("资金对象负字段拒绝归一"); return None
                _tol = max(1.0, float(raw.total_assets or 0) * 0.01)
                if raw.total_assets and raw.available_balance > raw.total_assets + _tol:
                    logger.warning("资金对象可用大于总资产拒绝归一")
                    self.last_sync_error = 'fund_relation_invalid'; return None
                # 时间别名全列互核(iter221):timestamp/updated_at
                # 一年前不得被忽略盖新鲜;缺时间标 stale_unknown
                # +哨兵时间,不冒新鲜
                try:
                    _ut, _ut_present = self._broker_time_aliases(raw)
                except ValueError:
                    self.last_sync_error='stale_fund_snapshot_rejected'; return None
                import copy as _c; _fund_copy = _c.deepcopy(raw)
                if _ut_present:
                    _fund_copy.update_time = _ut
                else:
                    _fund_copy.update_time = self._stale_unknown_sentinel()
                    _md_copy = dict(_fund_copy.metadata or {}) \
                        if isinstance(_fund_copy.metadata, dict) else {}
                    _md_copy['stale_unknown'] = True
                    _fund_copy.metadata = _md_copy
                return _fund_copy
            if not isinstance(raw, dict) or raw.get('error'):
                return None
            if self._stale_or_local(raw) or self._stale_or_local(raw.get('metadata')):
                self.last_sync_error = 'stale_or_local_fund_rejected'
                return None
            # 模拟标记顶层+metadata 双查(歧义形态亦拒),身份
            # account/owner/user 顶层+metadata 互核异户整批拒绝
            if self._simulated_marker_bad(raw) or \
                    self._simulated_marker_bad(raw.get('metadata')):
                self.last_sync_error = 'simulated_fund_rejected'
                return None
            if self._broker_identity_bad(raw, account, accept_user=True):
                self.last_sync_error = 'broker_fund_account_mismatch'
                logger.warning("券商资金账户/owner/user不一致拒绝归一")
                return None
            # 字段全缺失的空dict不得归一成零资金覆盖真实余额
            _fund_keys = ('total_assets', 'total_asset', 'total_balance',
                          'available_balance', 'available_cash', 'cash')
            if not any(raw.get(k) is not None for k in _fund_keys):
                logger.warning("资金dict无任何资金字段, 拒绝归一为零资金")
                return None
            # 部分字段 dict 不得把缺失字段归零覆盖真实余额: 须含可用+总量/市值
            _has_avail = any(raw.get(k) is not None for k in ('available_balance','available_cash','cash'))
            _has_total = any(raw.get(k) is not None for k in ('total_assets','total_asset','total_balance'))
            if not (_has_avail and (_has_total or raw.get('market_value') is not None)):
                logger.warning("资金dict字段不全, 拒绝部分归一覆盖余额")
                return None
            # 别名并存冲突整批拒绝(等值放行);total_balance 是资金
            # 余额(含冻结不含市值)与 total_assets 语义不同,不作
            # 别名互核,只在总资产缺失时作回退;cash 同理只作可用
            # 缺失回退,不与 available_* 互核
            _tb_raw = raw.get('total_balance')
            _tb_val = self._finite_or_raise(_tb_raw) \
                if _tb_raw is not None else None
            total = self._alias_numeric(raw, ('total_assets', 'total_asset'))
            if total is None:
                total = _tb_val if _tb_val is not None else 0.0
            avail = self._alias_numeric(
                raw, ('available_balance', 'available_cash'))
            if avail is None:
                avail = self._finite_or_raise(raw.get('cash'))
            frozen = self._alias_numeric(
                raw, ('frozen_balance', 'frozen_cash'))
            if frozen is None:
                frozen = 0.0
            mv = self._finite_or_raise(raw.get('market_value'))
            if avail < 0 or frozen < 0 or mv < 0 or total < 0:
                logger.warning("资金字段为负拒绝归一")
                return None
            for _mf in ('margin_used','margin_available','maintenance_margin'):
                if self._finite_or_raise(raw.get(_mf)) < 0:
                    logger.warning("保证金字段为负拒绝归一"); return None
            # 时间别名全列互核(iter221):timestamp/updated_at
            # 陈旧/未来整批拒绝;缺时间不盖now,哨兵+stale_unknown
            try:
                _ut, _ut_present = self._broker_time_aliases(raw)
            except ValueError:
                self.last_sync_error = 'stale_fund_snapshot_rejected'; return None
            _tol = max(1.0, total * 0.01)
            if total > 0 and avail > total + _tol:
                logger.warning("可用资金大于总资产关系非法拒绝归一")
                self.last_sync_error = 'fund_relation_invalid'
                return None
            if _tb_val is not None and avail + frozen > _tb_val + _tol:
                logger.warning("可用+冻结大于资金余额关系非法拒绝归一")
                self.last_sync_error = 'fund_relation_invalid'
                return None
            return FundInfo(
                account_id=account.account_id,
                total_balance=_tb_val if _tb_val is not None else avail + frozen,
                available_balance=avail, frozen_balance=frozen,
                market_value=mv, total_assets=total or (avail + frozen + mv),
                profit_loss=self._finite_or_raise(raw.get('profit_loss')),
                profit_loss_ratio=self._finite_or_raise(raw.get('profit_loss_ratio')),
                margin_used=self._finite_or_raise(raw.get('margin_used')),
                margin_available=self._finite_or_raise(raw.get('margin_available'), avail),
                maintenance_margin=self._finite_or_raise(raw.get('maintenance_margin')),
                # 保留券商时间(别名最旧者),缺时间哨兵不冒新鲜
                update_time=_ut if _ut_present
                else self._stale_unknown_sentinel(),
                metadata={} if _ut_present else {'stale_unknown': True})
        except Exception as e:
            self.last_sync_error = f'broker_fund_normalize_failed:{e}'
            logger.warning(f"资金归一失败: {e}")
            return None

    def _normalize_broker_position(self, account, raw) -> Optional[Position]:
        """券商持仓 dict/对象 -> Position; 字段缺失返回 None 不编造。"""
        try:
            if isinstance(raw, Position):
                if raw.account_id and raw.account_id != account.account_id:
                    return None
                _md = raw.metadata or {}
                if self._simulated_marker_bad(raw.metadata) or \
                        self._simulated_marker_bad(
                            {'is_simulated': getattr(raw, 'is_simulated', None),
                             'simulated': getattr(raw, 'simulated', None)}):
                    self.last_sync_error = 'simulated_position_rejected'
                    return None
                if isinstance(_md, dict) and self._broker_identity_bad(
                        {'metadata': _md}, account):
                    self.last_sync_error = 'broker_position_account_mismatch'
                    return None
                if self._stale_or_local(_md) or self._stale_or_local({'stale': getattr(raw, 'stale', None), 'source': getattr(raw, 'source', None)}):
                    self.last_sync_error = 'stale_or_local_position_rejected'
                    return None
                if isinstance(raw.quantity, bool) or not isinstance(raw.quantity, int):
                    raise ValueError(f'持仓量非法: {raw.quantity!r}')
                if isinstance(raw.available_quantity, bool) or not isinstance(raw.available_quantity, int) or raw.available_quantity < 0 or raw.available_quantity > abs(raw.quantity):
                    raise ValueError('可用量越界')
                if not (raw.open_price and raw.open_price > 0):
                    raise ValueError('成本价缺失/非法')
                for _f in ('open_price','current_price','market_value','profit_loss'):
                    self._finite_or_raise(getattr(raw, _f, None))
                _mv_obj = getattr(raw, 'market_value', None)
                if _mv_obj is not None:
                    if float(_mv_obj) < 0:
                        raise ValueError('market_value负数拒绝同步')
                    _cur_obj = getattr(raw, 'current_price', None)
                    if raw.quantity != 0 and _cur_obj and float(_cur_obj) > 0:
                        _exp_obj = abs(raw.quantity) * float(_cur_obj)
                        if abs(float(_mv_obj) - _exp_obj) > max(1.0, abs(_exp_obj) * 0.01):
                            raise ValueError('market_value与量价不一致拒绝同步')
                # 深拷贝防改写券商活对象;负量归一abs+side防空头被过滤假清仓
                pos = copy.deepcopy(raw)
                if pos.quantity < 0:
                    pos.quantity = abs(pos.quantity)
                    pos.side = PositionSide.SHORT
                _now = datetime.now()
                _ot = getattr(pos, 'open_time', None)
                if isinstance(_ot, datetime) and _ot > _now + timedelta(minutes=5):
                    raise ValueError('open_time未来时间拒绝同步')
                # 时间别名全列互核(iter221):timestamp/updated_at
                # 陈旧/未来整批拒绝;缺时间哨兵+stale_unknown
                try:
                    _ut, _ut_present = self._broker_time_aliases(pos)
                except ValueError:
                    self.last_sync_error = 'stale_position_snapshot_rejected'
                    return None
                if _ut_present:
                    pos.update_time = _ut
                else:
                    pos.update_time = self._stale_unknown_sentinel(_now)
                    _md_pos = dict(pos.metadata or {}) \
                        if isinstance(pos.metadata, dict) else {}
                    _md_pos['stale_unknown'] = True
                    pos.metadata = _md_pos
                pos.account_id = account.account_id
                _at = getattr(getattr(pos, 'asset_type', None), 'value',
                              getattr(pos, 'asset_type', 'stock_a'))
                _sd = getattr(getattr(pos, 'side', None), 'value',
                              getattr(pos, 'side', 'long'))
                pos.position_id = (
                    f"{account.account_id}:{_at}:{_sd}:"
                    f"{self._canonical_position_code(pos.stock_code)}")
                return pos
            if not isinstance(raw, dict):
                logger.warning(f"未知持仓形态, 跳过: {type(raw)}")
                return None
            if self._stale_or_local(raw) or self._stale_or_local(raw.get('metadata')):
                self.last_sync_error = 'stale_or_local_position_rejected'
                return None
            # 模拟标记顶层+metadata 双查;账户身份核验:
            # account_id/owner_id/user_id 顶层+metadata 任一与本户
            # 不一致整批拒绝(返回None触发同步中止保留本地)
            if self._simulated_marker_bad(raw) or \
                    self._simulated_marker_bad(raw.get('metadata')):
                self.last_sync_error = 'simulated_position_rejected'
                return None
            if self._broker_identity_bad(raw, account):
                self.last_sync_error = 'broker_position_account_mismatch'
                logger.warning("券商持仓账户/owner/user不一致拒绝同步")
                return None
            # 多身份列互核:symbol/stock_code/code/ts_code冲突不得只取首列串号
            _id_vals = [raw.get(_k) for _k in ('symbol', 'stock_code', 'code', 'ts_code')
                        if raw.get(_k) is not None and str(raw.get(_k)).strip() != '']
            if not _id_vals:
                return None
            from core.symbol_identity import identity_conflict as _id_conflict
            if _id_conflict(_id_vals):
                self.last_sync_error = 'broker_position_identity_conflict'
                logger.warning(f"券商持仓身份列冲突拒绝同步: {_id_vals!r}")
                return None
            code = _id_vals[0]
            from core.plugin_types import AssetType
            # 数值别名并存冲突整批拒绝(等值放行):量精确互核,
            # 价格容差 1e-6(分位差异即冲突,不取首值)
            _qty_f = self._alias_numeric(
                raw, ('quantity', 'volume'), tol=0.0)
            if _qty_f is None:
                raise ValueError('持仓量缺失拒绝编造')
            if _qty_f != int(_qty_f):
                raise ValueError('持仓量非整数拒绝截断')
            qty = int(_qty_f)
            # available/can_use 仅数值形态作可用量别名互核;bool
            # 形态可能是可交易标志,不误杀整批同步
            _avail_src = {
                k: v for k, v in raw.items()
                if k not in ('available', 'can_use')
                or (isinstance(v, (int, float))
                    and not isinstance(v, bool))}
            _av_f = self._alias_numeric(
                _avail_src, ('available_quantity', 'can_use_volume',
                             'available', 'can_use'), tol=0.0)
            if _av_f is None:
                logger.warning(f"持仓可用量缺失,按未知0处理不假设全可卖: {code}")
                avail = 0
            else:
                if _av_f != int(_av_f) or _av_f < 0 or _av_f > abs(qty):
                    raise ValueError('可用量越界')
                avail = int(_av_f)
            _open_f = self._alias_numeric(
                raw, ('avg_price', 'open_price'), tol=1e-6)
            open_price = _open_f if _open_f is not None else 0.0
            if open_price <= 0:
                raise ValueError('成本价缺失拒绝编造0')
            _cur_f = self._alias_numeric(
                raw, ('current_price', 'last_price'), tol=1e-6)
            _cur_unknown = _cur_f is None
            cur_price = _cur_f if _cur_f is not None else open_price
            if cur_price < 0:
                raise ValueError('现价为负拒绝同步')
            now = datetime.now()
            _at_raw = raw.get('asset_type')
            if _at_raw is None:
                _asset_type = AssetType.STOCK_A
            elif isinstance(_at_raw, AssetType):
                _asset_type = _at_raw
            else:
                try:
                    _asset_type = AssetType(str(_at_raw).lower())
                except ValueError:
                    raise ValueError(f'未知资产类型拒绝硬编码STOCK_A: {_at_raw!r}')
            # 方向别名归一后互核:side=long 与 position_side=short
            # 并存冲突整批拒绝;long/buy/多 等同义等值放行
            _side_norms = set()
            for _sk in ('side', 'position_side'):
                _sv = raw.get(_sk)
                if _sv is None or (isinstance(_sv, str) and not _sv.strip()):
                    continue
                _sv = str(getattr(_sv, 'value', _sv)).strip().lower()
                if _sv in ('short', 'sell', '空', '空头'):
                    _side_norms.add('short')
                elif _sv in ('long', 'buy', '多', '多头'):
                    _side_norms.add('long')
                else:
                    raise ValueError(f'未知持仓方向: {_sv!r}')
            if len(_side_norms) > 1:
                raise ValueError(f'持仓方向别名冲突拒绝同步: {_side_norms!r}')
            if _side_norms == {'short'}:
                _side = PositionSide.SHORT
            elif _side_norms == {'long'}:
                _side = PositionSide.LONG
            else:
                _side = PositionSide.LONG if qty >= 0 else PositionSide.SHORT
            # 时间别名全列互核(iter221):timestamp/updated_at
            # 陈旧/未来整批拒绝;缺时间哨兵+stale_unknown不盖now
            _ut, _ut_present = self._broker_time_aliases(raw)
            # market_value与量价互核:负数/与|qty|*现价不一致拒绝(现价未知时
            # 至少拒负数;qty=0时市值须约0)
            _mv_raw = raw.get('market_value')
            if _mv_raw is not None:
                _mv = self._finite_or_raise(_mv_raw)
                if _mv < 0:
                    raise ValueError('market_value负数拒绝同步')
                if qty == 0:
                    if _mv > 1.0:
                        raise ValueError('零量持仓market_value非零拒绝同步')
                elif not _cur_unknown:
                    _expect_mv = abs(qty) * cur_price
                    if abs(_mv - _expect_mv) > max(1.0, abs(_expect_mv) * 0.01):
                        raise ValueError(f'market_value与量价不一致: {_mv} vs {_expect_mv}')
            _open_time = raw.get('open_time')
            if isinstance(_open_time, str):
                try:
                    _open_time = datetime.fromisoformat(_open_time)
                except ValueError:
                    _open_time = None
            if not isinstance(_open_time, datetime):
                _open_time = now
            elif _open_time > now + timedelta(minutes=5):
                raise ValueError('open_time未来时间拒绝同步')
            return Position(
                position_id=(
                    f"{account.account_id}:{_asset_type.value}:"
                    f"{_side.value}:{self._canonical_position_code(code)}"),
                account_id=account.account_id,
                asset_type=_asset_type,
                stock_code=str(code),
                stock_name=str(raw.get('stock_name', raw.get('name', '')) or ''),
                side=_side,
                quantity=abs(qty),
                available_quantity=avail,
                open_price=open_price,
                current_price=cur_price,
                market_value=self._finite_or_raise(raw.get('market_value'), abs(qty) * cur_price),
                cost_price=open_price,
                cost_value=abs(qty) * open_price,
                profit_loss=self._finite_or_raise(raw.get('profit_loss')),
                profit_loss_ratio=self._finite_or_raise(raw.get('profit_loss_ratio')),
                open_time=_open_time,
                update_time=_ut if _ut_present
                else self._stale_unknown_sentinel(now),
                metadata={**({'current_price_unknown': True,
                              'price_source': 'cost_fallback'}
                             if _cur_unknown else {}),
                          **({} if _ut_present
                             else {'stale_unknown': True})},
            )
        except Exception as e:
            self.last_sync_error = f'broker_position_normalize_failed:{e}'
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
        elif account.account_type in ["加密货币账户", "加密账户", "crypto"]:
            from core.plugin_types import AssetType
            asset_type = AssetType.CRYPTO
        else:
            logger.warning(f"未知账户类型拒绝默认CRYPTO接口: {account.account_type!r}")
            return None

        # 迭代120 P1: 同步先走per-account接口(与下单同路),资产注册单例
        # 无miniQMT且多账户必串号闸拒绝,仅作兜底且须绑定一致
        try:
            _per = getattr(order_service,
                           'get_trading_interface_for_account', None)
            _iface = _per(account) if callable(_per) else None
            if _iface is None:
                _iface = order_service.get_trading_interface(asset_type)
            _bound = getattr(_iface, 'bound_account_id', None) if _iface else None
            if _iface is not None and getattr(_iface,'is_real_broker',False) is True and not _bound:
                logger.warning(f"真实券商接口未绑定账户,拒绝同步防串号: {account.account_id}")
                return None
            if _bound and _bound != account.account_id:
                logger.warning(f"交易接口绑定账户 {_bound} 与请求 {account.account_id} 不一致,拒绝串号同步")
                return None
            return _iface
        except Exception as e:
            logger.warning(f"获取账户交易接口失败: {account.account_id}, 错误: {e}")
            return None

    @staticmethod
    def _finite_amount(v, allow_zero=False, allow_negative=False):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return False
        if allow_negative:
            return True
        return v >= 0 if allow_zero else v > 0

    def _save_account_safe(self, account) -> bool:
        # repository 抛异常时返False走各调用方回滚,防内存与DB分叉重试双冻
        try:
            return __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(self.repository.save_account(account))
        except Exception as e:
            logger.error(f"账户落盘异常: {e}")
            self.last_save_account_error = str(e)
            return False

    @staticmethod
    def _account_finite(account):
        return all(isinstance(getattr(account, f, 0), (int, float)) and not isinstance(getattr(account, f, 0), bool)
                   and math.isfinite(getattr(account, f, 0))
                   for f in ('balance', 'available_balance', 'frozen_balance'))

    def freeze_cash(self, account_id: str, amount: float) -> bool:
        """
        冻结资金（开仓时调用）

        Args:
            account_id: 账户ID
            amount: 冻结金额

        Returns:
            bool: 是否冻结成功
        """
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: freeze_cash')
            return False
        try:
            if not self._finite_amount(amount):
                logger.warning(f"冻结金额须为有限正数: {amount}")
                return False

            with self._account_lock:
                if getattr(self, '_shutdown', False):
                    return False
                account = self._accounts.get(account_id)
                if not account or not self._account_finite(account):
                    logger.warning(f"账户不存在或余额非有限: {account_id}")
                    return False
                if str(getattr(account.status,'value',account.status)).lower() != 'active':  # 未知/空状态fail-closed
                    logger.warning(f"账户状态异常拒绝新增冻结: {account_id} {account.status}")
                    return False
                _snap = (account.available_balance, account.frozen_balance, account.update_time)
                if account.available_balance < amount:
                    logger.warning(f"可用资金不足: 需要{amount:.2f}, 可用{account.available_balance:.2f}")
                    return False

                account.available_balance -= amount
                account.frozen_balance += amount
                account.update_time = datetime.now()

                if not self._account_finite(account) or not self._save_account_safe(account):
                    account.available_balance, account.frozen_balance, account.update_time = _snap
                    logger.error("冻结落盘失败,已回滚内存")
                    return False
                logger.info(f"资金冻结成功: account={account_id}, amount={amount:.2f}, "
                            f"available={account.available_balance:.2f}, frozen={account.frozen_balance:.2f}")

            self._publish_safe('cash_frozen', account_id=account_id, amount=amount,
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: unfreeze_cash')
            return False
        try:
            if not self._finite_amount(amount):
                logger.warning(f"解冻金额须为有限正数: {amount}")
                return False

            with self._account_lock:
                if getattr(self, '_shutdown', False):
                    return False
                account = self._accounts.get(account_id)
                if not account or not self._account_finite(account):
                    logger.warning(f"账户不存在或余额非有限: {account_id}")
                    return False
                if str(getattr(account.status,'value',account.status)).lower() not in ('active','frozen'):  # 未知/空状态fail-closed
                    logger.warning(f"账户状态异常拒绝资金操作: {account_id} {account.status}")
                    return False
                _snap = (account.available_balance, account.frozen_balance, account.update_time)
                if account.frozen_balance + 1e-6 < amount:
                    # 部分解冻不得报全额成功(迭代72): 账本不一致待对账,
                    # 不动余额,禁止上层记全额释放
                    logger.error(f"冻结资金不足拒绝解冻: 需要{amount:.2f}, 已冻结{account.frozen_balance:.2f}")
                    return False
                account.available_balance += amount
                account.frozen_balance = max(0.0, account.frozen_balance - amount)
                account.update_time = datetime.now()

                if not self._save_account_safe(account):
                    account.available_balance, account.frozen_balance, account.update_time = _snap
                    logger.error("解冻落盘失败,已回滚内存")
                    return False
                logger.info(f"资金解冻成功: account={account_id}, amount={amount:.2f}, "
                            f"available={account.available_balance:.2f}, frozen={account.frozen_balance:.2f}")

            self._publish_safe('cash_unfrozen', account_id=account_id, amount=amount,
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: settle_frozen_cash')
            return False
        try:
            if not self._finite_amount(reserved_slice, allow_zero=True) or not self._finite_amount(actual_cost, allow_zero=True):
                return False
            with self._account_lock:
                if getattr(self, '_shutdown', False):
                    return False
                account = self._accounts.get(account_id)
                if not account or not self._account_finite(account):
                    logger.warning(f"账户不存在或余额非有限: {account_id}")
                    return False
                if str(getattr(account.status,'value',account.status)).lower() not in ('active','frozen'):  # 未知/空状态fail-closed
                    logger.warning(f"账户状态异常拒绝资金操作: {account_id} {account.status}")
                    return False
                _snap = (account.frozen_balance, account.available_balance, account.balance, account.update_time)
                if account.frozen_balance + 1e-6 < reserved_slice:
                    # 冻结短缺不得转化为可用余额(迭代72)
                    logger.error(
                        f"冻结不足拒绝结算: 需{reserved_slice:.2f} 有{account.frozen_balance:.2f}")
                    return False
                if account.available_balance + reserved_slice - actual_cost < -1e-6:
                    logger.error("结算将致可用余额为负,拒绝待对账不报成功")
                    return False
                account.frozen_balance = max(0.0, account.frozen_balance - reserved_slice)
                account.available_balance += reserved_slice - actual_cost
                account.balance -= actual_cost
                account.update_time = datetime.now()
                if not self._save_account_safe(account):
                    (account.frozen_balance, account.available_balance,
                     account.balance, account.update_time) = _snap
                    logger.error("结算落盘失败,已回滚内存")
                    return False
            self._publish_safe('cash_settled', account_id=account_id,
                                   reserved_slice=reserved_slice,
                                   actual_cost=actual_cost)
            return True
        except Exception as e:
            logger.error(f"结算冻结资金失败: {e}")
            return False

    def settle_margin_open(self, account_id: str, reserved_slice: float,
                           actual_fee: float, margin_held_slice: float,
                           restricted_proceeds: float = 0.0) -> bool:
        """保证金开仓成交原子结算。

        预留片中 margin_held_slice 转持仓保证金继续冻结(不回可用),
        其余预留(费用预估)扣实际费用后退可用;开空卖出款
        restricted_proceeds 入冻结受限,不得当可用资金重复开仓。
        """
        if getattr(self, '_shutdown', False):
            return False
        try:
            for _v in (reserved_slice, actual_fee, margin_held_slice,
                       restricted_proceeds):
                if not self._finite_amount(_v, allow_zero=True):
                    return False
            if margin_held_slice > reserved_slice + 1e-6:
                return False
            with self._account_lock:
                if getattr(self, '_shutdown', False):
                    return False
                account = self._accounts.get(account_id)
                if not account or not self._account_finite(account):
                    return False
                if str(getattr(account.status, 'value', account.status)).lower() not in ('active', 'frozen'):
                    return False
                _fee_part = reserved_slice - margin_held_slice
                # 全额预留片须真冻结:margin_held 部分虽继续冻结不回可用,
                # 但若冻结总额<reserved_slice,差额等于凭空造保证金,
                # fail-closed拒绝待对账(与settle_frozen_cash同口径)
                if account.frozen_balance + 1e-6 < reserved_slice:
                    logger.error(
                        f"冻结不足拒绝保证金开仓结算: 需全额{reserved_slice:.2f} "
                        f"有{account.frozen_balance:.2f}")
                    return False
                _new_avail = account.available_balance + _fee_part - actual_fee
                _new_frozen = account.frozen_balance - _fee_part + restricted_proceeds
                if _new_avail < -1e-6 or _new_frozen < -1e-6:
                    logger.error("保证金开仓结算将致余额为负,拒绝待对账")
                    return False
                _snap = (account.frozen_balance, account.available_balance,
                         account.balance, account.update_time)
                account.frozen_balance = max(0.0, _new_frozen)
                account.available_balance = max(0.0, _new_avail)
                account.balance += restricted_proceeds - actual_fee
                account.update_time = datetime.now()
                if not self._save_account_safe(account):
                    (account.frozen_balance, account.available_balance,
                     account.balance, account.update_time) = _snap
                    return False
            self._publish_safe('margin_open_settled', account_id=account_id,
                               reserved_slice=reserved_slice,
                               actual_fee=actual_fee,
                               margin_held_slice=margin_held_slice,
                               restricted_proceeds=restricted_proceeds)
            return True
        except Exception as e:
            logger.error(f"保证金开仓结算失败: {e}")
            return False

    def settle_margin_close(self, account_id: str, margin_release: float,
                            pnl_delta: float) -> bool:
        """保证金平仓原子结算:释放对应保证金,可用/总额只增减
        实际盈亏减费用(pnl_delta),不按名义额全额扣款/入账。"""
        if getattr(self, '_shutdown', False):
            return False
        try:
            if not self._finite_amount(margin_release, allow_zero=True) \
                    or not self._finite_amount(pnl_delta, allow_negative=True):
                return False
            with self._account_lock:
                if getattr(self, '_shutdown', False):
                    return False
                account = self._accounts.get(account_id)
                if not account or not self._account_finite(account):
                    return False
                if str(getattr(account.status, 'value', account.status)).lower() not in ('active', 'frozen'):
                    return False
                if account.frozen_balance + 1e-6 < margin_release:
                    logger.error("冻结保证金不足拒绝平仓释放")
                    return False
                _new_avail = account.available_balance + margin_release + pnl_delta
                if _new_avail < -1e-6:
                    logger.error("平仓结算将致可用为负,拒绝待对账")
                    return False
                _snap = (account.frozen_balance, account.available_balance,
                         account.balance, account.update_time)
                account.frozen_balance = max(
                    0.0, account.frozen_balance - margin_release)
                account.available_balance = max(0.0, _new_avail)
                account.balance += pnl_delta
                account.update_time = datetime.now()
                if not self._save_account_safe(account):
                    (account.frozen_balance, account.available_balance,
                     account.balance, account.update_time) = _snap
                    return False
            self._publish_safe('margin_close_settled', account_id=account_id,
                               margin_release=margin_release,
                               pnl_delta=pnl_delta)
            return True
        except Exception as e:
            logger.error(f"保证金平仓结算失败: {e}")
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: update_available_balance')
            return False
        try:
            if not self._finite_amount(delta, allow_negative=True):
                return False
            with self._account_lock:
                if getattr(self, '_shutdown', False):
                    return False
                account = self._accounts.get(account_id)
                if not account or not self._account_finite(account):
                    logger.warning(f"账户不存在或余额非有限: {account_id}")
                    return False
                if str(getattr(account.status,'value',account.status)).lower() not in ('active','frozen'):  # 未知/空状态fail-closed
                    logger.warning(f"账户状态异常拒绝资金操作: {account_id} {account.status}")
                    return False
                new_available = account.available_balance + delta
                if new_available < 0:
                    logger.warning(f"更新后可用余额为负: account={account_id}, delta={delta:.2f}")
                    return False

                _snap = (account.available_balance, account.balance, account.update_time)
                account.available_balance = new_available
                account.balance += delta
                account.update_time = datetime.now()

                if not self._save_account_safe(account):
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
        if getattr(self, '_shutdown', False):
            return
        try:
            with self._sync_lock:
                now = time.time()
                last_sync = self._last_sync_times.get(account_id)
                
                if last_sync:
                    elapsed = now - last_sync
                    if elapsed < -60 or elapsed != elapsed or elapsed == float('inf'):
                        logger.warning(f"持仓同步时间戳异常(未来/非有限),按过期处理: {account_id}")
                        elapsed = self._min_sync_interval
                    if elapsed < self._min_sync_interval:
                        logger.debug(f"持仓同步节流登记尾随: {account_id}, 距上次同步 {elapsed:.1f}秒")
                        self._pending_sync_accounts.add(account_id)
                        self._trigger_batch_sync(max(0.1, self._min_sync_interval-elapsed))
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
        if getattr(self,'_shutdown',False):
            with self._sync_lock:
                self._pending_sync_accounts.clear(); self._sync_timer=None
            return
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
        if getattr(self, '_shutdown', False):
            logger.warning("账户管理器已关闭,拒绝启用实时同步"); return False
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
        if getattr(self, '_shutdown', False):
            logger.warning('账户管理器已关闭,拒绝写操作: force_sync_all_positions')
            return {}
        with self._account_lock:
            _ids=list(self._accounts)
        with self._account_lock, self._position_lock:
            results = {}
            for account_id in _ids:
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
        with self._account_lock:
            self._shutdown = True
        try:
            with self._sync_lock:
                if self._sync_timer is not None:
                    self._sync_timer.cancel(); self._sync_timer=None
                self._pending_sync_accounts.clear()
        except Exception:
            pass
        try:
            self.disable_realtime_sync()
            try:
                for _ev, _fn in (('order_submitted_success', self._on_order_submitted),
                                 ('order_cancelled', self._on_order_cancelled),
                                 ('order_filled', self._on_order_cancelled),
                                 ('order_partially_filled', self._on_order_cancelled),
                                 ('position_updated', self._on_position_updated)):
                    self.event_bus.unsubscribe(_ev, _fn)
            except Exception as e:
                logger.error(f"取消事件订阅失败: {e}")
            logger.info("账户管理器已关闭")
        except Exception as e:
            logger.error(f"关闭账户管理器失败: {e}")


