"""set-last-message-id 的锚点更新与终端建档测试

终端会话的记录由首次出站的锚点写入时创建（建档无身份——身份由
set-meta 上报经 create_placeholder 补写，见 test_set_meta_merge_create）。
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from stores.session_chat_store import SessionChatStore  # noqa: E402


class TestSetLastMessageIdRegistration(unittest.TestCase):
    """/cb/session/set-last-message-id：无档建档 / 已存在更新锚点"""

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp()
        cls._old_instance = SessionChatStore._instance
        SessionChatStore._instance = None
        SessionChatStore.initialize(cls._tmpdir)
        cls.store = SessionChatStore.get_instance()

    @classmethod
    def tearDownClass(cls):
        SessionChatStore._instance = cls._old_instance
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        for sid in ('sid-new', 'sid-exist'):
            self.store.delete(sid)

    def test_creates_when_absent(self):
        """无档建档：只写锚点，不写身份字段"""
        self.assertTrue(self.store.set_last_message_id('sid-new', 'msg-1'))
        item = self.store.get_session('sid-new')
        self.assertEqual(item['last_message_id'], 'msg-1')
        self.assertNotIn('project_dir', item)
        self.assertNotIn('agent_type', item)

    def test_existing_updates_anchor_only(self):
        """已存在记录：只更新锚点，其他字段不动"""
        self.store.save('sid-exist', 'oc_1', project_dir='/old/dir',
                        agent_type='codex')
        self.assertTrue(self.store.set_last_message_id('sid-exist', 'msg-2'))
        item = self.store.get_session('sid-exist')
        self.assertEqual(item['last_message_id'], 'msg-2')
        self.assertEqual(item['project_dir'], '/old/dir')
        self.assertEqual(item['agent_type'], 'codex')

    # ---- 端点层 ----

    def _call(self, data):
        from handlers.callback import handle_set_last_message_id
        with mock.patch('handlers.callback.check_global_auth_token',
                        return_value=True):
            return handle_set_last_message_id(data, {})

    def test_endpoint_sets_anchor(self):
        """端点双参更新锚点（网关发送链路调用形态）"""
        self.store.save('sid-exist', 'oc_1')
        status, body = self._call({'session_id': 'sid-exist',
                                   'message_id': 'msg-9'})
        self.assertEqual(status, 200)
        self.assertTrue(body['success'])
        self.assertEqual(
            self.store.get_session('sid-exist').get('last_message_id'),
            'msg-9')


if __name__ == '__main__':
    unittest.main()
