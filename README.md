# code-anywhere

用于实现 AI 编码 Agent 的 IM 通知与交互（支持飞书、微信等平台），支持 Claude Code、OpenAI Codex 等 Agent、可交互权限控制、会话继续和远程决策。

## 使用指南

完整的使用指南与 FAQ 见飞书在线文档：[如何优雅地"压榨" Claude/Codex 等 AI 生产力](https://my.feishu.cn/docx/SxSodfwHvoLEnux6ukacfRuJnBg)

## 项目概述

本项目为 AI 编码 Agent 提供 IM 通知功能，允许用户远程响应权限请求，无需返回终端操作。当前支持 Claude Code、OpenAI Codex 等 Agent，接入飞书、微信等 IM 平台。飞书侧支持两种发送模式：

| 模式 | 说明 | 适用场景 |
|------|------|----------|
| **OpenAPI 模式** | 使用飞书开放平台 API，支持飞书内交互回复 | 团队协作、多实例部署 |
| **Webhook 模式**（遗留） | 使用飞书机器人 Webhook，已停止维护 | 旧部署继续运行，不建议新部署 |

### 核心功能

- **可交互权限控制** - 在 IM 内审批权限请求：飞书卡片 4 键操作（批准/始终允许/拒绝/中断），微信回复关键词（y/n/a/s）
- **IM 回复继续会话** - 直接回复通知消息继续提问（飞书 OpenAPI 模式、微信等）
- **多 Agent 支持** - 同一服务可同时启用 Claude Code 和 OpenAI Codex
- **群聊与话题模式** - 飞书侧支持会话收敛进话题、群聊模式（自动建群、协作对话）
- **任务完成通知** - 处理完成后自动发送响应摘要和会话标识
- **优雅降级** - 回调服务不可用时自动降级为仅通知模式
- **权限持久化** - "始终允许"按 Agent 持久化规则（Claude `updatedPermissions`，Codex `prefix_rule`）

### 项目组件

1. **统一 Hook 路由** (`src/hook-router.sh`) - Agent Hook 统一入口，事件分发
2. **用户 Prompt 同步脚本** (`src/hooks/user_prompt.sh`) - UserPromptSubmit 事件处理
3. **权限处理脚本** (`src/hooks/permission.sh`) - PermissionRequest 事件处理
4. **任务完成通知脚本** (`src/hooks/stop.sh`) - Stop 事件处理
5. **回调服务** (`src/server/main.py`) - HTTP 服务接收 IM 内的审批决策，通过 Unix Socket 传递给 Agent
6. **IM 网关处理器** (`src/server/handlers/feishu/`、`src/server/handlers/wechat/`) - 各 IM 平台的事件处理与网关端点
7. **IM 平台适配层** (`src/server/platforms/`) - 各 IM 平台实现，业务层经工厂消费平台无关接口，新增平台只需实现 adapter 并注册
8. **通知模板系统** (`src/templates/feishu/`、`src/templates/wechat/`) - 模块化的卡片与文本模板（支持档位）
9. **MCP 权限审批服务** (`src/server/agents/claude_permission_mcp.py`) - Headless 模式下桥接 Claude CLI 权限请求到 IM 审批

## 项目结构

```
code-anywhere/
├── setup.sh                    # 一键安装脚本（推荐）
├── install.sh                  # 安装配置脚本（手动安装）
├── .env.example                # 环境变量模板
├── src/                        # 源代码目录
│   ├── hook-router.sh          # Hook 统一入口（配置到 Claude/Codex）
│   ├── setup/                  # 安装 / 服务管理脚本
│   │   ├── start-server.sh     # 回调服务启停脚本
│   │   ├── setup_common.py     # 安装 / 卸载 / 检查共用组件（终端交互 / Hook 配置 / 服务管理）
│   │   ├── setup_deps.py       # 依赖检测（DependencyChecker）
│   │   ├── setup_env.py        # .env 读写（EnvManager）
│   │   ├── setup_platform.py   # IM 平台特有配置的策略类（飞书 / 微信）
│   │   ├── setup_init.py       # init 交互式初始化（setup.sh init 调用）
│   │   ├── setup_check.py      # check 只读环境检查（setup.sh check 调用）
│   │   └── setup_uninstall.py  # uninstall 交互式卸载（setup.sh uninstall 调用）
│   ├── hooks/                  # Hook 事件处理脚本
│   │   ├── user_prompt.sh      # 用户 Prompt 同步（UserPromptSubmit 事件）
│   │   ├── permission.sh       # 权限请求处理（可交互）
│   │   └── stop.sh             # 任务完成通知处理（Stop 事件）
│   ├── lib/                    # Shell 函数库
│   │   ├── core.sh             # 核心库（路径、环境、日志）
│   │   ├── im.sh               # IM 平台路由层（按 IM_PLATFORM 加载平台实现）
│   │   ├── callback.sh         # Callback 后端客户端（HTTP/凭证/网关地址，平台无关）
│   │   ├── json.sh             # JSON 解析（jq/python3/grep 降级）
│   │   ├── transcript.sh       # transcript 答复提取库（Stop hook 使用，支持 CLI 直调）
│   │   ├── tool.sh             # 工具详情格式化
│   │   ├── tool-config.sh      # 工具配置加载
│   │   ├── feishu.sh           # 飞书卡片构建和发送
│   │   ├── wechat.sh           # 微信平台实现（模板渲染/通知文本/网关发送）
│   │   ├── socket.sh           # Socket 通信函数
│   │   └── vscode-proxy.sh     # VSCode 代理客户端
│   ├── server/                 # Python 回调服务
│   │   ├── main.py             # 主服务入口（ThreadedHTTPServer）
│   │   ├── config.py           # 配置管理
│   │   ├── socket_client.py    # Socket 客户端
│   │   ├── models/             # 数据模型
│   │   ├── agents/             # Agent 适配层
│   │   │   ├── __init__.py     # AgentAdapter 基类、工厂、共享启动逻辑
│   │   │   ├── claude.py       # Claude Code CLI 适配器
│   │   │   ├── codex.py        # OpenAI Codex CLI 适配器
│   │   │   └── claude_permission_mcp.py # Claude 权限审批 MCP 桥（headless 模式）
│   │   ├── platforms/          # IM 平台适配层（平台无关接口 + 飞书/微信实现）
│   │   │   ├── base.py         # IMAdapter 接口 + GroupCapable 群聊能力混入
│   │   │   ├── models.py       # 入站事件中立模型（IMEvent）
│   │   │   ├── feishu_adapter.py # 飞书平台实现
│   │   │   ├── feishu_api.py  # 飞书 OpenAPI 客户端（token 管理/消息发送）
│   │   │   ├── feishu_longpoll.py # 飞书 WebSocket 长连接服务
│   │   │   ├── wechat_adapter.py # 微信平台实现（多流生命周期与授权编排）
│   │   │   ├── wechat_listener_registry.py # 微信多流监听容器（每 owner+token 一条 iLink 流）
│   │   │   ├── wechat_bind_registry.py # 微信 /bind 等待/裁决/完成中容器
│   │   │   ├── wechat_dispatch.py # 微信消息编排协调器（单点分发）
│   │   │   ├── wechat_ilink_client.py # iLink 协议纯工具集（HTTP 客户端/分片/去重/解析）
│   │   │   ├── wechat_reply_quota.py # 微信回复配额影子计数（达上限提醒先行 + 入站重置）
│   │   │   ├── wechat_login.py   # 微信扫码登录状态机（qrcode→轮询→bot_token）
│   │   │   ├── qrcodegen.py    # QR Code 编码器（Nayuki qrcodegen 1.8.0 内嵌，仅 wechat_login 使用）
│   │   │   └── __init__.py     # 工厂（按 IM_PLATFORM 实例化，默认 feishu）
│   │   ├── services/           # 业务服务
│   │   │   ├── request_manager.py   # 请求管理器
│   │   │   ├── decision_handler.py  # 决策处理器
│   │   │   ├── command_core.py      # 命令编排核心（解析/继承/通知/定位，平台无关）
│   │   │   ├── codex_rule_writer.py # Codex 权限规则写入
│   │   │   ├── session_facade.py    # 会话操作门面
│   │   │   ├── card_cache.py        # 卡片消息缓存
│   │   │   ├── auto_register.py     # 网关注册服务
│   │   │   ├── auth_token.py        # 认证令牌管理
│   │   │   ├── ws_registry.py       # WebSocket 连接注册
│   │   │   ├── ws_authorization.py  # WS 注册授权会话编排（发起/完成/终止）
│   │   │   ├── cooldown.py          # 授权类消息发送冷却
│   │   │   ├── ws_tunnel_client.py  # WebSocket 隧道客户端
│   │   │   ├── callback_client.py   # 网关→Callback 传输（WS 隧道/HTTP 双通道）
│   │   │   ├── gateway_client.py    # Callback→网关 传输
│   │   │   └── group_maintenance.py # 群聊维护编排（平台无关）
│   │   ├── stores/             # JSON 持久化单例 store（统一 JsonStore 基类）
│   │   │   ├── json_store.py        # JSON 持久化单例基类（各 store 共用）
│   │   │   ├── message_session_store.py # Message-Session 映射存储
│   │   │   ├── session_chat_store.py   # Session-Chat 映射存储
│   │   │   ├── binding_store.py     # 网关绑定存储（owner → callback_url + auth_token）
│   │   │   ├── group_chat_store.py  # 群聊会话存储（group 模式）
│   │   │   ├── group_session_store.py # 群聊 Session 存储（group 模式）
│   │   │   ├── directory_store.py   # 目录使用记录存储
│   │   │   ├── auth_token_store.py  # 认证令牌存储
│   │   │   ├── notify_config_store.py # 通知配置运行时覆盖存储
│   │   │   ├── agent_version_store.py # Agent CLI 版本号存储
│   │   │   ├── wechat_token_store.py # 微信 bot token + owner 存储
│   │   │   └── wechat_long_poll_store.py # 微信 Long-Poll 游标与 context_token 存储
│   │   ├── handlers/           # HTTP 处理器
│   │   │   ├── http_handler.py # HTTP 请求处理器（GET/POST 路由分发）
│   │   │   ├── callback.py     # 权限回调处理器
│   │   │   ├── feishu/         # 飞书事件处理器包（OpenAPI 网关）
│   │   │   ├── agent.py        # Agent 会话处理器（新建/继续）
│   │   │   ├── transcript.py   # /copy 答复提取（读 transcript 路径）
│   │   │   ├── wechat/         # 微信事件处理器包（命令/问答/注册/网关端点）
│   │   │   ├── register.py     # 网关注册处理器
│   │   │   ├── ws_handler.py   # WebSocket 连接处理器
│   │   │   ├── outbound.py     # IM 出站门面（平台无关，转发 adapter.cb_*）
│   │   │   └── responses.py    # HTTP 响应写回（send_json / send_html_response）
│   │   ├── telemetry/          # 遥测服务
│   │   │   ├── client.py       # 遥测数据上报客户端
│   │   │   ├── client_id.py    # 匿名客户端 ID 管理
│   │   │   ├── handler.py      # 遥测事件处理
│   │   │   ├── store.py        # 遥测数据存储
│   │   │   └── utils.py        # 遥测工具函数
│   │   └── utils/              # 通用工具（stdlib-only，无领域耦合）
│   │       ├── ttl_cache.py    # TTL 缓存
│   │       ├── atomic_json.py  # 原子 JSON 读写工具（dict 校验 + tmp 清理）
│   │       ├── http_client.py  # 通用出站 HTTP（post_json）
│   │       ├── shell.py        # 子进程命令构建（build_shell_cmd）
│   │       ├── concurrency.py  # 后台线程执行（run_in_background）
│   │       └── ws_protocol.py  # WebSocket 帧编解码（RFC 6455）
│   ├── config/                 # 配置文件
│   │   └── tools.json          # 工具类型配置
│   ├── templates/              # 通知模板（卡片/文本）
│   │   ├── feishu/             # 飞书卡片模板文件
│   │   └── wechat/             # 微信文本模板文件
│   ├── shared/                 # 跨语言共享资源
│   │   ├── protocol.md         # Socket 通信协议规范
│   │   ├── logging.json        # 统一日志配置
│   │   ├── logging_config.py   # Python 日志配置模块
│   │   └── ask_question.py     # AskUserQuestion 解析（平台无关）
│   └── proxy/                  # 本地代理服务
│       └── vscode_ssh_proxy.py # VSCode SSH 反向隧道代理
├── openspec/                   # OpenSpec 规范管理
│   ├── specs/                  # 活跃规范
│   └── changes/                # 历史变更记录
├── docs/                       # 文档
│   ├── AGENTS.md               # Agent 规范说明
│   ├── deploy/                 # 部署相关
│   │   ├── DEPLOYMENT_MODES.md
│   │   ├── DEPLOYMENT_OPENAPI.md
│   │   └── DEPLOYMENT_WEBHOOK.md
│   ├── design/                 # 架构设计
│   │   ├── FEISHU_SESSION_CONTINUE.md
│   │   ├── FEISHU_THREAD_REPLY.md
│   │   ├── GATEWAY_AUTH.md
│   │   ├── SECURITY_ANALYSIS.md
│   │   ├── CODEX_VS_CLAUDE.md
│   │   ├── CODEX_PERMISSION_INVESTIGATION.md
│   │   ├── ACP_ONESHOT_CLIENT.md
│   │   ├── INTERACTIVE_CLAUDE_SESSION_INVESTIGATION.md
│   │   └── PERMISSION_PROMPT_TOOL.md
│   └── reference/              # 参考资料
│       ├── CLAUDE_CODE_HOOKS.md
│       ├── CODE_REVIEW.md
│       └── USER_GUIDE.md
├── tests/                      # 测试
│   ├── test_*.py               # Python 单元测试
│   └── integration/            # Shell 集成测试脚本
├── runtime/                    # 运行时数据（session 映射等）
└── log/                        # 日志目录
```

## 快速开始

### 方式一：一键安装（推荐）

> 完整部署与使用教程见[使用指南](#使用指南)；微信平台及其他接入方式亦见该指南。

使用 `setup.sh` 脚本自动完成下载源码、依赖检测、Hook 配置和环境变量配置（参数式安装面向飞书）：

```bash
# 单机模式（飞书）
curl -fsSL https://raw.githubusercontent.com/frankie-huang/code-anywhere/main/setup.sh | \
  bash -s -- --app-id=cli_xxx --app-secret=xxx --owner-id=<用户ID>

# 分离模式（飞书，连接远程网关）
curl -fsSL https://raw.githubusercontent.com/frankie-huang/code-anywhere/main/setup.sh | \
  bash -s -- --gateway-url=ws://gateway:8080 --owner-id=<用户ID>
```

安装后使用 `./setup.sh` 管理服务：
```bash
./setup.sh start      # 启动
./setup.sh stop       # 停止
./setup.sh restart    # 重启
./setup.sh status     # 状态
./setup.sh update     # 更新
./setup.sh check      # 只读检查依赖与 Hook 超时配置
./setup.sh uninstall  # 卸载：停服务、移除 hook，数据文件逐项询问
```

> 详细说明请参考 [OpenAPI 模式部署文档](docs/deploy/DEPLOYMENT_OPENAPI.md) 的「一键安装」章节

### 方式二：手动安装

#### 1. 运行安装脚本

```bash
./install.sh
```

安装脚本会：
- 检测环境依赖（python3, curl 等）
- 配置已启用 Agent 的 hook
- 生成环境变量配置模板

#### 2. 配置环境变量

复制并编辑环境变量文件：

```bash
cp .env.example .env
vim .env
```

按发送模式与部署模式的组合选择最小配置：

| 组合 | 最小配置 | 说明 |
|------|----------|------|
| **OpenAPI 单机** | `FEISHU_SEND_MODE=openapi` + `FEISHU_APP_ID` + `FEISHU_APP_SECRET` + `FEISHU_OWNER_ID` | 飞书内响应 |
| **OpenAPI 分离** | `FEISHU_SEND_MODE=openapi` + `GATEWAY_URL` | 多实例部署 |
| **Webhook**（遗留） | `FEISHU_SEND_MODE=webhook` + `FEISHU_WEBHOOK_URL` | 已停止维护，不建议新部署 |

> 详细的模式对比、架构设计和配置指南请参考 [部署模式架构文档](docs/deploy/DEPLOYMENT_MODES.md)

#### 3. 启动回调服务

```bash
./setup.sh start
```

> **注意**：脚本会自动从 `.env` 文件读取配置，无需手动 `source .env`。

#### 4. 开始使用

启动已配置的 Agent，权限请求和完成通知将自动发送到飞书。

## 架构设计

架构分两个正交维度——**发送模式**决定数据如何到达 IM 平台，**部署模式**决定服务如何分布：

| 维度 | 取值 | 说明 |
|------|------|------|
| **发送模式** | OpenAPI（推荐）/ Webhook（遗留，已停止维护） | 飞书侧的连接方式：OpenAPI 走开放平台 API、支持飞书内交互回复与多实例；Webhook 仅单向通知 |
| **部署模式** | 单机 / 分离 | 单机 = 网关与 Callback 同进程，个人使用；分离 = 团队成员各自部署 Callback，连接共享网关 |

详细对比与选择指南见 [部署模式选择指南](docs/deploy/DEPLOYMENT_MODES.md)、[OpenAPI 部署文档](docs/deploy/DEPLOYMENT_OPENAPI.md)。

### 单机部署架构

单机模式下，callback 后端通过 WS 隧道连接本地网关（同一进程），与分离部署使用相同的通信模式。

```
┌───────────────────────────────────────────────────────────────┐
│                     src/server/ (单一进程)                     │
│                                                               │
│  ┌─────────────────┐              ┌──────────────────────┐   │
│  │ HTTP Server     │   WS 隧道    │ ws_tunnel_client     │   │
│  │ :8080           │◀─────────────│ (callback 角色)       │   │
│  │                 │              │                      │   │
│  │ /ws/tunnel      │─────────────▶│ BACKEND_ROUTES       │   │
│  │ (网关角色)       │   请求/响应   │ (请求处理)           │   │
│  └────────┬────────┘              └──────────────────────┘   │
│           │                                                  │
│           │ Unix Socket (权限请求注册)                        │
│           ▼                                                  │
│  ┌─────────────────┐              ┌──────────────────────┐   │
│  │ RequestManager  │◀─────────────│ src/hooks/           │   │
│  │ (请求管理)       │   Socket     │  permission.sh       │   │
│  └─────────────────┘              └──────────────────────┘   │
└───────────────────────────────────────────────────────────────┘
          │
          │ 飞书卡片通知
          ▼
┌─────────────────┐         ┌─────────────────┐
│  飞书 Webhook/   │◀───────│   用户点击按钮   │
│     OpenAPI     │  卡片    │   (浏览器回调)   │
└─────────────────┘         └─────────────────┘
```

### 分离部署架构

分离部署支持两种通信方式：

| 方式 | 协议 | 适用场景 | Callback 要求 |
|------|------|----------|--------------|
| **WS 隧道模式** | `ws://` / `wss://` | 本地开发、多实例部署（推荐） | 无需公网可达 |
| HTTP 回调模式 | `http://` / `https://` | 云服务器部署 | 需公网可达 |

#### WS 隧道模式（推荐）

Callback 通过 WebSocket 长连接主动接入网关，无需公网 IP，适合本地开发场景。

```
                                                    ┌─────────────────────┐
                                                    │   Feishu Gateway    │
                                                    │  (飞书应用凭证)      │
                                                    │  ws://gateway:8080  │
                                                    └──────────┬──────────┘
                                                               │
                              ┌─────────────────┬──────────────┼──────────────┐
                              │  WS 长连接      │   WS 长连接  │   WS 长连接   │
                              ▼                 ▼              ▼              ▼
┌──────────────┐      ┌─────────────┐   ┌─────────────┐   ┌─────────────┐
│ Agent CLI    │─────▶│ Callback A  │   │ Callback B  │   │ Callback C  │
│  本地 MacBook│      │ (本地电脑)   │   │ (本地电脑)   │   │ (云服务器)   │
└──────────────┘      └─────────────┘   └─────────────┘   └─────────────┘
                              │                 │              │
                              └─────────────────┴──────────────┘
                                 Callback 主动连接网关，无需公网可达
                                 网关通过 WS 隧道转发请求到对应 Callback
```

#### HTTP 回调模式

传统模式，网关通过 HTTP 回调 Callback，需要 Callback 公网可达。

```
                                                    ┌─────────────────────┐
                                                    │   Feishu Gateway    │
                                                    │  (飞书应用凭证)      │
                                                    └──────────┬──────────┘
                                                               │
                              ┌─────────────────┬──────────────┼──────────────┐
                              │                 │              │              │
                              ▼                 ▼              ▼              ▼
┌──────────────┐      ┌─────────────┐   ┌─────────────┐   ┌─────────────┐
│ Agent CLI    │─────▶│ Callback A  │   │ Callback B  │   │ Callback C  │
│   实例 A     │      │ :8081       │   │ :8082       │   │ :8083       │
└──────────────┘      └─────────────┘   └─────────────┘   └─────────────┘
                              │                 │              │
                              └─────────────────┴──────────────┘
                                        按钮 value 携带 callback_url
                                        网关自动路由到对应服务
```

> 完整的部署模式对比、配置清单和选择指南请查看 [部署模式架构文档](docs/deploy/DEPLOYMENT_MODES.md)

### 关键设计点

1. **统一 Hook 路由**: `src/hook-router.sh` 统一处理所有 Hook 事件，根据事件类型分发到对应脚本
2. **stdin 一次读取**: Hook 路由脚本读取 stdin 到 `$INPUT` 变量，子脚本共享此变量
3. **飞书卡片由前端发送**: `permission.sh` 负责构造和发送飞书卡片，回调服务只处理用户决策
4. **Unix Socket 双向通信**: 请求注册和决策返回通过同一个 Socket 连接
5. **长度前缀协议**: 使用 4 字节长度前缀确保数据完整性（详见 `src/shared/protocol.md`）
6. **连接状态驱动**: 请求有效性由 Socket 连接状态决定，支持死连接检测和超时处理
7. **优雅降级**: 回调服务不可用时自动降级为仅通知模式
8. **消息回复关联**: OpenAPI 模式下通过 `message_id` → `session` 映射实现回复继续会话（详见 `docs/design/FEISHU_SESSION_CONTINUE.md`）
9. **自动注册与双向认证**: OpenAPI 模式下 Callback 服务启动时自动向网关注册，通过 `auth_token` 实现双向认证（详见 `docs/design/GATEWAY_AUTH.md`）
10. **WS 隧道模式**: 分离部署时推荐使用 WebSocket 长连接，Callback 主动接入网关，无需公网可达，支持自动重连
11. **飞书长连接事件接收**: 支持 `longpoll` 模式通过 lark-oapi SDK 的 WebSocket 长连接接收飞书事件推送，网关无需公网端点
12. **Headless 权限审批**: 通过 `--permission-prompt-tool` MCP 方案，在 `claude --print` headless 模式下桥接权限请求到 IM 审批（详见 `docs/design/PERMISSION_PROMPT_TOOL.md`）

## 脚本说明

| 脚本 | 用途 | Hook 类型 |
|------|------|-----------|
| `setup.sh` | 一键安装、交互式初始化与卸载、服务管理、更新 | - |
| `src/hook-router.sh` | Hook 统一入口（配置到 Agent CLI） | 所有 Hook 事件 |
| `src/hooks/user_prompt.sh` | 用户 Prompt 同步到飞书 | UserPromptSubmit |
| `src/hooks/permission.sh` | 权限请求处理（可交互） | PermissionRequest |
| `src/hooks/stop.sh` | 任务完成通知（含响应摘要） | Stop |
| `src/server/main.py` | 回调服务（HTTP + Socket） | - |
| `src/server/socket_client.py` | Socket 客户端（替代 socat） | - |
| `src/server/handlers/agent.py` | Agent 会话处理器（新建/继续） | - |
| `src/server/stores/message_session_store.py` | Message-Session 映射存储服务 | - |

## Shell 函数库说明

| 函数库 | 功能 |
|--------|------|
| `src/lib/core.sh` | 核心库：路径管理、环境配置、日志记录 |
| `src/lib/im.sh` | IM 平台路由层（按 `IM_PLATFORM` 加载平台实现） |
| `src/lib/callback.sh` | Callback 后端客户端（HTTP / 凭证 / 网关地址，平台无关） |
| `src/lib/json.sh` | JSON 解析函数（支持 jq/python3/grep+sed 多级降级） |
| `src/lib/transcript.sh` | transcript 答复提取库（Stop hook 使用，支持 CLI 直调） |
| `src/lib/tool.sh` | 工具详情格式化 |
| `src/lib/tool-config.sh` | 工具配置加载（读取 config/tools.json） |
| `src/lib/feishu.sh` | 飞书卡片构建和发送（支持 session_id/project_dir/callback_url 参数） |
| `src/lib/wechat.sh` | 微信平台实现（模板渲染 / 通知文本构建 / 经网关端点发送） |
| `src/lib/socket.sh` | Socket 通信函数（长度前缀协议） |
| `src/lib/vscode-proxy.sh` | VSCode 本地代理客户端，通过反向 SSH 隧道唤起本地 VSCode |

## 服务端组件说明

### 数据模型 (`src/server/models/`)

| 模型 | 功能 |
|------|------|
| `decision.py` | 用户决策数据模型 |
| `tool_config.py` | 工具配置数据模型（从 config/tools.json 读取） |

### IM 平台适配层 (`src/server/platforms/`)

业务层只消费平台无关接口（`get_im_adapter()` 工厂获取实例，按 `IM_PLATFORM` 配置选择平台），不接触具体 IM 平台的报文与 API。新增平台：实现 adapter + 工厂注册一行，业务层零改动。

| 模块 | 功能 |
|------|------|
| `base.py` | `IMAdapter` 抽象基类（生命周期 / 出站 `cb_*` / 注册授权 / 入站事件解析 / 网关端点声明，接口按强制力分四档）+ `GroupCapable` 群聊能力混入 |
| `models.py` | 入站事件中立模型 `IMEvent`（消息 / 卡片回调共用，业务层统一消费） |
| `feishu_adapter.py` | 飞书平台实现（单机直发 / 分离经网关由 adapter 内部决定） |
| `feishu_api.py` | 飞书 OpenAPI 客户端（token 管理、消息发送、敏感信息脱敏） |
| `feishu_longpoll.py` | 飞书 WebSocket 长连接服务（lark-oapi SDK，事件入口由适配层注入） |
| `wechat_adapter.py` | 微信平台实现（多流生命周期与授权编排，全权委托 dispatch/listener/bind 三容器） |
| `wechat_listener_registry.py` | 微信多流监听容器——每 (owner, token) 一条 iLink 消息流，协议细节见 [design_token_listener_unification.md](docs/design_token_listener_unification.md) |
| `wechat_bind_registry.py` | 微信 /bind 注册等待容器（等待登记 / 裁决 / 完成中三段） |
| `wechat_dispatch.py` | 微信消息编排协调器——所有 iLink 消息的单点分发与流回收投递 |
| `wechat_ilink_client.py` | iLink 协议纯工具集（HTTP 客户端 / 分片 / 去重 / 消息解析） |
| `wechat_reply_quota.py` | 微信回复配额计数（达上限提前提醒，用户入站恢复满额） |
| `wechat_login.py` | 微信扫码登录状态机（qrcode → 轮询 → bot_token，仅 setup_platform 使用） |
| `qrcodegen.py` | QR Code 编码器（Nayuki qrcodegen 1.8.0 内嵌，仅调整 Python 3.6 兼容所需的注解与导入；仅 wechat_login 使用） |
| `__init__.py` | 工厂 `get_im_adapter()`（按 `IM_PLATFORM` 实例化，默认 feishu） |

微信注册/换绑的产品行为（场景矩阵、时序规则、日志断言）见 [wechat_registration_behavior.md](docs/wechat_registration_behavior.md)；微信账号切换与解绑的操作步骤见[使用指南](#使用指南) FAQ。

### 业务服务 (`src/server/services/`)

| 服务 | 功能 |
|------|------|
| `request_manager.py` | 请求管理器（注册、查询、超时处理） |
| `decision_handler.py` | 决策处理器（通过 Socket 返回决策） |
| `command_core.py` | 命令域核心（命令解析 / 继承编排 / /notify 配置 / 定位协议 / 命令执行，飞书与微信共用） |
| `codex_rule_writer.py` | Codex 权限规则写入器（`prefix_rule`） |
| `auto_register.py` | 网关注册服务（Callback 自动向网关注册） |
| `auth_token.py` | 认证令牌管理（生成、验证、请求鉴权） |
| `session_facade.py` | 会话操作门面（路由 / 生命周期 / 静音透传） |
| `callback_client.py` | 网关→Callback 传输（WS 隧道/HTTP 双通道 + 注册通知） |
| `gateway_client.py` | Callback→网关 传输 |
| `group_maintenance.py` | 群聊维护编排（空闲群发现、批量解散，平台无关） |
| `ws_registry.py` | WebSocket 连接注册 |
| `ws_authorization.py` | WS 注册授权会话编排（发起/续期/完成/终止） |
| `cooldown.py` | 授权类消息发送冷却 |
| `ws_tunnel_client.py` | WebSocket 隧道客户端 |
| `card_cache.py` | 卡片消息缓存 |

### Store 持久化 (`src/server/stores/`)

均继承 `JsonStore` 基类（JSON 文件持久化单例，统一 `_load`/`_save`/单例机制）。

| Store | 功能 |
|-------|------|
| `json_store.py` | JSON 文件持久化单例基类（各 store 共用） |
| `message_session_store.py` | Message-Session 映射存储（message_id → session） |
| `session_chat_store.py` | Session-Chat 映射存储（session_id → chat_id） |
| `binding_store.py` | 网关注册绑定存储（owner_id → callback_url + auth_token） |
| `group_chat_store.py` | 群聊会话存储（owner_id → 群聊序号 + chat_id，group 模式） |
| `group_session_store.py` | 群聊 Session 存储（(owner_id, chat_id) → session，group 模式） |
| `directory_store.py` | 目录使用记录存储（常用工作目录推荐） |
| `auth_token_store.py` | 认证令牌存储（网关注册返回的 token） |
| `notify_config_store.py` | 通知配置运行时覆盖（@ 对象 / @ 时段 / 权限延迟 / 模板档位） |
| `agent_version_store.py` | Agent CLI 版本号存储（命令 → 版本，供能力分流） |
| `wechat_token_store.py` | 微信 bot token 与 owner 存储（扫码登录后持久化） |
| `wechat_long_poll_store.py` | 微信 Long-Poll 游标与 context_token 存储（按 owner+token 分流） |

### HTTP 处理器 (`src/server/handlers/`)

| 处理器 | 功能 | 端点 |
|--------|------|------|
| `http_handler.py` | HTTP 请求处理器（GET/POST 路由分发入口） | 全部 |
| `callback.py` | HTTP 路由处理（决策回调 / 会话 / 目录 / 通知配置等） | `/cb/*` |
| `feishu/` | 飞书事件处理器包（OpenAPI 网关） | `/gw/feishu/*` |
| `wechat/` | 微信事件处理器包（命令 / 问答 / 注册 / 网关端点） | `/gw/wechat/*` |
| `agent.py` | Agent 会话处理器 | `/cb/agent/new`, `/cb/agent/continue` |
| `transcript.py` | `/copy` 答复提取（读取会话 transcript 路径） | `/cb/agent/copy` |
| `register.py` | 网关注册处理器（平台无关编排） | `/gw/register` |
| `ws_handler.py` | WebSocket 隧道处理器（Callback 主动连网关） | `/ws/tunnel` |
| `outbound.py` | IM 出站门面（平台无关：reply 文本/卡片、typing、建群，转发 `adapter.cb_*`） | - |
| `responses.py` | HTTP 响应写回（send_json / send_html_response） | - |

## VSCode SSH 远程开发代理

通过反向 SSH 隧道，在远程服务器上触发请求后自动唤起本地电脑的 VSCode 窗口。适用于 VSCode 通过 SSH Remote 连接到远程服务器的开发模式。

### 使用方法

1. **在本地电脑启动代理服务**：

```bash
python3 src/proxy/vscode_ssh_proxy.py --vps myserver
```

参数说明：
- `--vps`: SSH 地址（别名如 `myserver`，或 `root@1.2.3.4`）
- `--ssh-port`: SSH 端口（默认 22，使用别名时从 `~/.ssh/config` 读取）
- `--port`: 本地 HTTP 服务端口（默认 9527）
- `--remote-port`: 远程服务器端端口（默认同本地端口）

2. **在远程服务器上配置环境变量**（`.env` 文件）：

```bash
# 启用 VSCode 自动激活
ACTIVATE_VSCODE_ON_CALLBACK=true

# SSH 隧道代理端口（需与启动时的端口一致）
VSCODE_SSH_PROXY_PORT=9527
```

3. **工作流程**：
   - 点击飞书卡片按钮后，远程服务器通过 SSH 隧道向本地代理发送请求
   - 本地代理调用 `code --folder-uri vscode-remote://ssh-remote+myserver/path/to/project`
   - 本地 VSCode 自动打开并激活对应远程项目

### 两种激活模式

| 模式 | 配置 | 行为 |
|------|------|------|
| **SSH 隧道代理激活** | `ACTIVATE_VSCODE_ON_CALLBACK=true` + `VSCODE_SSH_PROXY_PORT=9527` | 通过反向 SSH 隧道唤起本地 VSCode 窗口 |
| **本地命令激活** | `ACTIVATE_VSCODE_ON_CALLBACK=true` | 在当前机器执行 `code .` 激活窗口 |

## 配置方法

### 手动配置（不使用 install.sh）

#### 1. 启动回调服务

```bash
./setup.sh start
```

#### 2. 配置 Agent Hooks

> 使用 `./setup.sh init` 安装时会自动配置，以下仅供手动配置参考。

**Claude Code**（`~/.claude/settings.json`）：

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/code-anywhere/src/hook-router.sh"
          }
        ]
      }
    ],
    "PermissionRequest": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/code-anywhere/src/hook-router.sh",
            "timeout": 660
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/code-anywhere/src/hook-router.sh"
          }
        ]
      }
    ]
  }
}
```

> **注意**：PermissionRequest hook 的 `timeout`（秒）建议配置为大于服务端 `PERMISSION_REQUEST_TIMEOUT`（默认值见 `.env.example`）的值，确保服务端超时先触发，避免 hook 被 Claude Code 强制终止。上例配置为 660 秒。

**Codex**（`~/.codex/hooks.json`）：

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/code-anywhere/src/hook-router.sh"
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/code-anywhere/src/hook-router.sh"
          }
        ]
      }
    ],
    "PermissionRequest": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/code-anywhere/src/hook-router.sh",
            "timeout": 660
          }
        ]
      }
    ]
  }
}
```

> **注意**：Codex 的非托管 hook 默认不会自动运行，配置后需重启 Codex 并在 `/hooks` 中信任本项目 hook。
>
> 若使用过旧版本（hook 写在 `~/.codex/config.toml` 的 `[[hooks.*]]` 段），重跑 `./setup.sh init` 会自动清理这些残留，避免与 `hooks.json` 重复触发。清理粒度是 `[[hooks.EVENT.hooks]]` 子条目，只移除 `command` 指向本项目脚本的那条——同一事件段下你自己配置的 hook 会保留下来（该段子条目被移除干净时才连同段头一起丢弃），其他配置段不受影响。

### 环境变量

所有配置项以 [`.env.example`](.env.example) 为准——逐键附说明、适用模式与默认值（含 IM 平台选择、飞书/微信凭证、会话行为、通知管理、遥测开关等）；配置的完整说明与推荐用法见[使用指南](#使用指南)。

**配置优先级**：`.env` 文件 > 环境变量 > 默认值。脚本会自动从项目根目录的 `.env` 文件读取配置，无需手动 `source`。

## 依赖

### 必需依赖
- `python3` - 回调服务 + Socket 客户端
- `curl` - 发送 HTTP 请求
- `bash` - Hook 脚本执行

### 可选依赖
- `jq` - 更好的 JSON 处理（脚本会自动降级使用 Python3 或 grep/sed）
- `socat` - Socket 通信备选方案（有 Python socket_client 作为替代）
- `lark-oapi` - 飞书长连接模式所需（`pip install lark-oapi`，需 Python >= 3.8）

### Python 环境检测

脚本会自动按以下优先级查找 Python 3 解释器：

1. `.env` 中的 `PYTHON_PATH`（setup 时自动记录）
2. 项目根目录的 `.venv`（未激活时也能检测）
3. 当前激活的 venv（`$VIRTUAL_ENV/bin/python3`）
4. 当前激活的 conda 环境（`$CONDA_PREFIX/bin/python3`）
5. pyenv 管理的 Python（读取 `.python-version` 或 `~/.pyenv/version`）
6. 系统 PATH 中的 `python3`
7. 系统 PATH 中的 `python`（验证为 Python 3）

`setup.sh` 运行时会将检测到的 Python 绝对路径写入 `.env` 的 `PYTHON_PATH`，确保后续服务启动时使用相同的 Python 环境（避免 venv/conda/pyenv 下安装的依赖在运行时找不到的问题）。

### 安装

```bash
# Ubuntu/Debian
apt-get install python3 curl jq socat

# CentOS/RHEL
yum install python3 curl jq socat

# macOS
brew install python3 curl jq socat
```

### Python 版本要求

本项目 Python 代码兼容 **Python 3.6+**，编写代码时需注意：

| 特性 | Python 3.6+ 兼容写法 | 不要使用 |
|------|---------------------|----------|
| 类型注解 | `from typing import Dict, List`<br>`Dict[str, Any]` | 小写内置泛型 `dict[str, Any]` (3.9+) |
| 联合类型 | `Optional[int]`<br>`Union[str, int]` | `int \| None` (3.10+) |
| subprocess | `universal_newlines=True` | `text=True` (3.7+) |
| 运算符 | 普通赋值 `x = foo()` | `:=` walrus (3.8+) |

## 使用流程

### 权限交互流程

1. Agent 发起权限请求
2. `src/hooks/permission.sh` 发送交互卡片（飞书，4 个按钮）或文本提示（微信）：
   - **批准运行** / **始终允许** - 允许这一次执行 / 允许并记住规则
   - **拒绝运行** / **拒绝并中断** - 拒绝，Agent 可继续尝试其他方式 / 拒绝并停止当前任务
3. 用户在 IM 内操作，决策通过 Unix Socket 返回给触发请求的 Agent

回调服务不可用时自动降级为仅通知模式（无交互按钮，需在终端手动确认）。

Agent 完成响应后会发送包含会话标识的完成通知，直接回复该消息即可继续对话（`message_id` → session 映射，详见[使用指南](#使用指南)）。

## 日志

日志文件位于 `log/` 目录，按组件分子目录、再按月份归档，按天自动轮转：

| 文件模式 | 说明 |
|----------|------|
| `hook/YYYY-MM/YYYY-MM-DD.log` | Hook 脚本日志 |
| `callback/YYYY-MM/YYYY-MM-DD.log` | 回调服务日志 |
| `socket_client/YYYY-MM/YYYY-MM-DD.log` | Socket 客户端日志 |
| `feishu_message/YYYY-MM/YYYY-MM-DD.log` | 飞书消息日志 |
| `feishu_longpoll/YYYY-MM/YYYY-MM-DD.log` | 飞书长连接日志 |
| `permission_mcp/YYYY-MM/YYYY-MM-DD.log` | MCP 权限审批日志 |
| `command/YYYY-MM/YYYY-MM-DD_{session}.log` | 命令日志（按 session 分文件） |

日志配置统一定义在 `shared/logging.json`。

## 文档

### 开发者必读
- [CLAUDE.md](CLAUDE.md) - 项目规范（架构约束摘要、开发工作流、评审循环、Python/Shell 兼容性要求）
- [架构设计](docs/ARCHITECTURE.md) - 系统全景、分层架构与模块职责、开发约束、Code Review Checklist
- [重构路线图](docs/REFACTORING_ROADMAP.md) - 渐进式重构方向
- [变更日志](CHANGELOG.md) - 按版本的功能变更记录

### 部署指南
- [部署模式选择指南](docs/deploy/DEPLOYMENT_MODES.md) - 发送模式与部署模式的对比与选择
- [OpenAPI 模式部署](docs/deploy/DEPLOYMENT_OPENAPI.md) - OpenAPI 模式详细部署文档
- [Webhook 模式部署](docs/deploy/DEPLOYMENT_WEBHOOK.md) - Webhook 模式部署文档（遗留，已停止维护）

### 设计文档
- [飞书网关认证与注册机制](docs/design/GATEWAY_AUTH.md) - Callback 后端自动注册与双向认证机制
- [飞书消息回复继续会话方案](docs/design/FEISHU_SESSION_CONTINUE.md) - 飞书回复继续会话的设计与实现
- [飞书话题内回复模式](docs/design/FEISHU_THREAD_REPLY.md) - 同一会话消息收敛到话题流的链式回复设计
- [原生权限 Hook 调研](docs/design/NATIVE_PERMISSION_HOOK_INVESTIGATION.md) - 原生 PermissionRequest hook 接入调研
- [Claude 与 Codex 差异对比](docs/design/CODEX_VS_CLAUDE.md) - 两家 Agent CLI 的行为与权限模型差异
- [Codex 权限调研](docs/design/CODEX_PERMISSION_INVESTIGATION.md) - Codex 权限体系调研
- [交互式 Claude 会话调研](docs/design/INTERACTIVE_CLAUDE_SESSION_INVESTIGATION.md) - 交互式 CLI 会话方案调研报告
- [Headless 权限审批 MCP 方案](docs/design/PERMISSION_PROMPT_TOOL.md) - `--permission-prompt-tool` MCP 权限审批设计
- [ACP Oneshot Client 方案（已废弃）](docs/design/ACP_ONESHOT_CLIENT.md) - 基于 ACP 的早期调研方案
- [通信鉴权与安全分析](docs/design/SECURITY_ANALYSIS.md) - 通信安全风险评估与加固建议
- [微信注册/换绑行为](docs/wechat_registration_behavior.md) - 微信注册场景矩阵与时序规则
- [微信多流协议](docs/design_token_listener_unification.md) - token 监听流统一设计
- [Socket 通信协议](src/shared/protocol.md) - Unix Socket 通信规范

### 参考资料
- [用户交互说明](docs/reference/USER_GUIDE.md) - 仓库内的用户视角说明（完整版见[使用指南](#使用指南)）
- [Claude Code Hooks 事件调研](docs/reference/CLAUDE_CODE_HOOKS.md) - 所有 hooks 事件类型、触发时机和配置方式
- [代码审查记录](docs/reference/CODE_REVIEW.md) - 代码审查与改进记录
- [飞书卡片模板说明](src/templates/feishu/README.md) - 卡片模板使用指南

### OpenSpec
- [Agent 规范](openspec/AGENTS.md) - OpenSpec Agent 使用说明
- [OpenSpec 规范](openspec/specs/) - 项目变更规范管理

### 测试文档
- [测试文档](tests/integration/README.md) - 测试脚本使用说明
- [测试指令集](tests/integration/PROMPTS.md) - 权限请求测试指令
- [测试场景](tests/integration/SCENARIOS.md) - 详细测试场景文档
