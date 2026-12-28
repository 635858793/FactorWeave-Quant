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
                for tid, plan, kh in c.execute("SELECT tenant_id, plan, key_hash FROM tenants"):
                    if plan in PLANS:
                        self._by_hash[kh] = Tenant(tid, plan, kh)
                for tid, month, used in c.execute("SELECT tenant_id, month, used FROM usage"):
                    for t in self._by_hash.values():
                        if t.tenant_id == tid:
                            t.usage[month] = used

    def _conn(self):
        return sqlite3.connect(self._db_path)

    def _persist_tenant(self, t: Tenant):
        if self._db_path:
            with self._conn() as c:
                c.execute("INSERT OR REPLACE INTO tenants VALUES (?,?,?)",
                          (t.tenant_id, t.plan, t.key_hash))

    def revoke(self, tenant_id: str) -> bool:
        with self._lock:
            gone = [h for h, t in self._by_hash.items() if t.tenant_id == tenant_id]
            for h in gone:
                del self._by_hash[h]
        if gone and self._db_path:
            with self._conn() as c:
                c.execute("DELETE FROM tenants WHERE tenant_id=?", (tenant_id,))
        return bool(gone)

    def create(self, tenant_id: str, plan: str = "free") -> Tuple[Tenant, str]:
        """Returns (tenant, raw_key). Raw key shown once, never stored/logged."""
        if plan not in PLANS:
            raise ValueError(f"unknown plan {plan}")
        raw = "fw_" + secrets.token_urlsafe(32)
        t = Tenant(tenant_id, plan, hash_key(raw))
        with self._lock:
            self._by_hash[t.key_hash] = t
        self._persist_tenant(t)
        return t, raw

    def register_hash(self, tenant_id: str, plan: str, key_hash: str) -> Tenant:
        if plan not in PLANS:
            raise ValueError(f"unknown plan {plan}")
        t = Tenant(tenant_id, plan, key_hash)
        with self._lock:
            self._by_hash[key_hash] = t
        self._persist_tenant(t)
        return t

    def authenticate(self, raw_key: Optional[str]) -> Optional[Tenant]:
        if not raw_key:
            return None
        return self._by_hash.get(hash_key(raw_key))

    def check_quota(self, tenant: Tenant, now: Optional[datetime] = None) -> Tuple[bool, Dict]:
        month = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
        quota = PLANS[tenant.plan]["monthly_requests"]
        used = tenant.usage.get(month, 0)
        return used < quota, {"tenant": tenant.tenant_id, "plan": tenant.plan,
                              "month": month, "used": used, "quota": quota}

    def meter(self, tenant: Tenant, now: Optional[datetime] = None) -> Tuple[bool, Dict]:
        """Count one request; (allowed, usage_info). Quota exceeded -> not counted."""
        month = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
        quota = PLANS[tenant.plan]["monthly_requests"]
        with self._lock:
            used = tenant.usage.get(month, 0)
            if used >= quota:
                return False, {"tenant": tenant.tenant_id, "plan": tenant.plan,
                               "month": month, "used": used, "quota": quota}
            tenant.usage[month] = used + 1
            if self._db_path:
                with self._conn() as c:
                    c.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?)",
                              (tenant.tenant_id, month, used + 1))
            return True, {"tenant": tenant.tenant_id, "plan": tenant.plan,
                          "month": month, "used": used + 1, "quota": quota}
