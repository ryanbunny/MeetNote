# MeetNote

[简体中文](README.md) · **English**

**MeetNote turns meeting recordings into searchable transcripts, timestamped notes, and action items.** Record Tencent Meeting, a window, or your screen on macOS or Windows, or import an existing audio or video file. Click a timestamp in the notes to hear exactly what someone said before you assign a task or share a decision.

[Download for Mac](https://github.com/ryanbunny/MeetNote/releases/latest/download/MeetNote-macOS-arm64.dmg) · [Download for Windows](https://github.com/ryanbunny/MeetNote/releases/latest/download/MeetNote-Windows-x64-Setup.exe) · [Installation](#installation) · [Run from source](#run-from-source)

The Mac build requires Apple silicon and macOS 15 or later. It has not been notarized by Apple. The Windows x64 build is experimental. Both include Python and FFmpeg. You provide the local or cloud services for transcription and notes. The interface is in Simplified Chinese.

![MeetNote dashboard with meeting history, a three-speaker timeline, action items, meeting notes and a synchronized transcript.](docs/screenshots/meeting-review.png)

*Both screenshots show the actual dashboard with fictional meeting data. Selecting 00:54 in the notes moves the player and highlights the matching discussion about offline maps in the transcript.*

## From recording to follow-up

| When | What you can do |
| --- | --- |
| Before a meeting | Select a microphone and run a 15-second sound check. Record your microphone and meeting audio on separate tracks. |
| During a call | Pause and resume recording. Press `M` to flag a decision, task, or question. Rejoin a disconnected Tencent Meeting within the grace period, or merge recordings manually. |
| Checking a quote | Filter the transcript by speaker, replay a passage, correct text, or merge duplicate speakers. Speaker identification depends on audio quality and the transcription provider. |
| Assigning tasks | Generate general notes, a technical review, or a weekly update. You can also supply a custom prompt. Edit task owners and due dates, then check off completed items. |
| Sharing notes | Copy plain or rich text. Export Word, PDF, Markdown, SRT/VTT subtitles, or M4A audio. Save the notes and transcript together in an Obsidian folder. |
| Managing recordings | Tag, pin, or archive meetings. Compress video in the background, or back up your recordings before using the storage-saving option to delete video and keep audio and text. |

## Search across meetings

Can’t remember which meeting covered offline maps? Press `⌘K` on a Mac or `Ctrl+K` on Windows. Here, a search for 离线地图 (offline maps) finds notes from a planning session, a route walk-through, and a task from a launch review. Select a timestamped quote to jump to the recording.

![Search results for offline maps across meetings, with matching transcript passages, notes, and action items highlighted.](docs/screenshots/meeting-search.png)

## Installation

Use the download links above for the desktop apps. GitHub’s **Source code** archives are for developers. [Release notes and checksums](https://github.com/ryanbunny/MeetNote/releases/latest) · [Privacy details in Chinese](PRIVACY.md)

### Opening MeetNote on a Mac for the first time

Version 1.0.0 has an ad hoc signature and has not been notarized by Apple. Open the disk image, drag MeetNote to **Applications**, then double-click it there. Click the waveform icon in the menu bar and choose 工作台 (Dashboard).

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

### Windows 10 or 11, x64 (experimental)

Run the EXE installer, then launch MeetNote. The dashboard opens in your browser. Double-click the system tray icon to reopen it. Version 1.0.0 lacks a publisher signature and has not yet been tested on a Windows machine. Leave system protections enabled if you see a warning.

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

### Building the app versus packaging a release

**The repository builds the desktop programs. It does not yet include an end-to-end installer build script.** The commands above use your current branch. To check out the first public release, run `git switch --detach v1.0.0` after cloning and before installing dependencies.

| Platform | Output from the commands above | Additional packaging steps for v1.0.0 |
| --- | --- | --- |
| macOS | `native/dist/MeetNote.app` uses the repository and its `.venv` during development. | Bundle the backend, web assets, a standalone Python 3.12 environment, FFmpeg, ffprobe, and licenses. Enable standalone mode, sign the app, and create the DMG with `hdiutil`. |
| Windows | `native-win/target/x86_64-pc-windows-gnu/release/MeetNote.exe` runs the tray app and capture engine. | Stage the backend, web assets, embedded Windows Python 3.12 and dependencies, media tools, and licenses. Build the installer with NSIS. |

To rebuild the media tools, extract the [v1.0.0 media source archive](https://github.com/ryanbunny/MeetNote/releases/download/v1.0.0/MeetNote-media-sources.tar) to a path without spaces on an Apple silicon Mac. Set up the toolchain described in `sources/README.txt`. In `sources/`, run `shasum -a 256 -c SHA256SUMS.txt`, then choose `bash build-media.sh mac` or `bash build-media.sh win` for your target platform. This builds only FFmpeg and ffprobe. It does not produce a MeetNote installer.

## Development and feedback

- `backend/` contains the FastAPI service, SQLite storage, media processing, transcription, and notes generation. The dashboard lives in `backend/static/`.
- `native/MeetRecorder/` contains the macOS capture engine and menu bar app. `native-win/` contains the Windows capture engine and tray app.
- Run `uv run --locked python -m unittest discover -s tests` to check privacy defaults and credential isolation. Run `cargo test --locked` from `native-win` for the Rust tests.
- For bugs, include your OS version, steps to reproduce, and sanitized error messages. [Report vulnerabilities privately](https://github.com/ryanbunny/MeetNote/security/advisories/new). Never post real recordings, credentials, or full logs.

MeetNote is independent of Tencent Meeting and the model providers. Original code is available under the [MIT License](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md) for icons, dependencies, and external tools.
