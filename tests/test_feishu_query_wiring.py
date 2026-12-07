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

from handlers.feishu import group  # noqa: E402
import handlers.feishu as feishu_handlers  # noqa: E402
from platforms.models import IMEvent, IMEventKind  # noqa: E402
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


class TestGroupMessageFilter(unittest.TestCase):
    """_handle_message_event 的多人群过滤决策：拿不到人数按多人群（要求 @bot）"""

    def setUp(self):
        self.binding = {'_owner_id': 'owner', 'session_mode': 'group', 'default_chat_dir': '/tmp'}
        # 群内有自己的 session：不走协作者分支
        gs_store = mock.MagicMock()
        gs_store.get.return_value = {'session_id': 's'}
        # 过滤之后的终点：命令解析（真实，'hello' 不是命令）→ 未路由 →
        # 默认聊天目录分支。走到这里说明消息未被过滤拦截
        patches = [
            mock.patch('handlers.feishu._log_message_event'),
            mock.patch('handlers.feishu.find_binding', return_value=self.binding),
            mock.patch('stores.group_session_store.GroupSessionStore.get_instance',
                       return_value=gs_store),
            mock.patch('handlers.feishu.SessionFacade.resolve_from_message',
                       return_value={'source': 'unresolved', 'session_id': '', 'project_dir': ''}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        downstream_patch = mock.patch.object(feishu_handlers, '_handle_default_chat_message')
        self.downstream = downstream_patch.start()
        self.addCleanup(downstream_patch.stop)

    def _run(self, member_count, is_at_bot=False):
        """构造群消息事件并执行 _handle_message_event，返回 get_group_member_count 的 mock"""
        event = IMEvent(IMEventKind.MESSAGE)
        event.chat_id = CHAT_ID
        event.chat_type = 'group'
        event.message_id = 'om_x'
        event.text = 'hello'
        event.is_at_bot = is_at_bot
        event.sender_user_id = 'ou_user'
        event.sender_id_values = ['ou_user']
        with mock.patch('handlers.feishu.get_group_member_count', return_value=member_count) as get_count:
            feishu_handlers._handle_message_event(event)
        return get_count

    def test_single_person_group_passes_non_at_message(self):
        """单人群：未 @bot 的消息放行（按本群 chat_id 查人数）"""
        get_count = self._run(member_count=1)
        get_count.assert_called_once_with(CHAT_ID)
        self.downstream.assert_called_once()

    def test_multi_person_group_ignores_non_at_message(self):
        """多人群：未 @bot 的消息被拦截"""
        get_count = self._run(member_count=2)
        get_count.assert_called_once_with(CHAT_ID)
        self.downstream.assert_not_called()

    def test_unknown_count_defaults_to_ignore(self):
        """拿不到人数：按多人群处理，未 @bot 的消息被拦截并打 WARNING"""
        with mock.patch('handlers.feishu.logger') as log:
            get_count = self._run(member_count=None)
        get_count.assert_called_once_with(CHAT_ID)
        self.downstream.assert_not_called()
        log.warning.assert_called_once()

    def test_at_bot_bypasses_filter(self):
        """@bot 的消息不查人数、直接放行"""
        get_count = self._run(member_count=2, is_at_bot=True)
        get_count.assert_not_called()
        self.downstream.assert_called_once()


class TestGroupMemberCount(unittest.TestCase):
    """group.get_group_member_count / invalidate_group_member_cache：查询缓存与失效"""

    def setUp(self):
        group._group_member_cache.clear()
        group._member_event_subscribed = False
        self.adapter = mock.create_autospec(FeishuAdapter, instance=True)
        patched = mock.patch('handlers.feishu.group.get_im_adapter',
                             return_value=self.adapter)
        patched.start()
        self.addCleanup(patched.stop)

    def test_reads_count(self):
        self.adapter.chat_member_count.return_value = 1
        self.assertEqual(group.get_group_member_count(CHAT_ID), 1)

    def test_cached_after_success(self):
        self.adapter.chat_member_count.return_value = 2
        group.get_group_member_count(CHAT_ID)
        group.get_group_member_count(CHAT_ID)
        self.adapter.chat_member_count.assert_called_once()

    def test_failure_returns_none_and_not_cached(self):
        """原语失败：返回 None、不写缓存（缓存长度仍为 0，不占用容量）——下次重试"""
        self.adapter.chat_member_count.return_value = None
        self.assertIsNone(group.get_group_member_count(CHAT_ID))
        self.assertEqual(len(group._group_member_cache), 0)
        self.assertIsNone(group.get_group_member_count(CHAT_ID))
        self.assertEqual(self.adapter.chat_member_count.call_count, 2)

    def test_primitive_exception_returns_none_not_raised(self):
        """原语抛异常：getter 兜住返回 None（消息路径要能走到降级分支）、记 ERROR、不缓存"""
        self.adapter.chat_member_count.side_effect = [RuntimeError('boom'), 2]
        with mock.patch('handlers.feishu.group.logger') as log:
            self.assertIsNone(group.get_group_member_count(CHAT_ID))   # 不应抛出
        log.exception.assert_called_once()
        self.assertEqual(len(group._group_member_cache), 0)
        # 未缓存：下次重试拿到 2
        self.assertEqual(group.get_group_member_count(CHAT_ID), 2)
        self.assertEqual(self.adapter.chat_member_count.call_count, 2)

    def test_invalidate_forces_requery(self):
        """进群前缓存 1 人；失效后下条消息重查得 2 人，按多人群处理"""
        self.adapter.chat_member_count.side_effect = [1, 2]
        self.assertEqual(group.get_group_member_count(CHAT_ID), 1)
        group.invalidate_group_member_cache(CHAT_ID)
        self.assertEqual(group.get_group_member_count(CHAT_ID), 2)
        self.assertEqual(self.adapter.chat_member_count.call_count, 2)

    def test_invalidate_unknown_chat_is_noop(self):
        """失效未缓存的群：不抛、不查询"""
        group.invalidate_group_member_cache('oc_never_seen')
        self.adapter.chat_member_count.assert_not_called()
        self.assertEqual(len(group._group_member_cache), 0)


class TestSubscribedTtl(unittest.TestCase):
    """TTL 按部署是否收到过成员事件：未订阅 60s、已订阅一天"""

    def setUp(self):
        group._group_member_cache.clear()
        group._member_event_subscribed = False
        self.adapter = mock.create_autospec(FeishuAdapter, instance=True)
        patched = mock.patch('handlers.feishu.group.get_im_adapter',
                             return_value=self.adapter)
        patched.start()
        self.addCleanup(patched.stop)

    def test_cold_query_expires_after_default_ttl(self):
        """未订阅：冷查写入 60s 内命中、60s 后过期（升级前行为）"""
        self.adapter.chat_member_count.return_value = 1
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            self.assertEqual(group.get_group_member_count(CHAT_ID), 1)
            clock.return_value = 1059.0
            self.assertEqual(group.get_group_member_count(CHAT_ID), 1)
            self.adapter.chat_member_count.assert_called_once()
            clock.return_value = 1060.0
            self.assertEqual(group.get_group_member_count(CHAT_ID), 1)
        self.assertEqual(self.adapter.chat_member_count.call_count, 2)

    def test_subscribed_cold_query_lives_one_day(self):
        """已订阅：冷查写入一天后才过期，期间命中不查询"""
        group.mark_member_event_subscribed()
        self.adapter.chat_member_count.return_value = 1
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            self.assertEqual(group.get_group_member_count(CHAT_ID), 1)
            clock.return_value = 1061.0
            self.assertEqual(group.get_group_member_count(CHAT_ID), 1)
            self.adapter.chat_member_count.assert_called_once()
            clock.return_value = 1000.0 + group._MEMBER_EVENT_SUBSCRIBED_TTL + 1
            group.get_group_member_count(CHAT_ID)
        self.assertEqual(self.adapter.chat_member_count.call_count, 2)

    def test_subscribed_persists_after_expiry(self):
        """已订阅：长 TTL 到期后再次冷查仍写长 TTL（不会退化回 60s）"""
        group.mark_member_event_subscribed()
        self.adapter.chat_member_count.return_value = 1
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            group.get_group_member_count(CHAT_ID)
            clock.return_value = 1000.0 + group._MEMBER_EVENT_SUBSCRIBED_TTL + 1
            group.get_group_member_count(CHAT_ID)          # 第二次冷查
            clock.return_value += 61.0                     # 过了 60s
            group.get_group_member_count(CHAT_ID)          # 应命中
        self.assertEqual(self.adapter.chat_member_count.call_count, 2)

    def test_invalidation_then_refill_keeps_long_ttl(self):
        """已订阅：事件失效后回填（经 get_group_member_count）仍是长 TTL"""
        group.mark_member_event_subscribed()
        self.adapter.chat_member_count.side_effect = [1, 2]
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            group.get_group_member_count(CHAT_ID)
            group.invalidate_group_member_cache(CHAT_ID)
            self.assertEqual(group.get_group_member_count(CHAT_ID), 2)
            clock.return_value = 1000.0 + 86400 - 1
            self.assertEqual(group.get_group_member_count(CHAT_ID), 2)
        self.assertEqual(self.adapter.chat_member_count.call_count, 2)


if __name__ == '__main__':
    unittest.main()
