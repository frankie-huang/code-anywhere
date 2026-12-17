"""微信平台基础组件测试（2a 平移批）

覆盖：WeChatTokenStore 的存取与 0600 权限、WeChatLongPollStore 的 per-owner
隔离与热路径跳写、iLink 客户端的消息解析 / 分片工具 / 去重缓存 /
_request 的错误分类（mock urlopen：long-poll 空闲 vs 出站失败 vs
传输错误 vs HTTP 错误 body 读取失败）。
"""

import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src', 'server'))

from platforms.wechat_adapter import WeChatAdapter  # noqa: E402
from platforms.wechat_listener_registry import token_fingerprint  # noqa: E402
from platforms.wechat_ilink_client import (  # noqa: E402
    DedupCache,
    IlinkClient,
    parse_message_text,
    split_text,
)
from stores.wechat_long_poll_store import WeChatLongPollStore  # noqa: E402
from stores.wechat_token_store import WeChatTokenStore  # noqa: E402


class TestTokenStore(unittest.TestCase):
    """bot_token 持久化与权限"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = WeChatTokenStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_save_load_roundtrip(self):
        self.assertTrue(self.store.save('BOT_TOKEN', 'owner_1'))
        self.assertEqual(self.store.load(), ('BOT_TOKEN', 'owner_1'))

    def test_load_empty_returns_none(self):
        self.assertIsNone(self.store.load())

    def test_incomplete_record_returns_none(self):
        """缺 owner_id 的记录视为无凭据（不返回半个凭据）"""
        self.assertTrue(self.store.save('BOT_TOKEN', ''))
        self.assertIsNone(self.store.load())

    def test_file_permission_0600(self):
        """bot_token 是长期凭据，文件权限收紧到 0600"""
        self.store.save('BOT_TOKEN', 'owner_1')
        mode = stat.S_IMODE(os.stat(os.path.join(self.tmp, 'wechat_token.json')).st_mode)
        self.assertEqual(mode, 0o600)


class TestLongPollStore(unittest.TestCase):
    """per-(owner, token) 流隔离的 cursor 与 context_token"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = WeChatLongPollStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_owner_isolated_cursor(self):
        """owner A 的 cursor 不被 owner B 覆盖（D4b）"""
        self.store.save_cursor('ownerA', 'cursor_a', token_fp='fp1')
        self.store.save_cursor('ownerB', 'cursor_b', token_fp='fp1')
        self.assertEqual(self.store.get_cursor('ownerA', 'fp1'), 'cursor_a')
        self.assertEqual(self.store.get_cursor('ownerB', 'fp1'), 'cursor_b')

    def test_same_owner_token_streams_isolated(self):
        """同 owner 双 token 流并存：cursor/context 配流不配 owner，
        共享 owner 键会互相覆盖（多流模型的本体隔离）"""
        self.store.save_cursor('ownerA', 'cur_fp1', token_fp='fp1')
        self.store.save_cursor('ownerA', 'cur_fp2', token_fp='fp2')
        self.assertEqual(self.store.get_cursor('ownerA', 'fp1'), 'cur_fp1')
        self.assertEqual(self.store.get_cursor('ownerA', 'fp2'), 'cur_fp2')
        self.store.save_context_token('ownerA', 'peer_1', 'tok_1',
                                       token_fp='fp1')
        self.store.save_context_token('ownerA', 'peer_1', 'tok_2',
                                       token_fp='fp2')
        self.assertEqual(
            self.store.get_context_token('ownerA', 'peer_1', 'fp1'), 'tok_1')
        self.assertEqual(
            self.store.get_context_token('ownerA', 'peer_1', 'fp2'), 'tok_2')

    def test_owner_isolated_context_tokens(self):
        """同 peer 名在不同 owner 下互不串号（D4b）"""
        self.store.save_context_token('ownerA', 'peer_1', 'tok_a',
                                       token_fp='fp1')
        self.store.save_context_token('ownerB', 'peer_1', 'tok_b',
                                       token_fp='fp1')
        self.assertEqual(
            self.store.get_context_token('ownerA', 'peer_1', 'fp1'), 'tok_a')
        self.assertEqual(
            self.store.get_context_token('ownerB', 'peer_1', 'fp1'), 'tok_b')

    def test_cursor_write_preserves_context_tokens(self):
        """写 cursor 不丢同流的 context_token（同键合并存储语义）"""
        self.store.save_context_token('ownerA', 'peer_1', 'tok_a',
                                       token_fp='fp1')
        self.store.save_cursor('ownerA', 'cursor_a', token_fp='fp1')
        self.assertEqual(
            self.store.get_context_token('ownerA', 'peer_1', 'fp1'), 'tok_a')

    def test_same_token_skips_disk_write(self):
        """热路径优化：值未变化时不写磁盘（mock _save 验证）"""
        self.store.save_context_token('ownerA', 'peer_1', 'tok_a',
                                       token_fp='fp1')
        with mock.patch.object(self.store, '_save') as save:
            self.assertTrue(self.store.save_context_token(
                'ownerA', 'peer_1', 'tok_a', token_fp='fp1'))
            save.assert_not_called()

    def test_unknown_owner_returns_empty(self):
        self.assertEqual(self.store.get_cursor('nobody', 'fp1'), '')
        self.assertEqual(
            self.store.get_context_token('nobody', 'peer', 'fp1'), '')

    def test_persistence_across_instances(self):
        """重启后 cursor 与 context_token 从磁盘还原"""
        self.store.save_cursor('ownerA', 'cursor_a', token_fp='fp1')
        self.store.save_context_token('ownerA', 'peer_1', 'tok_a',
                                       token_fp='fp1')
        reloaded = WeChatLongPollStore(self.tmp)
        self.assertEqual(reloaded.get_cursor('ownerA', 'fp1'), 'cursor_a')
        self.assertEqual(
            reloaded.get_context_token('ownerA', 'peer_1', 'fp1'), 'tok_a')


class TestParseMessageText(unittest.TestCase):
    """iLink 报文解析（素材语义）"""

    def test_plain_text(self):
        msg = {'item_list': [{'type': 1, 'text_item': {'text': 'hello'}}]}
        self.assertEqual(parse_message_text(msg), ('hello', None))

    def test_multi_text_items_joined(self):
        msg = {'item_list': [
            {'type': 1, 'text_item': {'text': 'a'}},
            {'type': 1, 'text_item': {'text': 'b'}},
        ]}
        self.assertEqual(parse_message_text(msg), ('a\nb', None))

    def test_ref_text_from_content(self):
        msg = {'item_list': [{'type': 1, 'text_item': {'text': 'y'},
                              'ref_msg': {'message_item': {'text_item': {'text': '原始内容'}}}}]}
        self.assertEqual(parse_message_text(msg), ('y', '原始内容'))

    def test_ref_text_falls_back_to_title(self):
        """被引用消息无文本时取 title（服务端摘要）"""
        msg = {'item_list': [{'type': 1, 'text_item': {'text': 'y'},
                              'ref_msg': {'title': '[链接] 摘要'}}]}
        self.assertEqual(parse_message_text(msg), ('y', '[链接] 摘要'))

    def test_empty_item_list(self):
        self.assertEqual(parse_message_text({'item_list': []}), ('', None))
        self.assertEqual(parse_message_text({}), ('', None))


class TestSplitText(unittest.TestCase):
    """三级降级装箱：段落（空行）→ 行 → 硬切；预算按 UTF-8 字节计"""

    @staticmethod
    def _blen(s):
        return len(s.encode('utf-8'))

    def test_short_text_single_chunk(self):
        self.assertEqual(split_text('hello', 10), ['hello'])

    def test_long_text_chunked(self):
        """无边界可用时退化为等长硬切"""
        text = 'x' * 100
        chunks = split_text(text, 30)
        self.assertEqual([self._blen(c) for c in chunks],
                         [30, 30, 30, 10])
        self.assertEqual(''.join(chunks), text)

    def test_default_threshold(self):
        """默认阈值 16000 字节"""
        chunks = split_text('y' * 40000)
        self.assertEqual([self._blen(c) for c in chunks],
                         [16000, 16000, 8000])

    def test_chinese_counted_by_bytes(self):
        """中文按 UTF-8 字节计（3 字节/字符）——字符预算会让纯中文消息
        整条超限被服务端拒发（16384 字节上限，见常量注释）"""
        chunks = split_text('测' * 10, 25)
        # 预算 25 字节：每片 8 字符（24 字节），余 2 字符
        self.assertEqual(chunks, ['测' * 8, '测' * 2])

    def test_splits_on_paragraph_boundary(self):
        """段落完整保留，不在段落中间切开"""
        paras = ['a' * 20, 'b' * 20, 'c' * 20]
        chunks = split_text('\n\n'.join(paras), 45)
        # 前两段合箱（20+2+20=42 ≤ 45），第三段独立
        self.assertEqual(chunks, ['a' * 20 + '\n\n' + 'b' * 20, 'c' * 20])

    def test_resume_line_stays_intact(self):
        """末行「恢复会话」不被劈开（本次修复的目标场景，与 agent 无关）"""
        resume_line = '恢复会话: `claude --resume bf763e4c-8b01-470d-bcce-d2f57dc85ad2`'
        text = '# 🤖 答复\n\n' + 'z' * 200 + '\n\n---\n\n' + resume_line
        chunks = split_text(text, 120)
        self.assertIn(resume_line, chunks[-1])
        self.assertTrue(all(self._blen(c) <= 120 for c in chunks))

    def test_paragraph_over_limit_falls_back_to_lines(self):
        """段落自身超限 → 按行装箱，行不被劈开"""
        lines = [f'line-{i}' + 'q' * 14 for i in range(4)]  # 每行 20 字符
        chunks = split_text('\n'.join(lines), 45)
        self.assertEqual(chunks, [lines[0] + '\n' + lines[1],
                                  lines[2] + '\n' + lines[3]])

    def test_oversized_line_hard_split_only_that_line(self):
        """单行超限只硬切该行，相邻短行仍完整"""
        chunks = split_text('head\n' + 'w' * 50 + '\ntail', 20)
        self.assertEqual(chunks, ['head', 'w' * 20, 'w' * 20, 'w' * 10, 'tail'])

    def test_trailing_empty_para_not_emitted(self):
        """尾部空段不产生空片（空片发出即空消息，还会抢占锚点指向空片）"""
        chunks = split_text('a' * 25 + '\n\n', 25)
        self.assertEqual(chunks, ['a' * 25])

    def test_intermediate_empty_para_between_full_boxes(self):
        """两满段之间的连续空行（split 产生中间空段）：换箱时的空 buf
        不落成空片"""
        text = 'a' * 25 + '\n\n\n\n' + 'b' * 25
        self.assertEqual(split_text(text, 25), ['a' * 25, 'b' * 25])

    def test_pure_newline_chunk_not_emitted(self):
        """连续空行装箱成的纯换行片不产出——接收端看是空白消息，
        message_id 还会抢占锚点（与空字符串片同罪）"""
        text = 'a' * 25 + '\n' * 6 + 'b' * 25
        self.assertEqual(split_text(text, 25), ['a' * 25, 'b' * 25])

    def test_leading_empty_para_before_full_box(self):
        """前导空段恰逢下一段满箱：同样不落空片"""
        self.assertEqual(split_text('\n\n' + 'a' * 25, 25), ['a' * 25])

    def test_empty_text_yields_no_chunks(self):
        """空文本零片——不发送"""
        self.assertEqual(split_text(''), [])

    def test_short_whitespace_only_text_yields_no_chunks(self):
        """≤阈值的纯空白短文本走早退分支，同样零片（与出口过滤契约
        一致——否则守卫拦不住' '这类真值文本，发出空白消息）"""
        self.assertEqual(split_text('   '), [])
        self.assertEqual(split_text('\n'), [])

    def test_oversized_chinese_line_no_char_broken(self):
        """硬切中文长行不劈开多字节字符"""
        chunks = split_text('汉' * 30, 20)
        self.assertEqual(chunks, ['汉' * 6, '汉' * 6, '汉' * 6, '汉' * 6,
                                  '汉' * 6])


class TestRequestErrorClassification(unittest.TestCase):
    """_request 的错误分类：long-poll 超时 ≠ 传输错误（send 共用本路径，
    传输失败伪装成功会让 Hook 不回退终端）"""

    def setUp(self):
        self.client = IlinkClient('TOKEN')

    def test_socket_timeout_is_long_poll_idle(self):
        import socket as socket_mod
        from urllib.error import URLError
        with mock.patch('platforms.wechat_ilink_client.url_request.urlopen',
                        side_effect=URLError(socket_mod.timeout())):
            resp = self.client.get_updates('cursor')
        self.assertTrue(resp.get('_timeout'))

    def test_outbound_timeout_is_failure(self):
        """send 路径的 socket.timeout = 连接/响应超时（投递结果未确认），
        不是 long-poll 空闲——伪装 _timeout 会让通知静默丢失"""
        import socket as socket_mod
        from urllib.error import URLError
        with mock.patch('platforms.wechat_ilink_client.url_request.urlopen',
                        side_effect=URLError(socket_mod.timeout())):
            resp = self.client.send_message('user', 'text', 'ctx')
        self.assertNotIn('_timeout', resp)
        self.assertTrue(resp.get('ret'))          # 非零即失败，不钉具体编码
        self.assertIn('timeout', resp.get('errmsg', ''))

    def test_http_error_body_read_failure_returns_error_dict(self):
        """服务端返回 HTTP 错误且 body 读取失败时，仍返回错误字典而非抛栈
        （handler 内的异常不会落回兄弟 except，需就地捕获）"""
        import socket as socket_mod
        from urllib.error import HTTPError
        err = HTTPError('url', 503, 'Unavailable', None, None)
        err.read = lambda: (_ for _ in ()).throw(socket_mod.timeout())
        with mock.patch('platforms.wechat_ilink_client.url_request.urlopen',
                        side_effect=err):
            resp = self.client.send_message('user', 'text', 'ctx')
        self.assertEqual(resp.get('ret'), -999)
        self.assertIn('503', resp.get('errmsg', ''))

    def test_bare_socket_timeout_mapped_by_caller(self):
        """读响应体阶段的超时裸抛 socket.timeout（不包 URLError），同样按
        调用方语义映射：get_updates 空闲 / send 失败"""
        import socket as socket_mod
        with mock.patch('platforms.wechat_ilink_client.url_request.urlopen',
                        side_effect=socket_mod.timeout()):
            self.assertTrue(self.client.get_updates('cursor').get('_timeout'))
        with mock.patch('platforms.wechat_ilink_client.url_request.urlopen',
                        side_effect=socket_mod.timeout()):
            resp = self.client.send_message('user', 'text', 'ctx')
        self.assertTrue(resp.get('ret'))
        self.assertNotIn('_timeout', resp)

    def test_transport_error_is_failure(self):
        import socket as socket_mod
        from urllib.error import URLError
        err = URLError(ConnectionRefusedError('refused'))
        self.assertNotIsInstance(err.reason, socket_mod.timeout)
        with mock.patch('platforms.wechat_ilink_client.url_request.urlopen',
                        side_effect=err):
            resp = self.client.send_message('user', 'text', 'ctx')
        self.assertNotIn('_timeout', resp)
        self.assertTrue(resp.get('ret'))
        self.assertIn('transport', resp.get('errmsg', ''))

    def test_successful_send_returns_message_id(self):
        """成功响应含 message_id（实测契约，调用方据此落锚点）"""
        with mock.patch('platforms.wechat_ilink_client.url_request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"message_id": 7508013801428887816}'
            resp = self.client.send_message('user', 'text', 'ctx')
        self.assertEqual(resp, {'message_id': 7508013801428887816})

    def test_non_dict_json_body_returns_error_dict(self):
        """响应顶层非 dict（null/数组）返回错误字典而非透传——调用方
        普遍 resp.get(...)，透传会在业务层炸 AttributeError"""
        with mock.patch('platforms.wechat_ilink_client.url_request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'null'
            resp = self.client.get_updates('cursor')
        self.assertTrue(resp.get('ret'))
        self.assertIn('non-dict', resp.get('errmsg', ''))

    def test_http_error_body_redacts_own_token(self):
        """上游错误 body 回显 Authorization 凭据时，日志中不得出现明文
        bot_token（截断不保证脱敏，ARCHITECTURE.md 3.5）"""
        import io
        import logging
        from urllib.error import HTTPError
        from platforms import wechat_ilink_client
        self.client = IlinkClient('SECRET_BOT_TOKEN')
        echoed = ('invalid Authorization: Bearer SECRET_BOT_TOKEN'
                  ).encode('utf-8')
        err = HTTPError('url', 401, 'Unauthorized', None, io.BytesIO(echoed))
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        try:
            wechat_ilink_client.logger.addHandler(handler)
            with mock.patch('platforms.wechat_ilink_client.url_request.urlopen',
                            side_effect=err):
                self.client.send_message('user', 'text', 'ctx')
        finally:
            wechat_ilink_client.logger.removeHandler(handler)
        self.assertNotIn('SECRET_BOT_TOKEN', stream.getvalue())
        self.assertIn('[REDACTED]', stream.getvalue())


class TestLoginHelpers(unittest.TestCase):
    """登录辅助函数（Popen 列表参数防 shell 注入）"""

    def test_poll_swallows_non_json_body_and_continues(self):
        """状态端点返回 HTTP 200 但 body 非 JSON（代理错误页）时，
        JSONDecodeError（ValueError 子类，非 OSError）不得从 login() 逃逸——
        轮询继续，后续正常响应照常处理"""
        import json
        from platforms import wechat_login
        qr_ok = {'ret': 0, 'qrcode': 'KEY', 'qrcode_img_content': 'http://qr'}
        bad_json = json.JSONDecodeError('Expecting value', '<html>', 0)
        with mock.patch.object(wechat_login, '_http_get_json',
                               side_effect=[qr_ok, bad_json, {'status': 'expired'}]), \
             mock.patch.object(wechat_login, '_try_open_url'), \
             mock.patch.object(wechat_login.time, 'sleep'):
            self.assertIsNone(wechat_login.login('http://fake-base'))

    def test_poll_swallows_http_exception_and_continues(self):
        """body 短于 Content-Length 时 read() 抛 IncompleteRead
        （HTTPException 子类，OSError/ValueError 均不沾）——同样不得逃逸"""
        from http.client import IncompleteRead
        from platforms import wechat_login
        qr_ok = {'ret': 0, 'qrcode': 'KEY', 'qrcode_img_content': 'http://qr'}
        truncated = IncompleteRead(b'partial', 100)
        with mock.patch.object(wechat_login, '_http_get_json',
                               side_effect=[qr_ok, truncated, {'status': 'expired'}]), \
             mock.patch.object(wechat_login, '_try_open_url'), \
             mock.patch.object(wechat_login.time, 'sleep'):
            self.assertIsNone(wechat_login.login('http://fake-base'))

    def test_http_get_json_rejects_non_dict_top_level(self):
        """合法 JSON 但顶层非 dict（null/数组）时抛 ValueError 而非返回值，
        调用方按解析失败处理——返回 None 会让 .get() 的 AttributeError 逃逸"""
        from platforms.wechat_login import _http_get_json

        class FakeResp(object):
            def __init__(self, body):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self._body

        for body in (b'null', b'[1, 2]', b'"str"'):
            with mock.patch('platforms.wechat_login.url_request.urlopen',
                            return_value=FakeResp(body)):
                with self.assertRaises(ValueError):
                    _http_get_json('http://fake')

    def test_try_open_url_uses_argument_list(self):
        with mock.patch('platforms.wechat_login.shutil.which',
                        return_value='/usr/bin/xdg-open'), \
             mock.patch('platforms.wechat_login.subprocess.Popen') as popen:
            from platforms.wechat_login import _try_open_url
            _try_open_url('http://evil/$(touch /tmp/pwned)')
        args, kwargs = popen.call_args
        # 列表参数不经 shell——URL 中的 $(...) 不会被展开执行
        self.assertEqual(args[0], ['/usr/bin/xdg-open', 'http://evil/$(touch /tmp/pwned)'])
        self.assertNotIn('shell', kwargs)

    def test_try_open_url_no_opener_found(self):
        with mock.patch('platforms.wechat_login.shutil.which', return_value=None), \
             mock.patch('platforms.wechat_login.subprocess.Popen') as popen:
            from platforms.wechat_login import _try_open_url
            _try_open_url('http://x')
        popen.assert_not_called()



class _TtyStdout:
    """把 stdout 换成一个「指定列数的伪终端」流（上下文管理器）

    _print_qr 按当前 sys.stdout 的真实终端宽度决定画不画，用真的 pty 比替身
    贴近实际。写入的文本被捕获到 .text，不真的打到终端；encoding 给了就按该
    编码严格编码后再存（模拟 GBK 之类表示不了块字符的终端）。cols=None 时
    fileno() 抛 OSError，模拟重定向 / CI 的非终端
    """

    def __init__(self, cols, encoding=None):
        self.cols = cols
        self.encoding = encoding
        self.chunks = []
        self._fds = []

    def _fileno(self):
        if not self._fds:
            raise OSError('not a terminal')
        return self._fds[1]        # slave 端：登录代码查询宽度用的就是它

    def __enter__(self) -> "_TtyStdout":
        import fcntl
        import io
        import pty
        import struct
        import termios
        from contextlib import redirect_stdout
        if self.cols is not None:
            self._fds = list(pty.openpty())      # 先登记：下面 ioctl 失败也要能关掉
            fcntl.ioctl(self._fds[1], termios.TIOCSWINSZ, struct.pack('HHHH', 24, self.cols, 0, 0))
        outer = self

        class _Stream(io.TextIOBase):
            def write(self, s):
                if outer.encoding:
                    s.encode(outer.encoding)           # 严格编码：表示不了就抛
                outer.chunks.append(s)
                return len(s)

            def fileno(self):
                return outer._fileno()

        self._redirect = redirect_stdout(_Stream())
        self._redirect.__enter__()
        return self

    def __exit__(self, *exc):
        self._redirect.__exit__(*exc)
        for fd in self._fds:
            os.close(fd)
        return False

    @property
    def text(self):
        return ''.join(self.chunks)


def _print_qr_on_tty(qr_url):
    """在 200 列的伪终端上调 _print_qr，返回 (是否画成, 捕获到的输出)"""
    from platforms import wechat_login
    got = []
    with _TtyStdout(200):
        ok = wechat_login._print_qr(qr_url, got.append)
    return ok, got[0] if got else ''


class TestPrintQr(unittest.TestCase):
    """终端二维码：几何形状与字符集是可扫码的前提，钉死"""

    URL = 'https://liteapp.weixin.qq.com/q/7GiQu1?qrcode=b29a86c6a7c44f72d704162248b3c264&bot_type=3'

    def test_rendering_matches_module_matrix(self):
        """逐字符对照编码器的模块矩阵：每个半块字符的上下半格与矩阵一致
        （静区奇偶会让同一图案在不同尺寸下落在不同行，手推字符形态不可靠）"""
        from platforms.wechat_login import QR_QUIET_MODULES
        from platforms import qrcodegen
        qr = qrcodegen.QrCode.encode_text(self.URL, qrcodegen.QrCode.Ecc.MEDIUM)
        size = qr.get_size()
        ok, text = _print_qr_on_tty(self.URL)
        self.assertTrue(ok)
        lines = text.split('\n')

        def dark(x: int, y: int) -> bool:
            x -= QR_QUIET_MODULES
            y -= QR_QUIET_MODULES
            return 0 <= x < size and 0 <= y < size and qr.get_module(x, y)

        span = size + QR_QUIET_MODULES * 2
        self.assertEqual(span, len(lines[0]))
        self.assertEqual({span}, {len(l) for l in lines})        # 无折行、行长一致
        self.assertIn(len(lines) * 2, (span, span + 1))           # 每行 2 模块，span 奇数时末行只上半
        self.assertTrue(set(text) <= set('█▀▄ \n'))
        for row, line in enumerate(lines):
            for col, ch in enumerate(line):
                top = dark(col, row * 2)
                bottom = dark(col, row * 2 + 1) if row * 2 + 1 < span else False
                expected = '█' if top and bottom else '▀' if top else '▄' if bottom else ' '
                self.assertEqual(expected, ch, f'row {row} col {col}')

    def test_quiet_zone_is_blank(self):
        from platforms.wechat_login import QR_QUIET_MODULES
        ok, text = _print_qr_on_tty('x')
        self.assertTrue(ok)
        lines = text.split('\n')
        quiet = QR_QUIET_MODULES
        for row in lines:                                           # 左右静区
            self.assertEqual(' ' * quiet, row[:quiet])
            self.assertEqual(' ' * quiet, row[-quiet:])
        self.assertTrue(set(lines[0]) <= {' ', '▄'})              # 上静区落在首行的上半块
        self.assertTrue(set(lines[-1]) <= {' ', '▀'})             # 下静区落在末行的下半块

    def test_not_a_terminal_or_narrow_returns_false(self):
        from platforms import wechat_login
        got = []
        with _TtyStdout(None):                                      # 非终端
            self.assertFalse(wechat_login._print_qr('x', got.append))
        with _TtyStdout(10):                                       # 太窄
            self.assertFalse(wechat_login._print_qr('x', got.append))
        self.assertEqual([], got)                                  # 两种情况一个字都没写


class TestLoginShowsQrInTerminal(unittest.TestCase):
    """交互模式且终端够宽：二维码直接画在输出里；否则退回只打 URL"""

    QR_OK = {'ret': 0, 'qrcode': 'KEY', 'qrcode_img_content': 'https://example.com/qr/KEY'}

    def _login(self, cols, qr_url=None, encoding=None, interactive=True):
        """在 cols 列的伪终端上跑一次登录（cols=None 为非终端）；
        返回 (输出, _http_get_json 替身)"""
        from platforms import wechat_login
        qr = dict(self.QR_OK)
        if qr_url is not None:
            qr['qrcode_img_content'] = qr_url
        with _TtyStdout(cols, encoding) as tty, \
             mock.patch.object(wechat_login, '_http_get_json',
                               side_effect=[qr, {'status': 'expired'}]) as http, \
             mock.patch.object(wechat_login, '_try_open_url'), \
             mock.patch.object(wechat_login.time, 'sleep'):
            wechat_login.login('http://fake-base', interactive=interactive)
        return tty.text, http

    def _qr_width(self, qr_url):
        ok, text = _print_qr_on_tty(qr_url)
        self.assertTrue(ok)
        return len(text.splitlines()[0])

    def test_terminal_exactly_as_wide_as_qr_renders_it(self):
        """终端列数恰好等于二维码宽度也画（边界：>= 而非 >），且画的是完整码图"""
        url = self.QR_OK['qrcode_img_content']
        out, _ = self._login(cols=self._qr_width(url))
        self.assertIn(_print_qr_on_tty(url)[1], out)              # 完整码图，不是零星几个块
        self.assertIn(url, out)                                    # URL 仍作为兜底给出

    def test_one_column_narrower_than_qr_falls_back(self):
        """差一列就不画（边界：>= 而非 > 的另一侧）"""
        url = self.QR_OK['qrcode_img_content']
        out, _ = self._login(cols=self._qr_width(url) - 1)
        self.assertNotIn('█', out)
        self.assertIn(url, out)

    def test_narrow_terminal_falls_back_to_url_only(self):
        out, _ = self._login(cols=20)
        self.assertNotIn('█', out)
        self.assertIn(self.QR_OK['qrcode_img_content'], out)

    def test_not_a_terminal_falls_back_to_url_only(self):
        """stdout 不是终端（重定向 / CI）：不往文件里画码"""
        out, _ = self._login(cols=None)
        self.assertNotIn('█', out)
        self.assertIn(self.QR_OK['qrcode_img_content'], out)

    def test_unencodable_url_still_shows_url_and_polls(self):
        """URL 长过二维码容量：编码失败只影响码图，URL 照打、轮询照跑"""
        url = 'https://example.com/q/' + 'a' * 3000
        out, http = self._login(cols=200, qr_url=url)
        self.assertNotIn('█', out)
        self.assertIn(url, out)
        self.assertGreaterEqual(http.call_count, 2)              # 走到了轮询

    def test_stdout_cannot_encode_blocks_still_shows_url(self):
        """stdout 编码表示不了块字符（如 GBK）：退回 URL，登录流程不中断"""
        url = self.QR_OK['qrcode_img_content']
        out, http = self._login(cols=200, encoding='gbk')
        self.assertNotIn('█', out)
        self.assertIn(url, out)
        self.assertGreaterEqual(http.call_count, 2)              # 轮询照跑

    def test_non_interactive_never_renders_qr(self):
        """写日志的模式（adapter fallback）不画二维码"""
        from platforms import wechat_login
        import logging
        records = []
        handler = logging.Handler()
        handler.emit = lambda r: records.append(r.getMessage())
        logger = logging.getLogger('wechat_login_test_noninteractive')
        logger.setLevel(logging.INFO)
        with _TtyStdout(200), \
             mock.patch.object(wechat_login, '_http_get_json',
                               side_effect=[self.QR_OK, {'status': 'expired'}]), \
             mock.patch.object(wechat_login, '_try_open_url'), \
             mock.patch.object(wechat_login.time, 'sleep'), \
             mock.patch.object(wechat_login, 'logger', logger):
            logger.addHandler(handler)
            try:
                wechat_login.login('http://fake-base', interactive=False)
            finally:
                logger.removeHandler(handler)
        text = '\n'.join(records)
        self.assertNotIn('█', text)
        self.assertIn(self.QR_OK['qrcode_img_content'], text)


class TestDedupCache(unittest.TestCase):
    def test_same_message_is_dup(self):
        cache = DedupCache()
        msg = {'from_user_id': 'u', 'message_id': 'm', 'seq': 1,
               'create_time_ms': 100, 'client_id': 'c'}
        self.assertFalse(cache.is_dup(msg))
        self.assertTrue(cache.is_dup(msg))

    def test_different_fields_not_dup(self):
        cache = DedupCache()
        base = {'from_user_id': 'u', 'message_id': 'm', 'seq': 1,
                'create_time_ms': 100, 'client_id': 'c'}
        self.assertFalse(cache.is_dup(base))
        variant = dict(base, seq=2)
        self.assertFalse(cache.is_dup(variant))

    def test_window_expiry(self):
        """超窗口后同 key 不再判重"""
        cache = DedupCache()
        msg = {'from_user_id': 'u', 'message_id': 'm'}
        cache.is_dup(msg)
        with mock.patch('platforms.wechat_ilink_client.time.time',
                        return_value=time.time() + DedupCache.WINDOW_SEC + 1):
            self.assertFalse(cache.is_dup(msg))


class TestPollingUnifiedAtRegistration(unittest.TestCase):
    """轮询统一由注册链路建立：启动零轮询（凭据不落盘，无快照可恢复）；
    setup_gateway 凭参数建立（不读 binding）"""

    def test_initialize_runtime_starts_no_polling(self):
        """启动初始化不建任何轮询（凭据与轮询都等注册链路）"""
        adapter = WeChatAdapter()
        with mock.patch('platforms.wechat_adapter.WeChatTokenStore'), \
             mock.patch('platforms.wechat_adapter.WeChatLongPollStore'), \
             mock.patch.object(adapter, 'set_message_handler'), \
             mock.patch.object(adapter, '_ensure_listener') as start:
            adapter.initialize_runtime('/tmp/rt')
        start.assert_not_called()
        self.assertEqual(adapter._listeners._listeners, {})

    def test_store_init_by_role(self):
        """store 按角色初始化：TokenStore 归 callback 职责（连着网关），
        LongPollStore 归网关职责（非 IS_CALLBACK_BACKEND），单机两者都建"""
        from platforms import wechat_adapter as wa_mod
        # 单机（配了本地网关 + 非 callback 角色）：一体，两个都建
        a1 = WeChatAdapter()
        with mock.patch.object(wa_mod, 'WeChatTokenStore') as ts, \
             mock.patch.object(wa_mod, 'WeChatLongPollStore') as lps, \
             mock.patch.object(a1, 'set_message_handler'), \
             mock.patch('config.GATEWAY_URL', 'http://gw'), \
             mock.patch('config.IS_CALLBACK_BACKEND', False):
            a1.initialize_runtime('/tmp/rt')
        ts.initialize.assert_called_once()
        lps.initialize.assert_called_once()
        # 分离 callback（配了远端网关 + callback 角色）：只建 TokenStore
        a2 = WeChatAdapter()
        with mock.patch.object(wa_mod, 'WeChatTokenStore') as ts2, \
             mock.patch.object(wa_mod, 'WeChatLongPollStore') as lps2, \
             mock.patch.object(a2, 'set_message_handler'), \
             mock.patch('config.GATEWAY_URL', 'http://gw'), \
             mock.patch('config.IS_CALLBACK_BACKEND', True):
            a2.initialize_runtime('/tmp/rt')
        ts2.initialize.assert_called_once()
        lps2.initialize.assert_not_called()
        # 分离纯网关（不连别的网关 + 非 callback 角色）：只建 LongPollStore
        a3 = WeChatAdapter()
        with mock.patch.object(wa_mod, 'WeChatTokenStore') as ts3, \
             mock.patch.object(wa_mod, 'WeChatLongPollStore') as lps3, \
             mock.patch.object(a3, 'set_message_handler'), \
             mock.patch('config.GATEWAY_URL', ''), \
             mock.patch('config.IS_CALLBACK_BACKEND', False):
            a3.initialize_runtime('/tmp/rt')
        ts3.initialize.assert_not_called()
        lps3.initialize.assert_called_once()

    def test_initialize_runtime_ignores_legacy_binding_tokens(self):
        """binding 恢复路径的删除也有钉子——存量 binding 带 im_token
        也不建轮询（凭据不落盘契约，防将来无声回退遍历恢复）"""
        adapter = WeChatAdapter()
        fake_binding = mock.MagicMock()
        fake_binding.get_all.return_value = {
            'own@im.wechat': {'im_token': 'legacy-tok'}}
        with mock.patch('platforms.wechat_adapter.WeChatTokenStore') as ts, \
             mock.patch('platforms.wechat_adapter.WeChatLongPollStore'), \
             mock.patch('stores.binding_store.BindingStore.get_instance',
                        mock.MagicMock(return_value=fake_binding)), \
             mock.patch.object(adapter, 'set_message_handler'), \
             mock.patch.object(adapter, '_ensure_listener') as start:
            ts.get_instance.return_value.load.return_value = None
            adapter.initialize_runtime('/tmp/rt')
        start.assert_not_called()

    def test_setup_gateway_ensures_listener(self):
        """setup_gateway 凭参数建流 + 发布身份（发布原子校验：流
        在位且非退出中才置正式）"""
        adapter = WeChatAdapter()
        adapter._long_poll_store = mock.MagicMock()
        with mock.patch.object(adapter, '_ensure_listener') as ensure:
            ensure.return_value = (None, 'started')
            adapter.setup_gateway('own@im.wechat', {'im_token': 'IMT'})
        ensure.assert_called_with('own@im.wechat', 'IMT')
        self.assertGreaterEqual(ensure.call_count, 1)

    def test_setup_gateway_empty_token_warns(self):
        """注册未带凭据（飞书空转/异常）：警告且不建流"""
        adapter = WeChatAdapter()
        with mock.patch.object(adapter, '_ensure_listener') as ensure:
            adapter.setup_gateway('own@im.wechat', {})
        ensure.assert_not_called()


class TestMultiOwnerRouting(unittest.TestCase):
    """多 owner 网关：双 owner 各建轮询互不串号（分离部署一等目标）"""

    def setUp(self):
        self._adapters = []

    def tearDown(self):
        for adapter in self._adapters:
            adapter.shutdown_runtime()

    def _setup_two_owners(self, adapter):
        # 显式接管 store：测试自管（不落盘）
        self._adapters.append(adapter)
        adapter._long_poll_store = mock.MagicMock()
        clients = {}

        def fake_client(token):
            c = mock.MagicMock()
            # 首轮延迟跨过 setup_gateway 的发布窗口（发布前到达的
            # 错误按挑战流语义终态退出——那是正确行为，不是本测试
            # 目标），此后恒错 → 正式流退避（stop_event 可打断，
            # 轮询线程不空转）
            def _get_updates(cursor, _first=[True]):
                if _first[0]:
                    _first[0] = False
                    time.sleep(0.3)
                return {'ret': 0, 'errcode': -1}
            c.get_updates.side_effect = _get_updates
            clients[token] = c
            return c

        with mock.patch('platforms.wechat_listener_registry.IlinkClient',
                        side_effect=fake_client):
            adapter.setup_gateway('owner-a@im.wechat',
                                  {'im_token': 'tok-a'})
            adapter.setup_gateway('owner-b@im.wechat',
                                  {'im_token': 'tok-b'})
        return clients

    def test_two_owners_two_runtimes_isolated(self):
        """双 owner 注册 → 两条独立流（client/凭据隔离）"""
        adapter = WeChatAdapter()
        clients = self._setup_two_owners(adapter)
        ls = adapter._listeners
        self.assertEqual(set(ls._listeners),
                         {'owner-a@im.wechat', 'owner-b@im.wechat'})
        rt_a = ls.get_listener('owner-a@im.wechat',
                               token_fingerprint('tok-a'))
        rt_b = ls.get_listener('owner-b@im.wechat',
                               token_fingerprint('tok-b'))
        self.assertIs(rt_a.client, clients['tok-a'])
        self.assertIs(rt_b.client, clients['tok-b'])

    def test_find_by_peer_no_cross_talk(self):
        """出站按 peer 定位正式流（setup_gateway 即注册完成链——
        发布身份并定位该 token 的流；其他 owner 互不串号）"""
        adapter = WeChatAdapter()
        self._setup_two_owners(adapter)
        # setup_gateway 是注册/续期完成入口——身份随建流发布
        rt = adapter._listeners.find_by_peer('owner-a@im.wechat')
        self.assertIsNotNone(rt)
        self.assertEqual(rt.token_fp, token_fingerprint('tok-a'))
        rt_b = adapter._listeners.find_by_peer('owner-b@im.wechat')
        self.assertIsNotNone(rt_b)
        self.assertEqual(rt_b.token_fp, token_fingerprint('tok-b'))
        # 未注册 owner → 无出站目标
        self.assertIsNone(adapter._listeners.find_by_peer('owner-c@im.wechat'))

    def test_teardown_one_owner_keeps_other(self):
        """拆除单个 owner 的全部流不影响其他 owner（网关多租户边界）"""
        adapter = WeChatAdapter()
        self._setup_two_owners(adapter)
        adapter.teardown_gateway('owner-a@im.wechat')
        self.assertEqual(adapter._listeners.iter_owner_listeners(
            'owner-a@im.wechat'), [])
        self.assertEqual(len(adapter._listeners.iter_owner_listeners(
            'owner-b@im.wechat')), 1)


class TestSendMessageRouting(unittest.TestCase):
    """send_message 类型路由：text / markdown 同走文本通道，其余不支持"""

    def setUp(self):
        from platforms.wechat_adapter import WeChatAdapter
        self.adapter = WeChatAdapter()

    def test_text_and_markdown_share_text_channel(self):
        """text / markdown 都交给分片编排；message_id 与平台选项被忽略"""
        with mock.patch.object(self.adapter, '_send_text',
                               return_value=(True, ['id1'])) as send:
            self.assertEqual(self.adapter.send_message('text', 'hi', 'p1'),
                             (True, ['id1']))
            self.adapter.send_message('markdown', '**粗体**', 'p1',
                                      message_id='m1', in_thread=True)
        self.assertEqual(send.call_args_list,
                         [mock.call('hi', 'p1'), mock.call('**粗体**', 'p1')])

    def test_unsupported_types_rejected(self):
        """card / post 微信不支持：按失败返回，不触达分片编排"""
        with mock.patch.object(self.adapter, '_send_text') as send:
            for msg_type in ('card', 'post'):
                ok, err = self.adapter.send_message(msg_type, {}, 'p1')
                self.assertFalse(ok)
                self.assertIn(msg_type, err)
        send.assert_not_called()


class TestAuthSecretGuard(unittest.TestCase):
    """get_auth_secret 的类型守卫：非字符串 im_token 不得变成 'None' 密钥"""

    def test_string_token_passthrough(self):
        self.assertEqual(
            WeChatAdapter().get_auth_secret({'im_token': 'tok@im.bot:xxx'}),
            'tok@im.bot:xxx')

    def test_non_string_treated_as_no_secret(self):
        """缺失 / None / 类型错误一律空串（交由注册链非空检查拒绝），
        不得 str() 成合法形状的 'None'——否则会用可预测密钥签发令牌"""
        adapter = WeChatAdapter()
        for params in ({}, {'im_token': None}, {'im_token': 123},
                       {'im_token': {'k': 'v'}}, {'im_token': ''}):
            self.assertEqual(adapter.get_auth_secret(params), '')


if __name__ == '__main__':
    unittest.main()