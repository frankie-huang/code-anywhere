"""命令域核心——解析、继承编排、会话定位协议与命令编排（飞书/微信共用）

六节结构：
- 解析（纯函数）：命令名切分、--dir/--cmd 参数解析、agent 命令表三件套
- 继承编排：/new 命令链（--cmd 显式 > 会话继承 > agent 首条 > 全局默认，含回源 RPC）
- 通知配置编排：/notify 子命令解析与转发回执（@ 族仅飞书可设置，查询同源）
- Agent 斜杠命令：各 agent adapter 声明的透传命令收集（冲突过滤）
- 定位协议：引用消息的运行时路由定位（SessionFacade 判定 + 失败 hint 发送）
- 编排核心：/stop /copy /mute /unmute 的转发、回执文案与后台调度

平台壳协议（定形约定）：
- 定位归壳：session_id 由壳定位好传入 exec_*，定位失败的提示由壳自发
- 调度归核心：run_in_background 在 exec_* 内，壳不再包裹转发调用
- reply(text) 由壳注入的文本回执器（后台线程调用安全），核心不接触平台 API
"""

import logging
import re
import shlex
from typing import Any, Dict, List, Optional, Tuple

from services.callback_client import forward_via_ws_or_http
from services.session_facade import SessionFacade
from stores.directory_store import (
    S_MUTED, S_MUTED_RECURSIVE, S_MUTED_CHILDREN,
    S_UNMUTED, S_UNMUTED_RECURSIVE,
)
from stores.notify_config_store import HOOK_NAMES
from utils.concurrency import run_in_background

logger = logging.getLogger(__name__)

__all__ = [
    # 解析
    'parse_command_name', 'parse_command_args',
    'build_agent_commands_from_binding', 'merge_agent_commands',
    'resolve_agent_command_from_binding',
    # 继承编排
    'resolve_command_with_inheritance',
    # 通知配置编排
    'NOTIFY_AT_ACTIONS', 'parse_notify_args', 'exec_notify',
    # Agent 斜杠命令
    'get_agent_slash_commands',
    # 定位协议
    'SESSION_NOT_FOUND_HINT', 'SESSION_UNRESOLVED_HINT',
    'resolve_quoted_session',
    # 编排核心
    'MUTE_DIR_STATUS_LABELS', 'exec_stop', 'exec_copy',
    'exec_mute', 'exec_unmute',
]


# =========================================================================
# 解析（纯函数，无 IO）
# =========================================================================

def parse_command_name(text: str) -> Tuple[bool, str, str]:
    """解析消息文本是否为斜杠命令

    支持格式：
    - /command arg1 arg2
    - /command --key=value arg

    Returns:
        (is_command, command, args):
            - is_command: 是否是命令
            - command: 命令名（不含 /）
            - args: 参数部分（不含命令名）
    """
    stripped = text.strip()
    if not stripped.startswith('/'):
        return False, '', ''

    # 找到第一个空格或结尾，提取命令名
    parts = stripped[1:].split(None, 1)  # 移除 /，然后按空白分割
    if not parts:
        return False, '', ''

    command = parts[0]
    args = parts[1] if len(parts) > 1 else ''
    return True, command, args


def parse_command_args(args: str) -> Tuple[bool, str, str, str]:
    """解析指令参数，提取 --dir=、--cmd= 和 prompt

    支持格式（参数顺序不限）：
    - --dir=/path --cmd=1 prompt
    - --cmd=opus --dir=/path prompt
    - --dir=/path prompt
    - --cmd=opus prompt
    - prompt（回复模式）

    Args:
        args: 参数部分（不含指令名）

    Returns:
        (success, project_dir, cmd_arg, prompt)
    """
    args = args.strip()
    if not args:
        return True, '', '', ''

    # 检查是否有 --dir= 或 --cmd= 参数
    has_named_args = args.startswith('--dir=') or args.startswith('--cmd=')
    if not has_named_args:
        return True, '', '', args

    try:
        parts = shlex.split(args, posix=False)
    except ValueError as e:
        logger.warning('[command] Failed to parse command args: %s', e)
        return False, '', '', ''

    project_dir = ''
    cmd_arg = ''
    prompt_parts = []

    for part in parts:
        if part.startswith('--dir='):
            project_dir = part[6:]
        elif part.startswith('--cmd='):
            cmd_arg = part[6:]
        else:
            prompt_parts.append(part)

    prompt = ' '.join(prompt_parts)
    return True, project_dir, cmd_arg, prompt


def build_agent_commands_from_binding(binding) -> Dict[str, List[str]]:
    """从 binding 构建 agent commands 映射

    Returns:
        如 {'claude': ['claude', 'claude --model opus'], 'codex': ['codex']}
    """
    if not binding:
        return {}
    from config import VALID_AGENTS
    result = {}
    for at in VALID_AGENTS:
        cmds = binding.get(f'{at}_commands')
        if cmds:
            result[at] = cmds
    return result


def merge_agent_commands(agent_commands: Dict[str, List[str]],
                         default_agent: str) -> List[Tuple[str, str]]:
    """将多 agent 的命令列表合并为有序列表，default_agent 排在前面

    Returns:
        如 [('codex', 'codex'), ('claude', 'claude'), ('claude', 'claude --model opus')]
    """
    from config import VALID_AGENTS
    order = [default_agent] + [a for a in VALID_AGENTS if a != default_agent]
    merged: List[Tuple[str, str]] = []
    for at in order:
        for cmd in agent_commands.get(at, []):
            merged.append((at, cmd))
    return merged


def resolve_agent_command_from_binding(
    binding: Optional[Dict[str, Any]],
    cmd_arg: str
) -> Tuple[bool, str, str]:
    """从 binding 解析 agent 类型和命令

    Args:
        binding: 绑定信息字典（包含 claude_commands, codex_commands）
        cmd_arg: 用户输入的 --cmd 参数值，可以是:
            - 空字符串：返回默认 agent 的首条命令
            - agent_type::command 格式（如 codex::codex）
            - 数字字符串（索引，从 0 开始，在合并列表中）
            - 名称子串（大小写敏感匹配）

    Returns:
        (success, agent_type, command_or_error):
            - success=True, agent_type=匹配到的 agent 类型, command_or_error=命令字符串
            - success=False, agent_type='', command_or_error=错误提示信息
    """
    if not binding:
        return (False, '', '用户未注册，无法获取命令列表')

    agent_commands = build_agent_commands_from_binding(binding)
    if not agent_commands:
        return (False, '', '该用户注册信息中没有命令列表，请重新注册')

    default_agent = binding.get('default_agent', 'claude')
    merged = merge_agent_commands(agent_commands, default_agent)
    available = ', '.join(f'`[{i}] {at}::{cmd}`' for i, (at, cmd) in enumerate(merged))

    if not cmd_arg:
        if default_agent in agent_commands:
            return (True, default_agent, agent_commands[default_agent][0])
        at, cmd = merged[0]
        return (True, at, cmd)

    # agent_type::command 格式（验证 agent_type 和 command 合法性）
    if '::' in cmd_arg:
        parts = cmd_arg.split('::', 1)
        req_at, req_cmd = parts[0], parts[1]
        if req_at in agent_commands and req_cmd in agent_commands[req_at]:
            return (True, req_at, req_cmd)
        return (False, '', f'无效的命令 "{cmd_arg}"，可用命令: {available}')

    # 数字索引
    if cmd_arg.isdigit():
        idx = int(cmd_arg)
        if 0 <= idx < len(merged):
            at, cmd = merged[idx]
            return (True, at, cmd)
        return (False, '', f'索引 {cmd_arg} 超出范围，可用命令: {available}')

    # 子串匹配（精确匹配优先，多个子串匹配时报歧义错误）
    exact = [(at, cmd) for at, cmd in merged if cmd_arg == cmd]
    if len(exact) == 1:
        return (True, exact[0][0], exact[0][1])
    matches = [(at, cmd) for at, cmd in merged if cmd_arg in cmd]
    if len(matches) == 1:
        return (True, matches[0][0], matches[0][1])
    if len(matches) > 1:
        matched_list = ', '.join(f'`{at}::{cmd}`' for at, cmd in matches)
        return (False, '', f'"{cmd_arg}" 匹配到多个命令: {matched_list}，请更精确地指定')

    return (False, '', f'未找到匹配 "{cmd_arg}" 的命令，可用命令: {available}')


# =========================================================================
# 含回源 RPC 的继承编排
# =========================================================================

def resolve_command_with_inheritance(
    binding: Optional[Dict[str, Any]],
    session_id: str,
    cmd_arg: str
) -> Tuple[bool, str, str, str]:
    """解析 /new 的命令：--cmd 显式 > 引用会话继承 > fallback 链

    fallback 链（无 --cmd 时）：继承原会话的 command/agent_type（经
    SessionFacade 回源 callback 拿权威值——/new 低频场景，1 次 RPC
    可接受）> 继承 agent_type 在 binding 注册的首条命令 > 全局默认。

    Args:
        binding: 绑定信息
        session_id: 引用消息定位到的原会话（无继承语境传 ''，跳过回源）
        cmd_arg: 用户显式指定的 --cmd 参数值

    Returns:
        (ok, command, agent_type, error)：ok=False 时 error 为用户
        提示文案（由壳发送）
    """
    if cmd_arg:
        ok, agent_type, result = resolve_agent_command_from_binding(
            binding, cmd_arg)
        if not ok:
            return False, '', '', result
        return True, result, agent_type, ''

    inherited_cmd = ''
    inherited_agent_type = ''
    if session_id:
        info = SessionFacade.fetch_session_info(binding, session_id)
        # 字段值可能为 null（脏记录），or '' 归一为未继承
        inherited_cmd = info.get('command') or ''
        inherited_agent_type = info.get('agent_type') or ''
        if inherited_cmd or inherited_agent_type:
            logger.info('[command] inherited command=%r, agent_type=%r',
                        inherited_cmd, inherited_agent_type)

    if inherited_cmd:
        return True, inherited_cmd, inherited_agent_type, ''
    # 继承不到命令：优先继承 agent 的默认命令，再 fallback 全局默认
    if inherited_agent_type:
        cmds = build_agent_commands_from_binding(binding).get(
            inherited_agent_type)
        if cmds:
            return True, cmds[0], inherited_agent_type, ''
    ok, agent_type, result = resolve_agent_command_from_binding(binding, '')
    if not ok:
        return False, '', '', result
    return True, result, agent_type, ''


# =========================================================================
# 通知配置编排（/notify——@ 配置仅飞书可设置，查询与 delay 两平台同源）
# =========================================================================

# @ 族子命令（飞书 @ 语法专属，无 @ 平台的壳应拒绝）
NOTIFY_AT_ACTIONS = ('set_at', 'set_at_time', 'clear_at_time')

# HH:MM-HH:MM 合法时段（24:00 收边）
_NOTIFY_TIME_RANGE_RE = re.compile(
    r'^((?:[01]\d|2[0-3]):[0-5]\d|24:00)-((?:[01]\d|2[0-3]):[0-5]\d|24:00)$'
)


def _parse_permission_delay(rest: List[str]) -> Tuple:
    """解析 /notify permission delay 的参数部分。

    Args:
        rest: delay 之后的参数（<秒> 或 default）

    Returns:
        ('set_permission_delay', delay)  — 设置权限通知延迟
        ('clear_permission_delay',)      — 恢复默认

    Raises:
        ValueError: 参数缺失/多余/非整数/越界
    """
    if not rest:
        raise ValueError('Missing delay argument')
    if len(rest) != 1:
        raise ValueError('Invalid notify delay args')
    value = rest[0]
    if value == 'default':
        return ('clear_permission_delay',)
    try:
        delay = int(value)
    except ValueError:
        raise ValueError('Delay must be a non-negative integer')
    if delay < 0 or delay > 86400:
        raise ValueError('Delay must be 0-86400')
    return ('set_permission_delay', delay)


def parse_notify_args(args: str) -> Tuple:
    """解析 /notify 子命令，返回 (action, ...) 元组。

    Returns:
        ('query',)                        — 查询所有通知配置
        ('set_hook', name, enabled)       — 开关事件通知
        ('set_at', at_user)               — 设置 @ 对象
        ('set_at_time', start, end)       — 设置 @ 时段
        ('clear_at_time',)                — 清除时段限制
        ('set_permission_delay', delay)   — 设置权限通知延迟
        ('clear_permission_delay',)       — 清除通知延迟覆盖
        ('set_template', value)           — 设置模板档位（自定义名，限
                                          字母数字-_，同名目录即档位）
        ('clear_template',)               — 清除模板档位（回退默认档）

    Raises:
        ValueError: 参数格式错误
    """
    try:
        parts = shlex.split(args or '')
    except ValueError:
        raise ValueError('Invalid notify args')

    # /notify 或 /notify status → 查询所有配置
    if not parts or parts[0] == 'status':
        return ('query',)

    sub = parts[0]

    if sub in HOOK_NAMES:
        # /notify permission delay ...——延迟仅作用于 PermissionRequest，
        # 故语法挂在 permission 子命令下（prompt/stop 无延迟语义）
        if sub == 'permission' and len(parts) > 1 and parts[1] == 'delay':
            return _parse_permission_delay(parts[2:])
        if len(parts) != 2 or parts[1] not in ('on', 'off'):
            raise ValueError('Expected on or off')
        return ('set_hook', sub, parts[1] == 'on')

    # /notify at ...
    if sub == 'at':
        if len(parts) == 1:
            raise ValueError('Missing at argument')
        if len(parts) != 2:
            raise ValueError('Invalid notify at args')
        value = parts[1]
        if value == 'always':
            return ('clear_at_time',)
        if re.match(r'^\d{2}:\d{2}-\d{2}:\d{2}$', value):
            m = _NOTIFY_TIME_RANGE_RE.match(value)
            if not m:
                raise ValueError('Invalid time range format')
            return ('set_at_time', m.group(1), m.group(2))
        return ('set_at', value)

    # /notify template ...
    if sub == 'template':
        if len(parts) == 1:
            raise ValueError('Missing template argument')
        if len(parts) != 2:
            raise ValueError('Invalid notify template args')
        value = parts[1]
        if value == 'default':
            return ('clear_template',)
        # 档位名即模板目录名：限安全字符集（防路径穿越），不设枚举
        # 白名单——自定义档位建同名目录即生效
        if not re.fullmatch(r'[A-Za-z0-9_-]+', value):
            raise ValueError('Invalid template name')
        return ('set_template', value)

    raise ValueError('Unsupported notify command')


def exec_notify(binding: Dict[str, Any], parsed: Tuple, reply) -> None:
    """转发 /cb/notify/config 并回执结果文案（后台调度）"""
    run_in_background(_run_notify, (binding, parsed, reply))


def _run_notify(binding: Dict[str, Any], parsed: Tuple, reply) -> None:
    action = parsed[0]
    payload = {'action': action}

    if action == 'set_hook':
        payload['hook'], payload['enabled'] = parsed[1:]
    elif action == 'set_at':
        payload['at_user'] = parsed[1]
    elif action == 'set_at_time':
        payload['at_start'] = parsed[1]
        payload['at_end'] = parsed[2]
    elif action == 'set_permission_delay':
        payload['delay'] = parsed[1]
    elif action == 'set_template':
        payload['template'] = parsed[1]

    try:
        resp = forward_via_ws_or_http(binding, '/cb/notify/config', payload)
    except Exception as e:
        logger.error('[command] /cb/notify/config error: %s', e)
        resp = None

    if not resp or not resp.get('ok'):
        reply("通知配置操作失败，请查看日志。")
        return

    if action == 'set_hook':
        reply(f"已{'开启' if parsed[2] else '关闭'} {parsed[1]} 通知。")
        return
    reply(_format_notify_result(action, resp))


def _im_templates_dir() -> str:
    """当前部署的模板根目录（相对路径 src/templates/<平台名>/）"""
    from platforms import get_im_adapter
    return f'src/templates/{get_im_adapter().platform_name()}'


def _format_notify_result(action: str, resp: Dict[str, Any]) -> str:
    """格式化 /notify 操作结果的反馈文案。"""
    config = resp.get('config', {})
    at_user = config.get('at_user', '')
    at_start = config.get('at_start', '')
    at_end = config.get('at_end', '')

    if action == 'query':
        parts = []
        # @ 对象
        if not at_user or at_user == 'self':
            parts.append("- @ 对象：自己（默认）")
        elif at_user == 'off':
            parts.append("- @ 对象：已关闭")
        elif at_user == 'all':
            parts.append("- @ 对象：所有人")
        else:
            parts.append(f"- @ 对象：`{at_user}`")
        # @ 时段
        if at_start and at_end:
            end_label = f"次日 {at_end}" if at_start > at_end else at_end
            parts.append(f"- @ 时段：{at_start} - {end_label}")
        else:
            parts.append("- @ 时段：全天")
        parts.append(f"- 通知模板：{config.get('template', 'default')}")
        # 权限通知延迟紧贴 Hook 开关（延迟作用于 permission 通知）；缺省 0
        delay = config.get('permission_delay', 0)
        parts.append(f"- 权限通知延迟：{delay} 秒{'（立即发送）' if delay == 0 else ''}")
        # Hook 通知子列表置底（开关值用 on/off，与命令输入形态一致）
        parts.append("- Hook 通知：")
        for name in HOOK_NAMES:
            enabled = 'off' if config.get(f'hook_{name}_enabled') is False else 'on'
            parts.append(f"  - {name}：{enabled}")
        return '\n'.join(parts)

    if action == 'clear_at_time':
        return "已清除通知时段限制。"

    if action == 'set_at_time':
        end_label = f"次日 {at_end}" if at_start > at_end else at_end
        return f"已设置通知 @ 时段：{at_start} - {end_label}。"

    if action == 'set_at':
        if at_user == 'off':
            return "已关闭通知 @。"
        if at_user == 'all':
            return "已设置通知 @ 所有人。"
        if at_user == 'self':
            return "已恢复默认通知 @ 配置（@ 自己）。"
        return f"已设置通知 @ `{at_user}`。"

    if action == 'set_permission_delay':
        delay = config.get('permission_delay', 0)
        return f"已设置权限通知延迟：{delay} 秒{'（立即发送）' if delay == 0 else ''}。"

    if action == 'clear_permission_delay':
        return "已恢复默认权限通知延迟。"

    if action == 'set_template':
        variant = config.get('template', 'default')
        return (f"已设置通知模板：{variant}。\n\n"
                f"在 `{_im_templates_dir()}/{variant}/` 下放入同名模板文件即生效，"
                "未覆盖的消息类型自动回退默认档。")

    if action == 'clear_template':
        return "已恢复默认通知模板。"

    return "未知操作。"


# =========================================================================
# Agent 斜杠命令（透传给 Agent 执行，网关不处理）
# =========================================================================

_agent_slash_cache = None


def get_agent_slash_commands(builtin_names) -> Tuple[Dict, Dict]:
    """收集各 Agent adapter 声明的斜杠命令（与网关内置命令冲突跳过）

    进程内缓存（单平台部署，builtin_names 首次调用生效）。

    Returns:
        (commands, cmd_agents)：commands 为 {name: SlashCommandInfo}
        （多 adapter 同名取首个）；cmd_agents 为 {name: [display_name]}
        （help 展示标注 Agent 归属用）
    """
    global _agent_slash_cache
    if _agent_slash_cache is None:
        from config import VALID_AGENTS
        from agents import get_agent_adapter

        commands = {}
        cmd_agents = {}
        for agent_type in VALID_AGENTS:
            adapter = get_agent_adapter(agent_type)
            for name, info in adapter.get_slash_commands().items():
                # 与网关内置命令冲突时跳过，避免绕过网关逻辑
                if name in builtin_names:
                    logger.warning(
                        "[command] Slash command '%s' conflicts with builtin, skipped", name)
                    continue
                if name not in commands:
                    commands[name] = info
                cmd_agents.setdefault(name, []).append(adapter.display_name)
        _agent_slash_cache = (commands, cmd_agents)
    return _agent_slash_cache


# =========================================================================
# 会话定位协议
# =========================================================================

SESSION_NOT_FOUND_HINT = "无法找到对应的会话（可能已过期、被清理或服务暂时不可用）。"
SESSION_UNRESOLVED_HINT = "无法确定目标会话，请在群聊中或回复某条会话消息时使用。"


def resolve_quoted_session(binding: Dict[str, Any], event, reply) -> str:
    """引用消息的运行时路由定位（经 SessionFacade，平台无关）

    路由判定骨架归核心（RouteSource 枚举知识），定位失败经 reply 发
    对应 hint（后台投递）并返回 ''——发送方式由平台壳注入。

    Returns:
        解析成功返回 session_id，失败返回 ''
    """
    route_info = SessionFacade.resolve_from_message(binding, event)
    source = route_info.get('source', '')
    if SessionFacade.RouteSource.is_resolved(source):
        return route_info.get('session_id', '')
    hint = (SESSION_NOT_FOUND_HINT
            if SessionFacade.RouteSource.is_parent_not_found(source)
            else SESSION_UNRESOLVED_HINT)
    run_in_background(reply, (hint,))
    return ''


# =========================================================================
# 编排核心（/stop /copy /mute /unmute）
# =========================================================================

def exec_stop(binding: Dict[str, Any], session_id: str, reply) -> None:
    """停止 Agent 任务并清空排队（转发 + 四态回执文案 + 后台调度）"""
    run_in_background(_run_stop, (binding, session_id, reply))


def _run_stop(binding: Dict[str, Any], session_id: str, reply) -> None:
    try:
        resp = forward_via_ws_or_http(
            binding, '/cb/agent/stop',
            {'session_id': session_id}, timeout=10)
    except Exception as e:
        logger.error('[command] /stop forward failed: %s', e)
        reply("停止请求失败，请稍后重试")
        return

    if resp is None:
        reply("Callback 服务不可达，请检查服务状态")
        return

    if not isinstance(resp, dict) or 'stopped' not in resp:
        # 错误响应（401/存储未初始化等提前拒绝，无 stopped 键）：不得
        # 按空闲误报——统一为失败提示（与 /copy 提前拒绝同一处理）
        logger.warning('[command] /stop rejected: %s', resp)
        reply("停止请求失败，请稍后重试")
        return

    stopped = resp.get('stopped', False)
    queue_cleared = resp.get('queue_cleared', 0)

    if stopped and queue_cleared > 0:
        text = f"已停止当前任务，并清空 {queue_cleared} 条排队指令"
    elif stopped:
        text = "已停止当前任务"
    elif queue_cleared > 0:
        text = f"当前没有执行中的任务，已清空 {queue_cleared} 条排队指令"
    else:
        text = "当前没有执行中的任务"

    reply(text)


def exec_copy(binding: Dict[str, Any], session_id: str, chat_id: str,
              message_id: str, reply) -> None:
    """复制会话最后答复（转发 /cb/agent/copy，结果由 callback 侧直发）

    超时比 /stop 宽松：callback 需解析 transcript 提取答复（长会话需数秒）。
    """
    payload = {
        'session_id': session_id,
        'chat_id': chat_id,
        'message_id': message_id,
    }
    run_in_background(_run_copy, (binding, payload, reply))


def _run_copy(binding: Dict[str, Any], payload: Dict[str, Any], reply) -> None:
    try:
        resp = forward_via_ws_or_http(binding, '/cb/agent/copy', payload, timeout=60)
    except Exception as e:
        logger.error('[command] /copy forward failed: %s', e)
        reply("复制请求失败，请稍后重试")
        return

    if resp is None:
        reply("Callback 服务不可达，请检查服务状态")
        return

    if not isinstance(resp, dict) or 'ok' not in resp:
        # 错误响应（提前拒绝，无 ok 键）：统一为失败提示——旧版此处
        # 静默仅记日志，用户无感知
        logger.warning('[command] /copy rejected: %s', resp)
        reply("复制请求失败，请稍后重试")
        return

    if not resp.get('ok'):
        # 具体错误提示已由 callback 侧发送（含 session 过期、找不到 transcript 等）
        logger.info('[command] /copy returned not-ok: %s', resp.get('error', ''))


# 目录静音状态 → 展示标签（平台渲染共用；飞书卡片与文本回执同源）
MUTE_DIR_STATUS_LABELS = {
    S_MUTED: '静音·自身',
    S_MUTED_RECURSIVE: '静音·自身+子目录',
    S_MUTED_CHILDREN: '静音·仅子目录',
    S_UNMUTED: '不静音·自身',
    S_UNMUTED_RECURSIVE: '不静音·自身+子目录',
}


def exec_mute(binding: Dict[str, Any], args: str, session_id: str, reply) -> None:
    """静音会话/目录（三路分流 + SessionFacade 动作；list 由平台壳
    拦截自渲染——飞书卡片/微信 markdown 列表，形态差异归壳）

    分流：/ 开头 → 目录（结尾 /** 递归，裸 /** 归一 /）；
    非空参数 → session-id 直达；无参 → 用壳定位好的 session_id。
    """
    trimmed = args.strip()
    if trimmed.startswith('/'):
        run_in_background(_run_mute_dir, (binding, trimmed, reply, False))
        return
    if trimmed:
        run_in_background(_run_mute_session, (binding, trimmed, reply, True))
        return
    run_in_background(_run_mute_session, (binding, session_id, reply, False))


def _split_dir_arg(trimmed: str) -> Tuple[str, bool]:
    """目录参数拆解：递归标记 + 路径归一（裸 /** → /）"""
    recursive = trimmed.endswith('/**')
    dir_path = trimmed[:-3] if recursive else trimmed
    if not dir_path:
        dir_path = '/'
    return dir_path, recursive


def _run_mute_session(binding: Dict[str, Any], session_id: str, reply,
                      explicit_id: bool) -> None:
    changed = SessionFacade.mute(binding, session_id)
    if changed is None:
        # 显式 ID 失败大概率是输入了前缀/错误 ID，保留纠错指引；
        # 当前会话失败更可能是服务侧问题，指日志
        reply('静音操作失败，请确认 session ID 是否完整且正确。'
              if explicit_id else
              '静音操作失败，请查看日志。')
        return
    sid_tag = f'session `{session_id[:8]}`'
    if changed:
        # 显式 ID 场景无当前会话语义，不带自动解除指引句
        text = (f'已静音 {sid_tag}，后续消息将不再推送到此处。'
                if explicit_id else
                f'已静音 {sid_tag}，后续消息将不再推送到此处。发送消息继续会话时会自动'
                '解除静音，也可通过 /unmute 手动解除。')
    else:
        text = f'{sid_tag} 已处于静音状态。'
    reply(text)


def _run_mute_dir(binding: Dict[str, Any], trimmed: str, reply,
                  unmute: bool) -> None:
    dir_path, recursive = _split_dir_arg(trimmed)
    if unmute:
        result = SessionFacade.unmute_dir(binding, dir_path, recursive=recursive)
        fail_text = '目录加白操作失败，请查看日志。'
    else:
        result = SessionFacade.mute_dir(binding, dir_path, recursive=recursive)
        fail_text = '目录静音操作失败，请查看日志。'
    if result is None:
        reply(fail_text)
        return
    display = f"`{dir_path.rstrip('/')}/**`" if recursive else f"`{dir_path}`"
    reply(f"目录 {display} {result['message']}")


def exec_unmute(binding: Dict[str, Any], args: str, session_id: str, reply) -> None:
    """解除静音/目录加白（分流对齐 exec_mute，无 list，动作投后台）"""
    trimmed = args.strip()
    if trimmed.startswith('/'):
        run_in_background(_run_mute_dir, (binding, trimmed, reply, True))
        return
    if trimmed:
        run_in_background(_run_unmute_session, (binding, trimmed, reply, True))
        return
    run_in_background(_run_unmute_session, (binding, session_id, reply, False))


def _run_unmute_session(binding: Dict[str, Any], session_id: str, reply,
                        explicit_id: bool) -> None:
    changed = SessionFacade.unmute(binding, session_id)
    if changed is None:
        reply('解除静音失败，请确认 session ID 是否完整且正确。'
              if explicit_id else
              '解除静音失败，请查看日志。')
        return
    sid_tag = f'session `{session_id[:8]}`'
    if changed:
        text = f'已解除 {sid_tag} 的静音。'
    else:
        text = f'{sid_tag} 当前未处于静音状态。'
    reply(text)
