"""通知配置存储

归属端: Callback 后端
使用方: callback.py

管理运行时通知配置覆盖（如 @ 谁、@ 时段），持久化到 runtime/notify_config.json。
用户通过 /notify 命令修改配置，hook 脚本读取对应字段。

飞书网关不应直接调用此 Store，应通过 Callback 后端的 HTTP 接口间接访问。
"""

import re
import time
import logging
from typing import Dict, Any

from stores.json_store import JsonStore

logger = logging.getLogger(__name__)


HOOK_NAMES = ('prompt', 'permission', 'stop')


class NotifyConfigStore(JsonStore):
    """管理运行时通知配置覆盖（单例 + 文件持久化）

    存储格式 (notify_config.json):
    {
        "at_user": "all",                   // @ 谁: self/all/<user_id>/off
        "at_start": "08:00",                // @ 时段起始（可选）
        "at_end": "22:00",                  // @ 时段结束（可选）
        "permission_delay": 60,             // 权限通知延迟秒数（可选）
        "template": "my-style",             // 模板档位名（目录名，限字母数字-_；可选，缺省默认档）
        "hook_prompt_enabled": true,        // UserPromptSubmit 通知开关
        "hook_permission_enabled": true,    // PermissionRequest 通知开关
        "hook_stop_enabled": true,          // Stop 通知开关
        "updated_at": 1749582880
    }

    - at_user 不存在时等同于 self（@ owner）
    - at_start/at_end 不存在时等同于 always（全天 @）
    - permission_delay 不存在时默认 0（立即发送）
    - template 不存在时为默认档（根目录平铺模板，档位目录级联见渲染层）
    - 三个 hook 通知开关默认均为 true（开启）
    - 文件不存在时等同于全部默认
    """

    STORE_NAME = 'notify_config'
    LOG_TAG = 'notify-config-store'

    def _post_init(self):
        self._migrate_permission_delay()
        self._migrate_hook_switches()

    def get_config(self) -> Dict[str, Any]:
        """读取完整配置。文件不存在或解析失败返回 {}。"""
        with self._file_lock:
            return self._load()

    def set_at_user(self, at_user: str) -> bool:
        """设置 at_user（merge，保留 at_start/at_end）。

        Args:
            at_user: self/all/<user_id>/off

        Returns:
            是否保存成功
        """
        value = (at_user or '').strip()
        if not value:
            return False
        with self._file_lock:
            data = self._load()
            data['at_user'] = value
            data['updated_at'] = int(time.time())
            return self._save(data)

    def set_time_range(self, at_start: str, at_end: str) -> bool:
        """设置 @ 时段（merge，保留 at_user）。

        Args:
            at_start: 起始时间，格式 HH:MM
            at_end: 结束时间，格式 HH:MM

        Returns:
            是否保存成功
        """
        at_start = (at_start or '').strip()
        at_end = (at_end or '').strip()
        if not at_start or not at_end:
            return False
        with self._file_lock:
            data = self._load()
            data['at_start'] = at_start
            data['at_end'] = at_end
            data['updated_at'] = int(time.time())
            return self._save(data)

    def clear_time_range(self) -> bool:
        """清除 @ 时段（保留 at_user）。

        Returns:
            是否保存成功
        """
        with self._file_lock:
            data = self._load()
            data.pop('at_start', None)
            data.pop('at_end', None)
            data['updated_at'] = int(time.time())
            return self._save(data)

    def set_permission_delay(self, delay: int) -> bool:
        """设置权限通知延迟秒数（merge，保留其他字段）。

        Args:
            delay: 延迟秒数（非负整数）

        Returns:
            是否保存成功
        """
        if delay < 0:
            return False
        with self._file_lock:
            data = self._load()
            data['permission_delay'] = delay
            data['updated_at'] = int(time.time())
            return self._save(data)

    def clear_permission_delay(self) -> bool:
        """清除权限通知延迟覆盖（保留其他字段）。

        Returns:
            是否保存成功
        """
        with self._file_lock:
            data = self._load()
            data.pop('permission_delay', None)
            data['updated_at'] = int(time.time())
            return self._save(data)

    def set_template_variant(self, variant: str) -> bool:
        """设置通知模板档位（merge，保留其他字段）。

        Args:
            variant: 档位名（任意自定义名，限字母数字-_——即模板目录
                名；渲染层按档位子目录级联，目录或模板缺失时回退默认）

        Returns:
            是否保存成功
        """
        value = variant.strip() if isinstance(variant, str) else ''
        # 档位名即模板目录名：限安全字符集（防路径穿越），不设枚举；
        # default 为保留名（无档位/回退默认的哨兵，清除命令专用）
        if value == 'default' or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
            return False
        with self._file_lock:
            data = self._load()
            data['template'] = value
            data['updated_at'] = int(time.time())
            return self._save(data)

    def clear_template_variant(self) -> bool:
        """清除模板档位覆盖，回退默认档（保留其他字段）。

        Returns:
            是否保存成功
        """
        with self._file_lock:
            data = self._load()
            data.pop('template', None)
            data['updated_at'] = int(time.time())
            return self._save(data)

    def set_hook_switch(self, name: str, enabled: bool) -> bool:
        """开启或关闭指定 hook 的通知。"""
        if name not in HOOK_NAMES or not isinstance(enabled, bool):
            return False
        with self._file_lock:
            data = self._load()
            data[f'hook_{name}_enabled'] = enabled
            data['updated_at'] = int(time.time())
            return self._save(data)

    # =========================================================================
    # 迁移
    # =========================================================================

    def _migrate_permission_delay(self) -> None:
        """将 .env 的 PERMISSION_NOTIFY_DELAY 迁移到 notify_config.json（一次性）。

        仅当 json 文件中没有 permission_delay 字段时执行，写入后不再重复。
        """
        data = self._load()
        if 'permission_delay' in data:
            return
        try:
            from config import get_config
            value = get_config('PERMISSION_NOTIFY_DELAY', '0')
            delay = int(value)
        except (ValueError, ImportError):
            delay = 0
        if delay < 0:
            delay = 0
        data['permission_delay'] = delay
        data['updated_at'] = int(time.time())
        if self._save(data):
            logger.info("[notify-config-store] Migrated PERMISSION_NOTIFY_DELAY=%d", delay)
        else:
            logger.warning("[notify-config-store] Failed to migrate PERMISSION_NOTIFY_DELAY")

    def _migrate_hook_switches(self) -> None:
        """仅补齐尚未迁移的开关，保留用户通过 /notify 写入的值。"""
        from config import get_config

        data = self._load()
        legacy_keys = {'prompt': 'HOOK_USER_PROMPT_ENABLED',
                       'permission': 'HOOK_PERMISSION_ENABLED',
                       'stop': 'HOOK_STOP_ENABLED'}
        changed = False
        for name, env_key in legacy_keys.items():
            key = f'hook_{name}_enabled'
            if key not in data:
                data[key] = get_config(env_key, 'true') != 'false'
                changed = True
        if changed:
            data['updated_at'] = int(time.time())
            if not self._save(data):
                logger.warning("[notify-config-store] Failed to migrate hook switches")
