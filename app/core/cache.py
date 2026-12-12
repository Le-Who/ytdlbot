from collections import Counter

from cachetools import Cache, TTLCache


class FileTTLCache(TTLCache):
    def __init__(self, *args, on_eviction=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.on_eviction = on_eviction
        self._owners: Counter[str] = Counter()
        self._deferred_evictions = None

    def pop(self, key, default=None):
        return super().pop(key, default)

    def __setitem__(self, key, value):
        self._deferred_evictions = []
        try:
            with self.timer:
                missing = object()
                previous = self.get(key, missing)
                super().__setitem__(key, value)
                self._owners[value] += 1
                if previous is not missing:
                    self._deferred_evictions.append(previous)
        finally:
            removed = self._deferred_evictions
            self._deferred_evictions = None
            self._notify_removed(removed)

    def __delitem__(self, key):
        value = Cache.__getitem__(self, key)
        try:
            super().__delitem__(key)
        finally:
            self._notify_removed([value])

    def _notify_removed(self, values):
        if self._deferred_evictions is not None:
            self._deferred_evictions.extend(values)
            return
        removed = []
        for value in values:
            self._owners[value] -= 1
            if not self._owners[value]:
                del self._owners[value]
                removed.append(value)
        for value in removed:
            if self.on_eviction and value not in self._owners:
                self.on_eviction(value)

    def expire(self, time=None):
        expired = super().expire(time)
        if expired:
            self._notify_removed([value for _, value in expired])
        return expired

    def clear(self):
        values = list(self._owners.elements())
        super().clear()
        self._notify_removed(values)
