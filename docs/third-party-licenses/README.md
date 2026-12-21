# 第三方组件与许可

本目录按组件列出 `Flandora-v1.3.2.zip` 的运行依赖、前端、打包工具及随包工具所涉及的许可文本、署名或来源说明。表中默认列出许可文本，只有声明或另附说明的文件在对应行标注。索引不代替许可条款，也不是逐个可执行文件的内容清单。

## 运行时组件

| 组件 | 版本 | 许可证 | 许可文件 |
|---|---|---|---|
| frida | 17.30.2 | wxWindows Library Licence 3.1 | `frida.txt` |
| pystray | 0.19.5 | LGPL-3.0 | `pystray-LGPL-3.0.txt` |
| Pillow | 13.0.0 | MIT-CMU（主许可） | `pillow.txt`，另含附带组件的许可声明 |
| uiautomation | 2.0.29 | Apache-2.0 | `uiautomation.txt` |
| comtypes | 1.5.0 | MIT | `comtypes.txt` |
| pefile | 2024.8.26 | MIT | `pefile.txt` |
| capstone | 5.0.9 | BSD-3-Clause；LLVM 派生部分为 NCSA | `capstone.txt`、`capstone-LLVM.txt` |
| pywin32-ctypes | 0.2.3 | BSD | `pywin32_ctypes.txt` |
| FastAPI | 0.166.0 | MIT | `fastapi.txt` |
| Starlette | 1.10.0 | BSD-3-Clause | `starlette.md` |
| pydantic | 2.14.4 | MIT | `pydantic.txt` |
| pydantic-core | 2.50.5 | MIT | `pydantic_core.txt` |
| annotated-types | 0.8.0 | MIT | `annotated_types.txt` |
| annotated-doc | 0.0.7 | MIT | `annotated_doc.txt` |
| anyio | 4.16.0 | MIT | `anyio.txt` |
| idna | 3.21 | BSD-3-Clause | `idna.md` |
| typing-extensions | 4.16.0 | PSF-2.0 | `typing_extensions.txt` |
| typing-inspection | 0.4.5 | MIT | `typing_inspection.txt` |
| click | 8.5.1 | BSD-3-Clause | `click.txt` |
| h11 | 0.16.0 | MIT | `h11.txt` |
| uvicorn | 0.55.0 | BSD-3-Clause | `uvicorn.md` |
| websockets | 17.4 | BSD-3-Clause | `websockets.txt` |
| requests | 2.34.2 | Apache-2.0 | `requests.txt`、`requests-NOTICE.txt`（署名） |
| urllib3 | 2.8.0 | MIT | `urllib3.txt` |
| certifi | 2026.11.20 | MPL-2.0 | `certifi.txt`（证书来源、适用声明和许可全文获取地址，不含 MPL 正文） |
| charset-normalizer | 3.5.3 | MIT | `charset_normalizer.txt` |
| zstandard | 0.26.0 | BSD-3-Clause | `zstandard.txt` |
| silk-python | 0.2.9 | BSD（Python 封装层）；Skype Limited 许可（SILK v3 解码器） | `silk.txt`（封装层仅有许可说明，另附解码器许可正文及来源） |
| opentelemetry-api | 1.46.1 | Apache-2.0 | `opentelemetry_api.txt` |
| six | 1.17.0 | MIT | `six.txt` |

## 前端组件

| 组件 | 版本 | 许可证 | 许可文件 |
|---|---|---|---|
| Vue | 3.5.41 | MIT | `vue.txt` |
| @lucide/vue | 1.61.0 | ISC；Feather 派生图标为 MIT | `lucide.txt` |

## 打包链组件

PyInstaller 为托盘管理器、桥接和取钥器分别打包。引导程序及所选运行时钩子随相应程序分发；构建环境中的其他依赖是否进入某个程序，要按该次发行中该程序的打包清单和实际产物核对。

| 组件 | 版本 | 许可证 | 许可文件 |
|---|---|---|---|
| PyInstaller | 6.22.3 | GPL-2.0-or-later；编译后的引导程序及相关文件适用 Bootloader Exception；运行时钩子为 Apache-2.0 | `pyinstaller.txt` |
| pyinstaller-hooks-contrib | 2026.10 | 标准钩子和其他非运行时文件为 GPL-2.0-or-later；运行时钩子为 Apache-2.0 | `pyinstaller_hooks_contrib.txt` |
| altgraph | 0.17.5 | MIT | `altgraph.txt` |
| pefile | 2024.8.26 | MIT | `pefile.txt` |
| packaging | 26.4 | Apache-2.0 或 BSD-2-Clause 双许可 | `packaging.txt`（许可选择说明）、`packaging-APACHE.txt`、`packaging-BSD.txt` |
| setuptools | 84.2.1 | MIT | `setuptools.txt` |

## 随包工具

普通图片和表情缓存中 `wxgf` 容器里的 HEVC 帧交给 `tools\ffmpeg\` 里的 FFmpeg 解码（它是独立的
exe 与动态库，不被嵌进任何 Flandora 可执行文件）。

| 组件 | 版本 | 许可证 | 许可文件 |
|---|---|---|---|
| FFmpeg（FFmpeg-Builds/FFmpeg-Builds 的 win64 LGPL 共享构建，autobuild-2026-11-30-12-45） | n8.1.3-1018-g945159fc5b | LGPL-3.0 | `ffmpeg-LGPL-3.0.txt` |

FFmpeg 本体的许可是 LGPL-2.1-or-later，这份构建以 LGPL-3.0 分发并附上许可原文；
FFmpeg 源码入口为 <https://ffmpeg.org/download.html>。`build.py` 的 `FFMPEG_*` 常量记录预编译包的构建标签、文件名、下载地址、SHA-256 校验值和需要提取的文件。

## 说明

- pefile 同时用于运行时 PE 结构核验与打包链；capstone 用于运行时指令核验。Capstone 许可取自所列版本的安装包及[上游 LLVM 许可](https://github.com/capstone-engine/capstone/blob/5.0.9/LICENSE_LLVM.TXT)。
- frida 用于取钥器 `tools\Flandora-KeyTool.exe`。
- pystray 用于托盘管理器 `Flandora.exe`。Pillow 由托盘管理器与桥接 `Flandora-Bridge.exe` 共用，分别用于绘制图标和处理图像。
- FFmpeg 只随 `tools\ffmpeg\` 分发：换掉那里的 `ffmpeg.exe` 与同名动态库即可替换，
  只要它认识 `-f hevc` 输入与 `image2pipe` 输出。
- 若你要基于本仓库重新打包分发，请自行确认上述条款对你的分发方式是否满足，尤其是
  LGPL-3.0（pystray 与 FFmpeg）对「允许使用者替换该库、并提供许可原文」的要求。
