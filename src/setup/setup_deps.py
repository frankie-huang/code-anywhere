#!/usr/bin/env python3
"""DependencyChecker — 运行环境依赖检测

由安装入口（setup_init.py）与环境检查（setup_check.py）导入，不直接执行。
向导第 7 步与 check 调用的都是同一个 check_all。
"""

import os
import re
import shutil
import subprocess
import sys
from typing import List, Optional, Set, Tuple

from setup_common import TerminalUI


# =============================================================================
# DependencyChecker — 依赖检测
# =============================================================================

class DependencyChecker:
    """检测运行环境依赖"""

    # 各 Agent 非交互执行模式的探测规则：claude 用 --print（非交互输出模式），
    # codex 用 exec（非交互执行子命令）。每项三个键：
    #   flag         — 展示给用户的参数名
    #   help_pattern — --help 文本里该参数的选项声明形态（re.M 下行首匹配即视为支持；
    #                  已知误判面见 _collect_help_declared）
    #   probe        — help 未声明时回落的实探方法名（真的把参数喂给命令跑一次）
    #
    # 本表只收探测规则：新增 Agent 类型另需同步 _check_agent_commands 的 agents 表
    # 与 _configure_single_agent_command 的模板示例分支；漏项时抛 KeyError
    AGENT_EXEC_PROBES = {
        'claude': {'flag': '--print',
                   'help_pattern': r'^\s*(?:-\w,\s+)?--print(?:\s{2,}|$)',
                   'probe': 'check_supports_print_flag'},
        'codex': {'flag': 'exec',
                  'help_pattern': r'^\s*exec(?:\s{2,}|,|$)',
                  'probe': 'check_supports_exec_subcommand'},
    }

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

    def check_agent_commands_support(self, cmds: List[str],
                                     agent_type: str) -> Tuple[List[str], List[str]]:
        """批量检测命令是否支持该 Agent 的非交互执行模式

        两段式：先一次 shell 取齐所有命令的 --help，文本里声明了目标参数的
        直接判为支持；只有未命中的才逐条实探。实探会真的启动一次 Agent
        进程（秒级），help 解析只读文本（毫秒级），命令较多时差距是数倍。

        Args:
            cmds: 待检测的命令列表
            agent_type: agent 类型标识（'claude' / 'codex'）

        Returns:
            (supported, unsupported)，各自保持 cmds 中的相对顺序
        """
        spec = self.AGENT_EXEC_PROBES[agent_type]
        declared = self._collect_help_declared(cmds, spec['help_pattern'])
        slow_check = getattr(self, spec['probe'])

        supported = []
        unsupported = []
        for cmd in cmds:
            if cmd in declared or slow_check(cmd):
                supported.append(cmd)
            else:
                unsupported.append(cmd)
        return supported, unsupported

    def _collect_help_declared(self, cmds: List[str], help_pattern: str) -> Set[str]:
        """一次 shell 执行取齐各命令的 --help，返回其中声明了目标参数的命令

        一次取齐是为了省掉 N-1 次用户 shell 的交互式初始化：.bashrc /
        .zshrc 的函数与别名每次加载都是数百毫秒，而 claude 这类命令常是
        shell 函数，必须带 -i 才能加载到。

        已知误判面（真实执行时会报错，用户可感知）：
        - help 声明是比实探更弱的证据：包装函数转发 --help 但改写或吞掉
          目标参数，或 Examples 等区段出现行首同形的声明——都会被判为支持
        - 各条在同一 shell 顺序执行、不做 subshell 隔离（fish 无此语法）：
          前一条包装函数若在 --help 时改了 cwd / PATH，会影响后续命令

        整批失败或超时时返回空集合，由调用方逐条走实探。超时预算
        min(5 + 2n, 30)：5 秒覆盖 shell 初始化，每条 --help 按 2 秒估；
        撞上时整批作废回落实探，只多花时间，不影响判定

        Args:
            cmds: 待检测的命令列表
            help_pattern: 选项声明形态的正则（按 re.M 逐行匹配）

        Returns:
            help 文本里声明了目标参数的命令集合
        """
        if not cmds:
            return set()

        marker = '__CA_HELP_SEP__'
        parts = []
        for index, cmd in enumerate(cmds):
            # 分隔线独立成句；命令自身的 stderr 并入 stdout——部分 CLI 把帮助打到 stderr
            parts.append(f"printf '\\n{marker}{index}\\n'")
            parts.append(f"{cmd} --help 2>&1")
        try:
            result = self.run_in_user_shell('; '.join(parts),
                                            timeout=min(5 + 2 * len(cmds), 30))
        except subprocess.TimeoutExpired:
            return set()
        if result is None:
            return set()

        declared = set()
        # 首块是分隔线之前的 shell 噪音，无对应命令
        for block in result.stdout.split(marker)[1:]:
            index, _, help_text = block.partition('\n')
            try:
                idx = int(index.strip())
            except ValueError:
                continue
            # 某条命令的 --help 若恰好打印出同形标记，索引会越界或为负（负数取到倒数项）
            if not 0 <= idx < len(cmds):
                continue
            if re.search(help_pattern, help_text, re.M):
                declared.add(cmds[idx])
        return declared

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
