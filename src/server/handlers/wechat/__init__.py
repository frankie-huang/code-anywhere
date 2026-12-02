"""微信网关侧 handler（/gw/wechat/* 端点与事件入口）

gateway.py — 网关出站端点：/gw/wechat/send 文本发送（逐片锚点落盘）、
             /gw/wechat/typing 进度指示（callback 侧代发宿主）
event.py  — Long-Poll 入站事件分发（DECISION→决策转发 / MESSAGE→续聊；
             ask_question 锚点下的回复转问卷答案）
answer.py — 问卷答案解析与提交（引用 ask_question 通知按编号协议回填）
command.py — 斜杠命令薄壳（解析/继承/编排在 services/command_core，
             三级定位与 /new /reply 转发在本模块）
registration.py — 注册完成编排（裁决成功后的完成链：HTTP / WS 两形态）
"""

from handlers.wechat.event import handle_event
from handlers.wechat.gateway import handle_send_message, handle_typing

# __all__ 同时让 pyflakes 知道这些 re-export 是有意为之
__all__ = ['handle_event', 'handle_send_message', 'handle_typing']
