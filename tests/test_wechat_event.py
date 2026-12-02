"""微信事件分发测试（3c 入站批）

钉住 DECISION→决策转发回执、MESSAGE 三分流（未命中提示/默认会话
new|continue 与写回/锚点续聊）、归属校验、非 owner 丢弃与
no-binding 入口丢弃。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from handlers.wechat import event as wechat_event  # noqa: E402
from platforms.models import IMEvent, IMEventKind  # noqa: E402
from platforms.wechat_adapter import WeChatAdapter  # noqa: E402

OWNER = 'own_user@im.wechat'
BINDING = {'owner_id': OWNER, 'callback_url': 'http://cb', 'auth_token': 't'}


def _event(kind=IMEventKind.MESSAGE, **kwargs):
    ev = IMEvent(kind)
    ev.owner_id = OWNER
    ev.sender_open_id = OWNER
    ev.chat_type = 'p2p'
    for k, v in kwargs.items():
        setattr(ev, k, v)
    return ev


class TestEventDispatch(unittest.TestCase):
    """事件分发（DECISION / MESSAGE 分流）"""

    def setUp(self):
        self.adapter = WeChatAdapter()
        outbound = mock.patch('handlers.outbound.get_im_adapter',
                              return_value=self.adapter)
        outbound.start()
        self.addCleanup(outbound.stop)
        self.adapter._long_poll_store = mock.MagicMock()
        self.adapter._long_poll_store.get_context_token.return_value = 'ctx'
        self.reply = self.adapter.cb_send_message = mock.MagicMock(
            return_value=(True, '1'))

    def _bind_binding(self, binding):
        patcher = mock.patch('handlers.wechat.event._get_binding',
                             mock.MagicMock(return_value=binding))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_binding_drops_event(self):
        """binding 缺失：入口统一丢弃（error 留痕），不进任何处理链、
        也不发回执（钉住「静默丢弃」，防止提示被加回）"""
        ev = _event(IMEventKind.DECISION, text='y')
        self._bind_binding(None)
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http') as fwd:
            wechat_event.handle_event(ev)
        fwd.assert_not_called()
        self.reply.assert_not_called()

    def test_decision_forwards_to_callback(self):
        """DECISION → /cb/decision（action/request_id 取自 action_value）"""
        self._bind_binding(BINDING)
        ev = _event(IMEventKind.DECISION, text='y',
                    action_value={'action': 'allow', 'request_id': 'req-1'})
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http',
                        return_value={'success': True, 'message': ''}) as fwd:
            wechat_event.handle_event(ev)
        fwd.assert_called_once()
        binding, endpoint, payload = fwd.call_args[0][:3]
        self.assertEqual(endpoint, '/cb/decision')
        self.assertEqual(payload, {'action': 'allow', 'request_id': 'req-1'})
        self.assertIn('已允许', self.reply.call_args[0][1])

    def test_decision_expired_shows_error(self):
        """决策过期 → ⚠️ 回执（不静默）"""
        self._bind_binding(BINDING)
        ev = _event(IMEventKind.DECISION, text='y',
                    action_value={'action': 'allow', 'request_id': 'req-x'})
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http',
                        return_value={'success': False, 'message': '请求不存在'}):
            wechat_event.handle_event(ev)
        self.assertIn('请求不存在', self.reply.call_args[0][1])

    def test_message_ref_miss_prompts_hint(self):
        """引用未命中 → 提示文案，不转发（D5c 分流）"""
        self._bind_binding(BINDING)
        ev = _event(match_status='none', text='y')
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http') as fwd:
            wechat_event.handle_event(ev)
        fwd.assert_not_called()
        self.assertIn('引用', self.reply.call_args[0][1])

    def test_message_no_ref_without_default_dir_prompts(self):
        """无引用且未配置默认目录 → 使用提示（不发到 agent）"""
        self._bind_binding(BINDING)  # 无 default_chat_dir
        ev = _event(text='你好')
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http') as fwd:
            wechat_event.handle_event(ev)
        fwd.assert_not_called()
        self.assertIn('引用', self.reply.call_args[0][1])

    def test_message_default_dir_active_session_continues(self):
        """无引用 + default_chat_dir + 活跃默认会话 → /cb/agent/continue"""
        self._bind_binding(dict(BINDING, default_chat_dir='/work',
                                default_chat_session_id='ds-1'))
        ev = _event(text='继续')
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http',
                        return_value={'status': 'processing'}) as fwd:
            wechat_event.handle_event(ev)
        endpoint, payload = fwd.call_args[0][1], fwd.call_args[0][2]
        self.assertEqual(endpoint, '/cb/agent/continue')
        self.assertEqual(payload['session_id'], 'ds-1')
        self.assertEqual(payload['project_dir'], '/work')

    def test_message_default_dir_no_session_creates_new(self):
        """无引用 + default_chat_dir 无活跃会话 → /cb/agent/new 新建并写回
        binding（对齐飞书 _forward_new_request_for_default_dir）"""
        self._bind_binding(dict(BINDING, default_chat_dir='/work'))
        ev = _event(text='开始')
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http',
                        return_value={'status': 'processing'}) as fwd, \
             mock.patch('handlers.wechat.event.persist_default_session') as persist:
            wechat_event.handle_event(ev)
        endpoint, payload = fwd.call_args[0][1], fwd.call_args[0][2]
        self.assertEqual(endpoint, '/cb/agent/new')
        self.assertEqual(payload['project_dir'], '/work')
        self.assertTrue(payload['session_id'])      # 新生成的 uuid
        persist.assert_called_once()

    def test_message_ref_hit_forwards_anchor_session(self):
        """引用命中 → 锚点路由的 session/project 随转发（D3）"""
        self._bind_binding(BINDING)
        ev = _event(match_status='ok', session_id='sess-1',
                    project_dir='/p', text='继续跑')
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http',
                        return_value={'status': 'queued'}) as fwd:
            wechat_event.handle_event(ev)
        payload = fwd.call_args[0][2]
        self.assertEqual(payload['session_id'], 'sess-1')
        self.assertEqual(payload['project_dir'], '/p')
        self.assertEqual(payload['prompt'], '继续跑')

    def test_always_ack_uses_decision_response(self):
        """always 被决策端降级时，回执用决策端文案（不宣称永久授权）"""
        self._bind_binding(BINDING)
        ev = _event(IMEventKind.DECISION, text='a',
                    action_value={'action': 'always', 'request_id': 'r'})
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http',
                        return_value={'success': True,
                                      'message': '权限请求已批准（已改为本次允许）。'}):
            wechat_event.handle_event(ev)
        reply_text = self.reply.call_args[0][1]
        self.assertIn('本次允许', reply_text)
        self.assertNotIn('始终允许', reply_text)

    def test_ref_miss_hint_without_default_dir(self):
        """残留提示：未配 DEFAULT_CHAT_DIR 时不引导「直接发送文字」
        （照做只会再收「我还不能直接对话」，二次挫败）"""
        ev = _event(text='y', match_status='none')
        self._bind_binding(BINDING)   # 无 default_chat_dir
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http') as fwd:
            wechat_event.handle_event(ev)
        fwd.assert_not_called()
        reply = self.reply.call_args[0][1]
        self.assertIn('未找到该消息的会话记录', reply)
        self.assertNotIn('直接发送文字', reply)

    def test_ref_miss_hint_with_default_dir(self):
        """配了 DEFAULT_CHAT_DIR → 保留「直接发送文字继续会话」引导"""
        ev = _event(text='y', match_status='none')
        self._bind_binding(dict(BINDING, default_chat_dir='/w'))
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http'):
            wechat_event.handle_event(ev)
        self.assertIn('直接发送文字', self.reply.call_args[0][1])

    def test_decision_transport_failure_says_unreachable(self):
        """转发失败（resp None）→ 回执「回调服务不可达」，不说已过期
        （请求未送达，误导用户放弃仍有效的审批）"""
        self._bind_binding(BINDING)
        ev = _event(IMEventKind.DECISION, text='y',
                    action_value={'action': 'allow', 'request_id': 'r'})
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http',
                        return_value=None):
            wechat_event.handle_event(ev)
        reply = self.reply.call_args[0][1]
        self.assertIn('不可达', reply)
        self.assertNotIn('过期', reply)

    def test_continue_transport_failure_says_unreachable(self):
        """续聊转发失败 → 同样报不可达，不说会话不存在"""
        self._bind_binding(BINDING)
        ev = _event(text='继续', session_id='sess', project_dir='/p',
                    match_status='ok')
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http',
                        return_value=None):
            wechat_event.handle_event(ev)
        reply = self.reply.call_args[0][1]
        self.assertIn('不可达', reply)
        self.assertNotIn('会话不存在', reply)

    def test_non_owner_message_dropped(self):
        """归属校验（D4c 消费端）：sender 非 bot 归属 owner → 丢弃不转发"""
        self._bind_binding(BINDING)
        ev = _event(text='hi')
        ev.sender_open_id = 'other_user@im.wechat'   # 非 OWNER
        with mock.patch('handlers.wechat.event.forward_via_ws_or_http') as fwd:
            wechat_event.handle_event(ev)
        fwd.assert_not_called()
        self.reply.assert_not_called()

    def test_handler_exception_does_not_propagate(self):
        """分发内异常不外抛（轮询线程不因单条消息挂掉）"""
        with mock.patch('handlers.wechat.event._get_binding',
                        side_effect=RuntimeError('boom')):
            wechat_event.handle_event(_event(text='x'))  # 不抛


class TestDispatchInbound(unittest.TestCase):
    """dispatch_inbound 编排单点（v8：/bind 拦截与角色分流在新位置）"""

    OWNER = 'own_user@im.wechat'

    def setUp(self):
        from platforms.wechat_listener_registry import TokenListener
        self._TokenListener = TokenListener
        self.adapter = WeChatAdapter()
        self.adapter._long_poll_store = mock.MagicMock()
        # 真 TokenListener（mock client——直驱 dispatch 不起线程）
        self.listener = self._make_listener('IMT')
        self.handler_calls = []
        self.adapter.set_message_handler(
            lambda ev: self.handler_calls.append(ev))

    def _make_listener(self, token, owner=None):
        listener = self._TokenListener(
            owner or self.OWNER, token, '',
            on_message=lambda l, m: None, on_error=lambda l, r: True,
            on_exit=lambda l: None)
        listener.client = mock.MagicMock()
        return listener

    def _msg(self, text, create_time_ms=0):
        msg = {'from_user_id': self.OWNER, 'context_token': 'ctx',
               'create_time_ms': create_time_ms,
               'item_list': [{'type': 1, 'text_item': {'text': text}}]}
        return msg

    def test_non_owner_dropped(self):
        """非 owner 发送：静默丢弃（归属校验在编排单点）"""
        msg = self._msg('hi')
        msg['from_user_id'] = 'other@w'
        self.adapter.dispatch_inbound(self.listener, msg)
        self.assertEqual(self.handler_calls, [])
        self.listener.client.send_message.assert_not_called()

    def test_non_text_silent(self):
        """非文本（空 text）：静默"""
        msg = {'from_user_id': self.OWNER, 'context_token': 'ctx',
               'item_list': []}
        self.adapter.dispatch_inbound(self.listener, msg)
        self.listener.client.send_message.assert_not_called()

    def test_challenge_stream_replies_hint(self):
        """挑战流（身份未发布）闲聊：答注册指引（经来源流）"""
        self.adapter.dispatch_inbound(self.listener, self._msg('在吗'))
        self.listener.client.send_message.assert_called_once()
        text = self.listener.client.send_message.call_args[0][1]
        self.assertIn('/bind', text)
        self.assertEqual(self.handler_calls, [])

    def test_bind_no_candidate_replies_constant(self):
        """/bind 无匹配等待：恒反馈文案"""
        self.adapter.dispatch_inbound(self.listener, self._msg('/bind'))
        self.listener.client.send_message.assert_called_once()
        text = self.listener.client.send_message.call_args[0][1]
        self.assertIn('没有待完成的注册绑定', text)

    def test_primary_stream_routes_business(self):
        """正式流（身份已发布）业务消息：进 handle_event 业务全链"""
        from platforms.wechat_listener_registry import token_fingerprint
        self.adapter._listeners.set_primary(
            self.OWNER, token_fingerprint('IMT'))
        self.adapter.dispatch_inbound(self.listener, self._msg('继续跑测试'))
        # handle_event 被调（解析后业务路由——无 binding 时记日志即返回）
        self.assertEqual(len(self.handler_calls), 1)

    def test_primary_with_wait_unhealthy_replies_hint(self):
        """正式流 + 同 token 等待 + 原传输不健康 → 修复指引"""
        from platforms.wechat_listener_registry import token_fingerprint
        self.adapter._listeners.set_primary(
            self.OWNER, token_fingerprint('IMT'))
        self.adapter.dispatch_inbound(self.listener,
                                      self._msg('warm'))   # 先建协调器
        # 协调器持有 registry 引用——mock 协调器侧的
        pending = mock.MagicMock()
        pending.im_token = 'IMT'
        self.adapter._coordinator._registry.get_active = \
            mock.MagicMock(return_value=[pending])
        # binding 不存在 → 不健康（无 binding 路径）
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=None)):
            self.adapter.dispatch_inbound(self.listener, self._msg('在吗'))
        self.listener.client.send_message.assert_called()
        text = self.listener.client.send_message.call_args[0][1]
        self.assertIn('/bind', text)


if __name__ == '__main__':
    unittest.main()
