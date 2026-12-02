"""WS 授权完成链收敛测试（C 批）

钉住 handle_ws_authorization_approved 不再自带 WS 完成链——通用链
在 services/ws_authorization.complete_ws_authorization（结果码），
飞书侧只按结果码构造卡片 / toast 响应；结果码覆盖五种终态。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers.feishu.authorization import (  # noqa: E402
    handle_ws_authorization_approved)


def _run(result):
    """以指定结果码驱动 approved，返回飞书响应"""
    with mock.patch('services.ws_authorization.complete_ws_authorization',
                    mock.MagicMock(return_value=result)):
        return handle_ws_authorization_approved(
            'own_user', '1.2.3.4', 'req-1', {'session_mode': 'message'})


class TestApprovedByResultCode(unittest.TestCase):
    """飞书侧按通用链结果码分流（不接触 WS 细节）"""

    def test_ok_returns_success_card_with_unbind(self):
        """ok：绿卡 + 解绑按钮（成功路径的飞书形态）"""
        resp = _run('ok')
        self.assertEqual(resp['toast']['type'], 'success')
        data = resp['card']['data']
        self.assertEqual(data['header']['template'], 'green')
        column_set = data['body']['elements'][2]
        button = column_set['columns'][0]['elements'][0]
        self.assertEqual(button['behaviors'][0]['value']['action'],
                         'unbind_register')

    def test_connection_gone_returns_yellow_card(self):
        """connection_gone：黄卡提示连接已断开"""
        resp = _run('connection_gone')
        self.assertEqual(resp['toast']['content'], '连接已断开或不存在')
        content = resp['card']['data']['body']['elements'][0]['text']['content']
        self.assertIn('已断开', content)

    def test_secret_missing_returns_config_error(self):
        """secret_missing：配置错误 toast（无卡片）"""
        resp = _run('secret_missing')
        self.assertEqual(resp['toast']['content'], '服务配置错误')
        self.assertNotIn('card', resp)

    def test_registry_gone_returns_red_card(self):
        """registry_gone：红卡服务内部错误"""
        resp = _run('registry_gone')
        self.assertEqual(resp['toast']['content'], '服务内部错误')
        self.assertIn('card', resp)

    def test_send_failed_returns_yellow_card(self):
        """send_failed：黄卡提示发送失败"""
        resp = _run('send_failed')
        self.assertEqual(resp['toast']['content'], '发送授权信息失败')
        self.assertIn('card', resp)

    def test_empty_request_id_short_circuits(self):
        """request_id 空：不进通用链，直接参数异常回执"""
        with mock.patch('services.ws_authorization.complete_ws_authorization') as c:
            resp = handle_ws_authorization_approved('own_user', '1.2.3.4', '')
        c.assert_not_called()
        self.assertEqual(resp['toast']['content'], '请求参数异常')

    def test_client_ip_merged_into_binding_params(self):
        """卡片带回的 client_ip 塞进参数（registered_ip 落盘来源）"""
        with mock.patch('services.ws_authorization.complete_ws_authorization') as c:
            c.return_value = 'ok'
            handle_ws_authorization_approved(
                'own_user', '9.9.9.9', 'req-1', {'session_mode': 'thread'})
        binding_params = c.call_args[0][2]
        self.assertEqual(binding_params['client_ip'], '9.9.9.9')
        self.assertEqual(binding_params['session_mode'], 'thread')


class TestCompleteChain(unittest.TestCase):
    """通用完成链 complete_ws_authorization 的结果码语义"""

    def _registry(self, pending_sock='sock', prepare_ok=True,
                  claimed_token=''):
        registry = mock.MagicMock()
        registry.get_pending.return_value = pending_sock
        registry.get_pending_auth_token.return_value = claimed_token
        registry.prepare_authorization.return_value = prepare_ok
        return registry

    def _run(self, registry, binding_params=None, auth_token='TOK'):
        from services.ws_authorization import complete_ws_authorization
        with mock.patch('services.ws_registry.WebSocketRegistry.get_instance',
                        mock.MagicMock(return_value=registry)), \
             mock.patch('services.ws_authorization.send_auth_ok') as send:
            result = complete_ws_authorization(
                'own_user', 'req-1', binding_params or {},
                auth_token=auth_token)
        return result, send

    def test_ok_path_sends_auth_ok(self):
        """预生成 token 命中：prepare 后发 auth_ok"""
        registry = self._registry()
        result, send = self._run(registry)
        self.assertEqual(result, 'ok')
        send.assert_called_once_with('sock', 'TOK')
        registry.prepare_authorization.assert_called_once_with(
            'own_user', 'req-1', 'TOK', {})

    def test_claimed_pending_reuses_token_without_reprepare(self):
        """已认领（微信赢家路径）：复用锁内暂存 token、不重放 prepare
        ——prepare 每次都清其他 pending，重放会误停新登记的无关请求"""
        registry = self._registry(claimed_token='CLAIMED')
        result, send = self._run(registry, auth_token='')
        self.assertEqual(result, 'ok')
        send.assert_called_once_with('sock', 'CLAIMED')
        registry.prepare_authorization.assert_not_called()

    def test_connection_gone_when_pending_missing(self):
        """pending 连接不在：connection_gone"""
        registry = self._registry(pending_sock=None)
        result, send = self._run(registry)
        self.assertEqual(result, 'connection_gone')
        send.assert_not_called()

    def test_connection_gone_when_prepare_fails(self):
        """prepare 失败（连接竞态消失）：connection_gone"""
        registry = self._registry(prepare_ok=False)
        result, send = self._run(registry)
        self.assertEqual(result, 'connection_gone')
        send.assert_not_called()

    def test_registry_gone(self):
        """registry 未初始化：registry_gone"""
        from services.ws_authorization import complete_ws_authorization
        with mock.patch('services.ws_registry.WebSocketRegistry.get_instance',
                        mock.MagicMock(return_value=None)):
            result = complete_ws_authorization(
                'own_user', 'req-1', {}, auth_token='TOK')
        self.assertEqual(result, 'registry_gone')

    def test_send_failure_returns_send_failed(self):
        """auth_ok 发送异常：send_failed（不让异常炸到平台事件入口）"""
        registry = self._registry()
        with mock.patch('services.ws_registry.WebSocketRegistry.get_instance',
                        mock.MagicMock(return_value=registry)), \
             mock.patch('services.ws_authorization.send_auth_ok',
                        side_effect=OSError('broken pipe')):
            from services.ws_authorization import complete_ws_authorization
            result = complete_ws_authorization(
                'own_user', 'req-1', {}, auth_token='TOK')
        self.assertEqual(result, 'send_failed')

    def test_secret_missing_when_no_pregenerated_token(self):
        """无预生成 token 且平台密钥为空：secret_missing（空密钥签的
        token 可伪造，拒绝而非静默生成）"""
        registry = self._registry()
        adapter = mock.MagicMock()
        adapter.get_auth_secret.return_value = ''
        with mock.patch('services.ws_registry.WebSocketRegistry.get_instance',
                        mock.MagicMock(return_value=registry)), \
             mock.patch('services.ws_authorization.get_im_adapter',
                        mock.MagicMock(return_value=adapter)):
            from services.ws_authorization import complete_ws_authorization
            result = complete_ws_authorization('own_user', 'req-1', {})
        self.assertEqual(result, 'secret_missing')
        registry.prepare_authorization.assert_not_called()


class TestAbortByIncumbentHealth(unittest.TestCase):
    """超时终止按在位健康分流（E'）：被顶替方重启后的僵尸循环根修"""

    def _run_abort(self, authenticated, replaced=False, timed_out=True):
        from services import ws_authorization as wsa
        registry = mock.MagicMock()
        # remove_pending 的锁内原子摘除返回被摘连接（不变量 3：
        # close 只作用于摘到的对象）
        registry.remove_pending.return_value = 'sock'
        registry.is_authenticated.return_value = authenticated
        adapter = mock.MagicMock()
        with mock.patch('services.ws_registry.WebSocketRegistry.get_instance',
                        mock.MagicMock(return_value=registry)), \
             mock.patch('services.ws_authorization.get_im_adapter',
                        mock.MagicMock(return_value=adapter)), \
             mock.patch('services.ws_authorization.ws_send_close') as close1008:
            wsa.abort_ws_authorization('own_user', 'req-1',
                                       replaced=replaced, timed_out=timed_out)
        return registry, adapter, close1008

    def test_timeout_with_healthy_incumbent_stops_reconnect(self):
        """在位仍 authenticated：owner 被正常服务，超时=默默拒绝——
        发 stop 终止重连（否则被顶替方每轮重启死而复生，9 分钟一轮
        挑战+抢注通知无限循环）"""
        registry, adapter, close1008 = self._run_abort(authenticated=True)
        registry.remove_pending.assert_called_once()
        registry._send_replaced_notification.assert_called_once_with('sock')
        registry._close_connection.assert_called_once_with('sock')
        close1008.assert_not_called()
        adapter.cancel_registration_wait.assert_called_once_with(
            'own_user', 'req-1')

    def test_recovery_failure_keeps_retry_even_with_incumbent(self):
        """赢家失联等失败恢复（timed_out=False）：恒 1008 重试——等待
        未到期且无新注册成功，不构成 owner 拒绝，在位健康不得改变
        恢复语义（评审 P2：曾把在位其他等待误停成永久断连）"""
        registry, adapter, close1008 = self._run_abort(
            authenticated=True, timed_out=False)
        registry.remove_pending.assert_called_once()
        registry._send_replaced_notification.assert_not_called()
        close1008.assert_called_once()
        self.assertEqual(close1008.call_args[0][1], 1008)

    def test_timeout_without_incumbent_keeps_retry(self):
        """无在位/在位已死：1008 退避重试——owner 只是把手机放边上，
        一次超时就放弃会让注册体验稀烂"""
        registry, adapter, close1008 = self._run_abort(authenticated=False)
        registry.remove_pending.assert_called_once()
        registry._send_replaced_notification.assert_not_called()
        close1008.assert_called_once()
        self.assertEqual(close1008.call_args[0][1], 1008)


if __name__ == '__main__':
    unittest.main()
