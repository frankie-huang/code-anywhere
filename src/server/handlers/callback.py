"""
Callback 后端侧路由处理函数

POST 路由处理函数签名统一为 (data, headers) → Tuple[int, Dict[str, Any]]，
返回 (HTTP 状态码, 响应 body)，不依赖 HTTP handler 实例。
HTTP 和 WS 两种模式均可直接调用。

存储器归属: SessionChatStore, AuthTokenStore, DirectoryStore

GET 路由:
- /status: 获取服务状态（含 WebSocket 连接状态）
- /allow, /always, /deny, /interrupt: 权限决策回调

POST 路由:
- /cb/register: 接收飞书网关通知的 auth_token
- /cb/check-owner: 验证 owner_id 是否属于该 Callback 后端
- /cb/decision: 接收飞书网关转发的决策请求
- /cb/session/get-chat-id: 根据 session_id 获取 chat_id
- /cb/session/get-last-message-id: 获取 session 的最近消息 ID
- /cb/session/set-last-message-id: 设置 session 的最近消息 ID
- /cb/session/set-meta: 记录 session 元数据（记录不存在时凭 project_dir/agent_type 创建；合并语义，hook 调用）
- /cb/session/check-skip-user-prompt: 检查并清除跳过用户 prompt 标志
- /cb/session/ensure-chat: 确保 session 有 chat_id（group 模式懒创建群聊）
- /cb/session/get-info: 按 session_id 返回 session 权威字段（command 等）
- /cb/session/attach: 将指定 session 绑定到目标群聊
- /cb/session/mute: 设置/解除/查询 session 静音状态
- /cb/session/clone: 克隆 session 属性到新 session
- /cb/session/invalidate-chats: 标记所有引用该 chat_id 的记录为 dissolved 状态（gateway 解散群后调用）
- /cb/agent/new: 新建会话
- /cb/agent/continue: 继续会话
- /cb/agent/stop: 停止会话中正在执行的 Agent 进程
- /cb/agent/copy: 提取会话最后答复并以 markdown 代码块回发
- /cb/directory/record-usage: 记录目录使用
- /cb/directory/recent-dirs: 获取近期工作目录
- /cb/directory/browse-dirs: 浏览子目录
- /cb/notify/config: 设置/查询运行时通知配置覆盖（@ 谁、@ 时段、模板档位）
"""

import base64
import json
import logging
import os
import re
import threading
from typing import Any, Callable, Dict, Tuple

from services.auth_token import check_global_auth_token
from services.request_manager import RequestManager
from services.decision_handler import handle_decision
from config import VSCODE_URI_PREFIX, PERMISSION_REQUEST_TIMEOUT
from handlers.register import handle_register_callback, handle_check_owner_id
from handlers.agent import handle_continue_session, handle_new_session, handle_stop_session
from handlers.transcript import handle_copy_response
from handlers.responses import send_json, send_html_response
from handlers.outbound import create_group

logger = logging.getLogger(__name__)

# Action 到 HTML 响应的映射
ACTION_HTML_RESPONSES = {
    'allow': {
        'title': '已批准运行',
        'message': '权限请求已批准，请返回终端查看执行结果。'
    },
    'always': {
        'title': '已始终允许',
        'message': '权限请求已批准，并已添加到项目的允许规则中。后续相同操作将自动允许。'
    },
    'deny': {
        'title': '已拒绝运行',
        'message': '权限请求已拒绝。Agent 可能会尝试其他方式继续工作。'
    },
    'interrupt': {
        'title': '已拒绝并中断',
        'message': '权限请求已拒绝，Agent 已停止当前任务。'
    }
}


# =============================================
# GET 路由处理函数（保留 handler 参数，不走 WS 隧道）
# =============================================

def handle_status(handler):
    """获取服务状态统计信息"""
    # 验证 X-Auth-Token（仅支持 Header，避免 URL 泄露）
    if not check_global_auth_token(handler.headers, '/status'):
        send_json(handler, 401, {'error': 'Unauthorized'})
        return

    stats = RequestManager.get_instance().get_stats()
    result = {
        'status': 'ok',
        'mode': f'socket-based (timeout: {PERMISSION_REQUEST_TIMEOUT}s)',
        **stats
    }

    # 添加 WebSocket 连接状态
    from services.ws_registry import WebSocketRegistry
    registry = WebSocketRegistry.get_instance()
    if registry:
        result['ws'] = registry.get_status()

    send_json(handler, 200, result)


def handle_action(handler, request_id, action):
    """处理权限决策动作（GET /allow, /deny, /always, /interrupt）

    调用纯决策接口，根据返回结果渲染 HTML 响应页面。

    Args:
        handler: HTTP 请求处理器实例
        request_id: 请求 ID
        action: 动作类型 (allow/always/deny/interrupt)
    """
    # 先获取 VSCode URI（在决策之前，因为之后数据可能被清理）
    vscode_uri = _build_vscode_uri(handler, request_id)

    # 调用纯决策接口
    success, decision, message = handle_decision(request_id, action)

    # 根据结果渲染 HTML 响应
    if success:
        response_info = ACTION_HTML_RESPONSES.get(action, {})
        title = response_info.get('title', '操作成功')
        html_message = response_info.get('message', message)
        send_html_response(
            handler, 200, title, html_message,
            success=True,
            vscode_uri=vscode_uri
        )
    else:
        send_html_response(
            handler, 400, '操作失败', message,
            success=False
        )


def _build_vscode_uri(handler, request_id):
    """构建 VSCode URI

    Args:
        handler: HTTP 请求处理器实例
        request_id: 请求 ID

    Returns:
        VSCode URI 或空字符串（未配置时）
    """
    if not VSCODE_URI_PREFIX:
        return ''

    req_data = RequestManager.get_instance().get_request_data(request_id)
    if not req_data:
        return ''

    project_dir = req_data.get('project_dir', '')
    if not project_dir:
        return ''

    return VSCODE_URI_PREFIX + project_dir


# =============================================
# POST 路由处理函数 — 纯函数签名: (data, headers) → (status, body)
# =============================================


def handle_register_callback_route(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """接收飞书网关通知的 auth_token（网关 → Callback）"""
    handled, response = handle_register_callback(data)
    status = 200 if response.get('success') else 400
    return status, response


def handle_check_owner_id_route(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """验证 owner_id 是否属于该 Callback 后端"""
    handled, response = handle_check_owner_id(data)
    return 200, response


def handle_agent_new(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """新建会话（飞书网关调用）"""
    if not check_global_auth_token(headers, '/cb/agent/new'):
        return 401, {'error': 'Unauthorized'}

    success, response = handle_new_session(data)
    status = 200 if success else 400
    return status, response


def handle_agent_continue(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """继续会话（飞书网关调用）"""
    if not check_global_auth_token(headers, '/cb/agent/continue'):
        return 401, {'error': 'Unauthorized'}

    success, response = handle_continue_session(data)
    status = 200 if success else 400
    return status, response


def handle_agent_stop(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """停止会话中正在执行的 Agent 进程（飞书网关调用）"""
    if not check_global_auth_token(headers, '/cb/agent/stop'):
        return 401, {'error': 'Unauthorized'}

    success, response = handle_stop_session(data)
    status = 200 if success else 400
    return status, response


def handle_agent_copy(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """提取会话最后答复并以 markdown 代码块回发（飞书网关调用）"""
    if not check_global_auth_token(headers, '/cb/agent/copy'):
        return 401, {'error': 'Unauthorized'}

    return handle_copy_response(data)


def handle_get_chat_id(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """根据 session_id 获取对应的 chat_id（客户端调用）

    当 session 在 store 中不存在且传入了 project_dir 时，检查该目录是否被 mute。
    如果命中 mute 目录，自动创建 muted session 记录并返回 muted: true，
    使终端发起的会话自动继承目录的 mute 状态。
    """
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/get-chat-id'):
        return 401, {'error': 'Unauthorized'}

    session_id = data.get('session_id', '')
    if not session_id:
        return 400, {'chat_id': None}

    store = SessionChatStore.get_instance()
    if not store:
        logger.error("[callback] handle_get_chat_id: SessionChatStore not initialized")
        return 500, {'chat_id': '', 'muted': False}

    # 单次锁内解析（读 chat_id/muted + 目录静音继承合一——无读间隙，
    # 与 set-meta 并发建档天然串行；继承细节见 store 方法 docstring）
    raw_project = data.get('project_dir')
    project_dir = raw_project if isinstance(raw_project, str) else ''
    raw_agent = data.get('agent_type')
    agent_type = raw_agent if isinstance(raw_agent, str) else ''
    chat_id, muted = store.resolve_chat_id_or_create(
        session_id, project_dir, agent_type)
    return 200, {'chat_id': chat_id, 'muted': muted}


def handle_get_last_message_id(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """根据 session_id 获取对应的 last_message_id（客户端调用）"""
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/get-last-message-id'):
        return 401, {'error': 'Unauthorized'}

    session_id = data.get('session_id', '')
    if not session_id:
        return 400, {'last_message_id': ''}

    store = SessionChatStore.get_instance()
    last_message_id = ''
    if store:
        last_message_id = store.get_last_message_id(session_id)

    return 200, {'last_message_id': last_message_id}


def handle_set_last_message_id(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """设置 session 的 last_message_id（网关侧调用）"""
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/set-last-message-id'):
        return 401, {'error': 'Unauthorized'}

    session_id = data.get('session_id', '')
    message_id = data.get('message_id', '')

    if not session_id or not message_id:
        return 400, {'success': False, 'error': 'Missing required parameters'}

    store = SessionChatStore.get_instance()
    if store:
        success = store.set_last_message_id(session_id, message_id)
        if success:
            logger.info("[callback] Set last_message_id: session=%s, message_id=%s", session_id, message_id)
            return 200, {'success': True}
        else:
            logger.warning("[callback] Failed to set last_message_id: session=%s, message_id=%s", session_id, message_id)
            return 500, {'success': False, 'error': 'Failed to set last_message_id'}
    else:
        return 500, {'success': False, 'error': 'SessionChatStore not initialized'}


def handle_set_session_meta(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """记录 session 元数据（记录不存在时凭 project_dir/agent_type 建档，合并语义）

    hook 进程（report_session_meta）上报的会话元数据：
    - project_dir/agent_type: 记录不存在时据此建档（目录已静音则出生
      即静音，born-muted）；存在但缺身份（空档）时补写；已有身份时
      忽略——仅 agent_type 缺且本次带值时单独补写
    - env: shell 白名单 env 快照（续聊时 AgentAdapter 取出作 K=V 前缀
      注入）；缺失 = 不动，出现 = 更新，空 dict = 清除
    - transcript_path: transcript 文件路径（事后提取会话答复用），
      传空串清除

    无 project_dir 且记录不存在时维持旧行为（写入被拒）——滚动升级
    窗口内旧 hook 的 payload 不带身份，行为与升级前一致。
    """
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/set-meta'):
        return 401, {'error': 'Unauthorized'}

    session_id = data.get('session_id', '')
    has_env = 'env' in data
    env = data.get('env')
    has_path = 'transcript_path' in data
    transcript_path = data.get('transcript_path', '')
    # 身份字段：非字符串按未提供；原样落库不 strip（路径以 hook 上报为准）
    raw_project = data.get('project_dir')
    project_dir = raw_project if isinstance(raw_project, str) else ''
    raw_agent = data.get('agent_type')
    agent_type = raw_agent if isinstance(raw_agent, str) else ''

    if not session_id:
        return 400, {'success': False, 'error': 'Missing session_id'}
    if has_env and not isinstance(env, dict):
        return 400, {'success': False, 'error': 'env must be an object'}
    if has_path and not isinstance(transcript_path, str):
        return 400, {'success': False, 'error': 'transcript_path must be a string'}

    store = SessionChatStore.get_instance()
    if not store:
        return 500, {'success': False, 'error': 'SessionChatStore not initialized'}

    # 无更新字段也无 project_dir 时保持空操作成功语义（与拆分前一致）；
    # 仅 project_dir 无字段仍走下方建档
    if not has_env and not has_path and not project_dir:
        return 200, {'success': True}

    # 记录不存在时凭 project_dir/agent_type 建档（目录静音继承由
    # store 统一判定，born-muted）
    if project_dir:
        if not store.create_placeholder(session_id, project_dir, agent_type):
            return 500, {'success': False, 'error': 'Failed to save session meta'}

    # 单次锁内合并写入 env/transcript（值不变跳过写盘）
    if has_env or has_path:
        if not store.set_meta(
                session_id,
                transcript_path=transcript_path if has_path else None,
                env=env if has_env else None):
            return 500, {'success': False, 'error': 'Failed to save session meta'}
    return 200, {'success': True}


def handle_record_dir_usage(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """记录目录使用（供 feishu.sh 调用）"""
    if not check_global_auth_token(headers, '/cb/directory/record-usage'):
        return 401, {'error': 'Unauthorized'}

    project_dir = data.get('project_dir', '')
    if not project_dir:
        return 400, {'error': 'Missing project_dir'}

    from stores.directory_store import DirectoryStore
    store = DirectoryStore.get_instance()
    if store:
        store.record_usage(project_dir)
        return 200, {'success': True}
    return 500, {'error': 'DirectoryStore not initialized'}


def handle_check_skip_user_prompt(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """检查并清除 session 的 skip_next_user_prompt 标志

    UserPromptSubmit hook 调用此接口判断是否应跳过该 prompt 的飞书通知。
    飞书发起的会话在启动时会设置此标志，避免重复发送用户已在飞书输入的 prompt。
    """
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/check-skip-user-prompt'):
        return 401, {'error': 'Unauthorized'}

    session_id = data.get('session_id', '')
    if not session_id:
        return 400, {'skip': False}

    store = SessionChatStore.get_instance()
    if not store:
        return 500, {'skip': False, 'error': 'SessionChatStore not initialized'}

    skip = store.check_and_clear_skip_user_prompt(session_id)
    return 200, {'skip': skip}


def _extract_answers_from_form_value(form_value: Dict[str, Any],
                                     questions: list) -> Dict[str, str]:
    """按飞书卡片 form_value 约定（字段命名由 src/lib/feishu.sh 写死）构造 answers。

    Args:
        form_value: 飞书 card.action 回调里的 event.action.form_value 原值，按题
            号索引编码（不含 question 原文）:

                {
                  "q_{i}_select": str | List[str],  # i 为题号（0-based）
                                                     #   单选题 -> str（未选为 ""）
                                                     #   多选题 -> List[str]（未选为 []）
                  "q_{i}_custom": str                # 自定义输入框（未填为 ""）
                }

        questions: AskUserQuestion 的原始 questions 数组（Claude 工具协议），
            每项至少含 `question` 字段用作 answers 的 key；数组顺序与
            form_value 里的索引 i 一致。

    Returns:
        {question_text: answer_str} 字典，按 questions 顺序填充。

        - 多选（select_value 是 list）：合并 select 选项 + custom 输入，
          英文逗号 + 空格分隔，例：``"Python, TypeScript, 自定义内容"``
        - 单选：custom 非空时优先用 custom（覆盖下拉），否则用 select；
          两者都空则为 ``""``

    最终被 Claude 模型消费（通过 hookSpecificOutput.decision.updatedInput 注入
    AskUserQuestion 工具返回值）。

    已知协议约束（不是本函数可改）:
        - Claude Code 的 AskUserQuestion hook 协议要求 answers 的 value 为 str
          （社区验证，见 openspec archive `add-ask-user-question-approval`），
          多选答案按 ", " 拼接，不要改成 List[str] 或其它分隔符。
        - 未验证场景：option label 或用户 custom 输入本身含 ", " 子串时，
          Claude 侧如何解析多选答案未实测；理论上可能产生边界歧义，但也可能
          Claude 会结合原 questions.options 反查消歧。遇到相关问题再补实验。
          待 Claude Code 为 AskUserQuestion 提供独立 hook event 并支持结构化
          answers 后可根治（参考 anthropics/claude-code#12605）。
    """
    answers: Dict[str, str] = {}
    for i, q in enumerate(questions):
        question_text = q.get('question', '')
        select_value = form_value.get(f'q_{i}_select', '')
        custom_value = form_value.get(f'q_{i}_custom', '')

        if isinstance(select_value, list):
            labels = list(select_value)
            if custom_value:
                labels.append(custom_value)
            answer = ', '.join(labels) if labels else ''
        else:
            answer = custom_value if custom_value else (select_value or '')

        answers[question_text] = answer
    return answers


def handle_callback_decision(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """处理纯决策请求（供飞书网关或其他服务调用）

    此接口返回纯决策结果，不包含 toast 格式。
    调用方根据返回的 success 和 decision 自行生成响应。

    HTTP 状态码语义：
        - 200: 接口正常处理（业务成功/失败通过 success 字段区分）
        - 400: 请求格式错误（缺少必要参数）
        - 401: 身份验证失败（auth_token 无效）

    Args:
        data: 请求数据
            - action: 动作类型 (allow/always/deny/interrupt/answer)
            - request_id: 请求 ID
            - form_value: 飞书卡片 card.action 回调里的 form_value 原值，其具体
              schema 由 action 决定（action=answer 时的格式见下方分支注释）
        headers: 请求头字典
    """
    # 验证 auth_token（飞书网关调用）
    if not check_global_auth_token(headers, '/cb/decision'):
        return 401, {
            'success': False,
            'decision': None,
            'message': 'Unauthorized'
        }

    action = data.get('action', '')
    request_id = data.get('request_id', '')
    form_value = data.get('form_value')

    logger.info("[cb/decision] action=%s, request_id=%s", action, request_id)

    # 验证参数（请求格式错误返回 400）
    if not action or not request_id:
        logger.warning("[cb/decision] Missing params: action=%s, request_id=%s", action, request_id)
        return 400, {
            'success': False,
            'decision': None,
            'message': '无效的请求参数'
        }

    if action == 'answer':
        # action=answer 时 form_value 为 AskUserQuestion 卡片的表单提交值，
        # schema（字段命名由 src/lib/feishu.sh 渲染时写死）:
        #   {
        #     "q_{i}_select": str | List[str],   # i 为题号（0-based）
        #                                         #   单选题 -> str（未选为 ""）
        #                                         #   多选题 -> List[str]（未选为 []）
        #     "q_{i}_custom": str                 # 自定义输入框（未填为 ""）
        #   }
        # 不含 question 原文，只有索引；需要结合 RequestManager 里该 request 的
        # questions_encoded（Claude AskUserQuestion 的原始 questions 数组 base64）
        # 反查 question 原文后构造 answers: {question_text: answer_str}。
        #
        # 其它 action 类型（allow/always/deny/interrupt）目前不使用 form_value；
        # 若未来新增用例，请在对应分支内补充自己的 schema 说明，避免混淆。
        if form_value is None:
            logger.warning("[cb/decision] answer action missing form_value: %s", request_id)
            return 400, {
                'success': False,
                'decision': None,
                'message': '缺少 form_value'
            }
        req_data = RequestManager.get_instance().get_request_data(request_id)
        if not req_data:
            logger.warning("[cb/decision] Request not found: %s", request_id)
            return 200, {
                'success': False,
                'decision': None,
                'message': '请求不存在或已过期'
            }
        questions_encoded = req_data.get('questions_encoded', '')
        if not questions_encoded:
            logger.warning("[cb/decision] No questions_encoded for request: %s", request_id)
            return 200, {
                'success': False,
                'decision': None,
                'message': '问题数据不存在'
            }
        try:
            questions_json = base64.b64decode(questions_encoded.encode()).decode('utf-8')
            questions = json.loads(questions_json)
        except Exception as e:
            logger.error("[cb/decision] Failed to decode questions: %s", e)
            return 200, {
                'success': False,
                'decision': None,
                'message': '问题数据解析失败'
            }
        if not questions:
            return 200, {
                'success': False,
                'decision': None,
                'message': '问题数据不存在'
            }
        answers = _extract_answers_from_form_value(form_value, questions)
        logger.info("[cb/decision] answers built from form_value: %s",
                    json.dumps(answers, ensure_ascii=False))

        success, decision, message = handle_decision(
            request_id, action,
            answers=answers, questions=questions
        )
    else:
        # 其它 action（allow/always/deny/interrupt）
        success, decision, message = handle_decision(request_id, action)

    logger.info(
        "[cb/decision] result: request_id=%s, success=%s, decision=%s, message=%s",
        request_id, success, decision, message
    )

    # 返回 JSON 响应（业务成功/失败统一返回 200，通过 success 字段区分）
    return 200, {
        'success': success,
        'decision': decision,
        'message': message
    }


def handle_recent_dirs(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """获取近期常用工作目录列表"""
    if not check_global_auth_token(headers, '/cb/directory/recent-dirs'):
        return 401, {'error': 'Unauthorized'}

    try:
        limit = int(data.get('limit', 5))
    except (TypeError, ValueError):
        limit = 5

    from stores.directory_store import DirectoryStore
    store = DirectoryStore.get_instance()
    recent_dirs = store.get_recent_dirs(limit) if store else []

    return 200, {'dirs': recent_dirs}


def handle_browse_dirs(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """浏览指定路径下的子目录"""
    if not check_global_auth_token(headers, '/cb/directory/browse-dirs'):
        return 401, {'error': 'Unauthorized'}

    # 解析参数
    request_path = data.get('path', '')

    # 默认起始路径为根目录
    if not request_path:
        request_path = '/'

    # 规范化路径（消除 .. 、符号链接等）
    request_path = os.path.realpath(request_path)

    # 验证路径必须是绝对路径
    if not request_path.startswith('/'):
        logger.warning("[browse-dirs] Path must be absolute: %s", request_path)
        return 400, {'error': 'path must be absolute'}

    # 验证路径存在且可访问
    if not os.path.isdir(request_path):
        logger.warning("[browse-dirs] Path not found or not accessible: %s", request_path)
        return 400, {'error': 'path not found or not accessible'}

    try:
        # 获取父目录路径（去除末尾斜杠，但保留根目录的 /）
        current_path = request_path.rstrip('/') if request_path != '/' else '/'
        parent_path = os.path.dirname(current_path) if current_path != '/' else ''

        # 列出子目录，过滤隐藏目录和文件
        dirs = []
        try:
            entries = os.listdir(request_path)
            for entry in entries:
                # 跳过隐藏目录（以 . 开头）
                if entry.startswith('.'):
                    continue
                # 只保留目录
                full_path = os.path.join(request_path, entry)
                if os.path.isdir(full_path):
                    dirs.append(full_path)
        except PermissionError:
            logger.warning("[browse-dirs] Permission denied: %s", request_path)
            dirs = []

        # 按目录名字母排序
        dirs.sort()

        return 200, {
            'dirs': dirs,
            'parent': parent_path,
            'current': current_path
        }
    except Exception as e:
        logger.error("[browse-dirs] Error listing directory: %s", e)
        return 500, {'error': 'internal server error'}


# =============================================
# 群聊管理路由
# =============================================

# ensure-chat 并发锁：防止同一 session 同时创建多个群聊
# 注意：创建失败时故意不清理 per-session 锁。如果失败时也 pop，会出现竞态：
#   线程 B 持有旧锁对象等待中 → A 失败 pop 锁 → C 进来创建新锁 →
#   B 和 C 持有不同锁对象，互斥失效，导致同一 session 重复创建群聊。
# 失败后锁保留在 dict 中，后续线程复用同一把锁，保证互斥正确。
# 只有成功路径（chat_id 已持久化）才清理，因为后续调用在锁外首次检查即命中。
_ensure_chat_locks: Dict[str, threading.Lock] = {}
_ensure_chat_global_lock = threading.Lock()


def do_ensure_chat(agent_type: str, session_id: str, project_dir: str) -> Tuple[bool, str]:
    """确保 session 存在且有对应的 chat_id（group 模式下创建群聊）

    调用方（各自负责鉴权）:
    - handle_ensure_chat (HTTP /cb/session/ensure-chat): Shell 脚本启动时调用，返回空则 fallback 到平台 chat id 环境变量（feishu 为 FEISHU_CHAT_ID）
    - handle_new_session (agent.py): P2P /new（group 模式无 chat_id）时调用，失败则整个 /new 失败

    行为按 session_mode 分支：
    - 非 group 模式（message/thread）：session 不存在则 save 创建（chat_id 空，
      写入 project_dir/agent_type），避免后续 set_last_message_id 被动创建时
      字段缺失。session 已存在则直接返回。
    - group 模式：session 不存在或 dissolved → 调网关建群，成功后 save 写完整
      记录。失败则不写入，接受网关侧可能已建群的孤儿群（用户可通过
      /groups dissolve 清理，自动解散也会兜底回收）。

    dissolved 的 session（group 模式）：get_session 过滤返回 None，走建群路径；
    成功后 save(chat_id) 自动清除 dissolved（复活）。

    Args:
        agent_type: agent 类型标识（'claude'/'codex'），写入 session 记录
        session_id: 会话 ID
        project_dir: 项目工作目录（建群命名用，同时存入 session 字段）

    Returns:
        (ok, chat_id_or_error)
    """
    from stores.session_chat_store import SessionChatStore
    from config import FEISHU_SESSION_MODE

    session_store = SessionChatStore.get_instance()
    if not session_store:
        return False, 'Store not initialized'

    # 1. 有可用 chat_id → 直接返回
    chat_id = session_store.get_active_chat_id(session_id)
    if chat_id:
        return True, chat_id

    session_data = session_store.get_session(session_id)

    # 2. 非 group 模式：session 不存在则创建（chat_id 空，写字段），无需建群。
    #    避免后续 set_last_message_id 被动创建时字段缺失（project_dir/agent_type）。
    if FEISHU_SESSION_MODE != 'group':
        if not session_data:
            session_store.save(session_id, '', project_dir=project_dir,
                               agent_type=agent_type)
            logger.info("[ensure-chat] Created session (non-group): session=%s, dir=%s",
                        session_id, project_dir)
        return True, ''

    # 3. group 模式：session 不存在或 dissolved → 建群 + 写完整 session 记录
    # per-session 锁防止并发创建
    with _ensure_chat_global_lock:
        if session_id not in _ensure_chat_locks:
            _ensure_chat_locks[session_id] = threading.Lock()
        lock = _ensure_chat_locks[session_id]

    with lock:
        # 二次检查（锁内）
        existing = session_store.get_active_chat_id(session_id)
        if existing:
            return True, existing

        # 创建群聊（网关侧原子完成：建群 + 归属 + seq 分配 + 写 GroupSessionStore 路由）
        # seq 在 group_store.allocate 内部自带 INFO 日志，此处不重复
        ok, result = create_group(session_id, project_dir)
        if not ok:
            logger.error("[ensure-chat] Failed to create group: %s", result)
            return False, result

        chat_id = result
        # 建群成功才写 session 记录（新建或 dissolved 自动复活）
        session_store.save(session_id, chat_id, project_dir=project_dir,
                           agent_type=agent_type)
        logger.info("[ensure-chat] Created group: session=%s, chat_id=%s",
                    session_id, chat_id)

        # 创建成功后清理 per-session 锁
        with _ensure_chat_global_lock:
            _ensure_chat_locks.pop(session_id, None)

        return True, chat_id


def handle_ensure_chat(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """确保 session 有对应的 chat_id（group 模式下懒创建群聊）

    HTTP 路由鉴权后委托 do_ensure_chat，调用方详见其 docstring。
    """
    if not check_global_auth_token(headers, '/cb/session/ensure-chat'):
        return 401, {'error': 'Unauthorized'}

    session_id = data.get('session_id', '')
    project_dir = data.get('project_dir', '')

    if not session_id:
        return 400, {'error': 'Missing session_id'}

    agent_type = data.get('agent_type', '')
    ok, result = do_ensure_chat(agent_type, session_id, project_dir)
    if ok:
        return 200, {'chat_id': result}
    else:
        return 500, {'error': f'Failed to create group: {result}'}


def handle_session_attach(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """按前缀查找 session 并在唯一匹配时绑定到目标群聊

    callback 只负责数据层：返回匹配情况和绑定结果，不生成用户提示。
    网关侧根据 matched_ids 和 attached 自行构造反馈消息。

    调用方 (飞书网关 feishu.py):
    - /attach 命令: _handle_attach_command() 用户在群聊中执行

    请求:
        - session_prefix: session_id 前缀
        - chat_id: 目标群聊 ID

    响应:
        {
            'matched_ids': list[str],      # 前缀匹配到的全部 session_id
            'attached': bool,              # 是否执行了绑定（仅唯一匹配时为 True）
            'session_id': str,             # 绑定的 session_id（attached=True 时有值）
            'original_chat_id': str,       # session 绑定前的 chat_id（attached=True 时有值；
                                           # 网关侧自己持有 GroupChatStore，能按此 id 自查 seq）
            'project_dir': str,            # session 的工作目录（供 gateway 本地路由表写入）
        }
    """
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/attach'):
        return 401, {'error': 'Unauthorized'}

    prefix = data.get('session_prefix', '').strip()
    target_chat_id = data.get('chat_id', '').strip()
    if not prefix or not target_chat_id:
        return 400, {'error': 'Missing session_prefix or chat_id'}

    session_store = SessionChatStore.get_instance()
    if not session_store:
        return 500, {'error': 'Store not initialized'}

    # find_by_prefix 含 dissolved（供 attach 复活）
    matches = session_store.find_by_prefix(prefix)
    result = {
        'matched_ids': list(matches.keys()),
        'attached': False,
        'session_id': '',
        'original_chat_id': '',
        'project_dir': '',
    }

    if len(matches) != 1:
        return 200, result

    session_id, session_data = next(iter(matches.items()))
    original_chat_id = session_data.get('chat_id', '')

    # 执行迁移（save 传入非空 chat_id 自动清除 dissolved 复活）
    session_store.save(session_id, target_chat_id)

    result.update({
        'attached': True,
        'session_id': session_id,
        'original_chat_id': original_chat_id,
        # 供 gateway 写本地 GroupSessionStore
        'project_dir': session_data.get('project_dir', ''),
    })

    logger.info("[session-attach] %s: %s -> %s",
                session_id, original_chat_id or '-', target_chat_id)
    return 200, result


def handle_session_mute(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """管理 session 静音状态：mute / unmute / query / list

    调用方 (飞书网关 feishu.py):
    - /mute 命令: action='mute'
    - /unmute 命令 + 自动解除: action='unmute'
    - 出站拦截（SessionFacade 缓存 miss 时回源）: action='query'
    - /mute list: action='list'

    请求:
        - session_id: 目标 session（list 操作可省略）
        - action: 'mute' | 'unmute' | 'query' | 'list'

    响应:
        mute   -> {ok: True, changed: bool}
        unmute -> {ok: True, changed: bool}
        query  -> {ok: True, muted: bool}
        list   -> {ok: True, sessions: [{session_id, project_dir, chat_id}, ...]}
    """
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/mute'):
        return 401, {'error': 'Unauthorized'}

    action = data.get('action', '').strip()
    if action not in ('mute', 'unmute', 'query', 'list'):
        return 400, {'error': 'Invalid action'}

    store = SessionChatStore.get_instance()
    if not store:
        return 500, {'error': 'Store not initialized'}

    if action == 'list':
        return 200, {'ok': True, 'sessions': store.list_muted_sessions()}

    session_id = data.get('session_id', '').strip()
    if not session_id:
        return 400, {'error': 'Missing session_id'}

    if action == 'query':
        return 200, {'ok': True, 'muted': store.is_session_muted(session_id)}

    if action == 'mute':
        result = store.mute_session(session_id)
        if result is None:
            return 500, {'error': 'Failed to mute session'}
        return 200, {'ok': True, 'changed': result}

    # unmute —— store 同为 Optional[bool]，changed 语义一致
    result = store.unmute_session(session_id)
    if result is None:
        return 500, {'error': 'Failed to unmute session'}
    return 200, {'ok': True, 'changed': result}


def handle_directory_mute(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """管理目录静音状态：mute / unmute / query / list

    请求:
        - project_dir: 目标目录（list 操作可省略）
        - action: 'mute' | 'unmute' | 'query' | 'list'
        - recursive: bool（可选，mute/unmute 时是否递归，默认 False）

    响应:
        mute   -> {ok: True, changed: bool}
        unmute -> {ok: True, changed: bool}
        query  -> {ok: True, muted: bool}
        list   -> {ok: True, dirs: [{project_dir, status, ...}, ...]}
    """
    from stores.directory_store import DirectoryStore

    if not check_global_auth_token(headers, '/cb/directory/mute'):
        return 401, {'error': 'Unauthorized'}

    action = data.get('action', '').strip()
    if action not in ('mute', 'unmute', 'query', 'list'):
        return 400, {'error': 'Invalid action'}

    store = DirectoryStore.get_instance()
    if not store:
        return 500, {'error': 'Store not initialized'}

    if action == 'list':
        return 200, {'ok': True, 'dirs': store.list_muted_dirs()}

    project_dir = data.get('project_dir', '').strip()
    if not project_dir:
        return 400, {'error': 'Missing project_dir'}

    if action == 'query':
        return 200, {'ok': True, 'muted': store.is_dir_muted(project_dir)}

    recursive = data.get('recursive') is True

    if action == 'mute':
        result = store.mute_dir(project_dir, recursive=recursive)
        if result is None:
            return 500, {'error': 'Failed to mute directory'}
        return 200, {'ok': True, 'changed': result['changed'], 'message': result['message']}

    # unmute
    result = store.unmute_dir(project_dir, recursive=recursive)
    if result is None:
        return 500, {'error': 'Failed to unmute directory'}
    return 200, {'ok': True, 'changed': result['changed'], 'message': result['message']}


_TIME_RE = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$|^24:00$')


def _is_valid_time(value: str) -> bool:
    """校验 HH:MM 格式，允许 00:00-24:00。"""
    return bool(_TIME_RE.match(value))


def handle_notify_config(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """管理运行时通知配置覆盖：set / set_time / clear_time / query

    请求:
        - action: 'set' | 'set_time' | 'clear_time' | 'query'
        - at_user: @ 对象（action=set 时必填）：self/all/<user_id>/off
        - at_start, at_end: @ 时段（action=set_time 时必填）：HH:MM 格式

    响应:
        统一格式 {ok, config: {at_user, at_start?, at_end?}}
    """
    from stores.notify_config_store import HOOK_NAMES, NotifyConfigStore

    if not check_global_auth_token(headers, '/cb/notify/config'):
        return 401, {'error': 'Unauthorized'}

    action = data.get('action', '').strip()
    if action not in ('set_at', 'set_at_time', 'clear_at_time',
                      'set_permission_delay', 'clear_permission_delay',
                      'set_template', 'clear_template', 'set_hook', 'query'):
        return 400, {'error': 'Invalid action'}

    store = NotifyConfigStore.get_instance()
    if not store:
        return 500, {'error': 'Store not initialized'}

    if action == 'query':
        config = store.get_config()
        return 200, {'ok': True, 'config': config}

    if action == 'set_at':
        at_user = str(data.get('at_user', '')).strip()
        if not at_user or any(ch.isspace() for ch in at_user):
            return 400, {'error': 'Invalid at_user'}
        if not store.set_at_user(at_user):
            return 500, {'error': 'Failed to set at_user'}
        return 200, {'ok': True, 'config': store.get_config()}

    if action == 'set_at_time':
        at_start = str(data.get('at_start', '')).strip()
        at_end = str(data.get('at_end', '')).strip()
        if not at_start or not at_end:
            return 400, {'error': 'Missing at_start or at_end'}
        if not _is_valid_time(at_start) or not _is_valid_time(at_end):
            return 400, {'error': 'Invalid time format, expected HH:MM (00:00-24:00)'}
        if not store.set_time_range(at_start, at_end):
            return 500, {'error': 'Failed to set time range'}
        return 200, {'ok': True, 'config': store.get_config()}

    if action == 'clear_at_time':
        if not store.clear_time_range():
            return 500, {'error': 'Failed to clear time range'}
        return 200, {'ok': True, 'config': store.get_config()}

    if action == 'set_permission_delay':
        if 'delay' not in data:
            return 400, {'error': 'Missing delay'}
        try:
            delay = int(data['delay'])
        except (TypeError, ValueError):
            return 400, {'error': 'Invalid delay value'}
        if delay < 0 or delay > 86400:
            return 400, {'error': 'Delay must be 0-86400'}
        if not store.set_permission_delay(delay):
            return 500, {'error': 'Failed to set delay'}
        return 200, {'ok': True, 'config': store.get_config()}

    if action == 'set_hook':
        hook = data.get('hook')
        enabled = data.get('enabled')
        if hook not in HOOK_NAMES or not isinstance(enabled, bool):
            return 400, {'error': 'Expected a valid hook name and boolean enabled'}
        if not store.set_hook_switch(hook, enabled):
            return 500, {'error': 'Failed to set hook switch'}
        return 200, {'ok': True, 'config': store.get_config()}

    if action == 'set_template':
        raw_variant = data.get('template')
        variant = raw_variant.strip() if isinstance(raw_variant, str) else ''
        # 非字符串按未提供处理（str(None) 会得到合法形状的 'None'）；
        # default 为保留名（无档位/回退默认的哨兵，清除命令专用）
        if variant == 'default' or not re.fullmatch(
                r'[A-Za-z0-9_-]+', variant):
            return 400, {'error': 'Invalid template name'}
        if not store.set_template_variant(variant):
            return 500, {'error': 'Failed to set template'}
        return 200, {'ok': True, 'config': store.get_config()}

    if action == 'clear_template':
        if not store.clear_template_variant():
            return 500, {'error': 'Failed to clear template'}
        return 200, {'ok': True, 'config': store.get_config()}

    if action == 'clear_permission_delay':
        if not store.clear_permission_delay():
            return 500, {'error': 'Failed to clear delay'}
        return 200, {'ok': True, 'config': store.get_config()}

    return 400, {'error': 'Invalid action'}


def handle_invalidate_chats(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """批量标记一组 chat_id 关联的 session 为 dissolved

    调用方 (飞书网关 feishu.py):
    - /groups dissolve 成功解散群后通知 callback
    - 自动解散群后同样通知

    语义：标记所有引用该 chat_id 的 session 为 dissolved=True，
    保留 chat_id 字段作为历史信息。get_session 过滤 dissolved 后返回 None，
    使 session 软失效——下次 ensure-chat 自动走重建路径，continue 直接报错
    引导用户 /new。

    请求:
        - chat_ids: List[str]，被解散的群聊 ID 列表

    响应:
        {ok: True, invalidated: int}  invalidated 是被标记 dissolved 的 session 总数
    """
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/invalidate-chats'):
        return 401, {'error': 'Unauthorized'}

    chat_ids = data.get('chat_ids') or []
    if not isinstance(chat_ids, list):
        return 400, {'error': 'chat_ids must be a list'}

    store = SessionChatStore.get_instance()
    if not store:
        return 500, {'error': 'Store not initialized'}

    total = 0
    for cid in chat_ids:
        if not cid:
            continue
        total += len(store.mark_dissolved(cid))
    return 200, {'ok': True, 'invalidated': total}


def handle_get_session_info(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """按 session_id 返回 session 的权威字段

    调用方 (飞书网关 feishu.py):
    - /new 继承场景: 从消息上下文拿到 session_id 后，回源取 command 等属性

    请求:
        - session_id: 会话 ID

    响应:
        {project_dir: str, command: str, agent_type: str, chat_id: str, dissolved: bool}
        session 不存在或已过期返回全空（非错误）
    """
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/get-info'):
        return 401, {'error': 'Unauthorized'}

    session_id = data.get('session_id', '').strip()
    if not session_id:
        return 400, {'error': 'Missing session_id'}

    store = SessionChatStore.get_instance()
    if not store:
        return 500, {'error': 'Store not initialized'}

    # include_dissolved=True：只读属性继承场景，dissolved 不应阻断
    item = store.get_session(session_id, include_dissolved=True)
    if not item:
        return 200, {'project_dir': '', 'command': '', 'agent_type': '', 'chat_id': '', 'dissolved': False}
    return 200, {
        'project_dir': item.get('project_dir', ''),
        'command': item.get('command', ''),
        'agent_type': item.get('agent_type', ''),
        'chat_id': item.get('chat_id', ''),
        'dissolved': bool(item.get('dissolved')),
    }


def handle_session_clone(data: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    """以旧 session 为模板创建新 session 记录（/clear 用）

    从旧 session 继承 project_dir + command，创建新 session 记录绑定到 chat_id。
    旧 session 不受影响（不标记 dissolved，不杀进程）。

    调用方 (飞书网关 feishu.py):
    - /clear 命令: 预创建新 session，等待下一条消息启动 Agent 进程

    请求:
        - old_session_id: 旧会话 ID（用于读取继承属性）
        - new_session_id: 新会话 ID（由网关生成）
        - chat_id: 飞书群聊 ID

    响应:
        {ok: true, project_dir: str}
        旧 session 不存在时仍创建新记录（继承属性为空）
    """
    from stores.session_chat_store import SessionChatStore

    if not check_global_auth_token(headers, '/cb/session/clone'):
        return 401, {'error': 'Unauthorized'}

    old_session_id = data.get('old_session_id', '').strip()
    new_session_id = data.get('new_session_id', '').strip()
    chat_id = data.get('chat_id', '').strip()

    if not new_session_id:
        return 400, {'error': 'Missing new_session_id'}
    if not chat_id:
        return 400, {'error': 'Missing chat_id'}

    store = SessionChatStore.get_instance()
    if not store:
        return 500, {'error': 'Store not initialized'}

    # 从旧 session 读取继承属性（允许 dissolved，只读不改）
    project_dir = ''
    command = ''
    agent_type = ''
    if old_session_id:
        old_item = store.get_session(old_session_id, include_dissolved=True)
        if old_item:
            project_dir = old_item.get('project_dir', '')
            command = old_item.get('command', '')
            agent_type = old_item.get('agent_type', '')

    # 创建新 session 记录
    ok = store.save(new_session_id, chat_id,
                    project_dir=project_dir, command=command,
                    agent_type=agent_type)
    if not ok:
        return 500, {'error': 'Failed to save new session'}

    logger.info("[session-clone] Cloned %s -> %s (chat=%s, dir=%s, cmd=%s)",
                old_session_id, new_session_id, chat_id, project_dir, command)
    return 200, {'ok': True, 'project_dir': project_dir}


# =============================================
# POST 路由表 — 纯函数签名: (data, headers) → (status, body)
# =============================================

# 类型别名：POST 路由处理函数类型
PostRouteHandler = Callable[[Dict[str, Any], Dict[str, str]], Tuple[int, Dict[str, Any]]]

BACKEND_ROUTES: Dict[str, PostRouteHandler] = {
    '/cb/register': handle_register_callback_route,
    '/cb/check-owner': handle_check_owner_id_route,
    '/cb/decision': handle_callback_decision,
    '/cb/session/get-chat-id': handle_get_chat_id,
    '/cb/session/get-last-message-id': handle_get_last_message_id,
    '/cb/session/set-last-message-id': handle_set_last_message_id,
    '/cb/session/set-meta': handle_set_session_meta,
    '/cb/session/check-skip-user-prompt': handle_check_skip_user_prompt,
    '/cb/session/ensure-chat': handle_ensure_chat,
    '/cb/session/get-info': handle_get_session_info,
    '/cb/session/attach': handle_session_attach,
    '/cb/session/mute': handle_session_mute,
    '/cb/session/clone': handle_session_clone,
    '/cb/session/invalidate-chats': handle_invalidate_chats,
    '/cb/agent/new': handle_agent_new,
    '/cb/agent/continue': handle_agent_continue,
    '/cb/agent/stop': handle_agent_stop,
    '/cb/agent/copy': handle_agent_copy,
    '/cb/directory/record-usage': handle_record_dir_usage,
    '/cb/directory/recent-dirs': handle_recent_dirs,
    '/cb/directory/browse-dirs': handle_browse_dirs,
    '/cb/directory/mute': handle_directory_mute,
    '/cb/notify/config': handle_notify_config,
}

# =============================================
# 遥测路由（从 telemetry.handler 导入）
# =============================================
from telemetry.handler import TELEMETRY_ROUTES  # noqa: E402
BACKEND_ROUTES.update(TELEMETRY_ROUTES)
