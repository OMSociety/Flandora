# 开发与验收

开发环境为 Windows、Python 3.13 和 Node.js 22。每个 PowerShell 代码块都从仓库根目录开始执行，`python` 指 3.13 的解释器。发行包内指向源码的链接需要联网；运行命令请先检出相应版本的源码。

## 微信实测基线

Windows 微信 **4.2.1.52**：隔离桌面动态定位、无障碍自动启用及文件传输助手文字发送通过实测。更新此基线须重跑上述真机验收。

## 环境与命令

### 首次准备

```powershell
python -m pip install -r requirements-dev.txt
Push-Location webui-frontend
npm ci
npx playwright install chromium
Pop-Location
```

### 本地检查

先构建前端，再从仓库根执行打包自检。新检出的源码不包含 `flandora/webui/dist`，产物缺失或早于源码都会使自检失败。

```powershell
python tools/sync_version.py --check
python -m compileall -q flandora manager sdk mcp tools
python -m ruff check .
python -m ruff format --check .
python tools/gen_config_example.py --check
python -m pytest tests -q
python tools/check_test_collection.py

Push-Location webui-frontend
npm run build   # 产物写入 flandora\webui\dist
npm test        # Playwright 自动在 4175 起 Vite
Pop-Location
python build.py --check
```

[CI 工作流](../.github/workflows/ci.yml)还会重新生成并比对 SDK 与 MCP 两份动作快照，检查客户端包，并在 `package` 任务中实际打包、核对载荷清单。

### 可选：更新文档截图

只有要更新 `docs/shots/` 时才运行 `npm --prefix webui-frontend run screenshots`。它用演示数据覆盖仓库里的图片；发布打包前请核对图片变动，确保工作区干净。

### 可选：源码运行与客户端工具

桥接只支持单实例。直接启动用 `python run_bridge.py`，通过托盘管理器启动用 `python manager/main.py`，二选一。需要客户端工具时再安装对应包：

```powershell
python -m pip install -e sdk\python  # Python 客户端
python -m pip install -e mcp\python  # MCP 服务
```

## 打包发行版

```powershell
python build.py
```

产物在 `dist\`：`Flandora-v<版本>.zip` 与 `Flandora-v<版本>-setup.exe`，载荷目录里根目录是 `Flandora.exe`（托盘管理器，用户双击的入口）与 `Flandora-Bridge.exe`（桥接本体），取钥器与表情解码用的 FFmpeg 在 `tools\`。安装程序由 [Inno Setup](https://jrsoftware.org/isdl.php) 编译（界面语言用 `installer\ChineseSimplified.isl`，随版本库提供），没装就只出便携包（可用环境变量 `ISCC` 指向 `ISCC.exe` 的完整路径）。

载荷根的 `build-info.json` 记录版本、提交、工作区是否有未提交改动、构建时间与发行文件的 SHA-256。组装时只在发行副本中把指向源码的 Markdown 链接改为对应版本的 GitHub 链接，随包文档和图片仍按本地路径核对。

> **提示**：打包会准备图片和表情解码用的 FFmpeg（FFmpeg-Builds/FFmpeg-Builds 的 LGPL 共享构建）：第一次从 `build.py`
> 里的 `FFMPEG_URL` 下载到 `build\ffmpeg\`，核 `FFMPEG_SHA256` 后解到 `tools\ffmpeg\`
> 并随载荷分发；缓存命中就不再下载。换版本时同步核对 `FFMPEG_*` 常量与[第三方声明](third-party-licenses/README.md)。

> **提示**：全量打包要求工作区干净——包里的提交号必须真的代表这份代码，有未提交改动时 `build.py` 会报错退出。确实要打一个带改动的包就加 `--allow-dirty`，`build-info.json` 里会标 `dirty` 为真。
>
> 普通打包在 `flandora/webui/dist/index.html` 缺失或早于前端源码时调用 npm 重建。`--skip-web` 只复用未过期的产物，不跳过工作区检查。发现同版目标目录有运行数据或有未处理的旧暂存时，先按提示核对并保全数据，不要清空 `dist/` 重试。

取钥器单独打包，因为 frida 有几十 MB，不塞进主程序。代码结构、依赖规则与扩展点见 [architecture.md](architecture.md)，工程约定与验收口径见 [AGENTS.md](../AGENTS.md)。

品牌图标只有一个来源：形状与色值在 `flandora\branding.py`，矢量版是 `assets\icon.svg`（面板 favicon 用它），三个 exe 与安装包的图标都取自 `assets\icon.ico`。改了形状或色值就重新生成并提交：

```powershell
python tools\make_icon.py    # 重新生成 assets\icon.ico
```

`tests\test_icon_assets.py` 会把 SVG 与 `branding.py` 的数字对表，`build.py --check` 也会现场重画比一次；忘了重新生成，两道闸都会拦。

## 验收

自动化测试看的是「同样的输入产生同样的输出」；UIA、真机微信与真实的 OneBot 客户端连接只能用清单验。

发布前先做只读检查。默认检查 `dist/Flandora-v<版本>`；其他载荷用 `--payload <目录>` 指定。脚本核对交付物身份、自启登记与预期命令、打包自检；运行态端口按目标载荷配置读取，`INFO` 只说明观察结果。

```powershell
python tools/smoke.py
```

只在获准停机的测试实例运行时追加 `--live`。脚本要先确认两个端口由同一个目标桥接进程监听；证据不足时报「未验证」，不发停止信号。发出停止信号后，端口释放与原进程退出必须分别确认。剩下的真机项目按[冒烟清单](smoke-test.md)逐项记录实际结果。

自动化检查与真机验收的分工见 [AGENTS.md](../AGENTS.md)。
