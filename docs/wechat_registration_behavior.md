# 微信注册产品行为说明

本文档定义微信平台注册/换绑的**产品行为基准**：每个场景下用户看到什么、
系统做什么。用途有二——约束实现（行为与本文不符即缺陷）、真机验收依据
（每场景附日志断言）。实现细节（锁协议、终态链、多流模型）见
[design_token_listener_unification.md](design_token_listener_unification.md)。

## 基本概念

| 概念 | 含义 |
|------|------|
| im_token | 微信扫码凭据（bot 通道），决定 iLink 消息流 |
| auth_token | WS 隧道凭据，注册/续期的校验对象 |
| binding | owner → callback 映射（网关侧），消息路由依据 |
| 注册等待 | /bind 等待窗口，9 分钟（540s），超时自动清理 |
| 挑战流 | 注册等待期间新建的 iLink 流（新 token） |
| 正式流（primary） | binding 当前指向的流，承载业务消息 |

**两凭据两校验**：网关只校验 auth_token（决定注册 vs 续期）；im_token
的变更不触发注册（网关不感知）。/bind 裁决的是「等待登记在册的
im_token 挑战」是否转正。

**角色分工**（真机验证确认）：**网关侧持有 iLink 监听流**（收消息、
发回复、按 binding 把编排请求路由给隧道对端）；**callback 侧无流**
（接收网关路由的编排请求、跑 agent）。单机模式两者同进程；分离部署
时连接同一网关的多个 callback 之间，谁持有凭据谁的网关侧流生效。

## 场景矩阵

### A. 首绑（网关侧无 binding）——已验证

| 项 | 行为 |
|----|------|
| 触发 | setup init 扫码 → 服务启动 → WS 连接网关，网关无该 owner 的 binding |
| 向导提示 | init 扫码成功后终端提示「下一步：服务启动后，在微信中给 bot 发送 /bind 完成绑定激活」——扫码路径一律提示（含实际走续期的场景，其答复有「无待完成绑定」恒反馈兜底）；选「保留」沿用凭据不提示；「重新扫码」选项注明旧凭据即刻作废不可恢复 |
| 等待登记 | 服务启动完成后约 1s 内（WS 重连触发注册那一刻），**9 分钟从此起算** |
| 用户发任意文本 | `⏳ 注册等待中：请给 bot 发送 /bind 完成注册（超时后可重新运行 setup.sh init）` |
| 用户发 /bind | `✓ 绑定验证完成`，binding 落盘、流转正 |
| 不发 /bind | 9 分钟超时清理（见「等待期事件行为」超时行） |

日志断言：`triggering rebind`/`Added pending connection`、
`[wechat-listen] started`、`inbound ... text='/bind'`、
`Authorization passed`、`Updated binding`。

### B. 同机重扫码（setup_init 完整流程）——已验证（纯单机不走挑战链）

| 项 | 行为 |
|----|------|
| 触发 | 服务所在机器重跑 setup.sh init、重新扫码（init 末尾固定 restart 服务） |
| 纯单机（本地 auth_token 与 binding 匹配） | **无等待、无指引、无需 /bind**：renew 续期，冷启动直接信任本地凭据文件（`wechat_token.json`）起正式流 |
| 混布（binding 曾被他端转正，本地 auth_token 落后） | 走 rebind 挑战链：挑战流（新 token）+ 等待登记，消息答注册指引，**需 /bind 转正**（与场景 A 表现相同） |
| 设计理由 | 能操作本机 setup 的人即机器 owner，本地凭据文件即信任源；/bind 防的是凭据泄露/他端抢注，不防 owner 本人 |

日志断言（纯单机）：`renewing`、`[wechat-listen] started`（token 指纹
变化）、**无** `triggering rebind`；（混布）：`triggering rebind` →
挑战链，与场景 A 断言相同。

### C. 他端挑战（同 owner、不同 token、服务不重启）——已验证

| 项 | 行为 |
|----|------|
| 触发 | 另一终端/目录持有该 owner 新扫的凭据连网关（auth_token 不匹配 → rebind） |
| 主动推送 | **无**（不同 token 不发任何通知；指引只在用户主动发消息到挑战流时作为回复出现） |
| 正主（旧正式流） | 不受注册影响——消息处理不等不拦。注意：重新扫码会使旧 session 被上游作废（`errcode -14`），旧流退避空转——此时 /bind 是唯一恢复路径 |
| 多流并存 | 挑战流与正式流并存至裁决（/bind 或超时） |
| 挑战流收到消息 | 回注册指引（同场景 A 文案） |
| 用户发 /bind | 转正：binding 顶替、隧道连接替换（旧连接收 replaced 通知）、旧流回收、`✓ 绑定验证完成`；此后业务消息走新流 |
| 不发 /bind | 9 分钟超时清理，binding 不动，正主继续 |

日志断言：`triggering rebind`、`Added pending connection`、
`inbound ... stream=challenge`、`Replacing old authenticated connection`、
`Updated binding`、`reclaimed`、转正后 `inbound ... stream=primary`。

### D. 同 token 抢注（凭据疑似泄露）——已验证

| 项 | 行为 |
|----|------|
| 触发 | 他人用 owner 的**相同** im_token 发起注册（凭据泄露） |
| 主动推送 | 正式流收 `⚠️ 检测到新终端正在使用相同凭据注册。如非你本人操作请忽略，不发送 /bind 它将在 9 分钟后自动失效。`（经 primary 流发出，不建新流） |
| owner 不理会 | 挑战 9 分钟超时失效；在位健康 → 抢注方客户端收 stop 终止重连（已验证分秒不差） |
| 他人发 /bind | 需冒充 owner 身份发消息（归属校验拦截非 owner 消息）——真主是唯一能完成 /bind 的人，抢注无法得逞 |
| 重复通知 | 防重发标志挂在单个 pending 上：抢注方**每次重连注册都会再触发一条 ⚠️**（60s 冷却限流）。产品裁决：合理——token 已泄露，正主重新扫码即终止 |

### E. owner_conflict（token 被他人占用）——已验证（单账号可测：改 token 文件 owner_id 模拟）

| 项 | 行为 |
|----|------|
| 触发 | token 全局唯一占用：B 账号注册时该 token 已被 A 占用 |
| 表现 | 注册失败，`bind_challenge_failed: token occupied by another owner. 凭据已被其他账号占用，如非你本人操作请重新扫码获取新凭据`；pending 立即清理不残留，重试方每轮秒拒 |

## 等待期事件行为

| 事件 | 用户可见 | 系统行为 |
|------|---------|---------|
| 闲聊/hi（挑战流） | 注册指引 | — |
| /bind，无在册等待 | `ℹ️ 当前没有待完成的注册绑定` | 消息即时消费，不留给后续等待 |
| /bind，消息时间不晚于登记（重放/时钟偏差） | `⏳ 注册等待尚在生效中，请稍后重新发送 /bind` | 宁拒勿纵；稍后重发即过 |
| /bind，他流裁决进行中 | 同「无在册等待」文案 | 恒反馈支持重试 |
| /bind，有效 | `✓ 绑定验证完成` | 转正链（同场景 C） |
| WS 断连 | — | 等待取消 + 挑战流回收；重连重新注册 |
| 9 分钟超时 | — | 按**在位健康**分流：owner 有健康在位 binding → 客户端收 stop 终止重连（防无限重试）；无在位/在位已死 → 1008 退避重连重试（注册体验优先） |

## 时序规则

1. **9 分钟从等待登记起算**（WS 重连触发注册那一刻），不是服务启动、
   不是扫码。
2. **指引前发的 /bind 不算数**：每条 /bind 到达时裁决一次、即时消费；
   指引（或收到等待的任何回复）是「等待已登记」的信号。
3. **新鲜度**：/bind 消息时间（上游服务端钟）必须**晚于**等待登记时间
   （本机墙钟）——挡换流后历史 /bind 重放。相等/缺失/非法时间戳一律
   拒绝。曾设 60s 两源时钟偏差边距，真机验证后裁决撤除（重放素材分钟
   级旧、纯比较足判；边距反把合法 /bind 的误拒窗口拉大 60s）。
4. **同一等待只裁决一次**：赢家认领后即摘除，后续 /bind 按「无在册
   等待」反馈。

## 重启与恢复（已验证）

- **凭据正本随注册方**：im_token 正本存在**扫码侧**的
  `wechat_token.json`（注册/续期时随 binding_params 上报）。转正凭据
  **不回写**网关侧本地凭据文件。
- **网关侧流恢复**：网关重启后约数秒内，注册方终端检测断线自动重连
  （auth_token 匹配 → renew）→ ack 链 `setup_gateway` 用上报凭据重建
  监听流——重启不失忆，不依赖本地凭据文件。
- **正本丢失场景**：注册方终端永久消失 = 凭据正本丢失 → 重新扫码。
  网关侧凭据文件与实际工作流不一致是常态（前者只在「本机自己扫码」
  时更新）。
- **换绑竞态窗口**：重新扫码后、/bind 前，旧终端（持匹配 auth_token）
  renew 可短暂接管隧道（renew 只校验 auth_token，不校验 token 死活）；
  新扫码方 /bind 后收敛顶替。窗口内消息走挑战流答指引，业务无损。

## 换绑后的会话连续性（产品裁决：不迁移）

会话路由按 `(owner, token_fp)` 流键隔离。换绑（转正新 token）后旧
会话不可达，首条消息收到 `⚠️ Session expired or not found, please
/new`。**裁决：换绑 = 新起点**——分离部署下 session store 本就在各
callback 本地，新 callback 天然不持有旧会话，不迁移是正确语义。

## 审批链的部署前提

MCP 权限审批的等待依赖 `CALLBACK_SERVER_URL` 可达。不可达（如端口
未对外开放的回环地址）时 MCP 数秒内 fallback deny——Agent 被放跑，
hook 的 socket 审批链成孤儿，用户决策到达时报「连接已断开，Agent
可能已继续执行其他操作」。部署 checklist：验证副本的
`CALLBACK_SERVER_URL` 若为公网地址，对应端口必须在安全组放行（或
改用 localhost）。

## 已知偏差（裁决不修 / 待修）

- 转正后的旧流回收日志文案 `challenge stream reclaimed` 实际回收的是
  「所有非新 primary 的流」（可能是旧正式流），文案语义与行为有偏差。
- **凭据过期终端的无效重试循环**（裁决不修）：本地凭据被新扫码作废
  的终端，其 ws_client 注册带死凭据 → 挑战流 -14 终态 → 1008 → 退避
  重连，~1 分钟一轮。影响仅日志噪音 + 同 owner 注册偶发撞 60s 冷却
  （一次延迟）。治理方案备查：abort 按死因分流，凭据被拒
  （credential_dead）时发 stop 终止重连而非 1008。
