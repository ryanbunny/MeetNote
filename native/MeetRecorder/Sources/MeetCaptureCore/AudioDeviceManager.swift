import Foundation
import CoreAudio
import AudioToolbox
import AVFoundation
import Accelerate
import os

public struct AudioInputDeviceInfo: Codable, Sendable, Equatable, Identifiable {
    public let uid: String
    public let name: String
    public let isDefault: Bool

    public var id: String { uid }

    public init(uid: String, name: String, isDefault: Bool) {
        self.uid = uid
        self.name = name
        self.isDefault = isDefault
    }
}

public struct MicTestSnapshot: Codable, Sendable, Equatable {
    public let active: Bool
    public let level: Float
    public let peak: Float
    public let deviceName: String

    public init(active: Bool = false, level: Float = 0, peak: Float = 0, deviceName: String = "") {
        self.active = active
        self.level = level
        self.peak = peak
        self.deviceName = deviceName
    }
}

public enum MicTestError: LocalizedError {
    case permissionDenied(String)
    case deviceNotFound(String)
    case engineFailed(String)

    public var errorDescription: String? {
        switch self {
        case .permissionDenied(let msg): return msg
        case .deviceNotFound(let msg): return msg
        case .engineFailed(let msg): return msg
        }
    }
}

/// CoreAudio input device enumeration and lookup utilities (zero background polling).
public enum AudioDeviceManager {
    /// Returns the AudioDeviceID of the current macOS default audio input device.
    public static func defaultInputDeviceID() -> AudioDeviceID? {
        var devAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var deviceId = AudioDeviceID(kAudioObjectUnknown)
        var devSize = UInt32(MemoryLayout<AudioDeviceID>.size)
        guard AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &devAddr,
            0,
            nil,
            &devSize,
            &deviceId
        ) == noErr, deviceId != kAudioObjectUnknown else {
            return nil
        }
        return deviceId
    }

    public static func defaultInputDeviceUID() -> String? {
        guard let devId = defaultInputDeviceID() else { return nil }
        return deviceUID(forID: devId)
    }

    public static func defaultInputDeviceName() -> String? {
        guard let devId = defaultInputDeviceID() else { return nil }
        return deviceName(forID: devId)
    }

    public static func deviceUID(forID deviceId: AudioDeviceID) -> String? {
        readStringProperty(kAudioDevicePropertyDeviceUID, on: deviceId)
    }

    public static func deviceName(forID deviceId: AudioDeviceID) -> String? {
        readStringProperty(kAudioObjectPropertyName, on: deviceId)
    }

    public static func deviceID(forUID uid: String) -> AudioDeviceID? {
        let trimmed = uid.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        for devId in allAudioDeviceIDs() {
            guard isDeviceAlive(devId), !isDeviceHidden(devId), inputChannelCount(for: devId) > 0 else { continue }
            if deviceUID(forID: devId) == trimmed {
                return devId
            }
        }
        return nil
    }

    public static func deviceName(forUID uid: String) -> String? {
        guard let devId = deviceID(forUID: uid) else { return nil }
        return deviceName(forID: devId)
    }

    /// Returns total input channel count for a CoreAudio device.
    public static func inputChannelCount(for deviceId: AudioDeviceID) -> Int {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var dataSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(deviceId, &addr, 0, nil, &dataSize) == noErr,
              dataSize >= UInt32(MemoryLayout<AudioBufferList>.size) else {
            return 0
        }
        let rawMem = UnsafeMutableRawPointer.allocate(
            byteCount: Int(dataSize),
            alignment: MemoryLayout<AudioBufferList>.alignment
        )
        defer { rawMem.deallocate() }

        guard AudioObjectGetPropertyData(deviceId, &addr, 0, nil, &dataSize, rawMem) == noErr else {
            return 0
        }
        let ablPtr = rawMem.bindMemory(to: AudioBufferList.self, capacity: 1)
        let buffers = UnsafeMutableAudioBufferListPointer(ablPtr)
        var channels = 0
        for buf in buffers {
            channels += Int(buf.mNumberChannels)
        }
        return channels
    }

    /// Enumerates all alive CoreAudio audio input devices (input channels > 0).
    /// Sorted with default device first, then alphabetically by name.
    public static func listInputDevices() -> [AudioInputDeviceInfo] {
        let defaultId = defaultInputDeviceID()
        let deviceIds = allAudioDeviceIDs()

        var seenUIDs = Set<String>()
        var result: [AudioInputDeviceInfo] = []
        result.reserveCapacity(deviceIds.count)

        for devId in deviceIds {
            guard isDeviceAlive(devId), !isDeviceHidden(devId), inputChannelCount(for: devId) > 0 else { continue }
            guard let uid = deviceUID(forID: devId), !uid.isEmpty else { continue }
            // Exclude ephemeral macOS private aggregate devices created internally by AVAudioEngine / AUHAL
            if uid.hasPrefix("CADefaultDeviceAggregate") { continue }
            guard !seenUIDs.contains(uid) else { continue }
            seenUIDs.insert(uid)

            let name = deviceName(forID: devId) ?? uid
            let isDefault = (defaultId != nil && devId == defaultId)
            result.append(AudioInputDeviceInfo(uid: uid, name: name, isDefault: isDefault))
        }

        result.sort { lhs, rhs in
            if lhs.isDefault != rhs.isDefault {
                return lhs.isDefault
            }
            let cmp = lhs.name.localizedCaseInsensitiveCompare(rhs.name)
            if cmp != .orderedSame {
                return cmp == .orderedAscending
            }
            return lhs.uid < rhs.uid
        }
        return result
    }

    // MARK: - Low-Level CoreAudio Queries

    private static func allAudioDeviceIDs() -> [AudioDeviceID] {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var dataSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(
            AudioObjectID(kAudioObjectSystemObject),
            &addr,
            0,
            nil,
            &dataSize
        ) == noErr, dataSize > 0 else {
            return []
        }
        let count = Int(dataSize) / MemoryLayout<AudioDeviceID>.size
        var ids = [AudioDeviceID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &addr,
            0,
            nil,
            &dataSize,
            &ids
        ) == noErr else {
            return []
        }
        return ids
    }

    private static func isDeviceAlive(_ deviceId: AudioDeviceID) -> Bool {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceIsAlive,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var alive: UInt32 = 1
        var size = UInt32(MemoryLayout<UInt32>.size)
        let status = AudioObjectGetPropertyData(deviceId, &addr, 0, nil, &size, &alive)
        if status != noErr {
            return true
        }
        return alive != 0
    }

    private static func isDeviceHidden(_ deviceId: AudioDeviceID) -> Bool {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyIsHidden,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var hidden: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        let status = AudioObjectGetPropertyData(deviceId, &addr, 0, nil, &size, &hidden)
        if status != noErr {
            return false
        }
        return hidden != 0
    }

    private static func readStringProperty(
        _ selector: AudioObjectPropertySelector,
        on objectId: AudioObjectID
    ) -> String? {
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var cfStr: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        let status = withUnsafeMutablePointer(to: &cfStr) { ptr in
            AudioObjectGetPropertyData(objectId, &addr, 0, nil, &size, ptr)
        }
        guard status == noErr, let unm = cfStr else { return nil }
        let trimmed = (unm.takeRetainedValue() as String).trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }
}

/// On-demand pre-meeting microphone level tester backed by AVAudioEngine + Accelerate vDSP.
/// Strictly 0% idle CPU: AVAudioEngine is only allocated while testing and completely torn down
/// on stop, recording start, popover close, or automatic timeout (default 15s).
public final class MicTester: @unchecked Sendable {
    private let controlQueue = DispatchQueue(label: "com.meetnote.mictester", qos: .userInitiated)

    private struct State {
        var active: Bool = false
        var level: Float = 0.0
        var peak: Float = 0.0
        var deviceName: String = ""
        var deviceUid: String? = nil
    }
    private let stateLock = OSAllocatedUnfairLock(initialState: State())

    private var audioEngine: AVAudioEngine?
    private var timeoutWorkItem: DispatchWorkItem?

    /// Fired when mic test starts or stops (including automatic timeout).
    public var onStateChanged: ((MicTestSnapshot) -> Void)?

    public init() {}

    deinit {
        stop()
    }

    public var isActive: Bool {
        stateLock.withLock { $0.active }
    }

    public func snapshot() -> MicTestSnapshot {
        stateLock.withLock { st in
            MicTestSnapshot(
                active: st.active,
                level: st.active ? st.level : 0.0,
                peak: st.peak,
                deviceName: st.deviceName
            )
        }
    }

    /// Starts live input RMS metering for the specified device UID (or current system default if nil/empty).
    /// Automatically stops after `durationSec` seconds (default 15s).
    @discardableResult
    public func start(deviceUid: String? = nil, durationSec: Double = 15.0) async throws -> String {
        let authStatus = AVCaptureDevice.authorizationStatus(for: .audio)
        if authStatus == .notDetermined {
            let granted = await Permissions.requestMicrophone()
            if !granted {
                throw MicTestError.permissionDenied("缺少麦克风权限，请在系统设置中允许访问麦克风")
            }
        } else if authStatus != .authorized {
            throw MicTestError.permissionDenied("缺少麦克风权限，请在「系统设置 → 隐私与安全性 → 麦克风」中允许本应用")
        }

        let clampedDuration = max(0.3, min(60.0, durationSec))
        let trimmedUid = deviceUid?.trimmingCharacters(in: .whitespacesAndNewlines)
        let requestedUid = (trimmedUid?.isEmpty == false) ? trimmedUid : nil

        let (resolvedName, startSnap): (String, MicTestSnapshot) = try controlQueue.sync {
            _ = teardownEngineLocked()

            let defaultId = AudioDeviceManager.defaultInputDeviceID()
            let targetDeviceId: AudioDeviceID
            if let uid = requestedUid {
                if let matchedId = AudioDeviceManager.deviceID(forUID: uid) {
                    targetDeviceId = matchedId
                } else if let fallback = defaultId {
                    targetDeviceId = fallback
                } else {
                    throw MicTestError.deviceNotFound("未找到指定麦克风设备，请刷新设备列表后重试")
                }
            } else {
                guard let defId = defaultId else {
                    throw MicTestError.deviceNotFound("未检测到可用的麦克风输入设备")
                }
                targetDeviceId = defId
            }

            let resolvedName = AudioDeviceManager.deviceName(forID: targetDeviceId) ?? "系统默认麦克风"

            let engine = AVAudioEngine()
            let inputNode = engine.inputNode

            if requestedUid != nil,
               defaultId == nil || targetDeviceId != defaultId {
                do {
                    try inputNode.auAudioUnit.setDeviceID(targetDeviceId)
                } catch {
                    NSLog("MeetNote: MicTester failed to bind device \(resolvedName) via AUAudioUnit.setDeviceID: \(error.localizedDescription)")
                }
            }

            let hwFormat = inputNode.inputFormat(forBus: 0)
            guard hwFormat.channelCount > 0, hwFormat.sampleRate > 0 else {
                throw MicTestError.engineFailed("当前麦克风设备暂不可用（采样率或声道无效）")
            }

            // Pass the device's true hardware input format so non-default mics (different sample rate / channels) never hit -10868
            inputNode.installTap(onBus: 0, bufferSize: 1024, format: hwFormat) { [weak self] buffer, _ in
                self?.processTapBuffer(buffer)
            }

            engine.prepare()
            do {
                try engine.start()
            } catch {
                inputNode.removeTap(onBus: 0)
                engine.stop()
                engine.reset()
                throw MicTestError.engineFailed("启动试音引擎失败：\(error.localizedDescription)")
            }

            self.audioEngine = engine

            let snap = stateLock.withLock { st -> MicTestSnapshot in
                st.active = true
                st.level = 0.0
                st.peak = 0.0
                st.deviceName = resolvedName
                st.deviceUid = requestedUid
                return MicTestSnapshot(active: true, level: 0.0, peak: 0.0, deviceName: resolvedName)
            }

            let work = DispatchWorkItem { [weak self] in
                guard let self = self else { return }
                let (wasActive, finalSnap) = self.teardownEngineLocked()
                if wasActive {
                    DispatchQueue.global(qos: .utility).async {
                        self.onStateChanged?(finalSnap)
                    }
                }
            }
            self.timeoutWorkItem = work
            controlQueue.asyncAfter(deadline: .now() + clampedDuration, execute: work)

            return (resolvedName, snap)
        }

        onStateChanged?(startSnap)
        return resolvedName
    }

    /// Immediately stops metering and completely releases AVAudioEngine (0% idle CPU).
    public func stop() {
        let (wasActive, finalSnap) = controlQueue.sync {
            teardownEngineLocked()
        }
        if wasActive {
            onStateChanged?(finalSnap)
        }
    }

    /// Must be called exclusively on `controlQueue`.
    @discardableResult
    private func teardownEngineLocked() -> (Bool, MicTestSnapshot) {
        timeoutWorkItem?.cancel()
        timeoutWorkItem = nil

        if let engine = audioEngine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
            engine.reset()
            audioEngine = nil
        }

        return stateLock.withLock { st in
            let wasActive = st.active
            st.active = false
            st.level = 0.0
            let snap = MicTestSnapshot(
                active: false,
                level: 0.0,
                peak: st.peak,
                deviceName: st.deviceName
            )
            return (wasActive, snap)
        }
    }

    private func processTapBuffer(_ buffer: AVAudioPCMBuffer) {
        let frameLength = Int(buffer.frameLength)
        guard frameLength > 0 else { return }

        var bestRms: Float = 0.0
        if let floatChannels = buffer.floatChannelData {
            let chCount = max(1, min(Int(buffer.format.channelCount), 2))
            for ch in 0..<chCount {
                var chRms: Float = 0.0
                vDSP_rmsqv(floatChannels[ch], 1, &chRms, vDSP_Length(frameLength))
                if chRms > bestRms {
                    bestRms = chRms
                }
            }
        } else if let int16Channels = buffer.int16ChannelData {
            let ptr = int16Channels[0]
            var sumSq: Double = 0
            for i in 0..<frameLength {
                let s = Double(ptr[i]) / 32768.0
                sumSq += s * s
            }
            bestRms = Float(sqrt(sumSq / Double(frameLength)))
        }

        let displayLevel = min(1.0, max(0.0, bestRms * 3.5))
        stateLock.withLock { st in
            guard st.active else { return }
            st.level = displayLevel
            if displayLevel > st.peak {
                st.peak = displayLevel
            }
        }
    }
}
