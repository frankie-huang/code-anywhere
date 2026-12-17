"""permission.sh 决策链：Server 响应解析 → 决策输出。

钉住 ExitPlanMode 审批走 updatedInput 分支时「始终允许」的权限规则不被
丢弃（Claude hook 协议：始终允许 = behavior allow + updatedPermissions，
与 updatedInput 可同时存在；Codex 对两者均不支持，降级为纯 behavior）。
三个层面各钉一次：socket.sh 的 parse_socket_response 从响应里取出
updated_permissions；output_decision 能把两者同时写进 decision；两个
调用点把规则和 updatedInput 传进了输出函数的第四、第五参。

permission.sh 主逻辑在文件尾直接执行、socket.sh 顶层有初始化副作用，
两者都无法整体 source——按函数名 / 锚点行提取目标片段后注入 stub 执行；
json.sh 顶层只给解析器变量设默认值，可直接 source（测试预设 JSON_PARSER
固定后端，不让解析器自选）。
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'src', 'hooks', 'permission.sh')
SOCKET_SCRIPT = os.path.join(ROOT, 'src', 'lib', 'socket.sh')
JSON_SCRIPT = os.path.join(ROOT, 'src', 'lib', 'json.sh')

# Claude hook 协议的 updatedPermissions：PermissionUpdate[]，与 CLI 在 hook
# 输入里给的 permission_suggestions 同形（Server 原样透传）
PERMS = ('[{"type": "addRules", "rules": [{"toolName": "ExitPlanMode", '
         '"ruleContent": "x"}], "behavior": "allow", '
         '"destination": "localSettings"}]')

# run_interactive_mode 内两段决策输出的提取正则——不锚缩进、不锚注释，
# 只认变量名：exit_plan_input（ExitPlanMode 回显）与 RESPONSE_UPDATED_INPUT
# （AskUserQuestion 回答）各自只出现在一处 output_decision 调用里
EXIT_PLAN_BLOCK = (r'^ *local exit_plan_input=""\n.*?'
                   r'^ *output_decision "\$RESPONSE_BEHAVIOR"[^\n]*"\$exit_plan_input"$')
ASK_QUESTION_BLOCK = (r'^ *output_decision "\$RESPONSE_BEHAVIOR"[^\n]*'
                      r'"\$RESPONSE_UPDATED_INPUT"$')

# 调用点测试的 stub。json_get_object 只对「文档 == $FAKE_INPUT 且字段 ==
# tool_input」给方案内容，其余一律 {}（文档传错 / 字段名写错都会让第五参
# 落空）；output_decision 记录参数个数与全部参数，形如
# "5|allow|<msg>|<interrupt>|<perms>|<input>"——参数个数与每个位置的值
# 都可断言
FAKE_INPUT = '{"tool_input": {"plan": "x"}}'
CALL_SITE_PRELUDE = (
    'json_get_object() { if [ "$1" = "$FAKE_INPUT" ] && [ "$2" = tool_input ]; '
    'then printf \'%s\' \'{"plan": "x"}\'; else printf \'%s\' \'{}\'; fi; }\n'
    'output_decision() { local out="$#"; local a; '
    'for a in "$@"; do out="$out|$a"; done; printf \'%s\\n\' "$out"; }\n'
)


def _extract_function(script, name):
    """按函数名提取定义，到独占一行的顶格 } 结束（函数体内的 } 都带缩进
    或跟有其他字符，不会独占一行）
    """
    with open(script, encoding='utf-8') as f:
        text = f.read()
    # 正则含 { }，f-string 需写成 {{ 与 \}}，拼接更直白
    match = re.search('^' + re.escape(name) + r'\(\) \{\n.*?^\}[ \t]*$',
                      text, re.S | re.M)
    assert match, f'function not found: {name}'
    return match.group(0)


def _extract_block(pattern):
    """按正则提取 run_interactive_mode 内的一段决策输出片段"""
    with open(SCRIPT, encoding='utf-8') as f:
        text = f.read()
    match = re.search(pattern, text, re.S | re.M)
    assert match, 'block not found: ' + pattern
    return match.group(0)


def _run_bash(code, env, argv=()):
    """bash -s 执行注入片段，argv 作为 "$@" 传入。片段含中文注释，经 stdin
    以 UTF-8 喂入——C locale 下 argv 按 ASCII 编码会崩；输出手动解码"""
    result = subprocess.run(
        ['/bin/bash', '-s'] + list(argv), input=code.encode('utf-8'),
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    result.stdout = result.stdout.decode('utf-8', 'replace')
    result.stderr = result.stderr.decode('utf-8', 'replace')
    return result


def _run_call_site(pattern, env_overrides):
    """片段含 local，包进函数执行；返回 output_decision stub 的记录。
    父环境的 RESPONSE_* 一律剔除（防宿主 shell 残留污染断言）"""
    env = {k: v for k, v in os.environ.items() if not k.startswith('RESPONSE_')}
    env.update(FAKE_INPUT=FAKE_INPUT, INPUT=FAKE_INPUT,
               RESPONSE_MESSAGE='deny-reason', RESPONSE_INTERRUPT='false')
    env.update(env_overrides)
    code = (CALL_SITE_PRELUDE + '_block() {\n' + _extract_block(pattern)
            + '\n}\n_block\n')
    result = _run_bash(code, env)
    assert result.returncode == 0, result.stderr
    return result.stdout


class TestParseSocketResponse(unittest.TestCase):
    """socket.sh 的 parse_socket_response：Server 响应 → RESPONSE_* 变量。
    决策链最前一环——输出函数与调用点的测试都从变量已有值开始，没覆盖
    「响应里的 updated_permissions 有没有被正确取出」。解析后端固定覆盖
    python3，机器有 jq 时再覆盖 jq（对齐 test_shell_json 的做法），不让
    覆盖随环境漂移"""

    def _full_parsers(self):
        yield 'python3'
        if shutil.which('jq'):
            yield 'jq'

    def _parse(self, parser, decision_json):
        """以指定后端 source json.sh（JSON_PARSER 预设，不再 json_init），
        执行提取的 parse_socket_response；返回 [success, behavior, message,
        interrupt, fallback, updated_input, updated_permissions]
        """
        code = ('source ' + shlex.quote(JSON_SCRIPT) + '\n'
                + _extract_function(SOCKET_SCRIPT, 'parse_socket_response')
                + '\nparse_socket_response "$1"\n'
                'printf "%s\\n" "$RESPONSE_SUCCESS" "$RESPONSE_BEHAVIOR" '
                '"$RESPONSE_MESSAGE" "$RESPONSE_INTERRUPT" '
                '"$RESPONSE_FALLBACK" "$RESPONSE_UPDATED_INPUT" '
                '"$RESPONSE_UPDATED_PERMISSIONS"\n')
        env = dict(os.environ, JSON_PARSER=parser, PYTHON3=sys.executable)
        response = '{"success": true, "decision": ' + decision_json + '}'
        result = _run_bash(code, env, [response])
        assert result.returncode == 0, result.stderr
        return result.stdout.splitlines()

    def test_always_allow_permissions_extracted(self):
        """始终允许：decision.updated_permissions 整组规则（两项）取出"""
        rules = [{'toolName': 'Bash', 'ruleContent': 'git *'},
                 {'toolName': 'Write', 'ruleContent': '/tmp/**'}]
        perms = [{'type': 'addRules', 'rules': rules,
                  'behavior': 'allow', 'destination': 'localSettings'}]
        response = json.dumps({'behavior': 'allow', 'updated_permissions': perms})
        for parser in self._full_parsers():
            with self.subTest(parser=parser):
                values = self._parse(parser, response)
                self.assertEqual(values[:2], ['true', 'allow'])
                self.assertEqual(json.loads(values[6]), perms)

    def test_input_and_permissions_coexist(self):
        """回答与规则同时存在：两者都完整取出（本批关注的共存形态）"""
        perms = [{'type': 'addRules', 'rules': [
            {'toolName': 'Bash', 'ruleContent': 'ls'}]}]
        response = json.dumps({'behavior': 'allow', 'updated_input': {'a': 1},
                               'updated_permissions': perms})
        for parser in self._full_parsers():
            with self.subTest(parser=parser):
                values = self._parse(parser, response)
                self.assertEqual(json.loads(values[5]), {'a': 1})
                self.assertEqual(json.loads(values[6]), perms)

    def test_empty_permissions_array_treated_as_absent(self):
        """空数组 [] 视为无值（与 output_decision 的 -n 判空衔接）"""
        response = '{"behavior": "allow", "updated_permissions": []}'
        for parser in self._full_parsers():
            with self.subTest(parser=parser):
                values = self._parse(parser, response)
                self.assertEqual(values[:2], ['true', 'allow'])
                self.assertEqual(values[6], '')

    def test_plain_allow_has_no_permissions(self):
        """普通 allow 无该字段：空串，success / behavior 正常"""
        for parser in self._full_parsers():
            with self.subTest(parser=parser):
                values = self._parse(parser, '{"behavior": "allow"}')
                self.assertEqual(values[:2], ['true', 'allow'])
                self.assertEqual(values[6], '')

    def test_message_and_interrupt_extracted(self):
        """deny 的 message 与 interrupt 各落到自己的变量"""
        response = ('{"behavior": "deny", "message": "rejected", '
                    '"interrupt": true}')
        for parser in self._full_parsers():
            with self.subTest(parser=parser):
                values = self._parse(parser, response)
                self.assertEqual(values[:4], ['true', 'deny', 'rejected', 'true'])


class TestDecisionOutput(unittest.TestCase):
    """output_decision 的 Claude 分支：decision 对象按字段累积拼接——
    allow 只带 updatedInput / updatedPermissions（可共存），deny 只带
    message / interrupt；Codex 对 updatedInput / updatedPermissions /
    interrupt 均 fail closed，deny 的 message 保留"""

    def _stdout(self, behavior='allow', message='', interrupt='',
                perms='', updated_input='', agent_type='claude',
                four_args=False):
        # stub log 与 json_escape（Codex deny 的 printf 降级路径用）；
        # Codex 分支的 printf 降级路径不依赖 jq / python3
        code = ('log() { :; }\n'
                'json_escape() { printf \'%s\' "$1"; }\n'
                + _extract_function(SCRIPT, 'output_decision')
                + '\noutput_decision "$@"\n')
        argv = [behavior, message, interrupt, perms]
        if not four_args:
            argv.append(updated_input)
        env = dict(os.environ, AGENT_TYPE=agent_type,
                   JSON_HAS_JQ='false', JSON_HAS_PYTHON3='false')
        result = _run_bash(code, env, argv)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def _decision(self, **kwargs):
        return json.loads(self._stdout(**kwargs))['hookSpecificOutput']['decision']

    _ENVELOPE_HEAD = ('{"hookSpecificOutput":{"hookEventName":"PermissionRequest",'
                      '"decision":')

    def test_updated_input_only(self):
        """allow + updatedInput，无规则：不含 updatedPermissions 键"""
        self.assertEqual(self._decision(updated_input='{"plan": "x"}',
                                        message='x', interrupt='true'),
                         {'behavior': 'allow', 'updatedInput': {'plan': 'x'}})

    def test_updated_input_with_permissions(self):
        """始终允许 + updatedInput：两者共存，CLI 才能持久化规则"""
        decision = self._decision(updated_input='{"plan": "x"}', perms=PERMS)
        self.assertEqual(decision['behavior'], 'allow')
        self.assertEqual(decision['updatedInput'], {'plan': 'x'})
        self.assertEqual(decision['updatedPermissions'], json.loads(PERMS))

    def test_output_line_format(self):
        """整行钉住字节形态：外壳 key 顺序、分隔空格、末尾换行——解析后
        断言看不到这些"""
        self.assertEqual(
            self._stdout(updated_input='{"plan": "x"}', perms=PERMS),
            self._ENVELOPE_HEAD
            + '{"behavior": "allow", "updatedInput": {"plan": "x"}, '
            '"updatedPermissions": ' + PERMS + '}}}\n')

    def test_always_allow_without_updated_input(self):
        """普通工具的始终允许（无 updatedInput）：形态与合并前一致"""
        self.assertEqual(
            self._stdout(perms=PERMS),
            self._ENVELOPE_HEAD
            + '{"behavior": "allow", "updatedPermissions": ' + PERMS + '}}}\n')

    def test_plain_allow(self):
        self.assertEqual(self._stdout(),
                         self._ENVELOPE_HEAD + '{"behavior": "allow"}}}\n')

    def test_deny_with_interrupt(self):
        self.assertEqual(
            self._stdout(behavior='deny', message='rejected', interrupt='true'),
            self._ENVELOPE_HEAD
            + '{"behavior": "deny", "message": "rejected", "interrupt": true}}}\n')

    def test_plain_deny(self):
        self.assertEqual(
            self._stdout(behavior='deny', message='rejected'),
            self._ENVELOPE_HEAD
            + '{"behavior": "deny", "message": "rejected"}}}\n')

    def test_deny_omits_allow_only_fields(self):
        """deny 只带 message：updatedInput / updatedPermissions 是 allow 专属"""
        self.assertEqual(
            self._decision(behavior='deny', message='x', perms=PERMS,
                           updated_input='{"k": 1}'),
            {'behavior': 'deny', 'message': 'x'})

    def test_four_args_still_works(self):
        """第五参可选（函数契约 `${5:-}`）：缺省等价于空串，不带 updatedInput"""
        self.assertEqual(
            self._stdout(perms=PERMS, four_args=True),
            self._ENVELOPE_HEAD
            + '{"behavior": "allow", "updatedPermissions": ' + PERMS + '}}}\n')

    def test_codex_degrades_to_plain_behavior(self):
        """Codex allow：updatedInput 与 updatedPermissions 均不支持，降级纯 behavior"""
        self.assertEqual(
            self._decision(updated_input='{"plan": "x"}', perms=PERMS,
                           agent_type='codex'),
            {'behavior': 'allow'})

    def test_codex_deny_keeps_message(self):
        """Codex deny：message 保留，interrupt 丢弃"""
        self.assertEqual(
            self._decision(behavior='deny', message='denied', interrupt='true',
                           agent_type='codex'),
            {'behavior': 'deny', 'message': 'denied'})

    def test_shell_metacharacters_in_updated_input_pass_through(self):
        """updated_input 含 $ / 反引号 / 转义引号（问卷自定义输入可能带）：
        只经一轮变量展开，值原样透传不被二次解释"""
        raw = '{"answer": "rm -rf $HOME && `id` \\"x\\""}'
        decision = self._decision(updated_input=raw)
        self.assertEqual(decision['updatedInput'],
                         {'answer': 'rm -rf $HOME && `id` "x"'})


class TestExitPlanModeCallSite(unittest.TestCase):
    """run_interactive_mode 的 ExitPlanMode 分支：规则与回显的 tool_input
    分别经第四、第五参传给 output_decision"""

    def _run(self, tool_name, perms):
        return _run_call_site(EXIT_PLAN_BLOCK, {
            'TOOL_NAME': tool_name, 'RESPONSE_BEHAVIOR': 'allow',
            'RESPONSE_UPDATED_PERMISSIONS': perms})

    def test_always_allow_passes_permissions_and_tool_input(self):
        self.assertEqual(self._run('ExitPlanMode', PERMS),
                         '5|allow|deny-reason|false|' + PERMS + '|{"plan": "x"}\n')

    def test_plain_allow_passes_tool_input_only(self):
        self.assertEqual(self._run('ExitPlanMode', ''),
                         '5|allow|deny-reason|false||{"plan": "x"}\n')

    def test_other_tool_passes_empty_input(self):
        """非 ExitPlanMode：第五参为空（输出函数不带 updatedInput 字段）"""
        self.assertEqual(self._run('Bash', PERMS),
                         '5|allow|deny-reason|false|' + PERMS + '|\n')


class TestAskUserQuestionCallSite(unittest.TestCase):
    """run_interactive_mode 的 AskUserQuestion 段：回答经第五参透传、
    规则经第四参转交"""

    def _run(self, updated_input, perms):
        return _run_call_site(ASK_QUESTION_BLOCK, {
            'RESPONSE_BEHAVIOR': 'allow', 'RESPONSE_UPDATED_INPUT': updated_input,
            'RESPONSE_UPDATED_PERMISSIONS': perms})

    def test_answer_and_permissions_passed(self):
        self.assertEqual(self._run('{"a": 1}', PERMS),
                         '5|allow|deny-reason|false|' + PERMS + '|{"a": 1}\n')

    def test_no_answer_passes_empty_input(self):
        """无回答：第五参为空（输出函数不带 updatedInput 字段）"""
        self.assertEqual(self._run('', PERMS),
                         '5|allow|deny-reason|false|' + PERMS + '|\n')


if __name__ == '__main__':
    unittest.main()
