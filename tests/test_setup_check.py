"""setup_check 环境检查测试

钉住 `setup.sh check` 的契约：
- 只读：不写 .env、不写 hook 配置、不建 __pycache__（对全新克隆可执行）
- 退出码由依赖检测与服务端配置合法性决定；超时检查仅提示，不改变退出码；
  依赖不满足时超时检查仍跑完（一次看全）；服务端配置非法（导入即校验的键
  坏了）时打印原因、跳过超时检查、依赖按默认列表照常检测
- 依赖检测传入 .env 里启用的 Agent 列表（ENABLED_AGENTS），与向导一致
- 只报「是否合理」，不报推荐值：推荐多少由安装向导决定，check 只提示执行
  setup.sh init
- 配置读取与服务端同源：.env > 环境变量 > 默认值，支持
  CODE_ANYWHERE_ENV_FILE；非法值按服务端生效的默认值继续比较，并保留提示
- Hook 超时过小 / 相等、读不了配置都是警告级别（不是普通信息）
- 超时检查逐 Agent 进行，只看已启用的 Agent，只认指向本项目的 hook——别家
  部署的 hook、用户自己的 hook 都不参与；`~` 写法能认出；已启用的 Agent
  没配 hook 时逐个报「未配置」，不被另一个 Agent 的正常配置掩盖
- 本项目 hook 缺少 / 带无效 timeout 时逐 Agent 警告，不被另一个 Agent 的
  正常配置掩盖
- 复用约定：推荐值、启用的 Agent、服务端超时、配置文件位置、「一条 hook 算不算
  本项目的」都取自公用代码，本脚本只调用公开接口（hook 经配置器的
  get_own_hooks() 查询），不另写一份、不访问下划线成员（TestReuseContract 在
  行为与源码两个层面钉住）
- 配置结构畸形（各层为 null / 数组 / 字符串 / 数字、坏 JSON）时警告并跳过
  该 Agent，不中断检查

文件读写为真实操作（临时目录 + 替换 HOME）；依赖检测与 config 的读取来源
走替身，不真的拉起用户 shell、Agent CLI，也不读真实仓库的 .env。
"""

import importlib
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
import unittest
from contextlib import contextmanager, redirect_stdout
from unittest import mock
from unittest.mock import call

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'setup'))

import setup_check  # noqa: E402
from setup_common import JsonHookConfigurator  # noqa: E402

OTHER_HOOK = {"type": "command", "command": "/other/deploy/src/hook-router.sh", "timeout": 100}
USER_HOOK = {"type": "command", "command": "/usr/local/bin/user-other-hook.sh"}
ANSI = re.compile(r'\x1b\[[0-9;]*m')
RECOMMENDED = JsonHookConfigurator.permission_hook_timeout_for   # 向导写入的 hook 超时


def _config():
    """用时再导入服务端 config：模块导入即读 .env，必须在 setUp 的环境隔离之后"""
    return importlib.import_module('config')


@contextmanager
def captured():
    """捕获 stdout（TerminalUI 的输出都走 print）"""
    buf = io.StringIO()
    with redirect_stdout(buf):
        yield buf


class _CheckCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, 'home')
        self.src = os.path.join(self.home, 'repo')   # 放在 HOME 下，便于 `~` 写法
        os.makedirs(os.path.join(self.src, 'src'))
        self.hook_path = os.path.join(self.src, 'src', 'hook-router.sh')
        with open(self.hook_path, 'w') as f:
            f.write('#!/usr/bin/env bash\n')
        self.env_file = os.path.join(self.tmp, 'test.env')   # config 的读取来源（独立于沙盒目录树）
        self.claude_file = os.path.join(self.home, '.claude', 'settings.json')
        self.codex_file = os.path.join(self.home, '.codex', 'hooks.json')
        # 隔离：HOME 指向沙盒；其余环境变量一律清掉（宿主的 FEISHU_* / GATEWAY_URL
        # 等渗入会让 config 导入失败或读到别处的值）；config 读沙盒里的文件
        clean_env = {'HOME': self.home, 'PATH': os.environ.get('PATH', ''),
                     'TERM': os.environ.get('TERM', ''),
                     'CODE_ANYWHERE_ENV_FILE': self.env_file,
                     'PERMISSION_REQUEST_TIMEOUT': '', 'ENABLED_AGENTS': 'claude,codex'}
        patcher = mock.patch.dict(os.environ, clean_env, clear=True)
        patcher.start()
        # cleanup 后注册先执行：reload 最先注册 → 最后执行，此时环境已还原，
        # config 的缓存里才不留沙盒的 .env 路径。延迟到 cleanup 再导入 config：
        # 若宿主环境里有让它导入失败的变量，也不会在 patcher.start() 之后、
        # cleanup 注册之前抛出而漏掉环境还原
        self.addCleanup(lambda: _config().reload_config())
        self.addCleanup(patcher.stop)
        self._set_env({})

    # --- 夹具 ---

    def _snapshot(self):
        """home 下的全部相对路径（文件与目录），用于前后比对"""
        found = []
        for dirpath, dirnames, filenames in os.walk(self.home):
            rel = os.path.relpath(dirpath, self.home)
            found.extend(os.path.join(rel, d) for d in dirnames)
            found.extend(os.path.join(rel, f) for f in filenames)
        return sorted(found)

    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)

    def _read(self, path):
        with open(path, 'r', encoding='utf-8') as f:
            return f.read()

    def _set_env(self, values):
        """写 config 的读取来源并重载；值为 None 表示不写该键"""
        lines = [f'{k}={v}' for k, v in values.items() if v is not None]
        self._write(self.env_file, '\n'.join(lines) + ('\n' if lines else ''))
        _config().reload_config()

    def _perm_hooks(self, path, hooks, raw=None):
        """写某个 Agent 的配置：PermissionRequest 下放给定 hook 列表；raw 为直接写入的原文"""
        self._write(path, raw if raw is not None else json.dumps(
            {"hooks": {"PermissionRequest": [{"hooks": hooks}]}}))

    def _our_hook(self, timeout, command=None):
        hook = {"type": "command", "command": command or self.hook_path}
        if timeout is not None:
            hook["timeout"] = timeout
        return hook

    def _run(self, deps_ok=True):
        """跑 run()；依赖检测替身，返回 (退出码, 去掉颜色码的输出, check_all 的 mock)"""
        with mock.patch.object(setup_check.DependencyChecker, 'check_all',
                               return_value=deps_ok) as check_all, captured() as out:
            code = setup_check.run(self.src)
        return code, ANSI.sub('', out.getvalue()), check_all

    def _section(self, deps_ok=True):
        """只取「检测超时配置」之后的部分"""
        return self._run(deps_ok)[1].split('检测超时配置', 1)[1]


class TestReadOnlyAndExitCode(_CheckCase):

    def test_fresh_clone_writes_nothing(self):
        """全新克隆（无 .env、无 hook 配置）：退出码 0，不创建任何文件"""
        before = self._snapshot()
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        self.assertIn('⚠ Claude Code (settings.json) 未配置本项目的 PermissionRequest hook', out)
        self.assertIn('⚠ Codex CLI (hooks.json) 未配置本项目的 PermissionRequest hook', out)
        self.assertIn('执行 setup.sh init 会自动配置', out)
        self.assertNotIn('推荐值', out)   # 推荐多少由向导决定，check 不报数字
        self.assertEqual(self._snapshot(), before)

    def test_invalid_server_config_reports_and_exits_1(self):
        """服务端配置非法（导入即校验的键）：打印原因、跳过超时检查、退出码 1，依赖照常检测"""
        self._set_env({'FEISHU_OWNER_ID': 'ou_bad', 'ENABLED_AGENTS': 'claude'})
        # config 的导入期校验只在首次导入执行：清掉同进程缓存，模拟 check 的全新
        # 进程；结束后把原模块放回，别处持有的旧引用不至于与新导入的两个模块各带一份缓存
        original = sys.modules.pop('config', None)
        self.addCleanup(self._restore_module, 'config', original)
        code, out, check_all = self._run(deps_ok=True)
        self.assertEqual(1, code)
        self.assertIn('✗ 服务端配置非法，服务无法启动：配置错误: FEISHU_OWNER_ID 必须使用 user_id 格式，'
                      '当前值: ou_bad', out)                  # 服务端原话，含实际值
        self.assertNotIn('检测超时配置', out.split('服务端配置非法', 1)[1].split('检测环境依赖')[0])
        self.assertNotIn('Hook 超时', out)                  # 超时检查整段跳过
        # 依赖按向导自己的默认列表检测：不传参，而不是读 .env 里（与默认恰好相同的）值
        self.assertEqual([call()], check_all.call_args_list)

    @staticmethod
    def _restore_module(name, module):
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module

    def test_env_and_hook_configs_are_not_modified(self):
        """已有的 .env 与 hook 配置：内容原样保留"""
        self._set_env({'PERMISSION_REQUEST_TIMEOUT': '3600'})
        self._perm_hooks(self.claude_file, [self._our_hook(3660)])
        self._perm_hooks(self.codex_file, [self._our_hook(3660)])
        paths = (self.env_file, self.claude_file, self.codex_file)
        def snapshot():
            return [self._read(p) for p in paths]
        before = snapshot()
        self._run()
        self.assertEqual(snapshot(), before)

    def test_exit_code_follows_dependencies_only(self):
        """依赖不满足 → 1，且超时检查仍跑完；超时配置不合理不改变退出码"""
        self._perm_hooks(self.claude_file, [self._our_hook(100)])
        code, out, _ = self._run(deps_ok=False)
        self.assertEqual(code, 1)
        self.assertIn('< 服务端超时', out)

        code, out, _ = self._run(deps_ok=True)
        self.assertEqual(code, 0)
        self.assertIn('< 服务端超时', out)


class TestEnabledAgents(_CheckCase):

    def test_enabled_agents_passed_to_dependency_check(self):
        """依赖检测收到 .env 里启用的 Agent 列表（解析规则同服务端）"""
        for raw, expected in (('codex', ['codex']),
                              ('claude,codex', ['claude', 'codex']),
                              ('claude, Codex ,', ['claude', 'codex']),
                              (None, ['claude']),          # 未配置：默认 claude
                              ('bogus', ['claude'])):       # 全部无效：服务端回退 claude
            self._set_env({'ENABLED_AGENTS': raw})
            # .env 未写时才轮到环境变量：这一例把夹具预置的环境变量也清掉
            env = {'ENABLED_AGENTS': '' if raw is None else 'claude,codex'}
            with mock.patch.dict(os.environ, env):
                _config().reload_config()
                _, _, check_all = self._run()
            self.assertEqual(check_all.call_args[0][0], expected, raw)

    def test_enabled_agents_from_environment_variable(self):
        """未写 .env 时取环境变量（与服务端优先级一致）"""
        self._set_env({})
        with mock.patch.dict(os.environ, {'ENABLED_AGENTS': 'codex'}):
            _config().reload_config()
            _, _, check_all = self._run()
        self.assertEqual(check_all.call_args[0][0], ['codex'])


class TestServerTimeout(_CheckCase):

    def test_default_when_unset(self):
        self._perm_hooks(self.claude_file, [self._our_hook(600)])
        section = self._section()
        self.assertIn('服务端超时 (PERMISSION_REQUEST_TIMEOUT): 600s', section)
        self.assertIn('(600s) == 服务端超时 (600s)', section)

    def test_env_file_takes_precedence_over_environment(self):
        self._perm_hooks(self.claude_file, [self._our_hook(700)])
        self._set_env({'PERMISSION_REQUEST_TIMEOUT': '600'})
        with mock.patch.dict(os.environ, {'PERMISSION_REQUEST_TIMEOUT': '9999'}):
            _config().reload_config()
            section = self._section()
        self.assertIn('服务端超时 (PERMISSION_REQUEST_TIMEOUT): 600s', section)
        self.assertIn('超时配置合理', section)

    def test_environment_variable_when_env_file_unset(self):
        """只靠环境变量配置的服务端超时同样生效——否则会把过短的 hook 报成合理"""
        self._perm_hooks(self.claude_file, [self._our_hook(660)])
        self._set_env({})
        with mock.patch.dict(os.environ, {'PERMISSION_REQUEST_TIMEOUT': '3600'}):
            _config().reload_config()
            section = self._section()
        self.assertIn('服务端超时 (PERMISSION_REQUEST_TIMEOUT): 3600s', section)
        self.assertIn('(660s) < 服务端超时 (3600s)', section)
        self.assertNotIn('超时配置合理', section)

    def test_invalid_value_falls_back_and_still_compares(self):
        """0 / 负数 / 非数字：提示回退，并按服务端实际生效的 600s 继续比较"""
        self._perm_hooks(self.claude_file, [self._our_hook(100)])
        for raw in ('0', '-5', 'abc', '1.5'):
            self._set_env({'PERMISSION_REQUEST_TIMEOUT': raw})
            section = self._section()
            self.assertIn(f'PERMISSION_REQUEST_TIMEOUT={raw} 非正整数，服务端实际按 600s 运行', section)
            self.assertIn('(100s) < 服务端超时 (600s)', section)   # 不漏报过短的 hook
            self.assertNotIn('超时配置合理', section)
            self.assertIn('执行 setup.sh init 可重新配置', section)


class TestHookTimeout(_CheckCase):

    def test_per_agent_and_only_own_hook(self):
        """逐 Agent 报告；别家部署的 hook 与用户自己的 hook 不参与"""
        self._perm_hooks(self.claude_file, [OTHER_HOOK, USER_HOOK, self._our_hook(800)])
        self._perm_hooks(self.codex_file, [self._our_hook(600)])
        section = self._section()
        self.assertIn('Claude Code (settings.json) Hook 超时: 800s', section)
        self.assertIn('Claude Code (settings.json): 超时配置合理', section)
        self.assertIn('Codex CLI (hooks.json) Hook 超时 (600s) == 服务端超时 (600s)', section)
        self.assertNotIn('100s', section)     # 别家部署的 hook 超时不出现

    def test_smaller_hook_is_reported(self):
        self._set_env({'PERMISSION_REQUEST_TIMEOUT': '3600'})
        self._perm_hooks(self.claude_file, [self._our_hook(RECOMMENDED(3600))])
        self._perm_hooks(self.codex_file, [self._our_hook(660)])
        section = self._section()
        self.assertIn('Claude Code (settings.json): 超时配置合理', section)
        self.assertIn('⚠ Codex CLI (hooks.json) Hook 超时 (660s) < 服务端超时 (3600s)', section)
        self.assertIn('Hook 可能被 Agent CLI 强制终止', section)
        self.assertIn('执行 setup.sh init 可重新配置', section)

    def test_enabled_agent_without_hook_is_reported_despite_other_agent(self):
        """两个都启用、只配了 Claude：Codex 缺 hook 要单独报，不被 Claude 的「合理」掩盖"""
        self._perm_hooks(self.claude_file, [self._our_hook(800)])
        section = self._section()
        self.assertIn('Claude Code (settings.json): 超时配置合理', section)
        self.assertIn('⚠ Codex CLI (hooks.json) 未配置本项目的 PermissionRequest hook', section)
        self.assertIn('执行 setup.sh init 会自动配置', section)

    def test_disabled_agent_is_not_checked(self):
        """只启用 claude：Codex 没配 hook 也不报——向导只给启用的 Agent 配 hook，报了也补不上"""
        from setup_common import CodexHookConfigurator
        self._set_env({'ENABLED_AGENTS': 'claude'})
        self._perm_hooks(self.claude_file, [self._our_hook(800)])
        with mock.patch.object(CodexHookConfigurator, 'get_own_hooks',
                               wraps=CodexHookConfigurator.get_own_hooks) as codex_query:
            section = self._section()
        self.assertIn('Claude Code (settings.json): 超时配置合理', section)
        self.assertNotIn('Codex CLI', section)
        self.assertNotIn('执行 setup.sh init', section)
        codex_query.assert_not_called()                    # 未启用：连配置文件都不读

    def test_tilde_command_is_recognized(self):
        """hook 命令用 ~/repo/... 写法（安装器认可的形态）同样能认出"""
        tilde = '~' + self.hook_path[len(self.home):]
        self._perm_hooks(self.claude_file, [self._our_hook(700, command=tilde)])
        section = self._section()
        self.assertIn('Claude Code (settings.json) Hook 超时: 700s', section)
        self.assertIn('超时配置合理', section)

    def test_only_other_deployments_hook_reports_not_found(self):
        """配置里只有别家部署的 hook：视为未配置，不拿别家的超时下结论"""
        self._perm_hooks(self.claude_file, [OTHER_HOOK])
        self._perm_hooks(self.codex_file, [self._our_hook(800)])
        section = self._section()
        self.assertIn('⚠ Claude Code (settings.json) 未配置本项目的 PermissionRequest hook', section)
        self.assertIn('Codex CLI (hooks.json): 超时配置合理', section)
        self.assertNotIn('100s', section)

    def test_multiple_own_hooks_each_reported(self):
        """同一 Agent 下有多条本项目 hook：逐条报告"""
        tilde = '~' + self.hook_path[len(self.home):]
        self._perm_hooks(self.claude_file, [self._our_hook(800), self._our_hook(100, command=tilde)])
        section = self._section()
        self.assertIn('Hook 超时: 800s', section)
        self.assertIn('(100s) < 服务端超时 (600s)', section)

    def test_missing_or_invalid_timeout_reported_per_agent(self):
        """本项目 hook 缺 timeout / timeout 无效：逐 Agent 警告，不被另一个 Agent 的正常配置掩盖"""
        for bad in (None, 0, -5, '700', True):
            self._perm_hooks(self.claude_file, [self._our_hook(800)])
            self._perm_hooks(self.codex_file, [self._our_hook(bad)])
            section = self._section()
            self.assertIn('Claude Code (settings.json): 超时配置合理', section)
            self.assertIn('⚠ Codex CLI (hooks.json) 的本项目 hook 未配置有效的 timeout', section)
            self.assertNotIn('未配置本项目的 PermissionRequest hook', section)


class TestMalformedConfig(_CheckCase):

    MALFORMED = (
        ('顶层为 null', 'null', '读取失败'),
        ('顶层数组', '[1, 2]', '读取失败'),
        ('顶层字符串', '"s"', '读取失败'),
        ('顶层字符串含 hooks 字样', '"hooks"', '读取失败'),
        ('顶层数组含 hooks 字样', '["hooks"]', '读取失败'),
        ('hooks 为 null', '{"hooks": null}', '"hooks" 不是 JSON 对象'),
        ('hooks 为数组', '{"hooks": []}', '"hooks" 不是 JSON 对象'),
        ('hooks 为数字', '{"hooks": 5}', '"hooks" 不是 JSON 对象'),
        ('PermissionRequest 不是数组', '{"hooks": {"PermissionRequest": "oops"}}',
         '"PermissionRequest" 不是 JSON 数组'),
        ('PermissionRequest 为 null', '{"hooks": {"PermissionRequest": null}}',
         '"PermissionRequest" 不是 JSON 数组'),
        ('坏 JSON', '{oops', '读取失败'),
    )

    def test_malformed_config_does_not_abort_check(self):
        """一个 Agent 的配置畸形：警告并跳过，另一个照常检查，退出码不受影响"""
        for label, raw, warning in self.MALFORMED:
            self._perm_hooks(self.claude_file, None, raw=raw)
            self._perm_hooks(self.codex_file, [self._our_hook(800)])
            code, out, _ = self._run()
            self.assertEqual(code, 0, label)
            section = out.split('检测超时配置', 1)[1]
            self.assertIn('⚠ Claude Code (settings.json)', section, label)
            self.assertIn('无法检查其超时配置', section, label)
            self.assertIn('Codex CLI (hooks.json): 超时配置合理', section, label)
            if warning:
                self.assertIn(warning, section, label)

    def test_malformed_entries_and_hook_items_are_ignored(self):
        """条目、条目内的 hooks、hook 条目各层形态不对：当作没有 hook，不崩溃"""
        bad_values = (None, [], 'x', 5, True, -1, {})
        own = self._our_hook(800)
        # 每个构造函数返回 PermissionRequest 下的条目列表；bad 依次出现在：
        # 条目本身 / 条目的 hooks / hooks 列表里混入的项 / hook 的 command
        shapes = (
            lambda bad: [bad],
            lambda bad: [{"hooks": bad}],
            lambda bad: [{"hooks": [own, bad]}],
            lambda bad: [{"hooks": [dict(own, command=bad)]}],
        )
        total = 0
        for bad in bad_values:
            for shape in shapes:
                for target, other in ((self.claude_file, self.codex_file),
                                      (self.codex_file, self.claude_file)):
                    total += 1
                    entries = shape(bad)
                    self._perm_hooks(target, None, raw=json.dumps(
                        {"hooks": {"PermissionRequest": entries}}))
                    self._perm_hooks(other, [self._our_hook(800)])
                    code, out, _ = self._run()
                    self.assertEqual(code, 0, repr(entries))
                    tested = ('Claude Code' if target is self.claude_file else 'Codex CLI')
                    healthy = ('Codex CLI' if target is self.claude_file else 'Claude Code')
                    self.assertIn(f'{healthy} (', out, repr(entries))      # 另一个 Agent 照常检查
                    # 受测 Agent：坏值旁边还有认得出的本项目 hook 就照常报合理，否则报未配置；
                    # 一律报结构损坏、或把有效 hook 一并丢弃，都过不了
                    if shape is shapes[2]:
                        self.assertRegex(out, rf'{tested} \([^)]*\): 超时配置合理', repr(entries))
                    else:
                        self.assertIn(f'{tested} (', out, repr(entries))
                        self.assertIn('未配置本项目', out.split(tested, 1)[1], repr(entries))
                    self.assertNotIn('无法检查其超时配置', out, repr(entries))
        self.assertEqual(total, 56)   # 7 种坏值 × 4 个位置 × 2 个 Agent

    def test_all_configs_malformed_does_not_also_say_not_found(self):
        """所有 Agent 的配置都读不了：只报各自的原因，不报「未配置」"""
        for target in (self.claude_file, self.codex_file):
            self._perm_hooks(target, None, raw='{not json')
        section = self._section()
        self.assertNotIn('未配置本项目的 PermissionRequest hook', section)
        self.assertEqual(2, section.count('读取失败'))

    def test_hook_level_read_failure_is_a_warning(self):
        """读不了配置须是警告级别：降级成普通信息会让用户以为配置没问题"""
        self._perm_hooks(self.codex_file, None, raw='{not json')
        self._perm_hooks(self.claude_file, [self._our_hook(800)])
        section = self._section()
        self.assertIn('⚠ Codex CLI (hooks.json) 读取失败', section)
        self.assertNotIn('ℹ Codex CLI (hooks.json) 读取失败', section)
        self.assertIn('Claude Code (settings.json): 超时配置合理', section)
        self.assertNotIn('未配置本项目的 PermissionRequest hook', section)   # Claude 配了，不算「未配置」


class TestStandaloneImport(unittest.TestCase):
    """setup_check.py 作为脚本被 setup.sh 直接拉起时，进程里没有别的模块替它注入 src/server；
    它自己必须把路径注入好（回归：搬家后曾靠 import setup_init 的副作用拿到路径）"""

    def test_imports_in_a_fresh_process(self):
        env = {'PATH': os.environ.get('PATH', ''), 'CODE_ANYWHERE_ENV_FILE': os.devnull}
        code = 'import setup_check, config; config.get_enabled_agents()'
        r = subprocess.run([sys.executable, '-B', '-c', code], cwd=os.path.join(ROOT, 'src', 'setup'),
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(0, r.returncode, r.stderr)


class TestReuseContract(_CheckCase):
    """钉住「check 只调用公用代码、不另写一份」的约定

    这些用例不改行为，只防漂移：推荐的 hook 超时、启用的 Agent、服务端超时、
    配置文件位置，一旦在 setup_check 里被写死或另算，check 的结论就会与向导、
    服务端不一致，而那正是它要发现的问题。
    """

    SOURCE = os.path.join(ROOT, 'src', 'setup', 'setup_check.py')

    def test_server_timeout_and_agents_come_from_server_config(self):
        """服务端超时与启用的 Agent 取的是服务端 config 的结论，不是本脚本的解析"""
        self._set_env({'PERMISSION_REQUEST_TIMEOUT': '1234', 'ENABLED_AGENTS': 'codex'})
        out = self._run()[1]
        self.assertIn('服务端超时 (PERMISSION_REQUEST_TIMEOUT): 1234s', out)
        # 换成只靠环境变量：结论应随之变化（说明确实在调用 config，而非读某个固定值）
        self._set_env({})
        with mock.patch.dict(os.environ, {'PERMISSION_REQUEST_TIMEOUT': '777'}):
            _config().reload_config()
            self.assertIn('服务端超时 (PERMISSION_REQUEST_TIMEOUT): 777s', self._run()[1])

    def test_agent_config_files_come_from_configurators(self):
        """检查的配置文件位置 = 配置器的 CONFIG_FILE（向导写入的位置）"""
        from setup_common import ClaudeHookConfigurator, CodexHookConfigurator
        for cls, path in ((ClaudeHookConfigurator, self.claude_file),
                          (CodexHookConfigurator, self.codex_file)):
            self._perm_hooks(path, [self._our_hook(100)])
            self.assertIn(f'({os.path.basename(cls.CONFIG_FILE)})', self._section())

    def _code_without_docs_and_comments(self):
        """setup_check.py 的源码去掉 docstring 与 # 注释（含行尾注释）：文档里提到这些词是允许的

        不用 ast.Constant / end_lineno / get_source_segment（3.8+）：docstring 直接按
        对象的 __doc__ 原文从源码里删，注释按 tokenize 的位置删。
        """
        with open(self.SOURCE, encoding='utf-8') as f:
            code = f.read()
        docs = [setup_check.__doc__] + [f.__doc__ for f in vars(setup_check).values()
                                         if inspect.isfunction(f)]
        for doc in docs:
            if doc:
                code = code.replace(doc, '')
        for tok in sorted((t for t in tokenize.generate_tokens(io.StringIO(code).readline)
                           if t.type == tokenize.COMMENT),
                          key=lambda t: t.start, reverse=True):
            lines = code.splitlines(True)
            row, col = tok.start
            lines[row - 1] = lines[row - 1][:col].rstrip() + '\n'
            code = ''.join(lines)
        return code

    def test_source_has_no_own_copy_of_shared_rules(self):
        """源码层面：不得出现自算的 hook 超时、自读的 .env / 环境变量、写死的默认超时"""
        body = self._code_without_docs_and_comments()
        offenders = {
            # check 不报推荐值（由向导决定）；出现「服务端超时 + 余量」即又在自算
            '自算 hook 推荐超时（推荐值由向导决定，check 不报数字）':
                r'(?:server_timeout|PERMISSION_HOOK_TIMEOUT_MARGIN)\s*\+|\+\s*(?:server_timeout|\d+\b)'
                r'[^\n]*(?:timeout|超时)',
            '直接读环境变量取超时 / Agent（应调用 config）':
                r"environ(?:\.get\()?\[?[\'\"](?:PERMISSION_REQUEST_TIMEOUT|ENABLED_AGENTS)",
            '自己打开 .env':
                r"open\([^)]*\.env",
            '提示里写出具体秒数的推荐值':
                r'(?:推荐值|改为|设为)[^\n]*\d+s',
            '写死默认超时':
                r'(?<![0-9.])600(?![0-9])',
            '自己读 hook 配置文件':
                r"open\([^)]*(?:settings\.json|hooks\.json|config_file)",
            '访问公用模块的下划线成员（只调用封装好的公开接口）':
                r'\._[A-Za-z]',
            '写死 Agent 配置文件路径（应取配置器的 CONFIG_FILE）':
                r"\.claude|\.codex|settings\.json|hooks\.json",
        }
        found = [name for name, pattern in offenders.items() if re.search(pattern, body)]
        self.assertEqual(found, [], f'setup_check.py 出现了不该自己实现的内容: {found}')


if __name__ == '__main__':
    unittest.main()
