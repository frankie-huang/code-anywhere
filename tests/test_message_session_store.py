"""MessageSessionStore 扩展测试（3.2a）

钉住四个面：飞书三参调用的落盘形状不变（零行为变化）；微信扩展字段
（request_id/type）与问卷题目读写、过期路径与消息锚点一致；过期天数
默认 30 天、由 initialize 传入覆盖；get 命中即续期、只改 created_at、
只读一次盘，续期失败不影响命中。
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from stores.message_session_store import MessageSessionStore  # noqa: E402

DAY = 86400
EXPIRE = MessageSessionStore._expire_seconds   # 类默认阈值（30 天）


def age(store, key, seconds):
    """把记录老化指定秒数"""
    with store._file_lock:
        data = store._load()
        data[key]['created_at'] = int(time.time()) - seconds
        store._save(data)


class TestSaveShapes(unittest.TestCase):
    """落盘形状：飞书不变 / 微信扩展"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_feishu_call_keeps_legacy_shape(self):
        """飞书三参调用 → 落盘仅 session/project/created_at（零行为变化）"""
        self.assertTrue(self.store.save('om_x', 'sess', '/p'))
        data = self.store._load()['om_x']
        self.assertEqual(sorted(data.keys()), ['created_at', 'project_dir', 'session_id'])

    def test_wechat_call_persists_optional_fields(self):
        """带 request_id/type → 非空才落盘（可选字段不产生空值键）"""
        self.assertTrue(self.store.save('own:7501', 'sess', '/p',
                                       request_id='req-1', record_type='permission'))
        data = self.store._load()['own:7501']
        self.assertEqual(data['request_id'], 'req-1')
        self.assertEqual(data['type'], 'permission')

    def test_empty_optional_fields_not_persisted(self):
        """可选参传空串 → 形状与飞书调用一致（不落空键）"""
        self.assertTrue(self.store.save('k', 'sess', '/p', request_id='', record_type=''))
        data = self.store._load()['k']
        self.assertNotIn('request_id', data)
        self.assertNotIn('type', data)


class TestQuestions(unittest.TestCase):
    """问卷题目读写与过期"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_questions_roundtrip(self):
        questions = [{'question': '选方案', 'options': [{'label': 'A'}]}]
        self.assertTrue(self.store.save_questions('own:questions:req-1', questions))
        self.assertEqual(self.store.get_questions('own:questions:req-1'), questions)

    def test_questions_missing_returns_none(self):
        self.assertIsNone(self.store.get_questions('own:questions:nobody'))

    def test_questions_record_carries_created_at(self):
        """题目记录必须含顶层 created_at——否则过期清理按 0 判过期"""
        self.store.save_questions('own:questions:req-1', [])
        data = self.store._load()['own:questions:req-1']
        self.assertIn('created_at', data)

    def test_questions_expired_removed_on_get(self):
        self.store.save_questions('own:questions:req-1', [])
        age(self.store, 'own:questions:req-1', EXPIRE + DAY)
        self.assertIsNone(self.store.get_questions('own:questions:req-1'))
        self.assertNotIn('own:questions:req-1', self.store._load())

    def test_get_questions_does_not_renew(self):
        """问卷题目不是消息锚点：读取只读不续期、不写盘"""
        self.store.save_questions('own:questions:req-1', [{'q': 1}])
        age(self.store, 'own:questions:req-1', 60)
        before = self.store._load()['own:questions:req-1']['created_at']
        with mock.patch.object(self.store, '_save') as save:
            self.assertEqual(self.store.get_questions('own:questions:req-1'), [{'q': 1}])
            save.assert_not_called()
        self.assertEqual(self.store._load()['own:questions:req-1']['created_at'], before)

    def test_anchor_and_questions_coexist(self):
        """锚点与题目同 store 互不干扰（D1：同存储同过期）"""
        self.store.save('own:7501', 'sess', '/p', request_id='req-1',
                       record_type='ask_question')
        self.store.save_questions('own:questions:req-1', [{'q': 1}])
        anchor = self.store.get('own:7501')
        self.assertEqual(anchor['request_id'], 'req-1')
        self.assertEqual(self.store.get_questions('own:questions:req-1'), [{'q': 1}])


class TestExpireConfig(unittest.TestCase):
    """过期天数：默认 30 天，由 initialize 传入覆盖"""

    def test_default_is_30_days(self):
        self.assertEqual(EXPIRE, 30 * DAY)

    def test_initialize_overrides_expire_seconds(self):
        """initialize(expire_seconds=...) 覆盖默认阈值，各入口都按新阈值判定：
        超过的记录过期（get / get_questions / cleanup_expired），未达的仍有效
        （2 天：超过 1 天的新阈值、远小于 30 天的类默认值）"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        # 隔离单例：退出上下文后 _instance 恢复原值
        with mock.patch.object(MessageSessionStore, '_instance', None):
            store = MessageSessionStore.initialize(tmp, expire_seconds=DAY)
            self.assertIs(store, MessageSessionStore.get_instance())
            self.assertEqual(store._expire_seconds, DAY)
            for key in ('om_stale', 'om_fresh', 'om_for_cleanup'):
                self.assertTrue(store.save(key, 'sess', '/p'))
            self.assertTrue(store.save_questions('own:questions:req-1', []))
            for key in ('om_stale', 'om_for_cleanup', 'own:questions:req-1'):
                age(store, key, 2 * DAY)
            self.assertIsNone(store.get('om_stale'))
            self.assertEqual(store.get('om_fresh')['session_id'], 'sess')
            self.assertIsNone(store.get_questions('own:questions:req-1'))
            self.assertEqual(store.cleanup_expired(), 1)
            self.assertEqual(sorted(store._load()), ['om_fresh'])


class TestAnchorExpiry(unittest.TestCase):
    """锚点过期后的定时清理（只清过期的，未过期的原样保留）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_cleanup_removes_expired_only(self):
        self.store.save('old', 'sess1', '/p')
        self.store.save('new', 'sess2', '/p')
        age(self.store, 'old', EXPIRE + DAY)
        removed = self.store.cleanup_expired()
        self.assertEqual(removed, 1)
        self.assertIsNone(self.store.get('old'))
        self.assertEqual(self.store.get('new')['session_id'], 'sess2')


class TestGet(unittest.TestCase):
    """get：命中即续期且只改 created_at，只读一次盘，续期失败不影响命中"""

    # 微信靠 type / request_id 区分审批与问卷，飞书靠 project_dir 定位目录
    FULL = {'session_id': 'sess', 'project_dir': '/p',
            'request_id': 'req-1', 'type': 'permission'}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = MessageSessionStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _raw(self, key):
        """直查物理记录（不经读侧过期过滤）"""
        with self.store._file_lock:
            return self.store._load().get(key)

    def _assert_full_mapping(self, item):
        """返回的映射字段完整：四个业务字段原值，外加 created_at"""
        self.assertEqual(set(item), set(self.FULL) | {'created_at'})
        self.assertEqual({k: item[k] for k in self.FULL}, self.FULL)

    def test_hit_renews_created_at(self):
        """命中返回映射，created_at 刷新为当前秒（固定非整数时钟精确比较：
        不留下界缺口，也钉住写入值取整）"""
        now = 1_700_000_000.75
        with mock.patch('time.time', return_value=now - DAY):
            self.assertTrue(self.store.save('om_root', 'sess', '/p'))
        with mock.patch('time.time', return_value=now):
            item = self.store.get('om_root')
        self.assertEqual(item, {'session_id': 'sess', 'project_dir': '/p',
                                'created_at': int(now)})
        # 落盘形状须是整数秒：字典相等比较接受 1700000000.0 == 1700000000
        self.assertIs(type(item['created_at']), int)

    def test_hit_keeps_other_fields(self):
        """只改 created_at：续期前后除该字段外记录完全一致（save 是整条
        替换，续期不能退化成 save——微信锚点的 request_id/type 会丢）"""
        self.store.save('own:7501', 'sess', '/p',
                        request_id='req-1', record_type='permission')
        age(self.store, 'own:7501', DAY)
        before = dict(self._raw('own:7501'))
        item = self.store.get('own:7501')
        after = dict(self._raw('own:7501'))
        # 微信消费的是返回值里的扩展字段，续期分支不能只回部分字段
        self.assertEqual(item['request_id'], 'req-1')
        self.assertEqual(item['type'], 'permission')
        self.assertNotEqual(after.pop('created_at'), before.pop('created_at'))
        self.assertEqual(after, before)

    def test_missing_returns_none(self):
        """条目不存在返回 None，不新增记录"""
        self.assertIsNone(self.store.get('om_nope'))
        self.assertNotIn('om_nope', self.store._load())

    def test_expired_returns_none_and_is_removed(self):
        """已过期记录视同不存在：返回 None 并删除，不复活"""
        self.store.save('om_root', 'sess', '/p')
        age(self.store, 'om_root', EXPIRE + DAY)
        self.assertIsNone(self.store.get('om_root'))
        self.assertIsNone(self._raw('om_root'))

    def test_at_exactly_expire_still_valid(self):
        """年龄恰好等于过期阈值时仍有效并续期（严格大于）"""
        now = 1_700_000_000.0
        with mock.patch('time.time', return_value=now - EXPIRE):
            self.store.save('om_root', 'sess', '/p')
        with mock.patch('time.time', return_value=now):
            self.assertEqual(self.store.get('om_root')['session_id'], 'sess')
        self.assertEqual(self._raw('om_root')['created_at'], int(now))

    def test_just_past_expire_is_dropped(self):
        """年龄刚超过阈值（EXPIRE, EXPIRE+1）即判过期、删除、不续期
        （判定若先取整会多出不到 1 秒的复活窗口）"""
        now = 1_700_000_000.25
        self.store.save('om_root', 'sess', '/p')
        with self.store._file_lock:
            data = self.store._load()
            data['om_root']['created_at'] = int(now) - EXPIRE
            self.store._save(data)
        with mock.patch('time.time', return_value=now):
            self.assertIsNone(self.store.get('om_root'))
        self.assertIsNone(self._raw('om_root'))

    def test_same_second_does_not_rewrite(self):
        """同秒去抖：created_at 等于当前秒时不重复落盘。同秒内两个不同时刻
        都验证——去抖须按取整后的秒比较，按原始浮点时间比较会在同秒的后续
        时刻重复落盘"""
        now = 1_700_000_000.0
        with mock.patch('time.time', return_value=now):
            self.store.save('om_root', 'sess', '/p')
        for moment in (now, now + 0.5):
            with mock.patch('time.time', return_value=moment), \
                    mock.patch.object(self.store, '_save') as save:
                item = self.store.get('om_root')
                self.assertEqual(item['created_at'], int(now))
                save.assert_not_called()

    def test_renews_within_one_load_under_lock(self):
        """查询与续期只读一次盘，写回发生在同一把锁内"""
        self.store.save('om_root', 'sess', '/p')
        age(self.store, 'om_root', 60)
        real_save = self.store._save
        lock_held_on_save = []

        def spy_save(data):
            lock_held_on_save.append(self.store._file_lock.locked())
            return real_save(data)

        with mock.patch.object(self.store, '_load', wraps=self.store._load) as load, \
                mock.patch.object(self.store, '_save', side_effect=spy_save):
            self.assertIsNotNone(self.store.get('om_root'))
        load.assert_called_once()
        self.assertEqual(lock_held_on_save, [True])

    def test_renew_write_failure_still_returns_mapping(self):
        """续期落盘返回失败：本次仍返回字段完整的映射（原到期时间继续生效），
        且确实走到了落盘"""
        self.store.save('own:7501', 'sess', '/p',
                        request_id='req-1', record_type='permission')
        age(self.store, 'own:7501', 60)
        with mock.patch.object(self.store, '_save', return_value=False) as save:
            item = self.store.get('own:7501')
            save.assert_called_once()
        self._assert_full_mapping(item)

    def test_renew_exception_still_returns_mapping(self):
        """续期落盘抛异常：本次仍返回字段完整的映射——续期只是尽力而为，
        不能把已命中的锚点变成查不到"""
        self.store.save('own:7501', 'sess', '/p',
                        request_id='req-1', record_type='permission')
        age(self.store, 'own:7501', 60)
        with mock.patch.object(self.store, '_save', side_effect=ValueError('boom')) as save:
            item = self.store.get('own:7501')
            save.assert_called_once()
        self._assert_full_mapping(item)

    def test_load_exception_returns_none(self):
        """读盘抛异常（如非 UTF-8 文件上抛的解码错误）：返回 None，不写盘"""
        bad_load = UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte')
        with mock.patch.object(self.store, '_load', side_effect=bad_load), \
                mock.patch.object(self.store, '_save') as save:
            self.assertIsNone(self.store.get('om_root'))
            save.assert_not_called()

    def test_unhashable_key_returns_none_without_logging_it(self):
        """不可哈希的 key（如网关把 JSON 对象当成 reply_to 传进来）：返回 None，
        错误日志只记异常、不展开该值——它可达请求体上限，而格式化发生在锁内"""
        bad_key = {'padding': 'x' * 100, 'nested': [1, 2, 3]}
        with self.assertLogs('stores.message_session_store', level='ERROR') as logs:
            self.assertIsNone(self.store.get(bad_key))
        self.assertEqual(len(logs.output), 1)
        self.assertIn('unhashable', logs.output[0])
        self.assertNotIn('padding', logs.output[0])

    def test_empty_or_corrupt_record_returns_none_untouched(self):
        """记录值为空或不是字典（仅可能来自损坏的存储文件）：视同不存在——
        不续期、不写盘、不抛异常（空字典不能被补上 created_at「复活」）"""
        corrupt = {'om_empty_dict': {}, 'om_empty_list': [], 'om_empty_str': '',
                   'om_zero': 0, 'om_list': [1]}
        with self.store._file_lock:
            data = self.store._load()
            data.update(corrupt)
            self.store._save(data)
        with mock.patch.object(self.store, '_save') as save, \
                self.assertLogs('stores.message_session_store', level='ERROR') as logs:
            for key in corrupt:
                self.assertIsNone(self.store.get(key), key)
            save.assert_not_called()
        # 空值在取字段之前就返回；只有非空列表会走到取字段才抛、被吞成 None
        self.assertEqual(len(logs.output), 1)
        with self.store._file_lock:
            after = self.store._load()
        self.assertEqual({k: after[k] for k in corrupt}, corrupt)


if __name__ == '__main__':
    unittest.main()
