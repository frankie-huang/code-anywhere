## 1. AskUserQuestion 解析层平台无关化（先抽象，飞书侧行为零变化）

- [x] 1.1 抽取 questions → 带编号中立选项集的公共解析函数（Shell 公共库，
  从 `feishu.sh:build_ask_question_card` 内嵌 Python 中提炼，保留飞书现有输出）
- [x] 1.2 `feishu.sh` 改用公共解析函数，验证飞书卡片渲染与现状逐字节一致
- [x] 1.3 单测/对拍脚本钉住解析输出（多题、单选+custom、option value 含特殊字符）

## 2. 低耦合素材平移

- [x] 2.1 平移 `wechat_ilink_client.py`（get_updates/send_message/send_typing、
  去重缓存按 owner 隔离、ref 结构解析；HTTP 超时分流 40s/10s / long-poll 35s /
  退避策略）；**分片逻辑上移到 handler**（D3）——客户端保持「一次调用发一条」，
  否则外层拿不到每片的发送结果、无法逐片落锚点
- [x] 2.2 平移 `wechat_login.py`（扫码登录状态机：qrcode → 轮询 → bot_token）
- [x] 2.3 平移双 store（`wechat_long_poll_store` / `wechat_token_store`，
  统一继承主线 `JsonStore`；token 文件权限 0600）✅ 已提交；~~时间戳索引~~
  （原计划，2026-09-22 实测 message_id 可用后作废，路由改用主线
  MessageSessionStore，见 3.2a）
- [x] 2.4 平移 `src/templates/wechat/*.txt` 六个文本模板
- [x] 2.5 平移 `src/lib/wechat.sh` 骨架并接入 `im.sh` 分发（case 加 wechat 分支，
  实现 `_wechat_channel_ready`（**单机部署下含 context_token 预检**；分离
  部署 token 在网关侧、本地查不到，依赖发送返回值，D5b）/
  `_wechat_send_user_prompt` /
  `_wechat_send_permission_notification` / `_wechat_send_ask_question` /
  `_wechat_send_stop_notification`）；ask_question 发送时**随请求上送中立
  题目数据**（选项 value 列表 + multiSelect，D1——分离部署下网关据此做
  编号→value 映射，否则只有渲染文本）

## 3. WeChatAdapter 按主线契约实现

- [x] 3.1 `platforms/wechat_adapter.py`：实现 `platform_name`/`get_owner_id`/
  `cb_reply_text`/`cb_reply_markdown`/`get_auth_secret`（im_token 作 HMAC 密钥）
- [x] 3.2 `models.py`：`IMEventKind` 增加 `COMMAND`；**增加路由结果字段**
  `session_id`/`project_dir`/`request_id`/`match_status`/`owner_id`
  （D4c，由 adapter 填充、业务层只读，禁止借 raw 传递；owner_id 取轮询客户端
  归属而非报文声明）；docstring 补两者说明
- [x] 3.2a `MessageSessionStore` 扩展（D3）：value 增加可选字段
  `request_id` / `type`（微信写入，飞书不写——零行为变化），出站发送成功后
  以 `"{owner_id}:{message_id}"` 为 key 落锚点（实测未证明 id 跨 bot 唯一，
  前缀保守隔离）；分片逐片落（各片同 session/request_id，一次写入不回写）；
  另为问卷题目提供独立读写接口 `save_questions`/`get_questions`
  （key `"{owner_id}:questions:{request_id}"`，value 含顶层 created_at）
- [x] 3.3 `parse_event`：iLink 消息 → IMEvent（MESSAGE / COMMAND），message_id
  精确路由（ref_msg.message_item.msg_id 查 MessageSessionStore；ok/none 两态
  填入 match_status，按记录 type 判定关键词语义）；**审批关键词仅在
  permission 锚点下解析**，
  ask_question 锚点下同样文本按问卷答案处理（D1）
- [x] 3.4 生命周期：`initialize_runtime`（单机模式建客户端+启动 Long-Poll；
  **非 callback-only 角色下遍历 `BindingStore.get_all()` 的微信 binding 逐
  owner 恢复连接**——纯网关无 owner_id 时现状只打日志不建连，
  `main.py:574`）/ `shutdown_runtime` / `cleanup_expired_data`（7 天索引清理）
- [x] 3.5 `gateway_routes`：`/gw/wechat/send`（owner 鉴权、分片编排、逐片记
  message_id 锚点——各片 id 均映射同一 session/request_id 到
  MessageSessionStore；接收并按 request_id 持久化题目数据）与事件入口；
  `setup_gateway`
  （读 BindingStore im_token 建客户端；**幂等按凭据指纹判定**——指纹不同则停
  旧线程、原子替换客户端，否则重扫 token 后 Long-Poll 仍用旧凭据，见 D4）
- [x] 3.6 `needs_authorization()=False` / `get_im_token()`（WeChatTokenStore）/
  > 落地注记：needs_authorization 二分后随挂点统一（7efc9ae）退役——免授权语义由 /bind 挑战注册承接（v9），免登录直通不再存在
  `default_binding_params`；工厂 `get_im_adapter` 注册 wechat
- [x] 3.7 多 owner 运行时模型（D4b）：`{owner_id: client + poll 线程}`，
  **全部 per-owner 状态加 owner 维度**——cursor、context_token、去重缓存
  （收更新、发携带、缺失时明确失败日志；重启恢复与 shutdown 按
  owner 遍历）
- [x] 3.8 `teardown_gateway(owner_id)`（IMAdapter 可选档，默认 no-op，与
  setup_gateway 对称）：解绑路径（`handle_register_unbind` /
  `handle_ws_register_unbind` → `BindingStore.delete`）调用后停止该 owner
  客户端与 poll 线程；setup 的凭据指纹替换复用同一拆除逻辑
- [x] 3.9 探查 iLink 归属验证能力：是否存在 bot_token → canonical user 反查
  端点；有则实现网关侧注册前比对（HTTP/WS 首绑与换绑均覆盖），结论写入 README
- [x] 3.10 免授权换绑门（无反查端点时的必备防线，D4-2）——两端必须同批落地：
  > 落地注记：换绑门（21e1658）落地后由挑战门（846c346）承接并强化——换绑一律凭 /bind 验证归属，auth_token 仅识别 renewal 免发
  - 发送端：`auto_register.py:170` 的 `request_data` 补 `auth_token`（从
    callback 侧 `AuthTokenStore` 读已有 token，无则不带表示首绑）。**遗漏此项
    会让 HTTP 分离部署的 callback 重启后被自己的换绑门拒绝**
  - 网关端：HTTP 注册比对 `auth_token` 与 binding（WS 侧已有范式
    `ws_handler.py:245-255`）；`same_terminal` 判定不再仅凭 `callback_url`
    相等（`register.py:298`）；无有效 auth_token 的请求拒绝替换已有 binding
    的 im_token/callback_url
  - 校验放在**同步路径**（`register.py:135` 派发后台线程之前），拒绝以失败
    响应返回，避免客户端只看到「已受理」而不知为何没续上（D4d）
  - 最终写入复检 binding 未被并发改动（并发请求仅一个生效）；当前 token
    分裂属既有一致性缺陷，由前置 change 修复（D4e），本 change 不改注册时序

## 4. 决策与续聊链路

- [x] 4.1 `handlers/wechat/event.py`：**入站先校验 `from_user_id` 属于该
  binding 的 owner**（素材 `event.py:25` 已是此语义，查不到 binding 即丢弃；
  与 owner_id 取轮询归属互补，防第三方 peer 越权）；COMMAND → `/cb/decision`
  转发（复用 `callback_client`，不用素材版 forward.py）+ 决策回执文本
  （含 expired）
- [x] 4.2 MESSAGE 续聊（D5c 分流）：**有引用**——锚点命中即路由、未命中
  回执提示不落默认会话；**无引用**——binding 默认聊天会话
  （`default_chat_dir`/`default_chat_session_id`）、无则提示引用；不扫描
  全部会话猜测；各失败态的用户提示文案
- [x] 4.3 allow/always 决策后「正在输入」提示（可选行为：单机部署实现，
  分离部署首版不实现 `/gw/wechat/typing`，`cb_add_typing` 直接返回）
- [x] 4.4 发送失败让 Hook 回退终端（D5b）：微信发送函数失败返回非 0，
  > 落地注记：实现在「发送失败回退终端」批（工作区），随该批提交
  `permission.sh:448` 的 `send_permission_notification` 调用点检查返回值
  （对齐同文件 AskUserQuestion 分支写法）——当前不检查会导致用户没收到
  通知、Hook 却阻塞到超时；**飞书路径同样受益，需回归验证**

## 5. AskUserQuestion 微信呈现与回收

- [x] 5.1 `_wechat_send_ask_question`：公共解析层渲染带编号选项文本
- [x] 5.2 COMMAND 扩展（D1 输入协议）：单题裸数字；多题行式 `题号: 值`
  （逗号多选）；custom 用 `题号: =文本` 显式前缀（避免纯数字 custom 与选项
  编号歧义）；非法输入回执报错 + 重发格式指引；`action=answer` 走
  `/cb/decision`（callback 侧零改动）
- [x] 5.3 端到端验证：多题、单选、多选、custom（含纯数字 custom 答案）、
  部分作答（与飞书表单缺省行为对齐）、非法编号/重复题号/特殊字符、
  问卷锚点下回 `y` 不被当作审批 allow

## 6. 注册与安装

- [x] 6.1 `setup_init.py`：平台选择向导 + wechat 扫码登录（展示二维码 URL、
  写 `WECHAT_OWNER_ID` 与 token 文件；键名统一 `WECHAT_BASE_URL`）
- [x] 6.2 `config.py`：`GATEWAY_URL`/`GATEWAY_MODE` 泛化（旧名兼容）、
  `IM_PLATFORM`/`WECHAT_*` 配置项。**`IS_CALLBACK_BACKEND` 判据不动**——
  保持 `_GATEWAY_URL_RAW`（用户是否显式配置远端网关，`config.py:371`）；
  单机模式会把本地 URL 填进 `GATEWAY_URL`（`config.py:348`），改用派生值
  会把单机误判为分离部署（D7）
- [x] 6.3 免授权注册全链验证（HTTP + WS 两条路径）、**纯网关角色重启后
  > 落地注记：D4e 前置未独立成 change——一致性修复随 B1/B 批落地（claim_ws_winner 原子认领 + promote 强一致），ca561bc 完成凭据内存流转（token 状态机半边）；免授权直通注册由 /bind 挑战注册替代（v9），全链已真机验证
  遍历 binding 恢复 Long-Poll**；启用前置：注册一致性前置 change 已合入
  （D4e，token 状态机 + WS 强一致）

## 7. 测试与文档

- [x] 7.1 单测：parse_event 路由（msg_id 精确命中 / 未命中提示 / 按 type
  判定关键词语义）、输入协议→
  form_value 映射（含非法各态与纯数字 custom、题目数据缺失时的降级）、
  MessageSessionStore 扩展字段的读写、context_token 缓存（含 owner 隔离）、分片逐片锚点、
  无 message_id 响应/锚点落盘失败时 Hook 回退终端、分片早到决策收到过期提示（不静默）、
  **引用未命中不落默认会话兜底（含残留通知 + 已配置默认会话的组合）与
  无引用才兜底的分流**
  且引用任一片可路由（含分片耗时 >2 秒）、连续密集发送、setup_gateway
  凭据指纹变化时替换客户端、
  **解绑后旧客户端不再收发**、**未激活会话触发权限请求时 Hook 立即回退终端**
- [x] 7.2 安全用例：无 auth_token 的同 owner 换绑被拒、伪造 callback_url
  不构成同终端、携带正确 auth_token 的续期正常、**非 owner peer 的消息被
  丢弃**（不路由决策也不续聊）
- [x] 7.3 回归用例（换绑门不误伤合法路径）：HTTP 分离部署 callback 重启 →
  自动携带 AuthTokenStore 旧 token → 续期成功（端到端）；飞书 HTTP 注册
  在换绑门下行为不变
- [x] 7.4 集成：E2E 审批 golden path 的微信等价用例（mock iLink）
  > 落地注记：tests/e2e/（gitignored，随行为文档记录其存在）
- [x] 7.5 README/CLAUDE.md：微信配置说明、已知约束（context_token / 配额 /
  message_id 路由依赖）、平台接入指南更新；**微信解绑/重绑恢复流程**（无卡片入口：
  停服务 → 删 token 文件与 binding → 重启 → 重新扫码注册）；
  CHANGELOG 按 change 收尾统一记（含第 1 批 AskUserQuestion 解析层提炼与
  校验收紧——本批未记；中间批不逐条记，避免碎条目与已作废中间态）
- [x] 7.6 ROADMAP + 前置 change：为注册一致性修复（token 状态机 + WS 强
  > 落地注记：前置 change 未独立创建（一致性修复并入 B 批，见 6.3 注记）；ROADMAP 微信条目随文档批补记
  一致，D4e）创建独立 change proposal 并更新 ROADMAP blocker 归属；本 change
  的免授权启用（6.3）以该前置 change 合入为前置条件；「解绑停连」注意项由
  3.8 落地后关闭；归属验证 blocker 仅在 3.9 反查端点落地时关闭，仅有换绑门
  时改为「换绑已受凭据门保护，首绑仍依赖部署边界」并保持开启
