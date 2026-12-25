# 第三方声明

本仓库发布 MeetNote 源码和项目图标。第三方组件保留各自的许可证。下文区分仓库源码和 GitHub Releases 发布的二进制包。

| 组件 | 许可和来源 |
| --- | --- |
| Python 直接依赖 | [FastAPI](https://github.com/fastapi/fastapi) 和 [Pydantic](https://github.com/pydantic/pydantic) 使用 MIT，[Uvicorn](https://github.com/encode/uvicorn) 和 [HTTPX](https://github.com/encode/httpx) 使用 BSD-3-Clause，[python-multipart](https://github.com/Kludex/python-multipart) 使用 Apache-2.0。版本及传递依赖见 [uv.lock](uv.lock)。 |
| Windows 直接依赖 | [Serde](https://github.com/serde-rs/serde)、[serde_json](https://github.com/serde-rs/json)、[windows 和 windows-core](https://github.com/microsoft/windows-rs) 提供 MIT 或 Apache-2.0 许可。依赖明细见 [Cargo.lock](native-win/Cargo.lock)。 |
| macOS | 使用操作系统提供的 Apple 框架，仓库不附带 Apple SDK。 |
| 媒体与 PDF | 源码版调用用户安装的 FFmpeg 和 ffprobe。桌面安装包自带这两个程序。PDF 导出使用用户的浏览器，发布包不含浏览器或模型权重。 |

## 桌面安装包

MeetNote 原创代码使用 MIT 许可。安装包内还包含以下独立组件，其各自许可不因打包而改变。Mac 版的声明在应用包 `Contents/Resources/licenses/` 内，Windows 版的声明在安装目录 `licenses/` 内。

- 内置 CPython 3.12（macOS 使用可移植运行时，Windows 使用嵌入式运行时）。为桌面分发精简了开发和测试文件，并加入后端依赖。Python 许可及依赖声明保留在 `runtime/python` 下及各包的 `.dist-info` 目录中。
- MeetNote 通过独立进程调用 FFmpeg 8.1.2 和 ffprobe。本次构建启用了 GPL 和 version3 选项，包含 x264、x265 及 SVT-AV1，媒体工具按 GPL-3.0-or-later 分发。精简了编解码器集并关闭网络协议。对应完整源文件和构建脚本随 [v1.0.0 Release](https://github.com/ryanbunny/MeetNote/releases/tag/v1.0.0) 一同提供，文件为 `MeetNote-media-sources.tar`。
- Windows 版另含 Rust 标准库、相关 crates、MinGW-w64 运行库和 NSIS 安装程序的适用许可声明。

如另行制作安装包，请按实际打包版本逐项核查运行时、依赖、编解码器、字体及其他资源的许可、署名和源码提供义务。FFmpeg 的许可取决于其构建选项，详见 [FFmpeg 官方许可说明](https://ffmpeg.org/legal.html)。

## 网页图标

为覆盖 [icons.js](backend/static/js/icons.js) 中与 Lucide 和 Feather 相同或改编的图形，以下保留 [Lucide 上游许可及 Feather 声明](https://github.com/lucide-icons/lucide/blob/main/LICENSE)。

ISC License

Copyright (c) 2026 Lucide Icons and Contributors

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

---

The following Lucide icons are derived from the Feather project:

airplay, alert-circle, alert-octagon, alert-triangle, aperture, arrow-down-circle, arrow-down-left, arrow-down-right, arrow-down, arrow-left-circle, arrow-left, arrow-right-circle, arrow-right, arrow-up-circle, arrow-up-left, arrow-up-right, arrow-up, at-sign, calendar, cast, check, chevron-down, chevron-left, chevron-right, chevron-up, chevrons-down, chevrons-left, chevrons-right, chevrons-up, circle, clipboard, clock, code, columns, command, compass, corner-down-left, corner-down-right, corner-left-down, corner-left-up, corner-right-down, corner-right-up, corner-up-left, corner-up-right, crosshair, database, divide-circle, divide-square, dollar-sign, download, external-link, feather, frown, hash, headphones, help-circle, info, italic, key, layout, life-buoy, link-2, link, loader, lock, log-in, log-out, maximize, meh, minimize, minimize-2, minus-circle, minus-square, minus, monitor, moon, more-horizontal, more-vertical, move, music, navigation-2, navigation, octagon, pause-circle, percent, plus-circle, plus-square, plus, power, radio, rss, search, server, share, shopping-bag, sidebar, smartphone, smile, square, table-2, tablet, target, terminal, trash-2, trash, triangle, tv, type, upload, x-circle, x-octagon, x-square, x, zoom-in, zoom-out

The MIT License (MIT) (for the icons listed above)

Copyright (c) 2013-present Cole Bemis

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
