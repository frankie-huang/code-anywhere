"""授权类消息发送冷却

同一 owner_id 的授权卡片与 /bind 挑战发送限流，防止 owner 被轰炸、
持续注册请求累积挑战线程。WS 隧道（授权卡片等待）与 HTTP 注册（挑战
发起）两条路径共用。

内存态：重启即清零（重发一张卡/一次挑战是可接受的代价，无需持久化）。
"""

import logging
import threading
import time
from typing import Dict, Optional

logger = logging.getLogger(__name__)

# 冷却时间（秒）
COOLDOWN_SECONDS = 60


class CooldownStore:
    """发送冷却注册表（单例）：owner_id -> 上次发送时间戳"""

    _instance: Optional['CooldownStore'] = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self._cooldown: Dict[str, float] = {}
        self._data_lock = threading.Lock()

    @classmethod
    def initialize(cls) -> 'CooldownStore':
        """初始化单例（main 启动时调用，与 WebSocketRegistry 同生命周期）"""
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
                logger.info("CooldownStore initialized")
            return cls._instance

    @classmethod
    def get_instance(cls) -> Optional['CooldownStore']:
        return cls._instance

    def release(self, owner_id: str) -> None:
        """清除冷却占位（发起失败路径：未送达的尝试不占额度）"""
        with self._data_lock:
            self._cooldown.pop(owner_id, None)

    def acquire(self, owner_id: str) -> bool:
        """检查并占位冷却（单次加锁，check+set 原子）

        check 与 set 分离调用在并发下可全部通过检查（HTTP 注册挑战等
        无 pending 容量兜底的入口用本方法）
        """
        now = time.time()
        with self._data_lock:
            if now - self._cooldown.get(owner_id, 0) < COOLDOWN_SECONDS:
                return False
            self._cooldown[owner_id] = now
            self._evict_expired_locked(now)
            return True

    def check(self, owner_id: str) -> bool:
        """检查是否允许发送（仅检查，不更新冷却时间）

        同一 owner_id 在 COOLDOWN_SECONDS 秒内最多触发一次发送。
        发送成功后需调用 set() 设置冷却时间。

        Returns:
            True 表示允许发送，False 表示冷却中
        """
        now = time.time()
        with self._data_lock:
            last = self._cooldown.get(owner_id, 0)
            return now - last >= COOLDOWN_SECONDS

    def set(self, owner_id: str) -> None:
        """设置冷却时间（发送成功后调用）"""
        now = time.time()
        with self._data_lock:
            self._cooldown[owner_id] = now
            self._evict_expired_locked(now)

    def _evict_expired_locked(self, now: float) -> None:
        """写入时惰性清理过期记录（owner 数有界，扫描成本可忽略；
        调用方须已持有 _data_lock）"""
        expired = [oid for oid, ts in self._cooldown.items()
                   if now - ts > COOLDOWN_SECONDS]
        for oid in expired:
            self._cooldown.pop(oid, None)
