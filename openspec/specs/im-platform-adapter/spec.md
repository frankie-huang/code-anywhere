# im-platform-adapter Specification

## Purpose
TBD - created by archiving change add-wechat-platform. Update Purpose after archive.
## Requirements
### Requirement: IM 平台适配层接口契约

系统 SHALL 通过 `IMAdapter` 抽象层接入 IM 平台，接口按四档强制力约束实现方：
`@abstractmethod` 方法必须实现（否则无法实例化）、默认 raise 的方法在平台具备
该能力时必须覆盖、默认安全值方法可选覆盖、`GroupCapable` 混入表示平台支持群聊。
业务层（handlers/services）SHALL NOT 直接接触平台原始报文，入站事件必须经
`parse_event` 解析为 `IMEvent` 中立结构。

#### Scenario: 新增平台的最小实现面

- **WHEN** 开发者接入一个新 IM 平台
- **THEN** 只需实现 adapter 必备方法并在工厂注册，业务层（注册编排、决策转发、
  会话续聊）零改动
- **AND** 不支持群聊的平台不混入 `GroupCapable`，群聊相关功能自动降级

### Requirement: IMEvent 中立事件模型

入站事件 SHALL 统一解析为 `IMEvent`，其 `kind` SHALL 取以下值之一：
`message`（用户消息）、`card_action`（卡片交互）、`decision`（文本决策——无按钮
平台的用户自由文本经平台语义解析为结构化决策动作）、`verification`（平台连接
验证）、`chat_member`（群成员变动，仅携带 chat_id，业务层只用来刷新群成员数
缓存）。所有字段 SHALL 有安全默认值，未携带的键取默认值而非抛错。

#### Scenario: 文本决策事件

- **WHEN** 平台将用户回复文本解析为决策动作（如微信 `y` → allow）
- **THEN** `parse_event` 返回 `kind=decision` 的 IMEvent，`action_value` 携带
  动作类型与 request_id
- **AND** 业务层据此走与卡片回调相同的决策端点

### Requirement: IMEvent 承载路由结果

需要平台侧路由解析的适配器（如按引用 msg_id 反查 session 的平台）SHALL 通过
`IMEvent` 的显式字段传递路由结果：`session_id` / `project_dir` /
`request_id` / `match_status`（`ok` / `none`）/ `owner_id`
（多 owner 网关下事件的归属 owner，取自轮询客户端归属而非报文声明）。
这些字段 SHALL 由 adapter 在 `parse_event` 内填充、业务层只读；SHALL NOT
借 `raw` 传递路由键或处理状态。不做平台侧路由的适配器保持默认空值。

#### Scenario: 平台侧路由结果传递

- **WHEN** 微信 adapter 按引用 msg_id 匹配到 session
- **THEN** IMEvent 的 session_id/project_dir/request_id 被填充、
  match_status 为 ok，业务层直接消费而不触碰 raw

#### Scenario: 匹配失败的状态传递

- **WHEN** 锚点匹配无结果
- **THEN** match_status 为 none，业务层据此提示用户

### Requirement: 注册后连接的对称拆除

`IMAdapter` SHALL 提供 `teardown_gateway(owner_id)`（可选档，默认 no-op，
与 `setup_gateway` 对称）：网关解绑/删除 binding 时调用，停止该 owner 的
IM 客户端与收发线程并清理运行态，解绑后该 owner 的 IM 通道 SHALL NOT
继续收发消息。凭据变化的原子替换（setup 幂等语义的一部分）SHALL 复用
同一拆除逻辑。

#### Scenario: 解绑停连

- **WHEN** owner 解绑（binding 删除）
- **THEN** 该 owner 的 Long-Poll 停止，旧凭据不再收发消息

### Requirement: 决策语义单点定义

权限决策动作 SHALL 统一为 `allow` / `always` / `deny` / `interrupt` /
`answer`（AskUserQuestion 回答），各平台的交互形态（卡片按钮、文本指令等）SHALL
在平台侧完成解析后映射到这套统一语义。

#### Scenario: 平台形态映射到统一语义

- **WHEN** 用户在任一平台完成一个审批动作（点击按钮或回复关键词）
- **THEN** 系统内只存在一种动作表示（如 `allow`），后续决策处理与平台无关

### Requirement: AskUserQuestion 平台无关解析

questions 的解析（题干、选项、编号、custom 输入支持）SHALL 由平台无关的公共
解析层完成，产出带编号的中立选项集；各平台按自身形态呈现（表单卡片、编号文本），
用户回答 SHALL 在平台侧映射回选项 value 并遵循统一的 form_value 约定
（`q_{i}_select` / `q_{i}_custom`）。

#### Scenario: 两平台共用解析层

- **WHEN** 飞书与微信同时支持 AskUserQuestion
- **THEN** 两者使用同一份 questions 解析与同一份 answer 回收处理（callback 侧
  单点），仅呈现与输入方式不同

### Requirement: 出站通知的平台路由锚点

支持会话续聊的平台 SHALL 为每条出站通知记录可反查的路由锚点（message_id 或
MessageSessionStore 复用），入站引用/回复消息 SHALL 经 msg_id 映射回 session 与 request。

#### Scenario: 引用消息的精确路由

- **WHEN** 平台协议的出站响应返回 message_id 且引用回复带回一致的 msg_id
  （如微信 iLink，2026-09-22 实测）
- **THEN** 平台 adapter 复用 MessageSessionStore：出站以
  "{owner_id}:{message_id}" 落锚点，引用回复按被引消息 msg_id 拼同
  owner 前缀精确匹配
- **AND** 匹配失败（消息过期/非本系统消息）时用户收到明确提示，不静默丢弃

