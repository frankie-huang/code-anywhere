"""微信问卷答案解析与提交测试（5.2，D1 输入协议）

钉住：编号→value 映射进 form_value（q_{i}_select / q_{i}_custom，与
飞书表单同约定）、单题/多题两种输入形态、custom 的 = 前缀、非法输入
不提交决策只回执指引、部分作答、过期问卷提示、anchor_type 分流。
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from handlers.wechat import answer as wechat_answer  # noqa: E402
from handlers.wechat.answer import parse_answer_text  # noqa: E402
from platforms.models import IMEvent, IMEventKind  # noqa: E402

OWNER = 'own_user@im.wechat'


def _question(idx=0, text='选哪种？', multi=False, options=None):
    """构造一题中立题目结构（ask_question 公共解析层的输出形态）"""
    return {
        'index': idx,
        'question': text,
        'header': 'Q',
        'multi_select': multi,
        'options': options or [
            {'index': 0, 'label': 'Redis', 'description': '独立部署',
             'value': 'redis', 'display': 'Redis - 独立部署'},
            {'index': 1, 'label': '本地缓存', 'description': '进程内',
             'value': 'local', 'display': '本地缓存 - 进程内'},
        ],
    }


SINGLE = [_question()]
MULTI_Q = [_question(0), _question(1, multi=True, options=[
    {'index': 0, 'label': 'A', 'value': 'a', 'display': 'A'},
    {'index': 1, 'label': 'B', 'value': 'b', 'display': 'B'},
    {'index': 2, 'label': 'C', 'value': 'c', 'display': 'C'},
])]


class TestParseSingle(unittest.TestCase):
    """单题（含单选/多选）：裸编号 / 裸 =文本 / 混合 / 多选逗号"""

    def test_bare_number_maps_to_value(self):
        form, err = parse_answer_text('2', SINGLE)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_0_select': 'local'})

    def test_bare_custom(self):
        form, err = parse_answer_text('=用 etcd', SINGLE)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_0_custom': '用 etcd'})

    def test_numeric_custom_requires_prefix(self):
        """纯数字 custom（答案就是「2」）必须加 =，否则被当选项编号"""
        form, _ = parse_answer_text('=2', SINGLE)
        self.assertEqual(form, {'q_0_custom': '2'})
        # 不加 = 的 2 是选项编号，二者结果不同
        form2, _ = parse_answer_text('2', SINGLE)
        self.assertEqual(form2, {'q_0_select': 'local'})

    def test_single_multi_select_bare_values(self):
        """单题多选裸值：渲染侧指引写「直接回复编号，多选用逗号（1,2）」，
        解析须接受（单题题号恒 0 无歧义）——此前被归入行式形态而拒绝"""
        single_multi = [_question(0, multi=True, options=[
            {'index': 0, 'label': 'A', 'value': 'a', 'display': 'A'},
            {'index': 1, 'label': 'B', 'value': 'b', 'display': 'B'},
            {'index': 2, 'label': 'C', 'value': 'c', 'display': 'C'}])]
        form, err = parse_answer_text('2,3', single_multi)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_0_select': ['b', 'c']})
        # 裸混合同样接受
        form2, err2 = parse_answer_text('1,=其他', single_multi)
        self.assertEqual(err2, '')
        self.assertEqual(form2, {'q_0_select': ['a'], 'q_0_custom': '其他'})

    def test_plain_text_rejected(self):
        """无 = 的非编号文本 → 拒（不猜 custom）"""
        form, err = parse_answer_text('随便试试', SINGLE)
        self.assertIsNone(form)
        self.assertIn('选项编号', err)


class TestParseMultiLine(unittest.TestCase):
    """多题/多选：行式 题号: 值"""

    def test_line_style_maps_each(self):
        form, err = parse_answer_text('1: 2', MULTI_Q)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_0_select': 'local'})

    def test_multi_select_comma_values(self):
        """多选逗号分隔 → List[str]"""
        form, err = parse_answer_text('2: 1,3', MULTI_Q)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_1_select': ['a', 'c']})

    def test_mixed_lines_partial_answer(self):
        """部分作答：只答部分题，未作答题不出现在 form_value"""
        form, err = parse_answer_text('1: 1', MULTI_Q)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_0_select': 'redis'})
        self.assertNotIn('q_1_select', form)

    def test_custom_in_line_style(self):
        form, err = parse_answer_text('2: =都要', MULTI_Q)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_1_custom': '都要'})

    def test_multi_select_mixed_with_custom(self):
        """多选编号 + custom 混合（对齐飞书表单：勾选并填写一起提交，
        下游 extract 对多选是追加语义）"""
        form, err = parse_answer_text('2: 1,3,=都要', MULTI_Q)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_1_select': ['a', 'c'],
                                'q_1_custom': '都要'})

    def test_single_select_mixed_with_custom(self):
        """单选编号 + custom 混合：两者都进 form_value（下游覆盖语义，
        custom 优先——与飞书表单一致）"""
        form, err = parse_answer_text('1,=还是算了', SINGLE)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_0_select': 'redis',
                                'q_0_custom': '还是算了'})

    def test_custom_text_may_contain_commas(self):
        """custom 含逗号不被拆段（= 到行尾整段文本）"""
        form, err = parse_answer_text('=Redis,etcd', SINGLE)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_0_custom': 'Redis,etcd'})
        # 混合形态：编号在前，= 后整段（含逗号）归 custom
        form2, err2 = parse_answer_text('2: 1,3,=都要,别的', MULTI_Q)
        self.assertEqual(err2, '')
        self.assertEqual(form2, {'q_1_select': ['a', 'c'],
                                 'q_1_custom': '都要,别的'})

    def test_duplicate_custom_segments_become_text(self):
        """一行两个 = 段：第二个 = 成为 custom 文本的一部分（到行尾语义，
        不报错也不静默截断）"""
        form, err = parse_answer_text('2: 1,=a,=b', MULTI_Q)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_1_select': ['a'],
                                'q_1_custom': 'a,=b'})

    def test_custom_segment_leading(self):
        """= 段在首位：其后整段（含编号样文本）都是 custom（到行尾语义）"""
        form, err = parse_answer_text('2: =都要,1,3', MULTI_Q)
        self.assertEqual(err, '')
        self.assertEqual(form, {'q_1_custom': '都要,1,3'})

    def test_line_without_colon_rejected(self):
        form, err = parse_answer_text('1 2', MULTI_Q)
        self.assertIsNone(form)
        self.assertIn('无法识别', err)


class TestParseValidation(unittest.TestCase):
    """非法输入不提交：错误信息 + 指引"""

    def test_question_out_of_range(self):
        form, err = parse_answer_text('3: 1', MULTI_Q)
        self.assertIsNone(form)
        self.assertIn('没有第 3 题', err)

    def test_option_out_of_range(self):
        form, err = parse_answer_text('5', SINGLE)
        self.assertIsNone(form)
        self.assertIn('没有选项 5', err)

    def test_single_select_rejects_multiple(self):
        """非多选题给多编号 → 拒"""
        form, err = parse_answer_text('1: 1,2', MULTI_Q)
        self.assertIsNone(form)
        self.assertIn('只能给一个选项编号', err)

    def test_duplicate_question_across_lines_rejected(self):
        """同题跨行重复 → 拒（单题裸 1\n2 与行式 1: 1\n1: 2 都不得静默覆盖）"""
        for text, qs in (('1\n2', SINGLE),          # 单题形态：裸编号两行
                         ('1: 1\n1: 2', MULTI_Q)):     # 行式：同题两行
            form, err = parse_answer_text(text, qs)
            self.assertIsNone(form, text)
            self.assertIn('答了多次', err)

    def test_circled_digit_rejected_not_crash(self):
        """①（isdigit 真但 int 抛）→ 正常报错回执，不异常"""
        for text in ('①', '①: 1'):
            form, err = parse_answer_text(text, MULTI_Q if ':' in text else SINGLE)
            self.assertIsNone(form, text)
            self.assertTrue(err, text)

    def test_single_accepts_numbered_custom(self):
        """单题的带题号写法（1: =Redis）与裸写法（=Redis）同义（D1）"""
        form1, _ = parse_answer_text('1: =Redis', SINGLE)
        form2, _ = parse_answer_text('=Redis', SINGLE)
        self.assertEqual(form1, form2)
        self.assertEqual(form1, {'q_0_custom': 'Redis'})

    def test_single_numbered_question_out_of_range(self):
        """单题形态 2: x → 报没有第 2 题（不是格式无法识别）"""
        form, err = parse_answer_text('2: 1', SINGLE)
        self.assertIsNone(form)
        self.assertIn('没有第 2 题', err)

    def test_overlong_digit_string_rejected_not_crash(self):
        """超长数字串（3.11 int 有 4300 位上限）→ 报错不异常"""
        huge = '9' * 4301
        for text, qs in ((huge, SINGLE), (huge + ': 1', MULTI_Q)):
            form, err = parse_answer_text(text, qs)
            self.assertIsNone(form, text)
            self.assertTrue(err, text)

    def test_empty_custom_rejected(self):
        form, err = parse_answer_text('=', SINGLE)
        self.assertIsNone(form)
        self.assertIn('为空', err)

    def test_empty_text_rejected(self):
        form, err = parse_answer_text('  \n ', SINGLE)
        self.assertIsNone(form)
        self.assertIn('为空', err)


class TestHandleAnswer(unittest.TestCase):
    """提交链路：取题目 → 转发 /cb/decision → 回执"""

    def setUp(self):
        self.adapter = mock.MagicMock()
        outbound = mock.patch('handlers.outbound.get_im_adapter',
                              return_value=self.adapter)
        outbound.start()
        self.addCleanup(outbound.stop)
        self.reply = self.adapter.cb_send_message

    def _event(self, text):
        ev = IMEvent(IMEventKind.MESSAGE)
        ev.sender_open_id = OWNER
        ev.text = text
        ev.request_id = 'req-9'
        ev.anchor_type = 'ask_question'
        return ev

    def _questions_store(self, questions):
        store = mock.MagicMock()
        store.get_questions.return_value = questions
        return store

    def test_forwards_answer_action(self):
        """form_value 按 q_{i}_select 约定进 /cb/decision action=answer"""
        with mock.patch('handlers.wechat.answer.MessageSessionStore'
                        '.get_instance',
                        return_value=self._questions_store(SINGLE)), \
             mock.patch('handlers.wechat.answer.forward_via_ws_or_http',
                        return_value={'success': True,
                                      'message': '已收到回答'}) as fwd:
            wechat_answer.handle_answer(self._event('1'),
                                        {'owner_id': OWNER})
        self.assertEqual(fwd.call_args[0][1], '/cb/decision')
        payload = fwd.call_args[0][2]
        self.assertEqual(payload['action'], 'answer')
        self.assertEqual(payload['request_id'], 'req-9')
        self.assertEqual(payload['form_value'], {'q_0_select': 'redis'})
        self.assertIn('已收到回答', self.reply.call_args[0][1])

    def test_invalid_input_not_forwarded(self):
        """非法输入：不提交决策，回执错误 + 格式指引"""
        with mock.patch('handlers.wechat.answer.MessageSessionStore'
                        '.get_instance',
                        return_value=self._questions_store(SINGLE)), \
             mock.patch('handlers.wechat.answer.forward_via_ws_or_http'
                        ) as fwd:
            wechat_answer.handle_answer(self._event('x'),
                                        {'owner_id': OWNER})
        fwd.assert_not_called()
        reply = self.reply.call_args[0][1]
        self.assertIn('选项编号', reply)
        self.assertIn('自定义答案', reply)   # 指引在回执里

    def test_expired_questions_prompts(self):
        """题目过期/丢失 → 提示重新发起，不转发"""
        store = mock.MagicMock()
        store.get_questions.return_value = None
        with mock.patch('handlers.wechat.answer.MessageSessionStore'
                        '.get_instance', return_value=store), \
             mock.patch('handlers.wechat.answer.forward_via_ws_or_http'
                        ) as fwd:
            wechat_answer.handle_answer(self._event('1'),
                                        {'owner_id': OWNER})
        fwd.assert_not_called()
        self.assertIn('过期', self.reply.call_args[0][1])

    def test_single_override_stripped_and_notified(self):
        """单选混合：提交的 form_value 剥离被覆盖的 select，回执带
        覆盖提示（对齐飞书 toast「第 X 题的自定义内容已覆盖选项」）"""
        with mock.patch('handlers.wechat.answer.MessageSessionStore'
                        '.get_instance',
                        return_value=self._questions_store(SINGLE)), \
             mock.patch('handlers.wechat.answer.forward_via_ws_or_http',
                        return_value={'success': True, 'message': ''}) as fwd:
            wechat_answer.handle_answer(self._event('1,=备注'),
                                        {'owner_id': OWNER})
        payload = fwd.call_args[0][2]
        self.assertEqual(payload['form_value'], {'q_0_custom': '备注'})
        reply = self.reply.call_args[0][1]
        self.assertIn('第1题的自定义内容已覆盖选项', reply)

    def test_multi_select_no_override_notification(self):
        """多选混合是追加语义：select 保留提交、回执无覆盖提示"""
        multi_q = [_question(0, multi=True, options=[
            {'index': 0, 'label': 'A', 'value': 'a', 'display': 'A'},
            {'index': 1, 'label': 'B', 'value': 'b', 'display': 'B'}])]
        ev = self._event('1: 1,2,=都要')   # 单题多选也可带题号（裸写法同样支持）
        with mock.patch('handlers.wechat.answer.MessageSessionStore'
                        '.get_instance',
                        return_value=self._questions_store(multi_q)), \
             mock.patch('handlers.wechat.answer.forward_via_ws_or_http',
                        return_value={'success': True, 'message': ''}) as fwd:
            wechat_answer.handle_answer(ev, {'owner_id': OWNER})
        payload = fwd.call_args[0][2]
        self.assertEqual(payload['form_value'],
                         {'q_0_select': ['a', 'b'], 'q_0_custom': '都要'})
        reply = self.reply.call_args[0][1]
        self.assertNotIn('覆盖', reply)

    def test_override_indices_numeric_order(self):
        """覆盖题号数值升序（键序遍历是字符串序，q_10 会排在 q_2 前，
        文案须「第3题、第11题」而非「第11题、第3题」）"""
        form = {'q_10_select': 'x', 'q_10_custom': 'a',
                'q_2_select': 'y', 'q_2_custom': 'b'}
        from handlers.wechat.answer import _apply_custom_overrides
        self.assertEqual(_apply_custom_overrides(form), [2, 10])
        self.assertEqual(list(form), ['q_10_custom', 'q_2_custom'])

    def test_transport_failure_says_unreachable(self):
        """转发失败 → 回调服务不可达（不误报业务语义）"""
        with mock.patch('handlers.wechat.answer.MessageSessionStore'
                        '.get_instance',
                        return_value=self._questions_store(SINGLE)), \
             mock.patch('handlers.wechat.answer.forward_via_ws_or_http',
                        return_value=None):
            wechat_answer.handle_answer(self._event('1'),
                                        {'owner_id': OWNER})
        self.assertIn('不可达', self.reply.call_args[0][1])


class TestEventDispatch(unittest.TestCase):
    """event.py 按 anchor_type 分流（D1：同文本不同锚点语义不同）

    event 分流不查注册等待（等待拦截在 dispatch_inbound，event 只见
    正式流消息）；handle_answer 被各用例 mock、续聊转发的 mock 一律
    返回受理成功形状（status=processing 静默），回执路径不触达，无需
    patch 出站工厂。
    """

    def _event(self, anchor_type, text):
        ev = IMEvent(IMEventKind.MESSAGE)
        ev.sender_open_id = OWNER
        ev.owner_id = OWNER
        ev.text = text
        ev.anchor_type = anchor_type
        return ev

    def test_ask_question_anchor_routes_to_answer(self):
        """ask_question 锚点下的 y 走答案解析，不是决策也不是续聊"""
        ev = self._event('ask_question', 'y')
        with mock.patch('handlers.wechat.event._get_binding',
                        return_value={'owner_id': OWNER}), \
             mock.patch('handlers.wechat.answer.handle_answer') as ha, \
             mock.patch('handlers.wechat.event.forward_via_ws_or_http') as fwd:
            from handlers.wechat import event as wechat_event
            wechat_event.handle_event(ev)
        ha.assert_called_once()
        fwd.assert_not_called()   # 不走续聊转发

    def test_permission_anchor_text_still_continues(self):
        """permission 锚点下非关键词文本仍走续聊（不被问卷分流拦截）"""
        ev = self._event('permission', '换一种方案再跑')
        ev.session_id = 'sess'
        ev.project_dir = '/p'
        ev.match_status = 'ok'
        with mock.patch('handlers.wechat.event._get_binding',
                        return_value={'owner_id': OWNER}), \
             mock.patch('handlers.wechat.answer.handle_answer') as ha, \
             mock.patch('handlers.wechat.event.forward_via_ws_or_http',
                        return_value={'status': 'processing'}) as fwd:
            from handlers.wechat import event as wechat_event
            wechat_event.handle_event(ev)
        ha.assert_not_called()
        self.assertEqual(fwd.call_args[0][1], '/cb/agent/continue')


if __name__ == '__main__':
    unittest.main()
