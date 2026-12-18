# 群聊戳一戳（astrbot_plugin_group_poke）

在群里**指定某位群友**戳一戳（QQ 的戳一戳 / 拍一拍）。支持 @、QQ 号、群名片、昵称、引用回复，还注册了一个 LLM 工具，群里直接说「戳一下张三」也能生效。

## 功能

- **多种指定方式**
  - `/戳 @群友` —— 直接 @ 目标
  - `/戳 123456789` —— 按 QQ 号
  - `/戳 小明` / `/戳 红红` —— 按群名片或昵称（自动缓存群成员列表）
  - 引用对方消息后发 `/戳` —— 戳被引用的人
  - `/戳 我` —— 戳自己（需在配置里允许）
- **连戳**：`/戳 小明 3`、`/戳 小明 三下`、`/戳 小明3下` 都行，单次上限默认 10 下（可配置到 50）
- **私聊也能用**：私聊机器人发 `/戳 群号 目标QQ`，指定「在哪个群戳谁」
- **防刷**：连戳间隔 1.5 秒 + 25% 随机抖动、失败自动等 2 秒重试一次、同一人冷却、每群每分钟成功次数上限
- **权限**：管理员限定、群黑白名单、用户黑白名单
- **降级**：协议端不支持 `send_poke` / `group_poke` 时，自动改成发一条 @ 对方的消息
- **LLM 工具**：`poke_group_member`，让大模型在自然对话里调用（可关闭）
- **文案可配**：随机成功提示，支持 `{sender}` / `{target}` / `{times}` 占位符

## 安装

### 方式一：WebUI 上传（推荐）

1. 打开 AstrBot WebUI → 插件管理 → 安装插件 → 上传文件
2. 选择 `astrbot_plugin_group_poke-v1.0.3.zip`
3. 安装完成后在插件列表里启用，并按需修改配置

### 方式二：手动放目录

把 `astrbot_plugin_group_poke` 整个文件夹放到 AstrBot 的 `data/plugins/` 下，然后重启或在 WebUI 里重载插件：

```
data/plugins/astrbot_plugin_group_poke/
├── main.py
├── metadata.yaml
├── _conf_schema.json
├── requirements.txt
└── README.md
```

本插件只依赖 AstrBot 自带能力，**不需要额外 pip 安装任何库**。

## 使用

群里（需要 @机器人 或带唤醒前缀，取决于你的 AstrBot 全局设置）：

```
/戳 @张三
/戳 @张三 5
/戳 123456789
/戳 小明 3
/戳 小明 三下
/戳 小明3下
（引用张三的消息）/戳
/戳 我
```

自然语言（开启 LLM 工具、且模型支持函数调用）：

```
戳一下张三
帮我戳 123456789 三下
```

### 私聊（指定群戳人）

不想在群里发指令？直接私聊机器人，把「哪个群、戳谁」说清楚：

```
/戳 123456789 87654321        # 群号 + QQ 号
/戳 摸鱼群 小明 3              # 群名 + 群名片/昵称，戳 3 下
/戳 群列表                     # 看机器人都在哪些群
```

- 群号/群名和目标不分先后，写反了也能认；但如果**目标 QQ 号刚好等于某个群号**，前面的会被当成群，所以群号写在第一个最稳。
- 私聊里的 `@` 是 @ 机器人自己，不会当成目标；引用回复也读不到群成员，所以私聊只认 QQ 号 / 群名片 / 昵称。
- 群名支持精确和包含匹配，重名会提示改用群号；群号前面带「群」字（`群123456789`）也认。
- 戳成功会标出是哪个群：「测试员 戳了戳 小明（摸鱼群）」。
- 群列表走 `member_cache_ttl`（默认 5 分钟）缓存，刚拉进群最多等 5 分钟。

> 安全提醒：`private_whitelist` 留空时**任何能私聊机器人的人**都能让它去戳别人，建议填上自己的 QQ。

## 配置

| 配置项 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `enable_command` | bool | true | 启用 `/戳` 指令 |
| `enable_llm_tool` | bool | true | 启用 LLM 工具 `poke_group_member` |
| `allow_private` | bool | false | 私聊里直接戳正在聊天的人（仅 `private_requires_group` 关掉时生效） |
| `private_requires_group` | bool | true | 私聊里必须指定群：`/戳 群号 目标` |
| `private_whitelist` | list | [] | 允许私聊使用戳一戳的 QQ 号，留空=不限制（建议填自己） |
| `admin_only` | bool | false | 仅群主/管理员可用 |
| `allow_self_poke` | bool | false | 允许戳自己 |
| `allow_poke_bot` | bool | false | 允许戳机器人自己 |
| `max_times` | int | 10 | 单次连戳上限（1-50），超出的数字会被截断并提示 |
| `default_times` | int | 1 | 不写数字时默认戳几下（1-10） |
| `poke_interval` | float | 1.5 | 连戳间隔（秒），QQ 限流时调到 2~3 |
| `poke_jitter` | float | 0.25 | 间隔随机抖动比例，避免机械节奏被风控 |
| `retry_times` | int | 1 | 戳失败后的重试次数（0-3） |
| `retry_delay` | float | 2.0 | 重试前等待（秒） |
| `cooldown_seconds` | int | 3 | 同一人触发冷却（秒） |
| `target_cooldown_seconds` | int | 0 | 同一目标冷却（秒） |
| `group_rate_limit` | int | 10 | 每群每分钟成功次数上限，0 不限制 |
| `group_whitelist` | list | [] | 群白名单，留空=全部 |
| `group_blacklist` | list | [] | 群黑名单，命中静默 |
| `user_whitelist` | list | [] | 用户白名单，留空=全部 |
| `user_blacklist` | list | [] | 用户黑名单，命中静默 |
| `silent_mode` | bool | false | 成功时不回复文字 |
| `fallback_to_at` | bool | true | 接口不支持时降级为 @ 提醒 |
| `empty_target_action` | string | usage | 只发 `/戳` 时：`usage` 回用法，`self` 戳自己 |
| `member_cache_ttl` | int | 300 | 群成员列表缓存秒数 |
| `success_templates` | list | 3 条 | 成功提示文案，随机选一条 |

## 实现说明

- 戳人走 OneBot v11 扩展动作，按顺序尝试：
  - 群聊：`send_poke(user_id, group_id)` → `group_poke(group_id, user_id)`
  - 私聊：`send_poke(user_id)` → `friend_poke(user_id)`（`private_requires_group` 开着时，私聊先解析出群号，再走上面的群聊接口）
  - 群列表：`get_group_list`（私聊指定群时用，带缓存）
- 全部失败且 `fallback_to_at=true` 时，发送一条 `@对方 + 文字提醒` 的消息。
- 按昵称找人依赖 `get_group_member_list`，结果按群缓存 `member_cache_ttl` 秒；协议端没开这个接口时会提示改用 @ 或 QQ 号。
- 引用回复找人依赖 `get_msg` 读取被引用消息的发送者。
- 指令命中后会 `stop_event()`，避免大模型再回复一遍。

## 常见问题

**Q：发了 `/戳 @张三` 没反应？**
A：先确认群里是否需要 @机器人 才响应（AstrBot 的唤醒设置），以及插件是否已启用、`enable_command` 是否为 true。命令必须以「戳」开头，`/戳` 和 `戳` 都可以。

**Q：QQ 提示「操作太频繁」或者戳了没反应？**
A：这是 QQ 侧的戳一戳频率限制。v1.0.2 起默认 1.5 秒一下、带 25% 随机抖动，失败会自动等 2 秒重试一次；还不行就把 `poke_interval` 调到 2~3 秒、`max_times` 调小，并把 `retry_times` 设成 0 避免火上浇油。

**Q：提示「戳一戳接口不可用」？**
A：说明协议端（SnowLuma / NapCat / LLOneBot 等）没实现 `send_poke`。可以升级协议端，或保持 `fallback_to_at=true` 用 @ 提醒兜底。

**Q：写了 `/戳 @某人 5` 却只戳了 3 下？**
A：那是旧版本 `max_times` 默认 3 导致的截断。v1.0.1 起默认上限 10，超出上限会明确提示「已按 N 下处理」；想连戳更多就把 `max_times` 调大（最大 50）。

**Q：按昵称找不到人？**
A：确认协议端有 `get_group_member_list` 权限；刚改过昵称可以调小 `member_cache_ttl` 或重载插件。同名的人会提示改用 @ 或 QQ 号。

**Q：会不会把机器人戳炸 / 被风控？**
A：默认单次最多 10 下、间隔 1.5 秒（带 25% 抖动）、每人 3 秒冷却、每群每分钟 10 次，正常使用没问题。别把 `poke_interval` 调到 1 秒以下、`max_times` 调到 30 以上就行。

## 目录结构

```
astrbot_plugin_group_poke/
├── main.py             # 插件主体
├── metadata.yaml       # 插件元信息
├── _conf_schema.json   # WebUI 配置项定义
├── requirements.txt    # 无第三方依赖
└── README.md
```

## 版本

v1.0.0 —— 首个版本：指令 + LLM 工具 + 冷却限流 + 降级兜底。
