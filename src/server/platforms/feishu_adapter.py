"""飞书 IM 平台适配器（Server 端）

把 IMAdapter 定义的平台无关行为映射到飞书具体实现：
    - OpenAPI 服务 → platforms/feishu_api.py 的 FeishuAPIService
    - 长连接 → platforms/feishu_longpoll.py

当前实现基础方法（platform_name / get_owner_id / get_bot_open_id）、生命周期
（initialize_runtime / shutdown_runtime）、本地发送原语（service_ready / send_message /
add_typing / remove_typing）、Callback 侧出站（cb_*）、注册授权、入站事件解析
（parse_event）与 GroupCapable 的群聊动作。
"""

import json
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .base import GroupCapable, IMAdapter
from .models import IMEvent, IMEventKind

logger = logging.getLogger(__name__)

# 平台服务不可用的统一原因串：各原语在 service_ready 判定为不可用后
# 发送 / 表情 / 群操作失败时共用（网关端点早退文案与此字面相同）
_SERVICE_UNAVAILABLE = 'Feishu API service not enabled'

# 群成员变动事件：业务层只用它刷新群成员数缓存（需控制台订阅对应事件）
_CHAT_MEMBER_EVENT_TYPES = frozenset({
    'im.chat.member.user.added_v1',
    'im.chat.member.user.deleted_v1',
    'im.chat.member.user.withdrawn_v1',
})


def _determine_event_mode() -> str:
    """确定飞书事件接收模式

    auto 模式下自动检测：
    - lark-oapi 已安装（需 Python >= 3.8）→ longpoll
    - lark-oapi 未安装 → http

    Returns:
        事件接收模式: http / longpoll
    """
    from config import FEISHU_EVENT_MODE
    from platforms.feishu_longpoll import is_longpoll_available
    available = is_longpoll_available()

    if FEISHU_EVENT_MODE == 'longpoll':
        if not available:
            logger.warning("FEISHU_EVENT_MODE=longpoll but prerequisites not met "
                           "(need Python >= 3.8 and lark-oapi SDK), falling back to HTTP")
            return 'http'
        return 'longpoll'

    if FEISHU_EVENT_MODE == 'http':
        return 'http'

    if FEISHU_EVENT_MODE != 'auto':
        logger.warning("Unknown FEISHU_EVENT_MODE=%s, falling back to auto", FEISHU_EVENT_MODE)

    # auto: 有 SDK 则 longpoll，否则 http
    mode = 'longpoll' if available else 'http'
    logger.info("Event mode auto-detected: %s", mode)
    return mode


class FeishuAdapter(IMAdapter, GroupCapable):
    """飞书平台适配器"""

    def __init__(self) -> None:
        # 网关端点表首次调用后缓存（adapter 为进程内单例）
        self._gateway_routes: Optional[Dict[str, Callable[..., Tuple[bool, dict]]]] = None

    def platform_name(self) -> str:
        return 'feishu'

    def get_owner_id(self) -> str:
        from config import FEISHU_OWNER_ID
        return FEISHU_OWNER_ID

    def get_bot_open_id(self) -> str:
        """OpenAPI 服务未初始化 / 未启用时为空串"""
        service = self._service()
        return (service.bot_open_id or '') if service else ''

    def initialize_runtime(self, runtime_dir: str) -> bool:
        """启动飞书运行时：OpenAPI 服务 + 长连接（仅 openapi 模式需要）

        webhook 模式无需建立连接，通知直接 POST 到 webhook URL。
        openapi 模式下：
            - 有 APP 凭据（单机 / 纯网关）→ 初始化 API 服务，按需起长连接
            - 无凭据但配置了网关（分离部署 callback 侧）→ 跳过，IM 连接由网关持有

        飞书无自有 store，runtime_dir 未使用。

        Returns:
            恒为 True（飞书缺凭据时降级告警而非阻断启动，与改造前行为一致）
        """
        from config import (FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_SEND_MODE,
                            GATEWAY_URL, get_config)
        from platforms.feishu_api import FeishuAPIService

        has_gateway = bool(GATEWAY_URL)

        if FEISHU_SEND_MODE != 'openapi':
            logger.info("Feishu send mode: %s", FEISHU_SEND_MODE)
            if not get_config('FEISHU_WEBHOOK_URL', ''):
                logger.warning("FEISHU_WEBHOOK_URL not set - webhook notifications will be skipped")
            return True

        if FEISHU_APP_ID and FEISHU_APP_SECRET:
            FeishuAPIService.initialize()
            logger.info("Feishu OpenAPI service initialized (mode: %s)", FEISHU_SEND_MODE)
        elif has_gateway:
            # 分离部署 callback 侧：凭据在网关服务上
            logger.info("Feishu OpenAPI mode: using gateway (credentials not required)")
        else:
            logger.warning("FEISHU_SEND_MODE requires FEISHU_APP_ID and FEISHU_APP_SECRET")

        # 长连接（事件接收）：同样只在持有凭据时启动
        if _determine_event_mode() == 'longpoll':
            if FEISHU_APP_ID and FEISHU_APP_SECRET:
                from platforms.feishu_longpoll import start_feishu_longpoll
                client = start_feishu_longpoll(
                    FEISHU_APP_ID, FEISHU_APP_SECRET, self._on_longpoll_event)
                if client:
                    logger.info("Feishu longpoll mode enabled")
                else:
                    logger.warning("Feishu longpoll mode failed to start (SDK not available?)")
            elif has_gateway:
                logger.info("Feishu longpoll: skipped (callback backend, gateway handles connection)")
            else:
                logger.warning("longpoll mode requires FEISHU_APP_ID and FEISHU_APP_SECRET")

        return True

    def shutdown_runtime(self) -> None:
        """停止飞书长连接客户端（未启动时为 no-op）"""
        from platforms.feishu_longpoll import stop_feishu_longpoll
        stop_feishu_longpoll()
        logger.info("[shutdown] Feishu longpoll client stopped")

    # --- 出站：本地发送原语（本进程直发，无分流）与 cb_*（经 call_gateway）---

    @staticmethod
    def _service() -> Optional[Any]:
        """可用的 FeishuAPIService 实例；未初始化 / 未启用返回 None"""
        from platforms.feishu_api import FeishuAPIService
        service = FeishuAPIService.get_instance()
        return service if service and service.enabled else None

    def service_ready(self) -> bool:
        """OpenAPI 服务未初始化 / 未启用即不可用"""
        return self._service() is not None

    def send_message(self, msg_type: str, content: Any, receive_id: str,
                     message_id: str = '', **options: Any
                     ) -> Tuple[bool, Union[List[str], str]]:
        """按类型发送（契约见 IMAdapter.send_message）

        - text：发文本
        - markdown：包进 schema 2.0 卡片的 markdown 元素发送
        - card：content 为卡片 dict（内部转 JSON）
        - post：content 为富文本结构 dict

        receive_id_type 未指定时传空，由平台 API 层按 ID 前缀自动检测。

        Returns:
            (ok, [message_id] 或错误信息)
        """
        # 契约外形态明确拒绝：非字符串会在 API 层的前缀检测上抛异常，
        # 跳过调用方的失败处理（空串留给 API 层按 No receive_id 拒绝）
        if not isinstance(receive_id, str):
            return False, 'receive_id must be str'
        service = self._service()
        if service is None:
            return False, _SERVICE_UNAVAILABLE
        receive_id_type = options.get('receive_id_type') or ''
        reply_in_thread = bool(options.get('in_thread', False))
        if msg_type == 'text':
            result = service.reply_or_send_text(
                content, receive_id, receive_id_type, message_id, reply_in_thread)
        elif msg_type == 'markdown':
            card = {'schema': '2.0',
                    'config': {'wide_screen_mode': True},
                    'body': {'direction': 'vertical',
                             'elements': [{'tag': 'markdown',
                                           'content': content}]}}
            result = service.reply_or_send_card(
                json.dumps(card, ensure_ascii=False), receive_id,
                receive_id_type, message_id, reply_in_thread)
        elif msg_type == 'card':
            # 契约外形态明确拒绝（str 等会被转成合法形状发出）
            if not isinstance(content, dict):
                return False, 'card content must be dict'
            result = service.reply_or_send_card(
                json.dumps(content, ensure_ascii=False), receive_id,
                receive_id_type, message_id, reply_in_thread)
        elif msg_type == 'post':
            result = service.reply_or_send_post(
                content, receive_id, receive_id_type, message_id, reply_in_thread)
        else:
            return False, f'{msg_type} not supported on feishu'
        # 飞书单片：成功时 id 包成单元素列表（base 契约），失败原样
        ok, sent_id = result
        return ok, [sent_id] if ok else sent_id

    def add_typing(self, receive_id: str = '',
                   message_id: str = '') -> Tuple[bool, str]:
        """标记「处理中」：在消息上打 Typing 表情"""
        service = self._service()
        if service is None:
            return False, _SERVICE_UNAVAILABLE
        ok, result = service.add_reaction(message_id, 'Typing')
        return (True, '') if ok else (False, str(result))

    def remove_typing(self, receive_id: str = '',
                      message_id: str = '') -> Tuple[bool, str]:
        """撤销「处理中」：清除消息上的 Typing 表情

        remove_reaction 的失败返回值是已删个数（int）而非原因，故失败
        文案在此固定；消息上没有 Typing 表情时同样按失败返回（对齐
        改动前端点的成功判定）。
        """
        service = self._service()
        if service is None:
            return False, _SERVICE_UNAVAILABLE
        ok, _deleted_count = service.remove_reaction(message_id, 'Typing')
        return (True, '') if ok else (False, 'remove_typing failed')

    def cb_send_message(self, msg_type: str, content: Any, receive_id: str,
                        message_id: str = '') -> Tuple[bool, str]:
        """按类型发消息（契约见 IMAdapter.cb_send_message）：载荷直传
        /gw/feishu/send，构卡等由端点经本地原语完成"""
        data = {'msg_type': msg_type, 'content': content,
                'owner_id': self.get_owner_id(), 'chat_id': receive_id}
        if message_id:
            data['reply_to_message_id'] = message_id
        ok, resp = self.call_gateway('/gw/feishu/send', data)
        if not ok:
            return False, resp.get('error', 'send failed')
        return True, resp.get('message_id', '')

    def cb_add_typing(self, receive_id: str = '',
                      message_id: str = '') -> None:
        self._cb_typing('/gw/feishu/add-typing', message_id)

    def cb_remove_typing(self, receive_id: str = '',
                         message_id: str = '') -> None:
        self._cb_typing('/gw/feishu/remove-typing', message_id)

    def _cb_typing(self, endpoint: str, message_id: str) -> None:
        """Typing 标记的增删：统一经 call_gateway（单机直调端点
        handler、分离 HTTP 代发）；尽力而为，失败只记日志"""
        if not message_id:
            return

        ok, resp = self.call_gateway(endpoint, {
            'owner_id': self.get_owner_id(),
            'message_id': message_id,
        })
        if not ok:
            logger.warning("[cb-typing] %s failed: %s",
                           endpoint, resp.get('error', 'unknown'))

    # --- 注册授权 ---

    def get_auth_secret(self, binding_params: Dict[str, Any]) -> str:
        from config import FEISHU_APP_SECRET
        return FEISHU_APP_SECRET

    def start_authorization(self, owner_id: str, client_ip: str,
                            callback_url: str, binding_params: Dict[str, Any],
                            old_callback_url: str = ''
                            ) -> Tuple[bool, str]:
        from handlers.feishu.authorization import _send_authorization_card
        # 发卡是网络调用，放后台保持注册回执轻快；结果经卡片回调
        # 入口就地处理（见 base.py 挂点说明）
        import threading
        threading.Thread(
            target=_send_authorization_card, daemon=True,
            name=f'feishu-auth-card-{owner_id[:12]}',
            args=(owner_id, client_ip, callback_url, binding_params,
                  old_callback_url)).start()
        return True, 'authorization_pending: 授权卡片已发送，请在飞书中确认'

    def start_ws_authorization(self, owner_id: str, client_ip: str,
                               request_id: str, binding_params: Dict[str, Any],
                               old_ip: Optional[str] = None) -> bool:
        from handlers.feishu.authorization import (handle_ws_registration,
                                                   handle_ws_rebind_registration)
        # old_ip is not None 即换绑（含旧 IP 未知的 ''），不能按
        # IP 真值判断
        if old_ip is not None:
            return handle_ws_rebind_registration(owner_id, client_ip, request_id,
                                                 old_ip, binding_params)
        return handle_ws_registration(owner_id, client_ip, request_id,
                                      binding_params)

    def get_gateway_metadata(self) -> Dict[str, Any]:
        bot_open_id = self.get_bot_open_id()
        return {'bot_open_id': bot_open_id} if bot_open_id else {}

    def default_binding_params(self) -> Dict[str, Any]:
        from config import (FEISHU_REPLY_IN_THREAD, FEISHU_SESSION_MODE,
                            FEISHU_GROUP_NAME_PREFIX, FEISHU_GROUP_DISSOLVE_DAYS,
                            FEISHU_GROUP_PREFIX_CHAT_ID, FEISHU_GROUP_ALLOW_COWORK)
        return {
            'reply_in_thread': FEISHU_REPLY_IN_THREAD,
            'session_mode': FEISHU_SESSION_MODE,
            'group_name_prefix': FEISHU_GROUP_NAME_PREFIX,
            'group_dissolve_days': FEISHU_GROUP_DISSOLVE_DAYS,
            'group_prefix_chat_id': FEISHU_GROUP_PREFIX_CHAT_ID,
            'group_allow_cowork': FEISHU_GROUP_ALLOW_COWORK,
        }

    # --- 网关侧入站 ---

    def gateway_routes(self) -> Dict[str, Callable[..., Tuple[bool, dict]]]:
        """飞书网关端点（Callback 侧经 HTTP 调用，与 cb_* 的网关代发目标一致）

        表内容固定，首次调用后缓存（adapter 为进程内单例）。
        """
        if self._gateway_routes is None:
            from handlers.feishu import (handle_add_typing, handle_create_group,
                                         handle_remove_typing, handle_send_message)
            self._gateway_routes = {
                '/gw/feishu/send': handle_send_message,
                '/gw/feishu/create-group': handle_create_group,
                '/gw/feishu/add-typing': handle_add_typing,
                '/gw/feishu/remove-typing': handle_remove_typing,
            }
        return self._gateway_routes

    def handle_inbound_event(self, raw: Dict[str, Any],
                             verify_token: bool = True) -> Tuple[bool, dict]:
        """飞书事件回调入口（URL 验证 / 消息事件 / 群成员变动 / 卡片回传交互）"""
        from handlers.feishu import handle_feishu_request
        return handle_feishu_request(raw, skip_token_validation=not verify_token)

    def _on_longpoll_event(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """长连接事件入口：与 HTTP 回调共用 handle_inbound_event

        连接已通过 App ID/Secret 认证，故跳过事件 token 校验。纯透传、
        不在本层捕获异常——两个调用方（feishu_longpoll 的消息/卡片包装器）
        各自兜底，并用该模块 logger 记录（落 log/feishu_longpoll/）。

        Returns:
            response dict（卡片回调时包含 toast 等字段）
        """
        _, response = self.handle_inbound_event(data, verify_token=False)
        return response

    def parse_event(self, raw: Dict[str, Any]) -> Optional[IMEvent]:
        """解析飞书事件（url_verification / 消息事件 / 群成员变动 / 卡片回调）为 IMEvent

        字段提取逻辑与 handlers/feishu/__init__.py 原实现逐字段一致（仅
        多一层类型收口：header 非字典按 {} 读，event_type / event_id 非字符串
        置空），迁移历史见该文件 _handle_message_event。
        """
        from handlers.feishu.content import (build_mention_resolution,
                                             extract_message_text)

        # URL 验证请求（飞书配置事件订阅时下发，应答 challenge）
        if raw.get('type') == 'url_verification':
            event = IMEvent(IMEventKind.VERIFICATION)
            event.raw = raw
            return event

        # 非字符串一律置空（伪造报文）：后续的类型判断与去重键才不用逐处设防
        header = raw.get('header')
        header = header if isinstance(header, dict) else {}
        event_type = header.get('event_type')
        event_type = event_type if isinstance(event_type, str) else ''
        event_id = header.get('event_id')
        event_id = event_id if isinstance(event_id, str) else ''

        if event_type == 'im.message.receive_v1':
            message = raw.get('event', {}).get('message', {})
            sender_id_obj = raw.get('event', {}).get('sender', {}).get('sender_id', {})

            # 构建 @提及 替换表（bot→删除，人员→@name(user_id)）并判断是否 @bot
            mentions = message.get('mentions')
            # 身份懒加载且失败不缓存：无 mentions 的消息不该为它付一次 HTTP
            mention_resolution, is_at_bot = build_mention_resolution(
                mentions, self.get_bot_open_id() if mentions else '')
            # 解析消息纯文本内容（@ 占位符在解析过程中按 resolution 表替换）
            text = extract_message_text(
                message.get('message_type', ''), message.get('content', '{}'),
                mention_resolution)

            event = IMEvent(IMEventKind.MESSAGE)
            event.raw = raw
            event.event_id = event_id
            event.message_id = message.get('message_id', '')
            event.chat_id = message.get('chat_id', '')
            event.chat_type = message.get('chat_type', '')  # p2p / group
            event.message_type = message.get('message_type', '')  # text / image / ...
            event.parent_id = message.get('parent_id', '')  # 非空表示回复消息
            event.sender_open_id = sender_id_obj.get('open_id', '')
            event.sender_user_id = sender_id_obj.get('user_id', event.sender_open_id)
            event.sender_id_values = [v for v in sender_id_obj.values() if v]
            event.text = text
            event.is_at_bot = is_at_bot
            return event

        if event_type == 'card.action.trigger':
            inner = raw.get('event', {})
            operator = inner.get('operator', {})
            action = inner.get('action', {})

            event = IMEvent(IMEventKind.CARD_ACTION)
            event.raw = raw
            event.event_id = event_id
            event.action_value = action.get('value', {})
            event.action_name = action.get('name', '')
            event.form_value = action.get('form_value', {})
            event.card_message_id = inner.get('context', {}).get('open_message_id', '')
            event.operator_open_id = operator.get('open_id', '')
            event.operator_user_id = operator.get('user_id', event.operator_open_id)
            event.operator_id_values = [v for v in operator.values() if v]
            return event

        if event_type in _CHAT_MEMBER_EVENT_TYPES:
            inner = raw.get('event')
            chat_id = inner.get('chat_id') if isinstance(inner, dict) else ''
            event = IMEvent(IMEventKind.CHAT_MEMBER)
            event.raw = raw
            event.event_id = event_id
            # 非字符串视同空（伪造报文），handler 据此跳过刷新
            event.chat_id = chat_id if isinstance(chat_id, str) else ''
            return event

        # 其他飞书事件类型：不认识，交还调用方兜底
        return None

    # --- GroupCapable ---

    def create_group(self, name: str, owner_id: str = '') -> Tuple[bool, str]:
        service = self._service()
        if service is None:
            return False, _SERVICE_UNAVAILABLE
        return service.create_group_chat(name, owner_id)

    def dissolve_group(self, chat_id: str) -> Tuple[bool, str]:
        service = self._service()
        if service is None:
            return False, _SERVICE_UNAVAILABLE
        return service.dissolve_group_chat(chat_id)

    def chat_member_count(self, chat_id: str) -> Optional[int]:
        """群成员数（不含 bot）；服务不可用 / 查询失败 / 缺字段或值无效均为 None

        缺字段按失败而非 0——0 会让调用方判为单人群、不再要求 @bot，
        与「失败时按多人群安全降级」的方向相反。
        """
        service = self._service()
        if service is None:
            logger.debug("[feishu] chat_member_count: service unavailable")
            return None
        ok, data = service.get_chat_info(chat_id)
        if not ok:
            logger.debug("[feishu] chat_member_count(%s) failed: %s", chat_id, data)
            return None
        try:
            return int(data['user_count'])
        except (KeyError, ValueError, TypeError) as e:
            logger.debug("[feishu] chat_member_count(%s) invalid: %r", chat_id, e)
            return None

    def cb_create_group(self, session_id: str, project_dir: str) -> Tuple[bool, str]:
        """create-group 端点适配：统一经 call_gateway，单机/分离同源
        （群名前缀从 binding 取，与分离部署一致；建群 + 落账一次完成，
        幂等与归属校验在端点内部）"""
        ok, resp = self.call_gateway('/gw/feishu/create-group', {
            'owner_id': self.get_owner_id(),
            'session_id': session_id,
            'project_dir': project_dir,
        })
        if not ok:
            return False, resp.get('error', 'create group failed')
        return True, resp.get('chat_id', '')
