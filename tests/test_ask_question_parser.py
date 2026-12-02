"""AskUserQuestion 平台无关解析层测试

钉住两件事：
    1. parse_questions 的中立结构（题号/选项号/value 取 label/display 拼接）
    2. render_feishu_elements 的输出格式——飞书卡片渲染逐字节不变是本批
       重构的前提（解析层从 lib/feishu.sh 内嵌 Python 提炼而来）

value 取 label 而非 options[].value 是飞书卡片的既有约定，callback 侧
_extract_answers_from_form_value 据此反查，改动会破坏 answer 链路。
"""

import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'shared'))

from ask_question import (  # noqa: E402
    parse_questions,
    render_feishu_elements,
    render_wechat_text,
)

SCRIPT = os.path.join(ROOT, 'src', 'shared', 'ask_question.py')


class TestParseQuestions(unittest.TestCase):
    """中立结构"""

    def test_index_and_value(self):
        parsed = parse_questions([
            {'question': 'q1', 'header': 'h1',
             'options': [{'label': 'A', 'description': '快'}, {'label': 'B'}]},
        ])
        self.assertEqual(len(parsed), 1)
        q = parsed[0]
        self.assertEqual(q['index'], 0)
        self.assertEqual(q['question'], 'q1')
        self.assertFalse(q['multi_select'])
        self.assertEqual([o['index'] for o in q['options']], [0, 1])
        # value 取 label（飞书 form_value 约定，callback 侧据此反查）
        self.assertEqual([o['value'] for o in q['options']], ['A', 'B'])
        # display 带描述拼接，无描述时等于 label
        self.assertEqual(q['options'][0]['display'], 'A - 快')
        self.assertEqual(q['options'][1]['display'], 'B')

    def test_multi_select_flag(self):
        parsed = parse_questions([{'question': 'q', 'multiSelect': True, 'options': []}])
        self.assertTrue(parsed[0]['multi_select'])

    def test_value_is_label_even_when_option_has_value_field(self):
        """option 自带 value 字段时仍取 label——飞书卡片 select 的 value 存的
        是 label，callback 侧 _extract_answers_from_form_value 据此反查，
        改用 options[].value 会断掉 answer 链路"""
        parsed = parse_questions([
            {'question': 'q', 'options': [{'label': 'A 方案', 'value': 'opt_a'}]},
        ])
        self.assertEqual(parsed[0]['options'][0]['value'], 'A 方案')

    def test_missing_fields_default(self):
        """缺字段取安全默认值，不抛错"""
        parsed = parse_questions([{}])
        self.assertEqual(parsed[0]['question'], '')
        self.assertEqual(parsed[0]['header'], '')
        self.assertEqual(parsed[0]['options'], [])
        self.assertFalse(parsed[0]['multi_select'])

    def test_malformed_question_raises(self):
        """非 dict 题目快速失败——callback 侧 answer 提取对同一份原始 questions
        没有容错，渲染侧静默跳过会造成「卡片发出、答案回传时崩掉」的
        两侧行为分叉（codex review 发现的回归），保持与旧实现一致的失败路径
        """
        with self.assertRaises(ValueError):
            parse_questions(['bad', {'question': 'ok'}])

    def test_malformed_option_raises(self):
        with self.assertRaises(ValueError):
            parse_questions([{'question': 'ok', 'options': ['bad']}])

    def test_non_list_options_raises(self):
        """options 为 null/false/0/字符串等非列表值时快速失败——旧实现此处
        TypeError 崩溃回退终端；静默当作空选项会发出无法作答的空下拉框
        （codex review 发现的 or [] 回归）"""
        for bad in (None, False, 0, 'str', {'a': 1}):
            with self.assertRaises(ValueError):
                parse_questions([{'question': 'ok', 'options': bad}])

    def test_empty_input(self):
        self.assertEqual(parse_questions([]), [])


class TestRenderFeishu(unittest.TestCase):
    """飞书表单元素渲染（格式与既有实现一致）"""

    def _elements(self, questions):
        out = render_feishu_elements(parse_questions(questions))
        # 输出是逗号分隔的 JSON 元素（非数组），模板按文本替换
        return json.loads('[' + out + ']')

    def test_element_sequence(self):
        """每题三元素（题干/选择/自定义），题间加分隔线，末题不加"""
        els = self._elements([
            {'question': 'q1', 'header': 'h1', 'options': [{'label': 'a'}]},
            {'question': 'q2', 'header': 'h2', 'options': [{'label': 'b'}]},
        ])
        tags = [e['tag'] for e in els]
        self.assertEqual(tags, ['markdown', 'select_static', 'input', 'hr',
                                'markdown', 'select_static', 'input'])

    def test_header_format(self):
        """有 header 用「**N. header**（单选）」，空 header 用「**N.**（单选）」

        空 header 时不能出现 `**1. **`（带空格），飞书 Markdown 会显示原始文本
        """
        els = self._elements([
            {'question': 'q1', 'header': 'h1', 'options': []},
            {'question': 'q2', 'header': '', 'multiSelect': True, 'options': []},
        ])
        self.assertEqual(els[0]['content'], '**1. h1**（单选）\nq1')
        self.assertEqual(els[4]['content'], '**2.**（多选）\nq2')

    def test_select_component_and_options(self):
        els = self._elements([
            {'question': 'q', 'header': 'h', 'multiSelect': True,
             'options': [{'label': 'A', 'description': '快'}, {'label': 'B'}]},
        ])
        select = els[1]
        self.assertEqual(select['tag'], 'multi_select_static')
        self.assertEqual(select['name'], 'q_0_select')
        self.assertEqual(select['options'][0]['text']['content'], 'A - 快')
        self.assertEqual(select['options'][0]['value'], 'A')
        self.assertEqual(select['options'][1]['text']['content'], 'B')

    def test_custom_input_placeholder(self):
        """单选与多选的自定义输入框提示文案不同"""
        single = self._elements([{'question': 'q', 'options': []}])
        multi = self._elements([{'question': 'q', 'multiSelect': True, 'options': []}])
        self.assertEqual(single[2]['name'], 'q_0_custom')
        self.assertIn('覆盖本题选项', single[2]['placeholder']['content'])
        self.assertIn('补充自定义内容', multi[2]['placeholder']['content'])

    def test_special_characters_preserved(self):
        """引号/反斜杠/emoji/中文标点原样保留（JSON 转义正确）"""
        els = self._elements([
            {'question': '含"引号"与\\反斜杠', 'header': 'emoji🎉',
             'options': [{'label': '选项 - 带横线', 'description': '描述（括号）'}]},
        ])
        self.assertIn('含"引号"与\\反斜杠', els[0]['content'])
        self.assertIn('emoji🎉', els[0]['content'])
        self.assertEqual(els[1]['options'][0]['text']['content'], '选项 - 带横线 - 描述（括号）')
        self.assertEqual(els[1]['options'][0]['value'], '选项 - 带横线')

    def test_output_snapshot(self):
        """完整输出快照（golden）——固化与旧内嵌实现的对拍结果，任何字符
        级变化（键序/转义/标点）都会被抓住，比字段断言强得多。快照值取自
        提炼前的 lib/feishu.sh 内嵌 Python 对同一输入的实际输出"""
        questions = [
            {'question': '选方案', 'header': '方案',
             'options': [{'label': 'A', 'description': '快'}, {'label': 'B'}]},
            {'question': '补充要求', 'header': '', 'multiSelect': True,
             'options': [{'label': 'X'}, {'label': 'Y', 'description': '带描述'}]},
        ]
        self.assertEqual(
            render_feishu_elements(parse_questions(questions)),
            '{"tag": "markdown", "content": "**1. 方案**（单选）\\n选方案", '
            '"text_align": "left", "text_size": "normal_v2"},'
            '{"tag": "select_static", "name": "q_0_select", '
            '"placeholder": {"tag": "plain_text", "content": "选择回答"}, '
            '"width": "fill", "options": '
            '[{"text": {"tag": "plain_text", "content": "A - 快"}, "value": "A"}, '
            '{"text": {"tag": "plain_text", "content": "B"}, "value": "B"}]},'
            '{"tag": "input", "name": "q_0_custom", "input_type": "text", '
            '"placeholder": {"tag": "plain_text", "content": "或者自定义输入（填写后会覆盖本题选项）"}, '
            '"width": "fill", "margin": "4px 0px 12px 0px"},'
            '{"tag": "hr", "margin": "8px 0px 8px 0px"},'
            '{"tag": "markdown", "content": "**2.**（多选）\\n补充要求", '
            '"text_align": "left", "text_size": "normal_v2"},'
            '{"tag": "multi_select_static", "name": "q_1_select", '
            '"placeholder": {"tag": "plain_text", "content": "选择回答"}, '
            '"width": "fill", "options": '
            '[{"text": {"tag": "plain_text", "content": "X"}, "value": "X"}, '
            '{"text": {"tag": "plain_text", "content": "Y - 带描述"}, "value": "Y"}]},'
            '{"tag": "input", "name": "q_1_custom", "input_type": "text", '
            '"placeholder": {"tag": "plain_text", "content": "可在此补充自定义内容"}, '
            '"width": "fill", "margin": "4px 0px 12px 0px"}'
        )


class TestCli(unittest.TestCase):
    """Shell 侧调用约定：QUESTIONS_JSON 环境变量 + 子命令"""

    def _run(self, command, questions_json):
        env = dict(os.environ, QUESTIONS_JSON=questions_json)
        p = subprocess.run([sys.executable, SCRIPT, command], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True)
        return p.returncode, p.stdout

    def test_render_feishu(self):
        code, out = self._run('render-feishu', '[{"question":"q","options":[{"label":"a"}]}]')
        self.assertEqual(code, 0)
        self.assertIn('q_0_select', out)

    def test_empty_input_exits_nonzero(self):
        """空输入非 0 退出，调用方（feishu.sh）据此判失败回退"""
        code, out = self._run('render-feishu', '[]')
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), '')

    def test_invalid_json_exits_nonzero(self):
        code, _ = self._run('render-feishu', 'not-json')
        self.assertEqual(code, 1)

    def test_malformed_question_exits_nonzero_with_empty_output(self):
        """非 dict 题目：空输出 + 非 0 退出（等价旧实现的崩溃失败路径，
        feishu.sh 据此判失败并回退终端）"""
        code, out = self._run('render-feishu', '["bad", {"question":"ok"}]')
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), '')

    def test_non_list_options_exits_nonzero_with_empty_output(self):
        """options 为 null/false/0：同样空输出 + 非 0 退出，不发出空下拉框"""
        for bad_json in ('null', 'false', '0'):
            code, out = self._run(
                'render-feishu',
                f'[{{"question":"ok","options":{bad_json}}}]')
            self.assertEqual(code, 1, f'options={bad_json} 应失败')
            self.assertEqual(out.strip(), '')

    def test_parse_outputs_neutral_structure(self):
        code, out = self._run('parse', '[{"question":"q","options":[{"label":"a"}]}]')
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed[0]['options'][0]['value'], 'a')

    def test_unknown_command(self):
        code, _ = self._run('bogus', '[]')
        self.assertEqual(code, 2)


class TestRenderWechat(unittest.TestCase):
    """微信编号文本渲染（D1 输入协议的展示面）"""

    def _render(self, questions):
        return render_wechat_text(parse_questions(questions))

    def test_numbering_and_display(self):
        """题号从 1 起、选项编号从 1 起、display 带描述拼接"""
        out = self._render([
            {'question': '选方案', 'header': '方案',
             'options': [{'label': 'A', 'description': '快'}, {'label': 'B'}]},
        ])
        self.assertIn('**1. 方案**（单选）', out)
        self.assertIn('  1. A - 快', out)
        self.assertIn('  2. B', out)
        self.assertNotIn('题号:', out)  # 单题不给行式指引

    def test_empty_header_renders_without_space(self):
        """空 header 不能出现「1. 」（带尾空格）——对齐飞书侧约定"""
        out = self._render([{'question': 'q', 'header': '', 'options': []}])
        self.assertIn('**1.**（单选）', out)
        self.assertNotIn('**1. **', out)

    def test_multi_select_hint(self):
        """含多选题时给行式 + 逗号多选 + = 前缀 的回复指引（D1）"""
        out = self._render([
            {'question': 'q1', 'options': []},
            {'question': 'q2', 'multiSelect': True, 'options': []},
        ])
        self.assertIn('2: 1,3', out)   # 示例必须是合法的行式格式
        self.assertIn('=自定义内容', out)

    def test_multi_question_line_format_hint(self):
        """多题（全单选）给行式 指引：题号: 编号，不给逗号示例"""
        out = self._render([
            {'question': 'q1', 'options': [{'label': 'a'}]},
            {'question': 'q2', 'options': [{'label': 'b'}]},
        ])
        self.assertIn('1: 2', out)
        self.assertNotIn('1,3', out)

    def test_hint_includes_quote_action_prefix(self):
        """指引自带「引用此消息回复作答」前缀（模板尾行已删，引用动作
        语义由指引承载——D1 引用是路由必需）"""
        out = self._render([{'question': 'q', 'options': [{'label': 'a'}]}])
        self.assertIn('引用此消息回复作答：直接回复编号', out)

    def test_single_question_short_hint(self):
        """单题给简短指引（不带行式前缀）——D1 允许裸数字/裸编号"""
        out = self._render([
            {'question': 'q', 'multiSelect': True, 'options': [{'label': 'a'}]},
        ])
        self.assertIn('直接回复编号', out)
        self.assertIn('多选用逗号分隔', out)
        self.assertIn('=自定义内容', out)
        self.assertNotIn('题号:', out)

    def test_single_single_select_hint(self):
        """单题单选：直接回复编号，如 1"""
        out = self._render([
            {'question': 'q', 'options': [{'label': 'a'}, {'label': 'b'}]},
        ])
        self.assertIn('直接回复编号，如 1', out)


if __name__ == '__main__':
    unittest.main()
