"""claude CLI 版本门控测试（原生 PermissionRequest hook 分流）

版本探测/解析/补探能力在 AgentVersionStore（见 test_agent_version_store），
本文件只测 agents 层的分流行为。
"""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from agents.claude import MCP_TOOL_NAME, _get_mcp_args  # noqa: E402


class TestGetMcpArgsGate(unittest.TestCase):
    """_get_mcp_args：按 CLI 版本分流 MCP 桥"""

    @patch('agents.claude._supports_native_permission_hook', return_value=True)
    def test_native_supported_returns_empty(self, _mock_supports):
        self.assertEqual(_get_mcp_args('claude', '/tmp/project', 'sess-1'), [])

    @patch('agents.claude._supports_native_permission_hook', return_value=True)
    def test_native_supported_skips_script_lookup(self, _mock_supports):
        # 原生分支应在 MCP 脚本存在性检查之前返回
        with patch('os.path.exists', side_effect=AssertionError('不应触碰文件系统')):
            self.assertEqual(_get_mcp_args('claude', '/tmp/project', 'sess-1'), [])

    @patch('agents.claude._supports_native_permission_hook', return_value=False)
    def test_old_cli_returns_mcp_args(self, _mock_supports):
        args = _get_mcp_args('claude', '/tmp/project', 'sess-1')
        self.assertEqual(args[0], '--permission-prompt-tool')
        self.assertEqual(args[1], MCP_TOOL_NAME)
        self.assertEqual(args[2], '--mcp-config')

    @patch('agents.claude._supports_native_permission_hook', return_value=False)
    def test_mcp_config_points_to_existing_script(self, _mock_supports):
        """配置契约：--mcp-config 指向真实存在的本部署脚本（防移动文件漏改路径）"""
        args = _get_mcp_args('claude', '/tmp/project', 'sess-1')
        mcp_args = json.loads(args[3])['mcpServers']['approver']['args']
        script = mcp_args[0]
        self.assertTrue(script.endswith('claude_permission_mcp.py'))
        self.assertTrue(os.path.isfile(script))
        self.assertEqual(mcp_args[mcp_args.index('--cwd') + 1], '/tmp/project')
        self.assertEqual(mcp_args[mcp_args.index('--session-id') + 1], 'sess-1')

    def _gate_with_version(self, version):
        """真实走 _supports_native_permission_hook（不 mock 谓词），仅以
        mock store 喂指定版本——钉住 NATIVE_HOOK_MIN_VERSION 边界"""
        store = MagicMock()
        store.ensure_version.return_value = version
        with patch('stores.agent_version_store.AgentVersionStore.get_instance',
                   return_value=store):
            return _get_mcp_args('claude', '/tmp/project', 'sess-1')

    def test_boundary_2_1_268_exactly_switches_native(self):
        """(2,1,268) 恰好达标：双发首版即切换点，走原生通道"""
        self.assertEqual(self._gate_with_version((2, 1, 268)), [])

    def test_boundary_2_1_267_keeps_mcp_bridge(self):
        """(2,1,267) 低一版：无原生 hook（-p 不触发），保留 MCP 桥"""
        args = self._gate_with_version((2, 1, 267))
        self.assertEqual(args[0], '--permission-prompt-tool')

    @patch('stores.agent_version_store.AgentVersionStore.get_instance', return_value=None)
    def test_store_uninitialized_falls_back_to_mcp(self, _mock_get):
        """store 未初始化（异常环境）保守走 MCP 桥"""
        args = _get_mcp_args('claude', '/tmp/project', 'sess-1')
        self.assertEqual(args[0], '--permission-prompt-tool')
        self.assertEqual(args[1], MCP_TOOL_NAME)


if __name__ == '__main__':
    unittest.main()
