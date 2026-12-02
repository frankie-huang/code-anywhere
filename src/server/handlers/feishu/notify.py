"""
Feishu Notify - /notify 命令壳

子命令解析、转发与结果文案在 services/command_core（parse_notify_args /
exec_notify，@ 配置与 delay 全量支持）；本模块保留飞书形态：用法提示
文案（含 @ 子命令说明）。
"""

import logging
from typing import Dict

from platforms.models import IMEvent
from utils.concurrency import run_in_background
from services.command_core import exec_notify, parse_notify_args

from .message import _feishu_replier, _send_notice_message

logger = logging.getLogger(__name__)

_NOTIFY_USAGE = (
    "用法：\n"
    "- `/notify status` — 查看当前配置\n"
    "- `/notify at self|all|off|<user_id>` — 设置 @ 对象\n"
    "- `/notify at HH:MM-HH:MM` — 设置 @ 时段\n"
    "- `/notify at always` — 清除时段限制\n"
    "- `/notify <prompt|permission|stop> on|off` — 开关对应的事件通知\n"
    "- `/notify permission delay <秒>` — 设置权限通知延迟\n"
    "- `/notify permission delay default` — 恢复默认权限通知延迟\n"
    "- `/notify template <名称>` — 切换通知模板档位（如 simple/full，或自定义——在模板目录建同名子目录即可）\n"
    "- `/notify template default` — 恢复默认模板"
)


def _handle_notify_command(event: IMEvent, args: str, binding: Dict) -> None:
    """处理 /notify 命令：管理通知相关运行时配置。"""
    chat_id = event.chat_id
    message_id = event.message_id

    if not binding:
        return

    try:
        parsed = parse_notify_args(args)
    except ValueError:
        run_in_background(
            _send_notice_message, (chat_id, _NOTIFY_USAGE, message_id))
        return

    exec_notify(binding, parsed, _feishu_replier(chat_id, message_id))
