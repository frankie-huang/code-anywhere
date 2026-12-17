"""wechat.sh 模板渲染：后处理语义、失败传播与发送前判空。

render_wechat_template 的后处理（压缩 3+ 连续空行为 2 个、去尾部空行）
2026-09 起用的 sed 写法是 GNU 扩展，busybox / BSD sed 下整段输出为空且
退出码被覆盖（2026-12-05 改纯 awk + 失败传播 + 发送前判空）。本文件在
当前环境钉住这三件事；方言回归的防线是 CLAUDE.md 跨平台表（含 busybox
/ BSD sed 的实测结论），单测覆盖不到非 GNU 环境。

wechat.sh 顶层有配置读取与库引入，按函数名提取目标函数后注入 stub 执行。
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'src', 'lib', 'wechat.sh')


def _extract_function(name):
    """按函数名提取定义，到独占一行的顶格 } 结束"""
    with open(SCRIPT, encoding='utf-8') as f:
        text = f.read()
    match = re.search('^' + re.escape(name) + r'\(\) \{\n.*?^\}[ \t]*$',
                      text, re.S | re.M)
    assert match, 'function not found: ' + name
    return match.group(0)


def _run(code, env_overrides, argv=()):
    """bash -s 执行注入片段，argv 作为 "$@"；剔除可能干扰的 WCT_* /
    TEMPLATE_* 环境变量。片段含中文注释，经 stdin 以 UTF-8 喂入——C locale
    下 argv 按 ASCII 编码会崩；输出手动解码"""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(('WCT_', 'TEMPLATE_'))}
    env.update(env_overrides)
    result = subprocess.run(
        ['/bin/bash', '-s'] + list(argv), input=code.encode('utf-8'),
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    result.stdout = result.stdout.decode('utf-8', 'replace')
    result.stderr = result.stderr.decode('utf-8', 'replace')
    return result


RENDER_PRELUDE = 'log_error() { :; }\nget_template_variant() { echo default; }\n'


class TestRenderPostProcess(unittest.TestCase):
    """render_wechat_template：空行压缩、尾部空行删除、失败传播"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def _write(self, template):
        with open(os.path.join(self.tmp, 't.txt'), 'w', encoding='utf-8') as f:
            f.write(template)

    def _render(self, argv=()):
        code = (RENDER_PRELUDE + _extract_function('render_wechat_template')
                + '\nrender_wechat_template t "$@"\n')
        result = _run(code, {'WECHAT_TEMPLATE_DIR': self.tmp}, argv)
        return result.returncode, result.stdout

    def test_collapses_3_plus_blank_lines_to_2(self):
        self._write('a\n\n\n\n\nb\n')
        self.assertEqual(self._render(), (0, 'a\n\n\nb'))

    def test_keeps_2_blank_lines(self):
        self._write('a\n\n\nb\n')
        self.assertEqual(self._render(), (0, 'a\n\n\nb'))

    def test_strips_trailing_blank_lines(self):
        self._write('a\n\n\n\n')
        self.assertEqual(self._render(), (0, 'a'))

    def test_variable_substitution_then_postprocess(self):
        self._write('标题 {{name}}\n\n\n\n\n正文\n\n\n')
        rc, out = self._render(['name=x'])
        self.assertEqual((rc, out), (0, '标题 x\n\n\n正文'))

    def test_empty_template_renders_empty(self):
        self._write('')
        self.assertEqual(self._render(), (0, ''))

    POSTPROCESS_AWK = (
        """awk '{ if ($0 == "") { bl++; next } for (i = 1; i <= (bl > 2 ? 2 : bl); """
        """i++) print ""; bl = 0; print }'""")

    def test_postprocess_failure_propagates(self):
        """后处理 awk 失败 → 返回 1，不被末尾 printf 覆盖成 0"""
        self._write('x\n')
        original = _extract_function('render_wechat_template')
        assert self.POSTPROCESS_AWK in original
        fn = original.replace(self.POSTPROCESS_AWK, "awk '{ exit 2 }'")
        code = RENDER_PRELUDE + fn + '\nrender_wechat_template t\n'
        result = _run(code, {'WECHAT_TEMPLATE_DIR': self.tmp})
        self.assertEqual((result.returncode, result.stdout), (1, ''))

    def test_substitution_failure_propagates(self):
        """变量替换 awk 失败 → 返回 1"""
        self._write('x\n')
        fn = _extract_function('render_wechat_template').replace(
            """awk '
        {
            k = ENVIRON""", """awk '
        {
            exit 3
            k = ENVIRON""")
        code = RENDER_PRELUDE + fn + '\nrender_wechat_template t a=b\n'
        result = _run(code, {'WECHAT_TEMPLATE_DIR': self.tmp})
        self.assertEqual((result.returncode, result.stdout), (1, ''))

    def test_template_vars_not_leaked_into_shell(self):
        """模板键值只注入 awk 进程：渲染后当前 shell 无 WCT_* 残留"""
        self._write('{{a}}\n')
        code = (RENDER_PRELUDE + _extract_function('render_wechat_template')
                + '\nrender_wechat_template t a=b >/dev/null; env | grep -c "^WCT_" || true\n')
        result = _run(code, {'WECHAT_TEMPLATE_DIR': self.tmp})
        self.assertEqual(result.stdout.strip(), '0')


class TestSendGuards(unittest.TestCase):
    """三个发送函数的判空：构建失败或文本为空 → 返回 1，不调 send_wechat_text"""

    def _run_fn(self, call, build_rc, build_out):
        code = (
            'log_error() { :; }\n'
            'send_wechat_text() { echo "SENT:$1:${#2}"; return 0; }\n'
            + _extract_function('_wechat_send_permission_notification') + '\n'
            + _extract_function('_wechat_send_ask_question') + '\n'
            + _extract_function('_wechat_send_stop_notification') + '\n'
            + '_build_wechat_permission_text() { printf %s "' + build_out + '"; return ' + str(build_rc) + '; }\n'
            + '_build_wechat_stop_text() { printf %s "' + build_out + '"; return ' + str(build_rc) + '; }\n'
            + '_build_wechat_ask_question_text() { printf %s "' + build_out + '"; return ' + str(build_rc) + '; }\n'
            + call + '\n')
        result = _run(code, {'SESSION_ID': 's1'})
        return result.returncode, result.stdout

    def test_empty_text_blocks_send(self):
        for call in ('_wechat_send_permission_notification',
                     '_wechat_send_stop_notification x y',
                     '_wechat_send_ask_question "[{}]"'):
            with self.subTest(call=call):
                self.assertEqual(self._run_fn(call, 0, ''), (1, ''))

    def test_build_failure_blocks_send(self):
        for call in ('_wechat_send_permission_notification',
                     '_wechat_send_stop_notification x y',
                     '_wechat_send_ask_question "[{}]"'):
            with self.subTest(call=call):
                self.assertEqual(self._run_fn(call, 1, ''), (1, ''))

    def test_nonempty_text_sends(self):
        """permission / stop：文本非空照发（ask_question 成功路径还要解析
        questions，走 python，不在此处）"""
        self.assertEqual(self._run_fn('_wechat_send_permission_notification', 0, 'hello'),
                         (0, 'SENT:permission:5\n'))
        self.assertEqual(self._run_fn('_wechat_send_stop_notification x y', 0, 'hello'),
                         (0, 'SENT:stop:5\n'))


if __name__ == '__main__':
    unittest.main()
