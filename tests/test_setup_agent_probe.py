"""setup_deps Agent 命令参数探测测试

钉住两段式探测的契约：
- 快路径：一次 shell 取齐全部命令的 --help，声明了目标参数的直接判支持，
  不再实探（实探会真的启动一次 Agent 进程，秒级）
- 慢路径：help 未声明、批量执行失败或超时的命令逐条回落实探
- 正则只认选项声明列：不吃帮助正文里顺带提到的参数名，也不把
  exec-server 这类前缀同形的子命令当成 exec
- 规则表自洽：每种 Agent 的 probe 方法名都能解析到可调用的实探方法
"""

import os
import subprocess
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'src', 'setup'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

import setup_deps  # noqa: E402

# 真实 claude --help / codex --help 的选项声明形态（含易误命中的干扰行）
CLAUDE_HELP = """Claude Code - use -p/--print for non-interactive mode

Options:
  --input-format <format>               Input format (only works with --print):
                                        --print and --output-format=stream-json)
  -p, --print                           Print response and exit
"""

CODEX_HELP = """Codex CLI

Commands:
  exec              Run Codex non-interactively [aliases: e]
  exec-server       [EXPERIMENTAL] Run the standalone exec-server service
"""

# 帮助正文提到了参数名，但没有对应的选项声明列
MENTION_ONLY_HELP = """Some wrapper CLI

Usage: wrapper [args]
  Pass --print to the underlying CLI to get non-interactive output.
"""


def _help_output(marker: str, blocks) -> str:
    """拼出批量脚本的 stdout：前导 shell 噪音 + 各命令的分隔线与 help 文本"""
    out = 'bash: no job control in this shell\n'
    for index, (_cmd, text) in enumerate(blocks):
        out += f"\n{marker}{index}\n{text}"
    return out


class TestHelpFastPath(unittest.TestCase):
    """快路径：help 文本解析"""

    def setUp(self):
        self.deps = setup_deps.DependencyChecker()
        self.marker = '__CA_HELP_SEP__'

    def _declared(self, agent_type, blocks, stdout=None):
        """以构造的批量 stdout 驱动真实解析，返回命中集合"""
        pattern = setup_deps.DependencyChecker.AGENT_EXEC_PROBES[agent_type]['help_pattern']
        result = mock.Mock()
        result.stdout = stdout if stdout is not None else _help_output(self.marker, blocks)
        cmds = [cmd for cmd, _ in blocks] if blocks else []
        with mock.patch.object(self.deps, 'run_in_user_shell', return_value=result):
            return self.deps._collect_help_declared(cmds, pattern)

    def test_claude_option_declaration_hits(self):
        declared = self._declared('claude', [('claude', CLAUDE_HELP)])
        self.assertEqual({'claude'}, declared)

    def test_claude_mention_in_prose_misses(self):
        """帮助正文提到 --print 不算声明——判不了就该回落实探，不能误判为支持"""
        declared = self._declared('claude', [('wrapper', MENTION_ONLY_HELP)])
        self.assertEqual(set(), declared)

    def test_codex_subcommand_hits_and_prefix_twin_ignored(self):
        declared = self._declared('codex', [('codex', CODEX_HELP)])
        self.assertEqual({'codex'}, declared)
        # exec-server 单独出现时不应被当作 exec
        only_twin = CODEX_HELP.replace('  exec              Run Codex non-interactively [aliases: e]\n', '')
        self.assertEqual(set(), self._declared('codex', [('codex', only_twin)]))

    def test_blocks_map_to_commands_by_index(self):
        """多命令按分隔线索引对位，顺序错乱会把支持情况张冠李戴"""
        blocks = [('cmd-a', CLAUDE_HELP), ('cmd-b', MENTION_ONLY_HELP),
                  ('cmd-c', CLAUDE_HELP)]
        self.assertEqual({'cmd-a', 'cmd-c'}, self._declared('claude', blocks))

    def test_empty_cmds_skips_shell(self):
        """空列表不开 shell。不经 _declared()——它内层会再 patch 同一方法，外层断言收不到调用"""
        pattern = setup_deps.DependencyChecker.AGENT_EXEC_PROBES['claude']['help_pattern']
        with mock.patch.object(self.deps, 'run_in_user_shell') as run:
            self.assertEqual(set(), self.deps._collect_help_declared([], pattern))
        run.assert_not_called()

    def test_single_shell_invocation_for_all_commands(self):
        """N 条命令只开一次 shell——省掉 N-1 次交互式 shell 初始化是本次优化的核心"""
        result = mock.Mock()
        result.stdout = _help_output(self.marker, [('a', CLAUDE_HELP), ('b', CLAUDE_HELP)])
        pattern = setup_deps.DependencyChecker.AGENT_EXEC_PROBES['claude']['help_pattern']
        with mock.patch.object(self.deps, 'run_in_user_shell',
                               return_value=result) as run:
            self.deps._collect_help_declared(['a', 'b'], pattern)
        self.assertEqual(1, run.call_count)
        script = run.call_args[0][0]
        self.assertIn('a --help', script)
        self.assertIn('b --help', script)

    def test_batch_failure_and_timeout_declare_nothing(self):
        pattern = setup_deps.DependencyChecker.AGENT_EXEC_PROBES['claude']['help_pattern']
        with mock.patch.object(self.deps, 'run_in_user_shell', return_value=None):
            self.assertEqual(set(), self.deps._collect_help_declared(['claude'], pattern))
        with mock.patch.object(self.deps, 'run_in_user_shell',
                               side_effect=subprocess.TimeoutExpired('cmd', 5)):
            self.assertEqual(set(), self.deps._collect_help_declared(['claude'], pattern))

    def test_forged_marker_index_out_of_range_is_ignored(self):
        """某条 --help 恰好打印出同形标记：索引越界 / 为负 / 非数字的块都对不上任何命令。
        负索引尤其要挡——Python 列表对 cmds[-1] 合法，会把 support 张冠李戴给末项"""
        # cmd-a 的帮助正文里伪造三个标记（-1、9、x），各自的"帮助"都声明了 --print
        forged = (f'{CLAUDE_HELP}\n{self.marker}-1\n{CLAUDE_HELP}\n'
                  f'{self.marker}9\n{CLAUDE_HELP}\n{self.marker}x\n{CLAUDE_HELP}')
        declared = self._declared('claude', [('cmd-a', forged), ('cmd-b', MENTION_ONLY_HELP)])
        self.assertEqual({'cmd-a'}, declared)
        # 正常块被挤到伪造块之后：仍按自身索引对位，cmd-b 判不支持
        self.assertNotIn('cmd-b', declared)


class TestCommandsSupportFallback(unittest.TestCase):
    """两段式合并：快路径命中跳过实探，未命中回落实探"""

    def setUp(self):
        self.deps = setup_deps.DependencyChecker()

    def _check(self, agent_type, cmds, declared, probe_result=True):
        with mock.patch.object(self.deps, '_collect_help_declared',
                               return_value=set(declared)), \
             mock.patch.object(self.deps, 'check_supports_print_flag',
                               return_value=probe_result) as print_probe, \
             mock.patch.object(self.deps, 'check_supports_exec_subcommand',
                               return_value=probe_result) as exec_probe:
            supported, unsupported = self.deps.check_agent_commands_support(cmds, agent_type)
        probe = print_probe if agent_type == 'claude' else exec_probe
        return supported, unsupported, probe

    def test_declared_commands_skip_probe(self):
        supported, unsupported, probe = self._check(
            'claude', ['claude', 'glm'], declared=['claude', 'glm'])
        self.assertEqual(['claude', 'glm'], supported)
        self.assertEqual([], unsupported)
        probe.assert_not_called()

    def test_undeclared_falls_back_to_probe(self):
        supported, unsupported, probe = self._check(
            'claude', ['claude', 'wrapper'], declared=['claude'], probe_result=True)
        self.assertEqual(['claude', 'wrapper'], supported)
        self.assertEqual([], unsupported)
        probe.assert_called_once_with('wrapper')

    def test_probe_rejection_marks_unsupported(self):
        supported, unsupported, _ = self._check(
            'claude', ['claude', 'wrapper'], declared=['claude'], probe_result=False)
        self.assertEqual(['claude'], supported)
        self.assertEqual(['wrapper'], unsupported)

    def test_codex_uses_exec_probe(self):
        supported, unsupported, probe = self._check(
            'codex', ['codex'], declared=[], probe_result=True)
        self.assertEqual(['codex'], supported)
        self.assertEqual([], unsupported)
        probe.assert_called_once_with('codex')

    def test_order_preserved_across_both_paths(self):
        """展示顺序须跟随用户输入顺序，与命中哪条路径无关"""
        cmds = ['a', 'b', 'c', 'd']
        with mock.patch.object(self.deps, '_collect_help_declared',
                               return_value={'b', 'd'}), \
             mock.patch.object(self.deps, 'check_supports_print_flag',
                               side_effect=lambda c: c == 'a'):
            supported, unsupported = self.deps.check_agent_commands_support(cmds, 'claude')
        self.assertEqual(['a', 'b', 'd'], supported)
        self.assertEqual(['c'], unsupported)

    def test_unknown_agent_type_raises(self):
        """探测规则表漏项必须立刻暴露，不静默按某个 Agent 处理"""
        with self.assertRaises(KeyError):
            self.deps.check_agent_commands_support(['foo'], 'unknown-agent')

    def test_table_entries_complete_and_probes_resolve(self):
        """表里的 flag / help_pattern / probe 三键齐全，probe 能解析到可调用方法——脱节只会在调用时才炸"""
        for agent_type, spec in setup_deps.DependencyChecker.AGENT_EXEC_PROBES.items():
            with self.subTest(agent_type=agent_type):
                self.assertTrue(spec['flag'] and spec['help_pattern'],
                                f"{agent_type}: flag / help_pattern 不能为空")
                probe = getattr(self.deps, spec['probe'], None)
                self.assertTrue(callable(probe),
                                f"{agent_type}: probe {spec['probe']!r} 不是可调用方法")


if __name__ == '__main__':
    unittest.main()
