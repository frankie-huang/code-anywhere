"""supplement_last_message 单元测试

函数原住自执行的 hooks/stop.sh（无常规测试入口），抽出为 lib/transcript.sh
共享库后纳入单测。钉住 2026-10-01 修复的两个回归点：
    - 中文块边界幂等：旧实现经 jq -R -s 管道传入两输入，本机 jq 的
      raw-stdin 路径在特定长度处把多字节字符切坏成 U+FFFD，污染后的
      texts[-1] 与干净 last_msg 判「不同」→ 重复追加（Stop 卡片两段
      几乎全同、前者乱码的根因）
    - ESC 空响应兜底：旧实现 json_escape 手工拼接 JSON 未覆盖 ESC 等
      控制字符，畸形 JSON 令下游解析失败、正文全丢
其余为既有行为契约（追加、空白归一化、纯空白不追加、缩进保留），
jq 与 python 双分支逐一验证等价。
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))


class TestSupplementLastMessage(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        # 长度布局见 test_long_chinese_idempotent_no_fffd 的说明，勿随手改
        self._long_text = 'x' + (
            '调度系统核心机制说明。观察者模式解耦事件的产生与消费，'
            '生产者只管投递，消费者按需订阅，二者通过注册表建立关联。\n\n'
        ) * 70

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _run_supplement(self, response_json, last_msg, use_jq):
        """source 共享库后直调 supplement_last_message，返回输出 JSON

        use_jq=False 时强制 python 分支（覆盖 JSON_HAS_JQ）；两输入经
        临时文件传入，避免测试自身的 argv 长度边界干扰被测行为
        """
        resp_file = os.path.join(self._tmpdir, 'resp.json')
        last_file = os.path.join(self._tmpdir, 'last.txt')
        with open(resp_file, 'w', encoding='utf-8') as f:
            f.write(response_json)
        with open(last_file, 'w', encoding='utf-8', newline='') as f:
            f.write(last_msg)
        jq_flag = 'true' if use_jq else 'false'
        quoted_resp = shlex.quote(resp_file)
        quoted_last = shlex.quote(last_file)
        script = (
            f'source src/lib/transcript.sh\n'
            f'JSON_HAS_JQ={jq_flag}\n'
            f'supplement_last_message "$(< {quoted_resp})" "$(< {quoted_last})" sid-test\n'
        )
        result = subprocess.run(
            ['bash', '-c', script],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=30, cwd=ROOT)
        self.assertTrue(result.stdout.strip(),
                        f'supplement 输出为空: stderr={result.stderr[:200]}')
        return json.loads(result.stdout)

    def _branches(self):
        """双分支遍历：jq/python 都验证等价，jq 不可用的机器只跑 python 分支"""
        return [True, False] if shutil.which('jq') else [False]

    def test_append_when_last_differs(self):
        """texts 末尾不是 last_msg 时追加（含原文首部缩进保留）"""
        for use_jq in self._branches():
            with self.subTest(use_jq=use_jq):
                resp = json.dumps({'texts': ['前段'], 'thinking': '',
                                   'session_id': 's'}, ensure_ascii=False)
                d = self._run_supplement(resp, '    缩进代码块', use_jq)
                self.assertEqual(d['texts'], ['前段', '    缩进代码块'])

    def test_long_chinese_idempotent_no_fffd(self):
        """长中文幂等：不重复追加且内容无 U+FFFD（旧 jq -R -s 缺陷回归点）

        文本布局经扫描固化（'x' 前缀 + 70 段重复，拼接 23599 字节）：此
        字节对齐在旧实现的 jq -R -s 管道下必触发多字节字符切坏（实测
        4 个 U+FFFD、幂等比较判「不同」追加干净版、输出两个元素），
        改回旧写法时本用例必失败。缺陷触发依赖拼接长度与字符位置的
        对齐，故 fixture 长度不可随手改动
        """
        for use_jq in self._branches():
            with self.subTest(use_jq=use_jq):
                resp = json.dumps({'texts': [self._long_text], 'thinking': '',
                                   'session_id': 's'}, ensure_ascii=False)
                d = self._run_supplement(resp, self._long_text, use_jq)
                self.assertEqual(d['texts'], [self._long_text])
                self.assertNotIn('�', d['texts'][0])

    def test_whitespace_normalized_idempotent(self):
        """last_msg 带首尾空白仍判同（归一化仅用于比较，不追加）"""
        for use_jq in self._branches():
            with self.subTest(use_jq=use_jq):
                resp = json.dumps({'texts': ['答复A'], 'thinking': '',
                                   'session_id': 's'}, ensure_ascii=False)
                d = self._run_supplement(resp, '  答复A  ', use_jq)
                self.assertEqual(d['texts'], ['答复A'])

    def test_blank_last_msg_untouched(self):
        """纯空白 last_msg 不追加（对齐提取器的空内容过滤口径）"""
        for use_jq in self._branches():
            with self.subTest(use_jq=use_jq):
                resp = json.dumps({'texts': ['答复A'], 'thinking': '',
                                   'session_id': 's'}, ensure_ascii=False)
                d = self._run_supplement(resp, '   ', use_jq)
                self.assertEqual(d['texts'], ['答复A'])

    def test_esc_fallback_constructs_valid_json(self):
        """空响应兜底对含 ESC 的 last_msg 产出合法 JSON（控制字符回归点）

        旧实现 json_escape 拼接未转义 ESC，畸形 JSON 令下游
        build_response_content 解析失败、正文全丢
        """
        esc_msg = '答复含 ANSI \x1b[31m红色\x1b[0m 结束'
        for use_jq in self._branches():
            with self.subTest(use_jq=use_jq):
                d = self._run_supplement('', esc_msg, use_jq)
                self.assertEqual(d['texts'], [esc_msg])
                self.assertEqual(d['session_id'], 'sid-test')


if __name__ == '__main__':
    unittest.main()
