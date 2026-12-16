<p align="center">
  <img src="https://raw.githubusercontent.com/OMSociety/Flandora/main/assets/readme/hero.svg" width="100%" alt="Flandora 把微信个人号接成 OneBot v11 服务端" />
</p>

<p align="center">
  <a href="https://github.com/OMSociety/Flandora/tags"><img src="https://img.shields.io/github/v/tag/OMSociety/Flandora?label=version&color=07C160" alt="版本"></a>
  <a href="https://github.com/OMSociety/Flandora"><img src="https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4" alt="Windows"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/OMSociety/Flandora?color=07C160" alt="License"></a>
  <a href="https://github.com/OMSociety/Flandora/stargazers"><img src="https://img.shields.io/github/stars/OMSociety/Flandora?color=07C160" alt="Stars"></a>
  <a href="https://github.com/OMSociety/Flandora/issues"><img src="https://img.shields.io/github/issues/OMSociety/Flandora?color=07C160" alt="Issues"></a>
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#文档">文档</a> ·
  <a href="docs/config.md">配置</a> ·
  <a href="#使用边界与许可">使用边界</a> ·
  <a href="https://github.com/OMSociety/Flandora/issues">问题反馈</a>
</p>

Flandora 是面向微信 PC 客户端的 Windows 桥接程序：只读解密聊天库收取消息，并在隔离桌面上投递回复。对外按 [OneBot v11](https://github.com/botuniverse/onebot-11) 提供四类入口（正向 WS 服务端、HTTP 服务端、反向 WS、HTTP 上报），通过面板（默认端口：4950）进行配置。

> [!CAUTION]
> Flandora 是独立的第三方项目，与腾讯 / 微信无隶属或授权关系。项目仅供学习与技术研究，请遵守《微信软件许可及服务协议》及适用法律；以自动化方式驱动自己的客户端存在账号被限制或封禁的风险，软件按「现状」提供，使用风险自负。发送器默认检查并在必要时通过运行时内存写入启用无障碍控件，可能引发客户端异常；风险与失败处理见[配置说明](docs/config.md#发送与隔离桌面)，实测版本见[开发与验收](docs/development.md#微信实测基线)。详见[使用边界与许可](#使用边界与许可)。
>
> **Disclaimer:** Flandora is an independent third-party project, not affiliated with or authorized by Tencent / WeChat. It is provided for study and research only, "as is" and without warranty, and you are responsible for complying with the applicable laws and the WeChat terms of service. Automating your client may result in account restrictions or bans, and you use it at your own risk. By default, the sender checks accessibility controls and enables them through runtime memory writes when needed, which may cause client errors; see [configuration](docs/config.md#发送与隔离桌面) for risks and failure handling, [development and validation](docs/development.md#微信实测基线) for the tested version, and [usage boundaries and licensing](#使用边界与许可).

<p align="center">
  <img src="https://raw.githubusercontent.com/OMSociety/Flandora/main/docs/shots/dashboard.png" width="100%" alt="Flandora 面板的仪表盘：微信登录、本地收件源、OneBot 连接与发送窗口状态" />
</p>

## 快速开始

需要 Windows 10/11。

1. 从 [Releases](https://github.com/OMSociety/Flandora/releases) 取发布包，二选一：

   - `Flandora-v1.3.1-setup.exe`：安装包，默认装到 `%LOCALAPPDATA%\Programs\Flandora`，安装时可勾选开机自启与桌面快捷方式。卸载默认保留 `data\`，静默卸载也保留。若明确选择删除，卸载器会在移除程序文件后删除运行数据；无法确认删除干净时会提示检查残留路径。
   - `Flandora-v1.3.1.zip`：便携包，解压到任意目录即可，`data\` 会生成在 `Flandora.exe` 旁边。

   装卸期间若托盘里还有 Flandora 的图标，安装程序会提示先从「退出程序」退掉它，不会替你结束进程。

2. 退出自己的微信，双击 `Flandora.exe`。它在任务栏常驻并拉起桥接；左键图标或菜单「打开面板」都能打开面板页面，第一次运行（还没有 `data/config.json`）会自己弹出面板。

3. 打开面板里的[接入向导](docs/console.md#接入向导)，阅读并确认使用授权，按提示登录微信并完成「基础配置」。收件源就绪后即可接收文字消息。如需收图，再展开「图片配置」。

   面板打不开、桥接没起来时，从托盘菜单「打开日志」看最后几行；日志文件在 `data/flandora.log`，对应的失败原因多半写在里面。

完成配置后即可连接客户端。

## 文档

发布包内的说明可以本地阅读。仅在源码中提供的资料（如 Python 示例和工程约定）链接到 GitHub 上对应的版本标签，需联网查看。

| 想看什么 | 去哪 |
| --- | --- |
| 微信标识与 OneBot 整数怎么对应、支持哪些动作、消息段与事件面的实际形态、返回码含义 | [docs/protocol.md](docs/protocol.md) |
| 查最近会话和群公告、按关键词翻查聊天历史、展开收到的合并转发 | [会话与历史查询](docs/protocol.md#会话与历史查询)、[Python 示例](sdk/python/README.md#查询会话与历史) |
| 面板八个页面各做什么，`data/` 下每个文件是干什么的 | [docs/console.md](docs/console.md) |
| 每个配置项的类型、默认值与说明，以及版本更新的工作机制 | [docs/config.md](docs/config.md) |
| 用 Python 自己写客户端，或把动作面挂给支持 MCP 的 AI 客户端 | [docs/sdk.md](docs/sdk.md) |
| 开发环境、命令、CI 与该跑哪些闸门 | [docs/development.md](docs/development.md) |
| 已知限制：拿不到的本体、要付出的代价、还没接通的能力 | [docs/limitations.md](docs/limitations.md) |
| 接入 AstrBot（aiocqhttp 适配器）的步骤与能力缺口清单 | [docs/astrbot.md](docs/astrbot.md) |
| 接入 MaiBot | [MaiBot-Flandora-Adapter](https://github.com/OMSociety/MaiBot-Flandora-Adapter) |
| 代码结构、依赖规则与扩展点 | [docs/architecture.md](docs/architecture.md) |
| 发布前要手工走一遍的冒烟清单 | [docs/smoke-test.md](docs/smoke-test.md) |
| 刻意不做的事与原因、需要在真机上确认的项 | [docs/wip.md](docs/wip.md)、[docs/needs-user.md](docs/needs-user.md) |
| 工程约定与验收口径 | [AGENTS.md](AGENTS.md) |

## 使用边界与许可

> **提示**：本项目以 [MIT](LICENSE) 发布，可自由使用、修改与再分发，保留版权与许可声明即可。禁止用于任何违法违规用途，包括但不限于批量加好友、自动营销、骚扰与诈骗。

本工具通过自动化方式驱动你自己登录的微信客户端收发消息，这类用法可能与微信的用户协议冲突。请只用自己的号，并自行承担账号被限制或封禁的风险。项目为独立工具，与腾讯公司无任何关联，不承诺可用性与送达率；微信改版导致接口失效属官方行为，不在担保范围内。使用产生的一切后果由使用者自行承担。

第三方组件各有适用的许可。发布包内的[第三方声明索引](docs/third-party-licenses/README.md)列出随附的许可文本、署名和来源说明。

## 鸣谢与致谢

- [OneBot v11](https://github.com/botuniverse/onebot-11)：事件与动作遵循的协议规范
- [SnowLuma](https://github.com/SnowLuma/SnowLuma)：优秀的 OneBot v11 服务端实现，本项目多有参考
- [Astrbot](https://astrbot.app/)：一站式 Agent 聊天机器人平台
- [Maibot](https://maibot.chat/)：她很可爱
