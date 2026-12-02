"""Session-Chat 映射存储

归属端: Callback 后端
使用方: callback.py, agent.py
对外接口:
    - /cb/session/get-chat-id / get-last-message-id / set-last-message-id
    - /cb/session/ensure-chat（group 模式懒创建群聊）
    - /cb/session/get-info（按 session_id 返回权威字段，含 dissolved 状态）
    - /cb/session/mute
    - /cb/session/set-meta（hook 上报会话元数据：project_dir/agent_type + env 快照 + transcript 路径）
    - /cb/session/invalidate-chats（gateway 解散群后调用，标记所有引用该 chat_id 的记录为 dissolved 状态）

维护 session_id → session 语义数据（chat_id、command、dissolved、muted_at、活跃时间等）。
群聊层数据（chat_id ↔ session_id 反向索引、owner、seq、生命周期）由飞书网关侧
GroupChatStore + GroupSessionStore 独立承担；本 store 只负责 session 自身属性。

dissolved 标记：独立布尔字段，默认不存在。
    - 群解散时 gateway 调 /cb/session/invalidate-chats，本 store 设置 dissolved=True
    - get_session 过滤 dissolved 返回 None（软失效），上层落入"session 不存在"分支：
      ensure-chat 走重建、continue 报错引导 /new
    - attach 通过 save(session_id, new_chat_id) 自动复活（非空 chat_id 清除 dissolved）
    - get_session(include_dissolved=True) 可读取 dissolved session（继承属性、校验存在性等只读场景）
    - 不刷新 updated_at（dissolve 不是活跃信号，保留原值让过期机制正常回收）

过期策略：统一 SESSION_EXPIRE_DAYS（默认 30 天），不区分 group/非 group。
    - 过期=已被清：读侧与写侧统一按不存在处理（唯一物理读在
      _get_session_locked 体内）
    - 跨过过期时间的运行中进程同样按不存在处理（有意为之，差异窗口
      被每小时的 cleanup 截到 1 小时内）
    - gateway 转发 /cb/agent/continue 时 callback 校验 session 是否
      存在，已过期则返回错误，gateway 告知用户 /new
"""

import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from stores.json_store import JsonStore

logger = logging.getLogger(__name__)


class SessionChatStore(JsonStore):
    """管理 session_id -> session 语义数据的存储（归属端: Callback 后端）

    数据结构:

        {
            "session_id": {
                "chat_id": "oc_xxx",               # 飞书群聊 ID；空表示需要 ensure-chat 重建
                "agent_type": "claude",            # agent 类型: 'claude' / 'codex'（旧数据可能缺失，默认视为 claude）
                "command": "claude",               # 使用的命令（可选）
                "last_message_id": "om_xxx",       # 链式回复锚点（可选）
                "transcript_path": "/x.jsonl",     # 会话 transcript 文件路径（可选，hook 上报，事后提取答复用）
                "skip_next_user_prompt": true,     # 跳过下一条 UserPromptSubmit（飞书发起时设置，可选）
                "updated_at": 1706745600,          # 最近更新时间戳
                "project_dir": "/path/to/project", # 项目目录（可选）
                "muted_at": 1706745600,            # 出站静音时间戳（可选）
                "dissolved": true,                 # 群已解散标志（可选）
                "env_overrides": {                 # hook 快照的白名单 env（可选，续聊注入，值可为空串）
                    "ANTHROPIC_BASE_URL": "https://x.com",
                    "NO_PROXY": ""
                },
                "running_pid": 12345,              # 当前运行中的 Agent 进程 PID（可选，0/缺失 = 空闲）
                "pending_prompts": [               # 排队中的指令（可选，容量由上游控制，默认 5）
                    {"session_id": "...", "project_dir": "...", "prompt": "...",
                     "chat_id": "...", "message_id": "...", "command": "..."}
                ],
                "stopped": true                    # /stop 触发标志（可选，抑制错误通知）
            }
        }

    """

    STORE_NAME = 'session_chats'
    LOG_TAG = 'session-chat-store'

    # 默认过期时间（秒），由 config.SESSION_EXPIRE_DAYS 覆盖
    _expire_seconds: int = 30 * 24 * 3600

    @classmethod
    def initialize(cls, data_dir: str, expire_seconds: Optional[int] = None) -> 'SessionChatStore':
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls(data_dir)
                cls._instance.cleanup_runtime_state()
            if expire_seconds is not None:
                cls._instance._expire_seconds = expire_seconds
            return cls._instance

    def backfill_agent_type(self, default: str = 'claude') -> int:
        """为缺少 agent_type 的旧 session 记录补写默认值

        启动时调用一次，处理从旧版本升级的历史数据。

        Returns:
            补写的记录数
        """
        with self._file_lock:
            try:
                data = self._load()
                count = 0
                for entry in data.values():
                    if isinstance(entry, dict) and not entry.get('agent_type'):
                        entry['agent_type'] = default
                        count += 1
                if count > 0:
                    self._save(data)
                    logger.info("[session-chat-store] Backfilled agent_type='%s' for %d sessions",
                                default, count)
                return count
            except Exception as e:
                logger.error("[session-chat-store] Failed to backfill agent_type: %s", e)
                return 0

    def migrate_claude_command(self) -> int:
        """将旧字段 claude_command 迁移为 command

        启动时调用一次，处理从旧版本升级的历史数据。

        Returns:
            迁移的记录数
        """
        with self._file_lock:
            try:
                data = self._load()
                count = 0
                for entry in data.values():
                    if isinstance(entry, dict) and 'claude_command' in entry:
                        entry['command'] = entry.pop('claude_command')
                        count += 1
                if count > 0:
                    self._save(data)
                    logger.info("[session-chat-store] Migrated claude_command -> command for %d sessions",
                                count)
                return count
            except Exception as e:
                logger.error("[session-chat-store] Failed to migrate claude_command: %s", e)
                return 0

    def cleanup_runtime_state(self) -> int:
        """清理进程运行时状态（running_pid / pending_prompts / stopped）

        启动时调用一次。服务重启后这些字段已失效：
        - running_pid 指向的进程已不存在
        - pending_prompts 中的指令无人 drain，会阻塞新消息入队
        - stopped 残留会导致下次正常完成时误吞通知

        Returns:
            清理的记录数
        """
        with self._file_lock:
            try:
                data = self._load()
                count = 0
                for entry in data.values():
                    if not isinstance(entry, dict):
                        continue
                    changed = False
                    for key in ('running_pid', 'pending_prompts', 'stopped'):
                        if key in entry:
                            del entry[key]
                            changed = True
                    if changed:
                        count += 1
                if count > 0:
                    self._save(data)
                    logger.info("[session-chat-store] Cleaned runtime state from %d sessions",
                                count)
                return count
            except Exception as e:
                logger.error("[session-chat-store] Failed to cleanup runtime state: %s", e)
                return 0

    # =========================================================================
    # 写
    # =========================================================================

    def save(self, session_id: str, chat_id: str,
             project_dir: str = '', agent_type: str = '',
             command: str = '') -> bool:
        """保存 session 属性（merge 方式，不传的字段保留旧值；记录
        不存在时从空新建）

        Args:
            session_id: 会话 ID
            chat_id: 飞书群聊 ID；空串视为不覆盖旧值，非空时自动清除 dissolved 标记（复活）
            project_dir: 项目目录（空串视为不覆盖）
            agent_type: agent 类型标识（'claude'/'codex'，空串视为不覆盖）
            command: 命令字符串（空串视为不覆盖）

        Returns:
            是否保存成功
        """
        with self._file_lock:
            try:
                data = self._load()
                old = self._get_session_locked(data, session_id) or {}
                old_chat_id = old.get('chat_id', '')
                entry = dict(old)

                if chat_id:
                    entry['chat_id'] = chat_id
                    # 传入非空 chat_id 等于"session 现在有可用群聊"，自动清除 dissolved
                    entry.pop('dissolved', None)
                entry['updated_at'] = int(time.time())
                if command:
                    entry['command'] = command
                # agent_type：传了才写，空串不动（旧 session 缺失时在读取侧 fallback 到默认值）
                if agent_type:
                    entry['agent_type'] = agent_type
                if project_dir:
                    entry['project_dir'] = project_dir
                # chat_id 变更时清掉旧 last_message_id（旧消息链不再适用）
                if chat_id and old_chat_id and old_chat_id != chat_id:
                    entry.pop('last_message_id', None)

                data[session_id] = entry
                result = self._save(data)
                if result:
                    logger.info("[session-chat-store] Saved mapping: %s -> %s",
                                session_id, chat_id or '(unchanged)')
                return result
            except Exception as e:
                logger.error("[session-chat-store] Failed to save mapping: %s", e)
                return False

    def create_placeholder(self, session_id: str,
                           project_dir: str,
                           agent_type: str = '') -> bool:
        """记录不存在时凭 project_dir/agent_type 建档，缺身份时补写（幂等）

        hook 上报（set-meta）的建档入口，按记录状态分三路：
        - 不存在：新建占位档写入 project_dir/agent_type（无 chat_id，
          出站锚点仍由 save 落）；目录已静音则出生即静音（born-muted）。
          过期残档视同不存在——整档覆盖，旧字段不保留
        - 存在但缺 project_dir（skip 标志空档等）：补写身份，其余字段
          不动；不判目录静音（静音继承只在新建档时，重新继承会打回
          已解除的静音）
        - 存在且有 project_dir：project_dir 跳过；agent_type 非空时覆盖
          （hook 上报的运行类型是权威事实源，可纠正续聊固化的默认值）

        Args:
            session_id: 会话 ID
            project_dir: 项目目录
            agent_type: agent 类型（空则不写字段，缺时补写）

        Returns:
            建档/补写成功或无需处理为 True；参数无效或落盘失败为 False
        """
        if not session_id or not isinstance(session_id, str) or not project_dir:
            return False
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is not None and item.get('project_dir'):
                    # agent_type 覆盖（hook 上报的是 agent 实际运行的类型，
                    # 权威事实源——续聊在身份落库前用默认 agent 启动并写回
                    # 的错误类型，由此在下次上报时纠正）；project_dir 仍不
                    # 覆盖（绑定关系由首次建档确定）
                    if agent_type and item.get('agent_type') != agent_type:
                        item['agent_type'] = agent_type
                        item['updated_at'] = int(time.time())
                        data[session_id] = item
                        if not self._save(data):
                            return False
                    return True
                if item is None:
                    # 不存在（含过期残档）：新建占位档；目录已静音则出生
                    # 即静音（born-muted）。DirectoryStore 运行期取单例
                    # （未初始化降级为不静音）；持本库锁取其锁为单向
                    # 依赖（其不回调本库），无死锁
                    item = {}
                    from stores.directory_store import DirectoryStore
                    dir_store = DirectoryStore.get_instance()
                    if dir_store and dir_store.is_dir_muted(project_dir):
                        item['muted_at'] = int(time.time())
                # 新建档写入身份；已有空档（skip 标志档等）仅补身份——
                # 不判目录静音，重新继承会打回复聊时已解除的静音
                item['project_dir'] = project_dir
                if agent_type:
                    item['agent_type'] = agent_type
                item['updated_at'] = int(time.time())
                data[session_id] = item
                if not self._save(data):
                    return False
                logger.info("[session-chat-store] Created session: %s "
                            "(dir: %s, agent: %s%s)",
                            session_id, project_dir, agent_type,
                            ', muted' if item.get('muted_at') else '')
                return True
            except Exception as e:
                logger.error("[session-chat-store] Failed to create "
                             "placeholder: %s", e)
                return False

    def resolve_chat_id_or_create(self, session_id: str,
                                  project_dir: str = '',
                                  agent_type: str = '') -> Tuple[str, bool]:
        """get-chat-id 的单次锁内解析：读 chat_id/muted，含目录静音继承

        - 记录存在：直接读出（dissolved 视为无 chat_id；已静音 True、
          解除过 False 不打回）
        - 不存在且目录已静音：新建静音占位档（继承），muted=True
        - 不存在且目录未静音：不建档（留给出站锚点），muted=False
        读与继承单次锁内完成，与 set-meta 的并发建档天然串行。

        Args:
            session_id: 会话 ID
            project_dir: 项目目录（不存在时用于静音继承判定与建档）
            agent_type: agent 类型（继承建档时写入，空则不写字段）

        Returns:
            (chat_id, muted)：chat_id 为可用值（dissolved/不存在为空串）；
            muted 为是否处于静音态
        """
        if not session_id or not isinstance(session_id, str):
            return '', False
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is not None:
                    chat_id = '' if item.get('dissolved') else item.get('chat_id', '')
                    return chat_id, bool(item.get('muted_at'))
                if not project_dir:
                    return '', False
                from stores.directory_store import DirectoryStore
                dir_store = DirectoryStore.get_instance()
                if not (dir_store and dir_store.is_dir_muted(project_dir)):
                    return '', False
                item = {'project_dir': project_dir,
                        'muted_at': int(time.time()),
                        'updated_at': int(time.time())}
                if agent_type:
                    item['agent_type'] = agent_type
                data[session_id] = item
                if not self._save(data):
                    return '', False
                logger.info("[session-chat-store] Created session: %s "
                            "(dir: %s, agent: %s, muted)",
                            session_id, project_dir, agent_type)
                return '', True
            except Exception as e:
                logger.error("[session-chat-store] Failed to resolve "
                             "chat_id: %s", e)
                return '', False

    def rename_session(self, old_id: str, new_id: str) -> bool:
        """重命名 session ID（将 old_id 的数据迁移到 new_id）

        用于 Codex 路径：临时 ID 替换为从输出捕获的真实 session ID。
        如果 new_id 已存在，将 old_id 的数据合并到 new_id（old_id 字段补全
        new_id 缺失值；例外：静音状态跟随源——源未静音则清掉目标的
        muted_at，见实现处注释）。

        Args:
            old_id: 旧 session ID
            new_id: 新 session ID

        Returns:
            是否重命名成功
        """
        with self._file_lock:
            try:
                data = self._load()
                if self._get_session_locked(data, old_id) is None:
                    logger.warning("[session-chat-store] rename: old_id %s not found", old_id)
                    return False
                if self._get_session_locked(data, new_id) is not None:
                    old_entry = data.pop(old_id)
                    new_entry = dict(data[new_id])
                    for key, value in old_entry.items():
                        if key not in new_entry or new_entry.get(key) is None:
                            new_entry[key] = value
                    # 静音状态跟随源记录：源未静音则清掉目标的 muted_at。
                    # Codex 改名（临时→真实 ID）时目标记录可能已被 set-meta
                    # 因目录静音建为静音档——仅当上报抢在 ID 捕获完成前
                    # 落库才会发生（窗口仅启动后数秒，极难触发，防御性处理）
                    if 'muted_at' not in old_entry:
                        new_entry.pop('muted_at', None)
                    new_entry['updated_at'] = int(time.time())
                    data[new_id] = new_entry
                    result = self._save(data)
                    if result:
                        logger.info("[session-chat-store] Merged session rename: %s -> %s",
                                    old_id, new_id)
                    return result
                data[new_id] = data.pop(old_id)
                result = self._save(data)
                if result:
                    logger.info("[session-chat-store] Renamed session: %s -> %s", old_id, new_id)
                return result
            except Exception as e:
                logger.error("[session-chat-store] Failed to rename session: %s", e)
                return False

    def set_last_message_id(self, session_id: str, message_id: str) -> bool:
        """更新 last_message_id（链式回复锚点）

        session 不存在时自动创建（支持终端直接启动的 session，建档
        无身份——身份由 set-meta 上报经 create_placeholder 补写）。
        """
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)

                if not item:
                    item = {
                        'last_message_id': message_id,
                        'updated_at': int(time.time())
                    }
                    data[session_id] = item
                    result = self._save(data)
                    if result:
                        logger.info("[session-chat-store] Created session with last_message_id: %s -> %s",
                                    session_id, message_id)
                    return result

                item['last_message_id'] = message_id
                item['updated_at'] = int(time.time())
                data[session_id] = item
                result = self._save(data)
                if result:
                    logger.info("[session-chat-store] Updated last_message_id: %s -> %s",
                                session_id, message_id)
                return result
            except Exception as e:
                logger.error("[session-chat-store] Failed to set last_message_id: %s", e)
                return False

    def set_skip_next_user_prompt(self, session_id: str) -> bool:
        """设置 skip_next_user_prompt 标志

        飞书网关发起会话/继续会话时调用，标记该 session 的下一条
        UserPromptSubmit 事件应被跳过（因为 prompt 已在飞书端展示）。
        """
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    item = {
                        'skip_next_user_prompt': True,
                        'updated_at': int(time.time())
                    }
                else:
                    item['skip_next_user_prompt'] = True
                    item['updated_at'] = int(time.time())
                data[session_id] = item
                result = self._save(data)
                if result:
                    logger.info("[session-chat-store] Set skip_next_user_prompt: %s", session_id)
                return result
            except Exception as e:
                logger.error("[session-chat-store] Failed to set skip flag: %s", e)
                return False

    def set_meta(self, session_id: str,
                 transcript_path: Optional[str] = None,
                 env: Optional[Dict[str, str]] = None) -> bool:
        """set-meta 的单次锁内落库：env 快照 + transcript 路径合并写入

        set-meta 每个 hook 事件都会触发，两个字段合并为一次读改写
        （此前分两次各拿锁全文件读改写）；值与现值一致时跳过写盘
        （稳态 = 一次锁 + 一次读 + 零写）。

        - env_overrides：续聊时由 AgentAdapter 取出，作 K=V 前缀注入
          （覆盖用户 shell 全局 env）。None = 本次不更新，空 dict = 清除。
        - transcript_path：供事后提取会话答复。None = 本次不更新，
          空串 = 清空，路径值 = 幂等覆盖（/compact 等导致文件切换时
          自动跟上新路径；不校验文件存在性——新会话首次上报时文件
          可能尚未创建）。
        空串 / 空 dict 的清除语义为接口契约保留（hook 侧只上送非空值）。

        不存在的 session 返回 False。

        Args:
            session_id: 会话 ID
            transcript_path: transcript 绝对路径；None = 不更新，空串 = 清空
            env: 白名单过滤后的 env 快照；None = 不更新，空 dict = 清除

        Returns:
            是否成功写入（记录不存在或落盘失败返回 False）
        """
        if not session_id:
            return False
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    return False

                changed = False
                if env is not None and isinstance(env, dict):
                    filtered = {str(k): str(v) for k, v in env.items() if k}
                    if filtered != (item.get('env_overrides') or {}):
                        if filtered:
                            item['env_overrides'] = filtered
                        else:
                            item.pop('env_overrides', None)
                        item['updated_at'] = int(time.time())
                        changed = True
                if transcript_path is not None:
                    if transcript_path:
                        if item.get('transcript_path') != transcript_path:
                            item['transcript_path'] = transcript_path
                            item['updated_at'] = int(time.time())
                            changed = True
                    elif 'transcript_path' in item:
                        del item['transcript_path']
                        item['updated_at'] = int(time.time())
                        changed = True

                if not changed:
                    return True
                if not self._save(data):
                    return False
                if env is not None and isinstance(env, dict):
                    logger.info("[session-chat-store] Set env_overrides: "
                                "session=%s, keys=%s",
                                session_id, sorted({str(k) for k in env if k}))
                if transcript_path is not None:
                    logger.info("[session-chat-store] Set transcript_path: "
                                "session=%s, path=%s",
                                session_id, transcript_path)
                return True
            except Exception as e:
                logger.error("[session-chat-store] Failed to set_meta: %s", e)
                return False

    def check_and_clear_skip_user_prompt(self, session_id: str) -> bool:
        """原子检查并清除 skip_next_user_prompt 标志

        UserPromptSubmit hook 调用此方法判断是否应跳过。
        标志为 True 则清除并返回 True（应跳过），否则返回 False。
        """
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    return False
                skip = item.get('skip_next_user_prompt', False)
                if skip:
                    del item['skip_next_user_prompt']
                    item['updated_at'] = int(time.time())
                    data[session_id] = item
                    self._save(data)
                    logger.info("[session-chat-store] Cleared skip_next_user_prompt: %s", session_id)
                return skip
            except Exception as e:
                logger.error("[session-chat-store] Failed to check skip flag: %s", e)
                return False

    def mark_dissolved(self, chat_id: str) -> List[str]:
        """按 chat_id 标记所有引用该群的 session 为已解散

        保留 chat_id 字段作为历史信息（debug / 复活溯源）；只设置 dissolved=True。
        被标记的 session 通过 get_session 不可见（软失效），上层自动落入
        "session 不存在"分支：
            - ensure-chat 走重建路径
            - continue 报错"请 /new"
            - attach 通过 save(session_id, new_chat_id) 自动复活

        不刷新 updated_at——dissolve 是"群没了"，不是 session 活跃信号。

        Args:
            chat_id: 已解散的飞书群聊 ID

        Returns:
            被标记的 session_id 列表
        """
        if not chat_id:
            return []
        with self._file_lock:
            try:
                data = self._load()
                marked = []
                for sid, entry in data.items():
                    if entry.get('chat_id') == chat_id and not entry.get('dissolved'):
                        entry['dissolved'] = True
                        marked.append(sid)
                if not marked:
                    return []
                if not self._save(data):
                    return []
                logger.info("[session-chat-store] Marked %d sessions dissolved for chat=%s: %s",
                            len(marked), chat_id, marked)
                return marked
            except Exception as e:
                logger.error("[session-chat-store] Failed to mark_dissolved: %s", e)
                return []

    def delete(self, session_id: str) -> bool:
        """彻底删除 session 记录（物理删除：过期残档同样删除并返回
        True，与 cleanup_expired 同为物理回收视角，不走逻辑口径）

        Args:
            session_id: 会话 ID

        Returns:
            是否实际删除（物理不存在返回 False）
        """
        if not session_id:
            return False
        with self._file_lock:
            try:
                data = self._load()
                if session_id not in data:
                    return False
                del data[session_id]
                if not self._save(data):
                    return False
                logger.info("[session-chat-store] Deleted: %s", session_id)
                return True
            except Exception as e:
                logger.error("[session-chat-store] Failed to delete: %s", e)
                return False

    # =========================================================================
    # Mute
    # =========================================================================

    def mute_session(self, session_id: str) -> Optional[bool]:
        """标记 session 为静音（出站消息被 /gw/feishu/send 拦截，
        session 本身继续正常运转，Claude 仍处理用户消息）。

        静音操作不刷新 updated_at，避免干扰群聊自动解散的空闲判断。

        Returns:
            True  = 本次从未静音切到静音
            False = 幂等（之前已静音）
            None  = 失败（session 不存在 / 保存异常）
        """
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    logger.warning("[session-chat-store] mute_session: session not found: %s", session_id)
                    return None
                if item.get('muted_at'):
                    return False
                item['muted_at'] = int(time.time())
                data[session_id] = item
                if not self._save(data):
                    return None
                logger.info("[session-chat-store] Muted: %s", session_id)
                return True
            except Exception as e:
                logger.error("[session-chat-store] Failed to mute_session: %s", e)
                return None

    def unmute_session(self, session_id: str) -> Optional[bool]:
        """清除 session 静音标志。

        Returns:
            True  = 本次从静音切到未静音
            False = 幂等（之前就未静音）
            None  = 失败（session 不存在 / 保存异常；与 mute 对称，
                    避免调用方对"session 缺失"得到矛盾反馈）
        """
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    logger.warning("[session-chat-store] unmute_session: session not found: %s", session_id)
                    return None
                if not item.get('muted_at'):
                    return False
                del item['muted_at']
                data[session_id] = item
                if not self._save(data):
                    return None
                logger.info("[session-chat-store] Unmuted: %s", session_id)
                return True
            except Exception as e:
                logger.error("[session-chat-store] Failed to unmute_session: %s", e)
                return None

    def is_session_muted(self, session_id: str) -> bool:
        """检查 session 是否处于静音状态

        过滤 expired（过期记录视为不存在），不过滤 dissolved：
        dissolved 表示群聊层失效，muted 表示用户业务层意图（是否拦截出站）。
        dissolved 的 session 若仍被 mute，出站依然按用户意图拦截——
        避免 dissolve 后消息漏到单聊。
        """
        if not session_id:
            return False
        # include_dissolved=True：dissolved 不影响 mute 意图
        item = self.get_session(session_id, include_dissolved=True)
        if not item:
            return False
        return bool(item.get('muted_at'))

    def list_muted_sessions(self) -> List[Dict[str, Any]]:
        """列出所有处于静音状态的 session

        Returns:
            [{'session_id': str, 'project_dir': str, 'chat_id': str, 'muted_at': int}, ...]
            过期不返回（与读侧同口径，过期静音档由 cleanup_expired 回收）。
            包含 dissolved（dissolved 不影响 mute 状态）。
        """
        with self._file_lock:
            try:
                data = self._load()
                result = []
                for session_id, item in data.items():
                    if not item.get('muted_at'):
                        continue
                    if self._is_expired(item):
                        continue
                    result.append({
                        'session_id': session_id,
                        'project_dir': item.get('project_dir', ''),
                        'chat_id': item.get('chat_id', ''),
                        'muted_at': item.get('muted_at', 0),
                    })
                return sorted(result, key=lambda x: x['muted_at'], reverse=True)
            except Exception as e:
                logger.error("[session-chat-store] Failed to list muted sessions: %s", e)
                return []

    # =========================================================================
    # 读
    # =========================================================================

    def _get_session_locked(self, data: Dict[str, Any],
                            session_id: str) -> Optional[Dict[str, Any]]:
        """get_session 的锁内版，调用方须持有 _file_lock（锁不可重入）：
        过期视同不存在"""
        item = data.get(session_id)
        if item is not None and self._is_expired(item):
            return None
        return item

    def get_session(self, session_id: str,
                    include_dissolved: bool = False) -> Optional[Dict[str, Any]]:
        """获取 session 完整数据

        不存在 / 过期均返回 None，不主动删除（清理由 cleanup_expired 统一处理）。
        dissolved 默认也返回 None（软失效），传 include_dissolved=True 可读取。
        """
        with self._file_lock:
            try:
                item = self._get_session_locked(self._load(), session_id)
                if item is None:
                    return None
                if not include_dissolved and item.get('dissolved'):
                    return None
                return dict(item)
            except Exception as e:
                logger.error("[session-chat-store] Failed to get_session: %s", e)
                return None

    def get_active_chat_id(self, session_id: str) -> str:
        """获取可用的发送目标 chat_id

        过滤 expired + dissolved：过期或已解散群的 chat_id 不可用。
        不存在/过期/dissolved/chat_id 为空 均返回空字符串。
        """
        item = self.get_session(session_id)
        return item.get('chat_id', '') if item else ''

    def get_last_message_id(self, session_id: str) -> str:
        """获取 session 的 last_message_id。不存在/过期返回空字符串。

        过滤 dissolved：旧群的 message_id 无法用于链式回复。
        """
        item = self.get_session(session_id)
        return item.get('last_message_id', '') if item else ''

    def get_transcript_path(self, session_id: str) -> Optional[str]:
        """获取 session 的 transcript 文件路径（三态，与 get_last_message_id
        的差异在于调用方需要区分「会话不存在」与「路径未记录」两种提示）。

        dissolved 不过滤：群解散只是会话的群聊层失效，transcript 文件
        仍然有效——continue 路径同样以 include_dissolved=True 读取（可
        复活），只读的 /copy 对已解散群的会话照常服务。过期仍视为不存在
        （与 continue 的过期判定同口径）。

        Returns:
            None：session 不存在 / 过期
            ''：session 存在但未记录路径
            路径字符串：正常
        """
        item = self.get_session(session_id, include_dissolved=True)
        if item is None:
            return None
        return item.get('transcript_path', '')

    def get_env_overrides(self, session_id: str) -> Dict[str, str]:
        """读取 session 的 env_overrides 快照

        Returns:
            env 字典；不存在/过期/dissolved 返回空 dict
        """
        item = self.get_session(session_id)
        if not item:
            return {}
        env = item.get('env_overrides') or {}
        if not isinstance(env, dict):
            return {}
        return env

    def get_all(self) -> Dict[str, Dict[str, Any]]:
        """返回所有 session 的浅拷贝（不做过滤）"""
        with self._file_lock:
            data = self._load()
        return {sid: dict(item) for sid, item in data.items()}

    def find_by_prefix(self, prefix: str) -> Dict[str, Dict[str, Any]]:
        """按 session_id 前缀查找（含 dissolved 用于 attach 复活；
        过期不返回）"""
        if not prefix:
            return {}
        try:
            with self._file_lock:
                data = self._load()
        except Exception as e:
            logger.error("[session-chat-store] Failed to load in find_by_prefix: %s", e)
            return {}
        return {sid: dict(item) for sid, item in data.items()
                if sid.startswith(prefix) and not self._is_expired(item)}

    # =========================================================================
    # 维护
    # =========================================================================

    def cleanup_expired(self) -> int:
        """清理过期数据

        超过 SESSION_EXPIRE_DAYS 的 session 删除，静音档同样回收：
        会话静音随过期丢弃；目录静音仍生效时，复活建档会重新继承。

        Returns:
            清理的条目数量
        """
        with self._file_lock:
            try:
                data = self._load()
                expired = [
                    sid for sid, item in data.items()
                    if self._is_expired(item)
                ]
                if expired:
                    for sid in expired:
                        del data[sid]
                    if self._save(data):
                        logger.info("[session-chat-store] Cleaned %d expired mappings", len(expired))
                return len(expired)
            except Exception as e:
                logger.error("[session-chat-store] Failed to cleanup: %s", e)
                return 0

    def _is_expired(self, item: Dict[str, Any]) -> bool:
        """记录是否已过期（过期视同不存在，静音档不豁免）"""
        return time.time() - item.get('updated_at', 0) > self._expire_seconds

    # =========================================================================
    # 进程 PID 管理
    # =========================================================================

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        """检查进程组是否存活

        Popen 用 start_new_session=True，子进程为新进程组 leader（PID == PGID），
        故用 os.killpg 检测整组而非单一 wrapper shell——否则 wrapper 崩溃但
        agent 子进程仍在跑时会误判为空闲。

        NOTE: 无法防 PID 复用，但 Agent 进程生命周期通常远长于 PID 回绕窗口，
        且误判仅导致 is_session_busy 多等一轮，实际无影响。
        """
        try:
            os.killpg(pid, 0)
            return True
        except OSError:
            return False

    def _resolve_running_pid(self, data: dict, session_id: str) -> int:
        """在已持有 _file_lock 的上下文中检查 PID 存活，死进程自动清除

        调用方必须持有 _file_lock 且已 _load() 过 data。
        """
        item = self._get_session_locked(data, session_id)
        if item is None:
            return 0
        pid = item.get('running_pid', 0)
        if not pid:
            return 0
        if self._is_pid_alive(pid):
            return pid
        item.pop('running_pid', None)
        data[session_id] = item
        self._save(data)
        logger.info("[session-chat-store] Auto-cleared dead PID %d: %s",
                    pid, session_id)
        return 0

    def set_running_pid(self, session_id: str, pid: int) -> bool:
        """记录 session 当前运行的 Agent 进程 PID"""
        if not session_id or not pid:
            return False
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    return False
                item['running_pid'] = pid
                item.pop('stopped', None)
                data[session_id] = item
                return self._save(data)
            except Exception as e:
                logger.error("[session-chat-store] Failed to set_running_pid: %s", e)
                return False

    def clear_running_pid(self, session_id: str) -> bool:
        """清除运行 PID（进程完成时调用）"""
        if not session_id:
            return False
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    return False
                if 'running_pid' not in item:
                    return True
                del item['running_pid']
                data[session_id] = item
                return self._save(data)
            except Exception as e:
                logger.error("[session-chat-store] Failed to clear_running_pid: %s", e)
                return False

    def get_running_pid(self, session_id: str) -> int:
        """获取运行 PID，若进程已死则自动清除并返回 0"""
        if not session_id:
            return 0
        with self._file_lock:
            try:
                data = self._load()
                return self._resolve_running_pid(data, session_id)
            except Exception as e:
                logger.error("[session-chat-store] Failed to get_running_pid: %s", e)
                return 0

    def is_session_busy(self, session_id: str) -> bool:
        """判断 session 是否有存活的 Agent 进程"""
        return self.get_running_pid(session_id) > 0

    # =========================================================================
    # 指令队列
    # =========================================================================

    def get_session_queue_status(self, session_id: str) -> Tuple[bool, bool]:
        """一次读盘返回 (busy, has_pending)，减少临界区 I/O

        Returns:
            (busy, has_pending):
                busy — 是否有存活的 Agent 进程（死进程自动清除）
                has_pending — 是否有排队中的指令
        """
        if not session_id:
            return False, False
        with self._file_lock:
            try:
                data = self._load()
                pid = self._resolve_running_pid(data, session_id)
                item = self._get_session_locked(data, session_id)
                has_pending = bool(item.get('pending_prompts')) if item else False
                return pid > 0, has_pending
            except Exception as e:
                logger.error("[session-chat-store] Failed to get_session_queue_status: %s", e)
                return False, False

    def enqueue_prompt(self, session_id: str, item_data: dict,
                       max_size: int = 5) -> Tuple[bool, int]:
        """追加排队指令

        Args:
            session_id: 会话 ID
            item_data: handle_continue_session 的原始请求数据
            max_size: 队列最大容量

        Returns:
            (成功, 队列位置)。队列满时返回 (False, -1)
        """
        if not session_id:
            return False, -1
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    return False, -1
                queue = item.get('pending_prompts') or []
                if len(queue) >= max_size:
                    return False, -1
                queue.append(item_data)
                item['pending_prompts'] = queue
                data[session_id] = item
                if not self._save(data):
                    return False, -1
                position = len(queue)
                logger.info("[session-chat-store] Enqueued prompt at position %d: %s",
                            position, session_id)
                return True, position
            except Exception as e:
                logger.error("[session-chat-store] Failed to enqueue_prompt: %s", e)
                return False, -1

    def dequeue_prompt(self, session_id: str) -> Optional[Dict[str, Any]]:
        """弹出队首指令，无可用指令返回 None"""
        if not session_id:
            return None
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    return None
                queue = item.get('pending_prompts') or []
                if not queue:
                    return None
                entry = queue.pop(0)
                item['pending_prompts'] = queue
                data[session_id] = item
                self._save(data)
                logger.info("[session-chat-store] Dequeued prompt: %s (remaining: %d)",
                            session_id, len(queue))
                return entry
            except Exception as e:
                logger.error("[session-chat-store] Failed to dequeue_prompt: %s", e)
                return None

    def clear_pending_prompts(self, session_id: str) -> int:
        """清空排队指令，返回被清除的数量"""
        if not session_id:
            return 0
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    return 0
                queue = item.get('pending_prompts') or []
                count = len(queue)
                if count == 0:
                    return 0
                item['pending_prompts'] = []
                data[session_id] = item
                self._save(data)
                logger.info("[session-chat-store] Cleared %d pending prompts: %s",
                            count, session_id)
                return count
            except Exception as e:
                logger.error("[session-chat-store] Failed to clear_pending_prompts: %s", e)
                return 0

    # =========================================================================
    # Stop 标志
    # =========================================================================

    def set_stopped_flag(self, session_id: str) -> bool:
        """设置 stopped 标志（/stop 触发时调用，抑制监控线程的错误通知）"""
        if not session_id:
            return False
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    return False
                item['stopped'] = True
                data[session_id] = item
                return self._save(data)
            except Exception as e:
                logger.error("[session-chat-store] Failed to set_stopped_flag: %s", e)
                return False

    def check_and_clear_stopped_flag(self, session_id: str) -> bool:
        """原子检查并清除 stopped 标志

        Returns:
            True = 标志存在且已清除（/stop 触发的终止），False = 标志不存在
        """
        with self._file_lock:
            try:
                data = self._load()
                item = self._get_session_locked(data, session_id)
                if item is None:
                    return False
                if not item.get('stopped'):
                    return False
                del item['stopped']
                data[session_id] = item
                self._save(data)
                logger.info("[session-chat-store] Cleared stopped flag: %s", session_id)
                return True
            except Exception as e:
                logger.error("[session-chat-store] Failed to check stopped flag: %s", e)
                return False

