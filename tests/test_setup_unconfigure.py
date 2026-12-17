"""JsonHookConfigurator.unconfigure 测试

钉住卸载移除的契约：
- 删除粒度与追加对称：只剔本项目 hook，同 entry / 同事件并存的用户 hook、
  无 hooks 字段的 entry 原样保留；事件清空删事件键，hooks 清空删 hooks 键；
  entry 内只删部分 hook 也算变更并落盘
- 归属判定复用 _is_our_hook：软链、~、带参数、含空格路径的写法都删得掉
  （判定本身的用例见 test_setup_hook_identity.py）
- 返回值是成败（与 configure 的返回值同向）：无需变更也算成功；读取 /
  写回失败、或 hooks 层结构不对（非对象）无法判定归属，都报错并返回
  False（卸载向导据此不给删除源码目录的命令）——读取失败与结构不对都
  不动文件，写回失败则不然（直接覆写，文件可能已被截空）；无变更不写文件
- 配置是合法 JSON 但内层形态不对（顶层非对象、事件非数组、entry / hook 项
  非对象等）不崩：不能判定归属的层报错不动文件，能判定的层原样保留、
  认得出的本项目 hook 照常删
- Codex 卸载另清 config.toml 旧版 inline 残留，不碰 [hooks.state]；
  `_strip_legacy_toml()` 同样返回成败：config.toml 不存在或没有残留算成功
  （不改文件、不提示），打不开算失败并打印原因，只有真的移除了才提示
  「已清理」

用例以临时目录里的真实文件驱动，不 mock realpath；文件读写只在无法用
真实权限构造的场景（root 下造不出「无权访问」）才替换 open。
"""

import io
import json
import os
import shlex
import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'src', 'setup'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

import setup_common  # noqa: E402

USER_HOOK = {"type": "command", "command": "/usr/local/bin/user-other-hook.sh"}
USER_SETTINGS = {"hooks": {"Stop": [{"hooks": [USER_HOOK]}]}}


@contextmanager
def captured():
    """捕获 TerminalUI 的进度输出，供断言文案"""
    buf = io.StringIO()
    with redirect_stdout(buf):
        yield buf


def our_hook(command):
    return {"type": "command", "command": command}


def dumps(config):
    """configure / unconfigure 的落盘格式：indent=2 + 末尾换行"""
    return json.dumps(config, indent=2) + '\n'


def freeze_mtime(path):
    """把文件 mtime 固定到过去：之后再被覆写，mtime 会变成现在，稳定可检"""
    past = 1000000000   # 2001-09-09
    os.utime(path, (past, past))
    return os.stat(path).st_mtime_ns


class NoReadStdin:
    """替身 stdin：被读到即断言失败，用于钉住「不得读 stdin」"""

    @staticmethod
    def read(*_args):
        raise AssertionError('读取了 stdin')


class _Fixture:
    """临时目录：hook 脚本 + Claude / Codex 配置文件（mixin，配合 TestCase 使用）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.hook_path = os.path.join(self.tmp, 'hooks', 'hook-router.sh')
        os.makedirs(os.path.dirname(self.hook_path))
        with open(self.hook_path, 'w') as f:
            f.write('#!/usr/bin/env bash\n')
        self.settings_file = os.path.join(self.tmp, '.claude', 'settings.json')
        self.hooks_json = os.path.join(self.tmp, '.codex', 'hooks.json')
        self.config_toml = os.path.join(self.tmp, '.codex', 'config.toml')

    @staticmethod
    def _write(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)

    @staticmethod
    def _read(path):
        with open(path, 'r', encoding='utf-8') as f:
            return f.read()

    def write_settings(self, config):
        self._write(self.settings_file, dumps(config))

    def claude(self, hook_path=None):
        return setup_common.ClaudeHookConfigurator(hook_path or self.hook_path, self.settings_file)

    def codex(self):
        return setup_common.CodexHookConfigurator(self.hook_path, self.hooks_json)


class TestIsOurHook(_Fixture, unittest.TestCase):

    def test_non_string_command_is_rejected_without_reading_stdin(self):
        """command 非字符串直接判否：shlex.split(None) 在 3.11 及以前会从 stdin 读"""
        configurator = self.claude()
        for hook in ({}, {'command': None}, {'command': 5}):
            with self.subTest(hook=hook), mock.patch('sys.stdin', NoReadStdin()):
                self.assertFalse(configurator._is_our_hook(hook))

    def test_find_our_hook_still_returns_matching_dict(self):
        """抽出谓词后 _find_our_hook 行为不变：返回命中的 hook dict，未命中返回 None"""
        configurator = self.claude()
        mine = our_hook(f'bash {shlex.quote(self.hook_path)}')
        self.assertIs(mine, configurator._find_our_hook([{"hooks": [USER_HOOK, mine]}]))
        self.assertIsNone(configurator._find_our_hook([{"hooks": [USER_HOOK]}]))


class TestUnconfigure(_Fixture, unittest.TestCase):

    def test_removes_ours_and_keeps_user_hooks_in_place(self):
        """同 entry、同事件并存的用户 hook 原地保留，落盘格式与 configure 一致"""
        self.write_settings({
            "model": "opus",
            "hooks": {
                "UserPromptSubmit": [
                    {"hooks": [USER_HOOK, our_hook(self.hook_path)]},
                    {"matcher": "Edit", "hooks": [USER_HOOK]},
                ],
                "Stop": [
                    {"hooks": [our_hook(self.hook_path)]},
                    {"hooks": [USER_HOOK]},
                ],
                "PermissionRequest": [
                    {"hooks": [{"type": "command", "command": self.hook_path, "timeout": 660}]},
                ],
            },
        })
        with captured():
            self.assertTrue(self.claude().unconfigure())
        self.assertEqual(dumps({
            "model": "opus",
            "hooks": {
                "UserPromptSubmit": [
                    {"hooks": [USER_HOOK]},
                    {"matcher": "Edit", "hooks": [USER_HOOK]},
                ],
                "Stop": [{"hooks": [USER_HOOK]}],
            },
        }), self._read(self.settings_file))

    def test_mixed_entry_only_still_writes(self):
        """只有一个 entry、其中同时有用户 hook 与本项目 hook：entry 数不变，但仍须落盘"""
        self.write_settings({"hooks": {"Stop": [{"hooks": [USER_HOOK, our_hook(self.hook_path)]}]}})
        with captured() as out:
            self.assertTrue(self.claude().unconfigure())
        # entry 数不变的移除同样要有进度提示
        self.assertIn('Stop — 已移除本项目 hook', out.getvalue())
        self.assertEqual(dumps({"hooks": {"Stop": [{"hooks": [USER_HOOK]}]}}),
                         self._read(self.settings_file))

    def test_removes_hooks_written_via_symlink_tilde_args_or_spaces(self):
        """command 写的是软链、~ 路径、带尾随参数、含空格路径时同样删得掉"""
        link = os.path.join(self.tmp, 'link.sh')
        os.symlink(self.hook_path, link)
        home = os.path.join(self.tmp, 'home')
        os.makedirs(os.path.join(home, 'hooks'))
        os.symlink(self.hook_path, os.path.join(home, 'hooks', 'hook-router.sh'))
        spaced = os.path.join(self.tmp, 'with spaces', 'hook-router.sh')
        os.makedirs(os.path.dirname(spaced))
        shutil.copy(self.hook_path, spaced)
        for hook_path, command in (
                (self.hook_path, f'bash {shlex.quote(link)}'),
                (self.hook_path, '~/hooks/hook-router.sh'),
                (self.hook_path, f'{shlex.quote(self.hook_path)} --flag'),
                (spaced, spaced)):
            with self.subTest(command=command):
                self.write_settings({"hooks": {"Stop": [{"hooks": [USER_HOOK, our_hook(command)]}]}})
                with captured(), mock.patch.dict(os.environ, {'HOME': home}):
                    self.assertTrue(self.claude(hook_path).unconfigure())
                self.assertEqual(dumps({"hooks": {"Stop": [{"hooks": [USER_HOOK]}]}}),
                                 self._read(self.settings_file))

    def test_entry_without_hooks_is_kept(self):
        """没有 hooks 字段的 entry 无从判定归属，保留（对齐旧版卸载语义）"""
        self.write_settings({
            "hooks": {"Stop": [{"matcher": ""}, {"hooks": [our_hook(self.hook_path)]}]},
        })
        with captured() as out:
            self.assertTrue(self.claude().unconfigure())
        # 事件因空 entry 保留，但提示不能承诺「保留了其他 hook」
        self.assertIn('Stop — 已移除本项目 hook', out.getvalue())
        self.assertNotIn('其他 hook', out.getvalue())
        self.assertEqual(dumps({"hooks": {"Stop": [{"matcher": ""}]}}),
                         self._read(self.settings_file))

    def test_empty_event_and_hooks_keys_are_removed(self):
        """只剩本项目 hook 时：事件键删除、hooks 键删除，其他顶层键不动"""
        self.write_settings({
            "model": "opus",
            "hooks": {"Stop": [{"hooks": [our_hook(self.hook_path)]}]},
        })
        with captured():
            self.assertTrue(self.claude().unconfigure())
        self.assertEqual(dumps({"model": "opus"}), self._read(self.settings_file))

    def test_absent_or_null_hooks_needs_no_removal(self):
        for config in ({}, {"model": "opus"}, {"hooks": None}, {"hooks": {}}):
            with self.subTest(config=config):
                self.write_settings(config)
                with captured() as out:
                    self.assertTrue(self.claude().unconfigure())
                self.assertIn('未找到 hooks 配置', out.getvalue())
                self.assertEqual(dumps(config), self._read(self.settings_file))

    def test_no_match_needs_no_removal_without_writing(self):
        self.write_settings(USER_SETTINGS)
        before_text = self._read(self.settings_file)
        before_mtime = freeze_mtime(self.settings_file)
        with captured():
            self.assertTrue(self.claude().unconfigure())
        self.assertEqual(before_text, self._read(self.settings_file))
        self.assertEqual(before_mtime, os.stat(self.settings_file).st_mtime_ns)

    def test_missing_config_file_is_distinct_from_corrupt(self):
        """文件缺失是正常情况：提示「不存在」而非「无法读取」，不创建文件，且算成功"""
        with captured() as out:
            self.assertTrue(self.claude().unconfigure())
        self.assertIn('配置文件不存在', out.getvalue())
        self.assertNotIn('无法读取', out.getvalue())
        self.assertFalse(os.path.exists(self.settings_file))

    def test_unreadable_json_reports_error_and_leaves_file(self):
        """损坏的配置不能被报成「无需移除」：报错、不动文件、返回 False"""
        self._write(self.settings_file, '{')
        with captured() as out:
            self.assertFalse(self.claude().unconfigure())
        self.assertIn('无法读取配置文件', out.getvalue())
        self.assertNotIn('配置文件不存在', out.getvalue())
        self.assertEqual('{', self._read(self.settings_file))

    def test_structurally_unsound_top_or_hooks_reports_error(self):
        """合法 JSON 但顶层 / hooks 层形态不对：无从判定本项目 hook 在哪，
        报错返回 False、不动文件——不能崩（卸载向导靠 False 继续后续步骤）"""
        ours = dumps({"hooks": {"Stop": [{"hooks": [our_hook(self.hook_path)]}]}})
        for raw in ('null', '[]', '"s"', '{"hooks": ["bad"]}', '{"hooks": "bad"}',
                    '{"hooks": 1}', '{"hooks": true}'):
            with self.subTest(raw=raw):
                self._write(self.settings_file, raw)
                with captured() as out:
                    self.assertFalse(self.claude().unconfigure())
                self.assertIn('无法读取配置文件', out.getvalue())
                self.assertNotIn('已移除', out.getvalue())
                self.assertEqual(raw, self._read(self.settings_file))
        # 对照：同一路径上本项目 hook 正常删得掉
        self._write(self.settings_file, ours)
        with captured():
            self.assertTrue(self.claude().unconfigure())
        self.assertEqual('{}\n', self._read(self.settings_file))

    def test_malformed_inner_layers_are_kept_while_ours_is_removed(self):
        """事件 / entry / hook 项形态不对的层原样保留，不因它们崩溃；
        同一配置里认得出的本项目 hook 照常移除"""
        self.write_settings({
            "hooks": {
                "Stop": None,
                "PreToolUse": ["bad", 3, None, {"hooks": "bad"}, {"hooks": None},
                               {"hooks": 5}, {"hooks": True}, {"hooks": {"a": 1}},
                               {"hooks": [None, "x", 7, our_hook(self.hook_path)]}],
                "UserPromptSubmit": [{"hooks": [our_hook(self.hook_path), USER_HOOK]}, "bad"],
            },
        })
        with captured() as out:
            self.assertTrue(self.claude().unconfigure())
        self.assertIn('PreToolUse — 已移除本项目 hook', out.getvalue())
        self.assertEqual(dumps({
            "hooks": {
                "Stop": None,
                "PreToolUse": ["bad", 3, None, {"hooks": "bad"}, {"hooks": None},
                               {"hooks": 5}, {"hooks": True}, {"hooks": {"a": 1}},
                               {"hooks": [None, "x", 7]}],
                "UserPromptSubmit": [{"hooks": [USER_HOOK]}, "bad"],
            },
        }), self._read(self.settings_file))

    def test_configure_rebuilds_on_non_object_top(self):
        """安装侧对顶层非对象的文件仍走「坏了就重建」：写入成功、事后查得到"""
        for raw in ('null', '[]', '"s"'):
            with self.subTest(raw=raw):
                self._write(self.settings_file, raw)
                with captured():
                    self.assertTrue(self.claude().configure(600))
                hooks, error = self.claude().get_own_hooks('PermissionRequest')
                self.assertIsNone(error)
                self.assertEqual(1, len(hooks))

    def test_configure_refuses_malformed_hooks_or_event_layers(self):
        """hooks 层非对象（null 除外）、事件层非数组：报错返回 False、不动文件——
        追加要有明确落点，硬写会覆盖用户的错误配置。hooks 为 null 当空配置直接建
        （与 unconfigure「无需移除」的语义对称）"""
        cases = ('{"hooks": ["bad"]}', '{"hooks": "bad"}', '{"hooks": 5}',
                 '{"hooks": {"Stop": null}}', '{"hooks": {"Stop": "oops"}}',
                 '{"hooks": {"Stop": {"hooks": [{"command": "%s"}]}}}' % self.hook_path)
        for raw in cases:
            with self.subTest(raw=raw):
                self._write(self.settings_file, raw)
                with captured() as out:
                    self.assertFalse(self.claude().configure(600))
                self.assertIn('无法写入', out.getvalue())
                self.assertEqual(raw, self._read(self.settings_file))
        self.write_settings({"hooks": None, "model": "opus"})
        with captured():
            self.assertTrue(self.claude().configure(600))
        written = json.loads(self._read(self.settings_file))
        self.assertEqual(["PermissionRequest", "Stop", "UserPromptSubmit"], sorted(written["hooks"]))
        self.assertEqual("opus", written["model"])

    def test_configure_skips_malformed_inner_layers_and_appends(self):
        """entry / hook 项形态不对：跳过并原样保留，本项目 hook 照常追加到事件数组"""
        bad_entry = "bad"
        bad_hook = None
        self.write_settings({"hooks": {"Stop": [bad_entry, {"hooks": [bad_hook]}]}})
        with captured() as out:
            self.assertTrue(self.claude().configure(600))
        stop = json.loads(self._read(self.settings_file))["hooks"]["Stop"]
        self.assertEqual([bad_entry, {"hooks": [bad_hook]}, {"hooks": [our_hook(self.hook_path)]}], stop)
        self.assertIn('Stop — 已追加', out.getvalue())

    def test_configure_finds_existing_hook_past_malformed_entries(self):
        """entry 的 hooks 非数组（null / 对象）同样跳过；其后已有本项目 hook 时认得出、
        不重复追加——重复 init 不会把 hook 越加越多"""
        ours = {"hooks": [our_hook(self.hook_path)]}
        perm = {"hooks": [dict(our_hook(self.hook_path), timeout=660)]}   # 与 configure(600) 算出的一致，不触发确认
        self.write_settings({"hooks": {
            "Stop": [{"hooks": None}, {"hooks": {"a": 1}}, ours],
            "UserPromptSubmit": [ours], "PermissionRequest": [perm],
        }})
        before = self._read(self.settings_file)
        with captured() as out:
            self.assertTrue(self.claude().configure(600))
        self.assertIn('Stop — 无需变更', out.getvalue())
        self.assertEqual(before, self._read(self.settings_file))

    def test_symlinked_config_is_written_through(self):
        """配置文件是指向 dotfiles 的软链：写穿到源文件、链接本身保留（不用原子替换的原因）"""
        source = os.path.join(self.tmp, 'dotfiles', 'settings.json')
        self._write(source, dumps({"hooks": {"Stop": [{"hooks": [our_hook(self.hook_path)]}]}}))
        os.makedirs(os.path.dirname(self.settings_file))
        os.symlink(source, self.settings_file)
        with captured():
            self.assertTrue(self.claude().unconfigure())
        self.assertTrue(os.path.islink(self.settings_file))
        self.assertEqual('{}\n', self._read(source))

    def test_write_failure_reports_and_prints_no_removal(self):
        """落盘失败：报错返回 False，且不留下「已移除」的误导"""
        self.write_settings({"hooks": {"Stop": [{"hooks": [our_hook(self.hook_path)]}]}})
        with mock.patch.object(setup_common.json, 'dump', side_effect=OSError('disk full')):
            with captured() as out:
                self.assertFalse(self.claude().unconfigure())
        self.assertIn('写入失败', out.getvalue())
        self.assertNotIn('已移除', out.getvalue())


class TestCodexUnconfigure(_Fixture, unittest.TestCase):
    """卸载时 hooks.json 与 config.toml 两处都要清"""

    TOML_AFTER = '''model = "gpt"

[[hooks.UserPromptSubmit]]

[[hooks.UserPromptSubmit.hooks]]
command = "/usr/local/bin/user-other-hook.sh"

[hooks.state]
"trust" = true
'''
    TOML_CLEAN = 'model = "gpt"\n'
    TOML_CLEAN_WITH_STATE = 'model = "gpt"\n\n[hooks.state]\n"trust" = true\n'

    def toml_before(self):
        """旧版写入的形态：顶级 [[hooks.EVENT]] 段头 + 其下的 [[hooks.EVENT.hooks]] 子条目"""
        hook = self.hook_path
        return f'''model = "gpt"

[[hooks.UserPromptSubmit]]

[[hooks.UserPromptSubmit.hooks]]
command = "{hook}"

[[hooks.UserPromptSubmit.hooks]]
command = "/usr/local/bin/user-other-hook.sh"

[[hooks.Stop]]

[[hooks.Stop.hooks]]
command = ["bash", "{hook}"]

[hooks.state]
"trust" = true
'''

    def write_codex(self, toml, hooks_json):
        self._write(self.config_toml, toml)
        self._write(self.hooks_json, dumps(hooks_json))

    def test_strips_legacy_toml_and_keeps_state_table(self):
        """hooks.json 无本项目 hook 时仍清 config.toml 残留；用户的 hook 与 [hooks.state] 不动"""
        self.write_codex(self.toml_before(), USER_SETTINGS)
        with captured() as out:
            self.assertTrue(self.codex().unconfigure())
        # 「已清理」提示由清残留的函数自己打印：真的移除了才有
        self.assertIn('已清理 config.toml', out.getvalue())
        self.assertEqual(self.TOML_AFTER, self._read(self.config_toml))
        self.assertEqual(dumps(USER_SETTINGS), self._read(self.hooks_json))

    def test_both_dirty_cleans_both(self):
        """两处同时有残留：都清，返回 True 不短路"""
        self.write_codex(self.toml_before(),
                         {"hooks": {"Stop": [{"hooks": [USER_HOOK, our_hook(self.hook_path)]}]}})
        with captured():
            self.assertTrue(self.codex().unconfigure())
        self.assertEqual(self.TOML_AFTER, self._read(self.config_toml))
        self.assertEqual(dumps(USER_SETTINGS), self._read(self.hooks_json))

    def test_both_clean_need_no_removal_without_writing(self):
        self.write_codex(self.TOML_CLEAN_WITH_STATE, USER_SETTINGS)
        before_mtimes = {p: freeze_mtime(p) for p in (self.config_toml, self.hooks_json)}
        with captured() as out:
            self.assertTrue(self.codex().unconfigure())
        self.assertEqual(self.TOML_CLEAN_WITH_STATE, self._read(self.config_toml))
        self.assertEqual(dumps(USER_SETTINGS), self._read(self.hooks_json))
        for path, mtime in before_mtimes.items():
            self.assertEqual(mtime, os.stat(path).st_mtime_ns, path)
        self.assertNotIn('已清理 config.toml', out.getvalue())

    def test_only_user_inline_hooks_are_left_alone(self):
        """config.toml 里只有用户自己的 inline hook：算成功，不改文件，也不提示「已清理」"""
        self.write_codex(self.TOML_AFTER, USER_SETTINGS)
        before_mtime = freeze_mtime(self.config_toml)
        with captured() as out:
            self.assertTrue(self.codex()._strip_legacy_toml())
        self.assertEqual(self.TOML_AFTER, self._read(self.config_toml))
        self.assertEqual(before_mtime, os.stat(self.config_toml).st_mtime_ns)
        self.assertNotIn('已清理 config.toml', out.getvalue())

    def test_hooks_json_is_cleaned_when_toml_clean(self):
        """toml 无残留时只清 hooks.json：本项目 hook 移除，config.toml 不动"""
        self.write_codex(self.TOML_CLEAN, {"hooks": {"Stop": [{"hooks": [our_hook(self.hook_path)]}]}})
        with captured():
            self.assertTrue(self.codex().unconfigure())
        self.assertEqual('{}\n', self._read(self.hooks_json))
        self.assertEqual(self.TOML_CLEAN, self._read(self.config_toml))

    def test_missing_toml_is_not_a_failure(self):
        """config.toml 不存在属正常：不提 config.toml、不顺手创建，仍算成功"""
        self._write(self.hooks_json, dumps(USER_SETTINGS))
        with captured() as out:
            self.assertTrue(self.codex().unconfigure())
        self.assertNotIn('config.toml', out.getvalue())
        self.assertFalse(os.path.exists(self.config_toml))

    def test_failure_in_either_file_returns_false(self):
        """任一处失败即返回 False，不因另一处清理成功而被掩盖"""
        hooks_dirty = {"hooks": {"Stop": [{"hooks": [our_hook(self.hook_path)]}]}}
        # hooks.json 写回失败：config.toml 清理成功、无残留两种情形都仍是 False
        for toml, toml_after in ((self.toml_before(), self.TOML_AFTER), (self.TOML_CLEAN, self.TOML_CLEAN)):
            with self.subTest(toml=repr(toml)):
                self.write_codex(toml, hooks_dirty)
                with mock.patch.object(setup_common.json, 'dump', side_effect=OSError('disk full')), \
                     captured() as out:
                    self.assertFalse(self.codex().unconfigure())
                self.assertIn('写入失败', out.getvalue())
                # hooks.json 失败不短路 config.toml 的清理
                self.assertEqual(toml_after, self._read(self.config_toml))
        # config.toml 清理失败：hooks.json 移除成功也一样
        self.write_codex(self.TOML_CLEAN, hooks_dirty)
        with mock.patch.object(setup_common.CodexHookConfigurator, '_strip_legacy_toml',
                               return_value=False), captured():
            self.assertFalse(self.codex().unconfigure())

    def test_missing_toml_is_success(self):
        """config.toml 不存在：算成功（无可清理），也不打印任何提示"""
        with captured() as out:
            self.assertIs(True, self.codex()._strip_legacy_toml())
        self.assertEqual('', out.getvalue())

    def test_unreadable_toml_is_a_failure(self):
        """config.toml 打不开（如无权访问）：算失败并打印原因，不折叠成「无可清理」"""
        self.write_codex(self.TOML_CLEAN, USER_SETTINGS)
        with mock.patch.object(setup_common, 'open', side_effect=PermissionError('denied'), create=True), \
             captured() as out:
            self.assertIs(False, self.codex()._strip_legacy_toml())
        self.assertIn('清理失败', out.getvalue())
        self.assertIn('denied', out.getvalue())   # 带上真正的失败原因
        self.assertIn(self.config_toml, out.getvalue())   # 也带上文件路径

    def test_unwritable_toml_is_a_failure(self):
        """写回时连 open 都失败（如只读文件系统）：算失败并打印原因，原文件未被截断"""
        self.write_codex(self.toml_before(), USER_SETTINGS)
        real_open = open

        def fake_open(path, mode='r', *args, **kwargs):
            if 'w' in mode:
                raise OSError('read-only file system')
            return real_open(path, mode, *args, **kwargs)
        with mock.patch.object(setup_common, 'open', side_effect=fake_open, create=True), \
             captured() as out:
            self.assertIs(False, self.codex()._strip_legacy_toml())
        self.assertIn('清理失败', out.getvalue())
        self.assertIn('read-only file system', out.getvalue())
        self.assertIn(self.config_toml, out.getvalue())
        self.assertEqual(self.toml_before(), self._read(self.config_toml))

    def test_configure_refuses_before_any_write(self):
        """结构不对时返回 False，且任何写动作都没发生：chmod / makedirs / Codex 的
        _before_write（清 config.toml 旧版残留）都没跑，两个文件原样"""
        # config.toml 与 hooks.json 同目录（_strip_legacy_toml 按 dirname(config_file) 找）
        self._write(self.config_toml, self.toml_before())
        for raw in ('{"hooks": ["bad"]}', '{"hooks": {"Stop": null}}'):
            with self.subTest(raw=raw):
                self._write(self.hooks_json, raw)
                with mock.patch.object(setup_common.os, 'chmod') as chmod, \
                        mock.patch.object(setup_common.os, 'makedirs') as makedirs, \
                        mock.patch.object(setup_common.CodexHookConfigurator, '_strip_legacy_toml',
                                          wraps=setup_common.CodexHookConfigurator._strip_legacy_toml) as strip, \
                        captured() as out:
                    self.assertFalse(self.codex().configure(600))
                chmod.assert_not_called()
                makedirs.assert_not_called()
                strip.assert_not_called()
                self.assertIn('无法写入', out.getvalue())
                self.assertEqual(self.toml_before(), self._read(self.config_toml))
                self.assertEqual(raw, self._read(self.hooks_json))


if __name__ == '__main__':
    unittest.main()
