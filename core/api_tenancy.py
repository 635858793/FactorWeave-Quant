"""Tenant/quota/billing skeleton for hosted API (pure stdlib, no GUI).

Keys are stored only as SHA-256 hashes. Plans meter first, charge later:
free/starter/pro monthly request quotas; usage counters are in-process
(swap UsageStore for Neon/Redis in hosted deployment, interface stays).
"""
from __future__ import annotations

import hashlib
import secrets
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
    def __init__(self):
        self._by_hash: Dict[str, Tenant] = {}
        self._lock = threading.Lock()

    def create(self, tenant_id: str, plan: str = "free") -> Tuple[Tenant, str]:
        """Returns (tenant, raw_key). Raw key shown once, never stored/logged."""
        if plan not in PLANS:
            raise ValueError(f"unknown plan {plan}")
        raw = "fw_" + secrets.token_urlsafe(32)
        t = Tenant(tenant_id, plan, hash_key(raw))
        with self._lock:
            self._by_hash[t.key_hash] = t
        return t, raw

    def register_hash(self, tenant_id: str, plan: str, key_hash: str) -> Tenant:
        t = Tenant(tenant_id, plan, key_hash)
        with self._lock:
            self._by_hash[key_hash] = t
        return t

    def authenticate(self, raw_key: Optional[str]) -> Optional[Tenant]:
        if not raw_key:
            return None
        return self._by_hash.get(hash_key(raw_key))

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
            return True, {"tenant": tenant.tenant_id, "plan": tenant.plan,
                          "month": month, "used": used + 1, "quota": quota}
