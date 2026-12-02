"""Shell JSON 字段读取：退出状态、文本值与批量读取的字段位置。"""
import os
import shutil
import subprocess
import sys
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestShellJson(unittest.TestCase):
    def _full_parsers(self):
        yield 'python3'
        if shutil.which('jq'):
            yield 'jq'

    def _read(self, parser, function, document, *fields):
        env = dict(os.environ, JSON_PARSER=parser, PYTHON3=sys.executable)
        return subprocess.run(
            ['/bin/bash', '-c', 'source src/lib/json.sh; "$@"',
             'test', function, document] + list(fields),
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True)

    def test_scalar_text_and_status(self):
        document = '{"empty":"","no":false,"yes":true,"zero":0,"word":"false","nil":null}'
        for parser in self._full_parsers():
            for key, value in [('empty', ''), ('no', 'false'), ('yes', 'true'),
                               ('zero', '0'), ('word', 'false')]:
                with self.subTest(parser=parser, key=key):
                    result = self._read(parser, 'json_get', document, key)
                    self.assertEqual((result.returncode, result.stdout), (0, value + '\n'))

            for data, key in [(document, 'missing'), (document, 'nil'),
                              ('{"code":}', 'code'), ('{"code":,"other":1}', 'code'),
                              ('{"no":false} garbage', 'no')]:
                with self.subTest(parser=parser, data=data, key=key):
                    result = self._read(parser, 'json_get', data, key)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, '')

    def test_multi_preserves_empty_positions(self):
        for parser in self._full_parsers():
            with self.subTest(parser=parser):
                result = self._read(parser, 'json_get_multi', '{"no":false,"nil":null,"yes":true}',
                                   'missing', 'no', 'nil', 'yes', 'missing')
                self.assertEqual((result.returncode, result.stdout), (0, '\nfalse\n\ntrue\n\n'))

    def test_nested_object_fields(self):
        document = '{"hook":{"enabled":false}}'
        for parser in self._full_parsers():
            with self.subTest(parser=parser):
                result = self._read(parser, 'json_get', document, 'hook.enabled')
                self.assertEqual((result.returncode, result.stdout), (0, 'false\n'))
                result = self._read(parser, 'json_get_multi', document, 'hook.missing', 'hook.enabled')
                self.assertEqual((result.returncode, result.stdout), (0, '\nfalse\n'))

    def test_native_batch_preserves_field_positions_and_last_status(self):
        document = '{"name":"Stop"}'
        single = self._read('native', 'json_get', document, 'name')
        for last in ('name', 'missing', 'nested.key'):
            with self.subTest(last=last):
                final = self._read('native', 'json_get', document, last)
                batch = self._read('native', 'json_get_multi', document,
                                   'missing', 'name', 'nested.key', last)
                self.assertEqual(batch.stdout, '\n' + single.stdout + '\n' + (final.stdout or '\n'))
                self.assertEqual(batch.returncode, final.returncode)

    def test_permission_response_requires_readable_decision(self):
        cases = [
            ('{"success":true,"decision":{"behavior":"allow"}}', 'allow'),
            ('{"success":true,"decision":{"behavior":"deny"}}', 'deny'),
            ('{"success":true,"decision":{"behavior":"unknown"}}', 'terminal'),
            ('{"success":true,"decision":{}}', 'terminal'),
            ('{"success":false,"decision":{"behavior":"allow"}}', 'terminal'),
            ('{"success":"TRUE","decision":{"behavior":"allow"}}', 'terminal'),
        ]
        for parser in list(self._full_parsers()) + ['native']:
            for response, expected in cases:
                with self.subTest(parser=parser, response=response):
                    result = subprocess.check_output(
                        ['/bin/bash', '-c', 'source src/lib/socket.sh; JSON_PARSER=$1; '
                         'shopt -s nocasematch; parse_socket_response "$2"; '
                         'if [ "$RESPONSE_SUCCESS" = true ]; then echo "$RESPONSE_BEHAVIOR"; '
                         'else echo terminal; fi', 'test', parser, response],
                        cwd=ROOT, env=dict(os.environ, PYTHON3=sys.executable),
                        universal_newlines=True)
                    self.assertEqual(result.strip(), 'terminal' if parser == 'native' else expected)


if __name__ == '__main__':
    unittest.main()
