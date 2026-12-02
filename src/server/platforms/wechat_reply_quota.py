"""微信回复配额影子计数（底层通道自治，业务层零感知）

上游语义（实测注释见 wechat_ilink_client.RET_QUOTA_EXHAUSTED）：每收到
1 条用户消息约可回复 10 条，耗尽返回 ret=-2 带 errmsg='prepare failed'
（2026-11-11 直连实测，×3 复现一致；本实现不依赖具体错误码，统一按
普通失败透传），用户下次发消息后恢复；配额按 sendmessage 次数扣
（分片消息每片一条）。

本地只做影子计数，行为仅两条：
- 计数达到配额上限（第 10 条）时提醒先行发出（先占上限名额——
  发在第 10 条之后会被上限拒掉；提醒失败只记日志）；
- 业务始终正常发送，不做本地拦截——超限由上游 -2 按普通发送失败
  处理（错误日志 + Hook 回退终端），用户入站消息把计数重置满额。

不持久化：重启后按满额起（乐观），失配窗口由上游 -2 自然兜底；
计数条目按 (owner, token) 常驻内存至重启——同 token 重连复用同一条目
（覆盖不叠加），换 token 才新增，量级字节级，不做主动清理。
注册链路的直发（reply_on_stream / ACK / 指引）同样计数但不换发提醒
——直发内容必须原样发出，只扣数即可。

实现边界（以下场景计数不准或提醒失效，均为刻意接受的取舍）:
1. 重启清零：内存态按满额起。若重启前上游已耗尽，本地偏松——提醒会
   晚一条、被上游拒（业务失败照常回退终端）。
2. 并发争抢：同流并发发送时，业务片可能先于提醒落地、占走第 limit 个
   上游名额——本窗口提醒偶发丢失（业务无损）。修复需把网络发送串进
   计数锁，正常并发发送将全部串行化，不值。
3. 直发占位：注册 ACK / 指引也计数；若它恰为第 limit 条，本窗口不发
   提醒（协议文案优先级高于提醒）。
4. 上游约数：实测「每用户消息约 10 条」非严格规则；上游更紧时提醒
   可能被拒，更松时提醒提前（无害）。
5. 失败不返还：发送超时 / 传输失败仍已扣数（投递未确认按已扣）——
   本地偏紧，可能提前提醒。
6. typing 不计数：假设上游不把 sendtyping 计入配额（未验证）。
7. 多进程：计数在持有流的网关进程内；分离部署下 callback 侧经
   /gw/wechat/send 转入网关计数。多网关实例部署时各实例独立计数。
"""

import threading
from typing import Dict, Tuple

__all__ = [
    'REPLY_QUOTA_LIMIT', 'QUOTA_NOTICE_TEXT', 'ReplyQuotaTracker',
]

# 每收到 1 条用户消息约可回复的条数（上游实测约数，影子计数取同值）
REPLY_QUOTA_LIMIT = 10

# 达到配额上限时先行占位发出的提醒（尽力而为：失败只记日志）
QUOTA_NOTICE_TEXT = (
    '⚠️ 微信回复配额已用完，之后的推送将无法送达。'
    '请直接发一条新消息恢复接收（引用本条无效）。'
)

QuotaKey = Tuple[str, str]   # (owner_id, token_fp) 配流键


class ReplyQuotaTracker:
    """回复配额影子计数器（线程安全；全局锁——临界区只有整数判定）"""

    def __init__(self, limit: int = REPLY_QUOTA_LIMIT) -> None:
        self._limit = limit
        self._remaining: Dict[QuotaKey, int] = {}
        self._lock = threading.Lock()

    def consume(self, key: QuotaKey) -> bool:
        """出站计数（每片发送前调用）

        Returns:
            True = 该条是本窗口第 limit 条（提醒先行占位发出）；
            False = 普通发送（含已达上限后的放行——由上游裁决）
        """
        with self._lock:
            remaining = self._remaining.get(key, self._limit)
            if remaining <= 0:
                return False
            self._remaining[key] = remaining - 1
            return remaining == 1

    def restore(self, key: QuotaKey) -> None:
        """用户入站消息：计数重置满额"""
        with self._lock:
            self._remaining[key] = self._limit
