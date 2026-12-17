"""Message-Session 映射存储

归属端: 网关
使用方: handlers/feishu（/gw/feishu/send 出站落锚点与 reply_to 归属校验）、
        services/session_facade（会话定位）、handlers/wechat
        （/gw/wechat/send 出站落锚点与题目持久化）、wechat_adapter 的
        _parse_message（入站引用锚点路由，D4c）

维护消息锚点 → session 信息的映射，用于将用户回复路由到正确的 Callback 后端；
锚点被 get 命中即续期，各读取方无需分别处理。
微信侧另存问卷题目结构（见类 docstring）。
Callback 后端的路由和逻辑不应直接调用此 Store。
"""

import time
import logging
from typing import Any, Dict, List, Optional

from stores.json_store import JsonStore

logger = logging.getLogger(__name__)


class MessageSessionStore(JsonStore):
    """管理消息锚点 -> session 信息的映射，并存放微信问卷题目结构

    key 不透明，由调用方决定：飞书用平台 message_id；微信拼
    "{owner_id}:{message_id}"（锚点）与 "{owner_id}:questions:{request_id}"
    （问卷题目），见 change design.md D3/D1。

    两类记录共用 created_at 与同一条过期清理路径，过期天数随
    SESSION_EXPIRE_DAYS（经 initialize 传入）。created_at 是过期起点：锚点
    被 get 命中即刷新为当前时间，持续被引用的锚点不会因闲置到期。

    消息锚点:
    {
        "<message_id>": {
            "session_id": "xxx",
            "project_dir": "/path/to/project",
            "created_at": 1706745600,
            "request_id": "req-1",      # 可选，微信写入
            "type": "permission"        # 可选，微信写入（决定关键词语义）
        }
    }

    问卷题目:
    {
        "<questions_key>": {
            "created_at": 1706745600,
            "questions": [                  # ask_question.py parse 的输出
                {
                    "index": 0,
                    "question": "用哪种缓存方案？",
                    "header": "缓存",
                    "multi_select": false,
                    "options": [
                        {"index": 0, "label": "Redis", "description": "独立部署",
                         "value": "Redis", "display": "Redis - 独立部署"}
                    ]
                }
            ]
        }
    }

    网关据此把用户回复的编号映射回 value（如 "1: 2" → 第 1 题第 2 个选项
    的 value），multi_select 决定逗号多值是否合法。
    """

    STORE_NAME = 'message_sessions'
    LOG_TAG = 'message-session-store'

    # 过期时间（秒），默认 30 天，由 initialize(expire_seconds=...) 覆盖
    _expire_seconds: int = 30 * 24 * 3600

    @classmethod
    def initialize(cls, data_dir: str,
                   expire_seconds: Optional[int] = None) -> 'MessageSessionStore':
        """初始化单例实例；expire_seconds 覆盖过期时间（秒）"""
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls(data_dir)
            if expire_seconds is not None:
                cls._instance._expire_seconds = expire_seconds
            return cls._instance

    def save(self, message_id: str, session_id: str, project_dir: str,
             request_id: str = '', record_type: str = '') -> bool:
        """保存映射关系

        Args:
            message_id: 消息锚点 key（飞书直接用平台 message_id；微信由调用方
                拼 "{owner_id}:{message_id}"——实测未证明 id 跨 bot 唯一，前缀
                保守隔离，见 change design.md D3）
            session_id: 会话 ID
            project_dir: 项目工作目录
            request_id: 可选，权限请求/问卷 ID（微信写入、飞书不传——落盘
                形状不变）
            record_type: 可选，通知类型（permission / ask_question / stop /
                user_prompt），审批关键词与问卷答案的语义判定依据（D1）；
                save 为整条替换，微信调用方须一次写入全部字段、不回写同 key

        Returns:
            是否保存成功
        """
        with self._file_lock:
            try:
                data = self._load()
                item = {
                    'session_id': session_id,
                    'project_dir': project_dir,
                    'created_at': int(time.time())
                }
                # 可选字段非空才落盘——飞书调用不传时保持既有形状（零行为变化）
                if request_id:
                    item['request_id'] = request_id
                if record_type:
                    item['type'] = record_type
                data[message_id] = item
                result = self._save(data)
                if result:
                    logger.info(f"[message-session-store] Saved mapping: {message_id} -> {session_id}")
                return result
            except Exception as e:
                logger.error(f"[message-session-store] Failed to save mapping: {e}")
                return False

    def get(self, message_id: str) -> Optional[Dict[str, Any]]:
        """获取映射关系，命中时顺带续期（刷新 created_at），其余字段原样保留

        读取即续期：能读到一个锚点，说明它正在被用来路由（用户引用回复、
        出站时回复某条消息），持续被依赖的锚点（如话题根）才不会因闲置
        到期。只改 created_at——save 是整条替换，会洗掉微信锚点的
        request_id / type。查询与续期在同一把锁内，只读一次盘。

        Args:
            message_id: 消息锚点 key（与 save 传入的同一个不透明 key）

        Returns:
            映射信息字典（续期落盘失败时照常返回，原到期时间继续生效）；
            不存在或已过期返回 None
        """
        with self._file_lock:
            try:
                data = self._load()
                now_ts = time.time()
                item = data.get(message_id)
                if not item:
                    return None

                # 检查过期
                if now_ts - item.get('created_at', 0) > self._expire_seconds:
                    logger.info(f"[message-session-store] Mapping expired: {message_id}")
                    del data[message_id]
                    self._save(data)
                    return None
            except Exception as e:
                # 不记 key：非法 key 可达请求体上限，在锁内格式化会阻塞读写
                logger.error(f"[message-session-store] Failed to get mapping: {e}")
                return None
            now = int(now_ts)
            # 同秒去抖：用户连发消息时逐条落盘整表没必要，过期按天判断、
            # 秒级精度本就过剩
            if item.get('created_at', 0) >= now:
                return item
            # 续期尽力而为：落盘失败或抛异常都不影响本次命中
            item['created_at'] = now
            try:
                error = None if self._save(data) else 'write failed'
            except Exception as e:
                error = f'{type(e).__name__}: {e}'
            if error:
                logger.error(f"[message-session-store] Failed to touch mapping "
                             f"{message_id} (session={item.get('session_id', '')}, "
                             f"request={item.get('request_id', '')}): {error}")
            return item

    def save_batch(self, keys: List[str], session_id: str,
                   project_dir: str, request_id: str = '',
                   record_type: str = '') -> bool:
        """整批保存多条同值锚点（微信分片通知用，D3 残留契约）

        单次落盘保证原子性：失败 = 本批完全没写入（无部分残留——
        分片消息逐片 save 的中途失败会让已落片可路由，把决策发往
        已回退终端的请求）。字段语义同 save。
        """
        with self._file_lock:
            try:
                data = self._load()
                item = {
                    'session_id': session_id,
                    'project_dir': project_dir,
                    'created_at': int(time.time())
                }
                if request_id:
                    item['request_id'] = request_id
                if record_type:
                    item['type'] = record_type
                for key in keys:
                    data[key] = dict(item)
                result = self._save(data)
                if result:
                    logger.info(f"[message-session-store] Saved {len(keys)} "
                                f"mappings -> {session_id}")
                return result
            except Exception as e:
                logger.error(f"[message-session-store] Failed to save batch: {e}")
                return False

    def save_questions(self, questions_key: str,
                       questions: List[Dict[str, Any]]) -> bool:
        """保存问卷题目结构（微信，D1 的「题目 schema」）

        Args:
            questions_key: 由调用方拼 "{owner_id}:questions:{request_id}"
                （owner 隔离与锚点 key 约定一致）
            questions: 中立题目结构（ask_question.py parse 输出），网关据此
                做 编号→value 映射

        Returns:
            是否保存成功

        value 由本方法包装顶层 created_at——get()/cleanup_expired() 假设
        value 是含 created_at 的 dict；绕过本方法直接写入裸题目列表会让
        这两条路径在该记录上抛 AttributeError（被吞掉），记录无法过期
        清理且中止整次 cleanup。
        """
        with self._file_lock:
            try:
                data = self._load()
                data[questions_key] = {
                    'created_at': int(time.time()),
                    'questions': questions,
                }
                result = self._save(data)
                if result:
                    logger.info(f"[message-session-store] Saved questions: {questions_key}")
                return result
            except Exception as e:
                logger.error(f"[message-session-store] Failed to save questions: {e}")
                return False

    def get_questions(self, questions_key: str) -> Optional[List[Dict[str, Any]]]:
        """读取问卷题目结构（微信，D1 的「题目 schema」）

        Args:
            questions_key: 与 save_questions 传入的同一个 key

        Returns:
            中立题目结构，不存在或已过期返回 None
        """
        with self._file_lock:
            try:
                data = self._load()
                item = data.get(questions_key)
                if not item:
                    return None

                # 检查过期
                if time.time() - item.get('created_at', 0) > self._expire_seconds:
                    logger.info(f"[message-session-store] Questions expired: {questions_key}")
                    del data[questions_key]
                    self._save(data)
                    return None

                return item.get('questions')
            except Exception as e:
                logger.error(f"[message-session-store] Failed to get questions: {e}")
                return None

    def cleanup_expired(self) -> int:
        """清理过期数据

        Returns:
            清理的条目数量
        """
        with self._file_lock:
            try:
                data = self._load()
                now = time.time()
                expired = [
                    k for k, v in data.items()
                    if now - v.get('created_at', 0) > self._expire_seconds
                ]
                for k in expired:
                    del data[k]
                if expired:
                    self._save(data)
                    logger.info(f"[message-session-store] Cleaned {len(expired)} expired mappings")
                return len(expired)
            except Exception as e:
                logger.error(f"[message-session-store] Failed to cleanup: {e}")
                return 0
