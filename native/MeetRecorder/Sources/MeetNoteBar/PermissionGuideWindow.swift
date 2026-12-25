import Foundation
import AppKit
import SwiftUI
import MeetCaptureCore

// MARK: - Observable State for Floating Permission Guide

private let permissionGuidePanelWidth: CGFloat = 392

enum PermissionGuideNoticeTone: Equatable {
    case success
    case info
    case warning
}

struct PermissionGuideNotice: Equatable {
    let message: String
    let tone: PermissionGuideNoticeTone
}

@MainActor
final class PermissionGuideState: ObservableObject {
    @Published var screenRecordingOK: Bool
    @Published var micAuthStatus: String
    @Published var isVisible: Bool = false
    @Published var isDraggingAppIcon: Bool = false
    @Published var didDropAppIcon: Bool = false
    @Published var isRequestingMic: Bool = false
    @Published var isResettingScreenTCC: Bool = false
    @Published var notice: PermissionGuideNotice? = nil

    let appBundleURL: URL
    let initialScreenRecordingOK: Bool

    var allPermissionsReady: Bool {
        screenRecordingOK && micAuthStatus == "authorized"
    }

    var screenRecordingJustGranted: Bool {
        !initialScreenRecordingOK && screenRecordingOK
    }

    init(initialStatus: PermissionStatus, appBundleURL: URL) {
        self.screenRecordingOK = initialStatus.screenRecording
        self.micAuthStatus = initialStatus.microphone
        self.initialScreenRecordingOK = initialStatus.screenRecording
        self.appBundleURL = appBundleURL
    }
}

// MARK: - Floating NSPanel Controller (Zero Idle CPU When Closed)

@MainActor
final class PermissionGuideWindowController: NSObject, NSWindowDelegate {
    private static let panelWidth: CGFloat = permissionGuidePanelWidth
    private static let rightScreenMargin: CGFloat = 36
    private static let defaultBundleIdentifier = "com.meetnote.menubar"

    private struct TCCResetResult: Sendable {
        let succeeded: Bool
        let errorDetail: String?
    }

    private var panel: NSPanel?
    private var state: PermissionGuideState?
    private var pollTimer: Timer?

    private let onPermissionsChanged: (PermissionStatus) -> Void
    private let onRestartApp: () -> Void

    var isVisible: Bool {
        panel?.isVisible ?? false
    }

    init(
        onPermissionsChanged: @escaping (PermissionStatus) -> Void,
        onRestartApp: @escaping () -> Void
    ) {
        self.onPermissionsChanged = onPermissionsChanged
        self.onRestartApp = onRestartApp
        super.init()
    }

    func show() {
        if let existing = panel {
            refreshPermissionsNow()
            state?.isVisible = true
            startPollingIfNeeded()
            existing.orderFrontRegardless()
            return
        }

        let currentStatus = Permissions.currentStatus()
        let bundleURL = Bundle.main.bundleURL.standardizedFileURL
        let guideState = PermissionGuideState(initialStatus: currentStatus, appBundleURL: bundleURL)
        guideState.isVisible = true
        self.state = guideState
        onPermissionsChanged(currentStatus)

        let rootView = PermissionGuideView(
            state: guideState,
            onOpenScreenSettings: { [weak self] in
                self?.ensureScreenRecordingSettingsVisible()
            },
            onRevealAppInFinder: {
                NSWorkspace.shared.activateFileViewerSelecting([bundleURL])
            },
            onResetScreenRecordingTCC: { [weak self, weak guideState] in
                guard let self = self, let guideState = guideState, !guideState.isResettingScreenTCC else {
                    return
                }
                self.resetScreenRecordingTCCEntry(for: guideState)
            },
            onRequestMicrophone: { [weak self, weak guideState] in
                guard let guideState = guideState else { return }
                guideState.isRequestingMic = true
                NSApplication.shared.activate(ignoringOtherApps: true)
                Task { @MainActor in
                    let granted = await Permissions.requestMicrophone()
                    guideState.isRequestingMic = false
                    self?.refreshPermissionsNow()
                    if !granted {
                        let updated = Permissions.currentStatus()
                        if updated.microphone != "authorized" {
                            Permissions.openMicrophoneSettings()
                        }
                    }
                }
            },
            onOpenMicSettings: {
                Permissions.openMicrophoneSettings()
            },
            onRefreshStatus: { [weak self] in
                self?.refreshPermissionsNow(userTriggered: true)
            },
            onRestartApp: { [weak self] in
                self?.onRestartApp()
            },
            onClose: { [weak self] in
                self?.close()
            }
        )

        let hostingController = NSHostingController(rootView: rootView)
        hostingController.sizingOptions = [.preferredContentSize]
        hostingController.safeAreaRegions = []

        let newPanel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: Self.panelWidth, height: 560),
            styleMask: [.titled, .closable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        newPanel.level = .floating
        newPanel.isFloatingPanel = true
        newPanel.hidesOnDeactivate = false
        newPanel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        newPanel.titleVisibility = .hidden
        newPanel.titlebarAppearsTransparent = true
        newPanel.isMovableByWindowBackground = true
        newPanel.isReleasedWhenClosed = false
        newPanel.hasShadow = true
        newPanel.isOpaque = false
        newPanel.backgroundColor = .clear
        newPanel.standardWindowButton(.miniaturizeButton)?.isHidden = true
        newPanel.standardWindowButton(.zoomButton)?.isHidden = true
        newPanel.contentViewController = hostingController
        newPanel.delegate = self

        // Measure intrinsic SwiftUI height so the panel lands cleanly right-centered on the active display
        hostingController.view.layoutSubtreeIfNeeded()
        let fittedHeight = max(360, ceil(hostingController.view.fittingSize.height))
        positionPanelOnRightEdge(newPanel, width: Self.panelWidth, height: fittedHeight)

        self.panel = newPanel
        startPollingIfNeeded()
        newPanel.orderFrontRegardless()
    }

    func close() {
        stopPolling()
        state?.isVisible = false
        if let existing = panel {
            existing.close()
        }
    }

    func windowWillClose(_ notification: Notification) {
        stopPolling()
        state?.isVisible = false
        let closingPanel = panel
        panel = nil
        state = nil
        closingPanel?.delegate = nil
        // Release SwiftUI hosting tree on the next runloop turn after AppKit finishes closing
        DispatchQueue.main.async {
            closingPanel?.contentViewController = nil
        }
    }

    private func startPollingIfNeeded() {
        guard pollTimer == nil else { return }
        let timer = Timer(timeInterval: 1.0, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.refreshPermissionsNow()
            }
        }
        timer.tolerance = 0.15
        RunLoop.main.add(timer, forMode: .common)
        pollTimer = timer
    }

    private func stopPolling() {
        pollTimer?.invalidate()
        pollTimer = nil
    }

    private func refreshPermissionsNow(userTriggered: Bool = false) {
        let status = Permissions.currentStatus()
        if let st = state {
            let previousScreenOK = st.screenRecordingOK
            let changed = (st.screenRecordingOK != status.screenRecording || st.micAuthStatus != status.microphone)
            if changed {
                withAnimation(.easeOut(duration: 0.2)) {
                    st.screenRecordingOK = status.screenRecording
                    st.micAuthStatus = status.microphone
                }
            }
            if status.screenRecording && status.microphone == "authorized" {
                st.notice = nil
            } else if !previousScreenOK && status.screenRecording {
                st.notice = nil
            } else if userTriggered {
                if !status.screenRecording {
                    st.notice = PermissionGuideNotice(
                        message: "状态已刷新，录屏权限仍显示待开启：若刚勾选开关请点击右下角重启；若开关已是蓝色请先点击上方「重置旧录屏条目」。",
                        tone: .info
                    )
                } else {
                    st.notice = PermissionGuideNotice(
                        message: "录屏权限已开启，请继续完成第 2 步麦克风授权。",
                        tone: .info
                    )
                }
            }
        }
        onPermissionsChanged(status)
    }

    private func resetScreenRecordingTCCEntry(for guideState: PermissionGuideState) {
        guideState.isResettingScreenTCC = true
        guideState.didDropAppIcon = false
        guideState.notice = nil

        let bundleID: String
        if let id = Bundle.main.bundleIdentifier, !id.isEmpty {
            bundleID = id
        } else {
            bundleID = Self.defaultBundleIdentifier
        }

        Task { @MainActor [weak self, weak guideState] in
            let result = await Task.detached(priority: .userInitiated) {
                Self.runTCCScreenCaptureReset(bundleID: bundleID)
            }.value

            guard let self = self, let guideState = guideState else { return }
            guideState.isResettingScreenTCC = false
            self.refreshPermissionsNow()

            if result.succeeded {
                if !guideState.screenRecordingOK {
                    guideState.notice = PermissionGuideNotice(
                        message: "已清除旧录屏条目，请将上方 MeetNote 图标重新拖入左侧系统设置列表并点击重启",
                        tone: .success
                    )
                }
            } else {
                let detail = result.errorDetail ?? "系统限制"
                guideState.notice = PermissionGuideNotice(
                    message: "未能自动重置旧条目（\(detail)），请在左侧系统设置中选中 MeetNote 后点击左下角「-」号手动删除，再重新拖入并重启。",
                    tone: .warning
                )
            }

            self.ensureScreenRecordingSettingsVisible()
        }
    }

    private func ensureScreenRecordingSettingsVisible() {
        Permissions.openScreenRecordingSettings()
        if let settingsApp = NSRunningApplication.runningApplications(
            withBundleIdentifier: "com.apple.systempreferences"
        ).first {
            settingsApp.activate()
        }
        panel?.orderFrontRegardless()
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.18) { [weak self] in
            guard let panel = self?.panel, panel.isVisible else { return }
            panel.orderFrontRegardless()
        }
    }

    private nonisolated static func runTCCScreenCaptureReset(bundleID: String) -> TCCResetResult {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/tccutil")
        process.arguments = ["reset", "ScreenCapture", bundleID]
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = FileHandle.nullDevice

        let errorPipe = Pipe()
        process.standardError = errorPipe

        do {
            try process.run()
        } catch {
            return TCCResetResult(succeeded: false, errorDetail: error.localizedDescription)
        }

        let timeoutWork = DispatchWorkItem {
            if process.isRunning {
                process.terminate()
            }
        }
        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 6.0, execute: timeoutWork)
        defer { timeoutWork.cancel() }

        let errorData = errorPipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()

        if process.terminationStatus == 0 {
            return TCCResetResult(succeeded: true, errorDetail: nil)
        }

        let errText = String(data: errorData, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let detail = (errText?.isEmpty == false) ? errText : "退出码 \(process.terminationStatus)"
        return TCCResetResult(succeeded: false, errorDetail: detail)
    }

    private func positionPanelOnRightEdge(_ panel: NSPanel, width: CGFloat, height: CGFloat) {
        let mouseLoc = NSEvent.mouseLocation
        let targetScreen = NSScreen.screens.first(where: { NSMouseInRect(mouseLoc, $0.frame, false) })
            ?? NSScreen.main
            ?? NSScreen.screens.first

        guard let screen = targetScreen else {
            panel.setContentSize(NSSize(width: width, height: height))
            panel.center()
            return
        }

        let visible = screen.visibleFrame
        let clampedHeight = min(height, max(320, visible.height - 48))
        let x = max(visible.minX + 16, visible.maxX - width - Self.rightScreenMargin)
        let y = max(visible.minY + 16, visible.minY + round((visible.height - clampedHeight) / 2.0))
        panel.setFrame(NSRect(x: x, y: y, width: width, height: clampedHeight), display: true)
    }
}

// MARK: - Native AppKit Draggable App Icon Card (NSDraggingSource)

private struct DraggableAppIconView: NSViewRepresentable {
    let appURL: URL
    let onDragStateChanged: (Bool) -> Void
    let onDragCompleted: (Bool) -> Void

    func makeNSView(context: Context) -> DraggableAppIconNSView {
        let view = DraggableAppIconNSView(appURL: appURL)
        view.onDragStateChanged = onDragStateChanged
        view.onDragCompleted = onDragCompleted
        return view
    }

    func updateNSView(_ nsView: DraggableAppIconNSView, context: Context) {
        nsView.update(appURL: appURL)
        nsView.onDragStateChanged = onDragStateChanged
        nsView.onDragCompleted = onDragCompleted
    }
}

private final class DraggableAppIconNSView: NSView, NSDraggingSource {
    private var appURL: URL
    private var appIcon: NSImage
    private var isHovering = false
    private var isPressed = false
    private var isDragging = false
    private var didStartDrag = false
    private var mouseDownPoint: NSPoint = .zero
    private var trackingArea: NSTrackingArea?

    var onDragStateChanged: ((Bool) -> Void)?
    var onDragCompleted: ((Bool) -> Void)?

    init(appURL: URL) {
        self.appURL = appURL
        let icon = NSWorkspace.shared.icon(forFile: appURL.path)
        icon.size = NSSize(width: 64, height: 64)
        self.appIcon = icon
        super.init(frame: NSRect(x: 0, y: 0, width: 92, height: 96))
        self.wantsLayer = true
        self.toolTip = "按住并拖动 MeetNote.app 到「系统设置 → 录屏与系统录音」列表中"
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    func update(appURL: URL) {
        guard self.appURL != appURL else { return }
        self.appURL = appURL
        let icon = NSWorkspace.shared.icon(forFile: appURL.path)
        icon.size = NSSize(width: 64, height: 64)
        self.appIcon = icon
        needsDisplay = true
    }

    // Prevent the floating panel's isMovableByWindowBackground from hijacking icon drags
    override var mouseDownCanMoveWindow: Bool { false }

    // Allow dragging directly from an inactive floating panel while System Settings stays focused
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let existing = trackingArea {
            removeTrackingArea(existing)
        }
        let area = NSTrackingArea(
            rect: bounds,
            options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        trackingArea = area
    }

    override func resetCursorRects() {
        super.resetCursorRects()
        addCursorRect(bounds, cursor: isPressed ? .closedHand : .openHand)
    }

    override func mouseEntered(with event: NSEvent) {
        isHovering = true
        NSCursor.openHand.set()
        needsDisplay = true
    }

    override func mouseExited(with event: NSEvent) {
        isHovering = false
        if !isPressed && !isDragging {
            NSCursor.arrow.set()
        }
        needsDisplay = true
    }

    override func mouseDown(with event: NSEvent) {
        mouseDownPoint = convert(event.locationInWindow, from: nil)
        didStartDrag = false
        isPressed = true
        NSCursor.closedHand.set()
        needsDisplay = true
    }

    override func mouseDragged(with event: NSEvent) {
        guard !didStartDrag else { return }
        let current = convert(event.locationInWindow, from: nil)
        let dist = hypot(current.x - mouseDownPoint.x, current.y - mouseDownPoint.y)
        guard dist >= 2.5 else { return }

        didStartDrag = true
        isPressed = false

        let dragIcon = NSWorkspace.shared.icon(forFile: appURL.path)
        dragIcon.size = NSSize(width: 64, height: 64)

        let draggingItem = NSDraggingItem(pasteboardWriter: appURL as NSURL)
        draggingItem.setDraggingFrame(iconDrawRect(), contents: dragIcon)

        let session = beginDraggingSession(with: [draggingItem], event: event, source: self)
        session.animatesToStartingPositionsOnCancelOrFail = true
        session.draggingFormation = .none
    }

    override func mouseUp(with event: NSEvent) {
        isPressed = false
        didStartDrag = false
        if isHovering {
            NSCursor.openHand.set()
        } else {
            NSCursor.arrow.set()
        }
        needsDisplay = true
    }

    // MARK: NSDraggingSource

    func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
        return .copy
    }

    func ignoreModifierKeys(for session: NSDraggingSession) -> Bool {
        return true
    }

    func draggingSession(_ session: NSDraggingSession, willBeginAt screenPoint: NSPoint) {
        isDragging = true
        isPressed = false
        needsDisplay = true
        onDragStateChanged?(true)
    }

    func draggingSession(_ session: NSDraggingSession, endedAt screenPoint: NSPoint, operation: NSDragOperation) {
        isDragging = false
        didStartDrag = false
        needsDisplay = true
        onDragStateChanged?(false)
        onDragCompleted?(operation != [])
    }

    // MARK: Drawing

    private func iconDrawRect() -> NSRect {
        let iconSize: CGFloat = 64
        let x = round((bounds.width - iconSize) / 2.0)
        let y: CGFloat = 22
        return NSRect(x: x, y: y, width: iconSize, height: iconSize)
    }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)

        let cardRect = bounds.insetBy(dx: 1.5, dy: 1.5)
        let cardPath = NSBezierPath(roundedRect: cardRect, xRadius: 13, yRadius: 13)

        // Elevated tile fill
        let match = effectiveAppearance.bestMatch(from: [.darkAqua, .vibrantDark, .aqua, .vibrantLight])
        let isDark = (match == .darkAqua || match == .vibrantDark)

        if isDragging {
            NSColor.controlAccentColor.withAlphaComponent(isDark ? 0.12 : 0.07).setFill()
            cardPath.fill()
            let dashed = NSBezierPath(roundedRect: cardRect, xRadius: 13, yRadius: 13)
            dashed.lineWidth = 1.25
            let pattern: [CGFloat] = [4.0, 3.0]
            dashed.setLineDash(pattern, count: 2, phase: 0)
            NSColor.controlAccentColor.withAlphaComponent(0.55).setStroke()
            dashed.stroke()
        } else {
            let baseFill = isDark
                ? NSColor.white.withAlphaComponent(isHovering ? 0.11 : 0.07)
                : NSColor.white.withAlphaComponent(isHovering ? 0.96 : 0.86)
            baseFill.setFill()
            cardPath.fill()

            if isHovering {
                NSColor.controlAccentColor.withAlphaComponent(isDark ? 0.12 : 0.06).setFill()
                cardPath.fill()
            }

            let strokeColor: NSColor
            if isPressed || isHovering {
                strokeColor = NSColor.controlAccentColor.withAlphaComponent(isDark ? 0.72 : 0.58)
            } else {
                strokeColor = isDark
                    ? NSColor.white.withAlphaComponent(0.16)
                    : NSColor.black.withAlphaComponent(0.12)
            }
            strokeColor.setStroke()
            cardPath.lineWidth = (isHovering || isPressed) ? 1.3 : 0.9
            cardPath.stroke()
        }

        // Subtle 6-dot drag grip handle at top-right corner
        let gripColor = (isHovering || isPressed)
            ? NSColor.controlAccentColor.withAlphaComponent(0.85)
            : NSColor.secondaryLabelColor.withAlphaComponent(0.45)
        gripColor.setFill()
        let startX = bounds.width - 14.5
        let startY = bounds.height - 13.5
        for row in 0..<2 {
            for col in 0..<3 {
                let dotRect = NSRect(
                    x: startX + CGFloat(col) * 3.4,
                    y: startY + CGFloat(row) * 3.4,
                    width: 1.8,
                    height: 1.8
                )
                NSBezierPath(ovalIn: dotRect).fill()
            }
        }

        // High-DPI 64x64 MeetNote.app icon
        let targetIconRect = isPressed ? iconDrawRect().insetBy(dx: 1.5, dy: 1.5) : iconDrawRect()
        let iconAlpha: CGFloat = isDragging ? 0.32 : 1.0
        appIcon.draw(in: targetIconRect, from: .zero, operation: .sourceOver, fraction: iconAlpha)

        // Micro drag caption at bottom of the tile
        let caption = isDragging ? "拖入列表…" : "按住拖动"
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 10, weight: isHovering ? .semibold : .medium),
            .foregroundColor: (isHovering || isDragging)
                ? NSColor.controlAccentColor
                : NSColor.secondaryLabelColor
        ]
        let attributed = NSAttributedString(string: caption, attributes: attrs)
        let textSize = attributed.size()
        let textPoint = NSPoint(
            x: round((bounds.width - textSize.width) / 2.0),
            y: 6.0
        )
        attributed.draw(at: textPoint)
    }
}

// MARK: - Vibrancy Backdrop (Stays Crisp Even When System Settings Is Active)

private struct FloatingPanelMaterialBackground: NSViewRepresentable {
    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = .popover
        view.blendingMode = .behindWindow
        view.state = .active
        return view
    }

    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {
        nsView.material = .popover
        nsView.blendingMode = .behindWindow
        nsView.state = .active
    }
}

// MARK: - Gentle Sliding Arrow Visual Cue (Active Only While Panel Visible & Pending)

private struct SlidingDragArrowHint: View {
    let active: Bool
    @State private var slideOffset: CGFloat = 0

    var body: some View {
        HStack(spacing: 5) {
            Text("MeetNote.app")
                .font(.system(size: 10, weight: .semibold, design: .rounded))
                .foregroundStyle(Color.accentColor)
                .lineLimit(1)
                .fixedSize()
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(Color.accentColor.opacity(0.12), in: Capsule())

            HStack(spacing: 1) {
                Image(systemName: "chevron.right")
                    .font(.system(size: 9, weight: .bold))
                    .foregroundStyle(Color.accentColor.opacity(0.45))
                Image(systemName: "chevron.right")
                    .font(.system(size: 9.5, weight: .bold))
                    .foregroundStyle(Color.accentColor.opacity(0.75))
                Image(systemName: "arrow.right")
                    .font(.system(size: 10, weight: .bold))
                    .foregroundStyle(Color.accentColor)
            }
            .offset(x: slideOffset)
            .padding(.trailing, 6)

            Image(systemName: "checklist")
                .font(.system(size: 10.5, weight: .semibold))
                .foregroundStyle(.secondary)
                .padding(.horizontal, 5)
                .padding(.vertical, 2)
                .background(Color.primary.opacity(0.06), in: RoundedRectangle(cornerRadius: 5, style: .continuous))
        }
        .onAppear {
            syncAnimation()
        }
        .onChange(of: active) { _, _ in
            syncAnimation()
        }
    }

    private func syncAnimation() {
        if active {
            slideOffset = 0
            withAnimation(.easeInOut(duration: 1.25).repeatForever(autoreverses: true)) {
                slideOffset = 6
            }
        } else {
            withAnimation(.easeOut(duration: 0.15)) {
                slideOffset = 0
            }
        }
    }
}

// MARK: - SwiftUI Permission Guide Content View

private struct PermissionGuideView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var state: PermissionGuideState

    let onOpenScreenSettings: () -> Void
    let onRevealAppInFinder: () -> Void
    let onResetScreenRecordingTCC: () -> Void
    let onRequestMicrophone: () -> Void
    let onOpenMicSettings: () -> Void
    let onRefreshStatus: () -> Void
    let onRestartApp: () -> Void
    let onClose: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            topTitleStrip
            headerSection

            stepOneScreenCard
            stepTwoMicCard

            if state.allPermissionsReady {
                allReadyBanner
            } else {
                if !state.screenRecordingOK {
                    screenTroubleshootingCard
                }
                if let notice = state.notice {
                    noticeBanner(notice)
                }
            }

            Divider().opacity(0.6)
            footerActionBar
        }
        .padding(.top, 10)
        .padding(.horizontal, 16)
        .padding(.bottom, 14)
        .frame(width: permissionGuidePanelWidth)
        .fixedSize(horizontal: false, vertical: true)
        .background(FloatingPanelMaterialBackground().ignoresSafeArea())
        .animation(.easeOut(duration: 0.2), value: state.screenRecordingOK)
        .animation(.easeOut(duration: 0.2), value: state.micAuthStatus)
        .animation(.easeOut(duration: 0.2), value: state.didDropAppIcon)
        .animation(.easeOut(duration: 0.2), value: state.notice)
        .animation(.easeOut(duration: 0.15), value: state.isResettingScreenTCC)
    }

    // MARK: Top Titlebar Strip (Clears Native Close Button)

    private var topTitleStrip: some View {
        HStack {
            Spacer()
            HStack(spacing: 4) {
                Image(systemName: "pin.fill")
                    .font(.system(size: 9, weight: .semibold))
                Text("置顶引导 · 切去系统设置也不会被挡住")
                    .font(.system(size: 10.5, weight: .medium))
            }
            .foregroundStyle(.secondary)
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(Color.primary.opacity(0.055), in: Capsule())
        }
        .frame(height: 22)
    }

    // MARK: Header

    private var headerSection: some View {
        HStack(spacing: 10) {
            ZStack {
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(state.allPermissionsReady ? Color.green.opacity(0.14) : Color.accentColor.opacity(0.14))
                    .frame(width: 34, height: 34)
                Image(systemName: state.allPermissionsReady ? "checkmark.shield.fill" : "lock.shield.fill")
                    .font(.system(size: 16, weight: .semibold))
                    .foregroundStyle(state.allPermissionsReady ? Color.green : Color.accentColor)
            }

            VStack(alignment: .leading, spacing: 2) {
                Text("开启 MeetNote 录制权限")
                    .font(.system(size: 15, weight: .semibold))
                Text(state.allPermissionsReady
                     ? "两项系统权限已全部开启，随时可开始录制"
                     : "完成以下 2 步授权，即可录制会议画面与双轨声音")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            Spacer(minLength: 0)
        }
    }

    // MARK: Step 1 · Screen Recording & System Audio

    private var stepOneScreenCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .center, spacing: 8) {
                stepBadge(number: 1, done: state.screenRecordingOK)
                VStack(alignment: .leading, spacing: 1) {
                    Text("录屏与系统录音")
                        .font(.system(size: 13, weight: .semibold))
                    Text("用于捕获会议室画面与参会人系统声音")
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 4)
                statusCapsule(
                    granted: state.screenRecordingOK,
                    grantedText: "已授权",
                    pendingText: "待开启"
                )
            }

            if !state.screenRecordingOK {
                HStack(alignment: .center, spacing: 12) {
                    DraggableAppIconView(
                        appURL: state.appBundleURL,
                        onDragStateChanged: { dragging in
                            state.isDraggingAppIcon = dragging
                        },
                        onDragCompleted: { accepted in
                            if accepted {
                                state.didDropAppIcon = true
                                state.notice = nil
                            }
                        }
                    )
                    .frame(width: 92, height: 96)

                    VStack(alignment: .leading, spacing: 6) {
                        SlidingDragArrowHint(active: state.isVisible && !state.screenRecordingOK && !state.isDraggingAppIcon)

                        Text("按住左侧图标，直接拖入系统设置右侧列表中")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(.primary)
                            .fixedSize(horizontal: false, vertical: true)

                        Text("若列表里已有 MeetNote，直接打开右侧开关即可")
                            .font(.system(size: 10.5))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(10)
                .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                .overlay(
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .strokeBorder(
                            state.isDraggingAppIcon ? Color.accentColor.opacity(0.45) : Color.primary.opacity(0.08),
                            lineWidth: 0.85
                        )
                )

                if state.didDropAppIcon {
                    inlineTipBanner(
                        "已拖入系统设置！请确保列表中的 MeetNote 开关已打开，然后点击下方「重启 MeetNote」使其立即生效。",
                        tint: .accentColor,
                        icon: "hand.thumbsup.fill"
                    )
                }

                HStack(spacing: 8) {
                    Button(action: onOpenScreenSettings) {
                        Label("打开系统设置", systemImage: "gearshape")
                            .font(.system(size: 11.5, weight: .medium))
                            .lineLimit(1)
                            .frame(maxWidth: .infinity)
                    }
                    .controlSize(.small)
                    .buttonStyle(.borderedProminent)
                    .tint(.orange)

                    Button(action: onRevealAppInFinder) {
                        Label("在访达中定位 App", systemImage: "folder")
                            .font(.system(size: 11.5, weight: .medium))
                            .lineLimit(1)
                            .frame(maxWidth: .infinity)
                    }
                    .controlSize(.small)
                    .buttonStyle(.bordered)
                }
            }
        }
        .padding(11)
        .background(
            (state.screenRecordingOK ? Color.green.opacity(0.06) : Color.primary.opacity(0.04)),
            in: RoundedRectangle(cornerRadius: 12, style: .continuous)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(
                    state.screenRecordingOK ? Color.green.opacity(0.24) : Color.primary.opacity(0.09),
                    lineWidth: 0.8
                )
        )
    }

    // MARK: Step 2 · Microphone Permission

    private var stepTwoMicCard: some View {
        let micOK = (state.micAuthStatus == "authorized")
        let isDenied = (state.micAuthStatus == "denied" || state.micAuthStatus == "restricted")

        return VStack(alignment: .leading, spacing: 9) {
            HStack(alignment: .center, spacing: 8) {
                stepBadge(number: 2, done: micOK)
                VStack(alignment: .leading, spacing: 1) {
                    Text("麦克风权限")
                        .font(.system(size: 13, weight: .semibold))
                    Text("用于录制您本人的麦克风发言声轨")
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 4)
                statusCapsule(
                    granted: micOK,
                    grantedText: "已授权",
                    pendingText: isDenied ? "未允许" : "待开启"
                )
            }

            if !micOK {
                if state.micAuthStatus == "notDetermined" {
                    HStack(spacing: 8) {
                        Text("点击后将弹出系统原生麦克风授权弹窗")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: 6)
                        Button(action: onRequestMicrophone) {
                            Text(state.isRequestingMic ? "请求中..." : "立即允许麦克风")
                                .font(.system(size: 11.5, weight: .medium))
                        }
                        .disabled(state.isRequestingMic)
                        .controlSize(.small)
                        .buttonStyle(.borderedProminent)
                        .fixedSize()
                    }
                } else {
                    HStack(spacing: 8) {
                        Text("曾拒绝过麦克风访问，请在系统设置中勾选 MeetNote")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: 6)
                        Button(action: onOpenMicSettings) {
                            Text("打开麦克风设置")
                                .font(.system(size: 11.5, weight: .medium))
                        }
                        .controlSize(.small)
                        .buttonStyle(.bordered)
                        .fixedSize()
                    }
                }
            }
        }
        .padding(11)
        .background(
            (micOK ? Color.green.opacity(0.06) : Color.primary.opacity(0.04)),
            in: RoundedRectangle(cornerRadius: 12, style: .continuous)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(
                    micOK ? Color.green.opacity(0.24) : Color.primary.opacity(0.09),
                    lineWidth: 0.8
                )
        )
    }

    // MARK: Screen Recording Troubleshooting Card (Old Signature Cache Recovery)

    private var screenTroubleshootingCard: some View {
        let isDark = (colorScheme == .dark)
        return VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 6) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.orange)
                Text("勾选后仍提示「待开启」？请按对应情况处理")
                    .font(.system(size: 11.5, weight: .semibold))
                    .foregroundStyle(.primary)
                Spacer(minLength: 0)
            }

            VStack(alignment: .leading, spacing: 5) {
                troubleshootingBullet(
                    lead: "若刚勾选开关：",
                    body: "点击右下角「重启 MeetNote 使权限生效」。"
                )
                troubleshootingBullet(
                    lead: "若列表中已有「MeetNote」且开关已是蓝色仍提示待开启：",
                    body: "说明系统残留了旧版本或不同签名的授权缓存——点击下方「重置旧录屏条目」（或在左侧选中 MeetNote 点左下角「-」号删除旧条目）后，重新拖入图标并重启即可。"
                )
            }

            HStack(spacing: 8) {
                Button(action: onResetScreenRecordingTCC) {
                    HStack(spacing: 5) {
                        if state.isResettingScreenTCC {
                            ProgressView()
                                .controlSize(.mini)
                                .scaleEffect(0.8)
                                .frame(width: 11, height: 11)
                        } else {
                            Image(systemName: "arrow.counterclockwise")
                                .font(.system(size: 10.5, weight: .semibold))
                        }
                        Text(state.isResettingScreenTCC ? "正在重置…" : "重置旧录屏条目")
                            .font(.system(size: 11, weight: .medium))
                            .lineLimit(1)
                    }
                }
                .disabled(state.isResettingScreenTCC)
                .controlSize(.small)
                .buttonStyle(.bordered)
                .fixedSize()
                .help("调用系统 tccutil 清除本应用旧录屏授权记录（无需管理员密码），清除后重新拖入图标并重启即可")

                Text("仅重置本应用缓存，无需密码")
                    .font(.system(size: 10))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.9)

                Spacer(minLength: 0)
            }
            .padding(.top, 1)
        }
        .padding(.horizontal, 11)
        .padding(.vertical, 9)
        .background(
            Color.orange.opacity(isDark ? 0.12 : 0.085),
            in: RoundedRectangle(cornerRadius: 11, style: .continuous)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 11, style: .continuous)
                .strokeBorder(Color.orange.opacity(isDark ? 0.30 : 0.24), lineWidth: 0.85)
        )
    }

    private func troubleshootingBullet(lead: String, body: String) -> some View {
        HStack(alignment: .top, spacing: 5) {
            Text("•")
                .font(.system(size: 11, weight: .bold))
                .foregroundStyle(Color.orange.opacity(0.9))
                .padding(.top, 0.5)
            Text("\(Text(lead).fontWeight(.semibold).foregroundStyle(.primary))\(Text(body).foregroundStyle(.primary.opacity(0.85)))")
                .font(.system(size: 10.5))
                .lineSpacing(1.5)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
    }

    private func noticeBanner(_ notice: PermissionGuideNotice) -> some View {
        switch notice.tone {
        case .success:
            return inlineTipBanner(notice.message, tint: .green, icon: "checkmark.circle.fill")
        case .info:
            return inlineTipBanner(notice.message, tint: .accentColor, icon: "info.circle.fill")
        case .warning:
            return inlineTipBanner(notice.message, tint: .orange, icon: "exclamationmark.circle.fill")
        }
    }

    // MARK: Completion Banner

    private var allReadyBanner: some View {
        HStack(spacing: 10) {
            Image(systemName: "checkmark.seal.fill")
                .font(.system(size: 20))
                .foregroundStyle(.green)

            VStack(alignment: .leading, spacing: 2) {
                Text("所有录制权限均已就绪 ✓")
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundStyle(.primary)
                Text("现在可以关闭此窗口，随时开始录制会议并生成纪要。")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
        }
        .padding(10)
        .background(Color.green.opacity(0.11), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(Color.green.opacity(0.28), lineWidth: 0.85)
        )
    }

    // MARK: Footer Bar

    private var footerActionBar: some View {
        HStack(spacing: 8) {
            if state.allPermissionsReady {
                if state.screenRecordingJustGranted {
                    Button(action: onRestartApp) {
                        Label("重启 MeetNote", systemImage: "arrow.triangle.2.circlepath")
                            .font(.system(size: 11.5, weight: .medium))
                    }
                    .controlSize(.regular)
                    .buttonStyle(.bordered)
                    .help("如录屏画面仍受限，可重启菜单栏应用刷新系统权限")
                } else {
                    Button(action: onRefreshStatus) {
                        Label("刷新状态", systemImage: "arrow.clockwise")
                            .font(.system(size: 11.5, weight: .medium))
                    }
                    .controlSize(.regular)
                    .buttonStyle(.bordered)
                }

                Spacer(minLength: 4)

                Button(action: onClose) {
                    Text("完成")
                        .font(.system(size: 12, weight: .semibold))
                        .frame(minWidth: 72)
                }
                .controlSize(.regular)
                .buttonStyle(.borderedProminent)
                .tint(.green)
            } else {
                Button(action: onRefreshStatus) {
                    Label("刷新状态", systemImage: "arrow.clockwise")
                        .font(.system(size: 11.5, weight: .medium))
                        .lineLimit(1)
                }
                .controlSize(.regular)
                .buttonStyle(.bordered)
                .fixedSize()

                Spacer(minLength: 4)

                Button(action: onRestartApp) {
                    Label("重启 MeetNote 使权限生效", systemImage: "arrow.triangle.2.circlepath")
                        .font(.system(size: 11.5, weight: .semibold))
                        .lineLimit(1)
                }
                .controlSize(.regular)
                .buttonStyle(.borderedProminent)
                .tint(state.didDropAppIcon ? .green : .accentColor)
                .fixedSize()
                .help("重启菜单栏应用以使新录屏权限生效（不影响后台服务）")
            }
        }
    }

    // MARK: Shared Subcomponents

    private func stepBadge(number: Int, done: Bool) -> some View {
        ZStack {
            Circle()
                .fill(done ? Color.green : Color.orange)
                .frame(width: 20, height: 20)
            if done {
                Image(systemName: "checkmark")
                    .font(.system(size: 10, weight: .bold))
                    .foregroundStyle(.white)
            } else {
                Text("\(number)")
                    .font(.system(size: 11, weight: .bold, design: .rounded))
                    .foregroundStyle(.white)
            }
        }
    }

    private func statusCapsule(granted: Bool, grantedText: String, pendingText: String) -> some View {
        HStack(spacing: 4) {
            Image(systemName: granted ? "checkmark.circle.fill" : "exclamationmark.circle.fill")
                .font(.system(size: 10, weight: .semibold))
            Text(granted ? grantedText : pendingText)
                .font(.system(size: 10.5, weight: .semibold))
        }
        .foregroundStyle(granted ? Color.green : Color.orange)
        .padding(.horizontal, 8)
        .padding(.vertical, 3)
        .background((granted ? Color.green : Color.orange).opacity(0.13), in: Capsule())
        .overlay(
            Capsule()
                .strokeBorder((granted ? Color.green : Color.orange).opacity(0.26), lineWidth: 0.65)
        )
        .fixedSize()
    }

    private func inlineTipBanner(_ text: String, tint: Color, icon: String) -> some View {
        let isDark = (colorScheme == .dark)
        return HStack(alignment: .top, spacing: 7) {
            Image(systemName: icon)
                .font(.system(size: 11.5, weight: .semibold))
                .foregroundStyle(tint)
                .padding(.top, 1)
            Text(text)
                .font(.system(size: 11, weight: .medium))
                .foregroundStyle(.primary)
                .lineSpacing(1.5)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 8)
        .background(tint.opacity(isDark ? 0.14 : 0.10), in: RoundedRectangle(cornerRadius: 9, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 9, style: .continuous)
                .strokeBorder(tint.opacity(isDark ? 0.34 : 0.26), lineWidth: 0.8)
        )
    }
}
