# wechat-platform Specification

## Purpose
TBD - created by archiving change add-wechat-platform. Update Purpose after archive.
## Requirements
### Requirement: 微信扫码登录与凭据管理

系统 SHALL 通过 iLink 扫码登录获取 `bot_token` 与 `ilink_user_id`：安装向导在终端
渲染二维码（终端画不出来时退回展示图片 URL），轮询扫码状态（wait → scaned → confirmed/expired），confirmed
时将 bot_token 持久化到 `runtime/wechat_token.json`（权限 0600）并把
`ilink_user_id` 写入 `.env` 的 `WECHAT_OWNER_ID`。bot_token 长期有效、无过期
机制，失效时用户删除 token 文件重新扫码。

#### Scenario: 首次安装扫码

- **WHEN** 用户在安装向导选择 wechat 平台
- **THEN** 终端渲染二维码（宽度不够或非终端时退回给出图片 URL），扫码确认后凭据落盘、OWNER_ID 写入 .env
- **AND** token 文件权限为 0600，日志中不出现 token 明文

#### Scenario: token 失效

- **WHEN** bot_token 被微信服务端拒绝（登录态丢失）
- **THEN** Long-Poll 按错误类型退避重试并记录 error 日志
- **AND** 文档提供可执行的恢复流程（停服务 → 删除 token 文件与对应
  binding → 重启 → 重新扫码注册），微信侧无卡片解绑入口，SHALL NOT 仅
  依赖手工改 JSON（运行中的 adapter 不会感知文件变化）

### Requirement: iLink 消息收发

网关侧 SHALL 以 HTTP Long-Poll（`/ilink/bot/getupdates`，服务端挂 35s、客户端
超时 40s）接收微信消息，以 `/ilink/bot/sendmessage` 发送文本（超 16000 UTF-8
字节自动分片，按 段落→行→硬切 边界优先装箱，空片不产出）。收发 SHALL 处理：
消息去重（5 分钟滑窗）、cursor 落盘（变化才写）、
普通错误指数退避（2s→30s 上限）、session 过期暂停 60s。

#### Scenario: 长轮询稳定运行

- **WHEN** 服务端 35 秒无消息超时返回
- **THEN** 客户端以同一 cursor 立即重试，不视为错误、不落新 cursor

#### Scenario: 重复消息去重

- **WHEN** 服务端重推同一条消息（同 from_user_id/message_id/seq/create_time）
- **THEN** 去重缓存命中，事件不重复处理

### Requirement: context_token 二级凭据

微信平台 SHALL 缓存每用户最近一次消息下发的 `context_token`（运行期 store），
发送消息时必须携带；无可用 context_token 时发送失败并记录明确原因。用户 SHALL
通过 README 与错误提示被告知：需先向 bot 发一条消息以激活会话。

通道可用性预检（`im_channel_ready` 的微信实现）SHALL 在**单机部署**下检查
context_token 可用性；分离部署下 context_token 存于网关，callback 侧无法本地
预检，SHALL 依赖发送返回值。无论部署形态，权限通知发送失败 SHALL 向 Hook
返回非 0，使其**立即回退终端**而非进入等待——否则用户既没收到通知、Hook
又阻塞到超时。

#### Scenario: 会话未激活时发送

- **WHEN** 尚未收到该用户任何消息即尝试发送
- **THEN** 发送失败，日志与提示说明需用户先发消息激活

#### Scenario: 未激活会话下触发权限请求

- **WHEN** 会话未激活（无 context_token）时 Agent 触发权限请求
- **THEN** 通道预检不通过（或发送失败返回非 0），Hook 立即回退终端交互，
  SHALL NOT 阻塞等待决策

### Requirement: 回复配额约束

微信平台 SHALL 处理回复配额（实测每收到 1 条用户消息约可回复 10 条，耗尽时
服务端返回 `ret=-2` 带 `errmsg='prepare failed'`，按普通失败透传）：本地按
(owner, token) 影子计数（内存态，
重启后满额起）；计数达到配额上限时配额提醒 SHALL 先行发出（先占上限名额
保证送达——发在上限之后会被拒）；业务始终正常发送、SHALL NOT 本地拦截，
超限由 `ret=-2` 按普通发送失败处理（错误日志 + Hook 回退终端）。用户入站
消息 SHALL 将计数重置满额。SHALL NOT 对业务内容做截断或重试。

#### Scenario: 配额上限

- **WHEN** Agent 长输出分片导致回复数达到配额上限
- **THEN** 配额提醒先于命中片发出（占住上限名额）
- **AND** 业务片照常发送，超限按普通发送失败处理
- **AND** 用户下次发消息后计数重置，后续通知正常发送

### Requirement: 引用回复决策

微信权限审批 SHALL 以文本通知呈现（模板 `templates/wechat/permission.txt`），
用户引用该通知回复 `y`（允许）/ `n`（拒绝）/ `a`（始终允许）/ `s`（中断）触发
决策。审批关键词 SHALL 仅在命中 `permission` 类型锚点时解析——命中
`ask_question` 锚点时同样的文本按问卷答案语义处理，不得解释为审批动作；
adapter SHALL 将其解析为 `kind=decision` 的 IMEvent 并转发到统一决策端点
`/cb/decision`。决策结果 SHALL 以新文本消息回复用户（iLink 不支持原地更新），
过期请求 SHALL 收到过期提示。

#### Scenario: 引用回复允许

- **WHEN** 用户引用审批通知回复 `y`
- **THEN** 系统转发 `action=allow` 到 `/cb/decision`，hook 侧收到决策
- **AND** 用户收到「已允许」回执文本；单机部署下可另发「正在输入」提示
  （分离部署首版不实现该提示）

#### Scenario: 问卷锚点下的 y 不是审批动作

- **WHEN** 用户引用 AskUserQuestion 通知回复 `y`
- **THEN** 按 ask_question 锚点解析为问卷答案（无效则回执格式指引），
  SHALL NOT 提交 `action=allow`

#### Scenario: 引用回复过期

- **WHEN** 用户在 hook 超时后才回复决策关键词
- **THEN** 决策端点返回已处理/过期，用户收到过期提示文本

### Requirement: message_id 路由锚点

微信平台 SHALL 复用主线 `MessageSessionStore` 实现引用路由（实测 2026-09-22：
sendmessage 响应返回 message_id，用户引用回复的 ref_msg.message_item.msg_id
与之完全一致）：发送成功后以 `"{owner_id}:{message_id}"` 为 key 记录
（session_id, project_dir, request_id, 类型，一次写入）——实测未证明
message_id 跨 bot 全局唯一，前缀按 per-bot 分配的保守假设隔离 owner；
value 的 request_id / type 为微信侧扩展字段，飞书侧不写入（零行为变化）；
入站引用消息取 `ref_msg.message_item.msg_id` 拼 owner 前缀精确查回。审批关键词（y/n/a/s）与问卷答案的
解析 SHALL 依据被引记录的 type 判定（问卷锚点下的 y 不是审批动作）；
超长消息自动分片时 SHALL 逐片记录（各片的 message_id 均映射到同一
session/request_id）；引用任一片均可路由。引用命中即续期锚点；锚点过期（`SESSION_EXPIRE_DAYS`）不等于权限请求有效，请求可否决策由决策端点判断。无匹配（消息过期/非本系统消息）SHALL 向用户发送指引
提示，不静默丢弃。

#### Scenario: 引用审批通知回复决策关键词

- **WHEN** 用户引用 permission 类型的出站通知回复 `y`
- **THEN** msg_id 精确命中该记录，type=permission 允许解析审批关键词，
  决策路由成功

#### Scenario: 问卷锚点下的 y 不是审批动作

- **WHEN** 用户引用 ask_question 类型的出站通知回复 `y`
- **THEN** 精确命中但 type=ask_question，按问卷答案语义处理（无效则回执
  格式指引），SHALL NOT 提交 action=allow

#### Scenario: 引用分片消息的任一片

- **WHEN** 一条超长审批通知被分为多片发送，用户引用其中任一片回复
- **THEN** 该片的 message_id 精确命中（各片均映射同一 session/request_id），
  路由成功

#### Scenario: 引用非本系统消息

- **WHEN** 用户引用一条普通历史消息（非本系统发送）回复文本
- **THEN** 索引未命中，用户收到「请引用会话通知（如任务完成通知）」指引提示

### Requirement: 网关配置键泛化与向后兼容

网关配置 SHALL 泛化为 `GATEWAY_URL` / `GATEWAY_MODE`（去平台前缀），并 SHALL
向后兼容旧键名 `FEISHU_GATEWAY_URL` / `FEISHU_GATEWAY_MODE`（新键存在时以新键
为准）。

#### Scenario: 仅配置旧键

- **WHEN** 用户环境只配置了 `FEISHU_GATEWAY_URL`（升级后未改配置）
- **THEN** 系统按该值解析网关地址，行为与升级前一致

### Requirement: 入站消息发送者授权

微信入站消息 SHALL 校验报文 `from_user_id` 属于该 binding 的 owner，不匹配
即丢弃并记日志。bot 可能收到非 owner 的 peer 消息（context_token 按 peer
缓存即为此），未经校验会让第三方续聊或提交审批决策。该校验与「owner_id 取
轮询客户端归属」是互补的两道：前者防越权，后者防跨 owner 串号。

#### Scenario: 非 owner 的消息被丢弃

- **WHEN** 非 owner 的第三方向 bot 发送 `y` 或普通文本
- **THEN** 按 from_user_id 查不到对应 binding，消息丢弃、不路由决策也不续聊

### Requirement: /bind 注册授权与多流生命周期

微信注册 SHALL 凭 owner 发送的 `/bind` 消息裁决凭据归属：WS/HTTP 注册
入口遇 auth_token 不匹配或首绑时登记注册等待（9 分钟窗口）并建立挑战
流，owner 发送 `/bind` 后裁决转正（binding 顶替、旧流条件回收）；同
token 的等待 SHALL 复用正式流不另建。注册等待 SHALL 满足：

- 等待窗口从登记时刻起算；窗口内 owner 未发 `/bind` 则超时清理，按
  在位健康分流（有健康在位 binding → 客户端收 stop 终止重连；无在位
  → 1008 退避重连重试）
- 新鲜度谓词：`/bind` 消息时间（上游服务端钟）SHALL 晚于等待登记时间
  （本机墙钟），相等/缺失/非法一律拒绝（挡历史消息重放，宁拒勿纵）
- 每条 `/bind` 到达时裁决一次即时消费；无在册等待时 SHALL 恒反馈
  「当前没有待完成的注册绑定」
- token 全局唯一占用：其他 owner 注册已占用 token 时 SHALL 拒绝并
  告知「凭据已被其他账号占用」
- 同 token 抢注（凭据泄露场景）SHALL 经正式流告知 owner「检测到新终端
  正在使用相同凭据注册」（每次重连注册可重复触发，周期受 60s 冷却限流）

#### Scenario: 首绑激活

- **WHEN** 首次注册（网关无该 owner binding）后 owner 发送任意文本
- **THEN** 收到注册指引；发送 `/bind` 后 binding 落盘、流转正、答复绑定完成

#### Scenario: 换绑转正

- **WHEN** 另一终端持同 owner 新凭据注册（auth_token 不匹配）且 owner 发送 `/bind`
- **THEN** 新流转正、binding 顶替、旧流回收；转正前正主不受注册影响

#### Scenario: 超时按在位健康分流

- **WHEN** 注册等待 9 分钟内 owner 未发 `/bind`
- **THEN** 等待清理；有健康在位 binding 时抢注方客户端收 stop 永久停止重连，无在位时 1008 退避重试

#### Scenario: 历史 /bind 重放被拒

- **WHEN** `/bind` 消息时间不晚于等待登记时间（换流前发送的历史消息重放）
- **THEN** 裁决拒绝并提示稍后重新发送；等待旧消息变老不会使其通过

### Requirement: 微信消息续聊

用户在微信中引用任一出站消息回复普通文本（非决策关键词）SHALL 路由到对应
session 续聊。引用与无引用分流（D5c）：**有引用**时锚点命中即路由、未命中
回执提示（SHALL NOT 落入默认会话兜底）；**无引用**时落 binding 的默认聊天
会话（`default_chat_dir` / `default_chat_session_id`）、无则回执提示引用。
SHALL NOT 扫描全部会话猜测目标。

#### Scenario: 引用完成通知续聊

- **WHEN** 用户引用 stop 通知发送新指令文本
- **THEN** message_id 索引命中该 session，agent 以 resume 模式继续会话

#### Scenario: 无引用时落到默认会话

- **WHEN** 用户直接发普通文本（无引用）且 binding 配置了默认聊天会话
- **THEN** 路由到该默认会话续聊

#### Scenario: 无引用且无默认会话

- **WHEN** 用户直接发普通文本、binding 无默认聊天会话
- **THEN** 回执提示「请引用要继续的消息后回复」，不猜测目标会话

### Requirement: 微信群聊降级

微信平台 SHALL NOT 混入 `GroupCapable`（iLink Bot 无群聊 API）。配置
`session_mode=group` 时 SHALL 自动降级为单聊会话，仅写 SessionChatStore 不建群。

#### Scenario: 全局配置群聊但平台不支持

- **WHEN** 用户配置 `session_mode=group` 且 `IM_PLATFORM=wechat`
- **THEN** 会话以单聊模式建立，不报错、不建群

