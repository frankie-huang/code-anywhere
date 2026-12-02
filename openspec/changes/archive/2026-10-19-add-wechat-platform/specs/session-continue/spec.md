## ADDED Requirements

### Requirement: 微信消息续聊路由

微信平台的用户消息（非决策关键词）SHALL 经 message_id 路由映射到 session，
且引用与无引用分流：引用消息命中索引时携带对应 session_id/project_dir；
**引用未命中**（残留通知/过期/非本系统消息）SHALL 回执提示，SHALL NOT 落入
默认会话兜底（否则对着残留审批通知回的关键词会被当成续聊 prompt）；
**无引用**消息 SHALL 按平台默认聊天目录兜底查找活跃 session，兜底不可用
时以提示文本告知用户正确的引用方式，SHALL NOT 静默丢弃。

#### Scenario: 引用历史消息续聊

- **WHEN** 用户引用任一出站消息回复普通文本
- **THEN** 按被引消息 msg_id 精确匹配 session，agent resume 继续会话

#### Scenario: 无引用的兜底

- **WHEN** 用户直接发消息（无引用）且 binding 配置了默认聊天会话
- **THEN** 兜底路由到该默认会话续聊

#### Scenario: 引用未命中不落入默认会话

- **WHEN** 用户引用一条残留通知（锚点未建立）回复文本，且 binding 配置了
  默认聊天会话
- **THEN** 回执提示「请引用系统的通知消息，或直接发送文字继续会话」，
  回复不被当作续聊 prompt 发给默认会话

### Requirement: 微信会话凭据与消息锚点

微信 session 的 chat_id 语义 SHALL 复用 owner_id（单聊模式）；出站消息锚点
SHALL 为 sendmessage 响应返回的 message_id（实测 2026-09-22），续聊依赖该锚点反查。

#### Scenario: 单聊会话定位

- **WHEN** 微信 owner 发送消息触发续聊
- **THEN** 会话定位依赖 message_id 锚点，与飞书 parent_id 路由同构
