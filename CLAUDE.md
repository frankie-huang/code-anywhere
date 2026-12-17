# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

<!-- OPENSPEC:START -->
# OpenSpec Instructions

These instructions are for AI assistants working in this project.

Always open `@/openspec/AGENTS.md` when the request:
- Mentions planning or proposals (words like proposal, spec, change, plan)
- Introduces new capabilities, breaking changes, architecture shifts, or big performance/security work
- Sounds ambiguous and you need the authoritative spec before coding

Use `@/openspec/AGENTS.md` to learn:
- How to create and apply change proposals
- Spec format and conventions
- Project structure and guidelines

Keep this managed block so 'openspec update' can refresh the instructions.

<!-- OPENSPEC:END -->

## 架构参考

项目架构约束与开发规范详见 **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**，包含：
- 系统全景与数据流
- 分层架构与模块职责
- 部署模式
- **开发约束（文件/函数大小、依赖方向、配置管理等）**
- **Code Review Checklist**

重构路线图详见 **[docs/REFACTORING_ROADMAP.md](docs/REFACTORING_ROADMAP.md)**。

## 项目概述

code-anywhere 是一个飞书(Lark)通知与交互系统，为 Claude Code 和 Codex 等 AI 编程 Agent 提供：
- 通过飞书卡片按钮审批/拒绝文件操作（替代终端交互）
- 在飞书中回复消息继续 Agent 会话
- 多 Agent 支持（Claude Code + Codex），可扩展
- 支持 Webhook（已废弃）和 OpenAPI 两种飞书连接模式
- 支持单机和分离（WS 隧道/HTTP）部署

## 架构概览

系统分三层：

### Shell Hook 层（轻量，最少依赖）

```
Agent 触发 Hook 事件 → src/hook-router.sh（统一入口）
  ├─ UserPromptSubmit → src/hooks/user_prompt.sh  （用户 prompt 同步到飞书）
  ├─ PermissionRequest → src/hooks/permission.sh   （权限审批，通过 Unix Socket 与 Server 通信）
  └─ Stop             → src/hooks/stop.sh          （任务完成通知）
```

共享库在 `src/lib/`：`core.sh`（路径/配置/日志）、`json.sh`（JSON 解析，jq>python3>grep 降级）、`feishu.sh`（卡片构建与发送）、`socket.sh`（Unix Socket 通信，4 字节长度前缀协议）、`tool.sh`/`tool-config.sh`（工具详情格式化）、`transcript.sh`（transcript 答复提取，支持 CLI 直调）、`vscode-proxy.sh`（VSCode SSH 代理）。

### Python Server 层（回调服务）

`src/server/main.py` 启动 HTTP + Unix Socket 双协议服务器（ThreadedHTTPServer）。

**路由结构**（`handlers/http_handler.py` 分发）：
- `/gw/*` — 网关侧接口（注册平台无关；平台端点由 `adapter.gateway_routes()` 声明，路由层统一 owner 鉴权）
- `/cb/*` — 回调侧接口（决策下发、会话管理、Agent 启动/继续）
- GET `/allow|always|deny|interrupt` — 权限决策回调
- GET `/ws/tunnel` — WebSocket 隧道入口
- GET `/health` — 健康检查（本机直连时附带 pid，启动脚本据此确认就绪）

**核心服务**（`services/` 下单例）：
- `request_manager.py` — 待处理权限请求注册表（request_id → socket 连接）
- `session_facade.py` — 会话操作网关
- `callback_client.py` — 网关→Callback 传输（WS 隧道/HTTP 双通道 + 注册通知）
- `gateway_client.py` — Callback→网关 传输
- `group_maintenance.py` — 群聊维护编排（空闲群发现、批量解散，平台无关）
- `ws_tunnel_client.py` — WS 隧道客户端（callback 主动连网关）

**核心存储**（`stores/` 下单例，统一继承 `JsonStore` 基类）：
- `binding_store.py` — owner_id → callback_url 映射（网关侧）

### Agent 适配层（策略模式）

`src/server/agents/__init__.py` 定义 `AgentAdapter` 基类，`agents/claude.py` 和 `agents/codex.py` 分别实现。通过 `get_agent_adapter(agent_type)` 工厂获取实例。适配器负责构建命令行、解析斜杠命令、处理权限持久化差异。

### IM 平台适配层（策略模式）

`src/server/platforms/base.py` 定义 `IMAdapter` 基类（生命周期、本地发送原语 `send_message` 等网关端点直发能力、出站 `cb_*` 及其传输设施 `call_gateway`、注册授权、入站事件解析 `parse_event`、网关端点声明 `gateway_routes`）与 `GroupCapable` 群聊能力混入，`feishu_adapter.py` 实现飞书（OpenAPI 客户端 `feishu_api.py`、WebSocket 长连接 `feishu_longpoll.py` 亦归本层）。业务层通过 `platforms/__init__.py` 的 `get_im_adapter()` 工厂获取实例（按 `IM_PLATFORM` 配置，默认 feishu）。入站事件统一解析为 `platforms/models.py` 的 `IMEvent` 中立结构，业务层不接触平台原始报文；路由层（http_handler）的平台端点与事件兜底也经 adapter 声明。新增平台：实现 adapter + 工厂注册一行，业务层零改动。

### 飞书卡片模板系统

`src/templates/feishu/` 下存放模块化的 JSON 模板，由 `src/lib/feishu.sh` 中的 `build_*_card()` 函数加载并填充变量。主要模板：
- `permission-card.json` — 权限审批卡片（含 4 个决策按钮）
- `stop-card.json` — 任务完成通知卡片
- `notification-card.json` — 通用通知卡片
- `buttons.json` / `buttons-openapi.json` — 按钮组件（Webhook/OpenAPI 各一套）
- `command-detail-*.json` — 工具详情展示组件（bash/edit/write/file）

### 关键数据流：权限审批

```
1. Agent 触发 PermissionRequest → hook-router.sh → permission.sh
2. permission.sh 通过 Unix Socket 发送请求到 Server
3. Server 发 ACK + 推送飞书卡片（延迟由 /notify permission delay 配置）
4. 用户点飞书按钮 → Server 收到决策 → 通过 Socket 发回 permission.sh
5. permission.sh 返回决策给 Agent（exit code: 0=成功, 1=回退终端, 2=错误）
```

### 关键数据流：会话继续（OpenAPI 模式）

```
1. 用户在飞书回复完成通知消息
2. im.message.receive_v1 事件 → adapter.parse_event 解析为 IMEvent → MessageSessionStore 查找 session_id
3. 路由到 agent.py → 使用 AgentAdapter 构建 `claude --resume SESSION_ID` 命令
4. 后台监控 Agent 完成 → 发送新的完成通知
```

## 常用命令

### 服务管理

```bash
./setup.sh init                    # 交互式初始化（生成 .env，配置 hooks）
./setup.sh start                   # 启动服务
./setup.sh stop                    # 停止服务
./setup.sh restart                 # 重启服务（代码修改后需执行）
./setup.sh status                  # 查看服务状态
./setup.sh state                   # JSON 格式输出状态（供脚本使用）
./setup.sh update                  # 拉取最新代码并重启
./setup.sh check                   # 只读检查依赖与 Hook 超时配置（不改任何文件）
```

### 安装与卸载

```bash
./install.sh                       # 交互式安装
./install.sh --check               # 仅检查依赖（不写入）
./install.sh --uninstall           # 卸载 hooks 并清理
./install.sh --clean-cache         # 清理 Python __pycache__
./setup.sh uninstall               # 交互式卸载：停服务、移除 hook，数据文件逐项询问
```

### 测试

```bash
# Python 单元测试
python3 -m unittest tests.test_directory_store_recursive -v

# Shell 集成测试（需先启动服务）
./tests/integration/test-permission-quick.sh                        # 交互式菜单测试（推荐）
./tests/integration/test-permission.sh                              # 默认 Bash 工具测试
./tests/integration/test-permission.sh bash "git push"              # 测试指定 Bash 命令
./tests/integration/test-permission.sh edit "/etc/hosts"            # 测试文件编辑
./tests/integration/test-permission.sh write "/tmp/f.txt" "content" # 测试文件写入
```

集成测试前需先启动服务（`./setup.sh start`）。详细测试场景见 `tests/integration/SCENARIOS.md`。

## 开发工作流

### 分批开发 + codex 自动 review 循环

每批改动（一个可独立验证的实现单元）按以下循环执行：

1. 实现一批 + 自验（单测 / pyflakes / 对拍等既有手段）。动手前先过
   **形态化前置检查**——当改动属于以下形态，先完成对应检查再写代码
   （结论写进批次意图；这是预防，评审侧的同名清单只是兜底）：

   - **引入新分支**（新平台/新模式/新类型/新开关，使既有流程被跳过或
     分流）：通读被分流的**完整**流程（不只改动点），逐段列副作用清单
     ——写了哪些配置键、清理了什么残留、做了哪些校验、触发了什么安装
     或初始化；对每一项判定「新分支是否同样需要」。判据：被跳过的代码
     里只要有一行副作用不是纯交互，就要单独决策。
   - **新增跨模块共享的状态或配置解析**：grep 该配置/状态的既有读取点，
     比对优先级与字面语义；同语义的解析逻辑只能有一处，新增方必须复用
     而不是重写。
   - **引入访问器/helper 替代直接访问**：grep 同语义旧引用，确认全部
     切换（含注释与测试）。
2. **先把本批改动放进暂存区**（`git add`，批次边界即暂存区），再评审
   （prompt 走 stdin，EOF 必须独占一行）：

   ```bash
   timeout 1200 ./codex-review.sh <<'EOF'
   你是本批改动的独立评审者。直接完成一次只读评审，不修改文件、不暂存、
   不提交，也不调用其他评审会话或执行开发工作流中的修复/review 循环。

   本批意图与验收标准：
   <本批意图与验收标准>
   本批文件清单：
   <本批文件清单>

   评审范围：仅 git diff --cached 中的改动。未暂存和未跟踪的改动不属于
   本批，不据此提出问题。完整文件以暂存区版本为准（git show :路径），
   必要时对照 HEAD，并检查相关调用方、测试和适用的项目规范来验证影响。
   **对修改而非新增的文件，必须通读 git show :路径 的完整文件**：diff 只
   给改动行附近的上下文，注释块分隔线缺失、连续空行、注释与函数配对
   错位这类周边完整性问题在 diff 里不可见，通读全文件才能发现。
   **关联改动完整性必须核查**：新增/移动/删除函数或接口时，其关联位置
   是否同步——文件头部的接口清单/目录注释、全部调用方、相关测试、
   README/CLAUDE.md 等文档。漏改任何一处即为一致性问题。

   评审标准：报告**本批引入**、有明确证据（能给出触发条件）的全部问题
   并按严重度标 [P0-P3]；低优先级小问题也要报，由开发者裁决是否修，
   不要自行过滤。不报告既有问题或纯假想风险。除上面的关联改动完整性
   外，以下必查项逐条回答（通过写“通过”，不涉及写“不适用”，无法核实
   写“未验证”；不得只报发现项就交卷）：
   - **输入边界**：新增/改动的入口对非字符串、None、空值、超长值的
     处理——如 str(None) 会得到合法形状的 'None'，判断这种强制转换是否
     让非法输入溜过校验，应改 isinstance 守卫还是另有依据（上游/调用方
     已保证类型并写明依据的，判通过，不要求重复校验）
   - **测试真实性**：每条新测试是否真的执行了它声称被测的代码路径，
     还是 mock 掉了被测对象、只断言 mock 自己的返回值；断言是否可能
     被错误实现满足
   - **契约一致性**：注释/文档/docstring 描述的返回值、状态、副作用与
     实际实现是否一致；错误路径是否返回了正确的状态码与错误消息
   - **项目规范符合性**：通读 CLAUDE.md「开发注意事项」章节并逐项
     核对本批改动——其中「Python 版本要求」「跨平台兼容性」两表
     为表格清单，须逐行对照（如 typing 泛型、f-string 禁
     .format()/%、subprocess 参数、Shell 的 timeout/readlink/
     sed -i/grep -P 等）；其余规则如配置经 get_config 读取、新增
     配置的全局/per-user 归属、网关侧 owner 鉴权、存量数据兼容
     先询问用户等，以章节原文为准、此处枚举仅为示例。**新写入的
     代码违规即报，不因周边既有代码同形态而豁免**（存量违规另行
     批次清理，不属本批修复范围）
   其余问题类型照常报告：逻辑、安全、兼容性、性能。
   项目对代码风格要求严格（追求完美），风格问题分两档：**结构风格
   必须报**——参数顺序（必选在前、与同层既有函数对齐）、命名与周边
   一致性、同构函数的形态对称、注释密度与相邻代码协调、空行/分隔线
   规范等，单独归入 [风格] 档输出；**措辞风格不报**——注释和文档的
   用词选择、表达方式偏好。
   同时检查是否存在过度实现：超出本批需求的抽象、无人使用的接口、重复
   已有能力等；安全校验、失败恢复和协议约束须结合当前需求、既有契约或
   具体风险判断，不能仅因正常路径未触发就要求删除。

   形态化检查（改动命中以下形态时逐项报告结论，**含通过项**，不得只报
   发现的问题就交卷）：
   - 本批是否引入新分支（使既有流程被跳过或分流）？若是，列出被跳过
     代码的副作用清单与逐项判定
   - 本批是否新增配置/状态解析？若是，列出与同语义既有实现的比对结果
     （读取点、优先级、字面语义）
   - 本批是否引入访问器/helper？若是，报告同语义旧引用的切换完整性

   输出：问题用 [P0-P3] 优先级、文件和最小行号范围、触发条件、影响
   及判断依据；风格问题单独归入 [风格] 档列在最后。每个独立问题只报
   一次，同一根因不拆多条。必查项与形态化检查逐项给出结论。存在无法
   验证的关键点时如实说明，不将猜测当作已确认缺陷。
   EOF
   ```

   `codex-review.sh` 经固定 session id 复用同一个评审群（IM 侧
   不再每轮新建会话），且每轮调用前把该会话的 rollout 截断回只剩首行
   session_meta——同 id、零上下文，等价于每次全新会话（codex 无
   `--session-id` 类参数，这是实测可行的等价物）。会话 id 读
   `runtime/codex-review-session`（gitignored；换评审群 = 开一个新的
   干净 codex 会话、退出后把 id 写入该文件）。锁说明：提供 id 的那个
   codex 会话退出前持续持有写锁，评审前须先退出它。评审标准由上面的
   固定 prompt 提供，不使用 `codex review` 或 `codex exec review`。
   **必须用带引号的 heredoc 定界符 `<<'EOF'` 传 prompt**，避免其中的反引号、
   `$()` 和变量被 shell 展开。评审后若有修复，把本批修复也暂存后再重跑。
3. 逐条裁决评审意见：采纳修复，或反驳（反驳须有代码级证据，不是"我觉得"）
4. 修复后重跑 review，直到无新**实质问题**（逻辑 / 安全 / 一致性缺陷；
   [风格] 档意见修完随下轮顺带验证，不单独触发新轮次）。重跑时在模板
   末尾追加一行「本轮优先关注：<维度>」换镜头——如第二轮专看测试真实性
   与契约一致性、第三轮专看过度实现与结构对称，避免同视角的确认偏误
5. 每批内循环 ≤3 轮（不含终审两遍），第 3 轮仍有新实质问题 → 升级用户
   裁决，不无限往复。纯文档、纯格式等不影响运行行为的改动可跳过本循环
6. 终审：对**提交前的暂存区最终形态**做两遍独立评审（脚本截断保证零
   上下文，天然不带此前结论）：
   a. **盲评先行**——只给评审范围和开放问题，不给本批意图、验收标准、
      自查结论或检查清单。锚定信息会让评审员顺着既定方案找理由，短
      提示词反而能发现模板没覆盖的问题（实测：盲评抓出 str(None) 类型
      陷阱与测试名实不符，长模板终审未发现）：

      ```bash
      timeout 1200 ./codex-review.sh <<'EOF'
      评审下当前暂存区的改动：是否合理、是否有缺陷、是否有遗漏、
      是否有优化空间？只读评审：不修改文件、不暂存、不提交，不调用
      其他评审会话或执行开发工作流。

      评审范围：仅 git diff --cached 中的改动；未暂存和未跟踪的改动
      不属于本批。完整文件以暂存区版本为准（git show :路径），勿以
      工作区文件为依据；核实事实（git 历史、目录结构、文件存在性）
      时可查仓库。
      只报这批改动引入的问题，既有问题不报。直接给结论。
      EOF
      ```

   b. **定向评兜底**——用第 2 步的完整模板再跑一遍，覆盖必查项与
      形态化检查。盲评中反复出现的问题类型，沉淀进第 2 步模板的必查项。
   两遍结果合并去重后逐条裁决；终审修复后须对新的暂存区形态重跑终审
   （至少定向评）再提交——审过的形态必须就是提交的形态。拆分、重组、
   改名后的批次同样要走整体终审，不能用只问增量的定向轮替代——「拆分
   自已审过的代码」不等于「审过这个批次」，重组本身会引入新问题，且
   混合体评审漏掉的缺陷只有在终审对最终形态通读时才暴露；终审意见与
   裁决理由（含"预期内/无需关注"的豁免判断）一并报给用户，用户保留否决权
7. 用户确认后才提交

防过拟合原则：只修实质问题。不为过审而接受增加复杂度的意见——曾在
proposal 阶段发生过评审意见逐轮加码、最终需要回砍过度设计的情况。

评审意见分档裁决（开发者把关，不当传声筒）：每轮评审意见先分三档——
代码级小缺陷（边界/遗漏/断言）→ 直接修；**指向方案结构的意见（状态
迁移完整性、职责过载、语义冲突、为修 A 引入 B 的迁移问题）→ 停止
打补丁，报告用户做方案级裁决**；过度苛刻的意见 → 以代码级证据反驳。
尤其警惕「结构性问题用补丁应对」：连续 ≥2 轮打回同一区域，几乎必然
说明方案本身有缺陷（实例：时序窗口修复 upgrade→A+→A-slim 三版 8 轮
未收敛——每轮修的都是「事后纠正」固有的迁移坑，正解是换设计从结构
上消除竞争面）。此时必须停下重写或换向，而不是修到评审闭嘴。「一次
性重写过评审」优于「补丁叠到过评审」。

双向评审：review 循环天然只找「缺什么」，越修越厚。因此每轮都要同时问
「多做了什么」——2a 批连跑 6 轮 review 都没人问这个，最后才发现两处过度
实现（重复基类已有的 0600 落盘、自造无消费者的错误码且被测试钉成契约）。
判据分两类：超前抽象、无人使用的接口——看现在有真实消费者吗？没有就
回砍，别为想象中的调用方建契约；安全校验、失败恢复、协议约束类分支——
正常路径没有消费者是常态，改看当前需求、既有契约（spec/design）或具体
风险是否提供依据，有依据就保留，无依据才回砍。

### 修改后生效方式

- **Shell 脚本修改**：立即生效（下次 Hook 触发时使用新代码）
- **Python 代码修改**：需执行 `./setup.sh restart` 重启回调服务
- **`.env` 配置修改**：Shell 部分立即生效，Python 部分需重启服务
- **飞书卡片模板修改**：Shell 侧立即生效（`src/lib/feishu.sh` 每次加载模板文件）

### 日志与调试

日志目录 `log/`，按组件分类、再按月份（`YYYY-MM/`）归档，每日自动轮转（如 `log/hook/2026-06/2026-06-20.log`）：

| 目录/文件 | 内容 |
|-----------|------|
| `log/hook/` | Shell Hook 脚本日志（permission、stop、user_prompt） |
| `log/callback/` | HTTP 回调服务日志 |
| `log/command/` | Agent 命令执行日志 |
| `log/feishu_message/` | 飞书消息事件处理日志 |
| `log/feishu_longpoll/` | 飞书 WebSocket 长连接日志 |
| `log/socket_client/` | Socket 客户端通信日志 |
| `log/permission_mcp/` | MCP 权限审批日志 |

调试技巧：
- 权限流程问题：先查 `log/hook/`（Shell 侧），再查 `log/callback/`（Server 侧）
- 飞书消息问题：查 `log/feishu_message/`
- 连接问题：查 `log/socket_client/` 和 `log/feishu_longpoll/`

### Commit 约定

- Commit message 使用**中文**
- 格式：`<type>: <description>`
  - `feat` 新功能 / `fix` 修复 / `refactor` 重构 / `docs` 文档 / `test` 测试
- 示例：`feat: 添加飞书卡片模板系统`

## 开发注意事项

### Python 版本要求

本项目 Python 代码需兼容 **Python 3.6+**，编写代码时注意：

| 特性 | Python 3.6+ 兼容写法 | 不要使用 |
|------|---------------------|----------|
| 类型注解 | `from typing import Dict, List, Tuple`<br>`Dict[str, Any]`<br>`Tuple[bool, dict]` | 小写内置泛型 `dict[str, Any]` (3.9+) |
| 空泛型 | `Optional[Dict[str, Any]]` | `Optional[Dict]` (需要完整参数) |
| 联合类型 | `Optional[int]`<br>`Union[int, None]`<br>`Union[str, int]` | `int \| None` (3.10+) |
| subprocess | `stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True` | `capture_output=True, text=True` (3.7+) |
| 运算符 | 普通赋值 `x = foo()` | `:=` walrus (3.8+) |
| 类型注解风格 | 内联注解 `def foo(x: str) -> int:` | `# type:` 注释风格 |
| 字符串格式化 | f-string `f"hello {name}"` | `.format()` / `%` 格式化 |
| mock 调用参数 | 解包 `args, kwargs = m.call_args` / 下标 `call_args[0]` | `.call_args.args` / `.kwargs` 属性 (3.8+) |

**常见错误示例：**

```python
# ❌ 错误 - Python 3.6 不支持
def foo() -> Optional[Dict]:  # 空泛型
    pass
result = subprocess.run(cmd, capture_output=True, text=True)
if (n := len(data)) > 0:  # walrus
    pass
x: int | None = None  # 联合类型语法
def foo(name, count=0):  # type: (str, int) -> bool  # 注释风格

# ✅ 正确 - Python 3.6 兼容
from typing import Optional, Dict, Any, Union
def foo() -> Optional[Dict[str, Any]]:
    pass
result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
n = len(data)
if n > 0:
    pass
x: Optional[int] = None  # 或 Union[int, None]
def foo(name: str, count: int = 0) -> bool:  # 内联注解
    pass
```

### 跨平台兼容性（macOS + Linux）

所有 Shell 脚本必须同时兼容 macOS 和 Linux。常见兼容性问题：

| 问题 | Linux | macOS | 兼容写法 |
|------|-------|-------|----------|
| 超时命令 | `timeout 1 cmd` | 无 `timeout` | 使用工具内置超时，如 `socat -T 1` |
| `readlink -f` | 支持 | 12.3 前不支持 | `readlink -f ... 2>/dev/null \|\| realpath ... \|\| echo "$HOME"` |
| `stat` 获取大小 | `stat -c%s` | `stat -f%z` | `stat -c%s ... 2>/dev/null \|\| stat -f%z ...` |
| `sed -i` | `sed -i 's/...//'` | `sed -i '' 's/...//'` | 避免使用，或创建临时文件 |
| `grep -P` | 支持 | 不支持 | 使用 `grep -E` 或 awk/sed |
| sed GNU 扩展语法（如 `-e :a -e '/^\n*$/{$d;N;ba}'`：跳转命令 `b` 的标签名后紧跟块闭合 `}`，合起来 `ba}`——POSIX 只保证换行结束标签名） | GNU sed 支持；Alpine busybox sed 报 `unterminated {` 且输出为空 | BSD sed 同样报 `unterminated {`（13.7 实测） | 纯 awk 替代，不依赖 sed 方言 |
| `/proc/` 路径 | 可用 | 不存在 | 使用 `uuidgen` 替代 `/proc/sys/kernel/random/uuid` |
| 按 pid 查进程信息（`ps -p <pid> -o command=` 取命令行、`ps -o ppid= -p <pid>` 取父进程） | procps 支持；busybox 的 `ps` 无 `-p` 选项，`-o` 也无 `command` 字段（报错被吞后恒为空） | BSD ps 支持 | 读 `/proc/<pid>/` 下的 `cmdline` / `stat`；无 `/proc` 或不可读时回退 `ps`（`_pid_owned_by_project` 对已不存在的 pid 直接判未运行、不回退；见 `start-server.sh` 的 `_pid_owned_by_project`、`permission.sh` 的 `get_ppid`） |
| 包管理器 | apt/yum | brew | install.sh 中同时支持 |

**原则**：修改 Shell 脚本时，始终考虑两种系统的兼容性。

### 存量数据兼容先询问用户

功能可能分多批开发：批次之间产生的中间态数据（如先落了半套字段、后续批次才补全）属于开发过程产物，通常不必为它们写迁移、补写、双读等兼容层。

但功能也可能开发周期长、已经发布并积累真实用户数据——`main.py` 中的 `backfill_agent_type` / `migrate_claude_command` 就是这类历史数据迁移。因此撞上「改动会让已有记录缺字段、语义变化或读不出来」的情况时，不要自行按「开发中间态」处理，应主动向用户说明影响面与建议方案，由用户决定是否需要迁移；确认不需要后再按最简方案推进。

### 新增配置项的归属判断

新增配置项时，必须先判断该配置是**全局配置**还是 **per-user 配置**：

- **全局配置**：所有用户共享，只在 `config.py` 中读取（如 `FEISHU_APP_ID`、`CALLBACK_SERVER_PORT`）
- **per-user 配置**：每个用户独立设置，需要通过注册流程写入 `BindingStore`，网关根据用户的 binding 读取（如 `session_mode`、`group_allow_cowork`、`group_dissolve_days`）

**判断标准**：如果不同用户可能需要不同的值，就是 per-user 配置。

per-user 配置的完整链路（以 `group_allow_cowork` 为例），新增只需改 4 处：
1. `register.py:extract_binding_params()` — 从请求数据中提取字段（唯一入口）
2. `binding_store.py:upsert()` — 存储到 binding
3. `config.py` — 定义全局默认值
4. `<platform>_adapter.py:default_binding_params()` — 把默认值暴露给注册组装

注册时 callback 侧统一经 `auto_register.py:build_binding_params()` 组装 `binding_params` dict（WS 隧道与 HTTP 注册两条路径共用，平台默认值来自 adapter，Agent 命令表等平台无关键在内合并）传给网关，网关侧 `register.py` 和 `ws_handler.py` 通过 `extract_binding_params()` 统一提取，`binding_store.upsert()` 统一存储。读取时 `feishu` 包从 `binding.get('xxx')` 读取（而非全局 config）。

### 网关侧接口鉴权

网关暴露的飞书相关接口（卡片回调、消息事件等）必须做好 owner 鉴权，确保用户只能操作自己的资源：

- **权限决策**：验证 `owner_id` 与请求中的用户身份一致，防止他人代点审批按钮
- **群聊管理**：群聊创建、解散、成员变更等操作需验证请求者是群聊 owner
- **消息路由**：转发消息到 callback 时需确认目标 session 属于该用户
- **信息查询**：群聊信息、会话状态等查询需限定在 owner 自己的数据范围内

原则：不信任飞书事件中的用户身份，始终与 `BindingStore` 中的 `owner_id` 比对。

### 环境变量读取方式

**Bash 脚本中读取配置：**

使用 `src/lib/core.sh` 提供的 `get_config` 函数：

```bash
# 引入 core.sh（如果尚未引入）
if ! type get_config &> /dev/null; then
    source "${BASH_SOURCE[0]%/*}/core.sh"
fi

# 读取配置，第二个参数为默认值
WEBHOOK_URL=$(get_config "FEISHU_WEBHOOK_URL" "")
PORT=$(get_config "CALLBACK_SERVER_PORT" "8080")
```

优先级：`.env` 文件 > 环境变量 > 默认值

**禁止直接使用 `${VAR:-default}` 方式读取**，因为这种方式无法从 `.env` 文件读取。

**Python 中读取配置：**

使用 `server/config.py` 提供的 `get_config` 和 `get_config_int` 函数：

```python
from config import get_config, get_config_int

WEBHOOK_URL = get_config('FEISHU_WEBHOOK_URL', '')
PORT = get_config_int('CALLBACK_SERVER_PORT', 8080)
```

## 依赖

- Python 3.6+（仅标准库，可选 `lark-oapi` 用于长连接模式）
- Bash 4.0+、curl
- 可选：jq（JSON 解析加速）、socat（Socket 通信）

## 使用指南维护

使用指南以飞书在线文档为载体（链接见 README「使用指南」节），读写使用 lark-cli（具体用法查 `lark-cli docs --help`）。以下是 --help 里查不到的行为陷阱与项目约定：

- **命令必须 `bash -ic` 包裹**：lark-cli 由 shell 配置注入（函数 / 别名），非交互 shell 不可见
- **块 id 从输出文件中完整提取**：终端显示会截断 id（约 22-26 字符），用截断 id 调用会报 1011 错
- **block_replace 会换块 id**：替换后旧 id 立即失效，连续编辑（替换 → 再替换 / 移动）必须重拉最新 id，否则操作静默失败（返回 JSON 尾部看不出错误）
- **表格行增删走整表替换**（替换 table 块）：向单元格 `block_insert_after` 插 `<tr>` 会把内容塞进单元格内部而不是新行
- **嵌套列表禁止 block_move_after 平铺移动**：多块平铺移动会打散嵌套结构（子列表被拎成独立块、编号列表断开）；确需移动时删除后按正确结构重建
- **每次改动后重拉结构终验**：关键词检索会漏结构损坏（块重复、嵌套打散），须按块结构逐块核对
- **排版约定**：破折号「——」前后各留一个空格

## 提交前检查清单

**每次 commit 前必须执行以下检查：**

- [ ] 如果有功能改动（新功能、Bug 修复、重构、配置变更等） → **必须**更新 `CHANGELOG.md`
- [ ] 如果有配置/目录结构变更 → 检查 README.md 是否需要同步更新

> 纯代码格式、注释修改等不影响功能的变更无需更新 CHANGELOG。
>
> 功能改动全部提交后，以 `git log` 最近提交为输入统一盘点使用指南是否需要更新（读写操作见「使用指南维护」）；分批开发时不必逐批检查，等功能收尾后一次盘点。
