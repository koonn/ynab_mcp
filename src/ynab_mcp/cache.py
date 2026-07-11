import time
from typing import Any


class TTLCache:
    """プロセス内メモリのシンプルなTTLキャッシュ。永続化しない。"""

    def __init__(self, default_ttl: int = 300):
        self._default_ttl = default_ttl
        self._store: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            del self._store[key]
            return None
        return value

    def set(self, key: Any, value: Any, ttl: int | None = None) -> None:
        expires_at = time.monotonic() + (ttl if ttl is not None else self._default_ttl)
        self._store[key] = (expires_at, value)

    def clear(self) -> None:
        self._store.clear()
