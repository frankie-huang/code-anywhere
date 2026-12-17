# Changelog

All notable changes to this project will be documented in this file.

## [Released]

### Added - 2026-12-16

#### 微信扫码登录改为在终端直接渲染二维码

- **背景**：`setup.sh init` 选微信平台时，扫码登录只能给一个 URL 让用户在浏览器里打开显示二维码图片；服务器本来常无 GUI，再开浏览器是多一步
- **改动**：
  - `wechat_login.py` 交互模式下把扫码 URL 编成二维码直接画在终端（半块字符 `▀▄█` 渲染，22 行 × 43 列），用户扫屏幕即可；末尾仍附 URL 兜底，`_try_open_url` 保留（远程 SSH 下浏览器在本机、终端在远端，两处都能扫）
  - 码只在「交互模式 + stdout 是终端 + 终端列数 ≥ 码宽 + 编码成功」时画出；任一条件不满足（非终端、太窄、URL 超长、终端编码表示不了块字符）一律退回原 URL 流程并写日志，登录不因二维码失败而中断。宽度按当前 `sys.stdout` 查（向导会把 stdout 接到 `/dev/tty`，不能用 `shutil.get_terminal_size()` 查原始流）
  - 内嵌 Nayuki `qrcodegen.py` 1.8.0（MIT，单文件 909 行，零依赖）：相对上游只改 Python 3.6 兼容所需的注解与 import（上游的 `from __future__ import annotations`、`collections.abc.Sequence[int]` 下标、`re.Pattern` 注解在 3.6 不可用），编码逻辑未动，已用 3.6 / 3.7 / 3.8 真解释器验证导入，并按四档纠错与上游版逐位对拍模块矩阵
- **范围**：只影响交互向导的微信登录；服务端 `adapter fallback` 登录走日志路径，不画码
- **验证**：`test_wechat_platform_basics.py` 新增 8 项（渲染逐字符对照编码器模块矩阵、静区、非终端 / 差一列 / 窄终端退回、超长 URL 与 GBK 编码终端不中断登录、非交互不画码，全部在真实伪终端上跑）；变异 8 种错误实现全部被拦住；用户实扫确认可识别。codex + claude 双评审（报 3 条 P2：宽度查错流、URL 超长与编码不支持会切断登录路径，均已修）

### Added - 2026-12-15

#### `setup.sh` 新增 `check` 子命令：只读环境检查（依赖 + Hook 超时配置）

- **功能**：`./setup.sh check` 检测已启用 Agent 的 CLI 依赖，并逐个检查其 PermissionRequest hook 的超时是否大于服务端超时；全程只读，不写任何配置、不建 `__pycache__`，刚克隆、未跑过 `init` 的仓库可直接执行
- **退出码**：必需依赖缺失、或服务端配置非法（如 `FEISHU_OWNER_ID` 格式错）时为 1，其余为 0；超时问题只提示不改退出码。配置非法时打印服务端原话、跳过超时检查，依赖检测照常跑完
- **与向导同源**：依赖检测复用 `DependencyChecker.check_all`，启用的 Agent 与服务端超时直接调服务端 `config` 模块读取，本项目的 hook 由配置器判定归属——check 的结论与 `init`、服务端运行时一致，不另写一套规则；多部署共存时只认指向本项目的 hook，`~` 写法能认出
- **不在范围**：`install.sh --check` 暂未移除，随 `install.sh` 退役一起处理
- **验证**：新增 `tests/test_setup_check.py` 25 项、`test_setup_hook_identity.py` 增 3 项；畸形配置各层穷举不崩溃；codex 多轮评审

### Changed - 2026-12-15

#### 消息锚点过期天数跟随 SESSION_EXPIRE_DAYS，读取命中即续期

- **背景**：回复消息定位会话用的映射（`MessageSessionStore`，飞书与微信共用）过期时间硬编码 7 天，而会话过期 `SESSION_EXPIRE_DAYS` 默认 30 天——锚点先到期，session 还在但回复报「无法找到对应的会话」
- **改动**：
  - 锚点过期跟随 `SESSION_EXPIRE_DAYS`，与 `SessionChatStore` 同一来源、同一默认值；`MessageSessionStore.initialize` 新增可选的 `expire_seconds`
  - 续期并入 `MessageSessionStore.get`：命中即刷新 `created_at`，同一把锁内只读一次盘，取代 `get` + `touch` 两次加锁的做法。飞书会话定位、微信引用路由、网关 `reply_to` 归属校验三处读取方自动续期；问卷题目（`get_questions`）保持只读
  - 续期落盘失败或抛异常不影响本次读取结果，已命中的锚点不会被变成查不到；读取异常的日志不再带 key（非法 key 可达请求体上限，在锁内格式化会阻塞读写）
  - `.env.example` 的 `SESSION_EXPIRE_DAYS` 说明补充锚点；全仓写死的「7 天」同步，并订正 `session-continue` spec 的两处过时描述：SessionChatStore「超过 7 天未更新」、`set-last-message-id` 对过期 session「返回 500」（实现是视同不存在、自动重建）
- **范围**：已有记录无格式变化、不需迁移，只是按新阈值晚些过期；微信的权限审批 / 问卷锚点被引用时同样续期，能否决策仍由决策端点判断；带 `reply_to` 的出站消息因归属校验会多一次续期写盘
- **验证**：`test_message_session_store` 扩充至 25 例，钉住默认 30 天与 `initialize` 覆盖（`get` / `get_questions` / `cleanup_expired` 均按新阈值）、`get` 命中续期（整数秒、其余字段不变、同秒去抖、只读一次盘且写回在锁内）、续期失败不影响命中、读异常与空值 / 损坏记录的处理；`test_session_facade_resolve_touch` 3 例钉住会话定位的命中、过期、无 `parent_id` 三条路径。变异验证确认断言能拦住「过期判定先取整」「去抖按浮点时间比较」「多读一次盘」「写回挪到锁外」「读异常逸出」「空值记录被续期复活」「续期写入浮点秒」「失败分支裁掉字段」几种错误实现。codex 评审多轮

### Fixed - 2026-12-15

#### 话题模式下活跃话题不再在根消息发出 7 天后断链：会话定位命中锚点时续期

- **现象**：`REPLY_IN_THREAD` 模式下，一个每天都在对话的话题，在话题根消息发出满 7 天后，所有回复都报「无法找到对应的会话」，只能重新 `/new`
- **根因**：话题内所有消息的 `parent_id` 恒为话题根消息 ID，路由永远查根锚点；而 `MessageSessionStore` 的锚点按 `created_at` 7 天过期，根锚点只在它自己落盘那一刻写过一次 `created_at`，之后每轮对话写的都是新消息的锚点，根记录再无任何路径刷新——无论话题多活跃，根锚点必然过期
- **修复**：`MessageSessionStore` 新增 `touch(key)`，只刷新 `created_at`（不走 `save` 的整条替换，避免洗掉微信锚点的 `request_id`/`type`），同秒去抖，记录不存在或已过期时返回 False 不复活；`SessionFacade.resolve_from_message` 命中 `parent_id` 映射时调一次 `touch`
- **范围**：普通消息与 `/reply` `/stop` `/copy` `/mute` 等需要定位当前会话的命令共用该入口，一并续期；微信入站路由不经该入口，不受影响
- **验证**：`test_message_session_store` 新增 9 例（续期精确值、其余字段不变、缺失 / 空 key / 过期 / 落盘失败返回 False、恰好七天仍有效、过期边界与 `get` 同精度、同秒内不重复落盘），新增 `test_session_facade_resolve_touch` 3 例（命中即续期且路由结果不变、已过期锚点不续期不复活、无 `parent_id` 不续期）；变异验证确认断言能拦住「过期判定先取整或写成 `>=`」「去抖按浮点时间比较」「命中后不续期」「未命中也续期」几种错误实现。codex 评审多轮

### Added - 2026-12-14

#### 新增 `/health` 健康检查端点，服务启动改为显式就绪检测，权限 Socket 改为启动期同步监听

- **背景**：此前 `start-server.sh` 以「进程存活满 5 秒且 stderr 无致命报错」猜启动成功——既可能把慢失败误判成功，又会在快启动时白等 5 秒、慢启动（>5 秒）时提前报成功；权限 Unix Socket 在后台线程里绑定，路径不可用时静默失败而不中断启动
- **改动**：
  - `src/server/handlers/http_handler.py`：新增免鉴权 `GET /health`，默认返回 `{"status": "ok"}`，仅本机直连（`127.0.0.1`/`::1` 且无 `X-Forwarded-For`）时附带当前进程 `pid`
  - `src/server/main.py`：`run_socket_server()` 改为在主线程同步完成 `unlink`/`bind`/`chmod 600`/`listen`，路径不可用时立刻中止启动，随后再起后台线程 accept
  - `src/setup/start-server.sh`：启动等待改为每秒轮询本机 `/health` 并核对返回的 `pid` 与本次启动进程一致（按 `SECONDS` 计 25 秒超时，超时保留进程与状态）；再次 `start` 时对已在运行的进程同样校验 `/health`，未就绪则提示 `restart`
- **验证**：`bash -n` 与 `test_start_server_is_running` 7 项通过；真实 `HTTPServer` + `curl` 验证本机直连返回 `pid`、带 `X-Forwarded-For` 不返回 `pid`；实测权限 socket 路径不可用时主线程同步抛 `FileNotFoundError`，正常路径权限 `0o600`。codex 评审多轮

### Fixed - 2026-12-13

#### 服务启动时端口已被占用不再误报成功：先绑定端口再初始化组件，退出清理不再反向加载 IM 平台

- **现象**：`CALLBACK_SERVER_PORT` 已被其他进程占用时，`./setup.sh start` / `restart` 仍打印 `Service started successfully`，实际服务没起来，`startup_error.log` 与回调日志里都找不到原因
- **根因**：HTTP 端口原先在全部 store、IM 适配器（含网络请求，耗时 5–14 秒）、Unix Socket 初始化完之后才绑定，冲突要到那时才暴露；`start-server.sh` 以「进程存活满 5 秒且 stderr 无致命报错」判启动成功，判成功后还删掉了 `startup_error.log`。冲突发生后进程也没能立刻退出：退出清理 `_graceful_shutdown` 无条件调用 `get_im_adapter()`，启动早期失败时适配器尚未创建，这一步反而把它现建出来——加载 `lark_oapi`、停一个没启动过的客户端，约 10 秒
- **修复**：`_run_server()` 改为两段式——先绑定端口（只 bind 不监听，冲突时立刻失败）、组件初始化完成后再开始监听；网关注册与遥测仍在监听开始之后启动；中途任何一步失败都先释放端口再抛出。退出清理只关闭已初始化的 IM 适配器（新增 `platforms.get_initialized_im_adapter()`）
- **可感知变化**：端口冲突时启动约 0.3 秒内失败退出，终端直接打印 `OSError: [Errno 98] Address already in use`，不再先做一轮 IM 初始化、不再动权限 socket
- **验证**：真实进程对已被占用的端口启动实测 0.26 秒退出；初始化期间连接被拒、后台服务启动时端口已可连的时序验证通过。未加单测。codex 评审多轮。已裁决不改：两个实例在同一初始化窗口内并发启动时都能绑定成功，后开始监听的那个跑完初始化后才报错退出，与改动前一致

### Added - 2026-12-10

#### `setup.sh` 新增 `uninstall` 子命令：交互式卸载（停服务、移除 hook、数据文件逐项询问）

- **功能**：`./setup.sh uninstall` 依次停止服务、移除 Claude Code / Codex 中的本项目 hook（其他 hook 保留，两个 Agent 一律都扫）、清理 `__pycache__`；`runtime/`、`log/`、`.env` 逐项询问是否删除，默认保留
- **安全默认**：总确认默认「取消」，取消即零改动。数据项在停服前快照——停服脚本顺带建出的空 `log/`、`runtime/` 不在询问范围；软链只删链接本身；现场类型与预期不符（如 `.env` 是目录）时不删，只警告
- **失败处理**：停服失败即中止（退出码 1），移除 hook、清理缓存、删除数据都不执行，提示先停服再重新卸载。hook 配置读取或写回失败时流程照常走完，但同样退出码 1，且不给出删除源码目录的命令（仍有 hook 指向它）。结束区对卸载前就在、仍留在源码目录的数据项（保留了或没删掉的）先警告「会随源码目录一并删除」，再给出删除源码目录的命令
- **不在范围**：源码目录保留；网关侧绑定（分离部署）与飞书会话群不代劳，确认页给出处理入口
- **验证**：新增 `tests/test_setup_uninstall.py` 11 项（取消零改动、停服失败即中止、hook 写回失败不给删除源码目录的命令、单个 Agent 移除失败不被另一个的成功掩盖、逐项独立决策、软链、类型不符、特殊文件），另有 `ServiceManager.stop()` 单测 2 项（`tests/test_setup_service_manager.py`），变异验证逐条确认断言能拦住对应的错误实现；/tmp 隔离副本的伪终端端到端覆盖全部删除、全部保留、取消、停服失败四种情形，真实环境未受影响。codex 评审多轮

### Changed - 2026-12-10

#### 服务管理脚本收进 `src/setup/`，统一经 `./setup.sh` 调用，旧路径 `src/start-server.sh` 不再存在

- **改动**：内部脚本 `src/start-server.sh`、`src/setup_init.py` 分别移到 `src/setup/start-server.sh`、`src/setup/setup_init.py`；服务管理与交互式初始化统一经 `./setup.sh start|stop|restart|status|state|init`，不再让用户直接调用内部脚本
- **升级注意**：旧版 README 曾把 `./src/start-server.sh` 作为启动命令。把它写进 systemd unit、cron 或自建脚本的，升级后旧路径已不存在，服务下次重启会起不来——请改用 `./setup.sh start`。从旧版本经 `./setup.sh update` 升级时，拉取代码后的那次自动重启仍会失败（原因见下方 `update` 条目的升级注意），手动执行一次 `./setup.sh start` 即可

### Fixed - 2026-12-10

#### `setup.sh update` 改经源码目录自身的入口停启，拉取代码后不再按旧版内存代码找内部脚本；失败分支给出手动重启命令

- **根因**：`update` 流程的停服、启动与失败后的恢复都直接调用 `src/start-server.sh`。`git pull` 之后脚本内存里跑的仍是旧版代码，照旧路径找内部脚本——只要这一次发布挪动了文件位置，更新后的启动必然失败，服务停在已停止状态
- **修复**：停服与三处启动改经 `"${SOURCE_DIR}/setup.sh" stop|start`——子进程从磁盘读取当下的版本，`git pull` 之后就是新版，内部脚本放在哪由新版自己决定
- **可感知变化**：`git pull` 失败或源码目录不是 git 仓库时，自动恢复服务失败此前只带过启动自身的报错就退出，现在会明确提示「服务恢复失败」；更新后启动失败的提示由「请检查上方错误信息」改为给出具体命令。三处统一以「请处理上方错误后执行: ./setup.sh restart」收尾
- **升级注意**：从内部脚本尚在 `src/` 下的旧版本执行 `./setup.sh update`，会恰好撞上这里修复的问题——停服、拉取代码后报「代码已更新，但服务启动失败」。手动执行 `./setup.sh start` 即可，只此一次
- **验证**：`bash -n` 通过，三处失败分支的退出码与提示逐条核对；`update` 会真实停启服务，未做端到端

### Performance - 2026-12-08

#### `setup.sh init` 检测 Agent 命令参数支持改为先批量解析 `--help`、未声明的再实探

- **背景**：向导配置 `CLAUDE_COMMAND` / `CODEX_COMMAND` 后，逐条实探命令是否支持 `--print` / `exec`——每条都要加载一次用户 shell（`-ic`，数百毫秒）并真的启动一次 Agent 进程（秒级），配置 5 条命令约 8 秒，随命令数线性增长
- **改动**：`DependencyChecker` 新增 `check_agent_commands_support`：先一次 shell 取齐全部命令的 `--help`，按分隔标记分块，正则匹配选项声明行（`-p, --print` / `exec` 子命令行），命中的直接判支持；未命中、块解析失败或整批超时的才回原逐条实探。探测规则集中在 `AGENT_EXEC_PROBES` 表（参数名 / 声明行正则 / 回落实探方法名）
- **取舍**：help 声明是比实探更弱的证据——包装函数转发 `--help` 但改写 `--print`、或 Examples 区段出现行首同形声明时会误判支持；各条在同一 shell 顺序执行、不做 subshell 隔离（fish 无此语法），前一条包装函数改 cwd / PATH 会影响后一条。以上均属已知误判面，真实执行时会报错、用户可感知
- **验证**：本机 5 条命令 8.3s → 1.4s；claude 2.0.30 / 2.1.10 / 2.1.100 与当前版的 `--help` 声明行排版一致、正则全部命中，正文提及行与 `exec-server` 不命中；codex 三轮盲评，claude 独立评审一轮。新增 `tests/test_setup_agent_probe.py` 14 项

### Fixed - 2026-12-06

#### `start-server.sh` 在 busybox 环境（Alpine 默认）永远判定服务未运行

- **现象**：Alpine 容器里 `./setup.sh init` / `start` 拉起服务后第 1 秒就报启动失败（服务实际存活）；`stop` / `status` 永远说「未运行」；状态文件被反复清掉，每次 start 都再起一个实例直到撞端口，只能手动 kill
- **根因**：`is_running` 用 `ps -p "$pid" -o command=` 读进程命令行做目录归属判定，busybox 的 `ps` 没有 `-p` 选项、`-o` 也没有 `command` 字段，报错被 `2>/dev/null` 吞掉后命令行为空——不仅判未运行，还顺手清掉 `runtime/server.state`
- **修复**：归属判定提为 `_pid_owned_by_project`：Linux 直读 `/proc/<pid>/cmdline`，并核对 `/proc/<pid>/status` 的 `Tgid`——线程 TID 的 cmdline 同样可读且与主进程相同，而 `kill <tid>` 打到的是整个进程，`stop` 会误伤；pid 目录不存在直接判未运行；无 `/proc`（macOS）或 cmdline 不可读时回退原 `ps -p` 查询。不用 `kill -0` 探活（对他人进程返回 EPERM 会把活服务判死）；非数字 pid 直接判未运行；cmdline 经 `cat 2>/dev/null | tr` 读取，进程在检查中途退出时不向 stderr 泄露报错。顺带覆盖没装 `ps` 的精简镜像（debian / ubuntu slim）。CLAUDE.md 跨平台兼容表补「按 pid 查进程命令行」一行
- **验证**：Alpine 3.25 容器（busybox 1.38）对拍——原版 `state` 输出 `{}` 且清状态，修后输出状态 JSON 且保留；`ps` 恒失败条件下归属进程 / 已退出 pid / 无关进程 / 僵尸进程四类路径均未调用 `ps`。macOS 13.7.8（BSD ps、bash 3.2）实机验证无 `/proc` 分支：完整脚本 `state` 子命令四类用例（归属进程返回 JSON，已退出 / 无关 / 非数字 pid 返回 `{}` 并清状态）通过，新测试 6 通过 1 跳过（线程 TID 用例仅 Linux）。降权查询 root 起的服务（`kill -0` 会 EPERM）仍能识别——该项为 `setpriv` 实机验证，不在单测范围。新增 `tests/test_start_server_is_running.py`：提取两个函数注入 stub、以真实进程钉住以上判定（含目录拷贝不归属；Linux 额外覆盖线程 TID，并以恒失败的 `ps` 垫片断言全程不咨询 `ps`），脚本经 stdin 以 UTF-8 喂给 bash、C locale 下可跑；变异验证——旧 `ps -p` 逻辑、去掉 Tgid 核对、禁用死 pid 分支、归属路径改问 `ps`（含 `command ps`）、删掉数字守卫、归属匹配去掉尾部 `/` 六种改法均被对应用例抓住。codex 三轮评审 + 终审两遍；已裁决不改：前导零 pid（仅手工编辑旧 `server.pid` 可产生）在 Linux 判未运行

#### `permission.sh` 延迟通知的「进程被 reparent」检测在 busybox 环境静默失效

- **现象**：只有 busybox `ps` 的环境（Alpine 默认）里，权限通知延迟等待期间的检测 2——hook 进程的父进程是否已变（说明 Claude 已退出）——拿到空值直接跳过。同一循环的另两路检测（`kill -0` 探测原父进程、transcript 查 `tool_result`）不受影响，是降级不是失效
- **根因**：`ps -o ppid= -p $$`——busybox 的 `ps` 没有 `-p` 选项，报错被 `2>/dev/null` 吞掉后恒为空
- **修复**：新增 `get_ppid`：Linux 用内建 `read` 读 `/proc/<pid>/stat`（读到文件尾，comm 含空格、括号或换行都不会取错字段——按最后一个 `)` 定位），只用 Bash 内建命令、不再启动 `ps` 和 `tr`；无 `/proc` 的 macOS 保留原 `ps` 查询；取不到或 pid 非数字时返回 1。检测 2 改为调用它。CLAUDE.md 跨平台兼容表的「按 pid 查进程信息」一行扩写到覆盖父进程查询
- **验证**：主机（glibc）上自身、comm 为 `a) b (c)` 的进程、已退出 pid 三种输入与 `/proc/<pid>/status` 的 `PPid` 一致；Alpine 3.25 容器（busybox 1.38）原写法拿到空、新写法正确；macOS 13.7.8（bash 3.2、BSD ps）与 `ps` 原句及 `$PPID` 一致。codex 一轮评审；未加单测（失败形态只是少一路节省通知的检测，另两路仍在）

### Fixed - 2026-12-05

#### 微信通知模板在非 GNU sed 环境（Alpine / macOS）渲染为空

- **现象**：非 GNU sed 的环境——Alpine（`/bin/sed -> busybox`）与 macOS（自带 BSD sed）——下微信的权限审批、问卷、任务完成三种通知模板全部渲染成空串（2026-09-24 `7c7cfec` 引入后一直如此）。任务完成通知表现为网关 400（`missing content`）且终端用户无感知——stop 走后台发送、stderr 被丢弃，本地 hook 日志只留下一条 400 响应记录、看不到 sed 报错；问卷在本地判空返回 1 后，`permission.sh` 改发的降级权限通知同样为空，被网关拒后回退终端
- **根因**：`wechat.sh` 模板后处理用了 `sed -e :a -e '/^\n*$/{$d;N;ba}'`（删尾部空行）——`ba` 是「跳转到标签 a」，标签名后紧跟块闭合 `}`（合起来 `ba}`）是 GNU sed 的扩展解析；POSIX 只保证换行结束标签名，busybox 与 BSD sed 把 `a}` 整个当成标签名，`{` 块未闭合而报 `unterminated {`、输出为空。该退出码又被渲染函数末尾的 `printf` 覆盖成 0，Shell 侧无从察觉
- **修复**：后处理改为纯 awk（压缩 3+ 连续空行为 2 个、去尾部空行），不再依赖 sed 方言；渲染函数内两处 awk 失败直接返回 1，不再被末尾 `printf` 覆盖，模板变量改经 env 只注入 awk 进程；`_wechat_send_permission_notification` 与 `_wechat_send_stop_notification` 补渲染结果判空（与 ask_question 对齐）——主模板渲染失败或最终文本为空时拦截发送。CLAUDE.md 跨平台兼容表补「sed GNU 扩展语法」一行
- **验证**：在 Alpine 3.24 / 3.25 容器（busybox sed）与 macOS 13.7.8（BSD sed）复现——原版 3 模板 × 2 档位全部输出 0 字节、退出码 0、stderr 报 `unterminated {`；修法在 gawk / mawk / busybox awk / BSD awk 四种实现下对拍逐字节一致——9 个模板 + 11 个边界输入 20 组、真实渲染函数 6 组。顺带确认 `ba }`（加空格）变体在 BSD sed 下仍报错，不可作为修法。新增 11 项单测钉住后处理语义、失败传播、模板变量不泄漏与发送前判空（跑在当前环境，方言回归靠跨平台表）。未在真实微信端到端验证发送

### Refactored - 2026-12-04

- `permission.sh` 决策输出函数合并：`output_decision_with_updated_input` 并入 `output_decision`（新增可选第五参 updatedInput），Claude 侧 decision JSON 改为按字段累积拼接，四种既有输出形态逐字不变；补 Server 响应解析层（`parse_socket_response`）与两处调用点的单测

### Changed - 2026-12-03

#### 群成员数缓存 TTL 按飞书应用是否订阅成员事件区分：未订阅回到 60 秒

- **背景**：上一版把群成员数缓存 TTL 从 60 秒无条件延长到一天，但成员事件是可选订阅——应用未订阅时只能靠 TTL 感知成员变动，升级后新进成员被误放行的窗口从 60 秒扩大到一天，属回退
- **改动**：缓存默认 TTL 回到 60 秒；进程收到过任一成员事件即标记为「应用已订阅」（平台只在应用订阅时才推送，一次即可判定），此后所有群成员数写入都用一天 TTL——成员变动时事件直接删缓存并立即后台重查，长 TTL 只兜事件丢失（长连接断线期间不补发）的情况。进群 / 退群 / 撤销三个事件必须都订：没订到的那种变动不会有事件来删缓存，旧人数会留一整天。依赖 `TTLCache` 的按条目 TTL 能力（37733e8）
- **可感知变化**：应用未订阅成员事件时行为与升级前一致；已订阅则成员变动即时生效，成员数缓存一天（服务重启后到首次事件前仍为 60 秒，无正确性影响）

#### 群成员变动事件补订「撤销拉用户进群」

- **改动**：成员事件订阅表与解析表补上 `im.chat.member.user.withdrawn_v1`。飞书拉人进群时被拉人即时入群，「撤销邀请」实际效果是把他移出群（人数减一），与「用户退群」等价——漏订会让撤销后的群仍按旧人数过滤

#### 群成员数改为事件驱动刷新，缓存 TTL 从 60 秒延长至一天

- **背景**：群会话模式靠「群成员数 > 1 则要求 @机器人」过滤消息。成员数此前缓存 60 秒，几乎每条消息都冷查 `get_chat_info`（0.3–2.3 秒，是事件 ACK 耗时的最大块）；新进成员要等缓存过期才按多人群处理
- **改动**：订阅「用户进群」`im.chat.member.user.added_v1` 与「用户退群」`im.chat.member.user.deleted_v1`（可选，需在开放平台配置并发版），事件到达时同步失效该群缓存、后台重查回填（ACK 不等查询）。未订阅时无事件触发，仅靠一天 TTL 兜底。群成员数的缓存与查询从 `utils.py` 收口到 `group.py`（`get_group_member_count` / `invalidate_group_member_cache`），「拿不到人数按多人群处理」的降级决策留在调用点。顺带：`parse_event` 对 `header` / `event_type` / `event_id` 做类型收口（伪造报文非字符串置空）
- **可感知变化**：未订阅成员事件的部署，新进成员最长一天内仍按旧人数过滤（权限检查不变，只是少了一道 @机器人门槛）；订阅后成员变动即时生效
- **验证**：新增 12 项单测——事件解析（含畸形报文）、订阅表一致性、查询缓存与失效、消息过滤三种决策、事件分发顺序与派发失败兜底；codex 三轮评审通过，评审侧用真实 SDK 离线验证了 dispatcher 对两种成员事件的投递。已知限制：并发回填时先发起的查询晚返回可能用旧值覆盖（窗口极窄、下次成员变动或重启自愈、无越权），已裁决不加锁

### Fixed - 2026-12-02

#### 飞书消息事件按 event_id 幂等去重，平台重推不再把同一 prompt 二次入队

- **现象**：飞书事件订阅是 at-least-once，处理超 3 秒未 ACK 时平台会重推同一 `event_id`（实测约 20 秒后重推）。2026-11-23 一次群成员缓存冷启动撞上 `get_chat_info` 慢调用，ACK 耗时 4.5 秒，重推被当作新消息完整处理，同一句 prompt 入队两次并向用户发送了「已排队」提示
- **修复**：`handle_feishu_request` 入口对消息事件按 `event_id` 幂等去重——重复投递丢弃并返回成功，让平台停止重推。去重位于 token 校验之后（鉴权失败的请求不占用 `event_id`），键取 `IMEvent.event_id`（经平台适配层抽象）。处理器抛异常时撤销登记并原样抛出，保留「失败→重推」的恢复路径。卡片回调不去重（响应体承载 toast / 卡片更新，重推需重新执行）。`TTLCache` 新增原子 `add()`（判重与写入同一把锁），缓存 TTL 10 分钟、2048 条 FIFO 上限
- **验证**：新增 18 项单测——入口层（重复丢弃 / 键取自 IMEvent 而非原始报文 / 卡片不去重 / URL 验证与 token 失败不受影响 / 异常回滚后重推可再处理 / TTL 过期放行）与 `TTLCache.add` 层（并发同键只一份通过 / 过期覆盖 / 非严格模式 / FIFO 上限）；codex 三轮评审通过。已知限制：HTTP 回调模式下首次处理未完成期间若平台重推，重推先拿成功 ACK、首次随后失败时该消息丢失，当前长连接部署不触发此窗口

### Fixed - 2026-12-01

#### ExitPlanMode 审批回显 updatedInput 时补回 updatedPermissions（始终允许规则被丢）

- **现象**：2026-11-12 的修复让 ExitPlanMode 的 allow 改走 `output_decision_with_updated_input`，但该函数只构造 behavior + updatedInput——用户点「始终允许」时服务端返回的 `updatedPermissions` 规则在 hook 输出里丢失，CLI 收不到待持久化的规则（改走前 `output_decision` 的始终允许分支正常，属该次修复引入的回归）。当前 CLI 对 ExitPlanMode 事件实测不带 `permission_suggestions`，服务端降级为单次 allow，线上暂未触发，但路径已错
- **修复**：`output_decision_with_updated_input` 增加第三个可选参数，非空时在 decision 内一并输出 `updatedPermissions`（可与 updatedInput 共存，MCP 桥同款形态）；Codex 降级照旧丢弃。两个调用方（AskUserQuestion 回答透传 / ExitPlanMode 回显）统一透传 `RESPONSE_UPDATED_PERMISSIONS`——hook 侧完整转交服务端决策，不按场景裁剪。顺带：多行 printf 格式串改为先拼 decision 再单行输出（与 `output_decision` 同形；加第三个可选字段后原「一字段一占位」的可读性已不成立）
- **验证**：新增 7 项单测——输出函数层（无规则不多出键 / 有规则两者共存 / Codex 降级 / 含 `$` 与反引号的 updated_input 原样透传）与调用点层（提取 ExitPlanMode 分支片段注入 stub，钉住规则随 updatedInput 传入、非 ExitPlanMode 工具仍走 `output_decision`），变异验证调用点漏传能被抓住；codex 盲评两轮通过。验证到 hook 输出为止，未在真实 CLI 验证规则落盘

### Changed - 2026-11-23

- 飞书 adapter 出站（`cb_*`）统一经网关端点（`_call_gateway`）：单机部署进程内直调端点 handler、分离部署 HTTP 代发，两种部署行为同源。单机部署的可感知变化：`thread` 会话模式下命令回执与通知收进话题详情（原固定主界面，现与分离部署一致）。

### Changed - 2026-11-21

- 权限通知延迟命令 `/notify delay <秒>` 调整为 `/notify permission delay <秒>`，恢复默认相应调整为 `/notify permission delay default`，使命令体现延迟仅作用于权限通知。旧写法已移除，继续发送会收到用法提示。
- `/notify status` 展示重排：通知模板上移，权限通知延迟紧贴 Hook 开关，Hook 开关改为子列表置底并改用 on/off 标识（与命令输入形态一致）。
- 飞书侧命令提示与回执统一以 markdown 卡片发送：用法提示中的命令、`/notify status` 的列表等反引号/列表语法真正渲染；会话状态通知（处理中/排队/完成/失败，内嵌 Agent 输出摘要与错误信息）仍为纯文本，避免 Agent 生成内容中的 markdown 语法渲染错乱；卡片发送失败时自动降级文本发送。

### Fixed - 2026-11-21

- 关闭 `UserPromptSubmit` 通知期间，从 IM 新建或继续会话时不再写入一次性去重标记 `skip_next_user_prompt`。重新开启通知后，同一会话的首条终端 prompt 可正常同步到 IM。

  - 服务端在启动 Agent 前读取通知开关，决定是否写入去重标记。CLI 触发 `UserPromptSubmit` 时，hook 再次读取同一开关，决定是否同步 prompt。若恰好在两次读取之间重新开启通知，同一条 prompt 可能在 IM 中重复显示一次。本次接受这一竞态窗口。

### Added - 2026-11-21

- 新增 `/notify <prompt|permission|stop> on|off`，可单独开关 `UserPromptSubmit`、`PermissionRequest` 和 `Stop` 通知。设置从下一次对应事件起生效，可用 `/notify status` 查看。三项默认开启，升级后首次启动服务时会自动迁移旧 `.env` 中的开关设置。

### Fixed - 2026-11-20

- 修复 Shell Hook 读取 JSON 字段时的空值处理。使用 jq 或 Python 时，`json_get` 可区分 `false`、空字符串与缺失字段，`json_get_multi` 在字段缺失时保留其位置。权限响应缺少有效的 `allow` 或 `deny` 决策时回退到终端。

### Refactored - 2026-11-15

#### 会话元数据建档链路重构（set-meta 合并 / 过期口径统一 / 建档接通 / 回退携带链）

- **set-meta 单次落库**：`set_env_overrides` 与 `set_transcript_path` 合并为单一 `set_meta`（单次锁内读改写，值不变跳过写盘），路由收敛为 `/cb/session/set-meta`；hook 侧 `report_session_meta` 上送 env 快照 + transcript 路径 + 建档身份（project_dir/agent_type）
- **store 过期口径统一「过期即已被清」**：全 store 写侧存在性判定收敛 `_get_session_locked`（锁内 helper，全库唯一物理读在其体内）——过期残档视同无档（建档类新建覆盖、更新类拒绝）；`cleanup_expired` 去掉 muted 豁免（静音档随过期回收，目录静音在复活建档时重新继承）；`list_muted_sessions` / `find_by_prefix` 过滤过期（attach 不再找回过期会话）；PID/队列/Stop 标志同口径（跨过期活进程按不存在处理，有意为之）
- **set-meta 建档接通**：`create_placeholder` 三路——不存在（含过期）新建占位档（目录静音则出生即静音 born-muted）、存在但缺身份的空档补身份（不判静音，防打回复聊解除的静音）、已有身份跳过；get-chat-id 收敛 `resolve_chat_id_or_create` 单次锁内解析（读 chat_id/muted 与静音继承合一，消除与 set-meta 并发建档的读间隙竞态）；rename 合并时静音状态跟随源记录（Codex 临时 ID 改名竞态防御）
- **回退 8d8e17d 携带链**：set-meta 建档成身份单一事实源后，`set_last_message_id` 出站锚点的身份携带冗余，五层回退（wechat.sh / gateway / facade / callback / store 回双参无身份建档）
- **agent_type 覆盖语义**：set-meta 上报的运行类型是权威事实源（hook 从 transcript 路径推断，每事件上报），非空时覆盖已有值——纠正续聊默认值固化与 backfill 错补；project_dir 仍不覆盖（绑定关系由首次建档确定）
- 根治的问题：终端会话首出站撞配额/网络失败时 transcript_path/env 永久缺失（/copy 不可用、续聊不注入 env）、飞书每天 200+ 条 set-env 500 噪音；多轮 codex 评审收口（竞态锁内消除、补写不判静音、strip 取舍、rename 静音跟随源等）

### Added - 2026-11-12

#### 微信 /ping 探活命令

- 收到配额提醒后恢复推送接收的显式动作。恢复本身无需命令——任何入站消息已在 dispatch 入口重置回复配额（上游按入站计数），/ping 解决的是 UX 缺口：不触发 Agent 会话、不用憋一句没话找话的消息，即获得确认回执「✅ 收到，推送已恢复」（回执本身占 1 条额度，如实计数）
- 连接级命令：无需会话定位（不引用、无默认会话也可用）、不进 Agent 斜杠透传；仅微信注册（回复配额为微信独有约束），/help 清单自动收录

### Fixed - 2026-11-12

#### ExitPlanMode 审批 allow 附带 updatedInput 回显（规避 Claude Code ≥2.1.199 决策被丢）

- **现象**：Claude Code ≥2.1.199 起，原生 PermissionRequest hook 对 ExitPlanMode 返回的 allow 不带 updatedInput 时被 CLI 直接丢弃（上游 #74256）——终端交互会话点飞书"批准"后 CLI 不消费、停在方案确认菜单，需回终端手动批准；deny 与普通工具（Bash/Edit）的 allow 不受影响。飞书 -p 会话不受影响（当前 2.1.267 < 2.1.268，版本门控挂 MCP 桥，桥侧对 allow 一直自动补 updatedInput）
- **修复**：`permission.sh` 非 AskUserQuestion 决策输出分支加条件——behavior=allow 且 tool_name=ExitPlanMode 且 `json_get_object` 成功取到 tool_input 时，改调既有 `output_decision_with_updated_input` 原样回显为 updatedInput（提取失败返回 "{}" 时置空回退原路径，行为不变）；其余决策路径零改动。顺带：`output_decision_with_updated_input` 的 codex 降级调用去掉两个占位空串，函数头注释按第二个消费者订正
- **验证**：真机 A/B 对照（终端会话：基线飞书 allow 送达后 CLI 30s 无消费、终端兜底；补丁后飞书批准即生效）；MCP 通道幂等（桥的 `"updatedInput" not in decision` 判定不二次覆盖）；glm 盲评 + 定向终审两遍，3 项 P3 知情豁免（ExitPlanMode 事件实测无 permission_suggestions、native 解析链不可达、测试覆盖为既有缺口）

### Added - 2026-11-11

#### 微信回复配额影子计数（达上限提醒先行 / 入站重置）

- **背景**：上游规则为「每收到 1 条用户消息约可回复 10 条」，耗尽返回 `ret=-2` 带 `errmsg='prepare failed'`（2026-11-11 直连实测 ×3 一致），用户下次发消息后恢复。此前超限的推送静默丢失，用户既无提示也无恢复引导
- **实现**：`platforms/wechat_reply_quota.py` 按 `(owner_id, token_fp)` 内存影子计数（重启回满额，失配由上游错误自然兜底）。业务消息始终正常发送、不做本地拦截；计数达到上限时**配额提醒先行占位发出**（后发会被上限拒掉），随后业务片照常发送，超限按普通发送失败处理（Hook 回退终端）；提醒失败只记日志，不影响业务回执；用户入站消息将计数重置满额。注册 ACK / 指引等直发同样计数但不换发提醒（协议文案必须原样发出）
- **结构**：adapter 提炼 `_push_message` 为唯一发送原语（分片 / 配额计数 / 响应校验单点），`_send_text` 与 `reply_on_stream` 退为薄入口——新增出站路径无法绕过计数与校验。模块头列明「实现边界」：重启清零、并发抢位、直发占位、上游约数、失败不返还、typing 不计数、多进程独立计数
- **文案**：4 处用户提示「请引用系统的通知消息」改为「请引用会话通知（如任务完成通知）」，未命中提示补「或该消息不可引用」（限额提醒等无锚消息不可引用）
- **验证**：13 项单测（含按真实上游语义模拟：提醒占第 10 个名额、业务片被拒、跨片停发、入站恢复）+ 全量 699 通过；真机验证 9 条业务送达、第 10 名额为提醒、超限片被上游拒

### Fixed - 2026-11-10

#### MCP 权限桥按部署身份匹配 hook-router（多部署并存下微信会话审批不再静默 deny）

- **现象**：IM 发起的 `-p` 会话经 `--permission-prompt-tool` 走 MCP 桥；approver 取 `settings.json` 中 PermissionRequest 的**第一条**命令，双部署机器上永远绑死第一个部署的 router，被其会话归属过滤 `exit 1` → MCP 翻成 deny fallback，另一部署发起的会话审批静默失败、无卡片
- **修复**：approver 由自身文件位置反推本部署 router，在条目中按**脚本身份**匹配（命令经 `shlex` 分词，逐词元 `expanduser + realpath` 后与目标等值——符号链接部署、安装/运行两种写法均能命中；`router.sh.bak` 不误撞）；命中则用 settings 命令原样与其 timeout，未命中视为本部署未配置 → 返回既有 deny，不回退其他部署条目；NUL/孤立代理字符按不匹配处理不中断扫描
- **验证**：真机同一命令修复前 0.6s 秒拒、修复后出微信审批卡并成功回流用户决策；12 项单测（含「本部署条目不在首位仍命中」回归锚点）

### Refactored - 2026-11-10

#### claude_permission_mcp 迁入 agents 并更名

- `handlers/permission_mcp.py` 没有注册任何 `/cb/*` 路由、不是 HTTP handler，唯一运行时消费者是 `agents/claude.py`；迁至 `agents/claude_permission_mcp.py`，`_get_mcp_args` 改为同目录定位
- 顺带修正平台措辞（MCP 工具描述与 README 的「飞书审批 / Feishu interactive card」→ 平台无关表述）；README / ARCHITECTURE / openspec 规范同步；补启动契约测试（解析 `--mcp-config`，断言脚本路径真实存在且 `--cwd`/`--session-id` 透传）
- logger 名与 `log/permission_mcp/` 日志目录刻意保留（描述功能而非文件，日志连续）

### Added - 2026-11-10

#### simple 档模板补齐与渲染对齐

- simple 档新增飞书 permission / ask-question 卡片模板与微信 permission / ask_question 文本模板：砍掉项目 / 时间行、分隔线与恢复会话尾行（微信标题保留工具名与会话 ID），保留核心内容与操作按钮（权限详情与决策按钮、问答表单为功能本体）；未覆盖的消息类型按目录级联回退默认档
- 微信 Stop 正文段间补 `---` 分隔（对齐飞书卡片各段间的 hr），单段不插入
- `/notify template` 回执补充模板目录提示（空行分段），告知自定义档位的落地位置

### Added - 2026-11-09

#### 通知模板档位（`/notify template`，支持自定义档位名）

- 渲染层目录级联：`{模板目录}/{档位}/{同名文件}` 存在则使用，否则回退默认档——档位按消息类型增量覆盖，目录未建亦回退；两平台（飞书卡片 / 微信文本）同机制
- 内置 simple Stop 模板随档位机制一并提供：`templates/feishu/simple/stop-card.json`（简版完成卡）、`templates/wechat/simple/stop.txt`（简版完成文本）
- 三态语义：未配置或清除 = 默认档；任意自定义名 = 同名子目录；目录未建回退默认（建目录即生效）
- 档位名限 `[A-Za-z0-9_-]+`（防路径穿越），`default` 为保留名（清除命令专用），解析层 / 端点 / store 三层校验；端点与 store 增加 isinstance 守卫，防 null / true / 123 被 `str()` 转成合法名
- per-user 配置：`NotifyConfigStore` 落 `template` 键，hook 渲染侧直读 `runtime/notify_config.json`（零 RPC）

### Fixed - 2026-11-08

#### 终端会话建档补全 project_dir / agent_type

- 微信终端发起的会话记录由 `set_last_message_id` 被动建档，缺 `project_dir` / `agent_type`，目录静音继承等按目录判定的功能失效；改为在建档点写入两个字段，微信链路透传
- 已存在记录只更新锚点、不覆盖字段；过期记录拒绝更新（不复活过期绑定）

### Added - 2026-11-06

#### 微信命令体系 markdown 化与渲染归壳

- `/help` 四块列表渲染对齐飞书，命令文案同源；命令回执统一走 markdown 通道、用法提示加反引号、users / notify 查询列表化
- `/mute list` 渲染归壳：微信侧以 markdown 分组列表对齐飞书卡片，核心退为三路分流（目录参数 / 显式 session-id / 无参当前会话），列表渲染由平台壳拦截

### Added - 2026-11-05

#### 微信斜杠命令壳与 notify / users 命令

- 七个斜杠命令一次写全，事件入口前置拦截（优先于业务路由），编排复用 `command_core`
- notify / users 命令与 Agent 斜杠命令透传：入口分流对齐飞书，编排下沉 `command_core`；微信审批决策命名消歧（`COMMAND` → `DECISION`）

### Refactored - 2026-11-05

#### 命令域核心提炼（`services/command_core.py`）

- B 批：命令解析、定位协议、stop / copy / mute 编排下沉；C 批：`/new` 继承编排 `resolve_command_with_inheritance` 下沉
- stop-copy 行为统一：提前拒绝时如实报错不误报，会话定位收敛为 `resolve_quoted_session` 三态
- 文案断言与提炼前飞书行为逐字一致，`test_command_core` 钉住回退基线

### Added - 2026-11-03

#### 向导支持默认聊天目录；微信 typing 与出站代发

- `setup_init` 原「权限请求」小节扩展为「会话与权限默认值」：新增 `DEFAULT_CHAT_DIR` 可选输入（校验 `expanduser` 后为绝对路径——不存在的用户名前缀会被原样返回、变相成相对路径），空输入 = 未配置
- 微信 typing 进度指示在分离部署下经网关代发；`handlers/wechat/send.py` 更名 `gateway.py`

### Fixed - 2026-11-03

#### 微信 cb_* 出站分流（分离部署经网关代发）

- 分离部署下 callback 进程不持有 iLink 流，`cb_*` 直发必然 `no active stream`；改为经 `gateway_client` 调网关 `/gw/wechat/send` 代发，对齐飞书 `_standalone_service` 分流

### Added - 2026-10-20

#### 会话归属过滤：多部署并存/目录拷贝防 hook 串台

- **背景**：同机多部署（典型为整目录拷贝）并存时，hook 注册与发起会话的服务可能不属于同一部署——A 服务发起的会话在 B 部署的 hook 侧触发，权限审批/完成通知串到 B 的飞书 owner。socket 路径配置值作服务身份在拷贝场景无区分力（`.env` 同拷或同默认值时恒等）
- **实现**：`launch_agent` 向 agent 子进程注入 `CODE_ANYWHERE_SERVER_ID`（= 服务部署根物理路径）；`hook-router.sh` 解析事件后与本地 `PROJECT_ROOT` 比对，非本服务会话：PermissionRequest 以 exit 1 回退终端（对齐 `HOOK_PERMISSION_ENABLED=false` 分支契约），其余事件 exit 0 静默跳过（置于会话元数据上报之前，他人会话不写入本服务 session 记录）；无标记（手动终端会话）不拦截、行为不变。与 start-server.sh 的 is_running 命令行归属判定同一设计语言：部署根物理路径天然区分拷贝目录
- **配套**：`config.py` 提炼模块级 `PROJECT_ROOT`（realpath 解析 symlink，与 core.sh 的 readlink -f 物理形态对齐，注入与比对两端依赖这一对齐），`_load_env_file` 复用（.env 物理位置不变）
- **根治环境劫持**：core.sh 的 `PROJECT_ROOT` 从「环境有值就沿用 + export」改为一律按脚本自身位置推导、不进环境——start-server.sh 链上 export 的主部署路径会随 launch_agent 注入 agent/hook 环境，其他部署拷贝的 hook 脚本 source 自己的 core.sh 时捡到注入值，写错日志目录且归属比对恒等（实测双部署双发、两份日志同写主目录的根源）。已验证全仓无子进程经环境读该变量（Python 侧零消费者，`stop.sh`/`user_prompt.sh` 的引用仅为头部前置条件注释），同进程 source 与 fork 子 shell 消费者不依赖 export
- **验证**：归属过滤四分支实测（外来标记 PermissionRequest→exit 1 / Stop→exit 0、本服务标记正常路由、无标记完整原行为）；`os.path.realpath` 与 `readlink -f` 对同一 symlink 输出一致；注入环境实测（`env PROJECT_ROOT=/wrong` source core.sh 仍自算正确值）；glm 终审 P1（裸 exit 0 语义）经裁决改为事件感知 exit，P3 三项分别修复（无效 pop、头部流程注释）/豁免（main.py:74 同语义推导）
- **已知边界**：`telemetry/utils.get_project_root()`（abspath）与 `main.py:74` 局部推导的同语义统一留独立批次（realpath 化涉及 runtime_dir 落点形态，非纯等价）；core.sh 的 `PYTHON3`/`_PYTHON3_VALIDATED` 存在同款「沿用 + export」结构（仅多部署且解释器配置不同时有漂移风险，无消息串台影响，无环境消费者），留后续批次；服务重启前 launch_agent 仍为旧代码不注入标记 → hook 全放行，与现状一致

### Fixed - 2026-10-20

#### Claude Code 2.1.268+ 权限审批双发（双卡）

- **现象**：CLI 升级 2.1.268+ 后（上游修复 "PermissionRequest hooks not firing in `--print` mode"），飞书会话每次权限审批触发两条 PermissionRequest、发两张卡——原生 hook 与 `--permission-prompt-tool` MCP 桥双通道并发（官方竞态语义，先出决策者生效），用户点卡后另一条通道进程被静默杀掉、卡片悬挂
- **修复**：按 CLI 版本分流单通道——`agents/claude.py` 判定 `claude --version` ≥ 2.1.268 时不挂 MCP 桥（直连原生 hook），旧版本保持原有 MCP 桥链路；探测/解析失败保守回退 MCP 桥
- **新增 `AgentVersionStore`**（stores/）：agent 命令 → CLI 版本号持久化（claude/codex 通用，`parse_version` 扫描制兼容 `codex-cli 0.163.0` 形态）。低频定期探测（main.py `_refresh_agent_versions`，范围 = 已记录命令 ∪ 各启用 agent 全部配置命令，随 `ENABLED_AGENTS`/`CLAUDE_COMMAND` 配置自动扩展）+ 读 miss 补探 + 7200s 超龄兜底，CLI 升降级最迟一个低频周期自愈，无需重启服务
- **验证**：27 个单测（版本解析边界/store 读写往返与超龄/探测写回/补探编排/门控分流）；真机探测 claude `(2,1,268)`、codex `(0,163,0)` 落盘正确。调研记录见 `docs/design/NATIVE_PERMISSION_HOOK_INVESTIGATION.md`
- **注意**：原生通道的 allow 决策生效性已真机验证通过（2026-10-19，四决策生效性与持久化）

### Added - 2026-10-19

#### 微信平台支持（add-wechat-platform）

- **iLink 协议接入**：扫码登录（setup_init 向导，含部署模式选单与 /bind 激活提示）、多流消息监听（每 (owner, token) 一条流，挑战/正式角色由 primary 指纹推导，token 全局唯一占用）、消息收发（UTF-8 字节三级分片、5 分钟去重窗、context_token 二级凭据、回复配额处理）
- **/bind 注册授权**：首绑与换绑凭 `/bind` 消息裁决凭据归属（与飞书卡片授权共用同一注册骨架）；9 分钟等待窗口、新鲜度谓词防历史重放、超时按在位健康分流、同 token 抢注告知
- **消息链路**：message_id 引用精确路由 + 无引用默认会话分流、问卷编号协议答案解析（复用平台无关 AskUserQuestion 共享模块）、审批 `y/n/a/s` 文本决策、权限/Stop/AskUserQuestion 文本通知模板（src/templates/wechat/）
- **文档**：产品行为基准 `docs/wechat_registration_behavior.md`（场景矩阵/时序规则/日志断言）与设计文档 `docs/design_token_listener_unification.md`（多流模型/四不变量/终态链）入库

### Refactored - 2026-10-19

#### IM 平台抽象层与注册链路统一

- `needs_authorization` 二分退役：飞书卡片与微信挑战经同一 `start_ws_authorization` 挂点发起；飞书 approved 完成路径收敛至通用链（complete/ack/abort + 结果码化收尾）；WS 授权编排独立为 `services/ws_authorization.py`；CooldownStore 从 ws_registry 拆分；im_token 退役（凭据随注册内存流转，binding 不落盘）；AskUserQuestion 解析提炼为平台无关共享模块（飞书渲染零变化）

### Fixed - 2026-10-19

#### 配置与初始化健壮性

- config 凭证网关冲突检测按 IM_PLATFORM 分流（多平台残留键合法共存）；auth_token 按 IM_PLATFORM 分文件（多平台切换互不覆盖）；EnvManager.save 原子化（.env 写坏不再截断原文件）；init 端口占用检测三态化（连接超时/异常保守视为占用，防误判可用导致启动 bind 失败）
- `RUNTIME_DIR` 不再从 `.env` 读取（仅进程环境变量，e2e 隔离用），消除与 shell 侧 `core.sh` 固定值的两进程目录不一致

### Fixed - 2026-10-07

#### Stop 卡片 at 标签吃进非飞书形状的残留 sender_id

- **现象**：`launch_agent` 把启动会话时的平台 sender_id 注入 `CODE_ANYWHERE_SENDER_ID`，hook-router.sh 捕获为 `SENDER_USER_ID` 供 Stop 卡片 at 提问者。IM_PLATFORM 切换（如 wechat 切回 feishu）后，运行中的会话子进程仍持有旧平台的 sender_id（形如 `xxx@im.wechat`），飞书侧会渲染出 `<at id=xxx@im.wechat>` 这类非法标签
- **修复**：`_build_at_user_tag`（src/lib/feishu.sh）对含 `@` 的 sender_id 按「未提供」处理，走 `resolve_at_target` 的默认分支（at 配置 / owner）。形状校验放在飞书平台侧而非平台无关的 `resolve_at_target`——「什么是飞书 id 形状」是平台知识；飞书 open_id/user_id/union_id 均不含 `@`，无误伤。日志截取前 16 字符留痕
- **验证**：`bash -n` 通过；含 `@` 值回退默认 owner、合法 `ou_` id 照常透传、无参调用不受影响

### Fixed - 2026-10-01

#### Stop 卡片答复重复：supplement 补全管道被 jq -R 切坏多字节字符

- **现象**：Stop 卡片出现两段几乎全同的答复，长度差 1～3 个字符，前段在差异处显示 U+FFFD 乱码（如「核心机制」的「机」变 3 个替换符），后段干净。2026-09-24 起多起实测（会话 46982581 / bee4cfa7 等）
- **根因**：`supplement_last_message`（src/hooks/stop.sh）经 `printf '%s\n%s\n%s' | jq -R -s` 管道传入 response_json 与 last_assistant_message。本机 jq 的 raw-stdin 路径在特定输入长度处把多字节字符按块边界切碎、各孤立字节替换为一个 U+FFFD（字节级实证：「机」`e6 9c ba` 完好落在文件里，python 解析完好，同文件经 `jq -R -s` 读入后变 3 个 U+FFFD、净 +2 字符）。污染只发生在 texts 内容上 → 幂等比较 `texts[-1] ≠ last_msg` 判「不同」→ 追加干净版 → 两段重复且前者乱码。触发概率取决于拼接后输入的总长度与多字节字符的位置对齐（长度踩中才坏），故偶发且跨会话
- **排查记录（推翻前期错误归因）**：初期归因为「Agent 流式落盘 transcript 时切坏多字节字符、提取器读到坏快照」——DIAG2 码点级诊断证明提取输出全程干净（`bad=0`）、transcript 终版与 stdin 的 last_assistant_message 逐字节完好，FFD 只在 supplement 的 jq 管道内产生；据此也修正了「无 Retry 日志 = 旧代码执行」的判据（提取干净时新代码同样首次命中无重试），此前记录的「旧代码执行之谜」实为该误判
- **修复**：supplement 的 jq 追加分支通过 stdin 正常解析 response_json，last_assistant_message 则用 `--rawfile` 读取 Bash 进程替换管道；空响应兜底同样用 `--rawfile` 读取消息并由 jq 序列化（该分支原为 `json_escape` 手工拼接 JSON，注释写明「此路径几乎不可达」，控制字符风险未覆盖——`last_assistant_message` 含 ESC 时拼出的畸形 JSON 会让下游 `build_response_content` 解析失败、正文全丢，一并改为解析器序列化）。Python 追加分支也分别读取 stdin JSON 和原始文本管道，移除分隔符；空响应兜底从 stdin 读取消息并序列化。大文本不经过 argv 或环境变量，不设 30000 字符门槛，仍按全文精确比较、补全后再由展示层截断。
- **回砍（评审裁决）**：前批暂存的提取器 U+FFFD 元素过滤整体撤回——其靶子「transcript 含坏快照」已被实证推翻（提取输出全程干净），而副作用真实：正文合法引用替换符时整段被删且 last_assistant_message 只能补回末段（thinking 永久丢失）。保留其中的 Codex jq 分支 `{}` 语义修正——它与过滤无关，修的是既有的三态退出码漂移（stdout 格式命中但无内容时，null 被当「非本格式」回落 python，`JSON_HAS_PYTHON3=false` 环境落到 return 1，python 可用时却是 2），由 `test_codex_stdout_empty_exits_two_without_python` 钉住
- **抽库获得测试入口（行为零变化）**：`supplement_last_message` 从自执行的 hooks/stop.sh 迁至 lib/transcript.sh（stop.sh 经既有 source 引入，调用点不变）——函数原先无常规单测入口，CHANGELOG 2026-09-14 与 TODO 均留档「抽函数体 + stub 验证对文本变化敏感，常规化需先抽库」，本批完成该排期并顺势补齐回归测试
- **验证**：构造中文字符位于约 4 KiB 读取边界的样本，确认旧管道产生 U+FFFD 并重复追加，修复后保留一段完好文本；jq-only/Python 两分支覆盖追加、幂等、首尾空白保留、分隔符内嵌、ESC 控制字符兜底、合法 U+FFFD 保留、超长 thinking 及 700 KB 中文/emoji 答复补全与兜底；新增 `tests/test_transcript_supplement.py` 5 例钉入仓库（长中文幂等 fixture 的字节布局经扫描固化，旧写法回归时必失败；ESC 空响应兜底；追加/空白归一化/纯空白），双分支等价，无 jq 环境自动只跑 python 分支。全量 229 过

### Added - 2026-09-19

#### AskUserQuestion 解析层提炼为平台无关共享模块

- questions → 带编号中立选项集的公共解析函数从 `feishu.sh:build_ask_question_card` 内嵌 Python 提炼至 `shared/ask_question.py`；飞书渲染零变化（逐字节一致验证），微信文本模板复用同一解析（渲染带编号选项）。单测钉住多题、单选+custom、特殊字符各态（d03d8ec）

### Fixed - 2026-09-14

#### Stop 竞态补全在有 jq 的机器上完全空转

- **现象**：`supplement_last_message`（src/hooks/stop.sh）的 jq 分支在 `as $msg |` 之后漏了切回 `$resp`——jq 的 `as` 绑定不改变当前输入，`.texts` 对字符串取属性恒报 `Cannot index string`，被 `2>/dev/null` 吞掉后静默回落原 JSON，补全功能在有 jq 的机器上自落地（659c7af，2026-05-11）从未生效。日志佐证：落地当天重写定稿前有 50 次成功日志、此后四个月零命中（开发验证跑在重写前的旧形式上，提交的是重写后的形式）
- **修复**：`as $msg |` 后补 `$resp |`（附注释说明 jq 语义陷阱）；幂等比较改为**两侧统一归一化后比较**（全空白 gsub/strip）——逐字节直接比较会误判重复追加：texts 元素已被提取器归一化而 last_msg 未归一化，且口径随格式/解析器而异（claude-jq 只去换行、python 全空白 strip、jq 机器上的 Codex 持久化 transcript 实际走 python 提取器），双侧归一化后比较与哪个提取器产出无关，前导换行、尾随空格、交叉路径案例均实证；归一化仅用于判空（纯空白 msg 不追加，对齐提取器的 `select(length > 0)`）与去重，**追加保留原文**——追加归一化值会丢首行缩进等首部空白（markdown 缩进代码块语义改变），且无 jq 的 python 路径原本就追加原文（review 发现）；jq 输出加 `-c` 与 python 单行输出对齐；回落分支补一行日志——解析器静默失败无留痕正是本 bug 潜伏四个月的放大器（parser 的 stderr 维持全仓统一的 `2>/dev/null` 丢弃口径，不为单点发明新风格）。函数级实测：追加补全（含首行缩进保留）、幂等、无 texts 键、分隔符内嵌、空 JSON 最小构造、jq/python 双分支等价，均正确
- **测试取舍**：未固化单测——函数住在自执行的 hook 脚本里无常规测试入口（本次以 awk 抽数函数体 + stub 依赖完成验证；该方式对函数文本变化敏感，不宜固化为长期回归）；常规化需把 supplement 抽到 lib/transcript.sh，属另批重构

#### Codex 撞锁降级丢失工作目录与 env 注入（c8d3ed8 的评审补充修复）

- **现象**：`try_queue_fallback` 的 `subprocess.run` 未传 cwd——正常续聊的 `Popen` 传 `cwd=project_dir`，降级路径继承服务进程 cwd（实测为服务安装目录），`CODEX_COMMAND` 为相对路径（如项目内 `./codex-wrapper`）或 wrapper 内部依赖 `$PWD` 时降级必失败（127）；env overrides 与 `adapter.build_env` 同样未接。首轮评审已同时指出，当时以「queue 按 thread id 定位会话、不执行 turn」判不需要——该推理只覆盖会话定位层、漏了命令解析层（相对路径命令、wrapper 读 env），本轮一并补齐
- **修复**：`try_queue_fallback` 增加 `project_dir` 参数（签名第三位，对齐 `launch_agent`）并以之为子进程 cwd，env 经 `adapter.build_env()` 构造（codex 当前为恒等实现，防将来 adapter 覆盖时降级路径漂移）；`build_queue_command_string` 末尾补 `prepend_env_overrides(session_id, ..., redact=debug)`（与 `build_command_string` 同构）。行为影响：无 env 快照/黑名单的配置零变化；**有 env 快照或 `SESSION_ENV_BLACKLIST` 的会话，降级命令会新增 `K=V` / `env -u` 前缀**（相对路径命令恢复解析，均为修复意图内）
- **对齐核对**：shell 构建/模板/env overrides/cwd/build_env/进程组/管道/日志脱敏逐要素对齐 `launch_agent`；剩余差异均有意——queue 子命令无 `--skip-git-repo-check` 选项、30s 超时（瞬时命令）、不注入 hook 专用变量（queue 不跑 turn 无 hook 事件）
- **验证**：`test_codex_queue_fallback.py` 增至 19 例（cwd 对齐、env 前缀注入、debug 下 env 值脱敏、build_env 返回值透传子进程），全量 207 过

### Added - 2026-09-13

#### /copy 指令：复制会话最后答复为 markdown 代码块

- **需求**：回复会话消息发送 `/copy`（群聊会话模式下可群内直发），bot 以 markdown 代码块发出该会话**最后一条答复（stop message）的完整原文**——Stop 卡片正文是全部分段渲染 + 截断的结果，复制失真且混有中间叙述
- **方案**：实时读 transcript（Python 侧不持有答复内容），经 `lib/transcript.sh` CLI 提取（前两批已铺好的提取库 + transcript_path 落库），与 Stop hook 共用同一解析器。CLI 退出码三态：0 = 有内容 / 2 = 无可提取内容（如轮次未落盘）/ 1 = 硬失败（文件缺失/不可读、解析器不可用、提取器执行失败），消费方据此区分「轮次尚未完成」与「读取失败」提示
- **定位**：读 session 的 `transcript_path`（新增访问器 `get_transcript_path`，三态 None/空串/路径区分「会话不存在」与「路径未记录」；dissolved 不过滤——群解散≠transcript 失效，与 continue 读取口径一致）；缺路径/文件缺失给明确提示，前者发一条新消息即恢复
- **取舍**：不存 turn_id——「取最近一轮答复」与需求字面一致，边缘场景（回复旧卡片且此后又跑完一轮）取到更新的一轮通常也符合意图；提取器的 turn_id 透传位保留，需要精确锚定时再补
- **细节**：只取分段结果的最后一段（中间叙述不返回）；围栏带 markdown 标注且长度自适应（外层 = 最长反引号串 + 1，防嵌套断裂）；正文不截断，超长发送失败直接报错引导终端获取；结果消息不作为链式锚点（不更新 last_message_id、不写 MessageSessionStore，锚点保持在 stop 卡片）；协作者白名单放行（只读操作）
- **已知边界**：① 运行中轮次发 /copy：Claude 可能取到半截/空（提示「轮次尚未完成」），Codex 自动命中上一完整轮；② 终端跑过本地斜杠命令后紧接 /copy 会误报空——本地命令记录被当成轮次起点，修复需 jq/python3 两实现同步排除，另批落地；③ 分离部署下卡片发送失败被网关降级为错误提示并返回成功，callback 的纯文本降级不触发（单机不受影响），网关既有行为另批评估
- **验证**：新增 `test_transcript_copy.py` 16 例、`test_transcript_cli.py` 补 2 例、`test_session_transcript_path.py` 补 2 例，全量 204 过；真实 transcript 与飞书全链路实测

#### hook 上报会话元数据（set-env 泛化为 set-meta）

- **通道泛化**：`/cb/session/set-env` 改名 `/cb/session/set-meta`（旧路由直接移除不保留别名——调用方只有 Shell hook，随 `./setup.sh update` 与后端同步升级；开发期直接 `git pull`/切分支不重启服务会有短暂 404，上报 best-effort 丢失由下一 hook 事件自愈，可接受），`capture_session_env` → `report_session_meta`，payload 合并语义——按「字段是否存在」判断（缺失 = 不动，出现 = 更新，显式空串 = 清空），`session_id` 必带，`env` / `transcript_path` 字段存在时校验类型（null 同样 400，与旧接口一致）
- **新增上报项 transcript_path**：hook 每次触发把 stdin 中的 transcript 路径上报后端，写入 `SessionChatStore` 新增的 `session.transcript_path` 字段（幂等覆盖、值不变跳过写盘、不存在的 session 不创建占位记录——与 set_env_overrides 同语义）；transcript 在 agent 本机、后端无法自行定位，落库后事后提取会话答复可直接读取（消费方见后续提交）
- **行为变化**：原 `SESSION_ENV_WHITELIST` 为空时一个 POST 都不发；现在 transcript_path 几乎每个 hook 事件都有值，默认配置下变为每 hook 事件一次本机幂等上报
- **已知边界（review 留档，不加机制）**：上报在 hook 路由前后台发起，与终端新会话的 ensure-chat 建记录存在竞态——session 尚不存在时上报丢弃（与 env 快照同源的既有行为）。不加重试/事件序号：正常会话有 UserPromptSubmit + Stop 多次 hook 事件，首次丢失通常由后续事件自愈（CLI 崩溃/强杀等无 Stop 的会话不保证）；多请求乱序覆盖仅 /compact 切文件的极窄窗口可触发，同样下一事件自愈
- **验证**：新增 `tests/test_session_transcript_path.py` 8 例（store 3 例：占位拒绝、幂等覆盖、空串清空；handler 5 例：显式空串清空与缺失字段分离、非字符串 400、env null 400、env+path 同报合并）；curl 实测 set-meta 路由生效（占位 session 正确拒绝）

### Refactored - 2026-09-13

#### transcript 提取函数抽到 lib/transcript.sh（搬移零行为变化）

- stop.sh 的 5 个提取函数（`is_codex_transcript` / `extract_claude_response` / `extract_codex_response` / `extract_response_from_file` / `extract_response`）原样迁至共享库 `src/lib/transcript.sh`，stop.sh 改为 `source` 引入；函数体逐字节一致（仅注释两处补充），Stop 通知链路行为零变化
- 新增直接执行入口：`bash transcript.sh <path> [turn_id]`，单次提取（不重试、不回退 subagents——两者均为 Stop hook 落盘竞态的兜底，事后调用无意义），为后续按需提取会话答复的能力铺路；CLI 模式下 `log()` 经 core.sh 懒初始化照常落 `log/hook/`
- 入口加固（review 采纳）：依赖加载的目录解析改 `cd+pwd`（`${BASH_SOURCE%/*}` 在相对路径调用时会拼出错误路径，实测 exit 1）；防重复加载与依赖检测由 `type` 改 `declare -F`（`type` 会命中 PATH 同名可执行文件，本库是唯一被直接执行的 lib，独立运行时无函数可匹配、PATH 碰撞面真实存在；仅被 source 的 callback.sh 等沿用 `type` 无此问题，不改），且守卫仅 sourced 模式生效——直接执行时若父 shell `export -f` 了同名函数，命中守卫的顶层 `return` 会报错污染 stderr
- 验证：新增 `tests/test_transcript_cli.py` 4 例（绝对/相对路径调用、文件缺失退出码、Codex 持久化格式的 turn_id 切片），全量 176 过；另以真实 Claude transcript 验证 CLI 提取

### Added - 2026-09-07

#### Codex 会话锁冲突自动降级 codex queue 投递

- **现象**：用户在终端/桌面端开着某 Codex 会话时，飞书回复该会话触发的 `codex exec resume` 会因会话已有活跃 writer 失败（`thread-store conflict: thread X already has an active writer`），消息无法送达且只收到错误通知
- **方案**：exec resume 失败且错误匹配锁冲突特征时，降级为 `codex queue --thread <id> --message <prompt>` 把消息投递给运行中的会话（由其消费处理），飞书改发「会话正在其他窗口运行中，消息已加入该会话队列」提示，不再发错误通知与完成通知。锁冲突 ⟺ 有活跃 writer ⟺ 队列有人消费，降级语义自洽；会话已结束时 exec resume 不会锁冲突，主路径不受影响（实测 `codex queue` 对已结束会话同样 exit 0 但消息仅持久化入队、无人消费，故不可作为 resume 主路径）
- **落点**：`AgentAdapter` 新增队列投递能力声明 `supports_queue`（默认 False）+ `CONCURRENT_SESSION_ERROR_MARKERS` 特征表（基类表驱动匹配 `is_concurrent_session_error`，子类只填表；命名只描述错误事实、不携带响应方式）+ `build_queue_command_string()`（默认 None）；CodexAdapter 声明并实现，queue 命令与 exec 路径同构地走 `CODEX_ARGS_TEMPLATE`（wrapper 配置下降级同样可用，默认模板下展开与直拼逐字相同）；降级动作收敛在 callback 侧续聊路径——错误回调处内联降级分支（局部闭包携带本次 prompt/command，锁冲突时先 `try_queue_fallback()` 投递并发 📌，否则走原 `_send_error_notification`）；`_check_and_monitor` 快速失败时借 `notification_handled` 通道让网关静默（同 /compact 快速完成语义），避免与 callback 侧通知重复。降级失败（如 CLI <0.149 无 queue 子命令）回落原错误通知，无需版本特判
- **实测反馈修正**（首版三处）：① 网关侧响应状态分发未识别降级状态，落到"未知的响应状态"兜底发 ⚠️ 与 callback 侧 📌 重复；② `_send_queued_notification` 误清 `skip_next_user_prompt` 标志，导致队列消息被运行中会话消费时 user_prompt hook 把飞书已展示的 prompt 又回显一次——不清该标志，与正常 exec resume 路径共用同一去重机制（stop 通知保留，飞书问的问题在飞书收完成通知）；③ 首版为降级新引入 `on_queued` 回调通道（贯穿 `launch_agent`/`_check_and_monitor`/`_monitor_startup` 三处签名 + 网关新状态分支），复盘后判定过度设计并回退：降级判定与投递不需要新通道，`_monitor_startup` 与网关侧 `feishu/message.py` 完全无改动（后台失败路径网关早已收 processing，本就不会重复发）
- **取舍**：未采用「`exec resume ... || codex queue ...` 纯 shell 兜底」（只需改 codex.py）——`||` 对任何失败都触发，API 报错等场景 prompt 已写入 rollout，再投递即重复；且 queue 成功会让整条命令 exit 0，监控层误判为执行成功
- **已知边界**：① codex queue 异步机制固有——turn 失败无感知（queue 路径没有进程退出码信号源）、终端关闭时消息滞留 `queue_1.sqlite` 下次 resume 补投且时机不可控；② 多消息回显——`skip_next_user_prompt` 为单布尔，锁冲突期间连发多条飞书消息时第二条起会被回显（规避：等 📌 回执后再发下一条；根治需标志改计数，涉及 hook 链路共享状态，另立项）；③ 降级投递跑在异步回调内，`_check_and_monitor` 先于投递结果返回 completed（"callback 负责最终通知"契约的既有形态，queue 失败仍会正确送达原错误通知，不吞错）；④ queue 命令未走 `prepend_env_overrides`（env 快照对不执行 turn 的 queue 无作用点；已兼容 `CODEX_ARGS_TEMPLATE`，wrapper 配置可用）
- **特征匹配收窄**（评审采纳）：只保留精确特征 `already has an active writer`（真实撞锁错误全文取自 `~/.codex/logs_2.sqlite` 实录），弃用宽前缀 `thread-store conflict` 单独匹配——若未来出现非 writer 的 thread-store 冲突（如 store 损坏），误判为锁冲突会把消息投进无消费者的队列静默滞留，破坏「锁冲突 ⟺ 队列有人消费」的自洽性
- **验证**：新增 `tests/test_codex_queue_fallback.py` 16 例（真实错误命中、宽前缀单独出现不命中、prompt 含引号换行的 quoting round-trip、debug 脱敏、能力声明正反例、wrapper 模板组装、try_queue_fallback 四种回落分支与投递成功分支，mock subprocess.run 不真调 CLI），全量 172 过（含 4 例 e2e，非 e2e 为 168）；另以模拟锁冲突错误端到端验证降级真实执行 `codex queue` 且消息落入 `~/.codex/queue_1.sqlite`。代码评审两轮（codex 一轮、另一 agent 一轮）：异步回调时序与"回调内同步≠调用链同步"的契约问题经复核确认，与仓库既有双重 drain 权衡同类，按已知边界留档；特征收窄与补测为第二轮评审采纳项

### Added - 2026-09-04

#### 平台抽象层补全：setup_gateway 注册后初始化钩子

- **背景**：凭据存放形态决定网关侧建 IM 连接的时机——飞书的 APP_ID/SECRET 配在网关 `.env`，启动时即可建客户端；微信的 bot_token 由扫码登录换取、只存在于 callback，网关要等注册送来 im_token 才能建 iLink 客户端。本钩子把初始化时机从「服务启动」推迟到「注册完成」
- **新接口** `IMAdapter.setup_gateway(owner_id)`（默认 no-op——续期路径对所有平台都会走到，飞书不实现属正常）：实现时从 BindingStore 读凭据（唯一真源：授权卡片路径的 binding_params 已被脱敏，从 params 传会在该路径丢凭据）
- **调用点与顺序**：HTTP 侧在 `_complete_registration` 的 upsert 成功后；WS 侧在 ack 落盘成功**且** promote 成功后——promote 必须先于 setup，Long-Poll 收到的消息要经隧道转发，隧道未升级先收会丢消息
- **取舍**：WS 落盘失败仅记日志不阻断 promote（promote 管当前连接的内存态鉴权、链路自洽，落盘失败只影响重启后的恢复且有重注册自愈）；强一致方案（失败通知客户端并断开）记录为免授权启用前 release blocker
- **测试**：`test_direct_registration.py` 补 9 例（默认 no-op、upsert/notify/promote 失败不调、setup 异常不影响注册、promote 先于 setup 的顺序断言）

#### 平台抽象层补全：免授权注册路径（needs_authorization）

- **新接口** `IMAdapter.needs_authorization()`（默认 True）：扫码登录即验证身份的平台返回 False，注册跳过授权卡片，binding_params 服务端直达。返回 False 的平台承担 owner_id 与凭据的归属验证职责（`/cb/check-owner` 反向验证问的是注册方自己提供的 callback URL，恶意 callback 可自答）——契约写入 docstring，启用前置记录于 ROADMAP release blocker
- **HTTP 注册**按「是否需要人工确认」分流：续期与免授权平台走 `_complete_registration` 直发（notify 确认后 upsert 两阶段）
- **WS 侧**抽 `_ws_auth_handshake` 供续期与免授权 direct auth 共用（binding_params 服务端暂存，凭据不经卡片往返）
- **顺带修复**（WS 续期既有缺陷）：`get_auth_secret` 为空时不再用空密钥生成 token（空密钥 token 任何人可伪造），改为关闭连接拒绝注册——与 HTTP 路径检查对齐；这是本批唯一改变飞书行为的点，仅影响密钥缺失的异常配置（从带病静默运行变显式拒绝）
- **测试**：`tests/test_direct_registration.py` 9 例（默认 True、免授权直发/换绑、notify 失败不落盘、飞书路径不变、握手序列、空密钥拒绝）；飞书正常路径行为零变化

#### 平台抽象层补全：im_token 会话凭据链（为免静态密钥平台铺路）

- **背景**：v2 建立的 `IMAdapter` 抽象按「免授权平台接入时再引入」有意推迟了凭据链；现以 wechat-v3 分支为参考消费者补全，接入微信时抽象层可零改动
- **新接口** `IMAdapter.get_im_token()`（可选档，默认空串）：无静态应用密钥的平台（如微信 iLink bot_token）注册时随 binding_params 把会话凭据上送网关，供 `get_auth_secret` 与网关侧 API 客户端使用；飞书不覆盖、全链空转
- **数据链**：`build_binding_params` 经 adapter 附带（非空才并入）→ `extract_binding_params` 提取（首位键，含非字符串类型守卫）→ `binding_store.upsert` 落盘（非空写入 / 未传保留旧值，与 group_* 同语义）
- **卡片脱敏**：授权卡片是发给用户的消息，按钮 value 随卡片明文下发，`_card_safe_binding_params` 在写入 value 前剔除凭据字段（HTTP / WS 两条授权路径共用）
- **测试**：`tests/test_im_token_chain.py` 9 例（组装空转/附带、提取含四种非法类型、落盘写入/保留、卡片脱敏）
- 飞书行为零变化

### Refactored - 2026-09-01

#### 出站 HTTP 超时常量归一（行为零变化）

- `HTTP_TIMEOUT = 10` 此前在 4 个文件各自本地定义（`register` / `callback_client` / `feishu_api` / `auto_register`），统一为 `utils/http_client.DEFAULT_HTTP_TIMEOUT` 并作为 `post_json` 默认值，消除各自漂移的可能。`telemetry` 的 5s 为有意区别（遥测不拖慢主流程）、`permission_mcp` 的 600s 是审批等待超时，均不涉
- 顺带清理 `auto_register.py` 两处 pyflakes 既有告警（unused `List` import、无占位符 f-string）

#### 决策转发内核收口与卡片回调职责归位（行为零变化）

- **决策内核**：`services/callback_client.py` 新增 `forward_decision()`——`/cb/decision` 的传输与 `success/decision/message` 三元组解析收口为单一实现（此前权限审批与问卷回答两处各自手写、逐字重复），toast/卡片/Typing 等呈现语义仍归调用方
- **职责归位**：权限审批决策处理（原 `forward.py` 的 `_forward_permission_request`）迁入 `card_action.py` 并更名 `_handle_permission_decision`，与问卷回答 `_handle_ask_question_answer` 并列——`card_action.py` 完整承载卡片回调业务（总入口分派 → 权限/问卷/表单 → 状态更新），`forward.py` 回归「消息/命令触发的网关→Callback 转发」。此前的归类交叉（按机制 vs 按业务）源于 Issue 1 大文件拆包，`card_action → forward` 的包内横向 import 一并消除
- **验证**：E2E 权限黄金路径真实经过迁移后的函数（4/4），全量单测通过；`forward_decision` 探针验证三元组解析与 None 语义

### Fixed - 2026-09-01

#### 注册通知失败被静默吞掉，notify 失败仍落盘新 token 导致两侧错位

- **现象**：HTTP 回调模式下，网关向 Callback 重发 auth_token 的 `notify_register_callback` 全程吞异常、返回 `None`，调用方无从判断成败；两个调用点（同 callback_url 续期、授权卡片批准）在 notify 失败后仍无条件落盘新 token——网关持新 token、Callback 持旧 token，此后所有 `/cb/*` 转发 401。授权卡片批准分支另有假成功：先落盘后 notify，失败仍渲染绿色「✓ 已授权」
- **修复**：`notify_register_callback` 改返回 `-> bool`（400 业务拒绝与网络异常均返回 False）；两个调用点改为 notify → 确认 → upsert，notify 失败即跳过落盘（两侧保持旧 token 一致，残留错位由下次重启重注册自愈）；授权卡片分支补 store 前置确认（不可用则不发起 notify，避免 Callback 单侧持 token），`upsert()` 返回值不再丢弃。四处失败响应收敛为 `_fail()` 辅助函数，颜色语义固定（yellow = 可重试的操作性失败、red = 需管理员介入的配置/存储故障），此前 `FEISHU_APP_SECRET` 缺失只弹 toast 不更新卡片的漏网一并补上
- **取舍**：评估后未引入同 URL 续期的幂等重放与批准串行锁——notify 与 `/cb/*` 转发同向，该方向持续不通时 HTTP 模式整体不可用，为模糊场景（响应丢失、卡片重投交错）叠加机制成本高于收益（详见 TODO 留档）
- **测试**：新增 `tests/test_register_two_phase.py` 8 例，覆盖续期 notify 成功/失败/upsert 失败、授权批准成功/黄卡/红卡/配置缺失/store 前置拦截

### Fixed - 2026-08-31

#### 响应中未知 agent_type 炸掉网关通知线程

- **现象**：`message.py` 渲染通知/卡片时直接 `get_agent_adapter(agent_type or None).display_name`，而 `get_agent_adapter` 对非 `VALID_AGENTS` 的值抛 `ValueError`。`agent_type` 来自 callback 响应或历史 session 记录，跨版本可能带非白名单值；该调用点在后台通知线程里，异常不被 HTTPError/URLError 捕获，线程死亡、用户收不到任何通知（空值走 `DEFAULT_AGENT`，已有白名单兜底，不受影响）
- **修复**：`agents` 新增 `get_agent_display_name(agent_type, default='Agent')`，非白名单值降级为通用名并记 warning；`message.py` 两处取产品名（会话结果通知、"正在创建会话"卡片）统一改调它——此前只有前者被发现，后者是同形态的漏网

### Fixed - 2026-08-30

#### 服务重启继承 per-prompt 环境变量，卡片串到别的群

- **现象**：从飞书私聊 `/new` 拉起的新会话，权限审批卡片发到了另一个会话所在的群
- **根因**：`launch_agent` 向 agent 子进程注入的 `CODE_ANYWHERE_MESSAGE_ID` / `CODE_ANYWHERE_SENDER_ID` 是 per-prompt 值。若在 agent 会话内重启服务（如让 agent 跑 `./setup.sh restart`），server 会从该会话的 shell 继承这两个变量并停留在 `os.environ` 中；而注入是条件式的（`if message_id:`），P2P `/new` 按设计清空 `message_id`（见 `64527e8`）时不覆盖，继承来的脏值就原样传给了新会话，hook 据此把卡片 reply 到了旧会话的消息上，也就落进了旧会话的群
- **触发条件**：需要「会话内重启服务」与「message_id 为空的启动路径（P2P `/new` 建新群）」两个条件同时满足，因此此前未暴露
- **修复**：`launch_agent` 注入前无条件 `env.pop` 这两个变量，切断继承。收口在注入点：写入与清除同处一地，新增 per-prompt 变量时不会漏（server 启动侧无从感知该注入哪些变量，不做对称处理）

### Refactored - 2026-08-29

#### Python Server 层抽象出 IM 平台适配层（platforms/），业务层去平台化

- **背景**：与 Shell 层同源的问题——`handlers/feishu` 各自重复挖掘飞书事件 JSON、`services` 层直读平台报文、注册/授权/出站散落 `FEISHU_*` 直读，接入第二个 IM 平台需要改每个消费方。本条为 Python 侧收口（Shell 侧见 2026-08-09 条目），正常链路**零行为变化**（差异清单见下）
- **新增 `platforms/` 包**：`IMAdapter` 抽象（接口按强制力分档：必备 / 条件必备 / 可选 / 能力混入）+ `get_im_adapter()` 工厂（按 `IM_PLATFORM` 实例化，默认 feishu）；入站事件中立模型 `IMEvent`（消息/卡片共用一结构，kind 区分，`raw` 只读保留）；`feishu_adapter.py` 为飞书实现
- **五条通路收口**：生命周期（`initialize_runtime` / `shutdown_runtime` / `cleanup_expired_data`）；Callback 侧出站（`cb_*` 系列，单机直发/经网关由 adapter 内部决定）；注册授权（`start_authorization` / `start_ws_authorization` / `get_auth_secret` / `default_binding_params`，授权的飞书形态拆出 `handlers/feishu/authorization.py`，`register.py` 1282 → 363 行只留平台无关编排）；入站事件（`parse_event` 解析为 `IMEvent`，消息/卡片/命令/审计日志/`SessionFacade` 全链路只读事件属性）；群聊（`GroupCapable` 混入 + `services/group_maintenance.py` 平台无关编排）
- **传输层中立模块**：`services/callback_client.py`（网关→Callback，WS 隧道/HTTP 双通道 + 注册通知）与 `gateway_client.py`（Callback→网关）对称成对，双向反向依赖消除
- **路由层去平台化**：`http_handler` 硬编码的四条 `/gw/feishu/*` 分支改为由 `adapter.gateway_routes()` 声明端点表，路由层只做统一 owner 鉴权后分发；事件回调兜底改调 `adapter.handle_inbound_event`，`http_handler.py` 对飞书零引用
- **隐式通道消灭**：`event['_effective_binding']`、`message['plain_text']`、`message['is_at_bot']` 三条 raw dict 隐式通道删除，binding 沿调用链显式传参
- **附带性能净收益**：命令路径 3 次 binding 查询（每次全量读盘）收敛为 1 次
- **长连接注入**：`start_feishu_longpoll` 的 `event_handler` 改必传，`feishu_longpoll.py` 成为纯 SDK 封装、对 `handlers` 零依赖
- **新增平台的改动面**：实现 `<platform>_adapter.py`（按能力混入 `GroupCapable`）+ 工厂注册一行，业务层零改动
- **配置键归化**（随 `365e8d1` / `b68362b`）：`FEISHU_GATEWAY_URL` → `GATEWAY_URL`、连接方式导出符号 → `GATEWAY_MODE`——网关地址由部署拓扑决定、与 IM 平台无关；旧键继续生效（两者都配时新键优先），Shell 与 Python 两侧同步解析
- **已知微小差异**（均为诊断级或错误路径，正常链路无用户可见变化）：sender 缺 `user_id` 时回退 `open_id`（卡片路径及 `/new`、`/reply`、默认聊天目录三处消息路径，stop 卡片 @ 对象随之可命中）；单机直发抛异常不再回落本地网关重试（单机下重试必然同样失败，失败串变为原始异常串）；网关代发错误串 `no feishu service available` → `no gateway configured`；Typing 网关代发失败由静默改为 warning；`parse_event` 先于 token 校验执行（未验签请求也会跑一遍解析，仅 CPU 面、无副作用）；长连接异常日志文案与若干日志格式变化。收尾复查修正：webhook 重复告警、网关响应异常兜底范围、owner 读取经 adapter、注册默认值组装去重（`default_binding_params` + 共享 `build_binding_params()`）
- **等价性验证**：`parse_event` 与收口前逐字段等价基线（`tests/test_feishu_event_parse.py`，含变异测试验证测试网有效）；消息/卡片/session 路由/审计日志各场景与改造前逐项对照一致；单测 90 → 144

### Fixed - 2026-08-15

#### reply_to 指向不可用消息时整条通知丢失

- **背景**：hook 透传的 `reply_to`（`CODE_ANYWHERE_MESSAGE_ID` 或 `last_message_id`）可能指向本网关不可用的消息——网关切换后跨租户、消息已被撤回等。这类 ID 走 reply API 必然失败，且失败后没有降级路径，导致权限卡片、完成通知等整条消息丢失
- **修复**：`FeishuAPIService` 新增 `reply_or_send_card / reply_or_send_text / reply_or_send_post` 封装，reply 失败时记录 warning 并降级为按 `receive_id` 发送新消息。全部 12 处 `if reply_to: reply_xxx else: send_xxx` 分支统一收敛到该封装：`/gw/feishu/send`（card/text/post 及卡片失败的文本降级，4 处）、网关内部通知（`_send_text_message`、目录选择/帮助/状态/群列表/静音卡片，6 处）、callback 侧 outbound（`reply_feishu_text` / `reply_feishu_markdown` 单机路径，2 处）
- **降级形态**：降级消息不丢，但会脱离线程关联、直接出现在群聊主界面——原 reply 带 `reply_in_thread=True`（收进话题、不刷群聊）的场景，降级后会刷到主界面，权限审批卡片这类形态变化明显。这是 send 新消息没有话题概念的固有限制，不做进一步补偿
- **取舍**：以真实 API 结果为准而非本地 `MessageSessionStore` 预判——store 过期/被清不代表消息不可回复，误判会把本可成功的 reply 降级。代价是坏场景下多一次注定失败的 API 调用，及 reply 超时但服务端实际成功时极小概率的重复消息

#### 服务优雅关闭在 stop/restart 路径下不生效

- **背景**：`main.py` 只捕获 KeyboardInterrupt（SIGINT），而 `start-server.sh` 停服务用的是 `kill`（SIGTERM）。Python 默认对 SIGTERM 直接终止进程、不解栈不执行 finally，因此 `./setup.sh stop/restart` 时 WS 关闭通知、`stop_ws_tunnel_client`、飞书长连接停止全都不会执行——此前这类「优雅关闭」日志一条都没出现过。另有两处叠加缺陷：`stop_feishu_longpoll` 位于 `_shutdown_ws_connections` 尾部，纯网关部署（无 WS 连接）时被提前 return 挡住，长连接漏关；`stop_ws_tunnel_client` 同样被挡住，分离部署的 Callback（只有出站隧道）也漏关
- **修复**：注册 SIGTERM handler 转成 KeyboardInterrupt 复用同一退出路径；关闭逻辑收进 `_graceful_shutdown`（每步独立 try、清理期间忽略后续 SIGTERM、HTTP 服务用 `server_close` 而非会死锁的 `shutdown`）；初始化主体抽成 `_run_server`，try/finally 覆盖全程；关闭动作拆为通知入站连接 / 停出站隧道 / 停长连接三个独立步骤
- **顺带**：长连接停止的 join 超时 5s → 2s（lark SDK 内部连接常无法被 close 打断，线程要等满超时；它是 daemon 线程，进程退出即回收，等更久无收益）；`start-server.sh` 停止等待窗口 5s → 15s（正常关闭约 3.5s，窗口为异常路径的 join 超时留余量），停止等待改为逐秒输出进度点，按结果输出 `done.` / `timeout.`
- **实测**：修复前 SIGTERM 下无任何 shutdown 日志；修复后 restart 可见完整关闭链（通知 WS → 隧道客户端停止 → 长连接停止，约 3.5s），对端收到通知后 `will reconnect immediately`（否则按 1~60s 指数退避重连，恢复窗口拉长一个数量级）

### Changed - 2026-08-15

#### 服务文案更正：Callback Server 命名与过时的脚本引用

- 服务实际承载 20+ 路由（会话管理、Agent 启停、目录、通知配置、群聊），权限审批只是其一，`Permission Callback Server` 命名以偏概全。统一改为 `Callback Server`，与既有 `/cb/*` 路由前缀、`CALLBACK_SERVER_PORT` 配置键、`log/callback/` 目录自洽
- 修正 7 处对早已不存在的 `hooks/permission-notify.sh` 的引用（实际为 `hooks/permission.sh`）；`main.py` 模块 docstring 的功能描述同步改为如实反映服务职责，权限流程降为其中一节

### Refactored - 2026-08-09

#### Shell Hook 层抽象出 IM 平台中间层，飞书实现下沉

- **背景**：三个 Hook 脚本直读 `FEISHU_SEND_MODE` / `FEISHU_WEBHOOK_URL` / `FEISHU_OWNER_ID`，直接调 `build_permission_card` / `build_stop_card` / `send_feishu_card` / `_resolve_chat_id`，「与后端通信」「与飞书通信」两件事完全缠在一起。接入第二个 IM 平台需要改动每个 Hook
- **新增 `src/lib/callback.sh`**：从 `feishu.sh` 抽出与 IM 平台无关的 Callback 后端客户端——HTTP 请求（`do_curl_post` / `do_callback_post`）、凭证（`get_auth_token`）、网关地址解析（`get_gateway_url`）、会话查询与上报（`query_chat_id` / `check_skip_user_prompt` / `capture_session_env`）、Agent 展示信息，以及 `MUTED_SENTINEL` / `HTTP_TIMEOUT` / `CALLBACK_SERVER_URL` 等常量。搬移时函数体逐字节不变
- **新增 `src/lib/im.sh`**：Hook 与平台之间的唯一接口层。读 `IM_PLATFORM`（默认 feishu）加载 `callback.sh` + 对应平台实现，对外暴露 `im_channel_ready` / `im_get_owner_id` / `get_chat_id` / `send_user_prompt_notification` / `send_permission_notification` / `send_ask_question_notification` / `send_stop_notification`。未知平台 fail-fast 并同时输出 stderr（`log_error` 只写日志文件，仅靠它会导致配置错误后所有 Hook 静默失效）
- **飞书实现下沉**：`feishu.sh` 新增 `_feishu_send_*` 系列承接卡片构建与发送，`build_response_elements` 从 `stop.sh` 迁入。三个 Hook 不再出现任何飞书标识
- **策略与渲染分离**：`_build_at_user_tag` 拆为 `resolve_at_target`（判定该 @ 谁，5 级优先级，平台无关）+ 飞书 at 标签渲染；`build_response_elements` 拆为 `build_response_content`（按长度截断 texts、标记 truncated）+ 卡片元素渲染。`STOP_MESSAGE_MAX_LENGTH` 随之只出现在 `stop.sh`，与 `STOP_THINKING_MAX_LENGTH` 对称
- **命名对齐**：`callback.sh` 12 个被跨文件调用的函数去掉 `_` 前缀，符合仓内既有约定（无 `_` = 模块公开 API）；`_get_chat_id` 与 `im.sh` 的 `get_chat_id` 派发入口撞名会递归，改名为 `query_chat_id`
- **新增平台的改动面**：新建 `src/lib/<platform>.sh` 实现 `_<platform>_*` 系列，在 `im.sh` 各 `case` 注册，Hook 脚本零改动
- **配置**：新增 `IM_PLATFORM`（默认 feishu，当前仅支持 feishu）
- **等价性**：逐条通路与改造前基线比对——permission 5 场景（交互/muted/降级/AskUserQuestion/questions 为空）、stop 5 场景（正常/muted/空 transcript/禁用 thinking/超长截断）、user_prompt 3 场景，落到假网关的请求序列与 payload 逐字节一致；at 判定 13 种优先级组合、截断与渲染 11 组用例 × jq/python3 双解析路径分别比对一致；全程单测 90/90、E2E 4/4

### Fixed - 2026-08-09

#### stop 通知的 muted 会话漏拦与卡片会话定位错误

- **背景**：`SESSION_ID` 原从 `response_json` 派生（`extract_response` 的产物），与 Stop 事件自带的 session_id 冗余；transcript 提取失败时 `SESSION_ID` 为空，导致其后的 mute 检查整块被跳过
- **修复**：`SESSION_ID` 直接取自 Stop 事件输入，与 `permission.sh` / `user_prompt.sh` 写法对齐，删除 `INPUT_SESSION_ID` 与 response_json 派生两处冗余。muted 会话现在无论 transcript 是否提取成功都被正确拦截；空响应时的兜底卡片也不再带着空 session/chat 发出（原先无法投递到正确会话）
- **顺带**：mute 检查前移到 `extract_response` 之前，muted 时省掉 transcript 读取与 jq/python 解析

### Refactored - 2026-08-03

#### Claude / Codex hook 配置逻辑合并到 JsonHookConfigurator 基类

- **背景**：两个 configurator 的 `configure()` 各 122 行，其中 90 行逐字相同（73%），差异只有配置文件位置、界面标题和平台特有动作。拷贝已经开始分叉——查找本项目 hook 时外层循环的提前退出只有 Codex 侧有，Claude 侧漏了，导致同一事件下有多个匹配条目时一个取首个、一个取末个
- **重构**：抽出 `JsonHookConfigurator` 基类承载共用流程（两者 hook 配置 schema 一致），子类只填三个差异点：`SECTION_TITLE`、`_before_write()`、`_after_write()`。`ClaudeHookConfigurator` 仅剩 1 行，`CodexHookConfigurator` 保留迁移清理与信任提示两个钩子
- **顺带**：`configure()` 从 122 行降到 38 行，检测/合并/超时确认拆为 `_merge_hooks`、`_resolve_timeout` 等方法，均在项目 50 行约束内；上述行为分歧统一为「取首个匹配」
- **等价性**：重构前后并排跑 Claude/Codex × 6 组场景（新建、追加共存、无需变更、超时确认更新、超时跳过、同事件多条目），写出的 JSON 与终端输出序列 12/12 逐字节一致

### Changed - 2026-08-02

#### Codex hook 配置改用独立的 hooks.json，不再写入 config.toml

- **背景**：原 `CodexHookConfigurator` 把 hook 以 inline `[hooks]` 写进 `~/.codex/config.toml`，且每次 init 无条件清空文件里所有 `[[hooks.*]]` 段后整体重写——用户已有的其他 hook 被静默清空，零冲突检测
- **改为**：按官方 [Hooks guide](https://developers.openai.com/codex/hooks) 写入独立的 `~/.codex/hooks.json`，与 Claude 侧 `settings.json` 沿用同一套 JSON 检测/追加逻辑（schema 一致）；不再往 `config.toml` 写入任何 hook，用户其他 Codex 配置零风险，已有其他 hook 时追加本项目 hook 与之共存
- **timeout**：Codex hook handler 支持 `timeout`（秒，默认 600），保留 `PermissionRequest` 的 `timeout = 服务端超时+60`；与 Claude 一致，不一致时弹确认更新
- **旧版残留迁移**：老用户 `config.toml` 里已写入的 `[[hooks.*]]` 段若不清理，会与 `hooks.json` 同时生效导致 hook 重复触发。init 时按 `[[hooks.EVENT.hooks]]` 子条目逐个判定，只移除 `command` 指向本项目脚本的子条目——同一事件段下可并存本项目和用户自己的 hook，删除粒度必须下沉到子条目；某事件段的子条目被全部移除时才连同段头一起丢弃。其余配置段与用户自己的 hook 原样保留；无从判定归属的段（不含 `command` 行、`command` 被注释）一律保留。单括号 `[hooks.state]`（Codex 自己维护的 hook 信任状态）按普通配置段处理，不受清理影响
- **信任审查**：Codex 非托管 hook 不会自动运行，配置变更后提示用户重启 Codex 并在 `/hooks` 里信任本项目 hook
- **文档同步**：README、QUICKSTART、Codex 测试用例，以及 `agent-adapter`、`permission-notify` 两份 spec 中的 Codex hook 配置路径与格式示例一并更新为 `hooks.json`

### Fixed - 2026-08-01

#### setup.sh init 配置 Claude hook 不再覆盖用户已有的其他 hook

- **背景**：`settings.json` 中同一事件（如 `PermissionRequest`）本就支持挂多个 hook 共存。但 `ClaudeHookConfigurator` 检测到事件已有其他 hook 时弹「是否覆盖」确认，用户选「覆盖」后是 `config['hooks'][event] = desired` 整体替换，会把用户已有的其他 hook 整个丢掉
- **修复**：改为「追加」语义——保留现有 hook 条目，把本项目 `hook-router.sh` 追加进同一事件的数组与之共存。追加是**非破坏**操作（不碰用户已有配置），故无需用户确认，自动追加即可；与「事件不存在时直接添加」同等处理
- **范围**：仅 `ClaudeHookConfigurator`（settings.json）。`CodexHookConfigurator`（config.toml）仍是无条件清空所有 `[[hooks.*]]` 段后整体重写，待后续按相同思路改造

### Added - 2026-08-01

#### 群聊 prompt 前缀改为按配置组合，新增 FEISHU_GROUP_PREFIX_CHAT_ID

- **背景**：原前缀只加给协作者（`[来自群成员 xxx]`），owner 发言不带前缀，Agent 无法区分群内说话人；但前缀是对用户 prompt 的侵入，不该无条件添加，故拆成两个开关由用户决定
- **新增 `FEISHU_GROUP_PREFIX_CHAT_ID`**（per-user，默认 false，仅 group 模式生效）：控制是否附加群 ID。群 ID 在会话内恒定，仅在需要 Agent 识别来源群时开启
- **`FEISHU_GROUP_ALLOW_COWORK` 决定是否附加发送者 ID**（不区分 owner 与协作者），并在 `setup.sh init` 的选项 hint 中提示该副作用
- **两开关组合**：仅群 ID → `[来自群 oc_xxx]`；仅协作 → `[来自群成员 ou_xxx]`；同开 → `[来自群 oc_xxx 成员 ou_xxx]`；都关则无前缀。Agent 斜杠命令始终不加前缀，避免破坏解析
- **配置链路**：`config.py` 默认值 → `main.py`/`auto_register.py` 组装 → `extract_binding_params()` 提取 → `BindingStore.upsert()` 存储（None=保留旧值）→ `feishu` 侧按 binding 读取；`setup.sh init` 中并入"群聊配置"项
- **顺带补全文档**：`BindingStore` 绑定结构注释补上此前遗漏的 `group_allow_cowork`，并说明运行时注入的 `_collaborator_user_id`/`_original_binding`；`handle_group_card_action` 参数列表补上 `group_allow_cowork`

### Fixed - 2026-07-29

#### setup.sh init 检测超时被误判为"命令不支持 --print"

- **现象**：配置自定义 agent 命令时，若 `cmd --print` 迟迟不返回（shell 初始化重、CLI 冷启动慢、包装脚本先做鉴权），会被判定为不支持 `--print`，进而被推进模板配置流程
- **根因**：`run_in_user_shell` 用 `except Exception` 把 `TimeoutExpired` 和"shell 起不来"一并吞成 `None`，调用方见 `None` 即返回 False。方向恰好反了——不认识 `--print` 的 CLI 毫秒级就报错退出，跑满超时反而说明参数已被接受
- **修复**：`TimeoutExpired` 改为向上抛，由调用方按语义处理——两个参数探测按"支持"处理并提示用户，`_check_agent_commands` 取版本号超时则退化为只显示路径；探测超时同时从 10 秒收到 5 秒

### Fixed - 2026-07-28

#### 用户 ~/.bashrc 有 echo 时，MCP 权限审批的 allow 被反转成 deny

- **现象**：飞书卡片点"允许"后，终端里工具调用却显示 `Error: Invalid JSON: Expecting value: line 1 column 1 (char 0)`，命令并未执行。链路上决策已正确回传，只在最后一步解析时丢失
- **根因**：`parse_hook_output` 直接对整段 stdout 做 `json.loads`，假设其中只有 hook 的 JSON。而 `-ic` 会完整加载 `~/.bashrc`，其中无条件的 `echo`（欢迎语、conda/nvm 提示等）会打在 JSON 前面，解析必然失败并返回 deny。`-lc` 时代不读 `.bashrc` 故不触发，改用 `-ic` 后暴露；zsh 用户一直走 `-ic`，一直存在此风险
- **修复**：改用 `JSONDecoder.raw_decode` 从每个 `{` 处试探解析，取第一个带 decision 的对象。raw_decode 只取一个完整 JSON 值、忽略其后内容，故前缀污染、尾部污染（rc 的 `trap EXIT`）、与 JSON 挤在同一行的污染（`echo -n`）均可兼容，也不依赖"污染是整行的"这一假设；`updatedInput` 分支的多行 pretty JSON 同样适用

### Fixed - 2026-07-27

#### agent 失败通知丢失 stdout 里的真实错误

- **根因**：`_build_error_msg` 按"stderr 优先、否则 stdout"二选一取值，而 claude -p 等 CLI 把 API Error 等真实失败原因打到 stdout、把启动诊断打到 stderr（如设 `ANTHROPIC_AUTH_TOKEN` 时每次必打的 `claude.ai connectors are disabled`）。只要 stderr 有任何一行常态输出，stdout 就被整体丢弃；上一版的 `strip_shell_noise` 只覆盖 shell 自身噪音，治不了 agent CLI 的常态警告
- **修复**：改为两者合并——stdout 在前（执行结果最关键），去噪后的 stderr 在后（诊断作为上下文），都为空时用兜底文案。正确性不再依赖噪音过滤清单的完备性，新增 agent 打什么警告都不会再掩盖 stdout

### Fixed - 2026-07-26

#### bash 用户 ~/.bashrc 函数/别名在子进程不生效（claude 包装函数被误判为不支持 --print）

- **根因**：bash 走 `-lc`（非交互 login shell），`~/.bashrc` 的非交互早退保护（`case $- in *i*) ;; *) return;; esac`）直接 `return`，用户自定义函数/别名（如把 `claude` 包装成函数）不加载，子进程里命令找不到（exit 127），依赖检测误判为"不支持 --print"。zsh 一直用 `-ic` 无此问题
- **修复**：`build_shell_cmd`、`DependencyChecker.run_in_user_shell` 与 `install.sh` 的 `_check_claude_command` 统一把 bash 从 `-lc` 改为 `-ic`，`~/.bashrc` 完整加载（此前 `install.sh --check` 对 bash 用户同样会误报 "claude: 未找到"）
- **配套 start_new_session**：`-ic` 会抢占终端前台组挂起父进程（SIGTTIN/SIGTTOU），`setup_init.py`、`permission_mcp.py` 的子进程调用补 `start_new_session=True`（`agents/__init__.py` 本就有）
- **取舍**：`-ic` 不再加载 login profile（`~/.bash_profile` / `~/.profile`）。子进程继承服务进程的环境变量，`build_shell_cmd` 侧另有 PATH 显式注入，正常从终端启动服务不受影响；若改由 systemd 等非终端方式拉起服务，只写在 profile 里的变量需自行注入

#### 子进程错误信息被 -ic 无 tty 诊断噪音掩盖

- **根因**：`-ic` 经 subprocess 启动（无控制终端）时 `tcsetpgrp` 失败，shell 向 stderr 输出 `cannot set terminal process group` / `no job control in this shell` 两行无害诊断。这些噪音占据 stderr，`_build_error_msg` 与 permission deny 回执按"stderr 优先"取值时掩盖了真实失败原因（常在 stdout）。用户自己在终端执行同样命令不会出现——其 shell 早已完成 job control 初始化；给子进程分配 pty 可从源头消除，但与 `start_new_session` 脱离控制终端的诉求互斥，故只能事后过滤
- **修复**：`utils/shell.py` 新增 `strip_shell_noise` 过滤上述无害 stderr 行（仅限 shell 自身产生的通用噪音，不含各 agent CLI 特有警告）；两处错误信息取值前先去噪——`_build_error_msg` 去噪后为空则 fallback 到 stdout 的真实错误，permission deny 回执去噪后为空则回落到兜底文案（不再把噪音当 deny 原因）

### Fixed - 2026-07-20

#### 修复非 group 模式下 session 缺失 project_dir/agent_type 字段

- **根因**：`_resolve_chat_id` 在非 group 模式下跳过 `_ensure_chat` 调用（"避免无用 HTTP 请求"），导致 session 从未被主动创建；后续 `set_last_message_id` 被动创建的记录只有 `last_message_id` + `updated_at`，缺失 `project_dir`/`agent_type`
- **Shell 侧**：`_resolve_chat_id` 去掉 `if [ "$session_mode" = "group" ]` 守卫，所有模式均调用 `_ensure_chat`，确保 session 在发卡片前已创建
- **Python 侧**：`do_ensure_chat` 新增非 group 分支——session 不存在时 `save` 创建带 `project_dir`/`agent_type` 的记录（chat_id 为空），session 已存在则直接返回

### Added - 2026-07-01

#### 群聊协作模式下 stop 卡片自动 at prompt 发送者

- 群内多用户协作时，stop 卡片优先 at 触发本次 prompt 的发送者（提问的人），而非 `/notify at` 配置的固定对象
- 通过 `launch_agent` 把发送者 user_id 注入 `CODE_ANYWHERE_SENDER_ID`，`hook-router.sh` 捕获并 export 为 `SENDER_USER_ID`，`build_stop_card` 调用 `_build_at_user_tag` 时传入
- `_build_at_user_tag` 加可选 `sender_id` 参数，新优先级：`/notify at off` > 时间窗口外 > sender > config（self/all/`<id>`） > 默认 owner
- 权限审批卡片、AskUserQuestion 卡片**保持原状**（at owner），因为审批决策权只属于 owner（协作者点击按钮会被拒绝）
- 终端发起的 prompt 无 sender，自动走 config/默认 fallback，行为不变

### Fixed - 2026-06-30

#### 修复 P2P /new + group 模式下 stop 卡片跨 chat reply

- 上一轮"env 注入 message_id 作 reply_to"的修复在 P2P /new + group 模式下产生副作用——注入的 `CODE_ANYWHERE_MESSAGE_ID` 是 P2P 里的 `/new` 消息 ID，但 agent 实际跑在 callback 新建的群，stop 卡片发到新群时 reply_to 跨 chat（飞书会拒绝或忽略）
- `handle_new_session` 在 P2P /new 建群分支清空 `message_id`，使 `launch_agent` 不注入环境变量，hook fallback 查 `last_message_id`（由 hook 同步的 prompt 消息回写），从而正确 reply 到新群内的消息

#### 修复排队 drain 场景下的回复链竞态

- **根因**：排队 drain 场景下，`last_message_id` 有两个并发写入者且无时序保护——stop hook（Agent 子进程，异步慢：extract transcript + 重试 + HTTP 经 `/gw/feishu/send` 回写）发完 stop 卡片后，把它改为该卡片的 ID；callback drain（监控线程，同步快）弹出队首排队指令时，把它改为该指令对应的用户消息 ID。设用户消息为 Q（Question）、stop 卡片为 A（Answer），典型时序：用户发 Q1 → Agent 跑 → 用户发 Q2（排队）→ Q1 完成触发 drain Q2 与 stop hook 发 A1 两条并发路径 → drain 先写 `last_message_id=Q2`，stop hook 的 HTTP 后到达覆盖成 A1 → Q2 完成时 stop hook 据此发 A2，回复到了 A1 下（而非 Q2）；`/gw/feishu/send` 内部的 `remove_reaction(reply_to, 'Typing')` 也跟错目标，导致 Typing 表情残留
- **核心改动**：`launch_agent` 把 `message_id` 注入子进程环境变量 `CODE_ANYWHERE_MESSAGE_ID`；`hook-router.sh` 统一捕获并导出为 `REPLY_TO_MSG_ID`；stop hook 与 permission hook 改用此值作为卡片 `reply_to`，断开对共享 `last_message_id` 的读依赖
- **`send_feishu_card` 通用化**：支持 `options.reply_to` 透传，优先用调用方传入值，空则 fallback 查 `last_message_id`（兼容终端发起、无飞书消息上下文的场景）
- **drain 不再写 `last_message_id`**：`_execute_queued_prompt` 保留 `add_feishu_typing`，移除 `set_last_message_id` 调用——`last_message_id` 的读依赖已断开，此写入失去意义且会误导后人
- **顺手补齐 permission.sh**：权限审批卡片与 stop 卡片走同一条 reply 路径，消除原代码中权限卡片回复到上一条 stop 卡片的同类竞态。同一 Agent 执行内触发多次权限审批时，多张卡片现在都回复到当前用户消息下（旧版会回复到上一张 permission 卡片，因为 last_message_id 被网关回写）
- **保留**：网关 `/gw/feishu/send` 对 `last_message_id` 的无条件回写（仍服务 `user_prompt.sh` 终端转发场景）；网关 processing 分支把 `last_message_id` 设为当前用户消息 ID（用户发新消息即推进回复基准的正确语义）

### Fixed - 2026-06-29

#### /stop 终止进程组 + 监控线程重构

- **修复 /stop 残留错误通知**：原 `os.kill(pid, SIGTERM)` 仅杀 wrapper shell（如 `bash -lc "claude ..."`），agent 子进程变孤儿继续运行，导致监控线程 drain 阻塞在 pipe 上 + 孤儿进程后续触发 Stop hook 产生 `code=-15` 错误通知。`Popen` 改用 `start_new_session=True`（子进程为新进程组 leader，PID == PGID），`_kill_process` 改用 `os.killpg` 杀整个进程组
- **`_is_pid_alive` 配套升级为 `os.killpg(pid, 0)`**：避免 wrapper shell 意外退出但 agent 子进程仍在跑时误判会话空闲，导致并发启动新 agent 引发写入冲突
- **修复 `_check_and_monitor` 的 pipe 数据丢失**：原 `proc.communicate(timeout=...)` 超时时会丢失已消费的 pipe 数据，改用 `proc.wait(timeout=...)` + 手动读取，超时后 pipe 数据完整保留给 `_monitor_startup` 的 drain 线程
- **合并 `_monitor_startup` 与 `_monitor_detached`**：消除"启动阶段无 drain、detached 阶段才启动"的职责割裂，drain 启动时机统一；变量名从 `*_tail` 改为 `*_content`（语义更准确，已非仅"尾部"）

### Added - 2026-06-24

#### Agent 指令队列机制 + `/stop` 命令

- 新增指令队列：同一会话有 Agent 进程运行时，后续指令自动排队（最多 5 条），当前任务完成后按序执行，避免并发写入同一 agent 会话
- 新增 `/stop` 命令：终止当前会话中正在运行的 Agent 进程并清空排队指令，协作者也可使用
- 排队通知：指令入队时通知用户队列位置（"⏳ 指令已排队（第 N 位），前序任务结束后自动执行"），且不更新 `last_message_id`，避免前序任务完成通知错误回复到排队通知上
- 队列 drain 出队执行时，给用户原始消息补 Typing 表情，并将 `last_message_id` 切换到该消息，确保完成通知回复到正确的用户问题
- 基于 `SessionChatStore` 扩展实现，新增 `running_pid`、`pending_prompts`、`stopped` 字段，PID 存活检测自愈死进程
- 新增 `/cb/agent/stop` Callback 路由与 `/gw/feishu/add-reaction` 网关路由（用于 callback 端给消息加 Typing 表情，兼容单机/分离部署）
- 服务重启时自动清理残留的运行时状态（`running_pid`、`pending_prompts`、`stopped`），避免队列死锁

### Changed - 2026-06-24

#### 飞书消息内容解析重构与 @提及 修复

- 新增 `handlers/feishu/content.py`，将消息内容解析（text/post）和 @提及 解析从 `__init__.py` 中拆出，统一入口 `extract_message_text()` + `build_mention_resolution()`
- **修复 @提及 处理 bug**：旧代码 `_AT_USER_PATTERN` 无脑删除 `@_user_1`，无论它是 bot 还是人。现在通过 `build_mention_resolution()` 精确识别：bot 提及删除，人员提及替换为 `@name(user_id)`（如 `@张三(abc123)`），让 agent 能识别具体是谁，且 user_id 与群聊协作者前缀 `[来自群成员 user_id]` 对齐
- 增强 post 富文本解析：支持标题、超链接（转 markdown）、代码块（带语言标识）、@提及；修复代码块尾部多余换行
- 消息日志记录从 `__init__.py` 内联逻辑迁移到 `utils._log_message_event()`，日志器懒加载逻辑内聚
- 移除 `_is_at_bot()` 函数和 `_AT_USER_PATTERN` 常量，bot 识别逻辑合并到 `build_mention_resolution()` 中

### Changed - 2026-06-21

#### runtime 目录与 .env 路径支持外置

- `runtime/` 目录路径支持通过 `RUNTIME_DIR` 覆盖（`main.py`，默认仍为项目根下 `runtime/`），便于将运行时状态写到项目外
- `.env` 文件路径支持通过 `CODE_ANYWHERE_ENV_FILE` 覆盖（`config.py` 与 `core.sh` 跨语言对称，默认仍为项目根下 `.env`）；该变量是「读哪个 .env」的引导开关，故只从进程环境读取、不从 .env 自身读，并用项目名前缀避免与其它仓库的通用变量名（如 `ENV_FILE`）撞名
- 两项默认行为不变、生产零副作用，主要服务于让回调服务可在隔离的临时目录中运行（端到端测试隔离的前置能力）

### Added - 2026-06-20

#### `/groups dissolve idle <天数>`：按空闲天数解散群聊

- 新增子命令 `/groups dissolve idle <N>`，直接解散空闲（超过 N 天未活跃）的群聊，避免手动逐个挑序号
- 输入即执行，与其它 `/groups dissolve` 子命令（按序号 / all / 目录）行为一致；`/groups` 卡片已逐目录展示空闲时长，且该指令本身表意明确，故不做二次确认
- 空闲判定（`now - last_active_at >= 天数 * 86400`，无 `last_active_at` 时回退 `created_at`）抽成 `find_idle_group_chats()`，自动解散（`main.py`）与本指令共用
- `find_idle_group_chats()` 设计为纯过滤器：`owner_chats`（群列表）与 `now`（判定时刻）由调用方必传，函数内不自取，避免重复读 group_chat 文件（`JsonStore._load` 无缓存）。定时清理（`_cleanup_group_chats`）外层 `get_all()` 已拿全量、逐 owner 复用 `bucket.values()`，并对全 owner 共用同一 `now` 快照；手动指令（`_dissolve_groups`）顶部本就 `get_chats_by_owner()` 过，直接复用同一份。两条路径都不重复读盘

### Changed - 2026-06-20

#### 日志按月份分子目录归档

- 日志文件在原有「组件/日期.log」基础上增加一层月份目录，变为「组件/YYYY-MM/日期.log」，避免单目录文件数无限增长：
  - `log/hook/2026-06/2026-06-20.log`、`log/callback/2026-06/2026-06-20.log` 等
  - `log/command/` 的 session 日志同样归入月份目录：`log/command/2026-06/2026-06-20_<session>.log`
- 路径模板集中在 `src/shared/logging.json`，新增 `{month}` 占位符（格式 `month_format: "%Y-%m"`），Shell（`core.sh`）与 Python（`logging_config.py`）共用；`DailyRotatingFileHandler` 跨天/跨月时自动切换目录并创建
- `command` 日志从硬编码路径收编进 `file_patterns`：新增 `command/{month}/{date}_{session}.log` 模板与 `{session}` 占位符（运行时值、仅 Shell 端展开），`log_command` 改用模板展开，月/日格式与其它组件一致由配置驱动
- 生成日志路径时保证 month 与 date 同源取值（Shell 端 `date` 单次输出两值、Python 端 `time.localtime()` 快照），避免月末跨午夜临界时日志落入错误月份目录
- `log_command` 对进入文件名的 `session_id` 清洗为安全字符，防止特殊字符破坏 `sed` 替换或构成目录穿越
- 文件名保留完整日期不变（仅新增一层月份目录）；依赖文件名日期的脚本不受影响，按目录层级 glob 的需加一层（如 `hook/*/*.log`）
- 存量旧日志（散在各组件根目录）不自动迁移，由各部署自行处理

#### 拆分 `handlers/utils.py` 杂物文件

- 将 561 行、9 个函数的 `handlers/utils.py` 按职责拆为 5 个文件，消除「什么都往里放」的杂物层：
  - `handlers/responses.py` — HTTP 响应写回（`send_json` / `send_html_response`，需要 HTTP handler）
  - `handlers/outbound.py` — callback 侧飞书出站门面（`reply_feishu_text` / `reply_feishu_markdown` / `remove_feishu_typing` / `create_feishu_group`）
  - `utils/http_client.py` — 通用出站 HTTP（`post_json`）
  - `utils/shell.py` — 子进程命令构建（`build_shell_cmd`）
  - `utils/concurrency.py` — 后台线程执行（`run_in_background`）
- `post_json` 通用化：移除项目特定的 `auth_token` 参数，改为通用 `headers`（合并到默认 `Content-Type` 之上），不再与飞书鉴权耦合
- 给拆出的函数补齐 Python 3.6+ 内联类型注解
- 移除 `register.py` 与 `feishu/*` 中零散的 `as _xxx` 私有 import 别名（约定不统一且部分缺失），统一为裸 import；真正的私有函数不受影响
- 顺带修复 `register.py` 既有的 pyflakes 告警：删除未用的 `List` / `BindingStore` import，去掉 5 处无占位符的 f-string 前缀
- 纯结构重构，外部 import 路径与运行时行为不变

### Changed - 2026-06-19

#### 统一子进程失败错误信息构建

- 抽取 `_build_error_msg()` 收敛 `_check_and_monitor` / `_monitor_startup` / `_monitor_detached` 三处重复的"stderr→stdout→兜底"逻辑
- 顺带修复 `_monitor_startup` 仅取 `stderr`、在 `claude -p` 把错误打到 stdout 时丢失错误信息的缺陷；三处日志统一截断到 `MAX_LOG_LENGTH`，并对 `None` 输入更稳健

#### 抽取 `stores/` 子包

- 将 9 个 store 文件（`json_store` 基类 + 8 个业务 store）从 `services/` 抽到 `src/server/stores/` 子包，让 `services/` 只留真正异构的服务（`feishu_api` / `session_facade` / `ws_*` 等）
- 纯结构搬迁：`git mv` 保留历史，消费者与测试的 `from services.<store>` 统一改为 `from stores.<store>`，不改任何逻辑、不改运行时语义
- `atomic_json.py` 留在 `utils/`（无状态通用工具）；放 `src/server/stores/` 而非 `src/stores/`，保持 server 单一 import 根、零 sys.path 改动

#### 统一抽象 Store 持久化模型

- 新增 `utils/atomic_json.py`（原子 JSON 读写工具）与 `services/json_store.py`（`JsonStore` 单例基类），消除 8 个 store 中逐字重复的 `_load`/`_save`/单例样板
- 8 个 store（message_session / binding / notify_config / directory / auth_token / group_chat / group_session / session_chat）迁移到基类，仅保留 `FILENAME`/`LOG_TAG` 声明与各自业务方法，净减约 500 行
- 一并修复两处一致性缺陷：加载时校验顶层为 dict（文件被篡改成数组/字符串时返回默认值而非崩溃）、写入异常时清理临时 `.tmp` 文件
- per-subclass 单例隔离（`__init_subclass__` 注入独立 `_instance`/`_lock`）；外部 API（`get_instance()` / `initialize()` / 各业务方法签名）不变，不改变运行时语义
- 新增 `tests/test_atomic_json.py`、`tests/test_json_store.py` 覆盖缺陷修复与 per-subclass 隔离不变量

### Changed - 2026-06-16

#### 拆分 `handlers/feishu.py` 上帝文件

- 将 4973 行的 `handlers/feishu.py` 拆分为 `handlers/feishu/` 包（10 个文件），按职责单一拆分，实际代码量均符合 ≤500 行约束
- 模块划分：`__init__.py`（事件路由门面）、`utils.py`（工具）、`forward.py`（请求转发）、`message.py`（消息发送）、`card_session.py` / `card_action.py`（卡片构建与交互）、`command.py` / `mute.py` / `notify.py`（命令处理）、`group.py`（群聊管理）
- 外部 import 路径不变（`from handlers.feishu import ...` 继续可用），公开 API 通过 `__init__.py` re-export 并以 `__all__` 声明
- 纯结构重构，不改变任何业务逻辑

### Added - 2026-06-14

#### 环境变量续聊透传

- 新增 `SESSION_ENV_WHITELIST` / `SESSION_ENV_BLACKLIST` 配置，按白名单捕获启动 agent 时的 shell 环境变量，续聊时以 K=V 前缀注入，覆盖登录 shell 全局 export 的同名变量
- 新增 `/cb/session/set-env` 回调路由，hook 进程后台上报 env 快照
- Shell hook 子脚本（permission/stop/user_prompt）的 `source` 统一提升到 `hook-router.sh`，子脚本不再重复引入

### Added - 2026-06-13

#### `/notify` 指令：运行时覆盖通知配置

- 新增 `/notify at self|all|off|<user_id>` 飞书指令，无需改 `.env`/重启即可临时调整通知 @ 行为
- 新增 `/notify at HH:MM-HH:MM` 时段控制，仅在时段内 @；`/notify at always` 清除时段限制
- 新增 `/notify delay <秒>` 运行时覆盖权限通知延迟；`/notify delay default` 恢复默认
- 新增 `/notify status` 统一查看所有通知配置（@ 对象、时段、延迟）
- 新增 `NotifyConfigStore`，运行时覆盖配置持久化到 `runtime/notify_config.json`
- 新增 Callback 路由 `/cb/notify/config`（set_at/set_at_time/clear_at_time/set_permission_delay/clear_permission_delay/query）
- `feishu.sh` 的 `_build_at_user_tag` 优先读取运行时覆盖，支持时段判断（含跨午夜），无覆盖时默认 @ owner
- 废弃 `FEISHU_AT_USER` 环境变量，功能由 `/notify at` 完全替代
- 废弃 `PERMISSION_NOTIFY_DELAY` 环境变量，功能由 `/notify delay` 完全替代（默认值从 60 调整为 0 即立即发送，升级时自动迁移已有配置）

#### `/mute` 支持递归静音和加白

- 新增 `/mute /path/**` 递归静音：静音指定目录及其所有子孙目录
- 新增 `/unmute /path/**` 递归加白：标记目录及其所有子孙目录为不静音
- 新增 `/unmute /path` 加白语义：对非静音目录写入显式加白，可预防性保护目录不被祖先递归静音覆盖
- `mute_dir`/`unmute_dir` 不再校验目录是否存在，允许对已删除或尚未创建的路径操作（清除规则/预防性加白）
- `DirectoryStore` 新增 3 字段数据模型（`muted_at`/`unmuted_at`/`recursive_at`），支持 6 种状态、24 条转移规则和 walk-up 匹配算法
- `/mute list` 卡片改版：中文状态标签（静音·自身、不静音·自身+子目录 等）、按路径层级排序、顶部引用块展示命令帮助
- 新增 38 个单元测试覆盖全部状态转移规则、walk-up 匹配、翻转保护和清除路径

### Changed - 2026-06-10

#### Codex 自动补充 `--skip-git-repo-check` 参数

- Codex 启动命令自动补充 `--skip-git-repo-check`，允许在非 git 目录下使用
- 若用户已在 `CODEX_COMMAND` 中配置该参数则不重复添加
- 补充 session ID 捕获失败时的 stderr 诊断日志

### Changed - 2026-06-09

#### `/groups dissolve` 支持按目录解散群聊

- 新增 `/groups dissolve /path` 精准匹配解散指定目录的群聊
- 新增 `/groups dissolve /path/**` 递归匹配解散指定目录及子目录的群聊
- 使用 `os.path.normpath` 做路径规范化，避免跨机器 symlink 不一致
- 群聊列表卡片优化：标题改为"由服务创建的群聊（共 N 个）"，解散提示置顶，未关联目录排最后，分隔线移至目录标题前

#### 帮助卡片布局优化

- 从每条 example 一个 `column_set` 改为每个命令一个 `column_set`，解决飞书卡片元素超限问题（错误码 11310）

#### 创建群聊时自动设置 owner 为群管理员

- 创建群聊并拉入 owner 后，自动将 owner 设置为群管理员
- 新增 `add_chat_managers()` API 封装，调用飞书 `POST /im/v1/chats/{chat_id}/managers/add_managers`
- 设置管理员失败只记日志警告，不影响群聊创建

### Changed - 2026-06-08

#### 群聊自动 @bot 过滤：按成员数自动判断

- 移除 `at_bot_only` per-user 配置，改为根据群成员数自动判断：单人群（owner + bot）不需要 @bot，多人群（2+ 用户）需要 @bot
- 新增 `feishu_api.get_chat_info()` 获取群信息，内部缓存 `user_count` 60 秒（TTLCache）
- 全链路清理 `at_bot_only`：config、extract_binding_params、binding_store、main、auto_register、.env.example

#### 注册参数透传重构：per-user 配置打包为 binding_params dict

- 注册链路中 10 个 per-user 参数（at_bot_only、session_mode、group_allow_cowork 等）从逐参数透传改为 `binding_params: Dict[str, Any]` 统一传递
- 新增 `extract_binding_params()` 提取函数，作为字段定义的唯一入口
- 涉及 7 个文件，净减少约 350 行代码
- 未来新增 per-user 配置只需改 3 处：提取（extract_binding_params）→ 存储（binding_store.upsert）→ 默认值（config）

### Fixed - 2026-06-07

#### "始终允许"降级优化

- Claude 权限请求无 `permission_suggestions` 时，"始终允许"从报错改为降级为本次允许
- 降级提示仅对 `agent_type == 'claude'` 生效，避免误伤 Codex 等其他 Agent

### Changed - 2026-06-07

#### 协作者支持 Agent 斜杠命令

- 群聊协作者发送 Agent 斜杠命令（如 `/compact`）时跳过 `[来自群成员 xxx]` 前缀，避免 Agent 无法解析

#### Agent 斜杠命令增强

- Claude adapter 新增 `/context`、`/review`、`/simplify`、`/init` 四个斜杠命令
- `CompleteCallback` 新增 `output` 参数，有输出的命令通过 markdown 卡片展示
- 新增 `reply_feishu_markdown()` 工具函数，支持发送 Card JSON 2.0 markdown 卡片（卡片失败时降级纯文本）
- `ErrorCallback` 新增 `session_id` 参数，错误路径也执行 session 状态清理和 Typing 移除
- session 状态清理不再依赖通知发送成功，避免 `skip_next_user_prompt` 残留
- 修复 `_check_and_monitor` 快速失败路径未调用 `on_error` 的 bug
- 修复 `_monitor_detached` 异常路径未调用 `on_error` 的 bug

### Added - 2026-06-06

#### Agent 斜杠命令框架

- 新增 `SlashCommandInfo` 类和 `AgentAdapter.get_slash_commands()` 方法，各 adapter 声明自己支持的斜杠命令
- Claude adapter 声明 `/compact`（`triggers_stop_hook=False`），后续新增命令只需在 adapter 中添加一行
- 网关路由自动识别斜杠命令，跳过内置命令处理，转发给 Agent 执行
- `/help` 卡片新增「Agent 指令」区域，展示各命令及 Agent 归属标注
- 新增 `on_complete` 回调链，无 stop hook 的命令由框架手动发送完成通知并清理状态
- 新增 `/gw/feishu/remove-reaction` 网关接口，`remove_feishu_typing()` 兼容单机和分离部署
- 错误通知路径（`_send_error_notification`）也清理 Typing 表情
- 网关命令与斜杠命令名称冲突保护，避免 adapter 声明覆盖内置命令

### Added - 2026-06-01

#### 群聊协作模式（group_allow_cowork）

- 新增 `FEISHU_GROUP_ALLOW_COWORK` per-user 配置项（默认 false，仅 group 模式可用）
- 开启后群内所有成员（含未注册用户）均可参与对话，消耗 owner 的额度
- 协作者消息自动添加 `[来自群成员 xxx]` 前缀，区分发送者身份
- 协作者可执行 `/clear` 重置会话上下文，其他管理命令仅会话创建者可执行
- GroupSessionStore 新增 `_chat_to_owner` 反向索引，支持 O(1) 协作者路由查找
- 协作者身份在消息入口处统一前置判定，命令和消息路径共用

### Changed - 2026-05-30

#### 多 Agent 权限持久化：按 Agent 类型分流"始终允许"

- **Claude**：改用官方 `updatedPermissions` 机制，权限规则由 Claude CLI 自行应用，不再由服务端写入 `.claude/settings.local.json`
- **Codex**：新增 `codex_rule_writer.py`，将命令解析为 `prefix_rule(...)` 追加到 `$CODEX_HOME/rules/default.rules`
- 删除旧的 `rule_writer.py`（仅适用于 Claude 的服务端写入方案）
- Socket 请求新增 `agent_type` 字段，服务端根据 Agent 类型选择对应的持久化策略
- `permission.sh` 的 `output_decision` 支持 `updatedPermissions` 可选参数，合并原独立函数

#### 文档全面更新：统一多 Agent 表述

- 项目文档中通用场景的 "Claude Code" 统一改为 "Agent CLI" / "Agent"
- README 新增 Codex TOML hook 配置示例、补全目录树、新增环境变量分组
- `CODE_REVIEW.md` 全量更新（2026-05-30 审查，追踪上次 13 项已修复问题）
- 部署文档、设计文档、测试文档同步更新

### Changed - 2026-05-29

#### 多 Agent 并行支持：同一服务同时启用 Claude 和 Codex

- 将单 Agent 架构（`AGENT_TYPE` 二选一）改为多 Agent 并行（`ENABLED_AGENTS` 同时启用）
- 新增 `ENABLED_AGENTS`（逗号分隔）、`DEFAULT_AGENT` 配置项，替代原 `AGENT_TYPE`
- `/new` 卡片下拉菜单合并展示所有已启用 Agent 的命令，用户可自由选择
- 注册链路全链路透传 `default_agent` + 各 agent 命令列表（config → auto_register/ws_tunnel_client → gateway）
- `session_chat_store` 按 session 记录 `agent_type`，启动时 backfill 旧 session 默认值
- `handlers/claude.py` 重命名为 `handlers/agent.py`，per-session 从 store 读取 agent_type
- `setup_init.py` 支持多 Agent 选择 + 逐个命令配置
- 通用接口和用户可见文案去除 Claude 硬编码，`claude_command` 字段重命名为 `command`

### Added - 2026-05-23

#### 支持 OpenAI Codex CLI 作为第二 Agent

- 新增 `agents/codex.py`，实现 `CodexAdapter`（`codex exec` 命令构建、session ID 捕获）
- 新增 `AGENT_TYPE` 配置项，支持 `claude`（默认）和 `codex` 切换
- 新增 `CODEX_COMMAND`、`CODEX_ARGS_TEMPLATE` 配置项
- 新增 `get_agent_adapter()` 工厂函数，根据配置返回对应 adapter
- Codex 新建会话自动从 `--json` 输出捕获 session ID（`thread.started` 事件）
- `permission.sh` 兼容 Codex 权限决策输出格式（`allow`/`block`）
- `stop.sh` 支持 Codex JSONL transcript 解析（`item.completed` + `agent_message`）
- `setup_init.py` 新增 `CodexHookConfigurator`，为 Codex 生成 `config.toml` hook 配置
- `session_chat_store.py` 新增 `rename_session()` 用于 Codex session ID 替换
- `handlers/claude.py` 改用 `get_agent_adapter()` 工厂，不再硬编码 `ClaudeAdapter`

### Changed - 2026-05-11

#### 重构：抽取 Agent 适配层，为多 agent 支持做准备

- 新增 `agents/` 模块，提供 `AgentAdapter` 基类和共享的进程启动/监控逻辑
- 新增 `agents/claude.py`，实现 `ClaudeAdapter`（命令构建、MCP 配置、环境变量）
- `handlers/claude.py` 瘦身为纯 HTTP 业务逻辑，通过 `launch_agent()` 统一调用 agent 层

### Fixed - 2026-05-11

#### Stop hook 竞态修复：用 last_assistant_message 补全缺失的最终答复

- Stop hook 后台读取 transcript 时，最终 assistant text 可能尚未写入文件，导致飞书卡片只展示中间过程而缺失最终答复
- 新增 `supplement_last_message()` 函数，将 Stop 事件提供的 `last_assistant_message` 追加到 texts 末尾
- `send_stop_notification_async()` 顶部注释补充完整调用链文档

### Changed - 2026-05-10

#### Claude 命令配置改进：自动检测 --print 参数支持

- **`run_in_user_shell()`**：从 `_check_claude_command` 抽取为 `DependencyChecker` 公共方法，统一 login shell 执行逻辑
- **`check_supports_print_flag()`**：新增方法，通过 login shell 检测命令是否支持 `--print` 参数
- **`_configure_claude_command()`**：
  - 添加功能说明文案，引导用户判断是否需要自定义命令
  - 自定义命令自动检测 `--print` 支持，全部支持时跳过模板配置
  - 部分支持时提供「重新输入命令」选项，递归调用自然跳过初始问题
  - 仅当命令不支持 `--print` 时才要求配置 `CLAUDE_ARGS_TEMPLATE`
- **参数文档统一**：模板说明中 `-p` 改为 `--print`，与实际参数一致

### Fixed - 2026-05-10

#### 终端被 SIGTTOU 挂起（login shell 抢占前台进程组）

依赖检测通过 `zsh -ic` / `bash -lc` 检测 claude CLI 时，login shell 启用 job control 抢占前台进程组，退出后 Python 进程不在前台，后续 `print()` 触发 SIGTTOU 被挂起。

- **Terminal 类**：忽略 SIGTTOU/SIGTTIN 信号，确保 stdin/stdout 连接终端（打开 `/dev/tty`），每次按键前抢回前台
- **stdin 隔离**：`DependencyChecker` 中 `command -v claude` 和 `claude --version` 调用添加 `stdin=subprocess.DEVNULL`，从源头阻止 login shell 获取终端控制权

### Changed - 2026-05-08

#### 遥测中心迁移支持

- **服务端**：心跳响应新增可选 `redirect_url` 字段，当配置 `TELEMETRY_REDIRECT_URL` 且客户端 `reporting_url` 与之不同时返回
- **客户端**：心跳上报新增 `reporting_url` 字段，告知服务端当前使用的遥测地址；收到 `redirect_url` 后持久化到 `runtime/telemetry_url`，后续请求自动切换到新地址
- **URL 优先级**：持久化迁移地址 > 硬编码默认地址；用户可删除 `runtime/telemetry_url` 恢复默认

### Changed - 2026-05-07

#### claude.py 后台进程监控改进 + 可读性重构

- **后台进程失败通知**：detached 进程（运行超过 30s）失败退出时，通过后台线程排空 pipe 并保留尾部输出，发送飞书错误通知（原来直接关闭 pipe 丢失所有输出）
- **截断逻辑统一**：错误消息截断从各调用方下沉到 `_send_error_notification` 内部，避免遗漏
- **`reply_feishu_text` 参数顺序**：`(chat_id, text, message_id)` → `(chat_id, message_id, text)`，语义更一致
- **函数重命名**：`_execute_and_check` → `_launch_claude`、`_wait_for_completion` → `_monitor_startup`、`_wait_and_notify_on_failure` → `_monitor_detached`
- **函数分组重排**：按 公开接口 → 进程执行与监控 → 命令构建 → 飞书通知 四组排列，公开接口置顶

#### Markdown 预处理下沉到 feishu.sh 统一覆盖所有卡片发送

- **原问题**：Markdown 预处理（图片转文本、HTML 剥离、脚注展平、标题降级）仅在 `stop.sh` 中实现，只覆盖 Stop 事件；Permission、AskQuestion 等卡片未经预处理
- **改动**：将预处理逻辑从 `stop.sh` 迁移到 `feishu.sh` 的 `preprocess_card_markdown()`，在 `send_feishu_card()` 发送前自动递归处理卡片中所有 `{tag:"markdown"}` 元素
- **修复**：迁移时同步修复了 jq 分支 `capture()` 不匹配时产生 `empty` 导致非标题行丢失的问题，改为 `test()` 前置守卫
- **影响**：所有通过 `send_feishu_card()` 发送的卡片自动覆盖，无需各 hook 单独调用

#### setup.sh init 交互式初始化 + server.state 状态持久化

- **`setup.sh init` 交互式初始化**：新增 `init` 子命令，通过 `src/setup_init.py` 引导完成全流程配置（.env → 依赖检测 → lark-oapi 安装 → Hook 配置 → 服务启动）
- **OOP 架构**：`setup_init.py` 包含 7 个类（EditableBuffer、TerminalUI、EnvManager、DependencyChecker、HookConfigurator、ServiceManager、SetupInit），`setup.sh init` 分支简化为检测 Python + 调用 Python 脚本
- **终端交互组件**：箭头键选择器、内联编辑输入、动态列表编辑器、预览+按需编辑的 `review_settings` 组件，支持 CJK 字符宽度计算和超宽行自动换行的正确回退
- **server.state 状态持久化**：`start-server.sh` 从 PID 文件迁移到 JSON 格式的 `runtime/server.state`（含 pid/port/socket_path），新增 `state` 子命令输出运行状态供脚本调用
- **端口/Socket 冲突检测**：init 流程中检测端口占用和 socket 文件冲突，精确区分本服务占用与第三方占用
- **Hook 配置自动化**：`HookConfigurator` 自动写入/合并 settings.json 中的 Hook 配置，支持冲突检测和超时时间动态计算

### Changed - 2026-05-04

#### Hook 事件开关 + 删除 Notification 事件 + .env.example 重整

- **Hook 事件开关**：新增 `HOOK_USER_PROMPT_ENABLED`、`HOOK_PERMISSION_ENABLED`、`HOOK_STOP_ENABLED` 配置项，支持在 `.env` 中关闭对应 Hook 事件
- **删除 Notification 事件**：移除 `src/hooks/webhook.sh` 及 `hook-router.sh` 中的 Notification 路由，该事件已不再使用
- **`.env.example` 重整**：配置项重新归类为 9 个分区，顺序调整为按重要性排列，速查表与配置区域顺序对齐
- **`FEISHU_SEND_MODE` 默认值改为 `openapi`**：Webhook 模式标注为不再维护，推荐使用 OpenAPI 模式

#### 群聊命名规则重构：名称含序号，allocate/bind 两步创建

群名格式从 `{前缀} - {目录名} - {MMdd HH:mm:ss}` 改为 `{前缀} - #{序号} - {目录名} - {YYYYMMDD}`：

- **群名含序号**：先分配 seq 再建群，群名中包含 `#seq`，便于识别
- **GroupChatStore.allocate/bind 拆分**：`allocate(owner_id)` 分配 seq 并持久化占位，`bind(owner_id, seq, chat_id)` 绑定实际群聊
- **allocate 失败提前返回**：存储不可用时不再继续建群，避免产生孤儿群
- **bind 失败记 warning**：群已创建但未追踪时记录日志便于排查
- **启动时清理占位记录**：`_rebuild_index` 清理未绑定的空 chat_id 记录，清理前计入 `_max_seq` 防止 seq 回退
- **读接口过滤占位记录**：`get_chats_by_owner`、`get_chat_by_seq` 跳过空 chat_id 记录

#### groups 卡片重构：按目录分组 + 进入群聊链接

`/groups` 列表从纯文本改为飞书卡片，按目录分组展示，新增群聊跳转链接：

- **卡片化展示**：从 `_send_notice_message` 改为飞书卡片，失败时降级为文本
- **按目录分组**：群聊按 `project_dir` 分组，最近活跃的目录排前面，目录行带 📁 图标
- **进入群聊链接**：每个群聊条目附带 applink 跳转链接，点击可在飞书客户端打开群聊
- **展示 session_id**：每个群聊条目显示关联的 session ID
- **解散命令支持批量**：文案更新为 `/groups dissolve <序号1> <序号2> ...`

#### mute list 卡片重构：按目录分组 + column_set 背景色分块

飞书卡片元素上限约 50 个，column_set 按钮布局在记录较多时触发 230099 错误，重构为 markdown + column_set 背景色方案：

- **按目录分组展示**：静音会话按 `project_dir` 分组，最近静音的目录排前面，目录行带 📁 图标
- **column_set 灰色背景分块**：「已静音的目录」和「已静音的会话」各用 column_set grey 背景包裹，视觉层级清晰
- **`/mute <session_id>` / `/unmute <session_id>`**：直接按 session ID 静音/解除静音，替代卡片内按钮交互
- **移除 `handle_mute_list_unmute`**：卡片交互按钮删除，unmute 统一走命令方式
- **失败提示优化**：session-id 静音/解除失败时提示确认 ID 是否完整且正确

### Added - 2026-05-04

#### `/help` 指令帮助卡片与指令体系重构

- **`/help` 指令**：发送帮助卡片展示所有可用指令及示例
- **帮助卡片**：column_set 三列布局（指令+示例+说明），首行显示指令名后续留空，管理员指令单独分区
- **指令元数据重构**：`_COMMANDS` 从 `(handler, admin_only, help_text)` 改为 `(handler, admin_only, brief, examples)`，每个指令拆为简述 + 示例列表
- **统一触发**：未知指令、未配置默认目录时均发送帮助卡片（替代原纯文本）
- **文案补充**：未配置默认目录的提示新增 `DEFAULT_CHAT_DIR` 配置说明

### Added - 2026-05-03

#### `/mute list` 静音列表卡片

通过飞书卡片展示所有已静音的会话和目录，支持卡片内点击解除静音：

- **`/mute list` 命令**：飞书卡片分「已静音的目录」和「已静音的会话」两个区块，按 `muted_at` 降序排列
- **卡片交互**：每条记录带「解除」按钮，点击回调执行 unmute，返回 toast 反馈
- **SessionChatStore**：新增 `list_muted_sessions()` 方法；`muted` 字段改为 `muted_at` 时间戳，与目录 mute 对齐
- **SessionFacade**：新增 `list_muted` 透传方法；`_call_session_mute_api` / `_call_dir_mute_api` 参数改为 `action` 在前

#### 目录级静音（mute directory）与 SessionChatStore 重构

支持 mute 整个工作目录，终端发起的新会话自动继承目录 mute 状态；同时重构 SessionChatStore 读取方法，提供更清晰的业务抽象：

- **目录级 mute**：`/mute /path/to/dir` 静音指定目录，`/unmute /path/to/dir` 取消；终端新会话首次调用 `get-chat-id` 时自动检查并继承目录 mute 状态
- **DirectoryStore 增强**：新增 `mute_dir`/`unmute_dir`/`is_dir_muted`/`list_muted_dirs` 方法；符号链接自动解析为真实路径存储；mute 前校验目录存在性
- **定期清理**：新增 `cleanup_expired` 公共方法，清理过期使用历史和已不存在的目录条目，由 `_cleanup_expired_data` 每小时定期执行
- **SessionChatStore 重构**：`get_chat_id` 改为 `get_active_chat_id`（过滤 dissolved + expired），`is_session_muted` 仅过滤 expired（mute 是 session 维度，与群解散无关）
- **handle_get_chat_id 增强**：store 未初始化提前返回 500；目录 mute 继承仅对真正不存在的新 session 生效（dissolved session 不触发）；save/mute 失败均打日志并返回 `muted: false`
- **SessionFacade 透传**：新增 `mute_dir`/`unmute_dir` 方法，通过 `/cb/directory/mute` 路由转发

### Changed - 2026-05-03

#### Session mute 字段改为时间戳 & 清理逻辑优化

- **muted → muted_at**：session 静音字段从布尔值改为时间戳，与 DirectoryStore 的 muted_at 模式对齐
- **get_session 去主动清理**：过期 session 不再在读取时删除，仅返回 None，清理由 cleanup_expired 统一处理
- **cleanup_expired 保留静音记录**：有 muted_at 标记的 session 即使过期也不删除，避免绕过用户静音意图

#### 目录相关路由与 Store 重命名

将目录相关接口从 `/cb/claude/*` 独立为 `/cb/directory/*` 命名空间，Store 类同步重命名以保持语义一致：

- **路由重命名**：`/cb/claude/record-dir-usage` → `/cb/directory/record-usage`，`/cb/claude/recent-dirs` → `/cb/directory/recent-dirs`，`/cb/claude/browse-dirs` → `/cb/directory/browse-dirs`
- **Store 重命名**：`DirHistoryStore` → `DirectoryStore`，文件 `dir_history_store.py` → `directory_store.py`
- **数据文件迁移**：`dir_history.json` → `directories.json`，首次启动时自动迁移旧文件

### Changed - 2026-05-02

#### mute 架构重构：职责统一归 callback 端

mute 状态的检查、拦截、自动解除统一由 callback 端管理，网关侧简化为纯指令透传：

- **自动解除静音**：从网关 `_auto_unmute_if_needed` 移至 callback 端 `handle_continue_session` / `handle_new_session`，解除后回复用户消息通知
- **网关简化**：移除 `SessionFacade._muted_cache`、`is_muted()`、`invalidate_mute_cache()`；移除 `handle_send_message` 中的 mute 拦截
- **回复式通知**：`send_feishu_text` 改为 `reply_feishu_text`，支持回复指定消息（错误通知和解除静音通知均回复到用户消息上）
- **字段统一**：网关→callback 的 `reply_message_id` 统一为 `message_id`
- **文案优化**：`/mute` 提示更新为"发送消息继续会话时会自动解除静音，也可通过 /unmute 手动解除"

### Added - 2026-05-02

#### muted session Hook 层前置拦截与 chat_id 透传

muted session 的出站拦截提前到 Hook 脚本层，避免不必要的卡片构建和重复 HTTP 请求：

- **callback API 增强**：`/cb/session/get-chat-id` 响应新增 `muted` 字段，`_get_chat_id` 通过 `MUTED_SENTINEL` 哨兵值向上游传播
- **hook 前置检查**：stop/permission/user_prompt hook 前置调用 `_resolve_chat_id`，muted 时直接短路，跳过 Markdown 处理、卡片构建等后续工作
- **chat_id 透传**：hook 预解析的 `RESOLVED_CHAT_ID` 通过 options 透传到发送函数，整个链路 `_get_chat_id` 只调一次

### Added - 2026-05-01

#### Markdown 预处理：飞书卡片兼容转换

Claude 响应发送到飞书前自动做 Markdown 兼容转换（单次子进程，跳过代码块）：

- **图片链接转文本**：`![alt](url)` → `[图片: alt](url)`，避免飞书卡片渲染报错
- **HTML 标签剥离**：`<summary>` 转加粗，其余标签删除保留内容（`<br>`/`<hr>` 保留）
- **脚注定义展平**：`[^id]: content` → `**注 id**: content`，飞书会吞掉原始脚注定义行
- **标题降级**（可选）：`#` 标题 → 加粗/emoji 格式，由 `FEISHU_HEADING_STYLE` 控制
  - `bar`（默认）：H1 **【标题】**，H2~H6 竖线粗细递减
  - `circle`：H1 **【标题】**，H2~H6 蓝色圆形递减
  - `diamond`：H1 **【标题】**，H2~H6 蓝色菱形递减
  - `original`：不做标题降级，其余三项预处理仍生效

### Added - 2026-04-30

#### 新增 CLAUDE_ARGS_TEMPLATE 配置：CLI 包装器参数模板

- 新增 `CLAUDE_ARGS_TEMPLATE` 配置项（默认 `{cmd} {args}`），支持自定义 Claude 命令行参数的拼接方式
- 用于兼容第三方 CLI wrapper 的参数语法（如需要用 `-a` 将所有参数打包为单个字符串传入的场景）
- 支持裸占位符（`{args}` 展开为独立参数）和引号占位符（`"{args}"` 打包为单个 shell 参数）
- 重构命令构建逻辑：从字符串拼接改为 argv 列表 + 模板展开，shell quoting 统一由 `_expand_template` 处理

#### 新增 FEISHU_AT_BOT_ONLY 配置：群聊 @bot 过滤

- 新增 `FEISHU_AT_BOT_ONLY` per-user 配置项（默认 `false`），控制群聊中是否仅响应 @bot 的消息
- 设为 `true` 时，群聊中非 @bot 的消息（含命令）静默忽略；P2P 单聊不受影响
- 若飞书应用未开通"获取群组中所有消息"权限，效果等同 `true`
- 配置通过注册链路（HTTP / WS / 自动注册）透传至 BindingStore，每个用户独立生效

#### 飞书群聊模式（Group Chat Mode）

新增 `FEISHU_SESSION_MODE` 配置项，支持三种会话消息隔离方式：

- **message**（默认）：普通消息模式，所有消息在同一聊天中
- **thread**：话题模式，消息回复到话题详情中（向后兼容 `FEISHU_REPLY_IN_THREAD=true`）
- **group**：群聊模式，每个 Claude 会话自动创建独立飞书群聊

**群聊生命周期管理：**

- 自动创建群聊：`/new` 或 Shell 脚本启动时通过 `ensure-chat` 懒创建，群名格式 `{前缀} - {目录名} - {时间}`
- 自动解散：空闲超过 `FEISHU_GROUP_DISSOLVE_DAYS` 天的群聊自动解散（每小时检查）
- 手动解散：`/groups dissolve 1 2 3` 按序号解散或 `/groups dissolve all` 全部解散
- 群聊列表：`/groups` 列出当前用户所有活跃群聊（序号、目录、活跃时间）

**新增用户命令：**

- `/attach <session_id 前缀>` — 将 session 绑定到当前群聊（跨群迁移会话）
- `/clear` — 清空当前群聊会话上下文，下次发消息自动创建新 Claude 会话
- `/mute` — 静音当前会话，后续消息不再推送（发任意文字消息自动解除）
- `/unmute` — 手动解除静音
- `/groups` — 管理群聊（列表 / 解散）

**消息路由统一（SessionFacade）：**

- 新增 `SessionFacade` 统一入站消息路由门面：parent_id 回复 → group chat_id 反查 → 默认聊天目录
- group 模式群内消息自动路由到对应 session，无需回复特定消息
- 出站消息静音拦截：`/mute` 后 Claude 继续运行但消息不推送到飞书

**Session 管理增强：**

- `dissolved` 标记：群解散后 session 软失效，`ensure-chat` 自动重建，`/attach` 自动复活
- `muted` 标记：出站消息拦截，稳态下命中内存缓存零 RPC
- `/clear` 通过 session clone 继承旧 session 的 `project_dir` + `claude_command`
- Session 过期时间从 7 天调整为可配置的 `SESSION_EXPIRE_DAYS`（默认 30 天）

**新增存储层：**

- `GroupChatStore`（`group_chats.json`）：群聊归属 + per-owner 序号（seq），网关侧
- `GroupSessionStore`（`group_sessions.json`）：chat_id → 活跃 session 路由表，网关侧
- `TTLCache`（内存）：通用 TTL 缓存工具类

**飞书 API 新增能力：**

- `create_group_chat()`：创建群聊 + 拉入用户（需 `im:chat` 权限）
- `add_chat_members()`：添加群成员
- `dissolve_group_chat()`：解散群聊
- `patch_card()`：更新已发送的卡片消息
- `_is_at_bot()`：通过 mentions 精确检测消息是否 @了机器人

**注册链路升级：**

- 整个注册链路（HTTP / WS / 自动注册）中 `reply_in_thread` 参数升级为 `session_mode`
- 透传 `group_name_prefix` 和 `group_dissolve_days` 到 BindingStore
- 向后兼容旧客户端的 `reply_in_thread` 字段（自动映射为 `session_mode=thread`）

**新增配置项：**

- `FEISHU_SESSION_MODE`：会话模式（message / thread / group）
- `FEISHU_GROUP_NAME_PREFIX`：群聊名称前缀（默认 `Claude`）
- `FEISHU_GROUP_DISSOLVE_DAYS`：群聊空闲自动解散天数（默认 0 = 不自动解散）
- `SESSION_EXPIRE_DAYS`：Session 过期天数（默认 30）

### Fixed - 2026-04-23

#### 修复 AskUserQuestion 回答在分离部署下"请求不存在或已过期"的跨端查询 bug

- 飞书卡片回调在**网关侧**进程处理，但 `_handle_ask_question_answer` 原先直接读本进程的 `RequestManager.get_request_data(request_id)` 获取 `questions_encoded`
- `RequestManager` 只在 **callback 后端**（hooks 通过 Unix Socket 注册请求的进程）中持有数据，分离部署（`IS_CALLBACK_BACKEND=False`）时网关侧本地单例是空的，用户点"提交回答"必然得到"请求不存在或已过期"
- 网关侧改为仅透传 `form_value` + `request_id` 到 `/cb/decision`，questions 解码与 answers 构造全部下沉到 callback 端完成
- `_handle_ask_question_answer` 去掉本地 `RequestManager` 依赖及 `base64`/`questions` 解码逻辑，仅保留 toast 文案与卡片更新（两者都只依赖 form_value，不跨端）；新增私有 `_apply_custom_overrides` 集中处理"单选 custom 覆盖 select"的判定与清理（仅依赖 form_value 的字段命名约定）
- callback 的 `/cb/decision` 在 `action=answer` 分支从 `RequestManager` 本地解码 `questions_encoded`；新增私有 `_extract_answers_from_form_value` 将 form_value 压扁为 `{question_text: answer}` 回给 Claude hook
- `/cb/decision` 同步收紧：`action=answer` 只认 `form_value`，移除 `answers`/`questions` 入参（旧接口已无调用方）

> ⚠️ 升级顺序：**先升级 callback 后端，再升级飞书网关**。`/cb/decision` 已不再接受旧的 `answers`/`questions` 字段，反序升级会导致旧网关提交的 answer 请求在新 callback 上失败。

### Fixed - 2026-04-22

#### 模板渲染改用字面替换，修复含反斜杠或 `&` 的 value 产出非法 JSON

- `src/lib/feishu.sh` 的 `render_template` 原使用 awk `gsub` 做占位符替换，第二参数中 `\` 与 `&` 具有特殊语义
- 旧实现仅预转义 `&`，当 value 含反斜杠（如 JSON 转义后的 `\\&`）时会被 `gsub` 解释为 `\&` 输出，生成非法 JSON 转义序列
- 改为 `index` + `substr` 做字面拼接，不经过正则引擎
- 顺带规避 `{{key}}` 中 `{` `}` 在部分 awk 实现下被当作 ERE 量词的风险

### Fixed - 2026-04-02

#### 统一 Python 3 环境检测，修复 setup 与运行时依赖不一致

- 所有 shell 脚本中的裸 `python3` 调用统一替换为 `$PYTHON3` 变量
- 新增 `find_python3()`（install.sh）和 `_init_python3()`（core.sh）按 7 级优先级检测 Python 3：
  `.env PYTHON_PATH` > 项目 `.venv` > 激活 venv > 激活 conda > pyenv > PATH python3 > PATH python
- `setup.sh` 配置时将检测到的 Python 路径持久化到 `.env` 的 `PYTHON_PATH`
- `start-server.sh` 启动时验证 `.env` 中的 `PYTHON_PATH` 是否与检测结果一致，不一致时警告
- `.env` 中 `PYTHON_PATH` 无效时 `setup.sh` 报错退出，提示用户修正或清空
- 新增 `.env.example` 的 `PYTHON_PATH` 配置项
- 新增 `README.md` Python 环境检测文档

### Fixed - 2026-03-31

#### build_shell_cmd 注入当前 PATH 保持一致性

- login shell 重新加载 profile 可能改变 PATH 顺序，导致找到不同版本的二进制
- 在构造 shell 命令时注入当前进程的 PATH，覆盖 profile 设置的值
- fish shell 使用 `set -x PATH` 语法特殊处理，PATH 值均通过 `shlex.quote` 安全转义

### Changed - 2026-03-31

#### 文档与配置清理

- 文档中 `FEISHU_EVENT_MODE` 示例统一标注为注释，明确一般无需配置（auto 自动选择）
- 文档/示例中 `claude --setting opus` 统一修正为 `claude --model opus`
- `PERMISSION_REQUEST_TIMEOUT` 移除"0=禁用"语义，改为正整数校验（无效值回退默认值 600）

### Improved - 2026-03-30

#### install.sh 卸载流程增强与维护命令

- `--uninstall` 从仅移除 hook 配置升级为完整卸载流程：确认提示、停止服务、移除配置、可选清理 runtime/log/.env
- 卸载时遍历所有 hook 事件（不再硬编码事件名），更健壮
- 新增 `--clean-cache` 命令，清理 Python `__pycache__` 缓存目录

### Added - 2026-03-29

#### UserPromptSubmit 事件：终端 Prompt 同步到飞书话题

- 新增 `UserPromptSubmit` hook handler（`src/hooks/user_prompt.sh`），终端发起的 prompt 自动同步到飞书话题
- 飞书发起的 prompt 通过 `skip_next_user_prompt` 标志自动跳过，避免重复通知
- 新增 `send_feishu_post()` 富文本消息发送，支持 session threading 链式回复和 @机器人
- 飞书网关 `/gw/feishu/send` 新增 post 富文本消息类型和 `add_typing` 表情选项
- `stop.sh` 新增 openapi 发送模式直通（不再强制依赖 webhook URL）

#### 注册流程传递 bot_open_id

- 网关注册时通过 `FeishuAPIService.get_bot_info()` 获取机器人 open_id
- HTTP callback 和 WS auth_ok 两条注册路径均附带 bot_open_id
- `AuthTokenStore.save()` 将 bot_open_id 持久化到 runtime 文件，供发消息时 @机器人使用

### Added - 2026-03-28

#### 权限卡片工具内容预览

- Edit 工具权限卡片展示 diff 详情（删除/新增对比）
- Write 工具权限卡片展示写入内容预览

#### 工具内容截断优化

- 提升工具内容截断上限至 5000 字符
- 截断时展示截断提示，告知用户内容被截断
- Stop 通知内容截断时追加截断提示

### Changed - 2026-03-28

- 截断提示从内容拼接改为模板独立渲染

### Added - 2026-03-27

#### /users 管理员指令

- 新增 `/users` 管理员指令，支持查看用户在线状态

### Changed - 2026-03-27

#### 日志目录重构

- 日志文件按组件分子目录存放，便于分类管理
- 日期格式改为 YYYY-MM-DD

### Changed - 2026-03-26

#### 默认聊天目录话题跟随配置 (default-chat-follow-thread)

- 新增 `DEFAULT_CHAT_FOLLOW_THREAD` 配置项（默认 `true`）
- **行为变更**：默认聊天目录的回复现在默认跟随 `FEISHU_REPLY_IN_THREAD` 全局配置
  - 旧版：default chat dir 回复始终在主界面显示（不收敛进话题）
  - 新版（默认）：跟随全局配置，若 `FEISHU_REPLY_IN_THREAD=true` 则收敛进话题
- 设置 `DEFAULT_CHAT_FOLLOW_THREAD=false` 可恢复旧版行为（始终在主界面显示）

#### update 子命令优化

- 改进输出格式，更清晰地展示配置差异
- 增强错误处理，更新失败时提供明确提示

### Changed - 2026-03-25

#### 网关连接逻辑重构

- 添加部署模式标识，区分单机/分离模式
- 优化网关连接错误提示

### Changed - 2026-03-24

#### 运行时文件统一迁移

- 将运行时文件（日志、绑定数据、遥测数据等）统一迁移到 `runtime/` 目录
- 简化项目结构，便于管理和备份

### Added - 2026-03-23

#### 遥测功能

- 新增遥测模块，包含客户端和服务端
- 客户端定期上报心跳（默认每小时），统计活跃用户
- 支持版本更新检测
- 新增 `/api/telemetry/heartbeat` 和 `/api/telemetry/stats` 端点
- 速率限制（client_id + IP 双重限流）
- 支持 `TELEMETRY_ENABLED=false` 关闭

### Fixed - 2026-03-23

- 拒绝并中断时不再添加 Typing 表情（中断操作后任务会停止，不需要显示"正在处理"状态）

### Changed - 2026-03-22

#### 项目重命名

- 项目从 `claude-notify` 重命名为 `claude-anywhere`

#### 安全增强

- `/status` 端点添加 `X-Auth-Token` 认证
- 使用 `--` 分隔符防止 prompt 中的参数被 CLI 误解析

#### UI 优化

- 优化 AskUserQuestion 卡片显示样式

### Added - 2026-03-21

#### 审批/回答回调响应优化

- 审批/回答成功后直接返回更新后的卡片
- 自动禁用按钮、回填表单、更新状态

### Changed - 2026-03-21

- 使用内存缓存替代按钮回调传递卡片 JSON，优化内存占用

### Added - 2026-03-20

#### 权限审批卡片增强

- 权限审批卡片和 AskUserQuestion 卡片底部显示 `claude --resume` 命令
- 卡片审批/回答成功后添加 Typing 表情反馈

#### AskUserQuestion 飞书表单提交

- 支持 AskUserQuestion 通过飞书表单提交回答
- 支持单选、多选、自定义输入远程审批
- 新增 `ask-question-card.json` 模板

### Fixed - 2026-03-17

#### 卡片表格超限处理

- 修正卡片表格超限错误码识别
- 飞书卡片表格超限时自动降级，markdown 表格转代码块重试

#### 安装与绑定逻辑修复

- 安装时检查 claude 命令可用性
- 修复 WS 隧道模式绑定清理逻辑
- claude 会话后台监控改为 30 秒启动检查，超时后 detach 而非 kill

#### 目录使用记录优化

- 将目录使用记录从会话启动时改为通知发送成功后触发，减少无效记录
- 添加公共 `json_escape` 函数，支持 JSON 规范转义
- `get_recent_dirs` 添加 `min_count` 参数过滤低频目录（默认≥2次）
- 常用目录 limit 增加到 20，移除 MAX_DIRS 硬限制

### Added - 2026-03-16

#### 未注册用户提示

- 未注册用户发送消息时提示注册命令
- 改进用户体验

#### MCP 权限审批服务

- 添加 MCP 权限审批服务，支持 headless 模式下飞书权限审批
- 通过 `--permission-prompt-tool` MCP 方案桥接到现有飞书审批系统
- 适用于远程/CI 场景的权限控制

### Added - 2026-03-15

#### 注册通知

- 用户注册/换绑时发送通知给网关管理员

### Added - 2026-03-14

#### 单机模式 WS 隧道

- 单机模式统一使用 WS 隧道通信
- 修复进程管理与异常处理的潜在问题

### Added - 2026-03-13

#### 安装检查与消息发送稳定性

- `install.sh`: 新增超时配置检测，提示 Hook 超时应大于服务端超时
- `feishu.py`: 卡片发送失败时降级发送文本错误提示
- `binding_store.py`: 修复换绑设备时 session_id 未清除的问题
- `feishu_api.py`: 支持更多敏感信息错误码 (230028 DLP审查)

### Fixed - 2026-03-12

- 使用 `os.path.realpath` 规范化 `default_chat_dir` 路径比较

### Added - 2026-03-11

#### 敏感信息脱敏重试

- 消息发送支持敏感信息自动脱敏重试
- 新增脱敏正则：身份证、手机号、座机号、邮箱
- 敏感内容被拦截后自动脱敏重试

#### 一键安装脚本

- 新增 `setup.sh` 支持单机模式和分离模式的自动化安装
- 更新 README 和 QUICKSTART 文档

### Fixed - 2026-03-11

- 修复换绑 HTTP 后仍被旧 WS 连接拦截的问题

### Added - 2026-03-08

#### 飞书 WebSocket 长连接模式

- 新增 `FEISHU_EVENT_MODE` 配置（auto/http/longpoll）
- 新增 `feishu_longpoll.py` 长连接服务
- 通过 lark-oapi SDK 的 ws.Client 建立长连接接收飞书事件推送
- 网关无需公网端点和 HTTPS 证书，适用于本地开发和内网部署场景

#### auth_token 安全增强

- auth_token 生成改用 `FEISHU_APP_SECRET` 作为签名密钥

### Added - 2026-03-07

#### WebSocket 隧道功能

- 添加 WebSocket 隧道功能，支持本地 Claude Code 直连网关
- 本地开发无需公网 IP，通过 WS 隧道与网关通信
- POST 路由处理函数改为纯函数签名，WS 隧道直接调用后端路由

### Added - 2026-03-02

#### 默认聊天目录回复优化

- 默认聊天目录消息直接回复群聊，不回复到话题
- 提升即时通讯场景的用户体验

### Added - 2026-03-01

#### 默认聊天目录功能

- 支持默认聊天目录，普通消息自动创建/继续 Claude 会话
- 新增 `DEFAULT_CHAT_DIR` 配置项
- 精简飞书卡片结构，@ 提醒移至 header
- 精简 `install.sh` 安装脚本，自动生成 `.env` 配置

### Added - 2026-02-28

#### ExitPlanMode 卡片展示

- ExitPlanMode 工具支持方案内容卡片展示
- 灰底 Markdown 格式呈现，保留交互按钮

#### Typing 表情反馈

- processing 通知使用 Typing 表情替代文本消息
- 任务完成自动清除，更轻量的状态反馈

### Added - 2026-02-27

#### 多用户命令列表修复

- 将 `claude_commands` 从全局配置改为 per-user binding 存储
- 修复多用户命令列表混用问题

#### 常用目录显示优化

- 常用目录下拉选项优化显示格式，优先展示文件夹名

#### 日志系统重构

- 统一日志配置，引入 `DailyRotatingFileHandler` 按天自动轮转

### Added - 2026-02-26

#### 飞书通知增强

- 飞书通知完整显示 `session_id`、`prompt` 和 `claude_command`

#### macOS 兼容性修复

- 修复 macOS 兼容性问题

### Added - 2026-02-24

#### 权限延迟检测增强

- 增强权限延迟检测，支持 `transcript tool_result` 精确检测用户决策

### Fixed - 2026-02-23

- 修复 `json.sh` Python 解析器布尔值序列化与异常捕获问题
- 封装 `send_feishu_text()` 修复分离部署模式下飞书消息发送

### Added - 2026-02-22

#### 飞书话题内回复模式

- 新增 `FEISHU_REPLY_IN_THREAD` 配置
- 支持将回复消息收敛到话题详情，不刷群聊主界面

#### 飞书话题流链式回复

- 实现飞书话题流链式回复功能，同一会话的消息在同一话题内回复

### Changed - 2026-02-22

#### 代码重构

- 规范化 API 路由路径，按职责分层命名
- `RequestManager` 改为单例模式，`send_html_response` 移至 utils

### Fixed - 2026-02-22

- 修复文档一致性与代码注释问题
- 清理 Python 代码的 PEP 8 合规问题（无用导入、类型注解风格、函数签名缩进与参数命名）

### Added - 2026-02-21

#### 错误信息透传

- 卡片发送失败时透传具体错误信息到降级通知

#### Stop 通知增强

- 提升 Stop 通知内容长度限制至 10000 字符

### Changed - 2026-02-21

- 拆分 `CallbackHandler` 为 `HttpRequestHandler` + 纯函数路由模块

### Fixed - 2026-02-20

- 健康检查改用 ping/pong 协议，消除服务端空连接 WARNING 日志

### Fixed - 2026-02-19

- 修复 Bash 5.2+ 模板替换中 `&` 和 `\` 被特殊解释的问题

### Added - 2026-02-18

#### 普通消息使用提示

- 为普通消息增加使用提示
- 记录未处理请求日志

### Added - 2026-02-17

#### Skill 和 AskUserQuestion 工具支持

- 新增 Skill 工具支持及权限规则空值通配符处理
- 支持 AskUserQuestion 工具的飞书通知

#### 注册授权卡片增强

- 注册授权卡片增加完整权限说明和安全风险提示

### Changed - 2026-02-17

- 移除按钮和消息映射中的 `callback_url`，统一从 `BindingStore` 获取
- 修复分离部署模式下 `callback_url` 获取问题

### Added - 2026-02-16

- 注册接口支持 `X-Forwarded-For` 获取真实客户端 IP
- Stop 通知卡片显示 `--resume` 指令，标题包含 session-id 便于搜索
- `FEISHU_OWNER_ID` 限制为 user_id 格式，避免换应用后认证失败
- 新建用户使用指南，集中说明飞书端交互方式

### Fixed - 2026-02-16

- MCP 工具权限规则移除参数后缀，匹配 Claude Code 实际格式
- 修复 Bash 兼容性、TOCTOU 竞态，提取公共工具函数

### Changed - 2026-02-16

- 拆分部署文档，修复文档错误和过时引用
- 将文档按用途归类到 deploy/design/reference 子目录

### Fixed - 2026-02-15

- 修复多个安全问题（命令注入、XSS、时序攻击）及兼容性问题
- 优化安全性与健壮性：curl headers 使用数组避免注入、socket 权限收紧
- 修复 `handle_socket_client` 多个异常处理和变量管理问题

### Changed - 2026-02-15

- 将 `AuthTokenStore` 和 `SessionChatStore` 拆分到独立 services 模块
- 重命名 Store 类与文件使命名更准确
- 重命名 Python 文件为符合 PEP 8 规范

### Performance - 2026-02-15

- 优化 JSON 解析性能，新增 `json_get_multi` 批量获取字段
- python3 解析器安全处理中间键不存在

### Added - 2026-02-14

#### Stop 事件通知优化

- 优化 Stop 事件通知，聚合多轮回复并展示思考过程

#### 多命令配置

- 支持 `CLAUDE_COMMAND` 多命令配置
- 新增 `/reply` 指令切换命令继续会话

### Added - 2026-02-12

- `/new` 指令常用目录旁新增浏览按钮
- 移除目录浏览 limit 限制
- 目录历史自动过滤不存在的路径

### Added - 2026-02-11

#### /new 指令卡片优化

- 优化 `/new` 指令卡片布局与交互
- 标签与输入控件同行对齐
- 提示词支持多行输入
- 创建会话卡片显示所选目录和提示词

#### FEISHU_AT_USER 优化

- 空值时默认 @ `FEISHU_OWNER_ID`
- 支持 `off` 禁用

### Fixed - 2026-02-11

- 将 AutoRegister 注册移到 HTTP 服务启动后，修复单机部署竞态条件

### Added - 2026-02-10

- 增强 `/new` 指令目录选择卡片：支持自定义路径输入和动态目录浏览

### Added - 2026-02-09

- vscode-ssh-proxy 添加彩色输出和 autossh 自动重连支持
- 为 `/new` 指令添加工作目录选择卡片，支持从历史目录快速选择

### Added - 2026-02-07

#### 飞书注册卡片升级

- 飞书注册卡片升级 schema 2.0
- 支持点击按钮后动态更新卡片状态
- 新增解绑功能

#### 飞书消息回复能力

- 新增 `reply_text`/`reply_card` API
- 所有通知消息支持回复模式

#### /new 指令

- 添加 `/new` 指令支持飞书发起新 Claude 会话

### Added - 2026-02-06

#### 消息路由机制

- 实现基于 `chat_id` 的消息路由机制
- 支持 `session_id` 与群聊的映射存储和查询

#### 安全增强

- 添加卡片操作者身份验证，确保只有本人才能点击权限按钮
- 增强飞书网关权限验证

#### Shell 兼容性

- 增强 shell 兼容性，支持 zsh、fish 等主流终端的别名加载

### Changed - 2026-02-06

- 使用 `owner_id` 替代 `receive_id` 配置，简化飞书网关鉴权流程

### Added - 2026-02-05

#### 飞书网关双向认证

- 实现飞书网关注册与双向认证机制
- 实现 OpenAPI 模式下前端调用 `/feishu/send` 的双向认证

### Fixed - 2026-02-04

- 新增安全分析与部署模式文档
- 优化 `request_id` 生成降低可预测性

### Added - 2026-02-03

- 新增 `CLAUDE_COMMAND` 环境变量支持自定义 Claude 命令和别名
- 飞书相关网络请求添加无代理配置，避免系统代理干扰

### Changed - 2026-02-03

- 支持飞书 post 类型消息解析，统一提取纯文本并清理 @提及

### Added - 2026-02-02

#### 会话继续功能

- 支持飞书回复继续 Claude 会话
- 会话继续新增飞书错误通知

### Changed - 2026-02-02

- 新增日志脱敏并国际化错误提示
- 统一响应格式并优化代码结构

### Added - 2026-02-01

#### OpenAPI 分离部署

- 支持 OpenAPI 模式下飞书网关与 Callback 服务分离部署

### Fixed - 2026-02-01

- 修复 `send_feishu_text` 函数 JSON 格式错误和返回值缺失

### Changed - 2026-02-01

- 简化飞书日志调用并新增卡片发送日志记录

### Added - 2026-01-31

#### 飞书 OpenAPI 消息发送模式

- 新增飞书 OpenAPI 消息发送模式
- 支持 `webhook`/`openapi`/`both` 三种方式

### Changed - 2026-01-31

- 移除 both 模式，重构飞书发送逻辑抽取公共函数
- 将 `session_slug` 重命名为 `session_id`，统一使用 session_id 前8位作为会话标识

#### 配置项重命名与默认值调整 (config-rename-and-defaults)

- 重命名配置项，提升语义清晰度：
  - `REQUEST_TIMEOUT` → `PERMISSION_REQUEST_TIMEOUT`
  - `CLOSE_PAGE_TIMEOUT` → `CALLBACK_PAGE_CLOSE_DELAY`
- 调整默认值：
  - `PERMISSION_REQUEST_TIMEOUT`: 300s → 600s（10 分钟）
  - Hook timeout: 360s → 660s（匹配服务端超时 + 60s 缓冲）
- 重组 `.env.example` 配置分类，新增配置速查表
- 同步更新 `install.sh`、`README.md`、`QUICKSTART.md` 等文档

### Changed - 2026-01-30

- stop hook 支持从子代理目录提取 assistant 消息

### Added - 2026-01-29

- `FEISHU_AT_ALL` 重构为 `FEISHU_AT_USER`，支持 @ 指定用户

### Changed - 2026-01-29

- 调整 Stop 消息长度默认值为 5000
- 统一飞书 HTTP 超时常量

### Fixed - 2026-01-28

- hook 进程不存在时返回 410 错误，明确告知决策无法送达

### Added - 2026-01-27

#### 权限请求卡片会话信息 (permission-card-session-info)

- 权限请求卡片新增会话信息显示
- 显示 session_id 前 8 位，便于区分不同会话的权限请求
- 更新 `permission-card.json` 和 `permission-card-static.json` 模板
- 注册 hook PID 实时检测终端响应，移除冗余的 socket 存活检查

### Changed - 2026-01-27

- 优化安装脚本输出格式，补充文档配置说明

### Added - 2026-01-26

#### Stop 事件完成通知 (stop-event-notification)

- 新增 `src/hooks/stop.sh` 独立 Stop 事件处理器
- 从 transcript 文件中提取 Claude 最终响应内容
- 支持显示会话标识（session_id 前8位）
- 新增 `STOP_MESSAGE_MAX_LENGTH` 配置（默认 2000 字符）
- 新增 `stop-card.json` 飞书卡片模板
- 任务完成后自动发送飞书通知，包含 Claude 响应摘要
- `src/hooks/webhook.sh` 重构：移除内联飞书卡片，统一使用 `feishu.sh` 函数
- `install.sh` 更新：同时配置 PermissionRequest 和 Stop 两个事件的 Hook

#### 飞书 @ 用户配置 (feishu-at-user-config)

- 新增 `FEISHU_AT_USER` 环境变量配置（默认为空）
- 支持 `all`（@ 所有人）、`ou_xxx`（open_id）、user_id

#### 权限通知延迟发送 (permission-notify-delay)

- 新增 `PERMISSION_NOTIFY_DELAY` 环境变量配置（默认 60 秒）
- 支持在权限请求后延迟指定秒数再发送飞书通知
- 延迟期间用户在终端响应时，自动取消通知发送（Claude Code 会 SIGKILL 终止 hook）
- 延迟期间每秒检测父进程状态，父进程退出时跳过发送
- 用途：避免快速连续请求时的消息轰炸

#### VSCode SSH 远程开发代理

- 新增 VSCode SSH 远程开发代理
- 支持通过反向 SSH 隧道自动唤起本地 VSCode 窗口
- VSCode SSH 代理新增 `--ssh-port` 参数

#### session_id 追踪

- 为前后端通信添加 `session_id` 追踪

### Fixed - 2026-01-26

#### 用户响应时连接状态检测 (socket-state-realtime-check)

- 修复用户点击按钮响应时可能因清理线程延迟而导致响应失败的问题
- 用户点击按钮时实时检测 socket 连接状态，不再依赖后台清理线程的延迟检测
- 确保用户响应时能立即获得准确的连接状态
- 修复 VSCode 代理 HOME 软链接路径不匹配及健康检查正则问题

### Changed - 2026-01-26

- 重构目录结构，统一将源代码迁移至 `src` 目录

### Added - 2026-01-25

- 重组测试文档到 `test/` 目录，新增权限请求测试脚本

### Added - 2026-01-23

#### VSCode 自动跳转 (add-vscode-redirect)

- 点击飞书卡片按钮后，自动跳转到 VSCode 并聚焦到项目目录
- 新增 `VSCODE_URI_PREFIX` 环境变量配置:
  - 支持本地开发: `vscode://file`
  - 支持 SSH Remote: `vscode://vscode-remote/ssh-remote+server`
  - 支持 WSL: `vscode://vscode-remote/wsl+Ubuntu`
- 响应页面增强:
  - 显示"正在跳转到 VSCode..."提示
  - 跳转失败时显示手动打开链接和 VSCode 设置提示
  - 根据本地/远程自动显示对应的配置项

#### 统一配置读取

- 新增统一配置读取模块，支持自动从 `.env` 文件加载配置

### Fixed - 2026-01-23

- 修复倒计时显示和工具配置路径问题

### Changed - 2026-01-23

- 抽取项目路径管理逻辑到统一的 `project.sh` 库

### Added - 2026-01-22

- 添加权限请求 command 日志功能，按日期和会话 ID 保存命令历史

### Fixed - 2026-01-22

- 修复命令中 `&` 符号在飞书卡片显示异常的问题

### Added - 2026-01-21

- 权限请求卡片支持 @所有人 以触发消息横幅

### Added - 2026-01-20

#### 飞书卡片回传交互 (card-callback-handler)

- 新增飞书卡片按钮回传交互支持，用户点击按钮后飞书内直接显示 toast 提示
- 新增 `buttons-openapi.json` 模板，使用 `callback` 类型按钮
- `build_permission_buttons()` 根据 `FEISHU_SEND_MODE` 自动选择按钮类型
  - `webhook` 模式：使用 `open_url` 类型按钮（点击跳转浏览器）
  - `openapi` 模式：使用 `callback` 类型按钮（飞书内直接响应）
- 新增 `src/server/services/decision_handler.py` 统一决策处理逻辑
- `RequestManager.resolve()` 返回值增加错误码，避免字符串匹配判断
- 新增飞书事件 `card.action.trigger` 处理支持
- 配置文档补充飞书事件订阅配置步骤

### Changed - 2026-01-20

- 飞书卡片模板统一升级至 2.0 格式
- 完善文档并升级通用通知卡片格式

### Fixed - 2026-01-20

- 为拒绝运行和拒绝并中断按钮添加跳转链接
- 修复权限请求卡片 JSON 格式错误

### Added - 2026-01-19

#### 回调页面自动关闭

- 实现回调页面自动关闭功能
- 支持环境变量配置超时时间

#### 飞书卡片模板化 (extract-feishu-card-templates)

- 将飞书卡片的 JSON 构造逻辑从 Shell 脚本抽离为独立的模板文件
- 新增 `templates/feishu/` 目录,存放卡片模板:
  - `permission-card.json` - 权限请求卡片(交互模式)
  - `permission-card-static.json` - 权限请求卡片(静态模式)
  - `notification-card.json` - 通用通知卡片
  - `buttons.json` - 交互按钮配置
  - `README.md` - 模板使用说明和变量清单
- 新增模板渲染函数:
  - `validate_template()` - 验证模板文件 JSON 格式
  - `render_template()` - 核心模板渲染函数(支持变量替换和 JSON 转义)
  - `render_card_template()` - 卡片模板渲染包装函数
- 重构卡片构建函数使用模板:
  - `build_permission_card()` - 权限请求卡片
  - `build_notification_card()` - 通用通知卡片
  - `build_permission_buttons()` - 交互按钮
- 支持环境变量 `FEISHU_TEMPLATE_PATH` 自定义模板目录
- 移除硬编码的 JSON 字符串拼接逻辑

**优势**:
- 维护便利:直接编辑 JSON 模板即可更新卡片样式,无需修改代码
- 版本管理:模板独立存储,可轻松回滚或升级
- 扩展性强:新增卡片类型只需添加新模板文件
- 向后兼容:保持现有 API 接口不变

### Added - 2026-01-18

#### 降级文本通知

- 飞书卡片发送失败时自动发送降级文本通知
- 修复飞书卡片 Bash 命令转义问题

#### 模块化重构

- 项目结构模块化重构，修复 Socket 服务检测逻辑
- 模块化重构权限通知功能，统一工具配置，消除代码重复
- 添加客户端超时兜底机制，抽取共享超时配置模块
- 优化 hooks 配置合并逻辑，保留现有其他配置

### Changed - 2026-01-18

- 优化环境变量配置提示，自动检测 shell 类型并提示配置文件
- 移除冗余的 server_stdout.log

### Fixed - 2026-01-17

- 修复始终允许写入 `None(*)` 的 bug
- 添加 Read 工具卡片适配
- 修复重复发送卡片问题
- 优化日志打印目录

### Added - 2026-01-16

- 优化飞书卡片的显示问题
- 更新超时机制

### Changed - 2026-01-16

- 将飞书卡片发送逻辑从后端迁移至前端脚本

### Fixed - 2026-01-16

- 修复 socket 连接过早关闭导致决策响应不完整的问题
- 后端未启动时回退终端而非拒绝
- 任何服务错误都回退终端而非拒绝，只有用户明确拒绝才 deny
- 超时回退终端 & 死连接检测 & 日志时间戳修复
- 修复依赖检测的 bug

### Added - 2026-01-15

#### 可交互权限控制 (add-interactive-permission-control)

- 实现飞书卡片按钮交互，用户可直接在飞书中批准/拒绝权限请求
- 新增回调服务 (`callback-server/server.py`)，通过 HTTP 接收按钮操作
- 使用 Unix Domain Socket 实现进程间通信
- 支持四种操作：
  - 批准运行 (allow)
  - 始终允许 (allow + 持久化规则)
  - 拒绝运行 (deny)
  - 拒绝并中断 (deny + interrupt)
- "始终允许"功能自动写入权限规则到 `.claude/settings.local.json`
- 实现降级模式：回调服务不可用时仅发送通知

#### 移除服务器端超时 (remove-server-timeout)

- 移除人为的服务器端 TTL 超时机制
- 请求有效性完全由 socket 连接状态决定
- 改进错误提示，区分"已被处理"和"连接已断开"
- 清理机制改为基于连接状态而非时间

#### 移除 jq 依赖 (remove-jq-dependency)

- 实现使用 grep/sed/awk 等原生命令解析 JSON
- 优先使用 jq（如可用），否则回退到原生命令
- 降低系统依赖要求

### Fixed

- 修复 socket 通信中的 half-close 问题
- 改进 base64 编码传输以处理特殊字符
- 修复管道数据传递问题（从 heredoc 改为管道）

### Technical - 2026-01-15

#### 服务器端统一超时控制 (server-side-timeout-control)

- **移除客户端超时**:
  - `socket-client.py` 不再设置超时，改为无限等待服务器响应
  - 移除 `PERMISSION_TIMEOUT` 环境变量
  - 客户端等待服务器主动关闭连接

- **服务器端可配置超时**:
  - 新增 `PERMISSION_REQUEST_TIMEOUT` 环境变量（默认: 300 秒）
  - 设为 0 可完全禁用超时清理
  - 清理线程定期检查并关闭超时的 pending 请求
  - 超时后主动关闭 socket 连接，客户端收到后返回 deny

- **优势**:
  - 服务器端统一管理超时策略
  - 避免客户端和服务器超时不一致问题
  - 更灵活的配置（禁用/调整超时时间）

#### 增强调试和日志功能 (enhance-debug-logging)

- **日志系统增强**:
  - 添加文件日志输出 (`log/callback_YYYYMMDD.log`)
  - 毫秒级时间戳格式
  - DEBUG 级别详细日志
  - Socket 客户端独立调试日志 (`/tmp/socket-client-debug.log`)

- **Socket 通信改进**:
  - 服务器端接收超时设置（5 秒），避免永久阻塞
  - 详细的时间跟踪（总耗时、等待耗时、读取耗时）
  - Socket 连接状态检查和日志记录
  - 长度前缀协议的详细传输日志

- **错误处理增强**:
  - 添加异常 traceback 输出
  - 区分不同类型的连接错误
  - 更精确的错误信息（包括耗时信息）

- **数据传递修复**:
  - 将 heredoc (`<<<`) 改为管道 (`echo |`) 传递
  - 添加进程退出码记录
  - stderr 重定向到日志以便调试

### Technical Details

**项目架构**:
```
Claude Code → PermissionRequest hook
    ↓
permission-notify.sh
    ↓ (Unix Socket)
callback-server (Python HTTP)
    ↓ (HTTP POST)
飞书 Webhook
    ↓ (用户点击按钮)
callback-server (接收回调)
    ↓ (Unix Socket)
permission-notify.sh
    ↓ (JSON output)
Claude Code
```

**环境变量**:
- `FEISHU_WEBHOOK_URL` - 飞书 Webhook URL（必需）
- `CALLBACK_SERVER_URL` - 回调服务外部访问地址（默认: http://localhost:8080）
- `CALLBACK_SERVER_PORT` - HTTP 服务端口（默认: 8080）
- `PERMISSION_SOCKET_PATH` - Unix Socket 路径（默认: /tmp/claude-permission.sock）
- `PERMISSION_REQUEST_TIMEOUT` - 服务器端超时秒数（需为正整数，默认: 600）

**依赖**:
- 可交互模式: socat, python3, curl
- 降级模式: curl (可选 jq)
