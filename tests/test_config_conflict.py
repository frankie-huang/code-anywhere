"""config 启动冲突检测的平台感知（多平台共存回归网）

冲突检测「飞书单机凭证与 GATEWAY_URL 互斥」是只有飞书时代的机制；
IM_PLATFORM 引入后，残留的飞书凭证键对其他平台是「另一平台的保留
配置」（与 auth_token 按平台分文件同一语义），与 GATEWAY_URL 并存
不是冲突——向导切换平台不清键、服务必须能起。

config 的全局变量在 import 时计算，用例以子进程加载（CODE_ANYWHERE_
ENV_FILE 指向临时 .env，进程退出即隔离）。
"""

import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_DIR = os.path.join(ROOT, 'src', 'server')

# 干扰键全集：环境变量是 get_config 的第二优先级，开发机的残留会污染用例
_POLLUTING_KEYS = (
    'IM_PLATFORM', 'GATEWAY_URL', 'FEISHU_GATEWAY_URL', 'FEISHU_APP_ID',
    'FEISHU_APP_SECRET', 'FEISHU_VERIFICATION_TOKEN', 'FEISHU_SEND_MODE',
    'CALLBACK_SERVER_URL', 'FEISHU_OWNER_ID',
)


class TestConfigConflictDetection(unittest.TestCase):

    def _load_config(self, env_lines, statement='import config'):
        """以临时 .env 隔离加载 config（或其后续语句），返回 (rc, stderr)"""
        fd, env_file = tempfile.mkstemp(suffix='.env')
        try:
            with os.fdopen(fd, 'w') as f:
                f.write('\n'.join(env_lines) + '\n')
            env = dict(os.environ)
            for key in _POLLUTING_KEYS:
                env.pop(key, None)
            env['CODE_ANYWHERE_ENV_FILE'] = env_file
            proc = subprocess.run(
                [sys.executable, '-c', statement],
                cwd=SERVER_DIR, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True)
            return proc.returncode, proc.stderr
        finally:
            os.unlink(env_file)

    _SEPARATE_DEPLOY = [
        'FEISHU_SEND_MODE=openapi',
        'GATEWAY_URL=ws://gw.example:8081',
        'FEISHU_APP_ID=cli_x',
        'FEISHU_APP_SECRET=s',
    ]

    def test_wechat_allows_stale_feishu_credentials(self):
        """微信 + 分离部署 + 残留飞书凭证：合法共存，服务可启动"""
        rc, stderr = self._load_config(
            ['IM_PLATFORM=wechat'] + self._SEPARATE_DEPLOY)
        self.assertEqual(rc, 0, stderr)

    def test_wechat_separate_selects_wechat_adapter(self):
        """同一组合下工厂选 WeChatAdapter（检测与平台选择同源不漂移）"""
        rc, stderr = self._load_config(
            ['IM_PLATFORM=wechat'] + self._SEPARATE_DEPLOY,
            statement='from platforms import get_im_adapter\n'
                      'assert type(get_im_adapter()).__name__ == "WeChatAdapter"')
        self.assertEqual(rc, 0, stderr)

    def test_feishu_still_rejects_credential_gateway_conflict(self):
        """飞书平台内凭证与网关并存仍是冲突（既有行为不回归）"""
        rc, stderr = self._load_config(
            ['IM_PLATFORM=feishu'] + self._SEPARATE_DEPLOY)
        self.assertNotEqual(rc, 0)
        self.assertIn('不能同时配置', stderr)

    def test_feishu_separate_without_credentials_still_boots(self):
        """飞书分离部署（无凭证）不受检测影响"""
        rc, stderr = self._load_config(
            ['IM_PLATFORM=feishu', 'FEISHU_SEND_MODE=openapi',
             'GATEWAY_URL=ws://gw.example:8081'])
        self.assertEqual(rc, 0, stderr)


if __name__ == '__main__':
    unittest.main()
