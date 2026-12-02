"""store 过期统一口径测试：过期=已被清

钉住写侧统一认知（_get_session_locked）：物理残档过期后视同无档——
save/set_last_message_id 过期残档新建覆盖（旧字段不保留），
mute/unmute 对过期残档视同 session 不存在（不写不删物理标记），
rename/find_by_prefix/静音列表/过期清理/PID/队列/Stop 标志同口径
（跨过过期时间的运行中进程按不存在处理，有意为之）。
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from stores.session_chat_store import SessionChatStore  # noqa: E402


class TestExpiryUnification(unittest.TestCase):
    """过期残档在写侧视同无档"""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.store = SessionChatStore(self._tmpdir)

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _expire(self, session_id):
        """把已有记录老化过期（读侧视同不存在）"""
        with self.store._file_lock:
            data = self.store._load()
            data[session_id]['updated_at'] = 0
            self.store._save(data)

    def _raw(self, session_id):
        """直查物理残档（不经读侧过期过滤）"""
        with self.store._file_lock:
            return self.store._load().get(session_id)

    def test_save_rebuilds_without_stale_fields(self):
        """save：过期残档从空建，旧字段丢弃"""
        self.store.save('s1', 'oc_old', project_dir='/old')
        self._expire('s1')
        self.assertTrue(self.store.save('s1', 'oc_new'))
        item = self.store.get_session('s1', include_dissolved=True)
        self.assertEqual(item.get('chat_id'), 'oc_new')
        self.assertNotIn('project_dir', item)

    def test_set_last_message_id_rebuilds_expired(self):
        """set_last_message_id：过期残档重建（不再拒绝），旧字段丢弃"""
        self.store.save('s1', 'oc_old', project_dir='/old')
        self._expire('s1')
        self.assertTrue(self.store.set_last_message_id('s1', 'om_1'))
        item = self.store.get_session('s1', include_dissolved=True)
        self.assertEqual(item.get('last_message_id'), 'om_1')
        self.assertNotIn('chat_id', item)

    def test_mute_reject_expired_writes_nothing(self):
        """mute：过期残档视同不存在（None），物理残档未被写入标记"""
        self.store.save('s1', 'oc_1')
        self._expire('s1')
        self.assertIsNone(self.store.mute_session('s1'))
        self.assertNotIn('muted_at', self._raw('s1'))

    def test_unmute_expired_keeps_physical_marker(self):
        """unmute：过期静音档视同不存在（None），物理标记原样不动"""
        self.store.save('s1', 'oc_1')
        self.store.mute_session('s1')
        self._expire('s1')
        self.assertIsNone(self.store.unmute_session('s1'))
        self.assertIn('muted_at', self._raw('s1'))

    def test_rename_expired(self):
        """rename：目标过期视同无档直接迁移覆盖；源过期拒绝"""
        self.store.save('old1', 'oc_1', agent_type='codex')
        self.store.save('tgt1', 'oc_stale')
        self._expire('tgt1')
        self.assertTrue(self.store.rename_session('old1', 'tgt1'))
        item = self.store.get_session('tgt1')
        self.assertEqual(item.get('chat_id'), 'oc_1')      # old1 整档迁移
        self.assertEqual(item.get('agent_type'), 'codex')
        self.assertIsNone(
            self.store.get_session('old1', include_dissolved=True))
        # 源过期：拒绝
        self.store.save('old2', 'oc_2')
        self._expire('old2')
        self.assertFalse(self.store.rename_session('old2', 'tgt2'))

    def test_find_by_prefix_skips_expired(self):
        """find_by_prefix：过期残档不匹配（attach 不找回过期会话）"""
        self.store.save('abcd1234', 'oc_1')
        self._expire('abcd1234')
        self.store.save('abcd5678', 'oc_2')
        result = self.store.find_by_prefix('abcd')
        self.assertIn('abcd5678', result)
        self.assertNotIn('abcd1234', result)

    def test_expired_muted_cleanup_and_list(self):
        """过期静音档：列表不显示幽灵，cleanup 不豁免、可回收"""
        self.store.save('s1', 'oc_1')
        self.store.mute_session('s1')
        self._expire('s1')
        self.assertEqual([x for x in self.store.list_muted_sessions()
                          if x['session_id'] == 's1'], [])
        self.assertEqual(self.store.cleanup_expired(), 1)
        self.assertIsNone(self._raw('s1'))   # 物理残档确已删除

    def test_runtime_ops_treat_expired_as_absent(self):
        """运行时操作同走逻辑口径：跨过期时间的活进程按不存在处理（有意）"""
        proc = subprocess.Popen(['sleep', '60'], start_new_session=True)
        try:
            self.store.save('s1', 'oc_1')
            self.store.set_running_pid('s1', proc.pid)
            self._expire('s1')
            # 有意为之：差异窗口被每小时 cleanup 截到 1 小时内，
            # 不为此维护第二套物理读取
            self.assertEqual(self.store.get_running_pid('s1'), 0)
            self.assertFalse(self.store.is_session_busy('s1'))
        finally:
            proc.kill()
            proc.wait()


if __name__ == '__main__':
    unittest.main()
