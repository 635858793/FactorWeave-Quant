"""带TTL的负缓存:一次失败不得整会话毒化标的。

下层普遍把异常吞成空结果, 上层无法区分真空与失败,
故默认TTL短(60s); 只有调用方确证真空时才可显式长缓存。
"""
import threading
import time
import math


class NegativeCache:
    def __init__(self, default_ttl: float = 60.0, max_entries: int = 5000):
        self._expiry = {}
        self._reasons = {}
        # default_ttl超86400钳到上限:此前add静默拒绝致永不缓存
        self.default_ttl = min(float(default_ttl), 86400.0) if isinstance(default_ttl,(int,float)) and not isinstance(default_ttl,bool) and math.isfinite(default_ttl) and default_ttl>0 else 60.0
        # 域校验封顶:无上限 max_entries 可被塞爆内存
        self.max_entries = min(max_entries, 50000) if isinstance(max_entries,int) and not isinstance(max_entries,bool) and max_entries>0 else 5000
        self._lock = threading.Lock()

    def add(self, key, ttl: float = None, reason: str = "empty_or_error"):
        _ttl=self.default_ttl if ttl is None else ttl
        if isinstance(_ttl,bool) or not isinstance(_ttl,(int,float)) or not math.isfinite(_ttl) or _ttl<=0 or _ttl>86400: return  # 上限防溢出inf永不过期
        with self._lock:
            if key not in self._expiry and len(self._expiry) >= self.max_entries:
                now = time.monotonic()
                for k in [k for k, exp in self._expiry.items() if exp <= now]:
                    del self._expiry[k]; self._reasons.pop(k, None)
                while len(self._expiry) >= self.max_entries:
                    oldest = min(self._expiry, key=self._expiry.get)
                    del self._expiry[oldest]; self._reasons.pop(oldest, None)
            self._expiry[key] = time.monotonic() + _ttl
            self._reasons[key] = reason

    def reason(self, key):
        return self._reasons.get(key) if key in self else None

    def __contains__(self, key) -> bool:
        with self._lock:
            exp = self._expiry.get(key)
            if exp is None:
                return False
            if time.monotonic() >= exp:
                del self._expiry[key]; self._reasons.pop(key, None)
                return False
            return True

    def discard(self, key):
        with self._lock:
            self._expiry.pop(key, None); self._reasons.pop(key, None)
            # 前缀连带删除仅限非空字符串键:discard(1)不得删'1|evil'
            if isinstance(key, str) and key:
                for k in [k for k in self._expiry if isinstance(k, str)
                          and k.startswith(f"{key}|")]:
                    del self._expiry[k]; self._reasons.pop(k, None)

    def clear(self):
        with self._lock:
            self._expiry.clear(); self._reasons.clear()

    def __len__(self):
        return len([k for k in list(self._expiry) if k in self])
