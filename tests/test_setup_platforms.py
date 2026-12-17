"""setup_platform 平台配置测试（PlatformConfigurator 抽取的回归安全网）

钉住飞书 configurator 的行为契约（策略化是等价搬移，这些用例
防止搬移引入行为漂移）：
- 连接段：部署模式分流 / 单机切换清 GATEWAY_URL 两键 / 分离切换清
  凭证三键 / FEISHU_SEND_MODE 无条件写入
- 身份段：deploy_idx 消费（单机 owner 可选、分离必填）与 user_id 格式校验
- finalize 契约：默认实现 no-op（失败路径由 sys.exit 终止向导）
- 微信（WeChatConfigurator）：扫码登录写 owner 与 token 落盘时机（确认
  写入前不落盘）/ 已有登录保留跳过扫码 / 重扫切账号只覆盖 token 文件
  不碰 binding 与 auth_token（凭据源单一化，旧 owner 记录允许残留）/
  扫码失败退出不写 env / runtime 目录固定项目根（与 shell 侧一致）
"""

import contextlib
import io
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'src', 'setup'))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

import setup_common  # noqa: E402
import setup_env  # noqa: E402
import setup_platform  # noqa: E402


class _CfgDeps:
    """configurator 的依赖替身（env/deps 各一个 MagicMock——
    configurator 持数据不持宿主，替身即依赖本身）"""

    def __init__(self):
        self.env = mock.MagicMock()
        self.deps = mock.MagicMock()
        self.deps.check_lark_oapi.return_value = True

    def feishu_cfg(self):
        return setup_platform.FeishuConfigurator(self.env, self.deps, '.')

    def wechat_cfg(self):
        return setup_platform.WeChatConfigurator(self.env, self.deps, '.')


class TestFeishuConnection(unittest.TestCase):

    def setUp(self):
        self.deps_stub = _CfgDeps()

    def _run(self, select_returns, env_get=None, has_lark_oapi=True):
        """驱动连接段：env_get 映射键值（缺省空串），返回 env.set 调用"""
        env_get = env_get or {}
        env = self.deps_stub.env
        env.get.side_effect = lambda k, d=None: env_get.get(k, d or '')
        # 网关读取走 EnvManager.get_gateway_url 的两键兼容语义（真实实现）
        env.get_gateway_url.side_effect = \
            lambda: (env_get.get('GATEWAY_URL', '')
                     or env_get.get('FEISHU_GATEWAY_URL', ''))
        cfg = self.deps_stub.feishu_cfg()
        cfg.has_lark_oapi = has_lark_oapi
        with mock.patch.object(setup_common.TerminalUI, 'print_section'), \
             mock.patch.object(setup_common.TerminalUI, 'select_option',
                               side_effect=select_returns), \
             mock.patch.object(setup_common.TerminalUI, 'input_or_keep',
                               return_value='INPUT'), \
             mock.patch.object(setup_common.TerminalUI, 'select_action_or_exit'), \
             mock.patch.object(setup_common.TerminalUI, 'print_section'), \
             mock.patch.object(setup_common.TerminalUI, 'print_info'), \
             mock.patch.object(setup_common.TerminalUI, 'print_success'):
            cfg.configure_connection()
        return env.set.call_args_list

    def test_send_mode_always_openapi(self):
        """FEISHU_SEND_MODE=openapi 无条件写入（config 派生网关地址的前提）"""
        calls = self._run([0], env_get={})
        self.assertIn(mock.call('FEISHU_SEND_MODE', 'openapi'), calls)

    def test_standalone_with_stale_gateway_clears_both_keys(self):
        """选单机且已有分离配置：确认后清 GATEWAY_URL 与旧键 FEISHU_GATEWAY_URL"""
        env_get = {'GATEWAY_URL': 'http://gw', 'FEISHU_GATEWAY_URL': 'http://old'}
        calls = self._run([0], env_get=env_get)
        self.assertIn(mock.call('GATEWAY_URL', ''), calls)
        self.assertIn(mock.call('FEISHU_GATEWAY_URL', ''), calls)

    def test_separate_with_stale_credentials_clears_three_keys(self):
        """选分离且已有单机凭证：确认后清 APP_ID/APP_SECRET/VERIFICATION_TOKEN"""
        env_get = {'FEISHU_APP_ID': 'cli_x', 'FEISHU_APP_SECRET': 's'}
        calls = self._run([1], env_get=env_get)
        self.assertIn(mock.call('FEISHU_APP_ID', ''), calls)
        self.assertIn(mock.call('FEISHU_APP_SECRET', ''), calls)
        self.assertIn(mock.call('FEISHU_VERIFICATION_TOKEN', ''), calls)
        self.assertIn(mock.call('GATEWAY_URL', 'INPUT'), calls)   # 分离必填网关

    def test_standalone_writes_credentials(self):
        """选单机：写 APP_ID/APP_SECRET；有 SDK 时不问 VERIFICATION_TOKEN"""
        calls = self._run([0], env_get={})
        self.assertIn(mock.call('FEISHU_APP_ID', 'INPUT'), calls)
        self.assertIn(mock.call('FEISHU_APP_SECRET', 'INPUT'), calls)
        keys = [c[0][0] for c in calls]
        self.assertNotIn('FEISHU_VERIFICATION_TOKEN', keys)

    def test_standalone_without_sdk_asks_verification_token(self):
        """单机 + 无 lark-oapi（HTTP 回调模式）：额外写 VERIFICATION_TOKEN"""
        calls = self._run([0], env_get={}, has_lark_oapi=False)
        self.assertIn(mock.call('FEISHU_VERIFICATION_TOKEN', 'INPUT'), calls)


class TestFeishuOwnerIdentity(unittest.TestCase):

    def setUp(self):
        self.deps_stub = _CfgDeps()

    def _run(self, required, owner_value='u_frank'):
        with mock.patch.object(setup_common.TerminalUI, 'print_section'), \
             mock.patch.object(setup_common.TerminalUI, 'print_info'), \
             mock.patch.object(setup_common.TerminalUI, 'input_or_keep',
                               return_value=owner_value) as iok:
            cfg = self.deps_stub.feishu_cfg()
            cfg.deploy_idx = 1 if required else 0
            cfg.configure_identity()
        return iok

    def test_standalone_owner_optional(self):
        """单机（纯网关可行）：owner 非必填"""
        iok = self._run(required=False)
        self.assertFalse(iok.call_args[1].get('required', False))

    def test_separate_owner_required(self):
        """分离部署：owner 必填"""
        iok = self._run(required=True)
        self.assertTrue(iok.call_args[1].get('required'))

    def test_owner_id_format_validated(self):
        """open_id（ou_ 前缀）被校验拒绝——须 user_id 格式"""
        with mock.patch.object(setup_common.TerminalUI, 'print_section'), \
             mock.patch.object(setup_common.TerminalUI, 'input_or_keep') as iok:
            self.deps_stub.feishu_cfg().configure_identity()
        validate = iok.call_args[1].get('validate')
        self.assertTrue(callable(validate))
        self.assertIsNotNone(validate('ou_xxx'))   # 拒绝
        self.assertIsNone(validate('u_frank'))      # 通过


class TestFinalizeContract(unittest.TestCase):
    """finalize 钩子：无副作用/未扫码时 no-op，不落盘不抛异常
    （失败路径由 sys.exit 终止向导，无返回值拦截机制）"""

    def test_feishu_finalize_noop(self):
        """飞书无持久副作用：继承的默认 finalize 是 no-op"""
        deps = _CfgDeps()
        self.assertIsNone(deps.feishu_cfg().finalize())

    def test_wechat_noop_finalize(self):
        """微信未扫码：finalize no-op 不落盘"""
        deps = _CfgDeps()
        self.assertIsNone(deps.wechat_cfg().finalize())


class TestWeChatLogin(unittest.TestCase):
    """微信扫码登录（configure_connection 的登录部分 + finalize 落盘）"""

    def setUp(self):
        self.deps_stub = _CfgDeps()

    def _run_login(self, login_returns, existing=None, keep=1):
        """驱动微信连接段，返回 fake_store。

        env.get/get_gateway_url 返回空串——MagicMock 真值会被误当
        已配置值（后者会让用例错走清残留网关的确认分支）"""
        self.deps_stub.env.get.side_effect = lambda k, d=None: ''
        self.deps_stub.env.get_gateway_url.return_value = ''
        fake_store = mock.MagicMock()
        with mock.patch('platforms.wechat_login.login',
                        return_value=login_returns), \
             mock.patch.object(setup_common.TerminalUI, 'print_section'), \
             mock.patch('stores.wechat_token_store.WeChatTokenStore.initialize',
                        return_value=fake_store), \
             mock.patch.object(setup_platform.WeChatConfigurator,
                               '_read_token_record',
                               return_value=existing), \
             mock.patch.object(setup_common.TerminalUI, 'select_option',
                               side_effect=[0, keep]), \
             mock.patch.object(setup_common.TerminalUI, 'input_or_keep',
                               return_value=''), \
             mock.patch.object(setup_common.TerminalUI, 'select_action_or_exit'), \
             mock.patch.object(setup_common.TerminalUI, 'print_info'), \
             mock.patch.object(setup_common.TerminalUI, 'print_success'), \
             mock.patch.object(setup_common.TerminalUI, 'print_error'):
            self.cfg = self.deps_stub.wechat_cfg()
            self.cfg.configure_connection()
        return fake_store

    def _finalize(self, fake_store, fake_binding=None, fake_auth=None):
        self._error_texts = []
        with mock.patch('platforms.wechat_login.login'), \
             mock.patch('stores.wechat_token_store.WeChatTokenStore.initialize',
                        return_value=fake_store), \
             mock.patch('stores.binding_store.BindingStore.initialize',
                        return_value=fake_binding), \
             mock.patch('stores.auth_token_store.AuthTokenStore.initialize',
                        return_value=fake_auth), \
             mock.patch.object(setup_common.TerminalUI, 'print_info'), \
             mock.patch.object(setup_common.TerminalUI, 'print_error',
                               side_effect=self._error_texts.append), \
             mock.patch.object(setup_common.TerminalUI, 'print_warning'):
            return self.cfg.finalize()

    def test_separate_deploy_writes_gateway_url(self):
        """分离部署：输入网关地址写入 GATEWAY_URL，旧键同步清理"""
        env = self.deps_stub.env
        env.get.side_effect = lambda k, d=None: ''
        env.get_gateway_url.side_effect = lambda: ''
        with mock.patch('platforms.wechat_login.login',
                        return_value=('t', 'o')), \
             mock.patch.object(setup_platform.WeChatConfigurator,
                               '_read_token_record', return_value=None), \
             mock.patch.object(setup_common.TerminalUI, 'print_section'), \
             mock.patch.object(setup_common.TerminalUI, 'select_option',
                               return_value=1), \
             mock.patch.object(setup_common.TerminalUI, 'input_or_keep',
                               return_value='ws://gw:8080'), \
             mock.patch.object(setup_common.TerminalUI, 'select_action_or_exit'), \
             mock.patch.object(setup_common.TerminalUI, 'print_info'), \
             mock.patch.object(setup_common.TerminalUI, 'print_success'):
            self.deps_stub.wechat_cfg().configure_connection()
        calls = env.set.call_args_list
        self.assertIn(mock.call('GATEWAY_URL', 'ws://gw:8080'), calls)
        self.assertTrue(any(c == mock.call('FEISHU_SEND_MODE', 'openapi')
                            for c in calls))

    def test_separate_deploy_keeps_url_and_clears_legacy_key(self):
        """保持分离（已有 GATEWAY_URL）：默认选分离、保留地址输入，
        旧键 FEISHU_GATEWAY_URL 有值时清空"""
        env_get = {'GATEWAY_URL': 'ws://old-gw', 'FEISHU_GATEWAY_URL': 'http://legacy'}
        env = self.deps_stub.env
        env.get.side_effect = lambda k, d=None: env_get.get(k, d or '')
        env.get_gateway_url.side_effect = \
            lambda: (env_get.get('GATEWAY_URL', '')
                     or env_get.get('FEISHU_GATEWAY_URL', ''))
        with mock.patch('platforms.wechat_login.login',
                        return_value=('t', 'o')), \
             mock.patch.object(setup_platform.WeChatConfigurator,
                               '_read_token_record', return_value=None), \
             mock.patch.object(setup_common.TerminalUI, 'print_section'), \
             mock.patch.object(setup_common.TerminalUI, 'select_option',
                               return_value=1) as sel, \
             mock.patch.object(setup_common.TerminalUI, 'input_or_keep',
                               return_value='ws://new-gw') as iok, \
             mock.patch.object(setup_common.TerminalUI, 'select_action_or_exit'), \
             mock.patch.object(setup_common.TerminalUI, 'print_info'), \
             mock.patch.object(setup_common.TerminalUI, 'print_success'):
            self.deps_stub.wechat_cfg().configure_connection()
        self.assertEqual(sel.call_args[1].get('default'), 1)   # 默认分离
        self.assertEqual(iok.call_args[1].get('existing'), 'ws://old-gw')
        self.assertTrue(iok.call_args[1].get('required'))
        calls = env.set.call_args_list
        self.assertIn(mock.call('GATEWAY_URL', 'ws://new-gw'), calls)
        self.assertIn(mock.call('FEISHU_GATEWAY_URL', ''), calls)

    def test_separate_deploy_validates_url_scheme(self):
        """分离部署：网关地址必须 http(s)/ws(s) 开头（validate 传递）"""
        env = self.deps_stub.env
        env.get.side_effect = lambda k, d=None: ''
        env.get_gateway_url.side_effect = lambda: ''
        with mock.patch('platforms.wechat_login.login',
                        return_value=('t', 'o')), \
             mock.patch.object(setup_platform.WeChatConfigurator,
                               '_read_token_record', return_value=None), \
             mock.patch.object(setup_common.TerminalUI, 'print_section'), \
             mock.patch.object(setup_common.TerminalUI, 'select_option',
                               return_value=1), \
             mock.patch.object(setup_common.TerminalUI, 'input_or_keep',
                               return_value='ws://gw') as iok, \
             mock.patch.object(setup_common.TerminalUI, 'select_action_or_exit'), \
             mock.patch.object(setup_common.TerminalUI, 'print_info'), \
             mock.patch.object(setup_common.TerminalUI, 'print_success'):
            self.deps_stub.wechat_cfg().configure_connection()
        validate = iok.call_args[1].get('validate')
        self.assertTrue(callable(validate))
        self.assertIsNone(validate('ws://gw'))          # 合法
        self.assertIsNotNone(validate('ftp://gw'))      # 非法协议
        self.assertIsNotNone(validate('ws://gw x'))    # 含空格

    def test_stale_gateway_cleared_on_connection(self):
        """已有分离配置：确认后清 GATEWAY_URL 两键（对齐飞书同构契约）"""
        env_get = {'GATEWAY_URL': 'http://gw', 'FEISHU_GATEWAY_URL': 'http://old'}
        env = self.deps_stub.env
        env.get.side_effect = lambda k, d=None: env_get.get(k, d or '')
        env.get_gateway_url.side_effect = \
            lambda: (env_get.get('GATEWAY_URL', '')
                     or env_get.get('FEISHU_GATEWAY_URL', ''))
        with mock.patch('platforms.wechat_login.login',
                        return_value=('tok-1', 'owner-1')), \
             mock.patch('stores.wechat_token_store.WeChatTokenStore.initialize'), \
             mock.patch.object(setup_platform.WeChatConfigurator,
                               '_read_token_record', return_value=None), \
             mock.patch.object(setup_common.TerminalUI, 'select_option',
                               return_value=0), \
             mock.patch.object(setup_common.TerminalUI, 'input_or_keep',
                               return_value=''), \
             mock.patch.object(setup_common.TerminalUI, 'print_section'), \
             mock.patch.object(setup_common.TerminalUI, 'select_action_or_exit'), \
             mock.patch.object(setup_common.TerminalUI, 'print_info'), \
             mock.patch.object(setup_common.TerminalUI, 'print_success'):
            self.deps_stub.wechat_cfg().configure_connection()
        calls = env.set.call_args_list
        self.assertIn(mock.call('GATEWAY_URL', ''), calls)
        self.assertIn(mock.call('FEISHU_GATEWAY_URL', ''), calls)

    def test_read_token_record_tolerates_read_errors(self):
        """token 文件读取异常（含非 UTF-8 编码错误）按无登录处理——
        向导引导重扫，不崩（store 不做此容错，见 _read_token_record）"""
        cfg = self.deps_stub.wechat_cfg()
        with mock.patch('setup_platform.atomic_load_json',
                        side_effect=UnicodeDecodeError(
                            'utf-8', b'', 0, 1, 'bad')):
            self.assertIsNone(cfg._read_token_record())

    def test_fresh_login_defers_write_to_finalize(self):
        """首次登录：确认写入前不落盘，finalize 后 token 落盘 + env 写 owner"""
        fake_store = self._run_login(('tok-1', 'owner-1'))
        fake_store.save.assert_not_called()   # 取消可全身而退
        self._finalize(fake_store)
        fake_store.save.assert_called_once_with('tok-1', 'owner-1')
        self.assertTrue(any(c == mock.call('WECHAT_OWNER_ID', 'owner-1')
                            for c in self.deps_stub.env.set.call_args_list))

    def test_keep_existing_skips_login(self):
        """已有登录选保留：跳过扫码，env 写已有 owner，finalize 不落盘"""
        fake_store = self._run_login(('tok-x', 'owner-x'),
                                     existing=('tok-old', 'owner-old'), keep=0)
        fake_store.save.assert_not_called()
        self._finalize(fake_store)
        fake_store.save.assert_not_called()
        self.assertTrue(any(c == mock.call('WECHAT_OWNER_ID', 'owner-old')
                            for c in self.deps_stub.env.set.call_args_list))

    def test_rescan_overwrites_without_cleanup(self):
        """重扫切账号：finalize 只覆盖 token 文件——凭据源单一化后
        旧 owner 的 binding/auth_token 允许残留，向导不做清理"""
        fake_store = self._run_login(('tok-new', 'owner-new'),
                                     existing=('tok-old', 'owner-old'), keep=1)
        fake_binding, fake_auth = mock.MagicMock(), mock.MagicMock()
        self._finalize(fake_store, fake_binding, fake_auth)
        fake_store.save.assert_called_once_with('tok-new', 'owner-new')
        fake_binding.delete.assert_not_called()
        fake_auth.delete.assert_not_called()

    def test_initialize_oserror_reports_env_written(self):
        """runtime 目录创建异常（权限）：同错误文案路径，不裸栈退出"""
        self._run_login(('tok-new', 'owner-new'), existing=None, keep=1)
        errs = []
        with mock.patch('stores.wechat_token_store.WeChatTokenStore.initialize',
                        side_effect=PermissionError('denied')), \
             mock.patch.object(setup_common.TerminalUI, 'print_error',
                               side_effect=errs.append):
            with self.assertRaises(SystemExit):
                self.cfg.finalize()
        self.assertTrue(any('runtime 目录不可用' in e for e in errs))
        self.assertTrue(any('token 未落盘' in e for e in errs))

    def test_login_failure_exits_without_write(self):
        """扫码失败：退出且不落盘不写 owner"""
        with self.assertRaises(SystemExit):
            self._run_login(None)
        self.assertFalse(any(c[0][0] == 'WECHAT_OWNER_ID'
                             for c in self.deps_stub.env.set.call_args_list))


class TestDefaultChatDirStep(unittest.TestCase):
    """向导《会话设置》环节的默认目录步骤：DEFAULT_CHAT_DIR 写入 .env（可选，绝对路径）"""

    def _run(self, iok_return):
        from setup_common import TerminalUI
        from setup_init import SetupInit
        init = SetupInit.__new__(SetupInit)   # 绕过 __init__，单测只挂 env
        init.env = mock.MagicMock()
        init.env.get.return_value = ''   # 平台/模式为空：FOLLOW_THREAD 条件不触发
        init.platform_cfg = mock.MagicMock()
        with mock.patch.object(TerminalUI, 'print_section'), \
             mock.patch.object(TerminalUI, 'input_or_keep',
                               return_value=iok_return):
            init._configure_session_settings()
        return init.env

    def test_absolute_path_written(self):
        env = self._run('/home/user/projects')
        self.assertIn(mock.call('DEFAULT_CHAT_DIR', '/home/user/projects'),
                      env.set.call_args_list)

    def test_empty_input_clears_config(self):
        """可选步骤空输入 = 未配置（config 默认空串，无引用消息提示需引用）"""
        env = self._run('')
        self.assertIn(mock.call('DEFAULT_CHAT_DIR', ''),
                      env.set.call_args_list)

    def test_relative_path_rejected_by_validator(self):
        """相对路径被校验拒绝（须绝对路径——服务进程的 cwd 与用户终端不同，
        相对路径会落到不可预期的位置）"""
        from setup_common import TerminalUI
        from setup_init import SetupInit
        init = SetupInit.__new__(SetupInit)
        init.env = mock.MagicMock()
        init.env.get.return_value = ''
        init.platform_cfg = mock.MagicMock()
        with mock.patch.object(TerminalUI, 'print_section'), \
             mock.patch.object(TerminalUI, '_raw_input',
                               side_effect=['relative/dir', '/abs/dir']) as raw:
            init._configure_session_settings()
        # validate 循环在 input_value 内部（经 _raw_input 取值）：第一次
        # 被拒后循环重取，最终写入第二次的合法值
        self.assertEqual(raw.call_count, 2)
        self.assertIn(mock.call('DEFAULT_CHAT_DIR', '/abs/dir'),
                      init.env.set.call_args_list)

    def test_thread_mode_prompts_follow_thread(self):
        """目录→模式→话题跟随的时序契约：首次配置（env 无预置值）下
        目录写入必须先于模式选择——configurator 的 thread 分支读 env 的
        DEFAULT_CHAT_DIR（真实 FeishuConfigurator——platform_cfg 用 mock
        会连这个分支一起 mock 掉）"""
        from setup_common import TerminalUI
        from setup_init import SetupInit
        from setup_platform import FeishuConfigurator
        init = SetupInit.__new__(SetupInit)
        # env.get/set 共用一个字典：主流程写入后 configurator 才能读到，
        # 顺序颠倒则 thread 分支读到空、话题跟随不弹出、断言失败
        store = {}
        init.env = mock.MagicMock()
        init.env.get.side_effect = lambda k, d=None: store.get(k, d or '')
        init.env.set.side_effect = lambda k, v: store.__setitem__(k, v)
        init.platform_cfg = FeishuConfigurator(init.env, mock.MagicMock(), '/tmp')
        with mock.patch.object(TerminalUI, 'print_section'), \
             mock.patch.object(TerminalUI, 'print_dim'), \
             mock.patch.object(TerminalUI, 'input_or_keep',
                               side_effect=['/abs/dir', '']), \
             mock.patch.object(TerminalUI, 'select_option',
                               side_effect=[1, 1]) as sel:
            init._configure_session_settings()
        self.assertEqual(store.get('FEISHU_SESSION_MODE'), 'thread')
        # 第二次 select_option 即话题跟随（第一次是会话模式），
        # 选「主界面显示」(idx 1) → DEFAULT_CHAT_FOLLOW_THREAD=false
        self.assertEqual(sel.call_count, 2)
        self.assertEqual(store.get('DEFAULT_CHAT_FOLLOW_THREAD'), 'false')


class TestHookConfigureFailure(unittest.TestCase):
    """向导第 10 步：configure 失败即以退出码 1 中止，不启动服务（否则 hook 没装上
    却打印「初始化完成」）；失败不会被另一个 Agent 的成功掩盖"""

    def _run(self, configure_results):
        """以全替身驱动 run()。返回 (向导实例, 各配置器的 mock, 退出码或 None)：
        configure 失败时 run() 内部的 sys.exit 被捕获并折成退出码，实例留给用例断言
        第 11 步是否发生"""
        from setup_common import TerminalUI
        from setup_init import SetupInit
        init = SetupInit.__new__(SetupInit)   # 绕过 __init__：不触碰真实的 .env 与服务
        init.env = mock.MagicMock()
        init.env.get.return_value = '600'
        init.service = mock.MagicMock()
        init.service.get_state.return_value = {}
        init.service.restart.return_value = True
        init.service.setup_script = '/tmp/x/setup.sh'
        init.deps = mock.MagicMock()
        init.deps.check_all.return_value = True
        init.enabled_agents = ['claude', 'codex']   # 与 configurators 的数量对应
        configurators = []
        for result in configure_results:
            configurator = mock.MagicMock()
            configurator.configure.return_value = result
            configurators.append(configurator)
        init._get_hook_configurators = lambda: configurators
        exit_code = None
        with contextlib.ExitStack() as stack:
            for name in ('print_banner', 'print_section', 'print_success', 'print_text',
                         'print_dim', 'print_warning', 'print_error'):
                stack.enter_context(mock.patch.object(TerminalUI, name))
            stack.enter_context(mock.patch.object(
                TerminalUI, 'select_action_or_exit', return_value=0))
            # 第 1-6 步与第 8 步整步替身：本用例只关心第 10、11 步的衔接
            for name in ('_configure_im_platform', '_configure_platform_connection',
                         '_configure_platform_identity', '_configure_callback_service',
                         '_configure_session_settings', '_configure_agent_commands',
                         '_finalize_platform', '_install_platform_sdk'):
                stack.enter_context(mock.patch.object(SetupInit, name))
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    init.run()
                except SystemExit as e:
                    exit_code = e.code
        return init, configurators, exit_code

    def test_configure_failure_aborts_before_service_start(self):
        """第二个 Agent 配置失败：退出码 1，服务不启动；第一个配置器照常被调用（互不短路）"""
        init, configurators, exit_code = self._run([True, False])
        self.assertEqual(exit_code, 1)
        self.assertEqual(init.service.restart.call_count, 0)
        self.assertEqual([c.configure.call_count for c in configurators], [1, 1])

    def test_all_configured_starts_service(self):
        init, configurators, exit_code = self._run([True, True])
        self.assertIsNone(exit_code)
        self.assertEqual([c.configure.call_count for c in configurators], [1, 1])
        init.service.restart.assert_called_once_with()

class TestEnvManagerAtomicSave(unittest.TestCase):
    """.env 原子写：往返一致、失败抛错（静默失败会让服务带旧配置重启）"""

    def setUp(self):
        import tempfile
        self._dir = tempfile.mkdtemp()

    def tearDown(self):
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_save_roundtrip_no_tmp_left(self):
        env = setup_env.EnvManager(os.path.join(self._dir, '.env'))
        env.content = 'IM_PLATFORM=wechat\nWECHAT_OWNER_ID=o1\n'
        env.save()
        env2 = setup_env.EnvManager(os.path.join(self._dir, '.env'))
        env2.load()
        self.assertEqual(env2.content, env.content)
        self.assertEqual([n for n in os.listdir(self._dir)
                          if n.endswith('.tmp')], [])

    def test_save_failure_raises(self):
        blocker = os.path.join(self._dir, 'blocker')
        with open(blocker, 'w'):
            pass   # 同名文件挡住 makedirs
        env = setup_env.EnvManager(os.path.join(blocker, 'sub', '.env'))
        with self.assertRaises(OSError):
            env.save()



if __name__ == '__main__':
    unittest.main()
