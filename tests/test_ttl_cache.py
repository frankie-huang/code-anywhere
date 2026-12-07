"""TTLCache 单元测试：基础读写 / 过期 / FIFO 上限 / add 原子判重 / 按条目 TTL

过期相关用例统一 mock time.time 推进时钟，不依赖真实等待。
"""

import os
import sys
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from utils.ttl_cache import TTLCache  # noqa: E402


class TestGetPut(unittest.TestCase):

    def test_miss_returns_none(self):
        cache = TTLCache(ttl=60, max_size=10)
        self.assertIsNone(cache.get('missing'))

    def test_put_then_get(self):
        cache = TTLCache(ttl=60, max_size=10)
        cache.put('k', 'v')
        self.assertEqual(cache.get('k'), 'v')

    def test_put_overwrites(self):
        cache = TTLCache(ttl=60, max_size=10)
        cache.put('k', 'first')
        cache.put('k', 'second')
        self.assertEqual(cache.get('k'), 'second')

    def test_pop_removes_and_returns(self):
        cache = TTLCache(ttl=60, max_size=10)
        cache.put('k', 'v')
        self.assertEqual(cache.pop('k'), 'v')
        self.assertIsNone(cache.get('k'))
        self.assertEqual(cache.pop('k', 'default'), 'default')

    def test_clear(self):
        cache = TTLCache(ttl=60, max_size=10)
        cache.put('k', 'v')
        cache.clear()
        self.assertEqual(len(cache), 0)

    def test_default_ttl_property(self):
        cache = TTLCache(ttl=60, max_size=10)
        self.assertEqual(cache.ttl, 60)


class TestExpiry(unittest.TestCase):

    def test_expires_after_default_ttl(self):
        """默认 TTL：到期即 miss（边界含等号）"""
        cache = TTLCache(ttl=60, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.put('k', 'v')
            clock.return_value = 1059.9
            self.assertEqual(cache.get('k'), 'v')
            clock.return_value = 1060.0
            self.assertIsNone(cache.get('k'))

    def test_expired_entry_removed_on_read(self):
        """过期条目在被读到时就地删除，不占容量"""
        cache = TTLCache(ttl=60, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.put('k', 'v')
            clock.return_value = 1061.0
            cache.get('k')
        self.assertEqual(len(cache), 0)

    def test_non_strict_mode_returns_expired(self):
        """strict_read=False：过期也返回命中，且命中路径不读时钟（短路）"""
        cache = TTLCache(ttl=60, max_size=10, strict_read=False)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.put('k', 'v')
            clock.return_value = 2000.0
            clock.reset_mock()
            self.assertEqual(cache.get('k'), 'v')
        clock.assert_not_called()

    def test_zero_default_ttl_expires_immediately(self):
        """默认 ttl=0：严格模式下写入即过期——get 为 miss、同键 add 可再次成功"""
        cache = TTLCache(ttl=0, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0):
            self.assertTrue(cache.add('k', 'first'))
            self.assertIsNone(cache.get('k'))
            self.assertTrue(cache.add('k', 'second'))

    def test_zero_explicit_ttl_expires_immediately(self):
        """显式 ttl=0（非 None）：同样写入即过期，不被当成"用默认值" """
        cache = TTLCache(ttl=3600, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0):
            cache.put('k', 'v', ttl=0)
            self.assertIsNone(cache.get('k'))

    def test_put_refreshes_expiry_on_overwrite(self):
        """覆盖写重新计算过期时间"""
        cache = TTLCache(ttl=60, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.put('k', 'first')
            clock.return_value = 1030.0
            cache.put('k', 'second')          # 新过期时间 1090
            clock.return_value = 1061.0      # 原过期时间已过
            self.assertEqual(cache.get('k'), 'second')


class TestPerEntryTtl(unittest.TestCase):
    """put / add 可按条目指定 TTL，不传用默认值"""

    def test_put_with_longer_ttl_outlives_default_but_expires(self):
        """长 TTL：活过默认期限，但在自己的期限（1000 + 3600）到期"""
        cache = TTLCache(ttl=60, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.put('short', 1)
            cache.put('long', 2, ttl=3600)
            clock.return_value = 1061.0
            self.assertIsNone(cache.get('short'))
            self.assertEqual(cache.get('long'), 2)
            clock.return_value = 4600.0
            self.assertIsNone(cache.get('long'))

    def test_put_with_shorter_ttl_hits_before_expiry(self):
        """短 TTL：到期前（1000 + 60 之前）仍命中，到期后 miss"""
        cache = TTLCache(ttl=3600, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.put('long', 1)
            cache.put('short', 2, ttl=60)
            clock.return_value = 1059.0
            self.assertEqual(cache.get('short'), 2)
            clock.return_value = 1061.0
            self.assertEqual(cache.get('long'), 1)
            self.assertIsNone(cache.get('short'))

    def test_overwrite_can_change_ttl(self):
        """覆盖写时传入新 ttl，按新值重算"""
        cache = TTLCache(ttl=3600, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.put('k', 1)
            clock.return_value = 1100.0
            cache.put('k', 2, ttl=60)         # 过期时间 1160
            clock.return_value = 1161.0
            self.assertIsNone(cache.get('k'))

    def test_overwrite_without_ttl_falls_back_to_default(self):
        """覆盖写不传 ttl 回到默认值，不沿用旧条目的 ttl"""
        cache = TTLCache(ttl=60, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.put('k', 1, ttl=3600)
            cache.put('k', 2)                 # 回到默认 60
            clock.return_value = 1061.0
            self.assertIsNone(cache.get('k'))

    def test_add_with_ttl(self):
        cache = TTLCache(ttl=60, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            self.assertTrue(cache.add('k', 1, ttl=3600))
            clock.return_value = 1061.0
            # 未过期：add 拒绝
            self.assertFalse(cache.add('k', 2))

    def test_add_expired_with_custom_ttl_then_readd_with_default(self):
        """按短 ttl 写入 → 过期 → 重新 add 不传 ttl 用默认值"""
        cache = TTLCache(ttl=3600, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.add('k', 1, ttl=60)
            clock.return_value = 1061.0
            self.assertTrue(cache.add('k', 2))    # 过期视为不存在，默认 3600
            clock.return_value = 4000.0
            self.assertEqual(cache.get('k'), 2)


class TestMaxSize(unittest.TestCase):

    def test_evicts_oldest_by_insertion_order(self):
        cache = TTLCache(ttl=60, max_size=2)
        cache.put('a', 1)
        cache.put('b', 2)
        cache.put('c', 3)
        self.assertEqual(len(cache), 2)
        self.assertIsNone(cache.get('a'))
        self.assertEqual(cache.get('b'), 2)
        self.assertEqual(cache.get('c'), 3)

    def test_overwrite_moves_to_end(self):
        """覆盖写移到队尾：淘汰时它排在后面"""
        cache = TTLCache(ttl=60, max_size=2)
        cache.put('a', 1)
        cache.put('b', 2)
        cache.put('a', 10)          # a 移到队尾
        cache.put('c', 3)           # 淘汰队首 b
        self.assertEqual(cache.get('a'), 10)
        self.assertIsNone(cache.get('b'))
        self.assertEqual(cache.get('c'), 3)

    def test_eviction_ignores_per_entry_ttl(self):
        """淘汰只看插入顺序，与各条目 TTL 无关"""
        cache = TTLCache(ttl=60, max_size=2)
        cache.put('a', 1, ttl=3600)
        cache.put('b', 2)
        cache.put('c', 3)
        # a 虽然存活时间最长，但是最早插入，照样被淘汰
        self.assertIsNone(cache.get('a'))


class TestAdd(unittest.TestCase):

    def test_add_new_key_returns_true(self):
        cache = TTLCache(ttl=60, max_size=10)
        self.assertTrue(cache.add('k', 1))
        self.assertEqual(cache.get('k'), 1)

    def test_add_existing_key_returns_false_and_keeps_value(self):
        cache = TTLCache(ttl=60, max_size=10)
        cache.add('k', 'first')
        self.assertFalse(cache.add('k', 'second'))
        self.assertEqual(cache.get('k'), 'first')

    def test_add_expired_key_returns_true(self):
        """已过期条目视为不存在：add 返回 True 并用新值覆盖"""
        cache = TTLCache(ttl=60, max_size=10)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.add('k', 'old')
            clock.return_value = 1061.0
            self.assertTrue(cache.add('k', 'new'))
            self.assertEqual(cache.get('k'), 'new')

    def test_add_non_strict_mode_treats_expired_as_existing(self):
        """strict_read=False：过期条目仍算存在，add 返回 False"""
        cache = TTLCache(ttl=60, max_size=10, strict_read=False)
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            cache.add('k', 'old')
            clock.return_value = 2000.0
            self.assertFalse(cache.add('k', 'new'))
            self.assertEqual(cache.get('k'), 'old')

    def test_add_respects_max_size(self):
        cache = TTLCache(ttl=60, max_size=2)
        cache.add('a', 1)
        cache.add('b', 2)
        cache.add('c', 3)
        self.assertEqual(len(cache), 2)
        self.assertIsNone(cache.get('a'))
        self.assertEqual(cache.get('b'), 2)
        self.assertEqual(cache.get('c'), 3)

    def test_add_concurrent_same_key_only_one_wins(self):
        """并发 add 同一键：有且只有一份返回 True（判重与写入原子）"""
        cache = TTLCache(ttl=60, max_size=10)
        results = []
        barrier = threading.Barrier(16)

        def worker():
            barrier.wait()
            results.append(cache.add('race', 1))

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 15)


if __name__ == '__main__':
    unittest.main()
