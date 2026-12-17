"""微信问卷答案解析与提交（D1 输入协议，ask_question 锚点下生效）

用户引用问卷通知回复的文本，按编号协议映射为选项 value、组装
form_value（q_{i}_select / q_{i}_custom，与飞书卡片表单同一约定），
转发 /cb/decision action=answer——callback 的
_extract_answers_from_form_value 零改动，answer 语义单点维护。

输入协议（仅 ask_question 锚点，锚点类型由 adapter 的 anchor_type 给出），
分两层——行归一化决定要不要题号，值语法对每行解析、与问卷形态无关：

行归一化（一行 = 一题的答案）：
- 单题（无论是否多选）：可裸值（`2` = 该题第 2 个选项、`2,3` = 多选），
  也可带题号（`1: 2` 与 `2` 同义）
- 多题：必须带题号（每行 `题号: 值`，如 `3: 1,3`）
- 同题多行报错（合并到一行，多选用逗号）

值语法（对每行的值，两种形态同一套）：
- 逗号分段：数字段 = 选项编号（1-based；多选题可多个，单选至多 1 个）
- `=` 段开启**到行尾**的自定义文本——编号写在 = 之前，= 之后可含逗号
  （`=Redis,etcd` 整段是 custom）
- 编号与 custom 可混合（`1,=备注`、`2: 1,3,=都要,别的`）：多选时
  custom 追加到选项后，单选时覆盖选项（提交时剥离被覆盖的 select，
  与飞书表单提交语义一致）

其余约束：
- 非法输入（题号/选项越界、非多选多编号、无 = 的非编号文本）：不提交
  决策，回执指出错误并重发格式指引
- 部分作答允许——未作答题不出现在 form_value（callback 遍历全部
  questions，缺失键最终产出空串答案，与飞书表单未选行为一致）

题目元数据经 /gw/wechat/send 上送、按 "{owner_id}:questions:{request_id}"
持久化（过期天数与锚点一致），见 MessageSessionStore.save_questions。
"""

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from handlers.outbound import reply_text
from platforms.models import IMEvent
from services.callback_client import forward_via_ws_or_http
from stores.message_session_store import MessageSessionStore

logger = logging.getLogger(__name__)

# Unicode 十进制数字（Nd 类别）——'①'.isdigit() 为真但 int() 抛
# ValueError，须用本式先验后转；长度闸挡掉超长数字串（3.11 起 int()
# 有 4300 位上限，超长串即使 Nd 也抛 ValueError）
_MAX_NUM_LEN = 4
_NUM_RE = re.compile(rf'\d{{1,{_MAX_NUM_LEN}}}')

# 行式条目「题号: 值」
_LINE_RE = re.compile(rf'^(\d{{1,{_MAX_NUM_LEN}}})\s*:\s*(.+)$')

# 格式指引（非法输入回执时重发；单题与多题形态不同，由 _format_guide 组装）
GUIDE_SINGLE = ('直接回复选项编号（如 2，多选用逗号分隔如 1,2）；'
               '自定义答案用 =开头（如 =Redis），可与编号混合'
               '（如 1,=备注）')
GUIDE_MULTI = ('逐行回复，每行「题号: 选项编号」（如 1: 2）；多选用逗号'
               '（如 2: 1,3）；自定义答案用 =开头（如 2: =Redis），可与'
               '编号混合（如 2: 1,3,=其他）')


def handle_answer(event: IMEvent, binding: Dict[str, Any]) -> None:
    """问卷答案入口：取题目 → 解析 → 转发决策 → 回执

    由 event.py 按 anchor_type == 'ask_question' 分流进入；questions
    过期/丢失时按残留契约提示重发。
    """
    msg_store = MessageSessionStore.get_instance()
    questions = msg_store.get_questions(
        f'{event.sender_open_id}:questions:{event.request_id}') if msg_store else None
    if not questions:
        # 题目元数据过期/丢失（问卷已过期或落盘失败残留）：无法映射
        reply_text('问卷已过期或不可用。请让 Agent 重新发起提问。', event.sender_open_id)
        return

    form_value, error = parse_answer_text(event.text, questions)
    if form_value is None:
        guide = _format_guide(questions)
        reply_text(f'⚠️ {error}{chr(10)}{chr(10)}{guide}', event.sender_open_id)
        return

    # 单选题 custom 覆盖 select：剥离被覆盖的 select 再提交 + 回执提示
    # （对齐飞书 card_action 的 _apply_custom_overrides + toast 文案；
    #   多选是追加语义不存在覆盖）
    overridden = _apply_custom_overrides(form_value)

    resp = forward_via_ws_or_http(binding, '/cb/decision', {
        'action': 'answer',
        'request_id': event.request_id,
        'form_value': form_value,
    }, timeout=5)

    if resp is None:
        reply_text('⚠️ 回调服务不可达，请检查服务状态', event.sender_open_id)
        return
    if resp.get('success'):
        message = str(resp.get('message', '')) or '✅ 已提交回答'
        if overridden:
            nums = '、'.join(f'第{i + 1}题' for i in overridden)
            message += f'（{nums}的自定义内容已覆盖选项）'
        reply_text(message, event.sender_open_id)
        logger.info("[wechat] answer for %s delivered",
                    event.request_id[:12])
    else:
        error_msg = str(resp.get('message', '')) or '提交失败'
        reply_text(f'⚠️ {error_msg}', event.sender_open_id)


def parse_answer_text(text: str,
                      questions: List[Dict[str, Any]]
                      ) -> Tuple[Optional[Dict[str, Any]], str]:
    """解析答案文本为 form_value（q_{i}_select / q_{i}_custom）

    Returns:
        (form_value, '')：成功（可为部分作答，dict 可能只含部分题）
        (None, error)：非法输入，error 供回执
    """
    single = len(questions) == 1
    lines = [ln.strip() for ln in (text or '').splitlines() if ln.strip()]
    if not lines:
        return None, '回复内容为空'

    # 行归一化：单题形态允许裸值（=文本 / 编号），带题号写法（1: 值）
    # 两种形态通用（D1：单题裸写是简写）
    entries: List[Tuple[int, str]] = []
    for ln in lines:
        m = _LINE_RE.match(ln)
        if m:
            entries.append((int(m.group(1)) - 1, m.group(2).strip()))
        elif single:
            entries.append((0, ln))
        else:
            return None, f'输入格式无法识别：{ln[:30]}'

    form_value: Dict[str, Any] = {}
    seen: set = set()
    for q_idx, value in entries:
        if q_idx < 0 or q_idx >= len(questions):
            return None, f'没有第 {q_idx + 1} 题（共 {len(questions)} 题）'
        if q_idx in seen:
            # 同题跨行重复：静默覆盖会让前一次选择丢失（单题裸 1\n2 与
            # 行式 1: 1\n1: 2 同罪）——合并到一行、多选用逗号
            return None, (f'第 {q_idx + 1} 题答了多次，请合并到一行'
                          f'（多选用逗号分隔）')
        seen.add(q_idx)
        question = questions[q_idx]
        options = question.get('options') or []
        multi = bool(question.get('multi_select'))

        # 逗号分段解析：数字段=选项编号（1-based，多选）；= 段开启**到
        # 行尾**的自定义文本（custom 可含逗号——"Redis,etcd 都要"不能被
        # 拆段；想给编号就写在 = 之前）。混合提交下游 extract 对多选是
        # 追加、单选是覆盖，与飞书表单的提交语义一致
        parts = value.split(',')
        values: List[str] = []
        custom = ''
        for i, part in enumerate(parts):
            num = part.strip()
            if num.startswith('='):
                # = 之后整段（含逗号）归 custom，不再分段
                custom = ','.join(parts[i:]).lstrip()[1:].strip()
                if not custom:
                    return None, f'第 {q_idx + 1} 题的自定义答案为空'
                break
            if not _NUM_RE.fullmatch(num):
                return None, (f'第 {q_idx + 1} 题的答案「{num[:20]}」不是'
                              f'选项编号；自定义答案请用 =开头')
            opt_idx = int(num) - 1
            if opt_idx < 0 or opt_idx >= len(options):
                return None, f'第 {q_idx + 1} 题没有选项 {num}'
            values.append(str((options[opt_idx] or {}).get('value', '')))
        if not values and not custom:
            return None, f'第 {q_idx + 1} 题没有可识别的答案'
        if not multi and len(values) > 1:
            return None, f'第 {q_idx + 1} 题不是多选题，只能给一个选项编号'
        if values:
            form_value[f'q_{q_idx}_select'] = values if multi else values[0]
        if custom:
            form_value[f'q_{q_idx}_custom'] = custom

    if not form_value:
        return None, '未识别到任何答案'
    return form_value, ''


def _apply_custom_overrides(form_value: Dict[str, Any]) -> List[int]:
    """单选题 custom 覆盖 select：就地剥离被覆盖的 q_{i}_select，返回
    被覆盖题号（0-based 升序）

    判定与文案对齐飞书 card_action 的 _apply_custom_overrides：单选
    （select 为 str 且非空）同时有非空 custom 才算覆盖；多选（list）是
    追加语义不存在覆盖。剥离后提交使生效答案与提交内容一致（下游
    extract 的覆盖语义与之一致）。
    """
    overridden = []
    for key in sorted(form_value):
        if not (key.startswith('q_') and key.endswith('_select')):
            continue
        idx_part = key[len('q_'):-len('_select')]
        if not idx_part.isdigit():
            continue
        value = form_value[key]
        if isinstance(value, list) or not value:
            continue
        if form_value.get(f'q_{idx_part}_custom'):
            overridden.append(int(idx_part))
            del form_value[key]
    # 数值升序（与飞书一致）：键序遍历是字符串序，q_10 会排在 q_2 前
    return sorted(overridden)


def _format_guide(questions: List[Dict[str, Any]]) -> str:
    """按题目形态给对应的格式指引（与渲染侧 ask_question.py 的文案
    形态判定一致：单题给裸值指引，多题给行式指引）"""
    return GUIDE_SINGLE if len(questions) == 1 else GUIDE_MULTI
