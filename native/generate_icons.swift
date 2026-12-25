#!/usr/bin/env swift
import Foundation
import CoreGraphics
import ImageIO
import UniformTypeIdentifiers
import SwiftUI

// MARK: - CLI Argument Parsing

struct GeneratorConfig {
    let repoRoot: URL
    let icnsOutput: URL
    let iconsetDir: URL
    let keepIconset: Bool
    let previewOutput: URL?
    let faviconSVGOutput: URL
    let faviconICOOutput: URL
    let skipFavicons: Bool
}

func parseConfig() -> GeneratorConfig {
    let scriptURL = URL(fileURLWithPath: CommandLine.arguments[0]).standardizedFileURL
    let defaultRepoRoot = scriptURL
        .deletingLastPathComponent() // native/
        .deletingLastPathComponent() // repo root

    var repoRoot = defaultRepoRoot
    var icnsOutput: URL?
    var iconsetDir: URL?
    var keepIconset = false
    var previewOutput: URL?
    var faviconSVGOutput: URL?
    var faviconICOOutput: URL?
    var skipFavicons = false

    var i = 1
    let args = CommandLine.arguments
    while i < args.count {
        switch args[i] {
        case "--root":
            i += 1
            if i < args.count { repoRoot = URL(fileURLWithPath: args[i]).standardizedFileURL }
        case "--icns":
            i += 1
            if i < args.count { icnsOutput = URL(fileURLWithPath: args[i]).standardizedFileURL }
        case "--iconset":
            i += 1
            if i < args.count { iconsetDir = URL(fileURLWithPath: args[i]).standardizedFileURL }
        case "--keep-iconset":
            keepIconset = true
        case "--preview":
            i += 1
            if i < args.count { previewOutput = URL(fileURLWithPath: args[i]).standardizedFileURL }
        case "--favicon-svg":
            i += 1
            if i < args.count { faviconSVGOutput = URL(fileURLWithPath: args[i]).standardizedFileURL }
        case "--favicon-ico":
            i += 1
            if i < args.count { faviconICOOutput = URL(fileURLWithPath: args[i]).standardizedFileURL }
        case "--skip-favicons":
            skipFavicons = true
        default:
            break
        }
        i += 1
    }

    let resourcesDir = repoRoot.appendingPathComponent("native/MeetRecorder/Resources")
    let staticDir = repoRoot.appendingPathComponent("backend/static")

    return GeneratorConfig(
        repoRoot: repoRoot,
        icnsOutput: icnsOutput ?? resourcesDir.appendingPathComponent("AppIcon.icns"),
        iconsetDir: iconsetDir ?? resourcesDir.appendingPathComponent("AppIcon.iconset"),
        keepIconset: keepIconset,
        previewOutput: previewOutput,
        faviconSVGOutput: faviconSVGOutput ?? staticDir.appendingPathComponent("favicon.svg"),
        faviconICOOutput: faviconICOOutput ?? staticDir.appendingPathComponent("favicon.ico"),
        skipFavicons: skipFavicons
    )
}

// MARK: - Color & Geometry Helpers

let sRGB = CGColorSpace(name: CGColorSpace.sRGB)!

func rgba(_ hex: UInt32, alpha: CGFloat = 1.0) -> CGColor {
    let r = CGFloat((hex >> 16) & 0xFF) / 255.0
    let g = CGFloat((hex >> 8) & 0xFF) / 255.0
    let b = CGFloat(hex & 0xFF) / 255.0
    return CGColor(colorSpace: sRGB, components: [r, g, b, alpha])!
}

func white(_ alpha: CGFloat) -> CGColor {
    CGColor(colorSpace: sRGB, components: [1.0, 1.0, 1.0, alpha])!
}

func makeContinuousSquirclePath(rect: CGRect, cornerRadius: CGFloat) -> CGPath {
    // Authentic Apple macOS Sequoia continuous-curvature squircle via SwiftUI RoundedRectangle
    RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
        .path(in: rect)
        .cgPath
}

func makeBitmapContext(width: Int, height: Int) -> CGContext {
    let ctx = CGContext(
        data: nil,
        width: width,
        height: height,
        bitsPerComponent: 8,
        bytesPerRow: width * 4,
        space: sRGB,
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    )!
    ctx.setAllowsAntialiasing(true)
    ctx.setShouldAntialias(true)
    ctx.interpolationQuality = .high
    return ctx
}

// MARK: - Master Icon Renderer (1024 logical units, supersampled at 2048px)

/// Renders the MeetNote flagship icon onto a square CGImage.
/// - Parameters:
///   - pixelSize: output raster size (e.g. 2048 for 2x supersampled master)
///   - fullBleed: `false` uses the official macOS Sequoia 824/1024 squircle grid with soft drop shadow;
///                `true` fills 94% of the square for crisp small browser favicons.
func renderMasterIcon(pixelSize: Int, fullBleed: Bool) -> CGImage {
    let ctx = makeBitmapContext(width: pixelSize, height: pixelSize)
    let scale = CGFloat(pixelSize) / 1024.0
    ctx.scaleBy(x: scale, y: scale)

    // Logical geometry in 1024x1024 coordinate space (y=0 bottom, y=1024 top)
    let bodySize: CGFloat = fullBleed ? 964.0 : 824.0
    let bodyOrigin: CGFloat = (1024.0 - bodySize) / 2.0
    let bodyRect = CGRect(x: bodyOrigin, y: bodyOrigin, width: bodySize, height: bodySize)
    let cornerRadius: CGFloat = bodySize * 0.225 // macOS Sequoia continuous squircle ratio (185.4 / 824)
    let squircle = makeContinuousSquirclePath(rect: bodyRect, cornerRadius: cornerRadius)

    // 1. Soft realistic bottom drop shadow (macOS AppIcon grid only)
    if !fullBleed {
        // Ambient lift shadow
        ctx.saveGState()
        ctx.setShadow(offset: CGSize(width: 0, height: -18 * scale), blur: 34 * scale, color: rgba(0x03081C, alpha: 0.34))
        ctx.addPath(squircle)
        ctx.setFillColor(rgba(0x0B1633, alpha: 1.0))
        ctx.fillPath()
        ctx.restoreGState()

        // Tighter contact shadow for tactile grounding
        ctx.saveGState()
        ctx.setShadow(offset: CGSize(width: 0, height: -6 * scale), blur: 12 * scale, color: rgba(0x03081C, alpha: 0.24))
        ctx.addPath(squircle)
        ctx.setFillColor(rgba(0x0B1633, alpha: 1.0))
        ctx.fillPath()
        ctx.restoreGState()
    }

    // 2. Clipped Glass Squircle Body
    ctx.saveGState()
    ctx.addPath(squircle)
    ctx.clip()

    // 2a. Deep Sapphire -> Royal Sapphire -> Cobalt Blue linear gradient
    let baseGrad = CGGradient(
        colorsSpace: sRGB,
        colors: [
            rgba(0x0B1633, alpha: 1.0),
            rgba(0x173B8F, alpha: 1.0),
            rgba(0x2563EB, alpha: 1.0),
        ] as CFArray,
        locations: [0.0, 0.48, 1.0]
    )!
    ctx.drawLinearGradient(
        baseGrad,
        start: CGPoint(x: bodyRect.minX + bodySize * 0.14, y: bodyRect.minY),
        end: CGPoint(x: bodyRect.maxX - bodySize * 0.10, y: bodyRect.maxY),
        options: [.drawsBeforeStartLocation, .drawsAfterEndLocation]
    )

    // 2b. Subtle luminous upper-left cobalt glass glow
    let topLeftGlow = CGGradient(
        colorsSpace: sRGB,
        colors: [
            rgba(0x60A5FA, alpha: 0.26),
            rgba(0x3B82F6, alpha: 0.08),
            rgba(0x3B82F6, alpha: 0.0),
        ] as CFArray,
        locations: [0.0, 0.50, 1.0]
    )!
    ctx.drawRadialGradient(
        topLeftGlow,
        startCenter: CGPoint(x: bodyRect.minX + bodySize * 0.26, y: bodyRect.maxY - bodySize * 0.10),
        startRadius: 0,
        endCenter: CGPoint(x: bodyRect.minX + bodySize * 0.26, y: bodyRect.maxY - bodySize * 0.10),
        endRadius: bodySize * 0.72,
        options: []
    )

    // 2c. Subtle top glass specular dome sheen (Apple flagship glass feel)
    let topDome = CGGradient(
        colorsSpace: sRGB,
        colors: [
            white(0.16),
            white(0.04),
            white(0.0),
        ] as CFArray,
        locations: [0.0, 0.55, 1.0]
    )!
    ctx.drawRadialGradient(
        topDome,
        startCenter: CGPoint(x: 512, y: bodyRect.maxY + bodySize * 0.14),
        startRadius: 0,
        endCenter: CGPoint(x: 512, y: bodyRect.maxY + bodySize * 0.14),
        endRadius: bodySize * 0.74,
        options: []
    )

    // 2d. Subtle deep bottom-right vignette for dimensional depth
    let bottomShadow = CGGradient(
        colorsSpace: sRGB,
        colors: [
            rgba(0x040B1F, alpha: 0.30),
            rgba(0x040B1F, alpha: 0.0),
        ] as CFArray,
        locations: [0.0, 1.0]
    )!
    ctx.drawRadialGradient(
        bottomShadow,
        startCenter: CGPoint(x: bodyRect.maxX - bodySize * 0.12, y: bodyRect.minY + bodySize * 0.04),
        startRadius: 0,
        endCenter: CGPoint(x: bodyRect.maxX - bodySize * 0.12, y: bodyRect.minY + bodySize * 0.04),
        endRadius: bodySize * 0.62,
        options: []
    )

    // 2e. Subtle bottom edge cobalt bounce reflection
    let bottomBounce = CGGradient(
        colorsSpace: sRGB,
        colors: [
            rgba(0x60A5FA, alpha: 0.16),
            rgba(0x60A5FA, alpha: 0.0),
        ] as CFArray,
        locations: [0.0, 1.0]
    )!
    ctx.drawRadialGradient(
        bottomBounce,
        startCenter: CGPoint(x: 512, y: bodyRect.minY - bodySize * 0.05),
        startRadius: 0,
        endCenter: CGPoint(x: 512, y: bodyRect.minY - bodySize * 0.05),
        endRadius: bodySize * 0.48,
        options: []
    )

    // 3. Center Pure White 5-Bar M-Waveform (rounded capsules)
    // Scale proportionally to bodySize so both AppIcon (824) and Favicon (964) keep identical proportions
    let unit = bodySize / 824.0
    let barWidth: CGFloat = (fullBleed ? 74.0 : 66.0) * unit
    let barPitch: CGFloat = (fullBleed ? 110.0 : 104.0) * unit
    let barHeights: [CGFloat] = [248.0, 442.0, 218.0, 442.0, 248.0].map { $0 * unit }
    let waveCenterX: CGFloat = 512.0
    let waveCenterY: CGFloat = 504.0

    // Combined waveform path for clean shadow + gradient fill
    let wavePath = CGMutablePath()
    for (idx, h) in barHeights.enumerated() {
        let cx = waveCenterX + CGFloat(idx - 2) * barPitch
        let rect = CGRect(
            x: cx - barWidth / 2.0,
            y: waveCenterY - h / 2.0,
            width: barWidth,
            height: h
        )
        let pill = CGPath(roundedRect: rect, cornerWidth: barWidth / 2.0, cornerHeight: barWidth / 2.0, transform: nil)
        wavePath.addPath(pill)
    }

    // Soft elevated drop shadow beneath the 5 white bars
    ctx.saveGState()
    ctx.setShadow(
        offset: CGSize(width: 0, height: -10.0 * unit * scale),
        blur: 22.0 * unit * scale,
        color: rgba(0x040C2A, alpha: 0.36)
    )
    ctx.addPath(wavePath)
    ctx.setFillColor(white(1.0))
    ctx.fillPath()
    ctx.restoreGState()

    // Crisp luminous white-to-ice vertical gradient on the 5 bars
    ctx.saveGState()
    ctx.addPath(wavePath)
    ctx.clip()
    let barGrad = CGGradient(
        colorsSpace: sRGB,
        colors: [
            rgba(0xFFFFFF, alpha: 1.0),
            rgba(0xF8FBFF, alpha: 1.0),
            rgba(0xE6F0FF, alpha: 1.0),
        ] as CFArray,
        locations: [0.0, 0.65, 1.0]
    )!
    ctx.drawLinearGradient(
        barGrad,
        start: CGPoint(x: 512, y: waveCenterY + 230 * unit),
        end: CGPoint(x: 512, y: waveCenterY - 230 * unit),
        options: [.drawsBeforeStartLocation, .drawsAfterEndLocation]
    )
    ctx.restoreGState()

    // 4. Top-Right Glowing Coral Red Recording Dot (#FF453A)
    let dotCenter = CGPoint(
        x: bodyRect.maxX - 138.0 * unit,
        y: bodyRect.maxY - 138.0 * unit
    )
    let dotRadius: CGFloat = (fullBleed ? 50.0 : 42.0) * unit

    // 4a. Soft coral outer glow
    let dotGlow = CGGradient(
        colorsSpace: sRGB,
        colors: [
            rgba(0xFF453A, alpha: 0.72),
            rgba(0xFF453A, alpha: 0.32),
            rgba(0xFF453A, alpha: 0.09),
            rgba(0xFF453A, alpha: 0.0),
        ] as CFArray,
        locations: [0.0, 0.42, 0.74, 1.0]
    )!
    ctx.drawRadialGradient(
        dotGlow,
        startCenter: dotCenter,
        startRadius: dotRadius * 0.70,
        endCenter: dotCenter,
        endRadius: dotRadius * 3.10,
        options: []
    )

    // 4b. Subtle grounding shadow + luminous coral gradient
    let dotRect = CGRect(
        x: dotCenter.x - dotRadius,
        y: dotCenter.y - dotRadius,
        width: dotRadius * 2.0,
        height: dotRadius * 2.0
    )
    let dotPath = CGPath(ellipseIn: dotRect, transform: nil)

    ctx.saveGState()
    ctx.setShadow(
        offset: CGSize(width: 0, height: -2.5 * unit * scale),
        blur: 8.0 * unit * scale,
        color: rgba(0x3D0707, alpha: 0.20)
    )
    ctx.addPath(dotPath)
    ctx.setFillColor(rgba(0xFF453A, alpha: 1.0))
    ctx.fillPath()
    ctx.restoreGState()

    ctx.saveGState()
    ctx.addPath(dotPath)
    ctx.clip()
    let dotFill = CGGradient(
        colorsSpace: sRGB,
        colors: [
            rgba(0xFF817A, alpha: 1.0),
            rgba(0xFF453A, alpha: 1.0),
            rgba(0xE02D24, alpha: 1.0),
        ] as CFArray,
        locations: [0.0, 0.56, 1.0]
    )!
    ctx.drawRadialGradient(
        dotFill,
        startCenter: CGPoint(x: dotCenter.x - dotRadius * 0.26, y: dotCenter.y + dotRadius * 0.28),
        startRadius: 0,
        endCenter: dotCenter,
        endRadius: dotRadius * 1.15,
        options: [.drawsAfterEndLocation]
    )
    ctx.restoreGState()

    // Crisp subtle glass rim on recording dot
    ctx.saveGState()
    ctx.addPath(dotPath)
    ctx.setStrokeColor(white(0.32))
    ctx.setLineWidth(1.6 * unit)
    ctx.strokePath()
    ctx.restoreGState()

    // 5. Top-Weighted 1px Semi-Transparent Glass Highlight Border inside squircle
    let borderStrokeWidth: CGFloat = (fullBleed ? 4.0 : 3.0) * unit
    let insetRect = bodyRect.insetBy(dx: borderStrokeWidth / 2.0, dy: borderStrokeWidth / 2.0)
    let insetRadius = max(0, cornerRadius - borderStrokeWidth / 2.0)
    let innerBorderPath = makeContinuousSquirclePath(rect: insetRect, cornerRadius: insetRadius)

    ctx.saveGState()
    ctx.addPath(innerBorderPath)
    ctx.setLineWidth(borderStrokeWidth)
    ctx.replacePathWithStrokedPath()
    ctx.clip()

    let rimGrad = CGGradient(
        colorsSpace: sRGB,
        colors: [
            white(0.56),
            white(0.22),
            white(0.08),
            rgba(0x93C5FD, alpha: 0.16),
        ] as CFArray,
        locations: [0.0, 0.22, 0.65, 1.0]
    )!
    ctx.drawLinearGradient(
        rimGrad,
        start: CGPoint(x: 512, y: bodyRect.maxY),
        end: CGPoint(x: 512, y: bodyRect.minY),
        options: []
    )
    ctx.restoreGState()

    ctx.restoreGState() // End squircle clip

    return ctx.makeImage()!
}

// MARK: - Downsampling & File Encoders

func resizeImage(_ source: CGImage, to size: Int) -> CGImage {
    let ctx = makeBitmapContext(width: size, height: size)
    ctx.draw(source, in: CGRect(x: 0, y: 0, width: size, height: size))
    return ctx.makeImage()!
}

func encodePNG(_ image: CGImage) throws -> Data {
    let data = NSMutableData()
    guard let dest = CGImageDestinationCreateWithData(data, UTType.png.identifier as CFString, 1, nil) else {
        throw NSError(domain: "MeetNoteIconGen", code: 1, userInfo: [NSLocalizedDescriptionKey: "Failed to create PNG destination"])
    }
    CGImageDestinationAddImage(dest, image, nil)
    guard CGImageDestinationFinalize(dest) else {
        throw NSError(domain: "MeetNoteIconGen", code: 2, userInfo: [NSLocalizedDescriptionKey: "Failed to finalize PNG"])
    }
    return data as Data
}

func writePNG(_ image: CGImage, to url: URL) throws {
    let png = try encodePNG(image)
    try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
    try png.write(to: url, options: .atomic)
}

func writeICO(master: CGImage, sizes: [Int], to url: URL) throws {
    var entries: [(size: Int, data: Data)] = []
    for sz in sizes {
        let resized = resizeImage(master, to: sz)
        let png = try encodePNG(resized)
        entries.append((sz, png))
    }

    var ico = Data()
    func appendU16(_ v: UInt16) {
        var le = v.littleEndian
        withUnsafeBytes(of: &le) { ico.append(contentsOf: $0) }
    }
    func appendU32(_ v: UInt32) {
        var le = v.littleEndian
        withUnsafeBytes(of: &le) { ico.append(contentsOf: $0) }
    }

    // ICONDIR header (6 bytes)
    appendU16(0) // reserved
    appendU16(1) // type = ICO
    appendU16(UInt16(entries.count))

    // Directory entries (16 bytes each)
    var offset = UInt32(6 + entries.count * 16)
    for entry in entries {
        let dim = entry.size >= 256 ? UInt8(0) : UInt8(entry.size)
        ico.append(dim) // width
        ico.append(dim) // height
        ico.append(0)   // colorCount
        ico.append(0)   // reserved
        appendU16(1)    // planes
        appendU16(32)   // bitCount
        appendU32(UInt32(entry.data.count))
        appendU32(offset)
        offset += UInt32(entry.data.count)
    }

    // PNG payloads
    for entry in entries {
        ico.append(entry.data)
    }

    try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
    try ico.write(to: url, options: .atomic)
}

func buildFaviconSVG() -> String {
    return """
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
      <defs>
        <linearGradient id="bg" x1="16%" y1="100%" x2="88%" y2="0%">
          <stop offset="0%" stop-color="#0B1633"/>
          <stop offset="48%" stop-color="#173B8F"/>
          <stop offset="100%" stop-color="#2563EB"/>
        </linearGradient>
        <radialGradient id="glass" cx="28%" cy="12%" r="72%">
          <stop offset="0%" stop-color="#60A5FA" stop-opacity="0.28"/>
          <stop offset="55%" stop-color="#3B82F6" stop-opacity="0.06"/>
          <stop offset="100%" stop-color="#3B82F6" stop-opacity="0"/>
        </radialGradient>
        <linearGradient id="rim" x1="50%" y1="0%" x2="50%" y2="100%">
          <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.52"/>
          <stop offset="28%" stop-color="#FFFFFF" stop-opacity="0.18"/>
          <stop offset="70%" stop-color="#FFFFFF" stop-opacity="0.06"/>
          <stop offset="100%" stop-color="#93C5FD" stop-opacity="0.16"/>
        </linearGradient>
        <linearGradient id="bar" x1="50%" y1="0%" x2="50%" y2="100%">
          <stop offset="0%" stop-color="#FFFFFF"/>
          <stop offset="70%" stop-color="#F6FAFF"/>
          <stop offset="100%" stop-color="#E4EFFF"/>
        </linearGradient>
        <radialGradient id="dotGlow" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stop-color="#FF453A" stop-opacity="0.7"/>
          <stop offset="45%" stop-color="#FF453A" stop-opacity="0.25"/>
          <stop offset="100%" stop-color="#FF453A" stop-opacity="0"/>
        </radialGradient>
        <radialGradient id="dotCore" cx="35%" cy="32%" r="68%">
          <stop offset="0%" stop-color="#FF7B73"/>
          <stop offset="55%" stop-color="#FF453A"/>
          <stop offset="100%" stop-color="#DC2626"/>
        </radialGradient>
      </defs>
      <!-- Squircle Base Plate -->
      <rect x="2" y="2" width="60" height="60" rx="14" ry="14" fill="url(#bg)"/>
      <rect x="2" y="2" width="60" height="60" rx="14" ry="14" fill="url(#glass)"/>
      <rect x="2.6" y="2.6" width="58.8" height="58.8" rx="13.4" ry="13.4" fill="none" stroke="url(#rim)" stroke-width="1.2"/>
      <!-- 5-Bar Pure White M-Waveform -->
      <g fill="url(#bar)">
        <rect x="13.7" y="24.2" width="4.6" height="16.6" rx="2.3"/>
        <rect x="21.7" y="17.2" width="4.6" height="30.6" rx="2.3"/>
        <rect x="29.7" y="25.2" width="4.6" height="14.6" rx="2.3"/>
        <rect x="37.7" y="17.2" width="4.6" height="30.6" rx="2.3"/>
        <rect x="45.7" y="24.2" width="4.6" height="16.6" rx="2.3"/>
      </g>
      <!-- Coral Red Recording Dot with Soft Outer Glow -->
      <circle cx="51.2" cy="12.8" r="9.0" fill="url(#dotGlow)"/>
      <circle cx="51.2" cy="12.8" r="3.4" fill="url(#dotCore)"/>
    </svg>
    """
}

func runIconutil(iconsetDir: URL, icnsOutput: URL) throws {
    try FileManager.default.createDirectory(at: icnsOutput.deletingLastPathComponent(), withIntermediateDirectories: true)
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/iconutil")
    proc.arguments = ["-c", "icns", iconsetDir.path, "-o", icnsOutput.path]
    let errPipe = Pipe()
    proc.standardError = errPipe
    try proc.run()
    proc.waitUntilExit()
    if proc.terminationStatus != 0 {
        let errText = String(data: errPipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
        throw NSError(
            domain: "MeetNoteIconGen",
            code: Int(proc.terminationStatus),
            userInfo: [NSLocalizedDescriptionKey: "iconutil failed (\(proc.terminationStatus)): \(errText)"]
        )
    }
}

// MARK: - Main

do {
    let cfg = parseConfig()
    let fm = FileManager.default

    // 1. Render 2x supersampled master for macOS AppIcon (2048px)
    let appMaster = renderMasterIcon(pixelSize: 2048, fullBleed: false)

    // 2. Export all 10 standard macOS .iconset sizes
    if fm.fileExists(atPath: cfg.iconsetDir.path) {
        try fm.removeItem(at: cfg.iconsetDir)
    }
    try fm.createDirectory(at: cfg.iconsetDir, withIntermediateDirectories: true)

    let iconsetSpecs: [(String, Int)] = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
        ("icon_512x512@2x.png", 1024),
    ]

    for (filename, px) in iconsetSpecs {
        let resized = resizeImage(appMaster, to: px)
        try writePNG(resized, to: cfg.iconsetDir.appendingPathComponent(filename))
    }

    // 3. Generate AppIcon.icns via iconutil
    try runIconutil(iconsetDir: cfg.iconsetDir, icnsOutput: cfg.icnsOutput)

    // 4. Optional 512x512 visual preview PNG
    if let previewURL = cfg.previewOutput {
        let preview512 = resizeImage(appMaster, to: 512)
        try writePNG(preview512, to: previewURL)
        print("   - Preview:     \(previewURL.path)")
    }

    // Clean up temporary .iconset folder unless --keep-iconset requested
    if !cfg.keepIconset {
        try? fm.removeItem(at: cfg.iconsetDir)
    }

    print("✅ Generated MeetNote icons:")
    print("   - AppIcon:     \(cfg.icnsOutput.path)")

    if !cfg.skipFavicons {
        // 5. Generate matching full-bleed favicon.svg & favicon.ico (16/32/48px)
        let faviconMaster = renderMasterIcon(pixelSize: 1024, fullBleed: true)
        try writeICO(master: faviconMaster, sizes: [16, 32, 48], to: cfg.faviconICOOutput)

        try fm.createDirectory(at: cfg.faviconSVGOutput.deletingLastPathComponent(), withIntermediateDirectories: true)
        try buildFaviconSVG().write(to: cfg.faviconSVGOutput, atomically: true, encoding: .utf8)

        print("   - Favicon SVG: \(cfg.faviconSVGOutput.path)")
        print("   - Favicon ICO: \(cfg.faviconICOOutput.path)")
    }
} catch {
    fputs("❌ Icon generation failed: \(error.localizedDescription)\n", stderr)
    exit(1)
}
