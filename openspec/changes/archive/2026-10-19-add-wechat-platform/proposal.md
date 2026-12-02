# Change: 接入微信平台（iLink 协议，第二个 IM 平台）

## Why

系统当前仅支持飞书。微信作为国内主力 IM，是平台抽象层（platform-v1/v2 及 v3 分支的
im_token / 免授权注册 / setup_gateway 补全）设计时的参考消费者——抽象层承诺「新增
平台：实现 adapter + 工厂注册一行，业务层零改动」，现在兑现这个承诺：以微信为第二
平台验证抽象层，同时把 AskUserQuestion 的解析/回收沉淀为平台无关的公共能力。

素材：`hfq/feat/wechat-v3` 分支已有 iLink 协议客户端、扫码登录、消息路由、文本
决策等实现（基线较旧，按当前抽象层契约重写适配，不直接合并）。

## What Changes

- **新增 `wechat-platform` 能力**：微信 iLink Bot 接入（HTTP Long-Poll 收发、扫码
  登录换 bot_token、context_token 二级凭据、回复配额约束）
- **权限审批的微信形态**：无卡片按钮，文本通知 + 引用回复 `y/n/a/s` 触发决策，
  复用既有 `/cb/decision` 端点（零改动）
- **消息路由锚点**：iLink sendmessage 响应返回 message_id、引用回复带回
  一致的 msg_id（2026-09-22 实测，推翻早期调研「无 id」的推定）——复用主线
  MessageSessionStore 精确匹配（与飞书同构），value 扩展 request_id/type
  字段供关键词语义判定；路由结果经 IMEvent 显式字段承载（D4c）
- **AskUserQuestion 平台无关化（先于微信实施）**：questions → 带编号中立选项集的
  解析抽为公共层，飞书表单与微信数字文本共用；微信回答（数字选项 / `=` 前缀的
  custom 文本）映射回 `q_{i}_select`、`q_{i}_custom` 后完全复用现有 answer 处理，
  且审批关键词仅在 permission 锚点下解析（问卷锚点下 `y` 是答案不是 allow）
- **免授权注册路径启用**：微信 `needs_authorization()=False`，走 v3 分支已落地
  的直发注册；`setup_gateway` 用注册送来的 im_token 建 iLink 客户端。
  换绑受 auth_token 凭据门保护（同步预检、拒绝即时返回）；首绑风险与交付
  边界见 design D4；**注册链路的既有一致性缺陷（token 分裂 / WS 落盘失败
  仍 promote）拆为独立前置 change 先行修复**（design D4e），合入后才启用
  微信免授权注册
- **多 owner 运行时模型**：客户端、Long-Poll 线程、cursor、context_token 缓存、
  去重缓存按 owner 隔离（design D4b）
- **群聊显式不支持**：微信 adapter 不混入 `GroupCapable`，`session_mode=group` 配置
  下自动降级单聊
- **配置与安装泛化**：`GATEWAY_URL`/`GATEWAY_MODE` 去飞书前缀（旧名向后兼容）、
  `setup.sh init` 平台选择 + 扫码登录向导

## Impact

- Affected specs:
  - 新增 `im-platform-adapter`（首次为平台抽象层建立 spec：接口分档、IMEvent 中立
    模型、决策语义、群聊能力混入）
  - 新增 `wechat-platform`（微信平台行为与已知约束）
  - `gateway-auth`（免授权注册路径——代码已在 platform-v3 分支落地，spec 随本
    change 归档）
  - `permission-notify`（微信文本审批通知与引用回复决策）
  - `session-continue`（微信消息续聊的 message_id 路由）
  - `project-structure`（微信相关目录与文件）
- Affected code:
  - 新增 `src/server/platforms/wechat_adapter.py`、`wechat_ilink_client.py`、
    `wechat_login.py`、`src/server/stores/{wechat_long_poll_store,
    wechat_token_store}.py`、`src/templates/wechat/*.txt`、`src/lib/wechat.sh`
  - 修改 `src/server/platforms/models.py`（IMEventKind 增加 COMMAND）、
    `src/server/handlers/http_handler.py`（微信网关端点接入 `gateway_routes`）、
    `src/server/main.py`（角色判断泛化）、`setup_init.py`（平台选择向导）、
    `config.py`（GATEWAY_URL 泛化 + WECHAT_* 配置）
  - AskUserQuestion 公共解析层：`src/lib/` 新增平台无关解析函数，
    `feishu.sh`/`wechat.sh` 共用
- 非目标（明确不做）：群聊能力、飞书侧行为变化、多租户中心网关（见
  `add-multi-app-gateway`，DEFERRED）、微信侧原地更新消息（iLink 不支持）

## 关键已知约束（来自素材分支实测）

1. **context_token**：每次回复必须携带用户最近一次消息下发的 context_token，
  无则发送失败——用户需先发消息激活会话
2. **回复配额**：每收到 1 条用户消息约可回复 10 条（`ret=-2`，响应体无 errmsg），
  Agent 长输出分片可能耗尽配额，超出部分发送失败并记 error 日志（不预估、
  不截断、不重试），用户下次发消息后恢复
3. **协议能力依赖（实测前提）**：message_id 路由依赖 2026-09-22 实测行为
  （sendmessage 响应返回 id、ref_msg 回带一致 msg_id），腾讯变更协议时需
  重验——spikes/ilink/probe_ref_fields.py 留作协议回归工具
4. **免授权的 owner 冒用风险**：token 与 owner_id 的配套性只在安装时刻成立，
  注册侧无网关可独立执行的归属验证（除非 iLink 提供反查端点，实现时探查）。
  换绑受 auth_token 凭据门保护，但**首次注册仍是先到先得**——本 change 不引入
  新认证机制，相应把交付目标限定为「个人自建部署可用」，不建议把微信网关
  暴露在公网供多人共享（见 design D4）
