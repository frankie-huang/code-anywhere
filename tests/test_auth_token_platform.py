"""auth_token 按平台分文件测试

钉住单机多平台切换的 token 隔离（此前单值文件被两平台互相覆盖，
切回的平台带着别人的 token 撞换绑门）：
- 文件名 auth_token_<platform>，两平台各存各的互不覆盖
- _migrate_legacy_file（_post_init 内）：存量 auth_token.json 按当前
  平台改名后缓存生效；目标已存在时不覆盖；无存量时 no-op（分文件与
  微信支持同版本引入，存量必属飞书时代，无归属歧义）
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from stores.auth_token_store import AuthTokenStore  # noqa: E402


class _TempRuntime:
    """临时 runtime 目录 + IM_PLATFORM 控制"""

    def __init__(self, platform):
        self.dir = tempfile.mkdtemp()
        self._patcher = mock.patch('config.get_config',
                                   mock.MagicMock(return_value=platform))

    def __enter__(self):
        self._patcher.start()
        return self.dir

    def __exit__(self, *args):
        self._patcher.stop()
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)
        AuthTokenStore._instance = None   # 单例复位，隔离用例

    def path(self, name):
        return os.path.join(self.dir, name)


class TestPlatformIsolation(unittest.TestCase):

    def test_two_platforms_keep_separate_files(self):
        """两平台各存各的：切换后互不覆盖，回读仍是自己的 token"""
        with _TempRuntime('feishu') as d:
            AuthTokenStore.initialize(d).save('u1', 'feishu-tok')
        with _TempRuntime('wechat') as d:
            AuthTokenStore.initialize(d).save('w1', 'wechat-tok')
            self.assertEqual(
                AuthTokenStore.get_instance().get(), 'wechat-tok')
            self.assertTrue(os.path.exists(os.path.join(d, 'auth_token_wechat.json')))
            self.assertFalse(os.path.exists(os.path.join(d, 'auth_token.json')))
        # 同一 runtime 目录下两平台文件并存、各自内容互不覆盖
        import json
        with _TempRuntime('feishu') as d:
            store = AuthTokenStore.initialize(d)
            store.save('u1', 'feishu-tok')
            with mock.patch('config.get_config',
                            mock.MagicMock(return_value='wechat')):
                AuthTokenStore._instance = None
                store2 = AuthTokenStore.initialize(d)
                store2.save('w1', 'wechat-tok')
            self.assertEqual(json.load(
                open(os.path.join(d, 'auth_token_feishu.json')))['auth_token'],
                'feishu-tok')
            self.assertEqual(json.load(
                open(os.path.join(d, 'auth_token_wechat.json')))['auth_token'],
                'wechat-tok')

    def test_save_and_get_roundtrip(self):
        """同平台内 save/get 往返"""
        with _TempRuntime('feishu') as d:
            store = AuthTokenStore.initialize(d)
            self.assertTrue(store.save('u1', 'tok-1', 'ou_bot'))
            self.assertEqual(store.get(), 'tok-1')


class TestLegacyMigration(unittest.TestCase):

    def test_migrates_to_platform_file_on_init(self):
        """存量 auth_token.json 在 initialize 内改名，缓存直接生效"""
        with _TempRuntime('wechat') as d:
            import json
            legacy = os.path.join(d, 'auth_token.json')
            with open(legacy, 'w') as f:
                json.dump({'owner_id': 'w1@im.wechat',
                           'auth_token': 'legacy-tok'}, f)
            store = AuthTokenStore.initialize(d)
            self.assertEqual(store.get(), 'legacy-tok')
            self.assertFalse(os.path.exists(legacy))
            self.assertTrue(os.path.exists(
                os.path.join(d, 'auth_token_wechat.json')))

    def test_keeps_legacy_when_target_exists(self):
        """平台文件已存在（新体系下注册过）：不覆盖，仅保留旧文件"""
        with _TempRuntime('feishu') as d:
            import json
            with open(os.path.join(d, 'auth_token.json'), 'w') as f:
                json.dump({'owner_id': 'u1', 'auth_token': 'legacy'}, f)
            with open(os.path.join(d, 'auth_token_feishu.json'), 'w') as f:
                json.dump({'owner_id': 'u1', 'auth_token': 'new-tok'}, f)
            store = AuthTokenStore.initialize(d)   # 迁移在 initialize 内被跳过
            self.assertEqual(store.get(), 'new-tok')   # 缓存不被旧值污染
            self.assertTrue(os.path.exists(os.path.join(d, 'auth_token.json')))


    def test_delete_skips_when_owner_mismatch(self):
        """delete 防御：文件记录的 owner 与参数不符时不清（分文件体系下
        防止误伤另一平台的 token 文件）"""
        with _TempRuntime('feishu') as d:
            store = AuthTokenStore.initialize(d)
            store.save('u_right', 'tok')
            self.assertFalse(store.delete('u_wrong'))
            self.assertEqual(store.get(), 'tok')   # 未被清
            self.assertTrue(store.delete('u_right'))
            self.assertEqual(store.get(), '')

    def test_noop_without_legacy(self):
        """无存量文件：initialize 正常，无迁移副作用"""
        with _TempRuntime('feishu') as d:
            store = AuthTokenStore.initialize(d)
            self.assertEqual(store.get(), '')
            self.assertFalse(os.path.exists(
                os.path.join(d, 'auth_token_feishu.json')))


if __name__ == '__main__':
    unittest.main()
