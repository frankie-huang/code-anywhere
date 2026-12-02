"""im_token 数据链测试

钉住「IM 会话凭据从 callback 到网关」这条链的行为：
    组装（build_binding_params 经 adapter.get_im_token 附带）
    → 提取（extract_binding_params，含类型守卫）
    → 内存流转（随注册请求到 setup_gateway 建轮询）
    → 不落盘（upsert 对 im_token 直接忽略）
    → 卡片脱敏（_card_safe_binding_params 剔除凭据，卡片 value 随消息
      明文下发，不可携带凭据）

飞书平台 get_im_token 默认返回空串，全链空转、零行为变化。
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from handlers.register import extract_binding_params  # noqa: E402
from handlers.feishu.authorization import _card_safe_binding_params  # noqa: E402


class TestBuildBindingParams(unittest.TestCase):
    """组装：凭据经 adapter 接口附带，飞书空转"""

    def test_feishu_omits_im_token(self):
        """飞书 get_im_token 返回空串 → binding_params 不带该键"""
        from services.auto_register import build_binding_params
        with mock.patch('platforms.get_im_adapter') as fa:
            fa.return_value.default_binding_params.return_value = {}
            fa.return_value.get_im_token.return_value = ''
            params = build_binding_params()
        self.assertNotIn('im_token', params)

    def test_platform_with_token_attaches_it(self):
        """平台返回凭据时随平台默认值之后并入"""
        from services.auto_register import build_binding_params
        with mock.patch('platforms.get_im_adapter') as fa:
            fa.return_value.default_binding_params.return_value = {'session_mode': 'group'}
            fa.return_value.get_im_token.return_value = 'BOT_TOKEN'
            params = build_binding_params()
        self.assertEqual(params['im_token'], 'BOT_TOKEN')
        self.assertEqual(params['session_mode'], 'group')


class TestExtractBindingParams(unittest.TestCase):
    """提取与类型守卫"""

    def test_extracts_token(self):
        self.assertEqual(
            extract_binding_params({'session_mode': 'group', 'im_token': 'T'})['im_token'], 'T')

    def test_missing_is_none(self):
        self.assertIsNone(extract_binding_params({'session_mode': 'group'})['im_token'])

    def test_non_string_rejected(self):
        """dict/list 等非字符串值视为未传，防脏数据进 HMAC 与落盘"""
        for bad in ({'a': 1}, ['x'], 123, True):
            params = extract_binding_params({'session_mode': 'group', 'im_token': bad})
            self.assertIsNone(params['im_token'], '值 %r 应被视为未传' % (bad,))


class TestBindingStoreUpsert(unittest.TestCase):
    """不落盘：upsert 对 im_token 直接忽略（凭据退役）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        from stores.binding_store import BindingStore
        self.store = BindingStore(os.path.join(self.tmp, 'binding.json'))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_upsert_never_persists_token(self):
        """upsert 带 im_token 也不落盘——凭据只随注册请求内存流转"""
        self.assertTrue(self.store.upsert(
            'owner1', 'http://cb/cb', 'tok1', '1.2.3.4',
            binding_params={'session_mode': 'group', 'im_token': 'BOT_A'}))
        self.assertNotIn('im_token', self.store.get('owner1'))
        # 其余 per-user 字段照常
        self.assertEqual(self.store.get('owner1').get('session_mode'),
                         'group')

    def test_feishu_binding_has_no_token(self):
        """飞书空转：不带 im_token 的 upsert 不产生该键"""
        self.assertTrue(self.store.upsert(
            'owner2', 'http://cb/cb', 'tok', '1.2.3.4',
            binding_params={'session_mode': 'message'}))
        self.assertNotIn('im_token', self.store.get('owner2'))


class TestCardSanitization(unittest.TestCase):
    """卡片脱敏：凭据不进授权卡片 value"""

    def test_token_stripped(self):
        safe = _card_safe_binding_params(
            {'session_mode': 'group', 'im_token': 'SECRET', 'group_allow_cowork': True})
        self.assertEqual(safe, {'session_mode': 'group', 'group_allow_cowork': True})

    def test_none_and_empty_params(self):
        self.assertEqual(_card_safe_binding_params(None), {})
        self.assertEqual(_card_safe_binding_params({}), {})


if __name__ == '__main__':
    unittest.main()
