"""飞书编排层 → adapter 原语的接线测试

message.py 的 typing 标记、服务可用性判定与文本 / 卡片发送全部收口到
adapter 原语（add_typing / service_ready / send_message），群操作的
服务可用性早退也统一走 service_ready——这些函数此前零直接测试，
本文件钉住编排层到原语的接线：调用落点、分支走向、不可用时早退、
返回值映射。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers.feishu import group  # noqa: E402
from handlers.feishu import message as msg  # noqa: E402
from platforms.feishu_adapter import FeishuAdapter  # noqa: E402
from services import group_maintenance  # noqa: E402

CHAT_ID = 'oc_chat'


def _adapter(ready=True):
    """按 FeishuAdapter 规格构造的假 adapter，可控服务可用性

    用 autospec 而非 spec：spec 只校验属性存在，autospec 校验方法签名的
    参数个数与关键字名（形参增删、关键字改名时调用直接 TypeError）。位置
    参数的顺序对应它校验不了（mock 不检查类型注解），那要靠穿透用例
    （TestSendPrimitives.test_text_primitive_end_to_end）
    """
    adapter = mock.create_autospec(FeishuAdapter, instance=True)
    adapter.service_ready.return_value = ready
    adapter.add_typing.return_value = (True, '')
    return adapter


def _wire(testcase, adapter):
    """message 模块的 adapter 读取点指向假 adapter"""
    patched = mock.patch('handlers.feishu.message.get_im_adapter',
                         return_value=adapter)
    patched.start()
    testcase.addCleanup(patched.stop)


class _Wired(unittest.TestCase):
    """公共环境：adapter 读取点 + 文本发送替换（多数用例只关心 typing 落点）"""

    def setUp(self):
        self.adapter = _adapter()
        _wire(self, self.adapter)
        patched = mock.patch.object(msg, '_send_text_message',
                                    return_value=(True, 'om_new'))
        patched.start()
        self.addCleanup(patched.stop)


class TestAddTypingReaction(_Wired):
    """_add_typing_reaction：后台任务入口，落点在 adapter.add_typing"""

    def test_calls_primitive(self):
        msg._add_typing_reaction('om_card')
        self.adapter.add_typing.assert_called_once_with(message_id='om_card')

    def test_skips_empty_id(self):
        """空 ID 不碰原语（service 层也会拒，但此处不应发起）"""
        msg._add_typing_reaction('')
        self.adapter.add_typing.assert_not_called()


class TestErrorNotification(_Wired):
    """_send_error_notification：服务不可用早退，可用才发"""

    def test_skipped_when_not_ready(self):
        self.adapter.service_ready.return_value = False
        msg._send_error_notification(CHAT_ID, 'boom')
        msg._send_text_message.assert_not_called()

    def test_sent_when_ready(self):
        msg._send_error_notification(CHAT_ID, 'boom')
        msg._send_text_message.assert_called_once()


class TestProcessingTyping(_Wired):
    """_send_session_result_notification 的 processing 分支：typing 落点与回退"""

    def _notify(self, **kwargs):
        return msg._send_session_result_notification(
            CHAT_ID, {'status': 'processing'}, '/proj', **kwargs)

    def test_new_session_typing_on_sent_message(self):
        """新建会话：发文本通知，typing 打在新发出的消息上"""
        self._notify(is_new=True)
        msg._send_text_message.assert_called_once()
        self.adapter.add_typing.assert_called_once_with(message_id='om_new')

    def test_continue_session_typing_on_quoted_message(self):
        """继续会话：typing 打在用户消息上，成功则不发文本（轻量）"""
        self._notify(is_new=False, reply_to='om_user')
        msg._send_text_message.assert_not_called()
        self.adapter.add_typing.assert_called_once_with(message_id='om_user')

    def test_continue_session_falls_back_when_typing_fails(self):
        """继续会话但 typing 失败：回退发送文本通知"""
        self.adapter.add_typing.return_value = (False, 'failed')
        self._notify(is_new=False, reply_to='om_user')
        msg._send_text_message.assert_called_once()


class TestSendPrimitives(unittest.TestCase):
    """文本 / 卡片发送：编排层到原语 send_message 的接线与返回值映射"""

    def setUp(self):
        self.adapter = _adapter()
        _wire(self, self.adapter)

    def test_text_routes_to_text_primitive(self):
        """reply_to 省略时按空串透传，in_thread 作为平台选项透传给原语"""
        self.adapter.send_message.return_value = (True, ['om_t'])
        self.assertEqual(msg._send_text_message(CHAT_ID, 'hi', reply_in_thread=True),
                         (True, 'om_t'))
        self.adapter.send_message.assert_called_once_with(
            'text', 'hi', CHAT_ID, '', in_thread=True)

    def test_text_failure_maps_to_empty_id(self):
        """原语失败（第二项为原因串）映射为 (False, '')，不把原因串当消息 ID"""
        self.adapter.send_message.return_value = (False, 'Feishu API service not enabled')
        self.assertEqual(msg._send_text_message(CHAT_ID, 'hi'), (False, ''))

    def test_text_primitive_end_to_end(self):
        """穿透到 service 层：真实 adapter，钉住编排 → 原语 → 平台 API 的
        位置参数对应（mock adapter 只能钉调用点字面，钉不住顺序）"""
        service = mock.MagicMock()
        service.reply_or_send_text.return_value = (True, 'om_t')
        with mock.patch.object(FeishuAdapter, '_service', return_value=service), \
             mock.patch('handlers.feishu.message.get_im_adapter',
                        return_value=FeishuAdapter()):
            self.assertEqual(msg._send_text_message(CHAT_ID, 'hi', 'om_r'),
                             (True, 'om_t'))
        service.reply_or_send_text.assert_called_once_with(
            'hi', CHAT_ID, '', 'om_r', False)   # 类型留空，API 层自动检测

    def test_card_routes_to_card_primitive(self):
        """卡片 dict 直传原语（序列化在原语内），锚点按位置透传"""
        self.adapter.send_message.return_value = (True, ['om_c'])
        msg._send_users_status_card(CHAT_ID, {'k': 1}, 'om_r')
        self.adapter.send_message.assert_called_once_with(
            'card', {'k': 1}, CHAT_ID, 'om_r')


class TestGroupEarlyExit(unittest.TestCase):
    """群操作的服务不可用早退：统一走 service_ready，不碰 store / 不分配 seq"""

    def test_create_group_skips_when_not_ready(self):
        """建群：服务不可用在分配 seq 之前早退（免白跳号）"""
        group_store = mock.MagicMock()
        with mock.patch('handlers.feishu.group.get_im_adapter',
                        return_value=_adapter(ready=False)), \
             mock.patch('stores.group_chat_store.GroupChatStore.get_instance',
                        return_value=group_store), \
             mock.patch('stores.group_session_store.GroupSessionStore.get_instance',
                        return_value=mock.MagicMock()):
            result = group.create_group_chat_and_record('ou_o', '', '/proj', '')
        self.assertEqual(result, (False, 'Feishu API service not enabled'))
        group_store.allocate.assert_not_called()

    def test_dissolve_reports_not_ready(self):
        """批量解散：服务不可用时不碰 store，每个群记 failed（函数内 import，
        patch 源头的工厂）"""
        with mock.patch('platforms.get_im_adapter',
                        return_value=_adapter(ready=False)), \
             mock.patch('stores.group_chat_store.GroupChatStore.get_instance') as store:
            result = group_maintenance.batch_dissolve_groups(
                {'_owner_id': 'ou_o'}, ['oc_1', 'oc_2'])
        self.assertEqual([f['error'] for f in result['failed']],
                         ['service not ready'] * 2)
        store.assert_not_called()


if __name__ == '__main__':
    unittest.main()
