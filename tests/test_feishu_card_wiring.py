"""飞书卡片类编排 → adapter 原语的接线测试

mute 列表卡 / 新建会话卡 / 授权卡（HTTP、WS）/ 管理员通知卡此前都直取
FeishuAPIService 发卡片，收口到 adapter.send_message('card', …) 后这些
函数零直接测试——本文件钉住接线：不可用时早退、卡片 dict 直传、接收者
与锚点按位置透传、管理员通知不再依赖调用方传 service。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers.feishu import authorization as auth  # noqa: E402
from handlers.feishu import command  # noqa: E402
from handlers.feishu import mute  # noqa: E402
from platforms.feishu_adapter import FeishuAdapter  # noqa: E402

CHAT_ID = 'oc_chat'
# owner / 管理员用 user_id 格式（FEISHU_OWNER_ID 配置约束：不能是 ou_/oc_/on_/邮箱）
OWNER = 'owner1'
ADMIN = 'admin2'


def _adapter():
    """按 FeishuAdapter 规格构造的假 adapter（autospec 校验方法签名）"""
    adapter = mock.create_autospec(FeishuAdapter, instance=True)
    adapter.service_ready.return_value = True
    adapter.send_message.return_value = (True, ['om_card'])
    return adapter


class _CardWired(unittest.TestCase):
    """公共环境：三个模块的 adapter 读取点指向同一假 adapter"""

    ADAPTER_TARGETS = ('handlers.feishu.mute.get_im_adapter',
                       'handlers.feishu.command.get_im_adapter',
                       'handlers.feishu.authorization.get_im_adapter')

    def setUp(self):
        self.adapter = _adapter()
        for target in self.ADAPTER_TARGETS:
            patched = mock.patch(target, return_value=self.adapter)
            patched.start()
            self.addCleanup(patched.stop)

    def _sent_card(self):
        """断言恰好发送一次，返回该次调用的 (args, kwargs)"""
        self.adapter.send_message.assert_called_once()
        return self.adapter.send_message.call_args


class TestMuteListCard(_CardWired):
    """_send_mute_list_card：静音列表卡经原语发送，不可用早退"""

    def _run(self):
        with mock.patch.object(mute.SessionFacade, 'list_muted',
                               return_value={'sessions': [], 'dirs': [
                                   {'project_dir': '/a', 'status': 'muted',
                                    'muted_at': 1700000000}]}):
            mute._send_mute_list_card({'_owner_id': OWNER}, CHAT_ID, 'om_r')

    def test_routes_to_card_primitive(self):
        self._run()
        args, kwargs = self._sent_card()
        self.assertEqual(args[0], 'card')
        self.assertEqual(args[2:], (CHAT_ID, 'om_r'))
        self.assertEqual(kwargs, {})
        self.assertIsInstance(args[1], dict)

    def test_skipped_when_not_ready(self):
        self.adapter.service_ready.return_value = False
        self._run()
        self.adapter.send_message.assert_not_called()


class TestAuthorizationCard(_CardWired):
    """HTTP / WS 授权卡：发到 owner（类型留空交 API 层检测），管理员通知不再传 service"""

    def setUp(self):
        super().setUp()
        patched = mock.patch.object(auth, '_notify_admin_of_registration')
        self.notify_admin = patched.start()
        self.addCleanup(patched.stop)

    def test_http_card_sent_to_owner(self):
        """卡片 dict 直传、接收者为 owner；类型留空由 API 层按 user_id 前缀规则检测"""
        auth._send_authorization_card(OWNER, '1.2.3.4', 'http://cb')
        args, kwargs = self._sent_card()
        self.assertEqual(args[0], 'card')
        self.assertIsInstance(args[1], dict)
        self.assertEqual(args[2:], (OWNER,))
        self.assertEqual(kwargs, {})

    def test_ws_card_sent_to_owner_and_returns_send_result(self):
        """WS 授权卡同样发到 owner（dict 直传），返回值跟随发送成败，
        管理员通知沿用新签名（无 service）并带隧道地址参数"""
        self.assertTrue(auth._send_ws_authorization_card(
            OWNER, 'req-1', '1.2.3.4', '标题', '正文'))
        args, _ = self._sent_card()
        self.assertEqual(args[0], 'card')
        self.assertIsInstance(args[1], dict)
        self.assertEqual(args[2], OWNER)
        self.notify_admin.assert_called_once_with(
            requester_id=OWNER, client_ip='1.2.3.4',
            callback_url='WS 隧道 (1.2.3.4)', old_callback_url='')
        self.adapter.send_message.reset_mock()
        self.adapter.send_message.return_value = (False, 'rejected')
        self.assertFalse(auth._send_ws_authorization_card(
            OWNER, 'req-1', '1.2.3.4', '标题', '正文'))

    def test_owner_card_type_left_empty_for_api_layer(self):
        """穿透到 service：发给 user_id 格式的 owner 时类型透传空串
        （检测只在 feishu_api 的 send_* 一处，按前缀得 user_id）"""
        service = mock.MagicMock()
        service.reply_or_send_card.return_value = (True, 'om_c')
        with mock.patch.object(FeishuAdapter, '_service', return_value=service), \
             mock.patch('handlers.feishu.authorization.get_im_adapter',
                        return_value=FeishuAdapter()):
            auth._send_authorization_card(OWNER, '1.2.3.4', 'http://cb')
        service.reply_or_send_card.assert_called_once()
        self.assertEqual(service.reply_or_send_card.call_args[0][1:3], (OWNER, ''))

    def test_admin_notified_with_full_shape(self):
        """管理员通知的完整调用形状：无 service 参数（原语自取 adapter）"""
        auth._send_authorization_card(OWNER, '1.2.3.4', 'http://cb')
        self.notify_admin.assert_called_once_with(
            requester_id=OWNER, client_ip='1.2.3.4',
            callback_url='http://cb', old_callback_url='')

    def test_skipped_when_not_ready(self):
        self.adapter.service_ready.return_value = False
        auth._send_authorization_card(OWNER, '1.2.3.4', 'http://cb')
        self.assertFalse(auth._send_ws_authorization_card(
            OWNER, 'req-1', '1.2.3.4', '标题', '正文'))
        self.adapter.send_message.assert_not_called()


class TestAdminNotify(_CardWired):
    """_notify_admin_of_registration：管理员非请求者本人时发卡到管理员"""

    def test_sent_to_admin(self):
        with mock.patch('config.FEISHU_OWNER_ID', ADMIN):
            auth._notify_admin_of_registration(OWNER, '1.2.3.4', 'http://cb')
        args, _ = self._sent_card()
        self.assertEqual(args[0], 'card')
        self.assertIsInstance(args[1], dict)
        self.assertEqual(args[2], ADMIN)

    def test_skipped_when_requester_is_admin(self):
        with mock.patch('config.FEISHU_OWNER_ID', ADMIN):
            auth._notify_admin_of_registration(ADMIN, '1.2.3.4', 'http://cb')
        self.adapter.send_message.assert_not_called()


class TestNewSessionCard(_CardWired):
    """_send_new_session_card：目录选择卡经原语发送，话题选项透传"""

    def test_routes_to_card_primitive(self):
        binding = {'auth_token': 't', 'callback_url': 'http://cb',
                   'claude_commands': ['claude']}
        with mock.patch.object(command, '_fetch_recent_dirs_from_callback',
                               return_value=[]), \
             mock.patch.object(command, '_should_reply_in_thread',
                               return_value=True):
            command._send_new_session_card(binding, OWNER, CHAT_ID, 'om_m',
                                           'group', '/proj', 'hi')
        args, kwargs = self._sent_card()
        self.assertEqual(args[0], 'card')
        self.assertIsInstance(args[1], dict)
        self.assertEqual(args[2:], (CHAT_ID, 'om_m'))
        self.assertEqual(kwargs, {'in_thread': True})

    def test_skipped_when_not_ready(self):
        self.adapter.service_ready.return_value = False
        command._send_new_session_card({'auth_token': 't'}, OWNER, CHAT_ID, 'om_m',
                                       'group', '/proj', 'hi')
        self.adapter.send_message.assert_not_called()


if __name__ == '__main__':
    unittest.main()
