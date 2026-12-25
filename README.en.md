# MeetNote

[简体中文](README.md) · **English**

MeetNote records meetings on macOS and Windows. Capture Tencent Meeting, a window, or your screen, or import a recording you already have. In the browser dashboard, click a transcript timestamp to replay what was said, review action items, and export meeting notes.

The app interface is in Simplified Chinese. This guide includes the Chinese labels you’ll see on screen.

## Download and install

The desktop packages include Python and FFmpeg. Choose your platform below. GitHub’s **Source code** archives are for developers.

| Platform | Latest download | Getting started |
| --- | --- | --- |
| Mac with Apple silicon (M series), macOS 15 or later | [Mac (.dmg)](https://github.com/ryanbunny/MeetNote/releases/latest/download/MeetNote-macOS-arm64.dmg) | Follow the steps below. Click the waveform icon in the menu bar and choose 工作台 (Dashboard). |
| Windows 10 or 11, x64 (experimental) | [Windows (.exe)](https://github.com/ryanbunny/MeetNote/releases/latest/download/MeetNote-Windows-x64-Setup.exe) | Run the installer, then launch MeetNote. The dashboard opens in your browser. Double-click the system tray icon to reopen it. |

[Release notes, test coverage, and SHA-256 checksums](https://github.com/ryanbunny/MeetNote/releases/latest) · [Privacy details in Chinese](PRIVACY.md)

### Opening MeetNote on a Mac for the first time

Version 1.0.0 has an ad hoc signature and has not been notarized by Apple. Open the disk image, drag MeetNote to **Applications**, then double-click it there.

- **If macOS can’t verify the developer or check the app for malware**, proceed only if you trust the source and have verified the download. Open **System Settings → Privacy & Security** and scroll to **Security**. If **Open Anyway** appears, click it and confirm. This exception applies only to this app.
- **If macOS says the app is damaged or will damage your computer, or if the checksum differs**, stop. Don’t force the app to open. Download a fresh copy from the official release page and check it again. If the warning persists, report your macOS version and the exact message. Omit private meeting content.
- **If Open Anyway is unavailable**, leave system protections enabled. On a managed Mac, contact your administrator. See [Apple’s guide to opening apps safely](https://support.apple.com/en-us/102445).

<details>
<summary>How do I verify the Mac download?</summary>

If you saved the disk image in Downloads, run this command in Terminal. Adjust the path if you renamed or moved the file.

```sh
shasum -a 256 ~/Downloads/MeetNote-macOS-arm64.dmg
```

Compare all 64 hexadecimal characters with the DMG entry in `SHA256SUMS.txt` on the [matching release page](https://github.com/ryanbunny/MeetNote/releases). A match confirms the file is identical to the published download. It doesn’t establish Apple notarization.

</details>

**Windows users** should be aware that v1.0.0 lacks a publisher signature and has not yet been tested on a Windows machine. Leave system protections enabled if you see a warning.

## Your first meeting

1. Open **设置** (Settings) in the upper-right corner of the [local dashboard](http://127.0.0.1:18965) after launching MeetNote. Importing a file requires no screen recording or microphone permissions.
2. Under **语音识别** (Speech recognition), select Alibaba Cloud DashScope or an OpenAI-compatible service. Enter your model and credentials, then click **测试 ASR 连接** (Test speech recognition). For automatic notes, configure **大模型与纪要** (Language model and notes), click **测试大模型连接** (Test model connection), then **保存设置** (Save settings).
3. Choose **导入已有音视频** (Import audio or video) and try a short file you have permission to use. To record live, grant the required permissions, check what you’re capturing, and click **开始录制** (Start recording).

**Automatic recording is off by default.** Inform participants and obtain any required consent before recording. The packages include no accounts, API keys, or models. Cloud transcription sends audio to your speech provider. Cloud summarization sends transcripts to your language model provider. Charges may apply. Without a configured speech service, transcription fails and you can retry after setup.

### Using local models

Choose the OpenAI-compatible option for speech recognition. Enter the base URL and model name of a local service that supports `/audio/transcriptions`. For notes, use a local service that supports streaming `/chat/completions`, such as one running at `http://127.0.0.1:11434/v1`.

Check that neither service forwards your data elsewhere. Re-enter the relevant API key when changing an endpoint. Keys are stored in plain text on your computer. Review speaker labels, decisions, and tasks before exporting Word documents, Markdown, or subtitles. PDF export requires a compatible Chromium-based browser.

## Run from source

Install Python 3.11 or later, [uv](https://docs.astral.sh/uv/), [FFmpeg and ffprobe](https://ffmpeg.org/download.html). Make sure the tools are on your PATH. Use an FFmpeg build with libx264, libx265, and libsvtav1.

```sh
git clone https://github.com/ryanbunny/MeetNote.git
cd MeetNote
uv sync --locked
```

### macOS 15 or later

Install Xcode or its command line tools with the macOS 15 SDK and Swift 6. From the repository root, run

```sh
./start.sh --open
```

On first launch, the script builds and signs `native/dist/MeetNote.app` locally, starts the menu bar app, and opens the [dashboard](http://127.0.0.1:18965). Grant screen, system audio, and microphone permissions as needed under **Privacy & Security**. You may need to grant permissions again after rebuilding.

Stop the current instance with `./stop.sh`. After editing Swift code, stop the app and run `./native/build_native.sh` to rebuild. Avoid running multiple instances at once.

### Import files without the desktop app

From the repository root, run

```sh
uv run --locked uvicorn backend.app:app --host 127.0.0.1 --port 18965
```

Open [the dashboard](http://127.0.0.1:18965) and select **导入已有音视频**. A notice about the missing menu bar service is expected. Live recording is unavailable in this mode. Press Ctrl+C to exit.

### Windows x64 (experimental)

The tray app uses Rust, the Windows API, and MinGW-w64. Install Rust, `x86_64-w64-mingw32-gcc`, `x86_64-w64-mingw32-windres`, and winpthreads. Build from `native-win` so Cargo picks up the target configuration.

```sh
cd native-win
rustup target add x86_64-pc-windows-gnu
cargo build --locked --release --target x86_64-pc-windows-gnu
cd ..
```

Keep the repository layout intact. If cross-compiling, copy the executable to the relative path below on Windows. Install Python and FFmpeg for Windows, then run these commands in PowerShell from the repository root.

```powershell
uv sync --locked
uv run --locked .\native-win\target\x86_64-pc-windows-gnu\release\MeetNote.exe
```

## Development and feedback

- `backend/` contains the FastAPI service, SQLite storage, media processing, transcription, and notes generation. The dashboard lives in `backend/static/`.
- `native/MeetRecorder/` contains the macOS capture engine and menu bar app. `native-win/` contains the Windows capture engine and tray app.
- Run `uv run --locked python -m unittest discover -s tests` to check privacy defaults and credential isolation. Run `cargo test --locked` from `native-win` for the Rust tests.
- For bugs, include your OS version, steps to reproduce, and sanitized error messages. [Report vulnerabilities privately](https://github.com/ryanbunny/MeetNote/security/advisories/new). Never post real recordings, credentials, or full logs.

MeetNote is independent of Tencent Meeting and the model providers. Original code is available under the [MIT License](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md) for icons, dependencies, and external tools.
