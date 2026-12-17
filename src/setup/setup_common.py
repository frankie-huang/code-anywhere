"""setup 公共组件：终端交互、Hook 配置、服务管理

由同目录的入口脚本（setup_init.py / setup_check.py / setup_uninstall.py）及
setup_deps.py / setup_env.py / setup_platform.py 导入，不直接执行。

setup.sh 以 `python3 -B src/setup/<入口>.py` 拉起各入口，脚本目录 src/setup 在
sys.path 里、src/server 不在；要用到 src/server 下的模块（config、utils）就得把
路径加进去。这事的唯一出处在这里：各模块都先 import setup_common，import 完路径
即就位（不引用 server 模块的入口也一并受此影响，无害）。
"""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'server'))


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
    def init(connect_tty: bool = True):
        """初始化终端环境（程序启动时调用一次）

        1. 忽略 SIGTTOU/SIGTTIN：防止进程因写/读终端而被挂起
        2. stdin/stdout 不是终端时接到 /dev/tty（connect_tty 为 True 时）
        3. 抢到前台进程组（connect_tty 为 True 时）

        Args:
            connect_tty: 是否按交互式程序对待：接管终端并抢前台。向导需要（读
                按键、输出提示）；只输出报告的入口传 False——否则 stdout 被接到
                /dev/tty，用户的 `cmd | tee` / 重定向拿不到任何输出
        """
        # 忽略后台终端操作信号
        for name in ('SIGTTOU', 'SIGTTIN'):
            sig = getattr(signal, name, None)
            if sig is not None:
                signal.signal(sig, signal.SIG_IGN)

        # 如果 stdin/stdout 不是 tty，尝试打开 /dev/tty
        if connect_tty and (not sys.stdin.isatty() or not sys.stdout.isatty()):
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

        if connect_tty:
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
            sys.stdout.write("\r\033[4C")   # 回到 "> " 之后
            sys.stdout.write('\033[K')      # 清当前行到行尾（不影响下方）
            sys.stdout.write(eb.display(mask=mask))
            sys.stdout.flush()

        with cls.hidden_cursor():
            _redraw()  # 初始绘制反显光标
            while True:
                key = cls._read_key()
                if key == 'enter':
                    sys.stdout.write("\r\033[4C\033[J")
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
                sys.stdout.write("\033[1A\r\033[4C")
            sys.stdout.flush()

            value = cls._raw_input(mask=secret)
            value = value.strip()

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
                    val_display = val if val else "(未配置)"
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
# JsonHookConfigurator — JSON 格式 Hook 配置基类
# =============================================================================

class JsonHookConfigurator:
    """Claude / Codex 共用的 JSON hook 配置写入、移除与只读查询

    两者的 hook 配置 schema 一致（{"hooks": {EVENT: [{"hooks": [...]}]}}），
    检测、追加、超时确认的逻辑完全相同。差异由子类填：界面标题
    SECTION_TITLE、配置文件路径 CONFIG_FILE、写入前动作 _before_write、
    写入后提示 _after_write；Codex 另覆盖 unconfigure，连带清理
    config.toml 旧版残留。

    追加语义：事件已有其他 hook 时，把本项目 hook 追加进同一事件的数组与之共存，
    而非整体替换丢失用户已有配置。追加与「事件不存在时直接添加」同为非破坏操作，
    无需用户确认；只有 PermissionRequest 超时不一致才会弹确认。

    移除（unconfigure）与追加对称：只剔除指向本项目脚本的 hook 条目，用户其他
    hook 原样保留。归属判定（_is_our_hook）安装与卸载共用——装得进就删得掉。
    """

    SECTION_TITLE = ''  # 子类覆盖：print_section 的标题
    CONFIG_FILE = ''    # 子类覆盖：相对用户主目录的配置文件路径

    # PermissionRequest hook 的超时相对服务端超时的余量（秒）。只有这个事件需要配
    # timeout：hook 超时必须大于服务端超时，否则 hook 会先被 Agent CLI 掐断，服务端
    # 的超时响应发不出去。Stop / UserPromptSubmit 等事件不涉及，不配 timeout
    PERMISSION_HOOK_TIMEOUT_MARGIN = 60

    def __init__(self, hook_path, config_file=None):
        """config_file 缺省为当前用户主目录下的 CONFIG_FILE，调用方不必各自拼路径"""
        self.hook_path = hook_path
        if config_file is None:
            config_file = os.path.join(os.path.expanduser('~'), self.CONFIG_FILE)
        self.config_file = config_file

    @staticmethod
    def permission_hook_timeout_for(server_timeout: int) -> int:
        """PermissionRequest hook 的超时 = 服务端超时 + PERMISSION_HOOK_TIMEOUT_MARGIN"""
        return server_timeout + JsonHookConfigurator.PERMISSION_HOOK_TIMEOUT_MARGIN

    # --- 子类可覆盖的钩子 ---

    def _before_write(self):
        """写入前的平台特有动作（如 Codex 迁移清理旧版 config.toml 残留）"""

    def _after_write(self):
        """配置实际变更后的平台特有提示（如 Codex 的 hook 信任审查）"""

    # --- 主流程 ---

    def configure(self, server_timeout=600) -> bool:
        """写入 hook 配置到目标 JSON 文件

        Args:
            server_timeout: PERMISSION_REQUEST_TIMEOUT 的值，用于计算 hook timeout

        Returns:
            True   已写入（或无需变更）
            False  hook 脚本不存在，或 hooks 层 / 事件层结构不对无法写入（已打印原因）
        """
        TerminalUI.print_section(self.SECTION_TITLE)

        if not os.path.exists(self.hook_path):
            TerminalUI.print_error(f"Hook 脚本不存在: {self.hook_path}")
            return False

        hook_timeout = self.permission_hook_timeout_for(server_timeout)
        desired_hooks = self._build_desired_hooks(hook_timeout)
        # 读取状态不关心：文件缺失或损坏都按空配置重建
        config, _ = self._load_config()

        TerminalUI.print_dim(f"配置文件: {self.config_file}")
        # hooks 层与事件层形态不对时不改文件：追加要有明确的落点，硬写会覆盖用户的
        # 错误配置或落到错误的层；原因打印在这里，让用户先修好再重新 init
        hooks = config['hooks']
        if hooks is not None and not isinstance(hooks, dict):
            TerminalUI.print_error('hooks 不是 JSON 对象，无法写入，请先修正配置文件')
            return False
        if hooks is None:
            config['hooks'] = hooks = {}
        for event in desired_hooks:
            if event in hooks and not isinstance(hooks[event], list):
                TerminalUI.print_error(f'"{event}" 不是 JSON 数组，无法写入，请先修正配置文件')
                return False

        # 以上只读；从这起才有写动作（chmod / Codex 清理旧版 config.toml / 建目录），校验不通过时都不发生
        os.chmod(self.hook_path, 0o755)

        self._before_write()

        # 创建配置目录
        os.makedirs(os.path.dirname(self.config_file), exist_ok=True)

        changed, pending_timeout = self._merge_hooks(config, desired_hooks, hook_timeout)
        # 超时确认放在状态检测之后，先让用户看到所有事件的处理结果再决策
        if self._resolve_timeout(pending_timeout, hook_timeout, server_timeout):
            changed = True

        if changed:
            with open(self.config_file, 'w', encoding='utf-8') as f:
                json.dump(config, f, indent=2)
                f.write('\n')
            self._after_write()

        return True

    def unconfigure(self) -> bool:
        """移除本项目 hook 配置，保留用户其他 hook

        删除粒度见 _remove_our_hooks。写回方式与 configure 相同（直接覆写，
        跟随软链、保留原权限），不用原子替换——用户常把配置文件软链到
        dotfiles 仓库，os.replace 会把链接本身换成普通文件。

        Returns:
            True   成功（有变更已写入，或无需变更）
            False  读取 / 写入失败，或 hooks 层结构不对无法判定归属（已打印原因）
        """
        config, error = self._load_config()
        TerminalUI.print_dim(f"配置文件: {self.config_file}")
        if isinstance(error, FileNotFoundError):
            TerminalUI.print_dim("配置文件不存在，无需移除")
            return True
        if error is not None:
            # 安装侧对损坏文件「坏了就重建」；卸载侧不能把「没读成」报成「无需移除」
            TerminalUI.print_error(f"无法读取配置文件，请手动检查: {error}")
            return False

        hooks = config['hooks']
        if hooks is not None and not isinstance(hooks, dict):
            # 不动结构不对的配置：无法判定本项目 hook 在哪，宁可报错让用户手查
            TerminalUI.print_error('无法读取配置文件，请手动检查: "hooks" 不是 JSON 对象')
            return False
        if not hooks:
            TerminalUI.print_info("未找到 hooks 配置，无需移除")
            return True

        removed = self._remove_our_hooks(hooks)
        if not removed:
            TerminalUI.print_info("未找到本项目 hook，无需移除")
            return True

        if not config['hooks']:
            del config['hooks']
        try:
            with open(self.config_file, 'w', encoding='utf-8') as f:
                json.dump(config, f, indent=2)
                f.write('\n')
        except (OSError, ValueError) as e:
            TerminalUI.print_error(f"写入失败，请检查配置文件是否完整: {e}")
            return False

        # 落盘成功后再报进度，写失败时不留下「已移除」的误导
        for event, event_kept in removed:
            if event_kept:
                TerminalUI.print_success(f"{event} — 已移除本项目 hook")
            else:
                TerminalUI.print_success(f"{event} — 已移除（事件下已无 hook）")
        return True

    def get_own_hooks(self, event) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """查询某事件下指向本项目脚本的 hook（只读，不写入）

        安装侧「装得进」的 hook 这里都「查得到」：归属判定与 configure /
        unconfigure 共用 _is_our_hook，`~` 与软链写法同样认得。

        用户手改过的配置结构可能不对：顶层 / hooks / 事件层形态不对时返回 error
        说明哪里不对，调用方据此提示用户；再往里的条目形态不对则当作没有 hook
        跳过（能认出的本项目 hook 照常返回）。只有「读不了文件」和「结构不对」
        才算错误，「没有本项目的 hook」不是错误。

        同一事件下有多条本项目 hook（不同包装写法）时全部返回。

        Args:
            event: 事件名，如 'PermissionRequest'

        Returns:
            (hooks, error)。hooks 是指向本项目脚本的 hook 字典列表（配置里的
            原样条目，含 command / timeout 等字段）；error 为 None 表示正常——
            包括配置文件不存在、或其中没有本项目的 hook（此时 hooks 为空）；
            否则是说明文字：配置不可读或 JSON 损坏（读取失败: …，顶层不是 JSON
            对象按损坏计）、或 hooks / 事件层结构不对。
            出错时 hooks 为空列表
        """
        config, error = self._load_config()
        if isinstance(error, FileNotFoundError):
            # 配置文件不存在 = 这个 Agent 没装过，不是错误
            return [], None
        if error is not None:
            return [], f'读取失败: {error}'
        hooks = config.get('hooks')
        if not isinstance(hooks, dict):
            return [], '"hooks" 不是 JSON 对象'
        # 键不存在 = 没配这个事件；配了却不是数组（含 null）= 结构不对
        if event in hooks and not isinstance(hooks[event], list):
            return [], f'"{event}" 不是 JSON 数组'
        entries = hooks.get(event)
        found = []
        for entry in (entries or []):
            if not isinstance(entry, dict) or not isinstance(entry.get('hooks'), list):
                # 条目 / 条目内的 hooks / hook 各层形态不对：当作没有 hook
                continue
            found.extend(h for h in entry['hooks']
                         if isinstance(h, dict) and self._is_our_hook(h))
        return found, None

    def _remove_our_hooks(self, hooks):
        """就地剔除各事件里指向本项目脚本的 hook，返回被改动的事件

        删除粒度与 configure 的追加粒度对称：只剔指向本项目脚本的 hook 条目；
        entry 的 hooks 因此清空则删该 entry（原本就没有 hooks 的 entry 无从
        判定归属，保留）；事件清空则删事件键。hooks 键与落盘由调用方处理。

        结构不对的层（事件不是数组、entry 不是对象、hook 项不是对象）原样保留：
        无从判定归属，不删也不改。

        Args:
            hooks: config['hooks']，就地修改

        Returns:
            [(event, 事件是否仍保留)]，按事件遍历顺序
        """
        removed = []
        for event in list(hooks.keys()):
            entries = hooks[event]
            if not isinstance(entries, list):
                continue
            remaining = []
            removed_here = False
            for entry in entries:
                if not isinstance(entry, dict):
                    remaining.append(entry)
                    continue
                hook_list = entry.get('hooks')
                if not isinstance(hook_list, list) or not hook_list:
                    remaining.append(entry)
                    continue
                kept = [h for h in hook_list
                        if not (isinstance(h, dict) and self._is_our_hook(h))]
                if len(kept) == len(hook_list):
                    remaining.append(entry)
                    continue
                removed_here = True
                if kept:
                    entry['hooks'] = kept
                    remaining.append(entry)
            if not removed_here:
                continue
            if remaining:
                hooks[event] = remaining
            else:
                del hooks[event]
            removed.append((event, bool(remaining)))
        return removed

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
        """读取现有配置并补齐 hooks 键，返回 (config, error)

        error 为 None 表示读取成功；否则是读取时的异常——FileNotFoundError
        即文件不存在，其余（OSError / ValueError）即不可读或 JSON 损坏
        （顶层不是 JSON 对象同样按损坏处理），此时 config 为空配置。
        安装侧沿用「坏了就重建」直接写入；卸载侧据 error 决定是提示还是报错。

        Returns:
            (config, error)
        """
        config, error = {}, None
        try:
            # 按 UTF-8 读取（JSON 规范编码），不随 locale——LANG=C 下否则读不了含中文的合法文件
            with open(self.config_file, 'r', encoding='utf-8') as f:
                config = json.load(f)
        except (OSError, ValueError) as e:
            error = e
        if not isinstance(config, dict):
            # 顶层不是对象（null / 数组 / 字符串…）即文件损坏，补不了 hooks 键
            error = ValueError("配置文件顶层不是 JSON 对象")
            config = {}
        if 'hooks' not in config:
            config['hooks'] = {}
        return config, error

    def _is_our_hook(self, hook):
        """单条 hook 是否指向本项目脚本（configure 与 unconfigure 共用）

        command 整串先比一次，再逐 token 比：路径含空格时 shlex 会把它拆成
        多个 token，只有整串比对认得出 configure 原样写入的值；带解释器或
        参数的写法（如 "bash /path/hook.sh"）整串比不中，靠逐 token。

        已知边界：command 里只要有一个 token 是本项目脚本路径就算归属，把该
        路径当作数据的外部命令（如 "wc -l /path/hook.sh"）也会被认作本项目
        hook——沿用安装侧既有判定，收紧会改变安装语义。

        Args:
            hook: 单条 hook 配置 dict

        Returns:
            True 表示该 hook 指向本项目脚本
        """
        cmd = hook.get('command', '')
        if not isinstance(cmd, str):
            # 非字符串直接判否：shlex.split(None) 在 3.11 及以前会从 stdin 读
            return False
        real_hook_path = os.path.realpath(self.hook_path)
        candidates = [cmd]
        try:
            candidates.extend(shlex.split(cmd))
        except ValueError:
            candidates.extend(cmd.split())
        for token in candidates:
            try:
                if os.path.realpath(os.path.expanduser(token)) == real_hook_path:
                    return True
            except Exception:
                pass
        return False

    def _find_our_hook(self, entries):
        """在某事件的 hook 条目里找出指向本项目脚本的那个，没有则返回 None

        条目 / 条目内的 hooks / hook 项形态不对的当作没有 hook 跳过（与
        get_own_hooks 同一判定）
        """
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get('hooks'), list):
                continue
            for hook in entry['hooks']:
                if isinstance(hook, dict) and self._is_our_hook(hook):
                    return hook
        return None

    def _merge_hooks(self, config, desired_hooks, hook_timeout):
        """合并本项目 hook，返回 (是否有变更, 待确认超时的 [(event, hook dict)])

        缺失则添加、已有其他 hook 则追加，两者均非破坏操作，直接处理不询问。
        hooks 层与事件层的形态校验由 configure 完成；entry / hook 项形态不对的
        由 _find_our_hook 跳过，追加时原样保留。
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
                hint=(f"服务端超时: {server_timeout}s, "
                      f"Hook 超时建议: {server_timeout} + {self.PERMISSION_HOOK_TIMEOUT_MARGIN} = {hook_timeout}s"),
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
    CONFIG_FILE = os.path.join('.claude', 'settings.json')


# =============================================================================
# CodexHookConfigurator — hooks.json Hook 配置
# =============================================================================

class CodexHookConfigurator(JsonHookConfigurator):
    """管理 Codex CLI Hook 配置（~/.codex/hooks.json）

    schema 与 Claude settings.json 一致，主流程走基类；Codex 特有的是写入前
    迁移清理旧版 config.toml 残留、写入后提示 hook 信任审查。卸载时同样要清
    config.toml 残留——hooks.json 里没有本项目 hook 不代表旧版残留不存在。
    """

    SECTION_TITLE = "配置 Codex CLI Hook"
    CONFIG_FILE = os.path.join('.codex', 'hooks.json')

    def _before_write(self):
        # 迁移：清理 config.toml 里旧版的 inline hooks 残留（改用 hooks.json 后避免重复加载）
        self._strip_legacy_toml()

    def _after_write(self):
        # Codex 特有：hook 定义新增/变更后需用户在 /hooks 信任才会运行
        TerminalUI.print_warning("Codex 的 hook 默认不自动运行，请重启 Codex 后在 /hooks 里信任本项目 hook")

    def unconfigure(self) -> bool:
        """移除 hooks.json 里的本项目 hook，并清理 config.toml 旧版 inline 残留

        Returns:
            True   两处均成功（有变更已写入，或无需变更）
            False  任一处读取 / 写入失败（已打印错误或警告）
        """
        # 两处都清完再合并结果：写成一个 and 表达式会让前一处失败时后一处被短路
        hooks_json_ok = super().unconfigure()
        toml_ok = self._strip_legacy_toml()
        return hooks_json_ok and toml_ok

    def _strip_legacy_toml(self) -> bool:
        """清理 config.toml 旧版 inline hooks 残留（command 指向本项目脚本的 [[hooks.*]] 段）

        旧版往 config.toml 写 [[hooks.*]] 段；新版改用 hooks.json 后，同一层两者并存会被
        Codex 合并加载（并警告），导致 hook 触发两次。

        判定与移除的粒度是 [[hooks.EVENT.hooks]] 子条目——同一事件段下可并存本项目
        和用户自己的 hook，只删 command 指向本项目脚本的子条目；某事件段的子条目被
        全部移除时才连同 [[hooks.EVENT]] 段头一起丢弃。command 直接写在事件段下的
        旧格式则整段删。不碰单括号的 [hooks.state]（Codex 自己维护的信任状态表）。

        用户自己的 hook 一律保留——包括不含 command 行的（如非 command 类型的 hook、
        command 行被注释掉的），这类无从判定归属，保留才是安全的默认。

        Returns:
            True   成功：已移除本项目残留（打印提示），或本就没有可清理的
                   残留（config.toml 不存在、无 [[hooks.*]] 段、其中没有
                   本项目残留）
            False  读取 / 写回失败（已打印警告）；写回是直接覆写，失败时
                   文件可能已被截空
        """
        config_toml = os.path.join(os.path.dirname(self.config_file), 'config.toml')

        def _report_failure(e):
            # 路径不能省：编码错误、磁盘满这类异常的文本里不带文件名
            TerminalUI.print_warning(f"config.toml 旧版 hooks 残留清理失败，请手动检查 {config_toml}: {e}")
            return False

        try:
            with open(config_toml, 'r', encoding='utf-8') as f:
                lines = f.readlines()
        except FileNotFoundError:
            # 以实际打开的结果区分「不存在」与「读不了」：先 exists 再打开的话，
            # 无权访问会被折成不存在，预检之后文件被删也会被报成失败
            return True
        except (OSError, ValueError) as e:
            return _report_failure(e)

        if not any(l.strip().startswith('[[hooks.') for l in lines):
            return True

        real_hook = os.path.realpath(self.hook_path)
        # 顶级事件段头 [[hooks.EVENT]]；子段 [[hooks.EVENT.hooks]] 含点，不匹配
        top_section_re = re.compile(r'^\[\[hooks\.[^.\]]+\]\]')
        # 事件段下的 hook 子条目 [[hooks.EVENT.hooks]]
        sub_section_re = re.compile(r'^\[\[hooks\.[^.\]]+\.hooks\]\]')

        def _command_paths(cmd_line):
            """取 command 右值里的路径候选，兼容字符串与数组两种写法

            字符串写法整串先比再逐 token（同 _is_our_hook）：路径含空格时
            shlex 会把它拆散，只有整串认得出旧版写入的值。
            """
            val = cmd_line.split('=', 1)[1].strip()
            if val.startswith('['):
                # 数组写法：command = ["bash", "-c", "/path/hook.sh"]
                inner = val.strip('[').split(']', 1)[0]
                return [p.strip().strip('"').strip("'") for p in inner.split(',')]
            val = val.strip('"').strip("'")
            candidates = [val]
            try:
                candidates.extend(shlex.split(val))
            except ValueError:
                candidates.extend(val.split())
            return candidates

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
            return True

        while kept and kept[-1].strip() == '':
            kept.pop()
        # 末行补换行即可；无条件追加 '\n' 会多留一个空行
        if kept and not kept[-1].endswith('\n'):
            kept[-1] += '\n'
        try:
            with open(config_toml, 'w', encoding='utf-8') as f:
                f.writelines(kept)
        except (OSError, ValueError) as e:
            return _report_failure(e)
        TerminalUI.print_success("已清理 config.toml 旧版 inline hooks 残留")
        return True


# =============================================================================
# ServiceManager — 服务管理
# =============================================================================

class ServiceManager:
    """管理回调服务的启动/停止"""

    def __init__(self, source_dir):
        self.source_dir = source_dir
        self.setup_script = os.path.join(source_dir, 'setup.sh')

    def get_state(self) -> Dict[str, Any]:
        """获取服务运行状态；取不到时返回空 dict"""
        try:
            result = subprocess.run([self.setup_script, 'state'],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    universal_newlines=True, timeout=10)
            if result.returncode == 0 and result.stdout.strip():
                return json.loads(result.stdout.strip())
        except Exception:
            pass
        return {}

    def restart(self) -> bool:
        """重启服务（脚本无法执行或超时按失败返回而不抛出）

        超时按 restart 的最坏耗时留余量：停服最多等 15 秒、强杀后再等
        1 秒、启动就绪确认最多 25 秒。
        """
        TerminalUI.print_section("启动服务")
        try:
            result = subprocess.run([self.setup_script, 'restart'],
                                    timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            TerminalUI.print_error(f"服务启动失败: {e}")
            return False
        if result.returncode == 0:
            TerminalUI.print_success("服务启动成功")
            return True
        else:
            TerminalUI.print_error("服务启动失败，请检查上方错误信息")
            return False

    def stop(self) -> bool:
        """停止服务（服务未运行时脚本同样返回 0）

        停服脚本无法执行或超时按失败返回而不抛出，由调用方决定后续流程。
        """
        TerminalUI.print_section("停止服务")
        try:
            result = subprocess.run([self.setup_script, 'stop'],
                                    timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            TerminalUI.print_error(f"服务停止失败: {e}")
            return False
        if result.returncode == 0:
            TerminalUI.print_success("服务已停止")
            return True
        else:
            TerminalUI.print_error("服务停止失败，请检查上方错误信息")
            return False
