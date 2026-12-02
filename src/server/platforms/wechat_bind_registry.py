"""微信注册等待（/bind 待激活）——pending 容器 + 完成中结构 + 裁决占位

实现依据 docs/design_token_listener_unification.md（v9 终稿）。消息消费在
ListenerRegistry 的流上（dispatch_inbound），本模块只管等待与完成：

- 等待容器：同 owner 多份并存（≤ 上限），谁先收到 owner 的 /bind
  谁转正
- /bind 裁决（先认领后清场 + owner 占位 + 新鲜度）：见 resolve_bind
- 完成中与资格撤销：赢家摘除后到完成链终态前的保留态（同步等 ack，
  15s 超时定终态）；资格撤销三件套（来源终态标记、断 ack 通道、
  失败释放墓碑）见该段方法

使用方: WeChatAdapter（持有并委托）、DispatchCoordinator（裁决入口）
"""

import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from services.ws_registry import WS_MAX_PENDING_PER_OWNER

logger = logging.getLogger(__name__)

# /bind 等待窗口（秒）。到期由 deadline 定时器主动清并 abort WS pending
# （防 registry 600s 清理的 auth_error/stop 永久停连）
BIND_PENDING_TIMEOUT_SEC = 540

# 新鲜度谓词：/bind 消息时间（上游服务端钟）必须晚于等待登记时间
# （本机墙钟）——挡换流后历史 /bind 重放（素材至少几分钟前，纯时间
# 比较足够）。曾设 60s 两源时钟偏差边距，真机验证后裁决撤除：边距
# 反把合法 /bind 的误拒窗口拉大 60s，而它防的「贴近登记的秒级重放」
# 在 token 全局唯一占用 + 流内 5 分钟去重下构造不出

# 每 owner 允许的最大注册等待数——与 WS pending 同容量：HTTP 等待无
# WS 对应物，这是它的唯一上限；WS 等待则与 registry 上限天然一致
MAX_PENDING_REGISTRATIONS = WS_MAX_PENDING_PER_OWNER

# 等待期的注册指引文案（dispatch_inbound 的挑战流分支发送）
BIND_WAIT_HINT = ('⏳ 注册等待中：请给 bot 发送 /bind 完成注册'
                  '（超时后可重新运行 setup.sh init）')

# 无匹配等待的恒反馈文案
NO_PENDING_BIND_REPLY = 'ℹ️ 当前没有待完成的注册绑定'

# 新鲜度拒绝文案（提示重发——等待旧消息变老不会让它通过；本机钟
# 显著快于上游时合法 /bind 也会短暂命中，稍后重发即可通过）
FRESHNESS_RETRY_REPLY = '⏳ 注册等待尚在生效中，请稍后重新发送 /bind'


def _pop_expired(bucket: Dict[str, 'PendingRegistration'],
                 now: float) -> List['PendingRegistration']:
    """摘除并返回过期等待（调用方持锁；空桶清键由调用方处理）"""
    expired = [p for p in bucket.values() if p.deadline < now]
    for p in expired:
        del bucket[p.key]
    return expired


def _pick_winner(bucket: Dict[str, 'PendingRegistration'],
                 im_token: str, msg_time_ms: int
                 ) -> Optional['PendingRegistration']:
    """选赢家：im_token 匹配 + 新鲜度（时间缺失/不晚于登记不选——
    宁拒勿纵，调用方按 stale 提示重发）"""
    for p in bucket.values():
        if p.im_token != im_token:
            continue
        if msg_time_ms and msg_time_ms > p.registered_at_ms:
            return p
    return None


class PendingRegistration(object):
    """单个注册等待：完成目标 + wall-clock 登记时间"""

    def __init__(self, owner_id: str, key: str, im_token: str,
                 binding_params: Dict[str, Any], client_ip: str,
                 callback_url: str = '', request_id: str = '') -> None:
        self.owner_id = owner_id
        self.key = key
        self.im_token = im_token
        self.binding_params = binding_params
        self.client_ip = client_ip
        self.callback_url = callback_url   # HTTP 注册：完成链目标
        self.request_id = request_id       # WS 注册：pending 连接标识
        # wall-clock 登记时间（新鲜度谓词用，与消息的 create_time_ms
        # 同为毫秒 wall-clock 可比）；deadline 仍用 monotonic（超时判定
        # 不受系统时钟调整影响）
        self.registered_at_ms = int(time.time() * 1000)
        self.deadline = time.monotonic() + BIND_PENDING_TIMEOUT_SEC
        # 认领时 prepare 的 auth_token（WS 赢家完成链复用，不再重生成）
        self._ws_auth_token = ''
        # 抢注通知已认领（claim_takeover_notice 锁内置位——登记路径
        # 与发布后补通知防双发）
        self._takeover_notified = False


# WS 完成链等 ack 超时（秒）：一个等待点定终态——ack 回来才落盘/
# 发布/发✓文案；超时走失败文案+回收流
COMPLETING_ACK_TIMEOUT_SEC = 15


class CompletingRegistration(object):
    """完成中保留态：赢家摘除后到完成链终态前（流不回收，生命周期
    规则 b 的例外）

    完成链在后台线程发 auth_ok 后阻塞等本对象的 ack_event（15s
    超时）；ack 链全链通过（落盘+promote+发布均成）才 set，任何
    一步失败不 set——等待方按超时走失败终态。等待出结果即终态
    （成功发布身份 / 超时·失败回收流），无不定时长中间态
    """

    def __init__(self, pending: PendingRegistration) -> None:
        self.pending = pending
        self.owner_id = pending.owner_id
        self.key = pending.key
        self.ack_event = threading.Event()
        # 验证来源流已错误终态（mark_source_dead 标记——完成链
        # 落盘前校验，不提交已失效来源的注册）
        self.source_dead = False

    def signal_ack(self) -> None:
        """WS ack 链全链通过（落盘+promote+发布均成）时调（幂等）"""
        self.ack_event.set()

    def wait_ack(self) -> bool:
        """完成链阻塞等 ack（15s 超时）。True=ack 链全部通过"""
        return self.ack_event.wait(timeout=COMPLETING_ACK_TIMEOUT_SEC)


class WeChatBindRegistry(object):
    """注册等待注册表：等待容器 + /bind 裁决 + 完成中结构

    adapter 持有并委托——入口（start_authorization 系列）的冷却与
    凭据检查属平台授权策略，留在 adapter；等待与裁决归此
    """

    def __init__(self) -> None:
        """
        纯等待/裁决/完成中容器，无落盘依赖（context/cursor 配流键
        落盘在 ListenerRegistry 的游标回调与 dispatch 编排里）。完成链
        不经容器回调——裁决成功的完成执行在 DispatchCoordinator
        注入的 completion_handler（后台线程）
        """
        # 流回收回调（adapter 注入，生命周期规则 b 的投递入口）：
        # 完整回收条件由 ListenerRegistry.conditional_teardown 原子重验
        self.on_stream_reclaim: Optional[Callable[[str, str], None]] = None
        self._pending: Dict[str, Dict[str, PendingRegistration]] = {}
        # 已按失败终态撤销的 request_id（墓碑）：迟到 ack 的落盘复查
        # 不得因对象已释放而放行（单机内存态，重启清零）
        self._revoked: set = set()
        # owner -> 裁决中标记（裁决期间他流 /bind 走恒反馈）
        self._arbitrating: Dict[str, str] = {}
        # key -> 完成中保留态
        self._completing: Dict[str, CompletingRegistration] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # 等待容器
    # ------------------------------------------------------------------

    def register(self, pending: PendingRegistration) -> bool:
        """登记注册等待（返回是否成功；容量满/owner 裁决中 False）"""
        now = time.monotonic()
        expired = []
        with self._lock:
            # 裁决中不接受新等待（裁决窗口极短，恒反馈支持重试）
            if pending.owner_id in self._arbitrating:
                return False
            bucket = self._pending.setdefault(pending.owner_id, {})
            # 容量判断前清过期项
            expired = [p for p in bucket.values() if p.deadline < now]
            if len(bucket) - len(expired) >= MAX_PENDING_REGISTRATIONS:
                return False
            bucket[pending.key] = pending
        for p in expired:
            self._expire(p, 'timeout')
        return True

    def get_active(self, owner_id: str) -> List[PendingRegistration]:
        """读未过期的等待（惰性清过期）"""
        now = time.monotonic()
        expired = []
        with self._lock:
            bucket = self._pending.get(owner_id)
            if not bucket:
                return []
            expired = [p for p in bucket.values() if p.deadline < now]
        for pending in expired:
            self._expire(pending, 'timeout')
        return list(self._pending.get(owner_id, {}).values())

    def discard(self, owner_id: str,
                pending: PendingRegistration) -> bool:
        """清除单个等待（锁内校验身份）。返回是否真的清掉"""
        with self._lock:
            bucket = self._pending.get(owner_id)
            if bucket and bucket.get(pending.key) is pending:
                del bucket[pending.key]
                if not bucket:
                    self._pending.pop(owner_id, None)
                return True
            return False

    def has_pending_for(self, owner_id: str, im_token: str) -> bool:
        """该 token 是否有未裁决等待（流回收的条件判定用）。纯读——
        无 get_active 的惰性过期副作用（回收路径重入本容器会递归）"""
        with self._lock:
            bucket = self._pending.get(owner_id, {})
            return any(p.im_token == im_token for p in bucket.values())

    def claim_takeover_notice(self, owner_id: str,
                              im_token: str) -> bool:
        """抢注通知的原子认领（锁内检查+置位）：登记路径与发布后
        的补通知并发时防同一挑战重复告警"""
        with self._lock:
            bucket = self._pending.get(owner_id, {})
            for p in bucket.values():
                if p.im_token == im_token and not p._takeover_notified:
                    p._takeover_notified = True
                    return True
            return False

    # ------------------------------------------------------------------
    # /bind 裁决（先认领后清场 + owner 占位 + 新鲜度）
    # ------------------------------------------------------------------

    def resolve_bind(self, owner_id: str, im_token: str,
                     msg_time_ms: int) -> Tuple[str, Any]:
        """/bind 裁决入口（dispatch_inbound 调用）

        锁段只做判定与摘除（含过期项收集），全部终态（通知/回收/
        ACK 反馈）在锁外——notify_expired 链经 abort→cancel→
        get_active 会重入本锁，锁内调用会死锁。

        Args:
            im_token: 消息来源流的 token（裁决该 token 的等待）
            msg_time_ms: 消息的 create_time_ms（上游服务端时间）；
                0/非法值按缺失处理（新鲜度拒绝）

        Returns:
            ('arbitrating', None) —— 他流已在裁决（恒反馈支持重试）
            ('no_candidate', None) —— 无匹配等待
            ('stale', None) —— 新鲜度拒绝（提示重发）
            ('claimed', (pending, completing)) —— 裁决成功，调用方
                走完成链；输家已清、ACK 由调用方经来源流发
            ('claim_failed', (pending, None)) —— WS 认领失败（该
                赢家终态、输家保留——调用方可答恒反馈）
        """
        expired_refs = []
        status = ''
        winner = None
        completing = None
        # 单一锁段：占位检查 + 过期摘除 + 候选选择 + 赢家标记
        # ——候选选择与赢家标记若分两段锁，间隙内他流的 /bind 可
        # 产生双赢家。_pop_expired/_pick_winner 是锁内纯辅助
        with self._lock:
            # 1. owner 裁决占位
            if owner_id in self._arbitrating:
                return 'arbitrating', None
            # 2. 过期等待不得认领——锁内摘除收集，终态通知在
            #    锁外（防死锁，见上）
            bucket = self._pending.get(owner_id, {})
            expired_refs = _pop_expired(bucket, time.monotonic())
            if not bucket and expired_refs:
                self._pending.pop(owner_id, None)
            # 3. 选赢家：im_token 匹配 + 新鲜度（WS 在册由锁外
            #    prepare 兜底——先认领后清场，认领失败不连带输家）
            winner = _pick_winner(bucket, im_token, msg_time_ms)
            # 4. 有赢家：同一段锁内标记（占位+保留态+摘除——
            #    保留态必须先于清场建立，回收重验才能看到赢家在册）
            if winner is not None:
                self._arbitrating[owner_id] = winner.key
                completing = CompletingRegistration(winner)
                self._completing[winner.key] = completing
                del bucket[winner.key]
                if not bucket:
                    self._pending.pop(owner_id, None)
            elif any(p.im_token == im_token for p in bucket.values()):
                status = 'stale'
            else:
                status = 'no_candidate'
        # 过期终态（锁外统一走）
        if expired_refs:
            self._flush_expired(owner_id, expired_refs)
        if status:
            return status, None

        # 5. 锁外 WS 认领（HTTP 恒过）
        if winner.request_id:
            from services.ws_authorization import claim_ws_winner
            winner._ws_auth_token = claim_ws_winner(
                owner_id, winner.request_id, winner.binding_params)
            if not winner._ws_auth_token:
                # 认领失败：仅该赢家终态 + 释放占位与保留态 +
                # 失败回收，输家保留（先认领后清场）
                with self._lock:
                    self._arbitrating.pop(owner_id, None)
                    self._completing.pop(winner.key, None)
                self.notify_expired(winner, 'timeout (winner gone)')
                self._reclaim_if_idle(owner_id, winner.im_token)
                return 'claim_failed', (winner, None)

        # 6. 认领成功：清输家（不分 token，owner 级收敛）+ 释放占位
        with self._lock:
            others = list(self._pending.pop(owner_id, {}).values())
            self._arbitrating.pop(owner_id, None)
        for p in others:
            self.notify_expired(p, 'superseded by verified registration',
                                replaced=True)
            self._reclaim_if_idle(owner_id, p.im_token)
        return 'claimed', (winner, completing)

    # ------------------------------------------------------------------
    # 完成中与资格撤销
    #
    # 两条撤销路径殊途同归到 is_registration_revoked（ack 链落盘前
    # 复查，撤销后不得提交）：
    # - 来源流错误终态（dispatch.on_error）：mark_source_dead（来源
    #   终态标记）→ cut（断 WS pending，迟到 ack 无从 promote）→
    #   清其他等待的网络通知
    # - 完成链失败/超时（registration._finish_failed）：release
    #   （失败释放记墓碑）→ cut → 失败文案
    # ------------------------------------------------------------------

    def release_completing(self, completing: CompletingRegistration,
                           success: bool) -> None:
        """完成中释放（幂等）。成败都过一次条件回收：失败触发流
        回收（等待已摘除，deadline 定时器无法再认领——本入口是
        该挑战流的唯一回收触发）；成功也查一次——发布后流可能已被
        并发续期顶替成非正式（conditional_teardown 对正式流幂等
        不收，对被顶替流补收）。WS 的失败释放记撤销墓碑：在途的
        ack 线程（promote 已摘走 pending）落盘前复查据此拒绝
        """
        with self._lock:
            self._completing.pop(completing.key, None)
            if not success and completing.pending.request_id:
                self._revoked.add(completing.pending.request_id)
        reclaim = self.on_stream_reclaim
        if reclaim is not None:
            try:
                reclaim(completing.owner_id,
                        completing.pending.im_token)
            except Exception:
                logger.exception(
                    "[wechat-bind] reclaim after release failed")

    def has_completing_for(self, owner_id: str, im_token: str) -> bool:
        """该 token 是否有完成中对象（赢家的流不回收——保留态判定）"""
        with self._lock:
            return any(c.owner_id == owner_id
                       and c.pending.im_token == im_token
                       for c in self._completing.values())

    def pop_completing_by_request(self, owner_id: str,
                                  request_id: str
                                  ) -> Optional[CompletingRegistration]:
        """按 request_id 取走完成中对象（断连取消入口用）"""
        with self._lock:
            for key, c in list(self._completing.items()):
                if c.owner_id == owner_id and \
                        c.pending.request_id == request_id:
                    del self._completing[key]
                    return c
        return None

    def signal_completing_ack(self, owner_id: str,
                              request_id: str) -> None:
        """ack 链完成时唤醒等待者——按 request_id 精确匹配（同 owner
        可能有多个完成中：别的连接续期重连的 ack 不能当本挑战的
        确认，按 owner 广播会误唤醒）"""
        with self._lock:
            waiter = next(
                (c for c in self._completing.values()
                 if c.owner_id == owner_id
                 and c.pending.request_id == request_id), None)
        if waiter is not None:
            waiter.signal_ack()

    def mark_source_dead(self, owner_id: str, im_token: str) -> None:
        """验证来源流终态：标记同 token 的完成中失效（纯内存，锁内）

        必须先于任何可能阻塞的终态通知（关连接/join）调用——落盘前
        复查要能看到标记；标记若被网络操作推迟，通知窗口内到达的
        落盘复查会放行失效来源的注册
        """
        with self._lock:
            doomed = [c for c in self._completing.values()
                      if c.owner_id == owner_id
                      and c.pending.im_token == im_token]
            for c in doomed:
                c.source_dead = True

    def cut_completions_ack_channel(self, owner_id: str,
                                    im_token: str) -> None:
        """断同 token 完成中的 ack 通道（调用方须已 mark_source_dead）

        保留态不在此摘——撤销标记必须留在容器内等 ack 链的落盘复查
        读到，提前摘除会让复查按无完成中放行；保留态由完成链
        wait_ack 超时收尾释放。断通道经 ws_authorization.cut_ws_
        pending（原子摘除，摘到才关）；不走 abort_ws_authorization
        ——它先经 cancel 挂点做平台等待清理（含网络动作），会推迟
        pending 摘除
        """
        with self._lock:
            doomed = [c for c in self._completing.values()
                      if c.owner_id == owner_id
                      and c.pending.im_token == im_token]
        for c in doomed:
            if c.pending.request_id:
                try:
                    from services.ws_authorization import cut_ws_pending
                    cut_ws_pending(owner_id, c.pending.request_id)
                except Exception:
                    logger.exception(
                        "[wechat-bind] cut completing ws pending failed "
                        "(owner=%s)", owner_id[:16])

    def is_registration_revoked(self, owner_id: str,
                                request_id: str) -> bool:
        """该 WS 注册的完成资格是否已撤销（ack 链落盘前复查的完整
        契约，单一出处）：在册对象看来源终态标记；已失败释放的看
        撤销墓碑——两者都查无（续期等无完成中场景）才放行"""
        with self._lock:
            c = next((x for x in self._completing.values()
                      if x.owner_id == owner_id
                      and x.pending.request_id == request_id), None)
            if c is not None:
                return c.source_dead
            return request_id in self._revoked

    # ------------------------------------------------------------------
    # 过期与回收收尾
    # ------------------------------------------------------------------

    def spawn_deadline_timer(self, pending: PendingRegistration) -> None:
        """等待的到期定时器（不轮询消息流，只盯 deadline）。

        分段睡眠（30s 一段）：等待被撤销（完成/取消/建流失败）后，
        定时器最多再活一段即自灭——整段 sleep 到 deadline 的写法在
        失败重试路径会堆积睡满 540s 的线程
        """
        def _timer():
            while True:
                remain = pending.deadline - time.monotonic()
                if remain <= 0:
                    break
                with self._lock:
                    bucket = self._pending.get(pending.owner_id, {})
                    if bucket.get(pending.key) is not pending:
                        return   # 已撤销（完成/取消），自灭
                time.sleep(min(30, remain))
            # 到期仍在册才清（完成路径已摘除，_expire 幂等兜底）
            self._expire(pending, 'timeout')
        threading.Thread(target=_timer, daemon=True,
                         name=f'wechat-bindtimer-{pending.owner_id[:12]}'
                         ).start()

    def notify_expired(self, pending: PendingRegistration, reason: str,
                       replaced: bool = False) -> None:
        """终态通知（摘除由调用方完成）：经 abort_ws_authorization
        关 WS pending——它是平台等待与连接的统一回收口（先 cancel
        挂点清平台侧等待物，再关连接）"""
        logger.info("[wechat-bind] pending expired for %s: %s",
                    pending.owner_id[:16], reason)
        if pending.request_id:
            try:
                from services.ws_authorization import abort_ws_authorization
                abort_ws_authorization(
                    pending.owner_id, pending.request_id,
                    replaced=replaced, timed_out=reason == 'timeout')
            except Exception:
                logger.exception(
                    "[wechat-bind] abort ws pending failed (owner=%s)",
                    pending.owner_id[:16])

    def _flush_expired(self, owner_id: str,
                       refs: List[PendingRegistration]) -> None:
        """锁外走过期终态：通知（abort WS）+ 流回收判定"""
        for p in refs:
            self.notify_expired(p, 'timeout')
            self._reclaim_if_idle(owner_id, p.im_token)

    def _expire(self, pending: PendingRegistration, reason: str) -> None:
        """等待失败终态：清登记 + 关 WS pending（幂等）+ 流回收判定"""
        if not self.discard(pending.owner_id, pending):
            return   # 已被其他终态认领
        self.notify_expired(pending, reason)
        self._reclaim_if_idle(pending.owner_id, pending.im_token)

    def _reclaim_if_idle(self, owner_id: str, im_token: str) -> None:
        """流回收触发（生命周期规则 b）：该 token 无其他等待时投递
        回收回调。此处只做预筛——完整回收条件（非正式+非 stopping+
        无等待+无完成中）由 ListenerRegistry.conditional_teardown 在
        teardown 时原子重验，未注入回调则跳过（测试态）"""
        reclaim = self.on_stream_reclaim
        if reclaim is None:
            return
        with self._lock:
            still_waiting = any(
                p.im_token == im_token
                for p in self._pending.get(owner_id, {}).values())
        if not still_waiting:
            try:
                reclaim(owner_id, im_token)
            except Exception:
                logger.exception("[wechat-bind] stream reclaim failed")
