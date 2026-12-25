# MeetNote

MeetNote 是一款桌面会议录制与纪要工具。可以从腾讯会议、指定窗口或屏幕录制，也可以导入已有音视频。录制结束后，在浏览器中查看逐字稿、点击时间戳回放原话、整理待办并导出纪要。

## 下载安装

下载对应的安装包即可使用，无需安装 Python、FFmpeg 或编译工具。GitHub 自动生成的 **Source code** 是源码，普通用户请选择下表中的文件。

| 系统 | 下载最新版 | 安装与启动 |
| --- | --- | --- |
| Mac · Apple 芯片（M 系列），macOS 15 及以上 | [下载 Mac 版 .dmg](https://github.com/ryanbunny/MeetNote/releases/latest/download/MeetNote-macOS-arm64.dmg) | 打开磁盘映像，把 MeetNote 拖到「应用程序」，从那里启动。点击菜单栏声波图标进入「工作台」。 |
| Windows 10 / 11 · x64（实验性） | [下载 Windows 安装程序 .exe](https://github.com/ryanbunny/MeetNote/releases/latest/download/MeetNote-Windows-x64-Setup.exe) | 双击安装程序，按向导安装。启动后会打开浏览器工作台，托盘图标可再次打开它。 |

[版本说明、测试范围与 SHA-256 校验值](https://github.com/ryanbunny/MeetNote/releases/latest) · [数据与隐私](PRIVACY.md)

Mac 版仅使用本地签名，未经 Apple 公证。Windows 版没有发布者签名，也尚未在 Windows 真机上验证。系统可能拦截启动。请确认下载来源并核对校验值，遇到安全警告请勿关闭系统防护。Mac 用户可参考 [Apple 安全说明](https://support.apple.com/zh-cn/102445)。

## 第一次使用

1. **打开设置。** 在工作台打开右上角的「设置」。只导入文件时无需授予录屏和麦克风权限。
2. **设置语音识别。** 选择阿里云百炼或 OpenAI 兼容接口，按服务商要求填写密钥和模型，点击「测试 ASR 连接」。需要自动纪要时，在「大模型与纪要」里配置另一个接口，点击「测试大模型连接」，然后保存设置。
3. **导入或录制。** 点击「导入已有音视频」选择一段获准使用的文件。也可以按系统提示授予录制权限，确认录制范围后点击「开始录制」。工作台地址为 [127.0.0.1:18965](http://127.0.0.1:18965)，请先启动应用。

**自动开录默认关闭。** 录制前请告知参会人并取得所需同意。安装包不含账号、密钥或模型。使用云服务时，音频会发送给语音识别服务，逐字稿会发送给纪要模型，可能产生费用。未配置识别服务时转写会失败并提示缺少配置，配置后可重新处理。

### 使用本机模型

在「设置 → 语音识别」中选择 OpenAI 兼容接口，填写本机服务地址和已部署的模型名，服务需支持 `/audio/transcriptions`。
在「大模型与纪要」中填写兼容流式 `/chat/completions` 的本机接口和模型，例如 `http://127.0.0.1:11434/v1`。

请确认两个服务自身都没有外发数据。更换接口地址时需重新填写对应密钥。校对发言人、结论和待办后可导出 Word、Markdown、字幕等内容。PDF 导出需要本机兼容的 Chromium 浏览器。

## 从源码运行（开发者）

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

## 开发与反馈

- `backend/` 包含 FastAPI、SQLite、媒体处理、语音识别和纪要生成，`backend/static/` 为网页工作台。
- `native/MeetRecorder/` 是 macOS 捕获引擎和菜单栏程序，`native-win/` 是 Windows 捕获引擎和托盘程序。
- 运行 `uv run --locked python -m unittest discover -s tests` 检查隐私默认值和密钥隔离。进入 `native-win` 后执行 `cargo test --locked` 运行 Rust 测试。
- 普通问题请提供系统版本、操作步骤和脱敏后的错误信息。安全问题请按[安全说明](SECURITY.md)私下报告。

MeetNote 是独立项目，与腾讯会议及各模型服务商无隶属或背书关系。项目原创代码使用 [MIT 许可证](LICENSE)。第三方图标、依赖和外部工具见[第三方声明](THIRD_PARTY_NOTICES.md)。
