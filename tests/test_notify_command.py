"""parse_notify_args 命令解析测试"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from services.command_core import parse_notify_args  # noqa: E402


class TestParseNotifyArgs(unittest.TestCase):

    # === query ===

    def test_empty(self):
        self.assertEqual(parse_notify_args(''), ('query',))

    def test_status(self):
        self.assertEqual(parse_notify_args('status'), ('query',))

    def test_hook_switches(self):
        for name in ('prompt', 'permission', 'stop'):
            for value in ('on', 'off'):
                self.assertEqual(parse_notify_args(name + ' ' + value),
                                 ('set_hook', name, value == 'on'))
        # delay 语义仅 permission 有：prompt/stop 挂 delay 须拒绝
        for args in ('stop', 'permission default', 'prompt off extra', 'other on',
                     'prompt delay 30', 'stop delay 30'):
            with self.assertRaises(ValueError):
                parse_notify_args(args)

    # === at: set ===

    def test_at_off(self):
        self.assertEqual(parse_notify_args('at off'), ('set_at', 'off'))

    def test_at_self(self):
        self.assertEqual(parse_notify_args('at self'), ('set_at', 'self'))

    def test_at_all(self):
        self.assertEqual(parse_notify_args('at all'), ('set_at', 'all'))

    def test_at_user_id(self):
        self.assertEqual(parse_notify_args('at ou_xxx123'), ('set_at', 'ou_xxx123'))

    # === at: set_at_time ===

    def test_at_time_range(self):
        self.assertEqual(parse_notify_args('at 08:00-22:00'),
                         ('set_at_time', '08:00', '22:00'))

    def test_at_time_range_cross_midnight(self):
        self.assertEqual(parse_notify_args('at 22:00-08:00'),
                         ('set_at_time', '22:00', '08:00'))

    def test_at_time_range_full_day(self):
        self.assertEqual(parse_notify_args('at 00:00-24:00'),
                         ('set_at_time', '00:00', '24:00'))

    # === at: clear_at_time ===

    def test_at_always(self):
        self.assertEqual(parse_notify_args('at always'), ('clear_at_time',))

    # === permission delay: set_permission_delay ===

    def test_delay_zero(self):
        self.assertEqual(parse_notify_args('permission delay 0'),
                         ('set_permission_delay', 0))

    def test_delay_positive(self):
        self.assertEqual(parse_notify_args('permission delay 30'),
                         ('set_permission_delay', 30))

    # === permission delay: clear_permission_delay ===

    def test_delay_default(self):
        self.assertEqual(parse_notify_args('permission delay default'),
                         ('clear_permission_delay',))

    # === 错误类 ===

    def test_unknown_subcommand_raises(self):
        with self.assertRaises(ValueError):
            parse_notify_args('mute off')

    def test_at_no_arg_raises(self):
        """at 无参数应报错，不再当 query"""
        with self.assertRaises(ValueError):
            parse_notify_args('at')

    def test_at_too_many_args_raises(self):
        with self.assertRaises(ValueError):
            parse_notify_args('at off extra')

    def test_invalid_time_range_raises(self):
        with self.assertRaises(ValueError):
            parse_notify_args('at 99:99-99:99')

    def test_invalid_time_range_hour_raises(self):
        with self.assertRaises(ValueError):
            parse_notify_args('at 25:00-08:00')

    def test_delay_no_arg_raises(self):
        with self.assertRaises(ValueError):
            parse_notify_args('permission delay')

    def test_delay_negative_raises(self):
        with self.assertRaises(ValueError):
            parse_notify_args('permission delay -1')

    def test_delay_non_numeric_raises(self):
        with self.assertRaises(ValueError):
            parse_notify_args('permission delay abc')

    def test_delay_too_many_args_raises(self):
        with self.assertRaises(ValueError):
            parse_notify_args('permission delay 30 extra')

    def test_legacy_delay_syntax_removed(self):
        """旧 /notify delay 独立子命令已移除，须带 permission 前缀"""
        for args in ('delay 30', 'delay default', 'delay'):
            with self.assertRaises(ValueError):
                parse_notify_args(args)


class TestParseTemplateArgs(unittest.TestCase):
    """/notify template 子命令解析（档位名称校验 + default 清除）"""

    def test_template_simple(self):
        self.assertEqual(parse_notify_args('template simple'),
                         ('set_template', 'simple'))

    def test_template_full(self):
        self.assertEqual(parse_notify_args('template full'),
                         ('set_template', 'full'))

    def test_template_default_clears(self):
        self.assertEqual(parse_notify_args('template default'),
                         ('clear_template',))

    def test_template_custom_name_accepted(self):
        """自定义档位名通过（同名模板目录即档位）"""
        self.assertEqual(parse_notify_args('template my-style'),
                         ('set_template', 'my-style'))

    def test_template_invalid_raises(self):
        """路径穿越与非法字符拒绝（档位名即目录名；正则 $ 会匹配
        末尾换行前——'default\n' 曾绕过解析层，须 \Z 全匹配）"""
        for bad in ('fancy!', '../etc', 'a/b', 'a b', '.'):
            with self.assertRaises(ValueError):
                parse_notify_args('template %s' % bad)
        # 末尾换行须引号包裹才能作为 token 到达校验（裸换行被 shlex
        # 当空白吃掉）——正则 $ 曾匹配换行前导致 'default\n' 绕过
        with self.assertRaises(ValueError):
            parse_notify_args('template "default\n"')

    def test_template_missing_raises(self):
        with self.assertRaises(ValueError):
            parse_notify_args('template')


class TestTemplateVariantStore(unittest.TestCase):
    """NotifyConfigStore 的 template 档位读写（merge 保留其他字段）"""

    def setUp(self):
        import tempfile
        from stores.notify_config_store import NotifyConfigStore
        self._tmpdir = tempfile.mkdtemp()
        self._old = NotifyConfigStore._instance
        NotifyConfigStore._instance = None
        NotifyConfigStore.initialize(self._tmpdir)
        self.store = NotifyConfigStore.get_instance()

    def tearDown(self):
        import shutil
        from stores.notify_config_store import NotifyConfigStore
        NotifyConfigStore._instance = self._old
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_set_and_clear(self):
        self.store.set_at_user('all')
        self.assertTrue(self.store.set_template_variant('simple'))
        self.assertEqual(self.store.get_config()['template'], 'simple')
        self.assertEqual(self.store.get_config()['at_user'], 'all')  # merge 保留
        self.assertFalse(self.store.set_template_variant('fancy!'))   # 非法档位拒绝
        self.assertFalse(self.store.set_template_variant('default'))  # 保留名拒绝
        self.assertTrue(self.store.set_template_variant('my-style'))     # 自定义名通过
        self.assertTrue(self.store.clear_template_variant())
        self.assertNotIn('template', self.store.get_config())
        self.assertEqual(self.store.get_config()['at_user'], 'all')


class TestNotifyConfigTemplateEndpoint(unittest.TestCase):
    """/cb/notify/config 的 set/clear_template 真实端点行为"""

    def setUp(self):
        import tempfile
        from stores.notify_config_store import NotifyConfigStore
        self._tmpdir = tempfile.mkdtemp()
        self._old = NotifyConfigStore._instance
        NotifyConfigStore._instance = None
        NotifyConfigStore.initialize(self._tmpdir)
        self.store = NotifyConfigStore.get_instance()

    def tearDown(self):
        import shutil
        from stores.notify_config_store import NotifyConfigStore
        NotifyConfigStore._instance = self._old
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _call(self, data):
        from handlers.callback import handle_notify_config
        with mock.patch('handlers.callback.check_global_auth_token',
                        return_value=True):
            return handle_notify_config(data, {})

    def test_hook_endpoint(self):
        payload = {'action': 'set_hook', 'hook': 'stop', 'enabled': False}
        status, result = self._call(payload)
        self.assertEqual(status, 200)
        self.assertIs(result['config']['hook_stop_enabled'], False)
        for invalid in (dict(hook=[]), dict(hook='invalid'), dict(enabled=1),
                        dict(enabled='false'), dict(enabled=None)):
            status, _ = self._call(dict(payload, **invalid))
            self.assertEqual(status, 400)

    def test_set_custom_name(self):
        status, body = self._call({'action': 'set_template',
                                   'template': 'my-style'})
        self.assertEqual(status, 200)
        self.assertEqual(self.store.get_config()['template'], 'my-style')

    def test_rejects_reserved_default_without_overwriting(self):
        """保留名 default 拒绝，且不改动既有档位"""
        self.store.set_template_variant('simple')
        status, body = self._call({'action': 'set_template',
                                   'template': 'default'})
        self.assertEqual(status, 400)
        self.assertEqual(self.store.get_config()['template'], 'simple')

    def test_rejects_non_string_values(self):
        """null/bool/int 不得被 str() 转成合法名（'None'/'True'/'123'）"""
        for bad in (None, True, 123):
            status, body = self._call({'action': 'set_template',
                                       'template': bad})
            self.assertEqual(status, 400, 'value=%r' % (bad,))
            self.assertNotIn('template', self.store.get_config())

    def test_clear_restores_default(self):
        self.store.set_template_variant('my-style')
        status, body = self._call({'action': 'clear_template'})
        self.assertEqual(status, 200)
        self.assertNotIn('template', self.store.get_config())


if __name__ == '__main__':
    unittest.main()
