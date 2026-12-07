"""TTL + 上限 FIFO 淘汰的通用内存缓存（进程内、线程安全）

用途：
    需要"本地缓存 + 定期失效 + 内存上限"的场景。无业务语义、无持久化。

语义：
    - TTL：构造时的 ttl 是默认值，put / add 可按条目覆盖（同一缓存里
      不同条目可以有不同的存活时间）。过期条目在 strict_read=True 时
      读路径返回 miss 并就地删除；strict_read=False 时即使过期也返回
      命中（适用于回调容忍过期的场景）。
    - size 上限：写入时若超过 max_size，按 FIFO（插入最早）淘汰。
      覆盖写会 move_to_end，保证"插入顺序 == 写入时间顺序"，淘汰 O(1)。
      淘汰只看插入顺序，与各条目的 TTL 无关。
    - 线程安全：内部 RLock。
    - add：判重 + 写入原子化，仅键不存在（或 strict_read=True 下已过期）时写入。

注意：
    - get 返回 None 与"value 本身为 None"不可区分；使用方避免存 None，
      或在业务层用 sentinel 区分。
    - 不启后台线程；过期条目只在被读到（strict_read=True）或写满时才会清。
"""

import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)


class TTLCache:
    """TTL + 固定上限 FIFO 淘汰的通用缓存，支持按条目指定 TTL

    历史引用：
        原由 SessionFacade._muted_cache 使用，用于在网关侧缓存 session 的
        mute（静音）状态，实现出站拦截的零 RPC 快路径。后该架构简化为 callback
        端全权管理 mute 状态（拦截 + 自动解除），网关不再缓存，该引用已移除。

    当前引用：
        - handlers/feishu/group.py 的 _group_member_cache（群成员数缓存，事件驱动刷新 + TTL 兜底）
        - handlers/feishu/__init__.py 的 _message_dedup_cache（消息事件幂等去重，用 add 原子判重）
    """

    def __init__(self, ttl: float, max_size: int,
                 strict_read: bool = True, name: str = 'cache') -> None:
        """
        Args:
            ttl: 条目默认过期秒数（put / add 不传 ttl 时使用）
            max_size: 条数硬上限，超出按 FIFO 淘汰最早条目
            strict_read: True = 读时 TTL 过期视为 miss；False = 过期也返回
            name: 日志标签（用于 evict 的 debug 日志）
        """
        self._ttl = ttl
        self._max_size = max_size
        self._strict_read = strict_read
        self._name = name
        # 条目存 (value, expires_at) 而非 created_at：过期判定不依赖缓存级 TTL
        self._store: 'OrderedDict[Any, Tuple[Any, float]]' = OrderedDict()
        self._lock = threading.RLock()

    @property
    def ttl(self) -> float:
        """条目默认过期秒数"""
        return self._ttl

    def get(self, key: Any) -> Optional[Any]:
        """命中且（strict_read=False 或未过期）返回 value；miss 或严格模式下已过期返回 None"""
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            if not self._strict_read:
                return entry[0]
            if time.time() >= entry[1]:
                self._store.pop(key, None)
                return None
            return entry[0]

    def put(self, key: Any, value: Any, ttl: Optional[float] = None) -> None:
        """写入；覆盖时 move_to_end 并按本次 ttl 重算过期时间；超上限按 FIFO 淘汰

        Args:
            key: 缓存键
            value: 缓存值（避免存 None，见模块说明）
            ttl: 本条目过期秒数；None 用构造时的默认值
        """
        expires_at = time.time() + (ttl if ttl is not None else self._ttl)
        with self._lock:
            if key in self._store:
                # 覆盖：刷新过期时间并移到队尾（插入顺序 == 写入时间顺序）
                self._store[key] = (value, expires_at)
                self._store.move_to_end(key)
            else:
                self._store[key] = (value, expires_at)
                while len(self._store) > self._max_size:
                    evicted_key, _ = self._store.popitem(last=False)
                    logger.debug("[%s] evict by size: %s", self._name, evicted_key)

    def add(self, key: Any, value: Any, ttl: Optional[float] = None) -> bool:
        """仅当键不存在（或 strict_read 下已过期）时写入并返回 True；已存在返回 False

        判重与写入在同一把锁内完成，供"先 get 再 put"有竞态的幂等场景使用
        （如事件去重：两份并发到达的重复推送只能有一份通过）。

        Args:
            key: 缓存键
            value: 缓存值
            ttl: 本条目过期秒数；None 用构造时的默认值
        """
        with self._lock:
            now = time.time()
            entry = self._store.get(key)
            # ① 键存在，且（非严格模式或未过期）→ 重复，拒绝
            if entry is not None and not (self._strict_read and now >= entry[1]):
                return False
            # ② 键不存在，或严格模式下已过期 → 当新键写入（put 直接覆盖残留条目）
            self.put(key, value, ttl)
            return True

    def pop(self, key: Any, default: Any = None) -> Any:
        """删除并返回 value；不存在返回 default"""
        with self._lock:
            entry = self._store.pop(key, None)
            return entry[0] if entry is not None else default

    def clear(self) -> None:
        """清空整个缓存"""
        with self._lock:
            self._store.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)
