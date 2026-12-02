"""飞书 /notify 壳通道测试（handlers/feishu/notify.py）

覆盖：非法命令的 usage 与合法命令回执均走 markdown 卡片通道
（receive_id/message_id 透传），markdown 成功时不回退 text；
卡片拒收时降级 text 发送。
解析与回执文案由 tests/test_command_core.py、test_notify_command.py 覆盖。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers.feishu import notify as feishu_notify  # noqa: E402
from handlers.feishu.message import _send_notice_message  # noqa: E402
from platforms.models import IMEvent, IMEventKind  # noqa: E402

CHAT_ID = 'oc_chat'
BINDING = {'_owner_id': 'ou_owner', 'callback_url': 'http://cb'}


def _event():
    ev = IMEvent(IMEventKind.MESSAGE)
    ev.owner_id = 'ou_owner'
    ev.sender_open_id = 'ou_owner'
    ev.chat_id = CHAT_ID
    ev.message_id = 'm1'
    ev.text = '/notify'
    return ev


def _sync_background():
    """将 usage 发送的后台调度替换为同步执行，测试可顺序断言"""
    return mock.patch.object(
        feishu_notify, 'run_in_background',
        side_effect=lambda func, args=(): func(*args))


class TestNotifyMarkdownChannel(unittest.TestCase):
    """/notify 回执走 markdown 卡片通道（列表/反引号可渲染）"""

    def test_parse_error_usage_via_markdown(self):
        with _sync_background():
            with mock.patch('handlers.outbound.reply_markdown',
                            return_value=(True, 'msg_1')) as md:
                with mock.patch('handlers.outbound.reply_text') as text:
                    feishu_notify._handle_notify_command(_event(), 'delay 30', BINDING)
        md.assert_called_once_with(feishu_notify._NOTIFY_USAGE, CHAT_ID, 'm1')
        text.assert_not_called()  # 卡片成功时不降级文本（防双发）

    def test_reply_via_markdown(self):
        with mock.patch.object(feishu_notify, 'exec_notify') as exec_notify:
            feishu_notify._handle_notify_command(_event(), 'status', BINDING)
        exec_notify.assert_called_once()
        self.assertEqual(exec_notify.call_args[0][:2], (BINDING, ('query',)))
        replier = exec_notify.call_args[0][2]
        # 回执样本含反引号/换行/缩进：锁定 markdown 载荷透传不变形
        sample = '- 通知模板：default\n- Hook 通知：\n  - prompt：`on`'
        with mock.patch('handlers.outbound.reply_markdown',
                        return_value=(True, 'msg_2')) as md:
            replier(sample)
        md.assert_called_once_with(sample, CHAT_ID, 'm1')

    def test_markdown_failure_falls_back_to_text(self):
        with mock.patch('handlers.outbound.reply_markdown',
                        return_value=(False, 'card rejected')):
            with mock.patch('handlers.outbound.reply_text',
                            return_value=(True, 'msg_3')) as text:
                _send_notice_message(CHAT_ID, '配置结果文案', 'm1')
        text.assert_called_once_with('配置结果文案', CHAT_ID, 'm1')


if __name__ == '__main__':
    unittest.main()
