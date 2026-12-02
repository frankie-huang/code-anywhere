## ADDED Requirements

### Requirement: 免授权平台注册路径

免授权平台 SHALL 走直发注册（`IMAdapter.needs_authorization()` 返回 False）：
跳过 owner 反向验证与授权卡片，binding_params 服务端直达、凭据不经卡片往返；
HTTP 路径在 notify 确认后 upsert（两阶段），WS 路径经认证握手（pending 暂存 →
auth_ok → ack 后落盘）。

免授权注册的启用 SHALL 依赖注册链路一致性修复先行合入（独立前置 change，
见本 change design.md D4e：token 提交 prepare → commit 状态机、WS 落盘失败
不 promote——两者均为飞书与微信共用的核心注册路径，不随平台接入混批）。
本 change 内交付的是换绑门：注册请求 SHALL 携带 `auth_token`，网关在同步
路径比对；换绑门的最终写入 SHALL 复检 binding 未被并发改动（并发请求仅一个
生效）。前置 change 落地后，换绑门校验扩展接受 pending token 的兼容语义由
该 change 交付。

免授权平台 SHALL 承担 owner 与凭据的归属验证职责。当协议无法提供网关可独立
执行的验证手段（如 bot_token 反查 canonical user）时，已有 binding 的替换
SHALL 受凭据门保护：注册请求 SHALL 携带 `auth_token`，与 binding 中的值一致
才视为同终端续期；不携带有效 `auth_token` 的请求 SHALL NOT 替换已有 binding
的 `im_token` 或 `callback_url`，SHALL 直接拒绝而非降级为换绑。该校验 SHALL 在
注册请求的同步路径内完成（早于后台异步处理），拒绝结果 SHALL 以失败响应
返回注册端，不得只返回「已受理」。同终端判定 SHALL NOT 仅依赖请求方声明的
`callback_url` 相等。正当的设备迁移/换绑由
管理员显式删除 binding 后重新注册。首绑在无反查端点时仍无网关侧验证，其风险
SHALL 由部署边界承担并在文档明示（完整威胁分析见 change design.md D4）。

#### Scenario: 免授权平台首次注册（HTTP）

- **WHEN** 微信 callback 携带 im_token 发起注册且网关无该 owner binding
- **THEN** 不发送授权卡片，notify 确认后直接落盘 binding
- **AND** im_token 存入 binding，授权卡片相关脱敏路径不涉及

#### Scenario: 免授权平台 WS 认证握手

- **WHEN** 微信 callback 经 WS 隧道发起直连认证
- **THEN** 网关生成 token → 暂存 binding_params → 下发 auth_ok → 收到 ack 后
  落盘并升级连接

#### Scenario: 无有效 auth_token 的换绑被拒

- **WHEN** 请求以既有 owner_id 注册、携带不同的 im_token，且未携带与 binding
  一致的 `auth_token`
- **THEN** 注册被拒绝并记录告警，既有 binding 的 im_token 与 callback_url
  保持不变

#### Scenario: 并发注册不相互覆盖

- **WHEN** 同一 owner 的两个注册请求并发通过同步预检
- **THEN** 换绑门最终写入阶段复检 binding 未被并发改动，仅一个成功，
  另一个按失败返回

#### Scenario: 拒绝结果同步返回注册端

- **WHEN** 换绑门在注册请求中判定 auth_token 不匹配
- **THEN** 注册接口同步返回失败与明确 error，注册端据此记录错误而非
  「已受理」

#### Scenario: 同终端凭 auth_token 续期

- **WHEN** 已注册的 callback 携带与 binding 一致的 `auth_token` 重新注册
- **THEN** 视为续期，签发新 token 并更新 binding

#### Scenario: 声明 callback_url 相等不构成同终端

- **WHEN** 请求伪造与 binding 相同的 `callback_url` 但无有效 `auth_token`
- **THEN** 不视为同终端，按换绑门拒绝

### Requirement: 注册后网关侧 IM 连接初始化

凭据由 callback 持有的平台 SHALL 在注册落盘成功后由网关调用
`IMAdapter.setup_gateway(owner_id)` 建立 IM 客户端（如微信以 im_token 建 iLink
客户端、启动 Long-Poll）；调用时机 SHALL 为 binding upsert 成功之后（WS 路径
还要求连接已升级），setup 失败 SHALL NOT 影响已完成的注册（重连/重注册重试）。
网关独立重启时 SHALL 从持久化 binding 恢复各 owner 的 IM 连接。

#### Scenario: 注册完成即建连

- **WHEN** 微信注册 ack 落盘成功且连接升级成功
- **THEN** 网关以 binding 中的 im_token 建立 iLink 客户端并启动 Long-Poll

#### Scenario: 落盘失败不建连

- **WHEN** WS ack 时 binding upsert 失败
- **THEN** 不调用 setup_gateway（binding 为旧数据，据其建连会用旧凭据），
  错误记日志；连接升级行为由前置 change 统一收敛（upsert 失败不 promote
  并断开，见 D4e），本 change 不单独改动

#### Scenario: 网关重启恢复

- **WHEN** 网关进程独立重启（callback 未重注册）
- **THEN** 启动时遍历持久化 binding，为微信 owner 恢复 iLink Long-Poll

### Requirement: 会话凭据 im_token 数据链

无静态应用密钥的平台 SHALL 经 `get_im_token()` 在注册时把会话凭据随
binding_params 上送网关：组装（非空才附带）→ 提取（非字符串视为未传）→
落盘（非空写入、未传保留旧值）→ 卡片路径剔除（凭据不得进授权卡片 value）。
`get_auth_secret` SHALL 以平台自己的凭据为 HMAC 密钥来源。

#### Scenario: 凭据随注册上送

- **WHEN** 微信 callback 注册时 TokenStore 持有 bot_token
- **THEN** binding_params 携带 im_token，网关 binding 落盘该值
- **AND** 后续 auth_token 以 im_token 为 HMAC 密钥生成与校验
