## ADDED Requirements

### Requirement: 微信权限审批文本通知

`IM_PLATFORM=wechat` 时权限请求 SHALL 以文本模板（`templates/wechat/permission.txt`）
经 `/gw/wechat/send` 发送：包含工具名、项目、命令详情、恢复会话命令与决策指引
行（引用回复 y/n/a/s）。发送成功 SHALL 记录 message_id 路由索引；`IM_PLATFORM` 为
feishu 时本路径 SHALL NOT 激活。

#### Scenario: Bash 工具审批通知

- **WHEN** Agent 触发 Bash 权限请求且平台为微信
- **THEN** 用户收到含命令内容与决策指引的文本通知
- **AND** 出站 message_id 被记入路由索引（携 request_id）

### Requirement: 微信 AskUserQuestion 编号选项通知

微信平台 SHALL 以公共解析层渲染 AskUserQuestion 为带编号选项的文本（题干 +
编号选项 + 回复格式指引）；渲染请求 SHALL 同时向网关上送中立题目数据
（每题选项 value 列表与 multiSelect 标志，随 request_id 持久化并同步过期），
分离部署下网关据此完成 编号→value 映射。用户回答 SHALL 按输入协议解析
（单题裸数字；多题行式 `题号: 值`，值为选项编号、逗号分隔多选；custom 答案
用 `题号: =文本` 显式前缀），由 adapter 映射为选项 value 并按
`q_{i}_select` / `q_{i}_custom` 约定构造 form_value，经统一决策端点提交
（`action=answer`），callback 侧处理逻辑与飞书表单完全共用。非法输入（题号
越界、选项不存在、非多选题给多编号、无 `=` 前缀的非编号文本）SHALL NOT
提交决策，并回执错误说明与格式指引。

#### Scenario: 数字选择提交

- **WHEN** 用户引用单题 AskUserQuestion 通知回复 `2`
- **THEN** 系统将该题第 2 个选项的 value 填入 form_value 提交
- **AND** agent 收到与飞书表单提交等价的 answer

#### Scenario: 多题行式作答

- **WHEN** 用户引用多题通知回复 `1: 2\n2: =自定义内容\n3: 1,3`
- **THEN** 题 1 第 2 选项入 `q_0_select`，题 2 的文本入 `q_1_custom`，
  题 3 的两个选项入 `q_2_select`，一次提交全部答案

#### Scenario: 分离部署下网关持有题目数据

- **WHEN** callback 侧渲染问卷并经 `/gw/wechat/send` 发送（携题目数据），
  用户随后引用回复编号
- **THEN** 网关以随请求持久化的题目数据完成编号→value 映射，
  不依赖 callback 侧的 RequestManager

#### Scenario: 部分作答

- **WHEN** 多题问卷中用户只回答了部分题目
- **THEN** 未作答题不出现在 form_value；callback 侧遍历全部 questions 后
  该题产出空串答案（与飞书表单未选时一致），agent 收到 `question: ""`

#### Scenario: 非法输入被拒

- **WHEN** 用户回复了不存在的题号或选项编号
- **THEN** 不提交决策，用户收到错误说明与格式指引回执

### Requirement: 微信完成通知

任务完成（Stop）SHALL 以微信文本模板发送完成通知（含会话摘要与恢复命令），
并记入 message_id 索引供引用续聊。

#### Scenario: 完成通知可续聊

- **WHEN** 任务完成通知发送后用户引用其回复新指令
- **THEN** message_id 索引命中，会话以 resume 模式继续
