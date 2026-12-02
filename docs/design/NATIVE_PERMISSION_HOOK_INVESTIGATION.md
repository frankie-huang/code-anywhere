# 原生 PermissionRequest hook 调研（-p 模式双发与 MCP 桥废弃评估）

> 日期：2026-10-19
> 状态：**已实施**（CLI >= 2.1.268 跳过 MCP 桥走原生 hook；原生通道
> allow 生效性已真机验证通过，2026-10-19）
> 前置文档：[PERMISSION_PROMPT_TOOL.md](./PERMISSION_PROMPT_TOOL.md)（MCP 桥方案设计）

---

## 1. 背景：权限审批连续触发两条事件

2026-10-16 23:02 本机 Claude Code 由锁定的 2.1.198 升级到 2.1.301（`npm install -g` 安装最新版）后，飞书会话（`claude --print --permission-prompt-tool` 拉起）每次权限审批触发**两条** PermissionRequest hook、发**两张**审批卡。10-17 起出现，10-19 五组全部复现（取证：`log/hook/2026-10/2026-10-19.log` 14:34 组，request `4795c50d` + `7b4746cd`）。

## 2. 两条事件来自不同通道，不是重复投递

| | 第一条（A，约早 1 秒） | 第二条（B） |
|---|---|---|
| 来源 | CLI **原生 PermissionRequest hook**（settings.json 注册） | `--permission-prompt-tool` → `permission_mcp.py` 把 MCP 调用**合成**的 hook 事件 |
| payload 特征 | 带 `transcript_path`/`prompt_id`/`permission_mode`/`effort`（可选 `permission_suggestions`），**无 `tool_use_id`** | 带 `tool_use_id`，字段精简，与 `permission_mcp.py` docstring 的构造格式逐字段一致 |
| 侧标记 | 无 | `MCP_MODE=1` → hook 日志 "MCP mode detected"（每天该标记数 = B 事件数） |

取证要点：

- 两条 payload 形态不同 → 两个不同发射源，排除 hook 重复注册（settings.json 仅注册一处）。
- 用户点卡后 5/5 组都是 **B 拿到决策**并正常返回 CLI；**A 的 socket 客户端被 CLI 静默杀掉**（无决策日志、无超时日志即消失，对应上游 #101100「host 应答后 function hook 未被 abort」），A 的卡片永久悬挂在群里。
- 升级前（≤2.1.198）主项目飞书会话 **0 条 A 事件**：10-16 全天 32 条真实事件 = 32 个 MCP 标记严丝合缝（当日另有 148 条 `/tmp/e2e-hook-*` e2e 测试流量，payload 自合成，需排除）。
- 终端交互会话（无 MCP 桥）始终单条 A：旧版（10-15 hooks_backup，2.1.198）与新版（10-18 hooks_evil，2.1.301）均印证——原生 hook 事件本身不新，2.0.45 就存在。

## 3. 根因：上游 2.1.268 行为变更，双通道共存是官方设计

- **引入版本：2.1.268**，CHANGELOG 原文 *"Fixed PermissionRequest hooks not firing in `--print` mode."*——`-p` 模式下原生 hook 不触发本是上游 bug（2.1.198 及之前一直如此），2.1.268 修复后原生 hook 与 MCP 桥同时触发。项目当年选择 `--permission-prompt-tool`（见前置文档 §1.2）正是对该 bug 的正确绕行。
- 官方 hooks 文档明文：*"For a call that reaches a `--permission-prompt-tool` or the Agent SDK's `canUseTool` callback, **the hooks run alongside your host, and whichever decides first applies**"*——竞态语义，先出决策者生效。**双发不是 bug，官方无去重机制、无事件关联 ID。**
- PermissionRequest 事件**设计上不携带 `tool_use_id`**（文档明文 "without `tool_use_id"`；补 ID 的 feature request #95116 仍 open）。B 事件带 ID 是 MCP/canUseTool 通道标识经 `permission_mcp.py` 合成所致。
- B 通道（MCP）allow 在 2.1.301 **实测生效**：transcript 记录 `permissionDecision: accept`，决策送达后 0.4s 工具执行——既有「≥2.1.199 allow 被无视」回归（#74256，ExitPlanMode 专项，open）在此通道不复现。

## 4. 废弃 MCP 桥、只用原生 hook 的评估

### 4.1 入参：原生是超集，无数据缺失

直觉上的「CLI 触发数据有缺失」方向反了——A 的字段是 B 的超集，唯一少的是 `tool_use_id`，而它的唯一消费点是 `NOTIFY_DELAY` 期间检测「用户是否已在终端批过」（`src/hooks/permission.sh` 的 `check_tool_result_exists`），且：

- 该检测有降级链：输入无 `tool_use_id` → `find_tool_use_id` 从 transcript 末尾按 tool_name 查找（`permission.sh:97`，注释明说为无 ID 输入准备）→ 文件大小增长降级。原生事件带 `transcript_path`，降级链完整可用；B 事件反而没有 transcript_path，MCP 模式才需 `MCP_MODE=1` 整体跳过。
- `-p` 会话没有终端用户，该检测本身无意义。
- `prompt_id`/`permission_mode`/`effort` 项目当前不消费（纯日志价值）。

### 4.2 反而修复现存缺陷：「始终允许」在 MCP 会话一直是降级状态

`src/server/services/decision_handler.py:132-137`：always 决策需要 `permission_suggestions` 构造 `updatedPermissions` 交给 CLI 持久化，取不到时 warning 并**降级为单次 allow**。B 合成事件从不带该字段 → 飞书 MCP 会话点「始终允许」实际只单次放行。原生事件的 suggestions 经 `raw_input_encoded` → `main.py:171` 自然到达服务端，always 链路打通。

### 4.3 输出格式零改动

`permission.sh` 的 `output_decision()`（`permission.sh:542`）已输出 `hookSpecificOutput` JSON——这正是原生 PermissionRequest hook 的官方消费格式；MCP 桥只是把它再包一层 MCP tool result。删除桥后 stdout 直接给 CLI，hook 侧无需改动。

### 4.4 白拿的增强

- `updatedPermissions` 官方 always 通道（替代桥方案 §10.3 的自写规则设想）。
- 原生 allow **不需要** `updatedInput`——绕开 2.1.300 起对 `updatedInput` 的严格校验（未知键丢弃、校验不过直接翻 deny）。
- 决策等待窗口内无双通道竞态、无悬挂卡。

## 5. 迁移前置：三个待实测风险

1. **`-p` 模式下原生 hook 的 allow 生效性**：10-19 的 5/5 组 A 通道全程被杀，从未走到「返回决策 → CLI 执行」；B 通道生效不等于 A 通道生效（#74256 虽是 ExitPlanMode 专项，不可直接外推）。**已于 2026-10-19 真机验证通过**（四决策 allow/deny/interrupt/always 生效性与持久化）。
2. **退出码与权限回退**。2026-11-20 实测，执行 `/notify permission off` 后，`PermissionRequest` hook 返回 `1`。交互式会话可在终端审批。在 `claude --print` 中，两条权限通道下的 `git add .` 均未执行，提示文案有别。
   - 经 MCP 桥时，桥返回 `deny`。本次看到的 `Permission request fallback` 是桥在 stderr 无有效错误信息时使用的默认理由。
   - 经原生 hook 时（Claude CLI 2.1.268，日志确认跳过 MCP 桥），本次看到的提示包含 `requested permissions but haven't granted`。
   - Socket 失败也使用 `EXIT_FALLBACK`（`1`），该触发条件尚待单独验证。此事件不采纳退出码 `2`。
3. **`/notify permission delay > 0` 时**（若配置）headless 会话会空转延迟并执行无意义的终端决策检测（当前默认 0，无影响）。

验证方案（建议）：临时目录 + 假 session + 仅保留 settings.json 的原生 hook 注册（不带 `--permission-prompt-tool`），跑 `claude -p` 触发权限请求，逐项验证 allow / deny / deny+interrupt / always（updatedPermissions）四个决策的生效性与持久化。

## 6. 相关上游索引

- **CHANGELOG**：2.0.45（PermissionRequest hook 引入）/ 2.1.268（`-p` 模式可触发，本次双发引入点）/ 2.1.280（agent 型 hook 不再运行于此事件）/ 2.1.288（匹配/序列化失败阻断调用）/ 2.1.299（Cowork auto mode 限制）/ 2.1.300（`updatedInput` 严格校验）
- **Issues**（anthropics/claude-code）：[#95116](https://github.com/anthropics/claude-code/issues/95116) 给 PermissionRequest 补 tool_use_id（open）；[#74256](https://github.com/anthropics/claude-code/issues/74256) ≥2.1.199 ExitPlanMode allow 被无视（open）；[#101100](https://github.com/anthropics/claude-code/issues/101100) host 应答后 function hook 未被 abort（对应 A 被静默杀）
- **官方文档**：code.claude.com/docs/en/hooks.md（PermissionRequest 契约、alongside 竞态语义、decision control 格式）；code.claude.com/docs/en/agent-sdk/user-input.md（canUseTool 签名含 tool_use_id）
