"""iLink 协议纯工具集（个人微信，经 iLink 桥接）

四组工具：IlinkClient（HTTP API：get_updates / send_message /
send_typing）+ 消息分片 + 消息去重 + 消息解析。不含 Long-Poll 循环
与业务编排在 adapter（分片亦然——客户端「一次调用发一条」，外层
需要每片的 message_id 逐片落锚点，见 change design.md D3）。

素材：hfq/feat/wechat-v3 分支的生产化封装（spike 验证后提炼）。
"""

import base64
import json
import logging
import random
import socket
import string
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib import request as url_request
from urllib.error import HTTPError, URLError

from utils.http_client import DEFAULT_HTTP_TIMEOUT

logger = logging.getLogger(__name__)

# =============================================================================
# 常量
# =============================================================================

# iLink 服务端点（腾讯侧固定地址，非部署差异项故不做配置键）——
# 内网代理等场景改本常量即可，改动面只有这一处
DEFAULT_BASE_URL = 'https://ilinkai.weixin.qq.com'
CHANNEL_VERSION = 'code-anywhere/0.1'
LONG_POLL_TIMEOUT_MS = 35000
# Long-Poll 客户端超时：服务端无消息挂 35s，客户端留余量到 40s 确保服务端先超时
LONG_POLL_HTTP_TIMEOUT = 40
# 出站请求（send/typing）超时：与全局默认对齐（utils/http_client）——正常
# RTT <200ms，10s 快速失败让 Hook 及时回退终端（D5b），不随 long-poll 拖长
OUTBOUND_HTTP_TIMEOUT = DEFAULT_HTTP_TIMEOUT

# 消息类型
MESSAGE_TYPE_USER = 1
MESSAGE_TYPE_BOT = 2

# 消息项类型
ITEM_TEXT = 1
ITEM_IMAGE = 2
ITEM_VOICE = 3
ITEM_FILE = 4
ITEM_VIDEO = 5

# 错误码
ERRCODE_SESSION_EXPIRED = -14
# 回复配额耗尽：每收到 1 条用户消息约可回复 10 条，耗尽返回 ret=-2
# 带 errmsg='prepare failed'（2026-11-11 直连实测 ×3 一致），用户下次
# 发消息后恢复——非凭据失效，勿接 token 失效处理
RET_QUOTA_EXHAUSTED = -2

# 消息分片阈值与片间间隔。服务端按 UTF-8 字节限长：实测 16384 字节
# 恰好可发、16386 字节（5462 汉字）被整条拒发（2026-10-09）。注意拒发
# 也返回 ret=-2，与 RET_QUOTA_EXHAUSTED 同码双语义——_send_text 统一按
# 失败处理，勿据单一注释接配额/超长分支。阈值留余量取 16000
MESSAGE_SPLIT_THRESHOLD = 16000
MESSAGE_SPLIT_INTERVAL_SEC = 0.1


# =============================================================================
# iLink 客户端
# =============================================================================


class IlinkClient:
    """iLink Bot HTTP API 客户端（无状态、线程安全）

    每个 (owner, token) 一条流一个实例（各持自己的 bot_token），
    ListenerRegistry 的 TokenListener 持有（client + dedup + cursor）。
    """

    def __init__(self, token: str, base_url: str = DEFAULT_BASE_URL) -> None:
        self.token = token
        self.base_url = base_url.rstrip('/')
        self._x_wechat_uin = self._gen_x_wechat_uin()

    @staticmethod
    def _gen_x_wechat_uin() -> str:
        """生成随机 X-WECHAT-UIN header 值（base64 编码的随机 uint32）"""
        raw = bytes(bytearray([random.randint(0, 255) for _ in range(4)]))
        return base64.b64encode(raw).decode('ascii')

    @staticmethod
    def _rand_hex(n: int) -> str:
        return ''.join(random.choices(string.hexdigits[:16], k=n))

    def _request(self, path: str, body: Dict[str, Any],
                 long_poll: bool = False) -> Dict[str, Any]:
        """发起 HTTP POST 请求（超时语义随调用方分流，见 _timeout_response）

        错误返回非零 ret：本地错误 -998（超时/传输/格式，errmsg 区分），
        HTTP 错误 -999，上游错误码原样透传。出站请求投递未确认也按失败
        处理——伪装成功会让权限通知静默丢失（Hook 不回退终端）
        """
        timeout = LONG_POLL_HTTP_TIMEOUT if long_poll else OUTBOUND_HTTP_TIMEOUT
        url = f'{self.base_url}{path}'
        data = json.dumps(body).encode('utf-8')

        headers = {
            'Content-Type': 'application/json',
            'AuthorizationType': 'ilink_bot_token',
            'Authorization': f'Bearer {self.token}',
            'Content-Length': str(len(data)),
            'X-WECHAT-UIN': self._x_wechat_uin,
        }

        req = url_request.Request(url, data=data, headers=headers, method='POST')

        try:
            with url_request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode('utf-8')
                data = json.loads(raw) if raw else {}
                # 顶层非 dict（null/数组）按错误处理——调用方普遍 resp.get(...)，
                # 放过去会在业务层炸 AttributeError 而非拿到错误字典
                if not isinstance(data, dict):
                    return {'ret': -998, 'errmsg': 'non-dict JSON body'}
                return data
        except HTTPError as e:
            # 诊断用的 body 读取自身可能抛（服务端返回错误码后 body 截断/
            # 超时）——不捕获会从 handler 逃逸，绕过兄弟分支直接抛给调用方
            try:
                raw = e.read().decode('utf-8', errors='replace')
            except Exception:
                raw = ''
            # 上游/网关错误 body 可能回显 Authorization 凭据——记日志前替换掉
            # 自身 bot_token（截断不保证脱敏，见 ARCHITECTURE.md 3.5）
            safe_raw = raw.replace(self.token, '[REDACTED]') if self.token else raw
            logger.warning('[ilink] HTTP %d on %s: %s', e.code, path, safe_raw[:200])
            return {'ret': -999, 'errmsg': f'HTTP {e.code}'}
        except socket.timeout:
            # 读响应体阶段的超时不被 urllib 包装成 URLError，裸抛 socket.timeout
            return self._timeout_response(path, long_poll)
        except URLError as e:
            if isinstance(e.reason, socket.timeout):
                return self._timeout_response(path, long_poll)
            # DNS 解析失败、连接拒绝等传输错误必须返回错误——send_message /
            # send_typing 共用本方法，把传输失败伪装成成功会让调用方把发送
            # 失败当成功（spec 要求发送失败必须让 Hook 回退终端）
            logger.warning('[ilink] Transport error on %s: %s', path, e.reason)
            return {'ret': -998, 'errmsg': f'transport: {e.reason}'}
        except Exception as e:
            logger.warning('[ilink] Request failed on %s: %s', path, e)
            return {'ret': -998, 'errmsg': str(e)}

    @staticmethod
    def _timeout_response(path: str, long_poll: bool) -> Dict[str, Any]:
        """超时的语义映射：long-poll 空闲 vs 出站失败（见 _request docstring）"""
        if long_poll:
            logger.debug('[ilink] Long-poll idle timeout on %s', path)
            return {'ret': 0, 'msgs': None, '_timeout': True}
        logger.warning('[ilink] Outbound timeout on %s (delivery unconfirmed)', path)
        return {'ret': -998, 'errmsg': 'outbound timeout'}

    def get_updates(self, cursor: str) -> Dict[str, Any]:
        """Long-Poll 获取消息（超时 = 空闲，返回 _timeout）"""
        body = {
            'get_updates_buf': cursor,
            'base_info': {'channel_version': CHANNEL_VERSION},
        }
        return self._request('/ilink/bot/getupdates', body, long_poll=True)

    def send_message(self, to_user_id: str, text: str,
                     context_token: str) -> Dict[str, Any]:
        """发送单条文本消息（不分片）

        Returns:
            成功响应为 `{"message_id": <int>}`（实测 2026-09-22，调用方
            据此落路由锚点，D3）；本地错误（超时/传输/非 dict 响应）返回
            ret/errmsg；上游错误码原样透传（如配额耗尽 ret=-2 无 errmsg，
            D5）。超过分片阈值的文本由调用方（adapter _send_text）切分后
            逐条调用
        """
        body = {
            'msg': {
                'from_user_id': '',
                'to_user_id': to_user_id,
                'client_id': f'ca-{self._rand_hex(8)}',
                'message_type': MESSAGE_TYPE_BOT,
                'message_state': 2,
                'item_list': [
                    {
                        'type': ITEM_TEXT,
                        'text_item': {'text': text},
                    }
                ],
                'context_token': context_token,
            },
            'base_info': {'channel_version': CHANNEL_VERSION},
        }
        resp = self._request('/ilink/bot/sendmessage', body)
        if isinstance(resp, dict) and resp.get('ret', 0) == 0 \
                and resp.get('errcode', 0) == 0:
            # 成功路径也留痕（失败在 _request 层已有 warning）——
            # 出站「到底发没发」是排查注册文案/通知问题的关键观测点
            logger.info('[ilink] Message sent to %s (id=%s, %d chars)',
                        to_user_id[:16], resp.get('message_id', '?'),
                        len(text))
        return resp

    def send_typing(self, to_user_id: str, context_token: str) -> Dict[str, Any]:
        """显示"正在输入"指示器（替代飞书 ⏳ 表情）"""
        body = {
            'to_user_id': to_user_id,
            'context_token': context_token,
            'base_info': {'channel_version': CHANNEL_VERSION},
        }
        return self._request('/ilink/bot/sendtyping', body)


# =============================================================================
# 消息分片（三级降级装箱）
# =============================================================================


def split_text(text: str, max_bytes: int = MESSAGE_SPLIT_THRESHOLD) -> List[str]:
    """按 段落（空行）→ 行 → 硬切 三级降级装箱，预算按 UTF-8 字节计
    （服务端按字节限长，按字符计会让纯中文消息整条超限被拒发）

    供 adapter（_send_text）分片编排。等长硬切会把末行「恢复会话」
    劈成残缺命令（templates/wechat 各模板都把它沉底），按 agent 名
    特判又会把 agent 知识漏进分片层——结构边界对两者都中立。切分点
    的分隔符不保留。
    """
    if not text:
        return []
    if _byte_len(text) <= max_bytes:
        return [text] if text.strip() else []

    chunks: List[str] = []
    for para_box in _pack_units(text.split('\n\n'), '\n\n', max_bytes):
        if _byte_len(para_box) <= max_bytes:
            chunks.append(para_box)
            continue
        # 单个段落超限 → 退到行边界重新装箱
        for line_box in _pack_units(para_box.split('\n'), '\n', max_bytes):
            if _byte_len(line_box) <= max_bytes:
                chunks.append(line_box)
                continue
            # 单行超限（无换行的长 JSON / 日志）→ 只能硬切这一行
            chunks.extend(_hard_split(line_box, max_bytes))
    # 空白片不产出（split 伪影或连续空行装箱产物）——接收端看是
    # 空白消息，message_id 还会抢占锚点；有文字内容的片不受影响
    return [c for c in chunks if c.strip()]


def _byte_len(s: str) -> int:
    return len(s.encode('utf-8'))


def _pack_units(units: List[str], sep: str, max_bytes: int) -> List[str]:
    """把 units 用 sep 重新装箱，每箱尽量接近但不超过 max_bytes（UTF-8 字节）

    单个 unit 自身超限时原样成箱（本层只装箱、不切分），由调用方按更细
    的边界继续降级。buf 用 None 而非空串表示「尚未开箱」——空段落
    （连续空行）是合法 unit，falsy 判断会把它与未开箱混同。独立成箱
    的空段（换箱或收尾时）原样传出，由 split_text 出口统一过滤
    """
    sep_bytes = _byte_len(sep)
    boxes: List[str] = []
    buf: Optional[str] = None
    buf_bytes = 0
    for unit in units:
        unit_bytes = _byte_len(unit)
        if buf is None:
            buf, buf_bytes = unit, unit_bytes
            continue
        if buf_bytes + sep_bytes + unit_bytes <= max_bytes:
            buf += sep + unit
            buf_bytes += sep_bytes + unit_bytes
        else:
            boxes.append(buf)
            buf, buf_bytes = unit, unit_bytes
    if buf is not None:
        boxes.append(buf)
    return boxes


def _hard_split(line: str, max_bytes: int) -> List[str]:
    """按字节预算硬切单行——多字节字符不劈开

    UTF-8 每字符最多 4 字节，预算 ≥4 时单字符总能放入新片；预算更小
    时超出预算的首字符留在当前片（i > start 避免切出空片），不静默丢弃。
    """
    pieces: List[str] = []
    start = 0
    used = 0
    for i, ch in enumerate(line):
        ch_bytes = _byte_len(ch)
        if used + ch_bytes > max_bytes and i > start:
            pieces.append(line[start:i])
            start = i
            used = 0
        used += ch_bytes
    pieces.append(line[start:])
    return pieces


# =============================================================================
# 消息去重（5 分钟滑动窗口）
# =============================================================================


class DedupCache:
    """5 分钟滑动窗口消息去重（cursor 重置场景可能返回重复消息）

    每条流各持一个（同 owner 多 token 流并存也不共享）——共享会让
    不同 owner/流的同源消息误判重复或互相挤占
    """

    WINDOW_SEC = 300

    def __init__(self) -> None:
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()

    def is_dup(self, msg: Dict[str, Any]) -> bool:
        key = (
            f"{msg.get('from_user_id', '')}|{msg.get('message_id', '')}"
            f"|{msg.get('seq', '')}|{msg.get('create_time_ms', '')}"
            f"|{msg.get('client_id', '')}"
        )
        now = time.time()
        with self._lock:
            expired = [k for k, t in self._seen.items() if now - t > self.WINDOW_SEC]
            for k in expired:
                del self._seen[k]
            if key in self._seen:
                return True
            self._seen[key] = now
            return False


# =============================================================================
# 消息解析
# =============================================================================


def parse_message_text(msg: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """提取消息文本和引用文本

    Returns:
        (text, ref_text) — ref_text 为 None 表示无引用
    """
    text_parts: List[str] = []
    ref_text: Optional[str] = None

    for item in msg.get('item_list', []) or []:
        item_type = item.get('type', 0)

        if item_type == ITEM_TEXT:
            text_item = item.get('text_item') or {}
            if text_item.get('text'):
                text_parts.append(text_item['text'])

        # 引用消息（Spike 验证：ref_msg 仅含 msg_id，无文本内容）
        ref_msg = item.get('ref_msg')
        if ref_msg:
            inner = ref_msg.get('message_item') or {}
            inner_text_item = inner.get('text_item') or {}
            ref_content = inner_text_item.get('text', '')
            ref_title = ref_msg.get('title', '')
            ref_text = ref_content or ref_title

    return '\n'.join(text_parts), ref_text
