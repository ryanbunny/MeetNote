# MeetNote

**简体中文** · [English](README.en.md)

**MeetNote 可以录下会议，把讨论整理成带时间戳的逐字稿、纪要和待办。** 在 Mac 或 Windows 上录制腾讯会议、指定窗口或整个屏幕，也可以导入已有的录音和视频。会后在浏览器里点击纪要中的时间戳，就能回到当时的录音，核对谁说了什么、谁负责下一步。

[下载 Mac 版](https://github.com/ryanbunny/MeetNote/releases/latest/download/MeetNote-macOS-arm64.dmg) · [下载 Windows 版](https://github.com/ryanbunny/MeetNote/releases/latest/download/MeetNote-Windows-x64-Setup.exe) · [安装与首次打开](#安装与首次打开) · [从源码运行](#从源码运行)

Mac 版适用于 Apple 芯片和 macOS 15 及以上，未经 Apple 公证。Windows x64 版为实验版。两个安装包均内置 Python 和 FFmpeg，自动转写和纪要需要自行配置云端或本机模型。

![MeetNote 工作台。左侧列出历史会议，中间显示三位发言人的时间轴，下方并排显示纪要、待办和逐字稿。](docs/screenshots/meeting-review.png)

*两张截图均来自实际工作台，使用虚构会议和模拟数据。图中点击纪要里的 00:54 后，播放器和右侧逐字稿一起定位到讨论离线地图的那句话。*

## 从会议录制到跟进待办

| 使用场景 | MeetNote 可以做什么 |
| --- | --- |
| 会前确认收音 | 选择麦克风，试音 15 秒。分别采集麦克风和会议声音，便于区分自己和其他参会人的发言。 |
| 会中记录重点 | 暂停和继续录制，按 `M` 标记重点、待办或疑问。腾讯会议断线后可在等待期内续接，也能手动合并多段记录。 |
| 会后核对原话 | 按发言人筛选逐字稿，点击时间戳回放，修改识别错误或合并重复的发言人。分人效果取决于识别服务和音质。 |
| 整理结论和分工 | 选择标准纪要、技术评审、项目周会或自定义模板。逐条核对待办，修改负责人和截止日期，完成后勾选。 |
| 分享和归档 | 复制纯文本或富文本，导出 Word、PDF、Markdown、SRT/VTT 字幕或 M4A 音频。可将纪要与逐字稿合并保存到 Obsidian 目录。 |
| 管理历史会议 | 用标签、置顶和归档整理会议。支持后台压缩录屏，也可在确认备份后用「瘦身」删除视频、保留音频和文字。 |

## 跨会议查找原话

记得讨论过「离线地图」，却忘了是哪场会？按 `⌘K`（Mac）或 `Ctrl+K`（Windows）搜索。下图中，同一个词命中了路线选题会的纪要、试走复盘和首发评审的待办。点击带时间的原话结果，就能跳回对应片段。

![搜索离线地图，结果列出多场会议的重点、原话、待办和纪要，并高亮关键词。](docs/screenshots/meeting-search.png)

## 安装与首次打开

GitHub 自动生成的 **Source code** 是源码。直接使用请选择上方对应平台的安装包。[版本说明与校验值](https://github.com/ryanbunny/MeetNote/releases/latest) · [数据与隐私](PRIVACY.md)

### Mac 首次打开

v1.0.0 仅使用本地签名，未经 Apple 公证。打开下载的 DMG，把 MeetNote 拖入「应用程序」，再从那里双击启动。点击顶部菜单栏的声波图标，选择「工作台」。

- **提示无法验证开发者或无法检查恶意软件**。仅在信任来源并确认文件未被篡改后，打开「系统设置 → 隐私与安全性」，向下滚动到「安全性」。如果出现「仍要打开」，点按并确认。这个例外仅适用于该应用。
- **提示已损坏、将损坏电脑，或校验值不符**。请停止安装，不要强行打开。重新从官方发布页下载并核对文件。若警告仍在，请报告系统版本和完整提示，勿附真实会议内容。
- **没有「仍要打开」按钮**。请勿关闭系统安全保护。受管理的设备请联系管理员。详见 [Apple 安全说明](https://support.apple.com/zh-cn/102445)。

<details>
<summary>如何核对 Mac 安装包的 SHA-256 校验值？</summary>

如果文件保存在默认的「下载」文件夹，在终端运行以下命令。文件名或位置不同时，请替换为实际路径。

```sh
shasum -a 256 ~/Downloads/MeetNote-macOS-arm64.dmg
```

将输出的 64 位十六进制字符串与[同一版本发布页](https://github.com/ryanbunny/MeetNote/releases)中 `SHA256SUMS.txt` 里 DMG 对应的值逐位比较。校验值相同只能确认文件与发布版本一致，无法替代 Apple 公证。

</details>

### Windows 10 / 11 x64（实验性）

双击 EXE 按向导安装。启动后浏览器会打开工作台，双击系统托盘图标可以再次打开。v1.0.0 没有发布者签名，尚未在 Windows 真机上验证。遇到安全警告请勿关闭系统防护。

## 第一次使用

1. **打开设置。** 在工作台打开右上角的「设置」。只导入文件时无需授予录屏和麦克风权限。
2. **设置语音识别。** 选择阿里云百炼或 OpenAI 兼容接口，按服务商要求填写密钥和模型，点击「测试 ASR 连接」。需要自动纪要时，在「大模型与纪要」里配置另一个接口，点击「测试大模型连接」，然后保存设置。
3. **导入或录制。** 点击「导入已有音视频」选择一段获准使用的文件。也可以按系统提示授予录制权限，确认录制范围后点击「开始录制」。工作台地址为 [127.0.0.1:18965](http://127.0.0.1:18965)，请先启动应用。

**自动开录默认关闭。** 录制前请告知参会人并取得所需同意。安装包不含账号、密钥或模型。使用云服务时，音频会发送给语音识别服务，逐字稿会发送给纪要模型，可能产生费用。未配置识别服务时转写会失败并提示缺少配置，配置后可重新处理。

### 使用本机模型

在「设置 → 语音识别」中选择 OpenAI 兼容接口，填写本机服务地址和已部署的模型名，服务需支持 `/audio/transcriptions`。
在「大模型与纪要」中填写兼容流式 `/chat/completions` 的本机接口和模型，例如 `http://127.0.0.1:11434/v1`。

请确认两个服务自身都没有外发数据。更换接口地址时需重新填写对应密钥。校对发言人、结论和待办后可导出 Word、Markdown、字幕等内容。PDF 导出需要本机兼容的 Chromium 浏览器。

## 从源码运行

需要 Python 3.11 及以上版本、[uv](https://docs.astral.sh/uv/)、[FFmpeg 和 ffprobe](https://ffmpeg.org/download.html)。将工具加入 PATH，建议使用支持 libx264、libx265 和 libsvtav1 的 FFmpeg 构建。

```sh
git clone https://github.com/ryanbunny/MeetNote.git
cd MeetNote
uv sync --locked
```

### macOS 15 及以上

安装带 macOS 15 SDK 的 Xcode 或命令行工具，确认可使用 Swift 6。在项目根目录运行以下命令。

```sh
./start.sh --open
```

首次启动会在项目内构建并临时签名 `native/dist/MeetNote.app`，启动菜单栏和[本地工作台](http://127.0.0.1:18965)。在系统设置的「隐私与安全性」中按需授权录屏、系统录音和麦克风。重新构建后可能需要重新授权。

运行 `./stop.sh` 停止当前实例。修改 Swift 源码后，先停止应用，再运行 `./native/build_native.sh` 重新构建。请避免同时运行多个 MeetNote 实例。

### 仅用网页导入文件

无需桌面录制权限。在项目根目录启动后打开 [http://127.0.0.1:18965](http://127.0.0.1:18965)，用「导入已有音视频」选择文件。此时页面可能提示未检测到菜单栏服务，原生录制功能不可用。按 Ctrl+C 退出。

```sh
uv run --locked uvicorn backend.app:app --host 127.0.0.1 --port 18965
```

### Windows x64（实验性）

原生托盘程序使用 Rust、Windows API 和 MinGW-w64。以下为 GNU 工具链的构建方式。请在 `native-win` 目录执行，以加载其中的 Cargo 配置。需要 Rust、`x86_64-w64-mingw32-gcc`、`x86_64-w64-mingw32-windres` 和 winpthreads。

```sh
cd native-win
rustup target add x86_64-pc-windows-gnu
cargo build --locked --release --target x86_64-pc-windows-gnu
cd ..
```

在 Windows 上保留仓库目录结构，从项目根目录用 PowerShell 运行以下命令。若从其他平台交叉编译，请将生成的 MeetNote.exe 放到下述相对路径。运行时需要 Windows 版 Python 环境和 FFmpeg。

```powershell
uv sync --locked
uv run --locked .\native-win\target\x86_64-pc-windows-gnu\release\MeetNote.exe
```

### 源码编译和制作安装包有什么区别？

**仓库能编译桌面主程序，暂未提供完整安装包的一键构建脚本。** 上面的命令默认使用当前分支。若要查看首个发行版的源码，可在克隆后、安装依赖前运行 `git switch --detach v1.0.0`。

| 平台 | 按上文编译得到的文件 | v1.0.0 安装包还包含哪些步骤 |
| --- | --- | --- |
| macOS | `native/dist/MeetNote.app`，开发时依赖仓库和 `.venv` | 将后端、网页资源、独立 Python 3.12 环境、FFmpeg、ffprobe 和许可文件放入应用包，启用独立运行模式，签名后用 `hdiutil` 制作 DMG。 |
| Windows | `native-win/target/x86_64-pc-windows-gnu/release/MeetNote.exe`，用于启动托盘和录制 | 配齐后端、网页资源、Windows 嵌入式 Python 3.12 及依赖、媒体工具和许可文件，再由 NSIS 生成安装向导。 |

如果只想自行构建媒体工具，下载 [v1.0.0 媒体工具源码](https://github.com/ryanbunny/MeetNote/releases/download/v1.0.0/MeetNote-media-sources.tar)，解压到不带空格的路径。在 Apple 芯片 Mac 上按 `sources/README.txt` 准备工具链，进入 `sources/` 目录，运行 `shasum -a 256 -c SHA256SUMS.txt` 验证源码。按目标平台选择 `bash build-media.sh mac` 或 `bash build-media.sh win`。脚本只构建 FFmpeg 和 ffprobe，不会生成 MeetNote 安装包。

## 开发与反馈

- `backend/` 包含 FastAPI、SQLite、媒体处理、语音识别和纪要生成，`backend/static/` 为网页工作台。
- `native/MeetRecorder/` 是 macOS 捕获引擎和菜单栏程序，`native-win/` 是 Windows 捕获引擎和托盘程序。
- 运行 `uv run --locked python -m unittest discover -s tests` 检查隐私默认值和密钥隔离。进入 `native-win` 后执行 `cargo test --locked` 运行 Rust 测试。
- 普通问题请提供系统版本、操作步骤和脱敏后的错误信息。安全问题请按[安全说明](SECURITY.md)私下报告。

MeetNote 是独立项目，与腾讯会议及各模型服务商无隶属或背书关系。项目原创代码使用 [MIT 许可证](LICENSE)。第三方图标、依赖和外部工具见[第三方声明](THIRD_PARTY_NOTICES.md)。
