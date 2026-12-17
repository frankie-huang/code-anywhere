"""微信网关出站端点（callback 侧经网关代发的宿主端点）

- /gw/wechat/send 消息发送（handle_send_message）：Shell 通知与 callback
  回执共用的宿主，text / markdown 同走文本通道，成功后按需落锚点、
  持久化问卷题目
- /gw/wechat/typing 进度指示（handle_typing）：「正在输入」状态的代发
"""

import logging
from typing import Any, Dict, Tuple

from platforms import get_im_adapter
from platforms.wechat_adapter import WeChatAdapter
from stores.message_session_store import MessageSessionStore

logger = logging.getLogger(__name__)


def handle_send_message(binding: Dict[str, Any],
                        data: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    """处理 /gw/wechat/send 请求（路由层已完成 owner 鉴权）

    接收已渲染好的完整文本，经 adapter 发送（分片在 adapter 内编排），
    成功后逐片落 message_id 锚点（各片同 session / request_id / type，
    引用任一片都可路由，D3）并按 request_id 持久化问卷题目（D1）。

    两类调用方，载荷形态不同：
      - Shell 通知（wechat.sh send_wechat_text）：六字段全带（空值也带
        key），ask_question 另加 questions——落锚点、入站按 type 分流
      - callback 回执（cb_send_message）：只带 owner_id + content——不落
        锚点，无需 type

    Args:
        binding: 鉴权时从 BindingStore 查出的该 owner binding
        data: 请求 body，扁平 key-value：
            - type: 锚点的交互语义标签，取 permission / ask_question /
              stop / user_prompt。带 session_id（落锚点）即必带，入站按
              它分流决策 / 问卷 / 续聊；不落锚点的回执不带
            - owner_id: 鉴权用（路由层 verify_owner_based_auth_token）
            - content: 已渲染的完整文本（text / markdown 原文）
            - session_id / project_dir: 续聊定位，落锚点时写入
            - request_id: permission / ask_question 才有
            - questions: ask_question 才有（中立题目结构）

    Returns:
        (handled, response)：成功带 message_id（各片 id 列表）；success=False
        时 Shell 层回退终端（D5b）
    """
    msg_type = str(data.get('type') or '')
    raw_content = data.get('content')
    content = raw_content if isinstance(raw_content, str) and raw_content else ''
    if not content:
        # 字段校验须在发送前：发送后才报缺字段会留下「已投递但不可交互」
        # 的残留（content 为 null 被转成 'None' 字符串发出同属此类）
        return True, {'success': False, 'error': 'missing content'}

    # 原始值校验（str(None) 是非空 'None'，先转字符串会绕过判空）
    raw_session = data.get('session_id')
    raw_project = data.get('project_dir')
    raw_request = data.get('request_id')
    questions = data.get('questions')
    session_id = raw_session if isinstance(raw_session, str) else ''
    project_dir = raw_project if isinstance(raw_project, str) else ''
    request_id = raw_request if isinstance(raw_request, str) else ''
    # type 是锚点的交互语义标签：落锚点就必须声明，否则引用回复时
    # 分不出决策 / 问卷，只能当普通续聊
    if session_id and not msg_type:
        return True, {'success': False, 'error': 'anchored send requires type'}
    # 交互类请求的必备字段前置校验（发送前拒，D5b）——缺 session 锚点
    # 无法路由、缺 request_id 决策/问卷无归属，发出即废
    if msg_type in ('permission', 'ask_question'):
        if not session_id or not request_id:
            return True, {'success': False,
                          'error': f'{msg_type} requires session_id and '
                                   f'request_id'}
        if msg_type == 'ask_question' and not (isinstance(questions, list)
                                               and questions):
            return True, {'success': False,
                          'error': 'ask_question requires questions list'}

    adapter = get_im_adapter()
    if not isinstance(adapter, WeChatAdapter):
        logger.error("[wechat-send] adapter is %s, IM_PLATFORM not wechat",
                     type(adapter).__name__)
        return True, {'success': False, 'error': 'IM_PLATFORM not wechat'}

    # receive_id = owner 的 ilink_user_id（bot 与 owner 的单聊对端）
    receive_id = str(data.get('owner_id', ''))
    if not receive_id:
        return True, {'success': False, 'error': 'Missing owner_id'}

    # 发送（adapter 内分片；失败含响应无 message_id 都按失败返回，D5b）
    ok, result = adapter.send_message('text', content, receive_id)
    if not ok:
        logger.warning("[wechat-send] send failed: %s", result)
        return True, {'success': False, 'error': str(result)}

    # 锚点/题目落盘失败 → 发送按失败返回（D5b：无锚点 = 用户无法引用
    # 回复 = 交互未建立，Hook 须回退终端，不能让通知「看似成功」）。
    # 注意消息可能已投递，回退后该通知成为残留——用户引用它会收到
    # 未命中提示（D3 残留契约），可接受的降级
    msg_store = MessageSessionStore.get_instance()
    if msg_type == 'ask_question':
        if not msg_store or not msg_store.save_questions(
                f'{receive_id}:questions:{request_id}', questions):
            logger.error("[wechat-send] questions persist failed: %s",
                         request_id[:12])
            return True, {'success': False,
                          'error': 'questions persist failed'}

    # 整批落锚点（各片同 session/request_id/type 一次写入不回写，D3）：
    # save_batch 单次落盘原子生效——失败则本批完全没写，不会留下部分
    # 锚点（部分存留会让用户引用到「Hook 已回退终端」的通知发决策）
    if session_id:
        chunk_ids = list(result)
        if not msg_store:
            return True, {'success': False, 'error': 'anchor store missing'}
        anchor_keys = [f'{receive_id}:{m}' for m in chunk_ids]
        if not msg_store.save_batch(anchor_keys, session_id, project_dir,
                                    request_id=request_id,
                                    record_type=msg_type):
            logger.error("[wechat-send] anchor batch persist failed "
                         "(%s chunks)", len(chunk_ids))
            return True, {'success': False,
                          'error': 'anchor persist failed'}
        logger.info("[wechat-send] anchored %s message(s): session=%s "
                    "type=%s", len(chunk_ids), session_id[:8], msg_type)
        _register_session(binding, session_id, chunk_ids[-1])

    # message_id（各片 id 列表）回传：callback 侧 cb_* 单机直调本端点时
    # 据此返回，与分离 HTTP 路径同源
    return True, {'success': True, 'message_id': result}


def _register_session(binding: Dict[str, Any], session_id: str,
                      message_id: str) -> None:
    """注册 session 最新消息锚点（对齐飞书 _set_last_message_id_to_callback，
    微信用末片 id；失败不阻断发送——锚点索引已落，session 注册仅服务
    Shell 侧 fallback 查询）"""
    from services.session_facade import SessionFacade

    try:
        SessionFacade.set_last_message_id(binding, session_id, message_id)
    except Exception as e:
        logger.debug("[wechat-send] set_last_message_id failed (non-fatal): %s", e)


def handle_typing(binding: Dict[str, Any],
                  data: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    """处理 /gw/wechat/typing 请求（路由层已完成 owner 鉴权）

    「正在输入」进度指示的网关代发端点：流与 context_token 都在网关
    侧。响应如实反映发送结果；typing 不阻断主流程是调用方（cb_add_typing）
    的策略，不在端点层吞掉失败
    """
    receive_id = str(data.get('owner_id', ''))
    if not receive_id:
        return True, {'success': False, 'error': 'Missing owner_id'}
    ok, err = get_im_adapter().add_typing(receive_id)
    if not ok:
        logger.warning("[wechat-typing] send failed: %s", err)
        return True, {'success': False, 'error': err}
    return True, {'success': True}
