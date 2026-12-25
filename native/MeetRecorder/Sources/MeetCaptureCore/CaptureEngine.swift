import Foundation
import ScreenCaptureKit
import AVFoundation
import CoreMedia
import CoreVideo
import CoreAudio
import VideoToolbox
import Accelerate
import AppKit
import os

public struct CaptureRequest: Codable, Sendable {
    public let meetingId: String
    public let outputDir: String
    public let mode: String // "tencent_app" | "display" | "window"
    public let displayId: UInt32?
    public let windowId: UInt32?
    public let fps: Int
    public let maxWidth: Int
    public let maxHeight: Int
    public let captureMic: Bool
    public let captureSystemAudio: Bool
    public let autoStarted: Bool
    public let micDeviceUid: String?
    public let videoSourceMode: String?

    public init(
        meetingId: String,
        outputDir: String,
        mode: String = "tencent_app",
        displayId: UInt32? = nil,
        windowId: UInt32? = nil,
        fps: Int = 5,
        maxWidth: Int = 1920,
        maxHeight: Int = 1080,
        captureMic: Bool = true,
        captureSystemAudio: Bool = true,
        autoStarted: Bool = false,
        micDeviceUid: String? = nil,
        videoSourceMode: String? = nil
    ) {
        self.meetingId = meetingId
        self.outputDir = outputDir
        self.mode = mode
        self.displayId = displayId
        self.windowId = windowId
        self.fps = fps
        self.maxWidth = maxWidth
        self.maxHeight = maxHeight
        self.captureMic = captureMic
        self.captureSystemAudio = captureSystemAudio
        self.autoStarted = autoStarted
        self.micDeviceUid = micDeviceUid
        self.videoSourceMode = videoSourceMode
    }

    enum CodingKeys: String, CodingKey {
        case meetingId, outputDir, mode, displayId, windowId, fps, maxWidth, maxHeight, captureMic, captureSystemAudio, autoStarted, micDeviceUid, videoSourceMode
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        meetingId = try c.decode(String.self, forKey: .meetingId)
        outputDir = try c.decode(String.self, forKey: .outputDir)
        mode = try c.decodeIfPresent(String.self, forKey: .mode) ?? "tencent_app"
        displayId = try c.decodeIfPresent(UInt32.self, forKey: .displayId)
        windowId = try c.decodeIfPresent(UInt32.self, forKey: .windowId)
        fps = try c.decodeIfPresent(Int.self, forKey: .fps) ?? 5
        maxWidth = try c.decodeIfPresent(Int.self, forKey: .maxWidth) ?? 1920
        maxHeight = try c.decodeIfPresent(Int.self, forKey: .maxHeight) ?? 1080
        captureMic = try c.decodeIfPresent(Bool.self, forKey: .captureMic) ?? true
        captureSystemAudio = try c.decodeIfPresent(Bool.self, forKey: .captureSystemAudio) ?? true
        autoStarted = try c.decodeIfPresent(Bool.self, forKey: .autoStarted) ?? false
        let rawUid = try c.decodeIfPresent(String.self, forKey: .micDeviceUid)?.trimmingCharacters(in: .whitespacesAndNewlines)
        micDeviceUid = (rawUid?.isEmpty == false) ? rawUid : nil
        let rawVMode = try c.decodeIfPresent(String.self, forKey: .videoSourceMode)?.trimmingCharacters(in: .whitespacesAndNewlines)
        videoSourceMode = (rawVMode?.isEmpty == false) ? rawVMode : nil
    }
}

public struct CaptureStatus: Codable, Sendable {
    public let isRecording: Bool
    public let isPaused: Bool
    public let pausedSeconds: Double
    public let meetingId: String?
    public let mode: String?
    public let targetTitle: String?
    public let outputDir: String?
    public let startedAt: String?
    public let elapsedSeconds: Double
    public let framesWritten: Int
    public let width: Int
    public let height: Int
    public let fps: Int
    public let micLevel: Float
    public let remoteLevel: Float
    public let micPeak: Float
    public let remotePeak: Float
    public let micMutedWarning: Bool
    public let autoStarted: Bool
    public let lastError: String?
    public let videoSourceMode: String
    public let activeVideoKind: String
    public let activeMicName: String?
    public let micDeviceUid: String?
    public let lowDiskWarning: Bool
    public let micTestActive: Bool
    public let micTestLevel: Float
    public let micTestPeak: Float
}

public struct CaptureResult: Codable, Sendable {
    public let meetingId: String
    public let outputDir: String
    public let mode: String
    public let targetTitle: String
    public let videoPath: String
    public let remoteAudioPath: String
    public let micAudioPath: String
    public let durationSeconds: Double
    public let framesWritten: Int
    public let width: Int
    public let height: Int
    public let fps: Int
    public let rawVideoBytes: Int64
    public let remoteAudioBytes: Int64
    public let micAudioBytes: Int64
    public let micPeak: Float
    public let remotePeak: Float
    public let micHasSignal: Bool
    public let remoteHasSignal: Bool
    public let micVadSegments: [VadSegment]
    public let remoteVadSegments: [VadSegment]
    public let startedAt: String
    public let stoppedAt: String
    public let autoStarted: Bool
}

public enum CaptureError: LocalizedError {
    case alreadyRecording
    case notRecording
    case permissionDenied(String)
    case tencentMeetingNotFound
    case targetNotFound(String)
    case writerSetupFailed(String)
    case insufficientDiskSpace(availableMB: Int)
    case invalidVideoSource(String)

    public var errorDescription: String? {
        switch self {
        case .alreadyRecording:
            return "当前已有正在进行的录制任务"
        case .notRecording:
            return "当前没有正在进行的录制任务"
        case .permissionDenied(let msg):
            return msg
        case .tencentMeetingNotFound:
            return "未检测到正在运行的腾讯会议，请先打开腾讯会议，或切换为「录制整个屏幕」模式"
        case .targetNotFound(let msg):
            return msg
        case .writerSetupFailed(let msg):
            return "媒体写入器初始化失败：\(msg)"
        case .insufficientDiskSpace(let availableMB):
            return "磁盘可用空间不足（剩余 \(availableMB) MB，至少需要 500 MB），请清理磁盘空间后再开始录制"
        case .invalidVideoSource(let msg):
            return msg
        }
    }
}

public enum DiskSpaceStatus: Sendable, Equatable {
    case ok
    case warning(availableBytes: Int64)
    case critical(availableBytes: Int64)
}

/// High-performance native macOS 15 ScreenCaptureKit + VideoToolbox + AudioToolbox capture engine.
/// - Decoupled dual-stream capture for `tencent_app` mode:
///   * `videoStream`: `SCContentFilter(desktopIndependentWindow: bestMeetingRoomWindow)` with `scalesToFit` + `preservesAspectRatio`
///     (occluded / virtual-desktop immune, zero black screen, 2s hot-tracking of screen-share window switches).
///   * `audioStream`: `SCContentFilter(display: mainDisplay, including: tencentApps, exceptingWindows: [])`
///     with 64x64 0.5fps placeholder & no `.screen` output (0 video overhead, 0 audio dropout across window switches).
/// - Pure-black / minimized-window frame defense (`< 3.0/255.0` average luma dropped while holding last clear frame).
/// - 32BGRA input + dirtyRects + 64x36 vDSP frame deduplication (with mandatory 8s heartbeat).
/// - 10s fragmented HEVC video with time-based MaxKeyFrameIntervalDuration = 8.0s.
/// - Real-time 10s fragmented AAC-LC 32kbps 24kHz mono dual-track audio (`remote.m4a` + `mic.m4a`).
/// - Default microphone change CoreAudio listener (`updateConfiguration`) + 3x exponential backoff auto-reconnect.
public final class CaptureEngine: NSObject, @unchecked Sendable {
    private static let logger = Logger(subsystem: "com.meetnote.menubar", category: "capture")
    public static let pureBlackLumaThreshold: Float = 3.0 / 255.0
    public static let minStartDiskSpaceBytes: Int64 = 500 * 1024 * 1024 // 500 MB
    public static let lowDiskWarningThresholdBytes: Int64 = 2 * 1024 * 1024 * 1024 // 2 GB

    private enum StreamRole {
        case video
        case audio
        case combined
    }

    private struct EngineState {
        var videoStream: SCStream?
        var videoStreamConfig: SCStreamConfiguration?
        var audioStream: SCStream?
        var audioStreamConfig: SCStreamConfiguration?
        var isDualStream: Bool = false
        var isUsingWindowVideoFilter: Bool = false
        var activeWindowId: CGWindowID?
        var lastMeetingWindowId: CGWindowID?
        var knownLobbyWindowIds: Set<UInt32> = []
        var videoSourceOverride: String = "auto" // "auto" | "meeting_window" | "display"
        var manualDisplayId: CGDirectDisplayID? = nil
        var activeVideoKind: String = "meeting_window" // "meeting_window" | "self_share_window" | "self_share_display" | "manual_display" | "display"
        var activeMicName: String? = nil
        var selectedMicDeviceUid: String? = nil
        var micSwitchGeneration: UInt64 = 0
        var lowDiskWarning: Bool = false
        var didTriggerLowDiskStop: Bool = false
        var videoSwitchGeneration: UInt64 = 0

        var assetWriter: AVAssetWriter?
        var videoInput: AVAssetWriterInput?
        var remoteAudioWriter: AudioTrackWriter?
        var micAudioWriter: AudioTrackWriter?

        var isRecording: Bool = false
        var isPaused: Bool = false
        var pauseStartedHostSec: Double? = nil
        var pausedDurationSec: Double = 0.0
        var pausedBySystemSleep: Bool = false
        var isStopping: Bool = false
        var isReconnectingVideo: Bool = false
        var isReconnectingAudio: Bool = false
        var activeRequest: CaptureRequest?
        var targetTitle: String = ""
        var activeDisplayId: CGDirectDisplayID = 0
        var activeTencentPids: Set<pid_t> = []
        var videoWidth: Int = 1920
        var videoHeight: Int = 1080
        var configuredFps: Int = 5
        var enableMic: Bool = false
        var enableSystemAudio: Bool = true
        var startedDate: Date?
        var startedISO: String = ""
        var startHostTimeSec: Double = 0
        var sessionStartPTS: CMTime?
        var lastVideoPTS: CMTime = .invalid
        var lastVideoSampleBuffer: CMSampleBuffer?
        var hasValidClearVideoFrame: Bool = false
        var framesWritten: Int = 0
        var lastErrorMessage: String?

        var rawVideoURL: URL?
        var remoteAudioURL: URL?
        var micAudioURL: URL?

        // 30s continuous muted-mic detection while remote speaks
        var lastMuteCheckTime: Double = 0
        var mutedMicAccumSec: Double = 0
        var micMutedWarning: Bool = false

        var isCheckingWindow: Bool = false
        var windowCheckTask: Task<Void, Never>?
    }

    private let stateLock = OSAllocatedUnfairLock(initialState: EngineState())
    private let videoQueue = DispatchQueue(label: "com.meetnote.capture.video", qos: .userInitiated)
    private let audioQueue = DispatchQueue(label: "com.meetnote.capture.audio", qos: .userInitiated)
    private let micQueue = DispatchQueue(label: "com.meetnote.capture.mic", qos: .userInitiated)
    private let monitorQueue = DispatchQueue(label: "com.meetnote.capture.monitor", qos: .utility)

    // Pre-allocated 64x36 luma thumbnail buffers used strictly on videoQueue
    private let thumbW = 64
    private let thumbH = 36
    private var lastThumb: [Float] = []
    private var currThumb: [Float] = []
    private var diffThumb: [Float] = []

    // Active-recording monitors (destroyed on stop -> 0% idle overhead)
    private var windowFollowTimer: DispatchSourceTimer?
    private var diskCheckTimer: DispatchSourceTimer?
    private var screenParamObserver: NSObjectProtocol?
    private var willSleepObserver: NSObjectProtocol?
    private var didWakeObserver: NSObjectProtocol?
    private var defaultInputListenerBlock: AudioObjectPropertyListenerBlock?
    private var devicesListenerBlock: AudioObjectPropertyListenerBlock?
    private var sleepActivityToken: NSObjectProtocol?
    private var micSwitchTask: Task<Void, Never>?
    private var wakeReconnectTask: Task<Void, Never>?

    /// On-demand pre-meeting mic tester (strictly 0% idle CPU; auto-stopped on recording start).
    public let micTester = MicTester()

    public var onUnexpectedStop: ((String) -> Void)?
    public var onLowDiskAutoStop: ((String) -> Void)?
    public var onVideoSourceChanged: ((CaptureStatus) -> Void)?
    public var onStatusNotice: ((String, String) -> Void)?
    public var isTencentInCallProvider: (() -> Bool)?
    public var preCallLobbyWindowIdsProvider: (() -> Set<UInt32>)?

    public override init() {
        super.init()
        let n = thumbW * thumbH
        self.currThumb = [Float](repeating: 0, count: n)
        self.diffThumb = [Float](repeating: 0, count: n)
        let micName = Self.defaultInputDeviceName()
        stateLock.withLock { $0.activeMicName = micName }
    }

    deinit {
        micTester.stop()
        teardownMonitors()
    }

    /// Reads the current macOS default audio input device name via CoreAudio.
    public static func defaultInputDeviceName() -> String? {
        AudioDeviceManager.defaultInputDeviceName()
    }

    // MARK: - Pause / Resume PTS Shift & Duration Formatting Utilities (Pure, Unit-Testable)

    /// Shifts a raw presentation timestamp backwards by accumulated `pausedDurationSec`
    /// so video & dual-track audio remain 0-gap continuous across pauses.
    public static func adjustPresentationTime(_ rawPTS: CMTime, pausedDurationSec: Double) -> CMTime {
        guard rawPTS.isValid, !rawPTS.isIndefinite, pausedDurationSec > 0 else {
            return rawPTS
        }
        let scale: CMTimeScale = rawPTS.timescale > 0 ? rawPTS.timescale : 1_000_000_000
        let offset = CMTime(seconds: pausedDurationSec, preferredTimescale: scale)
        return CMTimeSubtract(rawPTS, offset)
    }

    /// Shifts a raw audio timestamp (seconds) backwards by accumulated `pausedDurationSec`.
    public static func adjustAudioPtsSeconds(_ rawPtsSec: Double, pausedDurationSec: Double) -> Double {
        guard pausedDurationSec > 0 else { return rawPtsSec }
        return rawPtsSec - pausedDurationSec
    }

    /// Computes total paused seconds including any ongoing pause interval.
    public static func computeTotalPausedSeconds(
        nowHostSec: Double,
        isPaused: Bool,
        pauseStartedHostSec: Double?,
        pausedDurationSec: Double
    ) -> Double {
        let base = max(0.0, pausedDurationSec)
        guard isPaused, let pStart = pauseStartedHostSec else { return base }
        return base + max(0.0, nowHostSec - pStart)
    }

    /// Computes active (non-paused) recording elapsed seconds.
    public static func computeEffectiveElapsed(
        nowHostSec: Double,
        startHostSec: Double,
        isPaused: Bool,
        pauseStartedHostSec: Double?,
        pausedDurationSec: Double
    ) -> Double {
        let totalPaused = computeTotalPausedSeconds(
            nowHostSec: nowHostSec,
            isPaused: isPaused,
            pauseStartedHostSec: pauseStartedHostSec,
            pausedDurationSec: pausedDurationSec
        )
        return max(0.0, (nowHostSec - startHostSec) - totalPaused)
    }

    /// Formats recording duration: `MM:SS` under 1 hour, `H:MM:SS` at/above 3600s (e.g. `1:05:12`).
    public static func formatElapsedDuration(_ seconds: Double) -> String {
        let total = max(0, Int(seconds))
        let hrs = total / 3600
        let mins = (total % 3600) / 60
        let secs = total % 60
        if hrs > 0 {
            return String(format: "%d:%02d:%02d", hrs, mins, secs)
        }
        return String(format: "%02d:%02d", mins, secs)
    }

    /// Creates a copy of a CMSampleBuffer with a new presentation timestamp (and cleared DTS).
    public static func retimeSampleBuffer(
        _ sampleBuffer: CMSampleBuffer,
        to newPTS: CMTime,
        fallbackDuration: CMTime
    ) -> CMSampleBuffer? {
        let origDur = CMSampleBufferGetDuration(sampleBuffer)
        let dur = (origDur.isValid && !origDur.isIndefinite && origDur.seconds > 0) ? origDur : fallbackDuration
        var timing = CMSampleTimingInfo(
            duration: dur,
            presentationTimeStamp: newPTS,
            decodeTimeStamp: .invalid
        )
        var retimed: CMSampleBuffer?
        let st = CMSampleBufferCreateCopyWithNewTiming(
            allocator: kCFAllocatorDefault,
            sampleBuffer: sampleBuffer,
            sampleTimingEntryCount: 1,
            sampleTimingArray: &timing,
            sampleBufferOut: &retimed
        )
        return (st == noErr) ? retimed : nil
    }

    /// Evaluates disk space against MeetNote safety thresholds (< 500 MB critical, < 2 GB warning).
    public static func evaluateDiskSpace(availableBytes: Int64) -> DiskSpaceStatus {
        if availableBytes < minStartDiskSpaceBytes {
            return .critical(availableBytes: availableBytes)
        }
        if availableBytes < lowDiskWarningThresholdBytes {
            return .warning(availableBytes: availableBytes)
        }
        return .ok
    }

    /// Queries available disk capacity on the volume backing `path` (walking up if directory does not exist yet).
    public static func availableDiskSpaceBytes(forPath path: String) -> Int64? {
        var url = URL(fileURLWithPath: path)
        let fm = FileManager.default
        while !fm.fileExists(atPath: url.path) {
            let parent = url.deletingLastPathComponent()
            if parent.path == url.path { break }
            url = parent
        }
        if let values = try? url.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey, .volumeAvailableCapacityKey]) {
            if let important = values.volumeAvailableCapacityForImportantUsage, important > 0 {
                return important
            }
            if let cap = values.volumeAvailableCapacity {
                return Int64(cap)
            }
        }
        if let attrs = try? fm.attributesOfFileSystem(forPath: url.path),
           let freeSize = attrs[.systemFreeSize] as? NSNumber {
            return freeSize.int64Value
        }
        return nil
    }

    public func currentStatus() -> CaptureStatus {
        let isRec = stateLock.withLock { $0.isRecording }
        // When idle, read fresh CoreAudio default input device on demand (zero background polling).
        // During recording, rely on cached activeMicName updated instantly by CoreAudio listener.
        let freshIdleMic: String? = isRec ? nil : Self.defaultInputDeviceName()
        let micTestSnap = micTester.snapshot()
        let nowHost = CMClockGetTime(CMClockGetHostTimeClock()).seconds
        return stateLock.withLock { st in
            if !st.isRecording {
                st.activeMicName = freshIdleMic
            }
            let elapsed: Double
            let totalPaused: Double
            if st.isRecording {
                elapsed = Self.computeEffectiveElapsed(
                    nowHostSec: nowHost,
                    startHostSec: st.startHostTimeSec,
                    isPaused: st.isPaused,
                    pauseStartedHostSec: st.pauseStartedHostSec,
                    pausedDurationSec: st.pausedDurationSec
                )
                totalPaused = Self.computeTotalPausedSeconds(
                    nowHostSec: nowHost,
                    isPaused: st.isPaused,
                    pauseStartedHostSec: st.pauseStartedHostSec,
                    pausedDurationSec: st.pausedDurationSec
                )
            } else {
                elapsed = 0
                totalPaused = 0
            }
            let micLvl = (st.isRecording && !st.isPaused) ? (st.micAudioWriter?.latestLevel ?? 0) : 0
            let remLvl = (st.isRecording && !st.isPaused) ? (st.remoteAudioWriter?.latestLevel ?? 0) : 0
            return CaptureStatus(
                isRecording: st.isRecording,
                isPaused: st.isRecording ? st.isPaused : false,
                pausedSeconds: (totalPaused * 10).rounded() / 10,
                meetingId: st.activeRequest?.meetingId,
                mode: st.activeRequest?.mode,
                targetTitle: st.targetTitle.isEmpty ? nil : st.targetTitle,
                outputDir: st.activeRequest?.outputDir,
                startedAt: st.startedISO.isEmpty ? nil : st.startedISO,
                elapsedSeconds: (elapsed * 10).rounded() / 10,
                framesWritten: st.framesWritten,
                width: st.videoWidth,
                height: st.videoHeight,
                fps: st.configuredFps,
                micLevel: micLvl,
                remoteLevel: remLvl,
                micPeak: st.micAudioWriter?.peakLevel ?? 0,
                remotePeak: st.remoteAudioWriter?.peakLevel ?? 0,
                micMutedWarning: (st.isRecording && !st.isPaused) ? st.micMutedWarning : false,
                autoStarted: st.activeRequest?.autoStarted ?? false,
                lastError: st.lastErrorMessage,
                videoSourceMode: st.isRecording ? st.videoSourceOverride : "auto",
                activeVideoKind: st.isRecording ? st.activeVideoKind : "meeting_window",
                activeMicName: st.activeMicName,
                micDeviceUid: st.isRecording ? st.selectedMicDeviceUid : nil,
                lowDiskWarning: st.isRecording ? st.lowDiskWarning : false,
                micTestActive: micTestSnap.active,
                micTestLevel: micTestSnap.level,
                micTestPeak: micTestSnap.peak
            )
        }
    }

    public func start(request: CaptureRequest) async throws -> CaptureStatus {
        let alreadyActive = stateLock.withLock { $0.isRecording || $0.isStopping }
        if alreadyActive {
            throw CaptureError.alreadyRecording
        }

        // Always stop pre-meeting mic test cleanly before ScreenCaptureKit opens microphone hardware
        micTester.stop()

        let perms = Permissions.currentStatus()
        if !perms.screenRecording {
            Permissions.requestScreenRecording()
            throw CaptureError.permissionDenied("缺少「录屏与系统录音」权限，请在系统设置中勾选后重试。")
        }
        if request.captureMic && perms.microphone == "notDetermined" {
            _ = await Permissions.requestMicrophone()
        }
        let refreshedPerms = Permissions.currentStatus()
        let enableMic = request.captureMic && (refreshedPerms.microphone == "authorized")

        // Pre-start disk space guard (< 500 MB refuses to start, < 2 GB flags gentle warning)
        var initialLowDiskWarning = false
        if let availBytes = Self.availableDiskSpaceBytes(forPath: request.outputDir) {
            switch Self.evaluateDiskSpace(availableBytes: availBytes) {
            case .critical(let bytes):
                let availMB = max(0, Int(bytes / (1024 * 1024)))
                throw CaptureError.insufficientDiskSpace(availableMB: availMB)
            case .warning:
                initialLowDiskWarning = true
            case .ok:
                initialLowDiskWarning = false
            }
        }

        let requestedMicUid = request.micDeviceUid?.trimmingCharacters(in: .whitespacesAndNewlines)
        let normalizedMicUid = (requestedMicUid?.isEmpty == false) ? requestedMicUid : nil
        let effectiveMicUid: String?
        if let uid = normalizedMicUid, AudioDeviceManager.deviceID(forUID: uid) != nil {
            effectiveMicUid = uid
        } else {
            if let missingUid = normalizedMicUid {
                NSLog("MeetNote: requested micDeviceUid '%@' not connected, falling back to system default", missingUid)
            }
            effectiveMicUid = nil
        }
        let currentMicName = effectiveMicUid.flatMap { AudioDeviceManager.deviceName(forUID: $0) }
            ?? Self.defaultInputDeviceName()
        let initialOverride: String
        if request.mode == "tencent_app" {
            let reqMode = request.videoSourceMode?.trimmingCharacters(in: .whitespacesAndNewlines)
            initialOverride = (reqMode == "meeting_window" || reqMode == "display") ? reqMode! : "auto"
        } else {
            initialOverride = (request.mode == "window") ? "meeting_window" : "display"
        }

        let inCallNow = isTencentInCallProvider?() ?? false
        let preCallLobbies = preCallLobbyWindowIdsProvider?() ?? []
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
        let resolved = try Self.resolveTarget(
            request: request,
            content: content,
            enableMic: enableMic,
            videoSourceOverride: initialOverride,
            knownLobbyIds: preCallLobbies,
            tencentInCall: inCallNow
        )

        let targetDims: (width: Int, height: Int)
        if request.mode == "tencent_app" {
            targetDims = Self.fitMeetingCanvasDimensions(
                srcW: resolved.sourceWidth,
                srcH: resolved.sourceHeight,
                maxW: max(320, request.maxWidth),
                maxH: max(240, request.maxHeight)
            )
        } else {
            targetDims = Self.fitDimensions(
                srcW: resolved.sourceWidth,
                srcH: resolved.sourceHeight,
                maxW: max(320, request.maxWidth),
                maxH: max(240, request.maxHeight)
            )
        }
        let clampedFps = min(30, max(1, request.fps))

        let outDirURL = URL(fileURLWithPath: request.outputDir, isDirectory: true)
        try FileManager.default.createDirectory(at: outDirURL, withIntermediateDirectories: true)

        let rawVidURL = outDirURL.appendingPathComponent("raw_video.mp4")
        let remAudURL = outDirURL.appendingPathComponent("remote.m4a")
        let micAudURL = outDirURL.appendingPathComponent("mic.m4a")

        for u in [rawVidURL, remAudURL, micAudURL] {
            if FileManager.default.fileExists(atPath: u.path) {
                try? FileManager.default.removeItem(at: u)
            }
        }

        // Configure AVAssetWriter: 10s fragmented HEVC, time-based 8.0s max keyframe interval
        let writer = try AVAssetWriter(outputURL: rawVidURL, fileType: .mp4)
        writer.movieFragmentInterval = CMTime(seconds: 10, preferredTimescale: 1)

        let compressionProps: [String: Any] = [
            AVVideoAverageBitRateKey: Self.recommendedStage1Bitrate(width: targetDims.width, height: targetDims.height, fps: clampedFps),
            AVVideoExpectedSourceFrameRateKey: clampedFps,
            kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration as String: 8.0,
            AVVideoAllowFrameReorderingKey: false,
            kVTCompressionPropertyKey_RealTime as String: true
        ]
        let videoSettings: [String: Any] = [
            AVVideoCodecKey: AVVideoCodecType.hevc,
            AVVideoWidthKey: targetDims.width,
            AVVideoHeightKey: targetDims.height,
            AVVideoCompressionPropertiesKey: compressionProps
        ]
        let vInput = AVAssetWriterInput(mediaType: .video, outputSettings: videoSettings)
        vInput.expectsMediaDataInRealTime = true
        guard writer.canAdd(vInput) else {
            throw CaptureError.writerSetupFailed("无法添加 HEVC 视频轨道")
        }
        writer.add(vInput)

        guard writer.startWriting() else {
            throw CaptureError.writerSetupFailed(writer.error?.localizedDescription ?? "startWriting 失败")
        }

        let remWriter = try AudioTrackWriter(url: remAudURL, sampleRate: 24000, bitrate: 32000)
        let micWriter = try AudioTrackWriter(url: micAudURL, sampleRate: 24000, bitrate: 32000)

        let isDualStream = (request.mode == "tencent_app")
        let videoConfig = Self.makeVideoStreamConfig(
            width: targetDims.width,
            height: targetDims.height,
            fps: clampedFps,
            captureSystemAudio: isDualStream ? false : request.captureSystemAudio,
            captureMic: isDualStream ? false : enableMic,
            micDeviceUid: isDualStream ? nil : effectiveMicUid,
            windowScaling: isDualStream || request.mode == "window"
        )

        let videoStream = SCStream(filter: resolved.videoFilter, configuration: videoConfig, delegate: self)
        try videoStream.addStreamOutput(self, type: .screen, sampleHandlerQueue: videoQueue)

        var audioStream: SCStream? = nil
        var audioConfig: SCStreamConfiguration? = nil

        if isDualStream {
            if let audioFilter = resolved.audioFilter, (request.captureSystemAudio || enableMic) {
                let aCfg = Self.makeAudioOnlyStreamConfig(
                    captureSystemAudio: request.captureSystemAudio,
                    captureMic: enableMic,
                    micDeviceUid: effectiveMicUid
                )
                let aStream = SCStream(filter: audioFilter, configuration: aCfg, delegate: self)
                // Strictly NO `.screen` output attached -> zero video overhead, zero dropout across window switches
                if request.captureSystemAudio {
                    try aStream.addStreamOutput(self, type: .audio, sampleHandlerQueue: audioQueue)
                }
                if enableMic {
                    try aStream.addStreamOutput(self, type: .microphone, sampleHandlerQueue: micQueue)
                }
                audioStream = aStream
                audioConfig = aCfg
            }
        } else {
            if request.captureSystemAudio {
                try videoStream.addStreamOutput(self, type: .audio, sampleHandlerQueue: audioQueue)
            }
            if enableMic {
                try videoStream.addStreamOutput(self, type: .microphone, sampleHandlerQueue: micQueue)
            }
        }

        let now = Date()
        let iso = ISO8601DateFormatter().string(from: now)
        let hostNow = CMClockGetTime(CMClockGetHostTimeClock()).seconds

        videoQueue.sync {
            self.lastThumb.removeAll(keepingCapacity: true)
        }

        stateLock.withLockUnchecked { st in
            st.videoStream = videoStream
            st.videoStreamConfig = videoConfig
            st.audioStream = audioStream
            st.audioStreamConfig = audioConfig
            st.isDualStream = isDualStream
            st.isUsingWindowVideoFilter = resolved.isWindowFilter
            st.activeWindowId = resolved.windowId
            st.lastMeetingWindowId = (resolved.activeVideoKind == "meeting_window") ? resolved.windowId : nil
            st.knownLobbyWindowIds = resolved.knownLobbyIds
            st.videoSourceOverride = initialOverride
            st.manualDisplayId = (request.mode == "display" || initialOverride == "display") ? resolved.displayId : nil
            st.activeVideoKind = resolved.activeVideoKind
            st.activeMicName = currentMicName
            st.selectedMicDeviceUid = normalizedMicUid
            st.micSwitchGeneration &+= 1
            st.lowDiskWarning = initialLowDiskWarning
            st.didTriggerLowDiskStop = false
            st.videoSwitchGeneration &+= 1
            st.assetWriter = writer
            st.videoInput = vInput
            st.remoteAudioWriter = remWriter
            st.micAudioWriter = micWriter
            st.activeRequest = request
            st.targetTitle = resolved.title
            st.activeDisplayId = resolved.displayId
            st.activeTencentPids = resolved.tencentPids
            st.videoWidth = targetDims.width
            st.videoHeight = targetDims.height
            st.configuredFps = clampedFps
            st.enableMic = enableMic
            st.enableSystemAudio = request.captureSystemAudio
            st.startedDate = now
            st.startedISO = iso
            st.startHostTimeSec = hostNow
            st.sessionStartPTS = nil
            st.lastVideoPTS = .invalid
            st.lastVideoSampleBuffer = nil
            st.hasValidClearVideoFrame = false
            st.framesWritten = 0
            st.lastErrorMessage = nil
            st.rawVideoURL = rawVidURL
            st.remoteAudioURL = remAudURL
            st.micAudioURL = micAudURL
            st.lastMuteCheckTime = 0
            st.mutedMicAccumSec = 0
            st.micMutedWarning = false
            st.isRecording = true
            st.isPaused = false
            st.pauseStartedHostSec = nil
            st.pausedDurationSec = 0.0
            st.pausedBySystemSleep = false
            st.isStopping = false
            st.isReconnectingVideo = false
            st.isReconnectingAudio = false
        }

        var videoStarted = false
        do {
            try await videoStream.startCapture()
            videoStarted = true
            if let aStream = audioStream {
                try await aStream.startCapture()
            }
        } catch {
            if videoStarted {
                try? await videoStream.stopCapture()
            }
            writer.cancelWriting()
            remWriter.cancel()
            micWriter.cancel()
            stateLock.withLock { st in
                st.videoStream = nil
                st.videoStreamConfig = nil
                st.audioStream = nil
                st.audioStreamConfig = nil
                st.isDualStream = false
                st.isUsingWindowVideoFilter = false
                st.activeWindowId = nil
                st.lastMeetingWindowId = nil
                st.knownLobbyWindowIds.removeAll()
                st.videoSourceOverride = "auto"
                st.manualDisplayId = nil
                st.activeVideoKind = "meeting_window"
                st.selectedMicDeviceUid = nil
                st.lowDiskWarning = false
                st.didTriggerLowDiskStop = false
                st.assetWriter = nil
                st.videoInput = nil
                st.remoteAudioWriter = nil
                st.micAudioWriter = nil
                st.lastVideoSampleBuffer = nil
                st.hasValidClearVideoFrame = false
                st.isRecording = false
                st.isPaused = false
                st.pauseStartedHostSec = nil
                st.pausedDurationSec = 0.0
                st.pausedBySystemSleep = false
                st.lastErrorMessage = error.localizedDescription
            }
            throw error
        }

        if isDualStream {
            NSLog("MeetNote: started dual-stream tencent_app capture (kind=\(resolved.activeVideoKind), windowFilter=\(resolved.isWindowFilter), windowId=\(resolved.windowId.map(String.init) ?? "fallback-display"), lobbyIds=\(resolved.knownLobbyIds), audioStream=\(audioStream != nil), mic=\(currentMicName ?? "none"), canvas=\(targetDims.width)x\(targetDims.height))")
        }

        setupActiveMonitors(mode: request.mode, enableMic: enableMic)
        return currentStatus()
    }

    // MARK: - Zero-Gap Pause & Resume

    /// Pauses active recording without writing black frames or silence garbage.
    /// Upon resume, all video and audio PTS values shift backwards by accumulated pause duration.
    @discardableResult
    public func pause() throws -> CaptureStatus {
        return try pauseInternal(bySystemSleep: false)
    }

    @discardableResult
    private func pauseInternal(bySystemSleep: Bool) throws -> CaptureStatus {
        let nowHost = CMClockGetTime(CMClockGetHostTimeClock()).seconds
        let result: (ok: Bool, changed: Bool) = stateLock.withLock { st in
            guard st.isRecording, !st.isStopping else { return (false, false) }
            if st.isPaused {
                return (true, false)
            }
            st.isPaused = true
            st.pauseStartedHostSec = nowHost
            st.pausedBySystemSleep = bySystemSleep
            return (true, true)
        }
        guard result.ok else {
            throw CaptureError.notRecording
        }
        let status = currentStatus()
        if result.changed {
            NSLog("MeetNote: recording paused (bySleep=\(bySystemSleep), elapsed=\(status.elapsedSeconds)s)")
            onVideoSourceChanged?(status)
        }
        return status
    }

    /// Resumes paused recording seamlessly with zero timestamp gap across video and both audio tracks.
    @discardableResult
    public func resume() throws -> CaptureStatus {
        let nowHost = CMClockGetTime(CMClockGetHostTimeClock()).seconds
        let result: (ok: Bool, changed: Bool, totalPaused: Double) = stateLock.withLock { st in
            guard st.isRecording, !st.isStopping else { return (false, false, 0) }
            guard st.isPaused else { return (true, false, st.pausedDurationSec) }
            if let pStart = st.pauseStartedHostSec {
                st.pausedDurationSec += max(0.0, nowHost - pStart)
            }
            st.pauseStartedHostSec = nil
            st.isPaused = false
            st.pausedBySystemSleep = false
            st.lastMuteCheckTime = 0
            return (true, true, st.pausedDurationSec)
        }
        guard result.ok else {
            throw CaptureError.notRecording
        }
        let status = currentStatus()
        if result.changed {
            NSLog("MeetNote: recording resumed (accumulated paused=\(String(format: "%.2f", result.totalPaused))s)")
            onVideoSourceChanged?(status)
        }
        return status
    }

    public func stop() async throws -> CaptureResult {
        let streams: (Bool, SCStream?, SCStream?) = stateLock.withLock { st in
            guard st.isRecording, !st.isStopping else { return (false, nil, nil) }
            st.isStopping = true
            return (true, st.videoStream, st.audioStream)
        }
        guard streams.0 else {
            throw CaptureError.notRecording
        }

        teardownMonitors()

        if let vStream = streams.1 {
            try? await vStream.stopCapture()
        }
        if let aStream = streams.2 {
            try? await aStream.stopCapture()
        }

        // Drain all capture queues so no callback touches writers afterwards
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            videoQueue.async {
                self.audioQueue.async {
                    self.micQueue.async {
                        cont.resume()
                    }
                }
            }
        }

        let stopHostTime = CMClockGetTime(CMClockGetHostTimeClock())
        let stoppedISO = ISO8601DateFormatter().string(from: Date())

        let snapshot = stateLock.withLockUnchecked { st -> (
            AVAssetWriter?, AVAssetWriterInput?, AudioTrackWriter?, AudioTrackWriter?,
            CaptureRequest?, String, String, Int, Int, Int, Int, URL?, URL?, URL?, Double
        ) in
            let totalPaused = Self.computeTotalPausedSeconds(
                nowHostSec: stopHostTime.seconds,
                isPaused: st.isPaused,
                pauseStartedHostSec: st.pauseStartedHostSec,
                pausedDurationSec: st.pausedDurationSec
            )
            let adjustedStopTime = Self.adjustPresentationTime(stopHostTime, pausedDurationSec: totalPaused)
            let startSec = st.sessionStartPTS?.seconds ?? st.startHostTimeSec
            let dur = max(0.1, adjustedStopTime.seconds - startSec)

            // Hold last frame up to adjustedStopTime so trailing static slide matches active unpaused audio duration
            if let lastBuf = st.lastVideoSampleBuffer,
               let vIn = st.videoInput,
               let aw = st.assetWriter,
               aw.status == .writing,
               st.sessionStartPTS != nil,
               st.lastVideoPTS.isValid,
               adjustedStopTime.seconds - st.lastVideoPTS.seconds > 0.2,
               vIn.isReadyForMoreMediaData {
                let fallbackDur = CMTime(value: 1, timescale: CMTimeScale(max(1, st.configuredFps)))
                if let finalBuf = Self.retimeSampleBuffer(lastBuf, to: adjustedStopTime, fallbackDuration: fallbackDur) {
                    if vIn.append(finalBuf) {
                        st.framesWritten += 1
                    }
                }
            }

            return (
                st.assetWriter, st.videoInput, st.remoteAudioWriter, st.micAudioWriter,
                st.activeRequest, st.targetTitle, st.startedISO, st.videoWidth, st.videoHeight, st.configuredFps, st.framesWritten,
                st.rawVideoURL, st.remoteAudioURL, st.micAudioURL, dur
            )
        }

        let (writer, vInput, remWriter, micWriter, req, title, startISO, width, height, fps, frames, rawVidURL, remAudURL, micAudURL, totalDur) = snapshot

        if let writer = writer, let vInput = vInput {
            if writer.status == .writing {
                vInput.markAsFinished()
                await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                    writer.finishWriting {
                        cont.resume()
                    }
                }
            } else {
                writer.cancelWriting()
            }
        }

        let remMetrics = await remWriter?.finish(totalDurationSec: totalDur)
        let micMetrics = await micWriter?.finish(totalDurationSec: totalDur)

        stateLock.withLock { st in
            st.videoStream = nil
            st.videoStreamConfig = nil
            st.audioStream = nil
            st.audioStreamConfig = nil
            st.isDualStream = false
            st.isUsingWindowVideoFilter = false
            st.activeWindowId = nil
            st.lastMeetingWindowId = nil
            st.knownLobbyWindowIds.removeAll()
            st.videoSourceOverride = "auto"
            st.manualDisplayId = nil
            st.activeVideoKind = "meeting_window"
            st.selectedMicDeviceUid = nil
            st.micSwitchGeneration &+= 1
            st.lowDiskWarning = false
            st.didTriggerLowDiskStop = false
            st.videoSwitchGeneration &+= 1
            st.assetWriter = nil
            st.videoInput = nil
            st.remoteAudioWriter = nil
            st.micAudioWriter = nil
            st.lastVideoSampleBuffer = nil
            st.hasValidClearVideoFrame = false
            st.isRecording = false
            st.isPaused = false
            st.pauseStartedHostSec = nil
            st.pausedDurationSec = 0.0
            st.pausedBySystemSleep = false
            st.isStopping = false
            st.isReconnectingVideo = false
            st.isReconnectingAudio = false
            st.isCheckingWindow = false
            st.windowCheckTask?.cancel()
            st.windowCheckTask = nil
            st.micMutedWarning = false
            st.mutedMicAccumSec = 0
        }

        let rawBytes = Self.fileSize(rawVidURL)
        let remBytes = Self.fileSize(remAudURL)
        let micBytes = Self.fileSize(micAudURL)

        let result = CaptureResult(
            meetingId: req?.meetingId ?? "",
            outputDir: req?.outputDir ?? "",
            mode: req?.mode ?? "display",
            targetTitle: title,
            videoPath: rawVidURL?.path ?? "",
            remoteAudioPath: remAudURL?.path ?? "",
            micAudioPath: micAudURL?.path ?? "",
            durationSeconds: (totalDur * 100).rounded() / 100,
            framesWritten: frames,
            width: width,
            height: height,
            fps: fps,
            rawVideoBytes: rawBytes,
            remoteAudioBytes: remBytes,
            micAudioBytes: micBytes,
            micPeak: micMetrics?.rawPeak ?? 0,
            remotePeak: remMetrics?.rawPeak ?? 0,
            micHasSignal: micMetrics?.hasSignal ?? false,
            remoteHasSignal: remMetrics?.hasSignal ?? false,
            micVadSegments: micMetrics?.vadSegments ?? [],
            remoteVadSegments: remMetrics?.vadSegments ?? [],
            startedAt: startISO,
            stoppedAt: stoppedISO,
            autoStarted: req?.autoStarted ?? false
        )

        if let outDir = req?.outputDir {
            let metaURL = URL(fileURLWithPath: outDir).appendingPathComponent("capture_meta.json")
            let enc = JSONEncoder()
            enc.outputFormatting = [.prettyPrinted, .sortedKeys]
            if let data = try? enc.encode(result) {
                try? data.write(to: metaURL, options: .atomic)
            }
        }

        return result
    }

    // MARK: - Live Video Source Hot-Switching (audioStream strictly untouched)

    /// Hot-switches the active video capture source during recording without touching `audioStream`.
    /// - `override`: `"auto"` | `"meeting_window"` | `"display"`
    /// - `displayId`: optional target display when `override == "display"`
    public func setVideoSource(override: String, displayId: UInt32? = nil) async throws -> CaptureStatus {
        let normalized = override.trimmingCharacters(in: .whitespacesAndNewlines)
        guard normalized == "auto" || normalized == "meeting_window" || normalized == "display" else {
            throw CaptureError.invalidVideoSource("仅支持 auto / meeting_window / display，收到：\(override)")
        }

        let snap = stateLock.withLock { st -> (Bool, Bool, SCStream?, CGDirectDisplayID, UInt64) in
            guard st.isRecording, !st.isStopping else {
                return (false, false, nil, 0, 0)
            }
            st.windowCheckTask?.cancel()
            st.windowCheckTask = nil
            st.isCheckingWindow = false
            st.videoSwitchGeneration &+= 1
            return (true, st.isDualStream, st.videoStream, st.activeDisplayId, st.videoSwitchGeneration)
        }

        guard snap.0, let currentStream = snap.2 else {
            throw CaptureError.notRecording
        }

        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)

        if !snap.1 {
            // Single-stream capture ("display" or "window"): only switching display is safe without disturbing combined audio
            guard normalized == "display" else {
                throw CaptureError.invalidVideoSource("当前为整屏录制模式，仅「锁定腾讯会议」双流录制支持在会议室窗口与屏幕间热切")
            }
            let mainId = CGMainDisplayID()
            let targetDisp = displayId.flatMap { did in content.displays.first(where: { $0.displayID == did }) }
                ?? content.displays.first(where: { $0.displayID == snap.3 })
                ?? content.displays.first(where: { $0.displayID == mainId })
                ?? content.displays.first
            guard let disp = targetDisp else {
                throw CaptureError.targetNotFound("未找到可用显示器")
            }
            let filter = SCContentFilter(display: disp, excludingWindows: [])
            try await currentStream.updateContentFilter(filter)
            stateLock.withLock { st in
                guard st.isRecording, !st.isStopping else { return }
                st.videoSourceOverride = "display"
                st.manualDisplayId = disp.displayID
                st.activeVideoKind = "display"
                st.activeDisplayId = disp.displayID
                st.activeWindowId = nil
                st.isUsingWindowVideoFilter = false
                st.targetTitle = "整个屏幕 (\(disp.width)×\(disp.height))"
            }
            let status = currentStatus()
            onVideoSourceChanged?(status)
            return status
        }

        // Dual-stream Tencent Meeting mode: record override and switch ONLY videoStream (audioStream 100% untouched)
        stateLock.withLock { st in
            guard st.isRecording, !st.isStopping else { return }
            st.videoSourceOverride = normalized
            st.manualDisplayId = (normalized == "display") ? displayId : nil
        }

        _ = try await applyTencentVideoTracking(content: content, expectedGeneration: snap.4, forceApply: true)
        let status = currentStatus()
        onVideoSourceChanged?(status)
        return status
    }

    // MARK: - Dynamic Meeting Room / Self-Share Hot Tracking, Sleep Guard, Disk Guard & Bluetooth Audio Hardening

    private func beginSleepAssertion() {
        endSleepAssertion()
        sleepActivityToken = ProcessInfo.processInfo.beginActivity(
            options: [.idleSystemSleepDisabled, .idleDisplaySleepDisabled, .suddenTerminationDisabled],
            reason: "MeetNote active meeting recording"
        )
    }

    private func endSleepAssertion() {
        if let token = sleepActivityToken {
            ProcessInfo.processInfo.endActivity(token)
            sleepActivityToken = nil
        }
    }

    private func setupActiveMonitors(mode: String, enableMic: Bool) {
        teardownMonitors()

        // Prevent idle display/system sleep & sudden termination strictly during active recording
        beginSleepAssertion()

        // Observe system sleep & wake so active recordings pause cleanly before sleep and reconnect on wake
        let wsNC = NSWorkspace.shared.notificationCenter
        willSleepObserver = wsNC.addObserver(
            forName: NSWorkspace.willSleepNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            self?.handleSystemWillSleep()
        }
        didWakeObserver = wsNC.addObserver(
            forName: NSWorkspace.didWakeNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            self?.handleSystemDidWake()
        }

        // 10s low-disk space guard across ALL recording modes (destroyed on stop -> 0% idle overhead)
        let dTimer = DispatchSource.makeTimerSource(queue: monitorQueue)
        dTimer.schedule(deadline: .now() + 10.0, repeating: 10.0)
        dTimer.setEventHandler { [weak self] in
            self?.checkDiskSpaceDuringRecording()
        }
        dTimer.resume()
        diskCheckTimer = dTimer

        if mode == "tencent_app" {
            let timer = DispatchSource.makeTimerSource(queue: monitorQueue)
            timer.schedule(deadline: .now() + 2.0, repeating: 2.0)
            timer.setEventHandler { [weak self] in
                self?.checkTencentWindowTracking()
            }
            timer.resume()
            windowFollowTimer = timer

            screenParamObserver = NotificationCenter.default.addObserver(
                forName: NSApplication.didChangeScreenParametersNotification,
                object: nil,
                queue: nil
            ) { [weak self] _ in
                self?.monitorQueue.async {
                    self?.checkTencentWindowTracking()
                }
            }
        }

        if enableMic {
            var defaultAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            let defaultBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                self?.scheduleAudioInputRebind(reason: "default_input_changed")
            }
            if AudioObjectAddPropertyListenerBlock(
                AudioObjectID(kAudioObjectSystemObject),
                &defaultAddr,
                monitorQueue,
                defaultBlock
            ) == noErr {
                defaultInputListenerBlock = defaultBlock
            }

            var devicesAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDevices,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            let devicesBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                self?.scheduleAudioInputRebind(reason: "device_list_changed")
            }
            if AudioObjectAddPropertyListenerBlock(
                AudioObjectID(kAudioObjectSystemObject),
                &devicesAddr,
                monitorQueue,
                devicesBlock
            ) == noErr {
                devicesListenerBlock = devicesBlock
            }
        }
    }

    private func teardownMonitors() {
        endSleepAssertion()

        micSwitchTask?.cancel()
        micSwitchTask = nil
        wakeReconnectTask?.cancel()
        wakeReconnectTask = nil

        windowFollowTimer?.cancel()
        windowFollowTimer = nil
        diskCheckTimer?.cancel()
        diskCheckTimer = nil
        stateLock.withLock { st in
            st.windowCheckTask?.cancel()
            st.windowCheckTask = nil
            st.isCheckingWindow = false
            st.micSwitchGeneration &+= 1
        }
        if let obs = screenParamObserver {
            NotificationCenter.default.removeObserver(obs)
            screenParamObserver = nil
        }
        let wsNC = NSWorkspace.shared.notificationCenter
        if let obs = willSleepObserver {
            wsNC.removeObserver(obs)
            willSleepObserver = nil
        }
        if let obs = didWakeObserver {
            wsNC.removeObserver(obs)
            didWakeObserver = nil
        }
        if let block = defaultInputListenerBlock {
            var addr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &addr, monitorQueue, block)
            defaultInputListenerBlock = nil
        }
        if let block = devicesListenerBlock {
            var addr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDevices,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &addr, monitorQueue, block)
            devicesListenerBlock = nil
        }
    }

    private func handleSystemWillSleep() {
        let shouldAutoPause = stateLock.withLock { st -> Bool in
            st.isRecording && !st.isStopping && !st.isPaused
        }
        guard shouldAutoPause else { return }
        NSLog("MeetNote: NSWorkspace.willSleepNotification -> auto-pausing capture to protect fragmented writers")
        _ = try? pauseInternal(bySystemSleep: true)
        onStatusNotice?("系统即将休眠，已自动暂停录制以保护音视频", "warning")
    }

    private func handleSystemDidWake() {
        let info = stateLock.withLock { st -> (Bool, Bool) in
            (st.isRecording && !st.isStopping, st.pausedBySystemSleep)
        }
        guard info.0 else { return }
        NSLog("MeetNote: NSWorkspace.didWakeNotification -> scheduling post-wake stream reconnect (wasPausedBySleep=\(info.1))")
        wakeReconnectTask?.cancel()
        wakeReconnectTask = Task { [weak self] in
            // Allow macOS WindowServer & CoreAudio HAL ~1.2s to stabilize after wake
            try? await Task.sleep(nanoseconds: 1_200_000_000)
            guard let self = self, !Task.isCancelled else { return }
            await self.reconnectStreamsAfterWake()
        }
    }

    private func reconnectStreamsAfterWake() async {
        let snap = stateLock.withLock { st -> (
            Bool, CaptureRequest?, Bool, Int, Int, Int, Bool, Bool, String?, String, CGDirectDisplayID?, Set<UInt32>, CGWindowID?, SCStream?, SCStream?, Bool
        ) in
            guard st.isRecording, !st.isStopping else {
                return (false, nil, false, 0, 0, 0, false, false, nil, "auto", nil, [], nil, nil, nil, false)
            }
            return (
                true,
                st.activeRequest,
                st.isDualStream,
                st.videoWidth,
                st.videoHeight,
                st.configuredFps,
                st.enableSystemAudio,
                st.enableMic,
                st.selectedMicDeviceUid,
                st.videoSourceOverride,
                st.manualDisplayId ?? (st.activeDisplayId != 0 ? st.activeDisplayId : nil),
                st.knownLobbyWindowIds,
                st.lastMeetingWindowId,
                st.videoStream,
                st.audioStream,
                st.pausedBySystemSleep
            )
        }
        guard snap.0, let req = snap.1 else { return }

        let resolvedMicUid: String?
        if let uid = snap.8, AudioDeviceManager.deviceID(forUID: uid) != nil {
            resolvedMicUid = uid
        } else {
            resolvedMicUid = nil
        }
        let resolvedMicName = resolvedMicUid.flatMap { AudioDeviceManager.deviceName(forUID: $0) }
            ?? Self.defaultInputDeviceName()

        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            let inCallNow = isTencentInCallProvider?() ?? false
            let resolved = try Self.resolveTarget(
                request: req,
                content: content,
                enableMic: snap.7,
                videoSourceOverride: snap.9,
                manualDisplayId: snap.10,
                knownLobbyIds: snap.11,
                previousMeetingWindowId: snap.12,
                tencentInCall: inCallNow
            )

            if snap.2 {
                // Dual-stream reconnect
                let vCfg = Self.makeVideoStreamConfig(
                    width: snap.3,
                    height: snap.4,
                    fps: snap.5,
                    captureSystemAudio: false,
                    captureMic: false,
                    micDeviceUid: nil,
                    windowScaling: true
                )
                let newVStream = SCStream(filter: resolved.videoFilter, configuration: vCfg, delegate: self)
                try newVStream.addStreamOutput(self, type: .screen, sampleHandlerQueue: videoQueue)
                try await newVStream.startCapture()

                var newAStream: SCStream? = nil
                var newACfg: SCStreamConfiguration? = nil
                if let aFilter = resolved.audioFilter, (snap.6 || snap.7) {
                    let aCfg = Self.makeAudioOnlyStreamConfig(
                        captureSystemAudio: snap.6,
                        captureMic: snap.7,
                        micDeviceUid: resolvedMicUid
                    )
                    let aStream = SCStream(filter: aFilter, configuration: aCfg, delegate: self)
                    if snap.6 {
                        try aStream.addStreamOutput(self, type: .audio, sampleHandlerQueue: audioQueue)
                    }
                    if snap.7 {
                        try aStream.addStreamOutput(self, type: .microphone, sampleHandlerQueue: micQueue)
                    }
                    try await aStream.startCapture()
                    newAStream = aStream
                    newACfg = aCfg
                }

                let finalAStream = newAStream
                let finalACfg = newACfg
                let aborted = stateLock.withLock { st -> Bool in
                    guard st.isRecording, !st.isStopping else { return true }
                    st.videoStream = newVStream
                    st.videoStreamConfig = vCfg
                    st.audioStream = finalAStream
                    st.audioStreamConfig = finalACfg
                    st.activeWindowId = resolved.windowId
                    if resolved.activeVideoKind == "meeting_window", let wid = resolved.windowId {
                        st.lastMeetingWindowId = wid
                    }
                    st.knownLobbyWindowIds.formUnion(resolved.knownLobbyIds)
                    st.isUsingWindowVideoFilter = resolved.isWindowFilter
                    st.activeVideoKind = resolved.activeVideoKind
                    st.activeDisplayId = resolved.displayId
                    st.activeTencentPids = resolved.tencentPids
                    st.targetTitle = resolved.title
                    st.activeMicName = resolvedMicName
                    st.lastErrorMessage = nil
                    return false
                }
                if aborted {
                    try? await newVStream.stopCapture()
                    try? await newAStream?.stopCapture()
                    return
                }
                if let oldV = snap.13 { try? await oldV.stopCapture() }
                if let oldA = snap.14 { try? await oldA.stopCapture() }
            } else {
                // Combined single-stream reconnect
                let cfg = Self.makeVideoStreamConfig(
                    width: snap.3,
                    height: snap.4,
                    fps: snap.5,
                    captureSystemAudio: snap.6,
                    captureMic: snap.7,
                    micDeviceUid: resolvedMicUid,
                    windowScaling: req.mode == "window"
                )
                let newStream = SCStream(filter: resolved.videoFilter, configuration: cfg, delegate: self)
                try newStream.addStreamOutput(self, type: .screen, sampleHandlerQueue: videoQueue)
                if snap.6 {
                    try newStream.addStreamOutput(self, type: .audio, sampleHandlerQueue: audioQueue)
                }
                if snap.7 {
                    try newStream.addStreamOutput(self, type: .microphone, sampleHandlerQueue: micQueue)
                }
                try await newStream.startCapture()

                let aborted = stateLock.withLock { st -> Bool in
                    guard st.isRecording, !st.isStopping else { return true }
                    st.videoStream = newStream
                    st.videoStreamConfig = cfg
                    st.activeDisplayId = resolved.displayId
                    st.activeTencentPids = resolved.tencentPids
                    st.activeMicName = resolvedMicName
                    st.lastErrorMessage = nil
                    return false
                }
                if aborted {
                    try? await newStream.stopCapture()
                    return
                }
                if let oldV = snap.13 { try? await oldV.stopCapture() }
            }

            if snap.15 {
                _ = try? resume()
                onStatusNotice?("系统已唤醒，已自动重连并恢复录制", "success")
            } else {
                onVideoSourceChanged?(currentStatus())
            }
            NSLog("MeetNote: post-wake reconnect succeeded (resumed=\(snap.15))")
        } catch {
            NSLog("MeetNote: post-wake reconnect initial attempt failed: \(error.localizedDescription), delegating to auto-reconnect")
            if snap.15 {
                _ = try? resume()
            }
            if snap.2 {
                attemptAutoReconnect(role: .video, initialError: error.localizedDescription)
                attemptAutoReconnect(role: .audio, initialError: error.localizedDescription)
            } else {
                attemptAutoReconnect(role: .combined, initialError: error.localizedDescription)
            }
        }
    }

    /// Runs every 10s strictly during active recording.
    /// - `< 2 GB`: sets `lowDiskWarning = true`
    /// - `< 500 MB`: triggers automatic graceful stop to flush fragmented MP4/M4A cleanly and prevent corruption.
    private func checkDiskSpaceDuringRecording() {
        let info = stateLock.withLock { st -> (Bool, String?, Bool, Bool) in
            (st.isRecording && !st.isStopping, st.activeRequest?.outputDir, st.lowDiskWarning, st.didTriggerLowDiskStop)
        }
        guard info.0, let outDir = info.1, let availBytes = Self.availableDiskSpaceBytes(forPath: outDir) else {
            return
        }

        switch Self.evaluateDiskSpace(availableBytes: availBytes) {
        case .ok:
            if info.2 {
                stateLock.withLock { $0.lowDiskWarning = false }
                onVideoSourceChanged?(currentStatus())
            }

        case .warning:
            if !info.2 {
                let availGB = Double(availBytes) / Double(1024 * 1024 * 1024)
                NSLog("MeetNote: low disk space warning (%.2f GB available at %@)", availGB, outDir)
                stateLock.withLock { $0.lowDiskWarning = true }
                onVideoSourceChanged?(currentStatus())
            }

        case .critical(let bytes):
            guard !info.3 else { return }
            let availMB = max(0, Int(bytes / (1024 * 1024)))
            let reason = "磁盘可用空间不足（剩余 \(availMB) MB，低于 500 MB 安全阈值），已自动优雅停录并封存音视频以防文件损坏"
            NSLog("MeetNote: CRITICAL low disk space (%d MB available) -> triggering graceful stop", availMB)
            stateLock.withLock { st in
                st.lowDiskWarning = true
                st.didTriggerLowDiskStop = true
                st.lastErrorMessage = reason
            }
            onVideoSourceChanged?(currentStatus())
            if let handler = onLowDiskAutoStop {
                handler(reason)
            } else if let fallback = onUnexpectedStop {
                fallback(reason)
            } else {
                Task { [weak self] in
                    _ = try? await self?.stop()
                }
            }
        }
    }

    /// Runs every 2s strictly during active `tencent_app` recording (0% idle overhead).
    /// Seamlessly hot-tracks meeting room ↔ self-shared app window / self-shared display switches on `videoStream`
    /// while NEVER touching `audioStream` (zero audio interruption).
    private func checkTencentWindowTracking() {
        let checkMeta: (Bool, UInt64) = stateLock.withLock { st in
            guard st.isRecording, !st.isStopping, !st.isReconnectingVideo,
                  st.isDualStream, !st.isCheckingWindow, st.videoStream != nil else {
                return (false, 0)
            }
            st.isCheckingWindow = true
            return (true, st.videoSwitchGeneration)
        }
        guard checkMeta.0 else { return }
        let expectedGen = checkMeta.1

        let task = Task { [weak self] in
            guard let self = self else { return }
            defer {
                self.stateLock.withLock { st in
                    st.isCheckingWindow = false
                    st.windowCheckTask = nil
                }
            }

            do {
                let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
                guard !Task.isCancelled else { return }
                let changed = try await self.applyTencentVideoTracking(
                    content: content,
                    expectedGeneration: expectedGen,
                    forceApply: false
                )
                if changed {
                    self.onVideoSourceChanged?(self.currentStatus())
                }
            } catch {
                NSLog("MeetNote: 2s meeting window tracking check failed: \(error.localizedDescription)")
            }
        }

        stateLock.withLock { st in
            if st.isCheckingWindow {
                st.windowCheckTask = task
            }
        }
    }

    /// Evaluates the desired video filter for `tencent_app` mode and hot-switches ONLY `videoStream`.
    /// Returns `true` if the active video kind, filter target, or title changed.
    @discardableResult
    private func applyTencentVideoTracking(
        content: SCShareableContent,
        expectedGeneration: UInt64,
        forceApply: Bool
    ) async throws -> Bool {
        let tencentApps = WindowFinder.findTencentApps(in: content)
        let pidSet = Set(tencentApps.map { $0.processID })

        let snap = stateLock.withLock { st -> (
            Bool, SCStream?, Bool, CGWindowID?, CGWindowID?, CGDirectDisplayID, String, String, String, CGDirectDisplayID?, Set<UInt32>
        ) in
            let valid = st.isRecording && !st.isStopping && !st.isReconnectingVideo && st.videoSwitchGeneration == expectedGeneration
            return (
                valid,
                st.videoStream,
                st.isUsingWindowVideoFilter,
                st.activeWindowId,
                st.lastMeetingWindowId,
                st.activeDisplayId,
                st.targetTitle,
                st.videoSourceOverride,
                st.activeVideoKind,
                st.manualDisplayId,
                st.knownLobbyWindowIds
            )
        }
        guard snap.0, let currentVideoStream = snap.1 else { return false }

        let currentOverride = snap.7
        let currentKind = snap.8
        let mainId = CGMainDisplayID()

        // Mode 1: Manual display override ("display")
        if currentOverride == "display" {
            let targetDisp = snap.9.flatMap { did in content.displays.first(where: { $0.displayID == did }) }
                ?? content.displays.first(where: { $0.displayID == snap.5 })
                ?? WindowFinder.findBestDisplayForApps(tencentApps, in: content)
                ?? content.displays.first(where: { $0.displayID == mainId })
                ?? content.displays.first
            guard let disp = targetDisp else { return false }

            let newTitle = "当前屏幕（手动）"
            let needsSwitch = forceApply || currentKind != "manual_display" || snap.2 || snap.5 != disp.displayID
            if needsSwitch {
                let filter = SCContentFilter(display: disp, excludingWindows: [])
                try await switchTencentVideoStream(
                    currentStream: currentVideoStream,
                    filter: filter,
                    windowId: nil,
                    lastMeetingWindowId: snap.4,
                    isWindowFilter: false,
                    displayId: disp.displayID,
                    activeVideoKind: "manual_display",
                    title: newTitle,
                    pids: pidSet.isEmpty ? stateLock.withLock({ $0.activeTencentPids }) : pidSet,
                    expectedGeneration: expectedGeneration
                )
                return true
            }
            return false
        }

        guard !tencentApps.isEmpty else { return false }

        // Refresh known lobby window IDs without ever blacklisting explicit meeting rooms,
        // dedicated Chinese-client room windows ("TencentMeeting"), or share windows.
        let discoveredLobbies = WindowFinder.identifyLobbyWindowIds(for: tencentApps, in: content)
        let preCallLobbies = preCallLobbyWindowIdsProvider?() ?? []
        let allCands = WindowFinder.buildWindowCandidates(in: content)
        let tencentCands = allCands.filter { pidSet.contains($0.ownerPid) }
        var mergedLobbyIds = snap.10.union(discoveredLobbies).union(preCallLobbies)
        for c in tencentCands where c.windowLayer == 0
            && (WindowFinder.isScreenShareTitle(c.title)
                || WindowFinder.hasMeetingTopicOrId(c.title)
                || WindowFinder.isDedicatedChineseRoomWindow(c, in: tencentCands)) {
            mergedLobbyIds.remove(c.windowId)
        }
        let updatedLobbyIds = mergedLobbyIds
        stateLock.withLock { st in
            guard st.videoSwitchGeneration == expectedGeneration else { return }
            st.knownLobbyWindowIds = updatedLobbyIds
            st.activeTencentPids = pidSet
        }

        // Mode 2: Force meeting room window ("meeting_window")
        if currentOverride == "meeting_window" {
            if let win = WindowFinder.findBestMeetingRoomWindow(for: tencentApps, in: content, excludingWindowIds: updatedLobbyIds) {
                let newTitle = Self.formatTencentTitle(
                    windowTitle: win.title,
                    appName: win.owningApplication?.applicationName
                )
                let winDispId = Self.displayId(forWindowFrame: win.frame, in: content) ?? snap.5
                let needsSwitch = forceApply || currentKind != "meeting_window" || !snap.2 || snap.3 != win.windowID
                if needsSwitch {
                    let filter = SCContentFilter(desktopIndependentWindow: win)
                    try await switchTencentVideoStream(
                        currentStream: currentVideoStream,
                        filter: filter,
                        windowId: win.windowID,
                        lastMeetingWindowId: win.windowID,
                        isWindowFilter: true,
                        displayId: winDispId,
                        activeVideoKind: "meeting_window",
                        title: newTitle,
                        pids: pidSet,
                        expectedGeneration: expectedGeneration
                    )
                    return true
                } else if newTitle != snap.6 {
                    stateLock.withLock { st in
                        guard st.videoSwitchGeneration == expectedGeneration else { return }
                        st.targetTitle = newTitle
                    }
                    return true
                }
                return false
            } else {
                // Keep an already-locked desktopIndependentWindow room stream intact (holding last clear frame)
                // instead of tearing it down for a display filter when the room is temporarily minimized to PiP.
                if snap.2 && currentKind == "meeting_window" {
                    return false
                }
                // Meeting room not visible right now and no window stream is active:
                // fall back to Tencent-app-only display filter excluding known lobby/auxiliary windows.
                guard let fallbackDisp = WindowFinder.findBestDisplayForApps(tencentApps, in: content)
                    ?? content.displays.first(where: { $0.displayID == mainId })
                    ?? content.displays.first else {
                    return false
                }
                let newTitle = "腾讯会议"
                let needsSwitch = forceApply || currentKind != "meeting_window" || snap.2 || snap.5 != fallbackDisp.displayID
                if needsSwitch {
                    let lobbySCWindows = content.windows.filter { updatedLobbyIds.contains($0.windowID) }
                    let fallbackFilter = SCContentFilter(display: fallbackDisp, including: tencentApps, exceptingWindows: lobbySCWindows)
                    try await switchTencentVideoStream(
                        currentStream: currentVideoStream,
                        filter: fallbackFilter,
                        windowId: nil,
                        lastMeetingWindowId: snap.4,
                        isWindowFilter: false,
                        displayId: fallbackDisp.displayID,
                        activeVideoKind: "meeting_window",
                        title: newTitle,
                        pids: pidSet,
                        expectedGeneration: expectedGeneration
                    )
                    return true
                }
                return false
            }
        }

        // Mode 3: Automatic tracking ("auto") — meeting room ↔ self-shared app window / self-shared display
        let displayCands = WindowFinder.buildDisplayCandidates(in: content)
        let inCall = isTencentInCallProvider?() ?? false
        let detected = WindowFinder.detectSelfScreenShareTarget(
            tencentWindows: tencentCands,
            allWindows: allCands,
            displays: displayCands,
            knownLobbyIds: updatedLobbyIds,
            previousMeetingWindowId: snap.4,
            tencentInCall: inCall
        )

        switch detected {
        case .meetingWindow(let wid):
            guard let win = content.windows.first(where: { $0.windowID == wid }) else { return false }
            let newTitle = Self.formatTencentTitle(
                windowTitle: win.title,
                appName: win.owningApplication?.applicationName
            )
            let winDispId = Self.displayId(forWindowFrame: win.frame, in: content) ?? snap.5
            let needsSwitch = forceApply || currentKind != "meeting_window" || !snap.2 || snap.3 != win.windowID
            if needsSwitch {
                let filter = SCContentFilter(desktopIndependentWindow: win)
                try await switchTencentVideoStream(
                    currentStream: currentVideoStream,
                    filter: filter,
                    windowId: win.windowID,
                    lastMeetingWindowId: win.windowID,
                    isWindowFilter: true,
                    displayId: winDispId,
                    activeVideoKind: "meeting_window",
                    title: newTitle,
                    pids: pidSet,
                    expectedGeneration: expectedGeneration
                )
                return true
            } else if newTitle != snap.6 || winDispId != snap.5 {
                stateLock.withLock { st in
                    guard st.videoSwitchGeneration == expectedGeneration else { return }
                    st.targetTitle = newTitle
                    st.activeDisplayId = winDispId
                }
                return newTitle != snap.6
            }
            return false

        case .sharedAppWindow(let wid, let appTitle):
            guard let win = content.windows.first(where: { $0.windowID == wid }) else { return false }
            let newTitle = Self.formatSelfShareWindowTitle(
                windowTitle: appTitle,
                appName: win.owningApplication?.applicationName
            )
            let winDispId = Self.displayId(forWindowFrame: win.frame, in: content) ?? snap.5
            let needsSwitch = forceApply || currentKind != "self_share_window" || !snap.2 || snap.3 != win.windowID
            if needsSwitch {
                let filter = SCContentFilter(desktopIndependentWindow: win)
                try await switchTencentVideoStream(
                    currentStream: currentVideoStream,
                    filter: filter,
                    windowId: win.windowID,
                    lastMeetingWindowId: snap.4,
                    isWindowFilter: true,
                    displayId: winDispId,
                    activeVideoKind: "self_share_window",
                    title: newTitle,
                    pids: pidSet,
                    expectedGeneration: expectedGeneration
                )
                return true
            } else if newTitle != snap.6 {
                stateLock.withLock { st in
                    guard st.videoSwitchGeneration == expectedGeneration else { return }
                    st.targetTitle = newTitle
                }
                return true
            }
            return false

        case .sharedDisplay(let did):
            guard let disp = content.displays.first(where: { $0.displayID == did })
                ?? content.displays.first(where: { $0.displayID == mainId })
                ?? content.displays.first else {
                return false
            }
            let newTitle = "自共享屏幕（自动）"
            let needsSwitch = forceApply || currentKind != "self_share_display" || snap.2 || snap.5 != disp.displayID
            if needsSwitch {
                let filter = SCContentFilter(display: disp, excludingWindows: [])
                try await switchTencentVideoStream(
                    currentStream: currentVideoStream,
                    filter: filter,
                    windowId: nil,
                    lastMeetingWindowId: snap.4,
                    isWindowFilter: false,
                    displayId: disp.displayID,
                    activeVideoKind: "self_share_display",
                    title: newTitle,
                    pids: pidSet,
                    expectedGeneration: expectedGeneration
                )
                return true
            }
            return false

        case nil:
            if !snap.2 && currentKind == "meeting_window" {
                if let targetDisplay = WindowFinder.findBestDisplayForApps(tencentApps, in: content),
                   targetDisplay.displayID != snap.5 {
                    let fallbackFilter = SCContentFilter(display: targetDisplay, including: tencentApps, exceptingWindows: [])
                    try await currentVideoStream.updateContentFilter(fallbackFilter)
                    stateLock.withLock { st in
                        guard st.videoSwitchGeneration == expectedGeneration else { return }
                        st.activeDisplayId = targetDisplay.displayID
                    }
                    NSLog("MeetNote: updated fallback videoStream display to \(targetDisplay.displayID)")
                }
            }
            return false
        }
    }

    private func switchTencentVideoStream(
        currentStream: SCStream,
        filter: SCContentFilter,
        windowId: CGWindowID?,
        lastMeetingWindowId: CGWindowID?,
        isWindowFilter: Bool,
        displayId: CGDirectDisplayID,
        activeVideoKind: String,
        title: String,
        pids: Set<pid_t>,
        expectedGeneration: UInt64
    ) async throws {
        do {
            try await currentStream.updateContentFilter(filter)
            stateLock.withLock { st in
                guard st.isRecording, !st.isStopping, st.videoSwitchGeneration == expectedGeneration else { return }
                st.activeWindowId = windowId
                st.lastMeetingWindowId = lastMeetingWindowId
                st.isUsingWindowVideoFilter = isWindowFilter
                st.activeDisplayId = displayId
                st.activeVideoKind = activeVideoKind
                st.targetTitle = title
                st.activeTencentPids = pids
            }
            NSLog("MeetNote: hot-switched videoStream -> \(activeVideoKind) (window=\(windowId.map(String.init) ?? "display:\(displayId)"), title=\(title)) [audioStream untouched]")
            Self.logger.notice("Video source switched: kind=\(activeVideoKind, privacy: .public) windowId=\(windowId ?? 0, privacy: .public) displayId=\(displayId, privacy: .public) title=\(title, privacy: .public)")
        } catch {
            // Cross-type filter switch (e.g. desktopIndependentWindow <-> display):
            // recreate ONLY videoStream, leaving audioStream 100% untouched.
            NSLog("MeetNote: updateContentFilter (\(activeVideoKind)) fell back to video-only recreate: \(error.localizedDescription)")
            try await recreateTencentVideoStream(
                filter: filter,
                windowId: windowId,
                lastMeetingWindowId: lastMeetingWindowId,
                isWindowFilter: isWindowFilter,
                displayId: displayId,
                activeVideoKind: activeVideoKind,
                title: title,
                pids: pids,
                expectedGeneration: expectedGeneration
            )
        }
    }

    private func recreateTencentVideoStream(
        filter: SCContentFilter,
        windowId: CGWindowID?,
        lastMeetingWindowId: CGWindowID?,
        isWindowFilter: Bool,
        displayId: CGDirectDisplayID,
        activeVideoKind: String,
        title: String,
        pids: Set<pid_t>,
        expectedGeneration: UInt64
    ) async throws {
        let info = stateLock.withLock { st -> (Bool, Int, Int, Int) in
            (st.isRecording && !st.isStopping && st.videoSwitchGeneration == expectedGeneration, st.videoWidth, st.videoHeight, st.configuredFps)
        }
        guard info.0 else { return }

        let vConfig = Self.makeVideoStreamConfig(
            width: info.1,
            height: info.2,
            fps: info.3,
            captureSystemAudio: false,
            captureMic: false,
            windowScaling: true
        )
        let newVideoStream = SCStream(filter: filter, configuration: vConfig, delegate: self)
        try newVideoStream.addStreamOutput(self, type: .screen, sampleHandlerQueue: videoQueue)
        try await newVideoStream.startCapture()

        let oldVideoStream: SCStream? = stateLock.withLock { st in
            guard st.isRecording, !st.isStopping, st.videoSwitchGeneration == expectedGeneration else {
                return newVideoStream // caller stopped or superseded while we were starting
            }
            let prev = st.videoStream
            st.videoStream = newVideoStream
            st.videoStreamConfig = vConfig
            st.activeWindowId = windowId
            st.lastMeetingWindowId = lastMeetingWindowId
            st.isUsingWindowVideoFilter = isWindowFilter
            st.activeDisplayId = displayId
            st.activeVideoKind = activeVideoKind
            st.targetTitle = title
            st.activeTencentPids = pids
            return prev
        }

        if let toStop = oldVideoStream {
            try? await toStop.stopCapture()
        }
        NSLog("MeetNote: recreated videoStream cleanly for \(activeVideoKind) (window=\(windowId.map(String.init) ?? "display:\(displayId)")) [audioStream untouched]")
        Self.logger.notice("Video source switched: kind=\(activeVideoKind, privacy: .public) windowId=\(windowId ?? 0, privacy: .public) displayId=\(displayId, privacy: .public) title=\(title, privacy: .public)")
    }

    /// Debounces rapid CoreAudio default-input & device-list changes (Bluetooth HFP/A2DP negotiation)
    /// by 800ms and retries `SCStream.updateConfiguration` up to 3 times with backoff.
    private func scheduleAudioInputRebind(reason: String) {
        let gen: UInt64? = stateLock.withLock { st in
            guard st.isRecording, !st.isStopping, st.enableMic else { return nil }
            st.micSwitchGeneration &+= 1
            return st.micSwitchGeneration
        }
        guard let expectedGen = gen else { return }

        micSwitchTask?.cancel()
        micSwitchTask = Task { [weak self] in
            // 800ms debounce for Bluetooth HFP/A2DP codec negotiation and hot-plug settling
            try? await Task.sleep(nanoseconds: 800_000_000)
            guard let self = self, !Task.isCancelled else { return }

            let retryDelaysNs: [UInt64] = [0, 600_000_000, 1_200_000_000]
            var lastErr: String? = nil
            var succeeded = false

            for (attempt, delayNs) in retryDelaysNs.enumerated() {
                if delayNs > 0 {
                    try? await Task.sleep(nanoseconds: delayNs)
                }
                guard !Task.isCancelled else { return }

                let info = self.stateLock.withLock { st -> (
                    Bool, SCStream?, SCStreamConfiguration?, String?, String?, Bool
                ) in
                    guard st.isRecording, !st.isStopping, st.enableMic,
                          st.micSwitchGeneration == expectedGen else {
                        return (false, nil, nil, nil, nil, false)
                    }
                    let isAudioBusy = st.isDualStream ? st.isReconnectingAudio : st.isReconnectingVideo
                    if isAudioBusy {
                        return (false, nil, nil, nil, nil, false)
                    }
                    let targetStream = st.audioStream ?? st.videoStream
                    let targetCfg = (st.audioStream != nil) ? st.audioStreamConfig : st.videoStreamConfig
                    return (true, targetStream, targetCfg, st.selectedMicDeviceUid, st.activeMicName, st.isDualStream)
                }
                guard info.0, let scStream = info.1, let cfg = info.2 else { return }

                // Resolve target mic UID: honor pinned UID if still connected, otherwise fall back to system default
                let pinnedUid = info.3
                let effectiveUid: String?
                var pinnedDisconnected = false
                if let uid = pinnedUid {
                    if AudioDeviceManager.deviceID(forUID: uid) != nil {
                        effectiveUid = uid
                    } else {
                        effectiveUid = nil
                        pinnedDisconnected = true
                    }
                } else {
                    effectiveUid = nil
                }

                let settledMicName = effectiveUid.flatMap { AudioDeviceManager.deviceName(forUID: $0) }
                    ?? Self.defaultInputDeviceName()
                let prevMicName = info.4

                // If device list changed (e.g. HDMI audio plugged in) and our effective device didn't change, avoid needless churn
                if reason == "device_list_changed" && !pinnedDisconnected && settledMicName == prevMicName && cfg.microphoneCaptureDeviceID == effectiveUid {
                    return
                }

                do {
                    cfg.microphoneCaptureDeviceID = effectiveUid
                    try await scStream.updateConfiguration(cfg)
                    let nameChanged = self.stateLock.withLock { st -> Bool in
                        guard st.micSwitchGeneration == expectedGen else { return false }
                        let diff = (st.activeMicName != settledMicName)
                        st.activeMicName = settledMicName
                        return diff
                    }
                    let displayMic = settledMicName ?? "默认麦克风"
                    NSLog("MeetNote: re-bound SCStream microphone on attempt \(attempt + 1) (reason=\(reason), mic=\(displayMic), uid=\(effectiveUid ?? "default"))")
                    if nameChanged || pinnedDisconnected {
                        self.onVideoSourceChanged?(self.currentStatus())
                        if pinnedDisconnected {
                            self.onStatusNotice?("指定麦克风已断开，已自动切换为：\(displayMic)", "warning")
                        } else {
                            self.onStatusNotice?("麦克风已切换为：\(displayMic)", "info")
                        }
                    }
                    succeeded = true
                    break
                } catch {
                    lastErr = error.localizedDescription
                    NSLog("MeetNote: updateConfiguration after mic switch attempt \(attempt + 1)/3 failed: \(lastErr ?? "")")
                }
            }

            if !succeeded, !Task.isCancelled {
                let errMsg = lastErr ?? "麦克风重绑失败"
                let stillSame = self.stateLock.withLock { st -> (Bool, Bool) in
                    (st.isRecording && !st.isStopping && st.micSwitchGeneration == expectedGen, st.isDualStream)
                }
                if stillSame.0 {
                    self.onStatusNotice?("蓝牙/麦克风切麦重试失败，正在自动重连音频流...", "warning")
                    self.attemptAutoReconnect(role: stillSame.1 ? .audio : .combined, initialError: errMsg)
                }
            }
        }
    }

    // MARK: - 3x Exponential Backoff Auto-Reconnect on Transient Stream Error

    private func attemptAutoReconnect(role: StreamRole, initialError: String) {
        let shouldStart = stateLock.withLock { st -> (Bool, CaptureRequest?, Int, Int, Int, Bool, Bool) in
            guard st.isRecording, !st.isStopping else {
                return (false, nil, 0, 0, 0, false, false)
            }
            switch role {
            case .video, .combined:
                guard !st.isReconnectingVideo else { return (false, nil, 0, 0, 0, false, false) }
                st.isReconnectingVideo = true
            case .audio:
                guard !st.isReconnectingAudio else { return (false, nil, 0, 0, 0, false, false) }
                st.isReconnectingAudio = true
            }
            st.lastErrorMessage = initialError
            return (true, st.activeRequest, st.videoWidth, st.videoHeight, st.configuredFps, st.enableSystemAudio, st.enableMic)
        }
        guard shouldStart.0, let req = shouldStart.1 else { return }

        Task {
            let backoffs: [UInt64] = [800_000_000, 2_000_000_000, 4_000_000_000]
            var lastErr = initialError

            for (attempt, delayNs) in backoffs.enumerated() {
                try? await Task.sleep(nanoseconds: delayNs)
                let stillActive = stateLock.withLock { $0.isRecording && !$0.isStopping }
                guard stillActive else {
                    stateLock.withLock { st in
                        if role == .audio { st.isReconnectingAudio = false } else { st.isReconnectingVideo = false }
                    }
                    return
                }

                do {
                    let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
                    let reconnectPrefs = stateLock.withLock { st -> (String, CGDirectDisplayID?, Set<UInt32>, CGWindowID?) in
                        (st.videoSourceOverride, st.manualDisplayId ?? (st.activeDisplayId != 0 ? st.activeDisplayId : nil), st.knownLobbyWindowIds, st.lastMeetingWindowId)
                    }
                    let inCallNow = isTencentInCallProvider?() ?? false
                    let resolved = try Self.resolveTarget(
                        request: req,
                        content: content,
                        enableMic: shouldStart.6,
                        videoSourceOverride: reconnectPrefs.0,
                        manualDisplayId: reconnectPrefs.1,
                        knownLobbyIds: reconnectPrefs.2,
                        previousMeetingWindowId: reconnectPrefs.3,
                        tencentInCall: inCallNow
                    )

                    switch role {
                    case .video:
                        let vCfg = Self.makeVideoStreamConfig(
                            width: shouldStart.2,
                            height: shouldStart.3,
                            fps: shouldStart.4,
                            captureSystemAudio: false,
                            captureMic: false,
                            windowScaling: true
                        )
                        let newVStream = SCStream(filter: resolved.videoFilter, configuration: vCfg, delegate: self)
                        try newVStream.addStreamOutput(self, type: .screen, sampleHandlerQueue: videoQueue)
                        try await newVStream.startCapture()

                        let shouldAbort = stateLock.withLock { st -> Bool in
                            guard st.isRecording, !st.isStopping else { return true }
                            st.videoStream = newVStream
                            st.videoStreamConfig = vCfg
                            st.activeWindowId = resolved.windowId
                            if resolved.activeVideoKind == "meeting_window", let wid = resolved.windowId {
                                st.lastMeetingWindowId = wid
                            }
                            st.knownLobbyWindowIds.formUnion(resolved.knownLobbyIds)
                            st.isUsingWindowVideoFilter = resolved.isWindowFilter
                            st.activeVideoKind = resolved.activeVideoKind
                            st.activeDisplayId = resolved.displayId
                            st.activeTencentPids = resolved.tencentPids
                            st.targetTitle = resolved.title
                            st.isReconnectingVideo = false
                            st.lastErrorMessage = nil
                            return false
                        }
                        if shouldAbort {
                            try? await newVStream.stopCapture()
                            return
                        }
                        NSLog("MeetNote: videoStream auto-reconnected cleanly on attempt \(attempt + 1) [audioStream untouched]")
                        onVideoSourceChanged?(currentStatus())
                        return

                    case .audio:
                        guard let audioFilter = resolved.audioFilter, (shouldStart.5 || shouldStart.6) else {
                            stateLock.withLock { $0.isReconnectingAudio = false }
                            return
                        }
                        let pinnedUid = stateLock.withLock { $0.selectedMicDeviceUid }
                        let effectiveMicUid = pinnedUid.flatMap { AudioDeviceManager.deviceID(forUID: $0) != nil ? $0 : nil }
                        let aCfg = Self.makeAudioOnlyStreamConfig(
                            captureSystemAudio: shouldStart.5,
                            captureMic: shouldStart.6,
                            micDeviceUid: effectiveMicUid
                        )
                        let newAStream = SCStream(filter: audioFilter, configuration: aCfg, delegate: self)
                        if shouldStart.5 {
                            try newAStream.addStreamOutput(self, type: .audio, sampleHandlerQueue: audioQueue)
                        }
                        if shouldStart.6 {
                            try newAStream.addStreamOutput(self, type: .microphone, sampleHandlerQueue: micQueue)
                        }
                        try await newAStream.startCapture()

                        let reconnectedMicName = effectiveMicUid.flatMap { AudioDeviceManager.deviceName(forUID: $0) }
                            ?? Self.defaultInputDeviceName()
                        let shouldAbort = stateLock.withLock { st -> Bool in
                            guard st.isRecording, !st.isStopping else { return true }
                            st.audioStream = newAStream
                            st.audioStreamConfig = aCfg
                            st.activeTencentPids = resolved.tencentPids
                            st.activeMicName = reconnectedMicName
                            st.isReconnectingAudio = false
                            st.lastErrorMessage = nil
                            return false
                        }
                        if shouldAbort {
                            try? await newAStream.stopCapture()
                            return
                        }
                        NSLog("MeetNote: audioStream auto-reconnected cleanly on attempt \(attempt + 1)")
                        onVideoSourceChanged?(currentStatus())
                        return

                    case .combined:
                        let pinnedUid = stateLock.withLock { $0.selectedMicDeviceUid }
                        let effectiveMicUid = pinnedUid.flatMap { AudioDeviceManager.deviceID(forUID: $0) != nil ? $0 : nil }
                        let cfg = Self.makeVideoStreamConfig(
                            width: shouldStart.2,
                            height: shouldStart.3,
                            fps: shouldStart.4,
                            captureSystemAudio: shouldStart.5,
                            captureMic: shouldStart.6,
                            micDeviceUid: effectiveMicUid,
                            windowScaling: req.mode == "window"
                        )
                        let newStream = SCStream(filter: resolved.videoFilter, configuration: cfg, delegate: self)
                        try newStream.addStreamOutput(self, type: .screen, sampleHandlerQueue: videoQueue)
                        if shouldStart.5 {
                            try newStream.addStreamOutput(self, type: .audio, sampleHandlerQueue: audioQueue)
                        }
                        if shouldStart.6 {
                            try newStream.addStreamOutput(self, type: .microphone, sampleHandlerQueue: micQueue)
                        }
                        try await newStream.startCapture()

                        let shouldAbort = stateLock.withLock { st -> Bool in
                            guard st.isRecording, !st.isStopping else { return true }
                            st.videoStream = newStream
                            st.videoStreamConfig = cfg
                            st.activeDisplayId = resolved.displayId
                            st.activeTencentPids = resolved.tencentPids
                            st.isReconnectingVideo = false
                            st.lastErrorMessage = nil
                            return false
                        }
                        if shouldAbort {
                            try? await newStream.stopCapture()
                            return
                        }
                        NSLog("MeetNote: SCStream auto-reconnected cleanly on attempt \(attempt + 1)")
                        return
                    }
                } catch {
                    lastErr = error.localizedDescription
                    NSLog("MeetNote: SCStream (\(role)) reconnect attempt \(attempt + 1) failed: \(lastErr)")
                }
            }

            let finalErr = lastErr
            stateLock.withLock { st in
                if role == .audio { st.isReconnectingAudio = false } else { st.isReconnectingVideo = false }
                st.lastErrorMessage = finalErr
            }
            onUnexpectedStop?(finalErr)
        }
    }

    // MARK: - Helpers

    private struct ResolvedTarget {
        let videoFilter: SCContentFilter
        let audioFilter: SCContentFilter?
        let isWindowFilter: Bool
        let windowId: CGWindowID?
        let sourceWidth: Double
        let sourceHeight: Double
        let title: String
        let displayId: CGDirectDisplayID
        let tencentPids: Set<pid_t>
        let activeVideoKind: String
        let knownLobbyIds: Set<UInt32>
    }

    private static func formatTencentTitle(windowTitle: String?, appName: String?) -> String {
        let activeName = (windowTitle ?? appName ?? "腾讯会议").trimmingCharacters(in: .whitespacesAndNewlines)
        let lowerActive = activeName.lowercased()
        if activeName.isEmpty || activeName == "腾讯会议" || lowerActive == "tencentmeeting" || lowerActive == "wemeet" {
            return "腾讯会议"
        }
        return "腾讯会议 (\(activeName))"
    }

    private static func formatSelfShareWindowTitle(windowTitle: String?, appName: String?) -> String {
        let t = (windowTitle ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let a = (appName ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let label: String
        if !t.isEmpty && t.count <= 24 {
            label = t
        } else if !a.isEmpty {
            label = a
        } else if !t.isEmpty {
            label = String(t.prefix(24)) + "…"
        } else {
            label = "共享窗口"
        }
        return "自共享窗口：\(label)"
    }

    private static func displayId(forWindowFrame frame: CGRect, in content: SCShareableContent) -> CGDirectDisplayID? {
        let center = CGPoint(x: frame.midX, y: frame.midY)
        if let containing = content.displays.first(where: { $0.frame.contains(center) }) {
            return containing.displayID
        }
        return content.displays.max { lhs, rhs in
            let i0 = lhs.frame.intersection(frame)
            let i1 = rhs.frame.intersection(frame)
            let a0 = i0.isNull ? 0 : i0.width * i0.height
            let a1 = i1.isNull ? 0 : i1.width * i1.height
            return a0 < a1
        }?.displayID
    }

    private static func resolveTarget(
        request: CaptureRequest,
        content: SCShareableContent,
        enableMic: Bool,
        videoSourceOverride: String = "auto",
        manualDisplayId: CGDirectDisplayID? = nil,
        knownLobbyIds: Set<UInt32> = [],
        previousMeetingWindowId: CGWindowID? = nil,
        tencentInCall: Bool = false
    ) throws -> ResolvedTarget {
        switch request.mode {
        case "tencent_app":
            let tencentApps = WindowFinder.findTencentApps(in: content)
            guard !tencentApps.isEmpty else {
                throw CaptureError.tencentMeetingNotFound
            }
            let mainId = CGMainDisplayID()
            let mainDisplay = content.displays.first(where: { $0.displayID == mainId }) ?? content.displays.first
            guard let bestDisplay = WindowFinder.findBestDisplayForApps(tencentApps, in: content) ?? mainDisplay,
                  let audioDisplay = mainDisplay ?? WindowFinder.findBestDisplayForApps(tencentApps, in: content) else {
                throw CaptureError.targetNotFound("未找到可用显示器")
            }

            let audioFilter: SCContentFilter? = (request.captureSystemAudio || enableMic)
                ? SCContentFilter(display: audioDisplay, including: tencentApps, exceptingWindows: [])
                : nil
            let pids = Set(tencentApps.map { $0.processID })
            let allCands = WindowFinder.buildWindowCandidates(in: content)
            let tencentCands = allCands.filter { pids.contains($0.ownerPid) }
            let discoveredLobbies = WindowFinder.identifyLobbyWindowIds(from: tencentCands, matchingPids: pids)
            var mergedLobbyIds = knownLobbyIds.union(discoveredLobbies)
            for c in tencentCands where c.windowLayer == 0
                && (WindowFinder.isScreenShareTitle(c.title)
                    || WindowFinder.hasMeetingTopicOrId(c.title)
                    || WindowFinder.isDedicatedChineseRoomWindow(c, in: tencentCands)) {
                mergedLobbyIds.remove(c.windowId)
            }
            // Safety guard: if pre-call snapshot alone would exclude ALL eligible windows while not in a call,
            // keep only dynamic lobbies so manual recording on a single window still works.
            let eligibleNonExcluded = tencentCands.filter {
                $0.windowLayer == 0 && $0.width >= 420 && $0.height >= 280 && !mergedLobbyIds.contains($0.windowId)
            }
            if eligibleNonExcluded.isEmpty && !tencentInCall {
                mergedLobbyIds = discoveredLobbies
            }

            if videoSourceOverride == "display" {
                let targetDisp = manualDisplayId.flatMap { did in content.displays.first(where: { $0.displayID == did }) }
                    ?? bestDisplay
                let filter = SCContentFilter(display: targetDisp, excludingWindows: [])
                let scale = WindowFinder.backingScale(for: targetDisp.displayID)
                return ResolvedTarget(
                    videoFilter: filter,
                    audioFilter: audioFilter,
                    isWindowFilter: false,
                    windowId: nil,
                    sourceWidth: Double(targetDisp.width) * scale,
                    sourceHeight: Double(targetDisp.height) * scale,
                    title: "当前屏幕（手动）",
                    displayId: targetDisp.displayID,
                    tencentPids: pids,
                    activeVideoKind: "manual_display",
                    knownLobbyIds: mergedLobbyIds
                )
            }

            if videoSourceOverride == "auto" {
                let displayCands = WindowFinder.buildDisplayCandidates(in: content)
                if let detected = WindowFinder.detectSelfScreenShareTarget(
                    tencentWindows: tencentCands,
                    allWindows: allCands,
                    displays: displayCands,
                    knownLobbyIds: mergedLobbyIds,
                    previousMeetingWindowId: previousMeetingWindowId,
                    tencentInCall: tencentInCall
                ) {
                    switch detected {
                    case .meetingWindow(let wid):
                        if let meetingWin = content.windows.first(where: { $0.windowID == wid }) {
                            let videoFilter = SCContentFilter(desktopIndependentWindow: meetingWin)
                            let scale = WindowFinder.backingScale(forWindowFrame: meetingWin.frame)
                            let targetTitle = formatTencentTitle(
                                windowTitle: meetingWin.title,
                                appName: meetingWin.owningApplication?.applicationName ?? tencentApps.first?.applicationName
                            )
                            return ResolvedTarget(
                                videoFilter: videoFilter,
                                audioFilter: audioFilter,
                                isWindowFilter: true,
                                windowId: meetingWin.windowID,
                                sourceWidth: Double(meetingWin.frame.width) * scale,
                                sourceHeight: Double(meetingWin.frame.height) * scale,
                                title: targetTitle,
                                displayId: displayId(forWindowFrame: meetingWin.frame, in: content) ?? bestDisplay.displayID,
                                tencentPids: pids,
                                activeVideoKind: "meeting_window",
                                knownLobbyIds: mergedLobbyIds
                            )
                        }
                    case .sharedAppWindow(let wid, let appTitle):
                        if let sharedWin = content.windows.first(where: { $0.windowID == wid }) {
                            let videoFilter = SCContentFilter(desktopIndependentWindow: sharedWin)
                            let scale = WindowFinder.backingScale(forWindowFrame: sharedWin.frame)
                            let targetTitle = formatSelfShareWindowTitle(
                                windowTitle: appTitle,
                                appName: sharedWin.owningApplication?.applicationName
                            )
                            return ResolvedTarget(
                                videoFilter: videoFilter,
                                audioFilter: audioFilter,
                                isWindowFilter: true,
                                windowId: sharedWin.windowID,
                                sourceWidth: Double(sharedWin.frame.width) * scale,
                                sourceHeight: Double(sharedWin.frame.height) * scale,
                                title: targetTitle,
                                displayId: displayId(forWindowFrame: sharedWin.frame, in: content) ?? bestDisplay.displayID,
                                tencentPids: pids,
                                activeVideoKind: "self_share_window",
                                knownLobbyIds: mergedLobbyIds
                            )
                        }
                    case .sharedDisplay(let did):
                        let shareDisp = content.displays.first(where: { $0.displayID == did }) ?? bestDisplay
                        let videoFilter = SCContentFilter(display: shareDisp, excludingWindows: [])
                        let scale = WindowFinder.backingScale(for: shareDisp.displayID)
                        return ResolvedTarget(
                            videoFilter: videoFilter,
                            audioFilter: audioFilter,
                            isWindowFilter: false,
                            windowId: nil,
                            sourceWidth: Double(shareDisp.width) * scale,
                            sourceHeight: Double(shareDisp.height) * scale,
                            title: "自共享屏幕（自动）",
                            displayId: shareDisp.displayID,
                            tencentPids: pids,
                            activeVideoKind: "self_share_display",
                            knownLobbyIds: mergedLobbyIds
                        )
                    }
                }
            }

            if let meetingWin = WindowFinder.findBestMeetingRoomWindow(for: tencentApps, in: content, excludingWindowIds: mergedLobbyIds) {
                let videoFilter = SCContentFilter(desktopIndependentWindow: meetingWin)
                let scale = WindowFinder.backingScale(forWindowFrame: meetingWin.frame)
                let targetTitle = formatTencentTitle(
                    windowTitle: meetingWin.title,
                    appName: meetingWin.owningApplication?.applicationName ?? tencentApps.first?.applicationName
                )
                return ResolvedTarget(
                    videoFilter: videoFilter,
                    audioFilter: audioFilter,
                    isWindowFilter: true,
                    windowId: meetingWin.windowID,
                    sourceWidth: Double(meetingWin.frame.width) * scale,
                    sourceHeight: Double(meetingWin.frame.height) * scale,
                    title: targetTitle,
                    displayId: displayId(forWindowFrame: meetingWin.frame, in: content) ?? bestDisplay.displayID,
                    tencentPids: pids,
                    activeVideoKind: "meeting_window",
                    knownLobbyIds: mergedLobbyIds
                )
            } else {
                // Brief fallback while meeting room window is spawning; 2s monitor upgrades to desktopIndependentWindow
                let lobbySCWindows = content.windows.filter { mergedLobbyIds.contains($0.windowID) }
                let fallbackFilter = SCContentFilter(display: bestDisplay, including: tencentApps, exceptingWindows: lobbySCWindows)
                let scale = WindowFinder.backingScale(for: bestDisplay.displayID)
                let targetTitle = formatTencentTitle(
                    windowTitle: WindowFinder.activeTencentWindowTitle(in: content),
                    appName: tencentApps.first?.applicationName
                )
                return ResolvedTarget(
                    videoFilter: fallbackFilter,
                    audioFilter: audioFilter,
                    isWindowFilter: false,
                    windowId: nil,
                    sourceWidth: Double(bestDisplay.width) * scale,
                    sourceHeight: Double(bestDisplay.height) * scale,
                    title: targetTitle,
                    displayId: bestDisplay.displayID,
                    tencentPids: pids,
                    activeVideoKind: "meeting_window",
                    knownLobbyIds: mergedLobbyIds
                )
            }

        case "window":
            guard let wid = request.windowId,
                  let window = content.windows.first(where: { $0.windowID == wid }) else {
                throw CaptureError.targetNotFound("未找到指定窗口")
            }
            let filter = SCContentFilter(desktopIndependentWindow: window)
            let scale = WindowFinder.backingScale(forWindowFrame: window.frame)
            return ResolvedTarget(
                videoFilter: filter,
                audioFilter: nil,
                isWindowFilter: true,
                windowId: window.windowID,
                sourceWidth: Double(window.frame.width) * scale,
                sourceHeight: Double(window.frame.height) * scale,
                title: window.title ?? window.owningApplication?.applicationName ?? "指定窗口",
                displayId: CGMainDisplayID(),
                tencentPids: [],
                activeVideoKind: "meeting_window",
                knownLobbyIds: []
            )

        default: // "display"
            let mainId = CGMainDisplayID()
            let display: SCDisplay?
            if let requestedId = request.displayId {
                display = content.displays.first(where: { $0.displayID == requestedId })
            } else {
                display = content.displays.first(where: { $0.displayID == mainId }) ?? content.displays.first
            }
            guard let targetDisplay = display else {
                throw CaptureError.targetNotFound("未找到可用显示器")
            }
            let filter = SCContentFilter(display: targetDisplay, excludingWindows: [])
            let scale = WindowFinder.backingScale(for: targetDisplay.displayID)
            return ResolvedTarget(
                videoFilter: filter,
                audioFilter: nil,
                isWindowFilter: false,
                windowId: nil,
                sourceWidth: Double(targetDisplay.width) * scale,
                sourceHeight: Double(targetDisplay.height) * scale,
                title: "整个屏幕 (\(targetDisplay.width)×\(targetDisplay.height))",
                displayId: targetDisplay.displayID,
                tencentPids: [],
                activeVideoKind: "display",
                knownLobbyIds: []
            )
        }
    }

    private static func makeVideoStreamConfig(
        width: Int,
        height: Int,
        fps: Int,
        captureSystemAudio: Bool,
        captureMic: Bool,
        micDeviceUid: String? = nil,
        windowScaling: Bool
    ) -> SCStreamConfiguration {
        let config = SCStreamConfiguration()
        config.width = width
        config.height = height
        config.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
        config.showsCursor = true
        config.queueDepth = 6
        config.pixelFormat = kCVPixelFormatType_32BGRA
        if windowScaling {
            config.scalesToFit = true
            config.preservesAspectRatio = true
            config.ignoreShadowsSingleWindow = true
        }
        config.capturesAudio = captureSystemAudio
        config.excludesCurrentProcessAudio = true
        config.sampleRate = 48000
        config.channelCount = 2
        config.captureMicrophone = captureMic
        if captureMic {
            config.microphoneCaptureDeviceID = micDeviceUid
        }
        return config
    }

    /// Ultra-lightweight 64x64 0.5fps placeholder configuration for dedicated Tencent Meeting audio capture.
    /// No `.screen` output is attached to this stream -> near-zero video cost, zero audio dropout across window switches.
    private static func makeAudioOnlyStreamConfig(
        captureSystemAudio: Bool,
        captureMic: Bool,
        micDeviceUid: String? = nil
    ) -> SCStreamConfiguration {
        let config = SCStreamConfiguration()
        config.width = 64
        config.height = 64
        config.minimumFrameInterval = CMTime(value: 2, timescale: 1) // 0.5 fps placeholder
        config.showsCursor = false
        config.queueDepth = 3
        config.pixelFormat = kCVPixelFormatType_32BGRA
        config.capturesAudio = captureSystemAudio
        config.excludesCurrentProcessAudio = true
        config.sampleRate = 48000
        config.channelCount = 2
        config.captureMicrophone = captureMic
        if captureMic {
            config.microphoneCaptureDeviceID = micDeviceUid
        }
        return config
    }

    /// Fits meeting room canvas inside `maxW x maxH` while ensuring a crisp HD canvas even if
    /// the meeting window starts smaller than 1280x720 before maximizing or viewing screen shares.
    private static func fitMeetingCanvasDimensions(srcW: Double, srcH: Double, maxW: Int, maxH: Int) -> (width: Int, height: Int) {
        guard srcW > 0, srcH > 0 else { return (min(1920, maxW), min(1080, maxH)) }
        var effectiveW = srcW
        var effectiveH = srcH
        // Prevent extreme ultrawide fallback display from collapsing vertical resolution
        if effectiveW / effectiveH > 2.25 {
            effectiveW = effectiveH * (16.0 / 9.0)
        }
        if effectiveW < 1280 && effectiveH < 720 {
            let upScale = min(Double(maxW) / effectiveW, Double(maxH) / effectiveH)
            let targetUp = min(upScale, max(1280.0 / effectiveW, 720.0 / effectiveH))
            effectiveW *= targetUp
            effectiveH *= targetUp
        }
        return fitDimensions(srcW: effectiveW, srcH: effectiveH, maxW: maxW, maxH: maxH)
    }

    private static func fitDimensions(srcW: Double, srcH: Double, maxW: Int, maxH: Int) -> (width: Int, height: Int) {
        guard srcW > 0, srcH > 0 else { return (1920, 1080) }
        let ratio = min(1.0, min(Double(maxW) / srcW, Double(maxH) / srcH))
        var w = Int((srcW * ratio).rounded())
        var h = Int((srcH * ratio).rounded())
        w = max(320, w - (w % 2))
        h = max(240, h - (h % 2))
        return (w, h)
    }

    private static func recommendedStage1Bitrate(width: Int, height: Int, fps: Int) -> Int {
        let pixelFactor = Double(width * height) / Double(1920 * 1080)
        let fpsFactor = max(0.5, Double(fps) / 5.0)
        return Int(max(500_000, min(5_000_000, 1_500_000.0 * pixelFactor * sqrt(fpsFactor))))
    }

    private static func fileSize(_ url: URL?) -> Int64 {
        guard let url = url,
              let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
              let size = attrs[.size] as? NSNumber else {
            return 0
        }
        return size.int64Value
    }

    /// Ultra-fast (<0.1ms) strided luma estimation (default stride = 32px in X & Y) on a CVPixelBuffer.
    /// Returns normalized average Rec.709 luma in `0.0...1.0`.
    public static func estimateAverageLuma(pixelBuffer: CVPixelBuffer, stride: Int = 32) -> Float {
        CVPixelBufferLockBaseAddress(pixelBuffer, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(pixelBuffer, .readOnly) }

        let width = CVPixelBufferGetWidth(pixelBuffer)
        let height = CVPixelBufferGetHeight(pixelBuffer)
        guard width > 0, height > 0 else { return 0.0 }

        let step = max(1, min(stride, min(width, height)))
        var sumLuma255: Float = 0.0
        var sampleCount: Int = 0

        if CVPixelBufferIsPlanar(pixelBuffer) {
            guard let yBase = CVPixelBufferGetBaseAddressOfPlane(pixelBuffer, 0) else { return 0.0 }
            let bytesPerRow = CVPixelBufferGetBytesPerRowOfPlane(pixelBuffer, 0)
            let ptr = yBase.assumingMemoryBound(to: UInt8.self)
            var y = 0
            while y < height {
                let rowBase = y * bytesPerRow
                var x = 0
                while x < width {
                    sumLuma255 += Float(ptr[rowBase + x])
                    sampleCount += 1
                    x += step
                }
                y += step
            }
        } else {
            guard let base = CVPixelBufferGetBaseAddress(pixelBuffer) else { return 0.0 }
            let bytesPerRow = CVPixelBufferGetBytesPerRow(pixelBuffer)
            let ptr = base.assumingMemoryBound(to: UInt8.self)
            var y = 0
            while y < height {
                let rowBase = y * bytesPerRow
                var x = 0
                while x < width {
                    let off = rowBase + x * 4
                    // 32BGRA -> Rec.709 fast luma
                    let b = Float(ptr[off])
                    let g = Float(ptr[off + 1])
                    let r = Float(ptr[off + 2])
                    sumLuma255 += 0.0722 * b + 0.7152 * g + 0.2126 * r
                    sampleCount += 1
                    x += step
                }
                y += step
            }
        }

        guard sampleCount > 0 else { return 0.0 }
        return (sumLuma255 / Float(sampleCount)) / 255.0
    }

    /// Returns true if the pixel buffer is pure black / nearly pure black (average luma < 3.0 / 255.0).
    public static func isPureBlackFrame(
        pixelBuffer: CVPixelBuffer,
        stride: Int = 32,
        threshold: Float = pureBlackLumaThreshold
    ) -> Bool {
        return estimateAverageLuma(pixelBuffer: pixelBuffer, stride: stride) < threshold
    }

    /// Computes a lightweight 64x36 grayscale luma thumbnail directly from a 32BGRA CVPixelBuffer,
    /// then uses Accelerate vDSP to return Mean Absolute Difference (0..255) against `lastThumb`.
    /// Must only be called on `videoQueue`.
    private func computeFrameDiffMAD(pixelBuffer: CVPixelBuffer) -> Float {
        CVPixelBufferLockBaseAddress(pixelBuffer, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(pixelBuffer, .readOnly) }

        guard let base = CVPixelBufferGetBaseAddress(pixelBuffer) else { return 255.0 }
        let width = CVPixelBufferGetWidth(pixelBuffer)
        let height = CVPixelBufferGetHeight(pixelBuffer)
        let bytesPerRow = CVPixelBufferGetBytesPerRow(pixelBuffer)
        guard width >= thumbW, height >= thumbH else { return 255.0 }

        let ptr = base.assumingMemoryBound(to: UInt8.self)
        let stepX = width / thumbW
        let stepY = height / thumbH
        let count = thumbW * thumbH

        var idx = 0
        for ty in 0..<thumbH {
            let rowBase = (ty * stepY) * bytesPerRow
            for tx in 0..<thumbW {
                let off = rowBase + (tx * stepX) * 4
                // BGRA -> Rec.709 fast luma approximation
                let b = Float(ptr[off])
                let g = Float(ptr[off + 1])
                let r = Float(ptr[off + 2])
                currThumb[idx] = 0.0722 * b + 0.7152 * g + 0.2126 * r
                idx += 1
            }
        }

        if lastThumb.count != count {
            lastThumb = currThumb
            return 255.0
        }

        var sumAbs: Float = 0
        vDSP_vsub(lastThumb, 1, currThumb, 1, &diffThumb, 1, vDSP_Length(count))
        vDSP_svemg(diffThumb, 1, &sumAbs, vDSP_Length(count))
        return sumAbs / Float(count)
    }

    private func commitCurrentThumb() {
        lastThumb = currThumb
    }

    private static func dirtyAreaRatio(attachments: [SCStreamFrameInfo: Any]?, fallbackWidth: Int, fallbackHeight: Int) -> Double? {
        guard let att = attachments,
              let rawRects = att[.dirtyRects] as? [Any],
              !rawRects.isEmpty else {
            return nil
        }
        var totalArea: Double = Double(max(1, fallbackWidth * fallbackHeight))
        if let contentRectVal = att[.contentRect] as? NSDictionary,
           let cRect = CGRect(dictionaryRepresentation: contentRectVal),
           cRect.width > 1, cRect.height > 1 {
            totalArea = Double(cRect.width * cRect.height)
        }

        var dirtyArea: Double = 0
        for item in rawRects {
            if let dict = item as? NSDictionary, let r = CGRect(dictionaryRepresentation: dict) {
                dirtyArea += Double(max(0, r.width) * max(0, r.height))
            }
        }
        return dirtyArea / max(1.0, totalArea)
    }
}

extension CaptureEngine: SCStreamOutput, SCStreamDelegate {
    public func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of outputType: SCStreamOutputType) {
        guard CMSampleBufferIsValid(sampleBuffer) else { return }

        switch outputType {
        case .screen:
            handleVideoSample(sampleBuffer)
        case .audio:
            handleAudioSample(sampleBuffer, isMic: false)
        case .microphone:
            handleAudioSample(sampleBuffer, isMic: true)
        @unknown default:
            break
        }
    }

    public func stream(_ stream: SCStream, didStopWithError error: Error) {
        let msg = error.localizedDescription
        let role: StreamRole? = stateLock.withLock { st in
            guard st.isRecording, !st.isStopping else { return nil }
            if st.isDualStream {
                if stream === st.videoStream {
                    return .video
                }
                if stream === st.audioStream {
                    return .audio
                }
                return nil // stale replaced stream
            } else {
                return (stream === st.videoStream) ? .combined : nil
            }
        }
        if let role = role {
            attemptAutoReconnect(role: role, initialError: msg)
        }
    }

    private func handleVideoSample(_ sampleBuffer: CMSampleBuffer) {
        let preState = stateLock.withLock {
            ($0.isRecording && !$0.isStopping && !$0.isPaused,
             $0.pausedDurationSec,
             $0.lastVideoSampleBuffer != nil,
             $0.hasValidClearVideoFrame,
             $0.lastVideoPTS,
             $0.videoWidth,
             $0.videoHeight)
        }
        guard preState.0 else { return } // Immediately drop samples while paused (zero black frames, zero CPU)

        let attachments = (CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first
        if let rawStatus = attachments?[.status] as? Int,
           let status = SCFrameStatus(rawValue: rawStatus),
           status != .complete {
            return
        }
        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }

        let rawPTS = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
        guard rawPTS.isValid, !rawPTS.isIndefinite else { return }

        let pausedSecPreview = preState.1
        let hasLastVideo = preState.2
        let hasClearVideo = preState.3
        let lastPTS = preState.4
        let width = preState.5
        let height = preState.6

        let adjustedPTSPreview = Self.adjustPresentationTime(rawPTS, pausedDurationSec: pausedSecPreview)
        let elapsedSinceLast = lastPTS.isValid ? (adjustedPTSPreview.seconds - lastPTS.seconds) : 999.0
        let forceHeartbeat = elapsedSinceLast >= 8.0

        // Ultra-fast (<0.1ms) pure-black / minimized-window defense:
        // Drop black frames (avg luma < 3.0/255.0) when a valid clear frame already exists.
        let avgLuma = Self.estimateAverageLuma(pixelBuffer: pixelBuffer, stride: 32)
        let isBlackFrame = avgLuma < Self.pureBlackLumaThreshold
        if isBlackFrame && hasLastVideo && hasClearVideo {
            // Keep 8s fragment heartbeats healthy during prolonged minimization by holding the last clear frame
            if forceHeartbeat {
                stateLock.withLockUnchecked { st in
                    guard st.isRecording, !st.isStopping, !st.isPaused,
                          let lastBuf = st.lastVideoSampleBuffer,
                          let writer = st.assetWriter,
                          let vInput = st.videoInput,
                          writer.status == .writing,
                          st.sessionStartPTS != nil,
                          st.lastVideoPTS.isValid,
                          vInput.isReadyForMoreMediaData else {
                        return
                    }
                    let adjPTS = Self.adjustPresentationTime(rawPTS, pausedDurationSec: st.pausedDurationSec)
                    guard adjPTS > st.lastVideoPTS else { return }
                    let fallbackDur = CMTime(value: 1, timescale: CMTimeScale(max(1, st.configuredFps)))
                    if let heldBuf = Self.retimeSampleBuffer(lastBuf, to: adjPTS, fallbackDuration: fallbackDur),
                       vInput.append(heldBuf) {
                        st.lastVideoPTS = adjPTS
                        st.framesWritten += 1
                    }
                }
            }
            return
        }

        // Evaluate dirtyRects + lightweight vDSP thumbnail diff before locking state
        let mad = computeFrameDiffMAD(pixelBuffer: pixelBuffer)
        if !forceHeartbeat && lastPTS.isValid {
            let dirtyRatio = Self.dirtyAreaRatio(attachments: attachments, fallbackWidth: width, fallbackHeight: height)
            if let dr = dirtyRatio {
                if dr < 0.003 && mad < 1.2 {
                    return
                }
            } else if mad < 0.8 {
                return
            }
        }

        let appended: Bool = stateLock.withLockUnchecked { st in
            guard st.isRecording, !st.isStopping, !st.isPaused,
                  let writer = st.assetWriter,
                  let vInput = st.videoInput,
                  writer.status == .writing else {
                return false
            }

            let adjustedPTS = Self.adjustPresentationTime(rawPTS, pausedDurationSec: st.pausedDurationSec)
            if st.sessionStartPTS == nil {
                st.sessionStartPTS = adjustedPTS
                writer.startSession(atSourceTime: adjustedPTS)
            }

            var effectivePTS = adjustedPTS
            var needsRetime = (st.pausedDurationSec > 0)

            // Guard against first video frame arriving with PTS slightly earlier than audio-anchored sessionStartPTS
            if let startPTS = st.sessionStartPTS, effectivePTS < startPTS {
                if startPTS.seconds - effectivePTS.seconds <= 1.0 {
                    effectivePTS = startPTS
                    needsRetime = true
                } else {
                    return false
                }
            }

            if st.lastVideoPTS.isValid && effectivePTS <= st.lastVideoPTS {
                return false
            }

            let bufferToAppend: CMSampleBuffer
            if needsRetime {
                let fallbackDur = CMTime(value: 1, timescale: CMTimeScale(max(1, st.configuredFps)))
                guard let retimed = Self.retimeSampleBuffer(sampleBuffer, to: effectivePTS, fallbackDuration: fallbackDur) else {
                    return false
                }
                bufferToAppend = retimed
            } else {
                bufferToAppend = sampleBuffer
            }

            if vInput.isReadyForMoreMediaData && vInput.append(bufferToAppend) {
                st.lastVideoPTS = effectivePTS
                st.lastVideoSampleBuffer = bufferToAppend
                if !isBlackFrame {
                    st.hasValidClearVideoFrame = true
                }
                st.framesWritten += 1
                return true
            }
            return false
        }

        if appended {
            commitCurrentThumb()
        }
    }

    private func handleAudioSample(_ sampleBuffer: CMSampleBuffer, isMic: Bool) {
        let rawPTS = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
        guard rawPTS.isValid, !rawPTS.isIndefinite else { return }

        // Zero first-second audio loss + zero-gap pause PTS shift:
        // Drop audio samples strictly while paused (zero silence garbage written).
        let (active, startSec, writer, adjustedPtsSec): (Bool, Double?, AudioTrackWriter?, Double) = stateLock.withLock { st in
            guard st.isRecording, !st.isStopping, !st.isPaused else {
                return (false, nil, nil, 0.0)
            }
            let adjustedPTS = Self.adjustPresentationTime(rawPTS, pausedDurationSec: st.pausedDurationSec)
            if st.sessionStartPTS == nil {
                st.sessionStartPTS = adjustedPTS
                st.assetWriter?.startSession(atSourceTime: adjustedPTS)
            }
            let adjSec = Self.adjustAudioPtsSeconds(rawPTS.seconds, pausedDurationSec: st.pausedDurationSec)
            return (true, st.sessionStartPTS?.seconds, isMic ? st.micAudioWriter : st.remoteAudioWriter, adjSec)
        }

        guard active, let startSec = startSec, let audioWriter = writer else { return }
        audioWriter.append(sampleBuffer: sampleBuffer, ptsSec: adjustedPtsSec, sessionStartSec: startSec)

        // Evaluate 30s continuous muted-mic detector while remote is actively speaking
        stateLock.withLock { st in
            guard st.isRecording, !st.isPaused, st.enableMic else { return }
            let nowSec = adjustedPtsSec
            if st.lastMuteCheckTime <= 0 {
                st.lastMuteCheckTime = nowSec
                return
            }
            let dt = max(0.0, min(1.0, nowSec - st.lastMuteCheckTime))
            if dt >= 0.2 {
                st.lastMuteCheckTime = nowSec
                let micLvl = st.micAudioWriter?.latestLevel ?? 0
                let remLvl = st.remoteAudioWriter?.latestLevel ?? 0
                if micLvl >= 0.02 {
                    st.mutedMicAccumSec = 0
                    st.micMutedWarning = false
                } else if remLvl > 0.06 && micLvl < 0.005 {
                    st.mutedMicAccumSec += dt
                    if st.mutedMicAccumSec >= 30.0 {
                        st.micMutedWarning = true
                    }
                }
            }
        }
    }
}
