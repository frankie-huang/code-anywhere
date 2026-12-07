"""reply_to 归属校验测试（串群防护）

钉住 /gw/feishu/send 的行为：嵌套 agent（在 Claude 会话里跑 codex exec）会
继承父进程的 CODE_ANYWHERE_MESSAGE_ID，stop 卡片的 reply_to 指向父会话的
消息——飞书 reply API 按 message_id 定位落点，卡片会发到被回复消息所在的
会话（串群）。网关发送前用 MessageSessionStore 反查归属，与本次请求的
session_id 不一致即判定为继承脏值，改查 callback 侧 session 的
last_message_id 作为 reply_to（与 Shell 侧终端发起场景的 fallback 同源，
chat_id 变更时锚点被清除，权威源遵守锚点失效规则），使 message 模式链式
成组、thread 模式留在话题流；查不到（全新会话/attach 迁移后未发消息/
查询失败）置空，普通发送兜底。

正常续聊不误拦的依据：--print --resume 同 id 追加 transcript，用户消息的
映射 session 与 stop 卡片的 session_id 恒等（实测 87501dd0 会话自 2026-07-25
起同 id 延续）；嵌套子 agent 的 session 与父会话消息的映射必然不等。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers.feishu.gateway import handle_send_message  # noqa: E402

BINDING = {'owner_id': 'ou_owner', 'auth_token': 'tok'}
SESSION = 'sess_child'
PARENT_SESSION = 'sess_parent'
LATEST = 'om_latest'


def _request(reply_to='om_msg_1', session_id=SESSION, msg_type='card'):
    data = {
        'owner_id': 'ou_owner',
        'msg_type': msg_type,
        'content': {'card': {}},
        'session_id': session_id,
        'reply_to_message_id': reply_to,
    }
    return data


class _FakeService(object):
    def __init__(self):
        self.enabled = True
        self.reply_or_send_card = mock.MagicMock(return_value=(True, 'om_new'))
        self.remove_reaction = mock.MagicMock(return_value=(True, 1))

    @classmethod
    def get_instance(cls):
        return cls._instance


def _run(store_session_id, data, last_id=LATEST):
    """驱动 handle_send_message，MessageSessionStore 反查返回 store_session_id，
    callback 侧 last_message_id 查询返回 last_id"""
    store = mock.MagicMock()
    # get 返回 {'session_id': ...}；None 表示查不到映射
    store.get.return_value = (
        None if store_session_id is None else {'session_id': store_session_id})
    fake_service = _FakeService()
    _FakeService._instance = fake_service
    with mock.patch('stores.message_session_store.MessageSessionStore.get_instance',
                    mock.MagicMock(return_value=store)), \
         mock.patch('platforms.feishu_api.FeishuAPIService.get_instance',
                    mock.MagicMock(return_value=fake_service)), \
         mock.patch('handlers.feishu.gateway._get_last_message_id_from_callback',
                    mock.MagicMock(return_value=last_id)), \
         mock.patch('handlers.feishu.gateway._should_reply_in_thread',
                    mock.MagicMock(return_value=False)):
        result = handle_send_message(BINDING, data)
    return result, fake_service


class TestReplyToValidation(unittest.TestCase):
    """reply_to 归属校验"""

    def test_mismatched_owner_falls_back_to_last_message_id(self):
        """reply_to 归属父会话（嵌套继承脏值）→ 改用本会话 last_message_id，
        thread 模式留在话题流、message 模式链式成组"""
        result, svc = _run(PARENT_SESSION, _request())
        self.assertTrue(result[1].get('success'))
        self.assertEqual(result[1]['message_id'], 'om_new')   # 对外回传单个 id
        args, _ = svc.reply_or_send_card.call_args
        self.assertEqual(args[3], LATEST)

    def test_mismatched_owner_without_local_history_drops(self):
        """归属不一致且本会话无锚点（全新会话/attach 后未发消息/查询失败）
        → 置空兜底，普通发送到正确会话"""
        result, svc = _run(PARENT_SESSION, _request(), last_id='')
        self.assertTrue(result[1].get('success'))
        args, _ = svc.reply_or_send_card.call_args
        self.assertEqual(args[3], '')
        # receive_id 仍是 owner（未带 chat_id 时）
        self.assertEqual(args[1], 'ou_owner')
        # 无 reply 目标时不再触发 remove_reaction 副作用
        svc.remove_reaction.assert_not_called()

    def test_matching_owner_keeps_reply_to(self):
        """归属与本次 session 一致（正常续聊：resume 同 id）→ reply_to 保留"""
        result, svc = _run(SESSION, _request())
        self.assertTrue(result[1].get('success'))
        args, _ = svc.reply_or_send_card.call_args
        self.assertEqual(args[3], 'om_msg_1')

    def test_unknown_mapping_keeps_reply_to(self):
        """查不到映射（消息过期/跨网关/终端 fallback）→ 保留，
        维持 reply 失败降级的既有行为"""
        result, svc = _run(None, _request())
        self.assertTrue(result[1].get('success'))
        args, _ = svc.reply_or_send_card.call_args
        self.assertEqual(args[3], 'om_msg_1')

    def test_no_session_id_skips_validation(self):
        """请求不带 session_id（无比对基准）→ 不校验，保留"""
        data = _request(session_id='')
        result, svc = _run(PARENT_SESSION, data)
        self.assertTrue(result[1].get('success'))
        args, _ = svc.reply_or_send_card.call_args
        self.assertEqual(args[3], 'om_msg_1')

    def test_fallback_typing_removal_targets_local_message(self):
        """脏值回退后，remove_reaction 只作用于本会话消息，不碰脏 message_id"""
        result, svc = _run(PARENT_SESSION, _request())
        self.assertTrue(result[1].get('success'))
        svc.remove_reaction.assert_called_once_with(LATEST, 'Typing')


class TestServiceUnavailable(unittest.TestCase):
    """service 不可用：发送前早退，不落入「卡片失败降级文本」的无效路径"""

    def test_send_returns_early_when_service_disabled(self):
        fake_service = _FakeService()
        fake_service.enabled = False
        with mock.patch('platforms.feishu_api.FeishuAPIService.get_instance',
                        mock.MagicMock(return_value=fake_service)):
            result = handle_send_message(BINDING, _request())
        self.assertFalse(result[1]['success'])
        self.assertEqual(result[1]['error'], 'Feishu API service not enabled')
        fake_service.reply_or_send_card.assert_not_called()


class TestCardContentValidation(unittest.TestCase):
    """card content 形状校验：契约外形态在端点早退，不被 str() 洗成合法形状"""

    def test_list_content_rejected_at_endpoint(self):
        """list 传入：端点直接拒绝且不触达发送（曾以 \"['x']\" 形态漏到飞书）"""
        data = _request()
        data['content'] = ['x']
        result, svc = _run(None, data)
        self.assertFalse(result[1]['success'])
        self.assertEqual(result[1]['error'], 'card content must be dict')
        svc.reply_or_send_card.assert_not_called()


class TestOwnerPathTypePassthrough(unittest.TestCase):
    """无 chat_id 的 owner 路径：端点不再自己 detect，类型留空透传给原语"""

    def test_owner_id_type_left_empty_for_api_layer(self):
        result, svc = _run(None, _request())   # _request 不带 chat_id
        self.assertTrue(result[1]['success'])
        self.assertEqual(svc.reply_or_send_card.call_args[0][1:3],
                         ('ou_owner', ''))


class TestCardTypeAlias(unittest.TestCase):
    """卡片类型词表：card 为正名，interactive 为兼容旧 Shell 的过渡别名"""

    def test_interactive_alias_routes_to_card_branch(self):
        """msg_type=interactive 与 card 走同一卡片分支——词表统一前的
        Shell（feishu.sh）按飞书 API 词表发权限 / 通知卡片，别名兜住
        「旧 Shell + 新网关」的异步升级窗口（权限卡片是核心功能）"""
        result, svc = _run(None, _request(msg_type='interactive'))
        self.assertTrue(result[1]['success'])
        svc.reply_or_send_card.assert_called_once()


if __name__ == '__main__':
    unittest.main()
