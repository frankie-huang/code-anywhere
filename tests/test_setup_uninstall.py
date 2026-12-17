"""UninstallWizard 卸载编排测试

钉住卸载流程的契约：
- 总确认选「取消」→ 零副作用（不停服务、目录树零变更）
- 确认后按序执行：停服务 → Claude / Codex 的本项目 hook 全清、用户 hook
  原样 → __pycache__ 清除 → 数据项逐项询问（默认保留，选择只作用于该项）
- 数据项在停服前快照：只处理卸载前就在的数据，停服过程中建出的目录不算；
  软链只删链接本身；现场类型与预期不符时不删
- 停服务失败（返回 False 或抛异常）即以退出码 1 中止：hook、缓存、数据
  都不动，也不给删除源码目录的命令
- hook 配置读取或写回失败：数据仍逐项询问，同样不给删除源码目录的命令，
  退出码 1
- 保留或没删掉的数据项仍在源码目录时，rm 提示前先警告会一并删除；
  停服过程中建出的空目录不算
- 完成提示里的 rm 命令对含空格路径加了引号
- .env 不存在时流程照常走完（不依赖 .env）

交互序列与停服务走 mock，文件读写、hook 剔除、缓存清理均为真实操作。
"""

import io
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'setup'))

import setup_common  # noqa: E402
import setup_uninstall  # noqa: E402

USER_HOOK = {"type": "command", "command": "/usr/local/bin/user-other-hook.sh"}
CANCEL, CONFIRM = 0, 1
KEEP, DELETE = 0, 1


@contextmanager
def captured():
    buf = io.StringIO()
    with redirect_stdout(buf):
        yield buf


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def _read(path):
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()


def _tree(root):
    """目录树快照：相对路径 → 内容（目录记 None，软链记链接目标）"""
    snapshot = {}
    for dirpath, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                snapshot[rel] = 'link -> ' + os.readlink(path)
            elif os.path.isdir(path):
                snapshot[rel] = None
            else:
                snapshot[rel] = _read(path)
    return snapshot


class TestUninstallWizard(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, 'home')
        self.src = os.path.join(self.tmp, 'src with spaces')   # 顺带覆盖路径含空格
        os.makedirs(self.home)
        os.makedirs(os.path.join(self.src, 'src'))
        self.hook_path = os.path.join(self.src, 'src', 'hook-router.sh')
        _write(self.hook_path, '#!/usr/bin/env bash\n')
        self.settings = os.path.join(self.home, '.claude', 'settings.json')
        self.hooks_json = os.path.join(self.home, '.codex', 'hooks.json')
        self.config_toml = os.path.join(self.home, '.codex', 'config.toml')
        self.runtime = os.path.join(self.src, 'runtime')
        self.log = os.path.join(self.src, 'log')
        self.env_file = os.path.join(self.src, '.env')
        self.pycache = os.path.join(self.src, 'src', 'server', '__pycache__')
        env_patcher = mock.patch.dict(os.environ, {'HOME': self.home})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def given_installed(self):
        """已安装形态：两个 Agent 都有本项目 hook，数据文件与缓存齐全"""
        _write(self.settings, json.dumps({"model": "opus", "hooks": {
            "Stop": [{"hooks": [USER_HOOK, {"command": self.hook_path}]}]}}))
        _write(self.hooks_json, json.dumps({"hooks": {
            "Stop": [{"hooks": [{"command": self.hook_path}]}]}}))
        _write(self.config_toml, 'model = "gpt"\n\n[hooks.state]\n"trust" = true\n')
        for path in (self.runtime, self.log, self.pycache):
            _write(os.path.join(path, 'x'), 'data')
        _write(self.env_file, 'FEISHU_APP_ID=cli_x\n')

    def run_wizard(self, answers, stop_result=True, stop_effect=None):
        """answers 依次对应：总确认、各数据项的选择（1 = 确认 / 删除）"""
        with mock.patch.object(setup_common.TerminalUI, 'select_option',
                               side_effect=answers) as select, \
             mock.patch.object(setup_common.ServiceManager, 'stop',
                               return_value=stop_result, side_effect=stop_effect) as stop, \
             captured() as out:
            setup_uninstall.UninstallWizard(self.src).run()
        return select, stop, out.getvalue()

    def test_confirm_with_delete_all(self):
        self.given_installed()
        # 停服务被调用时两个 Agent 的 hook 与缓存都还在：锁住「停服在剔 hook、清缓存之前」的顺序
        def stop_sees_hooks_intact():
            self.assertIn(self.hook_path, _read(self.settings))
            self.assertIn(self.hook_path, _read(self.hooks_json))
            self.assertTrue(os.path.isdir(self.pycache))
            return True
        select, stop, out = self.run_wizard([CONFIRM, DELETE, DELETE, DELETE],
                                            stop_effect=stop_sees_hooks_intact)
        stop.assert_called_once_with()
        # 本项目 hook 全清、用户 hook 原样
        self.assertEqual({"model": "opus", "hooks": {"Stop": [{"hooks": [USER_HOOK]}]}},
                         json.loads(_read(self.settings)))
        self.assertEqual({}, json.loads(_read(self.hooks_json)))
        # config.toml 未被改写（里面没有本项目残留，[hooks.state] 原样）
        self.assertEqual('model = "gpt"\n\n[hooks.state]\n"trust" = true\n', _read(self.config_toml))
        self.assertEqual({'src': None, 'src/server': None,
                          'src/hook-router.sh': '#!/usr/bin/env bash\n'}, _tree(self.src))
        # 总确认与各数据项的默认项都是「取消」/「保留」
        defaults = [call[1].get('default', 0) for call in select.call_args_list]
        self.assertEqual([CANCEL, KEEP, KEEP, KEEP], defaults)
        self.assertIn('卸载流程结束', out)
        # 数据项全部删除：rm 提示前没有「仍在源码目录内」的警告
        self.assertNotIn('仍在源码目录内', out)
        # 完成提示里的 rm 命令带含空格的绝对路径并加了引号
        self.assertIn("rm -rf " + shlex.quote(self.src), out)

    def test_each_data_item_is_asked_and_decided_independently(self):
        """混合选择：保留 runtime/、删除 log/、保留 .env——决定只作用于该项"""
        self.given_installed()
        select, _, out = self.run_wizard([CONFIRM, KEEP, DELETE, KEEP])
        prompts = [call[0][0] for call in select.call_args_list]
        self.assertEqual(['确认卸载？', '是否删除 runtime/？', '是否删除 log/？', '是否删除 .env？'], prompts)
        self.assertEqual('data', _read(os.path.join(self.runtime, 'x')))
        self.assertFalse(os.path.lexists(self.log))
        self.assertEqual('FEISHU_APP_ID=cli_x\n', _read(self.env_file))
        for text in ('保留 runtime/', '已删除 log/', '保留 .env'):
            self.assertIn(text, out)
        # 保留的数据项就在源码目录内：rm 提示前点名警告，已删的 log/ 不在其中
        self.assertIn('runtime/、.env 仍在源码目录内，会随源码目录一并删除', out)
        self.assertLess(out.index('仍在源码目录内'), out.index('rm -rf '))

    def test_cancel_makes_no_changes(self):
        self.given_installed()
        before = _tree(self.tmp)
        select, stop, out = self.run_wizard([CANCEL])
        stop.assert_not_called()
        self.assertEqual(1, select.call_count)
        self.assertEqual(CANCEL, select.call_args[1]['default'])
        self.assertEqual(before, _tree(self.tmp))
        self.assertIn('已取消', out)

    def test_runs_without_env_or_data_files(self):
        """未安装过（无 .env、无数据目录）也能走完：只问总确认，且仍会剔 hook。

        停服过程中若建出了目录（当前停服脚本不会，这里是防御），也不算
        卸载前就有的数据：不询问、不算「仍在源码目录内」"""
        def stop_creates_dirs():
            os.makedirs(self.log)
            os.makedirs(self.runtime)
            return True
        _write(self.settings, json.dumps({"hooks": {"Stop": [
            {"hooks": [USER_HOOK, {"command": self.hook_path}]}]}}))
        select, _, out = self.run_wizard([CONFIRM], stop_effect=stop_creates_dirs)
        self.assertEqual(1, select.call_count)
        self.assertIn('未发现 runtime/、log/、.env', out)
        self.assertTrue(os.path.isdir(self.runtime))
        self.assertNotIn('仍在源码目录内', out)
        self.assertEqual({"hooks": {"Stop": [{"hooks": [USER_HOOK]}]}},
                         json.loads(_read(self.settings)))

    def test_stop_failure_aborts_before_other_steps(self):
        """停服失败（返回 False）：立即以退出码 1 中止，hook、缓存、数据都不动"""
        self.given_installed()
        before = _tree(self.tmp)
        with mock.patch.object(setup_common.TerminalUI, 'select_option',
                               side_effect=[CONFIRM]) as select, \
             mock.patch.object(setup_common.ServiceManager, 'stop', return_value=False), \
             captured() as out, \
             self.assertRaises(SystemExit) as cm:
            setup_uninstall.UninstallWizard(self.src).run()
        self.assertEqual(1, cm.exception.code)
        self.assertEqual(1, select.call_count)
        self.assertIn('卸载中止', out.getvalue())
        # 中止后不给删除源码目录的命令
        self.assertNotIn('rm -rf ', out.getvalue())
        self.assertEqual(before, _tree(self.tmp))

    def test_stop_exception_aborts_uninstall(self):
        """停服脚本无执行位 / 超时抛异常时同样以退出码 1 中止（stop 真实执行，只让子进程调用抛错）"""
        self.given_installed()
        before = _tree(self.tmp)
        with mock.patch.object(setup_common.TerminalUI, 'select_option', side_effect=[CONFIRM]), \
             mock.patch.object(setup_common.subprocess, 'run',
                               side_effect=PermissionError('permission denied')), \
             captured() as out, \
             self.assertRaises(SystemExit) as cm:
            setup_uninstall.UninstallWizard(self.src).run()
        self.assertEqual(1, cm.exception.code)
        self.assertIn('卸载中止', out.getvalue())
        self.assertNotIn('rm -rf ', out.getvalue())
        self.assertEqual(before, _tree(self.tmp))

    def test_hook_write_failure_withholds_rm_command(self):
        """hook 写回失败：数据询问照常，但不给删除源码目录的命令，退出码 1"""
        self.given_installed()
        with mock.patch.object(setup_common.TerminalUI, 'select_option',
                               side_effect=[CONFIRM, KEEP, KEEP, KEEP]), \
             mock.patch.object(setup_common.ServiceManager, 'stop', return_value=True), \
             mock.patch.object(setup_common.json, 'dump', side_effect=OSError('disk full')), \
             captured() as out, \
             self.assertRaises(SystemExit) as cm:
            setup_uninstall.UninstallWizard(self.src).run()
        self.assertEqual(1, cm.exception.code)
        self.assertIn('写入失败', out.getvalue())
        self.assertIn('保留 runtime/', out.getvalue())
        self.assertIn('有 hook 未能移除', out.getvalue())
        self.assertNotIn('rm -rf ', out.getvalue())

    def test_first_agent_failure_is_not_masked_by_second(self):
        """Claude 移除失败、Codex 成功：仍按失败收尾（不采信最后一个 Agent 的结果）"""
        self.given_installed()
        with mock.patch.object(setup_common.TerminalUI, 'select_option',
                               side_effect=[CONFIRM, DELETE, DELETE, DELETE]), \
             mock.patch.object(setup_common.ServiceManager, 'stop', return_value=True), \
             mock.patch.object(setup_common.ClaudeHookConfigurator, 'unconfigure',
                               return_value=False), \
             captured() as out, \
             self.assertRaises(SystemExit) as cm:
            setup_uninstall.UninstallWizard(self.src).run()
        self.assertEqual(1, cm.exception.code)
        self.assertIn('已移除', out.getvalue())   # Codex 那一步真的成功了
        self.assertIn('有 hook 未能移除', out.getvalue())
        self.assertNotIn('rm -rf ', out.getvalue())

    def test_symlinked_data_dir_only_removes_the_link(self):
        """log/ 是指向外部目录的软链：确认删除只删链接，外部内容不动"""
        outside = os.path.join(self.tmp, 'external-logs')
        _write(os.path.join(outside, 'app.log'), 'keep me')
        os.symlink(outside, self.log)
        self.run_wizard([CONFIRM, DELETE])
        self.assertFalse(os.path.lexists(self.log))
        self.assertEqual('keep me', _read(os.path.join(outside, 'app.log')))

    def test_env_that_is_a_directory_is_not_removed(self):
        """.env 实际是目录时与预期不符：确认删除也不删，只警告"""
        _write(os.path.join(self.env_file, 'secret'), 'x')
        _, _, out = self.run_wizard([CONFIRM, DELETE])
        self.assertTrue(os.path.isdir(self.env_file))
        self.assertIn('类型与预期不符', out)
        self.assertNotIn('已删除 .env', out)
        # 没删掉的数据项同样留在源码目录内：结束警告照样点名
        self.assertIn('.env 仍在源码目录内', out)

    def test_special_file_is_not_removed(self):
        """.env 是 FIFO 等特殊文件时同样与预期不符：确认删除也不删，只警告"""
        os.mkfifo(self.env_file)
        _, _, out = self.run_wizard([CONFIRM, DELETE])
        self.assertTrue(stat.S_ISFIFO(os.lstat(self.env_file).st_mode))
        self.assertIn('类型与预期不符', out)
        self.assertNotIn('已删除 .env', out)

    def test_pycache_outside_code_dirs_is_left_alone(self):
        """__pycache__ 只清 src/ 与 tests/ 下的：源码目录里的 .venv/ 等第三方
        环境的缓存不是本项目产物，不动、也不在输出里出现"""
        foreign = {
            os.path.join(self.src, '.venv', 'lib', 'python3.9', 'site-packages', 'pkg', '__pycache__'),
            os.path.join(self.src, '.git', '__pycache__'),
            os.path.join(self.runtime, '__pycache__'),
        }
        ours = {self.pycache, os.path.join(self.src, 'tests', '__pycache__')}
        for path in foreign | ours:
            _write(os.path.join(path, 'x.pyc'), 'data')
        _, _, out = self.run_wizard([CONFIRM, KEEP, KEEP, KEEP])
        for path in ours:
            self.assertFalse(os.path.lexists(path), path)
            self.assertIn('已删除 ' + os.path.relpath(path, self.src), out)
        for path in foreign:
            self.assertTrue(os.path.isdir(path), path)
            self.assertNotIn(os.path.relpath(path, self.src), out)


if __name__ == '__main__':
    unittest.main()
