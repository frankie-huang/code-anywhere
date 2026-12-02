"""WeChat Long-Poll 状态存储

归属端: 网关（IM_PLATFORM=wechat 模式）
使用方: WeChatAdapter（Long-Poll 推进时写 cursor，收消息时写 context_tokens）

存储 Long-Poll 的两类推进状态，键形态 "{owner}:{token_fp}"——
每 (owner, token) 一条监听流，cursor 是该流收件箱的专属位点、
context_token 配流不配 owner，共享低维键会互相覆盖串号：
- cursor（消费位点，重启还原后继续拉取）
- context_tokens（iLink 会话上下文凭证，用户发消息时服务端签发，
  bot 回复时使用）

注意：iLink 限制每收到 1 条用户消息，bot 仅可回复约 10 条（ret=-2 表示配额
耗尽），需用户再次发消息刷新配额。token 本身的纯时间有效期未隔离验证过。
"""

import logging
from stores.json_store import JsonStore

logger = logging.getLogger(__name__)


class WeChatLongPollStore(JsonStore):
    """管理 per-(owner, token) 的 Long-Poll cursor 与 context_tokens 缓存

    数据结构:
    {
        "<owner_id>:<token_fp>": {
            "cursor": "ilink long-poll cursor 字符串",
            "context_tokens": {
                "<peer_user_id>": "context_token_yyy",
            }
        }
    }
    """

    STORE_NAME = 'wechat_long_poll'
    LOG_TAG = 'wechat-long-poll-store'

    @staticmethod
    def _key(owner_id: str, token_fp: str) -> str:
        """存储键：流维度（每 (owner, token) 一条监听流）"""
        return f'{owner_id}:{token_fp}'

    def get_cursor(self, owner_id: str, token_fp: str) -> str:
        key = self._key(owner_id, token_fp)
        with self._file_lock:
            return (self._load().get(key, {}) or {}).get('cursor', '') or ''

    def save_cursor(self, owner_id: str, cursor: str,
                    token_fp: str) -> bool:
        """持久化该流的 cursor（同时保留同键 context_tokens 等）"""
        key = self._key(owner_id, token_fp)
        with self._file_lock:
            data = self._load()
            entry = data.get(key, {}) or {}
            entry['cursor'] = cursor
            data[key] = entry
            return self._save(data)

    def get_context_token(self, owner_id: str, peer_user_id: str,
                          token_fp: str) -> str:
        key = self._key(owner_id, token_fp)
        with self._file_lock:
            tokens = (self._load().get(key, {}) or {}
                      ).get('context_tokens', {}) or {}
            return tokens.get(peer_user_id, '') or ''

    def save_context_token(self, owner_id: str, peer_user_id: str,
                           context_token: str, token_fp: str) -> bool:
        """缓存该流对某用户的 context_token（同时保留 cursor 等）

        值未变化时跳过磁盘写（避免 Long-Poll 收消息热路径上每条都做 atomic rewrite）。
        """
        key = self._key(owner_id, token_fp)
        with self._file_lock:
            data = self._load()
            entry = data.get(key, {}) or {}
            tokens = entry.get('context_tokens', {}) or {}
            if tokens.get(peer_user_id) == context_token:
                return True
            tokens[peer_user_id] = context_token
            entry['context_tokens'] = tokens
            data[key] = entry
            return self._save(data)
