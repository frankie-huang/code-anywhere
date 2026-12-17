"""
Feishu Handler - 飞书事件处理器

处理飞书相关的 POST 请求：
    - URL 验证（type: url_verification）
    - 消息事件（im.message.receive_v1）
    - 卡片回传交互（card.action.trigger）
    - 群成员变动（im.chat.member.user.added_v1 / deleted_v1 / withdrawn_v1）
    - 发送消息（/gw/feishu/send）

WebSocket 隧道支持：
    - 适用于 Callback 后端不可公网访问的场景（本地开发、内网部署）
"""

import hmac
import json
import logging
import uuid
from typing import Tuple

from platforms import get_im_adapter
from platforms.models import IMEvent, IMEventKind
from utils.concurrency import run_in_background
from utils.ttl_cache import TTLCache
from services.session_facade import SessionFacade
from services.command_core import (
    SESSION_NOT_FOUND_HINT, get_agent_slash_commands, parse_command_name)

# 本模块实际使用的内部 import
from .group import (
    get_group_member_count, invalidate_group_member_cache,
    mark_member_event_subscribed,
)
from .utils import (
    _COLLABORATOR_ALLOWED_COMMANDS, _sanitize_user_content,
    _log_message_event, _get_gateway_ws_url,
    find_binding, _find_cowork_owner,
)
from .message import _send_notice_message, _send_help_card
from .forward import (
    _forward_continue_request, _forward_new_request,
    _forward_new_request_for_default_dir,
)
from .card_action import _handle_card_action
from .command import (
    _handle_new_command, _handle_reply_command,
    _handle_groups_command, _handle_attach_command,
    _handle_clear_command, _handle_stop_command,
    _handle_copy_command, _handle_users_command,
)
from .mute import _handle_mute_command, _handle_unmute_command
from .notify import _handle_notify_command

# 对外公开 API（外部通过 from handlers.feishu import ... 使用）
# __all__ 同时让 pyflakes 知道这些 re-export 是有意为之
from .gateway import (  # noqa: F401
    handle_add_typing, handle_remove_typing, handle_send_message,
)
from .group import handle_create_group  # noqa: F401

__all__ = [
    'handle_feishu_request',
    'handle_add_typing', 'handle_create_group',
    'handle_remove_typing', 'handle_send_message',
]

logger = logging.getLogger(__name__)

# 消息事件幂等去重缓存：TTL 10 分钟覆盖平台重推间隔（实测约 20 秒），
# 2048 条上限防内存增长（FIFO 淘汰语义见 TTLCache 注释）
_message_dedup_cache = TTLCache(ttl=600, max_size=2048, name='feishu-message-dedup')


def handle_feishu_request(data: dict, skip_token_validation: bool = False) -> Tuple[bool, dict]:
    """处理飞书请求

    支持的请求类型：
        - url_verification: URL 验证
        - im.message.receive_v1: 消息接收事件
        - card.action.trigger: 卡片回传交互事件
        - im.chat.member.user.added_v1 / deleted_v1 / withdrawn_v1
          （群成员变动，刷新成员数缓存）

    Args:
        data: 请求 JSON 数据
        skip_token_validation: 跳过 token 验证（长连接模式使用）

    Returns:
        (handled, response): handled 表示是否处理了请求，response 是响应数据
    """
    # 事件解析交给平台适配层：类型判定与字段提取都在 parse_event 内完成
    event = get_im_adapter().parse_event(data)

    # URL 验证请求（优先处理，无需验证 token）
    if event and event.kind == IMEventKind.VERIFICATION:
        return _handle_url_verification(data)

    # 验证 Verification Token（HTTP 回调模式需要，长连接模式跳过）
    if not skip_token_validation and not _verify_token(data):
        logger.warning("[feishu] Invalid verification token")
        return False, {'success': False, 'error': 'Invalid verification token'}

    # 现象：事件订阅是 at-least-once，处理超时未 ACK 时平台会重推同一
    #       event_id，同一句 prompt 被二次入队。
    # 修复：消息事件按 event_id 幂等去重，重复事件丢弃并返回成功，让平台
    #       停止重推。放在 token 校验之后，鉴权失败的请求不占用 event_id。
    # 边界：卡片回调不去重——其响应体承载 toast / 卡片更新，重推时需要
    #       重新执行才能拿到，副作用由各处理器自行保证幂等。
    if event and event.kind == IMEventKind.MESSAGE:
        message_event_id = event.event_id   # parse_event 已保证为 str
        if message_event_id:
            if not _message_dedup_cache.add(message_event_id, 1):
                logger.info(f"[feishu] Duplicate event dropped, event_id={message_event_id}")
                return True, {'success': True}

        # 处理抛异常时撤销登记：异常冒出后传输层回失败、平台重推，若键仍在
        # 缓存，重推会被当作重复丢弃，这条消息就彻底丢了
        try:
            _handle_message_event(event)
        except Exception:
            _message_dedup_cache.pop(message_event_id, None)
            raise
        return True, {'success': True}

    # 卡片回传交互事件
    if event and event.kind == IMEventKind.CARD_ACTION:
        return _handle_card_action(event)

    # 群成员变动：同步失效 + 后台回填该群的成员数缓存
    if event and event.kind == IMEventKind.CHAT_MEMBER:
        return _handle_chat_member_event(event)

    # 未处理的飞书事件类型或其他请求（header 非字典按 {} 读，与 parse_event 的类型收口一致）
    header = data.get('header')
    header = header if isinstance(header, dict) else {}
    event_type = header.get('event_type', '')
    logger.debug(f"[feishu] Unhandled request, event_type={event_type}, data: {json.dumps(data, ensure_ascii=True)}")
    return False, {}


def _verify_token(data: dict) -> bool:
    """验证 Verification Token

    从请求 header 中提取 token 并与配置比对。
    如果未配置 token，则跳过验证（兼容现有部署）。

    Args:
        data: 飞书请求数据

    Returns:
        True: 验证通过或未配置 token
        False: 验证失败
    """
    from config import FEISHU_VERIFICATION_TOKEN

    # 未配置 token，跳过验证
    if not FEISHU_VERIFICATION_TOKEN:
        return True

    # 从 header 提取 token：header 非字典按 {} 读、token 非字符串按空处理——
    # 伪造报文（如 header 为字符串、token 为列表）在此被拒绝，而不是抛异常
    header = data.get('header')
    header = header if isinstance(header, dict) else {}
    token = header.get('token')
    token = token if isinstance(token, str) else ''

    if not token:
        logger.warning("[feishu] Request missing token in header")
        return False

    # 验证 token（恒定时间比较，防止时序攻击）
    if not hmac.compare_digest(token, FEISHU_VERIFICATION_TOKEN):
        logger.warning("[feishu] Token mismatch")
        return False

    return True


def _handle_url_verification(data: dict) -> Tuple[bool, dict]:
    """处理飞书 URL 验证请求

    飞书在配置事件订阅时会发送验证请求，需要在 1 秒内返回 challenge 值。

    Args:
        data: 请求数据，包含 challenge 字段

    Returns:
        (True, {'challenge': xxx})
    """
    challenge = data.get('challenge', '')
    logger.info(f"[feishu] URL verification, challenge: {challenge[:20]}...")
    return True, {'challenge': challenge}


def _handle_chat_member_event(event: IMEvent) -> Tuple[bool, dict]:
    """群成员变动事件：标记已订阅、同步失效该群缓存、后台回填

    标记：收到事件即说明飞书应用订了成员事件，此后成员数缓存用长 TTL
    （见 group.py 缓存注释）。pop 同步做——事件应答后到达的消息不会读到
    旧人数；回填放后台——不让 ACK 等查询。

    Args:
        event: CHAT_MEMBER 事件，chat_id 由 parse_event 填好

    Returns:
        (True, {'success': True})：响应体无业务语义，恒为成功
    """
    if event.chat_id:
        mark_member_event_subscribed()
        invalidate_group_member_cache(event.chat_id)
        try:
            run_in_background(get_group_member_count, (event.chat_id,))
        except Exception:
            # 派发失败：失效已生效、缓存保持冷，下条消息自己冷查；
            # 不让异常冒出破坏 ACK（平台会重推一个已完成失效的事件）
            logger.exception("[feishu] member-count refresh dispatch failed: chat=%s", event.chat_id)
        logger.info(f"[feishu] Group member changed, member-count cache invalidated: chat={event.chat_id}")
    return True, {'success': True}


def _handle_message_event(event: IMEvent):
    """处理消息事件（字段已由 IMAdapter.parse_event 解析）

    Args:
        event: 平台无关的入站事件
    """
    message_id = event.message_id
    chat_id = event.chat_id
    chat_type = event.chat_type  # p2p / group
    user_id = event.sender_user_id
    parent_id = event.parent_id  # 是否是回复消息
    text = event.text
    is_at_bot = event.is_at_bot

    # 先记录原始数据到日志（所有消息都记录），脱敏用户内容
    _log_message_event(event)

    logger.info(f"[feishu] Message received: chat_type={chat_type}, message_type={event.message_type}, parent_id={parent_id if parent_id else ''}, text={_sanitize_user_content(text)}")
    logger.debug(f"[feishu] is_at_bot={is_at_bot}")

    # 获取用户绑定信息（后续处理统一使用）
    binding = find_binding(event.sender_id_values, 'sender_id')

    # 协作者模式前置检测：群聊 + 无 binding 或群内无自己 session + owner 开启 cowork
    # 原始 binding 保存到 _original_binding，供 _handle_command 非白名单命令时恢复
    if chat_type == 'group':
        owner_binding = None
        original_binding = None
        if not binding:
            # 未注册用户：尝试借用 owner binding
            owner_binding = _find_cowork_owner(chat_id)
        else:
            # 已注册用户：群内没有自己的 session 时作为协作者
            owner_id = binding.get('_owner_id', '')
            from stores.group_session_store import GroupSessionStore
            gs_store = GroupSessionStore.get_instance()
            has_own_session = gs_store and gs_store.get(owner_id, chat_id) is not None
            if not has_own_session:
                owner_binding = _find_cowork_owner(chat_id, owner_id)
                original_binding = binding
        if owner_binding:
            binding = dict(owner_binding)
            binding['_collaborator_user_id'] = user_id
            binding['_original_binding'] = original_binding

    # 未注册且非协作者：提示注册
    # - 单聊始终提示；群聊仅 @bot 时提示
    if not binding:
        is_p2p = (chat_type == 'p2p')
        should_respond = is_p2p or is_at_bot
        if should_respond:
            gateway_ws_url = _get_gateway_ws_url()
            hint = f"您（用户 ID：`{user_id}`）尚未注册，无法使用此功能。"
            if gateway_ws_url:
                hint += "\n\n请在部署了 CLI（如 Claude Code、Codex 等）的系统终端上执行以下命令完成注册：\n" \
                        "```\ncurl -fsSL https://raw.githubusercontent.com/frankie-huang/code-anywhere/refs/heads/main/setup.sh" \
                        f" | bash -s -- --gateway-url={gateway_ws_url} --owner-id={user_id}\n```" \
                        "\n如果网关地址（`--gateway-url`）非公网可达，请联系管理员获取对外可用的网关地址。" \
                        "\n\n注意：执行命令前，请先申请当前应用的使用权限，否则将无法接收到注册绑定卡片。如未申请，请先申请权限后再执行命令。"
            run_in_background(_send_notice_message, (chat_id, hint, message_id))
        return

    # group 模式下多人群需要 @bot，单人群（owner + bot）不需要。
    # 拿不到成员数时按多人群处理（要求 @bot）：宁可多要求，不在真多人群里乱回
    if chat_type == 'group' and not is_at_bot and binding.get('session_mode') == 'group':
        member_count = get_group_member_count(chat_id)
        if member_count is None:
            logger.warning("[feishu] Failed to get member count for %s, defaulting to multi-person", chat_id)
        if member_count is None or member_count > 1:
            logger.debug("[feishu] Ignored non-@bot message in multi-person group: chat=%s msg=%s",
                         chat_id, message_id)
            return

    # 检查是否是命令（优先处理，因为命令也可能是回复消息）
    # Agent 斜杠命令（如 /compact）不由网关处理，作为普通消息转发给 Agent 执行
    is_command, command, args = parse_command_name(text)
    is_slash_cmd = is_command and command in get_agent_slash_commands(_COMMANDS)[0]
    if is_command and not is_slash_cmd:
        _handle_command(event, command, args, binding)
        return

    # 非命令消息：空内容早退（图片/贴图/非文字消息等均 text 为空）
    prompt = text.strip()
    if not prompt:
        hint = "消息内容为空，无法继续会话" if parent_id else "消息内容为空，请发送文字消息与我对话"
        run_in_background(_send_notice_message, (chat_id, hint, message_id))
        return

    # 路由到已有 session：优先 parent_id，其次 group 模式群聊 chat_id 反查
    route_info = SessionFacade.resolve_from_message(binding, event)
    route_source = route_info['source']

    if SessionFacade.RouteSource.is_parent_not_found(route_source):
        run_in_background(_send_notice_message,
                          (chat_id,
                           SESSION_NOT_FOUND_HINT + "请稍后重试或重新发起 /new 指令。",
                           message_id))
        return

    if SessionFacade.RouteSource.is_resolved(route_source):
        # group 会话模式下按用户配置给 prompt 加前缀（对 prompt 有侵入，故由配置控制）：
        #   仅 chat_id 开关   → [来自群 {chat_id}]
        #   仅协作模式        → [来自群成员 {user_id}]
        #   两者同开          → [来自群 {chat_id} 成员 {user_id}]
        # 协作模式下 binding 已替换为 owner 的，转发天然正确；发送者不区分 owner 与协作者
        # Agent 斜杠命令不加前缀，否则 Agent 无法解析（如 /compact → "[来自群成员 xxx] /compact"）
        collaborator_user_id = binding.get('_collaborator_user_id', '')
        if (chat_type == 'group' and binding.get('session_mode') == 'group'
                and not is_slash_cmd):
            with_chat = bool(binding.get('group_prefix_chat_id'))
            with_member = bool(binding.get('group_allow_cowork'))
            if with_chat and with_member:
                prompt = f"[来自群 {chat_id} 成员 {user_id}] {prompt}"
            elif with_chat:
                prompt = f"[来自群 {chat_id}] {prompt}"
            elif with_member:
                prompt = f"[来自群成员 {user_id}] {prompt}"
        if collaborator_user_id:
            logger.info("[feishu] Collaborator route to session (%s): session_id=%s, collaborator=%s, prompt=%s",
                        route_source, route_info['session_id'], collaborator_user_id, _sanitize_user_content(prompt))
        else:
            logger.info("[feishu] Route to session (%s): session_id=%s, prompt=%s",
                        route_source, route_info['session_id'], _sanitize_user_content(prompt))
        # 刷新群聊活跃时间（供自动解散空闲判断）
        if route_source == SessionFacade.RouteSource.GROUP_CHAT:
            from stores.group_session_store import GroupSessionStore
            gs_store = GroupSessionStore.get_instance()
            owner_id = binding.get('_owner_id', '')
            if gs_store and owner_id:
                gs_store.touch(owner_id, chat_id)
        # /clear 后首条消息：new_session 标志表示需要启动新 Agent 进程
        # agent_type 和 command 不在路由表中，由 callback 侧从 session store 读取
        if route_info.get('new_session'):
            run_in_background(_forward_new_request,
                              (binding, route_info['session_id'],
                               route_info['project_dir'], prompt,
                               chat_id, message_id, user_id, chat_type))
        else:
            run_in_background(_forward_continue_request,
                              (binding, route_info['session_id'],
                               route_info['project_dir'], prompt,
                               chat_id, message_id, user_id))
        return

    # 协作者未路由到 session：群内无活跃 session，静默忽略
    if binding.get('_collaborator_user_id'):
        logger.debug("[feishu] Collaborator message ignored: no active session in chat=%s", chat_id)
        return

    # 未路由到已有 session：走默认聊天目录 / 使用提示
    default_chat_dir = binding.get('default_chat_dir', '')
    # 配置了默认聊天目录时，自动创建/继续会话
    if default_chat_dir:
        _handle_default_chat_message(event, prompt, binding)
        return

    # 已注册但未配置默认目录：发送帮助卡片
    hint = "💡 我还不能直接对话哦，可选择以下方式使用：\n" \
           "- **发起新会话**\n\n" \
           "发送 `/new` 指令创建新会话\n" \
           "- **继续会话**\n\n" \
           "回复会话消息即可继续对话\n" \
           "- **指定默认目录**\n\n" \
           "在 `.env` 中配置 `DEFAULT_CHAT_DIR` 并重启服务，即可直接发消息对话"
    run_in_background(_send_help_card, (binding, chat_id, message_id,
                                        _COMMANDS, _slash_commands_as_help_dict(), hint))


def _handle_command(event: IMEvent, command: str, args: str, binding: dict):
    """处理命令

    Args:
        event: 入站事件
        command: 命令名（如 'new'）
        args: 参数部分
        binding: 生效的绑定信息（协作者场景下已由 _handle_message_event 替换为 owner 的）
    """
    from config import FEISHU_OWNER_ID as gateway_owner_id

    chat_id = event.chat_id
    message_id = event.message_id
    if not binding:
        return

    owner_id = binding.get('_owner_id', '')

    # 协作者命令处理（身份已由 _handle_message_event 前置判定）
    # - 白名单命令（如 /clear）→ 用 owner binding 操作 owner 的 session
    # - 非白名单命令 → 恢复原始 binding 操作自己的 session；未注册用户无原始 binding 则拒绝
    if binding.get('_collaborator_user_id'):
        if command not in _COLLABORATOR_ALLOWED_COMMANDS:
            original_binding = binding.get('_original_binding')
            if original_binding:
                # 已注册用户：恢复自己的 binding，以自己的身份执行命令
                binding = original_binding
                owner_id = binding.get('_owner_id', '')
            else:
                # 未注册用户：无自己的 binding，拒绝
                run_in_background(_send_notice_message,
                                  (chat_id, "协作者暂不支持此命令，仅会话创建者可执行管理操作。", message_id))
                return

    handler_info = _COMMANDS.get(command)
    if handler_info:
        handler_func, admin_only, _, _ = handler_info
        # 管理员专属指令需要权限检查
        if admin_only and owner_id != gateway_owner_id:
            if chat_id:
                run_in_background(_send_notice_message, (chat_id, "此指令仅限管理员使用", message_id))
            return
        handler_func(event, args, binding)
    else:
        logger.info(f"[feishu] Unknown command: /{command}")
        if chat_id:
            run_in_background(_send_help_card,
                               (binding, chat_id, message_id,
                                _COMMANDS, _slash_commands_as_help_dict(), f"未知指令：`/{command}`"))


def _handle_default_chat_message(event: IMEvent, prompt: str, binding: dict) -> None:
    """处理默认聊天目录下的普通消息

    当用户的 binding 中配置了 default_chat_dir 时，普通消息（非指令、非回复）会：
    - 有活跃默认会话 → 继续该会话
    - 无活跃默认会话 → 在默认目录创建新会话

    Args:
        event: 入站事件
        prompt: 用户消息内容（已清理）
        binding: 用户绑定信息（包含 default_chat_dir）
    """
    chat_id = event.chat_id
    chat_type = event.chat_type
    message_id = event.message_id
    sender_id = event.sender_user_id

    default_chat_dir = binding.get('default_chat_dir', '')
    session_id = binding.get('default_chat_session_id', '')
    owner_id = binding.get('_owner_id', '')

    if session_id:
        # 继续活跃的默认会话
        logger.info(f"[default-chat] Continuing session {session_id} for {owner_id}, prompt={_sanitize_user_content(prompt)}")
        run_in_background(_forward_continue_request, (
            binding, session_id, default_chat_dir,
            prompt, chat_id, message_id, sender_id
        ))
    else:
        # 创建新的默认会话
        logger.info(f"[default-chat] Creating new session in {default_chat_dir} for {owner_id}, prompt={_sanitize_user_content(prompt)}")
        new_session_id = str(uuid.uuid4())
        run_in_background(_forward_new_request_for_default_dir, (
            binding, new_session_id, default_chat_dir, prompt,
            chat_id, message_id, sender_id, chat_type
        ))


def _handle_help_command(event: IMEvent, args: str, binding: dict) -> None:
    """处理 /help 命令：展示指令帮助卡片"""
    run_in_background(_send_help_card, (binding, event.chat_id, event.message_id,
                                         _COMMANDS, _slash_commands_as_help_dict()))


# =============================================================================
# 命令映射（放在文件末尾，避免函数未定义的问题）
# =============================================================================

# 支持的命令映射：命令名 -> (处理函数, 是否管理员专属, 简述, 示例列表)
# admin_only 为 True 时，仅管理员可见和执行
# 格式：(handler, admin_only, brief, examples)
#   brief: 简短说明
#   examples: [(示例, 说明), ...]
_COMMANDS = {
    'new': (_handle_new_command, False, "发起新会话", [
        ("/new", "收到卡片，完善会话信息（指定工作目录，填写提示词等）后发起新会话"),
        ("/new prompt", "- 回复已有会话消息时 - 继承工作目录发起新会话\n- 已配置 `DEFAULT_CHAT_DIR` - 从默认目录发起新会话\n- 未配置 `DEFAULT_CHAT_DIR` - 收到卡片完善会话信息"),
        ("/new --dir=/path prompt", "指定工作目录发起新会话"),
        ("/new --cmd=0 prompt", "指定 Command 发起新会话（需要提前配置 `CLAUDE_COMMAND` 或 `CODEX_COMMAND`）"),
    ]),
    'reply': (_handle_reply_command, False, "回复消息时继续会话", [
        ("/reply --cmd=0 prompt", "指定 Command 继续会话（需要提前配置 `CLAUDE_COMMAND` 或 `CODEX_COMMAND`）"),
    ]),
    'mute': (_handle_mute_command, False, "静音会话或目录", [
        ("/mute", "静音当前会话"),
        ("/mute <session_id>", "静音指定会话，需要指定完整的 session_id"),
        ("/mute /path", "静音指定目录，后续从终端发起的该目录的新会话将不再通知"),
        ("/mute /path/**", "递归静音目录及其所有子孙目录"),
        ("/mute list", "查看静音和加白规则列表"),
    ]),
    'unmute': (_handle_unmute_command, False, "解除静音 / 标记目录为不静音", [
        ("/unmute", "解除当前会话静音"),
        ("/unmute <session_id>", "解除指定会话静音，需要指定完整的 session_id"),
        ("/unmute /path", "解除目录静音，或标记为不静音"),
        ("/unmute /path/**", "解除目录递归静音，或标记目录及其所有子目录为不静音"),
    ]),
    'groups': (_handle_groups_command, False, "【群聊模式】管理群聊会话", [
        ("/groups", "列出所有自动创建的群聊"),
        ("/groups dissolve all", "解散所有自动创建的群聊"),
        ("/groups dissolve idle 7", "解散空闲超过 N 天未活跃的群聊（示例：7 天）"),
        ("/groups dissolve 1 2", "按序号解散群聊，支持批量指定"),
        ("/groups dissolve /path", "解散指定目录的群聊（精准匹配）"),
        ("/groups dissolve /path/**", "解散指定目录及子目录的群聊"),
    ]),
    'attach': (_handle_attach_command, False, "【群聊模式】绑定 session 到当前群聊", [
        ("/attach <session_id>", "`<session_id>` 可以使用前缀（至少 8 个字符）"),
    ]),
    'clear': (_handle_clear_command, False, "【群聊模式】重置当前群聊会话", [
        ("/clear", "解绑会话，下次发消息自动创建新会话"),
    ]),
    'stop': (_handle_stop_command, False, "停止当前执行中的 Agent 任务", [
        ("/stop", "停止当前正在执行的 Agent 任务并清空排队指令"),
    ]),
    'copy': (_handle_copy_command, False, "复制会话最后答复", [
        ("/copy", "将当前会话的最后一条答复以 markdown 代码块发送，便于复制原文"),
    ]),
    'notify': (_handle_notify_command, False, "管理通知配置", [
        ("/notify status", "查看当前通知配置"),
        ("/notify at off", "关闭通知 @"),
        ("/notify at self", "恢复默认通知 @（@ 自己）"),
        ("/notify at all", "通知 @ 所有人"),
        ("/notify at <user_id>", "通知 @ 指定用户"),
        ("/notify at HH:MM-HH:MM", "设置通知 @ 时段（仅在时段内 @）"),
        ("/notify at always", "清除通知时段限制"),
        ("/notify <prompt|permission|stop> on|off", "开关对应的事件通知"),
        ("/notify permission delay <秒>", "设置权限通知延迟秒数"),
        ("/notify permission delay default", "恢复默认权限通知延迟"),
        ("/notify template <名称>", "切换通知模板档位（simple/full 或自定义名）"),
        ("/notify template default", "恢复默认模板"),
    ]),
    'users': (_handle_users_command, True, "查看已注册用户和在线状态", [
        ("/users", "列出用户及在线状态"),
    ]),
    'help': (_handle_help_command, False, "查看指令帮助", [
        ("/help", "显示本帮助卡片"),
    ]),
}

# =============================================================================
# Agent 斜杠命令 help 组装（收集/冲突过滤/路由判定均经 services/command_core）
# =============================================================================

_slash_help_cache = None


def _slash_commands_as_help_dict():
    """获取斜杠命令的 help 卡片字典（含 Agent 归属标注）

    路由判定直接用 command_core.get_agent_slash_commands（核心自带
    缓存）；本函数只做 help 卡片格式组装（飞书展示需求），模块级缓存
    一次构建。

    Returns:
        与 _COMMANDS 相同格式的字典：{name: (None, False, brief, examples)}
    """
    global _slash_help_cache
    if _slash_help_cache is None:
        commands, cmd_agents = get_agent_slash_commands(_COMMANDS)

        help_dict = {}
        for name, info in commands.items():
            agents_label = ' / '.join(cmd_agents[name])
            brief = f"{info.brief}（{agents_label}）"
            help_dict[name] = (None, False, brief, info.examples)

        _slash_help_cache = help_dict
    return _slash_help_cache
