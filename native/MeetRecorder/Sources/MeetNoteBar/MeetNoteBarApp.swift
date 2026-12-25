import Foundation
import AppKit
import SwiftUI
import UserNotifications
import ServiceManagement
import MeetCaptureCore
import os

@main
final class MeetNoteBarApp: NSObject, NSApplicationDelegate, NSPopoverDelegate, UNUserNotificationCenterDelegate, @unchecked Sendable {
    private let engine = CaptureEngine()
    private let detector = MeetingAudioDetector()
    private var controlServer: LocalControlServer?
    private var bridge: BackendBridge!
    private var appState: AppBarState!

    private var statusItem: NSStatusItem!
    private var popover: NSPopover!
    private var permissionGuideController: PermissionGuideWindowController?
    private var recordingStatusTimer: Timer?
    private var waveformTimer: Timer?
    private var micTestUiTimer: Timer?
    private var rejoinCountdownTimer: Timer?
    private var appearanceObservation: NSKeyValueObservation?
    private var themeObserver: NSObjectProtocol?
    private var backendLaunchTask: Task<Void, Never>?
    private var launchedBackendProcess: Process?
    private let selfHealLock = OSAllocatedUnfairLock(initialState: Date.distantPast)
    private let selfHealCooldownSec: TimeInterval = 30.0
    private let preCallLobbyLock = OSAllocatedUnfairLock(initialState: Set<UInt32>())
    private var preCallLobbySnapshotWork: DispatchWorkItem?

    private var sigTermSource: DispatchSourceSignal?
    private var sigIntSource: DispatchSourceSignal?
    private var isShuttingDown = false

    private let isStandaloneBundle: Bool
    private let workspaceRoot: URL
    private let dataRoot: URL
    private let bundledPythonURL: URL?
    private let bundledFfmpegDir: URL?
    private let backendBaseURL: String
    private let controlSocketPath: String
    private let meetingsDir: String
    private var notificationsEnabled = false

    override init() {
        let env = ProcessInfo.processInfo.environment
        self.backendBaseURL = env["MEETNOTE_BACKEND_URL"] ?? "http://127.0.0.1:18965"

        let fm = FileManager.default
        if let standaloneResources = Self.resolveStandaloneBundleResources() {
            self.isStandaloneBundle = true
            self.workspaceRoot = standaloneResources

            let appSupportData: URL
            if let envData = env["MEETNOTE_DATA_DIR"]?.trimmingCharacters(in: .whitespacesAndNewlines),
               !envData.isEmpty {
                appSupportData = URL(fileURLWithPath: envData, isDirectory: true).standardizedFileURL
            } else {
                appSupportData = fm.homeDirectoryForCurrentUser
                    .appendingPathComponent("Library/Application Support/MeetNote/data", isDirectory: true)
                    .standardizedFileURL
            }
            self.dataRoot = appSupportData
            self.bundledPythonURL = standaloneResources.appendingPathComponent("runtime/python/bin/python3")
            self.bundledFfmpegDir = standaloneResources.appendingPathComponent("bin", isDirectory: true)

            let defaultSock = appSupportData.appendingPathComponent("control.sock").path
            self.controlSocketPath = env["MEETNOTE_CONTROL_SOCK"] ?? defaultSock
            self.meetingsDir = env["MEETNOTE_MEETINGS_DIR"]
                ?? appSupportData.appendingPathComponent("meetings", isDirectory: true).path

            try? fm.createDirectory(at: appSupportData, withIntermediateDirectories: true)
            try? fm.createDirectory(at: appSupportData.appendingPathComponent("logs", isDirectory: true), withIntermediateDirectories: true)
            try? fm.createDirectory(at: URL(fileURLWithPath: self.meetingsDir, isDirectory: true), withIntermediateDirectories: true)
        } else {
            self.isStandaloneBundle = false
            let resolvedWorkspace = Self.resolveWorkspaceRoot(env: env)
            self.workspaceRoot = resolvedWorkspace

            let defaultDataDir: URL
            if let envData = env["MEETNOTE_DATA_DIR"]?.trimmingCharacters(in: .whitespacesAndNewlines),
               !envData.isEmpty {
                defaultDataDir = URL(fileURLWithPath: envData, isDirectory: true).standardizedFileURL
            } else {
                defaultDataDir = resolvedWorkspace.appendingPathComponent("data", isDirectory: true)
            }
            self.dataRoot = defaultDataDir
            self.bundledPythonURL = nil
            self.bundledFfmpegDir = nil

            let defaultSock = defaultDataDir.appendingPathComponent("control.sock").path
            self.controlSocketPath = env["MEETNOTE_CONTROL_SOCK"] ?? defaultSock
            self.meetingsDir = env["MEETNOTE_MEETINGS_DIR"] ?? defaultDataDir.appendingPathComponent("meetings", isDirectory: true).path
        }
        super.init()
    }

    private static func resolveStandaloneBundleResources() -> URL? {
        guard let flag = Bundle.main.object(forInfoDictionaryKey: "MeetNoteStandaloneBundle") as? Bool,
              flag,
              let resURL = Bundle.main.resourceURL?.standardizedFileURL else {
            return nil
        }
        let appPy = resURL.appendingPathComponent("backend/app.py")
        guard FileManager.default.fileExists(atPath: appPy.path) else {
            return nil
        }
        return resURL
    }

    private static func isLaunchedAsLoginItem() -> Bool {
        if CommandLine.arguments.contains("--autostart") {
            return true
        }
        if let event = NSAppleEventManager.shared().currentAppleEvent,
           event.eventID == kAEOpenApplication,
           let prop = event.paramDescriptor(forKeyword: keyAEPropData),
           prop.enumCodeValue == keyAELaunchedAsLogInItem {
            return true
        }
        return false
    }

    private static func resolveWorkspaceRoot(env: [String: String]) -> URL {
        let fm = FileManager.default

        if let envDir = env["MEETNOTE_WORKSPACE_DIR"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !envDir.isEmpty,
           fm.fileExists(atPath: envDir) {
            return URL(fileURLWithPath: envDir, isDirectory: true).standardizedFileURL
        }

        if let plistPath = Bundle.main.object(forInfoDictionaryKey: "MeetNoteWorkspacePath") as? String {
            let trimmed = plistPath.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty, fm.fileExists(atPath: trimmed) {
                return URL(fileURLWithPath: trimmed, isDirectory: true).standardizedFileURL
            }
        }

        let bundleAncestor = Bundle.main.bundleURL
            .deletingLastPathComponent() // native/dist
            .deletingLastPathComponent() // native
            .deletingLastPathComponent() // workspace root
            .standardizedFileURL
        if fm.fileExists(atPath: bundleAncestor.appendingPathComponent("backend/app.py").path)
            || fm.fileExists(atPath: bundleAncestor.appendingPathComponent("data").path) {
            return bundleAncestor
        }

        return fm.homeDirectoryForCurrentUser.appendingPathComponent(".meetnote", isDirectory: true)
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let delegate = MeetNoteBarApp()
        app.delegate = delegate
        app.run()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let state = MainActor.assumeIsolated { AppBarState() }
        self.appState = state
        self.bridge = BackendBridge(backendBaseURL: backendBaseURL, state: state, engine: engine)

        setupNotifications()
        setupSignalHandlers()
        setupStatusItemAndPopover()
        setupControlServer()
        setupCallbacks()

        // Start zero-polling CoreAudio + NSWorkspace Tencent Meeting detector
        detector.start()

        // Ensure local backend is running (enables standalone Spotlight / /Applications/MeetNote.app launch),
        // then start long-lived SSE sync with backend.
        backendLaunchTask = Task { [weak self] in
            guard let self = self else { return }
            await self.ensureBackendRunningIfNeeded()
            guard !Task.isCancelled else { return }
            self.bridge.startSSE()
        }

        Task { @MainActor in
            self.refreshPermissionsAndEnv()
            self.refreshLaunchAtLoginState()
            self.refreshStatusBarAppearance()
        }

        // In standalone shareable bundle mode, when launched directly by the user (not as a Login Item),
        // show the floating permission guide if permissions are not yet granted; otherwise reveal the popover.
        if isStandaloneBundle && !Self.isLaunchedAsLoginItem() {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in
                guard let self = self, !self.isShuttingDown else { return }
                Task { @MainActor in
                    let perms = Permissions.currentStatus()
                    self.appState.screenRecordingOK = perms.screenRecording
                    self.appState.micAuthStatus = perms.microphone
                    if !perms.screenRecording || perms.microphone != "authorized" {
                        self.showPermissionGuide()
                    } else if !self.popover.isShown {
                        self.showPopover()
                    }
                }
            }
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        // When user double-clicks /Applications/MeetNote.app or opens via Spotlight while already running,
        // reveal the menu bar popover so it's immediately discoverable (including on Notch displays).
        Task { @MainActor in
            if !self.popover.isShown {
                self.showPopover()
            }
        }
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        performGracefulStopSynchronously(notifyBackend: false)
    }

    // MARK: - Standalone Backend Auto-Launch

    private func handleBackendCrashSelfHeal() async {
        guard !isShuttingDown else { return }
        let allowed = selfHealLock.withLock { lastAt -> Bool in
            let now = Date()
            guard now.timeIntervalSince(lastAt) >= selfHealCooldownSec else { return false }
            lastAt = now
            return true
        }
        guard allowed else { return }

        await MainActor.run {
            self.appState.showNotice("检测到本地后端断开，正在自动拉起服务...", kind: .warning, durationSec: 4.0)
        }
        await ensureBackendRunningIfNeeded()
    }

    private func ensureBackendRunningIfNeeded() async {
        if await isBackendHealthy() {
            return
        }

        let fm = FileManager.default
        let dataDir = self.dataRoot
        try? fm.createDirectory(at: dataDir, withIntermediateDirectories: true)
        let pidFile = dataDir.appendingPathComponent("backend.pid")

        // If a backend PID was just launched (e.g. concurrent boot), wait briefly before spawning another
        if let pidStr = try? String(contentsOf: pidFile, encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines),
           let existingPid = Int32(pidStr), existingPid > 1, kill(existingPid, 0) == 0 {
            for _ in 0..<16 {
                try? await Task.sleep(nanoseconds: 250_000_000)
                if await isBackendHealthy() {
                    return
                }
            }
        }

        let appPyURL = workspaceRoot.appendingPathComponent("backend/app.py")
        let executableURL: URL
        let launchArguments: [String]
        let port = URL(string: backendBaseURL)?.port ?? 18965

        if isStandaloneBundle {
            guard let pythonURL = bundledPythonURL,
                  fm.isExecutableFile(atPath: pythonURL.path),
                  fm.fileExists(atPath: appPyURL.path) else {
                NSLog("MeetNote: cannot auto-launch standalone backend (missing runtime/python/bin/python3 or backend/app.py in \(workspaceRoot.path))")
                return
            }
            executableURL = pythonURL
            launchArguments = ["-m", "uvicorn", "backend.app:app", "--host", "127.0.0.1", "--port", "\(port)"]
        } else {
            let uvicornURL = workspaceRoot.appendingPathComponent(".venv/bin/uvicorn")
            guard fm.isExecutableFile(atPath: uvicornURL.path), fm.fileExists(atPath: appPyURL.path) else {
                NSLog("MeetNote: cannot auto-launch backend (missing .venv/bin/uvicorn or backend/app.py in \(workspaceRoot.path))")
                return
            }
            executableURL = uvicornURL
            launchArguments = ["backend.app:app", "--host", "127.0.0.1", "--port", "\(port)"]
        }

        let logsDir = dataDir.appendingPathComponent("logs", isDirectory: true)
        let meetingsURL = URL(fileURLWithPath: meetingsDir, isDirectory: true)
        try? fm.createDirectory(at: logsDir, withIntermediateDirectories: true)
        try? fm.createDirectory(at: meetingsURL, withIntermediateDirectories: true)

        let logURL = logsDir.appendingPathComponent("backend.log")
        rotateLogIfNeeded(logURL)
        if !fm.fileExists(atPath: logURL.path) {
            fm.createFile(atPath: logURL.path, contents: nil)
        }

        let proc = Process()
        proc.executableURL = executableURL
        proc.arguments = launchArguments
        proc.currentDirectoryURL = workspaceRoot

        var childEnv = ProcessInfo.processInfo.environment
        let currentPath = childEnv["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        var pathParts = currentPath.split(separator: ":").map(String.init)
        if isStandaloneBundle {
            var bundledBins: [String] = []
            if let ffmpegDir = bundledFfmpegDir, fm.fileExists(atPath: ffmpegDir.path) {
                bundledBins.append(ffmpegDir.path)
                childEnv["MEETNOTE_FFMPEG_DIR"] = ffmpegDir.path
            }
            if let pythonBinDir = bundledPythonURL?.deletingLastPathComponent().path {
                bundledBins.append(pythonBinDir)
            }
            for bin in bundledBins.reversed() {
                pathParts.removeAll { $0 == bin }
                pathParts.insert(bin, at: 0)
            }
            childEnv["PATH"] = pathParts.joined(separator: ":")
            childEnv.removeValue(forKey: "PYTHONHOME")
            childEnv.removeValue(forKey: "VIRTUAL_ENV")
            childEnv["PYTHONPATH"] = workspaceRoot.path
            childEnv["PYTHONNOUSERSITE"] = "1"
            childEnv["PYTHONUTF8"] = "1"
            childEnv["PYTHONDONTWRITEBYTECODE"] = "1"
            childEnv["MEETNOTE_WORKSPACE_DIR"] = workspaceRoot.path
            childEnv["MEETNOTE_DATA_DIR"] = dataDir.path
            childEnv["MEETNOTE_BACKEND_PORT"] = "\(port)"
            childEnv["MEETNOTE_CONTROL_SOCK"] = controlSocketPath
        } else {
            let extraBins = ["/opt/homebrew/bin", "/usr/local/bin"]
            for bin in extraBins.reversed() where !pathParts.contains(bin) {
                pathParts.insert(bin, at: 0)
            }
            childEnv["PATH"] = pathParts.joined(separator: ":")
            childEnv["MEETNOTE_BACKEND_PORT"] = "\(port)"
            childEnv["MEETNOTE_CONTROL_SOCK"] = controlSocketPath
        }
        proc.environment = childEnv
        proc.standardInput = FileHandle.nullDevice

        var logHandle: FileHandle?
        if let fh = try? FileHandle(forWritingTo: logURL) {
            fh.seekToEndOfFile()
            proc.standardOutput = fh
            proc.standardError = fh
            logHandle = fh
        }

        do {
            try proc.run()
            self.launchedBackendProcess = proc
            let pid = proc.processIdentifier
            try? "\(pid)\n".write(to: pidFile, atomically: true, encoding: .utf8)
            try? logHandle?.close()
            let modeLabel = isStandaloneBundle ? "standalone" : "dev"
            NSLog("MeetNote: auto-launched local backend [\(modeLabel)] (PID \(pid)) on 127.0.0.1:\(port)")
        } catch {
            try? logHandle?.close()
            NSLog("MeetNote: failed to auto-launch backend: \(error)")
            return
        }

        // Wait up to 12s for FastAPI readiness so SSE connects immediately on first try
        for _ in 0..<48 {
            if Task.isCancelled { return }
            try? await Task.sleep(nanoseconds: 250_000_000)
            if await isBackendHealthy() {
                return
            }
        }
    }

    private func isBackendHealthy() async -> Bool {
        guard let url = URL(string: "\(backendBaseURL)/api/settings") else { return false }
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 1.5
        cfg.timeoutIntervalForResource = 2.0
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        cfg.connectionProxyDictionary = [:]
        let session = URLSession(configuration: cfg)
        defer { session.invalidateAndCancel() }

        var req = URLRequest(url: url)
        req.timeoutInterval = 1.5
        do {
            let (data, resp) = try await session.data(for: req)
            guard let http = resp as? HTTPURLResponse, http.statusCode == 200 else { return false }
            if let text = String(data: data, encoding: .utf8),
               (text.contains("aliyun_asr_model") || text.contains("asr_provider")) {
                return true
            }
            return false
        } catch {
            return false
        }
    }

    private func rotateLogIfNeeded(_ logURL: URL) {
        let fm = FileManager.default
        guard let attrs = try? fm.attributesOfItem(atPath: logURL.path),
              let size = attrs[.size] as? NSNumber,
              size.int64Value > 5_242_880 else { return }
        let log1 = URL(fileURLWithPath: logURL.path + ".1")
        let log2 = URL(fileURLWithPath: logURL.path + ".2")
        try? fm.removeItem(at: log2)
        if fm.fileExists(atPath: log1.path) {
            try? fm.moveItem(at: log1, to: log2)
        }
        try? fm.moveItem(at: logURL, to: log1)
    }

    // MARK: - Setup

    private func setupNotifications() {
        // UNUserNotificationCenter requires a valid app bundle identifier
        guard Bundle.main.bundleIdentifier != nil else { return }
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        center.requestAuthorization(options: [.alert, .sound]) { [weak self] granted, _ in
            self?.notificationsEnabled = granted
        }
    }

    private func setupSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)

        let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        term.setEventHandler { [weak self] in
            self?.performGracefulStopSynchronously(notifyBackend: false)
            NSApplication.shared.terminate(nil)
        }
        term.resume()
        sigTermSource = term

        let intr = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        intr.setEventHandler { [weak self] in
            self?.performGracefulStopSynchronously(notifyBackend: false)
            NSApplication.shared.terminate(nil)
        }
        intr.resume()
        sigIntSource = intr
    }

    private func setupControlServer() {
        let server = LocalControlServer(socketPath: controlSocketPath, engine: engine, detector: detector)
        server.onStateChanged = { [weak self] in
            Task { @MainActor in
                self?.syncRecordingStateAndTimers()
            }
        }
        server.onShutdownRequested = { [weak self] in
            self?.performGracefulStopSynchronously(notifyBackend: false)
            NSApplication.shared.terminate(nil)
        }
        server.onShowPermissionGuide = { [weak self] in
            Task { @MainActor in
                guard let self = self, !self.isShuttingDown else { return }
                if self.popover.isShown {
                    self.popover.performClose(nil)
                }
                self.showPermissionGuide()
            }
        }
        do {
            try server.start()
            self.controlServer = server
        } catch {
            NSLog("MeetNote failed to start UDS control server at \(controlSocketPath): \(error)")
        }
    }

    private func setupStatusItemAndPopover() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.autosaveName = "com.meetnote.menubar.statusitem"
        statusItem.isVisible = true

        if let btn = statusItem.button {
            btn.font = NSFont.monospacedDigitSystemFont(ofSize: 12, weight: .medium)
            btn.imagePosition = .imageLeading
            btn.target = self
            btn.action = #selector(handleStatusItemClick(_:))
            btn.sendAction(on: [.leftMouseUp, .rightMouseUp])

            // Refresh icon colors immediately whenever menu bar switches between Light & Dark appearance
            appearanceObservation = btn.observe(\.effectiveAppearance, options: [.new]) { [weak self] _, _ in
                Task { @MainActor in
                    self?.refreshStatusBarAppearance()
                }
            }
        }

        // Also listen to system interface theme notifications (push-only, 0% idle CPU)
        themeObserver = DistributedNotificationCenter.default().addObserver(
            forName: Notification.Name("AppleInterfaceThemeChangedNotification"),
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                self?.refreshStatusBarAppearance()
            }
        }

        let actions = MenuBarPopoverActions(
            onStartRecording: { [weak self] mode, displayId, windowId, micUid, forceNew in
                guard let self = self else { return }
                self.engine.micTester.stop()
                Task {
                    _ = await self.bridge.startRecording(
                        mode: mode,
                        displayId: displayId,
                        windowId: windowId,
                        micDeviceUid: micUid,
                        autoStarted: false,
                        forceNew: forceNew
                    )
                    await MainActor.run { self.syncRecordingStateAndTimers() }
                }
            },
            onPauseRecording: { [weak self] in
                guard let self = self else { return }
                Task {
                    _ = await self.bridge.pauseRecording()
                    await MainActor.run { self.syncRecordingStateAndTimers() }
                }
            },
            onResumeRecording: { [weak self] in
                guard let self = self else { return }
                Task {
                    _ = await self.bridge.resumeRecording()
                    await MainActor.run { self.syncRecordingStateAndTimers() }
                }
            },
            onStopRecording: { [weak self] in
                guard let self = self else { return }
                Task {
                    _ = await self.bridge.stopRecording()
                    await MainActor.run { self.syncRecordingStateAndTimers() }
                }
            },
            onSetVideoSource: { [weak self] source in
                guard let self = self else { return }
                Task {
                    _ = await self.bridge.setVideoSource(source: source)
                    await MainActor.run { self.syncRecordingStateAndTimers() }
                }
            },
            onFinalizeMeetingNow: { [weak self] meetingId in
                guard let self = self else { return }
                Task {
                    _ = await self.bridge.finalizeMeetingNow(meetingId: meetingId)
                    await MainActor.run {
                        self.syncRejoinCountdownTimer()
                        self.refreshStatusBarAppearance()
                    }
                }
            },
            onBookmark: { [weak self] kind, note in
                guard let self = self else { return }
                Task {
                    await self.bridge.addBookmark(kind: kind, note: note)
                }
            },
            onToggleAutoSettings: { [weak self] autoRec, autoStop, mode in
                guard let self = self else { return }
                Task {
                    await self.bridge.syncAutoSettings(autoRecord: autoRec, autoStop: autoStop, captureMode: mode)
                }
            },
            onSelectDefaultTencentVideoSource: { [weak self] mode in
                guard let self = self else { return }
                Task {
                    await self.bridge.syncTencentVideoSourceMode(mode)
                }
            },
            onSelectMicDevice: { [weak self] uid in
                guard let self = self else { return }
                if self.engine.micTester.isActive {
                    self.engine.micTester.stop()
                }
                Task {
                    await self.bridge.syncMicDeviceUid(uid.isEmpty ? nil : uid)
                }
            },
            onToggleMicTest: { [weak self] in
                guard let self = self else { return }
                if self.engine.micTester.isActive {
                    self.engine.micTester.stop()
                    return
                }
                Task {
                    let uid = await MainActor.run { self.appState.selectedMicUid }
                    do {
                        _ = try await self.engine.micTester.start(deviceUid: uid.isEmpty ? nil : uid, durationSec: 15.0)
                    } catch {
                        await MainActor.run {
                            self.appState.showNotice(error.localizedDescription, kind: .warning, durationSec: 4.0)
                        }
                    }
                }
            },
            onRefreshEnvironment: { [weak self] in
                Task { @MainActor in
                    self?.refreshPermissionsAndEnv()
                }
            },
            onToggleLaunchAtLogin: { [weak self] enable in
                Task { @MainActor in
                    self?.setLaunchAtLogin(enable)
                }
            },
            onOpenDashboard: { [weak self] in
                self?.openDashboard()
            },
            onOpenMeeting: { [weak self] meetingId in
                guard let self = self else { return }
                self.popover.performClose(nil)
                self.openDashboard(pathSuffix: "/#meeting/\(meetingId)")
            },
            onOpenFolder: { [weak self] in
                guard let self = self else { return }
                let url = URL(fileURLWithPath: self.meetingsDir, isDirectory: true)
                try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
                NSWorkspace.shared.open(url)
            },
            onRequestScreenPermission: { [weak self] in
                guard let self = self else { return }
                Task { @MainActor in
                    if self.popover.isShown {
                        self.popover.performClose(nil)
                    }
                    Permissions.requestScreenRecording()
                    Permissions.openScreenRecordingSettings()
                    self.showPermissionGuide()
                }
            },
            onRequestMicPermission: { [weak self] in
                guard let app = self else { return }
                Task {
                    let granted = await Permissions.requestMicrophone()
                    await MainActor.run {
                        app.refreshPermissionsAndEnv()
                        if !granted {
                            Permissions.openMicrophoneSettings()
                        }
                    }
                }
            },
            onRefreshPermissions: { [weak self] in
                Task { @MainActor in
                    self?.refreshPermissionsAndEnv()
                }
            },
            onQuitApp: { [weak self] in
                self?.quitWithBackend()
            }
        )

        let pop = NSPopover()
        pop.behavior = .transient
        pop.animates = true
        pop.delegate = self
        pop.contentViewController = NSHostingController(
            rootView: MenuBarPopoverView(state: appState, actions: actions)
        )
        self.popover = pop
    }

    private func setupCallbacks() {
        engine.isTencentInCallProvider = { [weak self] in
            self?.detector.currentState().isInCall ?? false
        }
        engine.preCallLobbyWindowIdsProvider = { [weak self] in
            self?.preCallLobbyLock.withLock { $0 } ?? []
        }

        engine.onVideoSourceChanged = { [weak self] st in
            guard let self = self else { return }
            self.controlServer?.notifyStateChanged()
            Task { @MainActor in
                let prevKind = self.appState.activeVideoKind
                self.appState.isPaused = st.isPaused
                self.appState.pausedSeconds = st.pausedSeconds
                self.appState.videoSourceMode = st.videoSourceMode
                self.appState.activeVideoKind = st.activeVideoKind
                self.appState.targetTitle = st.targetTitle ?? ""
                self.appState.activeMicName = st.activeMicName
                self.appState.lowDiskWarning = st.lowDiskWarning
                self.syncWaveformTimer()
                self.refreshStatusBarAppearance()

                // Gently update Popover status bar on automatic self-share transitions (never pop up alerts/banners)
                if st.isRecording && st.videoSourceMode == "auto" && prevKind != st.activeVideoKind {
                    if st.activeVideoKind == "self_share_window" {
                        let titleText = st.targetTitle ?? "共享窗口"
                        self.appState.showNotice("已自动切录\(titleText)（仅录腾讯会议音频）", kind: .info, durationSec: 3.5)
                    } else if st.activeVideoKind == "self_share_display" {
                        self.appState.showNotice("检测到自共享屏幕，已自动切录当前屏幕", kind: .info, durationSec: 3.5)
                    } else if (prevKind == "self_share_window" || prevKind == "self_share_display")
                        && st.activeVideoKind == "meeting_window" {
                        self.appState.showNotice("共享已结束，已自动切回会议室窗口", kind: .success, durationSec: 3.0)
                    }
                }
            }
        }

        engine.onStatusNotice = { [weak self] text, kindStr in
            guard let self = self else { return }
            Task { @MainActor in
                let kind: InlineNotice.Kind
                switch kindStr {
                case "success": kind = .success
                case "warning": kind = .warning
                case "error": kind = .error
                default: kind = .info
                }
                self.appState.showNotice(text, kind: kind, durationSec: 4.0)
            }
        }

        engine.micTester.onStateChanged = { [weak self] snap in
            guard let self = self else { return }
            self.controlServer?.notifyMicTestChanged()
            Task { @MainActor in
                self.appState.micTestActive = snap.active
                self.appState.micTestLevel = snap.level
                self.appState.micTestPeak = snap.peak
                self.appState.micTestDeviceName = snap.deviceName
                self.syncMicTestUiTimer()
            }
        }

        engine.onLowDiskAutoStop = { [weak self] reason in
            guard let self = self else { return }
            Task {
                _ = await self.bridge.stopRecording(skipGrace: false)
                await MainActor.run {
                    self.appState.showNotice(reason, kind: .warning, durationSec: 6.0)
                    self.syncRecordingStateAndTimers()
                }
            }
        }

        engine.onUnexpectedStop = { [weak self] reason in
            guard let self = self else { return }
            Task {
                _ = await self.bridge.stopRecording()
                await MainActor.run {
                    self.appState.showNotice("录屏意外中断：\(reason)", kind: .error, durationSec: 5.0)
                    self.syncRecordingStateAndTimers()
                }
            }
        }

        detector.onStateChanged = { [weak self] tState in
            guard let self = self else { return }
            self.controlServer?.notifyStateChanged()
            self.updatePreCallLobbySnapshot(for: tState)
            let activeWin = WindowFinder.activeTencentWindowTitleViaCGWindowList(pids: Set(tState.pids))
            Task { @MainActor in
                self.appState.tencentRunning = tState.isRunning
                self.appState.tencentInCall = tState.isInCall
                self.appState.tencentActiveWindow = activeWin
                self.refreshStatusBarAppearance()
            }
        }

        // Auto-record when Tencent Meeting call audio stays active for autoRecordDelaySec (default 3s)
        detector.onCallStarted = { [weak self] in
            guard let self = self else { return }
            Task {
                let shouldAutoStart = await MainActor.run {
                    self.appState.autoRecordTencent && !self.engine.currentStatus().isRecording
                }
                guard shouldAutoStart else { return }
                let res = await self.bridge.startRecording(mode: "tencent_app", autoStarted: true, forceNew: false)
                if res.started {
                    await MainActor.run { self.syncRecordingStateAndTimers() }
                    if !res.continued {
                        self.sendNotification(
                            title: "MeetNote 已自动开始录制",
                            body: "检测到腾讯会议通话已激活，正在录制画面与双轨语音。",
                            meetingId: res.meetingId
                        )
                    }
                }
            }
        }

        // Auto-stop when Tencent Meeting call audio stops for autoStopDelaySec (default 15s)
        detector.onCallEnded = { [weak self] in
            guard let self = self else { return }
            Task {
                let st = self.engine.currentStatus()
                let shouldAutoStop = await MainActor.run {
                    self.appState.autoStopOnLeave && st.isRecording && st.mode == "tencent_app"
                }
                guard shouldAutoStop else { return }
                let stopRes = await self.bridge.stopRecording()
                if stopRes.stopped {
                    await MainActor.run { self.syncRecordingStateAndTimers() }
                    if stopRes.waitingRejoin {
                        self.sendNotification(
                            title: "MeetNote 正在等待重连续接",
                            body: "检测到腾讯会议已断开，重连将自动续接为第 \(stopRes.partCount + 1) 段，或在菜单栏点击「立即生成纪要」。",
                            meetingId: stopRes.meetingId ?? st.meetingId
                        )
                    } else {
                        self.sendNotification(
                            title: "MeetNote 已自动停止录制",
                            body: "检测到腾讯会议已结束，正在为您快速封装并生成会议纪要。",
                            meetingId: stopRes.meetingId ?? st.meetingId
                        )
                    }
                }
            }
        }

        bridge.onSettingsSynced = { [weak self] joinSec, leaveSec in
            self?.detector.updateDelays(joinDelaySec: joinSec, leaveDelaySec: leaveSec)
        }

        bridge.onBackendCrashDetected = { [weak self] in
            await self?.handleBackendCrashSelfHeal()
        }

        bridge.onVisualStateDirty = { [weak self] in
            Task { @MainActor in
                self?.syncRejoinCountdownTimer()
                self?.refreshStatusBarAppearance()
            }
        }

        bridge.onRecordingContinued = { [weak self] meetingId, partCount in
            self?.sendNotification(
                title: "MeetNote 已自动续接录制",
                body: "已自动续接上一场会议（第 \(partCount) 段）",
                meetingId: meetingId
            )
        }

        bridge.onMeetingCompleted = { [weak self] item in
            let durStr = CaptureEngine.formatElapsedDuration(item.durationSeconds)
            let sizeMB = item.finalBytes > 0 ? String(format: " · %.1f MB", Double(item.finalBytes) / (1024 * 1024)) : ""
            self?.sendNotification(
                title: "会议纪要已就绪",
                body: "\(item.title)（\(durStr)\(sizeMB)），点击查看纪要与逐字稿。",
                meetingId: item.id
            )
        }
    }

    // MARK: - Launch at Login (SMAppService.mainApp)

    @MainActor
    private func refreshLaunchAtLoginState() {
        appState.launchAtLogin = (SMAppService.mainApp.status == .enabled)
    }

    @MainActor
    private func setLaunchAtLogin(_ enable: Bool) {
        let service = SMAppService.mainApp
        do {
            if enable {
                try service.register()
                let st = service.status
                appState.launchAtLogin = (st == .enabled)
                if st == .enabled {
                    appState.showNotice("已开启开机自动启动", kind: .success, durationSec: 2.5)
                } else if st == .requiresApproval {
                    appState.showNotice("请在「系统设置 → 登录项」中允许 MeetNote", kind: .info, durationSec: 4.5)
                }
            } else {
                try service.unregister()
                appState.launchAtLogin = (service.status == .enabled)
                appState.showNotice("已关闭开机自动启动", kind: .info, durationSec: 2.5)
            }
        } catch {
            appState.launchAtLogin = (service.status == .enabled)
            appState.showNotice("开机自启设置失败：\(error.localizedDescription)", kind: .warning, durationSec: 4.0)
        }
    }

    // MARK: - Status Item Click & Right-Click Quick Menu

    @objc private func handleStatusItemClick(_ sender: AnyObject?) {
        let event = NSApp.currentEvent
        let isRightClick = event?.type == .rightMouseUp
            || (event?.type == .leftMouseUp && (event?.modifierFlags.contains(.control) ?? false))

        if isRightClick {
            if popover.isShown {
                popover.performClose(sender)
            }
            showContextMenu()
        } else {
            togglePopover(sender)
        }
    }

    private func showContextMenu() {
        guard let button = statusItem.button else { return }
        let (isRecording, isPaused, waitingMeeting) = MainActor.assumeIsolated {
            (appState.isRecording, appState.isPaused, appState.waitingRejoinMeeting)
        }

        let menu = NSMenu()
        menu.autoenablesItems = false

        if isRecording {
            let pauseItem = NSMenuItem(
                title: isPaused ? "继续录制" : "暂停录制",
                action: #selector(menuTogglePauseRecording),
                keyEquivalent: ""
            )
            pauseItem.target = self
            menu.addItem(pauseItem)

            let stopItem = NSMenuItem(
                title: "停止录制并生成纪要",
                action: #selector(menuStopRecording),
                keyEquivalent: ""
            )
            stopItem.target = self
            menu.addItem(stopItem)
        } else {
            if waitingMeeting != nil {
                let finalizeItem = NSMenuItem(
                    title: "立即生成纪要（结束续接等待）",
                    action: #selector(menuFinalizeWaitingNow),
                    keyEquivalent: ""
                )
                finalizeItem.target = self
                menu.addItem(finalizeItem)
            }
            let startItem = NSMenuItem(
                title: waitingMeeting != nil ? "续接录制上一场会议" : "开始录制",
                action: #selector(menuStartRecording),
                keyEquivalent: ""
            )
            startItem.target = self
            menu.addItem(startItem)
        }

        menu.addItem(.separator())

        let dashItem = NSMenuItem(
            title: "打开管理台",
            action: #selector(menuOpenDashboard),
            keyEquivalent: ""
        )
        dashItem.target = self
        menu.addItem(dashItem)

        let perms = Permissions.currentStatus()
        let permsReady = perms.screenRecording && perms.microphone == "authorized"
        let permItem = NSMenuItem(
            title: permsReady ? "检查权限" : "检查与引导权限",
            action: #selector(menuCheckPermissions),
            keyEquivalent: ""
        )
        permItem.target = self
        menu.addItem(permItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(
            title: "退出 MeetNote",
            action: #selector(menuQuitApp),
            keyEquivalent: "q"
        )
        quitItem.target = self
        menu.addItem(quitItem)

        menu.popUp(positioning: nil, at: NSPoint(x: 0, y: button.bounds.height + 4), in: button)
    }

    @objc private func menuStartRecording() {
        Task {
            let mode = await MainActor.run { self.appState.defaultMode }
            _ = await self.bridge.startRecording(mode: mode, autoStarted: false, forceNew: false)
            await MainActor.run { self.syncRecordingStateAndTimers() }
        }
    }

    @objc private func menuFinalizeWaitingNow() {
        Task {
            guard let mid = await MainActor.run(body: { self.appState.waitingRejoinMeeting?.id }) else { return }
            _ = await self.bridge.finalizeMeetingNow(meetingId: mid)
            await MainActor.run {
                self.syncRejoinCountdownTimer()
                self.refreshStatusBarAppearance()
            }
        }
    }

    @objc private func menuTogglePauseRecording() {
        Task {
            let isPaused = await MainActor.run { self.appState.isPaused }
            if isPaused {
                _ = await self.bridge.resumeRecording()
            } else {
                _ = await self.bridge.pauseRecording()
            }
            await MainActor.run { self.syncRecordingStateAndTimers() }
        }
    }

    @objc private func menuStopRecording() {
        Task {
            _ = await self.bridge.stopRecording()
            await MainActor.run { self.syncRecordingStateAndTimers() }
        }
    }

    @objc private func menuOpenDashboard() {
        openDashboard()
    }

    @objc private func menuCheckPermissions() {
        MainActor.assumeIsolated {
            self.refreshPermissionsAndEnv()
            if self.appState.screenRecordingOK && self.appState.micAuthStatus == "authorized" {
                self.appState.showNotice("录屏与麦克风权限均已就绪", kind: .success, durationSec: 3.5)
                self.showPopover()
            } else {
                if self.popover.isShown {
                    self.popover.performClose(nil)
                }
                if !self.appState.screenRecordingOK {
                    Permissions.requestScreenRecording()
                    Permissions.openScreenRecordingSettings()
                } else if self.appState.micAuthStatus == "denied" || self.appState.micAuthStatus == "restricted" {
                    Permissions.openMicrophoneSettings()
                }
                self.showPermissionGuide()
            }
        }
    }

    // MARK: - Floating Permission Guide & Graceful Self-Relaunch

    @MainActor
    private func showPermissionGuide() {
        if permissionGuideController == nil {
            permissionGuideController = PermissionGuideWindowController(
                onPermissionsChanged: { [weak self] status in
                    guard let self = self else { return }
                    self.appState.screenRecordingOK = status.screenRecording
                    self.appState.micAuthStatus = status.microphone
                },
                onRestartApp: { [weak self] in
                    self?.relaunchSelfWithoutStoppingBackend()
                }
            )
        }
        permissionGuideController?.show()
    }

    @MainActor
    private func relaunchSelfWithoutStoppingBackend() {
        popover.performClose(nil)
        permissionGuideController?.close()

        let bundlePath = Bundle.main.bundleURL.standardizedFileURL.path
        performGracefulStopSynchronously(notifyBackend: false)

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/sh")
        proc.arguments = ["-c", "sleep 0.45; open -n \"$1\"", "_", bundlePath]
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
        } catch {
            NSLog("MeetNote: failed to spawn self-relaunch helper: \(error)")
        }

        NSApplication.shared.terminate(nil)
    }

    @objc private func menuQuitApp() {
        quitWithBackend()
    }

    // MARK: - Popover Lifecycle (Zero Idle Timers)

    @objc private func togglePopover(_ sender: AnyObject?) {
        if popover.isShown {
            popover.performClose(sender)
        } else {
            // Run synchronously inside the mouse-click NSEvent turn so macOS 14/15
            // grants activation immediately and renders active control tint colors.
            MainActor.assumeIsolated {
                self.showPopover()
            }
        }
    }

    @MainActor
    private func showPopover() {
        guard let button = statusItem.button else { return }
        statusItem.isVisible = true
        refreshPermissionsAndEnv()
        refreshLaunchAtLoginState()
        syncRecordingStateAndTimers()
        Task {
            await self.bridge.fetchRecentMeetings()
        }
        NSApplication.shared.activate(ignoringOtherApps: true)
        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        activatePopoverWindow()
    }

    @MainActor
    private func activatePopoverWindow() {
        NSApplication.shared.activate(ignoringOtherApps: true)
        if let popWindow = popover.contentViewController?.view.window {
            popWindow.makeKey()
        }
    }

    func popoverDidShow(_ notification: Notification) {
        MainActor.assumeIsolated {
            self.appState.isPopoverShown = true
            self.activatePopoverWindow()
            self.syncWaveformTimer()
            self.syncMicTestUiTimer()
            self.syncRejoinCountdownTimer()
            // Ensure key-window status once WindowServer completes accessory-app activation on macOS 15
            DispatchQueue.main.async { [weak self] in
                guard let self, self.popover.isShown else { return }
                self.activatePopoverWindow()
            }
        }
    }

    func popoverDidClose(_ notification: Notification) {
        // Strictly stop pre-meeting mic test when Popover closes (0% idle CPU)
        engine.micTester.stop()
        MainActor.assumeIsolated {
            self.appState.isPopoverShown = false
            self.syncWaveformTimer()
            self.syncMicTestUiTimer()
            self.syncRejoinCountdownTimer()
            // When closed via Esc or clicking the status icon again, yield focus back
            // to the user's previous app instead of leaving an invisible active accessory app.
            let guideVisible = self.permissionGuideController?.isVisible ?? false
            if NSApplication.shared.isActive && !guideVisible {
                NSApplication.shared.deactivate()
            }
        }
    }

    // MARK: - Pre-Call Lobby Baseline Snapshot (Zero Idle Polling)

    private func updatePreCallLobbySnapshot(for tState: TencentMeetingState) {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.preCallLobbySnapshotWork?.cancel()
            self.preCallLobbySnapshotWork = nil

            if !tState.isRunning {
                self.preCallLobbyLock.withLock { $0.removeAll() }
                return
            }

            // While in a call, freeze the pre-call baseline so the active meeting room is never added.
            if tState.isInCall {
                return
            }

            let pids = Set(tState.pids)
            let immediate = WindowFinder.snapshotPreCallLobbyWindowIdsViaCGWindowList(pids: pids)
            if !immediate.isEmpty {
                self.preCallLobbyLock.withLock { $0.formUnion(immediate) }
            }

            // Re-snapshot once after 2.0s (covers freshly launched Tencent lobby creation and
            // avoids recording a just-closing room window right after call end).
            let work = DispatchWorkItem { [weak self] in
                guard let self = self else { return }
                let latest = self.detector.currentState()
                guard latest.isRunning && !latest.isInCall else { return }
                let fresh = WindowFinder.snapshotPreCallLobbyWindowIdsViaCGWindowList(pids: Set(latest.pids))
                self.preCallLobbyLock.withLock { $0 = fresh }
            }
            self.preCallLobbySnapshotWork = work
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.0, execute: work)
        }
    }

    // MARK: - Active-Only Timers & High-Contrast Menu Bar Icon

    @MainActor
    private func refreshPermissionsAndEnv() {
        let perms = Permissions.currentStatus()
        appState.screenRecordingOK = perms.screenRecording
        appState.micAuthStatus = perms.microphone

        let tState = detector.currentState()
        if tState.isRunning && !tState.isInCall {
            let idleLobbies = WindowFinder.snapshotPreCallLobbyWindowIdsViaCGWindowList(pids: Set(tState.pids))
            if !idleLobbies.isEmpty {
                preCallLobbyLock.withLock { $0.formUnion(idleLobbies) }
            }
        }
        appState.tencentRunning = tState.isRunning
        appState.tencentInCall = tState.isInCall
        appState.tencentActiveWindow = WindowFinder.activeTencentWindowTitleViaCGWindowList(pids: Set(tState.pids))
        appState.activeMicName = CaptureEngine.defaultInputDeviceName()
        appState.audioInputs = AudioDeviceManager.listInputDevices()

        // On-demand display & shareable window enumeration (zero background polling)
        Task { [weak self] in
            guard let self = self else { return }
            let env = await WindowFinder.inspectEnvironment(meetingState: tState)
            await MainActor.run {
                self.appState.audioInputs = env.audioInputs
                self.appState.displays = env.displays
                self.appState.shareableWindows = env.shareableWindows
                if self.appState.selectedDisplayId != 0 &&
                    !env.displays.contains(where: { $0.displayId == self.appState.selectedDisplayId }) {
                    self.appState.selectedDisplayId = 0
                }
                if self.appState.selectedWindowId == 0 ||
                    !env.shareableWindows.contains(where: { $0.windowId == self.appState.selectedWindowId }) {
                    self.appState.selectedWindowId = env.shareableWindows.first?.windowId ?? 0
                }
            }
        }
    }

    @MainActor
    private func syncRecordingStateAndTimers() {
        let st = engine.currentStatus()
        let wasRecording = appState.isRecording
        appState.isRecording = st.isRecording
        appState.isPaused = st.isPaused
        appState.pausedSeconds = st.pausedSeconds
        appState.meetingId = st.meetingId
        appState.recordingMode = st.mode
        appState.targetTitle = st.targetTitle ?? ""
        appState.elapsedSeconds = st.elapsedSeconds
        appState.micLevel = st.micLevel
        appState.remoteLevel = st.remoteLevel
        appState.micMutedWarning = st.micMutedWarning
        appState.autoStarted = st.autoStarted
        appState.videoSourceMode = st.videoSourceMode
        appState.activeVideoKind = st.activeVideoKind
        appState.activeMicName = st.activeMicName
        appState.lowDiskWarning = st.lowDiskWarning
        appState.micTestActive = st.micTestActive
        appState.micTestLevel = st.micTestLevel
        appState.micTestPeak = st.micTestPeak

        if st.isRecording {
            if !wasRecording {
                appState.resetWaveform()
            }
            if recordingStatusTimer == nil {
                let t = Timer(timeInterval: 0.5, repeats: true) { [weak self] _ in
                    Task { @MainActor in
                        self?.tickRecordingStatus()
                    }
                }
                RunLoop.main.add(t, forMode: .common)
                recordingStatusTimer = t
            }
        } else {
            recordingStatusTimer?.invalidate()
            recordingStatusTimer = nil
        }

        syncWaveformTimer()
        syncMicTestUiTimer()
        syncRejoinCountdownTimer()
        refreshStatusBarAppearance()
    }

    @MainActor
    private func tickRecordingStatus() {
        let st = engine.currentStatus()
        if !st.isRecording {
            syncRecordingStateAndTimers()
            return
        }
        appState.isPaused = st.isPaused
        appState.pausedSeconds = st.pausedSeconds
        appState.elapsedSeconds = st.elapsedSeconds
        appState.micLevel = st.micLevel
        appState.remoteLevel = st.remoteLevel
        appState.micMutedWarning = st.micMutedWarning
        appState.videoSourceMode = st.videoSourceMode
        appState.activeVideoKind = st.activeVideoKind
        appState.targetTitle = st.targetTitle ?? ""
        appState.activeMicName = st.activeMicName
        appState.lowDiskWarning = st.lowDiskWarning
        refreshStatusBarAppearance()
    }

    @MainActor
    private func syncWaveformTimer() {
        if appState.isRecording && !appState.isPaused && appState.isPopoverShown {
            if waveformTimer == nil {
                let t = Timer(timeInterval: 1.0 / 30.0, repeats: true) { [weak self] _ in
                    Task { @MainActor in
                        guard let self = self else { return }
                        let st = self.engine.currentStatus()
                        self.appState.micLevel = st.micLevel
                        self.appState.remoteLevel = st.remoteLevel
                        self.appState.appendWaveformSample(mic: st.micLevel, remote: st.remoteLevel)
                    }
                }
                RunLoop.main.add(t, forMode: .common)
                waveformTimer = t
            }
        } else {
            waveformTimer?.invalidate()
            waveformTimer = nil
        }
    }

    @MainActor
    private func syncMicTestUiTimer() {
        if appState.isPopoverShown && !appState.isRecording && engine.micTester.isActive {
            if micTestUiTimer == nil {
                let t = Timer(timeInterval: 0.05, repeats: true) { [weak self] _ in
                    Task { @MainActor in
                        guard let self = self else { return }
                        let snap = self.engine.micTester.snapshot()
                        self.appState.micTestActive = snap.active
                        self.appState.micTestLevel = snap.level
                        self.appState.micTestPeak = snap.peak
                        self.appState.micTestDeviceName = snap.deviceName
                        if !snap.active {
                            self.syncMicTestUiTimer()
                        }
                    }
                }
                RunLoop.main.add(t, forMode: .common)
                micTestUiTimer = t
            }
        } else {
            micTestUiTimer?.invalidate()
            micTestUiTimer = nil
        }
    }

    @MainActor
    private func syncRejoinCountdownTimer() {
        if appState.isPopoverShown && !appState.isRecording && appState.hasWaitingRejoin {
            appState.countdownNow = Date()
            if rejoinCountdownTimer == nil {
                let t = Timer(timeInterval: 1.0, repeats: true) { [weak self] _ in
                    Task { @MainActor in
                        guard let self = self else { return }
                        if !self.appState.isPopoverShown || self.appState.isRecording || !self.appState.hasWaitingRejoin {
                            self.syncRejoinCountdownTimer()
                            return
                        }
                        self.appState.countdownNow = Date()
                    }
                }
                RunLoop.main.add(t, forMode: .common)
                rejoinCountdownTimer = t
            }
        } else {
            rejoinCountdownTimer?.invalidate()
            rejoinCountdownTimer = nil
        }
    }

    private static func isDarkAppearance(_ appearance: NSAppearance?) -> Bool {
        let eff = appearance ?? NSApp.effectiveAppearance
        let match = eff.bestMatch(from: [.darkAqua, .vibrantDark, .aqua, .vibrantLight])
        return match == .darkAqua || match == .vibrantDark
    }

    @MainActor
    private func refreshStatusBarAppearance() {
        statusItem.isVisible = true
        guard let button = statusItem.button else { return }
        let isDark = Self.isDarkAppearance(button.effectiveAppearance)

        if appState.isRecording {
            // State 1: Recording or Paused (MM:SS under 1h, H:MM:SS at/above 3600s -> 0px jitter)
            let formatted = CaptureEngine.formatElapsedDuration(appState.elapsedSeconds)
            let timeStr = " " + formatted
            if appState.isPaused {
                let amberColor = isDark
                    ? NSColor(srgbRed: 1.0, green: 0.68, blue: 0.16, alpha: 1.0)
                    : NSColor(srgbRed: 0.85, green: 0.47, blue: 0.02, alpha: 1.0)
                let img = NSImage(systemSymbolName: "pause.circle.fill", accessibilityDescription: "已暂停")
                img?.isTemplate = false
                let colored = img?.withSymbolConfiguration(NSImage.SymbolConfiguration(paletteColors: [amberColor]))
                button.image = colored ?? img
                button.title = timeStr
                button.toolTip = "MeetNote 已暂停录制 (\(formatted))"
            } else {
                let redColor = isDark
                    ? NSColor(srgbRed: 1.0, green: 0.27, blue: 0.23, alpha: 1.0)
                    : NSColor.systemRed
                let img = NSImage(systemSymbolName: "record.circle.fill", accessibilityDescription: "录制中")
                img?.isTemplate = false
                let colored = img?.withSymbolConfiguration(NSImage.SymbolConfiguration(paletteColors: [redColor]))
                button.image = colored ?? img
                button.title = timeStr
                button.toolTip = "MeetNote 正在录制 (\(formatted))"
            }
            return
        }

        button.title = ""

        if let waiting = appState.waitingRejoinMeeting {
            // State 2: Waiting for 40-min Rejoin Continuation (crisp waveform glyph + warm amber badge, 0 idle timers)
            button.image = Self.makeWaitingRejoinIcon(isDark: isDark)
            button.toolTip = "MeetNote：等待重连续接（已录 \(waiting.partCount) 段，点击查看倒计时或立即生成纪要）"
            return
        }

        if let proc = appState.activeProcessingMeeting {
            // State 3: Background Processing (crisp 18x18 dark/light adaptive progress ring)
            button.image = Self.makeProgressRingImage(progress: Double(proc.progress) / 100.0, isDark: isDark)
            button.toolTip = "MeetNote 处理中：\(proc.stageShortLabel) (\(proc.progress)%)"
            return
        }

        if appState.tencentRunning || appState.tencentInCall {
            // State 3: Tencent Meeting Ready / In-Call (high-contrast white/black custom glyph + emerald badge)
            button.image = Self.makeReadyDotIcon(inCall: appState.tencentInCall, isDark: isDark)
            button.toolTip = appState.tencentInCall ? "MeetNote：检测到腾讯会议通话中" : "MeetNote：腾讯会议已就绪"
            return
        }

        // State 4: Pure Idle (custom 18x18 rounded-box 4-bar waveform, template = true for native dark/light adaptation)
        button.image = Self.makeIdleMenuBarIcon()
        button.toolTip = "MeetNote 待机（左键控制面板 / 右键快捷菜单）"
    }

    /// Draws the signature 18x18pt MeetNote rounded square + 4 bold M-waveform bars in the given stroke color.
    private static func drawMeetNoteWaveformGlyph(in rect: NSRect, color: NSColor) {
        color.setStroke()

        // Crisp rounded outer frame (15x14pt centered in 18x18pt)
        let frameRect = NSRect(x: 1.5, y: 2.0, width: 15.0, height: 14.0)
        let box = NSBezierPath(roundedRect: frameRect, xRadius: 3.8, yRadius: 3.8)
        box.lineWidth = 1.55
        box.lineJoinStyle = .round
        box.stroke()

        // 4 bold vertical rounded-cap waveform bars (M-wave rhythm matching AppIcon)
        let bars: [(x: CGFloat, height: CGFloat)] = [
            (5.1, 4.4),
            (7.7, 8.0),
            (10.3, 4.8),
            (12.9, 7.6),
        ]
        let midY = rect.midY
        for bar in bars {
            let line = NSBezierPath()
            line.move(to: NSPoint(x: bar.x, y: midY - bar.height / 2.0))
            line.line(to: NSPoint(x: bar.x, y: midY + bar.height / 2.0))
            line.lineWidth = 1.55
            line.lineCapStyle = .round
            line.stroke()
        }
    }

    private static func makeIdleMenuBarIcon() -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let img = NSImage(size: size, flipped: false) { rect in
            Self.drawMeetNoteWaveformGlyph(in: rect, color: .black)
            return true
        }
        img.isTemplate = true
        img.accessibilityDescription = "MeetNote"
        return img
    }

    private static func makeProgressRingImage(progress: Double, isDark: Bool) -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let img = NSImage(size: size, flipped: false) { rect in
            let center = NSPoint(x: rect.midX, y: rect.midY)
            let radius: CGFloat = 6.8

            let trackColor = isDark
                ? NSColor.white.withAlphaComponent(0.30)
                : NSColor.black.withAlphaComponent(0.22)
            let arcColor = isDark
                ? NSColor(srgbRed: 0.35, green: 0.68, blue: 1.0, alpha: 1.0)
                : NSColor(srgbRed: 0.0, green: 0.48, blue: 1.0, alpha: 1.0)
            let coreColor = isDark
                ? NSColor.white.withAlphaComponent(0.92)
                : NSColor.black.withAlphaComponent(0.84)

            let track = NSBezierPath()
            track.appendArc(withCenter: center, radius: radius, startAngle: 0, endAngle: 360)
            track.lineWidth = 2.0
            trackColor.setStroke()
            track.stroke()

            let clamped = max(0.08, min(1.0, progress))
            let arc = NSBezierPath()
            arc.appendArc(
                withCenter: center,
                radius: radius,
                startAngle: 90,
                endAngle: 90 - CGFloat(clamped * 360.0),
                clockwise: true
            )
            arc.lineWidth = 2.2
            arc.lineCapStyle = .round
            arcColor.setStroke()
            arc.stroke()

            // Crisp miniature 3-bar waveform inside ring so MeetNote stays identifiable while processing
            coreColor.setStroke()
            let miniBars: [(x: CGFloat, h: CGFloat)] = [
                (center.x - 2.4, 3.2),
                (center.x, 5.4),
                (center.x + 2.4, 3.8),
            ]
            for b in miniBars {
                let p = NSBezierPath()
                p.move(to: NSPoint(x: b.x, y: center.y - b.h / 2.0))
                p.line(to: NSPoint(x: b.x, y: center.y + b.h / 2.0))
                p.lineWidth = 1.3
                p.lineCapStyle = .round
                p.stroke()
            }
            return true
        }
        img.isTemplate = false
        img.accessibilityDescription = "MeetNote 处理中"
        return img
    }

    private static func makeWaitingRejoinIcon(isDark: Bool) -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let img = NSImage(size: size, flipped: false) { rect in
            let fgColor = isDark
                ? NSColor.white.withAlphaComponent(0.96)
                : NSColor.black.withAlphaComponent(0.88)
            Self.drawMeetNoteWaveformGlyph(in: rect, color: fgColor)

            let badgeSize: CGFloat = 6.4
            let badgeRect = NSRect(x: rect.width - badgeSize - 0.3, y: 0.7, width: badgeSize, height: badgeSize)

            if let cgCtx = NSGraphicsContext.current?.cgContext {
                cgCtx.saveGState()
                cgCtx.setBlendMode(.clear)
                let cutout = badgeRect.insetBy(dx: -1.1, dy: -1.1)
                cgCtx.fillEllipse(in: cutout)
                cgCtx.restoreGState()
            }

            let amberColor = isDark
                ? NSColor(srgbRed: 1.0, green: 0.68, blue: 0.16, alpha: 1.0) // #FFAD29
                : NSColor(srgbRed: 0.88, green: 0.48, blue: 0.02, alpha: 1.0) // #E07A05
            amberColor.setFill()
            NSBezierPath(ovalIn: badgeRect).fill()
            return true
        }
        img.isTemplate = false
        img.accessibilityDescription = "MeetNote 等待重连续接"
        return img
    }

    private static func makeReadyDotIcon(inCall: Bool, isDark: Bool) -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let img = NSImage(size: size, flipped: false) { rect in
            // Explicit pure white on dark menu bar / pure black on light menu bar (fixes dark-mode invisibility)
            let fgColor = isDark
                ? NSColor.white.withAlphaComponent(0.96)
                : NSColor.black.withAlphaComponent(0.88)
            Self.drawMeetNoteWaveformGlyph(in: rect, color: fgColor)

            let dotSize: CGFloat = inCall ? 6.0 : 5.2
            let dotRect = NSRect(x: rect.width - dotSize - 0.3, y: 0.7, width: dotSize, height: dotSize)

            // Punch out a crisp clearance ring so the emerald badge never muddies the outer frame
            if let cgCtx = NSGraphicsContext.current?.cgContext {
                cgCtx.saveGState()
                cgCtx.setBlendMode(.clear)
                let cutout = dotRect.insetBy(dx: -1.1, dy: -1.1)
                cgCtx.fillEllipse(in: cutout)
                cgCtx.restoreGState()
            }

            let dotColor: NSColor
            if inCall {
                dotColor = isDark
                    ? NSColor(srgbRed: 0.19, green: 0.82, blue: 0.35, alpha: 1.0) // #30D158
                    : NSColor(srgbRed: 0.14, green: 0.54, blue: 0.24, alpha: 1.0) // #248A3D
            } else {
                dotColor = isDark
                    ? NSColor(srgbRed: 0.20, green: 0.83, blue: 0.60, alpha: 1.0) // #34D399
                    : NSColor(srgbRed: 0.05, green: 0.58, blue: 0.53, alpha: 1.0) // #0D9488
            }
            dotColor.setFill()
            NSBezierPath(ovalIn: dotRect).fill()
            return true
        }
        img.isTemplate = false
        img.accessibilityDescription = inCall ? "MeetNote 腾讯会议通话中" : "MeetNote 腾讯会议已就绪"
        return img
    }

    // MARK: - Notifications & Deep Linking

    private func sendNotification(title: String, body: String, meetingId: String?) {
        guard notificationsEnabled, Bundle.main.bundleIdentifier != nil else { return }
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = body
        content.sound = .default
        if let mid = meetingId {
            content.userInfo = ["meetingId": mid]
        }
        let req = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
        UNUserNotificationCenter.current().add(req)
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        if let mid = response.notification.request.content.userInfo["meetingId"] as? String, !mid.isEmpty {
            openURL("\(backendBaseURL)/#meeting/\(mid)")
        } else {
            openURL(backendBaseURL)
        }
        completionHandler()
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }

    private func openDashboard(pathSuffix: String = "") {
        let target = pathSuffix.isEmpty ? backendBaseURL : "\(backendBaseURL)\(pathSuffix)"
        if isStandaloneBundle {
            Task { [weak self] in
                guard let self = self else { return }
                if let bootTask = self.backendLaunchTask {
                    _ = await bootTask.value
                }
                if !(await self.isBackendHealthy()) {
                    await self.ensureBackendRunningIfNeeded()
                }
                await MainActor.run {
                    self.openURL(target)
                }
            }
        } else {
            openURL(target)
        }
    }

    private func openURL(_ str: String) {
        if let url = URL(string: str) {
            NSWorkspace.shared.open(url)
        }
    }

    // MARK: - Graceful Coordinated Shutdown

    private func quitWithBackend() {
        popover.performClose(nil)
        MainActor.assumeIsolated {
            permissionGuideController?.close()
        }
        Task {
            if engine.currentStatus().isRecording {
                _ = await bridge.stopRecording()
            }
            await bridge.notifyBackendSystemShutdown()
            await MainActor.run {
                self.performGracefulStopSynchronously(notifyBackend: false)
                NSApplication.shared.terminate(nil)
            }
        }
    }

    private func performGracefulStopSynchronously(notifyBackend: Bool) {
        guard !isShuttingDown else { return }
        isShuttingDown = true

        backendLaunchTask?.cancel()
        backendLaunchTask = nil

        appearanceObservation?.invalidate()
        appearanceObservation = nil
        if let obs = themeObserver {
            DistributedNotificationCenter.default().removeObserver(obs)
            themeObserver = nil
        }

        recordingStatusTimer?.invalidate()
        recordingStatusTimer = nil
        waveformTimer?.invalidate()
        waveformTimer = nil
        micTestUiTimer?.invalidate()
        micTestUiTimer = nil
        rejoinCountdownTimer?.invalidate()
        rejoinCountdownTimer = nil

        if Thread.isMainThread {
            MainActor.assumeIsolated {
                permissionGuideController?.close()
            }
        }

        engine.micTester.stop()
        bridge.stopSSE()
        detector.stop()

        if engine.currentStatus().isRecording {
            let sem = DispatchSemaphore(value: 0)
            Task.detached(priority: .userInitiated) { [engine] in
                _ = try? await engine.stop()
                sem.signal()
            }
            // Wait up to 3.0 seconds for fragmented MP4/M4A writers & capture_meta.json to flush cleanly
            _ = sem.wait(timeout: .now() + 3.0)
        }

        controlServer?.stop()
        controlServer = nil

        if notifyBackend {
            let sem = DispatchSemaphore(value: 0)
            Task.detached { [bridge] in
                await bridge?.notifyBackendSystemShutdown()
                sem.signal()
            }
            _ = sem.wait(timeout: .now() + 1.5)
        }
    }
}
