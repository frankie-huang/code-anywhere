"""WeChatAdapter.parse_event 路由测试（3b）

钉住 D3 的 message_id 精确路由与 D2 的关键词语义判定：
- 引用锚点命中 → 路由字段填充（session/project/request/match_status=ok）
- permission 锚点下的 y/n/a/s → DECISION（action_value 携带 action 与
  request_id）；ask_question 锚点下同文本 → MESSAGE（问卷答案由业务层处理）
- 有引用未命中 → MESSAGE + match_status=none（不落入默认会话，D5c 分流）
- 无引用 → MESSAGE（match_status 空，续聊路径由业务层兜底）
- owner_id 取轮询客户端归属（D4c），sender 即 binding 键
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from platforms.models import IMEventKind  # noqa: E402
from platforms.wechat_ilink_client import MESSAGE_SPLIT_THRESHOLD  # noqa: E402
from platforms.wechat_adapter import WeChatAdapter  # noqa: E402
from stores.message_session_store import MessageSessionStore  # noqa: E402

OWNER = 'own_user@im.wechat'


def _inbound(text, ref_msg_id=''):
    """构造 iLink 入站报文（引用消息挂 item_list 内）"""
    item = {'type': 1, 'text_item': {'text': text}}
    if ref_msg_id:
        item['ref_msg'] = {'message_item': {'msg_id': ref_msg_id,
                                            'text_item': {'text': '原始通知'}}}
    return {
        'from_user_id': OWNER,
        'message_id': '99001',
        'context_token': 'ctx_new',
        'item_list': [item],
    }


class _FakeStore(object):
    """MessageSessionStore 替身：预置锚点记录"""

    def __init__(self, records):
        self.records = records

    def get(self, key):
        return self.records.get(key)

    @classmethod
    def get_instance(cls):
        return cls._instance


class TestParseEventRouting(unittest.TestCase):
    """message_id 精确路由与关键词语义"""

    def setUp(self):
        self.adapter = WeChatAdapter()
        self.runtime = mock.MagicMock()

    def _parse(self, raw):
        return self.adapter._parse_message(raw, OWNER)

    def test_permission_anchor_y_is_decision(self):
        """permission 锚点下的 y → DECISION，action_value 携带 action 与
        request_id（D2：与卡片回调殊途同归）"""
        store = _FakeStore({f'{OWNER}:7501': {
            'session_id': 'sess', 'project_dir': '/p',
            'request_id': 'req-1', 'type': 'permission'}})
        _FakeStore._instance = store
        with mock.patch('platforms.wechat_adapter.MessageSessionStore',
                        _FakeStore):
            event = self._parse(_inbound('y', ref_msg_id='7501'))
        self.assertEqual(event.kind, IMEventKind.DECISION)
        self.assertEqual(event.action_value,
                         {'action': 'allow', 'request_id': 'req-1'})
        self.assertEqual(event.match_status, 'ok')
        self.assertEqual(event.session_id, 'sess')
        self.assertEqual(event.owner_id, OWNER)

    def test_ask_question_anchor_y_is_message(self):
        """ask_question 锚点下同文本不是审批动作（D1）——答案由业务层做
        编号→value 映射，本层只给路由字段"""
        store = _FakeStore({f'{OWNER}:7501': {
            'session_id': 'sess', 'project_dir': '/p',
            'request_id': 'req-9', 'type': 'ask_question'}})
        _FakeStore._instance = store
        with mock.patch('platforms.wechat_adapter.MessageSessionStore',
                        _FakeStore):
            event = self._parse(_inbound('y', ref_msg_id='7501'))
        self.assertEqual(event.kind, IMEventKind.MESSAGE)
        self.assertEqual(event.request_id, 'req-9')
        self.assertEqual(event.action_value, {})

    def test_permission_anchor_non_keyword_is_message(self):
        """permission 锚点下的非关键词文本（续聊指令）→ MESSAGE 带路由"""
        store = _FakeStore({f'{OWNER}:7501': {
            'session_id': 'sess', 'project_dir': '/p', 'type': 'permission'}})
        _FakeStore._instance = store
        with mock.patch('platforms.wechat_adapter.MessageSessionStore',
                        _FakeStore):
            event = self._parse(_inbound('继续跑测试', ref_msg_id='7501'))
        self.assertEqual(event.kind, IMEventKind.MESSAGE)
        self.assertEqual(event.session_id, 'sess')
        self.assertEqual(event.match_status, 'ok')

    def test_ref_miss_marks_none(self):
        """有引用未命中 → match_status=none（残留通知；不落默认会话，D5c）"""
        _FakeStore._instance = _FakeStore({})
        with mock.patch('platforms.wechat_adapter.MessageSessionStore',
                        _FakeStore):
            event = self._parse(_inbound('y', ref_msg_id='ghost'))
        self.assertEqual(event.kind, IMEventKind.MESSAGE)
        self.assertEqual(event.match_status, 'none')
        self.assertEqual(event.request_id, '')

    def test_no_ref_is_plain_message(self):
        """无引用 → MESSAGE，路由字段空（续聊由业务层按无引用路径处理）"""
        event = self._parse(_inbound('你好'))
        self.assertEqual(event.kind, IMEventKind.MESSAGE)
        self.assertEqual(event.match_status, '')
        self.assertEqual(event.parent_id, '')

    def test_action_always_in_decision_domain(self):
        """a → always（决策端点合法动作，D2 与卡片按钮同一取值域）"""
        store = _FakeStore({f'{OWNER}:7501': {
            'session_id': 'sess', 'request_id': 'req-1',
            'type': 'permission'}})
        _FakeStore._instance = store
        from platforms.wechat_adapter import TEXT_DECISION_MAP
        for keyword, expected in TEXT_DECISION_MAP.items():
            self.assertIn(expected, ('allow', 'always', 'deny', 'interrupt'))

    def test_keyword_case_insensitive(self):
        """关键词大小写不敏感（Y 与 y 等价）"""
        store = _FakeStore({f'{OWNER}:7501': {
            'session_id': 'sess', 'request_id': 'req-1',
            'type': 'permission'}})
        _FakeStore._instance = store
        with mock.patch('platforms.wechat_adapter.MessageSessionStore',
                        _FakeStore):
            event = self._parse(_inbound('Y', ref_msg_id='7501'))
        self.assertEqual(event.kind, IMEventKind.DECISION)
        self.assertEqual(event.action_value['action'], 'allow')

    def test_owner_is_from_runtime_not_payload(self):
        """owner_id 取轮询客户端归属（D4c），不从报文取"""
        raw = _inbound('hi')
        raw['owner_id'] = 'spoofed@im.wechat'   # 报文声明的 owner 不采信
        event = self._parse(raw)
        self.assertEqual(event.owner_id, OWNER)

    def test_missing_sender_returns_none(self):
        """无 from_user_id 的报文（系统/心跳消息）不产生事件"""
        self.assertIsNone(self._parse({'message_id': '1'}))


class TestParseEventContract(unittest.TestCase):
    """公开契约 parse_event（单 owner 默认路径）"""

    def test_no_stream_returns_none(self):
        """无流（纯网关进程）parse_event 不产出事件"""
        self.assertIsNone(WeChatAdapter().parse_event(_inbound('你好')))


class TestStoreIntegration(unittest.TestCase):
    """与真实 MessageSessionStore 的集成（key 拼接契约）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_key_format_matches_store_contract(self):
        """锚点 key "{owner_id}:{message_id}" 端到端命中（3a 与 3b 的
        接缝契约）"""
        self.store.save(f'{OWNER}:7501', 'sess', '/p',
                        request_id='req-1', record_type='permission')
        adapter = WeChatAdapter()
        with mock.patch('platforms.wechat_adapter.MessageSessionStore.get_instance',
                        mock.MagicMock(return_value=self.store)):
            event = adapter._parse_message(_inbound('n', ref_msg_id='7501'), OWNER)
        self.assertEqual(event.kind, IMEventKind.DECISION)
        self.assertEqual(event.action_value['action'], 'deny')


class TestSendTextFailureContract(unittest.TestCase):
    """send_message(text) 失败契约（D5b：无 message_id / 上游错误都按失败返回）"""

    def setUp(self):
        from platforms.wechat_listener_registry import token_fingerprint
        self.adapter = WeChatAdapter()
        self.client = mock.MagicMock()
        # 出站走正式流：发布身份 + 挂一条假流
        fake = mock.MagicMock()
        fake.client = self.client
        fp = token_fingerprint('T')
        self.adapter._listeners.set_primary(OWNER, fp)
        self.adapter._listeners._listeners[OWNER] = {fp: fake}
        self.adapter._long_poll_store = mock.MagicMock()
        self.adapter._long_poll_store.get_context_token.return_value = 'ctx'

    def test_empty_text_is_failure(self):
        """空文本零片 → 失败：按成功返回会让权限通知"发送成功"却无人
        收到，Hook 不回退终端、阻塞等一个不存在的决策（fail-safe）"""
        ok, err = self.adapter.send_message('text', '', OWNER)
        self.assertFalse(ok)
        self.client.send_message.assert_not_called()

    def test_none_message_id_is_failure(self):
        """响应 message_id=None → 失败（str(None) 是非空 'None'，不能误判成功）"""
        self.client.send_message.return_value = {'ret': 0, 'message_id': None}
        ok, err = self.adapter.send_message('text', 'hello', OWNER)
        self.assertFalse(ok)
        self.assertNotEqual(err, 'None')

    def test_quota_error_is_failure(self):
        """配额耗尽（ret=-2 且无 errmsg）→ 失败且错误信息含 ret"""
        self.client.send_message.return_value = {'ret': -2, 'message_id': None}
        ok, err = self.adapter.send_message('text', 'hello', OWNER)
        self.assertFalse(ok)
        self.assertIn('-2', err)

    def test_success_returns_message_ids(self):
        self.client.send_message.return_value = {'ret': 0, 'message_id': 7501}
        ok, ids = self.adapter.send_message('text', 'hello', OWNER)
        self.assertTrue(ok)
        self.assertEqual(ids, ['7501'])   # 单片也是列表（base 契约）

    def test_multi_chunk_returns_full_ordered_ids(self):
        """长文本分片：完整有序的 id 列表全量透传（取末片为代表是消费方
        的事，源头不裁剪）"""
        self.client.send_message.side_effect = [
            {'ret': 0, 'message_id': 7501}, {'ret': 0, 'message_id': 7502}]
        with mock.patch('platforms.wechat_adapter.MESSAGE_SPLIT_INTERVAL_SEC', 0):
            ok, ids = self.adapter.send_message(
                'text', 'x' * (MESSAGE_SPLIT_THRESHOLD + 1), OWNER)
        self.assertTrue(ok)
        self.assertEqual(self.client.send_message.call_count, 2)
        self.assertEqual(ids, ['7501', '7502'])


class TestLifecycle(unittest.TestCase):
    """生命周期：登记摘除与轮询启停"""

    def test_shutdown_clears_registrations(self):
        """shutdown 后流容器清空（ListenerRegistry teardown_all）"""
        adapter = WeChatAdapter()
        adapter._listeners._listeners[OWNER] = {}
        adapter.shutdown_runtime()
        self.assertEqual(adapter._listeners._listeners, {})

    def test_teardown_removes_single_owner(self):
        adapter = WeChatAdapter()
        adapter._listeners._listeners[OWNER] = {}
        adapter.teardown_gateway(OWNER)
        self.assertNotIn(OWNER, adapter._listeners._listeners)

    def test_teardown_unknown_owner_is_noop(self):
        adapter = WeChatAdapter()
        adapter.teardown_gateway('nobody')   # 不抛错


class TestBindRegistryContainer(unittest.TestCase):
    """容器操作：惰性清过期（挂主超时的唯一清理点）/ 未过期保留"""

    def test_expired_cleared_on_read(self):
        from platforms.wechat_bind_registry import (WeChatBindRegistry,
                                                    PendingRegistration)
        registry = WeChatBindRegistry()
        p = PendingRegistration('own_user@im.wechat', 'k1', 'IMT',
                                {'im_token': 'IMT'}, '1.2.3.4',
                                request_id='r1')
        p.deadline = time.monotonic() - 1
        registry._pending['own_user@im.wechat'] = {'k1': p}
        with mock.patch('services.ws_authorization.abort_ws_authorization') as ab:
            got = registry.get_active('own_user@im.wechat')
        self.assertEqual(got, [])
        ab.assert_called_once_with('own_user@im.wechat', 'r1',
                                replaced=False, timed_out=True)

    def test_fresh_kept(self):
        from platforms.wechat_bind_registry import (WeChatBindRegistry,
                                                    PendingRegistration)
        registry = WeChatBindRegistry()
        p = PendingRegistration('own_user@im.wechat', 'k1', 'IMT',
                                {'im_token': 'IMT'}, '1.2.3.4')
        registry._pending['own_user@im.wechat'] = {'k1': p}
        got = registry.get_active('own_user@im.wechat')
        self.assertEqual(len(got), 1)
        self.assertIs(got[0], p)


if __name__ == '__main__':
    unittest.main()
