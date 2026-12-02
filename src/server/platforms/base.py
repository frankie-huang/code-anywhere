"""IM 平台适配器抽象基类

定义 Hook/Server 与具体 IM 平台之间的平台无关接口。业务层（main.py /
handlers / services）只调用本模块的抽象方法，各 IM 平台在各自 adapter 中
提供具体实现（见 feishu_adapter.py）。

接口分四档（段内方法按此排序，强制力从强到弱）：
  1. @abstractmethod —— 必备：平台必须实现，否则无法实例化
  2. 默认 raise —— 条件必备：需要该能力的平台必须实现（漏覆盖在首次
     调用即炸），但特定类平台可合法不实现（如免授权平台之于 start_*）
  3. 默认实现（无装饰器）—— 可选能力，未覆盖时走安全默认值（no-op / 空值）
  4. 能力接口（GroupCapable 等混入类）—— 平台按需混入，混入即须全部覆盖

另有不属于契约档位的共用设施（如「网关端点传输」段）：call_gateway 是
cb_* 共用的实现，不供覆盖；is_standalone 是其分流钩子，可按部署形态
覆盖，默认值即正式行为。

生命周期方法（main.py 调用）：
  - initialize_runtime：启动时建立/校验平台连接
  - shutdown_runtime：优雅关闭
  - cleanup_expired_data：清理本平台自有存储中的过期数据

新增平台：实现本基类，在 platforms/__init__.py 工厂注册；支持群聊的平台
一并混入 GroupCapable。
"""

import logging
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .models import IMEvent

logger = logging.getLogger(__name__)


class IMAdapter(ABC):
    """IM 平台适配器抽象基类"""

    @abstractmethod
    def platform_name(self) -> str:
        """平台标识（如 'feishu'），用于日志与绑定记录"""
        raise NotImplementedError

    @abstractmethod
    def get_owner_id(self) -> str:
        """当前平台配置的 owner id（main.py 启动时读取，用于网关注册等）"""
        raise NotImplementedError

    def get_bot_open_id(self) -> str:
        """机器人自身的平台内标识（飞书为 open_id）

        网关注册时随 metadata 下发给 callback（@ 机器人判定用），网关侧
        解析消息提及也用它区分本服务 bot 与群内其他 bot。无此概念的
        平台不覆盖即可（默认空串）。
        """
        return ''

    def initialize_runtime(self, runtime_dir: str) -> bool:
        """启动时初始化平台运行时（main.py 调用）

        典型工作：初始化平台 API 服务、建立长连接、校验本端凭据。
        部署拓扑（是否连接网关、是否 callback 角色）由实现侧读
        config 自判（GATEWAY_URL / IS_CALLBACK_BACKEND）。

        Args:
            runtime_dir: 运行时数据目录（平台自有 store 在此落盘）

        Returns:
            False 表示必要配置缺失、应终止启动；True 表示就绪或可降级运行。
            未覆盖时返回 True（该平台无需启动期初始化）。

        异常由 main.py 兜底（终止启动），实现内不需要自行捕获。
        """
        return True

    def shutdown_runtime(self) -> None:
        """优雅关闭平台运行时（main.py 退出时调用）

        典型工作：停止长连接客户端。未覆盖时为 no-op。

        异常由调用方兜底（记录失败并继续后续关闭步骤），实现内不需要自行
        捕获——在此吞掉会让关闭日志把失败记成成功。
        """
        return None

    def cleanup_expired_data(self) -> int:
        """清理本平台自有存储中的过期数据（周期性维护线程调用）

        平台无关的公共 store（MessageSessionStore 等）由 main.py 直接清理，
        本方法仅负责平台自有的存储（如飞书的卡片缓存）。未覆盖时返回 0。

        异常由清理线程兜底（记录失败并继续下一轮），实现内不需要自行捕获。
        """
        return 0

    # --- 本地发送原语（本进程直发，无部署分流）---
    #
    # 网关端点（gateway_routes 声明的 handler）用它们把消息真正发出去；
    # cb_* 是 callback 侧出站入口，分流后汇入网关端点。
    # send_message 必备；其余方法是可选能力，不支撑的平台保持默认实现即可。

    def service_ready(self) -> bool:
        """平台服务是否可用（不可用原因由调用方按需记日志）

        网关端点与编排层调用本地原语前的快检：不可用时直接早退，避免
        逐分支必然失败的无效调用与误导日志；未覆盖时视为可用（无启动期
        依赖的平台无需实现）。只返回 bool——不可用原因对平台是单一
        状态，不值得占返回值位置。
        """
        return True

    @abstractmethod
    def send_message(self, msg_type: str, content: Any, receive_id: str,
                     message_id: str = '', **options: Any
                     ) -> Tuple[bool, Union[List[str], str]]:
        """按类型发送消息

        不支持某类型的平台返回 (False, 原因) 或自行降级。

        Args:
            msg_type: 消息类型，取 'text' / 'markdown' / 'card' / 'post'
                （post 为富文本）
            content: 消息内容。text / markdown 为 str，card / post 为 dict
            receive_id: 接收方在平台内的标识
            message_id: 回复锚点。非空时尽量回复到该消息；不支持按消息
                定位的平台忽略
            **options: 平台特有参数（如飞书的 receive_id_type /
                in_thread），不识别的 key 忽略

        Returns:
            (是否成功, 分片消息 ID 列表或错误串)：成功时为列表——分片
            平台多片、单片的平台单元素，需要单个代表 id 时取末片；
            失败时第二项为错误说明
        """
        raise NotImplementedError

    def add_typing(self, receive_id: str = '',
                   message_id: str = '') -> Tuple[bool, str]:
        """标记「处理中」，返回 (是否成功, 失败原因)

        必需参数按平台不同：微信向接收方上报「正在输入」状态，只认
        receive_id；飞书在消息上打表情，只认 message_id。无此概念的
        平台不覆盖即可（默认 no-op，按已满足返回成功）。

        失败不阻断主流程是调用方（cb_add_typing）的策略，故本层仍
        如实回报成败——网关端点要据此给出真实响应。
        """
        return True, ''

    def remove_typing(self, receive_id: str = '',
                      message_id: str = '') -> Tuple[bool, str]:
        """撤销「处理中」标记，返回 (是否成功, 失败原因)

        状态会自动消散的平台不覆盖即可（默认同 add_typing）。
        """
        return True, ''

    # --- 网关端点传输（cb_* 共用）---
    #
    # is_standalone：判定本进程能否直调端点（默认按部署角色：非 callback 后端）
    # call_gateway：据此分流——单机进程内直调端点 handler，分离部署 HTTP 代发

    def is_standalone(self) -> bool:
        """本进程能否直调网关端点（单机部署判定）

        默认按部署角色：非 callback 后端即可，有额外部署形态条件的平台可覆盖。
        只判部署形态，不判服务可用性——单机下服务未就绪仍走直调，由端点
        的 service_ready 早退给出明确错误（走 HTTP 代发只会自环回本进程）。
        """
        from config import IS_CALLBACK_BACKEND
        return not IS_CALLBACK_BACKEND

    def call_gateway(self, path: str,
                     data: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        """统一网关端点调用：单机/分离两种传输汇入同一端点，行为同源

        - 单机：进程内直调 gateway_routes 表的端点 handler（含
          owner→binding 查询，对齐 HTTP 路由层的鉴权前置）
        - 分离部署：HTTP 代发到远端网关

        端点逻辑（参数校验、降级等）不再有单机旁路。

        Args:
            path: 网关端点路径（gateway_routes() 声明的键）
            data: 端点请求载荷（owner_id 必带，用于 binding 查询与鉴权）

        Returns:
            (业务是否成功 ok, 端点响应 resp)：
            - 成功：resp 为端点原始响应，含各端点特有字段
              （如 send 带 message_id）
            - 失败：resp['error'] 为错误说明；分离路径的 HTTP 失败
              也包为 {'success': False, 'error': ...} 的 dict
            两种传输路径返回形状恒一致，调用方无需按部署模式区分解析。
        """
        # 永不抛异常（cb_* 契约）：调用方在裸后台线程执行回调；分流判定
        # 一并入 try——平台覆盖 is_standalone 时抛异常也不会穿透
        try:
            if not self.is_standalone():
                from services.gateway_client import post_to_gateway
                # post_to_gateway 内部已判业务 success（失败时第二项为
                # 错误串），此处仅做形状归一
                ok, resp = post_to_gateway(path, data)
                if not ok:
                    resp = {'success': False, 'error': resp}
                return ok, resp

            handler = self.gateway_routes().get(path)
            if handler is None:
                return False, {'success': False,
                               'error': f'unknown gateway route: {path}'}
            owner_id = data.get('owner_id', '')
            if not owner_id:
                return False, {'success': False, 'error': 'Missing owner_id'}
            from stores.binding_store import BindingStore
            store = BindingStore.get_instance()
            binding = store.get(owner_id) if store else None
            if not binding:
                # 与 HTTP 路由层对齐：无 binding 一律拒绝，不静默降级
                return False, {'success': False,
                               'error': f'no binding for owner {owner_id}'}
            _, resp = handler(binding, data)
            return bool(resp.get('success')), resp
        except Exception as e:
            logger.warning('[call-gateway] %s failed: %s', path, e)
            return False, {'success': False, 'error': str(e)}

    # --- Callback 侧出站（cb_ 前缀）---
    #
    # 由 handlers/outbound.py 调用。单机部署在本进程处理，分离部署经网关代发，
    # 两条路径都由 adapter 内部决定——业务层只表达「发什么」，不关心怎么发。

    @abstractmethod
    def cb_send_message(self, msg_type: str, content: Any, receive_id: str,
                        message_id: str = '') -> Tuple[bool, str]:
        """Callback 侧按类型发消息，返回 (是否成功, 消息 ID 或错误串)

        msg_type 取值与 content 形态同本地原语 send_message；不支持某
        类型的平台返回 (False, 原因) 或自行降级。message_id 为空时降级为
        向 receive_id 直接发送。
        """
        raise NotImplementedError

    def cb_add_typing(self, receive_id: str = '',
                      message_id: str = '') -> None:
        """标记「处理中」。无此概念的平台不覆盖即可（默认 no-op）"""
        return None

    def cb_remove_typing(self, receive_id: str = '',
                         message_id: str = '') -> None:
        """清除「处理中」标记。无此概念的平台不覆盖即可（默认 no-op）"""
        return None

    # --- 注册授权 ---
    #
    # 注册流程相关接口，按档位分组（必备 → 条件必备 → 可选）：
    #   get_auth_secret — token 密钥来源（必备，各平台必然生成 token）
    #   start_authorization / start_ws_authorization — 发起注册授权
    #     （每平台必须实现；交互方式平台自定义：飞书授权卡片、微信
    #     /bind。结果一律由平台自己的事件入口处理（飞书卡片回调、
    #     微信消息事件），不经接口回调。归属验证在平台授权方式内
    #     完成——check-owner 反查问的是注册方自己的 callback，拦不住
    #     冒用）
    #   cancel_registration_wait — 发起的对偶：WS pending 终止时清理
    #     平台的验证等待物（可选，默认 no-op）
    #   get_im_token — 注册时随 binding_params 上送的 IM 会话凭据（可选，
    #     默认空；无静态应用密钥的平台用它做 get_auth_secret 的来源）
    #   setup_gateway — 注册完成后初始化网关侧 IM 连接（可选，默认 no-op）
    #   can_commit_registration — WS ack 链落盘前的完成资格复查（可选，
    #     默认放行；有验证来源/完成中结构的平台覆盖拦截已撤销注册）
    #   signal_completing_ack — WS ack 链全链通过后的完成信号（可选，
    #     默认 no-op；有同步等待终态结构的平台覆盖以精确唤醒等待者）
    #   get_gateway_metadata — 下发消息的平台附加字段（可选，默认空）
    #   default_binding_params — per-user 配置的全局默认值（可选，默认空）

    @abstractmethod
    def get_auth_secret(self, binding_params: Dict[str, Any]) -> str:
        """auth_token 的 HMAC 密钥（网关侧生成 token 用，如 register.py）

        密钥来源按平台：飞书用网关静态配置 FEISHU_APP_SECRET（binding_params
        未用）；微信等无静态应用密钥的平台用注册请求携带的会话凭据
        （binding_params['im_token']）。返回空串表示无法生成。
        """
        raise NotImplementedError

    def start_authorization(self, owner_id: str, client_ip: str,
                            callback_url: str, binding_params: Dict[str, Any],
                            old_callback_url: str = ''
                            ) -> Tuple[bool, str]:
        """发起授权 — HTTP 注册路径（register.py 调用）

        结果由平台自己的事件入口处理（飞书卡片回调、微信消息事件
        发现 /bind），不经本接口回调。

        Args:
            owner_id: 被注册的 owner（IM 用户标识）
            client_ip: 注册方 IP（展示给 owner 判别来源、记入 binding）
            callback_url: Callback 后端 URL（HTTP 完成链的通知目标）
            binding_params: per-user 配置（凭据只在 callback 侧的平台
                含 im_token）
            old_callback_url: 换绑场景的旧 callback URL（首绑为 ''）

        Returns:
            (requested, message)：requested=False 表示未能发起（冷却中/
            凭据缺失）；message 为回执内容——失败时是 error 文案，
            成功时是等待授权的用户指引。与 WS 版只返回 bool 不同：
            HTTP 注册响应有 message 字段要填，WS 无回执位（拒绝走
            close reason、成功等 auth_ok）

        默认 raise 而非 no-op：授权是注册必经环节，静默跳过会让用户
        永远等不到授权（注册请求却已返回成功）。
        """
        raise NotImplementedError('platform requires authorization flow')

    def start_ws_authorization(self, owner_id: str, client_ip: str,
                               request_id: str, binding_params: Dict[str, Any],
                               old_ip: Optional[str] = None) -> bool:
        """发起授权 — WS 隧道路径（services/ws_authorization.py 调用）

        与 start_authorization 的差别：WS 模式下 callback 未必公网可达，
        授权结果经隧道回写，故以 request_id 标识本次 pending 连接。
        结果同样由平台事件入口处理。

        Args:
            owner_id: 被注册的 owner（IM 用户标识）
            client_ip: 注册方 IP（展示给 owner 判别来源、记入 binding）
            request_id: 本次 WS pending 连接的标识（裁决通过后据此
                定位连接发 auth_ok）
            binding_params: per-user 配置（同 HTTP 版）
            old_ip: 换绑场景的旧终端 IP。None 表示首次注册；'' 表示
                换绑但旧 IP 未知——两种都要按换绑处理，不能按 IP 真值分流

        Returns:
            授权请求是否已送达用户（用于调用方决定是否设冷却）

        默认 raise，理由同 start_authorization。
        """
        raise NotImplementedError('platform requires authorization flow')

    def cancel_registration_wait(self, owner_id: str, request_id: str) -> None:
        """注册等待终止时同步平台自己的验证等待物（可选，默认 no-op）

        与 start_* 成对：发起的授权等待若独立于 WS pending 存在（如
        微信的 /bind 等待），WS pending 终止（断连 / 超时 / 被赢家
        替代）时须在此清理——残留等待会消费重连后新请求的验证消息
        并误取消它；等待物即 WS pending 本身的平台（如飞书卡片回调）
        不覆盖即可。
        """
        return None

    def get_gateway_metadata(self) -> Dict[str, Any]:
        """下发给 Callback 的平台附加字段（注册通知 / auth_ok 消息携带）

        飞书：bot_open_id（Callback 端存储后用于 @ 机器人判定）。
        无附加字段的平台不覆盖即可。
        """
        return {}

    def get_im_token(self) -> str:
        """IM 平台会话凭据（注册时随 binding_params 上送，可选）

        无静态应用密钥的平台（如微信 iLink 的 bot_token）须覆盖本
        方法，凭据供网关侧生成 auth_token（get_auth_secret）与建立
        IM 连接（setup_gateway）使用。有静态密钥的平台（如飞书）
        不覆盖即可。
        """
        return ''

    def setup_gateway(self, owner_id: str,
                      binding_params: Optional[Dict[str, Any]] = None
                      ) -> Optional[bool]:
        """注册完成后建立网关侧的 IM 连接（可选，默认 no-op）

        返回是否发布成功：False 表示发布被拒（如平台的验证来源流
        已终态）——通用完成链据此不把注册当完整成功（不通知等待
        方，按非 False 判定：None=平台不关心，放行）

        平台的 IM 凭据有两种存放形态，本方法服务于后者：
        - 网关自持（飞书）：APP_ID / APP_SECRET 配在网关 .env，启动时
          initialize_runtime 就能建好客户端，不需要本方法
        - callback 持有：凭据随注册请求上送、只在 binding_params 里
          内存流转（不落盘 binding），由实现侧自取，注册完成才能建
          客户端起连接

        默认 no-op 而非 raise：续期路径（token 匹配重连）对所有平台都会
        走到本方法，飞书不实现属正常而非错误。
        """
        pass

    def can_commit_registration(self, owner_id: str,
                                request_id: str) -> bool:
        """WS ack 链落盘（不可回滚）前的完成资格复查（可选，默认放行）

        通用链 promote 连接后、upsert 前调用——False 则跳过落盘与
        发布（注册作废）。有「验证来源/完成中」结构的平台（如微信
        的 /bind 挑战）覆盖本方法拦截已撤销的注册；无此概念的
        平台（如飞书续期）保持默认放行
        """
        return True

    def signal_completing_ack(self, owner_id: str,
                              request_id: str) -> None:
        """WS ack 链全链通过后的完成信号（可选，默认 no-op）

        有同步等待终态结构的平台（如微信完成链阻塞等 ack event）
        覆盖本方法按 request_id 精确唤醒等待者；无此结构的平台
        保持默认
        """
        return None

    def teardown_gateway(self, owner_id: str) -> None:
        """拆除网关侧的 IM 连接（与 setup_gateway 对称，可选，默认 no-op）

        供解绑调用方接入（停该 owner 的连接与后台线程）；无网关侧
        连接的平台不覆盖即可。当前无调用方——等 /unbind 解绑命令
        落地时接线（凭据替换的旧流回收已由 publish_primary 承担）。
        """
        return None

    def default_binding_params(self) -> Dict[str, Any]:
        """本平台 per-user 配置的全局默认值（注册时随 binding 落盘）

        Callback 侧注册（WS 隧道 / HTTP）组装 binding_params 时调用，
        网关经 extract_binding_params 提取后存入 BindingStore。读取时
        各消费方从 binding 取值、缺失用自身默认值兜底，故平台无
        per-user 配置时不覆盖即可（返回空 dict）。
        """
        return {}

    # --- 网关侧入站（parse_ / handle_ 前缀）---
    #
    # 平台事件与 Callback 端调用的入口。http_handler 只做协议层（读 body、
    # 统一 owner 鉴权、写响应），路径声明与事件解析全部下沉到适配器：
    #   gateway_routes — Callback 经 HTTP 调用的平台端点表（可选，默认空）
    #   handle_inbound_event — 平台事件回调入口（可选，默认不处理）
    #   parse_event — 平台原始事件 → IMEvent

    def gateway_routes(self) -> Dict[str, Callable[..., Tuple[bool, dict]]]:
        """本平台在网关侧暴露的 HTTP 端点表：path → handler(binding, data)

        由 http_handler 统一做 owner 鉴权后分发，故 handler 只需处理业务。
        无自有端点的平台不覆盖即可（默认空表）。
        """
        return {}

    def handle_inbound_event(self, raw: Dict[str, Any],
                             verify_token: bool = True) -> Tuple[bool, dict]:
        """平台事件回调入口，返回 (是否已处理, 响应体)

        Args:
            raw: 平台原始事件数据
            verify_token: 是否校验平台签名/verification token。长连接等
                已在连接层完成认证的通道传 False

        未覆盖时返回 (False, {})，由调用方按未知请求处理。
        """
        return False, {}

    def parse_event(self, raw: Dict[str, Any]) -> Optional[IMEvent]:
        """解析平台原始事件为 IMEvent；非本平台事件返回 None（交还调用方兜底）

        平台的连接验证请求（如飞书 URL 验证）解析为 kind=VERIFICATION 的
        IMEvent，challenge 等应答字段放 raw，由调用方按平台约定回应。
        未覆盖时返回 None（该平台的事件不经此抽象，走原生入口）。
        """
        return None


class GroupCapable(ABC):
    """群聊能力（仅支持群聊的平台混入）

    业务层用 isinstance(adapter, GroupCapable) 判断平台是否支持群聊，不支持的
    平台跳过群聊相关维护。混入即表示支持，故所有方法都用 @abstractmethod——
    漏实现在实例化（启动时 get_im_adapter）就失败，而非等到调用时。

    只覆盖平台动作本身（建群、解散单个群、查成员数），可用性探测统一走
    IMAdapter.service_ready（群能力随平台服务一起可用）；归属校验、预通知
    callback、空闲判定等编排逻辑与平台无关，见 services/group_maintenance.py。
    """

    @abstractmethod
    def create_group(self, name: str, owner_id: str = '') -> Tuple[bool, str]:
        """网关侧建群（本地原语）：创建群聊并拉入 owner"""
        raise NotImplementedError

    @abstractmethod
    def dissolve_group(self, chat_id: str) -> Tuple[bool, str]:
        """解散单个群聊，返回 (是否成功, 失败原因)"""
        raise NotImplementedError

    @abstractmethod
    def chat_member_count(self, chat_id: str) -> Optional[int]:
        """群成员数（不含 bot）；获取失败或值无效时返回 None"""
        raise NotImplementedError

    @abstractmethod
    def cb_create_group(self, session_id: str,
                        project_dir: str) -> Tuple[bool, str]:
        """Callback 侧建群，返回 (是否成功, 群 ID 或错误串)

        群名由平台侧按 prefix + 目录名 + 日期统一构造，调用方不关心。
        """
        raise NotImplementedError
