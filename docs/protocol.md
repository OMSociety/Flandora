# 协议面：ID、动作与事件

对外的身份是一套 [OneBot v11](https://github.com/botuniverse/onebot-11) 服务端：事件按「事件面」上报，动作按「动作面」执行。这一页写清微信的字符串标识怎么变成 OneBot 的整数、哪些动作真的支持、消息段收发的实际形态。

## 运行链路

<p align="center">
  <img src="https://raw.githubusercontent.com/OMSociety/Flandora/main/assets/readme/flow.svg" width="100%" alt="微信客户端经 Flandora 的取钥、收件与发送链路，对外连接 OneBot v11 客户端" />
</p>

会话接入、口令还原、事件组装、动作执行与网络适配保持独立边界。收件按 `wx_poll_seconds` 轮询本机库，不向聊天进程注入钩子；发送只在你调用动作时发生。**桥接只做通道**：要不要回、怎么回、上下文带多少，全部留在客户端侧。

## ID 约定

微信侧的标识是 wxid（`wxid_xxx`）与群会话 ID（`xxx@chatroom`），OneBot v11 要求整数。Flandora 在 `data/id_map.json` 里维护一张双向映射表：wxid 首次出现时分配一个正整数并落盘，之后每次启动、每次升级都是同一个数，客户端存下的 `user_id` 不会因为重启而失效。

| 字段 | 含义 |
| --- | --- |
| `user_id` | 发言人（私聊即对方）的 wxid 映射。群消息里按发言人拆分，同一个人在不同群里是同一个 `user_id` |
| `group_id` | 群会话 ID 的映射；私聊事件不带这个字段 |
| `message_id` | 非零正整数。收件时按微信本地库的消息行号分配，同一条消息重复上报得到同一个号；发送成功后返回新号 |

发动作时 `user_id` / `group_id` 两种写法都收：整数 ID，或直接写微信标识（`wxid_xxx`、`xxx@chatroom`）。写标识时不必事先换 ID，Flandora 自己折进映射表；写整数时必须是映射表里已分配过的号，从没见过的数字一律回 `1406`，不会拿这个数字去微信里搜人。

事件与名册回的是整数 ID。要原始标识有两个入口：消息事件里带 `group_wxid`（群会话 ID）与 `sender.wxid`（发言人 wxid）；也可以用 `get_contact_id`（标识 → 整数）、`get_contact_handle`（整数 → 标识）、`get_contact_ids`（整表导出）三个动作互查。

映射表与消息号表都在配置目录下，换机时连同 `config.json` 一起带走即可保持 ID 不变。

## 动作面

动作清单的唯一真相源是 [`flandora/action_catalog.py`](../flandora/action_catalog.py)：哪些动作支持、要什么参数、能不能真正执行都写在里面。支持的动作按用途归并如下（只作阅读分组；`category` 字段的取值是 `信息`、`消息`、`好友`、`群信息`、`群管理`、`请求`、`扩展`，MCP 的 `list_actions(category=...)` 按它精确匹配）：

| 分类 | 动作 |
| --- | --- |
| 消息 | `send_msg`、`send_private_msg`、`send_group_msg`、`get_msg`、`get_forward_msg`、`get_group_msg_history`、`get_friend_msg_history`、`get_group_file_url`、`get_private_file_url` |
| 信息 | `get_login_info`、`get_status`、`get_version_info`、`can_send_image`、`can_send_record`、`get_contact_id`、`get_contact_handle`、`get_contact_ids` |
| 好友 | `get_friend_list`、`get_stranger_info`、`get_friend_info` |
| 群 | `get_group_list`、`get_group_info`、`get_group_member_list`、`get_group_member_info` |
| 扩展 | `get_recent_contact` |

`user_id` / `group_id` 一类参数在目录里的类型写作 `id`：整数或微信标识都收（见上面的「ID 约定」）。

名册类查询读的是微信本地库：好友列表只列好友，群成员带 `owner` / `member` 角色。本地库没有的字段（性别、年龄、入群时间、群容量）如实回 `unknown` / `0`。`get_group_info(group_id)` 的 `announcement` 是本机同步到的当前群公告，取不到公告正文时为空字符串；`get_group_list` 不带此字段。

`get_msg` 按 `message_id` 查询桥接存档。存档不自动清理；如果存档写入失败或已被手动清理，消息号仍可能有效，但查不到原文。不要据此重发。

一次发送请求可能在微信中形成多条消息。编号按实际确认的发送动作分配，不按输入段数分配：

- 只有一条获确认时，返回这条的 `message_id`。
- 多条获确认时，`message_id` 回查整次已确认的内容，另有 `message_ids` 按发送顺序列出各条的编号。例如响应的 `data` 为 `{"message_id":43,"message_ids":[41,42]}` 时，查 `43` 可看整次结果，查 `41` 只看第一条。已发媒体在存档中以 `[图片]` 等文字表示，不能据此取回媒体文件。
- 部分成功时，只有已确认的段占编号。`submitted_segments` 单独统计仅提交的动作，不计入 `failed_segments`。失败或跳过的段见 `failed_details`，不要重放整个请求。

点击已经投递，原窗口和会话项仍可核实，输入框已空，但点击前后读到的摘要都非空且与本次内容不匹配时，桥接只报告「已提交」。摘要可以停在旧消息，也可能被其他发言刷新。如果没有已确认的动作，也没有实际失败，返回 `{"status":"async","retcode":1,"data":{"submitted_segments":1}}`（示例为一个动作）。这不是送达确认，不分配消息号、不存为已发送、不自动重发，也不会另发完成通知。若同批有实际失败且没有已确认的动作，仍返回 `failed`。

### 会话与历史查询

`get_recent_contact` 按最后活跃时间从新到旧返回会话数组，`count` 默认 10，最多 100。先排除隐藏会话、本人、公众号和系统通知等官方会话，再取指定条数；文件传输助手不属于官方会话。每项包含 `message_type`、`last_time`、`unread_count` 和 `summary`，群聊另带 `group_id`、`group_name`，私聊另带 `user_id`、`nickname`。

`get_group_msg_history` 传 `group_id`，`get_friend_msg_history` 传 `user_id`。两者读取微信本地历史，和只查桥接存档的 `get_msg` 不同。历史里有消息号，不代表 `get_msg` 一定有这条消息的副本。

1. 首次省略 `before_message_id`，取最新一页。`count` 默认 20，最多 100。页内 `data.messages` 从旧到新排列。
2. 续查时把 `data.next_before_message_id` 原样传给同一会话的 `before_message_id`，取更早的一页，不含游标那条消息。末页游标为 `null`。
3. 可选的 `keyword` 在取页后按字面筛选本页的消息文本，`%` 不作通配符。**空结果不代表已到末页**：只要还有游标，就能继续向前查。不要用最后一条命中的消息号代替游标。

每条历史消息的 `message` 是段数组，`raw_message` 是相应的 CQ 码字符串。能定位成员的真提及还原为 `at`，否则保留文字。引用目标在本页前文或已在同一会话建立映射时，`reply.data.id` 为被引消息号；有引用服务端号但查不到目标时为 `0`。卡片另带 `card`，字段见[事件面](#事件面)。历史媒体只复用存档中当前仍能取件的登记，缺失或失效时以文本占位，不根据历史路径重新开放文件。

### 展开聊天记录卡片

把收到的聊天记录卡片本身的 `message_id` 转为十进制字符串，传给 `get_forward_msg` 的 `id`。例如 `{"action":"get_forward_msg","params":{"id":"72"}}`。回复中的 `data.messages` 按原顺序列出第一层条目：

```json
{"messages":[{"sender":{"nickname":"甲"},"content":[{"type":"text","data":{"text":"第一行\n第二行"}}]}]}
```

`sender.nickname` 来自卡片显示名，不推断账号 ID。文本保留换行，不按卡片预览截断；图片、文件和嵌套聊天记录等返回文字说明，不递归展开或下载附件。展开上限为 4 MiB 原文、1,000 个第一层条目，超限返回 `1400`。消息号未关联本地记录、不是聊天记录卡片或没有可展开内容时返回 `1406`。此动作只读，不能构造或发送合并转发。

### 返回码

已登记但未接通的动作返回 `failed` 并在 `message` 里写明原因：

| `retcode` | 含义 |
| --- | --- |
| `0` | 成功 |
| `1` | `async`：仅提交，未取得本次发送的确认凭证 |
| `1400` | 参数不合契约，或缺少定位会话所需的信息（例如群名映射还没学到） |
| `1401` | 入口配置了 access_token，请求未带上或带错 |
| `1404` | 动作已知但暂未实现，`message` 是具体原因 |
| `1405` | 动作名不在动作目录里 |
| `1406` | 动作支持，但传入的 ID 在本地库里查不到；HTTP 入口路径不匹配同样是 `1406` |
| `1500` | 执行失败（微信未登录、主窗口不可用、实现缺口） |

## 消息段

发送方向按段类型分派。发送成功表示桥接在本机微信中确认了本次发送，不是接收方的送达回执。结果不明时桥接不自动重发，调用方应先核对会话再决定是否重试。

隔离微信准备每个发送动作时会清空已核实目标会话的旧稿，失败也不恢复；普通桌面保留旧稿并拒绝发送。发生会话或草稿冲突时，本批剩余动作不执行。下一次独立请求会重新按[清稿与发送规则](known-limits-desktop.md#正文输入与发送确认)处理。

| 段类型 | 发送 | 说明 |
| --- | --- | --- |
| `text` | 支持 | 无提及时优先整段写入，有提及时在选中的成员后追加。发送前回读并核对正文和提及；不符则取消发送。哪些文本会覆盖系统剪贴板见[正文输入与发送确认](known-limits-desktop.md#正文输入与发送确认) |
| `at` | 群内支持 | 走成员选择弹层：输入 `@`、按昵称筛选、点中唯一匹配项；弹层或草稿无法核实时取消发送，保留未核实的草稿。`@全体成员` 直接拒绝（桌面端没有这个入口） |
| `image` | 支持 | `base64://`，或只给文件名由桥接到 `client_attachments`（含其 `wechat_images` 子目录）里找；带路径分隔符的值先收窄成文件名，绝对路径不接受 |
| `face` | 支持 | 有 `file` 当图片发；只有 QQ 表情 id 时映射成微信文本表情（`[微笑]` 等） |
| `record` | 降级 | 以文件卡片发送，不转码。内联数据仅接受可识别的 MP3 或 PCM WAV；本机文件保留原格式 |
| `video` | 降级 | 以文件形式发送，呈现形态由微信客户端按扩展名决定 |
| `file` | 支持 | 本机路径、`file://` URI 或 `base64://` 内联（`name` 决定卡片上的文件名）；光给文件名时到 `client_attachments` 里找。`http(s)` URL 不下载，如实回失败 |
| `share`、`json` | 降级 | 微信桌面端发不出卡片，取其中的标题与链接以文本发送；没有链接的段计入 `failed_segments` |
| `reply` | 跳过 | 微信桌面端无法按 `message_id` 构造引用；只发 `reply` 时整条返回 `1404` |
| 其它 | 报错 | 未接线的段类型计入 `failed_segments`，一个段都没发出去时 `retcode=1500` |

收件方向会主动还原这些结构，客户端拿到的不是一段扁平文本：

| 段类型 | 收件 | 依据 |
| --- | --- | --- |
| `at` | 支持 | 微信把选中的提及渲染成 `@昵称` 加 U+2005 分隔符；手打的 `@昵称` 没有分隔符，照旧留在文本里 |
| `reply` | 支持 | 引用消息的 `refermsg/svrid` 就是被引消息的 `server_id`，按它回查 `message_id`；查不到时 `id` 记 `0`（引用关系仍在，取不到原文） |
| `text` | 支持 | 其余内容按原文成段，认出中间夹着的提及时在前后切开 |
| `record` | 支持 | 语音消息的 SILK 数据转成 WAV，`file` 为本机路径，`url` 为面板上的下载地址，`file_id` 为令牌；本体未到时等待至多 30 秒，仍没有则只推文字 |
| `video` | 支持 | 微信已落盘的 mp4，`file` 为本机路径，`url` 与 `file_id` 同上；没有时只推 `[视频] N 秒` 文字 |
| `file` | 支持 | 微信已落盘的文件：`file` 为本机路径，`name` 为文件名，`url` 为面板上的下载地址（`http://<web_bind_host>:<web_port>/files/<令牌>/<文件名>`，只服务这次登记过的文件），`file_id` 为令牌，可用 `get_group_file_url`、`get_private_file_url` 换回地址；正文保留 `[文件] 名字` |

跨机部署（客户端与桥接分处两台机器）时，媒体段里的 `file` 只是本机路径，取件看 `url`：地址的主机取自 `web_public_host`（留空按 `web_bind_host` 推断，回环绑定回落 `127.0.0.1`），协议取 `webui_tls` 的设置，`web_bind_host` 要改成 `0.0.0.0` 才对外可达。地址只服务这次登记过的文件，令牌不可猜也不可枚举；文件挪走后返回 404。

确认被引的是机器人自己的消息时，事件带 `reply_to_self: true`。桥接不在正文中补 @。能唯一对应本地回读时，`reply.data.id` 指向被引的那一条，而不是整次请求。仅凭顺序、重复正文或媒体占位符不能确认对应关系，旧存档也不猜测改绑。无法定位时 `id` 为 `0`。接 AstrBot 时的处理见 [astrbot.md](astrbot.md)。

能力边界见 [wip.md](wip.md)；撤回、拍一拍和引用回复的实验记录见 [needs-user.md](needs-user.md)；接 AstrBot 的步骤与能力缺口清单见 [astrbot.md](astrbot.md)。

## 事件面

除消息事件外，桥接还推两类旁路事件。它们不占消息流，客户端按 `post_type` 分派即可：

| 事件 | 触发 | 字段 |
| --- | --- | --- |
| `meta_event` / `heartbeat` | 每隔 `ob_heartbeat_seconds` 秒一次，取 0 关闭 | `interval`、`status.online`（桥接在跑且微信已接入）、`status.good`（发送通道也可用） |
| `meta_event` / `lifecycle` | 可接收事件的 WS 连接建立时逐条推 `connect`，桥接停止时向事件接收端推 `disable` | `sub_type`；纯动作 WS 连接只收动作响应，不接收事件 |
| `notice` / `group_recall`、`friend_recall` | 微信消息库里出现撤回系统消息 | `user_id`（撤回者）、`operator_id`、`message_id`、`message_id_known` |
| `notice` / `notify` + `sub_type: poke` | 出现拍一拍 | `user_id`（发起者）、`target_id`（被拍的人）、`suffix`（无文案时为空字符串）；仅有文案时附 `raw_info` 段列表，群聊附 `group_id` |

撤回与拍一拍**只走 notice，不作为消息事件推送**：这两类内容在微信里是系统提示行，没有可回复的正文，混在消息流里会让客户端对着一行「XX 撤回了一条消息」生成回复。

公众号文章、小程序、聊天记录、群公告、位置、名片等卡片既有可读正文，也有结构化的 `card`。`card.type` 是中文标签（如 `聊天记录`）；`title`、`desc`、`url`、`source`、`lines` 按内容提供，空字段省略。类型专有字段直接放在 `card` 下，例如聊天记录的 `card.app_type` 为 `19`。聊天记录的 `lines` 最多预览 30 条，超出时另附剩余条数；逐条正文见[展开聊天记录卡片](#展开聊天记录卡片)。

图片与表情包都走 `image` 段，`file` 是本机文件 URI，`url` 是面板上的下载地址，`file_id` 是令牌，客户端与桥接不同机时按 `url` 取件。表情包多一个 `sub_type: 1`（go-cqhttp 的口径，`0` 是普通图片），认这个字段的客户端会把表情包与普通图片分开显示；不认的客户端当普通图片渲染，也能看到图。

`message_id_known` 是给客户端的自证字段：微信 PC 端的撤回系统消息里没有被撤回消息的 id（本地库样本里 `newmsgid` 为空），所以 `message_id` 只能填 `0`。客户端看到 `message_id_known: false` 就该只更新界面，不要拿 `0` 去 `get_msg` 或 `delete_msg`。
