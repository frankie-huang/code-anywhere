"""IM 出站门面（handlers/outbound.py）消息类型映射测试

业务入口 reply_text / reply_markdown 到 adapter.cb_send_message 的
msg_type 映射——cb 层合并成单一入口后，类型信息从方法名移到了参数，
门面是唯一注入点，传错类型（如回执误发 text）下游测试取文本时发现不了。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers import outbound  # noqa: E402

CHAT_ID = 'oc_chat'


class TestMessageTypeMapping(unittest.TestCase):
    """业务入口 → cb_send_message 的 msg_type 与参数透传"""

    def setUp(self):
        self.adapter = mock.MagicMock()
        self.adapter.cb_send_message.return_value = (True, 'om_1')
        patcher = mock.patch('handlers.outbound.get_im_adapter',
                             return_value=self.adapter)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reply_text_passes_text_type(self):
        ok, message_id = outbound.reply_text('纯文本', CHAT_ID, 'm1')
        self.assertEqual((ok, message_id), (True, 'om_1'))
        self.adapter.cb_send_message.assert_called_once_with(
            'text', '纯文本', CHAT_ID, 'm1')

    def test_reply_markdown_passes_markdown_type(self):
        ok, message_id = outbound.reply_markdown('**粗体**', CHAT_ID)
        self.assertEqual((ok, message_id), (True, 'om_1'))
        # message_id 省略时按默认空串透传（端点据此降级为直接发送）
        self.adapter.cb_send_message.assert_called_once_with(
            'markdown', '**粗体**', CHAT_ID, '')


if __name__ == '__main__':
    unittest.main()
