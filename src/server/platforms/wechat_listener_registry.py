"""iLink token 监听管理（多流并存）——容器 + 生命周期 + 锁协议

设计依据 docs/design_token_listener_unification.md（v9 终稿）。
与 DispatchCoordinator 的分工：本模块管流的生命周期与轮询骨架
（建/停/身份发布/循环体 TokenListener._run），协调器管消息语义
（on_message 编排）——轮询回调由协调器注入，本模块不解析消息。

核心模型：
- 每 (owner, token) 一条流，同 owner 多条并存；流的角色（正式/
  挑战）由 _primary_fp 推导，不由创建路径决定
- token 全局唯一占用（token_fp→owner 索引）：同 token 声明不同
  owner 的 ensure 拒绝（凭据冒用，硬保证 1）
- 实例身份：同 token 两代实例靠对象身份区分，不靠 token 指纹
  （迟到消息接纳/cursor 提交/占位清理均按实例校验）

锁协议：
- per-owner 闩只覆盖「查状态 + 置 stopping」的短临界区（与
  ensure/publish 互斥）；join 一律在闩外——stopping 占位已防
  同 token 重建，在途长轮询（35s+）不阻塞同 owner 的其他生命
  周期操作（赢家 ack 链的 ensure/publish 不能被输家回收拖住）
- 容器锁只保护字典读写（短持，join 不持）
- 持闩方不做回收回调——自回收（轮询线程内错误/终态）不获取闩，
  走容器锁内的原子重验
- 停止占位：teardown join 超时（45s 上限）返回可重试失败，
  stopping 占位与 token 所有权保留；旧线程 finally 按对象身份清占位
"""

import hashlib
import logging
import threading
from typing import Any, Callable, Dict, Optional, Tuple

from platforms.wechat_ilink_client import DedupCache, IlinkClient

logger = logging.getLogger(__name__)

# teardown join 上限（秒）：覆盖一次在途 get_updates（服务端挂起 35s
# + 余量）。超时不视为退出完成——释放闩返回可重试失败，占位保留
TEARDOWN_JOIN_TIMEOUT_SEC = 45


def token_fingerprint(im_token: str) -> str:
    """token 的稳定指纹（sha256 完整摘要——内置 hash() 跨进程随机，
    不可作键；截断有碰撞概率，用完整摘要）"""
    return hashlib.sha256(im_token.encode('utf-8')).hexdigest()


class TokenListener(object):
    """单条 iLink 消息流（token 维度的运行态）

    生命周期：starting → running → stopping → 摘除。
    stopping 占位：已请求停止但线程未完全退出——此状态保留容器登记
    与 token 所有权（防同 token 重建双消费），ensure 遇之返回
    可重试失败。
    """

    def __init__(self, owner_id: str, im_token: str,
                 cursor: str,
                 on_message: Callable[['TokenListener', Dict[str, Any]], None],
                 on_error: Callable[['TokenListener', Dict[str, Any]], bool],
                 on_exit: Callable[['TokenListener'], None],
                 on_cursor: Optional[Callable[['TokenListener', str], None]] = None
                 ) -> None:
        """
        Args:
            cursor: 起始游标（从 store 恢复，空则从未消费位起）
            on_message: 每条消息回调（adapter 注入 dispatch_inbound）；
                回调内不再分发后续消息的判定（stop 检查）由轮询循环负责
            on_error: 上游错误回调（adapter 按流角色决定退避或终态，
                返回 bool）：True 终态退出循环，False 退避重试
            on_exit: 线程退出回调（finally 段，占位清理在此触发）——
                只做容器摘除，不得获取任何闩
            on_cursor: 游标提交回调（adapter 落盘——store 键含
                token 指纹，同 token 两代实例由 stopping 占位与退出
                顺序保证不并存消费）
        """
        self.owner_id = owner_id
        self.im_token = im_token
        self.token_fp = token_fingerprint(im_token)
        self.client = IlinkClient(im_token)
        self.cursor = cursor
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.stopping = False
        self.dedup = DedupCache()
        self._on_message = on_message
        self._on_error = on_error
        self._on_exit = on_exit
        self._on_cursor = on_cursor or (lambda l, c: None)

    def start(self) -> None:
        self.thread = threading.Thread(
            target=self._run, daemon=True,
            name=f'wechat-listen-{self.owner_id[:12]}-{self.token_fp[:8]}')
        self.thread.start()

    def _run(self) -> None:
        """轮询循环骨架：消息/错误回调给 adapter，退出回调清占位"""
        backoff = 1
        try:
            while not self.stop_event.is_set():
                resp = self.client.get_updates(self.cursor)
                # get_updates 可阻塞 40s：stop 置位后本响应属于已死
                # 运行态，不得分发消息或写 cursor
                if self.stop_event.is_set():
                    break
                if resp.get('_timeout'):
                    # 服务端 35s 空闲挂起：正常，同 cursor 立即重试
                    backoff = 1
                    continue
                if resp.get('ret', 0) != 0 or resp.get('errcode', 0) != 0:
                    # 上游错误：处置（退避/终态）由 adapter 按流角色定，
                    # on_error 返回 True 表示终态退出循环
                    terminal = False
                    try:
                        terminal = bool(self._on_error(self, resp))
                    except Exception:
                        logger.exception(
                            "[wechat-listen] on_error failed (owner=%s)",
                            self.owner_id[:16])
                        terminal = True
                    if terminal:
                        return
                    if self.stop_event.wait(timeout=backoff):
                        break
                    backoff = min(backoff * 2, 30)
                    continue
                backoff = 1
                self._drain_batch(resp)
            # 循环退出（stop）后 cursor 落盘在 _drain_batch 内已按
            # stop 检查跳过
        finally:
            try:
                self._on_exit(self)
            except Exception:
                logger.exception("[wechat-listen] on_exit failed (owner=%s)",
                                 self.owner_id[:16])

    def _drain_batch(self, resp: Dict[str, Any]) -> None:
        """分发一个响应批次的消息并提交 cursor（stop 后的迟到响应
        不分发不提交——解绑停连契约）"""
        new_cursor = resp.get('get_updates_buf') or ''
        msgs = resp.get('msgs') or []
        if isinstance(msgs, list):
            for msg in msgs:
                # 批次中途被停就不再分发剩余消息
                if self.stop_event.is_set():
                    break
                if not isinstance(msg, dict):
                    continue
                if not msg.get('from_user_id'):
                    continue
                if self.dedup.is_dup(msg):
                    continue   # 流内去重（同流重投）
                try:
                    self._on_message(self, msg)
                except Exception:
                    # 单条消息异常不拖垮轮询（adapter 侧也有兜底）
                    logger.exception(
                        "[wechat-listen] dispatch failed (owner=%s)",
                        self.owner_id[:16])
        if new_cursor:
            self.cursor = new_cursor or self.cursor
            if not self.stop_event.is_set():
                try:
                    self._on_cursor(self, self.cursor)
                except Exception:
                    # 落盘失败不中断轮询（内存 cursor 已推进，下轮重落）
                    logger.exception(
                        "[wechat-listen] cursor persist failed (owner=%s)",
                        self.owner_id[:16])


class ListenerRegistry(object):
    """监听容器：多流管理 + token 唯一占用 + 正式身份 + 锁协议"""

    def __init__(self) -> None:
        # owner -> token_fp -> listener（含 stopping 占位）
        self._listeners: Dict[str, Dict[str, TokenListener]] = {}
        # token_fp -> (owner, listener)（全局唯一占用，含 stopping
        # 占位；记录实例引用供迟到清理按对象身份校验）
        self._token_owner: Dict[str, Tuple[str, 'TokenListener']] = {}
        # owner -> 正式 token_fp（身份发布，内存映射——im_token 不落盘）
        self._primary_fp: Dict[str, str] = {}
        self._container_lock = threading.Lock()
        self._latches: Dict[str, threading.Lock] = {}
        # 已标记错误退出的流（指纹 -> 实例；按实例身份清理——旧实例
        # 的兜底 finalize 不得删掉同指纹新实例的标记。arbitrate_error
        # 写，ensure/publish 校验读）
        self._error_exiting: Dict[str, TokenListener] = {}

    # ------------------------------------------------------------------
    # 身份与查询（容器锁短持）
    # ------------------------------------------------------------------

    def get_primary(self, owner_id: str) -> str:
        """该 owner 正式流的 token_fp（无正式注册为 ''）"""
        with self._container_lock:
            return self._primary_fp.get(owner_id, '')

    def set_primary(self, owner_id: str, fp: str) -> None:
        """直设正式身份（测试预置用）。生产发布走 publish_primary——
        含退出中校验的原子入口"""
        with self._container_lock:
            self._primary_fp[owner_id] = fp

    def publish_primary(self, owner_id: str, fp: str) -> bool:
        """原子发布正式身份：流在位、非 stopping、未标记错误退出才
        置位（三项校验与置位同锁段——先查后置分两段锁的话，间隙内
        的 arbitrate_error 标记会被发布越过，死流转正）

        Returns:
            True 发布成功；False 流已不在/退出中（调用方按发布失败
            处理——注册落盘不受影响，正式身份待重连自愈）
        """
        with self._container_lock:
            listener = self._listeners.get(owner_id, {}).get(fp)
            if listener is None or listener.stopping:
                return False
            if fp in self._error_exiting:
                return False
            self._primary_fp[owner_id] = fp
            return True

    def get_listener(self, owner_id: str,
                     fp: str) -> Optional[TokenListener]:
        with self._container_lock:
            return self._listeners.get(owner_id, {}).get(fp)

    def arbitrate_error(self, listener: TokenListener) -> bool:
        """错误路径的原子终态仲裁：锁内读角色并标记退出意向

        角色判定与退出意向同锁原子——正式流退避（false），挑战流
        锁定终态决策（true），决策后不再翻回。退出标记（_
        error_exiting，记实例引用）与 publish_primary 的发布校验
        共享容器锁：标记先到则发布被拒，发布先到则本标记只可能
        命中非正式流。
        """
        owner_id, fp = listener.owner_id, listener.token_fp
        with self._container_lock:
            if self._primary_fp.get(owner_id) == fp:
                return False   # 正式流：退避重试
            self._error_exiting[fp] = listener   # 挑战流：锁定退出决策
            return True

    def all_owners(self) -> list:
        """全部 owner 键快照（shutdown/parse_event 默认 owner 用）"""
        with self._container_lock:
            return list(self._listeners.keys())

    def iter_owner_listeners(self, owner_id: str) -> list:
        """该 owner 的全部流快照（生命周期判定用）"""
        with self._container_lock:
            return list(self._listeners.get(owner_id, {}).values())

    def find_by_peer(self, peer_id: str) -> Optional[TokenListener]:
        """按 owner（= binding 键/peer）定位正式流——出站走正式流"""
        fp = self.get_primary(peer_id)
        if not fp:
            return None
        return self.get_listener(peer_id, fp)

    # ------------------------------------------------------------------
    # 建立（闩内：ensure 唯一入口）
    # ------------------------------------------------------------------

    def ensure(self, owner_id: str, im_token: str, cursor: str = '',
               on_message: Optional[Callable] = None,
               on_error: Optional[Callable] = None,
               on_exit: Optional[Callable] = None,
               on_cursor: Optional[Callable] = None
               ) -> Tuple[Optional[TokenListener], str]:
        """确保 (owner, token) 的流存在，返回 (listener, 状态码)

        Returns:
            (listener, 'started')   —— 新建
            (listener, 'reused')    —— 已在（含 stopping 占位之外的复用）
            (None, 'owner_conflict') —— token 被其他 owner 占用（拒绝）
            (None, 'stopping')      —— 同 token 旧实例退出中（可重试
                                       失败：占位保留，稍后重试）
        """
        fp = token_fingerprint(im_token)
        with self._latch(owner_id):
            with self._container_lock:
                # token 全局唯一占用（含其他 owner 的 stopping 占位）
                holder = self._token_owner.get(fp)
                if holder is not None and holder[0] != owner_id:
                    logger.warning(
                        "[wechat-listen] token occupied by other owner "
                        "(token=%s.. holder=%s requester=%s)",
                        fp[:12], holder[0][:16], owner_id[:16])
                    return None, 'owner_conflict'
                existing = self._listeners.get(owner_id, {}).get(fp)
                if existing is not None:
                    if existing.stopping:
                        return None, 'stopping'
                    # 错误退出标记的实例即将消失——等同 stopping
                    # 处理，不能把死实例当 reused 交回
                    if fp in self._error_exiting:
                        return None, 'stopping'
                    return existing, 'reused'
            listener = TokenListener(owner_id, im_token, cursor,
                                     on_message, on_error, on_exit,
                                     on_cursor)
            with self._container_lock:
                # 双检（含全局占用）：构造期间他人建了同 token 流则
                # 复用。stopping / 错误退出中的实例不覆盖重建——旧
                # 连接仍在收消息，覆盖会丢窗口内的消息
                holder = self._token_owner.get(fp)
                if holder is not None and holder[0] != owner_id:
                    return None, 'owner_conflict'
                other = self._listeners.get(owner_id, {}).get(fp)
                if other is not None:
                    if not other.stopping and fp not in self._error_exiting:
                        return other, 'reused'
                    return None, 'stopping'
                self._listeners.setdefault(owner_id, {})[fp] = listener
                self._token_owner[fp] = (owner_id, listener)
            try:
                listener.start()
            except Exception:
                # 线程创建失败：线程不会执行 finally 清理，按实例身份
                # 撤销登记与占用（不撤销会留下无人清理的死占位——
                # 后续 reused 拿到死实例、teardown join 崩），调用方
                # 按 'stopping'（可重试失败）处理
                logger.exception(
                    "[wechat-listen] start failed (owner=%s token=%s..)",
                    owner_id[:16], fp[:12])
                self._finalize_listener(listener)
                return None, 'stopping'
            logger.info("[wechat-listen] started for owner=%s token=%s..",
                        owner_id[:16], fp[:12])
            return listener, 'started'

    # ------------------------------------------------------------------
    # 停止（闩内：teardown / teardown_all）
    # ------------------------------------------------------------------

    def teardown(self, owner_id: str, fp: str) -> bool:
        """停指定流（转正顶替/等待终态回收）。

        Returns:
            True 完全退出（占位已清）；False join 超时——stopping
            占位保留，调用方按可重试失败处理（硬保证 1 不破）
        """
        with self._latch(owner_id):
            with self._container_lock:
                listener = self._listeners.get(owner_id, {}).get(fp)
                if listener is None:
                    return True   # 已不在（完全退出的幂等重入）
                if listener.stopping:
                    return False   # 仍在停止中（可重试失败，占位保留）
                listener.stopping = True
                listener.stop_event.set()
        # 闩外 join（stopping 占位已防同 token 重建；旧线程退出路径
        # 需要容器锁）——在途长轮询 35s+，持闩 join 会阻塞同 owner
        # 的 ensure/publish（赢家 ack 链的发布与 signal 被拖成误超时）
        if listener.thread:
            listener.thread.join(timeout=TEARDOWN_JOIN_TIMEOUT_SEC)
        if listener.thread and listener.thread.is_alive():
            logger.warning(
                "[wechat-listen] teardown join timeout, keep "
                "stopping placeholder (owner=%s token=%s..)",
                owner_id[:16], fp[:12])
            return False
        # 退出回调（on_exit）正常路径已摘除；join 完成仍在校验后
        # 兜底摘除（幂等）
        self._finalize_listener(listener)
        return True

    def conditional_teardown(self, owner_id: str, fp: str,
                             has_pending_fn=None,
                             has_completing_fn=None) -> bool:
        """条件回收（协调器调用——重验全部在闩+容器锁内原子完成）

        条件：该流存在且非 stopping 且非正式（fp != primary）且
        无等待挂靠且无完成中——任一不满足则不回收。角色判定与
        stopping 置位同在容器锁内（锁释放后的发布窗口不可留）；
        等待/完成中经惰性回调在闩内重查（回调取 registry 锁——
        与容器锁不嵌套，快照过期会误停）。

        Args:
            has_pending_fn / has_completing_fn: 惰性查询回调（闩内
                调用取即时值；None 视为无）

        Returns: 是否实际回收
        """
        with self._latch(owner_id):
            # 先查条件（锁外/回调）——全过才置 stopping（stop_event
            # 一旦置位不可撤销，先置再撤会杀掉有等待的流）
            with self._container_lock:
                listener = self._listeners.get(owner_id, {}).get(fp)
                if listener is None or listener.stopping:
                    return False
                if self._primary_fp.get(owner_id) == fp:
                    return False   # 正式流不回收
            # 惰性回调（锁外——回调内部取 registry 锁，两锁不嵌套；
            # 回调只做读查询，回收动作在回调返回后由本方执行）
            if has_pending_fn and has_pending_fn():
                return False
            if has_completing_fn and has_completing_fn():
                return False
            # 条件全过：锁内置 stopping（角色在锁内再验一次——回调
            # 执行期间可能发布了新正式身份）
            with self._container_lock:
                listener = self._listeners.get(owner_id, {}).get(fp)
                if listener is None or listener.stopping:
                    return False
                if self._primary_fp.get(owner_id) == fp:
                    return False   # 回调期间发布了——让位
                listener.stopping = True
                listener.stop_event.set()
        # 闩外 join（同 teardown——stopping 占位防重建，持闩会阻塞
        # 同 owner 的 ensure/publish）
        if listener.thread:
            listener.thread.join(timeout=TEARDOWN_JOIN_TIMEOUT_SEC)
        if listener.thread and listener.thread.is_alive():
            logger.warning(
                "[wechat-listen] conditional teardown join timeout, "
                "keep placeholder (owner=%s)", owner_id[:16])
            return False
        self._finalize_listener(listener)
        return True

    def teardown_all(self, owner_id: str) -> None:
        """停该 owner 的全部流（解绑/shutdown；空桶一并清键）。

        先在容器锁内把全部流标记 stopping（资格撤销先于 join——
        逐条 teardown 的话，首条 join 期间其余流仍在消费/可被发布），
        再逐条闩外等待退出（join 超时的流占位保留，可重试失败）
        """
        with self._container_lock:
            listeners = list(self._listeners.get(owner_id, {}).values())
            for listener in listeners:
                listener.stopping = True
                listener.stop_event.set()
        for listener in listeners:
            if listener.thread:
                listener.thread.join(timeout=TEARDOWN_JOIN_TIMEOUT_SEC)
            if listener.thread and listener.thread.is_alive():
                logger.warning(
                    "[wechat-listen] teardown_all join timeout, keep "
                    "stopping placeholder (owner=%s token=%s..)",
                    owner_id[:16], listener.token_fp[:12])
                continue
            # 退出回调（on_exit）正常路径已摘除；join 完成仍在校验
            # 后兜底摘除（幂等）
            self._finalize_listener(listener)
        with self._container_lock:
            bucket = self._listeners.get(owner_id)
            if bucket is not None and not bucket:
                self._listeners.pop(owner_id, None)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _finalize_listener(self, listener: TokenListener) -> None:
        """按实例身份摘除登记与占用（幂等；容器锁内）"""
        with self._container_lock:
            bucket = self._listeners.get(listener.owner_id)
            if bucket and bucket.get(listener.token_fp) is listener:
                del bucket[listener.token_fp]
                if not bucket:
                    self._listeners.pop(listener.owner_id, None)
            entry = self._token_owner.get(listener.token_fp)
            if entry is not None and entry[1] is listener:
                del self._token_owner[listener.token_fp]
            # 按实例身份清退出标记——同指纹新实例的标记不是本方的
            if self._error_exiting.get(listener.token_fp) is listener:
                del self._error_exiting[listener.token_fp]

    def on_exit_cleanup(self, listener: TokenListener) -> None:
        """通用退出回调：按实例身份清占位（旧线程 finally 不误删新
        实例占用）——ensure 时直接传 self.on_exit_cleanup"""
        self._finalize_listener(listener)

    def _latch(self, owner_id: str) -> threading.Lock:
        with self._container_lock:
            if owner_id not in self._latches:
                self._latches[owner_id] = threading.Lock()
            return self._latches[owner_id]
