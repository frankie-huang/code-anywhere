"""注册授权统一门的 handler 路径测试

    - HTTP（register.handle_register_request）：renewal（token 匹配）
      后台直发；非 renewal 同步发起授权，(requested, message) 决定回执
    - WS（ws_authorization.enter_authorization_flow）：冷却 → pending 登记
      → adapter 发起 → 送达才占冷却 → 消息循环

平台实现契约见 tests/test_platform_authorization.py。
"""

import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers import register as reg  # noqa: E402
from handlers import ws_handler as wsh  # noqa: E402
from services import ws_authorization as wsa  # noqa: E402
from platforms import get_im_adapter  # noqa: E402

OWNER = 'u_test_owner'
URL = 'http://cb.test/callback'
URL_OTHER = 'http://other.test/callback'


def _fake_store(binding=None, upsert_ok=True):
    store = mock.MagicMock()
    store.get.return_value = binding
    store.upsert.return_value = upsert_ok
    return store


def _run_registration(store, notify_ok=True):
    """驱动 _process_registration（renewal 后台完成链），返回 (notify, start_authorization, check_owner)"""
    with mock.patch('stores.binding_store.BindingStore.get_instance',
                    mock.MagicMock(return_value=store)), \
         mock.patch('services.auth_token.generate_auth_token',
                    mock.MagicMock(return_value='NEW_TOKEN')), \
         mock.patch('services.callback_client.notify_register_callback',
                    mock.MagicMock(return_value=notify_ok)) as notify, \
         mock.patch('handlers.register.get_im_adapter') as fa, \
         mock.patch('handlers.register._check_owner_id',
                    mock.MagicMock(return_value=True)) as check_owner:
        fa.return_value.get_auth_secret.return_value = 'secret'
        reg._process_registration(URL, OWNER, '1.2.3.4', {})
    return notify, fa.return_value.start_authorization, check_owner


class TestAdapterDefaults(unittest.TestCase):
    """平台默认行为的用例须隔离环境：工厂单例按 .env 的 IM_PLATFORM
    缓存（get_config 优先 .env 文件，环境变量压不过）——联调切到
    wechat 时单例是 WeChatAdapter，断言飞书默认值必挂。重置单例并
    强制 feishu，用后恢复"""

    def setUp(self):
        import platforms
        self._platforms = platforms
        self._saved_adapter = platforms._adapter
        platforms._adapter = None
        # 工厂读模块级 config.IM_PLATFORM（与冲突检测同源），patch 该属性
        self._config_patcher = mock.patch('config.IM_PLATFORM', 'feishu')
        self._config_patcher.start()

    def tearDown(self):
        self._platforms._adapter = self._saved_adapter
        self._config_patcher.stop()

    def test_authorization_hooks_default_raise(self):
        """基类默认 raise——授权是注册必经环节，漏覆盖静默跳过会让
        用户永远等不到授权（宁炸不静默）"""
        from platforms.base import IMAdapter

        class _Bare(IMAdapter):
            def platform_name(self):
                return 'bare'

            def get_owner_id(self):
                return ''

            def send_message(self, msg_type, content, receive_id,
                             message_id='', **options):
                return False, 'bare'

            def cb_send_message(self, msg_type, content, receive_id,
                                message_id=''):
                return False, 'bare'

            def get_auth_secret(self, binding_params):
                return ''

        bare = _Bare()
        with self.assertRaises(NotImplementedError):
            bare.start_authorization(OWNER, '1.2.3.4', URL, {})
        with self.assertRaises(NotImplementedError):
            bare.start_ws_authorization(OWNER, '1.2.3.4', 'r1', {})

    def test_setup_gateway_default_is_noop(self):
        """飞书不覆盖 setup_gateway → no-op（续期路径对所有平台都会调到）"""
        self.assertIsNone(get_im_adapter().setup_gateway(OWNER))


class TestSetupGatewayHook(unittest.TestCase):
    """注册完成后初始化网关侧 IM 连接的调用点"""

    def _run_complete(self, store, notify_ok=True, binding_params=None):
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('services.auth_token.generate_auth_token',
                        mock.MagicMock(return_value='TOK')), \
             mock.patch('services.callback_client.notify_register_callback',
                        mock.MagicMock(return_value=notify_ok)), \
             mock.patch('handlers.register.get_im_adapter') as fa:
            fa.return_value.get_im_token.return_value = ''
            reg.complete_registration(URL, OWNER, '1.2.3.4',
                                      binding_params or {}, 'secret')

        return fa

    def test_called_after_upsert_succeeds(self):
        """upsert 成功后调用，凭据随注册参数传入（不落盘 binding）"""
        store = mock.MagicMock()
        store.upsert.return_value = True
        fa = self._run_complete(store,
                                binding_params={'im_token': 'IMT'})
        fa.return_value.setup_gateway.assert_called_once_with(
            OWNER, {'im_token': 'IMT'})

    def test_not_called_when_upsert_fails(self):
        """upsert 失败即返回，不初始化（binding 无新数据）"""
        store = mock.MagicMock()
        store.upsert.return_value = False
        fa = self._run_complete(store)
        fa.return_value.setup_gateway.assert_not_called()

    def test_not_called_when_notify_fails(self):
        """notify 失败（未落盘）不初始化"""
        store = mock.MagicMock()
        store.upsert.return_value = True
        fa = self._run_complete(store, notify_ok=False)
        fa.return_value.setup_gateway.assert_not_called()

    def test_setup_failure_does_not_raise(self):
        """setup_gateway 抛异常不影响已完成的注册（记日志即可）"""
        store = mock.MagicMock()
        store.upsert.return_value = True
        fa = self._run_complete(store)
        fa.return_value.setup_gateway.side_effect = RuntimeError('boom')
        # 再跑一次：异常被吞、upsert 仍完成
        store2 = mock.MagicMock()
        store2.upsert.return_value = True
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store2)), \
             mock.patch('services.auth_token.generate_auth_token',
                        mock.MagicMock(return_value='TOK')), \
             mock.patch('services.callback_client.notify_register_callback',
                        mock.MagicMock(return_value=True)), \
             mock.patch('handlers.register.get_im_adapter') as fa2:
            fa2.return_value.setup_gateway.side_effect = RuntimeError('boom')
            reg.complete_registration(URL, OWNER, '1.2.3.4', {}, 'secret')  # 不应抛
        store2.upsert.assert_called_once()

    def _run_ws_ack(self, upsert_ok, promoted=True):
        """驱动 _ws_message_loop 处理一条 auth_ok_ack 后退出，返回 (adapter, store, registry)"""
        import json as _json
        from handlers.ws_handler import OPCODE_TEXT
        ack = (OPCODE_TEXT, _json.dumps({'type': 'auth_ok_ack', 'request_id': 'r1'}).encode('utf-8'))

        registry = mock.MagicMock()
        registry.get_pending_auth_token.return_value = 'TOK'
        registry.get_pending_binding_params.return_value = {'session_mode': 'group', 'client_ip': '1.2.3.4', 'im_token': 'IMT'}
        registry.check_connection_status.return_value = 'pending'
        registry.promote_pending.return_value = promoted

        store = mock.MagicMock()
        store.upsert.return_value = upsert_ok

        with mock.patch('handlers.ws_handler.ws_recv',
                        side_effect=[ack, ConnectionError()]), \
             mock.patch('handlers.ws_handler.cleanup_socket_state'), \
             mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('services.ws_authorization.get_im_adapter') as fa:
            wsh._ws_message_loop(mock.MagicMock(), OWNER, registry,
                                 is_pending=True, request_id='r1')
        return fa, store, registry

    def test_ws_ack_setup_after_upsert_succeeds(self):
        """WS ack：upsert 成功且 promote 成功后调用 setup_gateway，
        凭据从 pending 注册参数传入（不落盘 binding）"""
        fa, store, _ = self._run_ws_ack(upsert_ok=True)
        fa.return_value.setup_gateway.assert_called_once_with(
            OWNER, {'session_mode': 'group', 'client_ip': '1.2.3.4',
                    'im_token': 'IMT'})

    def test_ws_ack_upsert_failure_skips_setup(self):
        """WS ack：upsert 失败不调 setup——注册未落盘即未确认，
        违反「只在 upsert 成功后调用」契约"""
        fa, store, _ = self._run_ws_ack(upsert_ok=False)
        store.upsert.assert_called_once()
        fa.return_value.setup_gateway.assert_not_called()

    def test_ws_ack_promote_failure_skips_setup(self):
        """WS ack：promote 失败不调 setup——隧道未升级，起了 IM 客户端
        收到的消息也无处转发，徒增无下游的连接"""
        fa, store, registry = self._run_ws_ack(upsert_ok=True, promoted=False)
        registry.promote_pending.assert_called_once()
        fa.return_value.setup_gateway.assert_not_called()

    def test_ws_ack_promote_precedes_setup(self):
        """WS ack：promote 先于 setup——Long-Poll 收到的消息要经隧道
        转发，隧道未升级先收会丢消息"""
        # MagicMock 无法跨对象取调用顺序，用 side_effect 记录
        order = []
        import json as _json
        from handlers.ws_handler import OPCODE_TEXT
        ack = (OPCODE_TEXT, _json.dumps({'type': 'auth_ok_ack', 'request_id': 'r1'}).encode('utf-8'))
        registry2 = mock.MagicMock()
        registry2.get_pending_auth_token.return_value = 'TOK'
        registry2.get_pending_binding_params.return_value = {'session_mode': 'group', 'client_ip': '1.2.3.4'}
        registry2.check_connection_status.return_value = 'pending'
        registry2.promote_pending.side_effect = lambda *a, **k: order.append('promote') or True
        store2 = mock.MagicMock()
        store2.upsert.return_value = True
        with mock.patch('handlers.ws_handler.ws_recv',
                        side_effect=[ack, ConnectionError()]), \
             mock.patch('handlers.ws_handler.cleanup_socket_state'), \
             mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store2)), \
             mock.patch('services.ws_authorization.get_im_adapter') as fa2:
            fa2.return_value.setup_gateway.side_effect = lambda *a: order.append('setup')
            wsh._ws_message_loop(mock.MagicMock(), OWNER, registry2,
                                 is_pending=True, request_id='r1')
        self.assertEqual(order, ['promote', 'setup'])


class TestHTTPRegistrationPaths(unittest.TestCase):
    """HTTP 注册：renewal 直发与授权发起的分流（统一授权门）"""

    def test_renewal_completes_directly(self):
        """同终端续期（_process_registration 后台完成链）：notify→upsert"""
        store = _fake_store(None)
        notify, start_auth, check_owner = _run_registration(store)
        notify.assert_called_once()
        store.upsert.assert_called_once()
        start_auth.assert_not_called()
        check_owner.assert_not_called()

    def test_reject_is_synchronous_without_im_token(self):
        """adapter 未能发起授权（如注册未带 im_token）：同步拒绝，
        返回明确的 success:False + 指路文案（requested=False 转发）"""
        from handlers import register as reg_mod
        store = _fake_store({'callback_url': URL, 'auth_token': 'OLD'})
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register.get_im_adapter') as fa, \
             mock.patch('handlers.register.run_in_background') as bg:
            fa.return_value.start_authorization.return_value = (
                False, 'bind_challenge_failed: no im_token in request. '
                       '请重跑 setup.sh init 按提示操作')
            handled, resp = reg_mod.handle_register_request(
                {'callback_url': URL, 'owner_id': OWNER}, '1.2.3.4')
        self.assertFalse(resp['success'])
        self.assertIn('bind_challenge_failed', resp['error'])
        self.assertIn('setup.sh init', resp['error'])
        bg.assert_not_called()   # 未派发后台任务

    def test_owner_check_rejects_first_bind_before_challenge(self):
        """首绑 + owner 回查不匹配（冒用他人 callback_url）：早拒，
        不起挑战线程（对齐飞书首绑防护）"""
        store = _fake_store({})   # 无 binding = 首绑
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register.get_im_adapter') as fa, \
             mock.patch('handlers.register._check_owner_id',
                        return_value=False) as chk:
            _, resp = reg.handle_register_request(
                {'callback_url': URL, 'owner_id': OWNER,
                 'im_token': 'IMT'}, '1.2.3.4')
        self.assertFalse(resp['success'])
        self.assertIn('owner_check_failed', resp['error'])
        chk.assert_called_once_with(URL, OWNER)
        fa.return_value.start_authorization.assert_not_called()

    def test_challenge_cooldown_rejects_http(self):
        """HTTP 门同款冷却：持续请求不得累积挑战线程（对齐 WS 门与
        飞书 HTTP 授权卡片的防护取向）。冷却内化在 adapter，此处钉
        handle 层对 (requested=False) 的失败回执转发"""
        store = _fake_store({'callback_url': URL, 'auth_token': 'OLD'})
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register.get_im_adapter') as fa:
            fa.return_value.start_authorization.return_value = (
                False, 'bind_challenge_failed: challenge cooldown. 请稍后重试')
            _, resp = reg.handle_register_request(
                {'callback_url': URL, 'owner_id': OWNER,
                 'im_token': 'IMT', 'auth_token': 'WRONG'}, '1.2.3.4')
        self.assertFalse(resp['success'])
        self.assertIn('cooldown', resp['error'])

    def test_missing_callback_url_rejected_before_authorization(self):
        """缺 callback_url 在授权门前拒绝——发起授权只会让用户白发
        /bind（注册无法通知 callback 完成）"""
        store = _fake_store({'callback_url': URL, 'auth_token': 'OLD'})
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register.get_im_adapter') as fa:
            _, resp = reg.handle_register_request(
                {'owner_id': OWNER, 'im_token': 'IMT',
                 'auth_token': 'WRONG'}, '1.2.3.4')
        self.assertFalse(resp['success'])
        self.assertIn('missing required fields', resp['error'])
        fa.return_value.start_authorization.assert_not_called()

    def test_authorization_pending_receipt(self):
        """非 renewal：立即回执 pending（success:True）——结果由平台
        事件入口处理（微信 /bind 走 wechat 事件分发），不经本路径回调"""
        store = _fake_store({'callback_url': URL, 'auth_token': 'OLD'})
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register.get_im_adapter') as fa, \
             mock.patch('handlers.register.run_in_background') as bg:
            fa.return_value.start_authorization.return_value = (
                True, 'challenge_pending: 请在微信中给 bot 发送 /bind')
            handled, resp = reg.handle_register_request(
                {'callback_url': URL, 'owner_id': OWNER,
                 'auth_token': 'WRONG', 'im_token': 'IMT'}, '1.2.3.4')
        self.assertTrue(resp['success'])
        self.assertIn('challenge_pending', resp['message'])
        fa.return_value.start_authorization.assert_called_once()
        bg.assert_not_called()   # 授权路径不经后台完成链

    def test_mismatched_token_enters_authorization(self):
        """换绑门：token 与 binding 不一致 → 发起授权确认（不直接完成
        也不静默换绑）——飞书走卡片、微信走 /bind 挑战，由 adapter 决"""
        store = _fake_store({'callback_url': URL, 'auth_token': 'OLD'})
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register.get_im_adapter') as fa, \
             mock.patch('handlers.register.run_in_background') as bg:
            fa.return_value.start_authorization.return_value = (
                True, 'authorization_pending: ok')
            _, resp = reg.handle_register_request(
                {'callback_url': URL, 'owner_id': OWNER,
                 'auth_token': 'WRONG'}, '1.2.3.4')
        self.assertTrue(resp['success'])
        fa.return_value.start_authorization.assert_called_once()
        bg.assert_not_called()   # 不降级为直接完成

    def test_auto_register_request_carries_existing_token(self):
        """发送端字段传递链：本地 AuthTokenStore 的 token 进请求体——
        门测试都 mock 在 handle/网关层，丢这段透传不会被它们发现，
        故在组装层钉住"""
        from services.auto_register import AutoRegister
        token_store = mock.MagicMock()
        token_store.get.return_value = 'EXISTING'
        captured = {}

        def fake_post_json(url, data, headers=None, timeout=None):
            captured['body'] = data
            return {'success': True, 'message': 'accepted'}

        with mock.patch('stores.auth_token_store.AuthTokenStore.get_instance',
                        mock.MagicMock(return_value=token_store)), \
             mock.patch('services.auto_register.post_json',
                        side_effect=fake_post_json):
            svc = AutoRegister(URL, OWNER, 'http://gw.test/gw/register')
            ok, _ = svc._do_register(URL, OWNER, 'http://gw.test/gw/register')
        self.assertTrue(ok)
        self.assertEqual(captured['body'].get('auth_token'), 'EXISTING')

    def test_feishu_rebind_ignores_token_gate(self):
        """飞书无 token 换绑（token 门只做分流不拒绝）：发起卡片授权
        （人工确认兜底），同步回执 pending"""
        store = _fake_store({'callback_url': URL_OTHER, 'auth_token': 'OLD'})
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register.get_im_adapter') as fa, \
             mock.patch('handlers.register.run_in_background') as bg:
            fa.return_value.start_authorization.return_value = (
                True, 'authorization_pending: 授权卡片已发送')
            _, resp = reg.handle_register_request(
                {'callback_url': URL_OTHER, 'owner_id': OWNER}, '1.2.3.4')
        self.assertTrue(resp['success'])
        fa.return_value.start_authorization.assert_called_once()
        bg.assert_not_called()   # 授权路径不经后台完成链

    def test_notify_failure_skips_upsert(self):
        """两阶段语义在 renewal 完成链同样生效：notify 失败不落盘"""
        store = _fake_store({'callback_url': URL_OTHER, 'auth_token': 'OLD'})
        notify, _, _ = _run_registration(store, notify_ok=False)
        store.upsert.assert_not_called()

    def test_feishu_first_registration_checks_owner_then_authorization(self):
        """飞书 + 未绑定：owner 反向验证（已前移同步段）后发起授权"""
        store = _fake_store(None)
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register._check_owner_id',
                        mock.MagicMock(return_value=True)) as check_owner, \
             mock.patch('handlers.register.get_im_adapter') as fa:
            fa.return_value.start_authorization.return_value = (
                True, 'authorization_pending: 授权卡片已发送')
            _, resp = reg.handle_register_request(
                {'callback_url': URL, 'owner_id': OWNER}, '1.2.3.4')
        self.assertTrue(resp['success'])
        check_owner.assert_called_once_with(URL, OWNER)   # 同步段回查
        fa.return_value.start_authorization.assert_called_once()   # 发起授权

    def test_feishu_first_registration_rejects_on_owner_mismatch_sync(self):
        """飞书 + 未绑定 + 回查不匹配：同步拒绝（前移后客户端拿到
        明确失败，而非 accepted 后石沉大海）"""
        store = _fake_store(None)
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register._check_owner_id',
                        mock.MagicMock(return_value=False)), \
             mock.patch('handlers.register.get_im_adapter') as fa:
            _, resp = reg.handle_register_request(
                {'callback_url': URL, 'owner_id': OWNER}, '1.2.3.4')
        self.assertFalse(resp['success'])
        self.assertIn('owner_check_failed', resp['error'])
        fa.return_value.start_authorization.assert_not_called()  # 不发起


class TestWSAuthHandshake(unittest.TestCase):
    """WS 握手：续期与免授权首绑（direct auth）共用的调用序列

    注：pending / token / params 是三次独立写入，并非原子操作——
    同 owner 并发 direct 注册时磁盘 binding 与活动连接可能来自不同
    请求，见 ROADMAP release blocker 第 2 条。
    """

    def test_handshake_sequence(self):
        """generate → pending 暂存（params 含 client_ip）→ auth_ok → 消息循环"""
        registry = mock.MagicMock()
        registry.add_pending.return_value = 'req_1'
        sock = mock.MagicMock()

        with mock.patch('services.auth_token.generate_auth_token',
                        mock.MagicMock(return_value='NEW_TOKEN')), \
             mock.patch('services.ws_authorization.get_im_adapter') as fa, \
             mock.patch('services.ws_authorization.send_auth_ok') as send_ok:
            fa.return_value.get_auth_secret.return_value = 'secret'
            request_id = wsa.renew_handshake(
                sock, OWNER, '1.2.3.4',
                {'session_mode': 'group', 'im_token': 'BOT'},
                registry, log_tag='Direct auth')

        send_ok.assert_called_once_with(sock, 'NEW_TOKEN')
        # 返回 request_id：调用方（协议层）据此进消息循环
        self.assertEqual(request_id, 'req_1')
        # binding_params 服务端暂存并附 client_ip：免授权路径不经卡片
        # value 往返，凭据字段不会丢失
        registry.set_pending_binding_params.assert_called_once_with(
            OWNER, 'req_1', {'session_mode': 'group', 'im_token': 'BOT',
                             'client_ip': '1.2.3.4'})

    def test_handshake_empty_secret_rejected(self):
        """平台密钥为空：拒绝注册并关闭（空密钥 token 任何人可伪造，
        与 HTTP 路径 _process_registration 的检查对齐）"""
        registry = mock.MagicMock()

        with mock.patch('services.auth_token.generate_auth_token') as gen, \
             mock.patch('services.ws_authorization.get_im_adapter') as fa, \
             mock.patch('services.ws_authorization.ws_send_close') as send_close, \
             mock.patch('services.ws_authorization.send_auth_ok') as send_ok:
            fa.return_value.get_auth_secret.return_value = ''
            wsa.renew_handshake(mock.MagicMock(), OWNER, '1.2.3.4',
                                   {}, registry)

        send_close.assert_called_once()
        send_ok.assert_not_called()
        gen.assert_not_called()
        registry.add_pending.assert_not_called()

    def test_ws_authorization_cooldown_rejects(self):
        """冷却期内重复发起（同 owner 轰炸防护）：直接拒，不登记
        不发起。WS 用 check+set 分离（并发穿透由 pending 容量兜底）"""
        registry = mock.MagicMock()
        sock = mock.MagicMock()
        handler = mock.MagicMock()
        handler.get_client_ip.return_value = '1.2.3.4'
        with mock.patch('services.ws_authorization.get_im_adapter') as fa, \
             mock.patch('services.ws_authorization.ws_send_close') as close, \
             mock.patch('services.ws_authorization.CooldownStore') as cds:
            cds.get_instance.return_value.check \
                .return_value = False   # 冷却中
            wsa.enter_authorization_flow(sock, OWNER, '1.2.3.4', {}, registry)
        close.assert_called_once()
        registry.add_pending.assert_not_called()
        fa.return_value.start_ws_authorization.assert_not_called()

    def test_ws_rebind_gate_enters_authorization_flow(self):
        """token 不匹配：进 pending 授权流（登记 pending + 发起授权 +
        消息循环维持心跳）——结果由平台事件入口处理。冷却组件 mock
        放行——真实单例由 main 初始化，测试进程未建"""
        registry = mock.MagicMock()
        registry.add_pending.return_value = 'r1'
        registry.get_pending.return_value = sock = mock.MagicMock()
        handler = mock.MagicMock()
        handler.get_client_ip.return_value = '1.2.3.4'
        store = _fake_store({'callback_url': URL, 'auth_token': 'OLD'})
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('services.ws_authorization.get_im_adapter') as fa, \
             mock.patch('services.ws_authorization.CooldownStore'), \
             mock.patch('handlers.ws_handler.ws_recv',
                        mock.MagicMock(return_value=(0x1, json.dumps(
                            {'type': 'register', 'auth_token': 'WRONG',
                             'im_token': 'IMT'}).encode()))), \
             mock.patch('handlers.ws_handler.ws_send_close') as close, \
             mock.patch('handlers.ws_handler._ws_message_loop') as loop, \
             mock.patch('services.ws_authorization.send_auth_ok'), \
             mock.patch('services.auth_token.generate_auth_token') as gen:
            fa.return_value.get_gateway_metadata.return_value = {}
            gen.return_value = 'NEW_TOK'
            fa.return_value.start_ws_authorization.return_value = True
            wsh._process_tunnel_connection(sock, handler, OWNER, registry)
            fa.return_value.start_ws_authorization.assert_called_once()
            registry.add_pending.assert_called_once()
            # 完成动作不在本路径——微信 /bind 经事件入口调
            # complete_ws_authorization（见 test_wechat_event），此处
            # 只进等待
            registry.prepare_authorization.assert_not_called()
            loop.assert_called_once()   # pending 消息循环（心跳维持）
            close.assert_not_called()

    def test_ws_rebind_gate_passes_matched_token(self):
        """token 匹配：续期路径不受门影响"""
        registry = mock.MagicMock()
        sock = mock.MagicMock()
        handler = mock.MagicMock()
        handler.get_client_ip.return_value = '1.2.3.4'
        store = _fake_store({'callback_url': URL, 'auth_token': 'OLD'})
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('services.ws_authorization.get_im_adapter') as fa, \
             mock.patch('handlers.ws_handler.ws_recv',
                        mock.MagicMock(return_value=(0x1, json.dumps(
                            {'type': 'register', 'auth_token': 'OLD',
                             'binding_params': {}}).encode()))), \
             mock.patch('handlers.ws_handler.renew_handshake') as hs:
            fa.return_value.needs_authorization.return_value = False
            wsh._process_tunnel_connection(sock, handler, OWNER, registry)
        hs.assert_called_once()

    def test_renewal_with_changed_url_requires_authorization(self):
        """token 匹配但 callback_url 变化：不得免确认直发（防泄露
        token + 换 URL 静默劫持路由——换 URL 必经 owner 确认，与
        main 行为对齐）"""
        store = _fake_store({'callback_url': URL, 'auth_token': 'OLD'})
        with mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('handlers.register.get_im_adapter') as fa, \
             mock.patch('handlers.register.run_in_background') as bg:
            fa.return_value.start_authorization.return_value = (True, '卡片已发')
            _, resp = reg.handle_register_request(
                {'callback_url': URL_OTHER, 'owner_id': OWNER,
                 'auth_token': 'OLD'}, '1.2.3.4')
        self.assertTrue(resp['success'])
        fa.return_value.start_authorization.assert_called_once()
        bg.assert_not_called()   # 未走续期直发

    def test_handshake_pending_full_closes(self):
        """pending 满时关闭连接，不发 auth_ok"""
        registry = mock.MagicMock()
        registry.add_pending.return_value = None

        with mock.patch('services.auth_token.generate_auth_token',
                        mock.MagicMock(return_value='NEW_TOKEN')), \
             mock.patch('services.ws_authorization.get_im_adapter') as fa, \
             mock.patch('services.ws_authorization.ws_send_close') as send_close, \
             mock.patch('services.ws_authorization.send_auth_ok') as send_ok:
            fa.return_value.get_auth_secret.return_value = 'secret'
            wsa.renew_handshake(mock.MagicMock(), OWNER, '1.2.3.4',
                                   {}, registry)

        send_close.assert_called_once()
        send_ok.assert_not_called()


if __name__ == '__main__':
    unittest.main()
