# Token 监听统一——设计终稿（v9：同步等待终态版）

## 设计目标（用户声明）

**清晰优雅优先，不以行数少为目标。**必要时可新建独立文件（如
ListenerRegistry）承载结构。评审标准是：各文件职责单一、抽象优雅。

## 保证边界（v5 用户裁决：并发完备性的尺度）

单机内存态组件（重启清零），不为每个并发窗口做协议闭环。划分：

**并发不变量（四轮实施评审的全部问题归因于此四条——新增任何
共享状态/终态路径时逐条核对）**：
1. **胜负与资格判定在共享锁内单一临界区完成**——promote vs
   remove_pending、publish vs arbitrate_error、候选选择 vs 赢家
   标记，先查后置分两段锁必被越过
2. **资格撤销（纯内存标记）先于一切可能阻塞的操作**（网络发送、
   join）——标记晚于通知则通知网络窗口（10s 级）内的复查放行
   失效注册；同理关键路径（publish→signal）不得内联可阻塞动作
3. **网络动作只作用于原子操作摘到返回值的对象**——remove_pending
   返回的 socket 才可 close，先取引用后删会关掉已被 promote 的
   连接
4. **共享状态清理按实例身份，不按指纹**——占位、_error_exiting
   等同指纹两代实例并存时（旧实例兜底 finalize 与新实例标记），
   按指纹清理会误删他方状态


**硬保证（协议闭环，评审级验证）**：
1. 同 token 不双消费（**进程级**：token 全局唯一占用（v5-4）+
   ensure 幂等 + runtime 实例身份校验——token 指纹不区分同 token
   两代实例，摘除/接纳/游标提交按对象身份，现状 _commit_cursor
   语义保留）
2. /bind 转正原子性（锁内原子标记赢家 + **owner 级裁决占位**
   （v7-1：裁决期间他流 /bind 走恒反馈，不竞速 binding）；
   **先认领后清场**（v6-2）——prepare 成功才清输家并释放占位，
   认领失败仅该赢家终态、输家保留重选；无有效候选不清场）。
   **完成链同步等终态（v9 用户裁决）**：WS 分支发 auth_ok 后
   阻塞等客户端 ack（超时 15s）——ack 回来才落盘/promote/发布
   身份/发「✓ 绑定验证完成」；超时/失败先摘 WS pending（原子断
   迟到 ack 的落盘通道）再发「⚠️ 绑定确认超时，请重试 /bind」
   并回收流。一个等待点、终态明确，替代 v8 的
   fire-and-forget + 完成中无超时保留（其缺口曾在实施评审中
   连续四轮暴露）
3. 正式流不被挑战触碰（多流结构天然保证）。**退出中的流不
   参与转正（v9 用户裁决）**：流收到上游错误即标记退出——
   后续到达的 /bind 不注册成功（凭据已被上游拒绝，注册了也
   不可用），报失败请重试。单线程轮询保证错误处理后循环
   退出、不再分发 /bind；「裁决成功后等 ack 期间流退出」在
   错误终态即断其 WS pending（迟到 ack 无落盘通道），完成链按
   超时收尾——两个裁决拼起来封死「退出中流
   被宣布正式」的交错，v8 的异步回建 + 指数退避重试机制
   相应删除（保留发布后单次在位检查做兜底日志）
4. 误授权防护——新鲜度谓词 **`msg.create_time_ms >
   pending.registered_at_ms`**（消息是上游服务端时间、登记是本机
   墙钟）。相等/缺失/非法时间戳一律拒绝（宁拒勿纵）。时钟契约：
   等待对象新增 wall-clock `registered_at_ms`（deadline 仍
   monotonic 并存）。曾设 60s 两源偏差保守边距（v7，防「本机钟
   落后时贴近登记的历史消息被判新」），真机验证后裁决撤除：重放
   素材（换流前 /bind）至少分钟级旧、纯比较足判，而该场景在
   token 全局唯一占用 + 流内 5 分钟去重下构造不出；边距反把合法
   /bind 的误拒窗口拉大 60s（登记后 60s 内必拒）

**产品行为注记**：纯比较下 stale 仅由重放或「本机钟显著快于
上游」触发（后者稍后重发即过）——回复文案提示「请稍后重新发送
/bind」（等待旧消息变老不会让它通过）。

**降级接受（日志观测 + 自愈，不做协议）**：
换流间隙丢几条消息；在途消息跨转正按当前路由（现状语义）；
罕见交错下的指引重复/等待残留（deadline 定时器兜底回收）。

按此边界，评审要求的协议项收敛为：锁序（持闩不做回收回调，
被 join 线程的退出路径不等 join 方持有的锁）、回收前重验
（实例身份+角色+等待引用）、赢家流「已验证待 ack」保留态、
ensure 异步失败（-14）经等待终态接口清理——四条实现契约，
见 ListenerRegistry 与登记顺序章节。

## 问题回顾（为什么重写）

监听现状按**用途**分两类：「主监听」（binding 驱动，`start_owner_polling`）
与「独立监听」（挑战驱动，`bind_registry._listener_loop`）。两类监听的
创建由两条异步路径竞争（业务面 setup_gateway vs 注册面挑战登记），
竞争产生时序窗口：挑战先登记而主监听 0.x 秒后建立时，同 token 出现
两条监听流（双消费者）。此前三版补丁（upgrade/A+/A-slim）都是在
事后协调两个竞争者，全部因状态迁移复杂度被打回。

## 核心设计（用户语义）：token 即流身份，多流并存

```
每 (owner, token) 一条监听流，同 owner 可多条并存：

ensure_token_listener(owner_id, im_token) -> runtime
  token_fp = sha256(im_token)（完整摘要）
  ├─ token 已被**其他 owner** 的流占用 → 拒绝（token 全局唯一占用，
  │   v5-4：owner 是请求声明值，同 token 声明两个 owner 会各建一条
  │   流绕过硬保证 1——凭据冒用场景，记警告日志，同步回执失败）
  ├─ 该 token 流已在（同 owner）→ 复用（谁先需要谁建，后来者复用）
  └─ 不在 → 新建（挑战流——只等 /bind，不动任何现有流）

token→owner 索引：ListenerRegistry 维护全局 token_fp → owner 映射
（容器锁内维护，ensure/teardown 同步更新）

流的角色（由消息到达时的身份实时推导，非创建时决定）：
  正式流 = token_fp == _primary_fp[owner]   —— 持续服务业务
  挑战流 = 其他（含身份未发布的冷启动流）   —— 只等 /bind + 答指引
```

- 同 token 的两个启动源（setup_gateway / 挑战登记）指向同一条流，
  第一次 ensure 收敛——时序窗口在结构上不存在
- **挑战建流永不停正式流**（v3 单流方案的 540s 中断问题不存在）；
  正式流只被「转正顶替」停止
- owner 在新 bot（别人机器扫码过的凭据换成自己机器的新凭据）上
  发消息 → 挑战流答「请发 /bind」→ /bind 转正顶替——旧服务全程
  不断，这是本设计的产品语义（用户场景：无法回源机器解绑）

### 数据模型：两种连接，分属两层

```
① iLink 消息流（token 维度）—— 消息入口
     网关 ← 微信上游 Long-Poll，每 (owner, token) 至多一条
② callback 连接 —— 业务出口（网关 → 注册方）
     主 = binding 指向的 callback（恒 1 个；转正 = 顶替 upsert）
     备 = bind_registry 的等待（≤5 个，各持独立 WS 连接/HTTP url）
```

监听流不关联任何 callback——它只收消息，按消息类型查 ② 路由。

### 正式身份——内存映射，非 binding 落盘

im_token **不落盘**（敏感凭据，既有安全设计）。主流身份用内存映射：

```
_primary_fp: Dict[owner, token_fp]     # 正式注册提交时发布
```

- **发布点**：WS 在 `ack_ws_authorization` 的 **promote 成功后**
  （upsert→promote 都成才发布——身份开放与 callback 可服务对齐，
  promote 失败不留下已发布身份，评审 v3-4）；HTTP 在
  `complete_registration` 的 upsert 成功后。renewal 也经 ack 链，
  续期路径覆盖
- **重启恢复**：runtime 集合为空 → 无流无消息；callback 连上 →
  renewal → ack → upsert → promote → 发布 + ensure 建流
- **「有流但身份未发布」是合法状态**（冷启动挑战先到）——按挑战流
  处理（答指引），身份发布后自然升级为正式流
- 业务投递绑定同一次路由判定：dispatch 判正式流 → 转发目标取该次
  binding 快照（不二次查询）

### 消息编排：单点（用户核心要求）

**所有 iLink 消息（无论哪条流）进入同一个编排函数**：

```
dispatch_inbound(runtime, msg):                  # 唯一消息编排点
  非文本（图片等）            → 静默丢弃
  非 owner 发送               → 静默丢弃（归属校验）
  text == '/bind'             → bind 裁决（按 runtime.token_fp，见下）
  其余（闲聊/业务/决策关键词） → 按流角色分流：
    正式流（token_fp == _primary_fp）：
      本流 token 有等待 && 原传输不健康 → 答「请发 /bind」修复指引
        （谓词保持现状「同 token」限定；健康判定含 HTTP binding 无
         ws 前缀即健康，现状逻辑不变）
      否则 → handle_event 业务全链（决策/续聊/问卷，现状不动）
    挑战流：
      答「请发 /bind」注册指引（这也天然承担了「新 token 挑战的
      告知」——owner 第一次给新 bot 发消息即见，无需主动推送，
      挑战流建流时与 owner 无 context 也发不出主动通知）
```

/bind 裁决规则（**按实际接收消息的 runtime 指纹**，owner 级收敛）：

```
/bind 到达 token T 的流（**先认领后清场**，v6-2 顺序反转——
    「选中后在册检查与 prepare 之间 WS 消失」的竞态会重现连带清场，
    仅在选择时跳过死残留不够；v7-1 补 owner 级互斥——分步化丢失了
    原「锁内一次摘除全部」隐含的 owner 级仲裁，两 token 双 /bind
    会竞速 binding）：
  1. 锁内：查 **owner 裁决占位**（owner→裁决中标记）——已有占位
     （他流 /bind 已在裁决）→ 本次直接答「当前没有待完成的注册
     绑定」（恒反馈支持重试：首个裁决失败释放占位后 owner 重发
     即可），不清场不占位
  2. 锁内：选出第一个 im_token == T 且（无 request_id 或 WS 仍在册）
     的等待，原子标记为赢家 + 置 owner 占位（终态唯一认领语义
     保留）；无候选 → 答「当前没有待完成的注册绑定」，不清场
  3. 锁外：prepare 认领赢家的 WS（HTTP 等待跳过认领直接成功）
  4. 认领成功 → 清输家（其余等待，不分 token）→ 完成链
     认领失败 → 仅该赢家走失败终态 + **释放占位**，输家保留——
     回到第 1 步重选（残留被跳过）或无候选返回；不自愈的残留由
     deadline 兜底
  （同 token 多备不区分终端——同 token 密码学等价，owner 对该
   家族的一次性裁决）
    **新鲜度（硬保证 4）**：谓词
    `msg.create_time_ms > pending.registered_at_ms`（v5 曾写反、
    v6 修方向、v7 加 60s 两源偏差边距、真机验证后裁决撤边距；
    相等/缺失/非法时间戳拒绝）
  → 该 owner 其余等待（不分 token）= 输家：WS 连接被 prepare 一并
    关闭（replaced 停重连）+ HTTP 输家经 _notify_expired 清除
    （现状 complete_verified 的 owner 级认领，已验证）
  → 完成链顶替 binding（新主 + _primary_fp 发布）+ 旧正式流 teardown
    （见生命周期）
  无匹配等待 → 答「当前没有待完成的注册绑定」（恒反馈）
```

### 回复出口

- **注册交互**（指引/无匹配反馈/ACK）：经**收到消息的 runtime**
  （自带该流 context）
- **业务出站**（agent 通知等）：经正式流
- 工具函数复用，目标选择集中在 dispatch_inbound

### ListenerRegistry（新文件，用户授权的结构选择）

多流并存下监听生命周期的管理独立成文件（对齐 stores/services 的
项目结构惯例），wechat_adapter 委托：

```
platforms/wechat_listener_registry.py
  class TokenListener / ListenerRegistry:
    _listeners: Dict[owner, Dict[token_fp, TokenListener]]
    _per_owner_latch: Dict[owner, Lock]        # per-owner 替换门闩
    _container_lock: Lock                      # 容器短持（join 不持）

    ensure(owner, im_token) -> TokenListener   # 复用或新建
    teardown(owner, token_fp)                  # 停线程（join 不持容器锁）
    teardown_all(owner)                        # 解绑/shutdown
    get_primary(owner) / set_primary(owner, token_fp)
```

**锁协议（评审 v3-1/v4-2，含等待环排除）**：
- per-owner 闩串行化同 owner 的 ensure/teardown/转正顶替；容器锁
  只保护字典读写（短持）
- join 在闩内、容器锁外；**持闩方不做回收回调、不等待「需要闩才能
  退出」的线程**——自回收路径（轮询线程内的等待终态/上游错误处理）
  摘除+置停止标记后即返回，不获取闩；闩内 teardown join 的对象
  只会是正常轮询线程（其退出路径只碰容器锁，不碰闩）——等待环排除
- 轮询线程自回收不 join 自己（置标记+摘除即返回）
- **实例身份（评审 v4-3）**：同 token 两代实例靠对象身份区分
  （TokenListener 实例引用），不靠 token 指纹——迟到消息接纳、
  条件摘除、cursor 提交均按实例身份校验（现状 _commit_cursor 语义）
- **回收前重验（评审 v4-1）**：teardown 执行前在闩内重验——该
  runtime 实例仍在容器、角色未变（如旧正式流已有新等待挂靠则保留
  为挑战流）、等待引用已清——防「判定与执行间有新登记/新转正」
- 跨 owner 无锁竞争

**退出交接三规则（v5-3，v9 简化）**：
1. **停止占位与可重试失败**：teardown 将实例标记 `stopping` 后
   join；join 超时（上限 45s，覆盖一次在途 get_updates）后**释放
   闩并返回可重试失败**——stopping 占位与 token 所有权**保留**
   （容器内不摘除，硬保证 1 不破）。旧线程最终退出时由其
   finally 按对象身份清占位；下次 ensure 见占位已清即可新建
2. **完成链不阻塞轮询线程**：轮询线程内同步执行的完成链一律
   **投递到后台线程**——轮询线程不获取闩，完成动作与消息消费
   解耦。WS 完成链在后台线程**阻塞等 ack（15s 超时，v9）**
3. **退出中的流不参与转正（v9 用户裁决）**：流收到上游错误即
   标记退出（`_error_exiting`）——后续 /bind 到达该流不注册
   成功（报失败请重试）。单线程轮询保证错误处理后循环退出；
   「裁决成功后等 ack 期间流退出」由硬保证 2 的超时失败覆盖
   ——异步回建与重试机制删除（交错入口已堵死，发布后仅保留
   单次在位检查做兜底日志）


### 挑战登记顺序契约（评审 v3-3）

```
start_ws_authorization / start_authorization（挑战方）:
  1. 容器容量预检（bind_registry 满则同步回执失败——不动任何流）
  2. 等待对象入容器（bind_registry.register）
  3. ensure_token_listener(token)  ← 消费开始时等待必然已可见
  4. ensure 失败（上游即刻拒绝）→ 撤销第 2 步的等待登记
```

新流起后立即收到 /bind：等待已在容器（第 2 步先于第 3 步）——不丢。

**异步失败终态（评审 v4-6）**：上游 -14 是轮询线程内异步发现，
不是同步异常——由该流的自回收路径处理：按实例身份清掉挂靠本流
的全部等待（经 _notify_expired 走终态通知），再按生命周期规则 b
teardown 自己（不获取闩，见锁协议）。同步撤销（第 4 步）只覆盖
本地建流失败。

### 抢注通知

- **同 token 挑战**（evil 场景）：ensure 复用了**正式流** → 发抢注
  通知（经正式流，context 可用；等价现状 same_token 语义）。去重键
  = pending.key（HTTP 的 request_id 为空，v3-5），通知资格按 key
  原子认领
- **不同 token 挑战**：无主动推送（新流无 context）——owner 首次
  与新 bot 交互时由挑战流指引天然告知（见 dispatch）
- 身份发布（转正/renewal）时对既有未通知的同 token 挑战补检查
  （冷启动挑战先到路径，v2-5），按 pending.key 去重

### 上游错误策略（按流角色，均为现状行为）

- 正式流：连续错误退避重试（POLL_BACKOFF_MAX_SEC）；空闲挂起属正常
- 挑战流：上游错误即等待终态（-14 凭据无效秒退）+ 该流无其他等待
  则 teardown

### 消费状态隔离（评审 v2-2：多流下为硬需求）

iLink cursor 是 per-token 收件箱位点、context_token 配流不配 owner
——多流并存下共享 owner 键会互相覆盖。WeChatLongPollStore 键加
token_fp 维度：

```
cursor:        owner            → owner:token_fp
context_token: (owner, peer)    → (owner:token_fp, peer)
```

每流读写自己的键，无迁移（旧 owner 键数据由升级后首次转正的流按
「无 token 键则从空起」处理——重放有限消息，等待场景可接受）。
**注意（降级区，非保证项）**：dedup 缓存是流内内存态、跨流重放
不去重；换流后历史 /bind 重放由新鲜度时间戳拦截（硬保证 4），
其余重放消息的窗口期影响（重复指引/重复通知）归降级区观测。

### 生命周期（闭环）

```
建立：ensure（唯一入口；挑战建流不动现有流）
停止：
  a. 转正顶替——完成链发布新 _primary_fp 后 teardown 旧正式流
     （同 token 转正不换流，无 teardown；**teardown 前重验**：旧
     流已有新等待挂靠则降级保留为挑战流，评审 v4-1）
    b. 等待任意终态（完成/超时/取消/失败恢复）且该流是挑战流且该
     token 无其他等待 → teardown；**「完成中」保留态例外**：
     /bind 认领后赢家转入 bind_registry 的**完成中结构**，直到
     完成链的同步等待出结果（成功发布身份 / 超时·失败回收流），
     期间流不回收——完成链在后台线程阻塞等 ack event（15s 超时，
     v9 用户裁决），终态即等待结果，无独立的超时定时器
  c. 解绑/shutdown → teardown_all
回收协议：见 ListenerRegistry 锁协议（回收前重验；自回收不 join 自己）
```

### 结构变化清单

```
新建 platforms/wechat_listener_registry.py（ListenerRegistry，~180 行
  含锁协议；吸收现 start_owner_polling/_stop_runtime/_poll_loop 的
  生命周期骨架——轮询循环体留在 adapter 或随迁，实施时按清晰度定）

wechat_adapter.py:
  _runtimes/_gateway_fingerprints → 委托 ListenerRegistry（删 ~60 行）
  新增 _primary_fp 读写经 ListenerRegistry.get/set_primary
  _handle_inbound → dispatch_inbound（编排单点，吸收事件分流）
  删 has_main_token_pending / same_token 判定 / 挂主分支（~40 行）
  _find_runtime_by_peer → 正式流出站定位

handlers/wechat/event.py + registration.py（v5 终核补入清单）:
  event.py 的 /bind 拦截、等待-健康分流、binding 查询迁入
  dispatch_inbound（event.py 只剩业务路由）；registration.py 的
  attach_mode ACK 分支简化（ACK 一律经赢家流——回复出口规则）

wechat_bind_registry.py:
  删 _listener_loop/_spawn_listener/listener_client 字段（~55 行）
  容器只剩纯等待管理（register/get_active/complete_verified/
  discard/_expire + deadline 定时器）

WeChatLongPollStore: 键加 token_fp（~25 行）
services/ws_authorization.py: ack 链 promote 成功后发布 _primary_fp（~5 行）
```

### 待真机验证的边界（方案门槛，先验后写代码）

1. **重扫码后旧 token 行为**：-14（挑战流秒退，等待自清）还是仍活
   （双收件箱并存——本设计支持，但需观测消息归属）
2. **cursor/context 跨 token 兼容**：新 token 流从空 cursor 起，
   上游收件箱是否重置（不重置则从空起会重放一段）
3. **换流间隙消息归属**：转正顶替 teardown 旧流→建/复用新流之间
   到达的消息（按指纹丢弃，观测是否有感丢失）

### 实施切分（v6：两段验收，评审各一轮）

已完成的门槛验证（真机实测）：重扫码后旧 token 立即 -14 session
timeout（上游吊销，双收件箱不存在）；新 token 正常。

**阶段 1——监听基础设施**（可独立验证）：
  ListenerRegistry（容器+token→owner 索引+锁协议+退出交接三规则）、
  store 键 token 维度、生命周期测试（ensure 幂等/停止占位/自回收
  原子重验/转正顶替）。本阶段旧代码未动，新旧并存不可用状态，
  靠单测验证。

**阶段 2——接线切换**（一次性切换，整体评审）：
  dispatch_inbound 编排（吸收 event.py 分流与 /bind 拦截）、
  挑战登记改造 + bind_registry 瘦身（删独立监听）、
  完成链同步等 ack（completing 挂 Event，ack 链落盘+promote+
  发布均成后按 request_id 精确 set；后台线程 wait 15s，超时先
  断 WS pending 再走失败文案+回收——v9）、
  ack 链发布点、退出中流的 /bind 拒绝（凭据已被上游拒绝）、
  event.py/registration.py 迁移、新鲜度谓词、回复出口、
  业务回归测试 + 真机验证（窗口场景零双消费者/抢注通知一次）。
改动量（v5 终核修正口径）：生产新增 ~305 删除 ~215 **净 +90**
（含 event/registration 迁移与终态接线，此前漏算）；测试净 +50。

改动量（按文件、删除/新增/搬迁三口径）：

| 文件 | 删 | 增 | 说明 |
|------|---|---|------|
| wechat_listener_registry.py（新） | — | ~180 | 含锁协议；~80 行自 adapter 搬迁 |
| wechat_adapter.py | ~155 | ~90 | dispatch+委托；净 -65 |
| wechat_bind_registry.py | ~55 | 0 | 纯等待管理化 |
| wechat_long_poll_store.py | ~5 | ~30 | 键 token 维度 |
| ws_authorization.py | 0 | ~5 | 发布点 |
| 测试 | ~120 | ~170 | 形态钉子换并发/角色钉子 |

生产净变化约 **+90**（新增 ListenerRegistry 的结构性成本，换取三个
状态类消失与单点编排）；目标不是行数，是各文件职责单一。
