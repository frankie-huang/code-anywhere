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
import os
import re
import shlex
import socket
import sys

from setup_common import Terminal, TerminalUI, ServiceManager, ClaudeHookConfigurator, CodexHookConfigurator
from setup_deps import DependencyChecker
from setup_env import EnvManager
from setup_platform import FeishuConfigurator, WeChatConfigurator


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
            # configure 失败时自己打印原因（如 hook 脚本不存在）；此时启动服务也没有
            # 可用的 hook，与第 11 步启动失败同样以退出码 1 结束
            if not configurator.configure(server_timeout=server_timeout):
                TerminalUI.print_warning("Hook 配置未完成，请处理上方错误后重新运行 init")
                sys.exit(1)

        # 11: 启动服务（finalize 失败已在上游 sys.exit，走到这里即干净收尾）
        # 提示里的命令给绝对路径：init 可以在任意目录经脚本路径执行，相对路径不一定指向本部署
        setup_cmd = shlex.quote(self.service.setup_script)
        if not self.service.restart():
            # 超时的分支进程还活着，start 会报 running but not ready；restart 对两种情况都能用
            TerminalUI.print_warning(f"配置已写入；处理上方错误后执行 {setup_cmd} restart 启动服务")
            sys.exit(1)

        # 12: 完成提示
        TerminalUI.print_section("初始化完成")
        TerminalUI.print_success(f"{TerminalUI.BOLD}配置已完成{TerminalUI.NC}")
        TerminalUI.print_text()
        TerminalUI.print_text(f"配置文件: {self.env.env_file}")
        TerminalUI.print_text(f"服务管理: {setup_cmd} start|stop|restart|status")
        TerminalUI.print_text()
        TerminalUI.print_dim(f"可通过 {setup_cmd} init 重新配置，或直接编辑 .env 后 {setup_cmd} restart")
        TerminalUI.print_text()

    def _get_hook_configurators(self):
        """根据 self.enabled_agents 返回对应的 hook 配置器列表"""
        configurators = []
        if 'claude' in self.enabled_agents:
            configurators.append(ClaudeHookConfigurator(self.hook_path))
        if 'codex' in self.enabled_agents:
            configurators.append(CodexHookConfigurator(self.hook_path))
        if not configurators:
            configurators.append(ClaudeHookConfigurator(self.hook_path))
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

        flag_name = self.deps.AGENT_EXEC_PROBES[agent_type]['flag']

        TerminalUI.print_text()
        TerminalUI.print_dim("正在检测命令参数支持情况（需加载用户 shell 环境，请稍候）...")
        supported, unsupported = self.deps.check_agent_commands_support(cmds, agent_type)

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
