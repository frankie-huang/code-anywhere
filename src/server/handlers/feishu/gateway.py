"""飞书网关出站端点（callback 侧经网关代发的宿主端点）

与 handlers/wechat/gateway.py 对位：
    - /gw/feishu/send 消息发送（handle_send_message）：Shell 通知与 callback
      回执共用的宿主，card / text / markdown / post 分流，处理 reply_to、
      话题跟随时序、卡片失败降级文本
    - /gw/feishu/add-typing、/gw/feishu/remove-typing 进度指示
      （handle_add_typing / handle_remove_typing）：「处理中」表情回应的打标与撤销
"""

import json
import logging
from typing import Any, Dict, Tuple

from platforms import get_im_adapter

from .utils import (
    _should_reply_in_thread,
    _get_last_message_id_from_callback,
    _set_last_message_id_to_callback,
)
from .card_action import _extract_request_id_from_card

logger = logging.getLogger(__name__)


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
