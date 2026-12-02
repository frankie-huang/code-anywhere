"""
群聊管理与网关侧接口

包含：
    - handle_card_action_register: 注册卡片回调处理
    - create_group_chat_and_record: 创建群聊并记录
    - handle_create_group: HTTP 创建群聊端点
    - handle_send_message: HTTP 发送消息端点
    - handle_add_typing / handle_remove_typing: HTTP 标记与撤销
      「处理中」端点
    - _send_groups_card: 群聊列表卡片
"""

import json
import logging
import os
import time
from typing import Any, Dict, List, Tuple

from platforms import get_im_adapter
from platforms.base import GroupCapable

from .utils import (
    TOAST_ERROR,
    _should_reply_in_thread,
    _get_last_message_id_from_callback,
    _set_last_message_id_to_callback,
)
from .message import (
    _send_notice_message,
)
from .card_action import (
    _extract_request_id_from_card,
)

logger = logging.getLogger(__name__)


def handle_card_action_register(value: dict) -> Tuple[bool, dict]:
    """处理注册授权卡片的按钮回调

    Args:
        value: 按钮的 value 数据
            - action: approve_register/deny_register/unbind_register
            - mode: "ws" 表示 WebSocket 模式，否则为 HTTP 模式
            - callback_url: Callback 后端 URL（HTTP 模式）
            - owner_id: 飞书用户 ID
            - request_ip: 注册来源 IP（仅 approve_register 需要）
            - request_id: 注册请求 ID（WS 模式需要）
            - session_mode: 会话模式 message/thread/group（仅 approve_register 需要）
            - default_agent: 默认 agent 类型（仅 approve_register 需要）
            - claude_commands: 可用的 Claude 命令列表（仅 approve_register 需要）
            - codex_commands: 可用的 Codex 命令列表（仅 approve_register 需要）
            - default_chat_dir: 默认聊天目录（仅 approve_register 需要）
            - default_chat_follow_thread: 默认聊天目录是否跟随全局话题模式（仅 approve_register 需要）
            - group_name_prefix: 群聊名称前缀（仅 approve_register 需要）
            - group_dissolve_days: 群聊自动解散天数（仅 approve_register 需要）
            - group_prefix_chat_id: 群聊 prompt 前缀是否含群 ID（仅 approve_register 需要）
            - group_allow_cowork: 群聊协作者模式（仅 approve_register 需要）

    Returns:
        (handled, response) - response 包含 toast 和可选的 card 更新
    """
    from handlers.register import extract_binding_params
    from .authorization import (handle_authorization_decision, handle_register_unbind,
                                handle_ws_authorization_approved, handle_ws_authorization_denied,
                                handle_ws_register_unbind)

    action = value.get('action', '')
    mode = value.get('mode', 'http')  # 默认 HTTP 模式
    callback_url = value.get('callback_url', '')
    owner_id = value.get('owner_id', '')
    request_ip = value.get('request_ip', '')
    request_id = value.get('request_id', '')
    binding_params = extract_binding_params(value)

    # WebSocket 模式
    if mode == 'ws':
        if action == 'approve_register':
            logger.info("[feishu] WS registration approved: owner_id=%s", owner_id)
            return True, handle_ws_authorization_approved(
                owner_id, request_ip, request_id,
                binding_params=binding_params
            )
        elif action == 'deny_register':
            logger.info("[feishu] WS registration denied: owner_id=%s, request_id=%s", owner_id, request_id)
            return True, handle_ws_authorization_denied(owner_id, request_id)
        elif action == 'unbind_register':
            logger.info("[feishu] WS registration unbound: owner_id=%s", owner_id)
            return True, handle_ws_register_unbind(owner_id)
        else:
            logger.warning("[feishu] Unknown WS register action: %s", action)
            return True, {
                'toast': {
                    'type': TOAST_ERROR,
                    'content': '未知的操作'
                }
            }

    # HTTP 模式
    if action == 'approve_register':
        logger.info("[feishu] Registration approved: owner_id=%s, callback_url=%s, session_mode=%s", owner_id, callback_url, binding_params.get('session_mode'))
        return True, handle_authorization_decision(
            callback_url, owner_id, request_ip, approved=True,
            binding_params=binding_params
        )
    elif action == 'deny_register':
        logger.info("[feishu] Registration denied: owner_id=%s", owner_id)
        return True, handle_authorization_decision(
            callback_url, owner_id, request_ip, approved=False
        )
    elif action == 'unbind_register':
        logger.info("[feishu] Registration unbound: owner_id=%s, callback_url=%s", owner_id, callback_url)
        return True, handle_register_unbind(callback_url, owner_id)
    else:
        logger.warning("[feishu] Unknown register action: %s", action)
        return True, {
            'toast': {
                'type': TOAST_ERROR,
                'content': '未知的操作'
            }
        }


def create_group_chat_and_record(owner_id: str, session_id: str, project_dir: str,
                                 group_name_prefix: str) -> Tuple[bool, str]:
    """创建飞书群聊并完成网关侧所有数据登记（群聊创建唯一入口）

    所有创建路径都应走此函数，原子完成：
        - 幂等检查：GroupSessionStore 已有该 session_id 的群则直接返回
        - GroupChatStore.allocate 分配 seq（用于构造群名）
        - 调飞书 API 建群（name = prefix - #seq - dir_name - YYYYMMDD）
        - GroupChatStore.bind 将 chat_id 绑定到 seq
        - 若提供 session_id/project_dir，同步写 GroupSessionStore（chat → session 路由）

    调用方:
    - handle_create_group()：唯一入口（HTTP 代发与 adapter 的
      call_gateway 单机直调均汇入此处）

    Args:
        owner_id: 归属 owner（飞书用户 ID），用于后续解散权限校验
        session_id: 关联的 session ID（可选）；提供则写 GroupSessionStore
        project_dir: session 工作目录（写 GroupSessionStore 时一并存）
        group_name_prefix: 群名前缀；空串视为无前缀（不再兜底默认值，由调用方决定）

    Returns:
        (success, chat_id_or_error)
    """
    from stores.group_chat_store import GroupChatStore
    from stores.group_session_store import GroupSessionStore

    # owner_id 是后续 allocate seq、写 GroupSessionStore、解散归属校验的必需上下文，
    # 缺失则群只能在飞书端裸存、gateway 完全无记录，必须显式拒绝
    if not owner_id:
        return False, 'Missing owner_id'

    group_store = GroupChatStore.get_instance()
    gs_store = GroupSessionStore.get_instance()
    if not group_store or not gs_store:
        return False, 'Store not initialized'

    # 幂等：如果当前 owner 下 GroupSessionStore 已有该 session_id 的群，直接返回
    if session_id:
        existing_chat_id = gs_store.find_by_session(owner_id, session_id)
        if existing_chat_id:
            logger.info("[create-group] Idempotent return: owner=%s session=%s -> chat=%s",
                        owner_id, session_id, existing_chat_id)
            return True, existing_chat_id

    # GroupCapable 守卫对齐 main.py 调 group_maintenance 前的判定惯例（非群
    # 平台走不到本端点，守卫只为显式化隐含前提）
    adapter = get_im_adapter()
    if not isinstance(adapter, GroupCapable):
        return False, 'platform does not support group chats'
    if not adapter.service_ready():
        return False, 'Feishu API service not enabled'

    # 先分配 seq，再构造群名（建群失败则 seq 跳号，可接受）
    seq = group_store.allocate(owner_id)
    if not seq:
        return False, 'Failed to allocate seq for group chat'

    dir_name = os.path.basename(project_dir) if project_dir else ''
    if len(dir_name) > 30:
        dir_name = dir_name[:29] + '\u2026'
    date_str = time.strftime('%Y%m%d')
    parts = []
    if group_name_prefix:
        parts.append(group_name_prefix)
    parts.append(f'#{seq}')
    if dir_name:
        parts.append(dir_name)
    parts.append(date_str)
    name = ' - '.join(parts)

    ok, result = adapter.create_group(name, owner_id)
    if not ok:
        return False, result

    chat_id = result
    if not group_store.bind(owner_id, seq, chat_id):
        logger.error("[create-group] bind failed: owner=%s seq=%d chat=%s, "
                     "group created on Feishu but not tracked locally",
                     owner_id, seq, chat_id)

    # 同步写 chat → session 路由（如果调用方提供了 session_id）
    if session_id:
        gs_store.save(owner_id, chat_id, session_id, project_dir=project_dir)

    return True, chat_id


def handle_create_group(binding: Dict[str, Any], data: dict) -> Tuple[bool, dict]:
    """处理 /gw/feishu/create-group 请求，创建飞书群聊

    群名由 gateway 根据 binding 中的 group_name_prefix 与请求中的 project_dir
    统一构造，请求方无需也无法自定义。

    Args:
        binding: 绑定信息（由调用方鉴权后传入，包含 owner_id）
        data: 请求 JSON 数据（session_id、project_dir）

    Returns:
        (handled, response)
    """
    owner_id = binding.get('_owner_id', '')
    session_id = data.get('session_id', '')
    project_dir = data.get('project_dir', '')
    group_name_prefix = binding.get('group_name_prefix', '')

    ok, result = create_group_chat_and_record(
        owner_id, session_id, project_dir, group_name_prefix)
    if ok:
        return True, {'success': True, 'chat_id': result}
    else:
        return True, {'success': False, 'error': result}


def handle_send_message(binding: Dict[str, Any], data: dict) -> Tuple[bool, dict]:
    """处理 /gw/feishu/send 请求，通过 OpenAPI 发送消息

    Args:
        binding: 绑定信息（由调用方鉴权后传入）
        data: 请求 JSON 数据
            - owner_id: 飞书用户 ID（必需，作为接收者或备用）
            - msg_type: 消息类型 card/text/markdown/post（必需；card 亦接受
                别名 interactive——兼容词表统一前的 Shell 层）
            - content: 消息内容（必需）
                - card: 卡片 dict
                - text: 文本内容
                - markdown: markdown 原文（构卡在 adapter）
                - post: 富文本结构
            - chat_id: 群聊 ID（可选，优先使用）
            - receive_id_type: 接收者类型（可选，默认自动检测）
            - session_id: 会话 ID（可选，用于继续会话）
            - project_dir: 项目工作目录（可选，用于继续会话）
            - reply_to_message_id: 要回复的消息 ID（可选，使用 reply API）
            - add_typing: 发送成功后是否添加 Typing 表情（可选，默认 false）

    Returns:
        (handled, response): handled 始终为 True，response 包含结果

    Note:
        receive_id 优先级：chat_id 参数 > owner_id
        当提供 reply_to_message_id 时，使用 reply API 发送消息到话题流
    """
    msg_type = data.get('msg_type')
    content = data.get('content')
    owner_id = data.get('owner_id', '')
    chat_id = data.get('chat_id', '')

    # 提取 session 相关参数
    session_id = data.get('session_id', '')
    project_dir = data.get('project_dir', '')
    reply_to_message_id = data.get('reply_to_message_id', '') or ''
    add_typing = data.get('add_typing', False)

    if not msg_type:
        logger.warning("[feishu] /gw/feishu/send: missing msg_type")
        return True, {'success': False, 'error': 'Missing msg_type'}

    if not owner_id:
        logger.warning("[feishu] /gw/feishu/send: missing owner_id")
        return True, {'success': False, 'error': 'Missing owner_id'}

    # 确定 receive_id 和 receive_id_type：chat_id > owner_id；
    # owner_id 的类型未显式指定时留空，由平台 API 层按 ID 前缀自动检测
    if chat_id:
        receive_id = chat_id
        receive_id_type = 'chat_id'
    else:
        receive_id = owner_id
        receive_id_type = data.get('receive_id_type', '')

    adapter = get_im_adapter()
    # 服务不可用时各分支必失败：早退，免去「卡片失败降级文本」的无效重试
    if not adapter.service_ready():
        logger.warning("[feishu] /gw/feishu/send: service not enabled")
        return True, {'success': False, 'error': 'Feishu API service not enabled'}

    reply_in_thread = _should_reply_in_thread(binding, project_dir)

    # reply_to 归属校验：嵌套 agent（如在 Claude 会话里跑 codex exec）继承父进程
    # 的 CODE_ANYWHERE_MESSAGE_ID，reply_to 指向父会话消息，而 reply API 按
    # message_id 定位落点，直接发送会串群。反查归属 session 与本次请求不一致
    # 即判定继承脏值，改用 callback 侧 last_message_id 作为锚点（与终端发起的
    # Shell fallback 同源），保持链式回复；查不到则置空兜底普通发送。归属
    # 查不到映射时不拦，维持 reply 失败降级的既有兼容行为
    if reply_to_message_id and session_id:
        from stores.message_session_store import MessageSessionStore
        msg_store = MessageSessionStore.get_instance()
        if msg_store:
            owner_session = msg_store.get(reply_to_message_id) or {}
            owner_session_id = owner_session.get('session_id', '')
            if owner_session_id and owner_session_id != session_id:
                fallback_id = _get_last_message_id_from_callback(binding, session_id)
                logger.warning(
                    "[feishu] /gw/feishu/send: reply_to %s belongs to session %s, "
                    "not %s (inherited from parent process?), fallback to %s",
                    reply_to_message_id, owner_session_id, session_id,
                    fallback_id or '<none, drop reply_to>')
                reply_to_message_id = fallback_id

    # 尝试清除 reply_to 消息上的 Typing 表情（新建/继续会话的 processing 阶段可能添加了该表情）
    # 多数场景下消息上并无此表情，底层 remove_reaction 查询到空列表后会直接返回，无副作用
    if reply_to_message_id:
        adapter.remove_typing(message_id=reply_to_message_id)

    success = False
    result = ''   # 失败时为错误串，成功时为分片 id 列表（base 契约）

    if msg_type in ('card', 'interactive'):
        # interactive 是飞书 API 的 msg_type 名；本仓 Shell 已改发 card，
        # 别名只兜分离部署下尚未升级 callback 端的旧 feishu.sh（单机两端
        # 同一份 checkout，不存在此组合）——callback 端全部升级后可删
        # content 直接是 card 对象
        if not content:
            logger.warning("[feishu] /gw/feishu/send: missing card content")
            return True, {'success': False, 'error': 'Missing card content'}
        if not isinstance(content, dict):
            return True, {'success': False, 'error': 'card content must be dict'}

        success, result = adapter.send_message(
            'card', content, receive_id, reply_to_message_id,
            receive_id_type=receive_id_type, in_thread=reply_in_thread)

        # 仅在卡片实际发送成功后缓存，避免降级为文本消息时误缓存卡片
        # Best-effort 预筛选：通过字符串匹配快速跳过不含回调按钮的通知类卡片
        # 可能误匹配文本中恰好包含 "request_id" 的卡片，但只会多缓存，不影响正确性
        if success:
            # 发送时 adapter 已序列化过；缓存需要串形态，此处再 dump 一次，有意为之
            card_json = json.dumps(content, ensure_ascii=False)
            if '"request_id"' in card_json:
                cached_request_id = _extract_request_id_from_card(content)
                if cached_request_id:
                    from services.card_cache import CardCache
                    cache = CardCache.get_instance()
                    if cache:
                        cache.set(cached_request_id, card_json)
                        logger.debug("[feishu] Cached card for request_id=%s",
                                     cached_request_id)
        else:
            # 卡片发送失败，降级发送文本错误提示
            error_msg = result
            logger.warning(f"[feishu] /gw/feishu/send: send_card failed: {error_msg}, fallback to text")
            fallback_text = f"\u26a0\ufe0f 卡片消息发送失败: {error_msg}"
            success, result = adapter.send_message(
                'text', fallback_text, receive_id, reply_to_message_id,
                receive_id_type=receive_id_type, in_thread=reply_in_thread)

    elif msg_type == 'text':
        text = content if isinstance(content, str) else (
            content.get('text', '') if isinstance(content, dict) else '')
        if not text:
            logger.warning("[feishu] /gw/feishu/send: missing text content")
            return True, {'success': False, 'error': 'Missing text content'}

        success, result = adapter.send_message(
            'text', text, receive_id, reply_to_message_id,
            receive_id_type=receive_id_type, in_thread=reply_in_thread)

    elif msg_type == 'markdown':
        # markdown 文本：构卡下沉在 adapter.send_message 的 markdown 分支
        if not content or not isinstance(content, str):
            logger.warning("[feishu] /gw/feishu/send: missing markdown content")
            return True, {'success': False, 'error': 'Missing markdown content'}

        success, result = adapter.send_message(
            'markdown', content, receive_id, reply_to_message_id,
            receive_id_type=receive_id_type, in_thread=reply_in_thread)

    elif msg_type == 'post':
        # 富文本消息：content 应为 {"zh_cn": {"title": "...", "content": [[...]]}}
        if not content or not isinstance(content, dict):
            logger.warning("[feishu] /gw/feishu/send: missing post content")
            return True, {'success': False, 'error': 'Missing post content'}

        success, result = adapter.send_message(
            'post', content, receive_id, reply_to_message_id,
            receive_id_type=receive_id_type, in_thread=reply_in_thread)

    else:
        logger.warning(f"[feishu] /gw/feishu/send: unsupported msg_type: {msg_type}")
        return True, {'success': False, 'error': f'Unsupported msg_type: {msg_type}'}

    if not success:
        logger.error(f"[feishu] /gw/feishu/send: failed, error={result}")
        return True, {'success': False, 'error': result}

    sent_message_id = result[-1]   # 取末片为代表

    logger.info(f"[feishu] /gw/feishu/send: message sent to {receive_id} ({receive_id_type or 'auto'}), "
                f"id={sent_message_id}, reply_to={reply_to_message_id}")

    # 按需添加 Typing 表情（调用方通过 add_typing=true 指定）
    if add_typing and sent_message_id:
        adapter.add_typing(message_id=sent_message_id)

    # 保存到本地 MessageSessionStore（飞书网关维护）
    if sent_message_id and session_id and project_dir:
        from stores.message_session_store import MessageSessionStore
        msg_store = MessageSessionStore.get_instance()
        if msg_store:
            msg_store.save(sent_message_id, session_id, project_dir)

    # 出站到群聊时刷新该群在 owner 名下的活跃时间（终端对话触发的 hook
    # 通知也发到群，同样算活跃）
    if receive_id_type == 'chat_id':
        from stores.group_session_store import GroupSessionStore
        gs_store = GroupSessionStore.get_instance()
        if gs_store:
            gs_store.touch(owner_id, receive_id)

    # 通过 Callback 后端设置 last_message_id
    if sent_message_id and session_id and project_dir and binding:
        if binding.get('callback_url') and binding.get('auth_token'):
            _set_last_message_id_to_callback(binding, session_id, sent_message_id)

    return True, {'success': True, 'message_id': sent_message_id}


def handle_remove_typing(binding: Dict[str, Any], data: dict) -> Tuple[bool, dict]:
    """处理 /gw/feishu/remove-typing 请求，撤销消息上的「处理中」标记

    Args:
        binding: 绑定信息（由调用方鉴权后传入）
        data: 请求 JSON 数据
            - message_id: 消息 ID（必需）

    Returns:
        (handled, response): handled 始终为 True，response 包含结果
    """
    message_id = data.get('message_id', '') or ''
    if not message_id:
        return True, {'success': False, 'error': 'Missing message_id'}
    ok, err = get_im_adapter().remove_typing(message_id=message_id)
    if not ok:
        return True, {'success': False, 'error': err}
    return True, {'success': True}


def handle_add_typing(binding: Dict[str, Any], data: dict) -> Tuple[bool, dict]:
    """处理 /gw/feishu/add-typing 请求，给消息标记「处理中」

    Args:
        binding: 绑定信息（由调用方鉴权后传入）
        data: 请求 JSON 数据
            - message_id: 消息 ID（必需）

    Returns:
        (handled, response): handled 始终为 True，response 包含结果
    """
    message_id = data.get('message_id', '') or ''
    if not message_id:
        return True, {'success': False, 'error': 'Missing message_id'}
    ok, err = get_im_adapter().add_typing(message_id=message_id)
    if not ok:
        return True, {'success': False, 'error': err}
    return True, {'success': True}


def _send_groups_card(binding: Dict[str, Any], chat_id: str, message_id: str) -> None:
    """构建并发送群聊列表卡片（数据全来自 gateway 本地 store，零 RPC）"""
    from stores.group_chat_store import GroupChatStore
    from stores.group_session_store import GroupSessionStore

    owner_id = binding.get('_owner_id', '')
    group_store = GroupChatStore.get_instance()
    gs_store = GroupSessionStore.get_instance()

    if not group_store or not gs_store:
        _send_notice_message(chat_id, "存储服务未就绪，请稍后重试", message_id)
        return

    owner_chats = group_store.get_chats_by_owner(owner_id) if owner_id else []
    if not owner_chats:
        _send_notice_message(chat_id, "当前没有活跃的群聊会话", message_id)
        return

    # 聚合：group_chat_store（seq + chat_id + created_at）+ group_session_store（project_dir + last_active_at）
    now = int(time.time())
    gs_data = gs_store.get_by_owner(owner_id)

    def _format_ago(seconds: int) -> str:
        if seconds < 60:
            return "刚刚"
        if seconds < 3600:
            return f"{seconds // 60} 分钟前"
        if seconds < 86400:
            return f"{seconds // 3600} 小时前"
        return f"{seconds // 86400} 天前"

    entries = []
    for item in owner_chats:
        cid = item['chat_id']
        seq = item['seq']
        created_at = item.get('created_at', 0)
        gs_item = gs_data.get(cid) or {}
        session_id = gs_item.get('session_id', '')
        project_dir = gs_item.get('project_dir', '')
        last_active_at = gs_item.get('last_active_at', created_at)
        entries.append({
            'chat_id': cid,
            'seq': seq,
            'session_id': session_id,
            'project_dir': project_dir,
            'last_active_at': last_active_at,
        })
    # 按目录分组，每组内按 last_active_at 降序
    groups: Dict[str, List[dict]] = {}  # project_dir → [entry, ...]
    for e in entries:
        groups.setdefault(e['project_dir'], []).append(e)
    # 每组取最近活跃时间，组间按此降序
    # 空目录（未关联目录）始终排最后，其余按最近活跃时间降序
    sorted_dirs = sorted(groups.keys(),
                         key=lambda d: (d != '', max(x['last_active_at'] for x in groups[d])),
                         reverse=True)
    for group in groups.values():
        group.sort(key=lambda x: x['last_active_at'], reverse=True)

    # 用 markdown 生成完整列表，避免 column_set 元素过多超限
    md_parts = ["> **解散群聊：**",
                "> `/groups dissolve all`",
                "> `/groups dissolve idle <天数>`",
                "> `/groups dissolve <序号1> <序号2> ...`",
                "> `/groups dissolve /path`  或  `/groups dissolve /path/**`",
                ""]
    for d in sorted_dirs:
        dir_label = d if d else '(未关联目录)'
        md_parts.append("---")
        md_parts.append(f"\U0001F4C1 **{dir_label}**")
        for e in groups[d]:
            sid = e['session_id'] or '-'
            ago = _format_ago(now - e['last_active_at']) if e['last_active_at'] else ''
            link = f"https://applink.feishu.cn/client/chat/open?openChatId={e['chat_id']}"
            md_parts.append(f"- **{e['seq']}**  `{sid}`  {ago}  [进入群聊]({link})")

    card = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"由服务创建的群聊（共 {len(entries)} 个）"},
            "template": "blue"
        },
        "body": {
            "direction": "vertical",
            "elements": [{
                "tag": "markdown",
                "content": '\n'.join(md_parts)
            }]
        }
    }

    success, _ = get_im_adapter().send_message(
        'card', card, chat_id, message_id)

    if not success:
        logger.warning("[feishu] Failed to send groups list card, fallback to notice")
        _send_notice_message(chat_id, '\n'.join(md_parts), message_id)

