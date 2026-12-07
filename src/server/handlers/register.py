"""Gateway Register Handler - 网关注册接口处理器

两种注册模式：
    HTTP 模式：Callback 后端需公网可达（网关通过 HTTP 转发请求）
    WebSocket 模式：Callback 后端无需公网可达（主动连接网关建立隧道）

本模块只含注册编排（平台无关）；授权的飞书形态（授权卡片、授权结果
处理、WS 授权交互）在 handlers/feishu/authorization.py。

HTTP 注册流程（网关使用）：
    - handle_register_request(): 接收 Callback 后端的注册请求（本模块）
    - complete_registration(): 完成链（续期直发；微信完成的通用链，
      平台侧经 handlers/wechat/registration 调用）
    - handle_authorization_decision(): 处理用户授权决策（authorization）
    - handle_register_unbind(): 处理用户解绑操作（authorization）

WebSocket 注册流程（网关使用）：
    - handle_ws_registration(): 处理 WS 隧道的首次注册（authorization）
    - handle_ws_rebind_registration(): 处理 WS 隧道的换绑请求（authorization）
    - handle_ws_authorization_approved(): 处理 WS 模式授权通过（authorization）
    - handle_ws_authorization_denied(): 处理 WS 模式授权拒绝（authorization）
    - handle_ws_register_unbind(): 处理 WS 模式用户解绑（authorization）

Callback 后端使用：
    - handle_register_callback(): 接收网关的 auth_token 通知
    - handle_check_owner_id(): 验证 owner_id 所属权

数据存储服务（从 services 导入）：
    - AuthTokenStore: 存储 auth_token
    - BindingStore: 存储绑定关系
    - WebSocketRegistry: WS 连接注册表
"""

import logging
import socket
import urllib.error
from typing import Tuple, Dict, Any, Callable, Optional

from platforms import get_im_adapter
from stores.auth_token_store import AuthTokenStore
from stores.binding_store import BindingStore
from utils.concurrency import run_in_background
from utils.http_client import post_json

logger = logging.getLogger(__name__)


def extract_binding_params(data: Dict[str, Any]) -> Dict[str, Any]:
    """从请求/卡片回调数据中提取 per-user 配置参数

    统一入口，供 handle_register_request（HTTP 注册）、ws_handler（WS 隧道注册）
    和 feishu.authorization（授权卡片回调）复用。
    新增/删除 per-user 配置字段时只需修改此处和 binding_store.upsert()。

    Args:
        data: 包含 per-user 配置的请求数据 dict

    Returns:
        per-user 配置参数 dict，字段说明：
            im_token: IM 平台会话凭据（None=未传；无静态密钥的平台用，
                不可写入授权卡片 value，见 authorization._card_safe_binding_params）
            session_mode: 会话模式 message/thread/group（默认 message）
            default_agent: 默认 agent 标识，如 'claude'/'codex'
            claude_commands: 可用的 Claude 斜杠命令列表（None=未传）
            codex_commands: 可用的 Codex 斜杠命令列表（None=未传）
            default_chat_dir: 默认聊天工作目录
            default_chat_follow_thread: 默认聊天目录是否跟随全局话题模式
            group_name_prefix: 群聊名称前缀（None=未传，保留旧值）
            group_dissolve_days: 群聊自动解散天数（None=未传，保留旧值）
            group_prefix_chat_id: 群聊 prompt 前缀是否含群 ID（None=未传，保留旧值）
            group_allow_cowork: 群聊协作者模式（None=未传，保留旧值）
    """
    # 入口转换：优先使用 session_mode，旧客户端用 reply_in_thread 映射
    session_mode = data.get('session_mode', '')
    if not session_mode or session_mode not in ('message', 'thread', 'group'):
        reply_in_thread = data.get('reply_in_thread', False)
        session_mode = 'thread' if reply_in_thread else 'message'

    return {
        # 类型守卫：非字符串（dict/list 等 JSON 值）视为未传，防脏数据进 HMAC 与落盘
        'im_token': data.get('im_token') if isinstance(data.get('im_token'), str) else None,
        'session_mode': session_mode,
        'default_agent': data.get('default_agent', ''),
        'claude_commands': data.get('claude_commands'),
        'codex_commands': data.get('codex_commands'),
        'default_chat_dir': data.get('default_chat_dir', ''),
        'default_chat_follow_thread': data.get('default_chat_follow_thread', True),
        'group_name_prefix': data.get('group_name_prefix'),
        'group_dissolve_days': data.get('group_dissolve_days'),
        'group_prefix_chat_id': data.get('group_prefix_chat_id'),
        'group_allow_cowork': data.get('group_allow_cowork'),
    }


def handle_register_request(data: dict, client_ip: str = '') -> Tuple[bool, dict]:
    """处理 Callback 后端的注册请求

    网关立即返回成功，后续异步处理：
        - 已绑定：直接调用 Callback 后端的 /cb/register
        - 未绑定：发起平台授权

    Args:
        data: 请求数据
            - callback_url: Callback 后端 URL（必需）
            - owner_id: 飞书用户 ID（必需）
            - im_token: IM 平台会话凭据（可选；无静态密钥的平台用，
              不可经授权卡片下发，见 authorization._card_safe_binding_params）
            - auth_token: 注册方已持有的 auth_token（可选；免授权平台
              已有 binding 时须与之一致，首绑忽略此字段）
            - session_mode: 会话模式，message/thread/group（可选，默认 message）
            - reply_in_thread: 已废弃，兼容旧客户端（True 映射为 session_mode='thread'）
            - default_agent: 默认 agent 类型（可选）
            - claude_commands: 可用的 Claude 命令列表（可选）
            - codex_commands: 可用的 Codex 命令列表（可选）
            - default_chat_dir: 默认聊天目录（可选）
            - default_chat_follow_thread: 默认聊天目录是否跟随全局话题模式（可选）
            - group_name_prefix: 群聊名称前缀（可选）
            - group_dissolve_days: 群聊自动解散天数（可选）
            - group_prefix_chat_id: 群聊 prompt 前缀是否含群 ID（可选）
            - group_allow_cowork: 群聊协作者模式（可选）
        client_ip: 客户端 IP 地址

    Returns:
        (success, response): success 表示是否处理成功，response 是响应数据
    """
    callback_url = data.get('callback_url', '')
    owner_id = data.get('owner_id', '')
    # auth_token 不入 binding_params（非 per-user 配置）
    auth_token = str(data.get('auth_token', '') or '')
    binding_params = extract_binding_params(data)

    # 参数校验先于挑战门——缺 callback_url 的请求发起挑战只会让用户
    # 白发 /bind（注册无法通知 callback 完成）
    if not callback_url or not owner_id:
        logger.warning("[register] Missing params: callback_url or owner_id")
        return True, {
            'success': False,
            'error': 'missing required fields: callback_url, owner_id'
        }

    store = BindingStore.get_instance()
    existing = store.get(owner_id) if store else None

    # 首绑 owner 回查（同步，全平台）：问 callback_url 的 /cb/check-owner
    # "这个 owner_id 是你吗"——冒用他人 callback_url 的请求在此早拒。
    # 原在 _process_registration（异步）执行，前移到同步段：拒绝在
    # 回执前发生（客户端能拿到明确失败而非 accepted 后石沉大海），
    # 且免授权平台省一轮 600s 挑战线程。自建 callback 冒 owner 它
    # 防不住（自己答"是"）——由卡片门/挑战谓词兜底
    if not existing and not _check_owner_id(callback_url, owner_id):
        logger.warning("[register] Owner check failed for %s, rejecting",
                       owner_id[:16])
        return True, {
            'success': False,
            'error': 'owner_check_failed: callback_url 与 owner_id 不匹配',
        }

    # 授权门：token 不匹配或 URL 变化均需 owner 授权，方式由平台定
    # （飞书卡片 / 微信挑战）；仅同终端续期（token 与 URL 均不变）
    # 直发——换 URL 必经确认，防泄露 token 静默劫持路由。未能发起
    # （冷却中/凭据缺失）同步回执失败，客户端能明确重试
    if existing and auth_token == existing.get('auth_token') \
            and existing.get('callback_url') == callback_url:
        logger.info("[register] Registration request: owner_id=%s, callback_url=%s, ip=%s, session_mode=%s, claude_commands=%s, default_chat_dir=%s",
                    owner_id, callback_url, client_ip, binding_params.get('session_mode'), binding_params.get('claude_commands'), binding_params.get('default_chat_dir'))
        run_in_background(_process_registration, (callback_url, owner_id, client_ip, binding_params))
        return True, {
            'success': True,
            'message': 'Registration request received, processing in background'
        }

    requested, message = get_im_adapter().start_authorization(
        owner_id, client_ip, callback_url, binding_params,
        old_callback_url=(existing or {}).get('callback_url', ''))
    if not requested:
        return True, {'success': False, 'error': message}
    return True, {'success': True, 'message': message}


def handle_register_callback(data: dict) -> Tuple[bool, dict]:
    """处理网关注册回调（网关调用 Callback 后端）

    Callback 后端接收网关的 auth_token 通知并存储。

    Args:
        data: 请求数据
            - owner_id: 飞书用户 ID
            - auth_token: 认证令牌
            - bot_open_id: 机器人 open_id（可选）
            - gateway_version: 网关版本（可选）

    Returns:
        (success, response)
    """
    owner_id = data.get('owner_id', '')
    auth_token = data.get('auth_token', '')
    bot_open_id = data.get('bot_open_id', '')
    gateway_version = data.get('gateway_version', '')

    # 获取配置的 owner_id（经 adapter，平台无关编排不读平台键）
    config_owner_id = get_im_adapter().get_owner_id()

    if not owner_id or not auth_token:
        logger.warning("[cb/register] Missing params: owner_id or auth_token")
        return True, {
            'success': False,
            'error': 'missing required fields: owner_id, auth_token'
        }

    # 验证 owner_id 是否与配置一致
    if config_owner_id and owner_id != config_owner_id:
        logger.warning(
            f"[cb/register] owner_id mismatch: received={owner_id}, config={config_owner_id}"
        )
        return True, {
            'success': False,
            'error': 'owner_id mismatch'
        }

    logger.info(
        f"[cb/register] Storing auth_token for owner_id={owner_id}, "
        f"bot_open_id={bot_open_id}, gateway_version={gateway_version}"
    )

    # 存储 auth_token（及 bot_open_id）
    token_store = AuthTokenStore.get_instance()
    if token_store:
        if token_store.save(owner_id, auth_token, bot_open_id=bot_open_id):
            logger.info("[cb/register] Auth token stored successfully")
            return True, {
                'success': True,
                'message': 'Registration successful'
            }
        else:
            return True, {
                'success': False,
                'error': 'Failed to store token'
            }
    else:
        logger.warning("[cb/register] AuthTokenStore not initialized")
        return True, {
            'success': False,
            'error': 'AuthTokenStore not initialized'
        }


def handle_check_owner_id(data: dict) -> Tuple[bool, dict]:
    """处理 owner_id 验证请求（网关调用 Callback 后端）

    网关在发送授权卡片前，先验证 callback_url 是否属于该 owner_id。
    这防止了恶意注册请求。

    Args:
        data: 请求数据
            - owner_id: 飞书用户 ID

    Returns:
        (success, response): response 包含 is_owner 字段
    """
    request_owner_id = data.get('owner_id', '')
    config_owner_id = get_im_adapter().get_owner_id()

    logger.info(f"[cb/check-owner] Request: owner_id={request_owner_id}")

    # 验证 owner_id 是否与配置一致
    is_owner = bool(request_owner_id and request_owner_id == config_owner_id)

    if is_owner:
        logger.info("[cb/check-owner] Verification passed")
    else:
        logger.warning(
            f"[cb/check-owner] Verification failed: request={request_owner_id}, config={config_owner_id}"
        )

    return True, {
        'success': True,
        'is_owner': is_owner
    }


def _process_registration(
    callback_url: str,
    owner_id: str,
    client_ip: str,
    binding_params: Optional[Dict[str, Any]] = None,
):
    """完成同终端续期注册（后台线程执行）

    auth_token 在 complete_registration 内实时生成，不提前生成。
    密钥缺失仅日志——回执 received 已发出，靠客户端超时重试。

    Args:
        callback_url: Callback 后端 URL
        owner_id: 飞书用户 ID
        client_ip: 客户端 IP
        binding_params: per-user 配置参数（由 extract_binding_params 提取）
    """
    if binding_params is None:
        binding_params = {}

    app_secret = get_im_adapter().get_auth_secret(binding_params)
    if not app_secret:
        logger.error("[register] platform auth secret not configured")
        return

    logger.info("[register] Completing registration without user confirmation")
    complete_registration(callback_url, owner_id, client_ip,
                          binding_params, app_secret)


def complete_registration(callback_url: str, owner_id: str, client_ip: str,
                          binding_params: Dict[str, Any],
                          app_secret: str,
                          pre_persist_check: Optional[Callable[[], bool]] = None
                          ) -> bool:
    """完成无需用户确认的注册（通用 HTTP 完成链，两类消费者：同终端
    续期直发；平台授权验证通过后的等待完成，如微信 /bind——经
    handlers/wechat/registration 分流到此）

    notify 确认后才落盘：明确拒绝/未送达时跳过 upsert，两侧保持
    旧 token 一致（超时不保证）。错位残留无法靠重注册自愈——换绑
    授权门会拦截携带新 token 的重试，恢复需删 binding 重注（根治
    拆在注册一致性前置 change）。
    notify 与 /cb/* 转发同向，持续不通则 HTTP 模式整体不可用，
    无需为该场景的 token 状态做额外设计。

    Args:
        callback_url: Callback 后端 URL
        owner_id: IM 用户 ID
        client_ip: 客户端 IP
        binding_params: per-user 配置参数（凭据只在 callback 侧的平台
            含 im_token，服务端直达，不经卡片往返）
        app_secret: auth_token 密钥（调用方已经 adapter.get_auth_secret 取得）
        pre_persist_check: 落盘（不可回滚）前的资格复查回调，返回
            False 则中止（不 upsert）——通知等待是网络级窗口（10s），
            验证来源可能在此期间终态（微信 source_dead），落盘前
            必须重查。默认 None（无复查）

    Returns:
        注册是否完整成功（通知+落盘+网关侧发布全过）。发布失败
        （平台流退出中）时注册已落盘、callback 已收到 token，仅
        网关侧 IM 连接未建立——续期直发的调用方可忽略（重连重试），
        /bind 完成链据此不发成功文案
    """
    store = BindingStore.get_instance()
    if not store:
        logger.error("[register] BindingStore not initialized")
        return False

    from services.auth_token import generate_auth_token
    auth_token = generate_auth_token(app_secret, owner_id)

    from services.callback_client import notify_register_callback
    if not notify_register_callback(callback_url, owner_id, auth_token):
        logger.error(
            "[register] Notify callback failed, skip upsert to keep "
            "both sides on the old token (owner=%s)", owner_id)
        return False
    if pre_persist_check is not None and not pre_persist_check():
        logger.warning("[register] Pre-persist check rejected for %s, "
                       "skip upsert (verification source dead?)",
                       owner_id[:16])
        return False
    if not store.upsert(owner_id, callback_url, auth_token, client_ip,
                        binding_params=binding_params):
        logger.error("[register] BindingStore upsert failed for %s", owner_id)
        return False

    # 注册已落盘：建立网关侧 IM 连接（注册参数整体交平台，凭据字段
    # 由 adapter 自取——凭据只在 callback 侧的平台此时才能建客户端，
    # 网关自持凭据的平台 no-op）。setup 内含正式身份发布，返回是否
    # 发布成功（异常按发布失败计——注册落盘不受影响，重连会重试）
    try:
        published = get_im_adapter().setup_gateway(owner_id, binding_params)
    except Exception as e:
        logger.error("[register] setup_gateway failed for %s: %s", owner_id, e)
        return False
    if published is False:
        logger.error("[register] setup/publish rejected for %s "
                     "(stream exiting?)", owner_id[:16])
        return False
    return True


def _check_owner_id(callback_url: str, owner_id: str) -> bool:
    """验证 callback_url 是否属于该 owner_id

    调用 Callback 后端的 /cb/check-owner 接口进行验证。

    Args:
        callback_url: Callback 后端 URL
        owner_id: 飞书用户 ID

    Returns:
        True 表示验证通过，False 表示验证失败
    """
    api_url = f"{callback_url.rstrip('/')}/cb/check-owner"

    request_data = {
        'owner_id': owner_id
    }

    logger.info(f"[register] Checking owner_id: {api_url}")

    try:
        # 5s（较默认收紧）：回查在同步段执行，须给注册回执留出预算——
        # 飞书首绑客户端按默认 10s 等，回查若吃满 10s 回执必然超时
        response_data = post_json(api_url, request_data, timeout=5)
        is_owner = response_data.get('is_owner', False)
        logger.info(f"[register] Owner check result: {is_owner}")
        return is_owner

    except urllib.error.HTTPError as e:
        logger.error(f"[register] Owner check HTTP error: {e.code} {e.reason}")
        return False
    except urllib.error.URLError as e:
        logger.error(f"[register] Owner check URL error: {e.reason}")
        return False
    except socket.timeout:
        logger.error("[register] Owner check timeout")
        return False
    except Exception as e:
        logger.error(f"[register] Owner check error: {e}")
        return False
