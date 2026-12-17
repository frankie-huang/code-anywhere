#!/usr/bin/env python3
"""PlatformConfigurator — IM 平台特有配置的策略类（参照 JsonHookConfigurator 范式）

由安装入口（setup_init.py）导入，不直接执行。每个环节一个 configure_* 方法：
交互问询 + 校验 + 写 env；平台没有的环节不覆盖（基类空实现）。
"""

import os
import sys
from typing import Optional

from setup_common import TerminalUI
from utils.atomic_json import atomic_load_json


# =============================================================================
# PlatformConfigurator — IM 平台配置策略（参照 JsonHookConfigurator 范式）
# =============================================================================

class PlatformConfigurator:
    """IM 平台特有配置的策略基类

    平台差异收敛为本类声明的钩子——新平台必须显式回答（或接受默认），
    而不是在 SetupInit.run() 里散落 if platform ==。写操作约定：
    configure_* 交互段只改 env 内存态（取消初始化可全身而退），
    持久副作用（文件落盘/清理）放 finalize——它在最终"确认写入"后执行。
    """

    def __init__(self, env, deps, source_dir):
        self.env = env                 # .env 读写（EnvManager）
        self.deps = deps               # 依赖检测/安装（DependencyChecker）
        self.source_dir = source_dir   # 项目根（runtime 等派生路径的锚点）

    @property
    def runtime_dir(self):
        """运行时状态目录——与 shell 侧（core.sh）一致固定项目根 runtime/"""
        return os.path.join(self.source_dir, 'runtime')

    def configure_connection(self):
        """部署模式与平台连接（凭证 / 扫码 / 残留清理）"""

    def configure_identity(self):
        """owner 身份配置"""

    def configure_session_mode(self):
        """会话模式（无此概念的平台不覆盖）"""

    def confirm_clear_gateway_config(self, reason):
        """确认后清除分离部署残留的 GATEWAY_URL（新旧两键）

        两平台共用：切到单机形态时残留的网关地址会让运行时连旧远程
        网关而非本机。老 .env 里可能只有旧键（env.set 找不到键会
        追加，故逐键先判断）
        """
        if not self.env.get_gateway_url():
            return
        TerminalUI.select_action_or_exit(
            f"检测到已有分离部署配置，{reason}，需要清除 GATEWAY_URL",
            options=[("确认清除", ""), ("取消", "退出初始化")])
        for key in ('GATEWAY_URL', 'FEISHU_GATEWAY_URL'):
            if self.env.get(key):
                self.env.set(key, '')
        TerminalUI.print_info("GATEWAY_URL 将被清除")

    def public_callback_url_hint(self) -> Optional[str]:
        """公网回调提示文案：None 表示无需公网（CALLBACK_SERVER_URL
        的输入提示与是否强调公网由平台给出）"""
        return None

    def install_sdk(self):
        """SDK 安装引导（如飞书 lark-oapi；无 SDK 依赖的平台不覆盖）"""

    def finalize(self):
        """确认写入后的持久副作用（token 落盘等）；取消初始化时不执行。
        失败应直接终止（sys.exit）——向导停止即是最强的「不启动」"""
        return


class FeishuConfigurator(PlatformConfigurator):
    """飞书：部署模式选择 + 应用凭证/owner/会话模式 + SDK 引导"""

    def __init__(self, env, deps, source_dir):
        super().__init__(env, deps, source_dir)
        # lark-oapi 决定长连接/HTTP 回调模式（凭证项与公网提示都依赖）
        self.has_lark_oapi = deps.check_lark_oapi()
        self.deploy_idx = 0   # configure_connection 写入，identity/hint 读取

    def configure_connection(self):
        TerminalUI.print_section("飞书连接")
        existing_gateway = self.env.get_gateway_url()
        default_deploy = 1 if existing_gateway else 0

        self.deploy_idx = TerminalUI.select_option("选择部署模式", [
            ("单机部署", "本机配置飞书应用凭证"),
            ("分离部署", "通过网关连接，无需本机配置凭证"),
        ], default=default_deploy)

        self.env.set('FEISHU_SEND_MODE', 'openapi')

        if self.deploy_idx == 0:
            self.confirm_clear_gateway_config("切换到单机模式")

            app_id = TerminalUI.input_or_keep("FEISHU_APP_ID", existing=self.env.get('FEISHU_APP_ID'), required=True)
            app_secret = TerminalUI.input_or_keep("FEISHU_APP_SECRET", existing=self.env.get('FEISHU_APP_SECRET'),
                                               required=True, secret=True)
            self.env.set('FEISHU_APP_ID', app_id)
            self.env.set('FEISHU_APP_SECRET', app_secret)

            if not self.has_lark_oapi:
                token = TerminalUI.input_or_keep("FEISHU_VERIFICATION_TOKEN",
                                                 existing=self.env.get('FEISHU_VERIFICATION_TOKEN'), required=True,
                                                 secret=True,
                                                 hint="未检测到 lark-oapi 依赖，需使用 HTTP 回调模式\n从飞书开放平台 -> 事件与回调 -> 加密策略 获取")
                self.env.set('FEISHU_VERIFICATION_TOKEN', token)
            else:
                TerminalUI.print_success("已检测到 lark-oapi，将使用长连接模式（无需 Verification Token）")
        else:
            if self.env.get('FEISHU_APP_ID') or self.env.get('FEISHU_APP_SECRET'):
                TerminalUI.select_action_or_exit("检测到已有单机部署配置，切换到分离模式需要清除应用凭证", options=[
                    ("确认清除", "清除 APP_ID、APP_SECRET、VERIFICATION_TOKEN"), ("取消", "退出初始化")])
                self.env.set('FEISHU_APP_ID', '')
                self.env.set('FEISHU_APP_SECRET', '')
                self.env.set('FEISHU_VERIFICATION_TOKEN', '')
                TerminalUI.print_info("应用凭证配置将被清除")

            def _validate_gateway_url(v):
                if ' ' in v:
                    return "地址中不能包含空格"
                if not (v.startswith('http://') or v.startswith('https://')
                        or v.startswith('ws://') or v.startswith('wss://')):
                    return "请输入 http://、https://、ws:// 或 wss:// 开头的地址"
                return None

            gateway_url = TerminalUI.input_or_keep("GATEWAY_URL", existing=existing_gateway,
                                                   required=True, validate=_validate_gateway_url)
            self.env.set('GATEWAY_URL', gateway_url)
            # 清掉旧键，避免 .env 里两个键留下不一致的值
            if self.env.get('FEISHU_GATEWAY_URL'):
                self.env.set('FEISHU_GATEWAY_URL', '')

    def configure_identity(self):
        TerminalUI.print_section("用户身份")

        def _validate_owner_id(v):
            if (v.startswith('ou_') or   # open_id
                v.startswith('oc_') or   # chat_id
                v.startswith('on_') or   # union_id
                '@' in v):               # email
                return "必须使用 user_id 格式（不能是 open_id/union_id/chat_id/email）"
            return None

        existing_owner = self.env.get('FEISHU_OWNER_ID')
        owner_hint = "飞书用户 ID（user_id 格式），获取方式见飞书开放平台文档"
        if self.deploy_idx == 0:
            owner_id = TerminalUI.input_or_keep("FEISHU_OWNER_ID", existing=existing_owner,
                                                required=False, hint=owner_hint, validate=_validate_owner_id)
            if not owner_id:
                TerminalUI.print_info("不配置则本服务仅作为纯网关服务")
        else:
            owner_id = TerminalUI.input_or_keep("FEISHU_OWNER_ID", existing=existing_owner,
                                                required=True, hint=owner_hint, validate=_validate_owner_id)
        self.env.set('FEISHU_OWNER_ID', owner_id)

    def configure_session_mode(self):
        # section 标题由主流程《会话设置》出
        modes = ['message', 'thread', 'group']
        existing_mode = self.env.get('FEISHU_SESSION_MODE')
        default_mode = modes.index(existing_mode) if existing_mode in modes else 0

        mode_idx = TerminalUI.select_option("选择会话模式", [
            ("message", "普通模式，所有会话消息在同一个聊天窗口中"),
            ("thread", "话题模式，每个会话收敛到独立话题"),
            ("group", "群聊模式，每个会话自动创建独立群聊"),
        ], default=default_mode)

        selected_mode = modes[mode_idx]
        self.env.set('FEISHU_SESSION_MODE', selected_mode)

        if selected_mode in ('message', 'thread'):
            def _validate_chat_id(v):
                if ' ' in v:
                    return "群聊 ID 中不能包含空格"
                if not v.startswith('oc_'):
                    return "群聊 ID 应以 oc_ 开头"
                return None

            chat_id = TerminalUI.input_or_keep("FEISHU_CHAT_ID", existing=self.env.get('FEISHU_CHAT_ID'), required=False,
                                            hint="指定消息发送到某个群聊（oc_ 开头的群聊 ID）\n不配置则默认发送到用户与机器人的私聊会话中",
                                            validate=_validate_chat_id)
            self.env.set('FEISHU_CHAT_ID', chat_id)

            if selected_mode == 'thread':
                # 话题模式下默认目录会话的展示位置：配置了默认目录才有
                # 意义（消费端见 feishu/utils.py 的 _should_reply_in_thread
                # ——非 thread 模式不读取此键，留旧值无害）
                chat_dir = self.env.get('DEFAULT_CHAT_DIR')
                if chat_dir:
                    existing_follow = (self.env.get('DEFAULT_CHAT_FOLLOW_THREAD') or 'true').lower() in ('true', '1', 'yes')
                    follow_idx = TerminalUI.select_option("工作目录为默认目录的会话，回复是否收进话题？", [
                        ("收进话题", "与其他会话一致，回复收敛到话题详情（默认）"),
                        ("主界面显示", "该目录会话的回复固定显示在主界面，不折叠进话题"),
                    ], default=0 if existing_follow else 1,
                        hint="话题模式下，默认目录的会话可固定在主界面显示")
                    self.env.set('DEFAULT_CHAT_FOLLOW_THREAD', 'true' if follow_idx == 0 else 'false')
        else:
            TerminalUI.print_warning(f"群聊模式需要飞书应用开通应用身份的 {TerminalUI.BOLD}im:chat{TerminalUI.NC} 权限")
            TerminalUI.print_dim("请确保已在飞书开放平台 -> 应用管理 -> 权限管理 中添加")

            def _validate_days(v):
                try:
                    if int(v) < 0:
                        raise ValueError
                except ValueError:
                    return "请输入非负整数"
                return None

            def _validate_bool(v):
                if v.strip().lower() not in ('true', 'false'):
                    return "请输入 true 或 false"
                return None

            results = TerminalUI.review_settings("群聊配置", [
                ("FEISHU_GROUP_NAME_PREFIX", self.env.get('FEISHU_GROUP_NAME_PREFIX') or '', None,
                 "群聊名称前缀，完整格式: {前缀} - #{序号} - {目录名} - {YYYYMMDD}"),
                ("FEISHU_GROUP_DISSOLVE_DAYS", self.env.get('FEISHU_GROUP_DISSOLVE_DAYS') or '0', _validate_days,
                 "空闲自动解散天数，0 = 不自动解散"),
                ("FEISHU_GROUP_PREFIX_CHAT_ID",
                 'true' if (self.env.get('FEISHU_GROUP_PREFIX_CHAT_ID') or '').lower() in ('true', '1', 'yes')
                 else 'false', _validate_bool,
                 "true = prompt 前附加 [来自群 oc_xxx]，让 Agent 识别来源群"),
            ], hint="自动创建的群聊的命名、生命周期与 prompt 前缀")
            self.env.set('FEISHU_GROUP_NAME_PREFIX', results['FEISHU_GROUP_NAME_PREFIX'])
            self.env.set('FEISHU_GROUP_DISSOLVE_DAYS', results['FEISHU_GROUP_DISSOLVE_DAYS'] or '0')
            self.env.set('FEISHU_GROUP_PREFIX_CHAT_ID',
                         (results['FEISHU_GROUP_PREFIX_CHAT_ID'] or 'false').strip().lower())

            existing_cowork = (self.env.get('FEISHU_GROUP_ALLOW_COWORK') or '').lower() in ('true', '1', 'yes')
            cowork_idx = TerminalUI.select_option("是否开启群聊协作模式？", [
                ("关闭", "仅会话创建者可在群内对话（默认）"),
                ("开启", "群内所有成员均可参与对话，消耗创建者额度"),
            ], default=1 if existing_cowork else 0,
                hint="开启后群内消息会在 prompt 前附加发送者 ID（如 [来自群成员 ou_xxx]），便于 Agent 区分说话人")
            self.env.set('FEISHU_GROUP_ALLOW_COWORK', 'true' if cowork_idx == 1 else 'false')

    def public_callback_url_hint(self) -> Optional[str]:
        # 单机 + 无 lark-oapi（HTTP 回调模式，事件订阅需公网地址）；
        # 分离 + HTTP 模式（网关需回传 callback）
        if self.deploy_idx == 0:
            if self.has_lark_oapi:
                return None
            return ("HTTP 回调模式需要服务地址可被公网访问\n"
                    "请填入公网可达地址，后续请使用该地址配置飞书开放平台的事件订阅地址")
        actual_gateway = self.env.get_gateway_url()
        if not (actual_gateway and not actual_gateway.startswith('ws')):
            return None
        return ("分离部署的 HTTP 连接模式需要服务地址可被网关访问\n"
                "请填入网关可达的地址")

    def install_sdk(self):
        """单机模式 + 无 lark-oapi + 无 token 时引导安装"""
        if self.has_lark_oapi:
            return

        # 重新加载 .env 检查部署模式
        self.env.load()
        gateway = self.env.get_gateway_url()
        if gateway:
            return  # 分离部署不需要

        token = self.env.get('FEISHU_VERIFICATION_TOKEN')
        if token:
            return  # 有 token，用 HTTP 回调模式

        TerminalUI.print_section("安装 lark-oapi")
        TerminalUI.print_warning("单机模式未配置 Verification Token，需要安装 lark-oapi（长连接模式）")
        TerminalUI.print_text()

        if self.deps.check_python_version('3.8'):
            idx = TerminalUI.select_option("是否现在安装 lark-oapi？", [
                ("安装", "推荐，支持长连接模式，无需公网 IP"),
                ("跳过", "启动后可能无法接收飞书事件"),
            ])
            if idx == 0:
                self.deps.install_lark_oapi()
            else:
                TerminalUI.print_warning("跳过安装，启动后可能无法接收飞书事件")
                TerminalUI.print_dim(f"手动安装: {sys.executable} -m pip install lark-oapi")
        else:
            TerminalUI.print_warning("当前 Python 版本低于 3.8，无法安装 lark-oapi")
            TerminalUI.print_dim("请升级 Python 或在 .env 中配置 FEISHU_VERIFICATION_TOKEN")


class WeChatConfigurator(PlatformConfigurator):
    """微信：扫码登录即完成 owner 配置（单机默认，支持分离部署）

    无飞书的凭证/owner_id 输入/会话模式概念；FEISHU_SEND_MODE=openapi
    仍是 config 派生本机网关地址的前提（config.py:348），键名泛化归
    tasks 6.2。
    """

    def __init__(self, env, deps, source_dir):
        super().__init__(env, deps, source_dir)
        self._staged_login = None   # 扫码结果暂存，finalize 才落盘

    def configure_connection(self):
        TerminalUI.print_section("微信连接")
        default_deploy = 1 if self.env.get_gateway_url() else 0
        self.deploy_idx = TerminalUI.select_option("选择部署模式", [
            ("单机部署", "callback 与网关同进程（默认）"),
            ("分离部署", "本机作为 callback 连接远程网关，网关侧轮询"),
        ], default=default_deploy)

        # openapi 是 config 派生本机网关地址的前提（键名泛化归 tasks 6.2）
        self.env.set('FEISHU_SEND_MODE', 'openapi')

        if self.deploy_idx == 0:
            self.confirm_clear_gateway_config("切换到单机模式")
        else:
            # 分离部署：网关地址必填（http(s) 网关回调 / ws(s) 隧道，
            # 推荐后者——callback 无需公网可达）
            existing_gateway = self.env.get_gateway_url()

            def _validate_gateway_url(v):
                if ' ' in v:
                    return "地址中不能包含空格"
                if not (v.startswith('http://') or v.startswith('https://')
                        or v.startswith('ws://') or v.startswith('wss://')):
                    return "请输入 http://、https://、ws:// 或 wss:// 开头的地址"
                return None

            gateway_url = TerminalUI.input_or_keep(
                "GATEWAY_URL", existing=existing_gateway, required=True,
                hint="远程网关地址，推荐 ws:// 格式（WS 隧道，本机无需公网）",
                validate=_validate_gateway_url)
            self.env.set('GATEWAY_URL', gateway_url)
            if self.env.get('FEISHU_GATEWAY_URL'):
                self.env.set('FEISHU_GATEWAY_URL', '')

        self._configure_login()

    def public_callback_url_hint(self) -> Optional[str]:
        return None   # 事件经 Long-Poll 拉取，无回调订阅

    def _read_token_record(self):
        """无副作用直读 token 文件（store.initialize 会 makedirs）。
        解析单源在 atomic_load_json；读取异常（含编码错误）在此
        当"无有效登录"引导重扫——store 不做此容错（空 dict 会触发
        写路径覆盖原数据），向导是交互进程才有此策略"""
        try:
            data = atomic_load_json(
                os.path.join(self.runtime_dir, 'wechat_token.json'))
        except (OSError, ValueError):
            # UnicodeDecodeError ⊂ ValueError：非 UTF-8 文件等
            return None
        token, owner = data.get('bot_token'), data.get('owner_id')
        if isinstance(token, str) and isinstance(owner, str) and token and owner:
            return (token, owner)
        return None

    def _configure_login(self):
        """扫码登录：结果暂存 _staged_login，finalize 才落盘"""
        TerminalUI.print_section("微信登录")

        from platforms.wechat_login import login
        from platforms.wechat_ilink_client import DEFAULT_BASE_URL

        existing_login = self._read_token_record()

        if existing_login:
            _token, owner_id = existing_login
            TerminalUI.print_info(f"当前已登录 owner: {owner_id[:24]}...")
            choice = TerminalUI.select_option("如何处理当前登录？", [
                ("保留", "沿用当前微信账号，跳过扫码"),
                ("重新扫码", "切换微信账号——旧凭据即刻作废且不可恢复"),
            ])
            if choice == 0:
                self.env.set('WECHAT_OWNER_ID', owner_id)
                return

        TerminalUI.print_info("请在终端展示的二维码有效期内用微信扫码确认")
        result = login(DEFAULT_BASE_URL, interactive=True)
        if not result:
            TerminalUI.print_error("扫码登录失败或超时，请重试初始化")
            sys.exit(1)
        bot_token, owner_id = result

        # 暂存而非立即落盘——中途取消零残留
        self._staged_login = (bot_token, owner_id)
        self.env.set('WECHAT_OWNER_ID', owner_id)
        TerminalUI.print_success(f"登录成功，owner: {owner_id[:24]}...")
        # 扫码成功即提示激活（不接 login 的步骤编号——中间隔向导
        # 与重启输出，编号链会断）
        TerminalUI.print_info(
            "下一步：服务启动后，在微信中给 bot 发送 /bind 完成绑定激活"
            "（若答复「当前没有待完成的注册绑定」则已自动续期，无需操作）")

    def finalize(self):
        """提交暂存的登录结果，覆盖即切账号；失败退出（重跑重扫即可）"""
        if not self._staged_login:
            return
        bot_token, owner_id = self._staged_login
        try:
            from stores.wechat_token_store import WeChatTokenStore
            store = WeChatTokenStore.initialize(self.runtime_dir)
            save_ok = store.save(bot_token, owner_id)
        except OSError as e:
            TerminalUI.print_error(f"runtime 目录不可用：{e}")
            save_ok = False
        if not save_ok:
            TerminalUI.print_error(
                "token 落盘失败：.env 已写入新配置但微信 token 未落盘，"
                "修复 runtime 目录权限后重跑初始化即可完成（需重新扫码）")
            sys.exit(1)
        self._staged_login = None
