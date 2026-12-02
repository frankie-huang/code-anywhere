"""微信斜杠命令——命令表、分发与薄壳（new/reply/mute/unmute/stop/copy/help）

壳职责（定形协议）：三级会话定位 + 核心调用 + 文本/markdown 回执
（无卡片，经 handlers/outbound 出口层发送——两通道同 transport，
markdown 产出走 markdown 通道以保持语义）。解析/继承/编排在
services/command_core；/new /reply 的转发链微信自写——平台差异
（无 thread 话题/group 模式/MessageSessionStore 锚定）真实存在，
不强行共用飞书转发（C 批裁决）。

会话定位（微信无群聊语境）：引用锚点优先（match ok 时锚点命中即
路由）；无引用回退活跃默认会话（binding.default_chat_session_id）；
再无则提示引用。引用未命中（match none，残留/过期通知）同提示，
不落默认会话（与 event.py 的 none 分支同理，防误操作旧会话）。
"""

import logging
import os
import uuid
from datetime import datetime
from typing import Any, Dict, List, Tuple

from handlers.outbound import reply_markdown
from platforms import get_im_adapter
from platforms.models import IMEvent
from services.callback_client import forward_via_ws_or_http
from services.command_core import (
    MUTE_DIR_STATUS_LABELS, NOTIFY_AT_ACTIONS, exec_copy, exec_mute,
    exec_notify, exec_stop, exec_unmute, get_agent_slash_commands,
    parse_command_args, parse_command_name, parse_notify_args,
    resolve_agent_command_from_binding,
    resolve_command_with_inheritance,
)
from services.session_facade import SessionFacade
from utils.concurrency import run_in_background

logger = logging.getLogger(__name__)

_NO_SESSION_REPLY = '无法确定目标会话，请引用会话通知（如任务完成通知）后重试。'
_PING_REPLY = '✅ 收到，推送已恢复'

# 微信版 /notify 用法（无 @ 子命令——微信无 @ 语法；列表语法承载
# 行结构——markdown 通道单换行会被折叠）
_NOTIFY_USAGE_WECHAT = (
    '**用法**\n\n'
    '- `/notify status` 查看当前配置\n'
    '- `/notify <prompt|permission|stop> on|off` 开关对应的事件通知\n'
    '- `/notify permission delay <秒>` 设置权限通知延迟\n'
    '- `/notify permission delay default` 恢复默认权限通知延迟\n'
    '- `/notify template <名称>` 切换通知模板档位（如 simple/full 或自定义名）\n'
    '- `/notify template default` 恢复默认模板'
)


def _replier(event: IMEvent):
    """微信壳的命令回执器（命令核心经此回复，后台线程调用安全）——
    经 markdown 通道：核心文案的反引号/代码样式随渲染生效，纯文本
    回执零差异（两通道同 transport）"""
    def _reply(text: str) -> None:
        reply_markdown(text, event.sender_open_id)

    return _reply


def _handle_new_command(event: IMEvent, args: str,
                        binding: Dict[str, Any]) -> None:
    """发起新会话（无卡片形态：参数齐备才发起，缺项提示用法）

    目录优先级 --dir > 引用会话继承 > DEFAULT_CHAT_DIR；命令优先级
    --cmd > 引用会话继承 > binding 默认（继承编排在 command_core）。
    微信无卡片可完善信息——缺 prompt 一律提示用法（不发起空会话）。
    """
    success, project_dir, cmd_arg, prompt = parse_command_args(args)
    if not success:
        reply_markdown(
            '参数格式错误，格式：`/new --dir=/path [--cmd=0] 问题内容`',
            event.sender_open_id)
        return
    if not project_dir and event.match_status == 'ok' and event.project_dir:
        project_dir = event.project_dir

    default_chat_dir = str(binding.get('default_chat_dir', ''))
    if not project_dir and prompt and default_chat_dir:
        project_dir = default_chat_dir

    if not prompt:
        reply_markdown(
            '请附带问题内容，格式：`/new [--dir=路径] [--cmd=序号] 问题内容`',
            event.sender_open_id)
        return
    if not project_dir:
        reply_markdown(
            '未指定工作目录：请用 `--dir=路径` 指定，或回复要延续的会话'
            '消息发起新会话，或在 .env 配置 `DEFAULT_CHAT_DIR`。',
            event.sender_open_id)
        return

    # 继承编排含 1 次回源 RPC——与转发一起投后台：事件线程同步查询
    # 会压住同流后续 /stop 等控制消息
    session_id = str(uuid.uuid4())
    run_in_background(_forward_new, (event, binding, session_id, project_dir,
                                     default_chat_dir, cmd_arg, prompt))


def _forward_new(event: IMEvent, binding: Dict[str, Any], session_id: str,
                 project_dir: str, default_chat_dir: str, cmd_arg: str,
                 prompt: str) -> None:
    """继承编排 + 新建转发（后台）+ 默认目录会话写回 + 回执"""
    inherit_session_id = event.session_id if event.match_status == 'ok' else ''
    ok, command, agent_type, cmd_err = \
        resolve_command_with_inheritance(binding, inherit_session_id,
                                         cmd_arg)
    if not ok:
        reply_markdown(cmd_err, event.sender_open_id)
        return
    payload = _agent_payload(event, session_id, project_dir, prompt,
                             command, agent_type)
    try:
        resp = forward_via_ws_or_http(
            binding, '/cb/agent/new', payload, timeout=30)
    except Exception as exc:
        logger.error('[wechat] /new forward failed: %s', exc)
        reply_markdown('发起会话失败，请稍后重试', event.sender_open_id)
        return
    if resp is None:
        reply_markdown('回调服务不可达，请检查服务状态', event.sender_open_id)
        return
    # 默认目录的新建会话写回 binding，后续无引用消息可续聊（对齐
    # 飞书 _forward_new_request_for_default_dir 的写回语义）
    if default_chat_dir and os.path.realpath(project_dir) == \
            os.path.realpath(default_chat_dir):
        real_id = str(resp.get('session_id', '')) or session_id
        if resp.get('status') in ('processing', 'queued', 'completed'):
            from handlers.wechat.event import persist_default_session
            persist_default_session(event.sender_open_id, real_id)
    from handlers.wechat.event import reply_forward_result
    reply_forward_result(event, resp)


def _handle_reply_command(event: IMEvent, args: str,
                          binding: Dict[str, Any]) -> None:
    """回复消息时指定 Command 继续会话（微信无群聊，仅引用可用）"""
    if event.match_status != 'ok' or not event.session_id:
        reply_markdown(
            '`/reply` 仅支持在引用系统通知消息时使用（微信无群聊模式）。',
            event.sender_open_id)
        return
    success, project_dir, cmd_arg, prompt = parse_command_args(args)
    if not success:
        reply_markdown(
            '参数格式错误，格式：`/reply [--cmd=0] 问题内容`',
            event.sender_open_id)
        return
    if project_dir:
        reply_markdown(
            '`/reply` 不支持 `--dir` 参数，会话目录由原会话决定。',
            event.sender_open_id)
        return
    if not prompt:
        reply_markdown(
            '请附带问题内容，格式：`/reply [--cmd=0] 问题内容`',
            event.sender_open_id)
        return
    # /reply 不走公共继承骨架：无 --cmd 时 command 必须为空（端点从
    # session 沿用原命令）——fallback 链会解析出全局默认，把「沿用」
    # 变成「强制默认」，语义不符
    command = ''
    agent_type = ''
    if cmd_arg:
        ok, agent_type, result = resolve_agent_command_from_binding(
            binding, cmd_arg)
        if not ok:
            reply_markdown(result, event.sender_open_id)
            return
        command = result
    payload = _agent_payload(event, event.session_id, event.project_dir,
                             prompt, command, agent_type)
    run_in_background(_forward_reply, (event, binding, payload))


def _forward_reply(event: IMEvent, binding: Dict[str, Any],
                   payload: Dict[str, Any]) -> None:
    """续聊转发（后台）+ 回执"""
    try:
        resp = forward_via_ws_or_http(
            binding, '/cb/agent/continue', payload, timeout=30)
    except Exception as exc:
        logger.error('[wechat] /reply forward failed: %s', exc)
        reply_markdown('发送失败，请稍后重试', event.sender_open_id)
        return
    if resp is None:
        reply_markdown('回调服务不可达，请检查服务状态', event.sender_open_id)
        return
    from handlers.wechat.event import reply_forward_result
    reply_forward_result(event, resp)


def _agent_payload(event: IMEvent, session_id: str, project_dir: str, prompt: str,
                   command: str, agent_type: str) -> Dict[str, Any]:
    """构造 /cb/agent/new|continue 转发 payload（命令层的 prompt 来自
    参数而非 event.text；chat_id=owner 对端 ID，同 event.py 契约）"""
    payload = {
        'session_id': session_id,
        'project_dir': project_dir,
        'prompt': prompt,
        'sender_id': event.sender_open_id,
        'chat_id': event.sender_open_id,
    }
    if command:
        payload['command'] = command
        if agent_type:
            payload['agent_type'] = agent_type
    return payload


def _handle_mute_command(event: IMEvent, args: str,
                         binding: Dict[str, Any]) -> None:
    """静音会话/目录（三路分流与动作在 command_core；list 壳内渲染
    markdown 列表——飞书为卡片，形态差异归壳；有参数直达不定位）"""
    if args.strip() == 'list':
        run_in_background(_send_mute_list, (binding, event))
        return
    reply = _replier(event)
    if args.strip():
        exec_mute(binding, args, '', reply)
        return
    session_id = _resolve_target_session(event, binding)
    if not session_id:
        reply_markdown(_NO_SESSION_REPLY, event.sender_open_id)
        return
    exec_mute(binding, args, session_id, reply)


def _send_mute_list(binding: Dict[str, Any], event: IMEvent) -> None:
    """静音列表微信渲染（markdown 对齐飞书卡片信息面：标题+用法
    无序列表、目录规则带日期、会话按目录分组带日期，三节标题同级；
    后台线程调用；取数同源 SessionFacade.list_muted）"""
    result = SessionFacade.list_muted(binding)
    if result is None:
        reply_markdown('查询静音列表失败，请查看日志。', event.sender_open_id)
        return
    sessions = result.get('sessions', [])
    dirs = result.get('dirs', [])
    if not sessions and not dirs:
        reply_markdown('当前没有任何静音和加白规则。', event.sender_open_id)
        return

    # 引用块内换行无可用写法（微信渲染器不支持），用法提示改无序
    # 列表承载；文案对齐飞书卡片，三节标题同级
    lines = [
        '**静音和加白规则**',
        '',
        '- 目录：`/mute /path`  `/unmute /path`  加 `/**` 含子目录',
        '- 会话：`/mute` `/unmute`（在会话内），后接 session_id 可指定会话',
    ]

    if dirs:
        lines.extend(['', f'**目录规则 ({len(dirs)})**', ''])
        for d in dirs:
            status = d.get('status', '')
            ts = max(d.get('muted_at', 0), d.get('unmuted_at', 0),
                     d.get('recursive_at', 0))
            date_str = datetime.fromtimestamp(ts).strftime('%Y-%m-%d') if ts else ''
            lines.append(f"- `{d.get('project_dir', '')}`  "
                         f"[{MUTE_DIR_STATUS_LABELS.get(status, status)}]  {date_str}")

    if sessions:
        # 按目录分组，最近静音的目录排前面（对齐飞书卡片）
        session_groups: Dict[str, List[dict]] = {}
        for s in sessions:
            session_groups.setdefault(s.get('project_dir', ''), []).append(s)
        sorted_groups = sorted(
            session_groups.keys(),
            key=lambda d: max(x.get('muted_at', 0) for x in session_groups[d]),
            reverse=True)
        lines.extend(['', f'**已静音的会话 ({len(sessions)})**'])
        for d in sorted_groups:
            dir_label = d if d else '(未关联目录)'
            lines.extend(['', f'\U0001F4C1 {dir_label}', ''])
            for s in session_groups[d]:
                # 完整 session_id——/unmute 按精确键匹配，前缀展示会
                # 让用户无法解除指定会话的静音
                muted_date = datetime.fromtimestamp(
                    s.get('muted_at', 0)).strftime('%Y-%m-%d')
                lines.append(f"- `{s.get('session_id', '')}`  {muted_date}")

    reply_markdown('\n'.join(lines), event.sender_open_id)


def _handle_unmute_command(event: IMEvent, args: str,
                           binding: Dict[str, Any]) -> None:
    """解除静音/目录加白（分流与动作在 command_core；有参数直达不定位）"""
    reply = _replier(event)
    if args.strip():
        exec_unmute(binding, args, '', reply)
        return
    session_id = _resolve_target_session(event, binding)
    if not session_id:
        reply_markdown(_NO_SESSION_REPLY, event.sender_open_id)
        return
    exec_unmute(binding, args, session_id, reply)


def _handle_stop_command(event: IMEvent, args: str,
                         binding: Dict[str, Any]) -> None:
    """停止 Agent 任务（编排与四态回执文案在 command_core 核心）"""
    session_id = _resolve_target_session(event, binding)
    if not session_id:
        reply_markdown(_NO_SESSION_REPLY, event.sender_open_id)
        return
    exec_stop(binding, session_id, _replier(event))


def _handle_copy_command(event: IMEvent, args: str,
                         binding: Dict[str, Any]) -> None:
    """复制会话最后答复（转发与错误分支在 command_core 核心；
    chat_id 传 owner 对端 ID——callback 出站经平台无关门面）"""
    session_id = _resolve_target_session(event, binding)
    if not session_id:
        reply_markdown(_NO_SESSION_REPLY, event.sender_open_id)
        return
    exec_copy(binding, session_id, event.sender_open_id,
              event.message_id, _replier(event))


def _handle_ping_command(event: IMEvent, args: str,
                         binding: Dict[str, Any]) -> None:
    """连接级探活：确认推送接收已恢复（入站消息本身已在 dispatch 入口
    重置回复配额，本命令不做恢复动作、不定位会话、不触发 Agent——
    仅为「收到配额提醒后恢复接收」提供语义明确的动作与回执）"""
    reply_markdown(_PING_REPLY, event.sender_open_id)


def _handle_notify_command(event: IMEvent, args: str,
                           binding: Dict[str, Any]) -> None:
    """管理通知配置（微信子集：delay 与 status；@ 族为 @ 语法平台专属）"""
    try:
        parsed = parse_notify_args(args)
    except ValueError:
        reply_markdown(_NOTIFY_USAGE_WECHAT, event.sender_open_id)
        return
    if parsed[0] in NOTIFY_AT_ACTIONS:
        reply_markdown('当前平台不支持 @ 配置（无 @ 语法）。', event.sender_open_id)
        return
    exec_notify(binding, parsed, _replier(event))


def _handle_users_command(event: IMEvent, args: str,
                          binding: Dict[str, Any]) -> None:
    """查看已注册用户与在线状态（admin 专属，markdown 列表形态对齐
    飞书卡片信息结构）"""
    from stores.binding_store import BindingStore
    from services.ws_registry import WebSocketRegistry

    store = BindingStore.get_instance()
    registry = WebSocketRegistry.get_instance()
    bindings = store.get_all() if store else {}
    ws_status = registry.get_status() if registry else {}

    online_ids = set(ws_status.get('authenticated_owner_ids', []))
    pending = ws_status.get('pending', [])
    offline = set(bindings.keys()) - online_ids
    if not online_ids and not pending and not offline:
        reply_markdown('暂无注册用户', event.sender_open_id)
        return

    blocks = []
    if online_ids:
        lines = [f'🟢 **在线 ({len(online_ids)})**', '']
        lines.extend(f'- `{oid}`' for oid in sorted(online_ids))
        blocks.append('\n'.join(lines))
    if pending:
        lines = [f'🟡 **等待授权 ({len(pending)})**', '']
        lines.extend(f"- `{p.get('owner_id', '')}`  {p.get('client_ip', '-')}"
                     f"（等待 {p.get('waiting_seconds', 0)}s）" for p in pending)
        blocks.append('\n'.join(lines))
    if offline:
        lines = [f'⚪ **离线 ({len(offline)})**', '']
        lines.extend(f'- `{oid}`' for oid in sorted(offline))
        blocks.append('\n'.join(lines))
    reply_markdown('\n\n'.join(blocks), event.sender_open_id)


def _render_command_block(title: str,
                          entries: List[Tuple[str, str, List[Tuple[str, str]]]]) -> List[str]:
    """渲染一个命令分块（对齐飞书 column_set 行式：命令一级列表 +
    示例二级列表；单换行会被渲染器折叠，行结构必须靠列表语法承载；
    entries 为 [(name, desc, usage)]）"""
    lines = [title, '']
    for name, desc, usage in entries:
        lines.append(f'- **/{name}** {desc}')
        for cmd, note in usage:
            lines.append(f'  - `{cmd}` {note}')
    return lines


def _handle_help_command(event: IMEvent, args: str,
                         binding: Dict[str, Any]) -> None:
    """生成命令清单（行式分块对齐飞书：支持/Agent/管理员/注册）"""

    def _block_entries(owner_only):
        return [(name, desc, usage)
                for name, (_handler, _only, desc, usage)
                in sorted(_COMMANDS.items()) if _only == owner_only]

    blocks = [('**支持的指令**', _block_entries(False))]

    # Agent 斜杠命令（转发给 Agent 执行，示例随声明，对齐飞书帮助卡片）
    slash_commands, cmd_agents = get_agent_slash_commands(_COMMANDS)
    if slash_commands:
        blocks.append((
            '**Agent 指令**（转发给 Agent 执行）',
            [(name, f"{info.brief}（{' / '.join(cmd_agents[name])}）",
              info.examples)
             for name, info in sorted(slash_commands.items())]))

    # 管理员块仅对网关管理员渲染（对齐飞书 _send_help_card 的
    # is_admin 门控——非管理员不应看到自己无权执行的命令）
    if event.sender_open_id == get_im_adapter().get_owner_id():
        admin_entries = _block_entries(True)
        if admin_entries:
            blocks.append(('**管理员指令**', admin_entries))

    blocks.append(('**注册指令**', [_BIND_HELP_ENTRY]))

    lines = []
    for title, entries in blocks:
        if lines:
            lines.extend(['', ''])
        lines.extend(_render_command_block(title, entries))
    reply_markdown('\n'.join(lines), event.sender_open_id)


# 表外的帮助条目：/bind 属注册流程，裁决在协调器更早层（依赖流级
# im_token 与消息时间戳，且须在挑战流上可达——挑战流消息不走业务
# 全链），不能进命令表；help 单列注册指令块
_BIND_HELP_ENTRY = ('bind', '完成注册绑定（收到「注册等待中」提示时使用）', ())


# 命令表：name -> (handler, owner_only, 描述, [(示例, 说明)])——文案
# 对齐飞书 _COMMANDS（平台差异处适配：无卡片/无群聊/@ 子集）；行式
# help 消费；owner_only 为 True 时仅网关管理员可用（help 单列管理员块）
_COMMANDS = {
    'new': (_handle_new_command, False, '发起新会话', [
        ('/new 问题', '目录取引用会话继承或 DEFAULT_CHAT_DIR'),
        ('/new --dir=/path 问题', '指定工作目录发起新会话'),
        ('/new --cmd=0 问题', '指定 Command 发起新会话（需要提前配置 CLAUDE_COMMAND 或 CODEX_COMMAND）'),
    ]),
    'reply': (_handle_reply_command, False, '回复消息时继续会话', [
        ('/reply --cmd=0 问题', '指定 Command 继续会话（引用通知消息时可用，微信无群聊模式）'),
    ]),
    'help': (_handle_help_command, False, '查看指令帮助', [
        ('/help', '显示本帮助'),
    ]),
    'mute': (_handle_mute_command, False, '静音会话或目录', [
        ('/mute', '静音当前会话'),
        ('/mute <session_id>', '静音指定会话，需要指定完整的 session_id'),
        ('/mute /path', '静音指定目录，后续从终端发起的该目录的新会话将不再通知'),
        ('/mute /path/**', '递归静音目录及其所有子孙目录'),
        ('/mute list', '查看静音和加白规则列表'),
    ]),
    'unmute': (_handle_unmute_command, False, '解除静音 / 标记目录为不静音', [
        ('/unmute', '解除当前会话静音'),
        ('/unmute <session_id>', '解除指定会话静音，需要指定完整的 session_id'),
        ('/unmute /path', '解除目录静音，或标记为不静音'),
        ('/unmute /path/**', '解除目录递归静音，或标记目录及其所有子目录为不静音'),
    ]),
    'stop': (_handle_stop_command, False, '停止当前执行中的 Agent 任务', [
        ('/stop', '停止当前正在执行的 Agent 任务并清空排队指令'),
    ]),
    'copy': (_handle_copy_command, False, '复制会话最后答复', [
        ('/copy', '将当前会话的最后一条答复以 markdown 代码块发送，便于复制原文'),
    ]),
    'ping': (_handle_ping_command, False, '探活并确认推送接收', [
        ('/ping', '收到配额提醒后发送，恢复推送接收（无需发实质消息）'),
    ]),
    'notify': (_handle_notify_command, False, '管理通知配置', [
        ('/notify status', '查看当前通知配置'),
        ('/notify <prompt|permission|stop> on|off', '开关对应的事件通知'),
        ('/notify permission delay <秒>', '设置权限通知延迟秒数'),
        ('/notify permission delay default', '恢复默认权限通知延迟'),
        ('/notify template <名称>', '切换通知模板档位（simple/full 或自定义名）'),
        ('/notify template default', '恢复默认模板'),
    ]),
    'users': (_handle_users_command, True, '查看已注册用户和在线状态', [
        ('/users', '列出用户及在线状态'),
    ]),
}


def is_agent_slash(text: str) -> bool:
    """是否 Agent 斜杠命令（如 /compact——网关不处理，作为 prompt 由
    Agent 执行；event.py 入口据此分流，对齐飞书 is_slash_cmd 判定）"""
    is_command, name, _args = parse_command_name(text)
    if not is_command:
        return False
    slash_commands, _cmd_agents = get_agent_slash_commands(_COMMANDS)
    return name in slash_commands


def handle_command(event: IMEvent, binding: Dict[str, Any]) -> bool:
    """命令分发入口（event.py 对 / 前缀文本调用；解析用核心
    parse_command_name，args 切好后传入各 handler；Agent 斜杠命令
    已在 event.py 入口经 is_agent_slash 分流，不会到达此处）

    owner_only 命令的管理员判定与 /help 的管理员块同源：都经
    get_im_adapter().get_owner_id() 取网关 owner。

    Returns:
        True 表示已作为命令处理（调用方不再走续聊）；False 表示非
        / 前缀文本
    """
    is_command, name, args = parse_command_name(event.text)
    if not is_command:
        return False
    entry = _COMMANDS.get(name)
    if entry is None:
        reply_markdown(f'未知指令：`/{name}`\n\n发送 `/help` 查看支持的命令', event.sender_open_id)
        return True
    handler, owner_only, _desc, _usage = entry
    if owner_only and event.sender_open_id != get_im_adapter().get_owner_id():
        reply_markdown('此指令仅限管理员使用', event.sender_open_id)
        return True
    # 会话定位由各命令自管（help 无需会话，stop/copy 内部三级定位）
    handler(event, args, binding)
    return True


def _resolve_target_session(event: IMEvent, binding: Dict[str, Any]) -> str:
    """命令的目标会话：引用锚点 > 活跃默认会话；无则空串（提示引用）"""
    if event.match_status == 'ok' and event.session_id:
        return event.session_id
    if event.match_status == 'none':
        return ''   # 引用了过期/残留通知：不落默认会话，防误操作
    return str(binding.get('default_chat_session_id', ''))
