"""JsonHookConfigurator 的 hook 归属判定测试（安装侧）

钉住归属判定的识别契约：configure 原样写入的 command 必须认得出来，
否则重复执行 init 会把本项目 hook 一再追加。路径含空格时 shlex 会把
command 拆散，只有整串比对认得出——这是本组用例的由来；带解释器或
参数的写法（如 "bash /path/hook.sh"）整串比不中，靠逐 token。

覆盖 JSON 侧（_find_our_hook）与 Codex config.toml 旧版残留清理
（_strip_legacy_toml）两处同一套判定；安装侧对损坏配置文件
「坏了就重建」的契约、不传 config_file 时的默认配置文件路径；以及只读
查询 get_own_hooks 的返回值（哪些算 error、返回的是不是配置里的原条目）。

范围不含：含空格路径下 hook 能否被 Agent 实际执行（command 未加引号）。

用例以临时目录里的真实文件驱动，不 mock realpath；命令里的临时路径经
shlex.quote，不依赖 TMPDIR 不含空格。
"""

import io
import json
import os
import shlex
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'src', 'setup'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

import setup_common  # noqa: E402


class _Fixture:
    """临时目录：hook 脚本 + settings.json（mixin，配合 TestCase 使用）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.hook_path = os.path.join(self.tmp, 'hooks', 'hook-router.sh')
        os.makedirs(os.path.dirname(self.hook_path))
        with open(self.hook_path, 'w') as f:
            f.write('#!/usr/bin/env bash\n')
        self.settings_file = os.path.join(self.tmp, '.claude', 'settings.json')

    def configurator(self, hook_path=None):
        return setup_common.ClaudeHookConfigurator(hook_path or self.hook_path, self.settings_file)


class TestFindOurHook(_Fixture, unittest.TestCase):

    def test_recognizes_what_configure_writes_under_path_with_spaces(self):
        """安装目录含空格：configure 写入的原始 command 认得出（回归：此前每次 init 都重复追加）"""
        spaced = os.path.join(self.tmp, 'with spaces', 'hook-router.sh')
        os.makedirs(os.path.dirname(spaced))
        shutil.copy(self.hook_path, spaced)
        configurator = self.configurator(spaced)
        for event, entries in configurator._build_desired_hooks(600).items():
            with self.subTest(event=event):
                self.assertIs(entries[0]['hooks'][0], configurator._find_our_hook(entries))

    def test_recognizes_symlink_args_and_tilde(self):
        """软链与 ~ 写法整串即命中；带解释器/参数的写法靠逐 token"""
        link = os.path.join(self.tmp, 'link.sh')
        os.symlink(self.hook_path, link)
        home = os.path.join(self.tmp, 'home')
        os.makedirs(os.path.join(home, 'hooks'))
        os.symlink(self.hook_path, os.path.join(home, 'hooks', 'hook-router.sh'))
        configurator = self.configurator()
        for command in (self.hook_path, link, f'bash {shlex.quote(link)} --flag',
                        '~/hooks/hook-router.sh'):
            with self.subTest(command=command), mock.patch.dict(os.environ, {'HOME': home}):
                mine = {"type": "command", "command": command}
                self.assertIs(mine, configurator._find_our_hook([{"hooks": [mine]}]))

    def test_rejects_other_scripts(self):
        configurator = self.configurator()
        for command in ('', '/usr/local/bin/other.sh', 'bash -c "echo hi"', self.hook_path + '.bak'):
            with self.subTest(command=command):
                self.assertIsNone(configurator._find_our_hook([{"hooks": [{"command": command}]}]))
        self.assertIsNone(configurator._find_our_hook([{"matcher": ""}]))


class TestConfigureTwice(_Fixture, unittest.TestCase):

    def test_second_configure_does_not_duplicate_hook(self):
        """路径含空格时连跑两次 configure：第二次全部「无需变更」，落盘每个事件只有一条本项目 hook"""
        spaced = os.path.join(self.tmp, 'with spaces', 'hook-router.sh')
        os.makedirs(os.path.dirname(spaced))
        shutil.copy(self.hook_path, spaced)
        configurator = self.configurator(spaced)
        with redirect_stdout(io.StringIO()):
            self.assertTrue(configurator.configure())
        with redirect_stdout(io.StringIO()) as out:
            self.assertTrue(configurator.configure())
        for event in ('UserPromptSubmit', 'PermissionRequest', 'Stop'):
            self.assertIn(f'{event} — 无需变更', out.getvalue())
        with open(self.settings_file, 'r', encoding='utf-8') as f:
            config = json.load(f)
        for event, entries in config['hooks'].items():
            self.assertEqual(1, len(entries), event)
            self.assertEqual(1, len(entries[0]['hooks']), event)
            self.assertEqual(spaced, entries[0]['hooks'][0]['command'], event)


class TestStripLegacyToml(_Fixture, unittest.TestCase):
    """Codex config.toml 旧版 inline 残留的归属判定与 JSON 侧同源"""

    TOML_BEFORE = '''model = "gpt"

[[hooks.Stop]]

[[hooks.Stop.hooks]]
command = "{hook}"

[[hooks.Stop.hooks]]
command = "/usr/local/bin/user-other-hook.sh"
'''
    TOML_AFTER = '''model = "gpt"

[[hooks.Stop]]

[[hooks.Stop.hooks]]
command = "/usr/local/bin/user-other-hook.sh"
'''

    def _toml(self, hook):
        return self.TOML_BEFORE.replace('{hook}', hook)

    def _codex_with_toml(self, hook_path, toml):
        """写一份 config.toml（与 hooks.json 同目录），返回对应的 Codex 配置器"""
        codex_dir = os.path.join(self.tmp, '.codex')
        os.makedirs(codex_dir)
        self.toml_file = os.path.join(codex_dir, 'config.toml')
        with open(self.toml_file, 'w', encoding='utf-8') as f:
            f.write(toml)
        return setup_common.CodexHookConfigurator(hook_path, os.path.join(codex_dir, 'hooks.json'))

    def test_strips_our_entry_under_path_with_spaces(self):
        """路径含空格的旧版残留同样删得掉，用户 hook 保留"""
        spaced = os.path.join(self.tmp, 'with spaces', 'hook-router.sh')
        os.makedirs(os.path.dirname(spaced))
        shutil.copy(self.hook_path, spaced)
        configurator = self._codex_with_toml(spaced, self._toml(spaced))
        with redirect_stdout(io.StringIO()):
            self.assertTrue(configurator._strip_legacy_toml())
        with open(self.toml_file, 'r', encoding='utf-8') as f:
            self.assertEqual(self.TOML_AFTER, f.read())

    def test_array_form_and_user_entry_untouched(self):
        """数组写法照旧认得；只含用户 hook 时不改动文件"""
        text = self._toml(self.hook_path) + '''
[[hooks.UserPromptSubmit]]

[[hooks.UserPromptSubmit.hooks]]
command = ["bash", "''' + self.hook_path + '''"]
'''
        configurator = self._codex_with_toml(self.hook_path, text)
        with redirect_stdout(io.StringIO()):
            self.assertTrue(configurator._strip_legacy_toml())
        with open(self.toml_file, 'r', encoding='utf-8') as f:
            self.assertEqual(self.TOML_AFTER, f.read())


class TestConfigureOnBrokenFile(_Fixture, unittest.TestCase):
    """_load_config 把读取状态交给调用方后，安装侧仍是「坏了就重建」"""

    def test_corrupt_file_is_rebuilt_with_only_our_hooks(self):
        configurator = self.configurator()
        os.makedirs(os.path.dirname(self.settings_file))
        with open(self.settings_file, 'w') as f:
            f.write('{')
        with redirect_stdout(io.StringIO()):
            self.assertTrue(configurator.configure())
        # 与 configure 正常写入的期望形态逐字段一致（含 type 与 PermissionRequest 的 timeout）
        with open(self.settings_file, 'r', encoding='utf-8') as f:
            self.assertEqual({'hooks': configurator._build_desired_hooks(660)}, json.load(f))


class TestGetOwnHooks(_Fixture, unittest.TestCase):
    """只读查询的返回契约：hook 原条目 / 无错误 / 读不了或损坏报读取失败、内层形态不对指明哪一层"""

    def _write(self, text):
        os.makedirs(os.path.dirname(self.settings_file), exist_ok=True)
        with open(self.settings_file, 'w') as f:
            f.write(text)

    def _query(self):
        return self.configurator().get_own_hooks('PermissionRequest')

    def test_returns_own_hook_entries_as_written(self):
        """只返回本项目 hook，且是配置里的原条目（timeout 等字段原样可取）；别家的不返回"""
        mine = [{"type": "command", "command": self.hook_path, "timeout": 660, "extra": 1}]
        other = [{"type": "command", "command": "/elsewhere/hook-router.sh"}]
        stop = [{"type": "command", "command": self.hook_path}]
        self._write(json.dumps({"hooks": {
            "PermissionRequest": [{"hooks": other}, {"hooks": mine}],
            "Stop": [{"hooks": stop}]}}))
        configurator = self.configurator()
        hooks, error = configurator.get_own_hooks('PermissionRequest')
        self.assertIsNone(error)
        self.assertEqual(mine, hooks)       # 原条目：多出来的字段也原样保留
        self.assertEqual((stop, None), configurator.get_own_hooks('Stop'))   # 只取指定事件

    def test_missing_file_and_no_own_hook_are_not_errors(self):
        """没装过（文件不存在）与装了别家的 hook：都是 ([], None)，不是 error"""
        self.assertEqual(([], None), self._query())
        self._write(json.dumps({"hooks": {"PermissionRequest": [
            {"hooks": [{"command": "/elsewhere/hook-router.sh"}]}]}}))
        self.assertEqual(([], None), self._query())

    def test_read_failure_and_malformed_hooks_are_reported_as_error(self):
        """读不了 / JSON 损坏（含顶层非对象）→ 读取失败；hooks 以内各层形态不对 → 指明哪一层；
        出错时不返回 hook"""
        cases = (
            ('{oops', '读取失败'),
            ('[1, 2]', '读取失败'),
            ('"hooks"', '读取失败'),
            ('["hooks"]', '读取失败'),
            ('{"hooks": null}', '"hooks" 不是 JSON 对象'),
            ('{"hooks": {"PermissionRequest": "oops"}}', '"PermissionRequest" 不是 JSON 数组'),
            ('{"hooks": {"PermissionRequest": null}}', '"PermissionRequest" 不是 JSON 数组'),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self._write(raw)
                hooks, error = self._query()
                self.assertEqual([], hooks)
                self.assertIn(expected, error)


class TestDefaultConfigFile(unittest.TestCase):

    def test_default_config_file_follows_home(self):
        """不传 config_file 时按各 Agent 的默认路径，跟随用户主目录"""
        home = os.path.join(os.sep, 'users', 'k')
        with mock.patch.dict(os.environ, {'HOME': home}):
            self.assertEqual(os.path.join(home, '.claude', 'settings.json'),
                             setup_common.ClaudeHookConfigurator('/p/hook.sh').config_file)
            self.assertEqual(os.path.join(home, '.codex', 'hooks.json'),
                             setup_common.CodexHookConfigurator('/p/hook.sh').config_file)


if __name__ == '__main__':
    unittest.main()
