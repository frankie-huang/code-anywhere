"""命令域核心测试（services/command_core）

钉住提炼自飞书壳的命令编排行为：/stop /copy 转发与回执文案、
/mute /unmute 三路分流与文案（list 渲染归平台壳）、
resolve_quoted_session 定位协议。
文案断言与提炼前飞书行为逐字一致（回退基线 a2b2ae2）。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

import services.command_core as cc  # noqa: E402

BINDING = {'_owner_id': 'ou_owner', 'callback_url': 'http://cb'}


def _sync_background():
    """将 run_in_background 替换为同步执行，测试可顺序断言"""
    return mock.patch.object(
        cc, 'run_in_background',
        side_effect=lambda func, args=(): func(*args))


class TestParseCommandArgs(unittest.TestCase):
    """参数解析（--dir/--cmd/prompt）"""

    def test_plain_prompt(self):
        self.assertEqual(cc.parse_command_args('hello world'),
                         (True, '', '', 'hello world'))

    def test_dir_and_cmd(self):
        self.assertEqual(
            cc.parse_command_args('--dir=/tmp --cmd=1 fix bug'),
            (True, '/tmp', '1', 'fix bug'))

    def test_empty(self):
        self.assertEqual(cc.parse_command_args('  '), (True, '', '', ''))


class TestResolveQuotedSession(unittest.TestCase):
    """定位协议：resolved 返回 sid，失败按 RouteSource 发对应 hint"""

    def _resolve(self, source, session_id=''):
        event = object()
        reply = mock.Mock()
        with mock.patch.object(
                cc.SessionFacade, 'resolve_from_message',
                return_value={'source': source, 'session_id': session_id}):
            with _sync_background():
                result = cc.resolve_quoted_session(BINDING, event, reply)
        return result, reply

    def test_resolved_returns_session_id(self):
        result, reply = self._resolve('parent', 'sess-123')
        self.assertEqual(result, 'sess-123')
        reply.assert_not_called()

    def test_parent_not_found_sends_not_found_hint(self):
        result, reply = self._resolve('parent_not_found')
        self.assertEqual(result, '')
        reply.assert_called_once_with(cc.SESSION_NOT_FOUND_HINT)

    def test_unresolved_sends_unresolved_hint(self):
        result, reply = self._resolve('unresolved')
        self.assertEqual(result, '')
        reply.assert_called_once_with(cc.SESSION_UNRESOLVED_HINT)


class TestExecStop(unittest.TestCase):
    """/stop 转发与四态回执文案"""

    def _run(self, resp, forward_raises=False):
        reply = mock.Mock()
        with _sync_background():
            with mock.patch.object(
                    cc, 'forward_via_ws_or_http',
                    side_effect=Exception('boom') if forward_raises
                    else None,
                    **({} if forward_raises else {'return_value': resp})):
                cc.exec_stop(BINDING, 'sess-123', reply)
        return reply

    def test_stopped_with_queue(self):
        reply = self._run({'stopped': True, 'queue_cleared': 3})
        reply.assert_called_once_with('已停止当前任务，并清空 3 条排队指令')

    def test_stopped_only(self):
        reply = self._run({'stopped': True, 'queue_cleared': 0})
        reply.assert_called_once_with('已停止当前任务')

    def test_queue_only(self):
        reply = self._run({'stopped': False, 'queue_cleared': 2})
        reply.assert_called_once_with('当前没有执行中的任务，已清空 2 条排队指令')

    def test_idle(self):
        reply = self._run({'stopped': False, 'queue_cleared': 0})
        reply.assert_called_once_with('当前没有执行中的任务')

    def test_unreachable(self):
        reply = self._run(None)
        reply.assert_called_once_with('Callback 服务不可达，请检查服务状态')

    def test_rejected_without_stopped_key(self):
        # 提前拒绝（401 等无 stopped 键）：不得按空闲误报
        reply = self._run({'error': 'unauthorized'})
        reply.assert_called_once_with('停止请求失败，请稍后重试')

    def test_forward_error(self):
        reply = self._run(None, forward_raises=True)
        reply.assert_called_once_with('停止请求失败，请稍后重试')


class TestExecCopy(unittest.TestCase):
    """/copy 转发：payload 组装与错误分支（结果由 callback 直发）"""

    def _run(self, resp):
        reply = mock.Mock()
        with _sync_background():
            with mock.patch.object(cc, 'forward_via_ws_or_http',
                                   return_value=resp) as fwd:
                cc.exec_copy(BINDING, 'sess-123', 'chat-1', 'msg-9', reply)
        return reply, fwd

    def test_payload_and_ok_silent(self):
        reply, fwd = self._run({'ok': True})
        fwd.assert_called_once_with(
            BINDING, '/cb/agent/copy',
            {'session_id': 'sess-123', 'chat_id': 'chat-1', 'message_id': 'msg-9'},
            timeout=60)
        reply.assert_not_called()

    def test_not_ok_only_logs(self):
        reply, _ = self._run({'ok': False, 'error': 'session expired'})
        reply.assert_not_called()

    def test_rejected_without_ok_key(self):
        # 提前拒绝（无 ok 键）：不再静默，统一失败提示
        reply, _ = self._run({'error': 'unauthorized'})
        reply.assert_called_once_with('复制请求失败，请稍后重试')

    def test_unreachable(self):
        reply, _ = self._run(None)
        reply.assert_called_once_with('Callback 服务不可达，请检查服务状态')


class TestExecMute(unittest.TestCase):
    """/mute /unmute 三路分流与文案（explicit_id 区分纠错指引）"""

    def _exec(self, fn, args, session_id, action_ret, action):
        reply = mock.Mock()
        with _sync_background():
            with mock.patch.object(cc.SessionFacade, action,
                                   return_value=action_ret):
                fn(BINDING, args, session_id, reply)
        return reply

    # ---- 会话静音 ----

    def test_mute_session_explicit_changed(self):
        reply = self._exec(cc.exec_mute, 'sess-abc12345', '',
                           True, 'mute')
        reply.assert_called_once_with(
            '已静音 session `sess-abc`，后续消息将不再推送到此处。')

    def test_mute_session_explicit_unchanged(self):
        reply = self._exec(cc.exec_mute, 'sess-abc12345', '',
                           False, 'mute')
        reply.assert_called_once_with(
            'session `sess-abc` 已处于静音状态。')

    def test_mute_session_explicit_failure_keeps_hint(self):
        reply = self._exec(cc.exec_mute, 'sess-abc12345', '',
                           None, 'mute')
        reply.assert_called_once_with(
            '静音操作失败，请确认 session ID 是否完整且正确。')

    def test_mute_current_session_changed(self):
        reply = self._exec(cc.exec_mute, '', 'sess-cur12345',
                           True, 'mute')
        reply.assert_called_once_with(
            '已静音 session `sess-cur`，后续消息将不再推送到此处。'
            '发送消息继续会话时会自动解除静音，也可通过 /unmute 手动解除。')

    def test_mute_current_session_failure_points_to_log(self):
        reply = self._exec(cc.exec_mute, '', 'sess-cur12345',
                           None, 'mute')
        reply.assert_called_once_with('静音操作失败，请查看日志。')

    def test_unmute_session_explicit_changed(self):
        reply = self._exec(cc.exec_unmute, 'sess-abc12345', '',
                           True, 'unmute')
        reply.assert_called_once_with('已解除 session `sess-abc` 的静音。')

    def test_unmute_current_session_failure_points_to_log(self):
        reply = self._exec(cc.exec_unmute, '', 'sess-cur12345',
                           None, 'unmute')
        reply.assert_called_once_with('解除静音失败，请查看日志。')

    # ---- 目录静音 ----

    def _exec_dir(self, fn, args, ret):
        reply = mock.Mock()
        with _sync_background():
            with mock.patch.object(cc.SessionFacade, 'mute_dir',
                                   return_value=ret) as action:
                fn(BINDING, args, '', reply)
        return reply, action

    def test_mute_dir_recursive(self):
        reply, action = self._exec_dir(
            cc.exec_mute, '/data/proj/**', {'message': '已静音'})
        action.assert_called_once_with(BINDING, '/data/proj', recursive=True)
        reply.assert_called_once_with('目录 `/data/proj/**` 已静音')

    def test_mute_dir_bare_glob_normalized_to_root(self):
        reply, action = self._exec_dir(
            cc.exec_mute, '/**', {'message': '已静音'})
        action.assert_called_once_with(BINDING, '/', recursive=True)
        reply.assert_called_once_with('目录 `/**` 已静音')

    def test_mute_dir_failure(self):
        reply, _ = self._exec_dir(cc.exec_mute, '/data', None)
        reply.assert_called_once_with('目录静音操作失败，请查看日志。')



class TestResolveCommandWithInheritance(unittest.TestCase):
    """/new 命令继承编排：--cmd 显式 > 会话继承 > agent 首条 > 全局默认"""

    BINDING = {
        '_owner_id': 'ou_owner',
        'default_agent': 'claude',
        'claude_commands': ['claude', 'claude --model opus'],
        'codex_commands': ['codex'],
    }

    def _resolve(self, cmd_arg, session_id='', fetched=None):
        with mock.patch.object(
                cc.SessionFacade, 'fetch_session_info',
                return_value=fetched if fetched is not None else {}):
            return cc.resolve_command_with_inheritance(
                self.BINDING, session_id, cmd_arg)

    def test_explicit_cmd_wins_without_fetch(self):
        with mock.patch.object(cc.SessionFacade, 'fetch_session_info') as fetch:
            result = cc.resolve_command_with_inheritance(
                self.BINDING, 'sess-1', '1')
        fetch.assert_not_called()
        self.assertEqual(result, (True, 'claude --model opus', 'claude', ''))

    def test_explicit_cmd_error_passthrough(self):
        ok, command, agent_type, err = self._resolve('bad::cmd')
        self.assertFalse(ok)
        self.assertEqual(command, '')
        self.assertIn('无效的命令', err)

    def test_inherited_command_and_agent(self):
        result = self._resolve(
            '', 'sess-1',
            fetched={'command': 'claude --model opus', 'agent_type': 'claude'})
        self.assertEqual(result, (True, 'claude --model opus', 'claude', ''))

    def test_inherited_agent_only_uses_its_first_command(self):
        result = self._resolve(
            '', 'sess-1', fetched={'command': '', 'agent_type': 'codex'})
        self.assertEqual(result, (True, 'codex', 'codex', ''))

    def test_inherited_unregistered_agent_falls_back_to_default(self):
        result = self._resolve(
            '', 'sess-1', fetched={'command': '', 'agent_type': 'gpt'})
        self.assertEqual(result, (True, 'claude', 'claude', ''))

    def test_null_fields_normalized_to_default_chain(self):
        # 脏记录字段为 null（JSON null → Python None）——归一为未继承
        result = self._resolve(
            '', 'sess-1', fetched={'command': None, 'agent_type': None})
        self.assertEqual(result, (True, 'claude', 'claude', ''))

    def test_empty_session_id_skips_fetch(self):
        with mock.patch.object(cc.SessionFacade, 'fetch_session_info') as fetch:
            result = cc.resolve_command_with_inheritance(
                self.BINDING, '', '')
        fetch.assert_not_called()
        self.assertEqual(result, (True, 'claude', 'claude', ''))

    def test_fetch_failure_contract_empty_dict(self):
        # fetch_session_info 失败契约：返回空 dict（字段全空等价）
        result = self._resolve('', 'sess-1', fetched={})
        self.assertEqual(result, (True, 'claude', 'claude', ''))

    def test_binding_without_commands_reports_error(self):
        with mock.patch.object(
                cc.SessionFacade, 'fetch_session_info',
                return_value={}):
            ok, command, agent_type, err = cc.resolve_command_with_inheritance(
                {'_owner_id': 'x'}, '', '')
        self.assertFalse(ok)
        self.assertIn('没有命令列表', err)


class TestExecNotify(unittest.TestCase):
    """/notify 转发与结果文案（query 全量展示含 @ 行）"""

    def _run(self, parsed, resp):
        reply = mock.Mock()
        with _sync_background():
            with mock.patch.object(cc, 'forward_via_ws_or_http',
                                   return_value=resp) as fwd:
                cc.exec_notify(BINDING, parsed, reply)
        return reply, fwd

    def test_hook_payload_reply_and_status(self):
        config = {'hook_stop_enabled': False, 'hook_prompt_enabled': True}
        reply, fwd = self._run(('set_hook', 'stop', False), {'ok': True, 'config': config})
        fwd.assert_called_once_with(BINDING, '/cb/notify/config',
                                    {'action': 'set_hook', 'hook': 'stop', 'enabled': False})
        reply.assert_called_once_with('已关闭 stop 通知。')
        reply, _ = self._run(('query',), {'ok': True, 'config': config})
        # 完整回执逐行比对：锁定行序、唯一性与 Hook 块置底
        self.assertEqual(
            '- @ 对象：自己（默认）\n'
            '- @ 时段：全天\n'
            '- 通知模板：default\n'
            '- 权限通知延迟：0 秒（立即发送）\n'
            '- Hook 通知：\n'
            '  - prompt：on\n'
            '  - permission：on\n'
            '  - stop：off',
            reply.call_args[0][0])

    def test_delay_set_payload_and_text(self):
        reply, fwd = self._run(
            ('set_permission_delay', 30),
            {'ok': True, 'config': {'permission_delay': 30}})
        fwd.assert_called_once_with(
            BINDING, '/cb/notify/config',
            {'action': 'set_permission_delay', 'delay': 30})
        reply.assert_called_once_with('已设置权限通知延迟：30 秒。')

    def test_delay_clear(self):
        reply, _ = self._run(('clear_permission_delay',),
                             {'ok': True, 'config': {}})
        reply.assert_called_once_with('已恢复默认权限通知延迟。')

    def test_query_shows_full_config_including_at(self):
        reply, _ = self._run(
            ('query',),
            {'ok': True, 'config': {
                'at_user': 'all', 'at_start': '', 'at_end': '',
                'permission_delay': 5}})
        text = reply.call_args[0][0]
        self.assertIn('@ 对象：所有人', text)
        self.assertIn('@ 时段：全天', text)
        self.assertIn('权限通知延迟：5 秒', text)


    def test_template_set_payload_and_text(self):
        adapter = mock.Mock()
        adapter.platform_name.return_value = 'wechat'
        with mock.patch('platforms.get_im_adapter', return_value=adapter):
            reply, fwd = self._run(
                ('set_template', 'simple'),
                {'ok': True, 'config': {'template': 'simple'}})
        fwd.assert_called_once_with(
            BINDING, '/cb/notify/config',
            {'action': 'set_template', 'template': 'simple'})
        reply.assert_called_once_with(
            '已设置通知模板：simple。\n\n在 `src/templates/wechat/simple/` 下放入'
            '同名模板文件即生效，未覆盖的消息类型自动回退默认档。')

    def test_template_query_shows_variant(self):
        reply, _ = self._run(
            ('query',),
            {'ok': True, 'config': {'at_user': 'self', 'at_start': '',
                                    'at_end': '', 'template': 'simple'}})
        self.assertIn('通知模板：simple', reply.call_args[0][0])

    def test_set_template_failure_reports_error(self):
        """set_template 失败回执（端点拒绝时核心的文案）"""
        reply, fwd = self._run(
            ('set_template', 'default'),
            {'ok': False, 'error': 'Invalid template name'})
        fwd.assert_called_once_with(
            BINDING, '/cb/notify/config',
            {'action': 'set_template', 'template': 'default'})
        reply.assert_called_once_with('通知配置操作失败，请查看日志。')

    def test_not_ok_reports_failure(self):
        reply, _ = self._run(('query',), {'ok': False})
        reply.assert_called_once_with('通知配置操作失败，请查看日志。')


class TestGetAgentSlashCommands(unittest.TestCase):
    """Agent 斜杠命令收集：冲突过滤、多 agent 归属、缓存"""

    def _collect(self, builtin_names):
        class _Info(object):
            def __init__(self, brief):
                self.brief = brief
                self.examples = []

        class _Adapter(object):
            display_name = 'X'

            def __init__(self, cmds):
                self._cmds = cmds

            def get_slash_commands(self):
                return self._cmds

        adapters = {'claude': _Adapter({'compact': _Info('b1'),
                                        'stop': _Info('conflict')}),
                    'codex': _Adapter({'compact': _Info('b2')})}
        with mock.patch.dict(cc.__dict__, {'_agent_slash_cache': None}), \
             mock.patch('config.VALID_AGENTS', ['claude', 'codex']), \
             mock.patch('agents.get_agent_adapter',
                        side_effect=lambda at: adapters[at]):
            return cc.get_agent_slash_commands(builtin_names)

    def test_collect_filters_builtin_and_merges_agents(self):
        commands, cmd_agents = self._collect({'stop'})
        self.assertEqual(sorted(commands.keys()), ['compact'])
        # 与内置冲突的 stop 被过滤；compact 取首个 adapter 的 info
        self.assertEqual(commands['compact'].brief, 'b1')
        self.assertEqual(cmd_agents['compact'], ['X', 'X'])


if __name__ == '__main__':
    unittest.main()
