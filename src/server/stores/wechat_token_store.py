"""WeChat Bot Token 存储

归属端: Callback 后端（IM_PLATFORM=wechat 模式）
使用方: main.py（启动时加载，登录后保存），WeChatAdapter（间接通过本 store 管理 token）

存储 iLink 扫码登录后的 bot_token + owner_id（ilink_user_id）。
bot_token 是长期凭证，由 iLink 颁发，无明确过期时间。
失效场景：腾讯风控终止。失效后需手动删除 token 文件触发重新扫码。
"""

import logging
import time
from typing import Optional, Tuple

from stores.json_store import JsonStore

logger = logging.getLogger(__name__)


class WeChatTokenStore(JsonStore):
    """管理 iLink bot_token + owner_id

    数据结构:
    {
        "bot_token": "900432ee259d@im.bot:xxxxx",      # iLink Bearer 凭证
        "owner_id": "o9cq801lHTc8@im.wechat",          # ilink_user_id，发消息时作为 receive_id
        "updated_at": 1783155272                       # Unix 时间戳，重新扫码时刷新
    }

    文件权限 0600 由基类保证（atomic_write_json 经 tempfile.mkstemp 落盘、
    os.replace 保留权限），spec 要求，test_file_permission_0600 钉住
    """

    STORE_NAME = 'wechat_token'
    LOG_TAG = 'wechat-token-store'

    def save(self, bot_token: str, owner_id: str) -> bool:
        """保存扫码登录结果"""
        with self._file_lock:
            data = {
                'bot_token': bot_token,
                'owner_id': owner_id,
                'updated_at': int(time.time()),
            }
            return self._save(data)

    def load(self) -> Optional[Tuple[str, str]]:
        """读取 token + owner_id

        Returns:
            (bot_token, owner_id)，无记录返回 None
        """
        with self._file_lock:
            data = self._load()
            token = data.get('bot_token', '')
            owner_id = data.get('owner_id', '')
            if not token or not owner_id:
                return None
            return token, owner_id
