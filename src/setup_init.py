#!/usr/bin/env python3
"""setup.sh init 交互式初始化脚本

由 setup.sh init 子命令调用，不直接执行。

用法:
    python3 setup_init.py <source_dir>

参数:
    source_dir: 项目根目录

向导流程（run 两阶段；▸ = 委托 platform_cfg configurator 的平台差异段）:

    阶段一 配置 .env
      1    《IM 平台》     选择 IM 平台 → 构建 platform_cfg
      2 ▸  《平台连接》    feishu 部署模式+应用凭证；
                            wechat 部署模式同构，另含《微信登录》扫码
      3 ▸  《用户身份》    feishu OWNER_ID；wechat 不覆盖 → 跳过
                            （身份由步骤 2 扫码获得）
      4    《回调服务》    PORT/URL/SOCKET + 权限请求超时；
                            URL 公网提示 ▸ public_callback_url_hint
      5    《会话设置》    默认目录（平台无关）+ 会话模式 ▸
                            （feishu：模式分支 CHAT_ID/话题跟随/群聊四件套；
                            wechat 不覆盖 → 本环节只剩默认目录）
      6    《Agent 命令》  ENABLED_AGENTS / *_COMMAND / DEFAULT_AGENT
    阶段二 部署
      7 依赖检测   8 ▸ SDK 引导   9 PYTHON_PATH   10 Hook 配置
      11 启动服务  12 完成提示

分层规则: 主流程零平台字面量（IM 平台选择除外）；环节级差异经
run → _configure_platform_* 委托，环节内段级差异直调 platform_cfg
钩子；configurator 钩子空实现 = 该平台无此段，主流程调用处无需 if。
"""

import errno
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
from typing import List, Optional

# 向导与服务端共用纯工具（stores/utils），统一在头部注入路径
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'server'))

from utils.atomic_json import atomic_load_json, atomic_write_text  # noqa: E402


# =============================================================================
# Terminal — 终端环境基础设施
# =============================================================================

class Terminal:
    """终端环境管理：初始化、前台进程组控制

    解决两类终端问题：
    1. 子进程抢占前台：依赖检测通过用户的 shell（zsh/bash -ic）
       检测 claude CLI，这些 shell 会启用 job control 并调用 tcsetpgrp() 抢占前台，
       退出后终端的前台进程组可能已不在本进程，导致后续 print() 触发 SIGTTOU 被挂起。
    2. 非终端环境：setup.sh 通过管道调用时 stdin/stdout 可能不是终端，
       需要打开 /dev/tty 确保交互式组件能正常读写。
    """

    @staticmethod
    def init():
        """初始化终端环境（程序启动时调用一次）

        1. 忽略 SIGTTOU/SIGTTIN：防止进程因写/读终端而被挂起
        2. 确保 stdin/stdout 连接到终端
        3. 抢到前台进程组
        """
        # 忽略后台终端操作信号
        for name in ('SIGTTOU', 'SIGTTIN'):
            sig = getattr(signal, name, None)
            if sig is not None:
                signal.signal(sig, signal.SIG_IGN)

        # 如果 stdin/stdout 不是 tty，尝试打开 /dev/tty
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            try:
                tty_in = open('/dev/tty', 'r', buffering=1)
                tty_out = open('/dev/tty', 'w', buffering=1)
            except OSError:
                pass
            else:
                if not sys.stdin.isatty():
                    sys.stdin = tty_in
                else:
                    tty_in.close()
                if not sys.stdout.isatty():
                    sys.stdout = tty_out
                else:
                    tty_out.close()

        Terminal.ensure_foreground()

    @staticmethod
    def ensure_foreground():
        """确保当前进程在前台进程组

        依赖检测中通过用户 shell 检测 claude CLI 时，shell 可能抢占前台进程组。
        每次读取按键前调用，防止 termios 操作（setraw/tcsetattr）因非前台而失败。
        """
        if not all(hasattr(os, attr) for attr in ('getpgrp', 'tcgetpgrp', 'tcsetpgrp')):
            return
        try:
            fd = sys.stdin.fileno()
            if not os.isatty(fd):
                return
            if os.tcgetpgrp(fd) != os.getpgrp():
                os.tcsetpgrp(fd, os.getpgrp())
        except OSError:
            pass


# =============================================================================
# EditableBuffer — 可编辑文本缓冲区
# =============================================================================

class EditableBuffer:
    """带光标位置的可编辑字符串，支持插入、删除、左右移动"""

    def __init__(self, text=''):
        self.buf = list(text)
        self.cursor = len(self.buf)

    def insert(self, ch):
        self.buf.insert(self.cursor, ch)
        self.cursor += 1

    def backspace(self):
        if self.cursor > 0:
            self.buf.pop(self.cursor - 1)
            self.cursor -= 1
            return True
        return False

    def move_left(self):
        if self.cursor > 0:
            self.cursor -= 1

    def move_right(self):
        if self.cursor < len(self.buf):
            self.cursor += 1

    def clear(self):
        self.buf.clear()
        self.cursor = 0

    def handle_key(self, key):
        """处理按键，返回 True 表示已处理，False 表示未识别

        支持: left, right, backspace, 可打印字符
        不处理: enter, esc, up, down（由调用方决定语义）
        """
        if key == 'left':
            self.move_left()
        elif key == 'right':
            self.move_right()
        elif key in ('\x7f', '\x08'):
            self.backspace()
        elif len(key) == 1 and key.isprintable():
            self.insert(key)
        else:
            return False
        return True

    @property
    def text(self):
        return ''.join(self.buf)

    def display(self, mask=False):
        """返回带光标标记的显示字符串（光标位置字符反显）"""
        chars = ['*'] * len(self.buf) if mask else list(self.buf)
        before = ''.join(chars[:self.cursor])
        if self.cursor < len(chars):
            cursor_char = f"\033[7m{chars[self.cursor]}\033[0m"
        else:
            cursor_char = "\033[7m \033[0m"
        after = ''.join(chars[self.cursor + 1:]) if self.cursor < len(chars) else ''
        return before + cursor_char + after

    def __bool__(self):
        return bool(self.buf)

    def __len__(self):
        return len(self.buf)


# =============================================================================
# TerminalUI — 终端交互组件
# =============================================================================

class TerminalUI:
    """终端交互 UI 组件：颜色输出、选择器、输入框"""

    # ANSI 颜色
    GREEN = '\033[32m'
    YELLOW = '\033[33m'
    RED = '\033[31m'
    BLUE = '\033[34m'
    CYAN = '\033[36m'
    BOLD = '\033[1m'
    DIM = '\033[2m'
    NC = '\033[0m'

    # --- 输出方法 ---

    @classmethod
    def print_success(cls, msg):
        print(f"  {cls.GREEN}\u2713{cls.NC} {msg}")

    @classmethod
    def print_warning(cls, msg):
        print(f"  {cls.YELLOW}\u26a0{cls.NC} {msg}")

    @classmethod
    def print_error(cls, msg):
        print(f"  {cls.RED}\u2717{cls.NC} {msg}")

    @classmethod
    def print_info(cls, msg):
        print(f"  {cls.BLUE}\u2139{cls.NC} {msg}")

    @classmethod
    def print_section(cls, title):
        print(f"\n{cls.CYAN}\u2501\u2501\u2501 {cls.BOLD}{title}{cls.NC}{cls.CYAN} \u2501\u2501\u2501{cls.NC}")

    @classmethod
    def print_banner(cls, title, width=50):
        print(f"\n{cls.CYAN}{'=' * width}{cls.NC}")
        print(f"{cls.BOLD}  {title}{cls.NC}")
        print(f"{cls.CYAN}{'=' * width}{cls.NC}")

    @classmethod
    def print_dim(cls, msg):
        print(f"  {cls.DIM}{msg}{cls.NC}")

    @staticmethod
    def print_text(msg=''):
        print(f"  {msg}" if msg else '')

    # --- 内部方法 ---

    @staticmethod
    def _read_key():
        """读取单个按键（支持方向键等特殊键）"""
        import tty
        import termios
        Terminal.ensure_foreground()
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            ch = sys.stdin.read(1)
            if ch == '\x1b':
                seq = sys.stdin.read(2)
                if seq == '[A':
                    return 'up'
                if seq == '[B':
                    return 'down'
                if seq == '[C':
                    return 'right'
                if seq == '[D':
                    return 'left'
                return 'esc'
            if ch in ('\r', '\n'):
                return 'enter'
            if ch == '\x03':
                raise KeyboardInterrupt
            return ch
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)

    @classmethod
    def hidden_cursor(cls):
        """上下文管理器：隐藏终端光标，退出时恢复

        用法:
            with cls.hidden_cursor():
                # 交互循环中使用 EditableBuffer.display() 的反显光标
        """
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            sys.stdout.write('\033[?25l')
            sys.stdout.flush()
            try:
                yield
            finally:
                sys.stdout.write('\033[?25h')
                sys.stdout.flush()

        return _ctx()

    @classmethod
    def _raw_input(cls, mask=False):
        """基于 _read_key 的行输入，支持左右移动光标

        Args:
            mask: True 时回显 *，False 时回显原文
        """
        eb = EditableBuffer()

        def _redraw():
            sys.stdout.write(f"\r\033[4C")  # 回到 "> " 之后
            sys.stdout.write('\033[K')       # 清当前行到行尾（不影响下方）
            sys.stdout.write(eb.display(mask=mask))
            sys.stdout.flush()

        with cls.hidden_cursor():
            _redraw()  # 初始绘制反显光标
            while True:
                key = cls._read_key()
                if key == 'enter':
                    sys.stdout.write(f"\r\033[4C\033[J")
                    if mask:
                        sys.stdout.write('*' * len(eb))
                    else:
                        sys.stdout.write(eb.text)
                    sys.stdout.write('\n')
                    sys.stdout.flush()
                    return eb.text
                if eb.handle_key(key):
                    _redraw()

    @staticmethod
    def _visible_width(text):
        """计算文本在终端中的可见宽度（去除 ANSI 转义码，CJK 字符算 2 列）"""
        # 去除 ANSI 转义码
        stripped = re.sub(r'\033\[[^m]*m', '', text)
        width = 0
        for ch in stripped:
            cp = ord(ch)
            # CJK 统一表意文字 + 全角符号
            if (0x2E80 <= cp <= 0x9FFF or 0xF900 <= cp <= 0xFAFF
                    or 0xFE30 <= cp <= 0xFE4F or 0xFF00 <= cp <= 0xFF60
                    or 0x20000 <= cp <= 0x2FA1F):
                width += 2
            else:
                width += 1
        return width

    @classmethod
    def _visual_line_count(cls, text):
        """计算一行文本在终端中实际占用的视觉行数（考虑自动换行）"""
        cols = shutil.get_terminal_size((80, 24)).columns
        w = cls._visible_width(text)
        if w == 0:
            return 1
        return (w + cols - 1) // cols

    @classmethod
    def _render_hint(cls, hint):
        """渲染引用块提示，返回行数"""
        if not hint:
            return 0
        lines = hint.split('\n')
        for line in lines:
            sys.stdout.write(f"  {cls.DIM}\u2503 {line}{cls.NC}\n")
        return len(lines)

    # --- 交互组件 ---

    @classmethod
    def select_option(cls, prompt, options, default=0, hint=''):
        """箭头键选择器

        Args:
            prompt: 提示文字
            options: [(label, description), ...] 选项列表
            default: 默认选中索引
            hint: 可选的引用块提示文字

        Returns:
            选中的索引
        """
        current = default
        sys.stdout.write(f"\n{cls.CYAN}?{cls.NC} {cls.BOLD}{prompt}{cls.NC}\n")
        cls._render_hint(hint)
        sys.stdout.flush()

        with cls.hidden_cursor():
            while True:
                total_lines = 0
                for i, (label, desc) in enumerate(options):
                    if i == current:
                        line = f"  {cls.CYAN}>{cls.NC} {cls.BOLD}{label}{cls.NC}"
                    else:
                        line = f"    {cls.DIM}{label}{cls.NC}"
                    if desc:
                        line += f"  {cls.DIM}{desc}{cls.NC}"
                    sys.stdout.write(line + '\n')
                    total_lines += cls._visual_line_count(line)
                sys.stdout.flush()

                key = cls._read_key()
                if key == 'up' and current > 0:
                    current -= 1
                elif key == 'down' and current < len(options) - 1:
                    current += 1
                elif key == 'enter':
                    sys.stdout.write(f"\033[{total_lines}A\033[J")
                    sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {options[current][0]}\n")
                    sys.stdout.flush()
                    return current

                sys.stdout.write(f"\033[{total_lines}A\033[J")
                sys.stdout.flush()

    @classmethod
    def select_action_or_exit(cls, prompt, options, hint='', exit_index=-1):
        """通用操作选择器，支持退出选项

        Args:
            prompt: 提示文字
            options: [(label, desc), ...] 选项列表
            hint: 可选的引用块提示文字
            exit_index: 退出选项索引（默认 -1 即最后一个）

        Returns:
            选中的索引
        """
        if exit_index < 0:
            exit_index = len(options) + exit_index
        idx = cls.select_option(prompt, options, hint=hint)
        if idx == exit_index:
            cls.print_warning("已取消")
            sys.exit(0)
        return idx

    @classmethod
    def select_multi(cls, prompt, options, default=None, validate=None):
        """多选选择器（空格切换选中，回车确认）

        Args:
            prompt: 提示文字
            options: [(label, description), ...] 选项列表
            default: 默认选中的索引列表，如 [0, 1]
            validate: 校验函数，接收选中索引列表，返回 None 通过，返回字符串为错误提示

        Returns:
            选中的索引列表
        """
        if default is None:
            default = []
        selected = set(default)
        current = 0
        error_msg = ''

        sys.stdout.write(f"\n{cls.CYAN}?{cls.NC} {cls.BOLD}{prompt}{cls.NC}\n")
        sys.stdout.flush()

        with cls.hidden_cursor():
            while True:
                total_lines = 0
                for i, (label, desc) in enumerate(options):
                    check = f"{cls.GREEN}✓{cls.NC}" if i in selected else " "
                    if i == current:
                        line = f"  {cls.CYAN}>{cls.NC} [{check}] {cls.BOLD}{label}{cls.NC}"
                    else:
                        line = f"    [{check}] {cls.DIM}{label}{cls.NC}"
                    if desc:
                        line += f"  {cls.DIM}{desc}{cls.NC}"
                    sys.stdout.write(line + '\n')
                    total_lines += cls._visual_line_count(line)
                if error_msg:
                    err_line = f"  {cls.YELLOW}\u26a0{cls.NC} {error_msg}"
                    sys.stdout.write(err_line + '\n')
                    total_lines += 1
                    error_msg = ''
                sys.stdout.flush()

                key = cls._read_key()
                if key == 'up' and current > 0:
                    current -= 1
                elif key == 'down' and current < len(options) - 1:
                    current += 1
                elif key == ' ':
                    if current in selected:
                        selected.discard(current)
                    else:
                        selected.add(current)
                elif key == 'enter':
                    result = sorted(selected)
                    if validate:
                        error_msg = validate(result) or ''
                    if not error_msg:
                        sys.stdout.write(f"\033[{total_lines}A\033[J")
                        labels = [options[i][0] for i in result]
                        sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {', '.join(labels)}\n")
                        sys.stdout.flush()
                        return result

                sys.stdout.write(f"\033[{total_lines}A\033[J")
                sys.stdout.flush()

    @classmethod
    def input_value(cls, prompt, required=False, secret=False, hint='', validate=None):
        """纯文本输入（无默认值）

        Args:
            prompt: 提示文字
            required: 是否必填
            secret: 是否隐藏输入
            hint: 可选的引用块提示文字
            validate: 校验函数，返回 None 通过，返回字符串为错误提示

        Returns:
            用户输入的值
        """
        suffix = "" if required else f" {cls.DIM}(可选，回车跳过){cls.NC}"

        sys.stdout.write(f"\n{cls.CYAN}?{cls.NC} {cls.BOLD}{prompt}{cls.NC}{suffix}\n")
        if hint:
            cls._render_hint(hint)
        sys.stdout.flush()

        error_msg = ""
        while True:
            sys.stdout.write(f"  {cls.CYAN}>{cls.NC} ")
            if error_msg:
                sys.stdout.write(f"\n  {cls.YELLOW}\u26a0{cls.NC} {error_msg}")
                sys.stdout.write(f"\033[1A\r\033[4C")
            sys.stdout.flush()

            value = cls._raw_input(mask=secret)
            value = value.strip()

            prev_had_error = bool(error_msg)
            error_msg = ""
            if required and not value:
                error_msg = "此项为必填"
            elif value and validate:
                error_msg = validate(value) or ""

            if error_msg:
                sys.stdout.write("\033[1A\033[J")
                continue

            sys.stdout.write("\033[1A\033[J")
            if value:
                result_display = value[:3] + '***' if secret else value
                sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {result_display}\n")
            else:
                sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {cls.DIM}(未配置){cls.NC}\n")
            sys.stdout.flush()
            return value

    @classmethod
    def input_or_keep(cls, prompt, existing='', required=False, secret=False, hint='', validate=None):
        """有已配置值时提供选择 + 内联输入

        Args:
            prompt: 提示文字
            existing: 已配置的值
            required: 是否必填
            secret: 是否隐藏显示
            hint: 可选的引用块提示文字
            validate: 校验函数

        Returns:
            用户最终确认的值
        """
        if not existing:
            return cls.input_value(prompt, required=required, secret=secret, hint=hint, validate=validate)

        display = existing[:3] + '***' if secret else existing
        current = 0
        eb = EditableBuffer()
        error_msg = ""

        sys.stdout.write(f"\n{cls.CYAN}?{cls.NC} {cls.BOLD}{prompt}{cls.NC}\n")
        cls._render_hint(hint)
        sys.stdout.flush()

        def _draw():
            lines = 0
            if current == 0:
                line1 = f"  {cls.CYAN}>{cls.NC} {cls.BOLD}{display}{cls.NC}  {cls.DIM}当前配置{cls.NC}"
                line2 = f"    {cls.DIM}自定义输入...{cls.NC}"
            else:
                line1 = f"    {cls.DIM}{display}{cls.NC}  {cls.DIM}当前配置{cls.NC}"
                line2 = f"  {cls.CYAN}>{cls.NC} {eb.display(mask=secret)}"
            sys.stdout.write(line1 + '\n')
            lines += cls._visual_line_count(line1)
            sys.stdout.write(line2 + '\n')
            lines += cls._visual_line_count(line2)
            if error_msg:
                err_line = f"  {cls.YELLOW}\u26a0{cls.NC} {error_msg}"
                sys.stdout.write(err_line + '\n')
                lines += cls._visual_line_count(err_line)
            sys.stdout.flush()
            return lines

        with cls.hidden_cursor():
            drawn_lines = _draw()

            while True:
                key = cls._read_key()

                if current == 0:
                    error_msg = ""
                    if key == 'down':
                        current = 1
                    elif key == 'enter':
                        sys.stdout.write(f"\033[{drawn_lines}A\033[J")
                        sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {display}\n")
                        sys.stdout.flush()
                        return existing
                else:
                    if key == 'up':
                        eb.clear()
                        current = 0
                        error_msg = ""
                    elif key == 'enter':
                        value = eb.text.strip()
                        if required and not value:
                            error_msg = "此项为必填"
                            eb.clear()
                        elif value and validate:
                            err = validate(value)
                            if err:
                                error_msg = err
                                eb.clear()
                            else:
                                sys.stdout.write(f"\033[{drawn_lines}A\033[J")
                                result_display = value[:3] + '***' if secret and value else value
                                sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {result_display}\n")
                                sys.stdout.flush()
                                return value
                        else:
                            sys.stdout.write(f"\033[{drawn_lines}A\033[J")
                            result_display = value[:3] + '***' if secret and value else value
                            sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {result_display or cls.DIM + '(未配置)' + cls.NC}\n")
                            sys.stdout.flush()
                            return value
                    elif key == 'esc':
                        eb.clear()
                        current = 0
                        error_msg = ""
                    elif eb.handle_key(key):
                        error_msg = ""

                sys.stdout.write(f"\033[{drawn_lines}A\033[J")
                drawn_lines = _draw()

    @classmethod
    def input_list(cls, prompt, existing=None, hint=''):
        """动态列表编辑器

        Args:
            prompt: 提示文字
            existing: 已有项列表
            hint: 可选的引用块提示文字

        Returns:
            编辑后的列表
        """
        items = list(existing) if existing else []
        current = len(items) + 1 if items else len(items)
        eb = EditableBuffer()
        editing = False

        sys.stdout.write(f"\n{cls.CYAN}?{cls.NC} {cls.BOLD}{prompt}{cls.NC}\n")
        cls._render_hint(hint)
        sys.stdout.flush()

        def _total_options():
            return len(items) + 2

        def _draw():
            lines = 0
            for i, item in enumerate(items):
                if i == current and not editing:
                    line = f"  {cls.CYAN}>{cls.NC} {cls.BOLD}{i + 1}. {item}{cls.NC}  {cls.DIM}Delete 删除{cls.NC}"
                else:
                    line = f"    {cls.DIM}{i + 1}. {item}{cls.NC}"
                sys.stdout.write(line + '\n')
                lines += cls._visual_line_count(line)
            add_idx = len(items)
            if current == add_idx:
                if editing:
                    line = f"  {cls.CYAN}>{cls.NC} + {eb.display()}"
                else:
                    line = f"  {cls.CYAN}>{cls.NC} {cls.BOLD}+ 添加新命令...{cls.NC}"
            else:
                line = f"    {cls.DIM}+ 添加新命令...{cls.NC}"
            sys.stdout.write(line + '\n')
            lines += cls._visual_line_count(line)
            done_idx = len(items) + 1
            if current == done_idx:
                line = f"  {cls.CYAN}>{cls.NC} {cls.GREEN}\u2713 完成{cls.NC}"
            else:
                line = f"    {cls.DIM}\u2713 完成{cls.NC}"
            sys.stdout.write(line + '\n')
            lines += cls._visual_line_count(line)
            sys.stdout.flush()
            return lines

        with cls.hidden_cursor():
            drawn_lines = _draw()

            while True:
                key = cls._read_key()

                if editing:
                    if key == 'enter':
                        value = eb.text.strip()
                        if value:
                            items.append(value)
                        eb.clear()
                        editing = False
                        current = len(items)
                    elif key == 'esc':
                        eb.clear()
                        editing = False
                    elif key in ('\x7f', '\x08') and not eb:
                        # 空 buf 退格 → 退出编辑模式
                        editing = False
                    else:
                        eb.handle_key(key)
                else:
                    if key == 'up' and current > 0:
                        current -= 1
                    elif key == 'down' and current < _total_options() - 1:
                        current += 1
                    elif key in ('\x7f', '\x08'):
                        if current < len(items):
                            items.pop(current)
                            if current >= len(items) and current > 0:
                                current = len(items) - 1 if items else 0
                    elif key == 'enter':
                        if current == len(items):
                            editing = True
                        elif current == len(items) + 1:
                            # 完成 — 检查重复
                            seen = set()
                            dupes = []
                            for item in items:
                                if item in seen and item not in dupes:
                                    dupes.append(item)
                                seen.add(item)
                            if dupes:
                                sys.stdout.write(f"\033[{drawn_lines}A\033[J")
                                choice = cls.select_action_or_exit(
                                    f"检测到重复配置: {', '.join(dupes)}",
                                    options=[("自动去重", "保留第一个，移除重复项"),
                                             ("忽略", "保持重复继续"),
                                             ("取消", "退出初始化")])
                                if choice == 0:
                                    items = list(dict.fromkeys(items))
                            sys.stdout.write(f"\033[{drawn_lines}A\033[J")
                            if items:
                                sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {', '.join(items)}\n")
                            else:
                                sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {cls.DIM}(未配置){cls.NC}\n")
                            sys.stdout.flush()
                            return items
                    elif len(key) == 1 and key.isprintable() and current == len(items):
                        editing = True
                        eb.clear()
                        eb.insert(key)

                sys.stdout.write(f"\033[{drawn_lines}A\033[J")
                drawn_lines = _draw()

    @classmethod
    def review_settings(cls, prompt, items, hint=''):
        """预览+按需编辑的配置列表

        展示一组配置项及其当前值，光标默认在"无需修改，继续"上。
        用户可上下键选中配置项，回车后原地编辑。

        Args:
            prompt: 标题
            items: [(key, value, validate_fn_or_None, description?), ...] 配置项列表
                   description 可选，不传则不显示行内说明
            hint: 可选引用块提示

        Returns:
            Dict[str, str] — 编辑后的 {key: value} 字典
        """
        # 可变副本
        values = [item[1] for item in items]
        original_values = list(values)
        n_items = len(items)
        current = n_items  # 默认光标在"继续"上
        editing = False
        eb = EditableBuffer()
        error_msg = ""

        sys.stdout.write(f"\n{cls.CYAN}?{cls.NC} {cls.BOLD}{prompt}{cls.NC}\n")
        cls._render_hint(hint)
        sys.stdout.flush()

        def _draw():
            lines = 0
            for i in range(n_items):
                key = items[i][0]
                val = values[i]
                desc = items[i][3] if len(items[i]) > 3 else ''
                desc_suffix = f"  {cls.DIM}{desc}{cls.NC}" if desc else ''
                if i == current and editing:
                    line = f"  {cls.CYAN}>{cls.NC} {key} = {eb.display()}"
                elif i == current:
                    val_display = val if val else f"{cls.DIM}(未配置){cls.NC}"
                    line = f"  {cls.CYAN}>{cls.NC} {cls.BOLD}{key}{cls.NC} = {val_display}{desc_suffix}"
                else:
                    val_display = val if val else f"(未配置)"
                    line = f"    {cls.DIM}{key} = {val_display}{cls.NC}{desc_suffix}"
                sys.stdout.write(line + '\n')
                lines += cls._visual_line_count(line)
            # "继续" 选项（根据是否有修改切换文案）
            changed = values != original_values
            confirm_text = "确认，继续" if changed else "无需修改，继续"
            if current == n_items:
                line = f"  {cls.CYAN}>{cls.NC} {cls.BOLD}{confirm_text}{cls.NC}"
            else:
                line = f"    {cls.DIM}{confirm_text}{cls.NC}"
            sys.stdout.write(line + '\n')
            lines += cls._visual_line_count(line)
            if error_msg:
                line = f"  {cls.YELLOW}\u26a0{cls.NC} {error_msg}"
                sys.stdout.write(line + '\n')
                lines += cls._visual_line_count(line)
            sys.stdout.flush()
            return lines

        with cls.hidden_cursor():
            drawn_lines = _draw()

            while True:
                key = cls._read_key()

                if editing:
                    if key == 'enter':
                        value = eb.text.strip()
                        validate = items[current][2]
                        if value and validate:
                            err = validate(value)
                            if err:
                                error_msg = err
                                eb.clear()
                            else:
                                values[current] = value
                                editing = False
                                error_msg = ""
                        else:
                            values[current] = value
                            editing = False
                            error_msg = ""
                        eb.clear()
                    elif key == 'esc':
                        editing = False
                        error_msg = ""
                        eb.clear()
                    elif eb.handle_key(key):
                        error_msg = ""
                else:
                    if key == 'up' and current > 0:
                        current -= 1
                    elif key == 'down' and current < n_items:
                        current += 1
                    elif key == 'enter':
                        if current == n_items:
                            # "继续" — 输出最终结果并返回
                            sys.stdout.write(f"\033[{drawn_lines}A\033[J")
                            for i in range(n_items):
                                k = items[i][0]
                                v = values[i]
                                v_display = v if v else f"{cls.DIM}(未配置){cls.NC}"
                                sys.stdout.write(f"  {cls.GREEN}>{cls.NC} {k} = {v_display}\n")
                            sys.stdout.flush()
                            return {items[i][0]: values[i] for i in range(n_items)}
                        else:
                            # 进入编辑模式
                            editing = True
                            error_msg = ""

                sys.stdout.write(f"\033[{drawn_lines}A\033[J")
                drawn_lines = _draw()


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
                TerminalUI.print_info(f"已从 .env.example 创建 .env")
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


# =============================================================================
# DependencyChecker — 依赖检测
# =============================================================================

class DependencyChecker:
    """检测运行环境依赖"""

    def __init__(self, python_path=''):
        self.python_path = python_path or sys.executable

    def check_all(self, enabled_agents: Optional[List[str]] = None):
        """检测所有依赖，返回是否全部满足"""
        TerminalUI.print_section("检测环境依赖")
        all_ok = True

        # Python 3
        try:
            ver = subprocess.check_output([self.python_path, '--version'],
                                          stderr=subprocess.STDOUT, universal_newlines=True).strip()
            TerminalUI.print_success(f"python3: {ver} ({self.python_path})")
        except Exception:
            TerminalUI.print_error("python3: 未找到")
            all_ok = False

        # 必需依赖
        for dep in ('curl', 'bash'):
            if shutil.which(dep):
                try:
                    ver = subprocess.check_output([dep, '--version'],
                                                  stderr=subprocess.STDOUT, universal_newlines=True).split('\n')[0]
                    TerminalUI.print_success(f"{dep}: {ver}")
                except Exception:
                    TerminalUI.print_success(f"{dep}: 已安装")
            else:
                TerminalUI.print_error(f"{dep}: 未安装")
                all_ok = False

        # 可选依赖
        optional = [('jq', '将使用 Python 作为降级方案'), ('socat', '将使用 Python socket_client')]
        for dep, fallback in optional:
            if shutil.which(dep):
                TerminalUI.print_success(f"{dep}: 已安装 (可选)")
            else:
                TerminalUI.print_info(f"{dep}: 未安装 (可选，{fallback})")

        # Agent CLI 检测
        self._check_agent_commands(enabled_agents or ['claude'])

        if all_ok:
            TerminalUI.print_text()
            TerminalUI.print_success("所有必需依赖已满足")
        else:
            TerminalUI.print_text()
            TerminalUI.print_error("缺少必需依赖，请安装后重试")

        return all_ok

    def run_in_user_shell(self, cmd, timeout=10):
        """通过用户的交互式 shell 执行命令

        与后端 build_shell_cmd (utils/shell.py) 使用相同的 shell 参数：
        zsh/bash 用 -ic，fish 用 -c，其他 POSIX 用 -lc。bash 用 -ic
        （interactive）是为了绕过 ~/.bashrc 的非交互早退保护，让用户自定义
        的函数/别名（如 claude 包装函数）能加载，须与 build_shell_cmd 同步。

        Args:
            cmd: 要执行的命令字符串
            timeout: 超时秒数

        Returns:
            subprocess.CompletedProcess，非超时的执行失败返回 None

        Raises:
            subprocess.TimeoutExpired: 超时表示命令已启动并在执行中，与
                "命令不存在"性质不同，交由调用方按语义处理
        """
        user_shell = os.environ.get('SHELL', '/bin/bash')
        shell_name = os.path.basename(user_shell)

        if shell_name in ('zsh', 'bash'):
            shell_args = ['-ic']
        elif shell_name == 'fish':
            shell_args = ['-c']
        else:
            shell_args = ['-lc']

        try:
            # start_new_session 避免 bash/zsh -ic 抢占终端前台组、挂起 setup.sh init 交互菜单（SIGTTIN/SIGTTOU）
            return subprocess.run(
                [user_shell] + shell_args + [cmd],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, timeout=timeout,
                start_new_session=True)
        except subprocess.TimeoutExpired:
            # 显式向上抛，不与下面的失败一起静默成 None
            raise
        except Exception:
            return None

    def _check_agent_commands(self, enabled_agents: List[str]):
        """通过用户 shell 检测已启用 agent 的 CLI"""
        agents = {
            'claude': ('claude', 'https://claude.ai/code'),
            'codex': ('codex', 'https://github.com/openai/codex'),
        }
        for agent_type in enabled_agents:
            cmd, url = agents.get(agent_type, (agent_type, ''))
            try:
                result = self.run_in_user_shell(f'command -v {cmd}')
            except subprocess.TimeoutExpired:
                TerminalUI.print_warning(f"{cmd}: 检测超时")
                continue
            if result is None:
                TerminalUI.print_warning(f"{cmd}: 检测失败（用户 shell 无法执行）")
                continue
            cmd_path = result.stdout.strip().split('\n')[-1] if result.returncode == 0 else ''
            if cmd_path:
                # 取版本号失败不影响可用性判定，退化为只显示路径
                try:
                    ver_result = self.run_in_user_shell(f'{cmd} --version')
                except subprocess.TimeoutExpired:
                    ver_result = None
                version = ver_result.stdout.strip().split('\n')[-1] if ver_result and ver_result.returncode == 0 else ''
                TerminalUI.print_success(f"{cmd}: {version or cmd_path}")
            else:
                TerminalUI.print_warning(f"{cmd}: 未找到")
                if url:
                    TerminalUI.print_dim(f"请确保已安装: {url}")

    def check_supports_print_flag(self, cmd):
        """检测命令是否支持 --print 参数

        通过用户 shell 执行 `cmd --print`，确保能检测到用户的别名/函数。
        根据错误信息判断：
        - stderr 含 "unknown option" 等关键词 → 不支持
        - exit code 127 → 命令未找到
        - 超时 → --print 已被接受并进入实际执行，返回 True
        - 其他非零退出（如缺少参数）→ --print 被识别，返回 True

        Args:
            cmd: 要检测的命令（可以是命令名、路径或别名）

        Returns:
            True 表示支持 --print 参数，False 表示不支持或检测失败
        """
        try:
            # 5 秒足够：不认识 --print 的 CLI 毫秒级就报错退出
            result = self.run_in_user_shell(cmd + ' --print', timeout=5)
        except subprocess.TimeoutExpired:
            # 跑满超时说明 --print 已被接受并进入实际执行，是"支持"的正向证据
            TerminalUI.print_dim(f"{cmd}: 检测超时，按支持 --print 处理")
            return True
        if result is None:
            return False
        stderr_lower = (result.stderr or '').lower()
        if 'unknown option' in stderr_lower or 'unrecognized option' in stderr_lower \
                or 'invalid option' in stderr_lower or 'unknown flag' in stderr_lower \
                or 'no such option' in stderr_lower or 'unexpected argument' in stderr_lower:
            return False
        if result.returncode == 127:
            return False
        return True

    def check_supports_exec_subcommand(self, cmd):
        """检测命令是否支持 exec 子命令（Codex 非交互模式）

        通过用户 shell 执行 `cmd exec --help`，检查退出码和输出。
        超时同 check_supports_print_flag，按"支持"处理。

        Args:
            cmd: 要检测的命令

        Returns:
            True 表示支持 exec 子命令，False 表示不支持或检测失败
        """
        try:
            result = self.run_in_user_shell(cmd + ' exec --help', timeout=5)
        except subprocess.TimeoutExpired:
            TerminalUI.print_dim(f"{cmd}: 检测超时，按支持 exec 处理")
            return True
        if result is None:
            return False
        if result.returncode == 127:
            return False
        # exec --help 成功返回帮助信息
        if result.returncode == 0:
            return True
        stderr_lower = (result.stderr or '').lower()
        stdout_lower = (result.stdout or '').lower()
        # 无此子命令的常见错误提示
        if 'unknown command' in stderr_lower or 'unknown command' in stdout_lower \
                or 'no such subcommand' in stderr_lower or 'unrecognized' in stderr_lower:
            return False
        return True

    def check_python_version(self, min_version):
        """检查 Python 版本是否 >= min_version (如 '3.8')"""
        major, minor = map(int, min_version.split('.'))
        return sys.version_info >= (major, minor)

    def check_lark_oapi(self):
        """检查 lark-oapi 是否可用"""
        try:
            import importlib.util
            return importlib.util.find_spec('lark_oapi') is not None
        except Exception:
            return False

    def install_lark_oapi(self):
        """安装 lark-oapi"""
        TerminalUI.print_info("正在安装 lark-oapi...")
        result = subprocess.run([self.python_path, '-m', 'pip', 'install', 'lark-oapi'],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                universal_newlines=True)
        if result.returncode == 0:
            TerminalUI.print_success("lark-oapi 安装成功")
            return True
        else:
            TerminalUI.print_error("lark-oapi 安装失败")
            TerminalUI.print_dim(f"手动安装: {self.python_path} -m pip install lark-oapi")
            return False


# =============================================================================
# JsonHookConfigurator — JSON 格式 Hook 配置基类
# =============================================================================

class JsonHookConfigurator:
    """Claude / Codex 共用的 JSON hook 配置写入流程

    两者的 hook 配置 schema 一致（{"hooks": {EVENT: [{"hooks": [...]}]}}），
    检测、追加、超时确认的逻辑完全相同。差异只有三处，由子类填：界面标题
    （SECTION_TITLE）、写入前动作（_before_write）、写入后提示（_after_write）。

    追加语义：事件已有其他 hook 时，把本项目 hook 追加进同一事件的数组与之共存，
    而非整体替换丢失用户已有配置。追加与「事件不存在时直接添加」同为非破坏操作，
    无需用户确认；只有 PermissionRequest 超时不一致才会弹确认。
    """

    SECTION_TITLE = ''  # 子类覆盖：print_section 的标题

    def __init__(self, hook_path, config_file):
        self.hook_path = hook_path
        self.config_file = config_file

    # --- 子类可覆盖的钩子 ---

    def _before_write(self):
        """写入前的平台特有动作（如 Codex 迁移清理旧版 config.toml 残留）"""

    def _after_write(self):
        """配置实际变更后的平台特有提示（如 Codex 的 hook 信任审查）"""

    # --- 主流程 ---

    def configure(self, server_timeout=600):
        """写入 hook 配置到目标 JSON 文件

        Args:
            server_timeout: PERMISSION_REQUEST_TIMEOUT 的值，用于计算 hook timeout
        """
        TerminalUI.print_section(self.SECTION_TITLE)

        if not os.path.exists(self.hook_path):
            TerminalUI.print_error(f"Hook 脚本不存在: {self.hook_path}")
            return False

        # 确保脚本可执行
        os.chmod(self.hook_path, 0o755)

        self._before_write()

        # 创建配置目录
        os.makedirs(os.path.dirname(self.config_file), exist_ok=True)

        # hook timeout = 服务端超时 + 60s
        hook_timeout = server_timeout + 60
        desired_hooks = self._build_desired_hooks(hook_timeout)
        config = self._load_config()

        TerminalUI.print_dim(f"配置文件: {self.config_file}")
        changed, pending_timeout = self._merge_hooks(config, desired_hooks, hook_timeout)
        # 超时确认放在状态检测之后，先让用户看到所有事件的处理结果再决策
        if self._resolve_timeout(pending_timeout, hook_timeout, server_timeout):
            changed = True

        if changed:
            with open(self.config_file, 'w') as f:
                json.dump(config, f, indent=2)
                f.write('\n')
            self._after_write()

        return True

    def _build_desired_hooks(self, hook_timeout):
        """本项目期望的 hooks 配置"""
        return {
            "UserPromptSubmit": [{
                "hooks": [{"type": "command", "command": self.hook_path}]
            }],
            "PermissionRequest": [{
                "hooks": [{"type": "command", "command": self.hook_path, "timeout": hook_timeout}]
            }],
            "Stop": [{
                "hooks": [{"type": "command", "command": self.hook_path}]
            }]
        }

    def _load_config(self):
        """读取现有配置；文件缺失或内容损坏时按空配置处理"""
        config = {}
        try:
            with open(self.config_file, 'r') as f:
                config = json.load(f)
        except Exception:
            pass
        if 'hooks' not in config:
            config['hooks'] = {}
        return config

    def _find_our_hook(self, entries):
        """在某事件的 hook 条目里找出指向本项目脚本的那个，没有则返回 None"""
        real_hook_path = os.path.realpath(self.hook_path)
        for entry in entries:
            for hook in entry.get('hooks', []):
                cmd = hook.get('command', '')
                try:
                    tokens = shlex.split(cmd)
                except ValueError:
                    tokens = cmd.split()
                for token in tokens:
                    try:
                        if os.path.realpath(os.path.expanduser(token)) == real_hook_path:
                            return hook
                    except Exception:
                        pass
        return None

    def _merge_hooks(self, config, desired_hooks, hook_timeout):
        """合并本项目 hook，返回 (是否有变更, 待确认超时的 [(event, hook dict)])

        缺失则添加、已有其他 hook 则追加，两者均非破坏操作，直接处理不询问。
        """
        changed = False
        pending_timeout = []
        for event, desired in desired_hooks.items():
            if event not in config['hooks']:
                config['hooks'][event] = desired
                changed = True
                TerminalUI.print_success(f"{event} — 已添加")
                continue
            our_hook = self._find_our_hook(config['hooks'][event])
            if our_hook is None:
                # 检测到其他 hook：直接追加本项目 hook（非破坏，保留原有配置）
                config['hooks'][event].append(desired[0])
                changed = True
                TerminalUI.print_success(f"{event} — 已追加")
            elif event == 'PermissionRequest' and our_hook.get('timeout', 0) != hook_timeout:
                # 已配置且指向我们的脚本，但超时对不上，留待用户确认
                pending_timeout.append((event, our_hook))
                TerminalUI.print_warning(
                    f"{event} — 超时配置不一致 "
                    f"(当前 {our_hook.get('timeout', 0)}s, 建议 {hook_timeout}s)")
            else:
                TerminalUI.print_success(f"{event} — 无需变更")
        return changed, pending_timeout

    def _resolve_timeout(self, pending_timeout, hook_timeout, server_timeout):
        """逐个确认超时不一致的 hook 是否更新，返回是否有实际更新"""
        changed = False
        for event, our_hook in pending_timeout:
            idx = TerminalUI.select_action_or_exit(
                f"{event} hook 超时需要更新为 {hook_timeout}s，是否更新？",
                hint=f"服务端超时: {server_timeout}s, Hook 超时建议: {server_timeout} + 60 = {hook_timeout}s",
                options=[("更新", f"设置为 {hook_timeout}s"),
                         ("跳过", "保留当前超时配置"),
                         ("取消", "退出初始化")])
            if idx == 0:
                # 只更新 timeout，不覆盖整个 hook 配置
                our_hook['timeout'] = hook_timeout
                TerminalUI.print_success(f"已更新 {event} hook 超时为 {hook_timeout}s")
                changed = True
            else:
                TerminalUI.print_info(f"已跳过 {event} hook 超时更新")
        return changed


# =============================================================================
# ClaudeHookConfigurator — settings.json Hook 配置
# =============================================================================

class ClaudeHookConfigurator(JsonHookConfigurator):
    """管理 Claude Code Hook 配置（~/.claude/settings.json）"""

    SECTION_TITLE = "配置 Claude Code Hook"


# =============================================================================
# CodexHookConfigurator — hooks.json Hook 配置
# =============================================================================

class CodexHookConfigurator(JsonHookConfigurator):
    """管理 Codex CLI Hook 配置（~/.codex/hooks.json）

    schema 与 Claude settings.json 一致，主流程走基类；Codex 特有的是写入前
    迁移清理旧版 config.toml 残留、写入后提示 hook 信任审查。
    """

    SECTION_TITLE = "配置 Codex CLI Hook"

    def _before_write(self):
        # 迁移：清理 config.toml 里旧版的 inline hooks 残留（改用 hooks.json 后避免重复加载）
        config_toml = os.path.join(os.path.dirname(self.config_file), 'config.toml')
        if self._strip_legacy_inline_hooks(config_toml, self.hook_path) is True:
            TerminalUI.print_success("已清理 config.toml 旧版 inline hooks 残留")

    def _after_write(self):
        # Codex 特有：hook 定义新增/变更后需用户在 /hooks 信任才会运行
        TerminalUI.print_warning("Codex 的 hook 默认不自动运行，请重启 Codex 后在 /hooks 里信任本项目 hook")

    @staticmethod
    def _strip_legacy_inline_hooks(config_toml_path, hook_path):
        """从 config.toml 移除旧版 inline hooks 残留（command 指向本项目脚本的 [[hooks.*]] 段）

        旧版往 config.toml 写 [[hooks.*]] 段；新版改用 hooks.json 后，同一层两者并存会被
        Codex 合并加载（并警告），导致 hook 触发两次。

        判定与移除的粒度是 [[hooks.EVENT.hooks]] 子条目——同一事件段下可并存本项目
        和用户自己的 hook，只删 command 指向本项目脚本的子条目；某事件段的子条目被
        全部移除时才连同 [[hooks.EVENT]] 段头一起丢弃。

        用户自己的 hook 一律保留——包括不含 command 行的（如非 command 类型的 hook、
        command 行被注释掉的），这类无从判定归属，保留才是安全的默认。

        Returns:
            None   config.toml 不存在或读写失败
            False  无 [[hooks.*]] 段，或其中没有本项目残留
            True   已移除本项目残留
        """
        if not os.path.exists(config_toml_path):
            return None
        try:
            with open(config_toml_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()
        except Exception:
            return None

        if not any(l.strip().startswith('[[hooks.') for l in lines):
            return False

        real_hook = os.path.realpath(hook_path)
        # 顶级事件段头 [[hooks.EVENT]]；子段 [[hooks.EVENT.hooks]] 含点，不匹配
        top_section_re = re.compile(r'^\[\[hooks\.[^.\]]+\]\]')
        # 事件段下的 hook 子条目 [[hooks.EVENT.hooks]]
        sub_section_re = re.compile(r'^\[\[hooks\.[^.\]]+\.hooks\]\]')

        def _command_paths(cmd_line):
            """取 command 右值里的路径候选，兼容字符串与数组两种写法"""
            val = cmd_line.split('=', 1)[1].strip()
            if val.startswith('['):
                # 数组写法：command = ["bash", "-c", "/path/hook.sh"]
                inner = val.strip('[').split(']', 1)[0]
                return [p.strip().strip('"').strip("'") for p in inner.split(',')]
            val = val.strip('"').strip("'")
            try:
                return shlex.split(val)
            except ValueError:
                return val.split()

        def _is_our_command(cmd_line):
            s = cmd_line.strip()
            if not (s.startswith('command') and '=' in s):
                return False
            for tok in _command_paths(s):
                if not tok:
                    continue
                try:
                    if os.path.realpath(os.path.expanduser(tok)) == real_hook:
                        return True
                except Exception:
                    pass
            return False

        # 切段：顶级 [[hooks.EVENT]] 或其他顶级段头开启新块，其余行归入当前块。
        # 只有双括号 [[hooks.*]] 才是 hook 定义；单括号 [hooks.*]（如 Codex 自己维护
        # 信任状态的 [hooks.state]）是普通表，按其他顶级段处理，不能卷进 hook 段一起删。
        blocks = []            # [(kind, [lines]), ...]，kind: 'hook' | 'other'
        kind, buf = 'other', []
        for line in lines:
            s = line.strip()
            if top_section_re.match(s):
                blocks.append((kind, buf))
                kind, buf = 'hook', [line]
            elif s.startswith('[') and not s.startswith('[[hooks.'):
                blocks.append((kind, buf))
                kind, buf = 'other', [line]
            else:
                buf.append(line)
        blocks.append((kind, buf))

        def _strip_our_entries(block_lines):
            """段内按 [[hooks.EVENT.hooks]] 子条目逐个判定，返回 (保留的行, 本段是否删过)

            同一事件段下可挂多个 hook 子条目，本项目的和用户自己的可能并存，
            所以删除粒度必须下沉到子条目；子条目全被删时才连段头一起丢弃。
            """
            head, subs = [], []
            for line in block_lines:
                if sub_section_re.match(line.strip()):
                    subs.append([line])
                elif subs:
                    subs[-1].append(line)
                else:
                    head.append(line)
            if not subs:
                # 没有子条目（如 command 直接写在事件段下），退回按整段判定
                if any(_is_our_command(l) for l in block_lines):
                    return [], True
                return block_lines, False
            kept_subs = [s for s in subs if not any(_is_our_command(l) for l in s)]
            if not kept_subs:
                return [], True
            return head + [l for s in kept_subs for l in s], len(kept_subs) != len(subs)

        # 逐段处理：丢弃命中本项目 command 的子条目，用户自己的 hook 原样保留
        kept = []
        removed = False
        for block_kind, block_lines in blocks:
            if block_kind != 'hook':
                kept.extend(block_lines)
                continue
            block_kept, block_removed = _strip_our_entries(block_lines)
            removed = removed or block_removed
            kept.extend(block_kept)

        if not removed:
            return False

        while kept and kept[-1].strip() == '':
            kept.pop()
        # 末行补换行即可；无条件追加 '\n' 会多留一个空行
        if kept and not kept[-1].endswith('\n'):
            kept[-1] += '\n'
        try:
            with open(config_toml_path, 'w', encoding='utf-8') as f:
                f.writelines(kept)
        except Exception:
            return None
        return True


# =============================================================================
# ServiceManager — 服务管理
# =============================================================================

class ServiceManager:
    """管理回调服务的启动/停止"""

    def __init__(self, source_dir):
        self.source_dir = source_dir
        self.start_script = os.path.join(source_dir, 'src', 'start-server.sh')

    def get_state(self):
        """获取服务运行状态，返回 dict"""
        try:
            result = subprocess.run([self.start_script, 'state'],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    universal_newlines=True, timeout=10)
            if result.returncode == 0 and result.stdout.strip():
                return json.loads(result.stdout.strip())
        except Exception:
            pass
        return {}

    def restart(self):
        """重启服务"""
        TerminalUI.print_section("启动服务")
        result = subprocess.run([self.start_script, 'restart'],
                                timeout=30)
        if result.returncode == 0:
            TerminalUI.print_success("服务启动成功")
            return True
        else:
            TerminalUI.print_error("服务启动失败，请检查上方错误信息")
            return False


# =============================================================================
# PlatformConfigurator — IM 平台配置策略（参照 JsonHookConfigurator 范式）
# =============================================================================

class PlatformConfigurator:
    """IM 平台特有配置的策略基类

    平台差异收敛为本类声明的钩子——新平台必须显式回答（或接受默认），
    而不是在 SetupInit.run() 里散落 if platform ==。写操作约定：
    configure_* 交互段只改 env 内存态（取消初始化可全身而退），
    持久副作用（文件落盘/清理）放 finalize——它在最终"确认写入"后执行。
    """

    def __init__(self, env, deps, source_dir):
        self.env = env                 # .env 读写（EnvManager）
        self.deps = deps               # 依赖检测/安装（DependencyChecker）
        self.source_dir = source_dir   # 项目根（runtime 等派生路径的锚点）

    @property
    def runtime_dir(self):
        """运行时状态目录——与 shell 侧（core.sh）一致固定项目根 runtime/"""
        return os.path.join(self.source_dir, 'runtime')

    def configure_connection(self):
        """部署模式与平台连接（凭证 / 扫码 / 残留清理）"""

    def configure_identity(self):
        """owner 身份配置"""

    def configure_session_mode(self):
        """会话模式（无此概念的平台不覆盖）"""

    def confirm_clear_gateway_config(self, reason):
        """确认后清除分离部署残留的 GATEWAY_URL（新旧两键）

        两平台共用：切到单机形态时残留的网关地址会让运行时连旧远程
        网关而非本机。老 .env 里可能只有旧键（env.set 找不到键会
        追加，故逐键先判断）
        """
        if not self.env.get_gateway_url():
            return
        TerminalUI.select_action_or_exit(
            f"检测到已有分离部署配置，{reason}，需要清除 GATEWAY_URL",
            options=[("确认清除", ""), ("取消", "退出初始化")])
        for key in ('GATEWAY_URL', 'FEISHU_GATEWAY_URL'):
            if self.env.get(key):
                self.env.set(key, '')
        TerminalUI.print_info("GATEWAY_URL 将被清除")

    def public_callback_url_hint(self):
        """公网回调提示文案：None 表示无需公网（CALLBACK_SERVER_URL
        的输入提示与是否强调公网由平台给出）"""
        return None

    def install_sdk(self):
        """SDK 安装引导（如飞书 lark-oapi；无 SDK 依赖的平台不覆盖）"""

    def finalize(self):
        """确认写入后的持久副作用（token 落盘等）；取消初始化时不执行。
        失败应直接终止（sys.exit）——向导停止即是最强的「不启动」"""
        return


class FeishuConfigurator(PlatformConfigurator):
    """飞书：部署模式选择 + 应用凭证/owner/会话模式 + SDK 引导"""

    def __init__(self, env, deps, source_dir):
        super().__init__(env, deps, source_dir)
        # lark-oapi 决定长连接/HTTP 回调模式（凭证项与公网提示都依赖）
        self.has_lark_oapi = deps.check_lark_oapi()
        self.deploy_idx = 0   # configure_connection 写入，identity/hint 读取

    def configure_connection(self):
        TerminalUI.print_section("飞书连接")
        existing_gateway = self.env.get_gateway_url()
        default_deploy = 1 if existing_gateway else 0

        self.deploy_idx = TerminalUI.select_option("选择部署模式", [
            ("单机部署", "本机配置飞书应用凭证"),
            ("分离部署", "通过网关连接，无需本机配置凭证"),
        ], default=default_deploy)

        self.env.set('FEISHU_SEND_MODE', 'openapi')

        if self.deploy_idx == 0:
            self.confirm_clear_gateway_config("切换到单机模式")

            app_id = TerminalUI.input_or_keep("FEISHU_APP_ID", existing=self.env.get('FEISHU_APP_ID'), required=True)
            app_secret = TerminalUI.input_or_keep("FEISHU_APP_SECRET", existing=self.env.get('FEISHU_APP_SECRET'),
                                               required=True, secret=True)
            self.env.set('FEISHU_APP_ID', app_id)
            self.env.set('FEISHU_APP_SECRET', app_secret)

            if not self.has_lark_oapi:
                token = TerminalUI.input_or_keep("FEISHU_VERIFICATION_TOKEN",
                                                 existing=self.env.get('FEISHU_VERIFICATION_TOKEN'), required=True,
                                                 secret=True,
                                                 hint="未检测到 lark-oapi 依赖，需使用 HTTP 回调模式\n从飞书开放平台 -> 事件与回调 -> 加密策略 获取")
                self.env.set('FEISHU_VERIFICATION_TOKEN', token)
            else:
                TerminalUI.print_success("已检测到 lark-oapi，将使用长连接模式（无需 Verification Token）")
        else:
            if self.env.get('FEISHU_APP_ID') or self.env.get('FEISHU_APP_SECRET'):
                TerminalUI.select_action_or_exit("检测到已有单机部署配置，切换到分离模式需要清除应用凭证", options=[
                    ("确认清除", "清除 APP_ID、APP_SECRET、VERIFICATION_TOKEN"), ("取消", "退出初始化")])
                self.env.set('FEISHU_APP_ID', '')
                self.env.set('FEISHU_APP_SECRET', '')
                self.env.set('FEISHU_VERIFICATION_TOKEN', '')
                TerminalUI.print_info("应用凭证配置将被清除")

            def _validate_gateway_url(v):
                if ' ' in v:
                    return "地址中不能包含空格"
                if not (v.startswith('http://') or v.startswith('https://')
                        or v.startswith('ws://') or v.startswith('wss://')):
                    return "请输入 http://、https://、ws:// 或 wss:// 开头的地址"
                return None

            gateway_url = TerminalUI.input_or_keep("GATEWAY_URL", existing=existing_gateway,
                                                   required=True, validate=_validate_gateway_url)
            self.env.set('GATEWAY_URL', gateway_url)
            # 清掉旧键，避免 .env 里两个键留下不一致的值
            if self.env.get('FEISHU_GATEWAY_URL'):
                self.env.set('FEISHU_GATEWAY_URL', '')

    def configure_identity(self):
        TerminalUI.print_section("用户身份")

        def _validate_owner_id(v):
            if (v.startswith('ou_') or   # open_id
                v.startswith('oc_') or   # chat_id
                v.startswith('on_') or   # union_id
                '@' in v):               # email
                return "必须使用 user_id 格式（不能是 open_id/union_id/chat_id/email）"
            return None

        existing_owner = self.env.get('FEISHU_OWNER_ID')
        owner_hint = "飞书用户 ID（user_id 格式），获取方式见飞书开放平台文档"
        if self.deploy_idx == 0:
            owner_id = TerminalUI.input_or_keep("FEISHU_OWNER_ID", existing=existing_owner,
                                                required=False, hint=owner_hint, validate=_validate_owner_id)
            if not owner_id:
                TerminalUI.print_info("不配置则本服务仅作为纯网关服务")
        else:
            owner_id = TerminalUI.input_or_keep("FEISHU_OWNER_ID", existing=existing_owner,
                                                required=True, hint=owner_hint, validate=_validate_owner_id)
        self.env.set('FEISHU_OWNER_ID', owner_id)

    def configure_session_mode(self):
        # section 标题由主流程《会话设置》出
        modes = ['message', 'thread', 'group']
        existing_mode = self.env.get('FEISHU_SESSION_MODE')
        default_mode = modes.index(existing_mode) if existing_mode in modes else 0

        mode_idx = TerminalUI.select_option("选择会话模式", [
            ("message", "普通模式，所有会话消息在同一个聊天窗口中"),
            ("thread", "话题模式，每个会话收敛到独立话题"),
            ("group", "群聊模式，每个会话自动创建独立群聊"),
        ], default=default_mode)

        selected_mode = modes[mode_idx]
        self.env.set('FEISHU_SESSION_MODE', selected_mode)

        if selected_mode in ('message', 'thread'):
            def _validate_chat_id(v):
                if ' ' in v:
                    return "群聊 ID 中不能包含空格"
                if not v.startswith('oc_'):
                    return "群聊 ID 应以 oc_ 开头"
                return None

            chat_id = TerminalUI.input_or_keep("FEISHU_CHAT_ID", existing=self.env.get('FEISHU_CHAT_ID'), required=False,
                                            hint="指定消息发送到某个群聊（oc_ 开头的群聊 ID）\n不配置则默认发送到用户与机器人的私聊会话中",
                                            validate=_validate_chat_id)
            self.env.set('FEISHU_CHAT_ID', chat_id)

            if selected_mode == 'thread':
                # 话题模式下默认目录会话的展示位置：配置了默认目录才有
                # 意义（消费端见 feishu/utils.py 的 _should_reply_in_thread
                # ——非 thread 模式不读取此键，留旧值无害）
                chat_dir = self.env.get('DEFAULT_CHAT_DIR')
                if chat_dir:
                    existing_follow = (self.env.get('DEFAULT_CHAT_FOLLOW_THREAD') or 'true').lower() in ('true', '1', 'yes')
                    follow_idx = TerminalUI.select_option("工作目录为默认目录的会话，回复是否收进话题？", [
                        ("收进话题", "与其他会话一致，回复收敛到话题详情（默认）"),
                        ("主界面显示", "该目录会话的回复固定显示在主界面，不折叠进话题"),
                    ], default=0 if existing_follow else 1,
                        hint="话题模式下，默认目录的会话可固定在主界面显示")
                    self.env.set('DEFAULT_CHAT_FOLLOW_THREAD', 'true' if follow_idx == 0 else 'false')
        else:
            TerminalUI.print_warning(f"群聊模式需要飞书应用开通应用身份的 {TerminalUI.BOLD}im:chat{TerminalUI.NC} 权限")
            TerminalUI.print_dim("请确保已在飞书开放平台 -> 应用管理 -> 权限管理 中添加")

            def _validate_days(v):
                try:
                    if int(v) < 0:
                        raise ValueError
                except ValueError:
                    return "请输入非负整数"
                return None

            def _validate_bool(v):
                if v.strip().lower() not in ('true', 'false'):
                    return "请输入 true 或 false"
                return None

            results = TerminalUI.review_settings("群聊配置", [
                ("FEISHU_GROUP_NAME_PREFIX", self.env.get('FEISHU_GROUP_NAME_PREFIX') or '', None,
                 "群聊名称前缀，完整格式: {前缀} - #{序号} - {目录名} - {YYYYMMDD}"),
                ("FEISHU_GROUP_DISSOLVE_DAYS", self.env.get('FEISHU_GROUP_DISSOLVE_DAYS') or '0', _validate_days,
                 "空闲自动解散天数，0 = 不自动解散"),
                ("FEISHU_GROUP_PREFIX_CHAT_ID",
                 'true' if (self.env.get('FEISHU_GROUP_PREFIX_CHAT_ID') or '').lower() in ('true', '1', 'yes')
                 else 'false', _validate_bool,
                 "true = prompt 前附加 [来自群 oc_xxx]，让 Agent 识别来源群"),
            ], hint="自动创建的群聊的命名、生命周期与 prompt 前缀")
            self.env.set('FEISHU_GROUP_NAME_PREFIX', results['FEISHU_GROUP_NAME_PREFIX'])
            self.env.set('FEISHU_GROUP_DISSOLVE_DAYS', results['FEISHU_GROUP_DISSOLVE_DAYS'] or '0')
            self.env.set('FEISHU_GROUP_PREFIX_CHAT_ID',
                         (results['FEISHU_GROUP_PREFIX_CHAT_ID'] or 'false').strip().lower())

            existing_cowork = (self.env.get('FEISHU_GROUP_ALLOW_COWORK') or '').lower() in ('true', '1', 'yes')
            cowork_idx = TerminalUI.select_option("是否开启群聊协作模式？", [
                ("关闭", "仅会话创建者可在群内对话（默认）"),
                ("开启", "群内所有成员均可参与对话，消耗创建者额度"),
            ], default=1 if existing_cowork else 0,
                hint="开启后群内消息会在 prompt 前附加发送者 ID（如 [来自群成员 ou_xxx]），便于 Agent 区分说话人")
            self.env.set('FEISHU_GROUP_ALLOW_COWORK', 'true' if cowork_idx == 1 else 'false')

    def public_callback_url_hint(self):
        # 单机 + 无 lark-oapi（HTTP 回调模式，事件订阅需公网地址）；
        # 分离 + HTTP 模式（网关需回传 callback）
        if self.deploy_idx == 0:
            if self.has_lark_oapi:
                return None
            return ("HTTP 回调模式需要服务地址可被公网访问\n"
                    "请填入公网可达地址，后续请使用该地址配置飞书开放平台的事件订阅地址")
        actual_gateway = self.env.get_gateway_url()
        if not (actual_gateway and not actual_gateway.startswith('ws')):
            return None
        return ("分离部署的 HTTP 连接模式需要服务地址可被网关访问\n"
                "请填入网关可达的地址")

    def install_sdk(self):
        """单机模式 + 无 lark-oapi + 无 token 时引导安装"""
        if self.has_lark_oapi:
            return

        # 重新加载 .env 检查部署模式
        self.env.load()
        gateway = self.env.get_gateway_url()
        if gateway:
            return  # 分离部署不需要

        token = self.env.get('FEISHU_VERIFICATION_TOKEN')
        if token:
            return  # 有 token，用 HTTP 回调模式

        TerminalUI.print_section("安装 lark-oapi")
        TerminalUI.print_warning("单机模式未配置 Verification Token，需要安装 lark-oapi（长连接模式）")
        TerminalUI.print_text()

        if self.deps.check_python_version('3.8'):
            idx = TerminalUI.select_option("是否现在安装 lark-oapi？", [
                ("安装", "推荐，支持长连接模式，无需公网 IP"),
                ("跳过", "启动后可能无法接收飞书事件"),
            ])
            if idx == 0:
                self.deps.install_lark_oapi()
            else:
                TerminalUI.print_warning("跳过安装，启动后可能无法接收飞书事件")
                TerminalUI.print_dim(f"手动安装: {sys.executable} -m pip install lark-oapi")
        else:
            TerminalUI.print_warning("当前 Python 版本低于 3.8，无法安装 lark-oapi")
            TerminalUI.print_dim("请升级 Python 或在 .env 中配置 FEISHU_VERIFICATION_TOKEN")


class WeChatConfigurator(PlatformConfigurator):
    """微信：扫码登录即完成 owner 配置（单机默认，支持分离部署）

    无飞书的凭证/owner_id 输入/会话模式概念；FEISHU_SEND_MODE=openapi
    仍是 config 派生本机网关地址的前提（config.py:348），键名泛化归
    tasks 6.2。
    """

    def __init__(self, env, deps, source_dir):
        super().__init__(env, deps, source_dir)
        self._staged_login = None   # 扫码结果暂存，finalize 才落盘

    def configure_connection(self):
        TerminalUI.print_section("微信连接")
        default_deploy = 1 if self.env.get_gateway_url() else 0
        self.deploy_idx = TerminalUI.select_option("选择部署模式", [
            ("单机部署", "callback 与网关同进程（默认）"),
            ("分离部署", "本机作为 callback 连接远程网关，网关侧轮询"),
        ], default=default_deploy)

        # openapi 是 config 派生本机网关地址的前提（键名泛化归 tasks 6.2）
        self.env.set('FEISHU_SEND_MODE', 'openapi')

        if self.deploy_idx == 0:
            self.confirm_clear_gateway_config("切换到单机模式")
        else:
            # 分离部署：网关地址必填（http(s) 网关回调 / ws(s) 隧道，
            # 推荐后者——callback 无需公网可达）
            existing_gateway = self.env.get_gateway_url()

            def _validate_gateway_url(v):
                if ' ' in v:
                    return "地址中不能包含空格"
                if not (v.startswith('http://') or v.startswith('https://')
                        or v.startswith('ws://') or v.startswith('wss://')):
                    return "请输入 http://、https://、ws:// 或 wss:// 开头的地址"
                return None

            gateway_url = TerminalUI.input_or_keep(
                "GATEWAY_URL", existing=existing_gateway, required=True,
                hint="远程网关地址，推荐 ws:// 格式（WS 隧道，本机无需公网）",
                validate=_validate_gateway_url)
            self.env.set('GATEWAY_URL', gateway_url)
            if self.env.get('FEISHU_GATEWAY_URL'):
                self.env.set('FEISHU_GATEWAY_URL', '')

        self._configure_login()

    def public_callback_url_hint(self):
        return None   # 事件经 Long-Poll 拉取，无回调订阅

    def _read_token_record(self):
        """无副作用直读 token 文件（store.initialize 会 makedirs）。
        解析单源在 atomic_load_json；读取异常（含编码错误）在此
        当"无有效登录"引导重扫——store 不做此容错（空 dict 会触发
        写路径覆盖原数据），向导是交互进程才有此策略"""
        try:
            data = atomic_load_json(
                os.path.join(self.runtime_dir, 'wechat_token.json'))
        except (OSError, ValueError):
            # UnicodeDecodeError ⊂ ValueError：非 UTF-8 文件等
            return None
        token, owner = data.get('bot_token'), data.get('owner_id')
        if isinstance(token, str) and isinstance(owner, str) and token and owner:
            return (token, owner)
        return None

    def _configure_login(self):
        """扫码登录：结果暂存 _staged_login，finalize 才落盘"""
        TerminalUI.print_section("微信登录")

        from platforms.wechat_login import login
        from platforms.wechat_ilink_client import DEFAULT_BASE_URL

        existing_login = self._read_token_record()

        if existing_login:
            _token, owner_id = existing_login
            TerminalUI.print_info(f"当前已登录 owner: {owner_id[:24]}...")
            choice = TerminalUI.select_option("如何处理当前登录？", [
                ("保留", "沿用当前微信账号，跳过扫码"),
                ("重新扫码", "切换微信账号——旧凭据即刻作废且不可恢复"),
            ])
            if choice == 0:
                self.env.set('WECHAT_OWNER_ID', owner_id)
                return

        TerminalUI.print_info("请在终端展示的二维码有效期内用微信扫码确认")
        result = login(DEFAULT_BASE_URL, interactive=True)
        if not result:
            TerminalUI.print_error("扫码登录失败或超时，请重试初始化")
            sys.exit(1)
        bot_token, owner_id = result

        # 暂存而非立即落盘——中途取消零残留
        self._staged_login = (bot_token, owner_id)
        self.env.set('WECHAT_OWNER_ID', owner_id)
        TerminalUI.print_success(f"登录成功，owner: {owner_id[:24]}...")
        # 扫码成功即提示激活（不接 login 的步骤编号——中间隔向导
        # 与重启输出，编号链会断）
        TerminalUI.print_info(
            "下一步：服务启动后，在微信中给 bot 发送 /bind 完成绑定激活"
            "（若答复「当前没有待完成的注册绑定」则已自动续期，无需操作）")

    def finalize(self):
        """提交暂存的登录结果，覆盖即切账号；失败退出（重跑重扫即可）"""
        if not self._staged_login:
            return
        bot_token, owner_id = self._staged_login
        try:
            from stores.wechat_token_store import WeChatTokenStore
            store = WeChatTokenStore.initialize(self.runtime_dir)
            save_ok = store.save(bot_token, owner_id)
        except OSError as e:
            TerminalUI.print_error(f"runtime 目录不可用：{e}")
            save_ok = False
        if not save_ok:
            TerminalUI.print_error(
                "token 落盘失败：.env 已写入新配置但微信 token 未落盘，"
                "修复 runtime 目录权限后重跑初始化即可完成（需重新扫码）")
            sys.exit(1)
        self._staged_login = None


# =============================================================================
# SetupInit — 主编排器
# =============================================================================

class SetupInit:
    """交互式初始化全流程编排"""

    def __init__(self, source_dir):
        self.source_dir = source_dir
        self.env = EnvManager(
            os.path.join(source_dir, '.env'),
            os.path.join(source_dir, '.env.example'))
        self.deps = DependencyChecker()
        self.hook_path = os.path.join(source_dir, 'src', 'hook-router.sh')
        self.enabled_agents = ['claude']
        self.service = ServiceManager(source_dir)

    def run(self):
        """执行完整初始化流程"""
        # 准备 .env
        self.env.prepare()
        self.env.load()

        # 获取服务运行状态
        state = self.service.get_state()
        self.running_port = str(state.get('port', ''))
        self.running_socket = state.get('socket_path', '')
        self.service_running = bool(state.get('pid'))

        # 标题横幅（特殊格式，不走 print_section）
        TerminalUI.print_banner("code-anywhere - 初始化配置")

        # 1-6: 配置 .env（全部 self._configure_* 步骤；平台差异统一委托
        # platform_cfg configurator）。connection 写入的部署模式供 identity
        # 与 url_hint 读取
        self._configure_im_platform()
        self._configure_platform_connection()
        self._configure_platform_identity()
        self._configure_callback_service()
        self._configure_session_settings()
        self._configure_agent_commands()

        # 确认写入
        TerminalUI.print_section("保存配置")
        TerminalUI.select_action_or_exit("是否将以上配置写入文件？", options=[
            ("确认写入", self.env.env_file),
            ("取消", "放弃所有配置并退出"),
        ])
        self.env.save()
        TerminalUI.print_success(f"配置已写入 {self.env.env_file}")
        self._finalize_platform()

        TerminalUI.print_banner("环境部署")

        # 7: 依赖检测
        if not self.deps.check_all(self.enabled_agents):
            TerminalUI.print_error("依赖检测失败，请先安装缺失的依赖")
            sys.exit(1)

        # 8: SDK 安装引导（平台动作钩子）
        self._install_platform_sdk()

        # 9: 持久化 Python 路径
        self.env.load()  # 重新加载（可能被其他步骤修改）
        self.env.set('PYTHON_PATH', sys.executable)
        self.env.save()

        # 10: Hook 配置（hook timeout 根据用户配置的 PERMISSION_REQUEST_TIMEOUT 动态计算）
        try:
            server_timeout = int(self.env.get('PERMISSION_REQUEST_TIMEOUT') or '600')
        except ValueError:
            server_timeout = 600
        for configurator in self._get_hook_configurators():
            configurator.configure(server_timeout=server_timeout)

        # 11: 启动服务（finalize 失败已在上游 sys.exit，走到这里即干净收尾）
        self.service.restart()

        # 12: 完成提示
        TerminalUI.print_section("初始化完成")
        TerminalUI.print_success(f"{TerminalUI.BOLD}配置已完成{TerminalUI.NC}")
        TerminalUI.print_text()
        TerminalUI.print_text(f"配置文件: {self.env.env_file}")
        TerminalUI.print_text("服务管理: ./setup.sh start|stop|restart|status")
        TerminalUI.print_text()
        TerminalUI.print_dim("可通过 ./setup.sh init 重新配置，或直接编辑 .env 后 ./setup.sh restart")
        TerminalUI.print_text()

    def _get_hook_configurators(self):
        """根据 self.enabled_agents 返回对应的 hook 配置器列表"""
        configurators = []
        if 'claude' in self.enabled_agents:
            configurators.append(ClaudeHookConfigurator(
                self.hook_path,
                os.path.join(os.path.expanduser('~'), '.claude', 'settings.json')))
        if 'codex' in self.enabled_agents:
            configurators.append(CodexHookConfigurator(
                self.hook_path,
                os.path.join(os.path.expanduser('~'), '.codex', 'hooks.json')))
        if not configurators:
            configurators.append(ClaudeHookConfigurator(
                self.hook_path,
                os.path.join(os.path.expanduser('~'), '.claude', 'settings.json')))
        return configurators

    # --- .env 配置步骤 ---
    def _configure_im_platform(self):
        TerminalUI.print_section("IM 平台")
        existing = self.env.get('IM_PLATFORM') or 'feishu'
        idx = TerminalUI.select_option("选择 IM 平台", [
            ("飞书", "应用凭证 + 授权卡片（默认）"),
            ("微信", "扫码登录即绑定（单机单 owner 部署）"),
        ], default=0 if existing == 'feishu' else 1)
        platform = 'feishu' if idx == 0 else 'wechat'
        self.env.set('IM_PLATFORM', platform)
        if platform == 'wechat':
            self.platform_cfg = WeChatConfigurator(
                self.env, self.deps, self.source_dir)
        else:
            self.platform_cfg = FeishuConfigurator(
                self.env, self.deps, self.source_dir)

    def _configure_platform_connection(self):
        self.platform_cfg.configure_connection()

    def _configure_platform_identity(self):
        self.platform_cfg.configure_identity()

    def _configure_callback_service(self):
        TerminalUI.print_section("回调服务")

        def _validate_port(v):
            try:
                p = int(v)
                if p < 1 or p > 65535:
                    raise ValueError
            except ValueError:
                return "请输入 1-65535 之间的端口号"
            return None

        existing_port = self.env.get('CALLBACK_SERVER_PORT') or '8080'
        while True:
            port = TerminalUI.input_or_keep("CALLBACK_SERVER_PORT", existing=existing_port, required=True,
                                            hint="本机监听端口，服务启动后占用此端口接收回调请求", validate=_validate_port)

            # 端口占用检测
            in_use, suspected = self._check_port_in_use(port)
            if in_use:
                if self.running_port == port:
                    break
                elif self.service_running and not self.running_port:
                    break
                else:
                    if suspected:
                        TerminalUI.print_warning(f"端口 {port} 连接超时或检测异常，无法确认空闲，保守视为占用"
                                                 "（监听进程可能不响应新连接）")
                    else:
                        TerminalUI.print_warning(f"端口 {port} 当前已被占用")
                    choice = TerminalUI.select_option("端口不可用，如何处理？", [
                        ("重新输入端口", "换一个未被占用的端口"),
                        ("继续使用", "启动服务前自行确保该端口可用"),
                    ])
                    if choice == 1:
                        break
                    existing_port = port
            else:
                TerminalUI.print_success(f"端口 {port} 当前可用")
                break
        self.env.set('CALLBACK_SERVER_PORT', port)

        # CALLBACK_SERVER_URL
        # 需要公网地址的场景：
        #   - 单机 + 无 lark-oapi（HTTP 回调模式）：用户可直接拿此地址配置飞书事件订阅
        #   - 分离 + HTTP 模式：网关需要回调 callback 服务
        public_url_hint = self.platform_cfg.public_callback_url_hint()

        default_url = f"http://localhost:{port}"
        existing_url = self.env.get('CALLBACK_SERVER_URL')

        def _validate_url(v):
            if ' ' in v:
                return "地址中不能包含空格"
            if not v.startswith('http://') and not v.startswith('https://'):
                return "请输入 http:// 或 https:// 开头的地址"
            return None

        if public_url_hint:
            url = TerminalUI.input_or_keep("CALLBACK_SERVER_URL", existing=existing_url or default_url, required=True,
                                           hint=public_url_hint, validate=_validate_url)
            self.env.set('CALLBACK_SERVER_URL', url)
            if 'localhost' in url or '127.0.0.1' in url:
                TerminalUI.print_warning("当前模式需要公网可达地址，localhost 可能无法正常工作")
        elif existing_url and existing_url != default_url:
            url = TerminalUI.input_or_keep("CALLBACK_SERVER_URL", existing=existing_url, required=True,
                                           hint=f"当前模式下 localhost 即可，建议 {default_url}\n保持公网地址也不影响使用，但请确保端口与 CALLBACK_SERVER_PORT ({port}) 一致",
                                           validate=_validate_url)
            self.env.set('CALLBACK_SERVER_URL', url)
        else:
            self.env.set('CALLBACK_SERVER_URL', default_url)
            TerminalUI.print_success(f"CALLBACK_SERVER_URL={default_url}")

        # URL 端口一致性检查
        while True:
            final_url = self.env.get('CALLBACK_SERVER_URL')
            url_port_match = re.search(r':(\d+)(/|$)', final_url)
            if not url_port_match or url_port_match.group(1) == port:
                break
            TerminalUI.print_warning(f"CALLBACK_SERVER_URL 中的端口 ({url_port_match.group(1)}) "
                                     f"与 CALLBACK_SERVER_PORT ({port}) 不一致，可能无法正常工作")
            choice = TerminalUI.select_option("端口不一致，如何处理？", [
                ("重新输入 URL", "修改 CALLBACK_SERVER_URL 中的端口"),
                ("继续使用", "忽略端口不一致"),
            ])
            if choice == 1:
                break
            url = TerminalUI.input_or_keep("CALLBACK_SERVER_URL", existing=final_url, required=True,
                                           validate=_validate_url)
            self.env.set('CALLBACK_SERVER_URL', url)

        # PERMISSION_SOCKET_PATH 冲突检测
        sock_path = self.env.get('PERMISSION_SOCKET_PATH') or '/tmp/claude-permission.sock'
        is_own_socket = (self.running_socket == sock_path) or (self.service_running and not self.running_socket)
        if not is_own_socket and os.path.exists(sock_path):
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(0.5)
                s.connect(sock_path)
                s.close()
                while True:
                    new_sock = TerminalUI.input_or_keep("PERMISSION_SOCKET_PATH", existing=sock_path, required=True,
                                                        hint=f"{sock_path} 已被其他服务监听\n同一台机器部署多个服务时需要不同的路径")
                    self.env.set('PERMISSION_SOCKET_PATH', new_sock)
                    if new_sock != sock_path:
                        break
                    choice = TerminalUI.select_action_or_exit("socket 路径未修改，启动后会与已运行的服务互相冲突", options=[
                        ("重新输入", "修改 socket 路径"), ("继续", "忽略冲突继续配置"), ("取消", "退出初始化")])
                    if choice != 0:
                        break
            except (socket.error, OSError):
                pass

        def _validate_positive_int(v):
            try:
                if int(v) <= 0:
                    raise ValueError
            except ValueError:
                return "请输入正整数"
            return None

        results = TerminalUI.review_settings("权限请求配置", [
            ("PERMISSION_REQUEST_TIMEOUT", self.env.get('PERMISSION_REQUEST_TIMEOUT') or '600', _validate_positive_int,
             "权限请求超时秒数，超时后回退到终端交互"),
        ], hint="Agent 触发权限请求时的超时行为；权限通知的延迟用 /notify permission delay 在线调整")
        self.env.set('PERMISSION_REQUEST_TIMEOUT', results['PERMISSION_REQUEST_TIMEOUT'] or '600')

    def _configure_session_settings(self):
        """会话设置一屏聚合：默认目录（落点）→ 会话模式（呈现）"""
        TerminalUI.print_section("会话设置")

        def _validate_dir(v):
            # 校验展开后的绝对性：~不存在的用户名 前缀会通过 startswith
            # 但 expanduser 原样返回（变相相对路径），服务端会按进程
            # cwd 落到错误位置
            if not os.path.isabs(os.path.expanduser(v)):
                return "请输入绝对路径（以 / 或 ~ 开头）"
            return None

        chat_dir = TerminalUI.input_or_keep(
            'DEFAULT_CHAT_DIR', existing=self.env.get('DEFAULT_CHAT_DIR'),
            required=False,
            hint="配置后可直接发消息开启会话，无需引用通知消息\n"
                 "该目录即默认会话的工作目录（请填入绝对路径），目录不存在将由服务启动时自动创建",
            validate=_validate_dir)
        self.env.set('DEFAULT_CHAT_DIR', chat_dir)

        # 会话模式（消息呈现形态，平台差异）
        self.platform_cfg.configure_session_mode()

    def _configure_agent_commands(self):
        TerminalUI.print_section("Agent 命令")
        TerminalUI.print_dim("本服务支持 Claude Code 和 Codex 两种 AI 编码代理。")
        TerminalUI.print_dim("请选择要启用的 Agent，然后为每个 Agent 配置命令。")
        TerminalUI.print_text()

        # 读取已有配置
        existing_enabled = self.env.get('ENABLED_AGENTS') or 'claude'
        enabled_list = [a.strip().lower() for a in existing_enabled.split(',') if a.strip()]

        # 选择启用的 Agent
        agent_options = [
            ("Claude Code", "Anthropic Claude CLI"),
            ("Codex", "OpenAI Codex CLI"),
        ]
        all_agents = ['claude', 'codex']
        default_selected = [i for i, a in enumerate(all_agents) if a in enabled_list]
        if not default_selected:
            default_selected = [0]

        selected = TerminalUI.select_multi("选择要启用的 Agent（空格切换，回车确认）",
                                           agent_options, default=default_selected,
                                           validate=lambda s: "请至少选择一个 Agent" if not s else None)

        enabled_agents = [all_agents[i] for i in selected]
        self.env.set('ENABLED_AGENTS', ','.join(enabled_agents))
        self.enabled_agents = enabled_agents

        # 为每个启用的 Agent 配置命令
        agent_configs = [
            ('claude', 'Claude Code', 'CLAUDE_COMMAND', 'claude', 'CLAUDE_ARGS_TEMPLATE'),
            ('codex', 'Codex', 'CODEX_COMMAND', 'codex', 'CODEX_ARGS_TEMPLATE'),
        ]
        for agent_type, display_name, env_key, default_cmd, template_key in agent_configs:
            if agent_type in enabled_agents:
                self._configure_single_agent_command(
                    agent_type, display_name, env_key, default_cmd, template_key)

        # 默认 Agent 选择
        if len(enabled_agents) > 1:
            existing_default = self.env.get('DEFAULT_AGENT') or enabled_agents[0]
            default_idx = enabled_agents.index(existing_default) if existing_default in enabled_agents else 0
            options = [(a.capitalize(), "") for a in enabled_agents]
            idx = TerminalUI.select_option("选择默认 Agent", options, default=default_idx,
                                           hint="用户未指定时使用的 Agent")
            self.env.set('DEFAULT_AGENT', enabled_agents[idx])
        else:
            self.env.set('DEFAULT_AGENT', enabled_agents[0])

    def _configure_single_agent_command(self, agent_type: str, display_name: str,
                                        env_key: str, default_cmd: str, template_key: str):
        """为单个 Agent 配置命令和参数模板

        Args:
            agent_type: agent 类型标识（如 'claude'、'codex'）
            display_name: 显示名称（如 'Claude Code'）
            env_key: 命令配置项（如 'CLAUDE_COMMAND'）
            default_cmd: 默认命令（如 'claude'）
            template_key: 模板配置项（如 'CLAUDE_ARGS_TEMPLATE'）
        """
        TerminalUI.print_text()
        TerminalUI.print_dim(f"── {display_name} 命令配置 ──")
        existing_cmd = self.env.get(env_key)
        has_custom_cmd = existing_cmd and existing_cmd.strip() not in (default_cmd, '')

        if not has_custom_cmd:
            custom_cmd_idx = TerminalUI.select_option(
                f"是否只通过默认的 {default_cmd} 命令启动会话", [
                    ("是", f"只使用默认的 {default_cmd} 命令"),
                    ("否", "使用第三方 CLI、别名或自定义命令"),
                ], hint="如需使用其他命令或配置多个命令切换，请选「否」")
        else:
            custom_cmd_idx = 1

        if custom_cmd_idx == 0:
            self.env.set(env_key, default_cmd)
            self.env.set(template_key, '{cmd} {args}')
            return

        existing_cmds = []
        if existing_cmd:
            stripped = existing_cmd.strip()
            if stripped.startswith('[') and stripped.endswith(']'):
                inner = stripped[1:-1]
                existing_cmds = [c.strip().strip('"').strip("'") for c in inner.split(',') if c.strip()]
            else:
                existing_cmds = [stripped]

        cmds = TerminalUI.input_list(env_key, existing=existing_cmds,
                                     hint="如使用第三方 CLI、别名或自定义环境变量封装，请按实际情况配置\n"
                                          "支持多个命令（默认使用第一个，/new 和 /reply 时可切换）")
        if cmds:
            if len(cmds) == 1:
                self.env.set(env_key, cmds[0])
            else:
                self.env.set(env_key, '[' + ', '.join(cmds) + ']')
        else:
            self.env.set(env_key, default_cmd)
            self.env.set(template_key, '{cmd} {args}')
            return

        # 按 agent 类型检测对应的执行模式
        # Claude: --print（非交互输出模式）
        # Codex: exec（非交互执行子命令）
        if agent_type == 'claude':
            check_fn = self.deps.check_supports_print_flag
            flag_name = '--print'
        else:
            check_fn = self.deps.check_supports_exec_subcommand
            flag_name = 'exec'

        TerminalUI.print_text()
        TerminalUI.print_dim("正在检测命令参数支持情况（需加载用户 shell 环境，请稍候）...")
        supported = []
        unsupported = []
        for cmd_item in cmds:
            if check_fn(cmd_item):
                supported.append(cmd_item)
            else:
                unsupported.append(cmd_item)

        if not unsupported:
            TerminalUI.print_success(f"所有命令均支持 {flag_name} 参数，将使用默认参数模板")
        else:
            for s in supported:
                TerminalUI.print_success(f"{s}: 支持 {flag_name}")
            for u in unsupported:
                TerminalUI.print_warning(f"{u}: 不支持 {flag_name}")

        if len(unsupported) == len(cmds):
            needs_template = True
        elif unsupported:
            choice = TerminalUI.select_action_or_exit("命令参数模式不一致，如何处理？", options=[
                ("重新输入命令", "修改为参数模式一致的命令列表"),
                ("跳过", "保持当前配置，不配置参数模板（不支持的命令可能无法正常工作）"),
                ("取消", "退出初始化"),
            ])
            if choice == 0:
                self._configure_single_agent_command(
                    agent_type, display_name, env_key, default_cmd, template_key)
                return
            needs_template = False
        else:
            needs_template = False

        if needs_template:
            TerminalUI.print_dim(f"命令不支持 {flag_name} 参数，需要通过模板告诉系统如何传递参数")

            def _validate_template(v):
                if '{cmd}' not in v or '{args}' not in v:
                    return "模板必须同时包含 {cmd} 和 {args}"
                return None

            if agent_type == 'claude':
                example_args = '--print prompt --session-id xxx'
            else:
                example_args = 'exec --json --cd /path prompt'

            existing_template = self.env.get(template_key)
            template = TerminalUI.input_or_keep(
                template_key, existing=existing_template, required=False,
                validate=_validate_template,
                hint=f"命令行模板，默认 {{cmd}} {{args}}，其中:\n"
                     f"  {{cmd}} = {env_key} 的值，{{args}} = {example_args} 等参数\n"
                     f"  默认执行效果: {default_cmd} {example_args}\n"
                     f"仅当第三方 CLI 参数传递方式不同时才需修改")
            self.env.set(template_key, template or '{cmd} {args}')
        else:
            self.env.set(template_key, '{cmd} {args}')

    # --- 部署与收尾阶段的平台钩子 ---

    def _install_platform_sdk(self):
        self.platform_cfg.install_sdk()

    def _finalize_platform(self):
        """env.save() 之后的平台持久副作用（token 落盘等）"""
        self.platform_cfg.finalize()

    # --- 辅助方法 ---

    @staticmethod
    def _check_port_in_use(port):
        """检测端口是否被占用，返回 (是否占用, 是否疑似占用)

        以能否建立 TCP 连接为判据：
        - 连接成功：确认占用
        - 连接被拒（ECONNREFUSED）：无监听，可用
        - 其余（超时、网络异常）：保守判为占用——监听进程可能已不
          accept 新连接（如单线程服务阻塞），端口实际仍被监听，
          误判为可用会导致服务启动时绑定失败；疑似仅影响提示语
        """
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                rc = s.connect_ex(('127.0.0.1', int(port)))
        except Exception:
            # connect_ex 超时在新版 Python 返回 EAGAIN，旧版抛
            # socket.timeout，两条路径统一落入疑似占用
            return True, True
        if rc == 0:
            return True, False
        if rc == errno.ECONNREFUSED:
            return False, False
        return True, True


# =============================================================================
# 入口
# =============================================================================

def main():
    Terminal.init()

    if len(sys.argv) < 2:
        print("用法: python3 setup_init.py <source_dir>", file=sys.stderr)
        sys.exit(1)

    source_dir = sys.argv[1]
    setup = SetupInit(source_dir)
    setup.run()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        TerminalUI.print_text()
        TerminalUI.print_warning("已取消")
        sys.exit(1)
