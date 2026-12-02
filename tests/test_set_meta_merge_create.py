"""set-meta merge-create（born-muted）测试

钉住建档契约：记录逻辑不存在（无档或过期，过期=已被清的统一认知）
时 set-meta 凭 payload 的 project_dir 建档——目录已静音则出生即静音
（无需放宽 get-chat-id 的继承条件）；存在但缺身份的空档（skip 标志档、
set_last_message_id 无身份档）补写身份；env/transcript 随后合并写入，
字段落库不再依赖出站先行建档。无 project_dir 的旧 payload 维持旧行为
（写入被拒），滚动升级窗口无回归。
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from stores.directory_store import DirectoryStore  # noqa: E402
from stores.session_chat_store import SessionChatStore  # noqa: E402

MUTED_DIR = '/data/muted'
OPEN_DIR = '/data/open'


class _StoreBase(unittest.TestCase):
    """双 store 临时目录隔离"""

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp()
        cls._old_session = SessionChatStore._instance
        cls._old_dir = DirectoryStore._instance
        SessionChatStore._instance = None
        DirectoryStore._instance = None
        SessionChatStore.initialize(cls._tmpdir)
        DirectoryStore.initialize(cls._tmpdir)
        cls.store = SessionChatStore.get_instance()
        cls.dir_store = DirectoryStore.get_instance()

    @classmethod
    def tearDownClass(cls):
        SessionChatStore._instance = cls._old_session
        DirectoryStore._instance = cls._old_dir
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        for sid in ('sess-new', 'sess-exist', 'sess-legacy', 'sess-query',
                    'sess-q2', 'sess-exp', 'sess-bf', '123'):
            self.store.delete(sid)


class TestSetMetaMergeCreate(_StoreBase):
    """set-meta 建档与合并写入"""

    def _call(self, payload):
        from handlers.callback import handle_set_session_meta
        with mock.patch('handlers.callback.check_global_auth_token',
                        return_value=True):
            return handle_set_session_meta(payload, {})

    def test_creates_record_with_meta_in_unmuted_dir(self):
        """记录不存在 + 未静音目录：建档并写入全部元数据"""
        status, body = self._call({
            'session_id': 'sess-new', 'project_dir': OPEN_DIR,
            'agent_type': 'codex',
            'env': {'OPENAI_API_KEY': 'sk-x'},
            'transcript_path': '/t/new.jsonl'})
        self.assertEqual(status, 200)
        self.assertTrue(body['success'])
        item = self.store.get_session('sess-new')
        self.assertEqual(item['project_dir'], OPEN_DIR)
        self.assertEqual(item['agent_type'], 'codex')
        self.assertEqual(item['env_overrides'], {'OPENAI_API_KEY': 'sk-x'})
        self.assertEqual(item['transcript_path'], '/t/new.jsonl')
        self.assertFalse(self.store.is_session_muted('sess-new'))

    def test_creates_born_muted_in_muted_dir(self):
        """记录不存在 + 已静音目录：出生即静音（get-chat-id 继承被前置）"""
        self.dir_store.mute_dir(MUTED_DIR)
        status, _ = self._call({
            'session_id': 'sess-new', 'project_dir': MUTED_DIR,
            'transcript_path': '/t/m.jsonl'})
        self.assertEqual(status, 200)
        self.assertTrue(self.store.is_session_muted('sess-new'))
        self.assertEqual(
            self.store.get_session('sess-new')['transcript_path'],
            '/t/m.jsonl')

    def test_existing_record_fields_not_overwritten(self):
        """记录已存在：project_dir 跳过不覆盖，agent_type 覆盖
        （运行类型权威），env/transcript 照常合并"""
        self.store.save('sess-exist', 'oc_1', project_dir='/old/dir',
                        agent_type='claude')
        status, _ = self._call({
            'session_id': 'sess-exist', 'project_dir': '/new/dir',
            'agent_type': 'codex',
            'transcript_path': '/t/e.jsonl'})
        self.assertEqual(status, 200)
        item = self.store.get_session('sess-exist')
        self.assertEqual(item['project_dir'], '/old/dir')
        self.assertEqual(item['agent_type'], 'codex')
        self.assertEqual(item['transcript_path'], '/t/e.jsonl')

    def test_no_project_dir_keeps_legacy_rejection(self):
        """旧 payload（无 project_dir）+ 记录不存在：维持旧行为拒绝"""
        status, body = self._call({
            'session_id': 'sess-legacy',
            'transcript_path': '/t/old.jsonl'})
        self.assertEqual(status, 500)
        self.assertIn('Failed', body['error'])
        self.assertIsNone(self.store.get_session('sess-legacy'))

    def test_non_string_project_dir_treated_as_absent(self):
        """project_dir 非字符串（如 123）按未提供处理，不建档"""
        status, _ = self._call({
            'session_id': 'sess-legacy', 'project_dir': 123,
            'transcript_path': '/t/x.jsonl'})
        self.assertEqual(status, 500)
        self.assertIsNone(self.store.get_session('sess-legacy'))

    def test_creates_unmuted_when_dir_store_missing(self):
        """DirectoryStore 未初始化：降级建档不静音（不因缺依赖失败）"""
        from stores.directory_store import DirectoryStore
        old = DirectoryStore._instance
        DirectoryStore._instance = None
        try:
            status, _ = self._call({'session_id': 'sess-new',
                                    'project_dir': MUTED_DIR})
        finally:
            DirectoryStore._instance = old
        self.assertEqual(status, 200)
        self.assertFalse(self.store.is_session_muted('sess-new'))
        # 建档确实发生（非空操作）
        self.assertEqual(self.store.get_session('sess-new')['project_dir'],
                         MUTED_DIR)

    def test_non_string_session_id_rejected(self):
        """session_id 非字符串：建档拒绝，不覆盖同形键的已有记录"""
        self.store.save('123', 'oc_1')
        status, _ = self._call({'session_id': 123, 'project_dir': OPEN_DIR})
        self.assertEqual(status, 500)
        self.assertEqual(
            self.store.get_session('123', include_dissolved=True).get('chat_id'),
            'oc_1')

    def test_expired_record_replaced_with_meta(self):
        """过期残档 + set-meta：新建覆盖，身份写入、静音继承、旧字段丢弃"""
        self.dir_store.mute_dir(MUTED_DIR)
        self.store.save('sess-exp', 'oc_old', project_dir='/old/dir')
        with self.store._file_lock:
            data = self.store._load()
            data['sess-exp']['updated_at'] = 0  # 老化过期
            self.store._save(data)
        status, _ = self._call({'session_id': 'sess-exp',
                                'project_dir': MUTED_DIR,
                                'transcript_path': '/t/e.jsonl'})
        self.assertEqual(status, 200)
        item = self.store.get_session('sess-exp')
        self.assertEqual(item['project_dir'], MUTED_DIR)
        self.assertNotIn('chat_id', item)                  # 旧 chat_id 随覆盖丢弃
        self.assertEqual(item['transcript_path'], '/t/e.jsonl')
        self.assertTrue(self.store.is_session_muted('sess-exp'))  # 静音继承

    def test_identity_only_request_replaces_expired(self):
        """身份-only + 过期残档：不空转，新建覆盖（旧字段丢弃）"""
        self.store.save('sess-exp', 'oc_old')
        with self.store._file_lock:
            data = self.store._load()
            data['sess-exp']['updated_at'] = 0  # 老化过期
            self.store._save(data)
        status, _ = self._call({'session_id': 'sess-exp',
                                'project_dir': OPEN_DIR})
        self.assertEqual(status, 200)
        item = self.store.get_session('sess-exp')
        self.assertEqual(item['project_dir'], OPEN_DIR)
        self.assertNotIn('chat_id', item)

    def test_agent_type_backfills_or_overwrites(self):
        """agent_type 先补缺后覆盖；project_dir 始终不覆盖"""
        status, _ = self._call({'session_id': 'sess-bf',
                                'project_dir': MUTED_DIR})
        item = self.store.get_session('sess-bf')
        self.assertNotIn('agent_type', item)
        # 补缺
        status, _ = self._call({'session_id': 'sess-bf',
                                'project_dir': MUTED_DIR,
                                'agent_type': 'codex'})
        self.assertEqual(status, 200)
        self.assertEqual(self.store.get_session('sess-bf')['agent_type'],
                         'codex')
        # 覆盖已有值（运行类型权威）
        status, _ = self._call({'session_id': 'sess-bf',
                                'project_dir': '/other/dir',
                                'agent_type': 'claude'})
        self.assertEqual(status, 200)
        item = self.store.get_session('sess-bf')
        self.assertEqual(item['agent_type'], 'claude')
        self.assertEqual(item['project_dir'], MUTED_DIR)  # 绑定关系不覆盖

    def test_wrong_agent_type_corrected_by_report(self):
        """续聊在身份落库前固化默认 agent 类型：下次上报纠正

        时序：锚点建档无身份 → 续聊用默认 claude 启动并写回 →
        set-meta 上报真实 codex → 覆盖纠正（否则永不恢复）
        """
        self.store.save('sess-bf', 'oc_1')  # 锚点建档（无身份）
        # 续聊固化默认类型（agent.py continue 的 save 写回）
        self.store.save('sess-bf', 'oc_1', agent_type='claude')
        # hook 上报真实类型
        status, _ = self._call({'session_id': 'sess-bf',
                                'project_dir': OPEN_DIR,
                                'agent_type': 'codex'})
        self.assertEqual(status, 200)
        self.assertEqual(
            self.store.get_session('sess-bf')['agent_type'], 'codex')

    def test_identity_backfills_into_skeleton_record(self):
        """存在但缺身份的空档（skip 标志档）：补写身份，不判目录静音"""
        self.dir_store.mute_dir(MUTED_DIR)
        self.store.set_skip_next_user_prompt('sess-bf')
        status, _ = self._call({'session_id': 'sess-bf',
                                'project_dir': MUTED_DIR,
                                'agent_type': 'claude'})
        self.assertEqual(status, 200)
        item = self.store.get_session('sess-bf')
        self.assertEqual(item['project_dir'], MUTED_DIR)
        self.assertEqual(item['agent_type'], 'claude')
        self.assertTrue(item.get('skip_next_user_prompt'))  # 原字段保留
        # 补写不重新继承目录静音（续聊已解除的静音不被打回）
        self.assertFalse(self.store.is_session_muted('sess-bf'))


class TestGetChatIdFallback(_StoreBase):
    """get-chat-id 的静音继承（resolve_chat_id_or_create 与 set-meta 建档竞速兜底）"""

    def _call(self, session_id, project_dir):
        from handlers.callback import handle_get_chat_id
        with mock.patch('handlers.callback.check_global_auth_token',
                        return_value=True):
            return handle_get_chat_id(
                {'session_id': session_id, 'project_dir': project_dir,
                 'agent_type': 'codex'}, {})

    def test_muted_dir_creates_muted_record(self):
        """记录不存在 + 静音目录：建档即静音（与 set-meta 同语义）"""
        self.dir_store.mute_dir(MUTED_DIR)
        status, body = self._call('sess-query', MUTED_DIR)
        self.assertEqual(status, 200)
        self.assertTrue(body['muted'])
        self.assertTrue(self.store.is_session_muted('sess-query'))
        item = self.store.get_session('sess-query')
        self.assertEqual(item['project_dir'], MUTED_DIR)
        self.assertEqual(item['agent_type'], 'codex')

    def test_expired_record_replaced_muted(self):
        """过期残档：视同已被清，新建静音档覆盖（旧 chat_id 丢弃，unmute 可解不打回）"""
        self.dir_store.mute_dir(MUTED_DIR)
        self.store.save('sess-query', 'oc_old', project_dir=MUTED_DIR)
        # 老化：updated_at 置零使记录过期（读侧视同不存在）
        with self.store._file_lock:
            data = self.store._load()
            data['sess-query']['updated_at'] = 0
            self.store._save(data)
        status, body = self._call('sess-query', MUTED_DIR)
        self.assertEqual(status, 200)
        self.assertTrue(body['muted'])
        # 档案真静音（非假静音），旧 chat_id 随新建覆盖丢弃
        self.assertTrue(self.store.is_session_muted('sess-query'))
        self.assertNotIn('chat_id', self.store.get_session('sess-query'))
        # 会话级 unmute 可解除，且不被查询路径打回
        self.store.unmute_session('sess-query')
        status, body = self._call('sess-query', MUTED_DIR)
        self.assertEqual(status, 200)
        self.assertFalse(body['muted'])

    def test_rename_keeps_source_mute_intent(self):
        """rename 合并：静音意图跟随源档，目标并发建档的 born-muted 清除"""
        # 模拟竞态：目标档被 set-meta 抢先 born-muted 建档，
        # 源档（用户操作侧）从未静音
        self.dir_store.mute_dir(MUTED_DIR)
        from handlers.callback import handle_set_session_meta
        with mock.patch('handlers.callback.check_global_auth_token',
                        return_value=True):
            handle_set_session_meta(
                {'session_id': 'sess-real', 'project_dir': MUTED_DIR}, {})
        self.assertTrue(self.store.is_session_muted('sess-real'))
        # 源档（IM 临时档，防御性 unmute 语义下无静音）迁移过来
        self.store.save('sess-tmp', 'oc_1', agent_type='codex')
        self.assertTrue(self.store.rename_session('sess-tmp', 'sess-real'))
        self.assertFalse(self.store.is_session_muted('sess-real'))
        # 源删除、目标保留且承接源数据（防记录丢失被误判为解除静音）
        self.assertIsNone(self.store.get_session('sess-tmp',
                                                 include_dissolved=True))
        item = self.store.get_session('sess-real')
        self.assertEqual(item.get('chat_id'), 'oc_1')
        self.assertEqual(item.get('agent_type'), 'codex')

    def test_open_dir_does_not_create_at_query_time(self):
        """记录不存在 + 未静音目录：查询时仍不建档（留给出站锚点）"""
        status, body = self._call('sess-query', OPEN_DIR)
        self.assertEqual(status, 200)
        self.assertFalse(body['muted'])
        self.assertIsNone(self.store.get_session('sess-query'))

    def test_born_muted_placeholder_not_reinherited(self):
        """set-meta 先建静音占位档：查询读到静音；用户解除后不被打回"""
        self.dir_store.mute_dir(MUTED_DIR)
        from handlers.callback import handle_set_session_meta
        with mock.patch('handlers.callback.check_global_auth_token',
                        return_value=True):
            handle_set_session_meta(
                {'session_id': 'sess-query', 'project_dir': MUTED_DIR},
                {})
        self.assertTrue(self.store.is_session_muted('sess-query'))
        # 已静音档的查询：直接读到静音（不进继承分支）
        status, body = self._call('sess-query', MUTED_DIR)
        self.assertEqual(status, 200)
        self.assertTrue(body['muted'])
        # 用户解除后：不被查询路径打回
        self.store.unmute_session('sess-query')
        status, body = self._call('sess-query', MUTED_DIR)
        self.assertEqual(status, 200)
        self.assertFalse(body['muted'])

    def test_resolve_returns_active_chat_id(self):
        """已有档带 chat_id：查询原样返回（非空 chat_id 契约）"""
        self.store.save('sess-q2', 'oc_alive')
        chat_id, muted = self.store.resolve_chat_id_or_create('sess-q2')
        self.assertEqual(chat_id, 'oc_alive')
        self.assertFalse(muted)

    def test_resolve_dissolved_returns_empty_chat_id(self):
        """dissolved 档：chat_id 视为无（对齐 get_active_chat_id 口径）"""
        self.store.save('sess-q2', 'oc_old')
        self.store.mark_dissolved('oc_old')
        chat_id, _ = self.store.resolve_chat_id_or_create('sess-q2')
        self.assertEqual(chat_id, '')

    def test_resolve_chat_id_or_create_tri_state(self):
        """resolve_chat_id_or_create 三态直测：静音目录建档 True / 已静音 True / 解除过 False"""
        self.dir_store.mute_dir(MUTED_DIR)
        # 不存在 + 静音目录：建档继承 True
        chat_id, muted = self.store.resolve_chat_id_or_create(
            'sess-q2', MUTED_DIR, 'codex')
        self.assertTrue(muted)
        self.assertEqual(chat_id, '')
        self.assertTrue(self.store.is_session_muted('sess-q2'))
        # 已静音：读出 True（幂等，不重复继承）
        _, muted = self.store.resolve_chat_id_or_create('sess-q2', MUTED_DIR)
        self.assertTrue(muted)
        # 解除过：False，不打回
        self.store.unmute_session('sess-q2')
        _, muted = self.store.resolve_chat_id_or_create('sess-q2', MUTED_DIR)
        self.assertFalse(muted)


if __name__ == '__main__':
    unittest.main()
