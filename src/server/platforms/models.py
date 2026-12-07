"""IM 平台事件中立模型

入站事件经 IMAdapter.parse_event 从平台原始 JSON 解析为本模块的中立结构，
业务层（handlers/services）只消费 IMEvent，不再接触平台原始字段。

设计约束：
- IMEvent 携带路由所需的全量键（message_id / chat_id / parent_id / sender 等），
  消息事件与卡片回调共用同一结构——`action_value` / `form_value` 等决策字段
  在 CARD_ACTION（卡片回传）与 DECISION（文本决策指令 y/n/a/s）下有意义
- raw 是原始事件的引用（非拷贝），语义只读：供日志脱敏与平台特定分支（如飞书
  卡片回写）使用，但不得从中重新提取路由键（绕过本抽象），也不得写入以传递
  处理状态（隐式通道读写方分散、难追踪）——跨函数状态走显式参数或具名字段
"""

from typing import Any, Dict, List


class IMEventKind(object):
    """入站事件类型（str 字面量，非枚举——与 RouteSource 风格一致，便于序列化）"""

    # 消息事件（用户在 IM 中发消息）
    MESSAGE = 'message'
    # 卡片交互（按钮点击 / 表单提交）
    CARD_ACTION = 'card_action'
    # 文本决策命令（无按钮平台的文本关键词/编号答案，如微信引用回复 y/n 或问卷编号）
    DECISION = 'decision'
    # 平台连接验证（如飞书 URL 验证），由 adapter 内部处理，通常不进入业务层
    VERIFICATION = 'verification'
    # 群成员变动（如飞书 im.chat.member.user.added_v1 / deleted_v1 /
    # withdrawn_v1），业务层只用它刷新群成员数缓存，不进消息处理流程
    CHAT_MEMBER = 'chat_member'


class IMEvent(object):
    """平台无关的入站事件

    消息事件（kind=MESSAGE）字段：message_id / chat_id / chat_type / parent_id /
    message_type / sender_open_id / sender_user_id / text / is_at_bot

    群成员变动（kind=CHAT_MEMBER）字段：仅 chat_id（业务层只用来刷新群成员数缓存）

    卡片回调（kind=CARD_ACTION）字段：action_value / action_name / form_value /
    card_message_id / operator_open_id / operator_user_id

    文本决策指令（kind=DECISION，无按钮平台如微信）：复用 MESSAGE 的消息字段，
    text 为命令原文；平台解析出的动作与目标经 action_value 携带（action 与
    request_id，D2——与卡片回调殊途同归，决策语义单点定义）；语义判定依赖
    路由结果的 request_id / match_status（如 permission 锚点下的 y 才是批准）

    路由结果字段（session_id / project_dir / request_id / match_status /
    owner_id）：由 adapter 在 parse_event 内解析引用锚点后填充，业务层只读；
    飞书不做引用匹配，这些字段保持默认空值（零行为变化）

    所有字段均有安全默认值（空串/空 dict/False），未携带的键取默认值而非 KeyError。
    """

    def __init__(self, kind: str) -> None:
        self.kind = kind                        # IMEventKind.*
        self.raw: Dict[str, Any] = {}           # 平台原始事件（日志/平台分支用）

        # --- 通用标识 ---
        self.event_id: str = ''                 # 平台事件 ID（幂等去重/日志）

        # --- 消息事件 ---
        self.message_id: str = ''
        self.chat_id: str = ''
        self.chat_type: str = ''                # 'p2p' / 'group'（平台语义统一到这两个词）
        self.parent_id: str = ''                # 非空表示回复/话题消息
        self.message_type: str = ''             # 平台原始消息类型（text/post/...）
        self.sender_open_id: str = ''           # 发送者平台内标识（binding 键）
        self.sender_user_id: str = ''           # 发送者登录标识（协作者前缀对齐用）
        self.sender_id_values: List[str] = []   # 发送者全部标识值（查 binding 逐个尝试）
        self.text: str = ''                     # 解析后的纯文本（@占位符已替换）
        self.is_at_bot: bool = False            # 是否 @ 本服务 bot

        # --- 卡片回调 / 文本决策指令（DECISION 用 action_value 携带 action 与 request_id）---
        self.action_value: Dict[str, Any] = {}  # 按钮/表单携带的业务数据
        self.action_name: str = ''              # 触发组件名（区分按钮/表单提交）
        self.form_value: Dict[str, Any] = {}    # 表单字段值
        self.card_message_id: str = ''          # 卡片所在消息 ID（回写更新用）
        self.operator_open_id: str = ''         # 操作者平台内标识
        self.operator_user_id: str = ''         # 操作者登录标识
        self.operator_id_values: List[str] = [] # 操作者全部标识值

        # --- 路由结果（D4c：adapter 解析引用锚点后填充，业务层只读）---
        self.session_id: str = ''               # 被引用消息锚定的会话 ID
        self.project_dir: str = ''              # 锚定的项目工作目录
        self.request_id: str = ''               # 锚定的权限请求/问卷 ID
        self.match_status: str = ''             # 路由命中状态（ok=命中锚点；
                                                # none=有引用未命中/无引用——由
                                                # adapter 置位，业务层按值分流）
        self.anchor_type: str = ''              # 锚定的通知类型（permission/
                                                # ask_question/...，D1：同文本
                                                # 在不同锚点下语义不同，业务层
                                                # 据此分流答案解析与续聊）
        self.owner_id: str = ''                 # 事件归属 owner（取轮询客户端
                                                # 归属而非报文声明）

    def __repr__(self) -> str:
        preview = self.text[:30] if self.text else ''
        return (f"IMEvent(kind={self.kind}, chat_id={self.chat_id}, "
                f"message_id={self.message_id}, text={preview!r})")

