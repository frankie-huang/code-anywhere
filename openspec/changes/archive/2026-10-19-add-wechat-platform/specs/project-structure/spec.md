## ADDED Requirements

### Requirement: 微信平台文件结构

微信平台相关文件 SHALL 按平台归位：协议与适配在
`src/server/platforms/`（`wechat_adapter.py`、`wechat_ilink_client.py`、
`wechat_login.py`）、网关侧入口在 `src/server/handlers/wechat/`、存储在
`src/server/stores/`（wechat_long_poll_store / wechat_token_store，均继承
JsonStore 落 runtime/；消息路由复用主线 MessageSessionStore）、文本模板在
`src/templates/wechat/`、Shell 实现在 `src/lib/wechat.sh` 并经 `im.sh` 按
`IM_PLATFORM` 分发。

#### Scenario: 平台文件定位

- **WHEN** 开发者需要修改微信发送逻辑
- **THEN** 在 `platforms/wechat_ilink_client.py` 与 `lib/wechat.sh` 找到实现，
  与飞书实现（`platforms/feishu_adapter.py`、`lib/feishu.sh`）对称
