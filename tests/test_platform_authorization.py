"""平台授权挂点的实现契约（统一协议，交互方式平台自定义）

- 微信 HTTP：冷却原子占位与凭据检查内化，失败同步 (False, 文案)；
  成功注册即建 Long-Poll 监听并登记 pending 等待上下文
- 微信 WS：凭据缺失按未送达返回（不占冷却），成功同 HTTP（带 request_id）
- 飞书 HTTP：后台发卡，恒受理 (True, pending 指引)
- 飞书 WS：old_ip 分流（None=首绑，非 None=换绑）
结果一律由平台事件入口处理（微信 /bind 的编排测试见本文件与
tests/test_wechat_event.py 的 TestDispatchInbound）。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from platforms.feishu_adapter import FeishuAdapter  # noqa: E402
from platforms.wechat_adapter import WeChatAdapter  # noqa: E402

OWNER = 'u_test_owner'
URL = 'http://cb.test/callback'


class TestWeChatAuthorization(unittest.TestCase):
    """微信授权发起：容器登记（并存）/ 同 token 挂主 / 容量上限 /
    取走全部（/bind 完成）与单清（超时）"""

    def setUp(self):
        self.adapter = WeChatAdapter()

    def _with_listener_mocked(self):
        """替身建流：不起真线程（mock _ensure_listener），等待登记照常"""
        self.adapter._long_poll_store = mock.MagicMock()
        fake = mock.MagicMock()
        fake.token_fp = 'fp'
        patcher = mock.patch.object(self.adapter, '_ensure_listener',
                                    mock.MagicMock(
                                        return_value=(fake, 'started')))
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def _with_main_runtime(self, token='IMT'):
        """预置正式身份（同 token 抢注通知判定用）"""
        from platforms.wechat_listener_registry import token_fingerprint
        self.adapter._ensure_coordinator()
        self.adapter._listeners.set_primary(
            OWNER, token_fingerprint(token))

    def test_http_cooldown_returns_false(self):
        """冷却中：同步 (False, cooldown 文案)，不登记不起监听"""
        cooldown = mock.MagicMock()
        cooldown.acquire.return_value = False
        with mock.patch('services.cooldown.CooldownStore.get_instance',
                        mock.MagicMock(return_value=cooldown)), \
             self._with_listener_mocked():
            requested, message = self.adapter.start_authorization(
                OWNER, '1.2.3.4', URL, {'im_token': 'IMT'})
        self.assertFalse(requested)
        self.assertIn('cooldown', message)
        self.assertEqual(self.adapter.get_pending_registrations(OWNER), [])

    def test_http_missing_im_token_returns_false(self):
        """注册未带 im_token：同步 (False, 指路文案)"""
        cooldown = mock.MagicMock()
        cooldown.acquire.return_value = True
        with mock.patch('services.cooldown.CooldownStore.get_instance',
                        mock.MagicMock(return_value=cooldown)), \
             self._with_listener_mocked():
            requested, message = self.adapter.start_authorization(
                OWNER, '1.2.3.4', URL, {})
        self.assertFalse(requested)
        self.assertIn('no im_token', message)
        self.assertIn('setup.sh init', message)
        self.assertEqual(self.adapter.get_pending_registrations(OWNER), [])

    def test_http_registers_pending_with_listener(self):
        """带凭据（无正式身份=首绑/换绑）：登记等待 + 建流"""
        cooldown = mock.MagicMock()
        cooldown.acquire.return_value = True
        # helper 返回 MagicMock：with as 会拿到 __enter__() 的另一个
        # mock——直接赋值使用，patcher 由 addCleanup 收尾
        self._with_listener_mocked()
        with mock.patch('services.cooldown.CooldownStore.get_instance',
                        mock.MagicMock(return_value=cooldown)):
            requested, message = self.adapter.start_authorization(
                OWNER, '1.2.3.4', URL, {'im_token': 'IMT'})
        self.assertTrue(requested)
        self.assertIn('challenge_pending', message)
        pendings = self.adapter.get_pending_registrations(OWNER)
        self.assertEqual(len(pendings), 1)
        self.assertEqual(pendings[0].callback_url, URL)

    def test_same_token_takeover_notifies_owner(self):
        """同 token 挂主登记：给 owner 发抢注告知（im_token 泄露可见性）"""
        self._with_main_runtime('IMT')
        with self._with_listener_mocked(), \
             mock.patch.object(self.adapter, 'send_message') as reply:
            requested, _ = self.adapter.start_authorization(
                OWNER, '1.2.3.4', URL, {'im_token': 'IMT'})
        self.assertTrue(requested)
        reply.assert_called_once()
        self.assertIn('相同凭据', reply.call_args[0][1])

    def test_same_token_pending_attaches_to_main_runtime(self):
        """同 token 且主监听在位：不建独立监听（免同流双消费者抢消息），
        在位服务不动"""
        self._with_main_runtime('IMT')
        self._with_listener_mocked()
        with mock.patch('services.cooldown.CooldownStore.get_instance',
                        mock.MagicMock(return_value=mock.MagicMock(
                            acquire=lambda o: True))):
            requested, _ = self.adapter.start_authorization(
                OWNER, '1.2.3.4', URL, {'im_token': 'IMT'})
        self.assertTrue(requested)
        pendings = self.adapter.get_pending_registrations(OWNER)
        self.assertEqual(len(pendings), 1)
        # 同 token 挑战：ensure 幂等（mock 下无法区分——由
        # listener_store 测试的 reuse 语义覆盖）

    def test_ws_missing_im_token_not_delivered(self):
        """WS + 凭据缺失：未送达（不占冷却、不登记）"""
        with self._with_listener_mocked():
            delivered = self.adapter.start_ws_authorization(
                OWNER, '1.2.3.4', 'r1', {})
        self.assertFalse(delivered)
        self.assertEqual(self.adapter.get_pending_registrations(OWNER), [])

    def test_ws_registers_pending_with_request_id(self):
        """WS + 带凭据：登记 + pending 上下文带 request_id 且 token 不错位
        （参数错位时 im_token 会变成 request_id——曾真实发生）"""
        with self._with_listener_mocked():
            delivered = self.adapter.start_ws_authorization(
                OWNER, '1.2.3.4', 'r1', {'im_token': 'IMT'})
        self.assertTrue(delivered)
        pendings = self.adapter.get_pending_registrations(OWNER)
        self.assertEqual(pendings[0].request_id, 'r1')
        self.assertEqual(pendings[0].im_token, 'IMT')
        self.assertEqual(pendings[0].client_ip, '1.2.3.4')
        self.assertEqual(pendings[0].binding_params.get('im_token'), 'IMT')

    def test_pending_capacity_limit(self):
        """同 owner 等待并存上限（对齐 registry WS_MAX_PENDING_PER_OWNER）"""
        with self._with_listener_mocked():
            for i in range(6):
                ok = self.adapter.start_ws_authorization(
                    OWNER, '1.2.3.4', 'r%d' % i, {'im_token': 'IMT'})
                if i < 5:
                    self.assertTrue(ok)
                else:
                    self.assertFalse(ok)   # 第 6 个被拒
        self.assertEqual(len(self.adapter.get_pending_registrations(OWNER)), 5)

    def test_resolve_bind_arbitration_and_discard(self):
        """裁决语义：owner 占位（裁决中他 /bind 恒反馈）、无候选恒反馈、
        stale 新鲜度拒绝、单清（身份校验）"""
        with self._with_listener_mocked():
            self.adapter.start_ws_authorization(
                OWNER, '1.2.3.4', 'r1', {'im_token': 'IMT'})
        self.assertEqual(len(self.adapter.get_pending_registrations(OWNER)), 1)
        reg = self.adapter._bind_registry

        # 无候选（token 不匹配）
        status, _ = reg.resolve_bind(OWNER, 'OTHER', 0)
        self.assertEqual(status, 'no_candidate')

        # stale（消息时间不晚于登记——历史消息重放场景）
        import time as _t
        stale_time = int(_t.time() * 1000) - 120_000   # 2 分钟前
        status, _ = reg.resolve_bind(OWNER, 'IMT', stale_time)
        self.assertEqual(status, 'stale')

        # 新鲜时间（直接用大未来值模拟新鲜）；WS 等待的 claim 需要
        # 真 registry——mock 成功走 claimed 分支
        fresh_time = int(_t.time() * 1000) + 120_000
        import services.ws_authorization as wsa_mod
        with mock.patch.object(wsa_mod, 'claim_ws_winner',
                               mock.MagicMock(return_value='TOK')):
            status, payload = reg.resolve_bind(OWNER, 'IMT', fresh_time)
        self.assertEqual(status, 'claimed')
        pending, completing = payload
        self.assertEqual(pending.request_id, 'r1')
        # 完成中存在，释放后清
        self.assertIn('r1', reg._completing)
        reg.release_completing(completing, success=True)
        self.assertNotIn('r1', reg._completing)
        self.assertEqual(self.adapter.get_pending_registrations(OWNER), [])

        # 迟到者（已摘除）：再裁决 → no_candidate
        status, _ = reg.resolve_bind(OWNER, 'IMT', fresh_time + 1)
        self.assertEqual(status, 'no_candidate')

        # 单清：重新登记后 discard（WS 断连取消路径）
        with self._with_listener_mocked():
            self.adapter.start_ws_authorization(OWNER, '1.2.3.4', 'r9',
                                                {'im_token': 'IMT'})
        remain = self.adapter.get_pending_registrations(OWNER)
        self.assertTrue(reg.discard(OWNER, remain[0]))
        self.assertEqual(self.adapter.get_pending_registrations(OWNER), [])

    def test_claimed_complete_reuses_token_without_reprepare(self):
        """已认领的完成链复用锁内暂存 token、不重放 prepare——
        prepare 每次都清其他 pending，重放会把认领与发 auth_ok 之间
        新登记的无关请求当输家误停（replaced 令其永久停止重连）"""
        from services import ws_authorization as wsa
        registry = mock.MagicMock()
        registry.get_pending.return_value = 'sock'
        registry.get_pending_auth_token.return_value = 'CLAIMED'
        with mock.patch('services.ws_registry.WebSocketRegistry.get_instance',
                        mock.MagicMock(return_value=registry)), \
             mock.patch('services.ws_authorization.send_auth_ok') as send:
            ok = wsa.complete_ws_authorization(
                OWNER, 'r1', {'im_token': 'IMT'}, auth_token='')
        self.assertTrue(ok)
        send.assert_called_once_with('sock', 'CLAIMED')
        registry.prepare_authorization.assert_not_called()

    def test_full_chain_ws_bind_to_auth_ok(self):
        """端到端链（真 adapter + 真等待容器 + 真 ws registry，仅 mock
        建流与帧发送）：WS 发起登记 → resolve_bind 裁决（真 claim）→
        完成链发 auth_ok 且复用认领 token（接线完整性回归）"""
        import time as _t
        from services.ws_registry import WebSocketRegistry
        registry = WebSocketRegistry()
        sock = mock.MagicMock()
        request_id = registry.add_pending(OWNER, sock, '1.2.3.4')
        with self._with_listener_mocked(), \
             mock.patch('services.ws_registry.WebSocketRegistry.get_instance',
                        mock.MagicMock(return_value=registry)), \
             mock.patch('services.ws_authorization.send_auth_ok') as send_auth_ok:
            self.assertTrue(self.adapter.start_ws_authorization(
                OWNER, '1.2.3.4', request_id, {'im_token': 'IMT'}))
            fresh = int(_t.time() * 1000) + 120_000   # 模拟新鲜消息时间
            status, payload = self.adapter._bind_registry.resolve_bind(
                OWNER, 'IMT', fresh)
            self.assertEqual(status, 'claimed')
            pending, completing = payload
            # 认领 token 已锁内暂存（真 registry 的 prepare 结果）
            self.assertEqual(
                pending._ws_auth_token,
                registry.get_pending_auth_token(OWNER, request_id))
            # 完成链端到端：auth_ok 发出（复用认领 token）→ ack 回来
            # → 成功文案经裁决流
            from handlers.wechat.registration import completion_handler
            ack_stream = mock.MagicMock()
            ack_stream.token_fp = 'fp'
            completing.signal_ack()   # ack 到达（真 Event set）
            with mock.patch('handlers.wechat.registration.get_im_adapter',
                            mock.MagicMock(return_value=self.adapter)):
                completion_handler(OWNER, pending, completing, ack_stream)
            send_auth_ok.assert_called_once()
            self.assertEqual(send_auth_ok.call_args[0][1],
                             pending._ws_auth_token)
            self.assertIn('绑定验证完成',
                          ack_stream.client.send_message.call_args[0][1])
        self.assertEqual(self.adapter.get_pending_registrations(OWNER), [])

    def test_ack_timeout_aborts_ws_pending(self):
        """v9 超时终态闭环：ack 超时 → 超时文案 + 释放保留态 + 撤销
        WS pending——迟到 ack 无通道落盘转正（评审 P1-3）"""
        import time as _t
        from services.ws_registry import WebSocketRegistry
        from services.ws_authorization import ack_ws_authorization
        from handlers.wechat.registration import completion_handler
        registry = WebSocketRegistry()
        sock = mock.MagicMock()
        request_id = registry.add_pending(OWNER, sock, '1.2.3.4')
        with self._with_listener_mocked(), \
             mock.patch('services.ws_registry.WebSocketRegistry.get_instance',
                        mock.MagicMock(return_value=registry)):
            self.adapter.start_ws_authorization(
                OWNER, '1.2.3.4', request_id, {'im_token': 'IMT'})
            fresh = int(_t.time() * 1000) + 120_000
            status, payload = self.adapter._bind_registry.resolve_bind(
                OWNER, 'IMT', fresh)
            self.assertEqual(status, 'claimed')
            pending, completing = payload
            with mock.patch('handlers.wechat.registration.get_im_adapter',
                            mock.MagicMock(return_value=self.adapter)), \
                 mock.patch('services.ws_authorization.'
                            'complete_ws_authorization',
                            mock.MagicMock(return_value='ok')), \
                 mock.patch.object(completing, 'wait_ack',
                                   mock.MagicMock(return_value=False)):
                completion_handler(OWNER, pending, completing, None)
            # 超时终态：WS pending 已撤销，迟到 ack 不落盘不 promote
            self.assertIsNone(registry.get_pending(OWNER, request_id))
            self.assertFalse(
                ack_ws_authorization(OWNER, request_id, registry))

    def test_ack_signal_matches_request_id_only(self):
        """ack 唤醒按 request_id 精确匹配——同 owner 他连接的 ack
        （如正式终端续期重连）不误当本挑战的确认"""
        from platforms.wechat_bind_registry import (
            WeChatBindRegistry, PendingRegistration, CompletingRegistration)
        registry = WeChatBindRegistry()
        pa = PendingRegistration(OWNER, 'ka', 'IMT_A',
                                 {'im_token': 'IMT_A'}, '', request_id='ra')
        pb = PendingRegistration(OWNER, 'kb', 'IMT_B',
                                 {'im_token': 'IMT_B'}, '', request_id='rb')
        ca, cb = CompletingRegistration(pa), CompletingRegistration(pb)
        registry._completing['ka'] = ca
        registry._completing['kb'] = cb
        registry.signal_completing_ack(OWNER, 'rb')
        self.assertFalse(ca.ack_event.is_set())
        self.assertTrue(cb.ack_event.is_set())

    def test_error_exiting_winner_cuts_ack_channel(self):
        """裁决赢家流错误终态（等 ack 期间 -14）：其 WS pending 被关
        ——迟到 ack 无从落盘转正、setup 无从重建发布"""
        import time as _t
        from services.ws_registry import WebSocketRegistry
        from services.ws_authorization import ack_ws_authorization
        registry = WebSocketRegistry()
        sock = mock.MagicMock()
        request_id = registry.add_pending(OWNER, sock, '1.2.3.4')
        with self._with_listener_mocked(), \
             mock.patch('services.ws_registry.WebSocketRegistry.get_instance',
                        mock.MagicMock(return_value=registry)):
            self.adapter.start_ws_authorization(
                OWNER, '1.2.3.4', request_id, {'im_token': 'IMT'})
            fresh = int(_t.time() * 1000) + 120_000
            status, payload = self.adapter._bind_registry.resolve_bind(
                OWNER, 'IMT', fresh)
            self.assertEqual(status, 'claimed')
            _, completing = payload
            fake = mock.MagicMock()
            fake.token_fp = 'fp'
            fake.owner_id = OWNER
            fake.im_token = 'IMT'
            self.assertTrue(self.adapter._coordinator.on_error(
                fake, {'errcode': -14}))
        # ack 通道已断：pending 摘除、迟到 ack 不落盘不 promote
        self.assertIsNone(registry.get_pending(OWNER, request_id))
        self.assertFalse(
            ack_ws_authorization(OWNER, request_id, registry))

    def test_http_publish_refusal_fails_completion(self):
        """HTTP 完成链：网关侧发布失败（流退出中）→ complete_registration
        返回 False，完成链据此不发成功文案"""
        from handlers.register import complete_registration
        adapter = mock.MagicMock()
        adapter.setup_gateway.return_value = False
        store = mock.MagicMock()
        store.upsert.return_value = True
        with mock.patch('handlers.register.get_im_adapter',
                        mock.MagicMock(return_value=adapter)), \
             mock.patch('handlers.register.BindingStore.get_instance',
                        mock.MagicMock(return_value=store)), \
             mock.patch('services.callback_client.notify_register_callback',
                        mock.MagicMock(return_value=True)):
            ok = complete_registration(
                URL, OWNER, '1.2.3.4', {'im_token': 'IMT'}, 'secret')
        self.assertFalse(ok)

    def test_promote_failure_skips_upsert(self):
        """promote 是落盘的前置胜负判定：pending 被拆后 promote 失败
        → 不 upsert（失败终态不覆盖 binding）"""
        from services.ws_authorization import ack_ws_authorization
        registry = mock.MagicMock()
        registry.get_pending_auth_token.return_value = 'tok'
        registry.get_pending_binding_params.return_value = {
            'client_ip': '1.2.3.4'}
        registry.promote_pending.return_value = False
        with mock.patch('services.ws_authorization.BindingStore') as bs:
            ok = ack_ws_authorization(OWNER, 'r1', registry)
        self.assertFalse(ok)
        bs.get_instance.return_value.upsert.assert_not_called()

    def test_reclaim_never_blocks_caller(self):
        """流回收一律投后台——回收（含 teardown join，在途长轮询
        35s+）不阻塞调用方（否则 publish 关键路径上的旧流回收会把
        成功 signal 拖到完成链 15s 超时之后，误报确认超时）"""
        import time as _t
        import threading as _th
        from platforms.wechat_dispatch import DispatchCoordinator
        coord = DispatchCoordinator(
            mock.MagicMock(), mock.MagicMock(), mock.MagicMock(),
            parse_message=lambda m, o: None,
            message_handler_getter=lambda: None,
            reply_on_stream=lambda l, t: None)
        gate = _th.Event()
        with mock.patch.object(
                coord._listeners, 'conditional_teardown',
                side_effect=lambda *a, **k: gate.wait(2)):
            started = _t.monotonic()
            coord.reclaim_stream(OWNER, 'IMT')   # 非轮询线程也投后台
            elapsed = _t.monotonic() - started
            gate.set()   # 放行后台回收
        self.assertLess(elapsed, 1.0)   # 未等待回收完成即返回

    def test_source_dead_aborts_http_completion(self):
        """来源流终态（source_dead）后 HTTP 完成链放弃提交——upsert
        不可回滚，失效来源的注册不落盘，发失败文案"""
        import time as _t
        from platforms.wechat_bind_registry import PendingRegistration
        from handlers.wechat.registration import (
            completion_handler, BIND_SOURCE_DEAD_TEXT)
        self.adapter._ensure_coordinator()
        self.adapter._long_poll_store = mock.MagicMock()
        self.adapter._long_poll_store.get_context_token.return_value = 'ctx'
        p = PendingRegistration(OWNER, 'http1', 'IMT',
                                {'im_token': 'IMT'}, '1.2.3.4',
                                callback_url='http://cb.test/callback')
        self.adapter._bind_registry.register(p)
        fresh = int(_t.time() * 1000) + 120_000
        status, (pending, completing) = \
            self.adapter._bind_registry.resolve_bind(OWNER, 'IMT', fresh)
        self.assertEqual(status, 'claimed')
        completing.source_dead = True
        stream = mock.MagicMock()
        with mock.patch('handlers.wechat.registration.'
                        'get_im_adapter',
                        mock.MagicMock(return_value=self.adapter)), \
             mock.patch('handlers.register.complete_registration') as cr:
            completion_handler(OWNER, pending, completing, stream)
        cr.assert_not_called()   # 未提交（未通知未落盘）
        self.assertEqual(stream.client.send_message.call_args[0][1],
                         BIND_SOURCE_DEAD_TEXT)
        self.assertTrue(
            pending.key not in self.adapter._bind_registry._completing)

    def test_arbitrating_blocks_second_bind(self):
        """owner 裁决占位互斥：裁决期间他流 /bind 走恒反馈——两
        token 双 /bind 不竞速 binding，只有一个赢家"""
        import time as _t
        from platforms.wechat_bind_registry import (
            WeChatBindRegistry, PendingRegistration)
        registry = WeChatBindRegistry()
        registry.register(PendingRegistration(
            OWNER, 'k1', 'TOK_A', {'im_token': 'TOK_A'}, ''))
        registry.register(PendingRegistration(
            OWNER, 'k2', 'TOK_B', {'im_token': 'TOK_B'}, ''))
        # 模拟裁决进行中（k1 占位未释放）
        registry._arbitrating[OWNER] = 'k1'
        fresh = int(_t.time() * 1000) + 120_000
        status, _ = registry.resolve_bind(OWNER, 'TOK_B', fresh)
        self.assertEqual(status, 'arbitrating')

    def test_claim_failed_keeps_losers_reselectable(self):
        """认领失败（赢家 WS 连接已断）：仅该赢家终态，输家保留可
        重选（先认领后清场——失败不连带）；占位已释放，第二次
        /bind 可正常赢"""
        import time as _t
        from platforms.wechat_bind_registry import (
            WeChatBindRegistry, PendingRegistration)
        registry = WeChatBindRegistry()
        p_win = PendingRegistration(
            OWNER, 'k1', 'TOK_A', {'im_token': 'TOK_A'}, '',
            request_id='r_dead')
        p_lose = PendingRegistration(
            OWNER, 'k2', 'TOK_A', {'im_token': 'TOK_A'}, '',
            request_id='r_alive')
        registry.register(p_win)
        registry.register(p_lose)
        fresh = int(_t.time() * 1000) + 120_000
        with mock.patch('services.ws_authorization.claim_ws_winner',
                        mock.MagicMock(return_value='')), \
             mock.patch('services.ws_authorization.'
                        'abort_ws_authorization'):
            status, payload = registry.resolve_bind(OWNER, 'TOK_A', fresh)
        self.assertEqual(status, 'claim_failed')
        # 输家保留（赢家已摘）
        active = registry.get_active(OWNER)
        self.assertIn(p_lose, active)
        self.assertNotIn(p_win, active)
        # 占位已释放：输家第二次裁决可赢
        with mock.patch('services.ws_authorization.claim_ws_winner',
                        mock.MagicMock(return_value='tok')), \
             mock.patch('services.ws_authorization.'
                        'abort_ws_authorization'):
            status2, _ = registry.resolve_bind(OWNER, 'TOK_A', fresh)
        self.assertEqual(status2, 'claimed')

    def test_cut_pending_closes_only_removed_socket(self):
        """超时断通道只关原子摘到的连接——pending 已被 promote 升级
        时 remove_pending 返回 None，不得对旧 socket 引用发 close
        （会关掉成功的注册连接）"""
        from services.ws_authorization import cut_ws_pending
        registry = mock.MagicMock()
        registry.remove_pending.return_value = None   # 已被 promote
        with mock.patch('services.ws_registry.WebSocketRegistry.'
                        'get_instance',
                        mock.MagicMock(return_value=registry)), \
             mock.patch('utils.ws_protocol.ws_send_close') as close:
            cut_ws_pending(OWNER, 'r1')
        close.assert_not_called()

    def test_source_dead_during_notify_skips_upsert(self):
        """通知等待期间来源终态：落盘前复查放弃 upsert，完成链发
        失败文案（通知窗口是网络级的，落盘不可回滚）"""
        import time as _t
        from platforms.wechat_bind_registry import PendingRegistration
        from handlers.wechat.registration import (
            completion_handler, BIND_SOURCE_DEAD_TEXT)
        self.adapter._ensure_coordinator()
        self.adapter._long_poll_store = mock.MagicMock()
        self.adapter._long_poll_store.get_context_token.return_value = 'ctx'
        p = PendingRegistration(OWNER, 'http1', 'IMT',
                                {'im_token': 'IMT'}, '1.2.3.4',
                                callback_url='http://cb.test/callback')
        self.adapter._bind_registry.register(p)
        fresh = int(_t.time() * 1000) + 120_000
        status, (pending, completing) = \
            self.adapter._bind_registry.resolve_bind(OWNER, 'IMT', fresh)
        self.assertEqual(status, 'claimed')
        stream = mock.MagicMock()
        # pre_persist_check 触发时模拟来源死亡（通知窗口内标记到达）
        def _mark_dead_on_notify(callback_url, owner, ip, params, secret,
                                 pre_persist_check=None):
            completing.source_dead = True
            return pre_persist_check is None or pre_persist_check()
        with mock.patch('handlers.wechat.registration.'
                        'get_im_adapter',
                        mock.MagicMock(return_value=self.adapter)), \
             mock.patch('handlers.register.complete_registration',
                        side_effect=_mark_dead_on_notify) as cr:
            completion_handler(OWNER, pending, completing, stream)
        cr.assert_called_once()
        self.assertEqual(stream.client.send_message.call_args[0][1],
                         BIND_SOURCE_DEAD_TEXT)
        self.assertTrue(
            pending.key not in self.adapter._bind_registry._completing)

    def test_teardown_join_does_not_hold_latch(self):
        """teardown 的 join 在闩外：输家回收 join 在途长轮询期间，
        同 owner 的 ensure 不被闩阻塞（立即按 stopping 占位返回可
        重试失败——赢家 ack 链的 ensure/publish 不能被拖成误超时）"""
        import time as _t
        import threading as _th
        from platforms.wechat_listener_registry import (
            ListenerRegistry, token_fingerprint)
        store = ListenerRegistry()
        gate = _th.Event()

        def on_exit(listener):
            store._finalize_listener(listener)
        with mock.patch('platforms.wechat_listener_registry.'
                        'TokenListener.start'):
            listener, _ = store.ensure(
                OWNER, 'TOK1', on_message=lambda l, m: None,
                on_error=lambda l, r: False, on_exit=on_exit)
        # 假线程体卡在 gate（模拟在途 get_updates 不可中断）——
        # start 被 mock，thread 由测试手动挂
        listener.thread = _th.Thread(target=lambda: gate.wait(2),
                                     daemon=True)
        listener.thread.start()
        result = {}

        def _teardown():
            with mock.patch('platforms.wechat_listener_registry.'
                            'TEARDOWN_JOIN_TIMEOUT_SEC', 0.2):
                result['ok'] = store.teardown(
                    OWNER, token_fingerprint('TOK1'))

        t = _th.Thread(target=_teardown)
        t.start()
        _t.sleep(0.1)   # teardown 进入 join
        # join 期间 ensure 立即返回 stopping（闩未被持有）
        other, status = store.ensure(
            OWNER, 'TOK1', on_message=lambda l, m: None,
            on_error=lambda l, r: False, on_exit=on_exit)
        self.assertEqual(status, 'stopping')
        self.assertIsNone(other)
        t.join(timeout=3)   # join 0.2s 超时即返回，无需放行假线程
        self.assertFalse(result['ok'])   # join 超时占位保留

    def test_error_terminal_marks_before_network(self):
        """终态路径顺序：资格撤销（纯内存标记）先于网络通知——通知
        阻塞时，落盘前复查（source_dead）已经能看到标记"""
        from platforms.wechat_dispatch import DispatchCoordinator
        order = []
        registry = mock.MagicMock()
        registry.mark_source_dead.side_effect = \
            lambda *a: order.append('mark')
        registry.notify_expired.side_effect = \
            lambda *a, **k: order.append('notify')
        registry.cut_completions_ack_channel.side_effect = \
            lambda *a: order.append('cut')
        pending = mock.MagicMock()
        pending.im_token = 'IMT'
        registry.get_active.return_value = [pending]
        listeners = mock.MagicMock()
        listeners.arbitrate_error.return_value = True
        coord = DispatchCoordinator(
            listeners, registry, mock.MagicMock(),
            parse_message=lambda m, o: None,
            message_handler_getter=lambda: None,
            reply_on_stream=lambda l, t: None)
        fake = mock.MagicMock()
        fake.owner_id = OWNER
        fake.im_token = 'IMT'
        fake.token_fp = 'fp'
        self.assertTrue(coord.on_error(fake, {'errcode': -14}))
        # 撤销全先于网络清理：标记（内存）→ 断 ack 通道（原子摘
        # pending）→ 关其他等待连接（网络）
        self.assertEqual(order, ['mark', 'cut', 'notify'])

    def test_revoked_registration_keeps_tombstone(self):
        """WS 失败释放记撤销墓碑：在途 ack 线程（promote 已摘走
        pending）的落盘前复查不得因对象已释放而放行"""
        import time as _t
        from platforms.wechat_bind_registry import PendingRegistration
        self.adapter._ensure_coordinator()
        p = PendingRegistration(OWNER, 'k1', 'IMT', {'im_token': 'IMT'},
                                 '1.2.3.4', request_id='rr')
        self.adapter._bind_registry.register(p)
        fresh = int(_t.time() * 1000) + 120_000
        with mock.patch('services.ws_authorization.claim_ws_winner',
                        mock.MagicMock(return_value='tok')):
            status, (pending, completing) = \
                self.adapter._bind_registry.resolve_bind(
                    OWNER, 'IMT', fresh)
        self.assertEqual(status, 'claimed')
        self.assertFalse(self.adapter._bind_registry.is_registration_revoked(
            OWNER, 'rr'))
        self.adapter._bind_registry.release_completing(
            completing, success=False)
        self.assertTrue(self.adapter._bind_registry.is_registration_revoked(
            OWNER, 'rr'))

    def test_non_finite_timestamp_rejected(self):
        """非有限数值时间戳（inf 等）按缺失处理——不抛异常吞掉
        /bind 反馈，走新鲜度拒绝"""
        from platforms.wechat_dispatch import _msg_time
        self.assertEqual(_msg_time(float('inf')), 0)
        self.assertEqual(_msg_time(float('nan')), 0)
        self.assertEqual(_msg_time('1e999'), 0)

    def test_can_commit_gate_blocks_upsert(self):
        """can_commit_registration 挂点拦截：资格已撤销的注册在
        promote 成功后也不落盘、不发布、不 signal（挂点直调——
        曾因改名遗漏退化为 getattr 恒放行）"""
        from services.ws_authorization import ack_ws_authorization
        registry = mock.MagicMock()
        registry.get_pending_auth_token.return_value = 'tok'
        registry.get_pending_binding_params.return_value = {
            'client_ip': '1.2.3.4'}
        registry.promote_pending.return_value = True
        adapter = mock.MagicMock()
        adapter.can_commit_registration.return_value = False
        with mock.patch('services.ws_authorization.get_im_adapter',
                        mock.MagicMock(return_value=adapter)), \
             mock.patch('services.ws_authorization.BindingStore') as bs:
            ok = ack_ws_authorization(OWNER, 'r1', registry)
        self.assertTrue(ok)   # 连接已升级（客户端可用）
        bs.get_instance.return_value.upsert.assert_not_called()
        adapter.setup_gateway.assert_not_called()
        adapter.signal_completing_ack.assert_not_called()

    def test_owner_conflict_returns_distinct_text(self):
        """同 token 被其他 owner 占用：注册被拒并明确告知（凭据
        冒用/泄露的可见性——不复用容量满文案，真主人重扫码自愈）"""
        with mock.patch.object(
                self.adapter, '_ensure_listener',
                mock.MagicMock(return_value=(None, 'owner_conflict'))):
            ok, msg = self.adapter.start_authorization(
                OWNER, '1.2.3.4', URL, {'im_token': 'IMT'})
        self.assertFalse(ok)
        self.assertIn('occupied by another owner', msg)
        # 无残留等待
        self.assertEqual(self.adapter.get_pending_registrations(OWNER), [])

    def test_pending_disconnect_stops_wait(self):
        """pending 期断连（消息循环 finally）→ cancel_registration_wait
        挂点清理等待并停监听——alive 语义的替代链（断连取消不再由
        挑战线程轮询 alive，而由协议层 finally 经挂点收回）"""
        from handlers import ws_handler as wsh
        with self._with_listener_mocked():
            self.adapter.start_ws_authorization(OWNER, '1.2.3.4', 'r1',
                                                {'im_token': 'IMT'})
        registry = mock.MagicMock()
        with mock.patch('handlers.ws_handler.ws_recv',
                        side_effect=ConnectionError()), \
             mock.patch('handlers.ws_handler.get_im_adapter',
                        mock.MagicMock(return_value=self.adapter)), \
             mock.patch('handlers.ws_handler.cleanup_socket_state'):
            wsh._ws_message_loop(mock.MagicMock(), OWNER, registry,
                                 is_pending=True, request_id='r1')
        self.assertEqual(self.adapter.get_pending_registrations(OWNER), [])


class TestFeishuAuthorization(unittest.TestCase):

    def setUp(self):
        self.adapter = FeishuAdapter()

    def test_http_sends_card_in_background(self):
        """HTTP：后台发卡（回执不等待网络调用），恒受理 + pending 指引"""
        import importlib
        authz = importlib.import_module('handlers.feishu.authorization')
        sent = []

        class _SyncThread:
            """替身线程：start 时同步执行 target，免真实异步等待"""
            def __init__(self, target=None, args=(), daemon=False, name=''):
                self._target, self._args = target, args

            def start(self):
                self._target(*self._args)

        with mock.patch.object(authz, '_send_authorization_card',
                               side_effect=lambda *a: sent.append(a)), \
             mock.patch('threading.Thread', _SyncThread):
            requested, message = self.adapter.start_authorization(
                OWNER, '1.2.3.4', URL, {'session_mode': 'thread'},
                old_callback_url='http://old/gw')
        self.assertTrue(requested)
        self.assertIn('authorization_pending', message)
        send_args = sent[0]
        self.assertEqual(send_args[0], OWNER)
        self.assertEqual(send_args[3], {'session_mode': 'thread'})
        self.assertEqual(send_args[4], 'http://old/gw')

    def test_ws_old_ip_routes_rebind(self):
        """WS：old_ip None=首绑注册，非 None（含 ''）=换绑卡片"""
        import importlib
        authz = importlib.import_module('handlers.feishu.authorization')
        with mock.patch.object(authz, 'handle_ws_registration',
                               return_value=True) as first, \
             mock.patch.object(authz, 'handle_ws_rebind_registration',
                               return_value=True) as rebind:
            self.assertTrue(self.adapter.start_ws_authorization(
                OWNER, '1.2.3.4', 'r1', {}))
            self.assertTrue(self.adapter.start_ws_authorization(
                OWNER, '1.2.3.4', 'r2', {}, old_ip=''))
            self.assertTrue(self.adapter.start_ws_authorization(
                OWNER, '1.2.3.4', 'r3', {}, old_ip='9.9.9.9'))
        first.assert_called_once()
        self.assertEqual(rebind.call_count, 2)


if __name__ == '__main__':
    unittest.main()
