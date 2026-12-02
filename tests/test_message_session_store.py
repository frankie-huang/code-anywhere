"""MessageSessionStore 扩展测试（3.2a）

钉住两个面：飞书三参调用的落盘形状不变（零行为变化）；微信扩展字段
（request_id/type）与问卷题目读写、过期路径与消息锚点一致。
"""

import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from stores.message_session_store import MessageSessionStore  # noqa: E402


class TestSaveShapes(unittest.TestCase):
    """落盘形状：飞书不变 / 微信扩展"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_feishu_call_keeps_legacy_shape(self):
        """飞书三参调用 → 落盘仅 session/project/created_at（零行为变化）"""
        self.assertTrue(self.store.save('om_x', 'sess', '/p'))
        data = self.store._load()['om_x']
        self.assertEqual(sorted(data.keys()), ['created_at', 'project_dir', 'session_id'])

    def test_wechat_call_persists_optional_fields(self):
        """带 request_id/type → 非空才落盘（可选字段不产生空值键）"""
        self.assertTrue(self.store.save('own:7501', 'sess', '/p',
                                       request_id='req-1', record_type='permission'))
        data = self.store._load()['own:7501']
        self.assertEqual(data['request_id'], 'req-1')
        self.assertEqual(data['type'], 'permission')

    def test_empty_optional_fields_not_persisted(self):
        """可选参传空串 → 形状与飞书调用一致（不落空键）"""
        self.assertTrue(self.store.save('k', 'sess', '/p', request_id='', record_type=''))
        data = self.store._load()['k']
        self.assertNotIn('request_id', data)
        self.assertNotIn('type', data)


class TestQuestions(unittest.TestCase):
    """问卷题目读写与过期"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_questions_roundtrip(self):
        questions = [{'question': '选方案', 'options': [{'label': 'A'}]}]
        self.assertTrue(self.store.save_questions('own:questions:req-1', questions))
        self.assertEqual(self.store.get_questions('own:questions:req-1'), questions)

    def test_questions_missing_returns_none(self):
        self.assertIsNone(self.store.get_questions('own:questions:nobody'))

    def test_questions_record_carries_created_at(self):
        """题目记录必须含顶层 created_at——否则过期清理按 0 判过期"""
        self.store.save_questions('own:questions:req-1', [])
        data = self.store._load()['own:questions:req-1']
        self.assertIn('created_at', data)

    def test_questions_expired_removed_on_get(self):
        self.store.save_questions('own:questions:req-1', [])
        data = self.store._load()
        data['own:questions:req-1']['created_at'] = int(time.time()) - (8 * 24 * 3600)
        self.store._save(data)
        self.assertIsNone(self.store.get_questions('own:questions:req-1'))
        self.assertNotIn('own:questions:req-1', self.store._load())

    def test_anchor_and_questions_coexist(self):
        """锚点与题目同 store 互不干扰（D1：同存储同过期）"""
        self.store.save('own:7501', 'sess', '/p', request_id='req-1',
                       record_type='ask_question')
        self.store.save_questions('own:questions:req-1', [{'q': 1}])
        anchor = self.store.get('own:7501')
        self.assertEqual(anchor['request_id'], 'req-1')
        self.assertEqual(self.store.get_questions('own:questions:req-1'), [{'q': 1}])


class TestAnchorExpiry(unittest.TestCase):
    """锚点过期既有行为（顺带钉住，微信 7 天索引清理依赖它）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_expired_anchor_removed_on_get(self):
        self.store.save('own:7501', 'sess', '/p')
        data = self.store._load()
        data['own:7501']['created_at'] = int(time.time()) - (8 * 24 * 3600)
        self.store._save(data)
        self.assertIsNone(self.store.get('own:7501'))

    def test_cleanup_removes_expired_only(self):
        self.store.save('old', 'sess1', '/p')
        self.store.save('new', 'sess2', '/p')
        data = self.store._load()
        data['old']['created_at'] = int(time.time()) - (8 * 24 * 3600)
        self.store._save(data)
        removed = self.store.cleanup_expired()
        self.assertEqual(removed, 1)
        self.assertIsNone(self.store.get('old'))
        self.assertEqual(self.store.get('new')['session_id'], 'sess2')


if __name__ == '__main__':
    unittest.main()
