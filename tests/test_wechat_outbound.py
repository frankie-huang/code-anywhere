"""微信 adapter 网关端点出站测试（call_gateway 统一路径，对齐飞书）

call_gateway 统一单机/分离两种传输：单机进程内直调 gateway_routes
表的端点 handler（含 owner→binding 查询，对齐 HTTP 路由层鉴权前置），
分离部署 HTTP 代发——同一端点行为同源。本测试锁定两条路径、返回
形状归一，与 cb_* 消费者（cb_send_message / cb_add_typing）
的接线；另有一组走真实端点 handler 的全链用例。
"""

import os
import sys
import unittest
from contextlib import contextmanager
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from platforms.wechat_adapter import WeChatAdapter  # noqa: E402

PEER = 'owner@im.wechat'
BINDING = {'owner_id': PEER, 'session_mode': 'message'}


def _ok_handler(resp):
    """返回固定响应的假端点 handler（端点契约：(handled, resp)）"""
    return mock.Mock(return_value=(True, resp))


@contextmanager
def _standalone_direct(handlers, binding=BINDING):
    """单机直调环境：IS_CALLBACK_BACKEND=False + gateway_routes 表替换 +
    BindingStore 返回固定 binding；yield 该假 handler 表供断言

    handlers: 路径 → 假 handler（固定响应用 _ok_handler 构造，
    抛异常等形态直接传带 side_effect 的 mock）
    """
    store = mock.Mock()
    store.get.return_value = binding
    with mock.patch('config.IS_CALLBACK_BACKEND', False), \
         mock.patch.object(WeChatAdapter, 'gateway_routes',
                           return_value=handlers), \
         mock.patch('stores.binding_store.BindingStore') as bs:
        bs.get_instance.return_value = store
        yield handlers


@contextmanager
def _separated_http(resp=(True, {'success': True})):
    """分离代发环境：IS_CALLBACK_BACKEND=True + post_to_gateway 替换；
    yield 该 mock 供断言端点路径与载荷

    resp: post_to_gateway 的返回（业务失败已由其内部判定，第二项为错误串）
    """
    with mock.patch('config.IS_CALLBACK_BACKEND', True), \
         mock.patch('services.gateway_client.post_to_gateway',
                    return_value=resp) as gw:
        yield gw


@contextmanager
def _standalone_real_endpoint(adapter, binding=BINDING):
    """单机全链环境：真实 gateway_routes 表（真实端点 handler）+
    BindingStore 返回固定 binding + 端点内 get_im_adapter 指向被测 adapter
    """
    store = mock.Mock()
    store.get.return_value = binding
    with mock.patch('config.IS_CALLBACK_BACKEND', False), \
         mock.patch('stores.binding_store.BindingStore') as bs, \
         mock.patch('handlers.wechat.gateway.get_im_adapter',
                    return_value=adapter):
        bs.get_instance.return_value = store
        yield


class TestStandaloneDirectEndpointCall(unittest.TestCase):
    """单机路径：进程内直调端点 handler（免 HTTP）"""

    def setUp(self):
        self.adapter = WeChatAdapter()

    def test_reply_text_direct_endpoint_call(self):
        with _standalone_direct({'/gw/wechat/send': _ok_handler(
                {'success': True, 'message_id': ['id1', 'id2']})}) as table:
            ok, message_id = self.adapter.cb_send_message('text', '文本', PEER)
        # 多片：cb 取末片为代表性 message_id
        self.assertEqual((ok, message_id), (True, 'id2'))
        handler = table['/gw/wechat/send']
        handler.assert_called_once()
        binding, data = handler.call_args[0]
        self.assertEqual(binding, BINDING)
        # 不带 type：不触发交互类强校验；无 session_id 即无锚点
        self.assertEqual(data, {'content': '文本', 'owner_id': PEER})

    def test_reply_markdown_same_channel(self):
        """markdown 与纯文本同通道：载荷形状相同（均不带 type）"""
        with _standalone_direct({'/gw/wechat/send': _ok_handler(
                {'success': True, 'message_id': ['id1']})}) as table:
            ok, message_id = self.adapter.cb_send_message('markdown', '**粗体**', PEER)
        self.assertEqual((ok, message_id), (True, 'id1'))
        data = table['/gw/wechat/send'].call_args[0][1]
        self.assertNotIn('type', data)
        self.assertEqual(data['content'], '**粗体**')

    def test_unsupported_type_rejected_before_endpoint(self):
        """card / post 微信不支持：不触达端点直接按失败返回（口径与本地
        原语 send_message 一致）"""
        with _standalone_direct({'/gw/wechat/send': _ok_handler(
                {'success': True})}) as table:
            ok, err = self.adapter.cb_send_message('card', {'i': 1}, PEER)
        self.assertEqual((ok, err), (False, 'card not supported on wechat'))
        table['/gw/wechat/send'].assert_not_called()

    def test_endpoint_business_failure_reported(self):
        """端点 success=False 按失败返回（不随调用成功误报）"""
        with _standalone_direct({'/gw/wechat/send': _ok_handler(
                {'success': False, 'error': 'no context_token (session not activated)'})}):
            ok, err = self.adapter.cb_send_message('text', '文本', PEER)
        self.assertEqual((ok, err),
                         (False, 'no context_token (session not activated)'))

    def test_no_binding_rejected(self):
        """无 binding 拒绝且不触达 handler（对齐 HTTP 路由层鉴权语义）"""
        with _standalone_direct({'/gw/wechat/send': _ok_handler({'success': True})},
                                binding=None) as table:
            ok, err = self.adapter.cb_send_message('text', '文本', PEER)
        self.assertEqual((ok, err), (False, f'no binding for owner {PEER}'))
        table['/gw/wechat/send'].assert_not_called()

    def test_cb_paths_exist_in_real_routes(self):
        """cb_* 使用的路径串必须在真实 gateway_routes 表中——路径串在
        单机也成必需，typo 会同时打挂两种部署（表现为 unknown gateway
        route 的静默失败），此断言为 typo 防护"""
        routes = WeChatAdapter().gateway_routes()
        for path in ('/gw/wechat/send', '/gw/wechat/typing'):
            self.assertIn(path, routes)

    def test_unknown_route_rejected(self):
        """端点不在 gateway_routes 表中按失败返回"""
        with _standalone_direct({}):
            ok, err = self.adapter.cb_send_message('text', '文本', PEER)
        self.assertEqual((ok, err), (False, 'unknown gateway route: /gw/wechat/send'))

    def test_handler_exception_wrapped_as_failure(self):
        """直调 handler 抛异常按失败返回（cb_* 永不抛契约）"""
        boom = mock.Mock(side_effect=RuntimeError('handler bug'))
        with _standalone_direct({'/gw/wechat/send': boom}):
            ok, err = self.adapter.cb_send_message('text', '文本', PEER)
        self.assertFalse(ok)
        self.assertIn('handler bug', err)

    def test_cb_add_typing_direct_endpoint_call(self):
        with _standalone_direct({'/gw/wechat/typing':
                                 _ok_handler({'success': True})}) as table:
            self.adapter.cb_add_typing(receive_id=PEER)
        handler = table['/gw/wechat/typing']
        handler.assert_called_once()
        binding, data = handler.call_args[0]
        self.assertEqual(binding, BINDING)
        self.assertEqual(data, {'owner_id': PEER})

    def test_typing_failure_only_logs(self):
        """typing 端点失败不抛不回执（尽力而为，只记 debug 日志）"""
        with _standalone_direct({'/gw/wechat/typing':
                                 _ok_handler({'success': False, 'error': 'x'})}):
            self.adapter.cb_add_typing(receive_id=PEER)   # 不应抛

    def test_typing_without_receive_id_skipped(self):
        """无 receive_id 时不触达端点"""
        with _standalone_direct({'/gw/wechat/typing':
                                 _ok_handler({'success': True})}) as table:
            self.adapter.cb_add_typing(receive_id='')
        table['/gw/wechat/typing'].assert_not_called()


class TestStandaloneRealEndpointChain(unittest.TestCase):
    """单机全链：cb_* → call_gateway → 真实端点 handler → 本地原语"""

    def setUp(self):
        self.adapter = WeChatAdapter()

    def test_reply_text_sends_via_local_primitive(self):
        """真实 send 端点 → send_message(text)；端点回传的 message_id 透出给 cb 调用方"""
        with _standalone_real_endpoint(self.adapter), \
             mock.patch.object(self.adapter, 'send_message',
                               return_value=(True, ['id1', 'id2'])) as local, \
             mock.patch('stores.message_session_store.MessageSessionStore.get_instance',
                        return_value=None):
            ok, message_id = self.adapter.cb_send_message('text', 'hi', PEER)
        self.assertEqual((ok, message_id), (True, 'id2'))
        local.assert_called_once_with('text', 'hi', PEER)

    def test_reply_payload_skips_anchor_persistence(self):
        """reply 载荷不带 session_id/request_id：端点不写锚点也不存题目"""
        store = mock.MagicMock()
        with _standalone_real_endpoint(self.adapter), \
             mock.patch.object(self.adapter, 'send_message',
                               return_value=(True, ['id1'])), \
             mock.patch('stores.message_session_store.MessageSessionStore.get_instance',
                        return_value=store):
            ok, message_id = self.adapter.cb_send_message('markdown', '回执', PEER)
        self.assertEqual((ok, message_id), (True, 'id1'))
        store.save_batch.assert_not_called()
        store.save_questions.assert_not_called()

    def test_typing_sends_via_local_primitive(self):
        """真实 typing 端点 → add_typing → 本进程流（不触网关）"""
        stream = mock.MagicMock()
        with _standalone_real_endpoint(self.adapter), \
             mock.patch.object(self.adapter._listeners, 'find_by_peer',
                               return_value=stream), \
             mock.patch.object(self.adapter, 'stream_context',
                               return_value='ctx'), \
             mock.patch('services.gateway_client.post_to_gateway') as ptg:
            self.adapter.cb_add_typing(receive_id=PEER)
        stream.client.send_typing.assert_called_once_with(PEER, 'ctx')
        ptg.assert_not_called()


class TestSeparatedGatewayForward(unittest.TestCase):
    """分离路径：HTTP 代发到远端网关端点（业务失败由 post_to_gateway
    内部判定，此处锁定载荷与形状归一）"""

    def setUp(self):
        self.adapter = WeChatAdapter()

    def test_reply_text_via_gateway_http(self):
        with _separated_http((True, {'success': True, 'message_id': ['id3']})) as gw:
            ok, message_id = self.adapter.cb_send_message('text', 'hi', PEER)
        self.assertEqual((ok, message_id), (True, 'id3'))
        gw.assert_called_once_with('/gw/wechat/send', {
            'content': 'hi', 'owner_id': PEER})

    def test_http_failure_wrapped_as_business_failure(self):
        """HTTP 失败包为 {'success': False}，返回形状与直调一致"""
        with _separated_http((False, 'no auth_token available')):
            ok, err = self.adapter.cb_send_message('markdown', 'x', PEER)
        self.assertEqual((ok, err), (False, 'no auth_token available'))

    def test_cb_add_typing_via_gateway_http(self):
        with _separated_http() as gw:
            self.adapter.cb_add_typing(receive_id=PEER)
        gw.assert_called_once_with('/gw/wechat/typing', {'owner_id': PEER})

    def test_typing_http_failure_only_logs(self):
        """代发失败：不抛不回执（typing 尽力而为）"""
        with _separated_http((False, 'no gateway')):
            self.adapter.cb_add_typing(receive_id=PEER)   # 不应抛


if __name__ == '__main__':
    unittest.main()
