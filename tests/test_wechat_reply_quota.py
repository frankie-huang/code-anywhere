"""微信回复配额影子计数测试

覆盖三层：ReplyQuotaTracker 纯逻辑（上限判定 / 入站重置 / 配流隔离）、
adapter.send_message('text') 配额集成（达上限随发一次提醒 / 超限后放行由上游
裁决 / 分片跨上限 / 提醒失败不影响业务）、dispatch 入站重置（含非
owner 不重置）。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from platforms.wechat_adapter import WeChatAdapter  # noqa: E402
from platforms.wechat_listener_registry import (  # noqa: E402
    TokenListener, token_fingerprint)
from platforms.wechat_reply_quota import (  # noqa: E402
    ReplyQuotaTracker, REPLY_QUOTA_LIMIT, QUOTA_NOTICE_TEXT)

OWNER = 'own_user@im.wechat'
TOKEN = 'IMT'
KEY = (OWNER, token_fingerprint(TOKEN))


def _make_listener():
    """真 TokenListener + mock client（直驱发送/编排路径不起线程）"""
    listener = TokenListener(
        OWNER, TOKEN, '',
        on_message=lambda l, m: None, on_error=lambda l, r: True,
        on_exit=lambda l: None)
    listener.client = mock.MagicMock()
    listener.client.send_message.return_value = {
        'ret': 0, 'errcode': 0, 'message_id': 100}
    return listener


class TestReplyQuotaTracker(unittest.TestCase):
    """纯逻辑：上限判定、入站重置、配流隔离"""

    def setUp(self):
        self.tracker = ReplyQuotaTracker(limit=4)

    def test_last_slot_flagged_once_per_window(self):
        """满额起：limit-1 条普通，第 limit 条末位，此后放行不重复标记"""
        flags = [self.tracker.consume(('owner', 'fp')) for _ in range(6)]
        self.assertEqual(flags, [False, False, False, True, False, False])

    def test_restore_resets_full(self):
        """用户入站：重置满额（完整末位窗口重现）"""
        key = ('owner', 'fp')
        for _ in range(4):
            self.tracker.consume(key)
        self.tracker.restore(key)
        flags = [self.tracker.consume(key) for _ in range(5)]
        self.assertEqual(flags, [False, False, False, True, False])

    def test_keys_isolated(self):
        """配流键隔离：一条流到末位不影响另一条流"""
        key_a, key_b = ('owner', 'fp-a'), ('owner', 'fp-b')
        for _ in range(4):
            self.tracker.consume(key_a)
        self.assertFalse(self.tracker.consume(key_a))   # 已过末位
        self.assertFalse(self.tracker.consume(key_b))

    def test_key_window_independent(self):
        """配流键隔离的可区分断言：A 流过末位后，B 流仍有自己的末位"""
        key_a, key_b = ('owner', 'fp-a'), ('owner', 'fp-b')
        for _ in range(4):
            self.tracker.consume(key_a)          # A 流窗口走完
        flags = [self.tracker.consume(key_b) for _ in range(4)]
        self.assertEqual(flags, [False, False, False, True])   # B 流末位仍在


class TestSendTextQuotaGate(unittest.TestCase):
    """adapter.send_message(text) 闸门集成（mock 流，直驱发送路径）"""

    def setUp(self):
        self.adapter = WeChatAdapter()
        self.listener = _make_listener()
        patcher_peer = mock.patch.object(
            self.adapter._listeners, 'find_by_peer',
            return_value=self.listener)
        patcher_ctx = mock.patch.object(
            self.adapter, 'stream_context', return_value='ctx')
        patcher_peer.start()
        patcher_ctx.start()
        self.addCleanup(patcher_peer.stop)
        self.addCleanup(patcher_ctx.stop)

    def _send(self, text='msg'):
        return self.adapter.send_message('text', text, OWNER)

    def _sent_texts(self):
        return [c[0][1] for c in
                self.listener.client.send_message.call_args_list]

    def test_sends_all_business_and_notice_once_at_limit(self):
        """业务全部正常发送：命中上限时提醒先于该条发出，之后不再重复"""
        for i in range(REPLY_QUOTA_LIMIT):
            ok, result = self._send(f'msg-{i}')
            self.assertTrue(ok, f'#{i} should pass: {result}')
        texts = self._sent_texts()
        self.assertEqual(texts[-2], QUOTA_NOTICE_TEXT)   # 提醒占位在前
        self.assertEqual(texts[-1], f'msg-{REPLY_QUOTA_LIMIT - 1}')
        # 上限后继续正常发送（上游裁决），且不再重复提醒
        ok, result = self._send('eleventh')
        self.assertTrue(ok, result)
        self.assertEqual(self._sent_texts().count(QUOTA_NOTICE_TEXT), 1)

    def test_notice_send_failure_does_not_affect_business(self):
        """提醒片被上游拒：尽力而为只记日志，业务本条仍按成功返回"""
        for _ in range(REPLY_QUOTA_LIMIT - 1):
            self._send()

        def _reject_notice(peer, text, ctx):
            if text == QUOTA_NOTICE_TEXT:
                return {'ret': -2}
            return {'ret': 0, 'errcode': 0, 'message_id': 100}
        self.listener.client.send_message.side_effect = _reject_notice
        ok, result = self._send('tenth')
        self.assertTrue(ok, result)
        self.assertEqual(self._sent_texts()[-2:],
                         [QUOTA_NOTICE_TEXT, 'tenth'])

    def test_after_limit_passes_through_to_upstream(self):
        """达上限后不本地拦截：照常请求上游，成败由上游裁决"""
        for _ in range(REPLY_QUOTA_LIMIT):
            self._send()
        ok, result = self._send('eleventh')
        self.assertTrue(ok, result)   # mock 上游成功 → 整条成功
        self.assertIn('eleventh', self._sent_texts())
        # 上游拒绝（如配额失配的 -2）则按普通失败返回
        self.listener.client.send_message.return_value = {'ret': -2}
        ok, result = self._send('twelfth')
        self.assertFalse(ok)
        self.assertIn('-2', result)

    def test_multi_chunk_notice_precedes_limit_chunk(self):
        """长消息分片跨上限：全部片正常发出，提醒先于命中片发出"""
        for _ in range(REPLY_QUOTA_LIMIT - 2):
            self._send()
        chunks = ['chunk-a', 'chunk-b', 'chunk-c']
        with mock.patch('platforms.wechat_adapter.split_text',
                        return_value=chunks):
            ok, result = self._send()
        self.assertTrue(ok, result)
        self.assertEqual(self._sent_texts()[-4:],
                         ['chunk-a', QUOTA_NOTICE_TEXT, 'chunk-b', 'chunk-c'])


class TestQuotaRestoreOnInbound(unittest.TestCase):
    """dispatch 入站编排的配额重置（adapter 全链，真协调器）"""

    def setUp(self):
        self.adapter = WeChatAdapter()
        self.adapter._long_poll_store = mock.MagicMock()
        self.listener = _make_listener()
        self.handler_calls = []
        self.adapter.set_message_handler(
            lambda ev: self.handler_calls.append(ev))

    def _msg(self, text):
        return {'from_user_id': OWNER, 'context_token': 'ctx',
                'create_time_ms': 0,
                'item_list': [{'type': 1, 'text_item': {'text': text}}]}

    def _drain_quota(self):
        """耗尽配额（业务发送至末位换发提醒）"""
        with mock.patch.object(self.adapter._listeners, 'find_by_peer',
                               return_value=self.listener), \
             mock.patch.object(self.adapter, 'stream_context',
                               return_value='ctx'):
            for _ in range(REPLY_QUOTA_LIMIT):
                self.adapter.send_message('text', 'x', OWNER)

    def _send_ok(self, text):
        with mock.patch.object(self.adapter._listeners, 'find_by_peer',
                               return_value=self.listener), \
             mock.patch.object(self.adapter, 'stream_context',
                               return_value='ctx'):
            return self.adapter.send_message('text', text, OWNER)

    def _sent_texts(self):
        return [c[0][1] for c in
                self.listener.client.send_message.call_args_list]

    def test_inbound_restores_quota(self):
        """用户入站重置：新窗口走满后提醒再次出现（未重置则不会）"""
        self._drain_quota()
        self.adapter.dispatch_inbound(self.listener, self._msg('hi'))
        for _ in range(REPLY_QUOTA_LIMIT):
            self._send_ok('fill')
        self.assertEqual(self._sent_texts().count(QUOTA_NOTICE_TEXT), 2)

    def test_non_owner_message_does_not_restore(self):
        """非 owner 入站不重置：窗口耗尽后再发满一轮不出现第二次提醒"""
        self._drain_quota()
        msg = self._msg('intruder')
        msg['from_user_id'] = 'other@im.wechat'
        self.adapter.dispatch_inbound(self.listener, msg)
        for _ in range(REPLY_QUOTA_LIMIT):
            self._send_ok('fill')
        self.assertEqual(self._sent_texts().count(QUOTA_NOTICE_TEXT), 1)


class _QuotaLimitedClient(object):
    """按上游真实语义扣额的假客户端：第 limit 次之后的发送返回耗尽错误"""

    def __init__(self, limit):
        self.limit = limit
        self.sent = []
        self.calls = 0

    def send_message(self, to_user_id, text, context_token):
        self.calls += 1
        if self.calls > self.limit:
            return {'ret': -2, 'errmsg': 'prepare failed'}
        self.sent.append(text)
        return {'ret': 0, 'errcode': 0, 'message_id': 1000 + self.calls}


class TestRealUpstreamLimit(unittest.TestCase):
    """按真机实测形态模拟上游额度（2026-11-11 真机日志）: 提醒占住第
    limit 个名额送达，随后业务片被上游拒；剩余分片停发；入站后恢复"""

    def setUp(self):
        self.adapter = WeChatAdapter()
        self.listener = _make_listener()
        self.listener.client = _QuotaLimitedClient(REPLY_QUOTA_LIMIT)
        self.adapter._long_poll_store = mock.MagicMock()

    def _send(self, text='msg'):
        with mock.patch.object(self.adapter._listeners, 'find_by_peer',
                               return_value=self.listener), \
             mock.patch.object(self.adapter, 'stream_context',
                               return_value='ctx'):
            return self.adapter.send_message('text', text, OWNER)

    def test_notice_occupies_last_slot_then_business_rejected(self):
        """前 limit-1 条业务送达；第 limit 次出站轮到提醒，业务片被拒"""
        for i in range(REPLY_QUOTA_LIMIT - 1):
            ok, result = self._send(f'm-{i}')
            self.assertTrue(ok, result)
        ok, result = self._send('the-tenth')
        self.assertFalse(ok)
        self.assertIn('prepare failed', result)
        sent = self.listener.client.sent
        self.assertEqual(sent[-1], QUOTA_NOTICE_TEXT)   # 提醒占位送达
        self.assertNotIn('the-tenth', sent)             # 业务片被上游拒

    def test_remaining_chunks_stop_and_inbound_recovers(self):
        """跨片失败即停发后续片；入站重置后新窗口可正常发送"""
        for _ in range(REPLY_QUOTA_LIMIT - 2):
            self._send()
        with mock.patch('platforms.wechat_adapter.split_text',
                        return_value=['chunk-a', 'chunk-b', 'chunk-c']):
            ok, result = self._send('long')
        self.assertFalse(ok)
        self.assertIn('prepare failed', result)
        self.assertEqual(self.listener.client.sent[-1], QUOTA_NOTICE_TEXT)
        self.assertNotIn('chunk-b', self.listener.client.sent)
        self.assertNotIn('chunk-c', self.listener.client.sent)
        # 入站恢复：新窗口满额，业务重新可发（上游计数按真实语义已耗尽，
        # 这里直接验证本地窗口已重置——换一个满额上游即可发出）
        self.listener.client = _QuotaLimitedClient(REPLY_QUOTA_LIMIT)
        self.adapter.dispatch_inbound(self.listener, {
            'from_user_id': OWNER, 'context_token': 'ctx',
            'create_time_ms': 0,
            'item_list': [{'type': 1, 'text_item': {'text': 'back'}}]})
        ok, result = self._send('after-restore')
        self.assertTrue(ok, result)


class TestRegistrationAckCounted(unittest.TestCase):
    """注册 ACK 经统一直发口计数（与业务共用配额窗口）"""

    def setUp(self):
        self.adapter = WeChatAdapter()
        self.listener = _make_listener()

    def test_ack_consumes_quota_window(self):
        """注册 ACK 占 1 条额度：其后第 limit-1 条业务即触发提醒先行"""
        from handlers.wechat.registration import _ack_on_stream
        with mock.patch.object(self.adapter, 'stream_context',
                               return_value='ctx'):
            _ack_on_stream(self.adapter, self.listener, 'ack-text')
        with mock.patch.object(self.adapter._listeners, 'find_by_peer',
                               return_value=self.listener), \
             mock.patch.object(self.adapter, 'stream_context',
                               return_value='ctx'):
            for i in range(REPLY_QUOTA_LIMIT - 2):
                ok, _ = self.adapter.send_message('text', f'm-{i}', OWNER)
                self.assertTrue(ok)
            ok, result = self.adapter.send_message('text', 'ninth', OWNER)
            self.assertTrue(ok, result)
        texts = [c[0][1] for c in
                 self.listener.client.send_message.call_args_list]
        self.assertEqual(texts[0], 'ack-text')
        # ACK 已占 1 条：第 10 次出站落在第 9 条业务上——提醒先行占位，
        # 业务随后送达（漏计时提醒会晚一条、被上游拒掉，断言即失败）
        self.assertEqual(texts[-2], QUOTA_NOTICE_TEXT)
        self.assertEqual(texts[-1], 'ninth')


if __name__ == '__main__':
    unittest.main()
