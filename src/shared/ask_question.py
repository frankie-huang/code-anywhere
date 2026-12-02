"""AskUserQuestion 题目解析（平台无关）

把 Claude Code 的 questions 数组解析为带编号的中立选项集，供各 IM 平台按
自身形态渲染：飞书构建表单卡片（下拉 + 自定义输入），微信渲染带编号的纯
文本。解析与呈现分离，两侧共用同一份题号/选项语义。

中立结构（parse_questions 的返回值）：

    [
        {
            'index': 0,                 # 题号（0-based，展示时 +1）
            'question': '要用哪种方案',
            'header': '方案选择',
            'multi_select': False,
            'options': [
                {
                    'index': 0,         # 选项号（0-based，展示时 +1）
                    'label': 'A 方案',
                    'description': '更快',
                    'value': 'A 方案',  # 提交进 form_value 的值（= label）
                    'display': 'A 方案 - 更快',   # 带描述的展示文本
                },
            ],
        },
    ]

value 取 label 而非 options[].value——这是飞书卡片既有约定
（src/lib/feishu.sh 的 select_options 用 'value': label），callback 侧
_extract_answers_from_form_value 据此反查，两端必须一致。

相对旧内嵌实现的校验收紧（唯一行为差异，不符合 AskUserQuestion 协议的
输入才会触发）：题目/选项非对象、options 非 list（含 null/false/0/空串/
对象）一律快速失败回退终端。旧行为是分裂的——不可迭代值崩溃回退、可迭代
值（如空串）发出仅剩自定义输入框的卡片；统一为一致的快速失败，语义更
可预测。

用法：
    # Shell 侧（渲染时）
    QUESTIONS_JSON='[...]' python3 src/shared/ask_question.py render-feishu

    # Python 侧
    from ask_question import parse_questions
"""

import json
import os
import sys
from typing import Any, Dict, List


def parse_questions(questions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """questions 数组 → 带编号的中立选项集

    Args:
        questions: Claude Code AskUserQuestion 的 questions 数组

    Returns:
        中立结构列表（见模块 docstring）

    Raises:
        ValueError: 题目或选项不是 dict——调用方（feishu.sh 的表单构建）据
            非零退出回退终端；callback 侧的 answer 提取对同一份原始 questions
            也没有容错，渲染侧静默跳过会造成「卡片发出、答案回传时崩掉」
            的两侧行为分叉，故保持快速失败
    """
    parsed: List[Dict[str, Any]] = []
    for i, q in enumerate(questions):
        if not isinstance(q, dict):
            raise ValueError(f'question[{i}] is not an object')

        options_raw = q.get('options', [])
        if not isinstance(options_raw, list):
            # null/false/0 等非列表值快速失败——旧实现此处 TypeError 崩溃、
            # feishu.sh 判空回退终端；静默当作空选项会发出无法作答的空下拉框
            raise ValueError(
                f'question[{i}].options is not a list')

        options: List[Dict[str, Any]] = []
        for j, opt in enumerate(options_raw):
            if not isinstance(opt, dict):
                raise ValueError(
                    f'question[{i}].options[{j}] is not an object')
            label = opt.get('label', '')
            desc = opt.get('description', '')
            options.append({
                'index': j,
                'label': label,
                'description': desc,
                'value': label,
                'display': f'{label} - {desc}' if desc else label,
            })

        parsed.append({
            'index': i,
            'question': q.get('question', ''),
            'header': q.get('header', ''),
            'multi_select': bool(q.get('multiSelect', False)),
            'options': options,
        })
    return parsed


def _load_questions_from_env() -> List[Dict[str, Any]]:
    """从 QUESTIONS_JSON 环境变量读取（Shell 侧调用约定）"""
    try:
        data = json.loads(os.environ.get('QUESTIONS_JSON', '[]'))
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def render_feishu_elements(parsed: List[Dict[str, Any]]) -> str:
    """中立结构 → 飞书表单元素（逗号分隔的 JSON，非数组）

    输出用于模板 {{ask_question_form_elements}} 的文本替换，格式与
    元素细节保持与既有实现逐字节一致。
    """
    elements: List[Dict[str, Any]] = []
    total = len(parsed)

    for q in parsed:
        i = q['index']
        multi_select = q['multi_select']
        header = q['header']

        # 1. 问题标题 (序号 + header + 单选/多选标识 + question)
        type_tag = '多选' if multi_select else '单选'
        # 注意: 空 header 时不能用 **1. **（有空格），飞书 Markdown 会直接显示原始文本而非粗体
        header_part = (f'**{i + 1}. {header}**（{type_tag}）' if header
                       else f'**{i + 1}.**（{type_tag}）')
        question_content = header_part + '\n' + q['question']

        elements.append({
            'tag': 'markdown',
            'content': question_content,
            'text_align': 'left',
            'text_size': 'normal_v2'
        })

        # 2. 下拉选择
        select_options = [
            {
                'text': {'tag': 'plain_text', 'content': opt['display']},
                'value': opt['value']
            }
            for opt in q['options']
        ]

        select_tag = 'multi_select_static' if multi_select else 'select_static'
        elements.append({
            'tag': select_tag,
            'name': f'q_{i}_select',
            'placeholder': {'tag': 'plain_text', 'content': '选择回答'},
            'width': 'fill',
            'options': select_options
        })

        # 3. 自定义输入框
        custom_placeholder = ('或者自定义输入（填写后会覆盖本题选项）' if not multi_select
                              else '可在此补充自定义内容')
        elements.append({
            'tag': 'input',
            'name': f'q_{i}_custom',
            'input_type': 'text',
            'placeholder': {'tag': 'plain_text', 'content': custom_placeholder},
            'width': 'fill',
            'margin': '4px 0px 12px 0px'
        })

        # 4. 分隔线（最后一个问题不加）
        if i < total - 1:
            elements.append({
                'tag': 'hr',
                'margin': '8px 0px 8px 0px'
            })

    return ','.join(json.dumps(e, ensure_ascii=False) for e in elements)


def render_wechat_text(parsed: List[Dict[str, Any]]) -> str:
    """中立结构 → 微信编号文本（题号 + 题干 + 编号选项 + 回复格式指引）

    选项编号即 D1 输入协议的「值」：单题裸数字（如 2），多题行式
    `题号: 值`（如 `1: 2`）；custom 答案用 `题号: =文本` 前缀区分纯数字。
    """
    lines: List[str] = []
    total = len(parsed)
    multi_any = any(q['multi_select'] for q in parsed)

    for q in parsed:
        i = q['index']
        header = q['header']
        head = f'**{i + 1}. {header}**' if header else f'**{i + 1}.**'
        lines.append(f'{head}（{"多选" if q["multi_select"] else "单选"}）')
        lines.append(q['question'])
        for opt in q['options']:
            lines.append(f'  {opt["index"] + 1}. {opt["display"]}')
        if i < total - 1:
            lines.append('')

    # D1 输入协议：多题一律行式 `题号: 值`；单题才允许裸数字/裸编号。
    # 指引统一在此生成（模板不含协议知识），三种题型都给用户作答提示
    lines.append('')
    if total > 1:
        if multi_any:
            lines.append('引用此消息回复作答：每行 题号: 编号（多选用逗号分隔，如 2: 1,3）；自定义答案用 = 前缀（如 1: =自定义内容）')
        else:
            lines.append('引用此消息回复作答：每行 题号: 编号（如 1: 2）；自定义答案用 = 前缀（如 2: =自定义内容）')
    elif multi_any:
        lines.append('引用此消息回复作答：直接回复编号，多选用逗号分隔（如 1,2）；自定义答案用 = 前缀（如 =自定义内容）')
    else:
        lines.append('引用此消息回复作答：直接回复编号，如 1；自定义答案用 = 前缀（如 =自定义内容）')
    return chr(10).join(lines)


def main() -> int:
    """CLI 入口：按子命令输出对应平台的渲染结果"""
    command = sys.argv[1] if len(sys.argv) > 1 else ''
    questions = _load_questions_from_env()

    if command == 'render-feishu':
        if not questions:
            # 空输入打印空行（旧版此路径 exit 0，但 feishu.sh 以输出为空判
            # 失败，最终行为一致）；这里显式返回 1 让退出码与语义一致
            print('')
            return 1
        try:
            print(render_feishu_elements(parse_questions(questions)))
        except ValueError as e:
            # 非法结构（题目/选项非对象）同样按失败退出，对齐既有实现的
            # 快速失败路径（AttributeError 崩溃 → 空输出 → feishu.sh 判失败）
            sys.stderr.write(f'invalid questions: {e}\n')
            print('')
            return 1
        return 0

    if command == 'render-wechat':
        if not questions:
            print('')
            return 1
        try:
            print(render_wechat_text(parse_questions(questions)))
        except ValueError as e:
            sys.stderr.write(f'invalid questions: {e}\n')
            print('')
            return 1
        return 0

    if command == 'parse':
        # 供调试与测试对拍：输出中立结构（微信侧同时作为上送网关的题目 schema）
        print(json.dumps(parse_questions(questions), ensure_ascii=False))
        return 0

    sys.stderr.write('usage: ask_question.py {render-feishu|render-wechat|parse}\n')
    return 2


if __name__ == '__main__':
    sys.exit(main())
