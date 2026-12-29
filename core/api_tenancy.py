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

PLANS = {
    "free": {"monthly_requests": 1_000, "price_cny_month": 0},
    "starter": {"monthly_requests": 50_000, "price_cny_month": 39},
    "pro": {"monthly_requests": 500_000, "price_cny_month": 99},
}


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass
class Tenant:
    tenant_id: str
    plan: str = "free"
    key_hash: str = ""
    usage: Dict[str, int] = field(default_factory=dict)  # YYYY-MM -> count


class TenantStore:
    def __init__(self, db_path: Optional[str] = None):
        self._by_hash: Dict[str, Tenant] = {}
        self._lock = threading.Lock()
        self._db_path = db_path
        if db_path:
            os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
            with self._conn() as c:
                c.execute("CREATE TABLE IF NOT EXISTS tenants "
                          "(tenant_id TEXT PRIMARY KEY, plan TEXT, key_hash TEXT UNIQUE)")
                c.execute("CREATE TABLE IF NOT EXISTS usage "
                          "(tenant_id TEXT, month TEXT, used INTEGER, "
                          "PRIMARY KEY (tenant_id, month))")
                usage_by_tenant: Dict[str, Dict[str, int]] = {}
                for tid, month, used in c.execute("SELECT tenant_id, month, used FROM usage"):
                    try:
                        used_i = max(0, int(used))
                    except (TypeError, ValueError):
                        continue
                    usage_by_tenant.setdefault(tid, {})[month] = used_i
                c.execute("DELETE FROM usage WHERE month < strftime('%Y-%m','now','-13 months')")
                for tid, plan, kh in c.execute("SELECT tenant_id, plan, key_hash FROM tenants"):
                    if plan in PLANS and kh:
                        t = Tenant(tid, plan, kh)
                        t.usage = dict(usage_by_tenant.get(tid, {}))
                        self._by_hash[kh] = t
            self._chmod_db_files()

    def _chmod_db_files(self):
        if not self._db_path:
            return
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(self._db_path + suffix, 0o600)
            except OSError:
                pass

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

    @staticmethod
    def _validate_tenant_id(tenant_id: str) -> str:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        tenant_id = tenant_id.strip()
        if len(tenant_id) > 128:
            raise ValueError("tenant_id too long")
        return tenant_id

    @staticmethod
    def _validate_key_hash(key_hash: str) -> str:
        if (not isinstance(key_hash, str) or len(key_hash) != 64
                or any(ch not in "0123456789abcdef" for ch in key_hash.lower())):
            raise ValueError("key_hash must be a SHA-256 hex digest")
        return key_hash.lower()

    def _persist_tenant_locked(self, t: Tenant):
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
                c.execute("INSERT OR REPLACE INTO tenants VALUES (?,?,?)",
                          (t.tenant_id, t.plan, t.key_hash))
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise

    def _load_usage_locked(self, tenant_id: str) -> Dict[str, int]:
        if not self._db_path:
            return {}
        with self._conn() as c:
            return {month: max(0, int(used)) for month, used in c.execute(
                "SELECT month, used FROM usage WHERE tenant_id=?", (tenant_id,))}

    def revoke(self, tenant_id: str) -> bool:
        tenant_id = self._validate_tenant_id(tenant_id)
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

    def create(self, tenant_id: str, plan: str = "free") -> Tuple[Tenant, str]:
        """Returns (tenant, raw_key). Raw key shown once, never stored/logged."""
        if plan not in PLANS:
            raise ValueError(f"unknown plan {plan}")
        tenant_id = self._validate_tenant_id(tenant_id)
        if tenant_id.lower() in ('legacy', 'admin', 'system', 'root'):
            raise ValueError('reserved tenant_id')  # R5: legacy=管理员保留名
        raw = "fw_" + secrets.token_urlsafe(32)
        t = Tenant(tenant_id, plan, hash_key(raw))
        with self._lock:
            # Re-creating rotates key but must NOT reset metered usage
            # (else restart/rotation refills quota). Prefer DB usage so a
            # second worker cannot resurrect a stale in-memory count.
            t.usage = self._load_usage_locked(tenant_id)
            for h, x in list(self._by_hash.items()):
                if x.tenant_id == tenant_id:
                    if not t.usage:
                        t.usage = dict(x.usage)
                    del self._by_hash[h]
            self._persist_tenant_locked(t)
            self._by_hash[t.key_hash] = t
        return t, raw

    def register_hash(self, tenant_id: str, plan: str, key_hash: str,
                      allow_reserved: bool = False) -> Tenant:
        if plan not in PLANS:
            raise ValueError(f"unknown plan {plan}")
        tenant_id = self._validate_tenant_id(tenant_id)
        if not allow_reserved and tenant_id.lower() in ('legacy', 'admin', 'system', 'root'):
            raise ValueError('reserved tenant_id')  # R6: 与 create 一致, 内部 legacy 显式放行
        key_hash = self._validate_key_hash(key_hash)
        t = Tenant(tenant_id, plan, key_hash)
        with self._lock:
            owner = self._by_hash.get(key_hash)
            if owner is not None and owner.tenant_id != tenant_id:
                raise ValueError("key_hash already belongs to another tenant")
            t.usage = self._load_usage_locked(tenant_id)
            for h, x in list(self._by_hash.items()):
                if x.tenant_id == tenant_id:
                    if not t.usage:
                        t.usage = dict(x.usage)
                    del self._by_hash[h]
            self._persist_tenant_locked(t)
            self._by_hash[key_hash] = t
        return t

    def authenticate(self, raw_key: Optional[str]) -> Optional[Tenant]:
        if not raw_key or not isinstance(raw_key, str):
            return None
        kh = hash_key(raw_key)
        if self._db_path:
            # DB lookup makes revocation/rotation by another worker visible
            # instead of trusting a stale in-memory snapshot forever.
            with self._conn() as c:
                row = c.execute(
                    "SELECT tenant_id, plan FROM tenants WHERE key_hash=?", (kh,)
                ).fetchone()
            if row is None or row[1] not in PLANS:
                with self._lock:
                    self._by_hash.pop(kh, None)
                return None
            with self._lock:
                t = self._by_hash.get(kh)
                if t is None or t.tenant_id != row[0]:
                    t = Tenant(row[0], row[1], kh)
                    self._by_hash[kh] = t
                else:
                    t.plan = row[1]
                return t
        with self._lock:
            return self._by_hash.get(kh)

    def _usage_info(self, tenant: Tenant, month: str, used: int) -> Dict:
        quota = PLANS[tenant.plan]["monthly_requests"]
        return {"tenant": tenant.tenant_id, "plan": tenant.plan,
                "month": month, "used": used, "quota": quota}

    def check_quota(self, tenant: Tenant, now: Optional[datetime] = None) -> Tuple[bool, Dict]:
        month = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
        quota = PLANS[tenant.plan]["monthly_requests"]
        if self._db_path:
            with self._conn() as c:
                row = c.execute(
                    "SELECT used FROM usage WHERE tenant_id=? AND month=?",
                    (tenant.tenant_id, month)).fetchone()
            used = max(0, int(row[0] or 0)) if row and str(row[0]).lstrip('-').isdigit() else 0
            with self._lock:
                tenant.usage[month] = used
        else:
            with self._lock:
                used = tenant.usage.get(month, 0)
        return used < quota, self._usage_info(tenant, month, used)

    def meter(self, tenant: Tenant, now: Optional[datetime] = None) -> Tuple[bool, Dict]:
        """Count one request; (allowed, usage_info). Quota exceeded -> not counted.

        With SQLite, BEGIN IMMEDIATE serializes workers and the count is
        read from DB inside the transaction: a stale worker can no longer
        overwrite another worker's usage and refill quota.
        """
        month = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
        quota = PLANS[tenant.plan]["monthly_requests"]
        with self._lock:
            if self._db_path:
                with self._conn() as c:
                    c.execute("BEGIN IMMEDIATE")
                    try:
                        if c.execute("SELECT 1 FROM tenants WHERE tenant_id=? AND key_hash=?",(tenant.tenant_id,tenant.key_hash)).fetchone() is None:
                            c.execute("COMMIT"); return False, self._usage_info(tenant, month, 0)
                        row = c.execute(
                            "SELECT used FROM usage WHERE tenant_id=? AND month=?",
                            (tenant.tenant_id, month)).fetchone()
                        used = max(0, int(row[0] or 0)) if row and str(row[0]).lstrip('-').isdigit() else 0
                        if used >= quota:
                            c.execute("COMMIT")
                            tenant.usage[month] = used
                            return False, self._usage_info(tenant, month, used)
                        c.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?)",
                                  (tenant.tenant_id, month, used + 1))
                        c.execute("COMMIT")
                    except Exception:
                        try:
                            c.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
                tenant.usage[month] = used + 1
                return True, self._usage_info(tenant, month, used + 1)
            # R6: 内存模式也验身份, 撤销后/伪造 Tenant 不放行
            if self._by_hash.get(tenant.key_hash) is not tenant:
                return False, self._usage_info(tenant, month, 0)
            used = tenant.usage.get(month, 0)
            if used >= quota:
                return False, self._usage_info(tenant, month, used)
            tenant.usage[month] = used + 1
            return True, self._usage_info(tenant, month, used + 1)

    def refund(self, tenant: Tenant, now: Optional[datetime] = None, month: Optional[str] = None) -> None:
        """Undo one meter(); pass reservation month to avoid cross-month misposting."""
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
                        used = max(0, int(row[0] or 0)) if row and str(row[0]).lstrip('-').isdigit() else 0
                        new_used = max(0, used - 1)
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
            if self._by_hash.get(tenant.key_hash) is not tenant:
                return  # R6: 身份不符不退款
            used = tenant.usage.get(month, 0)
            if used > 0:
                tenant.usage[month] = used - 1
