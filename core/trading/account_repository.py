#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
账户仓储

负责账户、持仓、资金数据的持久化
"""

import json
import math
from loguru import logger
from datetime import datetime
from typing import List, Optional, Dict, Any
from uuid import uuid4

from core.trading.account_models import (
    Account, Position, FundInfo, 
    AccountQuery, PositionQuery, AccountStatus, PositionSide
)
from core.containers import ServiceContainer
from core.events import EventBus
from core.utils.crypto_utils import get_crypto_utils
from core.bool_parsing import strict_bool


class AccountRepository:
    """账户仓储"""

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        self.service_container = service_container
        self.event_bus = event_bus
        self.crypto_utils = get_crypto_utils()
        self.last_query_truncated = False
        self.last_query_partial = False
        self.last_query_error = None
        self._init_database_tables()
        logger.info("账户仓储初始化完成")

    @staticmethod
    def _affected_rows(result):
        """execute_query影响行数;无法判定None(零行/None不得报落盘成功)。"""
        if isinstance(result, bool):
            return None
        if isinstance(result, int):
            return result if result >= 0 else None
        rc = getattr(result, 'rowcount', None)
        if isinstance(rc, int) and rc >= 0:
            return rc
        rows = result
        if hasattr(result, 'fetchall'):
            try: rows = result.fetchall()
            except Exception: return None
        if isinstance(rows, (list, tuple)) and len(rows) == 1:
            row = rows[0]
            if isinstance(row, (list, tuple)) and len(row) == 1 and isinstance(row[0], int):
                return row[0]
            if isinstance(row, int):
                return row
        return None

    def _publish_safe(self, event_name, **kwargs):
        """DB提交后的通知发布:异常只记标记,不翻转已落盘操作的成败。"""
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
            logger.error(f"事件发布失败(操作已落盘不翻转): {event_name}: {e}")
            return None

    def _fetch_all_paged(self, db_service, sql, params, page=1000, cap=200000):
        """全量加载分页拉全:静默LIMIT截断冒充全量会假清仓;超cap显式报错。"""
        rows=[]; offset=0
        while True:
            batch=db_service.fetch_all(f"{sql} LIMIT {page} OFFSET {offset}", params, pool_name="tradeaccount_sqlite")
            rows.extend(batch)
            if len(rows)>cap:
                raise RuntimeError(f"全量加载超过上限{cap}行,拒绝截断冒充全量")
            if len(batch)<page:
                return rows
            offset+=page

    def _get_database_service(self):
        """获取数据库服务"""
        from core.services.database_service import DatabaseService
        return self.service_container.resolve(DatabaseService)

    def _init_database_tables(self):
        """初始化数据库表"""
        try:
            db_service = self._get_database_service()
            
            # 检查连接池是否存在，如果不存在则创建
            if "tradeaccount_sqlite" not in db_service._connection_pools:
                from core.services.database_service import DatabaseConfig, DatabaseType
                from core.paths import resolve_data_path
                config = DatabaseConfig(
                    db_type=DatabaseType.SQLITE,
                    # Anchor to the data root (FACTORWEAVE_DATA_DIR),
                    # not the process cwd.
                    db_path=str(resolve_data_path(
                        "data/tradeaccount.sqlite")),
                    pool_size=10,
                    max_pool_size=30
                )
                db_service.create_connection_pool("tradeaccount_sqlite", config)
                logger.info("✓ Created tradeaccount_sqlite connection pool")
            
            # 创建账户表
            create_accounts_table = """
            CREATE TABLE IF NOT EXISTS accounts (
                account_id VARCHAR(64) PRIMARY KEY,
                account_name VARCHAR(128) NOT NULL,
                account_type VARCHAR(32) NOT NULL,
                status VARCHAR(32) NOT NULL,
                balance DECIMAL(20, 4) NOT NULL DEFAULT 0,
                available_balance DECIMAL(20, 4) NOT NULL DEFAULT 0,
                frozen_balance DECIMAL(20, 4) NOT NULL DEFAULT 0,
                market_value DECIMAL(20, 4) NOT NULL DEFAULT 0,
                total_assets DECIMAL(20, 4) NOT NULL DEFAULT 0,
                profit_loss DECIMAL(20, 4) NOT NULL DEFAULT 0,
                profit_loss_ratio DECIMAL(10, 6) NOT NULL DEFAULT 0,
                create_time TIMESTAMP NOT NULL,
                update_time TIMESTAMP NOT NULL,
                user_id VARCHAR(64) NOT NULL DEFAULT 'system',
                trading_day VARCHAR(16) DEFAULT '',
                risk_level VARCHAR(32) DEFAULT 'normal',
                margin_ratio DECIMAL(10, 6) DEFAULT 0,
                maintenance_margin DECIMAL(20, 4) DEFAULT 0,
                metadata TEXT DEFAULT '{}',
                
                -- 机构信息
                institution_name VARCHAR(128) DEFAULT '',
                institution_type VARCHAR(32) DEFAULT 'broker',
                
                -- 交易接口类型
                trading_interface_type VARCHAR(32) DEFAULT 'mock',
                
                -- CTP交易接口配置
                ctp_broker_id VARCHAR(32) DEFAULT '',
                ctp_investor_id VARCHAR(32) DEFAULT '',
                ctp_password VARCHAR(128) DEFAULT '',
                ctp_trade_front VARCHAR(256) DEFAULT '',
                ctp_quote_front VARCHAR(256) DEFAULT '',
                ctp_app_id VARCHAR(64) DEFAULT '',
                ctp_auth_code VARCHAR(128) DEFAULT '',
                ctp_product_info VARCHAR(128) DEFAULT '',
                
                -- XTP交易接口配置
                xtp_account_id VARCHAR(32) DEFAULT '',
                xtp_password VARCHAR(128) DEFAULT '',
                xtp_server_address VARCHAR(256) DEFAULT '',
                xtp_client_id INT DEFAULT 0,
                xtp_software_key VARCHAR(128) DEFAULT '',
                xtp_md_ip VARCHAR(64) DEFAULT '',
                xtp_md_port INT DEFAULT 0,
                xtp_protocol VARCHAR(16) DEFAULT 'tcp',
                xtp_buffer_size INT DEFAULT 0,
                xtp_td_ip VARCHAR(64) DEFAULT '',
                xtp_td_port INT DEFAULT 0,
                
                -- 币安（Binance）配置
                binance_api_key VARCHAR(128) DEFAULT '',
                binance_secret_key VARCHAR(128) DEFAULT '',
                binance_rest_url VARCHAR(256) DEFAULT 'https://api.binance.com',
                binance_ws_url VARCHAR(256) DEFAULT 'wss://stream.binance.com:9443',
                
                -- 币安合约配置
                binance_futures_api_key VARCHAR(128) DEFAULT '',
                binance_futures_secret_key VARCHAR(128) DEFAULT '',
                binance_futures_rest_url VARCHAR(256) DEFAULT 'https://fapi.binance.com',
                binance_futures_ws_url VARCHAR(256) DEFAULT 'wss://fstream.binance.com',
                
                -- OKX配置
                okx_api_key VARCHAR(128) DEFAULT '',
                okx_secret_key VARCHAR(128) DEFAULT '',
                okx_passphrase VARCHAR(128) DEFAULT '',
                okx_rest_url VARCHAR(256) DEFAULT 'https://www.okx.com',
                okx_ws_url VARCHAR(256) DEFAULT 'wss://ws.okx.com:8443',
                
                -- OKX合约配置
                okx_futures_api_key VARCHAR(128) DEFAULT '',
                okx_futures_secret_key VARCHAR(128) DEFAULT '',
                okx_futures_passphrase VARCHAR(128) DEFAULT '',
                okx_futures_rest_url VARCHAR(256) DEFAULT 'https://www.okx.com',
                okx_futures_ws_url VARCHAR(256) DEFAULT 'wss://ws.okx.com:8443',
                
                -- 火币（Huobi/HTX）配置
                huobi_api_key VARCHAR(128) DEFAULT '',
                huobi_secret_key VARCHAR(128) DEFAULT '',
                huobi_rest_url VARCHAR(256) DEFAULT 'https://api.huobi.pro',
                huobi_ws_url VARCHAR(256) DEFAULT 'wss://api.huobi.pro/ws',
                
                -- 火币合约配置
                huobi_futures_api_key VARCHAR(128) DEFAULT '',
                huobi_futures_secret_key VARCHAR(128) DEFAULT '',
                huobi_futures_rest_url VARCHAR(256) DEFAULT 'https://api.hbdm.com',
                huobi_futures_ws_url VARCHAR(256) DEFAULT 'wss://api.hbdm.com/ws',
                
                -- Bitget配置
                bitget_api_key VARCHAR(128) DEFAULT '',
                bitget_secret_key VARCHAR(128) DEFAULT '',
                bitget_passphrase VARCHAR(128) DEFAULT '',
                bitget_rest_url VARCHAR(256) DEFAULT 'https://api.bitget.com',
                bitget_ws_url VARCHAR(256) DEFAULT 'wss://ws.bitget.com',
                
                -- Bybit配置
                bybit_api_key VARCHAR(128) DEFAULT '',
                bybit_secret_key VARCHAR(128) DEFAULT '',
                bybit_rest_url VARCHAR(256) DEFAULT 'https://api.bybit.com',
                bybit_ws_url VARCHAR(256) DEFAULT 'wss://stream.bybit.com',
                
                miniqmt_account_id VARCHAR(64) DEFAULT '',
                miniqmt_password VARCHAR(128) DEFAULT '',
                miniqmt_ip VARCHAR(64) DEFAULT '127.0.0.1',
                miniqmt_port INT DEFAULT 58610,
                -- 交易接口（已废弃，使用 trading_interface_type 替代）
                trading_interface VARCHAR(32) DEFAULT ''
            )
            """

            # 创建持仓表
            create_positions_table = """
            CREATE TABLE IF NOT EXISTS positions (
                position_id VARCHAR(64) PRIMARY KEY,
                account_id VARCHAR(64) NOT NULL,
                asset_type VARCHAR(32) NOT NULL,
                stock_code VARCHAR(32) NOT NULL,
                stock_name VARCHAR(128) DEFAULT '',
                side VARCHAR(16) NOT NULL,
                quantity INT NOT NULL,
                available_quantity INT NOT NULL,
                open_price DECIMAL(20, 4) NOT NULL,
                current_price DECIMAL(20, 4) NOT NULL,
                market_value DECIMAL(20, 4) NOT NULL,
                cost_price DECIMAL(20, 4) NOT NULL,
                cost_value DECIMAL(20, 4) NOT NULL,
                profit_loss DECIMAL(20, 4) NOT NULL,
                profit_loss_ratio DECIMAL(10, 6) NOT NULL,
                open_time TIMESTAMP NOT NULL,
                update_time TIMESTAMP NOT NULL,
                commission DECIMAL(20, 4) DEFAULT 0,
                metadata TEXT DEFAULT '{}',
                FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
            )
            """

            # 创建资金信息表
            create_fund_infos_table = """
            CREATE TABLE IF NOT EXISTS fund_infos (
                account_id VARCHAR(64) PRIMARY KEY,
                total_balance DECIMAL(20, 4) NOT NULL,
                available_balance DECIMAL(20, 4) NOT NULL,
                frozen_balance DECIMAL(20, 4) NOT NULL,
                market_value DECIMAL(20, 4) NOT NULL,
                total_assets DECIMAL(20, 4) NOT NULL,
                profit_loss DECIMAL(20, 4) NOT NULL,
                profit_loss_ratio DECIMAL(10, 6) NOT NULL,
                margin_used DECIMAL(20, 4) NOT NULL,
                margin_available DECIMAL(20, 4) NOT NULL,
                maintenance_margin DECIMAL(20, 4) NOT NULL,
                update_time TIMESTAMP NOT NULL,
                metadata TEXT DEFAULT '{}',
                FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
            )
            """

            # 创建索引
            create_indexes = [
                "CREATE INDEX IF NOT EXISTS idx_accounts_account_type ON accounts(account_type)",
                "CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status)",
                "CREATE INDEX IF NOT EXISTS idx_accounts_user_id ON accounts(user_id)",
                "CREATE INDEX IF NOT EXISTS idx_accounts_update_time ON accounts(update_time)",
                "CREATE INDEX IF NOT EXISTS idx_positions_account_id ON positions(account_id)",
                "CREATE INDEX IF NOT EXISTS idx_positions_asset_type ON positions(asset_type)",
                "CREATE INDEX IF NOT EXISTS idx_positions_stock_code ON positions(stock_code)",
                "CREATE INDEX IF NOT EXISTS idx_positions_update_time ON positions(update_time)",
                "CREATE INDEX IF NOT EXISTS idx_fund_infos_update_time ON fund_infos(update_time)"
            ]

            # 使用 get_connection 直接获取连接
            with db_service.get_connection("tradeaccount_sqlite") as conn:
                cursor = conn.connection.cursor()
                cursor.execute(create_accounts_table)
                cursor.execute(create_positions_table)
                cursor.execute(create_fund_infos_table)
                
                # 创建索引
                for index_sql in create_indexes:
                    cursor.execute(index_sql)
                
                # 执行数据库迁移，添加缺失的列
                self._migrate_database_tables(cursor)
                
                conn.connection.commit()

            logger.info("账户数据库表初始化完成")

        except Exception as e:
            logger.error(f"初始化账户数据库表失败: {e}")
            raise

    def _migrate_database_tables(self, cursor):
        """迁移数据库表，添加缺失的列"""
        try:
            # 获取accounts表的现有列
            cursor.execute("PRAGMA table_info(accounts)")
            existing_columns = {row[1] for row in cursor.fetchall()}
            
            # 定义需要添加的列及其SQL定义
            columns_to_add = {
                # XTP交易接口配置
                'xtp_client_id': "INT DEFAULT 0",
                'xtp_software_key': "VARCHAR(128) DEFAULT ''",
                'xtp_md_ip': "VARCHAR(64) DEFAULT ''",
                'xtp_md_port': "INT DEFAULT 0",
                'xtp_protocol': "VARCHAR(16) DEFAULT 'tcp'",
                'xtp_buffer_size': "INT DEFAULT 0",
                'xtp_td_ip': "VARCHAR(64) DEFAULT ''",
                'xtp_td_port': "INT DEFAULT 0",
                # 币安（Binance）配置
                'binance_api_key': "VARCHAR(128) DEFAULT ''",
                'binance_secret_key': "VARCHAR(128) DEFAULT ''",
                'binance_rest_url': "VARCHAR(256) DEFAULT 'https://api.binance.com'",
                'binance_ws_url': "VARCHAR(256) DEFAULT 'wss://stream.binance.com:9443'",
                # 币安合约配置
                'binance_futures_api_key': "VARCHAR(128) DEFAULT ''",
                'binance_futures_secret_key': "VARCHAR(128) DEFAULT ''",
                'binance_futures_rest_url': "VARCHAR(256) DEFAULT 'https://fapi.binance.com'",
                'binance_futures_ws_url': "VARCHAR(256) DEFAULT 'wss://fstream.binance.com'",
                # OKX配置
                'okx_api_key': "VARCHAR(128) DEFAULT ''",
                'okx_secret_key': "VARCHAR(128) DEFAULT ''",
                'okx_passphrase': "VARCHAR(128) DEFAULT ''",
                'okx_rest_url': "VARCHAR(256) DEFAULT 'https://www.okx.com'",
                'okx_ws_url': "VARCHAR(256) DEFAULT 'wss://ws.okx.com:8443'",
                # OKX合约配置
                'okx_futures_api_key': "VARCHAR(128) DEFAULT ''",
                'okx_futures_secret_key': "VARCHAR(128) DEFAULT ''",
                'okx_futures_passphrase': "VARCHAR(128) DEFAULT ''",
                'okx_futures_rest_url': "VARCHAR(256) DEFAULT 'https://www.okx.com'",
                'okx_futures_ws_url': "VARCHAR(256) DEFAULT 'wss://ws.okx.com:8443'",
                # 火币（Huobi/HTX）配置
                'huobi_api_key': "VARCHAR(128) DEFAULT ''",
                'huobi_secret_key': "VARCHAR(128) DEFAULT ''",
                'huobi_rest_url': "VARCHAR(256) DEFAULT 'https://api.huobi.pro'",
                'huobi_ws_url': "VARCHAR(256) DEFAULT 'wss://api.huobi.pro/ws'",
                # 火币合约配置
                'huobi_futures_api_key': "VARCHAR(128) DEFAULT ''",
                'huobi_futures_secret_key': "VARCHAR(128) DEFAULT ''",
                'huobi_futures_rest_url': "VARCHAR(256) DEFAULT 'https://api.hbdm.com'",
                'huobi_futures_ws_url': "VARCHAR(256) DEFAULT 'wss://api.hbdm.com/ws'",
                # Bitget配置
                'bitget_api_key': "VARCHAR(128) DEFAULT ''",
                'bitget_secret_key': "VARCHAR(128) DEFAULT ''",
                'bitget_passphrase': "VARCHAR(128) DEFAULT ''",
                'bitget_rest_url': "VARCHAR(256) DEFAULT 'https://api.bitget.com'",
                'bitget_ws_url': "VARCHAR(256) DEFAULT 'wss://ws.bitget.com'",
                # Bybit配置
                'bybit_api_key': "VARCHAR(128) DEFAULT ''",
                'bybit_secret_key': "VARCHAR(128) DEFAULT ''",
                'bybit_rest_url': "VARCHAR(256) DEFAULT 'https://api.bybit.com'",
                'bybit_ws_url': "VARCHAR(256) DEFAULT 'wss://stream.bybit.com'",
                'miniqmt_account_id': "VARCHAR(64) DEFAULT ''",
                'miniqmt_password': "VARCHAR(128) DEFAULT ''",
                'miniqmt_ip': "VARCHAR(64) DEFAULT '127.0.0.1'",
                'miniqmt_port': "INT DEFAULT 58610"
            }
            
            # 添加缺失的列
            for column_name, column_def in columns_to_add.items():
                if column_name not in existing_columns:
                    try:
                        alter_sql = f"ALTER TABLE accounts ADD COLUMN {column_name} {column_def}"
                        cursor.execute(alter_sql)
                        logger.info(f"✓ 添加列: accounts.{column_name}")
                    except Exception as e:
                        logger.warning(f"添加列失败: accounts.{column_name}, 错误: {e}")
            
            logger.info("数据库迁移完成")
            
        except Exception as e:
            logger.error(f"数据库迁移失败: {e}")


    def _ensure_row_version(self, db_service, table):
        # row_version列迁移(同update_time并发双写CAS,时间戳LWW不够)
        try:
            db_service.execute_query(
                f"ALTER TABLE {table} ADD COLUMN row_version INTEGER DEFAULT 0",
                {}, pool_name="tradeaccount_sqlite")
        except Exception:
            pass  # 列已存在

    def _upsert_cas(self, db_service, table, pk, cols, data, existing, extra_where='', identity_cols=()):
        """INSERT或带CAS条件UPDATE(迭代102: 预检与REPLACE之间TOCTOU)。

        不存在时纯INSERT(并发插入冲突报错不覆盖);存在时UPDATE带
        update_time<=新值(+extra_where如未closed)条件,零行=被并发
        关户/更新,报失败不复活不覆盖。表名/列名为内部常量白名单。
        """
        self._ensure_row_version(db_service, table)
        if existing is None:
            sql = (f"INSERT INTO {table} ({', '.join(cols)}, row_version) VALUES "
                   f"({', '.join(':' + c for c in cols)}, 1)")
            return db_service.execute_query(sql, data, pool_name="tradeaccount_sqlite")
        sets = ', '.join(f"{c} = :{c}" for c in cols if c != pk)
        _idn = ''.join(f" AND CAST({c} AS TEXT) = CAST(:{c} AS TEXT)" for c in identity_cols)
        _data = dict(data)
        _ov = existing.get('row_version') if isinstance(existing, dict) else None
        _data['__old_row_version'] = _ov if isinstance(_ov, int) and not isinstance(_ov, bool) else 0
        sql = (f"UPDATE {table} SET {sets}, row_version = COALESCE(row_version, 0) + 1 WHERE {pk} = :{pk}"
               f" AND (update_time IS NULL OR update_time <= :update_time)"
               f" AND COALESCE(row_version, 0) = :__old_row_version{_idn}{extra_where}")
        return db_service.execute_query(sql, _data, pool_name="tradeaccount_sqlite")

    def save_account(self, account: Account) -> bool:
        """保存账户:与加载校验对称,保存成功必须可重载"""
        try:
            Account.from_dict(account.to_storage_dict())
        except Exception as _e:
            logger.error(f"账户保存校验失败拒绝落盘: {_e}")
            return False
        _ut = getattr(account, 'update_time', None)
        if _ut is not None:
            try:
                from datetime import timezone as _tz, timedelta as _td2
                _now = datetime.now(_ut.tzinfo) if getattr(_ut,'tzinfo',None) else datetime.now()
                if _ut > _now + _td2(seconds=300):
                    logger.error('账户update_time未来戳拒绝落盘防CAS永久冻结'); return False
            except Exception:
                logger.error('账户update_time不可解析拒绝落盘'); return False
        for _f in ('balance', 'available_balance', 'frozen_balance', 'market_value', 'total_assets'):
            _v = getattr(account, _f, None)
            if _v is not None and (isinstance(_v, bool) or not isinstance(_v, (int, float)) or not math.isfinite(_v)):
                logger.error(f"账户字段非有限拒绝保存: {_f}={_v}")
                return False
        try:
            db_service = self._get_database_service()
            self._ensure_row_version(db_service, 'accounts')
            _existing = db_service.fetch_one(
                "SELECT status, update_time, create_time, user_id, row_version FROM accounts WHERE account_id = :account_id",
                {'account_id': account.account_id}, pool_name="tradeaccount_sqlite")
            if _existing and str(_existing.get('status') or '').lower() == 'closed':
                logger.error(f"已关闭账户拒绝落盘复活: {account.account_id}")
                return False
            if _existing and _existing.get('update_time'):
                try:
                    _old=datetime.fromisoformat(str(_existing['update_time']).replace('Z','+00:00'))
                    _new=account.update_time
                    if (_old.tzinfo is None) != (_new.tzinfo is None): raise ValueError('tz mismatch')
                    if _new < _old: logger.error('陈旧账户拒绝覆盖'); return False
                except Exception:
                    logger.error('账户更新时间不可解析拒绝覆盖'); return False
            account_data = account.to_storage_dict()
            _sim = account_data.get('ctp_use_simulation')
            account_data['ctp_use_simulation'] = None if _sim is None else (1 if _sim else 0)
            try:
                db_service.execute_query("ALTER TABLE accounts ADD COLUMN ctp_use_simulation INTEGER", {}, pool_name="tradeaccount_sqlite")
            except Exception:
                pass

            # 加密敏感字段
            account_data = self.crypto_utils.encrypt_account_data(account_data)

            # 将 metadata 字段转换为 JSON 字符串（SQLite 不支持 dict 类型）
            if 'metadata' in account_data and isinstance(account_data['metadata'], dict):
                account_data['metadata'] = json.dumps(account_data['metadata'], ensure_ascii=False, allow_nan=False)

            _cols = ['account_id', 'account_name', 'account_type', 'status', 'balance', 'available_balance', 'frozen_balance', 'market_value', 'total_assets', 'profit_loss', 'profit_loss_ratio', 'create_time', 'update_time', 'user_id', 'trading_day', 'risk_level', 'margin_ratio', 'maintenance_margin', 'metadata', 'institution_name', 'institution_type', 'trading_interface_type', 'ctp_broker_id', 'ctp_investor_id', 'ctp_password', 'ctp_trade_front', 'ctp_quote_front', 'ctp_app_id', 'ctp_auth_code', 'ctp_product_info', 'xtp_account_id', 'xtp_password', 'xtp_server_address', 'xtp_client_id', 'xtp_software_key', 'xtp_md_ip', 'xtp_md_port', 'xtp_protocol', 'xtp_buffer_size', 'xtp_td_ip', 'xtp_td_port', 'binance_api_key', 'binance_secret_key', 'binance_rest_url', 'binance_ws_url', 'binance_futures_api_key', 'binance_futures_secret_key', 'binance_futures_rest_url', 'binance_futures_ws_url', 'okx_api_key', 'okx_secret_key', 'okx_passphrase', 'okx_rest_url', 'okx_ws_url', 'okx_futures_api_key', 'okx_futures_secret_key', 'okx_futures_passphrase', 'okx_futures_rest_url', 'okx_futures_ws_url', 'huobi_api_key', 'huobi_secret_key', 'huobi_rest_url', 'huobi_ws_url', 'huobi_futures_api_key', 'huobi_futures_secret_key', 'huobi_futures_rest_url', 'huobi_futures_ws_url', 'bitget_api_key', 'bitget_secret_key', 'bitget_passphrase', 'bitget_rest_url', 'bitget_ws_url', 'bybit_api_key', 'bybit_secret_key', 'bybit_rest_url', 'bybit_ws_url', 'miniqmt_account_id', 'miniqmt_password', 'miniqmt_ip', 'miniqmt_port', 'trading_interface', 'ctp_use_simulation']

            if _existing and str(_existing.get('user_id')) != str(account_data.get('user_id')):
                logger.error('账户归属改写拒绝'); return False
            _res = self._upsert_cas(db_service, 'accounts', 'account_id', _cols, account_data, _existing, " AND lower(COALESCE(status,'')) <> 'closed'", identity_cols=('user_id',))
            if self._affected_rows(_res) in (0, None):
                logger.error("账户保存成功落盘零行/无法判定")
                return False

            logger.info(f"账户保存成功: {account.account_id}")
            self._publish_safe('account_saved', account_id=account.account_id)
            return True

        except Exception as e:
            logger.error(f"保存账户失败: {e}")
            return False

    def get_account(self, account_id: str, raise_on_error: bool = False) -> Optional[Account]:
        """获取账户;返回行 account_id 须与请求一致,错号拒绝交付。"""
        self.last_query_error = None
        try:
            db_service = self._get_database_service()

            sql = "SELECT * FROM accounts WHERE account_id = :account_id"
            result = db_service.fetch_one(sql, {'account_id': account_id}, pool_name="tradeaccount_sqlite")

            if result:
                # 解密敏感字段
                result = self.crypto_utils.decrypt_account_data(result)
                _row_id = result.get('account_id') if isinstance(result, dict) else getattr(result, 'account_id', None)
                if str(_row_id) != str(account_id):
                    self.last_query_error = f'account_id_mismatch: requested={account_id!r} row={_row_id!r}'
                    logger.error(f"获取账户错号拒绝: {self.last_query_error}")
                    if strict_bool(raise_on_error):
                        raise ValueError(self.last_query_error)
                    return None
                _acct = Account.from_dict(result)
                if str(_acct.account_id) != str(account_id):
                    self.last_query_error = f'account_id_mismatch: requested={account_id!r} parsed={_acct.account_id!r}'
                    if strict_bool(raise_on_error):
                        raise ValueError(self.last_query_error)
                    return None
                return _acct
            return None

        except Exception as e:
            logger.error(f"获取账户失败: {e}")
            self.last_query_error = str(e)
            if strict_bool(raise_on_error):
                raise  # DB故障 != 账户不存在,防刷新删内存账户
            return None

    def get_accounts(self, query: AccountQuery = None, raise_on_error: bool = False) -> List[Account]:
        """获取账户列表"""
        self.last_query_partial = False
        self.last_query_truncated = False
        self.last_query_error = None
        try:
            if query is not None:
                if not isinstance(query, AccountQuery):
                    raise TypeError(f'query须AccountQuery: {type(query).__name__}')
                query.validate()  # 变异后空身份/坏枚举不得扩大为全表
            db_service = self._get_database_service()

            sql = "SELECT * FROM accounts WHERE 1=1"
            params = {}

            if query:
                if query.account_id is not None:
                    sql += " AND account_id = :account_id"
                    params['account_id'] = query.account_id
                if query.user_id is not None:
                    sql += " AND user_id = :user_id"
                    params['user_id'] = query.user_id
                if query.account_type is not None:
                    sql += " AND account_type = :account_type"
                    params['account_type'] = getattr(query.account_type,'value',query.account_type)
                if query.status is not None:
                    sql += " AND status = :status"
                    params['status'] = getattr(query.status,'value',query.status)

            _sb=(query.sort_by if query and query.sort_by in {'update_time','create_time','account_id','balance','total_assets'} else 'update_time')
            _so=('DESC' if not query or str(query.sort_order).upper()=='DESC' else 'ASC')
            sql += f" ORDER BY {_sb} {_so}, account_id ASC"
            if query:
                if isinstance(query.limit,bool) or not isinstance(query.limit,int) or query.limit<=0 or isinstance(query.offset,bool) or not isinstance(query.offset,int) or not (0<=query.offset<=200000):
                    raise ValueError('limit/offset非法')
                self.last_query_truncated = query.limit > 1000
                sql += f" LIMIT {min(query.limit,1000)} OFFSET {query.offset}"
                results = db_service.fetch_all(sql, params, pool_name="tradeaccount_sqlite")
            else:
                results = self._fetch_all_paged(db_service, sql, params)
            logger.debug(f"get_accounts: fetched {len(results)} rows from database")
            accounts = []
            for i, r in enumerate(results):
                r = self.crypto_utils.decrypt_account_data(r)
                try:
                    account = Account.from_dict(r)
                    accounts.append(account)
                    logger.debug(f"get_accounts: loaded account {account.account_id}")
                except Exception as e:
                    logger.error(f"Failed to create account from dict (row {i}): {e}, data keys: {list(r.keys()) if isinstance(r, dict) else type(r)}")
                    self.last_query_error = f'account_parse_failed_row_{i}: {e}'
                    self.last_query_partial = True  # 部分解析失败不冒充全量
                    if strict_bool(raise_on_error):
                        raise  # 解析失败静默丢账户=部分成功冒充全量,刷新路径必须传播
            logger.debug(f"get_accounts: returning {len(accounts)} accounts, account_ids: {[a.account_id for a in accounts]}")
            return accounts

        except Exception as e:
            logger.error(f"获取账户列表失败: {e}")
            self.last_query_error = str(e)  # 故障与真空可分 (迭代112)
            if strict_bool(raise_on_error):
                raise  # 刷新路径不得把DB故障冒充无账户清空内存
            return []

    def delete_account(self, account_id: str) -> bool:
        """删除账户"""
        try:
            db_service = self._get_database_service()

            # 单事务三表删除:账户不存在时持仓/资金不先毁
            with db_service.get_connection("tradeaccount_sqlite") as _wrap:
                conn = getattr(_wrap, 'connection', _wrap)
                cur = conn.cursor()
                cur.execute("DELETE FROM accounts WHERE account_id = ?", (account_id,))
                if cur.rowcount != 1:
                    conn.rollback()
                    logger.warning(f"账户删除零行: {account_id}")
                    return False
                for _t in ('positions','fund_infos'):
                    cur.execute(f"DELETE FROM {_t} WHERE account_id = ?", (account_id,))
                conn.commit()

            logger.info(f"账户删除成功: {account_id}")
            self._publish_safe('account_deleted', account_id=account_id)
            return True

        except Exception as e:
            logger.error(f"删除账户失败: {e}")
            return False

    def save_position(self, position: Position) -> bool:
        """保存持仓;非有限/bool金额拒绝落盘不毒化"""
        try:
            import math as _m
            for _f in ('open_price','current_price','market_value','cost_price',
                       'cost_value','profit_loss','profit_loss_ratio','commission'):
                _v = getattr(position, _f, None)
                if _v is not None and (isinstance(_v, bool)
                        or not isinstance(_v, (int, float)) or not _m.isfinite(_v)):
                    logger.error(f"持仓金额非有限拒绝落盘: {_f}={_v!r}")
                    return False
            if isinstance(position.quantity, bool) or not isinstance(position.quantity, int):
                logger.error(f"持仓量非法拒绝落盘: {position.quantity!r}")
                return False
            _put = getattr(position, 'update_time', None)
            if _put is not None:
                from datetime import timedelta as _td3
                _pnow = datetime.now(_put.tzinfo) if getattr(_put,'tzinfo',None) else datetime.now()
                if _put > _pnow + _td3(seconds=300):
                    logger.error('持仓update_time未来戳拒绝落盘'); return False
            Position.from_dict(position.to_dict())  # 保存/加载校验对称
            db_service = self._get_database_service()
            self._ensure_row_version(db_service, 'positions')
            _ex = db_service.fetch_one(
                "SELECT account_id, asset_type, stock_code, side, open_time, update_time, row_version FROM positions WHERE position_id = :position_id",
                {'position_id': position.position_id}, pool_name="tradeaccount_sqlite")
            if _ex:
                _idn={'account_id':position.account_id,'asset_type':getattr(position.asset_type,'value',position.asset_type),'stock_code':position.stock_code,'side':getattr(position.side,'value',position.side)}
                if any(str(_ex.get(k)) != str(v) for k,v in _idn.items()):
                    logger.error(f"持仓身份字段改写拒绝: {position.position_id}"); return False
                if _ex.get('update_time'):
                    try:
                        _old=datetime.fromisoformat(str(_ex['update_time']).replace('Z','+00:00')); _new=position.update_time
                        if (_old.tzinfo is None) != (_new.tzinfo is None): raise ValueError('tz')
                        if _new < _old: logger.error('陈旧持仓拒绝覆盖'); return False
                    except Exception:
                        logger.error('持仓更新时间不可解析拒绝覆盖'); return False
            position_data = position.to_dict()

            # 将 metadata 字段转换为 JSON 字符串（SQLite 不支持 dict 类型）
            if 'metadata' in position_data and isinstance(position_data['metadata'], dict):
                position_data['metadata'] = json.dumps(position_data['metadata'], ensure_ascii=False, allow_nan=False)

            _cols = ['position_id', 'account_id', 'asset_type', 'stock_code', 'stock_name', 'side', 'quantity', 'available_quantity', 'open_price', 'current_price', 'market_value', 'cost_price', 'cost_value', 'profit_loss', 'profit_loss_ratio', 'open_time', 'update_time', 'commission', 'metadata']

            _res = self._upsert_cas(db_service, 'positions', 'position_id', _cols, position_data, _ex, '', identity_cols=('account_id','asset_type','stock_code','side'))
            if self._affected_rows(_res) in (0, None):
                logger.error("持仓保存成功落盘零行/无法判定")
                return False

            logger.info(f"持仓保存成功: {position.position_id}")
            self._publish_safe('position_saved', position_id=position.position_id)
            return True

        except Exception as e:
            logger.error(f"保存持仓失败: {e}")
            return False

    def get_positions(self, query: PositionQuery = None, raise_on_error: bool = False) -> List[Position]:
        """获取持仓列表"""
        self.last_query_partial = False
        self.last_query_truncated = False
        self.last_query_error = None
        try:
            if query is not None:
                if not isinstance(query, PositionQuery):
                    raise TypeError(f'query须PositionQuery: {type(query).__name__}')
                query.validate()
            db_service = self._get_database_service()

            sql = "SELECT * FROM positions WHERE 1=1"
            params = {}

            if query:
                if query.account_id is not None:
                    sql += " AND account_id = :account_id"
                    params['account_id'] = query.account_id
                if query.asset_type is not None:
                    sql += " AND asset_type = :asset_type"
                    params['asset_type'] = getattr(query.asset_type,'value',query.asset_type)
                if query.stock_code is not None:
                    sql += " AND stock_code = :stock_code"
                    params['stock_code'] = query.stock_code
                if query.side is not None:
                    sql += " AND side = :side"
                    params['side'] = getattr(query.side,'value',query.side)

            _sb=(query.sort_by if query and query.sort_by in {'update_time','open_time','account_id','quantity','market_value','stock_code'} else 'update_time')
            _so=('DESC' if not query or str(query.sort_order).upper()=='DESC' else 'ASC')
            sql += f" ORDER BY {_sb} {_so}, position_id ASC"
            if query:
                if isinstance(query.limit,bool) or not isinstance(query.limit,int) or query.limit<=0 or isinstance(query.offset,bool) or not isinstance(query.offset,int) or not (0<=query.offset<=200000):
                    raise ValueError('limit/offset非法')
                self.last_query_truncated = query.limit > 1000
                sql += f" LIMIT {min(query.limit,1000)} OFFSET {query.offset}"
                results = db_service.fetch_all(sql, params, pool_name="tradeaccount_sqlite")
            else:
                results = self._fetch_all_paged(db_service, sql, params)
            return [Position.from_dict(r) for r in results]

        except Exception as e:
            logger.error(f"获取持仓列表失败: {e}")
            self.last_query_error = str(e)  # 故障与真空可分 (迭代112)
            if strict_bool(raise_on_error):
                raise
            return []

    def delete_position(self, position_id: str) -> bool:
        """删除持仓"""
        try:
            db_service = self._get_database_service()

            sql = "DELETE FROM positions WHERE position_id = :position_id"
            _res = db_service.execute_query(sql, {'position_id': position_id}, pool_name="tradeaccount_sqlite")
            if self._affected_rows(_res) in (0, None):
                logger.warning(f"持仓删除零行/无法判定: {position_id}")
                return False

            logger.info(f"持仓删除成功: {position_id}")
            self._publish_safe('position_deleted', position_id=position_id)
            return True

        except Exception as e:
            logger.error(f"删除持仓失败: {e}")
            return False

    def save_fund_info(self, fund_info: FundInfo) -> bool:
        """保存资金信息;非有限/bool金额拒绝落盘不毒化"""
        try:
            import math as _m
            for _f in ('total_balance','available_balance','frozen_balance',
                       'market_value','total_assets','profit_loss','profit_loss_ratio',
                       'margin_used','margin_available','maintenance_margin'):
                _v = getattr(fund_info, _f, None)
                if _v is not None and (isinstance(_v, bool)
                        or not isinstance(_v, (int, float)) or not _m.isfinite(_v)):
                    logger.error(f"资金金额非有限拒绝落盘: {_f}={_v!r}")
                    return False
            FundInfo.from_dict(fund_info.to_dict())  # 保存/加载校验对称
            db_service = self._get_database_service()
            self._ensure_row_version(db_service, 'fund_infos')
            _ex = db_service.fetch_one(
                "SELECT update_time, row_version FROM fund_infos WHERE account_id = :account_id",
                {'account_id': fund_info.account_id}, pool_name="tradeaccount_sqlite")
            if _ex and _ex.get('update_time'):
                try:
                    _old = datetime.fromisoformat(str(_ex['update_time']))
                    if fund_info.update_time < _old:
                        logger.error(f"陈旧资金快照拒绝覆盖: {fund_info.account_id}")
                        return False
                except Exception:
                    logger.error('资金更新时间不可解析拒绝覆盖'); return False
            fund_data = fund_info.to_dict()

            # 将 metadata 字段转换为 JSON 字符串（SQLite 不支持 dict 类型）
            if 'metadata' in fund_data and isinstance(fund_data['metadata'], dict):
                fund_data['metadata'] = json.dumps(fund_data['metadata'], ensure_ascii=False, allow_nan=False)

            _cols = ['account_id', 'total_balance', 'available_balance', 'frozen_balance', 'market_value', 'total_assets', 'profit_loss', 'profit_loss_ratio', 'margin_used', 'margin_available', 'maintenance_margin', 'update_time', 'metadata']

            _res = self._upsert_cas(db_service, 'fund_infos', 'account_id', _cols, fund_data, _ex, '')
            if self._affected_rows(_res) in (0, None):
                logger.error("资金信息保存成功落盘零行/无法判定")
                return False

            logger.info(f"资金信息保存成功: {fund_info.account_id}")
            self._publish_safe('fund_info_saved', account_id=fund_info.account_id)
            return True

        except Exception as e:
            logger.error(f"保存资金信息失败: {e}")
            return False

    def get_fund_info(self, account_id: str, raise_on_error: bool = False) -> Optional[FundInfo]:
        """获取资金信息;返回行 account_id 须与请求一致,错号拒绝交付。"""
        self.last_query_error = None
        try:
            db_service = self._get_database_service()

            sql = "SELECT * FROM fund_infos WHERE account_id = :account_id"
            result = db_service.fetch_one(sql, {'account_id': account_id}, pool_name="tradeaccount_sqlite")

            if result:
                _row_id = result.get('account_id') if isinstance(result, dict) else getattr(result, 'account_id', None)
                if str(_row_id) != str(account_id):
                    self.last_query_error = f'account_id_mismatch: requested={account_id!r} row={_row_id!r}'
                    logger.error(f"获取资金信息错号拒绝: {self.last_query_error}")
                    if strict_bool(raise_on_error):
                        raise ValueError(self.last_query_error)
                    return None
                _fund = FundInfo.from_dict(result)
                if str(_fund.account_id) != str(account_id):
                    self.last_query_error = f'account_id_mismatch: requested={account_id!r} parsed={_fund.account_id!r}'
                    if strict_bool(raise_on_error):
                        raise ValueError(self.last_query_error)
                    return None
                return _fund
            return None

        except Exception as e:
            logger.error(f"获取资金信息失败: {e}")
            self.last_query_error = str(e)
            if strict_bool(raise_on_error):
                raise
            return None

    def get_all_fund_infos(self, raise_on_error: bool = False, limit: int = 1000) -> List[FundInfo]:
        """获取所有资金信息;上限1000,截断披露,重复 account_id 整批拒绝。"""
        self.last_query_error = None
        self.last_query_truncated = False
        self.last_query_partial = False
        try:
            db_service = self._get_database_service()

            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
                self.last_query_error = 'limit无效'
                if strict_bool(raise_on_error): raise ValueError('limit无效')
                return []
            _cap = min(limit, 1000)
            sql = f"SELECT * FROM fund_infos ORDER BY update_time DESC, account_id ASC LIMIT {_cap + 1}"
            results = db_service.fetch_all(sql, pool_name="tradeaccount_sqlite") or []
            self.last_query_truncated = limit > 1000 or len(results) > _cap
            results = results[:_cap]
            _ids = [str(r.get('account_id') if isinstance(r, dict)
                        else getattr(r, 'account_id', None)) for r in results]
            if len(set(_ids)) != len(_ids):
                _dups = sorted({_i for _i in _ids if _ids.count(_i) > 1})
                self.last_query_error = f'duplicate_account_id:{_dups}'
                self.last_query_partial = True
                logger.error(f"资金信息重复account_id整批拒绝: {_dups}")
                if strict_bool(raise_on_error):
                    raise ValueError(self.last_query_error)
                return []
            return [FundInfo.from_dict(r) for r in results]

        except Exception as e:
            logger.error(f"获取资金信息列表失败: {e}")
            self.last_query_error = str(e)
            if strict_bool(raise_on_error):
                raise
            return []
