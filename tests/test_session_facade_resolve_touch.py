"""resolve_from_message 命中 parent 映射时续期锚点的测试

钉住 SessionFacade.resolve_from_message 的访问时维护副作用：经
MessageSessionStore.get 定位，命中 PARENT 即续期被回复消息的锚点；锚点
已过期时视同不存在、不复活；无 parent_id 时不查锚点。使用真实
MessageSessionStore（临时目录），只以 spy 观察 get 的调用。
普通消息与 /reply /stop /mute 等命令共用该入口，不分别测。
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from platforms.models import IMEvent, IMEventKind  # noqa: E402
from services.session_facade import SessionFacade  # noqa: E402
from stores.message_session_store import MessageSessionStore  # noqa: E402

BINDING = {'_owner_id': 'owner', 'session_mode': 'thread'}
RouteSource = SessionFacade.RouteSource
DAY = 86400
EXPIRE = MessageSessionStore._expire_seconds   # 类默认阈值（30 天）
T0 = 1_700_000_000.0


class TestResolveTouchesAnchor(unittest.TestCase):
    """命中 parent 映射 → 续期该锚点"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)
        patched = mock.patch(
            'stores.message_session_store.MessageSessionStore.get_instance',
            return_value=self.store)
        patched.start()
        self.addCleanup(patched.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _event(self, parent_id='om_root'):
        """p2p 消息：parent_id 指向被回复的消息，空串表示非回复消息"""
        event = IMEvent(IMEventKind.MESSAGE)
        event.chat_id = 'oc_chat'
        event.chat_type = 'p2p'
        event.message_id = 'om_user'
        event.parent_id = parent_id
        return event

    def _resolve(self, event):
        """执行会话定位，返回 (路由结果, store.get 调用记录)"""
        with mock.patch.object(self.store, 'get', wraps=self.store.get) as get:
            route = SessionFacade.resolve_from_message(BINDING, event)
        return route, get

    def _raw(self, key):
        """直查物理记录（不经读侧过期过滤）"""
        with self.store._file_lock:
            return self.store._load().get(key)

    def test_parent_hit_renews_anchor(self):
        """路由命中的锚点经 get 续期恰好一次，created_at 刷新为当前时间，
        路由结果不变"""
        with mock.patch('time.time', return_value=T0 - DAY):
            self.assertTrue(self.store.save('om_root', 'sess', '/p'))
        with mock.patch('time.time', return_value=T0):
            route, get = self._resolve(self._event())
        self.assertEqual(route, {'source': RouteSource.PARENT,
                                 'session_id': 'sess', 'project_dir': '/p'})
        get.assert_called_once_with('om_root')
        self.assertEqual(self._raw('om_root')['created_at'], int(T0))

    def test_expired_anchor_not_revived(self):
        """已过期的锚点视同不存在：返回 PARENT_NOT_FOUND，不复活，记录被清"""
        with mock.patch('time.time', return_value=T0):
            self.assertTrue(self.store.save('om_root', 'sess', '/p'))
        with mock.patch('time.time', return_value=T0 + EXPIRE + DAY):
            route, get = self._resolve(self._event())
        self.assertEqual(route, {'source': RouteSource.PARENT_NOT_FOUND,
                                 'session_id': '', 'project_dir': ''})
        get.assert_called_once_with('om_root')
        self.assertIsNone(self._raw('om_root'))

    def test_no_parent_does_not_touch(self):
        """无 parent_id：无法定位会话，不查锚点、不续期"""
        route, get = self._resolve(self._event(parent_id=''))
        self.assertEqual(route, {'source': RouteSource.UNRESOLVED,
                                 'session_id': '', 'project_dir': ''})
        get.assert_not_called()


if __name__ == '__main__':
    unittest.main()
