"""微信斜杠命令壳测试（handlers/wechat/command.py）

覆盖：分发判定（非 / 前缀放行、args 由分发切好）、三级会话定位
（引用锚点 > 活跃默认会话 > 提示引用；引用未命中不落默认）、
mute/unmute 有参直达不定位、stop/copy 核心接线、/new 参数分支与
目录三级、/reply 仅引用限定与 --cmd 解析、/help 清单。
核心编排（exec_* 内部转发与文案）由 tests/test_command_core.py 覆盖。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from handlers.wechat import command as wechat_command  # noqa: E402
from platforms.models import IMEvent, IMEventKind  # noqa: E402
from platforms.wechat_adapter import WeChatAdapter  # noqa: E402

OWNER = 'u_owner'
BINDING = {'owner_id': OWNER, 'callback_url': 'http://cb',
           'auth_token': 't', 'default_chat_session_id': 'sess-default',
           'default_chat_dir': '/default/dir', 'default_agent': 'claude',
           'claude_commands': ['claude']}
# 不含 default_chat_session_id 的裸 binding——三级定位第三级为空
BARE_BINDING = {'owner_id': OWNER, 'callback_url': 'http://cb',
                'auth_token': 't', 'default_agent': 'claude',
                'claude_commands': ['claude']}


def _patch_outbound(testcase, adapter):
    """把出站与管理员门控两个 get_im_adapter 读取点都指向同一 mock adapter

    handlers.outbound（reply_* 出站）与 handlers.wechat.command（owner
    门控）各自 from-import 了工厂，须分别 patch；隔离优先，某测试类
    用不到的读取点也一并覆盖。
    """
    for target in ('handlers.outbound.get_im_adapter',
                   'handlers.wechat.command.get_im_adapter'):
        patched = mock.patch(target, return_value=adapter)
        patched.start()
        testcase.addCleanup(patched.stop)


def _event(text='', **kwargs):
    ev = IMEvent(IMEventKind.MESSAGE)
    ev.owner_id = OWNER
    ev.sender_open_id = OWNER
    ev.text = text
    ev.message_id = 'm1'
    for k, v in kwargs.items():
        setattr(ev, k, v)
    return ev


class TestCommandDispatch(unittest.TestCase):
    """分发判定与 /help、未知命令"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def test_non_slash_passes_through(self):
        """非 / 前缀：False 放行（走续聊）"""
        handled = wechat_command.handle_command(_event('普通消息'), BINDING)
        self.assertFalse(handled)
        self.adapter.cb_send_message.assert_not_called()

    def test_unknown_command_replies_hint(self):
        handled = wechat_command.handle_command(_event('/nope'), BINDING)
        self.assertTrue(handled)
        text = self.adapter.cb_send_message.call_args[0][1]
        self.assertIn('未知指令：`/nope`', text)
        self.assertIn('`/help`', text)

    def test_help_lists_commands_and_bind(self):
        handled = wechat_command.handle_command(_event('/help'), BINDING)
        self.assertTrue(handled)
        # help 产出 markdown，经 markdown 通道发送（两通道同 transport）
        text = self.adapter.cb_send_message.call_args[0][1]
        # mock 的 get_owner_id 返回非 OWNER：非管理员视角，不渲染管理员块
        self.assertNotIn('管理员指令', text)
        for name in ('new', 'reply', 'mute', 'unmute', 'stop', 'copy', 'ping'):
            self.assertIn('/%s' % name, text)
        self.assertIn('/bind', text)

    def test_help_renders_admin_block_for_owner(self):
        """owner 视角渲染管理员块——门控与 /users 同源（get_owner_id）"""
        self.adapter.get_owner_id.return_value = OWNER
        handled = wechat_command.handle_command(_event('/help'), BINDING)
        self.assertTrue(handled)
        text = self.adapter.cb_send_message.call_args[0][1]
        self.assertIn('管理员指令', text)
        self.adapter.get_owner_id.assert_called_once_with()

    def test_ping_replies_without_session(self):
        """/ping 连接级探活：无会话上下文（无引用、无默认会话）也可用，
        回执固定文案，不触发任何会话定位"""
        handled = wechat_command.handle_command(_event('/ping'), BARE_BINDING)
        self.assertTrue(handled)
        self.adapter.cb_send_message.assert_called_once_with(
            'markdown', '✅ 收到，推送已恢复', OWNER, '')


class TestSessionResolution(unittest.TestCase):
    """三级定位经 /stop 验证：锚点 ok > 默认会话 > 空提示；none 不落默认"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def _dispatch_stop(self, binding, **event_kwargs):
        with mock.patch.object(wechat_command, 'exec_stop') as exec_stop:
            handled = wechat_command.handle_command(
                _event('/stop', **event_kwargs), binding)
        return handled, exec_stop

    def test_quoted_anchor_wins(self):
        handled, exec_stop = self._dispatch_stop(
            BINDING, match_status='ok', session_id='sess-anchor')
        self.assertTrue(handled)
        exec_stop.assert_called_once()
        self.assertEqual(exec_stop.call_args[0][1], 'sess-anchor')
        self.adapter.cb_send_message.assert_not_called()

    def test_no_quote_falls_back_to_default_session(self):
        handled, exec_stop = self._dispatch_stop(BINDING)
        self.assertTrue(handled)
        self.assertEqual(exec_stop.call_args[0][1], 'sess-default')

    def test_bare_binding_without_default_hints(self):
        handled, exec_stop = self._dispatch_stop(BARE_BINDING)
        self.assertTrue(handled)
        exec_stop.assert_not_called()
        self.assertIn('无法确定目标会话',
                      self.adapter.cb_send_message.call_args[0][1])

    def test_stale_anchor_does_not_fall_back_to_default(self):
        """引用未命中（残留通知）：不落默认会话，防误操作旧会话"""
        handled, exec_stop = self._dispatch_stop(
            BINDING, match_status='none')
        self.assertTrue(handled)
        exec_stop.assert_not_called()
        self.adapter.cb_send_message.assert_called_once()


class TestMuteCommands(unittest.TestCase):
    """/mute /unmute 壳接线：有参直达不定位，无参三级定位"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def test_mute_with_dir_arg_skips_resolution(self):
        """目录直达：不做当前会话定位（定位失败不应拦截直达操作）"""
        with mock.patch.object(wechat_command, 'exec_mute') as exec_mute:
            handled = wechat_command.handle_command(
                _event('/mute /data/proj/**',
                                     match_status='none'),
                BARE_BINDING)
        self.assertTrue(handled)
        exec_mute.assert_called_once()
        binding_arg, args_arg, sid_arg = exec_mute.call_args[0][:3]
        self.assertEqual(args_arg, '/data/proj/**')
        self.assertEqual(sid_arg, '')
        self.adapter.cb_send_message.assert_not_called()

    def test_mute_without_args_resolves_current_session(self):
        with mock.patch.object(wechat_command, 'exec_mute') as exec_mute:
            handled = wechat_command.handle_command(
                _event('/mute', match_status='ok',
                                     session_id='sess-anchor'),
                BINDING)
        self.assertTrue(handled)
        binding_arg, args_arg, sid_arg = exec_mute.call_args[0][:3]
        self.assertEqual(args_arg, '')
        self.assertEqual(sid_arg, 'sess-anchor')

    def test_unmute_without_resolution_target_hints(self):
        with mock.patch.object(wechat_command, 'exec_unmute') as exec_unmute:
            handled = wechat_command.handle_command(
                _event('/unmute'), BARE_BINDING)
        self.assertTrue(handled)
        exec_unmute.assert_not_called()
        self.assertIn('无法确定目标会话',
                      self.adapter.cb_send_message.call_args[0][1])


class TestNewCommand(unittest.TestCase):
    """/new 参数分支与目录三级优先级"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def _dispatch(self, text, binding=BINDING, **event_kwargs):
        handled = wechat_command.handle_command(
            _event(text, **event_kwargs), binding)
        return handled

    def test_missing_prompt_hints_usage(self):
        self._dispatch('/new --dir=/data')
        self.assertIn('请附带问题内容',
                      self.adapter.cb_send_message.call_args[0][1])

    def test_missing_dir_hints_options(self):
        self._dispatch('/new 问题', binding=BARE_BINDING)
        self.assertIn('未指定工作目录',
                      self.adapter.cb_send_message.call_args[0][1])

    def test_parse_error_hints_format(self):
        """解析失败分支接线（shlex 异常经 mock 触发——posix=False 下
        实际输入几乎不抛错，此处只钉壳对失败返回的处理）"""
        with mock.patch.object(
                wechat_command, 'parse_command_args',
                return_value=(False, '', '', '')):
            self._dispatch('/new --dir=/whatever')
        self.assertIn('参数格式错误',
                      self.adapter.cb_send_message.call_args[0][1])

    def test_dir_priority_arg_over_anchor_and_default(self):
        """--dir 显式 > 引用锚点继承 > 默认目录"""
        ev = _event('/new --dir=/explicit 问题', match_status='ok',
                    session_id='sess-a', project_dir='/anchor/dir')
        with mock.patch.object(wechat_command, 'run_in_background') as bg:
            wechat_command.handle_command(ev, BINDING)
        # run_in_background(_forward_new, (event, binding, sid, dir, ...))
        forwarded_args = bg.call_args[0][1]
        self.assertEqual(forwarded_args[3], '/explicit')

    def test_dir_priority_anchor_over_default(self):
        ev = _event('/new 问题', match_status='ok',
                    session_id='sess-a', project_dir='/anchor/dir')
        with mock.patch.object(wechat_command, 'run_in_background') as bg:
            wechat_command.handle_command(ev, BINDING)
        forwarded_args = bg.call_args[0][1]
        self.assertEqual(forwarded_args[3], '/anchor/dir')

    def test_dir_falls_back_to_default(self):
        with mock.patch.object(wechat_command, 'run_in_background') as bg:
            self._dispatch('/new 问题')
        forwarded_args = bg.call_args[0][1]
        self.assertEqual(forwarded_args[3], '/default/dir')

    def test_forward_new_chain(self):
        """后台链：继承编排 → 转发 /cb/agent/new → 默认目录写回 → 回执"""
        ev = _event('/new 问题', match_status='ok', session_id='sess-a')
        with mock.patch.object(
                wechat_command, 'resolve_command_with_inheritance',
                return_value=(True, 'claude', 'claude', '')) as inherit, \
             mock.patch.object(
                 wechat_command, 'run_in_background',
                 side_effect=lambda fn, args=(): fn(*args)), \
             mock.patch.object(
                 wechat_command, 'forward_via_ws_or_http',
                 return_value={'status': 'processing',
                               'session_id': 'sess-real'}) as fwd, \
             mock.patch(
                 'handlers.wechat.event.persist_default_session') as persist:
            wechat_command.handle_command(ev, BINDING)
        inherit.assert_called_once_with(BINDING, 'sess-a', '')
        self.assertEqual(fwd.call_args[0][1], '/cb/agent/new')
        # 默认目录（/default/dir）新建成功 → 写回真实 session_id
        persist.assert_called_once_with(OWNER, 'sess-real')


class TestReplyCommand(unittest.TestCase):
    """/reply 仅引用限定、--cmd 解析与 payload 构造"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def _dispatch(self, text, binding=BINDING, **event_kwargs):
        return wechat_command.handle_command(
            _event(text, **event_kwargs), binding)

    def test_requires_quoted_anchor(self):
        handled = self._dispatch('/reply 问题')
        self.assertTrue(handled)
        self.assertIn('仅支持在引用系统通知消息',
                      self.adapter.cb_send_message.call_args[0][1])

    def test_rejects_dir_arg(self):
        handled = self._dispatch(
            '/reply --dir=/x 问题', match_status='ok', session_id='s',
            project_dir='/p')
        self.assertTrue(handled)
        self.assertIn('不支持 `--dir`',
                      self.adapter.cb_send_message.call_args[0][1])

    def test_requires_prompt(self):
        handled = self._dispatch(
            '/reply --cmd=0', match_status='ok', session_id='s',
            project_dir='/p')
        self.assertTrue(handled)
        self.assertIn('请附带问题内容',
                      self.adapter.cb_send_message.call_args[0][1])

    def test_payload_without_cmd_keeps_command_empty(self):
        """无 --cmd 时 command 必须为空（端点从 session 沿用原命令）"""
        ev = _event('/reply 问题', match_status='ok', session_id='sess-a',
                    project_dir='/proj')
        with mock.patch.object(
                wechat_command, 'run_in_background',
                side_effect=lambda fn, args=(): fn(*args)), \
             mock.patch.object(
                 wechat_command, 'forward_via_ws_or_http',
                 return_value={'status': 'processing'}) as fwd:
            wechat_command.handle_command(ev, BINDING)
        self.assertEqual(fwd.call_args[0][1], '/cb/agent/continue')
        payload = fwd.call_args[0][2]
        self.assertEqual(payload['session_id'], 'sess-a')
        self.assertEqual(payload['project_dir'], '/proj')
        self.assertEqual(payload['prompt'], '问题')
        self.assertNotIn('command', payload)
        self.assertNotIn('agent_type', payload)

    def test_payload_with_cmd_carries_command(self):
        ev = _event('/reply --cmd=0 问题', match_status='ok',
                    session_id='sess-a', project_dir='/proj')
        with mock.patch.object(
                wechat_command, 'run_in_background',
                side_effect=lambda fn, args=(): fn(*args)), \
             mock.patch.object(
                 wechat_command, 'forward_via_ws_or_http',
                 return_value={'status': 'processing'}) as fwd:
            wechat_command.handle_command(ev, BINDING)
        payload = fwd.call_args[0][2]
        self.assertEqual(payload['command'], 'claude')
        self.assertEqual(payload['agent_type'], 'claude')


class TestEventEntryDispatch(unittest.TestCase):
    """handle_event 入口级：斜杠命令优先于锚点语义分流（含问卷锚点）"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def _dispatch_via_entry(self, text, **event_kwargs):
        from handlers.wechat import event as wechat_event

        ev = _event(text, **event_kwargs)
        with mock.patch.object(wechat_event, '_get_binding',
                               return_value=BINDING):
            wechat_event.handle_event(ev)
        return ev

    def test_command_wins_over_ask_question_anchor(self):
        """引用问卷通知发 /stop：按命令处理，不被当问卷选项解析"""
        with mock.patch.object(wechat_command, 'exec_stop') as exec_stop:
            self._dispatch_via_entry(
                '/stop', anchor_type='ask_question',
                match_status='ok', session_id='sess-a')
        exec_stop.assert_called_once()
        replied = self.adapter.cb_send_message.call_args
        self.assertTrue(replied is None or '不是选项编号' not in replied[0][1])

    def test_plain_answer_still_routed_to_questionnaire(self):
        """非命令文本仍走问卷答案分支（D1 语义不被拦截破坏）"""
        from handlers.wechat import answer as wechat_answer

        with mock.patch.object(wechat_answer, 'handle_answer') as handle_ans:
            self._dispatch_via_entry('y', anchor_type='ask_question',
                                     match_status='ok', session_id='sess-a')
        handle_ans.assert_called_once()


class TestNotifyCommands(unittest.TestCase):
    """/notify 微信子集：delay/status 走核心，@ 族拒绝"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def _dispatch(self, text, **event_kwargs):
        return wechat_command.handle_command(
            _event(text, **event_kwargs), BINDING)

    def test_usage_on_parse_error(self):
        handled = self._dispatch('/notify at')
        self.assertTrue(handled)
        self.assertIn('/notify permission delay', self.adapter.cb_send_message.call_args[0][1])

    def test_at_actions_rejected(self):
        handled = self._dispatch('/notify at all')
        self.assertTrue(handled)
        self.assertIn('不支持 @ 配置',
                      self.adapter.cb_send_message.call_args[0][1])

    def test_delay_forwards_to_core(self):
        with mock.patch.object(wechat_command, 'exec_notify') as exec_notify:
            handled = self._dispatch('/notify permission delay 30')
        self.assertTrue(handled)
        binding_arg, parsed_arg = exec_notify.call_args[0][:2]
        self.assertEqual(parsed_arg, ('set_permission_delay', 30))

    def test_status_forwards_to_core(self):
        with mock.patch.object(wechat_command, 'exec_notify') as exec_notify:
            handled = self._dispatch('/notify status')
        self.assertTrue(handled)
        self.assertEqual(exec_notify.call_args[0][1], ('query',))


class TestUsersCommand(unittest.TestCase):
    """/users：admin 校验与文本渲染"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def _dispatch(self, as_admin=True):
        self.adapter.get_owner_id.return_value = 'u_admin'
        sender = 'u_admin' if as_admin else 'u_other'
        ev = _event('/users', sender_open_id=sender, owner_id=OWNER)
        return wechat_command.handle_command(ev, BINDING)

    def test_non_admin_rejected(self):
        handled = self._dispatch(as_admin=False)
        self.assertTrue(handled)
        self.assertIn('仅限管理员', self.adapter.cb_send_message.call_args[0][1])

    def test_admin_gets_user_list(self):
        fake_store = mock.MagicMock()
        fake_store.get_all.return_value = {
            'u_a': {'default_agent': 'claude'}, 'u_b': {}}
        fake_registry = mock.MagicMock()
        fake_registry.get_status.return_value = {
            'authenticated_owner_ids': ['u_a'],
            'pending': [{'owner_id': 'u_b', 'client_ip': '1.2.3.4',
                         'waiting_seconds': 45}],
        }
        with mock.patch(
                'stores.binding_store.BindingStore.get_instance',
                return_value=fake_store), \
             mock.patch(
                 'services.ws_registry.WebSocketRegistry.get_instance',
                 return_value=fake_registry):
            handled = self._dispatch(as_admin=True)
        self.assertTrue(handled)
        text = self.adapter.cb_send_message.call_args[0][1]
        self.assertIn('🟢 **在线 (1)**', text)
        self.assertIn('u_a', text)
        self.assertIn('🟡 **等待授权 (1)**', text)
        self.assertIn('45s', text)


class TestSlashPassthrough(unittest.TestCase):
    """Agent 斜杠命令：入口判定分流（is_agent_slash），强制走续聊"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def _fake_slash_env(self):
        fake_info = mock.MagicMock()
        fake_adapter = mock.MagicMock()
        fake_adapter.get_slash_commands.return_value = {
            'compact': fake_info}
        fake_adapter.display_name = 'Claude'
        import services.command_core as cc
        return mock.patch.dict(cc.__dict__, {'_agent_slash_cache': None}), \
            mock.patch('config.VALID_AGENTS', ['claude']), \
            mock.patch('agents.get_agent_adapter', return_value=fake_adapter)

    def test_is_agent_slash_query(self):
        """/compact 为斜杠命令；网关命令与普通文本不是"""
        cache_patch, agents_patch, adapter_patch = self._fake_slash_env()
        with cache_patch, agents_patch, adapter_patch:
            self.assertTrue(wechat_command.is_agent_slash('/compact 参数'))
            self.assertFalse(wechat_command.is_agent_slash('/stop'))
            self.assertFalse(wechat_command.is_agent_slash('普通消息'))

    def test_slash_command_wins_over_ask_question_anchor(self):
        """问卷锚点下的斜杠命令走续聊（_handle_message），不被当问卷
        选项解析（handle_answer 不触发）"""
        from handlers.wechat import answer as wechat_answer
        from handlers.wechat import event as wechat_event

        ev = _event('/compact', anchor_type='ask_question',
                    match_status='ok', session_id='sess-a')
        cache_patch, agents_patch, adapter_patch = self._fake_slash_env()
        with cache_patch, agents_patch, adapter_patch, \
             mock.patch.object(wechat_event, '_get_binding',
                               return_value=BINDING), \
             mock.patch.object(wechat_event, '_handle_message') as msg, \
             mock.patch.object(wechat_answer, 'handle_answer') as ans:
            wechat_event.handle_event(ev)
        msg.assert_called_once()
        ans.assert_not_called()


class TestMuteListRendering(unittest.TestCase):
    """/mute list 壳渲染：markdown 分组列表（飞书为卡片，形态差异归壳）"""

    def setUp(self):
        self.adapter = mock.MagicMock(spec=WeChatAdapter)
        _patch_outbound(self, self.adapter)

    def _dispatch(self, listing):
        # 后台调度替换为同步执行：渲染在 mock 作用域内完成，避免
        # 线程晚于 mock 退出运行（读到真实门面 / 断言取不到调用）
        with mock.patch.object(
                wechat_command, 'run_in_background',
                side_effect=lambda fn, args=(): fn(*args)), \
             mock.patch.object(wechat_command, 'SessionFacade') as facade:
            facade.list_muted.return_value = listing
            handled = wechat_command.handle_command(
                _event('/mute list'), BINDING)
        return handled

    def test_list_renders_usage_dirs_and_grouped_sessions(self):
        handled = self._dispatch({
            'dirs': [{'project_dir': '/data', 'status': 'muted',
                      'muted_at': 1762000000}],
            'sessions': [
                {'session_id': 'sess-full-id-001', 'project_dir': '/data',
                 'muted_at': 1762000000},
                {'session_id': '5024dd7d-orphan', 'project_dir': '',
                 'muted_at': 1762000001},
            ],
        })
        self.assertTrue(handled)
        text = self.adapter.cb_send_message.call_args[0][1]
        # 三节标题同级；用法提示为无序列表（微信引用块内无法换行）
        self.assertIn('**静音和加白规则**', text)
        self.assertIn('- 目录：`/mute /path`  `/unmute /path`', text)
        self.assertIn('- 会话：`/mute` `/unmute`（在会话内）', text)
        # 目录规则带日期
        self.assertIn('**目录规则 (1)**', text)
        self.assertIn('`/data`  [静音·自身]  2025-11-01', text)
        # 会话按目录分组；空目录显示未关联（对齐飞书卡片）
        self.assertIn('**已静音的会话 (2)**', text)
        self.assertIn('\U0001F4C1 /data', text)
        self.assertIn('- `sess-full-id-001`  2025-11-01', text)
        self.assertIn('\U0001F4C1 (未关联目录)', text)
        self.assertIn('- `5024dd7d-orphan`  2025-11-01', text)

    def test_list_empty(self):
        handled = self._dispatch({'dirs': [], 'sessions': []})
        self.assertTrue(handled)
        self.assertIn('没有任何静音和加白规则',
                      self.adapter.cb_send_message.call_args[0][1])


if __name__ == '__main__':
    unittest.main()
