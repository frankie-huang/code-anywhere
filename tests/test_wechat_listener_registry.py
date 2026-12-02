"""ListenerRegistry 生命周期测试（token 监听统一·阶段 1）

钉住 v8 设计稿的硬保证与锁协议：ensure 幂等（同 token 不双消费）、
token 全局唯一占用（跨 owner 拒绝）、停止占位（join 超时占位保留、
可重试失败）、实例身份（旧线程 finally 按对象身份清占位，不误删新
实例）、正式身份发布（set_primary 与查询）。
"""

import os
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from platforms.wechat_listener_registry import (  # noqa: E402
    ListenerRegistry, TokenListener, token_fingerprint)

OWNER = 'own_user@im.wechat'
OTHER = 'evil_user@im.wechat'


def _noop():
    return lambda *a: None


def _make_registry_with_real_threads(test_case=None):
    """真线程 + 替身网络（get_updates 恒错触发退避——不访问真实
    上游；on_error 由调用方注入，noop 返回 None 即退避重试）。
    传 test_case 时替身随其生命周期撤除（类级 patch 泄漏会波及
    其他测试的 IlinkClient 行为）"""
    from platforms.wechat_ilink_client import IlinkClient
    patcher = mock.patch.object(
        IlinkClient, 'get_updates',
        mock.MagicMock(return_value={'ret': 0, 'errcode': -1}))
    patcher.start()
    if test_case is not None:
        test_case.addCleanup(patcher.stop)
    registry = ListenerRegistry()

    def ensure(owner, token, **kw):
        # on_exit 内联绑定 registry._finalize_listener（实例身份占位清理）
        def on_exit(listener):
            registry._finalize_listener(listener)
        return registry.ensure(owner, token, on_message=kw.get('on_message', _noop()),
                            on_error=kw.get('on_error', _noop()),
                            on_exit=on_exit)
    return registry, ensure


class TestEnsureSemantics(unittest.TestCase):
    """ensure 三分支：新建/复用/拒绝"""

    def setUp(self):
        self.registry, self.ensure = _make_registry_with_real_threads(self)

    def tearDown(self):
        for l in self.registry.iter_owner_listeners(OWNER):
            self.registry.teardown(OWNER, l.token_fp)

    def test_new_then_reuse_same_instance(self):
        """同 token 二次 ensure 复用同一实例（幂等，不双消费）"""
        l1, st1 = self.ensure(OWNER, 'TOK1')
        l2, st2 = self.ensure(OWNER, 'TOK1')
        self.assertEqual(st1, 'started')
        self.assertEqual(st2, 'reused')
        self.assertIs(l1, l2)
        l1.stop_event.set()

    def test_owner_conflict_rejected(self):
        """token 被其他 owner 占用（含其 stopping 占位）→ 拒绝"""
        l1, _ = self.ensure(OWNER, 'TOK1')
        l2, st = self.ensure(OTHER, 'TOK1')
        self.assertIsNone(l2)
        self.assertEqual(st, 'owner_conflict')
        l1.stop_event.set()

    def test_multi_token_coexist(self):
        """同 owner 多 token 流并存（多流模型本体）"""
        l1, _ = self.ensure(OWNER, 'TOK1')
        l2, _ = self.ensure(OWNER, 'TOK2')
        self.assertIsNot(l1, l2)
        listeners = self.registry.iter_owner_listeners(OWNER)
        self.assertEqual(len(listeners), 2)
        l1.stop_event.set()
        l2.stop_event.set()


class TestPrimaryIdentity(unittest.TestCase):
    """正式身份：内存映射的发布与查询"""

    def test_publish_and_query(self):
        registry = ListenerRegistry()
        self.assertEqual(registry.get_primary(OWNER), '')
        registry.set_primary(OWNER, token_fingerprint('TOK1'))
        self.assertEqual(registry.get_primary(OWNER), token_fingerprint('TOK1'))

    def test_publish_rejects_error_exiting_stream(self):
        """退出中的流不参与转正：arbitrate_error 标记后原子发布拒绝
        （校验与置位同锁段——先查后置的间隙可被标记越过）"""
        registry, ensure = _make_registry_with_real_threads(self)
        listener, _ = ensure(OWNER, 'TOK1')
        self.assertTrue(registry.arbitrate_error(listener))
        self.assertFalse(registry.publish_primary(OWNER, listener.token_fp))
        self.assertEqual(registry.get_primary(OWNER), '')
        # 未标记退出的流正常发布
        other, _ = ensure(OWNER, 'TOK2')
        self.assertTrue(registry.publish_primary(OWNER, other.token_fp))
        self.assertEqual(registry.get_primary(OWNER), other.token_fp)
        listener.stop_event.set()
        other.stop_event.set()

    def test_finalize_keeps_new_instance_exit_mark(self):
        """旧实例兜底 finalize 按实例身份清退出标记——不删同指纹
        新实例的标记（否则正在错误退出的新流会被发布越过）"""
        registry = ListenerRegistry()
        old = TokenListener(OWNER, 'TOK1', '', _noop(), _noop(), _noop())
        new = TokenListener(OWNER, 'TOK1', '', _noop(), _noop(), _noop())
        # 交错后态：新实例在容器且已标记错误退出，旧实例迟到 finalize
        registry._listeners[OWNER] = {old.token_fp: new}
        registry._token_owner[old.token_fp] = (OWNER, new)
        registry._error_exiting[old.token_fp] = new
        registry._finalize_listener(old)
        # 新实例的标记未被误删——发布仍被拒
        self.assertIs(registry._error_exiting.get(old.token_fp), new)
        self.assertFalse(registry.publish_primary(OWNER, old.token_fp))


class TestTeardownAndPlaceholder(unittest.TestCase):
    """teardown 与停止占位（可重试失败语义）"""

    def setUp(self):
        self.registry, self.ensure = _make_registry_with_real_threads(self)

    def tearDown(self):
        for owner in (OWNER, OTHER):
            for l in self.registry.iter_owner_listeners(owner):
                self.registry.teardown(owner, l.token_fp)

    def test_teardown_removes_registration(self):
        """正常退出：登记与占用全清"""
        l1, _ = self.ensure(OWNER, 'TOK1')
        time.sleep(0.05)   # 线程进入挂起轮询
        self.assertTrue(self.registry.teardown(OWNER, l1.token_fp))
        self.assertEqual(self.registry.iter_owner_listeners(OWNER), [])

    def test_ensure_after_full_teardown_rebuilds(self):
        """完全退出后 ensure 可重建（占位已清）"""
        l1, _ = self.ensure(OWNER, 'TOK1')
        time.sleep(0.05)
        self.registry.teardown(OWNER, l1.token_fp)
        l2, st = self.ensure(OWNER, 'TOK1')
        self.assertEqual(st, 'started')
        self.assertIsNot(l1, l2)
        l2.stop_event.set()

    def test_stopping_placeholder_blocks_rebuild(self):
        """join 超时：stopping 占位保留，新 ensure 可重试失败"""
        # 构造永不退出的轮询（on_exit 前挂死——模拟在途 get_updates 不可中断）
        registry = self.registry
        l1, _ = self.ensure(OWNER, 'TOK1')
        # 用一把外部锁卡住线程退出：on_exit 挂死
        gate = threading.Event()
        original_exit = l1._on_exit
        l1._on_exit = lambda lis: (gate.wait(5), original_exit(lis))
        time.sleep(0.05)
        l1.stop_event.set()
        # teardown 的 join 在闩外——把超时压到极短加速测试
        with mock.patch('platforms.wechat_listener_registry.'
                        'TEARDOWN_JOIN_TIMEOUT_SEC', 0.1):
            ok = registry.teardown(OWNER, l1.token_fp)
        self.assertFalse(ok)   # 可重试失败，占位保留
        # 占位期间 ensure 返回 stopping（不重建双消费）
        l2, st = self.ensure(OWNER, 'TOK1')
        self.assertIsNone(l2)
        self.assertEqual(st, 'stopping')
        # 占位期间跨 owner 仍被占（所有权保留）
        l3, st3 = self.ensure(OTHER, 'TOK1')
        self.assertEqual(st3, 'owner_conflict')
        gate.set()   # 放行退出
        l1.thread.join(timeout=2)

    def test_teardown_all_marks_before_first_join(self):
        """批量停止先锁内标记全部 stopping 再逐条 join——首条 join
        期间其余流已撤销资格（不再消费、不可发布/复用）"""
        registry, ensure = _make_registry_with_real_threads(self)
        gate = threading.Event()
        l1, _ = ensure(OWNER, 'TOK1')
        l2, _ = ensure(OWNER, 'TOK2')
        # 卡住 l1 退出（模拟在途 get_updates）
        orig1 = l1._on_exit
        l1._on_exit = lambda lis: (gate.wait(2), orig1(lis))
        l1.thread.join = lambda *a, **k: gate.wait(2)   # join 即阻塞
        done = []
        t = threading.Thread(
            target=lambda: done.append(registry.teardown_all(OWNER)))
        t.start()
        time.sleep(0.15)   # teardown_all 进入首条 join
        # 其余流此刻已被标记（资格撤销先于 join）
        self.assertTrue(l2.stopping)
        self.assertFalse(registry.publish_primary(OWNER, l2.token_fp))
        gate.set()
        t.join(timeout=3)
        l2.stop_event.set()

    def test_start_failure_releases_registration(self):
        """线程创建失败：按实例身份撤销登记与占用——不留死占位
        （后续 ensure 可重建，而非 reused 拿到死实例）"""
        registry = ListenerRegistry()

        def on_exit(listener):
            registry._finalize_listener(listener)
        with mock.patch('platforms.wechat_listener_registry.'
                        'TokenListener.start',
                        side_effect=RuntimeError('no thread')):
            first, st1 = registry.ensure(
                OWNER, 'TOK1', on_message=_noop(),
                on_error=_noop(), on_exit=on_exit)
        self.assertIsNone(first)
        self.assertEqual(st1, 'stopping')
        # 占位已撤销：重建成功
        second, st2 = registry.ensure(
            OWNER, 'TOK1', on_message=_noop(),
            on_error=_noop(), on_exit=on_exit)
        self.assertEqual(st2, 'started')
        second.stop_event.set()

    def test_exit_cleans_by_instance_identity(self):
        """旧线程 finally 按对象身份清占位——不误删新实例占用"""
        registry = self.registry
        l1, _ = self.ensure(OWNER, 'TOK1')
        # 模拟：on_exit 被延迟到「新实例已重建」之后（身份校验防误删）
        # 直接测 _finalize_listener 的身份校验分支
        l2, _ = self.ensure(OWNER, 'TOK2')
        # l2 手动替换 l1 的登记位（模拟竞态后新实例占了同 fp 位）
        with registry._container_lock:
            registry._listeners[OWNER][l1.token_fp] = l2
            registry._token_owner[l1.token_fp] = (OWNER, l2)
        l1._on_exit(l1)   # 旧实例迟到退出
        # 新实例的登记与占用均未被误删（清理按对象身份）
        self.assertIs(registry.get_listener(OWNER, l1.token_fp), l2)
        self.assertEqual(registry._token_owner[l1.token_fp], (OWNER, l2))
        l1.stop_event.set()
        l2.stop_event.set()


class TestListenerLoopCallbacks(unittest.TestCase):
    """TokenListener 轮询循环的回调契约（mock client 直驱）"""

    def _run_listener(self, responses, on_error=None):
        """直跑 _run（不 start 线程），client mock 挂到实例"""
        listener = TokenListener(OWNER, 'TOK', '',
                                 on_message=_noop(),
                                 on_error=on_error or (lambda l, r: True),
                                 on_exit=_noop())
        client = mock.MagicMock()

        def next_resp(cursor):
            if responses:
                return responses.pop(0)
            return {'ret': 0, 'msgs': [], '_timeout': True}
        client.get_updates.side_effect = next_resp
        listener.client = client
        return listener

    def test_on_message_called_per_msg_and_cursor_advances(self):
        """消息逐条回调、cursor 推进、退出回调触发"""
        msgs = [{'from_user_id': OWNER, 'context_token': 'c1',
                 'item_list': [{'type': 1, 'text_item': {'text': 'hi'}}]}]
        received = []
        listener = TokenListener(
            OWNER, 'TOK', '',
            on_message=lambda l, m: received.append(m) or l.stop_event.set(),
            on_error=lambda l, r: True,
            on_exit=_noop())
        client = mock.MagicMock()
        client.get_updates.side_effect = [
            {'ret': 0, 'msgs': msgs, 'get_updates_buf': 'cur1'},
            {'ret': 0, 'msgs': [], '_timeout': True}]
        listener.client = client
        exited = []
        listener._on_exit = lambda l: exited.append(l)
        listener._run()
        self.assertEqual(len(received), 1)
        self.assertEqual(listener.cursor, 'cur1')
        self.assertEqual(exited, [listener])

    def test_on_error_terminal_exits(self):
        """on_error 返回 True（终态）：循环退出"""
        listener = self._run_listener(
            [{'ret': 0, 'errcode': -14}])
        listener._run()   # 不挂死即通过

    def test_on_error_false_backs_off_then_exits_on_stop(self):
        """on_error 返回 False（退避）：等待后重试；stop 打断退避"""
        calls = []
        listener = TokenListener(
            OWNER, 'TOK', '',
            on_message=_noop(),
            on_error=lambda l, r: calls.append(r) or l.stop_event.set(),
            on_exit=_noop())
        client = mock.MagicMock()
        client.get_updates.side_effect = [{'ret': 0, 'errcode': -2}]
        listener.client = client
        listener._run()
        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
