"""AuthToken 存储

归属端: Callback 后端
使用方: register.py (注册时保存), auth_token.py (验证时读取)

存储网关注册后返回的全局 auth_token，用于验证来自飞书网关和 Shell 脚本的请求。
飞书网关不应直接调用此 Store，应通过 X-Auth-Token header 传递令牌。
"""

import os
import time
import logging
from typing import Optional

from stores.json_store import JsonStore

logger = logging.getLogger(__name__)


class AuthTokenStore(JsonStore):
    """管理 auth_token 的存储（按 IM_PLATFORM 分文件）

    文件名 auth_token_<platform>（如 auth_token_feishu，经基类的
    _store_filename 钩子注入）——单机多平台
    切换时各平台的 token 互不覆盖；网关侧 binding 本就 per-owner，此前
    单值文件会让切回的平台带着别人的 token 撞换绑门。存量无后缀的
    auth_token.json 由 _migrate_legacy_file 在 _post_init 按当前平台改名。
    """

    STORE_NAME = 'auth_token'   # 逻辑名（迁移扫描旧文件名用）
    LOG_TAG = 'auth-token-store'

    # token 内存缓存（get() 直接读，不落盘往返），_post_init 写入。
    # 读写都走 self._token 保持每实例独立；勿用 AuthTokenStore._token= 类限定赋值，
    # 否则串到共享类属性。
    _token: Optional[str] = None

    def _store_filename(self):
        from config import get_config
        platform = get_config('IM_PLATFORM', 'feishu') or 'feishu'
        return f'auth_token_{platform}.json'

    def _post_init(self):
        # 先迁存量文件再 load——迁移后的文件名直接被下方加载
        self._migrate_legacy_file()
        # 启动时把文件中的 token 加载到内存缓存（空值 → None）。
        # 本地兜底：唯一在启动期饿汉加载且无业务层兜底的 store，脏文件不应阻断启动
        # （token 可重新注册恢复），故吞掉非常规异常降级为无 token。
        try:
            self._token = self._load().get('auth_token', '') or None
        except Exception as e:
            logger.warning("[auth-token-store] Failed to load token: %s", e)
            self._token = None
        if self._token:
            logger.info("[auth-token-store] Loaded token from file")

    def _migrate_legacy_file(self) -> bool:
        """存量 auth_token.json 改名为当前平台的分文件

        _post_init 在 load 前调用一次。目标已存在时不覆盖（已在新体系
        下注册过）。旧数据迁移，待所有部署升级过本版本后可删去。

        按当前平台而非固定飞书迁移——有意取舍：分文件机制（10 月）
        晚于微信接入（7 月），此前的单文件被两平台共用，存量归属不可
        知（token 内容判不出平台）。按当前平台迁对「沿用原平台升级」
        的主路径正确；「升级即切换平台」时被离开平台的 token 会被
        迁错并覆盖，代价收敛为切回时一次重新授权（token 与
        bot_open_id 随注册回写全回）。勿改为按固定平台或双写迁移
        （会把主路径搞坏）。
        """
        legacy = os.path.join(self.data_dir, 'auth_token.json')
        if not os.path.exists(legacy):
            return False
        if os.path.exists(self.file_path):
            logger.info("[auth-token-store] Legacy file kept (platform file "
                        "already exists): %s", legacy)
            return False
        try:
            os.rename(legacy, self.file_path)
        except OSError as e:
            logger.error("[auth-token-store] Failed to migrate legacy "
                         "token file: %s", e)
            return False
        logger.info("[auth-token-store] Migrated legacy token file -> %s",
                    self.file_path)
        return True

    def save(self, owner_id: str, auth_token: str, bot_open_id: str = '') -> bool:
        """保存 auth_token

        Args:
            owner_id: 飞书用户 ID
            auth_token: 认证令牌
            bot_open_id: 机器人 open_id（可选，注册时由网关传入，用于消息中 @机器人）

        Returns:
            是否保存成功
        """
        with self._file_lock:
            try:
                self._token = auth_token
                data = {
                    'owner_id': owner_id,
                    'auth_token': auth_token,
                    'updated_at': int(time.time())
                }
                # 每次都写入 bot_open_id（即使是空值），避免切换网关后残留旧机器人 ID
                data['bot_open_id'] = bot_open_id
                return self._save(data)
            except Exception as e:
                logger.error(f"[auth-token-store] Failed to save token: {e}")
                return False

    def get(self) -> str:
        """获取存储的 auth_token（线程安全）

        Returns:
            存储的 auth_token，不存在返回空字符串
        """
        with self._file_lock:
            return self._token or ''

    def delete(self, owner_id: str) -> bool:
        """删除 auth_token（仅当文件记录的 owner 与参数一致）

        Args:
            owner_id: owner 标识——文件里存的 owner_id 与之不符时不清
                （分文件体系下单值文件归属另一平台，无条件清空会误伤）

        Returns:
            是否删除成功（owner 不匹配返回 False 且不动文件）
        """
        with self._file_lock:
            try:
                data = self._load()
                stored_owner = str(data.get('owner_id', ''))
                if stored_owner and stored_owner != owner_id:
                    logger.warning("[auth-token-store] Delete skipped: "
                                   "stored owner %s != %s",
                                   stored_owner[:16], owner_id[:16])
                    return False
                # 清空：清内存缓存 + 持久化为空 dict
                self._token = None
                if not self._save({}):
                    return False
                logger.info(f"[auth-token-store] Deleted token for {owner_id}")
                return True
            except Exception as e:
                logger.error(f"[auth-token-store] Failed to delete token: {e}")
                return False
