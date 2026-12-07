"""飞书 adapter 网关端点出站测试（call_gateway 统一路径）

call_gateway 统一单机/分离两种传输：单机进程内直调 gateway_routes
表的端点 handler（含 owner→binding 查询，对齐 HTTP 路由层鉴权前置），
分离部署 HTTP 代发——同一端点行为同源。本测试锁定两条路径、返回
形状归一（分离路径的业务失败已由 post_to_gateway 内部判定，此处
仅包 dict），与 cb_* 消费者的接线；另含本地原语 send_message 的
类型路由与 markdown 构卡。
"""

import json
import os
import sys
import unittest
from contextlib import contextmanager
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from platforms.feishu_adapter import FeishuAdapter  # noqa: E402

CHAT_ID = 'oc_chat'
OWNER = 'usr_owner'
BINDING = {'_owner_id': OWNER, 'session_mode': 'message'}


def _ok_handler(resp):
    """返回固定响应的假端点 handler（端点契约：(handled, resp)）"""
    return mock.Mock(return_value=(True, resp))


@contextmanager
def _standalone_direct(handlers, binding=BINDING, owner_id=OWNER):
    """单机直调环境：非 callback 后端 + gateway_routes 表替换 +
    BindingStore 返回固定 binding；yield 该假 handler 表供断言
    （部署判定不 mock，走 base 默认实现读 config——与微信侧同构）

    handlers: 路径 → 假 handler（固定响应用 _ok_handler 构造，
    抛异常等形态直接传带 side_effect 的 mock）
    """
    store = mock.Mock()
    store.get.return_value = binding
    with mock.patch('config.IS_CALLBACK_BACKEND', False), \
         mock.patch.object(FeishuAdapter, 'get_owner_id', return_value=owner_id), \
         mock.patch.object(FeishuAdapter, 'gateway_routes', return_value=handlers), \
         mock.patch('stores.binding_store.BindingStore') as bs:
        bs.get_instance.return_value = store
        yield handlers


@contextmanager
def _separated_http(resp=(True, {'success': True})):
    """分离代发环境：callback 后端 + post_to_gateway 替换；yield
    该 mock 供断言端点路径与载荷

    resp: post_to_gateway 的返回（业务失败已由其内部判定，第二项为错误串）
    """
    with mock.patch('config.IS_CALLBACK_BACKEND', True), \
         mock.patch.object(FeishuAdapter, 'get_owner_id', return_value=OWNER), \
         mock.patch('services.gateway_client.post_to_gateway',
                    return_value=resp) as gw:
        yield gw


class TestStandaloneDirectEndpointCall(unittest.TestCase):
    """单机路径：进程内直调端点 handler（免 HTTP）"""

    def setUp(self):
        self.adapter = FeishuAdapter()

    def test_reply_text_direct_endpoint_call(self):
        with _standalone_direct({'/gw/feishu/send': _ok_handler(
                {'success': True, 'message_id': 'om_1'})}) as table:
            ok, message_id = self.adapter.cb_send_message('text', '文本', CHAT_ID, 'm1')
        self.assertEqual((ok, message_id), (True, 'om_1'))
        handler = table['/gw/feishu/send']
        handler.assert_called_once()
        binding, data = handler.call_args[0]
        self.assertEqual(binding, BINDING)
        self.assertEqual(data['msg_type'], 'text')
        self.assertEqual(data['content'], '文本')
        self.assertEqual(data['chat_id'], CHAT_ID)
        self.assertEqual(data['owner_id'], OWNER)
        self.assertEqual(data['reply_to_message_id'], 'm1')

    def test_reply_markdown_direct_endpoint_call(self):
        """构卡下沉 adapter 后：载荷是 markdown 原文（不再是卡片）"""
        with _standalone_direct({'/gw/feishu/send': _ok_handler(
                {'success': True, 'message_id': 'om_2'})}) as table:
            ok, message_id = self.adapter.cb_send_message('markdown', '**粗体**', CHAT_ID)
        self.assertEqual((ok, message_id), (True, 'om_2'))
        data = table['/gw/feishu/send'].call_args[0][1]
        self.assertEqual(data['msg_type'], 'markdown')
        self.assertEqual(data['content'], '**粗体**')
        self.assertNotIn('reply_to_message_id', data)

    def test_card_direct_endpoint_call(self):
        """card 经 cb 层直传端点：msg_type 不翻译（端点词表已统一为 card，
        契约承诺的全部类型里 card 是唯一曾经对不上端点的）"""
        card = {'schema': '2.0', 'body': {'elements': []}}
        with _standalone_direct({'/gw/feishu/send': _ok_handler(
                {'success': True, 'message_id': 'om_c'})}) as table:
            ok, message_id = self.adapter.cb_send_message('card', card, CHAT_ID)
        self.assertEqual((ok, message_id), (True, 'om_c'))
        data = table['/gw/feishu/send'].call_args[0][1]
        self.assertEqual(data['msg_type'], 'card')
        self.assertEqual(data['content'], card)

    def test_endpoint_business_failure_reported(self):
        """端点 success=False 按失败返回（不随调用成功误报）"""
        with _standalone_direct({'/gw/feishu/send': _ok_handler(
                {'success': False, 'error': 'card rejected'})}):
            ok, err = self.adapter.cb_send_message('text', '文本', CHAT_ID)
        self.assertEqual((ok, err), (False, 'card rejected'))

    def test_no_binding_rejected(self):
        """无 binding 拒绝且不触达 handler（对齐 HTTP 路由层鉴权语义）"""
        with _standalone_direct({'/gw/feishu/send': _ok_handler({'success': True})},
                                binding=None) as table:
            ok, err = self.adapter.cb_send_message('text', '文本', CHAT_ID)
        self.assertFalse(ok)
        self.assertEqual(err, f'no binding for owner {OWNER}')
        table['/gw/feishu/send'].assert_not_called()

    def test_missing_owner_id_rejected(self):
        """owner_id 缺失按 Missing owner_id 拒绝且不触达 handler
        （文案对齐端点检查）"""
        with _standalone_direct({'/gw/feishu/send': _ok_handler({'success': True})},
                                owner_id='') as table:
            ok, err = self.adapter.cb_send_message('text', '文本', CHAT_ID)
        self.assertEqual((ok, err), (False, 'Missing owner_id'))
        table['/gw/feishu/send'].assert_not_called()

    def test_cb_paths_exist_in_real_routes(self):
        """cb_* 使用的路径串必须在真实 gateway_routes 表中——本批让
        路径串在单机也成必需，typo 会同时打挂两种部署（表现为
        unknown gateway route 的静默失败），此断言为 typo 防护"""
        routes = FeishuAdapter().gateway_routes()
        for path in ('/gw/feishu/send', '/gw/feishu/add-typing',
                     '/gw/feishu/remove-typing', '/gw/feishu/create-group'):
            self.assertIn(path, routes)

    def test_unknown_route_rejected(self):
        """端点不在 gateway_routes 表中按失败返回"""
        with _standalone_direct({}):
            ok, err = self.adapter.cb_send_message('text', '文本', CHAT_ID)
        self.assertFalse(ok)
        self.assertEqual(err, 'unknown gateway route: /gw/feishu/send')

    def test_handler_exception_wrapped_as_failure(self):
        """直调 handler 抛异常按失败返回（旧 outbound 永不抛契约）"""
        boom = mock.Mock(side_effect=RuntimeError('handler bug'))
        with _standalone_direct({'/gw/feishu/send': boom}):
            ok, err = self.adapter.cb_send_message('text', '文本', CHAT_ID)
        self.assertFalse(ok)
        self.assertIn('handler bug', err)

    def test_cb_add_typing_direct_endpoint_call(self):
        """typing 统一走 add-typing 端点 handler（不再直调 service API）"""
        with _standalone_direct({'/gw/feishu/add-typing':
                                 _ok_handler({'success': True})}) as table:
            self.adapter.cb_add_typing(message_id='m1')
        handler = table['/gw/feishu/add-typing']
        handler.assert_called_once()
        data = handler.call_args[0][1]
        self.assertEqual(data['message_id'], 'm1')
        self.assertEqual(data['owner_id'], OWNER)

    def test_cb_remove_typing_direct_endpoint_call(self):
        """typing 清除走 remove-typing 端点（与 add 对称，同一载荷形状）"""
        with _standalone_direct({'/gw/feishu/remove-typing':
                                 _ok_handler({'success': True})}) as table:
            self.adapter.cb_remove_typing(message_id='m1')
        handler = table['/gw/feishu/remove-typing']
        handler.assert_called_once()
        data = handler.call_args[0][1]
        self.assertEqual(data['message_id'], 'm1')
        self.assertEqual(data['owner_id'], OWNER)

    def test_typing_without_message_id_skipped(self):
        """无 message_id 时不触达端点（typing 标记只能按消息定位）"""
        with _standalone_direct({'/gw/feishu/add-typing':
                                 _ok_handler({'success': True})}) as table:
            self.adapter.cb_add_typing(receive_id=CHAT_ID)
        table['/gw/feishu/add-typing'].assert_not_called()

    def test_cb_create_group_direct_endpoint_call(self):
        """建群统一走 create-group 端点（群名前缀由 binding 提供）"""
        with _standalone_direct({'/gw/feishu/create-group': _ok_handler(
                {'success': True, 'chat_id': 'oc_new'})}) as table:
            ok, chat_id = self.adapter.cb_create_group('sess-1', '/proj')
        self.assertEqual((ok, chat_id), (True, 'oc_new'))
        handler = table['/gw/feishu/create-group']
        binding, data = handler.call_args[0]
        self.assertEqual(binding, BINDING)
        self.assertEqual(data['session_id'], 'sess-1')
        self.assertEqual(data['project_dir'], '/proj')


class TestSeparatedGatewayForward(unittest.TestCase):
    """分离路径：HTTP 代发到远端网关端点（业务失败由 post_to_gateway
    内部判定，此处锁定形状归一）"""

    def setUp(self):
        self.adapter = FeishuAdapter()

    def test_reply_text_via_gateway_http(self):
        with _separated_http((True, {'success': True,
                                     'message_id': 'om_3'})) as gw:
            ok, message_id = self.adapter.cb_send_message('text', '文本', CHAT_ID, 'm1')
        self.assertEqual((ok, message_id), (True, 'om_3'))
        endpoint, data = gw.call_args[0]
        self.assertEqual(endpoint, '/gw/feishu/send')
        self.assertEqual(data['msg_type'], 'text')
        self.assertEqual(data['owner_id'], OWNER)

    def test_http_failure_wrapped_as_business_failure(self):
        """HTTP 失败包为 {'success': False}，返回形状与直调一致"""
        with _separated_http((False, 'gateway unreachable')):
            ok, err = self.adapter.cb_send_message('text', '文本', CHAT_ID)
        self.assertEqual((ok, err), (False, 'gateway unreachable'))

    def test_cb_create_group_via_gateway_http(self):
        """建群代发走同一端点路径，返回 chat_id 的解析与直调一致"""
        with _separated_http((True, {'success': True,
                                     'chat_id': 'oc_remote'})) as gw:
            ok, chat_id = self.adapter.cb_create_group('sess-2', '/proj')
        self.assertEqual((ok, chat_id), (True, 'oc_remote'))
        endpoint, data = gw.call_args[0]
        self.assertEqual(endpoint, '/gw/feishu/create-group')
        self.assertEqual(data['session_id'], 'sess-2')
        self.assertEqual(data['project_dir'], '/proj')
        self.assertEqual(data['owner_id'], OWNER)

    def test_typing_via_gateway_http(self):
        """typing 代发走 add-typing 端点（载荷与直调同形）"""
        with _separated_http() as gw:
            self.adapter.cb_add_typing(message_id='m1')
        endpoint, data = gw.call_args[0]
        self.assertEqual(endpoint, '/gw/feishu/add-typing')
        self.assertEqual(data['message_id'], 'm1')


class TestLocalSendPrimitive(unittest.TestCase):
    """本地原语 send_message 的类型路由、markdown 构卡与 typing/建群"""

    def setUp(self):
        self.adapter = FeishuAdapter()
        self.service = mock.MagicMock()
        self.service.reply_or_send_text.return_value = (True, 'om_t')
        self.service.reply_or_send_card.return_value = (True, 'om_c')
        self.service.reply_or_send_post.return_value = (True, 'om_p')
        self.service.add_reaction.return_value = (True, 'rid')
        self.service.remove_reaction.return_value = (True, 1)

    def _with_service(self):
        return mock.patch.object(FeishuAdapter, '_service',
                                 return_value=self.service)

    def test_text_routes_with_options(self):
        with self._with_service():
            ok, ids = self.adapter.send_message(
                'text', 'hi', CHAT_ID, 'm1',
                receive_id_type='open_id', in_thread=True)
        self.assertEqual((ok, ids), (True, ['om_t']))
        self.service.reply_or_send_text.assert_called_once_with(
            'hi', CHAT_ID, 'open_id', 'm1', True)

    def test_service_failure_passthrough_as_error(self):
        """service 失败 → (False, 错误串) 原样透传不包列表（与成功分支
        共用末尾返回语句，钉住 else 形态）"""
        self.service.reply_or_send_text.return_value = (False, 'token expired')
        with self._with_service():
            ok, err = self.adapter.send_message('text', 'hi', CHAT_ID)
        self.assertEqual((ok, err), (False, 'token expired'))

    def test_receive_id_type_passed_through_empty_by_default(self):
        """未指定 receive_id_type 时透传空串，由 API 层按 ID 前缀自动检测
        （检测只在 send_* 一处，原语不重复）"""
        with self._with_service():
            self.adapter.send_message('card', {'k': 1}, 'ou_owner')
        self.assertEqual(self.service.reply_or_send_card.call_args[0][1:3],
                         ('ou_owner', ''))

    def test_markdown_wraps_into_card(self):
        """markdown 原文包进 schema 2.0 卡片（构卡从 cb 层下沉到原语）"""
        with self._with_service():
            ok, ids = self.adapter.send_message('markdown', '**粗**', CHAT_ID)
        self.assertEqual((ok, ids), (True, ['om_c']))
        card_json = self.service.reply_or_send_card.call_args[0][0]
        card = json.loads(card_json)
        self.assertEqual(card['schema'], '2.0')
        self.assertEqual(card['body']['elements'][0],
                         {'tag': 'markdown', 'content': '**粗**'})

    def test_card_dumps_dict_content(self):
        with self._with_service():
            ok, ids = self.adapter.send_message('card', {'i': 1}, CHAT_ID)
        self.assertEqual((ok, ids), (True, ['om_c']))
        self.assertEqual(json.loads(
            self.service.reply_or_send_card.call_args[0][0]), {'i': 1})

    def test_card_serializes_non_ascii_verbatim(self):
        """卡片序列化 ensure_ascii=False：中文原样不转义（序列化从调用方
        下沉到原语后，参数须与收口前各调用方的 dumps 一致）"""
        with self._with_service():
            self.adapter.send_message('card', {'title': '请求审批'}, CHAT_ID)
        card_json = self.service.reply_or_send_card.call_args[0][0]
        self.assertIn('请求审批', card_json)

    def test_non_string_receive_id_rejected_before_api_layer(self):
        """非字符串 receive_id 在原语层拒绝：否则会在 API 层的前缀检测上
        抛 AttributeError，跳过调用方的失败处理（HEAD 默认 chat_id 不检测
        所以不炸，本批改为透传空串后暴露）"""
        with self._with_service():
            ok, err = self.adapter.send_message('card', {'k': 1}, 123)
        self.assertEqual((ok, err), (False, 'receive_id must be str'))
        self.service.reply_or_send_card.assert_not_called()

    def test_card_rejects_non_dict_content(self):
        """契约外形态明确拒绝（str/None 会被转成合法形状发出，须挡）"""
        with self._with_service():
            ok, err = self.adapter.send_message('card', None, CHAT_ID)
        self.assertEqual((ok, err), (False, 'card content must be dict'))
        self.service.reply_or_send_card.assert_not_called()

    def test_post_routes(self):
        with self._with_service():
            ok, ids = self.adapter.send_message('post', {'zh_cn': {}}, CHAT_ID)
        self.assertEqual((ok, ids), (True, ['om_p']))
        self.service.reply_or_send_post.assert_called_once_with(
            {'zh_cn': {}}, CHAT_ID, '', '', False)   # 类型留空，API 层自动检测

    def test_unsupported_type_rejected(self):
        with self._with_service():
            ok, err = self.adapter.send_message('image', {}, CHAT_ID)
        self.assertEqual((ok, err), (False, 'image not supported on feishu'))

    def test_service_unavailable_fails(self):
        with mock.patch.object(FeishuAdapter, '_service', return_value=None):
            ok, err = self.adapter.send_message('text', 'hi', CHAT_ID)
        self.assertEqual((ok, err), (False, 'Feishu API service not enabled'))

    def test_add_typing_sets_typing_emoji(self):
        """add_typing 写死 Typing 表情（emoji 概念不进原语契约）"""
        with self._with_service():
            ok, err = self.adapter.add_typing(message_id='m1')
        self.assertEqual((ok, err), (True, ''))
        self.service.add_reaction.assert_called_once_with('m1', 'Typing')

    def test_add_typing_failure_reported(self):
        """上游失败：原因来自 reaction API（原语如实回报，不静默）"""
        self.service.add_reaction.return_value = (False, 'token expired')
        with self._with_service():
            ok, err = self.adapter.add_typing(message_id='m1')
        self.assertEqual((ok, err), (False, 'token expired'))

    def test_remove_typing_clears_typing_emoji(self):
        with self._with_service():
            ok, err = self.adapter.remove_typing(message_id='m2')
        self.assertEqual((ok, err), (True, ''))
        self.service.remove_reaction.assert_called_once_with('m2', 'Typing')

    def test_remove_typing_failure_has_fixed_reason(self):
        """未删到表情（含消息上本就没有）：按失败返回固定原因
        （remove_reaction 的第二返回值是已删个数，不能当错误串用）"""
        self.service.remove_reaction.return_value = (False, 0)
        with self._with_service():
            ok, err = self.adapter.remove_typing(message_id='m2')
        self.assertEqual((ok, err), (False, 'remove_typing failed'))

    def test_typing_when_service_unavailable(self):
        """服务不可用：两个原语都给统一原因串"""
        with mock.patch.object(FeishuAdapter, '_service', return_value=None):
            self.assertEqual(self.adapter.add_typing(message_id='m1'),
                             (False, 'Feishu API service not enabled'))
            self.assertEqual(self.adapter.remove_typing(message_id='m1'),
                             (False, 'Feishu API service not enabled'))

    def test_create_group_passes_through(self):
        self.service.create_group_chat.return_value = (True, 'oc_g')
        with self._with_service():
            ok, chat = self.adapter.create_group('n', OWNER)
        self.assertEqual((ok, chat), (True, 'oc_g'))
        self.service.create_group_chat.assert_called_once_with('n', OWNER)


class TestDeploymentRouting(unittest.TestCase):
    """飞书部署分流：只按部署角色决定直调 / HTTP，服务可用性由端点把关"""

    def test_service_unavailable_fails_via_direct_call(self):
        """单机 + 服务未就绪：仍直调端点，由 service_ready 早退给出明确
        错误，不走 HTTP 自环（曾绕一圈只得到 'HTTP Error 400'）"""
        store = mock.Mock()
        store.get.return_value = BINDING
        fake = mock.Mock()
        fake.enabled = False
        adapter = FeishuAdapter()
        with mock.patch('config.IS_CALLBACK_BACKEND', False), \
             mock.patch('handlers.feishu.gateway.get_im_adapter',
                        return_value=adapter), \
             mock.patch.object(FeishuAdapter, 'get_owner_id', return_value=OWNER), \
             mock.patch('stores.binding_store.BindingStore') as bs, \
             mock.patch('platforms.feishu_api.FeishuAPIService.get_instance',
                        return_value=fake), \
             mock.patch('services.gateway_client.post_to_gateway') as gw:
            bs.get_instance.return_value = store
            ok, err = adapter.cb_send_message('text', '文本', CHAT_ID)
        self.assertEqual((ok, err), (False, 'Feishu API service not enabled'))
        gw.assert_not_called()


if __name__ == '__main__':
    unittest.main()
