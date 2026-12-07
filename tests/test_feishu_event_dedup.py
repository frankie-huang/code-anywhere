"""飞书消息事件幂等去重测试（handle_feishu_request 入口）

事件订阅是 at-least-once：平台会重推同一 event_id，入口对消息事件按其
幂等去重（卡片回调不去重，响应体需重新执行才能拿到）。本测试锁定：
重复消息丢弃并返回成功、首次事件正常放行、URL 验证（无 event_id）
不受影响、卡片回调不受影响、token 校验失败的请求不占用 event_id、
处理抛异常时撤销登记（重推仍能被处理）、TTL 过期后同一 event_id
可再次通过；以及 CHAT_MEMBER 事件不去重、先同步失效再后台派发回填。
TTLCache 自身的读写 / 过期 / 上限 / add 原子性在 test_ttl_cache.py。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers.feishu import handle_feishu_request  # noqa: E402
from handlers.feishu import _message_dedup_cache  # noqa: E402
from platforms.models import IMEvent, IMEventKind  # noqa: E402


def _message_payload(event_id):
    """带 event_id 的消息事件原始载荷（最小形态）"""
    return {
        'schema': '2.0',
        'header': {
            'event_id': event_id,
            'event_type': 'im.message.receive_v1',
            'create_time': '1795430817756',
        },
        'event': {},
    }


def _parsed(kind, event_id=''):
    """构造 parse_event 的返回（IMEvent 最小形态）"""
    event = IMEvent(kind)
    event.event_id = event_id
    return event


class TestEventDedup(unittest.TestCase):

    def setUp(self):
        _message_dedup_cache.clear()

    def _handle_with_parse(self, data, parsed):
        """以指定 parse 返回调用入口，返回 (result, handle_msg_mock)

        result 是入口返回的 (handled, response)；handle_msg_mock 是
        _handle_message_event 的 mock（已 patch 掉真实业务处理）。
        """
        with mock.patch('handlers.feishu.get_im_adapter') as adapter:
            adapter.return_value.parse_event.return_value = parsed
            with mock.patch('handlers.feishu._handle_message_event') as handle_msg:
                result = handle_feishu_request(data, skip_token_validation=True)
        return result, handle_msg

    def test_duplicate_dropped(self):
        """同一 event_id 第二次投递丢弃并返回成功，消息处理只触发一次"""
        data = _message_payload('evt-1')
        # 两次投递各自解析出新对象（真实适配器如此），确保按 event_id 值判重
        first_event = _parsed(IMEventKind.MESSAGE, 'evt-1')
        first, h1 = self._handle_with_parse(data, first_event)
        second, h2 = self._handle_with_parse(data, _parsed(IMEventKind.MESSAGE, 'evt-1'))
        self.assertEqual(first, (True, {'success': True}))
        self.assertEqual(second, (True, {'success': True}))
        h1.assert_called_once_with(first_event)
        h2.assert_not_called()

    def test_dedup_key_from_im_event_not_raw_header(self):
        """去重键取 IMEvent.event_id：原始 header 的 event_id 与之不同时按后者判重"""
        data = _message_payload('raw-header-id')
        parsed = _parsed(IMEventKind.MESSAGE, 'parsed-id')
        self._handle_with_parse(data, parsed)
        # 同一 raw、不同 IMEvent.event_id → 不算重复
        _, h_other = self._handle_with_parse(data, _parsed(IMEventKind.MESSAGE, 'parsed-id-2'))
        h_other.assert_called_once()
        # 不同 raw、同一 IMEvent.event_id → 算重复
        _, h_same = self._handle_with_parse(_message_payload('another-raw'), parsed)
        h_same.assert_not_called()

    def test_card_action_not_deduplicated(self):
        """卡片回调不去重：重推重新执行处理器，各自返回响应体，缓存无登记"""
        data = _message_payload('evt-card')
        parsed = _parsed(IMEventKind.CARD_ACTION, 'evt-card')
        # 两次各返回不同响应，证明第二次是重新执行而非回放首次结果
        responses = [(True, {'toast': 'first'}), (True, {'toast': 'second'})]
        with mock.patch('handlers.feishu.get_im_adapter') as adapter:
            adapter.return_value.parse_event.return_value = parsed
            with mock.patch('handlers.feishu._handle_card_action', side_effect=responses) as card:
                first = handle_feishu_request(data, skip_token_validation=True)
                second = handle_feishu_request(data, skip_token_validation=True)
        self.assertEqual(first, responses[0])
        self.assertEqual(second, responses[1])
        self.assertEqual(card.call_count, 2)
        self.assertEqual(len(_message_dedup_cache), 0)

    def test_card_action_exception_propagates(self):
        """卡片回调处理器抛异常：原样冒出，不触过去重回滚（未登记）"""
        parsed = _parsed(IMEventKind.CARD_ACTION, 'evt-card-err')
        with mock.patch('handlers.feishu.get_im_adapter') as adapter:
            adapter.return_value.parse_event.return_value = parsed
            with mock.patch('handlers.feishu._handle_card_action', side_effect=RuntimeError('card')):
                with self.assertRaises(RuntimeError):
                    handle_feishu_request(_message_payload('x'), skip_token_validation=True)
        self.assertEqual(len(_message_dedup_cache), 0)

    def test_chat_member_event_invalidates_then_dispatches_refill(self):
        """CHAT_MEMBER 事件：标记订阅 → 同步失效 → 后台回填（不阻塞 ACK）；不去重；缺 chat_id 什么都不做"""
        # 四个名字都 patch 在 handlers.feishu，用同一个 parent 记录调用
        # 顺序：防止"先派发后失效"（派发线程先命中旧值再被清掉，回填落空）
        parent = mock.MagicMock()
        with mock.patch('handlers.feishu.run_in_background') as dispatch, \
                mock.patch('handlers.feishu.invalidate_group_member_cache') as invalidate, \
                mock.patch('handlers.feishu.get_group_member_count') as refill, \
                mock.patch('handlers.feishu.mark_member_event_subscribed') as mark:
            parent.attach_mock(mark, 'mark')
            parent.attach_mock(invalidate, 'invalidate')
            parent.attach_mock(dispatch, 'dispatch')
            parsed = _parsed(IMEventKind.CHAT_MEMBER, 'evt-mem')
            parsed.chat_id = 'oc_chat'
            with mock.patch('handlers.feishu.get_im_adapter') as adapter:
                adapter.return_value.parse_event.return_value = parsed
                first = handle_feishu_request(_message_payload('x'), skip_token_validation=True)
                # 同 event_id 再来一次：CHAT_MEMBER 不去重，再失效 + 派发一次
                second = handle_feishu_request(_message_payload('x'), skip_token_validation=True)
            self.assertEqual(first, (True, {'success': True}))
            self.assertEqual(second, (True, {'success': True}))
            # 每次事件：先标记订阅（长 TTL 依据），再失效，再派发回填
            self.assertEqual(parent.mock_calls, [
                mock.call.mark(),
                mock.call.invalidate('oc_chat'),
                mock.call.dispatch(refill, ('oc_chat',)),
                mock.call.mark(),
                mock.call.invalidate('oc_chat'),
                mock.call.dispatch(refill, ('oc_chat',)),
            ])
            refill.assert_not_called()
            self.assertEqual(len(_message_dedup_cache), 0)

            # 缺 chat_id：不标记、不失效、不派发
            invalidate.reset_mock()
            dispatch.reset_mock()
            mark.reset_mock()
            no_chat = _parsed(IMEventKind.CHAT_MEMBER, 'evt-mem-2')
            no_chat.chat_id = ''
            with mock.patch('handlers.feishu.get_im_adapter') as adapter:
                adapter.return_value.parse_event.return_value = no_chat
                result = handle_feishu_request(_message_payload('y'), skip_token_validation=True)
            self.assertEqual(result, (True, {'success': True}))
            mark.assert_not_called()
            invalidate.assert_not_called()
            dispatch.assert_not_called()

    def test_chat_member_event_dispatch_failure_still_acks(self):
        """派发失败（如无法起线程）：失效已生效、异常不冒出、仍 ACK 成功"""
        with mock.patch('handlers.feishu.invalidate_group_member_cache') as invalidate, \
                mock.patch('handlers.feishu.run_in_background', side_effect=RuntimeError('no thread')):
            parsed = _parsed(IMEventKind.CHAT_MEMBER, 'evt-mem')
            parsed.chat_id = 'oc_chat'
            with mock.patch('handlers.feishu.get_im_adapter') as adapter:
                adapter.return_value.parse_event.return_value = parsed
                with mock.patch('handlers.feishu.logger') as log:
                    result = handle_feishu_request(_message_payload('x'), skip_token_validation=True)
        self.assertEqual(result, (True, {'success': True}))
        invalidate.assert_called_once_with('oc_chat')
        log.exception.assert_called_once()

    def test_distinct_event_ids_pass_through(self):
        """不同 event_id 互不拦截"""
        _, h1 = self._handle_with_parse(
            _message_payload('evt-a'), _parsed(IMEventKind.MESSAGE, 'evt-a'))
        _, h2 = self._handle_with_parse(
            _message_payload('evt-b'), _parsed(IMEventKind.MESSAGE, 'evt-b'))
        h1.assert_called_once()
        h2.assert_called_once()

    def test_url_verification_unaffected(self):
        """URL 验证请求无 event_id，不进去重路径"""
        url_check = {'type': 'url_verification', 'challenge': 'abc'}
        result, handle_msg = self._handle_with_parse(url_check, _parsed(IMEventKind.VERIFICATION))
        self.assertEqual(result, (True, {'challenge': 'abc'}))
        handle_msg.assert_not_called()
        self.assertEqual(len(_message_dedup_cache), 0)

    def test_empty_event_id_skips_dedup(self):
        """IMEvent.event_id 为空时不去重（重复投递各处理一次），缓存无登记"""
        parsed = _parsed(IMEventKind.MESSAGE, '')
        _, h1 = self._handle_with_parse(_message_payload('x'), parsed)
        _, h2 = self._handle_with_parse(_message_payload('x'), parsed)
        h1.assert_called_once()
        h2.assert_called_once()
        self.assertEqual(len(_message_dedup_cache), 0)

    def test_invalid_token_does_not_claim_event_id(self):
        """token 校验失败不登记 event_id：其重推仍应被校验拦住而非当作重复放行"""
        data = _message_payload('evt-tok')
        parsed = _parsed(IMEventKind.MESSAGE, 'evt-tok')
        expected = (False, {'success': False, 'error': 'Invalid verification token'})
        with mock.patch('handlers.feishu.get_im_adapter') as adapter:
            adapter.return_value.parse_event.return_value = parsed
            with mock.patch('handlers.feishu._verify_token', return_value=False):
                first = handle_feishu_request(data)
                second = handle_feishu_request(data)
        self.assertEqual(first, expected)
        self.assertEqual(second, expected)
        self.assertEqual(len(_message_dedup_cache), 0)

    def test_invalid_token_rejected_even_if_event_id_registered(self):
        """已登记的 event_id 携带无效 token 重投：仍被鉴权拦住，不走重复放行"""
        data = _message_payload('evt-tok-registered')
        with mock.patch('handlers.feishu.get_im_adapter') as adapter:
            adapter.return_value.parse_event.return_value = _parsed(IMEventKind.MESSAGE, 'evt-tok-registered')
            with mock.patch('handlers.feishu._verify_token', return_value=False):
                # 先登记（跳过校验），再带无效 token 重投
                with mock.patch('handlers.feishu._handle_message_event'):
                    handle_feishu_request(data, skip_token_validation=True)
                result = handle_feishu_request(data)
        self.assertEqual(result, (False, {'success': False, 'error': 'Invalid verification token'}))

    def test_handler_exception_releases_claim_for_retry(self):
        """处理抛异常时撤销登记：异常冒出，且平台重推能再次进入处理而非被当作重复"""
        data = _message_payload('evt-retry')
        parsed = _parsed(IMEventKind.MESSAGE, 'evt-retry')
        with mock.patch('handlers.feishu.get_im_adapter') as adapter:
            adapter.return_value.parse_event.return_value = parsed
            with mock.patch('handlers.feishu._handle_message_event',
                            side_effect=[RuntimeError('boom'), None]) as handle_msg:
                with self.assertRaises(RuntimeError):
                    handle_feishu_request(data, skip_token_validation=True)
                # 重推：不应被当作重复丢弃
                result = handle_feishu_request(data, skip_token_validation=True)
        self.assertEqual(result, (True, {'success': True}))
        self.assertEqual(handle_msg.call_count, 2)

    def test_expired_entry_lets_event_through(self):
        """TTL 过期后同一 event_id 视为新事件（推进时钟，两次共用同一缓存）"""
        data = _message_payload('evt-expire')
        parsed = _parsed(IMEventKind.MESSAGE, 'evt-expire')
        with mock.patch('utils.ttl_cache.time.time', return_value=1000.0) as clock:
            _, h1 = self._handle_with_parse(data, parsed)
            # 推进到 TTL 之外
            clock.return_value = 1000.0 + _message_dedup_cache.ttl + 1
            _, h2 = self._handle_with_parse(data, parsed)
        h1.assert_called_once()
        h2.assert_called_once()


if __name__ == '__main__':
    unittest.main()
