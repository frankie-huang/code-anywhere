"""ServiceManager 的 restart / stop 单测

钉住契约：两个方法的成败只看返回值——停启脚本返回非零、无法执行或
超时都返回 False 并给出提示，不向调用方（安装 / 卸载向导）抛异常；
超时按各自动作的最坏耗时留有余量（restart 约 41 秒、stop 约 17 秒）。

子进程调用走 mock，不真的停启服务。
"""

import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'setup'))

import setup_common  # noqa: E402


class TestServiceManagerRestart(unittest.TestCase):

    def test_restart_reports_by_exit_code(self):
        for rc, expected in ((0, True), (1, False)):
            with self.subTest(rc=rc), \
                 mock.patch.object(setup_common.subprocess, 'run',
                                   return_value=mock.Mock(returncode=rc)) as run, \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(expected, setup_common.ServiceManager('/src').restart())
            self.assertEqual(['/src/setup.sh', 'restart'], run.call_args[0][0])
            self.assertEqual({'timeout': 60}, run.call_args[1])

    def test_restart_turns_exceptions_into_false(self):
        for exc in (PermissionError('denied'), subprocess.TimeoutExpired('restart', 60)):
            with self.subTest(exc=exc), \
                 mock.patch.object(setup_common.subprocess, 'run', side_effect=exc), \
                 redirect_stdout(io.StringIO()) as out:
                self.assertFalse(setup_common.ServiceManager('/src').restart())
            self.assertIn('服务启动失败', out.getvalue())


class TestServiceManagerStop(unittest.TestCase):

    def test_stop_reports_by_exit_code(self):
        for rc, expected in ((0, True), (1, False)):
            with self.subTest(rc=rc), \
                 mock.patch.object(setup_common.subprocess, 'run',
                                   return_value=mock.Mock(returncode=rc)) as run, \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(expected, setup_common.ServiceManager('/src').stop())
            self.assertEqual(['/src/setup.sh', 'stop'], run.call_args[0][0])
            self.assertEqual({'timeout': 30}, run.call_args[1])

    def test_stop_turns_exceptions_into_false(self):
        for exc in (PermissionError('denied'), subprocess.TimeoutExpired('stop', 30)):
            with self.subTest(exc=exc), \
                 mock.patch.object(setup_common.subprocess, 'run', side_effect=exc), \
                 redirect_stdout(io.StringIO()) as out:
                self.assertFalse(setup_common.ServiceManager('/src').stop())
            self.assertIn('服务停止失败', out.getvalue())


if __name__ == '__main__':
    unittest.main()
