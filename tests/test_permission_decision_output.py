"""permission.sh 决策输出函数：updatedInput 与 updatedPermissions 共存。

钉住 ExitPlanMode 审批走 updatedInput 分支时「始终允许」的权限规则不被
丢弃（Claude hook 协议：始终允许 = behavior allow + updatedPermissions，
与 updatedInput 可同时存在；Codex 对两者均不支持，降级为纯 behavior）。
两个层面各钉一次：输出函数能把两者同时写进 decision；调用点把规则
传进了输出函数（洞在调用点漏传参数，不在输出函数）。

permission.sh 主逻辑在文件尾直接执行，无法整体 source，按函数名 /
锚点行提取目标片段后注入 stub 执行。
"""
import json
import os
import re
import subprocess
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'src', 'hooks', 'permission.sh')

# Claude hook 协议的 updatedPermissions：PermissionUpdate[]，与 CLI 在 hook
# 输入里给的 permission_suggestions 同形（Server 原样透传）
PERMS = ('[{"type": "addRules", "rules": [{"toolName": "ExitPlanMode", '
         '"ruleContent": "x"}], "behavior": "allow", '
         '"destination": "localSettings"}]')


def _extract_function(name):
    """按函数名提取定义，到独占一行的顶格 } 结束（函数体内的 } 都带缩进
    或跟有其他字符，不会独占一行）
    """
    with open(SCRIPT) as f:
        text = f.read()
    # 正则含 { }，f-string 需写成 {{ 与 \}}，拼接更直白
    match = re.search('^' + re.escape(name) + r'\(\) \{\n.*?^\}[ \t]*$',
                      text, re.S | re.M)
    assert match, f'function not found: {name}'
    return match.group(0)


def _extract_exit_plan_block():
    """提取 run_interactive_mode 内的 ExitPlanMode 决策分支：从 local 声明
    到外层 fi。终点锚定 else 分支的 output_decision 行——内外两层 fi 同
    缩进，不能取第一个 fi
    """
    with open(SCRIPT) as f:
        text = f.read()
    match = re.search(
        r'        local exit_plan_input=""\n.*?'
        r'^            output_decision "\$RESPONSE_BEHAVIOR"[^\n]*\n        fi[ \t]*$',
        text, re.S | re.M)
    assert match, 'exit plan block not found'
    return match.group(0)


def _run_bash(code, env, argv=()):
    """bash -c 执行注入片段，argv 作为 "$@" 传入"""
    return subprocess.run(
        ['/bin/bash', '-c', code, 'test'] + list(argv), cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)


class TestDecisionWithUpdatedInput(unittest.TestCase):

    def _run(self, argv, agent_type='claude'):
        # stub log（函数内调用），codex 分支依赖的 output_decision 一并提取
        prelude = 'log() { :; }\n'
        code = (prelude + _extract_function('output_decision') + '\n'
                + _extract_function('output_decision_with_updated_input')
                + '\noutput_decision_with_updated_input "$@"\n')
        env = dict(os.environ, AGENT_TYPE=agent_type,
                   JSON_HAS_JQ='false', JSON_HAS_PYTHON3='false')
        return _run_bash(code, env, argv)

    def test_updated_input_only(self):
        """无规则时输出与此前一致（不含 updatedPermissions 键）"""
        result = self._run(['allow', '{"plan": "x"}', ''])
        self.assertEqual(result.returncode, 0)
        decision = json.loads(result.stdout)['hookSpecificOutput']['decision']
        self.assertEqual(decision, {'behavior': 'allow',
                                   'updatedInput': {'plan': 'x'}})

    def test_updated_input_with_permissions(self):
        """始终允许 + updatedInput：规则一并输出，CLI 才能持久化"""
        result = self._run(['allow', '{"plan": "x"}', PERMS])
        self.assertEqual(result.returncode, 0)
        decision = json.loads(result.stdout)['hookSpecificOutput']['decision']
        self.assertEqual(decision['behavior'], 'allow')
        self.assertEqual(decision['updatedInput'], {'plan': 'x'})
        self.assertEqual(decision['updatedPermissions'], json.loads(PERMS))

    def test_codex_degrades_to_plain_behavior(self):
        """Codex：updatedInput 与 updatedPermissions 均不支持，降级纯 behavior"""
        result = self._run(['allow', '{"plan": "x"}', PERMS], agent_type='codex')
        self.assertEqual(result.returncode, 0)
        decision = json.loads(result.stdout)['hookSpecificOutput']['decision']
        self.assertEqual(decision, {'behavior': 'allow'})

    def test_shell_metacharacters_in_updated_input_pass_through(self):
        """updated_input 含 $ / 反引号 / 转义引号（问卷自定义输入可能带）：
        只经一轮变量展开，值原样透传不被二次解释"""
        raw = '{"answer": "rm -rf $HOME && `id` \\"x\\""}'
        result = self._run(['allow', raw, ''])
        self.assertEqual(result.returncode, 0)
        decision = json.loads(result.stdout)['hookSpecificOutput']['decision']
        self.assertEqual(decision['updatedInput'],
                         {'answer': 'rm -rf $HOME && `id` "x"'})


class TestExitPlanModeCallSite(unittest.TestCase):
    """run_interactive_mode 的 ExitPlanMode 分支：规则须随 updatedInput 一并
    传给输出函数"""

    def _run(self, tool_name, perms):
        """分支片段含 local，包进函数执行；stub json_get_object 与两个输出
        函数，返回 stub 收到的转交内容（updated_input:<第三参> 或
        decision:<第四参>，据此区分走了哪个分支）"""
        prelude = (
            "json_get_object() { printf '%s' '{\"plan\": \"x\"}'; }\n"
            'output_decision_with_updated_input() { printf "updated_input:%s\\n" "$3"; }\n'
            'output_decision() { printf "decision:%s\\n" "$4"; }\n'
        )
        code = prelude + '_block() {\n' + _extract_exit_plan_block() + '\n}\n_block\n'
        env = dict(os.environ, TOOL_NAME=tool_name, RESPONSE_BEHAVIOR='allow',
                   RESPONSE_UPDATED_PERMISSIONS=perms)
        result = _run_bash(code, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_always_allow_passes_permissions_alongside_updated_input(self):
        self.assertEqual(self._run('ExitPlanMode', PERMS),
                         'updated_input:' + PERMS + '\n')

    def test_plain_allow_passes_empty_permissions(self):
        self.assertEqual(self._run('ExitPlanMode', ''), 'updated_input:\n')

    def test_other_tool_routes_to_output_decision(self):
        """非 ExitPlanMode：不走 updatedInput 分支，规则经 output_decision 转交"""
        self.assertEqual(self._run('Bash', PERMS), 'decision:' + PERMS + '\n')


if __name__ == '__main__':
    unittest.main()
