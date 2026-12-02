"""微信入站事件业务路由（DispatchCoordinator.on_message 的业务全链分支）

本模块只做业务路由（/bind 拦截与等待分流在协调器的编排单点；
完成编排在 handlers/wechat/registration，全流程地图见其头注）。

DECISION：引用 permission 锚点回复 y/n/a/s → 转发决策到 callback 的
/cb/decision（决策语义单点定义，D2）。

MESSAGE：ask_question 锚点 → 问卷答案解析提交（answer.py，D1：同文本
在不同锚点下语义不同）；其余按 D5c 分流——引用命中 → 续聊转发（引用
任一片锚点定位 session）；引用未命中 → 回执提示（不落默认会话）；
无引用 → 默认会话兜底。

网关侧不直接执行 callback 逻辑，经 forward_via_ws_or_http 转发（与飞书
forward 模式一致）。
"""

import logging
import uuid
from typing import Any, Dict, Optional

from handlers.outbound import add_typing, reply_text
from platforms.models import IMEvent, IMEventKind
from services.callback_client import forward_via_ws_or_http

logger = logging.getLogger(__name__)

# 决策动作 → 回执文案（用户在微信侧的即时反馈；expired 单独处理）
DECISION_ACK_TEXT = {
    'allow': '✅ 已允许',
    'always': '✅ 已始终允许（本项目后续同类请求不再询问）',
    'deny': '❌ 已拒绝',
    'interrupt': '⏹️ 已中断',
}


def handle_event(event: IMEvent) -> None:
    """事件分发入口（main.py 启动时经 adapter.set_message_handler 注册）

    签名为单参数 event：adapter 回调按 (event) 调用；本模块不持有
    adapter，出站经 handlers/outbound，管理员判定在 command.py 内取。
    """
    try:
        # 归属校验（D4c 的消费端）：事件来自该 owner 的 bot 轮询（event.
        # owner_id = 轮询客户端归属），但发消息的可能是任意加过 bot 好友
        # 的用户——非 owner 本人（如 owner B 向 A 的 bot 发消息）直接丢弃，
        # 否则会查到 B 的 binding、把 A 的锚点信息路由到 B 的 callback
        if event.sender_open_id != event.owner_id:
            logger.warning("[wechat] drop message from non-owner %s "
                           "(bot owner: %s)",
                           event.sender_open_id[:16], event.owner_id[:16])
            return

        binding = _get_binding(event.sender_open_id)
        if not binding:
            # binding 与正式流的生命周期不联动（binding 单侧清理/损坏
            # 不拆流），此刻是状态不一致——error 留痕排查，事件直接丢弃
            logger.error("[wechat] no binding for %s, drop event",
                         event.sender_open_id[:16])
            return

        # 斜杠命令与网关命令的入口判定（对齐飞书消息入口的 is_slash_cmd
        # 分流）：Agent 斜杠命令（如 /compact）不由网关处理，跳过锚点
        # 语义（问卷答案语境下也不能被当选项解析）直接走续聊；网关
        # 命令（/new /stop 等）优先于 kind/锚点语义分流；审批决策
        # （DECISION kind 的 y/n/a/s）不带 / 前缀，不受影响。
        from handlers.wechat.command import handle_command, is_agent_slash
        if is_agent_slash(event.text):
            _handle_message(event, binding)
            return
        if handle_command(event, binding):
            return

        if event.kind == IMEventKind.DECISION:
            _handle_permission_decision(event, binding)
        elif event.kind == IMEventKind.MESSAGE:
            if event.anchor_type == 'ask_question':
                # ask_question 锚点下的回复是问卷答案（D1：同文本在不同
                # 锚点下语义不同——此处 y 是选项而非 allow），不走续聊
                _handle_message_answer(event, binding)
            else:
                _handle_message(event, binding)
        else:
            logger.debug("[wechat] unhandled kind=%s", event.kind)
    except Exception:
        # 单条消息的异常不拖垮轮询线程（adapter 侧也有兜底，此处保证
        # 分发逻辑自身的错误也被记录上下文）
        logger.exception("[wechat] event dispatch failed")


def _get_binding(sender_id: str) -> Optional[Dict[str, Any]]:
    """从 BindingStore 查 sender（= owner 的 ilink_user_id）的 binding"""
    from stores.binding_store import BindingStore

    store = BindingStore.get_instance()
    if store and sender_id:
        return store.get(sender_id)
    return None


def _handle_permission_decision(event: IMEvent,
                                binding: Dict[str, Any]) -> None:
    """审批决策：转发 /cb/decision 并回执（对齐飞书 card_action.py 的
    _handle_permission_decision）"""
    action = str(event.action_value.get('action', ''))
    request_id = str(event.action_value.get('request_id', ''))

    resp = forward_via_ws_or_http(binding, '/cb/decision', {
        'action': action,
        'request_id': request_id,
    }, timeout=5)

    if resp is None:
        # 转发失败（WS 不可用 / HTTP 异常 / 超时）：请求未送达，不能说
        # 「已过期或已处理」误导用户放弃仍有效的审批（对齐飞书
        # card_action.py 的「回调服务不可达」文案）
        reply_text('⚠️ 回调服务不可达，请检查服务状态', event.sender_open_id)
        logger.warning("[wechat] decision %s for request %s not delivered",
                       action, request_id[:12])
        return

    if resp.get('success'):
        # 决策生效后 agent 即将工作，给「正在输入」提示（对齐飞书 typing）
        if action in ('allow', 'always'):
            add_typing(receive_id=event.sender_open_id)
        # 回执以决策端的实际结果为准（message 已含准确文案）：always 在
        # 缺 permission_suggestions 时会被决策端降级为本次允许，本地预制
        # 文案会宣称与实际不符的永久授权；本地表只做 message 缺失时的兜底
        extra = str(resp.get('message', ''))
        ack = DECISION_ACK_TEXT.get(action, f'已处理：{action}')
        reply_text(extra if extra else ack, event.sender_open_id)
        logger.info("[wechat] decision %s for request %s delivered",
                    action, request_id[:12])
    else:
        # /cb/decision 的失败响应携带 message 字段（无 error），见
        # handlers/callback.py 的 handle_callback_decision 失败分支
        error_msg = str((resp or {}).get('message', '')) or '权限请求已过期或已处理'
        reply_text(f'⚠️ {error_msg}', event.sender_open_id)
        logger.warning("[wechat] decision %s for request %s failed: %s",
                       action, request_id[:12], error_msg)


def _handle_message_answer(event: IMEvent, binding: Dict[str, Any]) -> None:
    """问卷答案：转 answer.py 解析提交（ask_question 锚点，D1）"""
    from handlers.wechat.answer import handle_answer
    handle_answer(event, binding)


def _handle_message(event: IMEvent, binding: Dict[str, Any]) -> None:
    """普通消息：D5c 分流（引用命中续聊 / 引用未命中提示 / 无引用兜底）

    斜杠命令已在 handle_event 统一拦截（优先于 kind 分流）。
    """
    if event.match_status == 'none':
        # 引用未命中（残留通知/过期/非本系统消息）：提示且不落默认会话——
        # 否则对着审批通知回的关键词会被当续聊 prompt 误发。「直接发送
        # 文字」只有配置了 DEFAULT_CHAT_DIR 才可行，未配置时不引导
        if binding.get('default_chat_dir'):
            hint = '未找到该消息的会话记录（可能已过期或该消息不可引用）。' \
                   '请引用会话通知（如任务完成通知）回复，或直接发送文字继续会话。'
        else:
            hint = '未找到该消息的会话记录（可能已过期或该消息不可引用）。' \
                   '请引用会话通知（如任务完成通知）回复。'
        reply_text(hint, event.sender_open_id)
        return

    if not event.session_id:
        # 无引用：默认会话兜底（D5c，网关侧本地判断，对齐飞书
        # _handle_default_chat_message）——default_chat_session_id 活跃则
        # 续聊，否则在 default_chat_dir 新建；未配置则提示
        default_dir = str(binding.get('default_chat_dir', ''))
        if not default_dir:
            reply_text(
                '我还不能直接对话哦。请引用会话通知（如任务完成通知）回复以继续会话，'
                '或在 .env 配置 DEFAULT_CHAT_DIR 后重启即可直接发消息对话。',
                event.sender_open_id)
            return
        session_id = str(binding.get('default_chat_session_id', ''))
        if session_id:
            # 活跃默认会话：续聊
            resp = forward_via_ws_or_http(
                binding, '/cb/agent/continue',
                _agent_forward_payload(event, session_id, default_dir),
                timeout=30)
        else:
            # 无活跃默认会话：在默认目录新建（对齐飞书
            # _forward_new_request_for_default_dir），成功后把 session_id
            # 写回 binding 供后续续聊
            session_id = str(uuid.uuid4())
            resp = forward_via_ws_or_http(
                binding, '/cb/agent/new',
                _agent_forward_payload(event, session_id, default_dir),
                timeout=30)
            if resp and resp.get('status') in ('processing', 'queued',
                                               'completed'):
                # 写回真实 session_id（优先取响应——codex 路径的
                # launch_agent 会把临时 uuid 替换为 CLI 返回的真实 ID），
                # 否则下一条无引用消息续聊时查无此会话
                real_id = str(resp.get('session_id', '')) or session_id
                persist_default_session(event.sender_open_id, real_id)
        reply_forward_result(event, resp)
        return

    # 引用命中：续聊转发（session/project 由锚点路由给出，D3）
    resp = forward_via_ws_or_http(
        binding, '/cb/agent/continue',
        _agent_forward_payload(event, event.session_id, event.project_dir),
        timeout=30)
    reply_forward_result(event, resp)


def _agent_forward_payload(event: IMEvent, session_id: str,
                           project_dir: str) -> Dict[str, Any]:
    """构造 /cb/agent/new|continue 的转发 payload（chat_id=owner 对端 ID：
    callback 侧异步通知以 chat_id 定接收者）"""
    return {
        'session_id': session_id,
        'project_dir': project_dir,
        'prompt': event.text,
        'sender_id': event.sender_open_id,
        'chat_id': event.sender_open_id,
    }


def persist_default_session(owner_id: str, session_id: str) -> None:
    """把新建的默认会话写回 binding（default_chat_session_id，对齐飞书
    forward.py 的 update_field 写回）"""
    from stores.binding_store import BindingStore

    store = BindingStore.get_instance()
    if not store or not store.update_field(owner_id,
                                           'default_chat_session_id',
                                           session_id):
        logger.warning("[wechat] persist default session failed for %s "
                       "(session %s created but not recorded)",
                       owner_id[:16], session_id[:8])
        return
    logger.info("[wechat] persisted default session %s for %s",
                session_id[:8], owner_id[:16])


def reply_forward_result(event: IMEvent,
                         resp: Optional[Dict[str, Any]]) -> None:
    """转发结果的即时回执（agent 的正式答复经 Stop 通知到达，这里只确认受理）

    /cb/agent/continue 的成功响应携带 status（processing / completed /
    queued，见 handlers/agent.py），失败携带 error——按 status 判定，
    不看 success 字段（该端点响应没有这个键）。
    """
    if resp is None:
        # 转发失败（WS 不可用 / HTTP 异常 / 超时）：请求未送达，不是
        # 会话问题（对齐飞书 card_action.py 的「回调服务不可达」文案）
        reply_text('⚠️ 回调服务不可达，请检查服务状态', event.sender_open_id)
        return
    if resp.get('status') in ('processing', 'completed', 'queued'):
        return  # 受理成功：静默（等待 stop 通知），不打扰
    error_msg = str(resp.get('error', '')) or '会话不存在或已过期'
    reply_text(f'⚠️ {error_msg}', event.sender_open_id)
