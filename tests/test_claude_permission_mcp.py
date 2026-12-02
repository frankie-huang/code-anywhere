"""claude_permission_mcp 的本部署 router 匹配测试

钉住多部署并存下的 router 选择契约：settings.json 登记多条 hook-router
命令时，按脚本身份（realpath 等值）匹配本部署那条，不取第一条——否则
本部署发起的会话会被别家 router 的归属过滤拒绝（exit 1 → deny
fallback），权限审批静默失败、无卡片。
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from agents.claude_permission_mcp import (  # noqa: E402
    DEFAULT_TIMEOUT, _match_own_permission_hook, _own_hook_router,
)

OWN = '/deps/mine/src/hook-router.sh'
OTHER = '/deps/other/src/hook-router.sh'


def _hooks(*commands):
    """构造 settings 的 PermissionRequest matcher 列表（每命令一条）"""
    return [{'hooks': [{'type': 'command', 'command': c}]} for c in commands]


class TestOwnHookRouterPath(unittest.TestCase):
    """本部署 router 路径反推（文件位置即部署根）"""

    def test_path_shape_and_exists(self):
        """精确等于本仓的 router 绝对路径（相对路径/他部署路径不得通过）"""
        path = _own_hook_router()
        self.assertEqual(path, os.path.join(ROOT, 'src', 'hook-router.sh'))
        self.assertTrue(os.path.isfile(path))


class TestMatchOwnPermissionHook(unittest.TestCase):
    """条目匹配：路径身份（expanduser + realpath 等值）识别，不取第一条"""

    def test_matches_own_entry_not_first(self):
        """本部署条目不在首位：仍命中本部署（回归锚点）"""
        result = _match_own_permission_hook(_hooks(OTHER, OWN), OWN)
        self.assertEqual(result, (OWN, DEFAULT_TIMEOUT))

    def test_returns_custom_timeout(self):
        perm_hooks = [{'hooks': [{'type': 'command', 'command': OWN,
                                  'timeout': 3660}]}]
        self.assertEqual(_match_own_permission_hook(perm_hooks, OWN),
                         (OWN, 3660))

    def test_other_deployments_only_returns_none(self):
        self.assertIsNone(_match_own_permission_hook(_hooks(OTHER), OWN))

    def test_empty_or_malformed_returns_none(self):
        self.assertIsNone(_match_own_permission_hook([], OWN))
        self.assertIsNone(_match_own_permission_hook(None, OWN))
        self.assertIsNone(_match_own_permission_hook(
            [{'hooks': 'not-a-list'}, {'hooks': [None, 42]}], OWN))

    def test_non_command_type_skipped(self):
        perm_hooks = [{'hooks': [{'type': 'prompt', 'command': OWN}]}]
        self.assertIsNone(_match_own_permission_hook(perm_hooks, OWN))

    def test_same_prefix_directory_not_mismatched(self):
        """hooks 与 hooks_extra 同前缀目录：路径身份不等不误撞"""
        lookalike = '/deps/hooks_extra/src/hook-router.sh'
        self.assertIsNone(_match_own_permission_hook(_hooks(lookalike),
                                                     '/deps/hooks/src/hook-router.sh'))

    def test_lookalike_filename_not_matched(self):
        """router.sh.bak 与 router.sh 同前缀文件名：身份不等不命中"""
        self.assertIsNone(_match_own_permission_hook(_hooks(OWN + '.bak'), OWN))

    def test_interpreter_prefix_and_args_match(self):
        """命令带解释器前缀与参数：任一词元的路径身份相等即命中"""
        cmd = f'bash {OWN} --flag'
        self.assertEqual(_match_own_permission_hook(_hooks(cmd), OWN),
                         (cmd, DEFAULT_TIMEOUT))

    def test_malformed_token_skipped_not_crash(self):
        """NUL 与孤立代理字符各自触发异常路径：跳过不崩，后续条目仍命中"""
        for bad_cmd in ('bad' + chr(0) + 'cmd', 'bad\ud800cmd'):
            with self.subTest(bad_cmd=bad_cmd):
                perm_hooks = [
                    {'hooks': [{'type': 'command', 'command': bad_cmd}]},
                    {'hooks': [{'type': 'command', 'command': OWN}]},
                ]
                self.assertEqual(_match_own_permission_hook(perm_hooks, OWN),
                                 (OWN, DEFAULT_TIMEOUT))

    def test_tilde_command_matches(self):
        """安装器认可的 ~ 写法：expanduser 后身份等值命中"""
        with tempfile.TemporaryDirectory() as tmp:
            real_router = os.path.join(tmp, 'hook-router.sh')
            open(real_router, 'w').close()
            cmd = '~/hook-router.sh'
            with mock.patch.dict(os.environ, {'HOME': tmp}):
                self.assertEqual(
                    _match_own_permission_hook(_hooks(cmd), real_router),
                    (cmd, DEFAULT_TIMEOUT))

    def test_symlinked_path_forms_match(self):
        """部署目录经符号链接访问：安装写法与运行写法不同仍命中（双向）"""
        with tempfile.TemporaryDirectory() as tmp:
            real_router = os.path.join(tmp, 'hook-router.sh')
            open(real_router, 'w').close()
            link_root = tmp + '_link'
            os.symlink(tmp, link_root)
            try:
                linked = os.path.join(link_root, 'hook-router.sh')
                # settings 写真实路径、own 为软链写法
                self.assertEqual(
                    _match_own_permission_hook(_hooks(real_router), linked),
                    (real_router, DEFAULT_TIMEOUT))
                # settings 写软链路径、own 为真实路径
                self.assertEqual(
                    _match_own_permission_hook(_hooks(linked), real_router),
                    (linked, DEFAULT_TIMEOUT))
            finally:
                os.remove(link_root)


if __name__ == '__main__':
    unittest.main()
