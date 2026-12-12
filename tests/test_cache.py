"""Tests for app.core.cache — FileTTLCache eviction callbacks."""

import unittest

from app.core.cache import FileTTLCache


class TestFileTTLCache(unittest.TestCase):
    """Test eviction callback behavior in FileTTLCache."""

    def test_popitem_triggers_eviction(self):
        """popitem calls on_eviction with the evicted value."""
        evicted = []
        cache = FileTTLCache(maxsize=2, ttl=60, on_eviction=evicted.append)
        cache["a"] = "val_a"
        cache["b"] = "val_b"
        cache["c"] = "val_c"

        self.assertEqual(evicted, ["val_a"])

    def test_pop_triggers_eviction(self):
        """pop calls on_eviction when key exists."""
        evicted = []
        cache = FileTTLCache(maxsize=10, ttl=60, on_eviction=evicted.append)
        cache["key"] = "value"

        result = cache.pop("key")
        self.assertEqual(result, "value")
        self.assertEqual(evicted, ["value"])

    def test_pop_missing_key_no_eviction(self):
        """pop with missing key does NOT call on_eviction."""
        evicted = []
        cache = FileTTLCache(maxsize=10, ttl=60, on_eviction=evicted.append)

        result = cache.pop("missing", "default")
        self.assertEqual(result, "default")
        self.assertEqual(evicted, [])

    def test_clear_triggers_eviction_for_all(self):
        """clear calls on_eviction once for each removed item."""
        evicted = []
        cache = FileTTLCache(maxsize=10, ttl=60, on_eviction=evicted.append)
        cache["a"] = "val_a"
        cache["b"] = "val_b"
        cache["c"] = "val_c"

        cache.clear()
        self.assertEqual(evicted, ["val_a", "val_b", "val_c"])

    def test_expiry_calls_eviction_once_with_fake_clock(self):
        now = [0.0]
        evicted = []
        cache = FileTTLCache(
            maxsize=2, ttl=10, timer=lambda: now[0], on_eviction=evicted.append
        )
        cache["a"] = "A"
        now[0] = 5
        cache["b"] = "B"
        now[0] = 10
        self.assertEqual(cache.expire(), [("a", "A")])
        self.assertEqual(evicted, ["A"])
        self.assertEqual(cache.expire(), [])
        self.assertEqual(cache["b"], "B")
        now[0] = 15
        cache.clear()
        self.assertEqual(evicted, ["A", "B"])
        self.assertEqual(len(cache), 0)

    def test_no_eviction_callback(self):
        """When on_eviction is None, operations still work."""
        cache = FileTTLCache(maxsize=2, ttl=60)
        cache["a"] = "val_a"
        cache["b"] = "val_b"
        cache["c"] = "val_c"
        cache.pop("b")
        cache.clear()

    def test_replacing_cached_file_releases_only_the_previous_file(self):
        evicted = []
        cache = FileTTLCache(maxsize=2, ttl=60, on_eviction=evicted.append)
        cache["source"] = "old.mp4"
        cache["source"] = "new.mp4"
        self.assertEqual(evicted, ["old.mp4"])
        self.assertEqual(cache["source"], "new.mp4")
        cache["source"] = "new.mp4"
        self.assertEqual(evicted, ["old.mp4"])

    def test_deleting_a_shared_source_releases_it_after_last_cache_owner(self):
        evicted = []
        cache = FileTTLCache(maxsize=2, ttl=60, on_eviction=evicted.append)
        cache["first"] = "shared.mp4"
        cache["second"] = "shared.mp4"
        del cache["first"]
        self.assertEqual(evicted, [])
        del cache["second"]
        self.assertEqual(evicted, ["shared.mp4"])

    def test_inserting_alias_at_capacity_transfers_file_ownership(self):
        evicted = []
        cache = FileTTLCache(maxsize=1, ttl=60, on_eviction=evicted.append)
        cache["first"] = "shared.mp4"
        cache["second"] = "shared.mp4"
        self.assertEqual(evicted, [])
        self.assertEqual(cache["second"], "shared.mp4")
        cache.clear()
        self.assertEqual(evicted, ["shared.mp4"])

    def test_cleanup_does_not_change_which_file_was_least_recently_used(self):
        evicted = []
        cache = FileTTLCache(maxsize=3, ttl=60, on_eviction=evicted.append)
        cache.update(a="a.mp4", b="b.mp4", c="c.mp4")
        self.assertEqual(cache["a"], "a.mp4")
        cache["d"] = "d.mp4"
        cache["e"] = "e.mp4"
        self.assertEqual(evicted, ["b.mp4", "c.mp4"])
        self.assertEqual(cache["a"], "a.mp4")

    def test_expired_alias_deleted_before_expire_is_released_once(self):
        now = [0]
        evicted = []
        cache = FileTTLCache(2, 1, timer=lambda: now[0], on_eviction=evicted.append)
        cache["first"] = cache["second"] = "shared.mp4"
        now[0] = 1
        with self.assertRaises(KeyError):
            del cache["first"]
        cache.expire()
        self.assertEqual(evicted, ["shared.mp4"])


if __name__ == "__main__":
    unittest.main()
