"""微信消息编排协调器——dispatch 单点 + 裁决 + 完成 + 流回收

wechat_adapter 持有并全权委托本类——消息编排、终态协调与回调注入
集中在此（流容器的锁协议在 ListenerRegistry，等待/裁决的锁在
WeChatBindRegistry——本类只做编排，不持有锁）。

核心接口（ListenerRegistry 的公开接口经本类收口）：
- on_message(listener, msg)  —— dispatch_inbound（唯一编排点）
- on_error(listener, resp)  —— 错误策略（正式退避/挑战终态）
- reclaim_stream(owner, token) —— 生命周期规则 b（含原子重验）
- publish_primary(owner, token) —— 正式身份发布点（原子校验）
- set_completion_handler(handler) —— 完成链注入（后台执行）
- set_takeover_notifier(notifier) —— 抢注通知注入（发布后补通知）

终态资格模型（v9：一个等待点定终态）：
- 提交资格 = 活着的验证来源流 + 活着的 WS pending。撤销收口：
  完成链失败/超时（registration._finish_failed→cut_ws_pending）
  、验证来源流错误终态（on_error → registry.mark_source_dead +
  cut_completions_ack_channel）、断连（cancel_registration_wait）
- 成功宣布只在 WS ack 链一处，按 request_id 精确唤醒等待者
  （completion_handler 阻塞在 CompletingRegistration.wait_ack）

锁协议（一处收口）：
- 角色读取/身份发布/回收重验共享 ListenerRegistry 容器锁的短临界区
  （经 arbitrate_error / publish_primary / conditional_teardown 的
  锁内原子入口，不嵌套加锁）
- 完成链后台执行（轮询线程不获取 owner 闩；WS 完成链在后台阻塞
  等 ack，15s 超时定终态）
- 裁决同步段的流回收经投递（不在轮询线程持闩 teardown）
"""

import logging
import threading
from typing import Any, Callable, Dict, Optional

from platforms.wechat_bind_registry import (
    BIND_WAIT_HINT, FRESHNESS_RETRY_REPLY, NO_PENDING_BIND_REPLY,
)
from platforms.wechat_listener_registry import (
    ListenerRegistry, TokenListener, token_fingerprint,
)

logger = logging.getLogger(__name__)


class DispatchCoordinator(object):
    """消息编排 + 生命周期协调（adapter 全权委托）"""

    def __init__(self, listeners: ListenerRegistry,
                 bind_registry: Any,
                 long_poll_store: Any,
                 parse_message: Callable,
                 message_handler_getter: Callable[[], Optional[Callable]],
                 reply_on_stream: Callable,
                 quota_restore: Optional[Callable] = None) -> None:
        """
        Args:
            listeners: ListenerRegistry（流容器——角色/身份/teardown 经它）
            bind_registry: WeChatBindRegistry（等待/裁决/完成中）
            long_poll_store: WeChatLongPollStore（context/cursor 配流键）
            parse_message: adapter._parse_message（业务事件解析）
            message_handler_getter: 取当前 message_handler（惰性——
                initialize_runtime 后才有）
            reply_on_stream: 经来源流回复的发送函数（adapter 注入，
                自带 context 查询与发送）
            quota_restore: 入站重置回复配额计数的回调（adapter 注入；
                None = 测试直构免配额）
        """
        self._listeners = listeners
        self._registry = bind_registry
        self._store = long_poll_store
        self._parse_message = parse_message
        self._get_handler = message_handler_getter
        self._reply = reply_on_stream
        self._quota_restore = quota_restore
        self._completion_handler: Optional[Callable] = None
        # adapter 注入的抢注通知（publish 后的补通知用）
        self._takeover_notifier: Optional[Callable] = None
        # 转正顶替的旧流回收队列标记（防重复投递）
        self._reclaim_queued: set = set()
        self._reclaim_lock = threading.Lock()

    def set_completion_handler(self, handler: Callable) -> None:
        """完成链注入（adapter._ensure_coordinator 时调）"""
        self._completion_handler = handler

    def set_takeover_notifier(self, notifier: Callable) -> None:
        """抢注通知注入（adapter._ensure_coordinator 时调——发布后
        补通知用，后台执行）"""
        self._takeover_notifier = notifier

    # ------------------------------------------------------------------
    # 消息编排（单点）
    # ------------------------------------------------------------------

    def on_message(self, listener: TokenListener,
                   msg: Dict[str, Any]) -> None:
        """dispatch_inbound：所有 iLink 消息的唯一编排点

        分支表：非 owner/非文本丢弃；/bind → 裁决；正式流闲聊 → 修复
        指引或业务全链；挑战流闲聊 → 注册指引
        """
        owner_id = listener.owner_id
        peer_id = str(msg.get('from_user_id', ''))
        text_raw = msg.get('item_list') and \
            _msg_text(msg) or ''
        text = text_raw.strip()
        # 到达日志
        logger.info("[wechat] inbound: owner=%s stream=%s from=%s text=%r",
                    owner_id[:16],
                    'primary' if self._is_primary(listener) else 'challenge',
                    peer_id[:16], text[:60])
        # 归属校验：非 owner 的消息不进入任何分支
        if peer_id != owner_id:
            return
        # context 落盘（配流键）
        ctx = str(msg.get('context_token', '') or '')
        if ctx and self._store is not None:
            self._store.save_context_token(
                owner_id, peer_id, ctx, token_fp=listener.token_fp)
        # 回复配额恢复：上游按用户入站消息恢复（不分消息类型），影子
        # 计数在此同步——放在文本过滤前，非文本消息同样恢复
        if self._quota_restore is not None:
            self._quota_restore(listener)
        if not text:
            return   # 非文本静默

        if text == '/bind':
            self._resolve_bind(listener, msg)
            return

        if self._is_primary(listener):
            self._route_primary(listener, msg, text)
        else:
            # 挑战流：答注册指引（天然承担新 token 挑战的告知）
            self._reply(listener, BIND_WAIT_HINT)

    def _route_primary(self, listener: TokenListener, msg: Dict[str, Any],
                       text: str) -> None:
        """正式流角色分流：修复指引谓词 或 业务全链"""
        owner_id = listener.owner_id
        # 修复指引谓词（同 token 等待 + 原传输不健康——现状语义）
        has_wait = any(p.im_token == listener.im_token
                       for p in self._pending_of(owner_id))
        if has_wait and not self._gateway_healthy(owner_id):
            self._reply(listener, BIND_WAIT_HINT)
            return
        # 业务全链：解析 → handle_event
        event = self._parse_message(msg, owner_id)
        if event is None:
            return
        handler = self._get_handler()
        if handler is None:
            logger.warning("[wechat] no message handler, drop event")
            return
        try:
            handler(event)
        except Exception:
            logger.exception("[wechat] message handler failed")

    # ------------------------------------------------------------------
    # /bind 裁决 + 恒反馈
    # ------------------------------------------------------------------

    def _resolve_bind(self, listener: TokenListener, msg: Dict[str, Any]
                      ) -> None:
        """/bind 裁决（每种结果经来源流恒反馈）"""
        owner_id = listener.owner_id
        msg_time = _msg_time(msg.get('create_time_ms'))
        status, payload = self._registry.resolve_bind(
            owner_id, listener.im_token, msg_time)
        if status == 'stale':
            self._reply(listener, FRESHNESS_RETRY_REPLY)
            return
        if status != 'claimed':
            # arbitrating / no_candidate / claim_failed：恒反馈支持重试
            self._reply(listener, NO_PENDING_BIND_REPLY)
            return
        # claimed：完成链投递后台线程（HTTP 完成含 setup_gateway 需
        # owner 闩，轮询线程同步执行会成环）
        pending, completing = payload
        threading.Thread(
            target=self._run_completion_safely, daemon=True,
            name=f'wechat-bindcpl-{owner_id[:12]}',
            args=(owner_id, pending, completing, listener)
        ).start()

    def _run_completion_safely(self, owner_id: str, pending: Any,
                               completing: Any,
                               ack_stream: Any) -> None:
        """完成链执行体（后台线程）——异常走失败释放"""
        handler = self._completion_handler
        if handler is None:
            logger.error("[wechat] no completion handler")
            self._registry.release_completing(completing, success=False)
            return
        try:
            handler(owner_id, pending, completing, ack_stream)
        except Exception:
            logger.exception("[wechat] completion handler failed")
            self._registry.release_completing(completing, success=False)

    # ------------------------------------------------------------------
    # 错误策略（按流角色）
    # ------------------------------------------------------------------

    def on_error(self, listener: TokenListener,
                 resp: Dict[str, Any]) -> bool:
        """上游错误回调：正式退避 / 挑战终态

        角色读取与终态决策经 arbitrate_error 在容器锁内一次锁定，
        决策后不翻回——与身份发布互斥，迟到错误不停刚转正的流。
        """
        if not self._listeners.arbitrate_error(listener):
            logger.warning("[wechat] primary stream error (owner=%s): %s",
                           listener.owner_id[:16],
                           {k: v for k, v in resp.items() if k != 'msgs'})
            return False   # 正式流：退避重试
        # 挑战流终态。顺序是本质：资格撤销全部先于可能阻塞的网络
        # 清理——①纯内存标记（落盘前复查要看到）②原子摘 WS pending
        # （迟到 ack 无从 promote），之后才是③关其他等待的连接（网络，
        # 可阻塞）
        self._registry.mark_source_dead(
            listener.owner_id, listener.im_token)
        self._registry.cut_completions_ack_channel(
            listener.owner_id, listener.im_token)
        for pending in self._pending_of(listener.owner_id):
            if pending.im_token == listener.im_token:
                self._registry.discard(listener.owner_id, pending)
                self._registry.notify_expired(
                    pending, 'invalid im_token (upstream rejected)')
        logger.info("[wechat] challenge stream error terminal (owner=%s): %s",
                    listener.owner_id[:16],
                    resp.get('errmsg') or resp.get('errcode'))
        return True   # 终态退出

    # ------------------------------------------------------------------
    # 流回收（生命周期规则 b——含原子重验）
    # ------------------------------------------------------------------

    def reclaim_stream(self, owner_id: str, im_token: str) -> None:
        """流回收的投递口（一律后台执行，队列去重防重复投递）。
        回收条件由 ListenerRegistry.conditional_teardown 在 teardown 时
        原子重验（完整定义见其 docstring）。

        后台执行的必要性：回收含 teardown 的 join（在途 get_updates
        最长 35s+），同步执行会卡住调用方关键路径——publish 路径
        同步回收旧流会把成功 signal 拖到完成链 15s 超时之后
        （注册实际成功却误报确认超时）
        """
        key = (owner_id, im_token)
        with self._reclaim_lock:
            if key in self._reclaim_queued:
                return
            self._reclaim_queued.add(key)
        threading.Thread(
            target=self._reclaim_async, daemon=True,
            name=f'wechat-reclaim-{owner_id[:12]}',
            args=(owner_id, im_token)).start()

    def _reclaim_async(self, owner_id: str, im_token: str) -> None:
        key = (owner_id, im_token)
        try:
            self._reclaim_now(owner_id, im_token)
        finally:
            with self._reclaim_lock:
                self._reclaim_queued.discard(key)

    def _reclaim_now(self, owner_id: str, im_token: str) -> None:
        """回收执行体（后台或非轮询线程上下文）"""
        fp = token_fingerprint(im_token)
        # conditional_teardown：闩+锁内原子重验（角色锁内置；等待/
        # 完成中经惰性回调闩内重查——快照过期会误停）
        reclaimed = self._listeners.conditional_teardown(
            owner_id, fp,
            has_pending_fn=lambda: self._registry.has_pending_for(
                owner_id, im_token),
            has_completing_fn=lambda: self._registry.has_completing_for(
                owner_id, im_token))
        if reclaimed:
            logger.info("[wechat] challenge stream reclaimed (owner=%s "
                        "token=%s..)", owner_id[:16], fp[:12])

    # ------------------------------------------------------------------
    # 身份发布（原子校验）
    # ------------------------------------------------------------------

    def publish_primary(self, owner_id: str, im_token: str) -> bool:
        """发布正式身份（WS ack 链 promote 后 / HTTP setup 内调）

        发布是容器锁内的原子校验（在位+非 stopping+未标记错误退出，
        与 arbitrate_error 互斥）——退出中的流不参与转正。发布成功
        后补发漏通知的同 token 抢注、回收其他挑战流。等待者唤醒不在
        此处：ack 链按 request_id 精确 signal，此处按 owner 广播会把
        别的连接的 ack 误当本挑战的确认。

        Returns:
            True 发布成功；False 流已不在/退出中——注册已落盘不受
            影响，正式身份待重连自愈（ack 链记 ERROR 不唤醒等待者，
            等待方按超时走失败文案）
        """
        fp = token_fingerprint(im_token)
        if not self._listeners.publish_primary(owner_id, fp):
            logger.error("[wechat] publish on dead stream for %s "
                         "(fp=%s..)——skip, await reconnect",
                         owner_id[:16], fp[:12])
            return False
        # 补发抢注通知与旧流回收都投后台——两者含网络发送/teardown
        # join，内联在 publish→signal 关键路径上会把成功确认拖过
        # 完成链 15s 窗口（误报超时）
        threading.Thread(
            target=self._notify_late_takeover, daemon=True,
            name=f'wechat-takeover-{owner_id[:12]}',
            args=(owner_id, im_token)).start()
        for listener in self._listeners.iter_owner_listeners(owner_id):
            if listener.token_fp != fp:
                self.reclaim_stream(owner_id, listener.im_token)
        return True

    def _notify_late_takeover(self, owner_id: str, im_token: str) -> None:
        """发布后补检查同 token 未通知的挑战（冷启动先到路径，
        后台执行——通知发送是网络动作；原子认领防与登记路径双发）"""
        notifier = self._takeover_notifier
        if notifier is None:
            return
        if self._registry.claim_takeover_notice(owner_id, im_token):
            notifier(owner_id)

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    def _is_primary(self, listener: TokenListener) -> bool:
        """流角色判定（容器锁内——get_primary 已含）"""
        return self._listeners.get_primary(
            listener.owner_id) == listener.token_fp

    def _pending_of(self, owner_id: str) -> list:
        return self._registry.get_active(owner_id)

    def _gateway_healthy(self, owner_id: str) -> bool:
        """原 callback 传输健康（HTTP binding 无 ws 前缀即健康）"""
        from stores.binding_store import BindingStore
        store = BindingStore.get_instance()
        binding = store.get(owner_id) if store else None
        if not binding:
            return False
        if not str(binding.get('callback_url', '')).startswith(
                ('ws://', 'wss://')):
            return True
        from services.ws_registry import WebSocketRegistry
        registry = WebSocketRegistry.get_instance()
        return bool(registry and registry.is_authenticated(owner_id))


def _msg_time(raw: Any) -> int:
    """消息时间的守卫解析：非法值（非数字字符串等）按缺失处理
    （0 → 新鲜度拒绝）——宁拒勿纵，异常不得静默吞掉 /bind 反馈"""
    try:
        return int(raw or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _msg_text(msg: Dict[str, Any]) -> str:
    """提取消息文本（ilink 的 parse_message_text 轻量前置）"""
    from platforms.wechat_ilink_client import parse_message_text
    return parse_message_text(msg)[0]
