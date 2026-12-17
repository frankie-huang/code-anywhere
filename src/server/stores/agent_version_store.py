"""Agent CLI 版本号存储

归属端: Callback 后端（单机模式同进程兼有）
使用方: agents/claude.py（能力分流读取）、main.py（低频定期探测）

管理 agent 命令 → CLI 版本号映射（claude、codex 等已支持 agent 通用，
按命令字符串为键），供 agents 层做能力分流（如 claude >= 2.1.268 时跳过
MCP 权限桥、直连原生 PermissionRequest hook）。探测、解析、读取、探测
能力均由本 store 提供；CLI 升降级后最迟一个探测周期内自愈，无需重启服务。
"""

import logging
import os
import subprocess
import time
from typing import List, Optional, Tuple

from stores.json_store import JsonStore

logger = logging.getLogger(__name__)


class AgentVersionStore(JsonStore):
    """管理 agent 命令 → CLI 版本号映射（单例 + 文件持久化）

    存储格式 (agent_versions.json):
    {
        "claude": {                    # 命令键: agent 命令字符串（如 'claude' 或自定义路径）
            "version": [2, 1, 268],    # CLI 版本 [major, minor, patch]（读回转 tuple 便于比较）
            "updated_at": 1749582880   # 最近探测时间戳（epoch 秒）
        }
    }

    - version 落盘为 list（JSON 无元组），读取统一转 tuple
    - set_version 覆盖更新（探测写回即自愈，无过期清理）
    - updated_at 超过 MAX_AGE_SECONDS 的记录按无值处理（读时判定，
      兜底定期探测线程失效导致版本永旧）
    """

    STORE_NAME = 'agent_versions'
    LOG_TAG = 'agent-version-store'

    # 版本记录的最大信任时长（低频探测周期的两倍）：超龄记录按无值
    # 处理（触发重新探测），兜底定期探测失效导致版本永旧的场景
    MAX_AGE_SECONDS = 7200

    # 探测输出的边界标记：echo 在 CLI 命令之前，标记之后的输出才是
    # CLI 自己的（之前的是用户 rc 的初始化输出）。标记之后仍可能混入
    # 钩子输出（bash DEBUG trap / zsh preexec 在每条命令前触发），其中
    # 含 x.y.z 时仍会误判，属已知边界（根治需改探测取值方式，代价不成比例）
    PROBE_MARK = '__CA_VERSION_PROBE__'

    @staticmethod
    def parse_version(version_output: str) -> Optional[Tuple[int, ...]]:
        """解析 `<cmd> --version` 输出中的版本号

        各 agent 输出形态不同（claude: "2.1.268 (Claude Code)"、
        codex: "codex-cli 0.163.0"），取第一个 x.y.z 三段数字转为元组。

        输入是探测标记截取后的 CLI 输出（见 PROBE_MARK）：rc 初始化
        噪声已被隔离，首个命中即版本行；rc 的 EXIT trap / 包装函数收尾
        即便在版本行之后再打含版本号的内容，也不会被取到。

        Returns:
            三段数字版本元组，无匹配返回 None
        """
        for token in version_output.strip().split():
            parts = token.split('.')
            if len(parts) != 3:
                continue
            try:
                return (int(parts[0]), int(parts[1]), int(parts[2]))
            except ValueError:
                continue
        return None

    def get_version(self, command_key: str) -> Optional[Tuple[int, ...]]:
        """读取命令对应的 CLI 版本（超龄视为无值）

        Returns:
            三段数字版本元组，无记录/超龄/格式异常返回 None
        """
        with self._file_lock:
            record = self._load().get(command_key)
        if not isinstance(record, dict):
            return None
        updated_at = record.get('updated_at')
        if not isinstance(updated_at, (int, float)) or \
                time.time() - updated_at > self.MAX_AGE_SECONDS:
            return None
        version = record.get('version')
        if not isinstance(version, list) or len(version) != 3:
            return None
        try:
            return (int(version[0]), int(version[1]), int(version[2]))
        except (TypeError, ValueError):
            return None

    def set_version(self, command_key: str, version: Tuple[int, ...]) -> bool:
        """写入命令对应的 CLI 版本（覆盖旧值并刷新时间戳）"""
        with self._file_lock:
            data = self._load()
            data[command_key] = {
                'version': list(version),
                'updated_at': int(time.time()),
            }
            return self._save(data)

    def all_command_keys(self) -> List[str]:
        """获取已记录的全部命令键（定期探测任务的数据源）"""
        with self._file_lock:
            return list(self._load().keys())

    @staticmethod
    def _user_shell() -> str:
        """用户 shell 路径（与 agents.get_shell 同语义）

        不 import agents 以免 stores → agents 反向依赖。
        """
        return os.environ.get('SHELL', '/bin/bash')

    def probe_version(self, command_key: str) -> Optional[Tuple[int, ...]]:
        """执行 `<command_key> --version` 探测版本并写回本 store

        经用户 shell 执行（与 agent 会话拉起同路径，命中 shell 配置中的
        别名/函数）。探测/解析失败不写（旧值保留，待下轮重试），返回
        None 由调用方回退保守路径。
        """
        from utils.shell import build_shell_cmd

        try:
            # start_new_session 遵循 build_shell_cmd 调用约定（见其 docstring）：
            # -ic shell 抢占前台进程组后 exec 替换无归还时机
            probe = subprocess.run(
                build_shell_cmd(self._user_shell(),
                                f'echo {self.PROBE_MARK}; {command_key} --version'),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, timeout=15, start_new_session=True)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("[%s] 版本探测失败（%s）: %s",
                           self.LOG_TAG, command_key, exc)
            return None

        # 只解析标记之后的输出（rc 初始化噪声被显式隔离）；标记缺失
        # （如 rc 拦截了 echo）时用全输出，退化为修复前行为
        cli_output = probe.stdout
        if self.PROBE_MARK in probe.stdout:
            cli_output = probe.stdout.split(self.PROBE_MARK, 1)[1]
        version = self.parse_version(cli_output) if probe.returncode == 0 else None
        if version is None:
            logger.warning("[%s] 版本解析失败（%s），returncode=%d, stdout=%r",
                           self.LOG_TAG, command_key, probe.returncode, cli_output[:100])
            return None

        self.set_version(command_key, version)
        return version

    def ensure_version(self, command_key: str) -> Optional[Tuple[int, ...]]:
        """读取命令对应的 CLI 版本，无记录/超龄时同步补探一次

        常态命中已有记录（零探测开销）；仅冷启动/新命令首见时落到
        同步探测（多一次 fork）。
        """
        version = self.get_version(command_key)
        if version is not None:
            return version
        return self.probe_version(command_key)

    def refresh_known(self, default_commands: List[str]) -> None:
        """探测全部已知命令 + 默认命令（低频定期任务调用）

        默认命令即使未被会话拉起过也纳入探测，保证其版本记录始终新鲜。
        """
        keys = set(self.all_command_keys())
        keys.update(default_commands)
        for key in sorted(keys):
            self.probe_version(key)
