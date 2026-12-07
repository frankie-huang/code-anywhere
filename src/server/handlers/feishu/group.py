"""
群聊管理与群成员数

包含：
    - create_group_chat_and_record: 创建群聊并记录
    - handle_create_group: HTTP 创建群聊端点
    - get_group_member_count / invalidate_group_member_cache /
      mark_member_event_subscribed: 群成员数缓存及其 TTL 策略（飞书应用
      订阅了成员变动事件则缓存一天、否则 60 秒，详见下方缓存定义处注释）
    - _send_groups_card: 群聊列表卡片
"""

import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from platforms import get_im_adapter
from platforms.base import GroupCapable
from utils.ttl_cache import TTLCache

from .message import (
    _send_notice_message,
)

logger = logging.getLogger(__name__)

# 群成员数缓存：用于多人群 @bot 过滤判断。TTL 按飞书应用是否订阅了
# 成员事件区分（见下方 _member_event_subscribed）：未订阅 60s，已订阅一天
_group_member_cache = TTLCache(ttl=60, max_size=1000, name='feishu_group_member')

# 应用已订阅成员事件时的条目 TTL（秒）
_MEMBER_EVENT_SUBSCRIBED_TTL = 86400

# 收到过成员事件即为 True：平台只在应用订阅时才推送，一次即可判定。
# 进群 / 退群 / 撤销三个事件必须都订——没订到的那种变动不会有事件来删
# 缓存，旧人数会留一整天。重启后到首次事件前按未订阅处理
_member_event_subscribed = False


def mark_member_event_subscribed() -> None:
    """标记飞书应用已订阅成员事件（任一成员事件到达时调用），后续缓存写入用长 TTL"""
    global _member_event_subscribed
    _member_event_subscribed = True


def get_group_member_count(chat_id: str) -> Optional[int]:
    """群成员数（不含 bot）；缓存未命中则查询并写入（TTL 见上方缓存注释）

    查询失败返回 None 且不缓存，交由调用方决定降级方向（消息过滤场景按
    多人群处理、要求 @bot）。原语抛异常也归为 None：消息路径要能走到
    降级分支，后台回填线程同样靠这里兜住（否则异常走 threading.excepthook
    不进项目日志）。
    """
    cached = _group_member_cache.get(chat_id)
    if cached is None:
        adapter = get_im_adapter()
        try:
            cached = adapter.chat_member_count(chat_id) if isinstance(adapter, GroupCapable) else None
        except Exception:
            logger.exception("[feishu] get_group_member_count(%s) failed", chat_id)
            return None
        if cached is None:
            return None
        ttl = _MEMBER_EVENT_SUBSCRIBED_TTL if _member_event_subscribed else None
        _group_member_cache.put(chat_id, cached, ttl=ttl)
        logger.debug("[feishu] Group %s member_count=%d", chat_id, cached)
    return cached


def invalidate_group_member_cache(chat_id: str) -> None:
    """成员变动后失效该群的成员数缓存（内存操作，可在事件 ACK 前同步调用）"""
    _group_member_cache.pop(chat_id, None)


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
