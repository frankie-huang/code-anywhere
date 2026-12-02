"""飞书身份 / 群信息查询 → adapter 的接线测试

bot 身份（get_bot_open_id）与群成员数（chat_member_count）此前由
handlers 直取 FeishuAPIService 读取，收口为 adapter 契约后——
本文件钉住：两个契约的成败映射、消费方的降级分支，以及
get_gateway_metadata 不再反向调 handlers（特许边消除）。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers.feishu import utils  # noqa: E402
from platforms.feishu_adapter import FeishuAdapter  # noqa: E402

CHAT_ID = 'oc_chat'


def _service(**attrs):
    """可用的 FeishuAPIService 替身（adapter 经 enabled 判可用）"""
    service = mock.MagicMock()
    service.enabled = True
    for k, v in attrs.items():
        setattr(service, k, v)
    return service


class TestBotOpenId(unittest.TestCase):
    """get_bot_open_id：服务不可用 / 字段为 None 均归一为空串"""

    def test_reads_from_service(self):
        with mock.patch.object(FeishuAdapter, '_service',
                               return_value=_service(bot_open_id='ou_bot')):
            self.assertEqual(FeishuAdapter().get_bot_open_id(), 'ou_bot')

    def test_empty_when_service_unavailable(self):
        with mock.patch.object(FeishuAdapter, '_service', return_value=None):
            self.assertEqual(FeishuAdapter().get_bot_open_id(), '')

    def test_empty_when_field_missing(self):
        with mock.patch.object(FeishuAdapter, '_service',
                               return_value=_service(bot_open_id=None)):
            self.assertEqual(FeishuAdapter().get_bot_open_id(), '')

    def test_gateway_metadata_uses_own_contract(self):
        """get_gateway_metadata 经自身契约取值，不再反向调 handlers"""
        adapter = FeishuAdapter()
        with mock.patch.object(adapter, 'get_bot_open_id', return_value='ou_bot'):
            self.assertEqual(adapter.get_gateway_metadata(), {'bot_open_id': 'ou_bot'})
        with mock.patch.object(adapter, 'get_bot_open_id', return_value=''):
            self.assertEqual(adapter.get_gateway_metadata(), {})


class TestChatMemberCount(unittest.TestCase):
    """chat_member_count：服务不可用 / 查询失败 / 值无效均为 None"""

    def _count(self, service):
        with mock.patch.object(FeishuAdapter, '_service', return_value=service):
            return FeishuAdapter().chat_member_count(CHAT_ID)

    def test_reads_user_count(self):
        """飞书实际返回字符串形态的 user_count"""
        service = _service()
        service.get_chat_info.return_value = (True, {'user_count': '3'})
        self.assertEqual(self._count(service), 3)
        service.get_chat_info.assert_called_once_with(CHAT_ID)

    def test_none_when_service_unavailable(self):
        self.assertIsNone(self._count(None))

    def test_none_when_query_fails(self):
        service = _service()
        service.get_chat_info.return_value = (False, 'err')
        self.assertIsNone(self._count(service))

    def test_none_when_value_invalid(self):
        for bad in ({'user_count': 'abc'}, {'user_count': None}, {}):
            service = _service()
            service.get_chat_info.return_value = (True, bad)
            self.assertIsNone(self._count(service), bad)

    def test_missing_field_is_failure(self):
        """缺 user_count 字段按失败（None）：按 0 会让调用方判为单人群、
        不再要求 @bot，与失败安全降级方向相反（原 get(…, '0') 是 fail-open）"""
        service = _service()
        service.get_chat_info.return_value = (True, {})
        self.assertIsNone(self._count(service))


class TestMultiPersonGroup(unittest.TestCase):
    """_is_multi_person_group：成员数经原语；失败降级为多人群且不缓存"""

    def setUp(self):
        utils._group_member_cache.clear()
        self.adapter = mock.create_autospec(FeishuAdapter, instance=True)
        patched = mock.patch('handlers.feishu.utils.get_im_adapter',
                             return_value=self.adapter)
        patched.start()
        self.addCleanup(patched.stop)

    def test_single_person_group(self):
        self.adapter.chat_member_count.return_value = 1
        self.assertFalse(utils._is_multi_person_group(CHAT_ID))

    def test_multi_person_group(self):
        self.adapter.chat_member_count.return_value = 2
        self.assertTrue(utils._is_multi_person_group(CHAT_ID))

    def test_cached_after_success(self):
        self.adapter.chat_member_count.return_value = 2
        utils._is_multi_person_group(CHAT_ID)
        utils._is_multi_person_group(CHAT_ID)
        self.adapter.chat_member_count.assert_called_once()

    def test_failure_defaults_to_multi_and_not_cached(self):
        """原语失败：按多人群处理（要求 @bot），且不缓存——下次重试"""
        self.adapter.chat_member_count.return_value = None
        self.assertTrue(utils._is_multi_person_group(CHAT_ID))
        self.assertTrue(utils._is_multi_person_group(CHAT_ID))
        self.assertEqual(self.adapter.chat_member_count.call_count, 2)


if __name__ == '__main__':
    unittest.main()
