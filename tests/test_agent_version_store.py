"""AgentVersionStore 单元测试

覆盖版本解析、读写往返（落盘 list → 读回 tuple）、超龄判定、格式异常
防御、探测写回与补探/探测编排。
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from stores.agent_version_store import AgentVersionStore  # noqa: E402


class TestParseVersion(unittest.TestCase):
    """parse_version：`<cmd> --version` 输出解析（claude/codex 等形态通用）"""

    def test_claude_output(self):
        self.assertEqual(AgentVersionStore.parse_version('2.1.268 (Claude Code)'), (2, 1, 268))

    def test_claude_old_version(self):
        self.assertEqual(AgentVersionStore.parse_version('2.1.198 (Claude Code)'), (2, 1, 198))

    def test_codex_output(self):
        """codex 形态：版本不在首个 token（'codex-cli 0.163.0'）"""
        self.assertEqual(AgentVersionStore.parse_version('codex-cli 0.163.0'), (0, 163, 0))

    def test_empty_output(self):
        self.assertIsNone(AgentVersionStore.parse_version(''))

    def test_no_version_pattern(self):
        self.assertIsNone(AgentVersionStore.parse_version('claude: command not found'))

    def test_two_segment_version(self):
        self.assertIsNone(AgentVersionStore.parse_version('2.1 (Claude Code)'))

    def test_non_numeric_prefix(self):
        self.assertIsNone(AgentVersionStore.parse_version('v2.1.268 (Claude Code)'))


class TestAgentVersionStore(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.store = AgentVersionStore(self._tmpdir)

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_missing_key_returns_none(self):
        """无记录的命令返回 None"""
        self.assertIsNone(self.store.get_version('claude'))

    def test_set_and_get_roundtrip(self):
        """写入后读取往返一致"""
        self.assertTrue(self.store.set_version('claude', (2, 1, 268)))
        self.assertEqual(self.store.get_version('claude'), (2, 1, 268))

    def test_roundtrip_survives_reload(self):
        """落盘为 list，重新实例化读回仍是 tuple"""
        self.store.set_version('claude', (2, 1, 198))
        revived = AgentVersionStore(self._tmpdir)
        self.assertEqual(revived.get_version('claude'), (2, 1, 198))

    def test_overwrite_refreshes_value(self):
        """覆盖写入更新版本值（CLI 升降级自愈的数据基础）"""
        self.store.set_version('claude', (2, 1, 268))
        self.store.set_version('claude', (2, 1, 198))
        self.assertEqual(self.store.get_version('claude'), (2, 1, 198))

    def test_stale_record_returns_none(self):
        """超过 MAX_AGE_SECONDS 的记录按无值处理"""
        self.store.set_version('claude', (2, 1, 268))
        data = self.store._load()
        data['claude']['updated_at'] = time.time() - AgentVersionStore.MAX_AGE_SECONDS - 1
        self.store._save(data)
        self.assertIsNone(self.store.get_version('claude'))

    def test_malformed_version_returns_none(self):
        """version 字段非三段列表返回 None"""
        self.store.set_version('claude', (2, 1, 268))
        data = self.store._load()
        data['claude']['version'] = '2.1.268'
        self.store._save(data)
        self.assertIsNone(self.store.get_version('claude'))

    def test_all_command_keys(self):
        """键枚举返回全部已记录命令（定期探测任务的数据源）"""
        self.store.set_version('claude', (2, 1, 268))
        self.store.set_version('/usr/local/bin/claude', (2, 1, 198))
        self.assertEqual(sorted(self.store.all_command_keys()),
                         ['/usr/local/bin/claude', 'claude'])


class TestProbeVersion(unittest.TestCase):
    """probe_version：探测成功写回，失败保留旧值"""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.store = AgentVersionStore(self._tmpdir)

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @patch('stores.agent_version_store.subprocess.run')
    def test_probe_success_writes_store(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='2.1.268 (Claude Code)')
        self.assertEqual(self.store.probe_version('claude'), (2, 1, 268))
        self.assertEqual(self.store.get_version('claude'), (2, 1, 268))

    @patch('stores.agent_version_store.subprocess.run')
    def test_probe_failure_keeps_old_value(self, mock_run):
        """探测失败不写 store，旧值保留待下轮探测"""
        self.store.set_version('claude', (2, 1, 268))
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=127, stdout='')
        self.assertIsNone(self.store.probe_version('claude'))
        self.assertEqual(self.store.get_version('claude'), (2, 1, 268))

    @patch('stores.agent_version_store.subprocess.run')
    def test_probe_nonzero_return_writes_nothing(self, mock_run):
        """returncode 非 0 视为失败"""
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout='2.1.268 (Claude Code)')
        self.assertIsNone(self.store.probe_version('claude'))
        self.assertIsNone(self.store.get_version('claude'))


class TestEnsureAndRefresh(unittest.TestCase):
    """ensure_version / refresh_known：补探与探测编排"""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.store = AgentVersionStore(self._tmpdir)

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @patch.object(AgentVersionStore, 'probe_version')
    def test_ensure_hit_skips_probe(self, mock_probe):
        """已有记录直接返回，不触发探测"""
        self.store.set_version('claude', (2, 1, 268))
        self.assertEqual(self.store.ensure_version('claude'), (2, 1, 268))
        mock_probe.assert_not_called()

    @patch.object(AgentVersionStore, 'probe_version', return_value=(2, 1, 268))
    def test_ensure_miss_probes_once(self, mock_probe):
        """无记录时同步补探一次"""
        self.assertEqual(self.store.ensure_version('claude'), (2, 1, 268))
        mock_probe.assert_called_once_with('claude')

    @patch.object(AgentVersionStore, 'probe_version', return_value=(2, 1, 268))
    def test_ensure_stale_record_probes(self, mock_probe):
        """超龄记录视为 miss，触发补探"""
        self.store.set_version('claude', (2, 1, 268))
        data = self.store._load()
        data['claude']['updated_at'] = 0
        self.store._save(data)
        self.assertEqual(self.store.ensure_version('claude'), (2, 1, 268))
        mock_probe.assert_called_once_with('claude')

    @patch.object(AgentVersionStore, 'probe_version')
    def test_refresh_known_covers_known_and_defaults(self, mock_probe):
        """探测范围 = 已记录命令 ∪ 默认命令（含从未被拉起过的默认命令）"""
        self.store.set_version('claude', (2, 1, 268))
        self.store.set_version('/opt/claude', (2, 1, 198))
        self.store.refresh_known(['/usr/local/bin/claude'])
        self.assertEqual(
            sorted(call_args[0][0] for call_args in mock_probe.call_args_list),
            ['/opt/claude', '/usr/local/bin/claude', 'claude'])


if __name__ == '__main__':
    unittest.main()
