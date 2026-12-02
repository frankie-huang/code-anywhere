"""
Mute / Unmute - /mute /unmute 命令壳 + 静音列表卡片

分流与动作在 services/command_core（exec_mute / exec_unmute），本模块
只保留飞书形态差异：/mute list 渲染为卡片（取数与核心同源
SessionFacade.list_muted）。无参命令定位当前会话（resolve_quoted_session），
有参数（目录 / session-id）直达操作、不做定位——与拆分前行为一致。
"""

import logging
from datetime import datetime
from typing import Any, Dict, List

from platforms import get_im_adapter
from platforms.models import IMEvent
from utils.concurrency import run_in_background
from services.command_core import (
    MUTE_DIR_STATUS_LABELS, exec_mute, exec_unmute, resolve_quoted_session)
from services.session_facade import SessionFacade

from .message import _feishu_replier, _send_notice_message

logger = logging.getLogger(__name__)


def _handle_mute_command(event: IMEvent, args: str, binding: dict) -> None:
    """处理 /mute 命令：静音会话、目录或查看静音列表

    用法：
        /mute                — 静音当前会话
        /mute <session_id>   — 静音指定会话，需要指定完整的 session_id
        /mute /path          — 静音指定目录（以 / 开头的参数视为目录）
        /mute /path/**       — 递归静音指定目录及其所有子孙目录
        /mute list           — 查看所有静音和加白规则
    """
    chat_id = event.chat_id
    message_id = event.message_id

    if not binding:
        return

    trimmed = args.strip()

    # /mute list 渲染归壳：飞书为卡片（微信 markdown 列表在其壳内）
    if trimmed == 'list':
        run_in_background(_send_mute_list_card, (binding, chat_id, message_id))
        return

    reply = _feishu_replier(chat_id, message_id)
    if trimmed:
        # 目录 / session-id 直达：不做当前会话定位（定位失败不应拦截直达操作）
        exec_mute(binding, args, '', reply)
        return

    session_id = resolve_quoted_session(binding, event, reply)
    if session_id:
        exec_mute(binding, args, session_id, reply)


def _handle_unmute_command(event: IMEvent, args: str, binding: dict) -> None:
    """处理 /unmute 命令：解除静音 / 标记目录为不静音

    用法：
        /unmute                — 解除当前会话静音
        /unmute <session_id>   — 解除指定会话静音，需要指定完整的 session_id
        /unmute /path          — 解除目录静音，或标记为不静音
        /unmute /path/**       — 解除目录递归静音，或标记目录及其所有子目录为不静音
    """
    if not binding:
        return

    trimmed = args.strip()
    reply = _feishu_replier(event.chat_id, event.message_id)
    if trimmed:
        exec_unmute(binding, args, '', reply)
        return

    session_id = resolve_quoted_session(binding, event, reply)
    if session_id:
        exec_unmute(binding, args, session_id, reply)


def _send_mute_list_card(binding: Dict[str, Any], chat_id: str,
                         reply_to: str) -> None:
    """构建并发送静音列表卡片（后台线程调用）"""
    result = SessionFacade.list_muted(binding)
    if result is None:
        _send_notice_message(chat_id, "查询静音列表失败，请查看日志。", reply_to)
        return

    sessions = result.get('sessions', [])
    dirs = result.get('dirs', [])
    if not sessions and not dirs:
        _send_notice_message(chat_id, "当前没有任何静音和加白规则。", reply_to)
        return

    # 构建卡片元素列表，目录块和会话块用 column_set 背景色区分
    elements = [{"tag": "markdown", "content": (
        "> **目录：**`/mute /path`  `/unmute /path`  加 `/**` 含子目录\n"
        "> **会话：**`/mute` `/unmute`（在会话内），后接 session_id 可指定会话"
    )}]
    if dirs:
        dir_parts = [f"**目录规则 ({len(dirs)})**", ""]
        for d in dirs:
            ts = max(d.get('muted_at', 0), d.get('unmuted_at', 0), d.get('recursive_at', 0))
            date_str = datetime.fromtimestamp(ts).strftime('%Y-%m-%d') if ts else ''
            label = MUTE_DIR_STATUS_LABELS.get(d.get('status', ''), d.get('status', ''))
            dir_parts.append(f"- `{d['project_dir']}`  [{label}]  {date_str}")
        elements.append({
            "tag": "column_set",
            "background_style": "grey",
            "columns": [{
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "padding": "8px",
                "elements": [{"tag": "markdown", "content": '\n'.join(dir_parts)}]
            }]
        })
    if sessions:
        session_parts = [f"**已静音的会话 ({len(sessions)})**", ""]
        # 按目录分组，最近静音的目录排前面
        session_groups: Dict[str, List[dict]] = {}  # project_dir → [session, ...]
        for s in sessions:
            session_groups.setdefault(s.get('project_dir', ''), []).append(s)
        sorted_dirs = sorted(session_groups.keys(),
                             key=lambda d: max(x.get('muted_at', 0) for x in session_groups[d]),
                             reverse=True)
        for d in sorted_dirs:
            dir_label = d if d else '(未关联目录)'
            session_parts.append(f"\U0001F4C1 **{dir_label}**")
            for s in session_groups[d]:
                muted_date = datetime.fromtimestamp(s.get('muted_at', 0)).strftime('%Y-%m-%d')
                session_parts.append(f"- `{s['session_id']}`  {muted_date}")
            session_parts.append("---")
        elements.append({
            "tag": "column_set",
            "background_style": "grey",
            "columns": [{
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "padding": "8px",
                "elements": [{"tag": "markdown", "content": '\n'.join(session_parts)}]
            }]
        })

    card = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": "静音和加白规则"},
            "template": "blue"
        },
        "body": {
            "direction": "vertical",
            "elements": elements
        }
    }

    adapter = get_im_adapter()
    if not adapter.service_ready():
        logger.error("[feishu] Failed to send mute list card: FeishuAPIService not available")
        return

    success, _ = adapter.send_message('card', card, chat_id, reply_to)

    if not success:
        logger.error("[feishu] Failed to send mute list card, fallback to notice")
        _send_notice_message(chat_id, "静音列表卡片发送失败，请使用 `/unmute` 命令操作", reply_to)
