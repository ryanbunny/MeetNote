import Foundation
import Darwin
import MeetCaptureCore
import os

struct VideoSourceRequest: Decodable, Sendable {
    let source: String
    let displayId: UInt32?
}

struct MicTestStartRequest: Decodable, Sendable {
    let deviceUid: String?
    let durationSec: Int?
}

struct PermissionGuideRequest: Decodable, Sendable {
    let openSettings: Bool?
}

struct MeterSSEPayload: Codable, Sendable {
    let isRecording: Bool
    let isPaused: Bool
    let pausedSeconds: Double
    let elapsedSeconds: Double
    let micLevel: Float
    let remoteLevel: Float
    let micMutedWarning: Bool
    let tencentMeetingInCall: Bool
}

/// Local-only HTTP/1.1 JSON + SSE control server over Unix Domain Socket (`data/control.sock`, mode `0600`).
/// Eliminates TCP 18966 port conflicts and cross-site browser CSRF attacks.
final class LocalControlServer: @unchecked Sendable {
    let socketPath: String
    private let engine: CaptureEngine
    private let detector: MeetingAudioDetector

    private let maxHeaderBytes = 16 * 1024
    private let maxBodyBytes = 1024 * 1024 // 1 MB hard cap per request

    private let acceptQueue = DispatchQueue(label: "com.meetnote.uds.accept", qos: .utility)
    private let clientQueue = DispatchQueue(label: "com.meetnote.uds.clients", qos: .userInitiated, attributes: .concurrent)
    private let sseQueue = DispatchQueue(label: "com.meetnote.uds.sse", qos: .utility)

    private var serverFD: Int32 = -1
    private var acceptSource: DispatchSourceRead?

    private struct SSEState {
        var clientFDs: Set<Int32> = []
        var recordingMode: Bool = false
    }
    private let sseLock = OSAllocatedUnfairLock(initialState: SSEState())
    private var meterTimer: DispatchSourceTimer?
    private var micTestTimer: DispatchSourceTimer?
    private var heartbeatTimer: DispatchSourceTimer?

    var onStateChanged: (() -> Void)?
    var onShutdownRequested: (() -> Void)?
    var onShowPermissionGuide: (() -> Void)?

    init(socketPath: String, engine: CaptureEngine, detector: MeetingAudioDetector) {
        self.socketPath = socketPath
        self.engine = engine
        self.detector = detector
    }

    deinit {
        stop()
    }

    func start() throws {
        // Ensure parent directory exists
        let parentDir = URL(fileURLWithPath: socketPath).deletingLastPathComponent()
        try FileManager.default.createDirectory(at: parentDir, withIntermediateDirectories: true)

        // Remove stale socket file if present
        unlink(socketPath)

        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "Failed to create AF_UNIX socket"])
        }

        var noSigPipe: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(socketPath.utf8)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path) - 1
        guard pathBytes.count <= maxLen else {
            close(fd)
            throw NSError(domain: "LocalControlServer", code: 1, userInfo: [NSLocalizedDescriptionKey: "Unix socket path too long (\(pathBytes.count) > \(maxLen))"])
        }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: maxLen + 1) { dst in
                for i in 0..<pathBytes.count {
                    dst[i] = CChar(bitPattern: pathBytes[i])
                }
                dst[pathBytes.count] = 0
            }
        }

        let bindRes = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                bind(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindRes == 0 else {
            let err = errno
            close(fd)
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(err), userInfo: [NSLocalizedDescriptionKey: "Failed to bind Unix socket at \(socketPath): errno \(err)"])
        }

        // Restrict socket permissions strictly to owner (0600)
        chmod(socketPath, 0o600)

        guard listen(fd, 32) == 0 else {
            let err = errno
            close(fd)
            unlink(socketPath)
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(err), userInfo: [NSLocalizedDescriptionKey: "Failed to listen on Unix socket: errno \(err)"])
        }

        // Set server socket non-blocking for DispatchSource accept loop
        let flags = fcntl(fd, F_GETFL, 0)
        _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK)

        self.serverFD = fd

        let src = DispatchSource.makeReadSource(fileDescriptor: fd, queue: acceptQueue)
        src.setEventHandler { [weak self] in
            self?.acceptPendingConnections()
        }
        src.setCancelHandler {
            close(fd)
        }
        src.resume()
        self.acceptSource = src
    }

    func stop() {
        sseQueue.sync {
            self.meterTimer?.cancel()
            self.meterTimer = nil
            self.micTestTimer?.cancel()
            self.micTestTimer = nil
            self.heartbeatTimer?.cancel()
            self.heartbeatTimer = nil
            let fds = self.sseLock.withLock { st -> [Int32] in
                let all = Array(st.clientFDs)
                st.clientFDs.removeAll()
                return all
            }
            for cfd in fds {
                close(cfd)
            }
        }
        acceptSource?.cancel()
        acceptSource = nil
        serverFD = -1
        unlink(socketPath)
    }

    /// Notify connected SSE clients immediately when recording, pause, video source, mic, disk, or Tencent in-call state changes.
    func notifyStateChanged() {
        sseQueue.async { [weak self] in
            guard let self = self else { return }
            self.syncTimersLocked()
            self.broadcastStateFrame()
            self.broadcastMeterFrame()
        }
    }

    /// Notify connected SSE clients immediately when pre-meeting mic test starts, updates, or stops (including timeout).
    func notifyMicTestChanged() {
        sseQueue.async { [weak self] in
            guard let self = self else { return }
            self.syncTimersLocked()
            self.broadcastMicTestFrame()
        }
    }

    // MARK: - Accept & HTTP/1.1 Request Handling

    private func acceptPendingConnections() {
        while serverFD >= 0 {
            var clientAddr = sockaddr_un()
            var clientLen = socklen_t(MemoryLayout<sockaddr_un>.size)
            let cfd = withUnsafeMutablePointer(to: &clientAddr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                    accept(serverFD, sockPtr, &clientLen)
                }
            }
            if cfd < 0 {
                if errno == EAGAIN || errno == EWOULDBLOCK {
                    break
                }
                break
            }

            // macOS/BSD accept() inherits O_NONBLOCK from serverFD; clear it so blocking recv/send and SO_RCVTIMEO/SO_SNDTIMEO work reliably (including async httpx clients).
            let cFlags = fcntl(cfd, F_GETFL, 0)
            if cFlags >= 0 {
                _ = fcntl(cfd, F_SETFL, cFlags & ~O_NONBLOCK)
            }

            var noSigPipe: Int32 = 1
            setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))

            // 10s read/write timeout to prevent slowloris / hung peer connections
            var tv = timeval(tv_sec: 10, tv_usec: 0)
            setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
            setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

            clientQueue.async { [weak self] in
                self?.handleClient(fd: cfd)
            }
        }
    }

    private func handleClient(fd: Int32) {
        var buffer = Data()
        var chunk = [UInt8](repeating: 0, count: 8192)
        let separator = Data("\r\n\r\n".utf8)
        var headerEndRange: Range<Data.Index>? = nil

        // 1. Read headers
        while headerEndRange == nil {
            let n = recv(fd, &chunk, chunk.count, 0)
            if n < 0 {
                if errno == EINTR { continue }
                close(fd)
                return
            }
            if n == 0 {
                close(fd)
                return
            }
            buffer.append(contentsOf: chunk[0..<n])
            headerEndRange = buffer.range(of: separator)
            if headerEndRange == nil && buffer.count > maxHeaderBytes {
                sendJSONResponse(fd: fd, statusCode: 431, body: jsonError("Request header too large"))
                close(fd)
                return
            }
        }

        guard let hdrEnd = headerEndRange else {
            close(fd)
            return
        }

        let headerData = buffer.subdata(in: 0..<hdrEnd.lowerBound)
        let headerStr = String(data: headerData, encoding: .utf8) ?? ""
        let contentLength = parseContentLength(headerStr)

        if contentLength < 0 || contentLength > maxBodyBytes {
            sendJSONResponse(fd: fd, statusCode: 413, body: jsonError("Request body exceeds 1MB limit"))
            close(fd)
            return
        }

        var bodyData = Data(buffer.subdata(in: hdrEnd.upperBound..<buffer.count))
        while bodyData.count < contentLength {
            let remaining = contentLength - bodyData.count
            let n = recv(fd, &chunk, min(chunk.count, remaining), 0)
            if n < 0 {
                if errno == EINTR { continue }
                break
            }
            if n == 0 {
                break
            }
            bodyData.append(contentsOf: chunk[0..<n])
        }
        if bodyData.count > contentLength {
            bodyData = Data(bodyData.prefix(contentLength))
        }

        let firstLine = headerStr.components(separatedBy: "\r\n").first ?? ""
        let parts = firstLine.split(separator: " ")
        guard parts.count >= 2 else {
            sendJSONResponse(fd: fd, statusCode: 400, body: jsonError("Bad HTTP request"))
            close(fd)
            return
        }
        let method = String(parts[0])
        let fullPath = String(parts[1])
        let path = fullPath.split(separator: "?").first.map(String.init) ?? fullPath

        // Streaming SSE endpoint keeps fd open
        if method == "GET" && path == "/stream/meters" {
            upgradeToMeterSSE(fd: fd)
            return
        }

        // Standard JSON endpoints
        Task {
            let resp = await self.route(method: method, path: path, body: bodyData)
            self.sendJSONResponse(fd: fd, statusCode: resp.status, body: resp.body)
            close(fd)
            if resp.triggerShutdown {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) { [weak self] in
                    self?.onShutdownRequested?()
                }
            }
        }
    }

    private func route(method: String, path: String, body: Data) async -> (status: Int, body: Data, triggerShutdown: Bool) {
        switch (method, path) {
        case ("GET", "/health"):
            return (200, jsonDict([
                "ok": true,
                "service": "MeetNoteBar",
                "pid": Int(getpid()),
                "version": "1.0.0"
            ]), false)

        case ("GET", "/status"):
            return (200, encodeJSON(engine.currentStatus()), false)

        case ("GET", "/environment"):
            let snap = await WindowFinder.inspectEnvironment(meetingState: detector.currentState())
            return (200, encodeJSON(snap), false)

        case ("POST", "/permissions/request"):
            Permissions.requestScreenRecording()
            _ = await Permissions.requestMicrophone()
            return (200, encodeJSON(Permissions.currentStatus()), false)

        case ("POST", "/permissions/open-screen"):
            DispatchQueue.main.async { [weak self] in
                Permissions.openScreenRecordingSettings()
                self?.onShowPermissionGuide?()
            }
            return (200, jsonDict(["ok": true, "guideOpened": true]), false)

        case ("POST", "/permissions/guide"):
            let req: PermissionGuideRequest? = body.isEmpty
                ? nil
                : (try? JSONDecoder().decode(PermissionGuideRequest.self, from: body))
            let shouldOpenSettings = req?.openSettings ?? true
            DispatchQueue.main.async { [weak self] in
                if shouldOpenSettings {
                    let st = Permissions.currentStatus()
                    if !st.screenRecording {
                        Permissions.requestScreenRecording()
                        Permissions.openScreenRecordingSettings()
                    } else if st.microphone != "authorized" {
                        Permissions.openMicrophoneSettings()
                    }
                }
                self?.onShowPermissionGuide?()
            }
            return (200, jsonDict(["ok": true, "guideOpened": true]), false)

        case ("POST", "/permissions/open-mic"):
            DispatchQueue.main.async { Permissions.openMicrophoneSettings() }
            return (200, jsonDict(["ok": true]), false)

        case ("POST", "/start"):
            do {
                let req = try JSONDecoder().decode(CaptureRequest.self, from: body)
                let st = try await engine.start(request: req)
                notifyStateChanged()
                DispatchQueue.main.async { [weak self] in self?.onStateChanged?() }
                return (200, encodeJSON(st), false)
            } catch {
                return (400, jsonError(error.localizedDescription), false)
            }

        case ("POST", "/pause"):
            do {
                let st = try engine.pause()
                notifyStateChanged()
                DispatchQueue.main.async { [weak self] in self?.onStateChanged?() }
                return (200, encodeJSON(st), false)
            } catch {
                return (400, jsonError(error.localizedDescription), false)
            }

        case ("POST", "/resume"):
            do {
                let st = try engine.resume()
                notifyStateChanged()
                DispatchQueue.main.async { [weak self] in self?.onStateChanged?() }
                return (200, encodeJSON(st), false)
            } catch {
                return (400, jsonError(error.localizedDescription), false)
            }

        case ("POST", "/mic-test/start"):
            do {
                if engine.currentStatus().isRecording {
                    return (400, jsonError("正在录制中，请先停止录制后再进行会前试音"), false)
                }
                let req: MicTestStartRequest
                if body.isEmpty {
                    req = MicTestStartRequest(deviceUid: nil, durationSec: 15)
                } else {
                    req = (try? JSONDecoder().decode(MicTestStartRequest.self, from: body))
                        ?? MicTestStartRequest(deviceUid: nil, durationSec: 15)
                }
                let durSec = Double(req.durationSec ?? 15)
                let deviceName = try await engine.micTester.start(deviceUid: req.deviceUid, durationSec: durSec)
                notifyMicTestChanged()
                DispatchQueue.main.async { [weak self] in self?.onStateChanged?() }
                return (200, jsonDict(["ok": true, "deviceName": deviceName]), false)
            } catch {
                return (400, jsonError(error.localizedDescription), false)
            }

        case ("POST", "/mic-test/stop"):
            engine.micTester.stop()
            notifyMicTestChanged()
            DispatchQueue.main.async { [weak self] in self?.onStateChanged?() }
            return (200, jsonDict(["ok": true]), false)

        case ("POST", "/video-source"):
            do {
                let req = try JSONDecoder().decode(VideoSourceRequest.self, from: body)
                let st = try await engine.setVideoSource(override: req.source, displayId: req.displayId)
                notifyStateChanged()
                DispatchQueue.main.async { [weak self] in self?.onStateChanged?() }
                return (200, encodeJSON(st), false)
            } catch {
                return (400, jsonError(error.localizedDescription), false)
            }

        case ("POST", "/stop"):
            do {
                let result = try await engine.stop()
                notifyStateChanged()
                DispatchQueue.main.async { [weak self] in self?.onStateChanged?() }
                return (200, encodeJSON(result), false)
            } catch {
                return (400, jsonError(error.localizedDescription), false)
            }

        case ("POST", "/shutdown"):
            return (200, jsonDict(["ok": true, "shuttingDown": true]), true)

        default:
            return (404, jsonError("Not found: \(method) \(path)"), false)
        }
    }

    // MARK: - SSE Meter Streaming (`GET /stream/meters`)

    private func upgradeToMeterSSE(fd: Int32) {
        // Short write timeout on SSE client so dead sockets never block broadcasts
        var tv = timeval(tv_sec: 2, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        let headers = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n"
        guard writeAll(fd: fd, data: Data(headers.utf8)) else {
            close(fd)
            return
        }

        // Send initial meter snapshot immediately
        let initialFrame = makeMeterSSEFrame()
        guard writeAll(fd: fd, data: initialFrame) else {
            close(fd)
            return
        }
        if engine.micTester.isActive {
            let initialMicTest = makeMicTestSSEFrame()
            guard writeAll(fd: fd, data: initialMicTest) else {
                close(fd)
                return
            }
        }

        sseQueue.async { [weak self] in
            guard let self = self else {
                close(fd)
                return
            }
            _ = self.sseLock.withLock { $0.clientFDs.insert(fd) }
            self.syncTimersLocked()
        }
    }

    /// Runs strictly on `sseQueue`. Starts/stops the 14Hz meter timer (recording only),
    /// 15Hz mic_test timer (mic test active only), and 15s heartbeat timer.
    private func syncTimersLocked() {
        let isRec = engine.currentStatus().isRecording
        let isMicTesting = engine.micTester.isActive
        let hasClients = sseLock.withLock { st -> Bool in
            st.recordingMode = isRec
            return !st.clientFDs.isEmpty
        }

        if !hasClients {
            meterTimer?.cancel()
            meterTimer = nil
            micTestTimer?.cancel()
            micTestTimer = nil
            heartbeatTimer?.cancel()
            heartbeatTimer = nil
            return
        }

        if isRec {
            if meterTimer == nil {
                let t = DispatchSource.makeTimerSource(queue: sseQueue)
                t.schedule(deadline: .now() + .milliseconds(71), repeating: .milliseconds(71)) // ~14 Hz
                t.setEventHandler { [weak self] in
                    self?.broadcastMeterFrame()
                }
                t.resume()
                meterTimer = t
            }
        } else {
            meterTimer?.cancel()
            meterTimer = nil
        }

        if isMicTesting {
            if micTestTimer == nil {
                let mt = DispatchSource.makeTimerSource(queue: sseQueue)
                mt.schedule(deadline: .now() + .milliseconds(66), repeating: .milliseconds(66)) // ~15 Hz
                mt.setEventHandler { [weak self] in
                    guard let self = self else { return }
                    if !self.engine.micTester.isActive {
                        self.broadcastMicTestFrame()
                        self.syncTimersLocked()
                        return
                    }
                    self.broadcastMicTestFrame()
                }
                mt.resume()
                micTestTimer = mt
            }
        } else {
            micTestTimer?.cancel()
            micTestTimer = nil
        }

        if heartbeatTimer == nil {
            let hb = DispatchSource.makeTimerSource(queue: sseQueue)
            hb.schedule(deadline: .now() + 15.0, repeating: 15.0)
            hb.setEventHandler { [weak self] in
                self?.broadcastRaw(Data(": keepalive\n\n".utf8))
            }
            hb.resume()
            heartbeatTimer = hb
        }
    }

    private func makeStateSSEFrame() -> Data {
        let st = engine.currentStatus()
        let jsonData = encodeJSON(st)
        let jsonStr = String(data: jsonData, encoding: .utf8) ?? "{}"
        return Data("event: state\ndata: \(jsonStr)\n\n".utf8)
    }

    private func broadcastStateFrame() {
        let frame = makeStateSSEFrame()
        broadcastRaw(frame)
    }

    private func makeMicTestSSEFrame() -> Data {
        let snap = engine.micTester.snapshot()
        let jsonData = encodeJSON(snap)
        let jsonStr = String(data: jsonData, encoding: .utf8) ?? "{}"
        return Data("event: mic_test\ndata: \(jsonStr)\n\n".utf8)
    }

    private func broadcastMicTestFrame() {
        let frame = makeMicTestSSEFrame()
        broadcastRaw(frame)
    }

    private func makeMeterSSEFrame() -> Data {
        let st = engine.currentStatus()
        let meeting = detector.currentState()
        let payload = MeterSSEPayload(
            isRecording: st.isRecording,
            isPaused: st.isPaused,
            pausedSeconds: st.pausedSeconds,
            elapsedSeconds: st.elapsedSeconds,
            micLevel: st.micLevel,
            remoteLevel: st.remoteLevel,
            micMutedWarning: st.micMutedWarning,
            tencentMeetingInCall: meeting.isInCall
        )
        let jsonData = encodeJSON(payload)
        let jsonStr = String(data: jsonData, encoding: .utf8) ?? "{}"
        return Data("event: meter\ndata: \(jsonStr)\n\n".utf8)
    }

    private func broadcastMeterFrame() {
        let frame = makeMeterSSEFrame()
        broadcastRaw(frame)
    }

    private func broadcastRaw(_ payload: Data) {
        let fds = sseLock.withLock { Array($0.clientFDs) }
        guard !fds.isEmpty else {
            syncTimersLocked()
            return
        }
        var dead: [Int32] = []
        for fd in fds {
            if !writeAll(fd: fd, data: payload) {
                dead.append(fd)
            }
        }
        if !dead.isEmpty {
            let deadFDs = dead
            sseLock.withLock { st in
                for fd in deadFDs {
                    st.clientFDs.remove(fd)
                }
            }
            for fd in deadFDs {
                close(fd)
            }
            syncTimersLocked()
        }
    }

    // MARK: - Socket Write & JSON Utilities

    private func parseContentLength(_ headerStr: String) -> Int {
        for line in headerStr.components(separatedBy: "\r\n") {
            let lower = line.lowercased()
            if lower.hasPrefix("content-length:") {
                let val = line.dropFirst("content-length:".count).trimmingCharacters(in: .whitespaces)
                return Int(val) ?? 0
            }
        }
        return 0
    }

    private func sendJSONResponse(fd: Int32, statusCode: Int, body: Data) {
        let statusText: String
        switch statusCode {
        case 200: statusText = "OK"
        case 400: statusText = "Bad Request"
        case 404: statusText = "Not Found"
        case 413: statusText = "Payload Too Large"
        case 431: statusText = "Request Header Fields Too Large"
        default: statusText = "Error"
        }
        var header = "HTTP/1.1 \(statusCode) \(statusText)\r\n"
        header += "Content-Type: application/json; charset=utf-8\r\n"
        header += "Content-Length: \(body.count)\r\n"
        header += "Connection: close\r\n\r\n"
        var payload = Data(header.utf8)
        payload.append(body)
        _ = writeAll(fd: fd, data: payload)
    }

    private func writeAll(fd: Int32, data: Data) -> Bool {
        var totalSent = 0
        let count = data.count
        return data.withUnsafeBytes { rawBuf in
            guard let base = rawBuf.baseAddress else { return false }
            while totalSent < count {
                let sent = send(fd, base.advanced(by: totalSent), count - totalSent, 0)
                if sent < 0 {
                    if errno == EINTR { continue }
                    return false
                }
                if sent == 0 {
                    return false
                }
                totalSent += sent
            }
            return true
        }
    }

    private func encodeJSON<T: Encodable>(_ value: T) -> Data {
        let enc = JSONEncoder()
        return (try? enc.encode(value)) ?? Data("{}".utf8)
    }

    private func jsonDict(_ dict: [String: Any]) -> Data {
        return (try? JSONSerialization.data(withJSONObject: dict)) ?? Data("{}".utf8)
    }

    private func jsonError(_ message: String) -> Data {
        return jsonDict(["error": message])
    }
}
