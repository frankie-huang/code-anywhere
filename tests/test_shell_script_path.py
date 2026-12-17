"""Shell 脚本自定位的回退链（core.sh / hook-router.sh）

两处都用 readlink -f 解析自身真实路径，macOS 12.3 前依次回退 realpath /
python3，都没有时原样返回调用路径。最后一级兜底必须存在：python3 不在
PATH 时若直接落空，dirname "" 得到 "."、退出码仍为 0——hook 会静默从
错误的目录 source core.sh，PROJECT_ROOT 也会算成当前目录的上两级。
"""

import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASH = '/bin/bash'

# 两处脚本里各自的自定位表达式（从源文件里按行取，避免与实现脱节）
TARGETS = {
    'hook-router.sh': ('src/hook-router.sh', 'SCRIPT_DIR='),
    'core.sh': ('src/lib/core.sh', 'real_lib_dir='),
}


def _expression(relative, prefix):
    """取出源文件里以 prefix 开头的那一行（含完整的回退链）"""
    with open(os.path.join(ROOT, relative), encoding='utf-8') as f:
        return next(l for l in f if l.lstrip().startswith(prefix))


def _run_without_tools(expression, variable, bin_dir):
    """在 PATH 只剩 bin_dir 的环境下把表达式放进真实脚本执行

    脚本固定在 <tmp>/any/where/src/lib/core.sh，返回 CompletedProcess。
    bin_dir 下只放 dirname 的软链：表达式末端的 dirname 是外部命令，缺了
    它测的就不是回退链；readlink / realpath / python3 则刻意不给（由各
    用例决定是否放一个会失败的 python3 替身）。
    """
    tmp = tempfile.mkdtemp()
    try:
        link = os.path.join(bin_dir, 'dirname')
        if not os.path.exists(link):
            os.symlink(shutil.which('dirname'), link)
        script_dir = os.path.join(tmp, 'any', 'where', 'src', 'lib')
        os.makedirs(script_dir)
        script = os.path.join(script_dir, 'core.sh')
        with open(script, 'w', encoding='utf-8') as f:
            f.write(expression)
            f.write(f'\nprintf "%s\\n" "${variable}"\n')
        env = dict(os.environ, PATH=bin_dir)
        return subprocess.run(
            [BASH, script], cwd='/', env=env, universal_newlines=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class TestScriptPathFallback(unittest.TestCase):

    def test_no_tools_at_all_falls_back_to_invocation_path(self):
        """readlink / realpath / python3 全部不可用：按调用路径 dirname，
        不是 "."（后者会让 source 与 PROJECT_ROOT 静默算错）"""
        with tempfile.TemporaryDirectory() as bin_dir:
            # 不放任何工具：PATH 下三者都是 command not found
            for name, (relative, prefix) in TARGETS.items():
                with self.subTest(script=name):
                    result = _run_without_tools(_expression(relative, prefix),
                                               prefix.split('=')[0], bin_dir)
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertTrue(result.stdout.strip().endswith('/any/where/src/lib'),
                                    result.stdout)

    def test_python3_failing_is_silent_and_falls_back(self):
        """python3 存在但执行失败（如 venv 里缺解释器、rc 报错退出）：
        不向 stderr 喷噪音，同样回退到调用路径"""
        with tempfile.TemporaryDirectory() as bin_dir:
            with open(os.path.join(bin_dir, 'python3'), 'w') as f:
                f.write('#!/bin/sh\necho "noise" >&2\nexit 127\n')
            os.chmod(os.path.join(bin_dir, 'python3'), 0o755)
            for name, (relative, prefix) in TARGETS.items():
                with self.subTest(script=name):
                    result = _run_without_tools(_expression(relative, prefix),
                                               prefix.split('=')[0], bin_dir)
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertEqual('', result.stderr)
                    self.assertTrue(result.stdout.strip().endswith('/any/where/src/lib'),
                                    result.stdout)

    def test_normal_environment_resolves_realpath(self):
        """对照：工具齐全时解析真实路径（目录名带空格、软链调用都拆得开）。

        不走 _run_without_tools：这里要的是带空格的目录名与软链调用形态，
        与前两条的「受限 PATH」夹具不同"""
        for name, (relative, prefix) in TARGETS.items():
            with self.subTest(script=name):
                tmp = tempfile.mkdtemp(prefix='sp ace ')
                try:
                    script_dir = os.path.join(tmp, 'lib')
                    os.makedirs(script_dir)
                    script = os.path.join(script_dir, 'core.sh')
                    with open(script, 'w', encoding='utf-8') as f:
                        f.write(_expression(relative, prefix))
                        f.write(f'\nprintf "%s\\n" "${prefix.split("=")[0]}"\n')
                    link = os.path.join(tmp, 'link.sh')
                    os.symlink(script, link)
                    result = subprocess.run(
                        [BASH, link], cwd='/', universal_newlines=True,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertEqual(script_dir, result.stdout.strip())
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
