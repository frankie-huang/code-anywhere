"""微信 /gw/wechat/send 端点测试（3c 出站批）

钉住发送→逐片锚点、questions 持久化、session 注册末片 id、
发送/落盘失败 → success=False（Shell 回退终端，D5b）。
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from handlers.wechat.gateway import (  # noqa: E402
    handle_send_message, handle_typing)
from platforms.wechat_adapter import WeChatAdapter  # noqa: E402
from stores.message_session_store import MessageSessionStore  # noqa: E402

OWNER = 'own_user@im.wechat'
BINDING = {'owner_id': OWNER, 'callback_url': 'http://cb', 'auth_token': 't'}


class TestSendHandler(unittest.TestCase):
    """/gw/wechat/send 契约"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)
        self.adapter = WeChatAdapter()
        self._store_patcher = mock.patch(
            'handlers.wechat.gateway.MessageSessionStore.get_instance',
            mock.MagicMock(return_value=self.store))
        self._store_patcher.start()
        self._adapter_patcher = mock.patch(
            'handlers.wechat.gateway.get_im_adapter',
            mock.MagicMock(return_value=self.adapter))
        self._adapter_patcher.start()

    def tearDown(self):
        self._store_patcher.stop()
        self._adapter_patcher.stop()
        shutil.rmtree(self.tmp)

    def _wire_send(self, message_ids):
        self.adapter._long_poll_store = mock.MagicMock()
        self.adapter._long_poll_store.get_context_token.return_value = 'ctx'
        self.adapter.send_message = mock.MagicMock(
            return_value=(True, list(message_ids)))

    def test_multi_chunk_anchors_each(self):
        """多片消息逐片落锚点（各片同 session/request/type，D3），端点
        回传完整有序的 id 列表"""
        self._wire_send(['111', '222'])
        resp = handle_send_message(BINDING, {
            'type': 'permission', 'owner_id': OWNER, 'content': '长文本',
            'session_id': 'sess', 'project_dir': '/p', 'request_id': 'req-1'})
        self.assertTrue(resp[1]['success'])
        self.assertEqual(resp[1]['message_id'], ['111', '222'])
        for mid in ('111', '222'):
            record = self.store.get(f'{OWNER}:{mid}')
            self.assertEqual(record['session_id'], 'sess')
            self.assertEqual(record['request_id'], 'req-1')
            self.assertEqual(record['type'], 'permission')

    def test_questions_persisted_on_ask_question(self):
        """ask_question 携带 questions → 按 request_id 持久化（D1）"""
        self._wire_send(['333'])
        resp = handle_send_message(BINDING, {
            'type': 'ask_question', 'owner_id': OWNER, 'content': '问卷',
            'session_id': 'sess', 'request_id': 'req-9',
            'questions': [{'question': '选', 'options': []}]})
        self.assertTrue(resp[1]['success'])
        self.assertEqual(self.store.get_questions(f'{OWNER}:questions:req-9'),
                         [{'question': '选', 'options': []}])

    def test_send_failure_returns_error(self):
        """发送失败 → success=False（Shell 回退终端，D5b）"""
        self._wire_send([])
        self.adapter.send_message = mock.MagicMock(
            return_value=(False, 'no context_token'))
        resp = handle_send_message(BINDING, {
            'type': 'stop', 'owner_id': OWNER, 'content': 'x'})
        self.assertFalse(resp[1]['success'])
        self.assertIn('context_token', resp[1]['error'])

    def test_session_registered_with_last_chunk(self):
        """session 注册用末片 id（对齐飞书 last_message_id 语义）"""
        self._wire_send(['111', '222'])
        with mock.patch(
                'services.session_facade.SessionFacade.set_last_message_id'
        ) as set_last:
            handle_send_message(BINDING, {
                'type': 'stop', 'owner_id': OWNER, 'content': 'x',
                'session_id': 'sess'})
            set_last.assert_called_once()
            self.assertEqual(set_last.call_args[0][2], '222')

    def test_missing_field_rejected(self):
        for field in ('content', 'owner_id'):
            data = {'type': 'stop', 'owner_id': OWNER, 'content': 'x'}
            data.pop(field)
            resp = handle_send_message(BINDING, data)
            self.assertFalse(resp[1]['success'], field)

    def test_anchored_send_requires_type(self):
        """带 session_id（落锚点）却不带 type → 发送前拒（锚点无交互语义）"""
        self._wire_send(['999'])
        resp = handle_send_message(BINDING, {
            'owner_id': OWNER, 'content': 'x', 'session_id': 'sess'})
        self.assertFalse(resp[1]['success'])
        self.assertIn('type', resp[1]['error'])
        self.adapter.send_message.assert_not_called()

    def test_type_optional(self):
        """不带 type（callback 回执）：不触发交互类强校验、不落锚点"""
        self._wire_send(['id1'])
        resp = handle_send_message(BINDING, {'owner_id': OWNER, 'content': '回执'})
        self.assertTrue(resp[1]['success'])
        self.adapter.send_message.assert_called_once_with('text', '回执', OWNER)
        self.assertIsNone(self.store.get(f'{OWNER}:id1'))

    def test_interactive_types_require_routing_fields(self):
        """permission/ask_question 缺 session_id/request_id → 发送前拒
        （发出即废：无锚点不可路由、无归属决策落空）"""
        self._wire_send(['999'])
        for msg_type in ('permission', 'ask_question'):
            base = {'type': msg_type, 'owner_id': OWNER, 'content': 'x',
                    'session_id': 'sess', 'request_id': 'r'}
            for field in ('session_id', 'request_id'):
                data = dict(base)
                data.pop(field)
                resp = handle_send_message(BINDING, data)
                self.assertFalse(resp[1]['success'], (msg_type, field))
        # 未真正发送（前置拦截）
        self.adapter.send_message.assert_not_called()

    def test_null_routing_fields_rejected(self):
        """session_id/request_id 为 null → 发送前拒（str(None)='None'
        非空，先转字符串会绕过判空）"""
        self._wire_send(['999'])
        for field in ('session_id', 'request_id'):
            data = {'type': 'permission', 'owner_id': OWNER, 'content': 'x',
                    'session_id': 'sess', 'request_id': 'r'}
            data[field] = None
            resp = handle_send_message(BINDING, data)
            self.assertFalse(resp[1]['success'], field)
        self.adapter.send_message.assert_not_called()

    def test_ask_question_requires_questions(self):
        """ask_question 无题目列表 → 发送前拒"""
        self._wire_send(['999'])
        resp = handle_send_message(BINDING, {
            'type': 'ask_question', 'owner_id': OWNER, 'content': '问卷',
            'session_id': 'sess', 'request_id': 'r'})
        self.assertFalse(resp[1]['success'])
        self.assertIn('questions', resp[1]['error'])
        self.adapter.send_message.assert_not_called()

    def test_null_text_rejected_before_send(self):
        """text 为 null → 发送前拒（不得转成 'None' 字符串发出）"""
        self._wire_send(['999'])
        resp = handle_send_message(BINDING, {
            'type': 'stop', 'owner_id': OWNER, 'content': None})
        self.assertFalse(resp[1]['success'])
        self.adapter.send_message.assert_not_called()


class TestSendPersistFailure(unittest.TestCase):
    """锚点/题目落盘失败 → 发送按失败返回（D5b 交互未建立）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)
        self.adapter = WeChatAdapter()
        self.adapter._long_poll_store = mock.MagicMock()
        self.adapter._long_poll_store.get_context_token.return_value = 'ctx'
        self.adapter.send_message = mock.MagicMock(return_value=(True, ['555']))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _run(self):
        with mock.patch('handlers.wechat.gateway.get_im_adapter',
                        mock.MagicMock(return_value=self.adapter)), \
             mock.patch('handlers.wechat.gateway.MessageSessionStore.get_instance',
                        mock.MagicMock(return_value=self.store)):
            return handle_send_message(BINDING, {
                'type': 'permission', 'owner_id': OWNER, 'content': 'x',
                'session_id': 'sess', 'request_id': 'req-1'})

    def test_anchor_persist_failure_fails_send(self):
        with mock.patch.object(self.store, 'save_batch', return_value=False):
            resp = self._run()
        self.assertFalse(resp[1]['success'])
        self.assertIn('anchor', resp[1]['error'])

    def test_persist_failure_leaves_no_partial_anchors(self):
        """写盘失败 → 发送失败且无任何锚点落盘（D3 残留契约：部分锚点
        存留会把决策发往已回退终端的请求；save_batch 单次落盘原子生效）。
        真实 store 驱动，底层 _save 直接失败——断言两个锚点都不可查询"""
        self.adapter.send_message = mock.MagicMock(
            return_value=(True, ['111', '222']))
        with mock.patch.object(self.store, '_save', return_value=False):
            resp = self._run()
        self.assertFalse(resp[1]['success'])
        self.assertIn('anchor', resp[1]['error'])
        self.assertIsNone(self.store.get(f'{OWNER}:111'))
        self.assertIsNone(self.store.get(f'{OWNER}:222'))

    def test_questions_persist_failure_fails_send(self):
        with mock.patch.object(self.store, 'save_questions',
                               return_value=False):
            data = {'type': 'ask_question', 'owner_id': OWNER, 'content': 'x',
                    'session_id': 'sess', 'request_id': 'r',
                    'questions': [1]}
            with mock.patch('handlers.wechat.gateway.get_im_adapter',
                            mock.MagicMock(return_value=self.adapter)), \
                 mock.patch('handlers.wechat.gateway.MessageSessionStore.get_instance',
                            mock.MagicMock(return_value=self.store)):
                resp = handle_send_message(BINDING, data)
            self.assertFalse(resp[1]['success'])


class TestTypingEndpoint(unittest.TestCase):
    """/gw/wechat/typing 网关代发端点：经本地原语 add_typing 直发"""

    def setUp(self):
        from platforms import get_im_adapter
        self._get = get_im_adapter

    def test_missing_owner_id_rejected(self):
        """缺 owner_id：明确失败响应（不盲发）"""
        _, resp = handle_typing({'owner_id': OWNER}, {})
        self.assertFalse(resp['success'])
        self.assertIn('owner_id', resp['error'])

    def test_calls_local_add_typing(self):
        """正常：经本地原语 add_typing 直发"""
        adapter = mock.MagicMock()
        adapter.add_typing.return_value = (True, '')
        with mock.patch('handlers.wechat.gateway.get_im_adapter',
                        return_value=adapter):
            _, resp = handle_typing({'owner_id': OWNER}, {'owner_id': OWNER})
        self.assertTrue(resp['success'])
        adapter.add_typing.assert_called_once_with(OWNER)
        adapter.cb_add_typing.assert_not_called()

    def test_primitive_failure_reported(self):
        """原语失败（无流 / 上游拒绝）：响应带原因，不再恒 success"""
        adapter = mock.MagicMock()
        adapter.add_typing.return_value = (False, 'no active stream')
        with mock.patch('handlers.wechat.gateway.get_im_adapter',
                        return_value=adapter):
            _, resp = handle_typing({'owner_id': OWNER}, {'owner_id': OWNER})
        self.assertFalse(resp['success'])
        self.assertEqual(resp['error'], 'no active stream')


if __name__ == '__main__':
    unittest.main()