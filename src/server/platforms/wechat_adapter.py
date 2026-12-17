"""微信（iLink）平台适配器——挂点声明 + 全权委托

归属端: 网关侧（IM_PLATFORM=wechat 模式）
使用方: platforms/__init__.py 工厂、main.py（生命周期）、http_handler
        （/gw/wechat/* 端点经 gateway_routes，见 handlers/wechat）

每 (owner, token) 一条 iLink 消息流（同 owner 多条并存），入站消息
统一经 DispatchCoordinator（dispatch_inbound 编排单点），本类只声明
IMAdapter 挂点与出站——不碰流容器/等待容器/锁的任何私有成员。

设计依据 docs/design_token_listener_unification.md（v9 终稿）：
  ① 发起   本类 start_authorization（冷却/凭据/登记顺序契约）
  ② 等待   ListenerRegistry 流 + WeChatBindRegistry 等待容器
  ③④ 裁决/完成  DispatchCoordinator（单点编排 + 完成链后台）
  ⑤ 终止   ws_authorization.abort + 协调器回收
"""

import logging
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from platforms.base import IMAdapter
from platforms.models import IMEvent, IMEventKind
from platforms.wechat_ilink_client import (
    parse_message_text,
    MESSAGE_SPLIT_THRESHOLD,
    MESSAGE_SPLIT_INTERVAL_SEC,
    split_text,
)
from platforms.wechat_reply_quota import ReplyQuotaTracker, QUOTA_NOTICE_TEXT
from platforms.wechat_bind_registry import (
    WeChatBindRegistry, BIND_PENDING_TIMEOUT_SEC)
from platforms.wechat_listener_registry import (
    ListenerRegistry, TokenListener, token_fingerprint)
from stores.wechat_long_poll_store import WeChatLongPollStore
from stores.wechat_token_store import WeChatTokenStore
from stores.message_session_store import MessageSessionStore

logger = logging.getLogger(__name__)

# 审批关键词 → 动作（与飞书卡片按钮的 action_value 同一取值域，
# 决策终点 /cb/decision 单点定义，D2）
TEXT_DECISION_MAP = {
    'y': 'allow',
    'n': 'deny',
    'a': 'always',
    's': 'interrupt',
}


class WeChatAdapter(IMAdapter):
    """微信平台适配器（/bind 挑战注册，多流模型）

    除实现 IMAdapter 跨平台契约外，本类另提供**微信内部协议**——供
    handlers/wechat/* 与 wechat_dispatch 使用，其他平台不要求：
    stream_context、reply_on_stream、dispatch_inbound、
    get_pending_registrations、release_registration、set_message_handler。
    这些方法接收 TokenListener 等微信运行时对象，不属于跨平台适配层契约。
    """

    def __init__(self, runtime_dir: str = '') -> None:
        self._runtime_dir = runtime_dir
        self._listeners = ListenerRegistry()
        self._long_poll_store: Optional[WeChatLongPollStore] = None
        self._message_handler: Optional[Callable[[IMEvent], None]] = None
        self._bind_registry: Optional[WeChatBindRegistry] = None
        self._bind_registry_lock = threading.Lock()
        self._coordinator = None   # DispatchCoordinator（懒建，见下）
        # 回复配额影子计数（配流键；内存态，见 wechat_reply_quota）
        self._quota = ReplyQuotaTracker()

    # ------------------------------------------------------------------
    # 声明性方法
    # ------------------------------------------------------------------

    def platform_name(self) -> str:
        return 'wechat'

    def get_owner_id(self) -> str:
        """当前配置的 owner（main.py 启动注册用）"""
        store = WeChatTokenStore.get_instance()
        if store:
            record = store.load()
            if record:
                return record[1]
        return ''

    def get_auth_secret(self, binding_params: Dict[str, Any]) -> str:
        """auth_token 的 HMAC 密钥 = 注册上送的 im_token（bot_token，D4）。

        非字符串（缺失 / null / 类型错误）按无密钥返回空串，交由注册
        链的非空检查拒绝——str(None) 会得到合法形状的 'None'，若直接
        转换会用可预测密钥签发令牌
        """
        token = binding_params.get('im_token')
        return token if isinstance(token, str) else ''

    def get_im_token(self) -> str:
        """注册时随 binding_params 上送网关（bot_token，无静态密钥平台）"""
        store = WeChatTokenStore.get_instance()
        if store:
            record = store.load()
            if record:
                return record[0]
        return ''

    def default_binding_params(self) -> Dict[str, Any]:
        """微信无群聊（D6 降级单聊），无 per-user 配置默认值"""
        return {}

    # ------------------------------------------------------------------
    # 出站：本地发送原语（本进程流直发，无分流）与 cb_*（callback
    # 出站入口，统一经 call_gateway 汇入网关端点）
    # ------------------------------------------------------------------

    def send_message(self, msg_type: str, content: Any, receive_id: str,
                     message_id: str = '', **options: Any
                     ) -> Tuple[bool, Union[List[str], str]]:
        """按类型发送（契约见 IMAdapter.send_message）

        - text / markdown：同走文本通道，微信客户端渲染 markdown 子集
        - card / post：微信不支持，按失败返回

        message_id 与 options 在微信无意义（不支持按消息定位、无平台
        特有选项），忽略。

        Returns:
            (ok, 分片 id 列表 / 错误信息)
        """
        if msg_type in ('text', 'markdown'):
            return self._send_text(content, receive_id)
        return False, f'{msg_type} not supported on wechat'

    def _send_text(self, text: str, receive_id: str) -> Tuple[bool, Union[List[str], str]]:
        """文本分片编排：按对端反查流后交给 _push_message

        _push_message 是配额与发送的唯一原语；客户端一次调用只发一条
        （D3），超长文本由它分片。

        Returns:
            (ok, 分片 id 列表 / 错误信息)
        """
        stream = self._listeners.find_by_peer(receive_id)
        if stream is None:
            return False, f'no active stream for peer {receive_id}'
        context_token = self.stream_context(stream, receive_id)
        if not context_token:
            return False, 'no context_token (session not activated)'
        return self._push_message(stream, receive_id, text, context_token,
                                  split=True, allow_notice=True)

    def add_typing(self, receive_id: str = '',
                   message_id: str = '') -> Tuple[bool, str]:
        """标记「处理中」（契约见 IMAdapter.add_typing）：按对端反查流后
        直发「正在输入」状态，只认 receive_id

        无流 / 无 context 按失败返回（调用方不据此阻断主流程，但网关
        端点需要真实结果）。
        """
        stream = self._listeners.find_by_peer(receive_id)
        if stream is None:
            return False, f'no active stream for peer {receive_id}'
        ctx = self.stream_context(stream, receive_id)
        if not ctx:
            return False, 'no context_token (session not activated)'
        resp = stream.client.send_typing(receive_id, ctx)
        # 判定口径与 _send_chunk 一致：ret/errcode 任一非零即失败
        # （send_typing 走同一个 _request，传输失败已转成非零 ret）
        if resp.get('ret', 0) != 0 or resp.get('errcode', 0) != 0:
            err = resp.get('errmsg') or \
                f'typing failed: ret={resp.get("ret", 0)}'
            return False, str(err)
        return True, ''

    def cb_send_message(self, msg_type: str, content: Any, receive_id: str,
                        message_id: str = '') -> Tuple[bool, str]:
        """按类型发消息（契约见 IMAdapter.cb_send_message）：经
        /gw/wechat/send 端点（call_gateway 统一单机/分离）

        - text / markdown 同走文本通道：微信客户端渲染 markdown 子集
          （粗体/代码/删除线/列表，真机已验证），其余类型不支持
        - 不支持按 message_id 定位，一律按 receive_id 发送
        - 不带 type（通知种类仅 Shell 侧声明）：不触发交互类强校验，
          不带 session_id 即不落锚点
        - 分片由端点经本地原语完成，多片时取末片为代表

        Returns:
            (ok, message_id 或错误信息)：成功取末片为代表——与端点
            _register_session 同口径，长文本分片时最后一片才是用户看到的结尾
        """
        if msg_type not in ('text', 'markdown'):
            return False, f'{msg_type} not supported on wechat'
        ok, resp = self.call_gateway('/gw/wechat/send', {
            'content': content,
            'owner_id': receive_id,
        })
        if not ok:
            return False, str(resp.get('error', 'send failed'))
        ids = resp.get('message_id') or []
        return True, ids[-1] if ids else ''

    def cb_add_typing(self, receive_id: str = '',
                      message_id: str = '') -> None:
        """「正在输入」指示器（只认 receive_id，D5）

        经 /gw/wechat/typing 端点（call_gateway 统一单机/分离）；尽力
        而为的进度反馈，失败只记日志，不回执。
        """
        if not receive_id:
            return
        ok, resp = self.call_gateway('/gw/wechat/typing', {'owner_id': receive_id})
        if not ok:
            logger.debug('[wechat] typing forward failed: %s', resp.get('error'))

    def cb_remove_typing(self, receive_id: str = '',
                         message_id: str = '') -> None:
        """微信的 typing 状态自动消散，无需主动清除（no-op）"""
        return None

    def _push_message(self, stream: TokenListener, receive_id: str,
                      text: str, context_token: str,
                      split: bool, allow_notice: bool) -> Tuple[bool, Union[List[str], str]]:
        """上游发送的唯一原语：分片 → 逐片配额计数 → 发送与响应校验

        配额 consume 与 client.send_message 都只在此处发生——新增出站
        路径无法绕过计数，也无法绕过响应校验。

        每片计数达到配额上限时提醒先行占位发出（后发会被上限拒掉）；
        超限由上游按普通发送失败处理，用户入站消息重置计数。

        Args:
            split: 是否按阈值分片（业务正文 True；注册短文案 False）
            allow_notice: 命中上限时是否换发配额提醒（业务正文 True；
                注册确认/指引 False——协议文案必须原样发出）

        Returns:
            (ok, 分片 id 列表 / 错误信息)
        """
        chunks = split_text(text, MESSAGE_SPLIT_THRESHOLD) if split else [text]
        if not chunks:
            # 空文本零片按失败——按成功返回会让 Hook 不回退终端
            return False, 'empty text (nothing to send)'
        quota_key = (stream.owner_id, stream.token_fp)
        message_ids: List[str] = []
        for i, chunk in enumerate(chunks):
            if self._quota.consume(quota_key) and allow_notice:
                # 达到配额上限：提醒先占第 limit 个上游名额，业务片随后
                # 照常发送；提醒失败只记日志，业务回执不受影响
                _, notice_err = self._send_chunk(
                    stream, receive_id, QUOTA_NOTICE_TEXT, context_token)
                if notice_err:
                    logger.warning('[wechat] quota notice failed: %s',
                                   notice_err)
            message_id, err = self._send_chunk(
                stream, receive_id, chunk, context_token)
            if err:
                return False, err
            message_ids.append(message_id)
            if i < len(chunks) - 1:
                import time
                time.sleep(MESSAGE_SPLIT_INTERVAL_SEC)
        return True, message_ids

    def _send_chunk(self, stream: TokenListener, receive_id: str, text: str,
                    context_token: str) -> Tuple[str, str]:
        """单片发送 + 响应校验（业务片与配额提醒共用同一判定）

        Returns:
            (message_id, err)：err 非空即失败（message_id 为空串）
        """
        resp = stream.client.send_message(receive_id, text, context_token)
        raw_id = resp.get('message_id')
        if resp.get('ret', 0) != 0 or resp.get('errcode', 0) != 0 \
                or not raw_id or not isinstance(raw_id, (int, str)):
            err = resp.get('errmsg') or \
                f'send failed: ret={resp.get("ret", 0)}'
            return '', str(err)
        return str(raw_id), ''

    def stream_context(self, stream: TokenListener,
                       peer_id: str) -> str:
        """取该流的 context_token（配流键——出站经哪条流读哪条流的；
        完成链文案发送也经此口，不直读 long_poll_store）"""
        if self._long_poll_store is None:
            return ''
        return self._long_poll_store.get_context_token(
            stream.owner_id, peer_id, token_fp=stream.token_fp)

    # ------------------------------------------------------------------
    # 网关端点与注册接线（D4 / D3）
    # ------------------------------------------------------------------

    def gateway_routes(self) -> Dict[str, Any]:
        """微信网关端点表（handlers/wechat 实现，路由层统一 owner 鉴权）"""
        from handlers.wechat import handle_send_message, handle_typing
        return {'/gw/wechat/send': handle_send_message,
                '/gw/wechat/typing': handle_typing}

    def start_authorization(self, owner_id: str, client_ip: str,
                            callback_url: str, binding_params: Dict[str, Any],
                            old_callback_url: str = ''
                            ) -> Tuple[bool, str]:
        """发起授权 — HTTP 路径：凭据检查 + 冷却占位 + 登记顺序契约"""
        im_token = str(binding_params.get('im_token') or '')
        if not im_token:
            return False, ('bind_challenge_failed: no im_token in request. '
                           '请重跑 setup.sh init 按提示操作')
        from services.cooldown import CooldownStore
        cooldown = CooldownStore.get_instance()
        if cooldown and not cooldown.acquire(owner_id):
            return False, ('bind_challenge_failed: challenge cooldown. '
                           '请稍后重试')
        err = self._register_pending(owner_id, im_token, binding_params,
                                     client_ip, callback_url=callback_url)
        if err:
            if cooldown:
                cooldown.release(owner_id)
            return False, err
        return True, 'challenge_pending: 请在微信中给 bot 发送 /bind'

    def start_ws_authorization(self, owner_id: str, client_ip: str,
                               request_id: str, binding_params: Dict[str, Any],
                               old_ip: Optional[str] = None) -> bool:
        """发起授权 — WS 路径：同 HTTP（带 request_id）"""
        im_token = str(binding_params.get('im_token') or '')
        if not im_token:
            return False
        return not self._register_pending(owner_id, im_token, binding_params,
                                         client_ip, request_id=request_id)

    def _register_pending(self, owner_id: str, im_token: str,
                          binding_params: Dict[str, Any], client_ip: str,
                          callback_url: str = '',
                          request_id: str = '') -> str:
        """登记等待 + 建流（挑战登记顺序契约）

        顺序：入容器（容量满同步失败，不动流）→ 挂 deadline 定时器 →
        ensure 建流 → 失败撤销

        Returns:
            '' 成功；否则失败原因文案（HTTP 路径直达用户，WS 路径
            只判非空）
        """
        from platforms.wechat_bind_registry import PendingRegistration
        self._ensure_coordinator()
        key = request_id or str(uuid.uuid4())
        pending = PendingRegistration(
            owner_id, key, im_token, binding_params, client_ip,
            callback_url=callback_url, request_id=request_id)
        if not self._bind_registry.register(pending):
            return ('bind_challenge_failed: too many pending '
                    'registrations. 请稍后重试')
        self._bind_registry.spawn_deadline_timer(pending)
        _, status = self._ensure_listener(owner_id, im_token)
        if status in ('owner_conflict', 'stopping'):
            self._bind_registry.discard(owner_id, pending)
            logger.warning("[wechat] ensure listener failed for %s: %s",
                           owner_id[:16], status)
            if status == 'owner_conflict':
                # 同 token 已被其他 owner 占用（凭据冒用/泄露）——明确
                # 告知，真主人重扫码换新凭据即恢复
                return ('bind_challenge_failed: token occupied by another '
                        'owner. 凭据已被其他账号占用，如非你本人操作'
                        '请重新扫码获取新凭据')
            return ('bind_challenge_failed: too many pending '
                    'registrations. 请稍后重试')
        # 同 token 挑战（复用正式流）→ 抢注通知（原子认领——与
        # 发布后的补通知并发时防同一挑战重复告警）
        if self._listeners.get_primary(owner_id) == token_fingerprint(im_token) \
                and self._bind_registry.claim_takeover_notice(owner_id, im_token):
            self._notify_takeover_attempt(owner_id)
        return ''

    def _notify_takeover_attempt(self, owner_id: str) -> None:
        """同 token 抢注告知 owner（im_token 泄露的可见性），经本地原语直发"""
        timeout_min = BIND_PENDING_TIMEOUT_SEC // 60
        try:
            self.send_message(
                'text',
                f'⚠️ 检测到新终端正在使用相同凭据注册。如非你本人操作请忽略，'
                f'不发送 /bind 它将在 {timeout_min} 分钟后自动失效。',
                owner_id)
        except Exception:
            logger.exception('[wechat] takeover notify failed')

    def _ensure_coordinator(self) -> None:
        """懒建协调器 + 等待容器 + 完成链（持锁，一次性）"""
        with self._bind_registry_lock:
            if self._coordinator is not None:
                return
            from platforms.wechat_dispatch import DispatchCoordinator
            self._bind_registry = WeChatBindRegistry()
            self._coordinator = DispatchCoordinator(
                self._listeners, self._bind_registry,
                self._long_poll_store,
                parse_message=self._parse_message,
                message_handler_getter=lambda: self._message_handler,
                reply_on_stream=self.reply_on_stream,
                quota_restore=self._restore_reply_quota)
            from handlers.wechat.registration import completion_handler
            self._coordinator.set_completion_handler(completion_handler)
            # 流回收与补通知经协调器（回收含原子重验）
            self._bind_registry.on_stream_reclaim = \
                self._coordinator.reclaim_stream
            self._coordinator.set_takeover_notifier(
                self._notify_takeover_attempt)

    def _ensure_listener(self, owner_id: str, im_token: str
                         ) -> Tuple[Any, str]:
        """建流委托（回调注入协调器）"""
        fp = token_fingerprint(im_token)
        cursor = ''
        if self._long_poll_store:
            cursor = self._long_poll_store.get_cursor(owner_id, fp)
        self._ensure_coordinator()
        coordinator = self._coordinator
        return self._listeners.ensure(
            owner_id, im_token, cursor,
            on_message=coordinator.on_message,
            on_error=coordinator.on_error,
            on_exit=self._listeners.on_exit_cleanup,
            on_cursor=self._on_listener_cursor)

    def _on_listener_cursor(self, listener: TokenListener,
                            cursor: str) -> None:
        """游标落盘（配流键）"""
        if self._long_poll_store is None:
            return
        self._long_poll_store.save_cursor(
            listener.owner_id, cursor, token_fp=listener.token_fp)

    def reply_on_stream(self, listener: TokenListener, text: str) -> None:
        """经来源流直发（注册交互的唯一发送口——ACK/指引/裁决文案；
        自带该流的 context）

        注册短文案不分片、不换发提醒（协议文案必须原样发出），其余
        与业务发送同一条原语（_push_message）——配额同口径计数。
        """
        ctx = self.stream_context(listener, listener.owner_id)
        if not ctx:
            logger.warning("[wechat] no context on stream, cannot reply "
                           "(owner=%s fp=%s..)", listener.owner_id[:16],
                           listener.token_fp[:8])
            return
        try:
            ok, err = self._push_message(
                listener, listener.owner_id, text, ctx,
                split=False, allow_notice=False)
        except Exception:
            logger.exception("[wechat] reply on stream failed")
            return
        if not ok:
            logger.warning("[wechat] reply on stream failed: %s", err)

    def _restore_reply_quota(self, listener: TokenListener) -> None:
        """入站重置回复配额计数（on_message 编排点回调）"""
        self._quota.restore((listener.owner_id, listener.token_fp))

    def dispatch_inbound(self, listener: TokenListener,
                         msg: Dict[str, Any]) -> None:
        """消息编排委托（协调器单点——测试直调入口）"""
        self._ensure_coordinator()
        self._coordinator.on_message(listener, msg)

    def get_pending_registrations(self, owner_id: str) -> List[Any]:
        """读未过期的注册等待"""
        if self._bind_registry is None:
            return []
        return self._bind_registry.get_active(owner_id)

    def cancel_registration_wait(self, owner_id: str, request_id: str) -> None:
        """WS pending 终止时取消对应等待（挂点语义见 base.py）。

        查两处：等待容器（未裁决的等待）与完成中（已裁决、auth_ok
        已发但客户端断连——取消入口只扫 pending 会漏掉赢家）"""
        if self._bind_registry is None or self._coordinator is None:
            return
        for pending in self._bind_registry.get_active(owner_id):
            if pending.request_id == request_id:
                self._bind_registry.discard(owner_id, pending)
                self._bind_registry.notify_expired(
                    pending, 'ws connection gone')
                self._coordinator.reclaim_stream(owner_id, pending.im_token)
                return
        # 完成中的赢家断连（auth_ok 已发、ACK 不会再到）——释放
        # 保留态 + 回收流（客户端会重连重新注册）
        cpl = self._bind_registry.pop_completing_by_request(
            owner_id, request_id)
        if cpl is not None:
            self._bind_registry.release_completing(cpl, success=False)

    def release_registration(self, completing: Any,
                             success: bool) -> None:
        """完成中释放（完成链收尾经此口——幂等，失败触发流回收）"""
        if self._bind_registry is not None:
            self._bind_registry.release_completing(completing, success)

    def can_commit_registration(self, owner_id: str,
                                request_id: str) -> bool:
        """该注册的完成资格是否仍有效（通用 ack 链落盘前复查挂点
        ——False 则跳过 upsert/发布/signal）。资格判定的完整契约见
        bind_registry.is_registration_revoked；容器未初始化放行
        （测试态）"""
        if self._bind_registry is None:
            return True
        return not self._bind_registry.is_registration_revoked(
            owner_id, request_id)

    def signal_completing_ack(self, owner_id: str,
                              request_id: str) -> None:
        """WS ack 链完成时唤醒等待者（按 request_id 精确匹配；基类
        声明默认 no-op，本覆盖经 registry 精确唤醒，无匹配则 no-op）"""
        if self._bind_registry is None:
            return
        self._bind_registry.signal_completing_ack(owner_id, request_id)

    def setup_gateway(self, owner_id: str,
                      binding_params: Optional[Dict[str, Any]] = None) -> bool:
        """注册/续期完成链入口：ensure 建流 + 发布正式身份。

        返回是否发布成功——失败（凭据缺失/流退出中）时 ack 链不
        signal 等待者（v9：等待者按超时走失败文案，不会被死流
        的迟到 ack 唤醒发成功文案）"""
        im_token = str((binding_params or {}).get('im_token') or '')
        if not im_token:
            logger.warning("[wechat] setup_gateway: no im_token for owner %s",
                           owner_id[:16])
            return False
        self._ensure_coordinator()
        _, status = self._ensure_listener(owner_id, im_token)
        if status in ('owner_conflict', 'stopping'):
            logger.warning("[wechat] setup_gateway: ensure %s for owner %s",
                           status, owner_id[:16])
            return False
        return self._coordinator.publish_primary(owner_id, im_token)

    def teardown_gateway(self, owner_id: str) -> None:
        """解绑前拆除该 owner 的全部流（3.8，与 setup 对称）"""
        self._listeners.teardown_all(owner_id)

    # ------------------------------------------------------------------
    # 入站解析（D2 / D3）
    # ------------------------------------------------------------------

    def parse_event(self, raw: Dict[str, Any]) -> Optional[IMEvent]:
        """iLink 消息 → IMEvent（单 owner 测试路径；生产经协调器）"""
        owners = list(self._listeners.all_owners())
        if len(owners) != 1:
            return None
        return self._parse_message(raw, owners[0])

    def _parse_message(self, raw: Dict[str, Any],
                       owner_id: str) -> Optional[IMEvent]:
        """解析单条 iLink 消息：message_id 精确路由（D3）"""
        sender_id = str(raw.get('from_user_id', ''))
        if not sender_id:
            return None
        text, _ref_text = parse_message_text(raw)
        event = IMEvent(IMEventKind.MESSAGE)
        event.raw = raw
        event.owner_id = owner_id
        event.sender_open_id = sender_id
        event.sender_id_values = [sender_id]
        event.chat_type = 'p2p'
        event.text = text
        event.message_id = str(raw.get('message_id', ''))

        ref_msg_id = self._extract_ref_msg_id(raw)
        if ref_msg_id:
            event.parent_id = ref_msg_id
            msg_store = MessageSessionStore.get_instance()
            if msg_store:
                record = msg_store.get(f'{owner_id}:{ref_msg_id}')
                if not record:
                    event.match_status = 'none'
                if record:
                    event.match_status = 'ok'
                    event.session_id = record.get('session_id', '')
                    event.project_dir = record.get('project_dir', '')
                    event.request_id = record.get('request_id', '')
                    record_type = record.get('type', '')
                    event.anchor_type = record_type
                    action = TEXT_DECISION_MAP.get(
                        (text or '').strip().lower(), '')
                    if action and record_type == 'permission':
                        decision = IMEvent(IMEventKind.DECISION)
                        decision.raw = raw
                        decision.owner_id = owner_id
                        decision.sender_open_id = sender_id
                        decision.sender_id_values = [sender_id]
                        decision.chat_type = 'p2p'
                        decision.text = text
                        decision.message_id = event.message_id
                        decision.parent_id = ref_msg_id
                        decision.session_id = event.session_id
                        decision.project_dir = event.project_dir
                        decision.request_id = event.request_id
                        decision.anchor_type = record_type
                        decision.match_status = 'ok'
                        decision.action_value = {
                            'action': action,
                            'request_id': event.request_id,
                        }
                        return decision
        return event

    @staticmethod
    def _extract_ref_msg_id(raw: Dict[str, Any]) -> str:
        """提取被引用消息的 msg_id（遍历 item_list——引用可在任意项）"""
        for item in raw.get('item_list', []) or []:
            if not isinstance(item, dict):
                continue
            ref_msg = item.get('ref_msg')
            if not isinstance(ref_msg, dict):
                continue
            inner = ref_msg.get('message_item') or {}
            msg_id = inner.get('msg_id', '')
            if msg_id:
                return str(msg_id)
        return ''

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def set_message_handler(self, handler: Callable[[IMEvent], None]) -> None:
        """注册入站消息回调（业务层接线）"""
        self._message_handler = handler

    def initialize_runtime(self, runtime_dir: str) -> bool:
        """启动初始化：按角色初始化平台 store，不建流（凭据等注册）"""
        from handlers.wechat import handle_event
        from config import GATEWAY_URL, IS_CALLBACK_BACKEND
        self.set_message_handler(handle_event)

        self._runtime_dir = runtime_dir
        if GATEWAY_URL:
            WeChatTokenStore.initialize(runtime_dir)
        if not IS_CALLBACK_BACKEND:
            self._long_poll_store = WeChatLongPollStore.initialize(runtime_dir)
        return True

    def shutdown_runtime(self) -> None:
        """停止全部流（含占位与空桶清理）"""
        for owner in self._listeners.all_owners():
            self._listeners.teardown_all(owner)

    def cleanup_expired_data(self) -> int:
        """微信自有 store 无过期概念，暂无需要清理的数据"""
        return 0
