# Design: 微信平台接入（add-wechat-platform）

## Context

平台抽象层经 platform-v1（Shell）/ v2（Python）/ v3 补全（im_token、免授权注册、
setup_gateway）三批建设，接口分四档：`@abstractmethod` 必备 / 默认 raise 条件必备 /
默认安全值可选 / `GroupCapable` 能力混入。微信是第一个「无静态密钥 + 免授权 + 无
卡片」的平台，恰好覆盖抽象层为微信预设的全部三条接口。

素材分支 `hfq/feat/wechat-v3`（单条 squash 提交 39c2321，基线 2026-07-20）已实现
iLink 协议客户端、扫码登录、message_id 路由、文本决策，但其 `WeChatAdapter` 按分支版
接口编写（`event_type`/`sender_id`/`action_type` 字段名、`send_text`/`reply_text`/
`extract_route_keys` 等方法），与主线 `IMEvent`（`kind`/`sender_open_id`）和生命周期
钩子（`initialize_runtime`/`gateway_routes`/`handle_inbound_event`）已分叉。
**策略：低耦合文件近乎直接平移，adapter 按主线契约重写，不复用分支的
`services/forward.py`（主线已有 `callback_client`/`gateway_client`）。**

## Goals / Non-Goals

- Goals：微信平台在**个人自建部署**下全功能可用（审批/续聊/AskUserQuestion/
  完成通知）；抽象层零改动或改动仅限「通用缺口」；AskUserQuestion 解析/回收
  成为平台无关公共能力
- Non-Goal（本 change 明确不交付）：公网共享网关的多租户安全——首绑无网关侧
  归属验证（D4），微信网关不应暴露在公网供多人共享
- Non-Goals：群聊能力（显式不支持）；飞书侧行为变化；中心网关；微信消息原地更新

## Decisions

### D1 AskUserQuestion：先抽象解析层，再做微信呈现

**决策**：questions → 带编号中立选项集的解析函数放 Shell 公共库（`src/lib/`
新增，飞书 `build_ask_question_card` 与微信文本渲染共用）；微信回答按下方输入
协议由 adapter 映射为选项 value、按现有 `q_{i}_select` / `q_{i}_custom` 约定填入
form_value。

**先按锚点类型分流，再解析文本**（关键：同一段文本在不同锚点下语义不同）：

- 命中 `permission` 锚点 → `y/n/a/s` 解析为决策；其余文本**不报错**，
  按普通消息路由到该 session 续聊（用户引用审批通知说「换一种方案再跑」
  是 prompt 而非格式错误）
- 命中 `ask_question` 锚点 → **只解析问卷答案，不解析审批关键词**；用户回
  `y` 表示选项/自定义答案而非 allow
- 未命中锚点 → 普通消息（续聊）

**微信问卷输入协议**（仅在 ask_question 锚点下生效）：

- 单题且非多选：裸数字（`2` = 该题第 2 个选项）
- 多题或多选：行式语法，每行 `题号: 值`——值为选项编号，多选逗号分隔
  （`3: 1,3`）
- custom 答案：用 `题号: =文本` 显式前缀（`2: =自定义内容` → `q_1_custom`）。
  必须用 `=` 而非「非编号即 custom」，否则纯数字 custom 答案（如答案就是
  「2」）无法与选项编号区分；单题时裸 `=文本` 同义
- 非法输入（题号越界、选项不存在、非多选题给多个编号、无 `=` 的非编号文本）：
  不提交决策，回执指出错误并重发格式指引
- **题目元数据链路（必备）**：`questions` 原始数据只在 callback 侧
  （Shell 渲染时持有、`RequestManager` 存 `questions_encoded`），分离部署下
  网关拿不到选项列表就无法做 编号→value 映射。因此 `/gw/wechat/send` 在
  渲染文本之外 SHALL 同时上送**中立题目数据**（每题的选项 value 列表、
  multiSelect 标志），网关按 request_id 持久化——存储契约：与消息锚点同在
  MessageSessionStore（key 为 `"{owner_id}:questions:{request_id}"`；value 为
  `{'created_at': <ts>, 'questions': <题目 JSON>}`——**必须含顶层 `created_at`**，
  该 store 的 `get`/`cleanup_expired` 以它判过期，裸题目列表会让这两条路径
  抛 AttributeError 而无法清理），过期窗口与锚点一致（7 天，同一清理路径），
  不引入新 store；store 需为题目数据提供独立读写接口
  （`save_questions`/`get_questions`，既有三参 `save` 签名不适用），随
  tasks 3.2a 一并扩展；字段名对齐主线既有词汇（`questions_encoded` /
  `questions_json`），不用 schema；
  答案解析时据此映射。questions 是已发给用户的通知内容，非机密，可过网关
- 部分作答：允许——未作答题不出现在 form_value；注意 callback 的
  `_extract_answers_from_form_value` 会**遍历全部 questions**，缺失键最终
  产出空串答案（`callback.py:409`），即 agent 收到 `question: ""` 而非
  该题被省略。与飞书表单未选时的行为一致，实现时以测试钉住

**理由**：`form_value` 的键名与值（option value）本就无平台色彩，平台差异仅在
「用户如何选中 value」（飞书表单组件 vs 微信数字）。映射发生在微信 adapter 内，
`callback.py:_extract_answers_from_form_value` 零改动，answer 语义单点维护。

**替代方案**：定义全新的中立 answer 协议（如 `answers: [{question, value}]`）——
要求同时改飞书卡片构建与 callback 处理，收益仅是键名更「中立」，不值得。

### D2 决策回收：IMEventKind 增加 COMMAND，统一走 /cb/decision

**决策**：`IMEventKind.COMMAND = 'command'`（文本指令事件：`text` 经平台解析为
`action_type` + `request_id`）。微信 adapter 的 `parse_event` 产出
`kind=COMMAND` 的 IMEvent（沿用主线字段：`action_value` 携带 action 与
request_id），`handlers/wechat/event.py` 转发到 `/cb/decision`——与飞书卡片回调
殊途同归，决策语义（allow/always/deny/interrupt/answer）单点定义。

**理由**：不复用 `CARD_ACTION`（微信无卡片，语义不符）；不新增独立事件总线
（决策终点的 `/cb/decision` 已平台无关）。

### D3 message_id 精确路由（复用 MessageSessionStore）

> **实测修正（2026-09-22）**：本节原为「时间戳路由」方案（±2 秒窗口 +
> 四层消歧链），其前提——「发送响应不返回 message_id、引用消息只带被引
> 消息的 create_time_ms」——来自早期调研的**推定**（调研原文自注「引用消息
> 字段文档未细述，需 spike 验证」而素材未验）。`spikes/ilink/probe_ref_fields.py`
> 实测推翻：`sendmessage` 响应返回 `message_id`，引用回复的
> `ref_msg.message_item.msg_id` 与出站值完全一致。原时间戳方案整体作废。

**决策**：微信路由与飞书完全同构，复用主线 `MessageSessionStore`
（备选「微信单独新建 message→request/type store」不取：同 key 同生命周期
同实体，拆分引入出站双写、路由双查与过期一致性维护；type 枚举
permission/ask_question/stop/user_prompt 是平台中立的通知属性，非微信私货）。
key 见下「owner 隔离」——出站发送成功后
`save("{owner_id}:{message_id}", ...)` 一次写入；入站引用回复取
`ref_msg.message_item.msg_id` 拼同 owner 前缀精确命中。

**锚点与类型**：`MessageSessionStore` 的 value 扩展两个可选字段
`request_id` / `type`（permission / ask_question / stop / user_prompt）——
审批关键词（`y/n/a/s`）与问卷答案的解析 SHALL 依据被引记录的 `type` 判定
（问卷锚点下的 `y` 不是审批动作，见 D1）；飞书侧不写这两个字段，零行为
变化。出站 message_id 为 int、入站 msg_id 为 str（同值），存储与查询统一
以 str 为 key。

**owner 隔离（key 前缀承载）**：实测仅证明同一 bot 内出站 id 与引用 id
一致，**未证明跨 bot 全局唯一**（样本呈 per-bot 连续序列特征）。按 per-bot
分配的保守假设，锚点 key SHALL 为 `"{owner_id}:{message_id}"`——store 的
key 是不透明字符串，前缀隔离零成本；即使实际全局唯一也无害。

**与主线语义的边界**：锚点过期 ≠ 权限请求有效（能否决策由决策端点判断）；
`save` 整条替换 value，微信的四个字段须一次写入，不回写同 key。

**分片层级（保留原决策）**：分片 SHALL 上移到 `handlers/wechat/send.py`，
客户端保持「一次调用发一条」。每片响应各有 message_id，逐片 `save` 到同一
session/request_id（多 key 同 value，天然支持）——引用任一片都可路由。

**无匹配**：`get` 未命中（消息过期/跨网关/非本系统消息）→ 用户收到明确
提示文本（不静默丢弃）。不存在 ambiguous 态（精确匹配无歧义）。

**锚点建立的失败契约（D5b 补充）**：发送响应成功但不含 `message_id`、或
锚点 `save` 落盘失败——视为**发送失败**，Hook 回退终端。已发出的通知成为
残留（回退无法撤回投递）：用户引用它会因未命中收到回执提示、不落默认
会话兜底（D5c 分流）。

**分片早到窗口（已知限制）**：Hook 在全部发送完成后才注册请求（既有
时序），分片首片已可被引用而请求未注册——早到的决策收到过期提示。该
窗口飞书本就存在（毫秒级），微信分片放大到秒级，不为此引入缓存，用户
重试即可。

### D4 免授权与凭据链：直接启用 v3 已落地的三条接口

- `needs_authorization()=False`：注册走 `_complete_registration` 直发，
  无授权卡片
- `get_im_token()`：从 `WeChatTokenStore` 返回 bot_token，随 binding_params 上送，
  网关落盘（卡片脱敏路径不涉及——免授权无卡片）
- `get_auth_secret()`：返回 `binding_params['im_token']`（HMAC 密钥即 bot_token）
- `setup_gateway(owner_id)`：从 BindingStore 读 im_token 建 `IlinkClient`、启动
  Long-Poll（单个 owner 的建连入口；**启动时的批量恢复由
  `initialize_runtime` 遍历 binding 逐个调用本方法完成**，见 D4b）。
  **幂等语义按凭据指纹判定，而非「有运行态就跳过」**：比较
  运行中客户端的 im_token 指纹与 binding 当前值，相同才跳过；不同则停止旧
  Long-Poll 线程、原子替换该 owner 的客户端与线程。否则「删 token 重扫 →
  callback 凭旧 auth_token 合法续期 → binding 更新新 im_token」之后，
  Long-Poll 仍在用旧 token，必须手工重启网关才生效

**owner 归属验证的安全边界（诚实声明）**：扫码登录返回的 `ilink_user_id` 与
`bot_token` 配套，仅证明**安装时刻**两者匹配，不能阻止客户端此后冒用他人
owner_id + 自己的 token 注册。飞书模式下此威胁由授权卡片的人工确认门挡住
（owner 本人在飞书点「允许」才落盘）；微信模式无卡片，威胁真实存在——攻击者
可覆盖他人 binding、接收其权限请求内容并代答决策。

注意攻击者用的正是**受害者的 owner_id**，因此「限制 owner 数量」不构成身份
认证，挡不住这条路径；真正要挡的是「未持有既有凭据的请求替换已有 binding」。
缓解措施：

1. 实现时探查 iLink 是否提供 bot_token → canonical user 的反查端点
   （如 whoami/me），有则以网关侧反查比对作为注册前置（HTTP/WS 首绑与换绑
   均覆盖）——这是唯一能同时解决首绑与换绑的方案
2. 无反查端点时，免授权平台的注册 SHALL 按下列规则收紧（**换绑门**）：
   - 已存在 binding 的 owner，续期必须凭现有 `auth_token`（请求携带且与
     binding 一致）；WS 侧已是此范式（`ws_handler.py:245-255` 比对
     `msg.auth_token`），HTTP 注册需补 `auth_token` 入参并同样比对
   - 不携带有效 `auth_token` 的请求 SHALL NOT 替换已有 binding 的
     `im_token` / `callback_url`——直接拒绝，不降级为「换绑」
   - `same_terminal` 判定 SHALL NOT 仅依赖 `callback_url` 相等
     （`register.py:298` 现状）——该值由请求方声明，免授权路径下等同无门
   - token 失效、设备迁移等正当换绑，由管理员显式删除 binding 后重新注册
     （首绑仍无网关侧验证，其风险由部署边界承担：网关暴露面上首绑先到先得）
3. 部署边界（对首绑残留风险的承载方式，**不是认证机制**）：无反查端点时，
   首次注册在网关侧无从验证，公开网关上「先到先得」的冒用路径真实存在。
   本 change **不引入**预共享密钥等新认证机制（个人部署下配置负担与收益
   不成比例），而是相应下调交付目标：微信平台定位为**个人自建部署可用**，
   README 与 spec 明示「不建议将微信网关暴露在公网供多人共享」；需要公网
   多租户的用户应叠加可信网络限制或等待反查端点落地

在 1 落地前，ROADMAP 的「归属验证」release blocker 保持未处理状态——2 只
保护换绑、3 只是部署约束，都不构成首绑认证。

### D4e 注册链路的既有一致性缺陷：拆为独立前置 change

两条注册路径都存在 token 分裂风险：HTTP 先 notify callback 存新 token
（`register.py:192`）再写 binding（`register.py:359`）；WS 客户端收到
`auth_ok` 即 `token_store.save()`（`ws_tunnel_client.py:317`）才发 ACK。
upsert 失败后 callback 持 T2、网关留 T1，而携带 T2 的下次注册会被换绑门判为
无效——换绑门放大了这个既有缺陷的后果。同源问题还有 ROADMAP 记录的「WS
auth_ok_ack 落盘失败仍 promote / pending 三次独立写入」。

**这些是飞书与微信共用的注册核心链路，与「新增一个平台」正交，风险面也远
大于微信接入本身。因此拆为独立的前置 change**（prepare → commit 状态机 +
WS 强一致，一并覆盖 HTTP/WS），本 change 不实施、只声明依赖：

- 前置 change 落地后再启用微信免授权注册（`needs_authorization=False`）
- 本 change 的换绑门（D4-2）仍在本批实施——它只读 binding 比对 token，
  不改注册时序；但换绑门校验 SHALL 同时接受「binding 当前 token」与「最近
  一次未确认签发的 token」，为前置 change 的 pending 语义预留兼容
- ROADMAP 的 WS 强一致 blocker 由前置 change 关闭

### D4b 多 owner 运行时模型

微信平台每个 owner 一个独立 bot（各持自己的 bot_token），网关侧运行态 SHALL
按 owner 隔离，**范围覆盖全部 per-owner 状态**：`{owner_id: IlinkClient +
Long-Poll 线程}` 映射、cursor、context_token 缓存、**消息路由索引（见 D3，复用 MessageSessionStore）**、
**消息去重缓存**（素材分支的扁平 `{user_id: token}` / 无 owner 维度的索引会被
第二个 owner 覆盖串号，索引串号更会造成跨用户路由）；发送、shutdown、重启
恢复均按 owner 路由。

**解绑停连（必备）**：解绑是运行时入口（`handle_register_unbind` /
`handle_ws_register_unbind` → `BindingStore.delete`），删除 binding 后旧
token 的 Long-Poll 若继续运行，旧凭据仍在收发消息。因此 `IMAdapter` 增加
`teardown_gateway(owner_id)`（可选档，默认 no-op，与 `setup_gateway` 对称）：
网关解绑路径调用，停止该 owner 的客户端、poll 线程并清理运行态（索引/缓存按
既有过期策略自然清理）；`setup_gateway` 的凭据指纹替换（D4）内部复用同一
teardown 逻辑。不采用「单 owner + 第二个注册拒绝」——模型正确与单例实现成本
相当，且与飞书网关的多 binding 语义一致（D4 的部署边界属安全约束，由注册侧
把关而非运行时结构限制）。

### D4c IMEvent 承载路由结果的契约

`parse_event` 的路由匹配会产出 `session_id` / `project_dir` /
`match_status`，但主线 `IMEvent` 没有这些字段，而 `models.py` 的设计约束明确
禁止「从 raw 重新提取路由键」与「写入 raw 传递处理状态」。因此 SHALL 显式
扩展中立模型，而非绕道 raw：

- `IMEvent` 增加路由结果字段：`session_id`、`project_dir`、`request_id`、
  `match_status`（`ok` / `none`，未做匹配的平台留空串）、
  `owner_id`（多 owner 网关下事件的归属 owner）
- `owner_id` 的填充来源 SHALL 是**轮询客户端的归属**（消息从哪个 owner 的
  Long-Poll 到来），而非报文里的 sender 声明——隔离若依赖报文自述，伪造
  即可穿越；`parse_event(raw)` 签名不含 owner，由 adapter 内部的 per-owner
  消息循环在解析时注入
- **与 sender 授权是互补的两道校验，缺一不可**：轮询归属决定「用哪个 owner
  的运行态」（防跨 owner 串号），入站消息的 `from_user_id` 还 SHALL 校验为
  该 binding 的 owner（素材 `event.py:25` 的 `_get_binding(sender_id)` 即此
  语义，查不到 binding 即丢弃）。bot 可能收到非 owner 的 peer 消息
  （context_token 按 peer 缓存即为此），未经校验会让第三方续聊甚至提交
  审批决策
- 字段语义写入 `models.py` docstring：由 adapter 在 `parse_event` 内填充，
  业务层只读；飞书不做路由匹配，这些字段保持默认空值（零行为变化——
  本 change 对飞书侧唯一的声明行为变更是 4.4 发送失败检查，见 tasks）
- 替代方案「把匹配移出 parse_event（业务层再查索引）」不取：匹配依赖平台
  特有的 `ref_msg.message_item.msg_id` 解析，移出去等于把平台报文结构泄进
  业务层，与 v2 抽象方向相悖

### D4d 换绑拒绝的反馈通道

`/gw/register` 现在把注册逻辑丢进后台线程后立即返回 `success: True`
（`register.py:135`），`AutoRegister` 收到即记「Registration accepted」
（`auto_register.py:191`）。换绑门在后台拒绝时，合法客户端也只看到成功、
无从知道为何没续上。因此换绑门 SHALL 做**同步预检**：

- `handle_register` 在派发后台任务**之前**同步完成「binding 存在性 +
  auth_token 比对」，不通过直接返回 `success: False` 与明确 error（如
  `auth_token_mismatch`），HTTP 状态与既有失败路径一致
- 预检只读 BindingStore、不做网络 IO，不会把注册接口拖成慢请求（异步化的
  初衷是 notify/授权卡片等出网调用，那些仍留在后台）
- `AutoRegister` 据此把失败透出为 error 日志与重试判定输入

### D5 context_token 与回复配额：照搬素材方案 + 显式记录限制

context_token 缓存于 `WeChatLongPollStore`（收消息时更新，发送时携带，键含
owner 维度见 D4b）；配额（`ret=-2`，每收到 1 条用户消息约可回复 10 条）
**不预估、不截断、不重试**——发送失败记 error 日志，超出部分丢弃；不尝试发
「降级提示」（配额耗尽的定义即发不出，该提示同样会失败），用户下次发消息后
配额自然恢复。spec 与 README 明示该约束。诚实暴露平台约束优于猜测性合并。

### D5b 发送失败必须让 Hook 回退终端

微信首次会话未激活（无 context_token）或配额耗尽时发送会失败，而
`permission.sh:448` 的 `send_permission_notification` **不检查返回值**（同文件
AskUserQuestion 分支用了 `if ! send_ask_question_notification`），随后直接进
Socket 阻塞等决策——用户没收到任何通知，Hook 干等到超时。两条防线：

1. **预检（仅单机部署）**：`_wechat_channel_ready` 运行在 callback/Shell 侧，
   而 context_token 存在网关的 `WeChatLongPollStore`——**分离部署下本地查不到**。
   因此预检只在单机部署（网关与 callback 同进程）生效；分离部署不新增
   readiness 端点（多一次往返换不到确定性，token 可能在预检与发送之间失效），
   直接依赖第 2 条的发送返回值
2. **发送返回值**：`_wechat_send_permission_notification` SHALL 在发送失败时
   返回非 0，`permission.sh` 的调用点据此回退终端（与 AskUserQuestion 分支
   的既有写法对齐）——预检存在竞态（预检通过后 token 恰好过期），返回值是
   兜底

飞书侧 `_feishu_channel_ready` 语义不变（配置检查），本改动只加微信实现与
调用点的返回值检查；调用点改动对飞书是「失败时回退终端」，属修复既有缺陷
（当前飞书发送失败也会空等），需在飞书路径回归验证。

### D5c 续聊优先级：引用未命中与无引用是两条路径

「存在唯一活跃 session 时兜底续聊」需要明确的查询规则，否则实现无从落地。
**有引用与无引用先分流**（引用未命中时静默落入默认会话，会把用户对着
残留审批通知回的 `y` 当成续聊 prompt 发给 agent——意图错位）：

- **有引用**（报文带 `ref_msg`）：
  1. 锚点命中 → 该 session（含 permission 锚点下的非关键词文本，D1）
  2. 锚点未命中（残留通知/过期/非本系统消息）→ 回执提示「请引用系统的
     通知消息，或直接发送文字继续会话」，**不落入默认会话兜底**
- **无引用**（直接发文本）：
  1. binding 的默认聊天会话（`default_chat_dir` / 对应的
     `default_chat_session_id`，素材实现即此路径）
  2. 皆无 → 回执提示「请引用要继续的消息后回复」

不引入「扫描全部活跃 session 取唯一」的规则——活跃判定（时限、并发会话）
没有现成定义，猜错的代价是把指令发到错误的项目。

### D6 群聊：不混入 GroupCapable，session_mode 降级

`WeChatAdapter` 仅继承 `IMAdapter`；`do_ensure_chat` 检测到非 GroupCapable 时把
group session 降级为单聊（素材分支已验证该路径）。微信事件 `chat_type='p2p'`、
`chat_id` 复用 owner_id 语义。

### D7 配置泛化：GATEWAY_URL 去平台前缀

`FEISHU_GATEWAY_URL`/`FEISHU_GATEWAY_MODE` → `GATEWAY_URL`/`GATEWAY_MODE`
（旧名向后兼容读取）。**`IS_CALLBACK_BACKEND` 判据保持「用户是否显式配置了
远端网关」（现状 `_GATEWAY_URL_RAW`，`config.py:371`），SHALL NOT 改为
`bool(GATEWAY_URL)`**——单机模式下 `GATEWAY_URL` 会被自动填为本地
`CALLBACK_SERVER_URL`（`config.py:348`），用派生值判断会把所有单机部署误判
为分离 Callback，直接违反「飞书侧行为零变化」。本 change 只做键名泛化，
不动部署角色判定逻辑。Shell 侧 OWNER_ID 读取经 `im_get_owner_id` 分发
（v1 已建）。

### 设计演进（实现期裁决，2026-10）

实现过程中 D4 系列经多轮演进，最终形态与初版决策的差异（完整设计见
[docs/design_token_listener_unification.md](../../../docs/design_token_listener_unification.md)）：

- **免授权直通注册 → /bind 挑战注册**：D4-2 的换绑门（auth_token 比对）
  承接为「renewal 免发」判定；首绑与换绑一律凭 `/bind` 消息裁决凭据归属
  （归属校验天然由消息流承载），与飞书卡片授权共用同一注册骨架
  （`start_ws_authorization` 挂点统一，needs_authorization 二分退役）
- **D4e 前置 change（token 状态机 + WS 强一致）未独立立项**：一致性修复
  随主链落地——`claim_ws_winner` 原子认领 + `promote_pending` 锁内强一致
  + 撤销墓碑（迟到 ack 拒绝落盘）
- **单流轮询 → 多流容器**：D4b 的 per-owner 状态模型演进为
  `wechat_listener_registry` 多流容器（每 (owner, token) 一条流，角色由
  primary 指纹推导，token 全局唯一占用）
- **新鲜度边距撤除**：D4 系列的 60s 两源时钟偏差边距在真机验证后裁决
  撤除（重放素材分钟级旧、纯时间比较足判；边距反拉大合法 /bind 的
  误拒窗口）
- 产品行为基准（场景矩阵/时序规则）另见
  [docs/wechat_registration_behavior.md](../../../docs/wechat_registration_behavior.md)

## Risks / Trade-offs

- 免授权注册的 owner 冒用（见 D4 安全边界）→ 探查反查端点 / 单 owner 部署
  边界 + 首注册信任；release blocker 保持未处理直到验证落地
- 引用的消息不属于本系统/已过期 → get 未命中，明确提示用户
  引导用户直接续聊
- 回复配额耗尽导致通知丢弃 → error 日志（不重试不降级提示）；README 记录；
  用户下次发消息即恢复
- bot_token 长期有效、无过期机制，泄露即长期冒用 → token 文件权限 0600、日志
  脱敏（复用 `_sanitize` 链）、失效只能删文件重扫（记 README）
- 素材分支未实现的 AskUserQuestion 数字回收需新写 → 设计已定（D1），量级可控

## Migration Plan

1. 合入顺序：platform-v3 分支（含 A1/A2/A3）先行合 main，本 change 基于其后
2. 既有飞书用户零感知：`IM_PLATFORM` 默认 feishu，全部新代码处于未激活分支
3. 回滚：删 `IM_PLATFORM=wechat` 配置即回到飞书行为，无需代码回滚

## Open Questions

- ~~Q1~~（已定）：「正在输入」提示定为**可选行为**——单机部署实现，分离部署
  首版跳过（`/gw/wechat/typing` 端点不实现，`cb_add_typing` 直接返回）。
  spec 相应用「宜/可」而非 SHALL 表述，避免规范与 tasks 冲突。
- Q2: `WECHAT_ILINK_BASE_URL` vs `WECHAT_BASE_URL` 键名（素材分支 setup 与 config
  两处不一致）→ 统一为 `WECHAT_BASE_URL`，本 change 顺带修正。
