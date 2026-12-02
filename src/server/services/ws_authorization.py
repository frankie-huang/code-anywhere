"""WebSocket 注册授权会话编排

与 ws_registry 的分工：registry 是连接状态容器（pending / authenticated
的状态存取），本模块是授权流程的编排（发起、完成、确认、终止）。
调用方：ws_handler（隧道协议层——认证分发与消息循环）、平台授权事件
入口（裁决结果落流）、WeChatBindRegistry（等待终态回收）。

流程全景：
    enter_authorization_flow / renew_handshake  发起（首绑/换绑/续期），
      返回 request_id 由协议层进消息循环维持心跳
      → 平台授权等待（adapter.start_*，交互方式平台自定义）
      → complete_ws_authorization               裁决通过 → 发 auth_ok
      → ack_ws_authorization                    客户端 ack → 落盘 + promote
      → abort_ws_authorization                  终止（超时/断连/被替代）
"""

import json
import logging
import socket
import threading
from typing import Any, Dict, Optional

from platforms import get_im_adapter
from services.cooldown import CooldownStore
from stores.binding_store import BindingStore
from utils.ws_protocol import ws_send_close, ws_send_text

logger = logging.getLogger(__name__)

# ack 提交段（promote+upsert）的 per-owner 串行锁：promote 内的旧连接
# 清理可阻塞数秒，同 owner 并发续期 ack 的落盘若不串行，会越过连接
# 顶替乱序（binding 留旧连接的 token）
_ACK_LOCKS: Dict[str, threading.Lock] = {}
_ACK_LOCKS_GUARD = threading.Lock()


def _ack_serial_lock(owner_id: str) -> threading.Lock:
    """取该 owner 的 ack 串行锁（懒建）"""
    with _ACK_LOCKS_GUARD:
        if owner_id not in _ACK_LOCKS:
            _ACK_LOCKS[owner_id] = threading.Lock()
        return _ACK_LOCKS[owner_id]


def send_auth_ok(sock: 'socket.socket', auth_token: str) -> None:
    """通过 WebSocket 发送 auth_ok 消息（含平台附加字段，飞书为 bot_open_id）

    WS 模式首次授权和续期重连共用此函数，确保 auth_ok 消息格式一致。
    """
    auth_ok_data = {
        'type': 'auth_ok',
        'auth_token': auth_token
    }
    auth_ok_data.update(get_im_adapter().get_gateway_metadata())
    msg = json.dumps(auth_ok_data)
    ws_send_text(sock, msg)


def renew_handshake(sock: socket.socket, owner_id: str, client_ip: str,
                    binding_params: Dict[str, Any], registry: Any,
                    log_tag: str = 'Renewal') -> Optional[str]:
    """续期（token 匹配重连）的应用层认证握手

    生成 token → pending 暂存 → 发 auth_ok。binding_params 在服务端
    暂存（pending_binding_params），auth_ok_ack 后经 ack_ws_authorization
    完成 BindingStore upsert——不经过卡片 value 往返，凭据字段不会丢失。

    Returns:
        request_id（调用方据此进消息循环等 auth_ok_ack）；失败路径已
        关闭连接，返回 None
    """
    from services.auth_token import generate_auth_token

    auth_secret = get_im_adapter().get_auth_secret(binding_params)
    if not auth_secret:
        # 密钥缺失（如平台凭据未配置）时拒绝注册：空密钥签出的 token
        # 任何人可伪造，与 HTTP 路径 _process_registration 的检查对齐
        logger.error("[ws/tunnel] %s aborted: platform auth secret empty for %s",
                     log_tag, owner_id)
        ws_send_close(sock, 1011, 'server configuration error')
        return None
    new_token = generate_auth_token(auth_secret, owner_id)

    # 添加到 pending 并暂存 auth_token 和绑定参数，
    # 旧连接保持不动（继续路由请求），auth_ok_ack 后由 promote_pending 原子替换
    request_id = registry.add_pending(owner_id, sock, client_ip)
    if not request_id:
        ws_send_close(sock, 1008, 'too many pending connections')
        return None
    registry.set_pending_auth_token(owner_id, request_id, new_token)
    pending_params = dict(binding_params)
    pending_params['client_ip'] = client_ip
    registry.set_pending_binding_params(owner_id, request_id, pending_params)

    # 发送新 token，等待消息循环中的 auth_ok_ack 完成认证
    send_auth_ok(sock, new_token)

    logger.info("[ws/tunnel] %s for %s", log_tag, owner_id)
    return request_id


def enter_authorization_flow(sock: 'socket.socket', owner_id: str,
                             client_ip: str,
                             binding_params: Dict[str, Any], registry: Any,
                             old_ip: Optional[str] = None) -> Optional[str]:
    """授权等待流：登记 pending + 发起平台授权

    交互差异收敛在 adapter.start_ws_authorization——结果由平台事件
    入口处理（裁决通过后调 complete_ws_authorization，拒绝/终止走
    abort_ws_authorization）。同 owner 多个授权请求 pending 并存，
    谁先通过谁赢。

    Args:
        old_ip: 换绑场景的旧终端 IP（None=首绑；''=旧 IP 未知也算换绑）

    Returns:
        request_id（调用方据此进消息循环维持心跳等裁决）；失败路径已
        关闭连接，返回 None
    """
    if not CooldownStore.get_instance().check(owner_id):
        logger.warning("[ws/tunnel] Authorization cooldown for %s, rejecting",
                       owner_id[:16])
        ws_send_close(sock, 1008, 'too many requests')
        return None
    request_id = registry.add_pending(owner_id, sock, client_ip)
    if not request_id:
        ws_send_close(sock, 1008, 'too many pending connections')
        return None
    pending_params = dict(binding_params)
    pending_params['client_ip'] = client_ip   # auth_ok_ack 落盘来源 IP
    registry.set_pending_binding_params(owner_id, request_id, pending_params)

    delivered = get_im_adapter().start_ws_authorization(
        owner_id, client_ip, request_id, binding_params, old_ip=old_ip)
    if not delivered:
        # 未送达（凭据缺失等）：移除登记并关连接，客户端退避重连——
        # 直接进消息循环会挂到 registry 600s 清理，auth_error/stop 令
        # 客户端永久停止重连
        registry.remove_pending(owner_id, request_id)
        ws_send_close(sock, 1008, 'authorization not deliverable')
        return None
    # 送达才占冷却（凭据缺失/发送失败不占冷却）
    CooldownStore.get_instance().set(owner_id)
    return request_id


def claim_ws_winner(owner_id: str, request_id: str,
                    binding_params: Dict[str, Any]) -> str:
    """WS 赢家的原子认领：生成 token → prepare_authorization（锁内设
    token 并摘除其他 pending 连接——输家 WS 侧在此刻被一并清理，其后
    的 abort 对已摘连接幂等）。

    供「验证在平台侧完成、完成链稍后走」的调用方（如微信 /bind）在
    不可逆动作（ACK / 停输家）之前先行认领；认领过的 pending 已锁内
    暂存 token，后续 complete_ws_authorization 会复用而不重放 prepare。

    Returns:
        认领的 auth_token（完成链复用）；'' 表示赢家连接已断（registry
        未初始化 / pending 不在 / prepare 失败），调用方按失败终态处理
    """
    try:
        from services.auth_token import generate_auth_token
        from services.ws_registry import WebSocketRegistry
        from platforms import get_im_adapter
        registry = WebSocketRegistry.get_instance()
        if not registry:
            return ''
        auth_secret = get_im_adapter().get_auth_secret(binding_params)
        auth_token = generate_auth_token(auth_secret, owner_id)
        if not registry.prepare_authorization(
                owner_id, request_id, auth_token, dict(binding_params)):
            return ''
        return auth_token
    except Exception:
        logger.exception("[ws/tunnel] ws winner claim failed")
        return ''


def complete_ws_authorization(owner_id: str, request_id: str,
                              binding_params: Dict[str, Any],
                              auth_token: str = '') -> str:
    """完成 WS 注册授权的通用链（平台授权事件入口在裁决通过后调用）

    生成 token（预生成则复用——认领时 prepare 进 registry 的 token
    不可重生成替代：token 含秒级时间戳，重生成不保证一致，而认领
    与完成必须给客户端同一个 token）→ prepare_authorization → 发
    auth_ok，客户端 ack 后走现有 auth_ok_ack 处理完成注册。

    调用方可能已先行认领（微信经 claim_ws_winner 原子认领赢家后再走
    本链）：认领过的 pending 已锁内暂存 auth_token，直接复用并跳过
    prepare——prepare 每次都会清其他 pending，重放会把认领与发
    auth_ok 之间新登记的无关请求当输家误停（replaced 令其永久停止
    重连）。auth_ok 送达后的用户回执（更新授权卡片 / 发 ACK 文本）
    由各平台事件入口按结果码自行构造。

    Returns:
        'ok' — auth_ok 已发出；
        'connection_gone' — pending 连接已不在（断开/超时/被清理）；
        'registry_gone' — WS registry 未初始化；
        'secret_missing' — 平台密钥未配置（空密钥签的 token 可伪造）；
        'send_failed' — 发送 auth_ok 失败（连接异常）
    """
    from services.ws_registry import WebSocketRegistry
    registry = WebSocketRegistry.get_instance()
    if not registry:
        logger.warning("[ws/tunnel] Registry gone, cannot complete for %s",
                       owner_id[:16])
        return 'registry_gone'
    pending_sock = registry.get_pending(owner_id, request_id)
    if pending_sock is None:
        logger.info("[ws/tunnel] Authorization result for %s dropped "
                    "(connection gone)", owner_id[:16])
        return 'connection_gone'
    claimed_token = registry.get_pending_auth_token(owner_id, request_id)
    if claimed_token:
        # 已认领（调用方先行 prepare）：复用认领 token，不重放 prepare
        auth_token = claimed_token
    elif not auth_token:
        auth_secret = get_im_adapter().get_auth_secret(binding_params)
        if not auth_secret:
            # 密钥缺失时拒绝：空密钥签出的 token 任何人可伪造，与续期
            # 路径 renew_handshake 的检查对齐
            logger.error("[ws/tunnel] Authorization aborted: platform auth "
                         "secret empty for %s", owner_id[:16])
            return 'secret_missing'
        from services.auth_token import generate_auth_token
        auth_token = generate_auth_token(auth_secret, owner_id)
    if not claimed_token and not registry.prepare_authorization(
            owner_id, request_id, auth_token, dict(binding_params)):
        logger.info("[ws/tunnel] Authorization result for %s dropped "
                    "(connection gone)", owner_id[:16])
        return 'connection_gone'
    logger.info("[ws/tunnel] Authorization passed for %s, sending auth_ok",
                owner_id[:16])
    try:
        send_auth_ok(pending_sock, auth_token)
    except Exception as e:
        logger.error("[ws/tunnel] Failed to send auth_ok for %s: %s",
                     owner_id[:16], e)
        return 'send_failed'
    return 'ok'


def ack_ws_authorization(owner_id: str, request_id: str,
                         registry: Any) -> bool:
    """处理客户端 auth_ok_ack：升级连接 + 落盘注册（两阶段第二阶段）

    先 promote 再落盘：promote 是 registry 锁内的原子胜负判定——
    与该 pending 的拆除（微信超时终态的 remove_pending 等）先到
    先得：拆除先到则 promote 失败、本注册作废不落盘（失败终态
    不会覆盖 binding）；promote 先到则注册成立，拆除幂等 no-op。
    落盘失败不回滚升级：binding 保持旧值，客户端持新 token 重连
    不匹配时走重新注册自愈。

    promote 与 upsert 同段持 per-owner ack 锁：promote 内的旧连接
    清理可阻塞数秒，若无锁串行，并发续期 ack 的落盘会越过连接
    顶替乱序（binding 留旧连接的 token，与当前连接不一致）。

    Returns:
        True 表示完成 pending→authenticated 升级（消息循环据此翻转
        is_pending，防升级后断连误入 pending 清理分支）
    """
    auth_token = registry.get_pending_auth_token(owner_id, request_id)
    if not auth_token:
        logger.warning("[ws/tunnel] Received auth_ok_ack but no pending auth_token for %s, request_id=%s", owner_id, request_id)
        return False
    # 暂存数据随 promote 锁内摘除，先读出
    binding_params = registry.get_pending_binding_params(owner_id, request_id)

    with _ack_serial_lock(owner_id):
        # 原子升级（胜负判定）：失败=连接已被拆/不在，注册作废不落盘
        if not registry.promote_pending(owner_id, request_id, auth_token):
            logger.warning("[ws/tunnel] Received auth_ok_ack but "
                           "promote_pending failed for %s (pending gone)",
                           owner_id)
            return False
        logger.info("[ws/tunnel] Received auth_ok_ack, connection promoted for %s, request_id=%s", owner_id, request_id)

        # 落盘前复查完成资格（promote 内的旧连接清理可阻塞数秒，
        # 期间资格可能已撤销——撤销的注册不得落盘；基类默认放行）
        if not get_im_adapter().can_commit_registration(
                owner_id, request_id):
            logger.warning("[ws/tunnel] Verification source dead before "
                           "persist for %s, skip upsert/publish",
                           owner_id[:16])
            return True   # 连接已升级（客户端可用），注册不落盘不发布
        # 落盘：失败不回滚升级（binding 保持旧值，重连重试），但
        # persisted=False——后续不能据此起 IM 连接，会用旧凭据
        persisted = False
        if binding_params:
            store = BindingStore.get_instance()
            if store and store.upsert(owner_id, 'ws://tunnel', auth_token,
                                      binding_params.get('client_ip', ''),
                                  binding_params=binding_params):
                persisted = True
            else:
                logger.error("[ws/tunnel] Persist binding failed for %s (store missing or upsert failed)", owner_id)

    # setup/signal 在 ack 锁外（慢动作不占锁——同 owner 的下一个
    # ack 不必等本方建流发布完成）
    if persisted:
        # 隧道已升级且注册已落盘，才启动网关侧 IM 连接——顺序不能
        # 反：Long-Poll 收到的消息要经这条隧道转发，未升级先收会
        # 丢消息；promote 失败也不该起客户端，徒增无下游的连接。
        # setup 失败不影响已完成的注册，重连会重试
        try:
            adapter = get_im_adapter()
            # 注册参数整体交平台（凭据字段由 adapter 自取，随请求
            # 内存流转，不落盘）。setup 内含正式身份发布，返回
            # 是否发布成功——失败（流退出中）不 signal 等待者，
            # 等待方按超时走失败文案
            published = adapter.setup_gateway(owner_id, binding_params)
            if published is False:
                logger.error("[ws/tunnel] setup/publish rejected "
                             "for %s (stream exiting?)", owner_id[:16])
            else:
                # 落盘+promote+发布均成，按 request_id 精确唤醒该
                # 注册的完成链等待者发成功文案（按 owner 广播会把
                # 同 owner 其他连接的 ack 误当本挑战的确认）
                adapter.signal_completing_ack(owner_id, request_id)
        except Exception as e:
            logger.error("[ws/tunnel] setup_gateway failed for %s: %s", owner_id, e)
    return True   # 已升级：调用方翻转 is_pending


def cut_ws_pending(owner_id: str, request_id: str) -> None:
    """原子断 ack 提交通道：锁内摘除 WS pending，摘到的连接才关
    （幂等，连接已不在则 no-op）。

    必须以 remove_pending 的返回值为准——先取 socket 引用再删的两步
    之间连接可能已被 ack 链 promote 升级，对升级后的连接发 close 会
    关掉成功的注册连接。客户端按 1008 退避重连重新注册
    """
    from services.ws_registry import WebSocketRegistry
    registry = WebSocketRegistry.get_instance()
    if not registry:
        return
    sock = registry.remove_pending(owner_id, request_id)
    if sock is not None:
        ws_send_close(sock, 1008, 'authorization timeout')


def abort_ws_authorization(owner_id: str, request_id: str,
                           replaced: bool = False,
                           timed_out: bool = False) -> None:
    """注册等待终止时关闭 WS pending 连接。

    一次注册由两半构成——平台的验证等待物 + WS pending 连接，本函数
    是它们的统一回收口：先经挂点取消平台等待（残留等待会消费重连后
    新请求的验证消息并误取消它），再关连接。

    replaced=True（被赢家替代）：replaced+stop 通知，客户端停止重连
    ——输家重连会重新登记等待，同 token 时再次拦截赢家的正常业务
    消息，形成不收敛循环。
    replaced=False 且 timed_out=True（等待窗口真正到期）按在位健康
    分流：
    - 在位 callback 仍 authenticated：owner 一直被正常服务，超时不是
      没看到而是默默拒绝——发 stop 终止重连（否则被顶替方每轮重启
      都死而复生，9 分钟一轮的挑战+通知无限循环）
    - 无在位/在位已死：1008，客户端退避重连重试（owner 只是把手机
      放边上，一次超时就放弃会让注册体验稀烂）
    timed_out=False（赢家失联/断连等失败恢复）：恒 1008 重试——此时
    等待未到期且无新注册成功，不构成 owner 拒绝，在位与否不得改变
    恢复语义
    """
    get_im_adapter().cancel_registration_wait(owner_id, request_id)
    from services.ws_registry import WebSocketRegistry
    registry = WebSocketRegistry.get_instance()
    if not registry:
        return
    # 以锁内原子摘除的返回值为准——先取引用后删的两步之间连接可能
    # 已被 ack 链 promote 升级，对升级后的连接发 close 会关掉成功
    # 的注册连接
    sock = registry.remove_pending(owner_id, request_id)
    if sock is not None:
        # 直访 registry 私有方法：两处调用的语义（通知 + 关闭）与
        # pending 连接生命周期强耦合，仅此消费点，不为它扩公开 API
        if replaced:
            logger.info("[ws/tunnel] Authorization superseded for %s, "
                        "stopping client", owner_id[:16])
            registry._send_replaced_notification(sock)
            registry._close_connection(sock)
        elif timed_out and registry.is_authenticated(owner_id):
            logger.info("[ws/tunnel] Authorization timeout for %s with "
                        "healthy incumbent, stopping client",
                        owner_id[:16])
            registry._send_replaced_notification(sock)
            registry._close_connection(sock)
        else:
            logger.info("[ws/tunnel] Authorization %s for %s, closing "
                        "pending",
                        'timeout' if timed_out else 'aborted',
                        owner_id[:16])
            ws_send_close(sock, 1008, 'authorization timeout')
