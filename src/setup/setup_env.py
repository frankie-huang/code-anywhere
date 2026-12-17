#!/usr/bin/env python3
"""EnvManager — .env 文件读写

由安装入口（setup_init.py）导入：SetupInit 创建实例，再把实例传给平台配置器
（setup_platform.py）使用。不直接执行。

职责只有两件：.env 文件的准备 / 读 / 原子写，以及按键读值、改值（键不存在则追加）。
「某个键该写什么值」的规则不在这里——平台相关的由 setup_platform.py 各环节决定，
平台无关的（端口、启用的 Agent 等）由 setup_init.py 的向导步骤决定。
"""

import os
import re
import shutil

from setup_common import TerminalUI
from utils.atomic_json import atomic_write_text


# =============================================================================
# EnvManager — .env 文件操作
# =============================================================================

class EnvManager:
    """管理 .env 文件的读写"""

    def __init__(self, env_file, env_example=''):
        self.env_file = env_file
        self.env_example = env_example
        self.content = ''

    def prepare(self):
        """准备 .env 文件：不存在则从 .env.example 复制"""
        if not os.path.exists(self.env_file):
            if self.env_example and os.path.exists(self.env_example):
                shutil.copy2(self.env_example, self.env_file)
                TerminalUI.print_info("已从 .env.example 创建 .env")
            else:
                with open(self.env_file, 'w') as f:
                    f.write('')

    def load(self):
        """加载 .env 文件内容"""
        with open(self.env_file, 'r', encoding='utf-8') as f:
            self.content = f.read()

    def save(self):
        """保存 .env 文件（原子写：临时文件 + replace，写坏不伤原文件）"""
        if not atomic_write_text(
                self.env_file, self.content,
                os.path.dirname(self.env_file) or '.', tag='env-manager'):
            raise OSError(f"failed to save {self.env_file}")

    def get(self, key):
        """读取配置值"""
        match = re.search(r'^' + re.escape(key) + r'=(.*)$', self.content, re.MULTILINE)
        if match:
            return match.group(1).strip().strip('"').strip("'")
        return ''

    def set(self, key, value):
        """更新配置值"""
        pattern = r'^(' + re.escape(key) + r')=.*$'
        replacement = key + '=' + value
        new_content, count = re.subn(pattern, replacement, self.content, flags=re.MULTILINE)
        if count == 0:
            new_content = self.content.rstrip('\n') + '\n\n' + replacement + '\n'
        self.content = new_content

    def get_gateway_url(self) -> str:
        """读网关地址：新键 GATEWAY_URL 优先，兼容老 .env 里的 FEISHU_GATEWAY_URL"""
        return self.get('GATEWAY_URL') or self.get('FEISHU_GATEWAY_URL')
