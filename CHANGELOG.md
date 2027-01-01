# Changelog

本项目的更改记录在此文件。

All notable changes to this project are documented in this file.

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)；
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.3.5] - 2027-01-01

### 修复

- 修复微信同名更新弹窗被识别为多个主窗口而中断预览和发送的问题。桥接按界面根类名排除更新窗，并在确认受管实例存在唯一主窗口后关闭更新弹窗，不点击升级。

### Fixed

- Fixed an issue where a WeChat update popup with the same title was mistaken for multiple main windows and interrupted previews and sends. The bridge excludes update windows using their UI root class name and, after confirming that the managed instance has exactly one main window, closes the update popup without clicking Upgrade.

## [1.3.4] - 2026-12-30

### 修复

- 修复点击「安装并重启」后更新脚本提前退出的问题。

### Fixed

- Fixed an issue that caused the update script to exit early when you clicked Install and Restart.

## [1.3.3] - 2026-12-30

### 修复

- 隔离微信重启并登录后，面板刷新状态时会自动重新绑定发送窗口。
- 修复新消息覆盖会话摘要时 OneBot 误报发送失败的问题。
- 修复微信缓存中的部分 PNG 表情被误判为损坏的问题。

### Fixed

- After WeChat restarts on the isolated desktop and you sign in, the sender automatically reconnects to the chat window on the next panel status refresh.
- Fixed false send failure reports from OneBot when a new message replaced the chat preview.
- Fixed an issue that caused some PNG stickers in the WeChat cache to be flagged as corrupt.

## [1.3.2] - 2026-12-21

### 变更

- 隔离微信在准备每个发送动作时，会自动清空已核实目标会话的旧草稿，包括手写内容。即使新消息发送失败，旧稿也不会恢复。普通桌面仍保留旧稿。会话或草稿发生冲突时，停止同批后续动作。
- 点击发送后，若目标会话未变、输入框已空，但摘要一直停留在旧内容，OneBot 只回「已提交」（`async/1`），不再报错，也不分配消息号。其余确认失败仍会提示，核对状态合并到同一条日志。

### 修复

- 发送图片时同时提供同一画面的位图、临时文件和 HTML，避免剪贴板工具补全格式导致发图取消、残留草稿阻塞后续消息。无法核实附件时仍会停止发送并保留未确认的草稿。
- 粘贴附件前再次核对窗口和会话，避免切换到同名会话后贴错图片或文件。
- 在发送确认时限结束前补查最后一次回执，不再将定位发送按钮期间出现的同文摘要或气泡误认成本次发送成功。

### Changed

- When preparing each send action, WeChat on the isolated desktop automatically clears the verified target chat's existing draft, including manually entered content. The draft is not restored even if the new send fails. Drafts on the regular desktop are preserved. A chat or draft conflict stops the remaining actions in the same batch.
- When the input clears after a click in the same chat but the preview stays stale, OneBot returns submitted (`async/1`) without an error or message ID. Other confirmation failures still raise an alert, with diagnostic details in a single log entry.

### Fixed

- Image sends now provide a bitmap, a temporary file and HTML for the same image, preventing clipboard tools from adding formats and causing cancelled sends and leftover drafts that block later messages. Unverified attachments still stop sending and leave unconfirmed drafts intact.
- Recheck the window and conversation before pasting attachments to avoid pasting images or files into a different conversation with the same name.
- Check once more at the confirmation deadline and no longer count matching previews or bubbles that appeared while locating the Send button as confirmation of the current send.

## [1.3.1] - 2026-12-16

### 新增

- 升级后首次打开面板时显示本次更新内容。跨版本升级时可一并查看中间版本的变更，也可在「系统设置 → 关于」随时查看历史更新日志。

### 变更

- 面板标明仅按窗口尺寸推测的登录状态。诊断信息分列发送器绑定与预览窗口，并显示 Windows 构建号、可读取的微信版本和最近取帧结果。
- 一次发送确认多条消息时，`message_id` 可回查整次确认内容，`message_ids` 按顺序列出各条编号。只确认一条时仍返回一个编号。
- 自动刷新只在后台截图。向导展开登录画面时，在登录完成和点击成功后刷新。手动刷新可能短暂切换桌面；旧面板缺少操作目标时需刷新页面。

### 修复

- 隔离桌面的预览与发送器统一选择唯一可见、未最小化的微信主窗口，避免误选隐藏窗口或图片查看器。微信进程退出后，残留的桌面句柄不再被当作运行中的微信。
- 手动刷新或更换窗口后重新尝试后台截图。取帧时核对窗口和位图读取行数，备用抓屏结束后恢复原输入桌面，拒绝使用目标已变化或读取不完整的画面。
- 发送前复核会话、提及对象与草稿。遇到草稿冲突时保留原稿并停止后续发送；重复正文无法唯一对应时不猜测引用目标。
- 保留与本人同名的来信、正文开头的空格和媒体标记，修正私聊引用的作者及跨日收发统计。
- 清理存档只接受整数天数。恢复配置前先单独备份，清理更新暂存时保留恢复材料，构建时保全旧版目录中的数据。
- 收件线程或 OneBot 入口尚未退出时阻止重复启动。面板区分当前监听地址与待生效设置，保存节点时检查并发改动。
- 修正 OneBot 分入口消息格式、热更新和慢连接阻塞，修复 Python SDK 并发调用的响应错配及 MCP 中文通信和中断处理。

### Added

- The panel shows what's new the first time you open it after an upgrade, including changes in any skipped versions. The full release history is available under System Settings → About.

### Changed

- The panel labels login status inferred from window size. Diagnostics distinguish the sender binding from the preview window and show the Windows build, the WeChat version when available, and the latest capture result.
- When a request confirms multiple messages, `message_id` retrieves the full confirmed content and `message_ids` lists the individual IDs in order. A single confirmed message still returns one ID.
- Automatic refresh uses background capture only. With the login preview open, the wizard refreshes after login and successful clicks. Manual refresh may briefly switch desktops. Older panels missing the action target must reload the page.

### Fixed

- The isolated desktop preview and sender now select the only visible, non-minimized WeChat main window, avoiding hidden windows and the image viewer. An open desktop handle no longer counts as a running WeChat process after it exits.
- A manual refresh or window change retries background capture. Capture checks the target and bitmap scan line count, restores the original input desktop after screen capture, and rejects frames if the target changes or the read is incomplete.
- Sending rechecks the conversation, mentions and draft. A draft conflict preserves the draft and stops subsequent sends. Repeated text with no unique match does not trigger a guessed reply mapping.
- Incoming messages from namesakes, leading whitespace and literal media markers are preserved. Private reply attribution and send and receive counts across midnight are corrected.
- Archive cleanup accepts only whole days. Configuration restores create separate backups first, update cleanup retains recovery files, and builds preserve data in previous version directories.
- Startup is blocked while the previous receiver thread or OneBot endpoint is still stopping. The panel distinguishes the active listener from pending settings and checks for concurrent changes when saving nodes.
- Fixed per-endpoint OneBot message formats, live updates and blocking by slow connections, response mismatches in concurrent Python SDK calls, and Chinese text and interruption handling in MCP.

## [1.3.0] - 2026-12-15

### 新增

- 运行日志支持在本地预览和复制脱敏诊断信息，不包含账号、聊天内容和日志原文。
- 诊断信息可显示最近一次发送异常的阶段与结果，以及最近一次媒体退回文字的原因。尝试点击发送后未获确认时会提示核对会话，避免重复发送。
- 新增 `get_recent_contact` 查询可见的最近会话，`get_group_info` 返回本机同步的群公告 `announcement`。
- 新增 `get_forward_msg`，按聊天记录卡片的消息号展开第一层条目，返回发言人显示名和文本段。
- 群聊与私聊历史支持 `before_message_id` 翻页和 `keyword` 页内字面筛选。Python SDK 提供最近会话、合并转发与历史查询方法，MCP 的 `read` 和 `write` 模式可通过 `query_action` 调用只读查询。

### 变更

- 仪表盘分别显示微信登录、本地收件源、OneBot 连接和发送窗口。接入向导分列基础配置和图片配置。缺失或过期的状态显示为待确认。
- 调试面板在真实发送或执行非只读动作前展示确认内容。节点配置标明整页保存范围，系统设置分别提示各区域未保存的改动。
- 普通图片支持将单帧 `wxgf` 解成 PNG。优先取本地高清副本，其次取主图，无法解码时再尝试气泡预览和缩略图。
- 历史查询保留可识别的提及、引用和卡片。媒体只复用仍有效的取件登记，不可用时以文字占位。
- 无提及的正文优先整段写入。写入后输入框仍为空，或需要在群聊提及后追加正文时，满 64 个字符、含换行或含非 BMP 字符的正文使用系统剪贴板，其余逐字符输入。
- 文字、群提及、图片和文件统一通过微信的「发送」按钮发送。每次动作先核对会话与草稿，再定向点击唯一可用的按钮一次，结果不明时不自动重发。

### 移除

- 移除 `send_key` 配置项和面板中的「发送按键」选项。无需调整微信的发送快捷键。

### 修复

- 修复取消新建节点后仍可能保存该入口、其他分区的草稿混入高级配置的问题。
- 保存配置期间锁定设置表单，防止不同分区同时写入。修改面板监听或 HTTPS 设置后，提示从托盘重启桥接。
- 在确认结束微信前重新核对状态，检测到窗口变化时取消操作。
- 修复消息记录和运行日志误报实时连接断开的问题。消息列表读取失败时可重试。
- 修复多段消息或并发发送时，后续操作可能覆盖前一段失败原因的问题。
- 修复在部分 64 位 Windows 环境下，发送含 emoji 或换行的文本时因剪贴板内存句柄溢出而失败的问题。
- 修复群聊提及可能在重新输入正文时丢失的问题。发送前统一校验提及和正文，识别微信将表情码转换成的内嵌对象。
- 修复连续发送图片或文件时，上一条同类消息的摘要可能导致误报成功的问题。只有目标输入框已清空且有本次发送的证据时才报告成功。
- 修复登录状态未知时点击「进入微信」会清空预览的问题。面板核对微信主窗口和操作权限后可转发手动点击，无法核对时保留只读画面。

### Added

- The Logs page can preview and copy a diagnostic report locally without including account details, chat content or raw logs.
- Diagnostics can show the stage and outcome of the latest send issue and the reason for the latest media fallback to text. If a Send click was attempted but not confirmed, users are prompted to check the chat to avoid duplicates.
- Added `get_recent_contact` for visible recent chats. `get_group_info` returns the locally synced group announcement in `announcement`.
- Added `get_forward_msg` to expand the first level of a chat history card by message ID and return sender display names and text segments.
- Group and private chat history support pagination with `before_message_id` and literal filtering within each page with `keyword`. The Python SDK provides methods for recent chats, forwarded records and history. MCP exposes read-only queries through `query_action` in `read` and `write` modes.

### Changed

- The dashboard shows WeChat login, local message source, OneBot connections and the send window separately. The setup wizard lists basic and image settings separately. Missing or stale readings are marked as unconfirmed.
- The debug panel previews real sends and non-read-only actions for confirmation. The node editor explains what a page-wide save includes, and settings identify unsaved changes by section.
- Single-frame `wxgf` images can now be decoded to PNG. Flandora prefers the local high-resolution copy, then the main image, and falls back to the chat bubble preview and thumbnail if decoding fails.
- History queries preserve identifiable mentions, replies and cards. Media reuse only valid file registrations and fall back to text placeholders when unavailable.
- Text without mentions is first written in one operation. If the input stays empty or text must be appended after group mentions, the sender uses the system clipboard for text with at least 64 characters, line breaks or non-BMP characters, and types other text character by character.
- Text, group mentions, images and files all use WeChat’s Send button. For each action, the sender verifies the chat and draft, then directs a single click to the only eligible button. It does not automatically resend if the outcome is uncertain.

### Removed

- Removed the `send_key` setting and the Send key option from the panel. There is no need to change WeChat’s send shortcut.

### Fixed

- Fixed cancelled new nodes being saved and unsaved edits from other settings sections appearing in the advanced configuration.
- Locked settings forms during saves to prevent concurrent writes across sections. Changes to the panel listener or HTTPS settings prompt a restart from the system tray.
- Recheck WeChat status before closing it and cancel the operation if the window has changed.
- Fixed false disconnection warnings in the message and log views. Failed message list requests can be retried.
- Fixed later operations overwriting the reason for an earlier segment’s failure during multi-segment or concurrent sends.
- Fixed text containing emoji or line breaks failing to send on some 64-bit Windows systems due to a clipboard memory handle overflow.
- Fixed group mentions being lost when retyping a message. The sender checks both mentions and text before sending and recognizes embedded objects that WeChat creates from emoji codes.
- Fixed false success reports caused by the previous message’s preview when sending consecutive images or files. The sender reports success only when the target input box is empty and there is evidence of the current send.
- Fixed the preview disappearing when clicking “Enter WeChat” while the login state was unknown. The panel forwards manual clicks after verifying the main WeChat window and input permissions; otherwise, the preview remains read-only.

## [1.2.1] - 2026-12-09

### 修复

- 修复微信无障碍控件未启用时，会话明明存在却无法选中、发送返回 `retcode 1500` 的问题。发送前自动定位并启用运行时无障碍状态，重新验证会话列表与搜索控件；无法确认进程、定位结果或控件能力时取消发送并报告原因。
- 修复「微信画面」在登录完成后仍停留在登录界面的问题：窗口状态变化时自动刷新一帧，状态稳定时不轮询截图。
- 修复发布前检查把源码模式下的 Python 解释器与管理器脚本误当成同一个路径，错误报告自启文件不存在的问题。
- 修复全新构建环境因 FFmpeg 下载地址失效而无法打包的问题，更新随包的 LGPL 共享构建与校验值。

### Fixed

- Fixed existing chats failing to be selected and sends returning `retcode 1500` when WeChat accessibility controls are disabled. Before sending, the bridge automatically locates and enables the runtime accessibility state, then verifies the session list and search controls again; if the process, location result or control capabilities cannot be verified, it cancels the send and reports the reason.
- Fixed the "WeChat screen" remaining on the login screen after login completes: a frame is refreshed automatically when the window state changes, without polling screenshots while the state is stable.
- Fixed the pre-release check treating the Python interpreter and manager script in source mode as a single path and incorrectly reporting that the autostart file does not exist.
- Fixed packaging in a fresh build environment failing because the FFmpeg download URL had expired; updated the bundled LGPL shared build and its checksum.

## [1.2.0] - 2026-11-24

### 修复

- 修复网易云分享链接里的 `vipToken` 等账号凭据参数被原样发给机器人的问题，现在只保留歌曲 id。
- 修复笔记等卡片的标题带换行的问题。
- 修复带 `[旺柴]` 这类表情码的文字发送失败：微信把表情码就地换成内嵌对象，输入框回读到的是对象占位符，被误判为文字没进到输入框。
- 修复图片「发糊」：存在高清原图 `_h.dat` 时优先使用它，不再只取微信给的中图主文件。
- 修复微信重新登录后桥接把离线期间同步进本地库的旧消息逐条推给机器人的问题：这些消息的本地编号是新的、发送时间却是当初的，只看游标会把它们当成新消息。现在发送时间早于闸线的消息不再推送，日志按会话汇总一行。
- 修复微信从登录界面进主界面后发送通道整体不可用的问题：换窗口后旧控件连不上 UI Automation 提供方，读取窗口属性抛 `E_NOCONNECTION`，异常打断发送器创建，此后每次发送都报「桥接未运行」。现在读取窗口信息失败只记调试日志，发送器照常建起来；绑定用的句柄也随窗口一起换成新的。
- 修复还原出来的动图表情慢放的问题：原来把所有帧按每帧 100 毫秒拼成 GIF，而表情码流是 30 帧/秒，播放时间被拉长到三倍多。现在整段交给 FFmpeg 合成 GIF，帧间隔按码流原样保留；同一批表情的合成耗时也从数秒降到半秒以内。`data\emoticon\` 下按旧方式生成的解码结果会在首次用到时整批清掉重新生成。

### 新增

- 新增语音、文件、视频的本体推送：语音由 SILK 转成 WAV 后以 `record` 段上报，文件与视频取微信已落盘的本体，分别附 `file`、`video` 段；本体还没到本机时等待至多 30 秒，仍没有就只按文字推送。
- 新增卡片消息的解读：公众号文章、B 站与网易云分享、小程序、合并转发的聊天记录（逐行展开）、视频号、笔记、接龙、群公告、转账、红包、位置、名片都转成多行文字，链接去掉追踪参数，事件另带结构化的 `card` 字段；表情型卡片走表情通道。
- 出站的 `share`、`json` 段降级为标题加链接的文本；没有链接的段计入失败。
- 入站 `file` 段新增 `url` 与 `file_id`，面板新增 `/files/<令牌>/<文件名>` 下载地址；新增 `get_group_file_url`、`get_private_file_url` 动作。AstrBot 只认 `http` 地址或能换出地址的 `file_id`，此前读不到桥接机器上的路径。
- 入站图片、语音、视频段与文件一样带 `url` 与 `file_id`，客户端与桥接不在一台机器时按地址取件；图片不再内联 `base64`。新增 `web_public_host` 配置：媒体下载地址用它拼主机名，留空按 `web_bind_host` 推断，跨机部署时把 `web_bind_host` 改成 `0.0.0.0`。
- 新增 `wx_stale_seconds` 配置（默认 `600`，`0` 表示不过滤）：发送时间早于这么多秒的消息不推给机器人；开启 `wx_backfill_seconds` 时取两者中较大的一个，回填窗口内的消息不会被挡掉。

### Fixed

- Fixed account-credential parameters such as `vipToken` in NetEase Music share links being passed to the bot; only the song id is kept.
- Fixed card titles such as notes containing line breaks.
- Fixed text containing emoji codes such as `[旺柴]` failing to send: WeChat turns the code into an embedded object, so reading the input box back returned an object placeholder that was mistaken for text that never made it in.
- Fixed blurry images: when the full-resolution `_h.dat` exists it is used first instead of the medium-size main file.
- Fixed the bridge pushing old messages to the bot one by one after WeChat logs in again: messages synced into the local database while offline carry fresh local ids but their original send times, so the cursor alone treated them as new. Messages sent before the cutoff are no longer pushed, and the log reports one summary line per chat.
- Fixed the whole send channel being unusable once WeChat moved from the login screen into the main window: the replaced window's old control can no longer reach its UI Automation provider, reading its properties raised `E_NOCONNECTION`, the exception aborted sender creation, and every later send reported "the bridge is not running". Reading window information now only logs at debug level, the sender is still created, and the bound handle follows the new window.
- Fixed restored animated stickers playing in slow motion: every frame was assembled into a GIF at a fixed 100 ms, while the sticker bitstream runs at 30 fps, stretching the playback time by more than three times. The stream now goes to FFmpeg in one piece, which keeps the original frame timing; assembling the same stickers also dropped from seconds to under half a second. Results already decoded under `data\emoticon\` the old way are cleared in one batch the first time they are needed and regenerated.

### Added

- Added delivery of voice, file and video bodies: voice is converted from SILK to WAV and reported as a `record` segment, files and videos are taken from what WeChat already saved locally and attached as `file` and `video` segments; when the body has not reached the machine yet the bridge waits up to 30 seconds and then pushes the text alone.
- Added interpretation of card messages: official-account articles, Bilibili and NetEase Music shares, mini programs, forwarded chat records (expanded line by line), Channels posts, notes, group solitaires, group announcements, transfers, red packets, locations and contact cards become multi-line text with tracking parameters removed from links, and the event also carries a structured `card` field; sticker-type cards use the sticker channel.
- Outgoing `share` and `json` segments are downgraded to text made of the title and link; segments without a link count as failed.
- Inbound `file` segments now carry `url` and `file_id`, the panel serves them at `/files/<token>/<name>`, and the `get_group_file_url` and `get_private_file_url` actions were added. AstrBot only accepts an `http` address or a `file_id` it can exchange for one, so it could not read paths on the bridge machine before.
- Inbound image, voice and video segments now carry `url` and `file_id` like files do, so a client on another machine can fetch them; images are no longer inlined as `base64`. Added the `web_public_host` setting: media download addresses take their host from it, fall back to `web_bind_host`, and a cross-machine deployment sets `web_bind_host` to `0.0.0.0`.
- Added the `wx_stale_seconds` setting (default `600`; `0` disables the filter): messages sent more than this many seconds ago are not pushed to the bot. When `wx_backfill_seconds` is enabled the larger of the two applies, so messages inside the backfill window are never dropped.

## [1.0.3] - 2026-11-17

### 修复

- 修复「安装并重启」在托盘管理器运行时什么都不做的问题：替换脚本只等桥接退出，管理器仍占着 `Flandora.exe`，脚本挪不动程序目录、回滚也删不掉，最后静默结束。现在先停掉管理器与桥接并等进程退出，挪文件带重试，整段过程写进 `data/updates/apply-<版本>.log`。
- 修复「微信画面」在微信 4.2 上取不到图的问题：4.2 的主窗口不响应 `PrintWindow`，改为切到隔离桌面抓一帧再切回；顺带按窗口尺寸识别已登录的 Qt 主窗口，不再把已登录状态报成「状态未知」。
- 修复微信与桥接权限级别不一致时发送与点击静默失效的问题：微信以管理员权限运行时，普通权限的桥接投递的鼠标、键盘消息与 UIA 动作会被 Windows（UIPI）丢弃，日志与面板却显示正常。桥接现在比较双方进程的令牌级别，`/api/desktop/status` 带上 `privilege` 字段，面板显示提示条；点击投递失败如实返回错误，不再报告成功。
- 修复更新后新版本继承更新进程提权、导致微信与桥接权限级别不一致的问题：替换脚本拉起新版本改为经资源管理器发起。

### 新增

- 新增 `ignore_official_chats` 配置（默认开启）：微信团队、服务通知、订阅号/服务号这类官方会话的消息不再推给机器人。这些账号收到消息会自动回话，推给机器人只会一来一回停不下来。文件传输助手是用户自己的会话，不在过滤范围；需要接收官方会话时可以关掉这一项。

### 变更

- 「微信画面」不再自动刷新：取一帧要短暂切到微信所在桌面，轮询会反复抢屏；改为打开页面时取一帧、之后点「刷新画面」再取。
- 「微信画面」页每 3 秒重新读取一次登录状态（只查状态、不抓画面，不切屏），状态角标会跟着变化；画面仍只在打开页面与点「刷新画面」时更新。

### Fixed

- Fixed "install and restart" doing nothing while the tray manager was running: the swap script waited only for the bridge, but the manager kept `Flandora.exe` locked, so the program directory could be neither moved nor rolled back, and the script ended silently. It now stops the manager and the bridge first, retries the move, and records the run in `data/updates/apply-<version>.log`.
- Fixed the "WeChat screen" page showing nothing on WeChat 4.2: the 4.2 main window does not answer `PrintWindow`, so the frame is now taken by switching to the isolated desktop and back; the window size is also used to recognise a logged-in Qt main window instead of reporting "unknown".
- Fixed sends and forwarded clicks failing silently when WeChat and the bridge run at different privilege levels: Windows (UIPI) drops mouse, keyboard and UIA messages posted by a lower-integrity process, while the log and panel still look healthy. The bridge now compares both process tokens, `/api/desktop/status` reports a `privilege` field, and the panel shows a banner; a rejected click returns an error instead of reporting success.
- Fixed the update relaunch inheriting the updater's elevation, which left WeChat and the bridge at different privilege levels: the swap script now starts the new version through Explorer.

### Added

- Added the `ignore_official_chats` setting (enabled by default): messages from official chats such as WeChat Team, service notifications and subscription/service accounts are no longer forwarded to the bot. Those accounts reply automatically, so forwarding them starts an endless back-and-forth. File Transfer Helper is the user's own chat and is not filtered; turn the setting off to receive official chats again.

### Changed

- The "WeChat screen" page no longer auto-refreshes: taking a frame briefly switches to the WeChat desktop, and polling would keep stealing the screen. A frame is now taken when the page opens and when "refresh" is pressed.
- The "WeChat screen" page now re-reads the login state every 3 seconds (status only, without capturing a frame or switching desktops), so the badge follows along; the picture is still updated only when the page opens and when "refresh" is pressed.
## [1.0.2] - 2026-11-12

### 修复

- 修复新加的群发不出回复的问题：群刚建好时群名册可能还没有群名，发送逻辑把群标识（`xxx@chatroom`）当成搜索词，微信搜索框永远选不中会话。现在发送前单独刷新通讯录、按实时群名发送，群名确实缺失时明确报错，不再拿群标识去搜。
- 修复改昵称后 @ 识别滞后的问题：桥接缓存的自身昵称只在 `store` 对象变化时重读，群成员名册按 600 秒超时，运行中改名后新名字的 @ 既不算提及、也解析不出 at 段。现在 `contact.db` 每重解密一次，通讯录版本号就前进一位，昵称、名册与 `get_login_info`/引用判定用的自身昵称一起随之失效。
- 修复「检查更新」查不到版本的问题：版本号改从订阅条目的 `<id>`（`…/Repository/<id>/<tag>`）读取，发布标题写成 `Flandora 1.0.2` 这类自由文本也能识别；条目只有标题且标题形如 `v1.2.3` 时仍按标题兜底。
- 修复更新完成后托盘管理器不随新版本启动的问题：替换脚本只拉起了 `Flandora-Bridge.exe`，管理器退出后不再回来，用户只剩面板、看不到托盘。现在优先拉起管理器 `Flandora.exe`（桥接由管理器启动），老安装里没有管理器时才退回桥接。

### 变更

- `contact.db` 的变更判据纳入 `-wal`：改名常常先写进 WAL，只看主文件会漏。
- 读不到通讯录时不再沿用旧昵称与旧名册，改为返回空并写 warning（同一原因每分钟最多一条）。

### Fixed

- Fixed replies failing in newly added groups: before the group had a name in the local roster, the send path used the raw `xxx@chatroom` handle as the search text, which never selects a chat in WeChat's search box. The contact table is now refreshed right before sending, the live group name is used, and a missing name is reported instead of searching by handle.
- Fixed stale `@` detection after a nickname change: the bridge cached its own nickname until the store object changed, and the member name map expired only after 600 seconds, so mentions of the new name were neither flagged nor turned into `at` segments. The contact table now carries a revision that advances whenever `contact.db` is re-decrypted, invalidating the nickname, the member map, and the self name used by `get_login_info` and quote checks.
- Fixed update checks reporting no versions: the tag is read from the feed entry `<id>` (`…/Repository/<id>/<tag>`), so releases titled like `Flandora 1.0.2` are still discovered; entries that only carry a `v1.2.3` title keep working through the title fallback.
- Fixed the tray manager not coming back after an update: the swap script relaunched only `Flandora-Bridge.exe`, so once the manager exited the tray icon was gone and only the panel remained. It now launches the manager `Flandora.exe` first (the manager starts the bridge) and falls back to the bridge only when the manager is absent.

### Changed

- The `contact.db` change check now includes its `-wal` file: renames usually land in the WAL first, so checking only the main file missed them.
- When the contact table cannot be read, stale nicknames and name maps are no longer reused; an empty result is returned with a warning (at most once per minute per reason).

## [1.0.1] - 2026-11-03

### 修复

- 修复图片偶发退回 `[图片]` 的问题：`hardlink.db`、`message_resource.db` 的新行先写进 `-wal`，旧逻辑只比较主文件的 size 与 mtime，刚到的图片行会被判成不存在。现在把这两个库的 `-wal` 一并纳入变更判据。
- 图片定位失败不再只写 debug 日志：改为 warning，并带上 md5、local_id 与会话标识，出问题时能在日志里看到原因。

### Fixed

- Fixed images occasionally degrading to the literal `[图片]`: new rows in `hardlink.db` and `message_resource.db` land in `-wal` first, while the old change check only looked at the main file, so brand-new image rows were treated as missing. Both `-wal` files now participate in the change check.
- Image resolution failures are no longer debug-only: they log a warning with the md5, local id and talker, so the cause is visible in the log.
