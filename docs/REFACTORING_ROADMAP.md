# 重构路线图

> 分阶段重构计划，每个 Issue 独立可交付，互不阻塞（除标注依赖外）。
>
> 创建: 2026-04-03 ｜ 最后更新: 2026-09-02
>
> 范围说明：IM 平台适配层重构（`platforms/` + Shell `lib/im.sh`，Shell/Python
> 两阶段）不在本 roadmap 的 Issue 体系内，完成记录见 CHANGELOG
> （2026-08-09 Shell 层 / 2026-08-29 Python 层）。

## 免授权注册（needs_authorization=False）启用前的 Release Blocker

> 抽象层已铺好免授权直注册路径（2026-09-02），但**在任何平台 adapter
> 返回 `needs_authorization()=False` 之前，下面两项必须完成**。当前
> 飞书默认 `True`，新路径不可达。

1. **owner 与凭据的归属验证**：注册请求可声称任意 `owner_id`，而
   `/cb/check-owner` 反向验证问的是注册方自己提供的 callback URL——
   恶意 callback 可自答 `is_owner=true`，只能发现诚实 callback 的配置
   错误。返回 `needs_authorization()=False` 的平台必须在自身登录/注册
   流程中完成归属验证（如用会话凭据调 IM 平台 API 反查 canonical
   owner），验证方式取决于平台 API 能力，随具体平台接入设计
2. **WS 两阶段一致性**：`ws_handler` 的 `auth_ok_ack` 分支在
   BindingStore 缺失 / `binding_params` 缺失 / `upsert()` 返回 False 时
   仍执行 `promote_pending()`——客户端已存新 token、网关内存显示认证
   成功，但 binding 未持久化；且 pending / token / params 是三次独立
   写入，同 owner 并发直注册时磁盘 binding 与活动连接可能来自不同请求。
   现为 main 既有问题（飞书走人工授权路径，暴露面小），免授权平台会
   把它放到核心注册路径上。修法：扩展 `registry.prepare_authorization()`
   原子写入并淘汰同 owner 其他 pending，仅 `upsert()` 成功后才 promote，
   失败则通知客户端并断开

WeChat adapter 实现时的其他注意（评审留档，2026-09-02）：

- **网关独立重启恢复**：HTTP Callback 不会因网关重启自动重注册，实现
  `setup_gateway` 的同时要在网关启动时从持久化的 `BindingStore.get_all()`
  恢复各 owner 的 IM 连接
- **幂等与重试**：`setup_gateway` 应幂等、快速返回（已在连接中即跳过），
  连接的维持与重试由内部连接管理器负责，避免一次初始化异常后 Long-Poll
  长期缺失
- **解绑停连**：解绑 / binding 删除时需停止对应 owner 的 IM 客户端，
  避免残留连接继续收发消息

## 进度总览

| Issue | 目标 | 状态 |
|-------|------|------|
| 1 | 拆分 `handlers/feishu.py` | ✅ 已完成（2026-06-16） |
| 2 | 拆分 `lib/feishu.sh` | ⬜ 待办 |
| 3 | 拆分 `platforms/feishu_api.py` | ⬜ 待办 |
| 4 | DeploymentMode 状态机 | ⬜ 待办 |
| 5 | RequestManager 职责拆分 | ⬜ 待办 |
| 6 | Handler 依赖注入 | ⬜ 待办 |
| 7 | 结构化日志 context | ⬜ 待办 |
| 8 | Shell/Python 配置统一 | ⬜ 待办 |
| 9 | 核心路径单元测试 | ⬜ 待办 |
| 10 | 端到端集成测试 | ⬜ 待办 |
| 11 | `outbound.py` 迁移到 services 层 | ⬜ 待办 |
| 12 | 拆分 `handlers/register.py`（HTTP/WS/授权卡片） | ✅ 已完成（2026-08-29） |
| 13 | 拆分 `handlers/callback.py`（决策/会话/目录/配置） | ⬜ 待办 |

---

## Phase 1: 拆分上帝文件（消除 P0 技术债）

### Issue 1: 拆分 `handlers/feishu.py` ✅ 已完成

**现状**: 单文件混合了飞书事件处理、消息构建、卡片生成、内容脱敏、回调路由。原文件 4973 行。

**实际结构**（拆分为 `handlers/feishu/` 包，10 文件，外部 import 路径不变）:

```
handlers/feishu/
├── __init__.py       → 事件路由门面 + _COMMANDS + re-export 公开 API
├── utils.py          → 工具（binding 查找/内容脱敏/agent 命令）
├── forward.py        → WS/HTTP 隧道转发
├── message.py        → 消息发送 + 帮助/状态等杂项卡片
├── card_session.py   → 新会话表单卡片构建
├── card_action.py    → 卡片交互处理 + 卡片状态更新
├── command.py        → /new /reply /groups /attach /clear /users
├── group.py          → 群聊 CRUD + HTTP 端点 + 群聊列表卡片
├── mute.py           → /mute /unmute + 静音列表卡片
└── notify.py         → /notify
```

**验收结果**:

- [x] 每个文件实际代码量 ≤ 500 行（排除空行/注释/docstring）
- [x] `__init__.py` 只做事件路由分发与命令派发，不构建卡片
- [x] 所有现有功能不变（22 个单元测试通过）
- [x] 无循环引用（依赖规则：`utils.py` 为纯叶子，遇环用局部 import）

> 说明：原计划的 3 个扁平文件不足以满足 ≤500 行约束（原文件实际 4973 行而非预估的 3224），故改为按职责拆为 10 文件的包。

---

### Issue 2: 拆分 `lib/feishu.sh`

**现状**: 单文件混合卡片构建、Webhook/OpenAPI 发送、模板变量替换、内容截断。

**目标结构**:

```
lib/
├── feishu.sh              → 保留: 公共接口 (source 其他文件, ≤100 行)
├── feishu-card.sh         → 新建: 权限/通知卡片 JSON 构建
├── feishu-send.sh         → 新建: Webhook/OpenAPI 发送逻辑
└── feishu-content.sh      → 新建: 内容截断、格式化、脱敏
```

**验收标准**:

- [ ] 每个文件 ≤ 500 行
- [ ] feishu.sh 作为门面，`source` 子文件后暴露原有函数
- [ ] 不修改 hooks/ 层的调用方式

---

### Issue 3: 拆分 `platforms/feishu_api.py`

**现状**: 混合 HTTP 客户端、Token 生命周期、消息构建与发送、卡片更新。

**目标结构**:

```
platforms/
├── feishu_api.py          → 保留: 高层消息 API (send_message, update_card, ≤400 行)
├── feishu_http_client.py  → 新建: HTTP 请求 + Token 管理 + 重试
└── feishu_token.py        → 新建: access_token 缓存与刷新
```

**验收标准**:

- [ ] Token 管理逻辑独立，可单独测试
- [ ] feishu_api.py 只暴露业务语义接口（send_message, update_card）

---

### Issue 12: 拆分 `handlers/register.py` ✅ 已完成

**现状**: 1279 行，21 个函数。同一文件混合了三类职责：网关侧 HTTP 注册（`handle_register_request` / `_process_registration` / 授权卡片构建与下发 / 管理员通知）、WS 隧道授权流程（`handle_ws_*` 约 8 个函数）、归属验证与解绑（`_check_owner_id` / `handle_register_unbind`）。

**实际结构**（未按注册通道拆，按"平台无关编排 vs 平台形态"拆）:

```
handlers/register.py              → 363 行，平台无关注册编排
                                    （HTTP 注册请求、后台注册编排、回调通知、owner 归属验证）
handlers/feishu/authorization.py  → 895 行，授权的飞书形态
                                    （授权卡片构建/发送、HTTP/WS 授权结果、管理员通知）
```

**验收结果**:

- [x] `register.py` 降至 363 行（远低于 500 阈值）
- [x] 外部 import 路径不变（`from handlers.register import ...`）
- [x] owner 归属验证集中在 register（`_check_owner_id` / `handle_check_owner_id`）；换绑/解绑在 authorization（经 adapter 调用），卡片操作者校验由 `card_action` 入口统一前置

> 说明：拆分维度从原计划的"按注册通道（HTTP/WS）"调整为"按平台无关编排 vs 平台形态"——IM 平台适配层重构（`platforms/`）落地后，register 只剩平台无关逻辑，飞书形态归入 `handlers/feishu/`。`authorization.py` 895 行仍超标，已列入 ARCHITECTURE 2.3 技术债表（P2 待评估）；
解绑/换绑（`handle_register_unbind` / `handle_ws_*`）随飞书形态一并归入该模块。

---

### Issue 13: 拆分 `handlers/callback.py`

**现状**: 1151 行，24 个 handler。回调侧 `/cb/*` 所有端点的总入口，混合了权限决策、目录浏览/记录、会话 attach/mute、目录 mute、通知配置、env 覆盖、VSCode URI 构建等互不相关的功能。

**目标结构**（按端点域拆分）:

```
handlers/callback/
├── __init__.py        → 端点注册门面
├── decision.py        → 权限决策回调 + VSCode URI
├── session.py         → 会话 new/continue/attach/mute/env
├── directory.py       → 目录 recent/browse/record/mute
└── config.py          → 通知配置 + 杂项查询
```

**验收标准**:

- [ ] 每个文件 ≤ 500 代码行
- [ ] `http_handler.py` 的路由分发表改为引用各子模块，行为不变
- [ ] 端点与 owner 鉴权一一对应，便于审计

---

## Phase 2: 架构改善

### Issue 4: 引入 DeploymentMode 显式状态机

**现状**: `main.py` 中 5 种部署模式通过 if/elif 条件散落判断，config.py 有多个 `IS_*` 计算布尔值。

**方案**:

1. 新建 `server/deployment.py`，定义 `DeploymentMode` 枚举
2. 启动时一次性计算模式 + 验证配置完整性
3. `main.py` 改为 `switch` 式启动（一个模式一个启动函数）

**验收标准**:

- [ ] `main.py` 无部署模式相关的 if/elif 条件判断
- [ ] 配置缺失时启动报错明确告知缺什么
- [ ] 日志输出当前部署模式名称

---

### Issue 5: RequestManager 职责拆分

**现状**: RequestManager 同时负责请求注册、Socket 连接生命周期、决策响应发送、超时清理。

**方案**:

```
services/
├── request_registry.py    → 新建: 请求存储 (register, get, remove)
├── request_dispatcher.py  → 新建: Socket I/O (发送决策, 关闭连接)
└── request_manager.py     → 保留: 编排层 (协调 registry + dispatcher)
```

**验收标准**:

- [ ] Registry 可独立单测（纯内存操作）
- [ ] Dispatcher 可通过 mock socket 测试
- [ ] 现有 callback.py 调用方式不变

---

### Issue 6: Handler 依赖注入

**现状**: Handler 通过 `ServiceClass.get_instance()` 获取全局单例。

**方案**:

1. Handler 改为类，构造函数接收依赖
2. `main.py` 中创建实例并注入
3. 现有单例保持向后兼容，标记 `@deprecated`

**验收标准**:

- [ ] 新增的 handler 不使用 `get_instance()`
- [ ] 至少 `callback.py` 改为注入方式作为示范
- [ ] 旧 handler 无需立即改造

---

### Issue 11: `outbound.py` 迁移到 services 层

**现状**: `handlers/outbound.py`（IM 出站门面：reply 文本/markdown、「处理中」标记增删、建群；callback 侧业务层与网关侧命令壳共用）概念上是 service——不吃 HTTP `handler`、不处理入站请求，只经 `IMAdapter.cb_*` 做平台与部署模式抽象。

曾把它钉在 handlers 层的反向依赖已消除：建群的单机路径一度直调 `handlers.feishu.create_group_chat_and_record`，现已随出站统一收口到 adapter 的网关端点表（`platforms/base.py` 的 `call_gateway`），`outbound.py` 只 import `platforms/`——落在 ARCHITECTURE 2.2 的 `services ──► platforms` 与 `platforms ──► handlers/feishu/`（特许）之内。当前只剩层归属名实不副，整体迁移可直接做。

**方案**: 整体迁移 `handlers/outbound.py` → `services/outbound.py`，更新全部调用方的 import 来源——共 7 个模块：`agent.py`、`callback.py`、`transcript.py`、`feishu/message.py`（函数内延迟导入）、`wechat/answer.py`、`wechat/command.py`、`wechat/event.py`

**验收标准**:

- [ ] `services/outbound.py` 不 import 任何 `handlers.*`（当前已达成，迁移后保持）
- [ ] 上述 7 个调用方调用方式不变（仅 import 来源由 `handlers.outbound` 变为 `services.outbound`），全仓不再有 `handlers.outbound` 导入

**依赖**: 与 Issue 3（拆分 `feishu_api`）无强依赖；若同期进行，可一并梳理飞书相关模块的边界

---

## Phase 3: 可观测性

### Issue 7: 结构化日志 context

**现状**: 日志中 request_id/session_id 靠手动拼接 f-string，格式不统一。

**方案**:

1. 新建 `shared/log_context.py`，使用 `contextvars` 传递 request_id/session_id
2. 自定义 Formatter 自动注入 context 字段
3. 逐步替换手动拼接

**验收标准**:

- [ ] 新增代码使用 `log_context.set(request_id=..., session_id=...)`
- [ ] 日志格式: `[{timestamp}] [{level}] [{request_id}] [{session_id}] {message}`
- [ ] 不要求一次性改完所有旧日志

---

### Issue 8: Shell/Python 配置统一

**现状**: `core.sh` 的 `get_config` 和 `config.py` 的 `get_config` 各自解析 `.env`。

**方案**:

1. Python `config.py` 导出 `export_config_json()` → 输出 JSON
2. Shell 新增 `config-bridge.sh`：调用 Python 生成 JSON → 用 json_get 读取
3. 保留 `get_config` 接口不变，底层改为读 JSON cache

**验收标准**:

- [ ] `.env` 只在 Python 端解析一次
- [ ] Shell 端行为不变
- [ ] 新增配置项无需两端同步修改解析逻辑

**依赖**: 无（可独立执行）

---

## Phase 4: 测试与稳定性

### Issue 9: 核心路径单元测试

**范围**:

- `decision_handler.py` — 决策逻辑测试（allow/deny/always/interrupt 各路径）
- `models/decision.py` — 数据结构序列化
- Socket 协议编解码（4-byte 长度前缀）
- `deployment.py` — 模式判定逻辑（Issue 4 完成后）

**验收标准**:

- [ ] 新建 `test/unit/` 目录
- [ ] pytest 可运行
- [ ] 核心决策路径 100% 覆盖

---

### Issue 10: 端到端集成测试

**范围**:

- Socket IPC 完整流程（request → ack → decision）
- 飞书卡片构建（验证 JSON 结构有效）
- 权限规则写入（rule_writer 写入 → 文件内容正确）

**验收标准**:

- [ ] 新建 `test/integration/` 目录
- [ ] 可在 CI 中运行（不依赖外部服务）
- [ ] 至少覆盖权限审批的完整流程

---

## 执行建议

| Phase | 预估工作量 | 风险 | 优先级 | 状态 |
|-------|-----------|------|--------|------|
| Phase 1 (Issue 1-3, 12-13) | 每个 Issue 半天 | 低（纯拆分，不改逻辑） | **最高** | Issue 1 ✅，2/3/12/13 待办 |
| **Phase 4 (Issue 9-10) 测试网** | 共 2 天 | 低 | **最高（提前）** | 待办 |
| Phase 2 (Issue 4-6, 11) | 每个 Issue 1 天 | 中（改接口，需回归测试） | 高 | 待办 |
| Phase 3 (Issue 7-8) | 每个 Issue 半天 | 低（渐进式） | 中 | 待办 |

**原则**: 每个 Issue 独立提交，确保可回滚。Phase 1 剩余 Issue 2/3/12/13 可并行执行。

> **测试优先级上调（2026-06-20）**: 代码量已翻倍且刚完成一连串结构重构（store 抽离、feishu 拆包、utils 重组），核心路径（决策、Socket 协议编解码、JsonStore 持久化）仍缺回归测试网，是当前最大风险敞口。建议把 Issue 9（核心路径单测）提到 Issue 2 之后立即铺设，再继续 Phase 2 的接口改动，让后续重构有测试兜底。

---

## 微信平台（add-wechat-platform）blocker 归属（2026-10-19）

- **注册一致性（原 D4e 前置 change）——已关闭**：未独立立项，随 ca561bc/B 批
  落地（`claim_ws_winner` 原子认领 + `promote_pending` 锁内强一致 + 撤销
  墓碑），真机验证全过（见 `docs/design_token_listener_unification.md`）
- **归属验证（首绑无网关侧反查）——保持开启**：iLink 无 bot_token →
  canonical user 反查端点；换绑/首绑已由 /bind 挑战门保护（凭据归属由
  消息裁决），剩余风险仅「首绑抢注占坑」，由部署边界（网关暴露面）承担
- **typing 指示（原 D5 部分项）——已落地**：`cb_add_typing` 单机实现，
  微信侧自动消散无需 remove；分离部署首版不提供 `/gw/wechat/typing`
  （维持原设计裁决）
