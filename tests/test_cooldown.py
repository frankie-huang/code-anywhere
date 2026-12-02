"""CooldownStore 单元测试（冷却组件从 ws_registry 拆分的回归网）

钉住三方法语义：acquire 的原子占位（HTTP 挑战入口，无 pending 容量
兜底）、check/set 分离（WS 路径，发送成功才占位）、冷却过期放行。
时间经 mock 注入，不真实等待。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from services.cooldown import CooldownStore  # noqa: E402


class TestCooldownStore(unittest.TestCase):

    def setUp(self):
        self.store = CooldownStore()

    def test_acquire_is_atomic_check_and_set(self):
        """acquire 首次成功并占位，冷却期内再次 acquire 被拒"""
        with mock.patch('services.cooldown.time.time',
                        return_value=1000.0):
            self.assertTrue(self.store.acquire('o1'))
            self.assertFalse(self.store.acquire('o1'))
        with mock.patch('services.cooldown.time.time',
                        return_value=1000.0 + 59.9):
            self.assertFalse(self.store.acquire('o1'))

    def test_acquire_allows_after_cooldown_expires(self):
        """冷却过期后放行"""
        with mock.patch('services.cooldown.time.time',
                        return_value=1000.0):
            self.store.acquire('o1')
        with mock.patch('services.cooldown.time.time',
                        return_value=1000.0 + 60.0):
            self.assertTrue(self.store.acquire('o1'))

    def test_check_set_separate_semantics(self):
        """check 仅检查不占位：check 通过后可重复 check；set 后进入冷却"""
        with mock.patch('services.cooldown.time.time',
                        return_value=1000.0):
            self.assertTrue(self.store.check('o1'))
            self.assertTrue(self.store.check('o1'))   # 未占位
            self.store.set('o1')
            self.assertFalse(self.store.check('o1'))

    def test_owners_are_isolated(self):
        """owner 维度独立冷却"""
        with mock.patch('services.cooldown.time.time',
                        return_value=1000.0):
            self.store.acquire('o1')
            self.assertTrue(self.store.check('o2'))

    def test_expired_entries_evicted_on_write(self):
        """写入时惰性清理过期记录（防 dict 无限增长，行为等价于原
        ws_registry 清理顺带段）"""
        with mock.patch('services.cooldown.time.time',
                        return_value=1000.0):
            self.store.set('stale')
        with mock.patch('services.cooldown.time.time',
                        return_value=2000.0):
            self.store.set('fresh')
        self.assertNotIn('stale', self.store._cooldown)
        self.assertIn('fresh', self.store._cooldown)


if __name__ == '__main__':
    unittest.main()
