import Foundation
import Combine
import MeetCaptureCore

enum ISO8601DateParser {
    static func parse(_ raw: String?) -> Date? {
        guard let str = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !str.isEmpty else {
            return nil
        }
        let frac = ISO8601DateFormatter()
        frac.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = frac.date(from: str) {
            return d
        }
        let plain = ISO8601DateFormatter()
        plain.formatOptions = [.withInternetDateTime]
        if let d = plain.date(from: str) {
            return d
        }
        // Fallback for local timezone-less ISO-8601 strings from Python datetime.isoformat()
        let formats = [
            "yyyy-MM-dd'T'HH:mm:ss.SSSSSS",
            "yyyy-MM-dd'T'HH:mm:ss.SSS",
            "yyyy-MM-dd'T'HH:mm:ss"
        ]
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.timeZone = TimeZone.current
        for fmt in formats {
            df.dateFormat = fmt
            if let d = df.date(from: str) {
                return d
            }
        }
        return nil
    }
}

struct StartRecordingResult: Sendable {
    let started: Bool
    let continued: Bool
    let partCount: Int
    let meetingId: String?
    let title: String?
}

struct StopRecordingResult: Sendable {
    let stopped: Bool
    let waitingRejoin: Bool
    let meetingId: String?
    let partCount: Int
}

struct RecentMeetingItem: Identifiable, Equatable, Sendable {
    let id: String
    var title: String
    var createdAt: String
    var stage: String
    var stageMessage: String
    var progress: Int
    var durationSeconds: Double
    var finalBytes: Int64
    var autoStarted: Bool
    var partCount: Int
    var rejoinDeadline: String?

    var isWaitingRejoin: Bool {
        stage == "waiting_rejoin"
    }

    var isProcessing: Bool {
        stage == "queued" || stage == "compressing" || stage == "transcribing" || stage == "summarizing"
    }

    var stageShortLabel: String {
        switch stage {
        case "recording": return "录制中"
        case "waiting_rejoin": return "等待续接"
        case "queued": return "排队处理"
        case "compressing": return "快速封装"
        case "transcribing": return "语音转写"
        case "summarizing": return "生成纪要"
        case "completed": return "已完成"
        case "failed": return "处理异常"
        default: return stage
        }
    }

    func remainingRejoinSeconds(at now: Date) -> Int? {
        guard isWaitingRejoin, let deadline = ISO8601DateParser.parse(rejoinDeadline) else {
            return nil
        }
        return max(0, Int(ceil(deadline.timeIntervalSince(now))))
    }
}

struct InlineNotice: Equatable {
    enum Kind {
        case info, success, warning, error
    }
    let kind: Kind
    let text: String
}

@MainActor
final class AppBarState: ObservableObject {
    // Capture live state
    @Published var isRecording: Bool = false
    @Published var isPaused: Bool = false
    @Published var pausedSeconds: Double = 0
    @Published var meetingId: String? = nil
    @Published var recordingMode: String? = nil
    @Published var targetTitle: String = ""
    @Published var elapsedSeconds: Double = 0
    @Published var micLevel: Float = 0
    @Published var remoteLevel: Float = 0
    @Published var micMutedWarning: Bool = false
    @Published var autoStarted: Bool = false
    @Published var videoSourceMode: String = "auto"
    @Published var activeVideoKind: String = "meeting_window"
    @Published var activeMicName: String? = nil
    @Published var lowDiskWarning: Bool = false

    // Pre-meeting mic test & selectable capture targets (v2.3)
    @Published var audioInputs: [AudioInputDeviceInfo] = []
    @Published var selectedMicUid: String = "" // "" means follow macOS default input
    @Published var displays: [DisplayInfo] = []
    @Published var selectedDisplayId: UInt32 = 0 // 0 means main / auto display
    @Published var shareableWindows: [WindowInfo] = []
    @Published var selectedWindowId: UInt32 = 0
    @Published var micTestActive: Bool = false
    @Published var micTestLevel: Float = 0
    @Published var micTestPeak: Float = 0
    @Published var micTestDeviceName: String = ""

    // Rolling waveform history (populated strictly while popover.isShown && isRecording)
    @Published var micHistory: [Float] = Array(repeating: 0, count: 48)
    @Published var remoteHistory: [Float] = Array(repeating: 0, count: 48)
    @Published var isPopoverShown: Bool = false

    // Permissions & Tencent Meeting environment
    @Published var screenRecordingOK: Bool = false
    @Published var micAuthStatus: String = "notDetermined"
    @Published var tencentRunning: Bool = false
    @Published var tencentInCall: Bool = false
    @Published var tencentActiveWindow: String? = nil

    // User preferences synced with backend
    @Published var defaultMode: String = "tencent_app"
    @Published var defaultTencentVideoSource: String = "auto"
    @Published var autoRecordTencent: Bool = false
    @Published var autoStopOnLeave: Bool = true
    @Published var autoRecordDelaySec: Double = 3.0
    @Published var autoStopDelaySec: Double = 15.0
    @Published var launchAtLogin: Bool = false

    // Backend & recent meetings
    @Published var backendConnected: Bool = false
    @Published var recentMeetings: [RecentMeetingItem] = []
    @Published var isBusyAction: Bool = false
    @Published var inlineNotice: InlineNotice? = nil
    @Published var countdownNow: Date = Date()

    var waitingRejoinMeeting: RecentMeetingItem? {
        recentMeetings.first { $0.isWaitingRejoin }
    }

    var hasWaitingRejoin: Bool {
        waitingRejoinMeeting != nil
    }

    var activeProcessingMeeting: RecentMeetingItem? {
        recentMeetings.first { $0.isProcessing }
    }

    private var noticeDismissTask: Task<Void, Never>?

    func showNotice(_ text: String, kind: InlineNotice.Kind = .info, durationSec: Double = 3.0) {
        noticeDismissTask?.cancel()
        inlineNotice = InlineNotice(kind: kind, text: text)
        noticeDismissTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(durationSec * 1_000_000_000))
            guard !Task.isCancelled else { return }
            self?.inlineNotice = nil
        }
    }

    func appendWaveformSample(mic: Float, remote: Float) {
        if micHistory.count >= 48 { micHistory.removeFirst() }
        micHistory.append(mic)
        if remoteHistory.count >= 48 { remoteHistory.removeFirst() }
        remoteHistory.append(remote)
    }

    func resetWaveform() {
        micHistory = Array(repeating: 0, count: 48)
        remoteHistory = Array(repeating: 0, count: 48)
    }

    func upsertMeeting(_ item: RecentMeetingItem) {
        if let idx = recentMeetings.firstIndex(where: { $0.id == item.id }) {
            recentMeetings[idx] = item
        } else {
            recentMeetings.insert(item, at: 0)
        }
        recentMeetings.sort { $0.createdAt > $1.createdAt }
        if recentMeetings.count > 6 {
            recentMeetings = Array(recentMeetings.prefix(6))
        }
    }

    func removeMeeting(id: String) {
        recentMeetings.removeAll { $0.id == id }
    }
}

/// Manages bidirectional HTTP + SSE communication with the local FastAPI backend (`127.0.0.1:18965`).
final class BackendBridge: @unchecked Sendable {
    let backendBaseURL: String
    private let state: AppBarState
    private let engine: CaptureEngine

    private var sseTask: Task<Void, Never>?
    private let sseSession: URLSession
    private let apiSession: URLSession

    var onSettingsSynced: ((Double, Double) -> Void)?
    var onVisualStateDirty: (() -> Void)?
    var onMeetingCompleted: ((RecentMeetingItem) -> Void)?
    var onRecordingContinued: ((String?, Int) -> Void)?
    /// Fired when SSE disconnects 3 consecutive times without intentional shutdown (triggers uvicorn self-heal).
    var onBackendCrashDetected: (() async -> Void)?

    init(backendBaseURL: String, state: AppBarState, engine: CaptureEngine) {
        self.backendBaseURL = backendBaseURL.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        self.state = state
        self.engine = engine

        // Bypass any system/Clash proxy for localhost (127.0.0.1) communication
        let sseCfg = URLSessionConfiguration.ephemeral
        sseCfg.timeoutIntervalForRequest = 3600
        sseCfg.timeoutIntervalForResource = 86400
        sseCfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        sseCfg.connectionProxyDictionary = [:]
        self.sseSession = URLSession(configuration: sseCfg)

        let apiCfg = URLSessionConfiguration.ephemeral
        apiCfg.timeoutIntervalForRequest = 20
        apiCfg.timeoutIntervalForResource = 30
        apiCfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        apiCfg.connectionProxyDictionary = [:]
        self.apiSession = URLSession(configuration: apiCfg)
    }

    func startSSE() {
        stopSSE()
        sseTask = Task { [weak self] in
            guard let self = self else { return }
            var backoffSec: Double = 2.0
            var consecutiveDisconnects: Int = 0
            var lastSelfHealAt: Date = .distantPast

            while !Task.isCancelled {
                await self.fetchInitialSnapshot()
                let startedAt = Date()
                let connected = await self.consumeSSELoop()
                let livedSec = Date().timeIntervalSince(startedAt)

                if Task.isCancelled { break }

                if connected && livedSec >= 8.0 {
                    backoffSec = 2.0
                    consecutiveDisconnects = 1
                } else {
                    consecutiveDisconnects += 1
                }

                await MainActor.run {
                    self.state.backendConnected = false
                    self.onVisualStateDirty?()
                }

                // A12: Auto self-heal crashed uvicorn after 3 consecutive SSE disconnects (30s cooldown)
                if consecutiveDisconnects >= 3 {
                    let now = Date()
                    if now.timeIntervalSince(lastSelfHealAt) >= 30.0 {
                        lastSelfHealAt = now
                        consecutiveDisconnects = 0
                        backoffSec = 2.0
                        NSLog("MeetNote: backend SSE disconnected 3 consecutive times -> invoking self-heal")
                        await self.onBackendCrashDetected?()
                        if Task.isCancelled { break }
                        continue
                    }
                }

                try? await Task.sleep(nanoseconds: UInt64(backoffSec * 1_000_000_000))
                backoffSec = min(15.0, backoffSec * 1.8)
            }
        }
    }

    func stopSSE() {
        sseTask?.cancel()
        sseTask = nil
    }

    // MARK: - Initial Sync & SSE Consumer

    func fetchInitialSnapshot() async {
        await fetchSettings()
        await fetchRecentMeetings()
    }

    private func fetchSettings() async {
        guard let url = URL(string: "\(backendBaseURL)/api/settings") else { return }
        var req = URLRequest(url: url)
        req.timeoutInterval = 5
        do {
            let (data, resp) = try await apiSession.data(for: req)
            guard let http = resp as? HTTPURLResponse, http.statusCode == 200,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
            await applySettingsDict(obj)
            await MainActor.run {
                self.state.backendConnected = true
                self.onVisualStateDirty?()
            }
        } catch {
            // Backend may still be booting
        }
    }

    func fetchRecentMeetings() async {
        guard let url = URL(string: "\(backendBaseURL)/api/meetings") else { return }
        var req = URLRequest(url: url)
        req.timeoutInterval = 5
        do {
            let (data, resp) = try await apiSession.data(for: req)
            guard let http = resp as? HTTPURLResponse, http.statusCode == 200,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let arr = obj["meetings"] as? [[String: Any]] else { return }
            let items = arr.prefix(6).compactMap { Self.parseMeeting($0) }
            await MainActor.run {
                self.state.recentMeetings = items
                self.state.backendConnected = true
                self.onVisualStateDirty?()
            }
        } catch {
            // Ignore transient failure
        }
    }

    private func consumeSSELoop() async -> Bool {
        guard let url = URL(string: "\(backendBaseURL)/api/events") else { return false }
        var req = URLRequest(url: url)
        req.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        req.setValue("no-cache", forHTTPHeaderField: "Cache-Control")

        do {
            let (bytes, response) = try await sseSession.bytes(for: req)
            guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                return false
            }
            await MainActor.run {
                self.state.backendConnected = true
                self.onVisualStateDirty?()
            }

            var currentEvent = "message"
            var dataLines: [String] = []

            for try await rawLine in bytes.lines {
                if Task.isCancelled { break }
                let line = rawLine.trimmingCharacters(in: CharacterSet(charactersIn: "\r"))
                if line.isEmpty {
                    if !dataLines.isEmpty {
                        let payload = dataLines.joined(separator: "\n")
                        await handleSSEEvent(name: currentEvent, dataString: payload)
                    }
                    currentEvent = "message"
                    dataLines.removeAll(keepingCapacity: true)
                } else if line.hasPrefix(":") {
                    continue // heartbeat comment
                } else if line.hasPrefix("event:") {
                    currentEvent = String(line.dropFirst(6)).trimmingCharacters(in: .whitespaces)
                } else if line.hasPrefix("data:") {
                    dataLines.append(String(line.dropFirst(5)).trimmingCharacters(in: .whitespaces))
                }
            }
            return true
        } catch {
            return false
        }
    }

    private func handleSSEEvent(name: String, dataString: String) async {
        guard let data = dataString.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return
        }

        switch name {
        case "settings.updated":
            await applySettingsDict(obj)

        case "meeting.upsert":
            if let item = Self.parseMeeting(obj) {
                await MainActor.run {
                    self.state.upsertMeeting(item)
                    if item.isWaitingRejoin {
                        self.state.countdownNow = Date()
                    }
                    self.onVisualStateDirty?()
                }
            }

        case "meeting.progress":
            guard let mid = obj["id"] as? String else { return }
            let stage = obj["stage"] as? String ?? "queued"
            let progress = (obj["progress"] as? NSNumber)?.intValue ?? 0
            let msg = obj["stage_message"] as? String ?? ""
            let partCountVal = (obj["part_count"] as? NSNumber)?.intValue
            let hasDeadlineKey = obj.keys.contains("rejoin_deadline")
            let rawDeadline = obj["rejoin_deadline"] as? String
            let parsedDeadline: String? = (rawDeadline?.isEmpty == false) ? rawDeadline : nil
            await MainActor.run {
                if let idx = self.state.recentMeetings.firstIndex(where: { $0.id == mid }) {
                    self.state.recentMeetings[idx].stage = stage
                    self.state.recentMeetings[idx].progress = progress
                    self.state.recentMeetings[idx].stageMessage = msg
                    if let pc = partCountVal {
                        self.state.recentMeetings[idx].partCount = max(1, pc)
                    }
                    if hasDeadlineKey {
                        self.state.recentMeetings[idx].rejoinDeadline = parsedDeadline
                    } else if stage != "waiting_rejoin" {
                        self.state.recentMeetings[idx].rejoinDeadline = nil
                    }
                } else {
                    let placeholder = RecentMeetingItem(
                        id: mid,
                        title: (obj["title"] as? String) ?? "处理中的会议",
                        createdAt: ISO8601DateFormatter().string(from: Date()),
                        stage: stage,
                        stageMessage: msg,
                        progress: progress,
                        durationSeconds: 0,
                        finalBytes: 0,
                        autoStarted: false,
                        partCount: max(1, partCountVal ?? 1),
                        rejoinDeadline: parsedDeadline
                    )
                    self.state.upsertMeeting(placeholder)
                }
                if stage == "waiting_rejoin" {
                    self.state.countdownNow = Date()
                }
                self.onVisualStateDirty?()
            }

        case "meeting.deleted":
            if let mid = obj["id"] as? String {
                await MainActor.run {
                    self.state.removeMeeting(id: mid)
                    self.onVisualStateDirty?()
                }
            }

        case "summary.done":
            if let meetingDict = obj["meeting"] as? [String: Any],
               let item = Self.parseMeeting(meetingDict) {
                await MainActor.run {
                    self.state.upsertMeeting(item)
                    self.onVisualStateDirty?()
                    self.onMeetingCompleted?(item)
                }
            } else {
                await fetchRecentMeetings()
            }

        case "recording.state":
            let isPaused = obj["isPaused"] as? Bool
            let pausedSec = (obj["pausedSeconds"] as? NSNumber)?.doubleValue
            let vMode = obj["videoSourceMode"] as? String
            let vKind = obj["activeVideoKind"] as? String
            let micName = obj["activeMicName"] as? String
            await MainActor.run {
                if let p = isPaused { self.state.isPaused = p }
                if let ps = pausedSec { self.state.pausedSeconds = ps }
                if let vm = vMode { self.state.videoSourceMode = vm }
                if let vk = vKind { self.state.activeVideoKind = vk }
                if let mn = micName { self.state.activeMicName = mn }
                self.onVisualStateDirty?()
            }

        case "mic.test":
            let active = (obj["active"] as? Bool) ?? false
            let level = (obj["level"] as? NSNumber)?.floatValue ?? 0
            let peak = (obj["peak"] as? NSNumber)?.floatValue ?? 0
            let devName = (obj["deviceName"] as? String) ?? ""
            await MainActor.run {
                self.state.micTestActive = active
                self.state.micTestLevel = active ? level : 0
                self.state.micTestPeak = peak
                if !devName.isEmpty {
                    self.state.micTestDeviceName = devName
                }
            }

        default:
            break
        }
    }

    private func applySettingsDict(_ obj: [String: Any]) async {
        let autoRec = obj["auto_record_tencent"] as? Bool
        let autoStop = obj["auto_stop_on_leave"] as? Bool
        let recDelay = (obj["auto_record_delay_sec"] as? NSNumber)?.doubleValue
        let stopDelay = (obj["auto_stop_delay_sec"] as? NSNumber)?.doubleValue
        let capMode = obj["capture_mode"] as? String
        let tencentVSrc = obj["tencent_video_source_mode"] as? String
        let hasMicUidKey = obj.keys.contains("mic_device_uid")
        let micUidVal = (obj["mic_device_uid"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)

        let syncedDelays = await MainActor.run { () -> (Double, Double) in
            if let v = autoRec { self.state.autoRecordTencent = v }
            if let v = autoStop { self.state.autoStopOnLeave = v }
            if let v = recDelay { self.state.autoRecordDelaySec = v }
            if let v = stopDelay { self.state.autoStopDelaySec = v }
            if let m = capMode, m == "tencent_app" || m == "display" || m == "window" {
                self.state.defaultMode = m
            }
            if let vs = tencentVSrc {
                self.state.defaultTencentVideoSource = (vs == "meeting_window") ? "meeting_window" : "auto"
            }
            if hasMicUidKey {
                self.state.selectedMicUid = micUidVal ?? ""
            }
            return (self.state.autoRecordDelaySec, self.state.autoStopDelaySec)
        }
        onSettingsSynced?(syncedDelays.0, syncedDelays.1)
    }

    // MARK: - Outbound Control Calls to Backend

    @discardableResult
    func startRecording(
        mode: String,
        displayId: UInt32? = nil,
        windowId: UInt32? = nil,
        micDeviceUid: String? = nil,
        autoStarted: Bool = false,
        forceNew: Bool = false
    ) async -> StartRecordingResult {
        await MainActor.run { self.state.isBusyAction = true }
        defer { Task { @MainActor in self.state.isBusyAction = false } }

        guard let url = URL(string: "\(backendBaseURL)/api/recordings/start") else {
            return StartRecordingResult(started: false, continued: false, partCount: 1, meetingId: nil, title: nil)
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.timeoutInterval = 15
        var payload: [String: Any] = [
            "mode": mode,
            "auto_started": autoStarted,
            "force_new": forceNew
        ]
        if let did = displayId, did != 0 {
            payload["display_id"] = Int(did)
        }
        if let wid = windowId, wid != 0 {
            payload["window_id"] = Int(wid)
        }
        let chosenMicUid: String?
        if let explicit = micDeviceUid {
            let trimmed = explicit.trimmingCharacters(in: .whitespacesAndNewlines)
            chosenMicUid = trimmed.isEmpty ? nil : trimmed
        } else {
            let saved = await MainActor.run { self.state.selectedMicUid.trimmingCharacters(in: .whitespacesAndNewlines) }
            chosenMicUid = saved.isEmpty ? nil : saved
        }
        if let uid = chosenMicUid {
            payload["mic_device_uid"] = uid
        }
        req.httpBody = try? JSONSerialization.data(withJSONObject: payload)

        do {
            let (data, resp) = try await apiSession.data(for: req)
            if let http = resp as? HTTPURLResponse, http.statusCode < 400 {
                let obj = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
                let continued = (obj["continued"] as? Bool) ?? false
                let meetingDict = obj["meeting"] as? [String: Any]
                let parsedMeeting = meetingDict.flatMap { Self.parseMeeting($0) }
                let partCount = parsedMeeting?.partCount ?? max(1, (meetingDict?["part_count"] as? NSNumber)?.intValue ?? 1)

                await MainActor.run {
                    self.state.backendConnected = true
                    if let item = parsedMeeting {
                        self.state.upsertMeeting(item)
                    }
                    if continued {
                        self.state.showNotice("已自动续接上一场会议（第 \(partCount) 段）", kind: .success, durationSec: 4.0)
                    } else if autoStarted {
                        self.state.showNotice("已自动开始录制腾讯会议", kind: .success)
                    }
                    self.onVisualStateDirty?()
                }
                if continued {
                    self.onRecordingContinued?(parsedMeeting?.id, partCount)
                }
                return StartRecordingResult(
                    started: true,
                    continued: continued,
                    partCount: partCount,
                    meetingId: parsedMeeting?.id,
                    title: parsedMeeting?.title
                )
            }
            let msg = Self.extractError(from: data) ?? "启动录制失败"
            await MainActor.run { self.state.showNotice(msg, kind: .error, durationSec: 5.0) }
            return StartRecordingResult(started: false, continued: false, partCount: 1, meetingId: nil, title: nil)
        } catch {
            await MainActor.run {
                self.state.backendConnected = false
                self.state.showNotice("后端服务未连接，请先运行 ./start.sh", kind: .warning, durationSec: 5.0)
            }
            return StartRecordingResult(started: false, continued: false, partCount: 1, meetingId: nil, title: nil)
        }
    }

    @discardableResult
    func stopRecording(skipGrace: Bool = false) async -> StopRecordingResult {
        await MainActor.run { self.state.isBusyAction = true }
        defer { Task { @MainActor in self.state.isBusyAction = false } }

        if let url = URL(string: "\(backendBaseURL)/api/recordings/stop") {
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.timeoutInterval = 20
            let payload: [String: Any] = ["skip_grace": skipGrace]
            req.httpBody = try? JSONSerialization.data(withJSONObject: payload)
            do {
                let (data, resp) = try await apiSession.data(for: req)
                if let http = resp as? HTTPURLResponse, http.statusCode < 400 {
                    let obj = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
                    let meetingDict = (obj["meeting"] as? [String: Any]) ?? obj
                    let parsed = Self.parseMeeting(meetingDict)
                    let isWaiting = parsed?.isWaitingRejoin ?? false
                    await MainActor.run {
                        if let item = parsed {
                            self.state.upsertMeeting(item)
                        }
                        if isWaiting {
                            self.state.countdownNow = Date()
                            self.state.showNotice("已进入续场缓冲，重连腾讯会议将自动续接", kind: .info, durationSec: 4.0)
                        } else {
                            self.state.showNotice("录制已停止，正在生成纪要...", kind: .info)
                        }
                        self.onVisualStateDirty?()
                    }
                    return StopRecordingResult(
                        stopped: true,
                        waitingRejoin: isWaiting,
                        meetingId: parsed?.id,
                        partCount: parsed?.partCount ?? 1
                    )
                }
            } catch {
                // Fall back to stopping local engine directly so media files are cleanly saved
            }
        }
        if engine.currentStatus().isRecording {
            _ = try? await engine.stop()
            await MainActor.run { self.onVisualStateDirty?() }
            return StopRecordingResult(stopped: true, waitingRejoin: false, meetingId: nil, partCount: 1)
        }
        return StopRecordingResult(stopped: false, waitingRejoin: false, meetingId: nil, partCount: 1)
    }

    @discardableResult
    func finalizeMeetingNow(meetingId: String) async -> Bool {
        await MainActor.run { self.state.isBusyAction = true }
        defer { Task { @MainActor in self.state.isBusyAction = false } }

        guard let encodedId = meetingId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed),
              let url = URL(string: "\(backendBaseURL)/api/meetings/\(encodedId)/finalize-now") else {
            return false
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.timeoutInterval = 20

        do {
            let (data, resp) = try await apiSession.data(for: req)
            if let http = resp as? HTTPURLResponse, http.statusCode < 400 {
                let obj = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
                let meetingDict = obj["meeting"] as? [String: Any]
                let parsed = meetingDict.flatMap { Self.parseMeeting($0) }
                await MainActor.run {
                    if let item = parsed {
                        self.state.upsertMeeting(item)
                    } else if let idx = self.state.recentMeetings.firstIndex(where: { $0.id == meetingId }) {
                        self.state.recentMeetings[idx].stage = "queued"
                        self.state.recentMeetings[idx].rejoinDeadline = nil
                    }
                    self.state.showNotice("已立即开始生成会议纪要", kind: .success, durationSec: 3.0)
                    self.onVisualStateDirty?()
                }
                return true
            }
            let msg = Self.extractError(from: data) ?? "立即生成纪要失败"
            await MainActor.run { self.state.showNotice(msg, kind: .error, durationSec: 4.5) }
            return false
        } catch {
            await MainActor.run {
                self.state.showNotice("无法连接后端，立即生成失败", kind: .warning, durationSec: 4.5)
            }
            return false
        }
    }

    @discardableResult
    func setVideoSource(source: String, displayId: UInt32? = nil) async -> Bool {
        if let url = URL(string: "\(backendBaseURL)/api/recordings/video-source") {
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.timeoutInterval = 10
            var payload: [String: Any] = ["source": source]
            if let did = displayId {
                payload["display_id"] = Int(did)
            }
            req.httpBody = try? JSONSerialization.data(withJSONObject: payload)
            do {
                let (data, resp) = try await apiSession.data(for: req)
                if let http = resp as? HTTPURLResponse, http.statusCode < 400 {
                    let st = engine.currentStatus()
                    await MainActor.run {
                        self.state.videoSourceMode = st.videoSourceMode
                        self.state.activeVideoKind = st.activeVideoKind
                        self.state.targetTitle = st.targetTitle ?? ""
                        self.state.activeMicName = st.activeMicName
                        self.state.lowDiskWarning = st.lowDiskWarning
                        let label: String
                        if source == "display" {
                            label = "已切录当前屏幕（音频仍仅录腾讯会议）"
                        } else if source == "meeting_window" {
                            label = "已锁定仅录制腾讯会议室窗口"
                        } else {
                            label = "已切回自动追踪会议画面"
                        }
                        self.state.showNotice(label, kind: .info, durationSec: 2.5)
                    }
                    return true
                }
                let msg = Self.extractError(from: data) ?? "切换画面来源失败"
                await MainActor.run { self.state.showNotice(msg, kind: .warning, durationSec: 3.5) }
                return false
            } catch {
                // Backend offline -> fall back to local CaptureEngine directly
            }
        }

        do {
            let st = try await engine.setVideoSource(override: source, displayId: displayId)
            await MainActor.run {
                self.state.videoSourceMode = st.videoSourceMode
                self.state.activeVideoKind = st.activeVideoKind
                self.state.targetTitle = st.targetTitle ?? ""
                self.state.activeMicName = st.activeMicName
                self.state.lowDiskWarning = st.lowDiskWarning
            }
            return true
        } catch {
            await MainActor.run {
                self.state.showNotice(error.localizedDescription, kind: .warning, durationSec: 3.5)
            }
            return false
        }
    }

    @discardableResult
    func pauseRecording() async -> Bool {
        if let url = URL(string: "\(backendBaseURL)/api/recordings/pause") {
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.timeoutInterval = 8
            do {
                let (data, resp) = try await apiSession.data(for: req)
                if let http = resp as? HTTPURLResponse, http.statusCode < 400 {
                    let st = engine.currentStatus()
                    await MainActor.run {
                        self.state.isPaused = st.isPaused
                        self.state.pausedSeconds = st.pausedSeconds
                        self.state.showNotice("已暂停录制（恢复后无断层无缝续写）", kind: .info, durationSec: 2.5)
                        self.onVisualStateDirty?()
                    }
                    return true
                }
                let msg = Self.extractError(from: data) ?? "暂停录制失败"
                await MainActor.run { self.state.showNotice(msg, kind: .warning, durationSec: 3.5) }
                return false
            } catch {
                // Backend offline -> fall back directly to local CaptureEngine
            }
        }
        do {
            let st = try engine.pause()
            await MainActor.run {
                self.state.isPaused = st.isPaused
                self.state.pausedSeconds = st.pausedSeconds
                self.state.showNotice("已暂停录制", kind: .info, durationSec: 2.5)
                self.onVisualStateDirty?()
            }
            return true
        } catch {
            await MainActor.run { self.state.showNotice(error.localizedDescription, kind: .warning, durationSec: 3.5) }
            return false
        }
    }

    @discardableResult
    func resumeRecording() async -> Bool {
        if let url = URL(string: "\(backendBaseURL)/api/recordings/resume") {
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.timeoutInterval = 8
            do {
                let (data, resp) = try await apiSession.data(for: req)
                if let http = resp as? HTTPURLResponse, http.statusCode < 400 {
                    let st = engine.currentStatus()
                    await MainActor.run {
                        self.state.isPaused = st.isPaused
                        self.state.pausedSeconds = st.pausedSeconds
                        self.state.showNotice("已继续录制", kind: .success, durationSec: 2.2)
                        self.onVisualStateDirty?()
                    }
                    return true
                }
                let msg = Self.extractError(from: data) ?? "继续录制失败"
                await MainActor.run { self.state.showNotice(msg, kind: .warning, durationSec: 3.5) }
                return false
            } catch {
                // Backend offline -> fall back directly to local CaptureEngine
            }
        }
        do {
            let st = try engine.resume()
            await MainActor.run {
                self.state.isPaused = st.isPaused
                self.state.pausedSeconds = st.pausedSeconds
                self.state.showNotice("已继续录制", kind: .success, durationSec: 2.2)
                self.onVisualStateDirty?()
            }
            return true
        } catch {
            await MainActor.run { self.state.showNotice(error.localizedDescription, kind: .warning, durationSec: 3.5) }
            return false
        }
    }

    func addBookmark(kind: String, note: String) async {
        let (mid, elapsedSec) = await MainActor.run {
            (self.state.meetingId, self.state.elapsedSeconds)
        }
        guard let meetingId = mid, !meetingId.isEmpty,
              let url = URL(string: "\(backendBaseURL)/api/meetings/\(meetingId)/bookmarks") else {
            return
        }
        let tsMs = max(0, Int((elapsedSec * 1000.0).rounded()))
        let cleanNote = note.trimmingCharacters(in: .whitespacesAndNewlines)
        let defaultNote: String
        switch kind {
        case "todo": defaultNote = "会中标记待办"
        case "question": defaultNote = "会中标记疑问"
        default: defaultNote = "会中标记重点"
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.timeoutInterval = 8
        let payload: [String: Any] = [
            "timestamp_ms": tsMs,
            "kind": kind,
            "note": cleanNote.isEmpty ? defaultNote : cleanNote
        ]
        req.httpBody = try? JSONSerialization.data(withJSONObject: payload)

        do {
            let (_, resp) = try await apiSession.data(for: req)
            if let http = resp as? HTTPURLResponse, http.statusCode < 400 {
                let timeLabel = CaptureEngine.formatElapsedDuration(elapsedSec)
                let tag: String
                switch kind {
                case "todo": tag = "待办"
                case "question": tag = "疑问"
                default: tag = "重点"
                }
                await MainActor.run {
                    self.state.showNotice("已标记\(tag) · \(timeLabel)", kind: .success, durationSec: 2.2)
                }
            } else {
                await MainActor.run { self.state.showNotice("标记保存失败", kind: .warning) }
            }
        } catch {
            await MainActor.run { self.state.showNotice("无法保存标记：后端未响应", kind: .warning) }
        }
    }

    func syncAutoSettings(autoRecord: Bool, autoStop: Bool, captureMode: String) async {
        guard let url = URL(string: "\(backendBaseURL)/api/settings") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "PUT"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.timeoutInterval = 6
        let payload: [String: Any] = [
            "auto_record_tencent": autoRecord,
            "auto_stop_on_leave": autoStop,
            "capture_mode": captureMode
        ]
        req.httpBody = try? JSONSerialization.data(withJSONObject: payload)
        _ = try? await apiSession.data(for: req)
    }

    func syncMicDeviceUid(_ uid: String?) async {
        guard let url = URL(string: "\(backendBaseURL)/api/settings") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "PUT"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.timeoutInterval = 6
        let trimmed = uid?.trimmingCharacters(in: .whitespacesAndNewlines)
        let payload: [String: Any] = [
            "mic_device_uid": (trimmed?.isEmpty == false) ? trimmed! : NSNull()
        ]
        req.httpBody = try? JSONSerialization.data(withJSONObject: payload)
        _ = try? await apiSession.data(for: req)
    }

    func syncTencentVideoSourceMode(_ mode: String) async {
        guard let url = URL(string: "\(backendBaseURL)/api/settings") else { return }
        let normalized = (mode == "meeting_window") ? "meeting_window" : "auto"
        var req = URLRequest(url: url)
        req.httpMethod = "PUT"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.timeoutInterval = 6
        let payload: [String: Any] = [
            "tencent_video_source_mode": normalized
        ]
        req.httpBody = try? JSONSerialization.data(withJSONObject: payload)
        _ = try? await apiSession.data(for: req)
    }

    func notifyBackendSystemShutdown() async {
        guard let url = URL(string: "\(backendBaseURL)/api/system/shutdown") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 2.0
        _ = try? await apiSession.data(for: req)
    }

    // MARK: - Parsers

    private static func parseMeeting(_ obj: [String: Any]) -> RecentMeetingItem? {
        guard let id = obj["id"] as? String else { return nil }
        let title = (obj["title"] as? String) ?? id
        let createdAt = (obj["created_at"] as? String) ?? ""
        let stage = (obj["stage"] as? String) ?? "completed"
        let stageMessage = (obj["stage_message"] as? String) ?? ""
        let progress = (obj["progress"] as? NSNumber)?.intValue ?? (stage == "completed" ? 100 : 0)
        let duration = (obj["duration_seconds"] as? NSNumber)?.doubleValue ?? 0
        let autoStarted = (obj["auto_started"] as? Bool) ?? false
        let partCount = max(1, (obj["part_count"] as? NSNumber)?.intValue ?? 1)
        let rawDeadline = obj["rejoin_deadline"] as? String
        let rejoinDeadline: String? = (rawDeadline?.isEmpty == false) ? rawDeadline : nil
        var finalBytes: Int64 = 0
        if let comp = obj["compression"] as? [String: Any],
           let fb = comp["final_bytes"] as? NSNumber {
            finalBytes = fb.int64Value
        }
        return RecentMeetingItem(
            id: id,
            title: title,
            createdAt: createdAt,
            stage: stage,
            stageMessage: stageMessage,
            progress: progress,
            durationSeconds: duration,
            finalBytes: finalBytes,
            autoStarted: autoStarted,
            partCount: partCount,
            rejoinDeadline: rejoinDeadline
        )
    }

    private static func extractError(from data: Data) -> String? {
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            if let detail = obj["detail"] as? String { return detail }
            if let err = obj["error"] as? String { return err }
        }
        return nil
    }
}
