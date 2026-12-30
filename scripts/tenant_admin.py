#!/usr/bin/env python3
"""P9 租户管理 CLI: create|rotate|revoke|list。

读 FACTOR_TENANT_DB(与 api_server 同一库);raw key 只打印一次,
不落盘不记日志。零新增公网攻击面;HTTP admin 面待主人决策。
用法: FACTOR_TENANT_DB=data/tenants.db python scripts/tenant_admin.py create acme starter
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.api_tenancy import TenantStore  # noqa: E402


def main(argv):
    if len(argv) < 2 or argv[1] not in ("create", "rotate", "revoke", "list"):
        print(__doc__)
        return 2
    db = os.environ.get("FACTOR_TENANT_DB", "data/tenants.sqlite")
    store = TenantStore(db_path=db)
    cmd = argv[1]
    try:
        if cmd == "create":
            t, raw = store.create_if_absent(argv[2], argv[3] if len(argv) > 3 else "free")
            print(f"created {t.tenant_id} plan={t.plan}")
            print(f"raw_key(只显示一次): {raw}")
        elif cmd == "rotate":
            t, raw = store.rotate(argv[2])
            print(f"rotated {t.tenant_id} plan={t.plan} (用量保留)")
            print(f"raw_key(只显示一次): {raw}")
        elif cmd == "revoke":
            print("revoked" if store.revoke(argv[2]) else "not found")
        else:
            for row in store.list_tenants():
                print(row)
    except (ValueError, IndexError) as e:
        print(f"error: {e}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
