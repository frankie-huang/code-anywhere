#!/usr/bin/env python3
"""setup.sh check 环境检查脚本

由 setup.sh check 子命令调用，不直接执行。

用法:
    python3 -B setup_check.py <source_dir>

参数:
    source_dir: 项目根目录

流程（全程只读，不写入任何文件）:
    1 依赖检测（检测已启用的 Agent）
    2 Hook 超时配置检查（只看已启用的 Agent；提示性，不影响退出码）

退出码: 必需依赖不满足、或服务端配置非法时为 1，其余为 0

复用约定 —— 本脚本不自己实现任何「检测规则」或「配置解析」，一律调用现成的
公用代码，检查结果才会与初始化向导、服务端运行时保持一致。给检查加新项时，
先确认规则是否已有出处：有则在这里调用，没有则先把规则加到它的归属模块、
再从这里调用，不要在本文件里另写一份。

    用到的                          出处                              用途
    ─────────────────────────────── ───────────────────────────────── ──────────────────────────────
    DependencyChecker.check_all     setup_deps.py                     第 1 步依赖检测；向导第 7 步调用的是同一个方法
    config.get_enabled_agents       src/server/config.py              启用了哪些 Agent（决定要检测哪些 CLI）
    config.get_request_timeout      src/server/config.py              服务端实际生效的超时秒数
    config.get_config               src/server/config.py              配置里写的原始值（判断是否被回退）
    *HookConfigurator.CONFIG_FILE   setup_common.py                   各 Agent 配置文件的位置
    *HookConfigurator.get_own_hooks setup_common.py                   某事件下指向本项目的 hook（归属判定与安装共用）
    TerminalUI.print_*              setup_common.py                   输出
    Terminal.init                   setup_common.py                   终端环境

config 三个函数的优先级（.env > 环境变量 > 默认值）、CODE_ANYWHERE_ENV_FILE、
非法值回退，都是服务端的规则；「一条 hook 算不算本项目的」、配置结构怎么解析
是配置器的规则——都直接调用，不在这里复述。本脚本只调用上面的公开接口，不访问
任何以下划线开头的成员。
"""

import os
import sys
from typing import List

from setup_common import Terminal, TerminalUI, ClaudeHookConfigurator, CodexHookConfigurator
from setup_deps import DependencyChecker

# 各 Agent 的启用键（.env ENABLED_AGENTS 里的写法）、展示名与配置器
_AGENT_CONFIGS = (
    ('claude', 'Claude Code', ClaudeHookConfigurator),
    ('codex', 'Codex CLI', CodexHookConfigurator),
)


def _report_hook_timeout(where: str, timeout: int, server_timeout: int):
    """报告一条本项目 hook 的超时是否合理（只提示）"""
    if timeout <= server_timeout:
        relation = '==' if timeout == server_timeout else '<'
        TerminalUI.print_warning(f"{where} Hook 超时 ({timeout}s) {relation} 服务端超时 ({server_timeout}s)")
        TerminalUI.print_info("Hook 可能被 Agent CLI 强制终止，导致服务端超时响应无法发送")
        TerminalUI.print_info("执行 setup.sh init 可重新配置")
    else:
        TerminalUI.print_success(f"{where}: 超时配置合理 (Hook 超时 > 服务端超时)")


def _report_server_timeout(server_timeout: int, raw_timeout: str):
    """报告服务端实际生效的超时；配置写了值却没被采用（即被回退）时提示"""
    # 不能只看是不是数字：'0' 也是数字
    fallback = bool(raw_timeout) and (
        not raw_timeout.isdigit() or int(raw_timeout) != server_timeout)
    if fallback:
        TerminalUI.print_warning(
            f"PERMISSION_REQUEST_TIMEOUT={raw_timeout} 非正整数，服务端实际按 {server_timeout}s 运行")
    else:
        TerminalUI.print_info(f"服务端超时 (PERMISSION_REQUEST_TIMEOUT): {server_timeout}s")


def check_hook_timeout(source_dir: str, server_timeout: int, raw_timeout: str,
                       enabled_agents: List[str]):
    """检查已启用各 Agent 的 PermissionRequest hook 超时是否大于服务端超时（只提示，不改变退出码）

    只看已启用的 Agent：向导只给它们配 hook，未启用的报「未配置」也没法靠 init 补上

    Args:
        source_dir: 项目根目录
        server_timeout: 服务端实际生效的超时秒数
        raw_timeout: 配置里写的原始值；为空表示未配置，与服务端生效值不一致表示已被回退
        enabled_agents: 已启用的 Agent（config.get_enabled_agents 的结果）
    """
    TerminalUI.print_section("检测超时配置")
    _report_server_timeout(server_timeout, raw_timeout)

    hook_path = os.path.join(source_dir, 'src', 'hook-router.sh')
    missing = False
    for agent, display_name, configurator_cls in _AGENT_CONFIGS:
        if agent not in enabled_agents:
            continue
        where = f"{display_name} ({os.path.basename(configurator_cls.CONFIG_FILE)})"
        hooks, error = configurator_cls(hook_path).get_own_hooks('PermissionRequest')
        if error is not None:
            TerminalUI.print_warning(f"{where} {error}，无法检查其超时配置")
            continue
        if not hooks:
            TerminalUI.print_warning(f"{where} 未配置本项目的 PermissionRequest hook")
            missing = True
            continue
        for hook in hooks:
            timeout = hook.get('timeout')
            if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
                TerminalUI.print_warning(f"{where} 的本项目 hook 未配置有效的 timeout")
                TerminalUI.print_info("执行 setup.sh init 可重新配置")
                continue
            TerminalUI.print_info(f"{where} Hook 超时: {timeout}s")
            _report_hook_timeout(where, timeout, server_timeout)

    if missing:
        TerminalUI.print_info("执行 setup.sh init 会自动配置")


def run(source_dir: str) -> int:
    """执行检查，返回退出码

    退出码 1 的情形：必需依赖不满足，或服务端配置非法（.env 导入即校验，
    非法时服务也起不来，比缺依赖更须让脚本感知）
    """
    TerminalUI.print_banner("code-anywhere - 环境检查")
    TerminalUI.print_dim("只读检查，不写入任何配置")

    # config 按自身文件位置定位本项目根目录下的 .env，与 source_dir 是同一个目录。
    # 导入即执行服务端的全量校验（OWNER_ID 格式、凭据与网关地址冲突等）：check 是
    # 诊断工具，恰恰要在配置坏的时候出报告，所以接住并降级，而不是跟着崩
    config_ok = True
    try:
        from config import get_enabled_agents, get_request_timeout, get_config
    except (ValueError, IndexError) as e:
        config_ok = False
        TerminalUI.print_section("检测超时配置")
        TerminalUI.print_error(f"服务端配置非法，服务无法启动：{e}")
        TerminalUI.print_info("超时配置检查已跳过；请修正服务端配置后重试")

    # 依赖检测：与初始化向导第 7 步共用同一实现。配置非法时读不到启用的 Agent，
    # 不传参即按向导自己的默认列表检测
    if config_ok:
        enabled_agents = get_enabled_agents()
        deps_ok = DependencyChecker().check_all(enabled_agents)
    else:
        deps_ok = DependencyChecker().check_all()

    if config_ok:
        server_timeout = get_request_timeout()
        raw_timeout = get_config('PERMISSION_REQUEST_TIMEOUT', '')
        check_hook_timeout(source_dir, server_timeout, raw_timeout, enabled_agents)

    return 0 if deps_ok and config_ok else 1


# =============================================================================
# 入口
# =============================================================================

def main():
    # 只输出报告、不读按键：不接管终端，输出才能被管道 / 重定向接住
    Terminal.init(connect_tty=False)

    if len(sys.argv) < 2:
        print("用法: python3 -B setup_check.py <source_dir>", file=sys.stderr)
        sys.exit(1)

    sys.exit(run(sys.argv[1]))


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        TerminalUI.print_text()
        TerminalUI.print_warning("已取消")
        sys.exit(1)
