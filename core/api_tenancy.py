"""Tenant/quota store for hosted API (pure stdlib, no GUI).

Keys stored only as SHA-256 hashes. Optional SQLite persistence
(db_path=...) so tenants/usage survive restart; in-memory otherwise.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple

from loguru import logger

PLANS = {
    "free": {"monthly_requests": 1_000, "price_cny_month": 0},
    "starter": {"monthly_requests": 50_000, "price_cny_month": 39},
    "pro": {"monthly_requests": 500_000, "price_cny_month": 99},
}


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _parse_used(value) -> int:
    """usage.used 解析:损坏文本/负数/小数/NULL 抛 ValueError。

    此前解析失败重置 0(fail-open 续满配额);调用方须 fail-closed
    (按 used=quota 拒绝,且不得把损坏行覆写成 0/1)。"""
    if isinstance(value, bool):
        raise ValueError(f'corrupt usage.used: {value!r}')
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f'corrupt usage.used: {value!r}')
        return value
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    raise ValueError(f'corrupt usage.used: {value!r}')


# 启动加载遇损坏 used 时的内存哨兵(>=任一 plan 配额);DB 路径仍以
# check_quota/meter 的 fail-closed 解析为准。
_CORRUPT_USED = max(p["monthly_requests"] for p in PLANS.values())


@dataclass
class Tenant:
    tenant_id: str
    plan: str = "free"
    key_hash: str = ""
    usage: Dict[str, int] = field(default_factory=dict)  # YYYY-MM -> count
    # 管理员范围须显式授予(默认 False): legacy 密钥默认只是普通租户,
    # 不因 tenant_id=='legacy' 自动获得 admin/免计量。
    is_admin: bool = False


def _snapshot(t: "Tenant") -> "Tenant":
    # 活引用隔离:对外只给快照,调用方改 plan/is_admin/usage 不毒化权威对象
    return Tenant(t.tenant_id, t.plan, t.key_hash, dict(t.usage), t.is_admin)


class TenantStore:
    def __init__(self, db_path: Optional[str] = None):
        self._by_hash: Dict[str, Tenant] = {}
        self._lock = threading.RLock()
        self._db_path = db_path
        if db_path:
            os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
            with self._conn() as c:
                c.execute("CREATE TABLE IF NOT EXISTS tenants "
                          "(tenant_id TEXT PRIMARY KEY, plan TEXT, key_hash TEXT UNIQUE)")
                _cols = [r[1] for r in c.execute("PRAGMA table_info(tenants)")]
                if "is_admin" not in _cols:
                    c.execute("ALTER TABLE tenants ADD COLUMN is_admin INTEGER DEFAULT 0")
                c.execute("CREATE TABLE IF NOT EXISTS usage "
                          "(tenant_id TEXT, month TEXT, used INTEGER, "
                          "PRIMARY KEY (tenant_id, month))")
                usage_by_tenant: Dict[str, Dict[str, int]] = {}
                for tid, month, used in c.execute("SELECT tenant_id, month, used FROM usage"):
                    try:
                        used_i = _parse_used(used)
                    except ValueError:
                        logger.error(f"usage.used 损坏 tenant={tid} month={month}: {used!r},按配额耗尽处理")
                        used_i = _CORRUPT_USED
                    usage_by_tenant.setdefault(tid, {})[month] = used_i
                c.execute("DELETE FROM usage WHERE month < strftime('%Y-%m','now','-13 months')")
                for tid, plan, kh, adm in c.execute(
                        "SELECT tenant_id, plan, key_hash, is_admin FROM tenants"):
                    if plan in PLANS and kh:
                        t = Tenant(tid, plan, kh, is_admin=adm in (1, True, '1', 'true', 'True'))
                        t.usage = dict(usage_by_tenant.get(tid, {}))
                        self._by_hash[kh] = t
            self._chmod_db_files()

    def _chmod_db_files(self):
        if not self._db_path:
            return
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(self._db_path + suffix, 0o600)
            except OSError as _ce:
                logger.warning(f"租户DB权限收紧失败 {suffix}: {_ce}")

    @contextmanager
    def _conn(self):
        # sqlite3.Connection as a context manager commits/rolls back but does
        # NOT close; wrap it so connections cannot leak under load.
        c = sqlite3.connect(self._db_path, timeout=30, isolation_level=None)
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=30000")
            yield c
        finally:
            c.close()
            self._chmod_db_files()

    # 批次4: 保留名含哨兵 __unauthenticated__ (此前可创建冒充未鉴权
    # owner 桶); 冒号禁止 (tenant:user 拼接碰撞串号)
    _RESERVED = frozenset({
        'legacy', 'admin', 'system', 'root', '__unauthenticated__',
        'unauthenticated', 'anonymous', 'default',
    })

    @classmethod
    def _validate_tenant_id(cls, tenant_id: str,
                            allow_reserved: bool = False) -> str:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        tenant_id = tenant_id.strip()
        if len(tenant_id) > 128:
            raise ValueError("tenant_id too long")
        if ':' in tenant_id or any(c.isspace() for c in tenant_id):
            raise ValueError("tenant_id must not contain ':' or whitespace")
        if not allow_reserved and tenant_id.lower() in cls._RESERVED:
            raise ValueError('reserved tenant_id')
        return tenant_id

    @staticmethod
    def _validate_key_hash(key_hash: str) -> str:
        if (not isinstance(key_hash, str) or len(key_hash) != 64
                or any(ch not in "0123456789abcdef" for ch in key_hash.lower())):
            raise ValueError("key_hash must be a SHA-256 hex digest")
        return key_hash.lower()

    def _persist_tenant_locked(self, t: Tenant, insert_only: bool = False):
        """Persist tenant; caller must hold _lock. DB is source of truth
        across workers, so refuse a key hash owned by another tenant."""
        if not self._db_path:
            return
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                row = c.execute(
                    "SELECT tenant_id FROM tenants WHERE key_hash=?", (t.key_hash,)
                ).fetchone()
                if row and row[0] != t.tenant_id:
                    raise ValueError("key_hash already belongs to another tenant")
                if insert_only and c.execute(
                        "SELECT 1 FROM tenants WHERE tenant_id=?",
                        (t.tenant_id,)).fetchone():
                    raise ValueError(f"tenant already exists: {t.tenant_id}")
                c.execute("INSERT OR REPLACE INTO tenants"
                          "(tenant_id, plan, key_hash, is_admin) VALUES (?,?,?,?)",
                          (t.tenant_id, t.plan, t.key_hash, 1 if t.is_admin else 0))
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise

    def _load_usage_locked(self, tenant_id: str) -> Dict[str, int]:
        if not self._db_path:
            return {}
        with self._conn() as c:
            # 损坏 used 抛错 fail-closed,不重置 0 续满配额
            return {month: _parse_used(used) for month, used in c.execute(
                "SELECT month, used FROM usage WHERE tenant_id=?", (tenant_id,))}

    def _existing_meta_locked(self, tenant_id: str):
        """已登记租户 (plan, is_admin):内存优先,DB 兜底;不存在 None。"""
        for t in self._by_hash.values():
            if t.tenant_id == tenant_id:
                return t.plan, bool(t.is_admin)
        if self._db_path:
            with self._conn() as c:
                row = c.execute(
                    "SELECT plan, is_admin FROM tenants WHERE tenant_id=?",
                    (tenant_id,)).fetchone()
            if row:
                return row[0], row[1] in (1, True, '1', 'true', 'True')
        return None

    def revoke(self, tenant_id: str) -> bool:
        # 保留名(admin/legacy/system 等)已登记租户必须可撤销,否则泄漏的
        # 管理员 key 无路可废;不存在时返回 False 无副作用,不误删哨兵桶。
        tenant_id = self._validate_tenant_id(tenant_id, allow_reserved=True)
        with self._lock:
            gone = [h for h, t in self._by_hash.items() if t.tenant_id == tenant_id]
            db_gone = False
            if self._db_path:
                with self._conn() as c:
                    c.execute("BEGIN IMMEDIATE")
                    try:
                        cur = c.execute("DELETE FROM tenants WHERE tenant_id=?", (tenant_id,))
                        db_gone = cur.rowcount > 0
                        c.execute("DELETE FROM usage WHERE tenant_id=?", (tenant_id,))
                        c.execute("COMMIT")
                    except Exception:
                        c.execute("ROLLBACK")
                        raise
            for h in gone:
                del self._by_hash[h]
            return bool(gone or db_gone)

    def create(self, tenant_id: str, plan: str = "free", _insert_only: bool = False,
               _allow_reserved: bool = False) -> Tuple[Tenant, str]:
        """Returns (tenant, raw_key). Raw key shown once, never stored/logged.

        重建=轮换:保留既有 plan/is_admin/用量,不因默认 free 静默降级
        管理员或套餐;新租户才用传入 plan。"""
        if plan not in PLANS:
            raise ValueError(f"unknown plan {plan}")
        tenant_id = self._validate_tenant_id(
            tenant_id, allow_reserved=_allow_reserved)
        raw = "fw_" + secrets.token_urlsafe(32)
        t = Tenant(tenant_id, plan, hash_key(raw))
        with self._lock:
            _meta = self._existing_meta_locked(tenant_id)
            if _meta is not None and not _insert_only:
                t.plan, t.is_admin = _meta
            # Re-creating rotates key but must NOT reset metered usage
            # (else restart/rotation refills quota). Prefer DB usage so a
            # second worker cannot resurrect a stale in-memory count.
            t.usage = self._load_usage_locked(tenant_id)
            _old = [(h, x) for h, x in list(self._by_hash.items())
                    if x.tenant_id == tenant_id]
            if _insert_only and _old:
                raise ValueError(f"tenant already exists: {tenant_id}")
            for h, x in _old:
                if not t.usage:
                    t.usage = dict(x.usage)
            self._persist_tenant_locked(t, insert_only=_insert_only)
            # DB 提交成功后才切换内存,失败旧 key 不复活/不丢失
            for h, x in _old:
                self._by_hash.pop(h, None)
            self._by_hash[t.key_hash] = t
        return _snapshot(t), raw

    def _exists_locked(self, tenant_id: str) -> bool:
        if any(t.tenant_id == tenant_id for t in self._by_hash.values()):
            return True
        if self._db_path:
            with self._conn() as c:
                return c.execute(
                    "SELECT 1 FROM tenants WHERE tenant_id=?",
                    (tenant_id,)).fetchone() is not None
        return False

    def create_if_absent(self, tenant_id: str, plan: str = "free"):
        """P9:开通入口语义。已存在抛 ValueError,绝不静默轮换
        (create() 重建即轮换,误调用会作废客户现行 key)。"""
        if plan not in PLANS:
            raise ValueError(f"unknown plan {plan}")
        tid = self._validate_tenant_id(tenant_id)
        with self._lock:
            if self._exists_locked(tid):
                raise ValueError(f"tenant already exists: {tid}")
            return self.create(tid, plan, _insert_only=True)

    def rotate(self, tenant_id: str):
        """显式轮换,保留 plan/is_admin/用量;保留名已登记者可轮换;
        不存在抛 ValueError。"""
        tid = self._validate_tenant_id(tenant_id, allow_reserved=True)
        with self._lock:
            _meta = self._existing_meta_locked(tid)
        if _meta is None:
            raise ValueError(f"tenant not found: {tid}")
        return self.create(tid, _meta[0], _allow_reserved=True)

    def list_tenants(self):
        """P9:列租户(不暴露 key_hash/raw key)。"""
        out = {}
        with self._lock:
            for t in self._by_hash.values():
                out[t.tenant_id] = {"tenant_id": t.tenant_id,
                                    "plan": t.plan,
                                    "is_admin": t.is_admin,
                                    "usage": dict(t.usage)}
        if self._db_path:
            with self._conn() as c:
                for tid, plan, adm in c.execute(
                        "SELECT tenant_id, plan, is_admin FROM tenants"):
                    out.setdefault(tid, {"tenant_id": tid, "plan": plan,
                                         "is_admin": adm in (1, True, '1', 'true', 'True'),
                                         "usage": {}})
        return [out[k] for k in sorted(out)]

    def register_hash(self, tenant_id: str, plan: str, key_hash: str,
                      allow_reserved: bool = False,
                      is_admin: bool = False) -> Tenant:
        """登记既有 key hash。is_admin 显式授予/撤销(默认非 admin);
        轮换走 rotate() 保留管理员,不经此路。"""
        if plan not in PLANS:
            raise ValueError(f"unknown plan {plan}")
        tenant_id = self._validate_tenant_id(
            tenant_id, allow_reserved=allow_reserved)
        if not isinstance(is_admin, bool):
            raise ValueError('is_admin must be bool')
        if is_admin and not allow_reserved:
            raise ValueError('is_admin requires allow_reserved')
        key_hash = self._validate_key_hash(key_hash)
        t = Tenant(tenant_id, plan, key_hash, is_admin=bool(is_admin))
        with self._lock:
            owner = self._by_hash.get(key_hash)
            if owner is not None and owner.tenant_id != tenant_id:
                raise ValueError("key_hash already belongs to another tenant")
            t.usage = self._load_usage_locked(tenant_id)
            _old = [(h, x) for h, x in list(self._by_hash.items())
                    if x.tenant_id == tenant_id]
            for h, x in _old:
                if not t.usage:
                    t.usage = dict(x.usage)
            self._persist_tenant_locked(t)  # 先落库,失败旧 key 不丢失
            for h, x in _old:
                self._by_hash.pop(h, None)
            self._by_hash[key_hash] = t
        return _snapshot(t)

    def authenticate(self, raw_key: Optional[str]) -> Optional[Tenant]:
        if not raw_key or not isinstance(raw_key, str):
            return None
        kh = hash_key(raw_key)
        if self._db_path:
            # DB lookup makes revocation/rotation by another worker visible
            # instead of trusting a stale in-memory snapshot forever.
            with self._conn() as c:
                row = c.execute(
                    "SELECT tenant_id, plan, is_admin FROM tenants WHERE key_hash=?", (kh,)
                ).fetchone()
            if row is None or row[1] not in PLANS:
                with self._lock:
                    self._by_hash.pop(kh, None)
                return None
            with self._lock:
                t = self._by_hash.get(kh)
                if t is None or t.tenant_id != row[0]:
                    t = Tenant(row[0], row[1], kh, is_admin=row[2] in (1, True, '1', 'true', 'True'))
                    self._by_hash[kh] = t
                else:
                    t.plan = row[1]
                    t.is_admin = row[2] in (1, True, '1', 'true', 'True')
                return _snapshot(t)
        with self._lock:
            _t = self._by_hash.get(kh)
            return _snapshot(_t) if _t is not None else None

    def _usage_info(self, tenant: Tenant, month: str, used: int) -> Dict:
        quota = PLANS[tenant.plan]["monthly_requests"]
        return {"tenant": tenant.tenant_id, "plan": tenant.plan,
                "month": month, "used": used, "quota": quota}

    def check_quota(self, tenant: Tenant, now: Optional[datetime] = None) -> Tuple[bool, Dict]:
        month = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
        with self._lock:
            _canon = self._by_hash.get(tenant.key_hash)
            if _canon is not None and _canon.tenant_id == tenant.tenant_id:
                tenant = _canon  # 权威plan/usage,快照篡改不生效
            elif not self._db_path:
                return False, {"tenant": tenant.tenant_id, "plan": tenant.plan,
                               "month": month, "used": 0, "quota": 0}
        if self._db_path:
            with self._conn() as c:
                _prow = c.execute("SELECT plan FROM tenants WHERE tenant_id=? AND key_hash=?",
                                  (tenant.tenant_id, tenant.key_hash)).fetchone()
                if _prow is None or _prow[0] not in PLANS:
                    return False, {"tenant": tenant.tenant_id, "plan": tenant.plan,
                                   "month": month, "used": 0, "quota": 0}
                tenant = Tenant(tenant.tenant_id, _prow[0], tenant.key_hash,
                                dict(tenant.usage), tenant.is_admin)
                row = c.execute(
                    "SELECT used FROM usage WHERE tenant_id=? AND month=?",
                    (tenant.tenant_id, month)).fetchone()
            if row is None:
                used = 0
            else:
                try:
                    used = _parse_used(row[0])
                except ValueError:
                    # 损坏 used fail-closed:按配额耗尽,不得重置 0 放行
                    logger.error(f"usage.used 损坏 tenant={tenant.tenant_id} month={month}: {row[0]!r}")
                    used = PLANS[tenant.plan]["monthly_requests"]
        else:
            with self._lock:
                used = tenant.usage.get(month, 0)
        quota = PLANS[tenant.plan]["monthly_requests"]
        return used < quota, self._usage_info(tenant, month, used)

    @staticmethod
    def _validate_units(units) -> int:
        if isinstance(units, bool) or not isinstance(units, int) or units < 1:
            raise ValueError("units must be a positive int")
        return units

    def meter(self, tenant: Tenant, now: Optional[datetime] = None,
              units: int = 1) -> Tuple[bool, Dict]:
        """预扣 units 个配额单位(默认1/请求; optimize 按组合数传 units)。

        (allowed, usage_info). Quota exceeded -> not counted (原子: 不部分扣).

        With SQLite, BEGIN IMMEDIATE serializes workers and the count is
        read from DB inside the transaction: a stale worker can no longer
        overwrite another worker's usage and refill quota.
        """
        units = self._validate_units(units)
        month = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
        with self._lock:
            # 权威对象解析:调用方快照被改 plan/usage 不生效,身份须与登记一致
            _canon = self._by_hash.get(tenant.key_hash)
            if _canon is None or _canon.tenant_id != tenant.tenant_id:
                if not self._db_path:
                    return False, self._usage_info(tenant, month, 0)
            else:
                tenant = _canon
            quota = PLANS[tenant.plan]["monthly_requests"] if tenant.plan in PLANS else 0
            if self._db_path:
                with self._conn() as c:
                    c.execute("BEGIN IMMEDIATE")
                    try:
                        _prow = c.execute("SELECT plan FROM tenants WHERE tenant_id=? AND key_hash=?",(tenant.tenant_id,tenant.key_hash)).fetchone()
                        if _prow is None or _prow[0] not in PLANS:
                            c.execute("COMMIT"); return False, self._usage_info(tenant, month, 0)
                        quota = PLANS[_prow[0]]["monthly_requests"]  # DB权威plan,快照改plan不扩容
                        row = c.execute(
                            "SELECT used FROM usage WHERE tenant_id=? AND month=?",
                            (tenant.tenant_id, month)).fetchone()
                        if row is None:
                            used = 0
                        else:
                            try:
                                used = _parse_used(row[0])
                            except ValueError:
                                # 损坏 used fail-closed:按配额耗尽拒绝,
                                # 且不覆写损坏行(下方超额分支不写 DB)
                                logger.error(f"usage.used 损坏 tenant={tenant.tenant_id} month={month}: {row[0]!r}")
                                used = quota
                        if used + units > quota:
                            c.execute("COMMIT")
                            tenant.usage[month] = used
                            return False, self._usage_info(tenant, month, used)
                        c.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?)",
                                  (tenant.tenant_id, month, used + units))
                        c.execute("COMMIT")
                    except Exception:
                        try:
                            c.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
                tenant.usage[month] = used + units
                return True, self._usage_info(tenant, month, used + units)
            used = tenant.usage.get(month, 0)
            if used + units > quota:
                return False, self._usage_info(tenant, month, used)
            tenant.usage[month] = used + units
            return True, self._usage_info(tenant, month, used + units)

    def refund(self, tenant: Tenant, now: Optional[datetime] = None,
               month: Optional[str] = None, units: int = 1) -> None:
        """Undo meter(units); pass reservation month to avoid cross-month misposting."""
        units = self._validate_units(units)
        month = month or (now or datetime.now(timezone.utc)).strftime("%Y-%m")
        with self._lock:
            if self._db_path:
                with self._conn() as c:
                    c.execute("BEGIN IMMEDIATE")
                    try:
                        # R6: 退款验 key_hash, 撤销重建后旧对象迟到退款不扣新用量
                        if c.execute("SELECT 1 FROM tenants WHERE tenant_id=? AND key_hash=?",
                                     (tenant.tenant_id, tenant.key_hash)).fetchone() is None:
                            c.execute("COMMIT"); return
                        row = c.execute(
                            "SELECT used FROM usage WHERE tenant_id=? AND month=?",
                            (tenant.tenant_id, month)).fetchone()
                        if row is None:
                            used = 0
                        else:
                            try:
                                used = _parse_used(row[0])
                            except ValueError:
                                # 损坏 used:退款不得把损坏行重置 0 续满配额
                                logger.error(f"usage.used 损坏 tenant={tenant.tenant_id} month={month}: {row[0]!r},退款跳过")
                                c.execute("COMMIT"); return
                        new_used = max(0, used - units)
                        if row is not None:
                            c.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?)",
                                      (tenant.tenant_id, month, new_used))
                        c.execute("COMMIT")
                    except Exception:
                        try:
                            c.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
                tenant.usage[month] = new_used
                return
            _canon = self._by_hash.get(tenant.key_hash)
            if _canon is None or _canon.tenant_id != tenant.tenant_id:
                return  # 身份不符不退款
            tenant = _canon
            used = tenant.usage.get(month, 0)
            if used > 0:
                tenant.usage[month] = max(0, used - units)
