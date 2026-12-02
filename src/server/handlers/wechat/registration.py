"""微信注册完成编排（裁决成功后的完成链）

dispatch_inbound 裁决成功后注入本模块的 handler，按注册形态分流
（HTTP → complete_registration 通用链 / WS → complete_ws_
authorization 通用链 + 阻塞等 ack）。ACK 经裁决流（来源流）发——
WS 的成功文案在 ack 回来之后。

微信注册全流程的模块地图（一个注册请求的完整一生）：

    ① 发起   adapter.start_authorization / start_ws_authorization
              冷却与凭据检查（授权策略）、登记顺序契约（入容器→建流）
    ② 等待   ListenerRegistry 的 token 流 + bind_registry 等待容器
              （同 owner 多流并存，挑战流只等 /bind）
    ③ 裁决   bind_registry.resolve_bind：owner 占位、新鲜度、
              先认领后清场（锁内标记赢家→锁外 prepare→成功清输家）
    ④ 完成   本模块：HTTP → register.complete_registration（通用）；
              WS → ws_authorization.complete_ws_authorization（通用）；
              ACK 经裁决流
    ⑤ 终止   ws_authorization.abort（timed_out 限定真超时的在位健康
              分流）→ adapter.cancel_registration_wait → 等待终态；
              完成链失败/超时的断通道收尾见 _finish_failed
"""

import logging
from typing import Any

from platforms import get_im_adapter

logger = logging.getLogger(__name__)

# /bind 完成的 ACK 文案
BIND_ACK_TEXT = '✓ 绑定验证完成'

# WS ack 超时的失败文案（超时如实告知，不发成功文案）
BIND_ACK_TIMEOUT_TEXT = '⚠️ 绑定确认超时，请重试 /bind'

# 验证来源流在完成前错误终态的失败文案（凭据已被上游拒绝）
BIND_SOURCE_DEAD_TEXT = '⚠️ 连接异常，注册未完成，请重试 /bind'

# auth_ok 未送达（连接异常/密钥缺失）的失败文案
BIND_SEND_FAILED_TEXT = '⚠️ 绑定确认失败，请重试 /bind'


def completion_handler(owner_id: str, pending: Any, completing: Any,
                       ack_stream: Any) -> None:
    """裁决成功的完成链（后台线程执行，同步等待终态）

    两分支互斥（等待只经一条路径登记），失败统一走 _finish_failed：
    - HTTP（_complete_http）：通知 callback → 落盘 → 发布
    - WS（_complete_ws）：发 auth_ok → 阻塞等 ack event（15s 超时）
      ——ack 回来才发成功文案（落盘/promote/发布身份由 ack 链完成，
      此处只等结果）。一个等待点定终态，消除 fire-and-forget 的
      不定时长中间态
    """
    adapter = get_im_adapter()
    try:
        if pending.callback_url:
            _complete_http(adapter, owner_id, pending, completing,
                           ack_stream)
        else:
            _complete_ws(adapter, owner_id, pending, completing,
                         ack_stream)
    except Exception:
        logger.exception("[wechat-bind] completion handler failed")
        _finish_failed(adapter, owner_id, pending, completing,
                       ack_stream=ack_stream, text=BIND_SEND_FAILED_TEXT)


def _complete_http(adapter: Any, owner_id: str, pending: Any,
                   completing: Any, ack_stream: Any) -> None:
    """HTTP 完成分支：通知 callback → 落盘（前查来源存活）→ 发布"""
    # 来源已死校验：通知等待是网络级窗口（10s），验证来源可能在此
    # 期间终态——落盘不可回滚，通知前后各查一次（残余窗口毫秒级）
    if completing is not None and completing.source_dead:
        logger.warning("[wechat-bind] source stream dead before "
                       "HTTP complete for %s", owner_id[:16])
        _finish_failed(adapter, owner_id, pending, completing,
                       ack_stream=ack_stream, text=BIND_SOURCE_DEAD_TEXT)
        return
    from handlers.register import complete_registration

    def source_alive() -> bool:
        """落盘前资格复查（通知窗口内来源终态则放弃提交）"""
        return completing is None or not completing.source_dead

    ok = complete_registration(
        pending.callback_url, owner_id, pending.client_ip,
        pending.binding_params,
        adapter.get_auth_secret(pending.binding_params),
        pre_persist_check=source_alive)
    if not ok:
        # 通知/upsert/发布失败：完成失败——失败路径恒反馈（等待已
        # 摘除，静默会让 /bind 悬空）；来源死亡与一般失败文案有别
        logger.warning("[wechat-bind] HTTP complete failed for %s",
                       owner_id[:16])
        text = BIND_SOURCE_DEAD_TEXT \
            if completing is not None and completing.source_dead \
            else BIND_SEND_FAILED_TEXT
        _finish_failed(adapter, owner_id, pending, completing,
                       ack_stream=ack_stream, text=text)
        return
    _ack_on_stream(adapter, ack_stream, BIND_ACK_TEXT)
    _release(adapter, completing, success=True)


def _complete_ws(adapter: Any, owner_id: str, pending: Any,
                 completing: Any, ack_stream: Any) -> None:
    """WS 完成分支：发 auth_ok → 等 ack（15s 超时）"""
    from services.ws_authorization import complete_ws_authorization
    result = complete_ws_authorization(
        owner_id, pending.request_id, pending.binding_params,
        auth_token=pending._ws_auth_token)
    if result != 'ok':
        # auth_ok 未送达（连接异常/密钥缺失）——恒反馈：用户在
        # 等 /bind 的结果，静默会让注册体验悬空
        logger.warning("[wechat-bind] complete ws for %s: %s",
                       owner_id[:16], result)
        _finish_failed(adapter, owner_id, pending, completing,
                       ack_stream=ack_stream, text=BIND_SEND_FAILED_TEXT)
        return
    if completing is not None and not completing.wait_ack():
        # ack 链 15s 未发完成信号（客户端断连/极迟，或落盘后发布
        # 失败未 signal）——注册未确认完成，如实告知；客户端重连
        # 重新注册（renewal 匹配已落盘的 token 即恢复）
        logger.warning("[wechat-bind] WS ack timeout for %s "
                      "(connection gone?)", owner_id[:16])
        _finish_failed(adapter, owner_id, pending, completing,
                       ack_stream=ack_stream, text=BIND_ACK_TIMEOUT_TEXT)
        return
    # ack 回来：落盘/promote/发布身份已在 ack 链完成（ack_event
    # set 于 ack 链尾部），发成功文案
    _ack_on_stream(adapter, ack_stream, BIND_ACK_TEXT)
    _release(adapter, completing, success=True)


def _finish_failed(adapter: Any, owner_id: str, pending: Any,
                   completing: Any, ack_stream: Any = None,
                   text: str = '') -> None:
    """完成链失败终态统一收尾：撤销资格（release 记墓碑+投回收）
    → 断 ack 通道（cut）→ 失败文案

    资格撤销先于一切网络动作：release 写撤销墓碑（在途 ack 线程的
    落盘前复查据此拒绝）并触发流回收（投后台，纯内存返回）；cut
    原子摘 WS pending（迟到 ack 无从 promote）。两者都完成才发失败
    文案（网络发送可阻塞数秒，放前面会留出「失败已宣告而撤销未
    生效」的落盘窗口）。不走 abort_ws_authorization——它是平台等待
    与连接的统一回收口（cancel 挂点前置的路径含其他网络动作）。
    HTTP 注册无 WS pending（request_id 空），只走释放
    """
    _release(adapter, completing, success=False)
    if pending.request_id:
        # try 防护与 registry 侧一致：窄竞态下（摘到 sock 但恰死）
        # close 抛异常不得上抛——上抛会走外层 except 重入本函数，
        # 文案从「确认超时」误报为「确认失败」
        try:
            from services.ws_authorization import cut_ws_pending
            cut_ws_pending(owner_id, pending.request_id)
        except Exception:
            logger.exception("[wechat-bind] cut ws pending failed "
                             "(owner=%s)", owner_id[:16])
    if text:
        _ack_on_stream(adapter, ack_stream, text)


def _release(adapter: Any, completing: Any, success: bool) -> None:
    """完成中释放（幂等）——失败触发流回收（经 adapter 公开口）"""
    if completing is not None:
        adapter.release_registration(completing, success)


def _ack_on_stream(adapter: Any, stream: Any, text: str) -> None:
    """经裁决流发文案（统一走 adapter.reply_on_stream 直发口——回复
    配额同口径计数；流即便已进入回收，client 对象与 context 落盘仍在，
    发送不受影响）"""
    if stream is None:
        return
    adapter.reply_on_stream(stream, text)
