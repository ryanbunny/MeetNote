import Foundation
import CoreAudio
import AppKit
import os

public struct TencentMeetingState: Sendable, Equatable {
    public let isRunning: Bool
    public let isInCall: Bool
    public let bundleId: String?
    public let pids: [pid_t]
}

/// Zero-polling, event-driven Tencent Meeting running & in-call detector.
/// - Subscribes to NSWorkspace launch/terminate notifications (eliminates 1s lsd XPC polling -> <0.1% idle CPU).
/// - Uses macOS 15 CoreAudio Process Object listeners (kAudioHardwarePropertyProcessObjectList +
///   kAudioProcessPropertyIsRunningInput / IsRunningOutput) to detect active Tencent Meeting call audio.
/// - Applies configurable join (default 3s) and leave (default 15s) debounce before firing callbacks.
public final class MeetingAudioDetector: @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.meetnote.audiodetector", qos: .utility)

    private struct State {
        var isRunning: Bool = false
        var isInCall: Bool = false
        var bundleId: String? = nil
        var pids: Set<pid_t> = []
        var joinDelaySec: Double = 3.0
        var leaveDelaySec: Double = 15.0
    }
    private let lock = OSAllocatedUnfairLock(initialState: State())

    private var started = false
    private var launchObserver: NSObjectProtocol?
    private var terminateObserver: NSObjectProtocol?

    private var processListListenerBlock: AudioObjectPropertyListenerBlock?
    private var watchedProcessObjects: [AudioObjectID: AudioObjectPropertyListenerBlock] = [:]

    private var rawAudioActive = false
    private var pendingJoinWork: DispatchWorkItem?
    private var pendingLeaveWork: DispatchWorkItem?

    /// Fired when `isRunning` or `isInCall` changes.
    public var onStateChanged: ((TencentMeetingState) -> Void)?
    /// Fired when Tencent Meeting audio has been continuously active for `joinDelaySec`.
    public var onCallStarted: (() -> Void)?
    /// Fired when Tencent Meeting audio has been continuously inactive for `leaveDelaySec` (or app quit).
    public var onCallEnded: (() -> Void)?

    public init() {}

    deinit {
        stop()
    }

    public func currentState() -> TencentMeetingState {
        lock.withLock { st in
            TencentMeetingState(
                isRunning: st.isRunning,
                isInCall: st.isInCall,
                bundleId: st.bundleId,
                pids: Array(st.pids)
            )
        }
    }

    public func updateDelays(joinDelaySec: Double, leaveDelaySec: Double) {
        lock.withLock { st in
            st.joinDelaySec = max(1.0, min(60.0, joinDelaySec))
            st.leaveDelaySec = max(3.0, min(300.0, leaveDelaySec))
        }
    }

    public func start() {
        queue.async { [weak self] in
            guard let self = self, !self.started else { return }
            self.started = true
            self.installWorkspaceObservers()
            self.refreshRunningAppsLocked()
            self.installCoreAudioProcessListListener()
            self.refreshCoreAudioProcessWatchers()
        }
    }

    public func stop() {
        queue.sync {
            guard self.started else { return }
            self.started = false
            self.pendingJoinWork?.cancel()
            self.pendingJoinWork = nil
            self.pendingLeaveWork?.cancel()
            self.pendingLeaveWork = nil

            let nc = NSWorkspace.shared.notificationCenter
            if let obs = self.launchObserver { nc.removeObserver(obs) }
            if let obs = self.terminateObserver { nc.removeObserver(obs) }
            self.launchObserver = nil
            self.terminateObserver = nil

            self.removeAllProcessWatchers()
            if let listBlock = self.processListListenerBlock {
                var addr = AudioObjectPropertyAddress(
                    mSelector: kAudioHardwarePropertyProcessObjectList,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                )
                AudioObjectRemovePropertyListenerBlock(
                    AudioObjectID(kAudioObjectSystemObject),
                    &addr,
                    self.queue,
                    listBlock
                )
                self.processListListenerBlock = nil
            }
        }
    }

    // MARK: - NSWorkspace App Lifecycle (Zero Polling)

    private func installWorkspaceObservers() {
        let nc = NSWorkspace.shared.notificationCenter
        launchObserver = nc.addObserver(
            forName: NSWorkspace.didLaunchApplicationNotification,
            object: nil,
            queue: nil
        ) { [weak self] note in
            guard let self = self,
                  let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                  Self.matchesTencent(bundleId: app.bundleIdentifier, name: app.localizedName) else {
                return
            }
            self.queue.async {
                self.refreshRunningAppsLocked()
                self.refreshCoreAudioProcessWatchers()
            }
        }

        terminateObserver = nc.addObserver(
            forName: NSWorkspace.didTerminateApplicationNotification,
            object: nil,
            queue: nil
        ) { [weak self] note in
            guard let self = self,
                  let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                  Self.matchesTencent(bundleId: app.bundleIdentifier, name: app.localizedName) else {
                return
            }
            self.queue.async {
                self.refreshRunningAppsLocked()
                self.refreshCoreAudioProcessWatchers()
            }
        }
    }

    private func refreshRunningAppsLocked() {
        var pids = Set<pid_t>()
        var foundBundle: String? = nil
        for app in NSWorkspace.shared.runningApplications {
            if Self.matchesTencent(bundleId: app.bundleIdentifier, name: app.localizedName) {
                pids.insert(app.processIdentifier)
                if foundBundle == nil {
                    foundBundle = app.bundleIdentifier ?? app.localizedName
                }
            }
        }
        let nowRunning = !pids.isEmpty
        let immutablePids = pids
        let immutableBundle = foundBundle

        let (stateChanged, snapshot): (Bool, TencentMeetingState) = lock.withLock { st in
            let changed = st.isRunning != nowRunning || st.bundleId != immutableBundle
            if changed || st.pids != immutablePids {
                st.isRunning = nowRunning
                st.bundleId = immutableBundle
                st.pids = immutablePids
            }
            let snap = TencentMeetingState(
                isRunning: st.isRunning,
                isInCall: st.isInCall,
                bundleId: st.bundleId,
                pids: Array(st.pids)
            )
            return (changed, snap)
        }

        if !nowRunning {
            handleAudioActivityChange(active: false, appTerminated: true)
        }
        if stateChanged {
            onStateChanged?(snapshot)
        }
    }

    // MARK: - CoreAudio Process Audio Object Listeners

    private func installCoreAudioProcessListListener() {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyProcessObjectList,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.refreshCoreAudioProcessWatchers()
        }
        let status = AudioObjectAddPropertyListenerBlock(
            AudioObjectID(kAudioObjectSystemObject),
            &addr,
            queue,
            block
        )
        if status == noErr {
            processListListenerBlock = block
        }
    }

    private func refreshCoreAudioProcessWatchers() {
        let allProcs = Self.fetchAllAudioProcessObjects()
        let knownPids = lock.withLock { $0.pids }

        var matchingObjects = Set<AudioObjectID>()
        var anyActive = false
        var discoveredBundle: String? = nil

        for objId in allProcs {
            let pid = Self.readProcessPID(objId)
            let bid = Self.readProcessBundleID(objId)
            let isTencent = knownPids.contains(pid) || Self.matchesTencent(bundleId: bid, name: nil)
            if isTencent {
                matchingObjects.insert(objId)
                if discoveredBundle == nil, let bid = bid, !bid.isEmpty {
                    discoveredBundle = bid
                }
                if Self.isProcessAudioRunning(objId) {
                    anyActive = true
                }
            }
        }

        // Remove stale watchers
        for existingObj in Array(watchedProcessObjects.keys) where !matchingObjects.contains(existingObj) {
            if let block = watchedProcessObjects.removeValue(forKey: existingObj) {
                removePerProcessListener(objId: existingObj, block: block)
            }
        }

        // Attach watchers to newly discovered Tencent audio process objects
        for objId in matchingObjects where watchedProcessObjects[objId] == nil {
            let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                self?.evaluateWatchedProcessesAudio()
            }
            addPerProcessListener(objId: objId, block: block)
            watchedProcessObjects[objId] = block
        }

        // If CoreAudio sees a Tencent process even before NSWorkspace notified, sync running state
        if !matchingObjects.isEmpty {
            let bundleCopy = discoveredBundle
            let changed: TencentMeetingState? = lock.withLock { st in
                if !st.isRunning {
                    st.isRunning = true
                    if st.bundleId == nil { st.bundleId = bundleCopy }
                    return TencentMeetingState(isRunning: true, isInCall: st.isInCall, bundleId: st.bundleId, pids: Array(st.pids))
                }
                return nil
            }
            if let snap = changed {
                onStateChanged?(snap)
            }
        }

        handleAudioActivityChange(active: anyActive, appTerminated: false)
    }

    private func evaluateWatchedProcessesAudio() {
        var anyActive = false
        for objId in watchedProcessObjects.keys {
            if Self.isProcessAudioRunning(objId) {
                anyActive = true
                break
            }
        }
        handleAudioActivityChange(active: anyActive, appTerminated: false)
    }

    private func handleAudioActivityChange(active: Bool, appTerminated: Bool) {
        if active == rawAudioActive && !appTerminated {
            return
        }
        rawAudioActive = active

        if active {
            // Audio became active -> cancel any pending leave timer and arm join timer
            pendingLeaveWork?.cancel()
            pendingLeaveWork = nil

            let (alreadyInCall, joinDelay) = lock.withLock { ($0.isInCall, $0.joinDelaySec) }
            if !alreadyInCall && pendingJoinWork == nil {
                let work = DispatchWorkItem { [weak self] in
                    guard let self = self else { return }
                    self.pendingJoinWork = nil
                    guard self.rawAudioActive else { return }
                    let snap: TencentMeetingState = self.lock.withLock { st in
                        st.isInCall = true
                        return TencentMeetingState(isRunning: st.isRunning, isInCall: true, bundleId: st.bundleId, pids: Array(st.pids))
                    }
                    self.onStateChanged?(snap)
                    self.onCallStarted?()
                }
                pendingJoinWork = work
                queue.asyncAfter(deadline: .now() + joinDelay, execute: work)
            }
        } else {
            // Audio stopped -> cancel pending join timer and arm leave timer
            pendingJoinWork?.cancel()
            pendingJoinWork = nil

            let (currentlyInCall, leaveDelay) = lock.withLock { ($0.isInCall, $0.leaveDelaySec) }
            if currentlyInCall {
                pendingLeaveWork?.cancel()
                let delay = appTerminated ? 1.5 : leaveDelay
                let work = DispatchWorkItem { [weak self] in
                    guard let self = self else { return }
                    self.pendingLeaveWork = nil
                    guard !self.rawAudioActive else { return }
                    let snap: TencentMeetingState = self.lock.withLock { st in
                        st.isInCall = false
                        return TencentMeetingState(isRunning: st.isRunning, isInCall: false, bundleId: st.bundleId, pids: Array(st.pids))
                    }
                    self.onStateChanged?(snap)
                    self.onCallEnded?()
                }
                pendingLeaveWork = work
                queue.asyncAfter(deadline: .now() + delay, execute: work)
            }
        }
    }

    // MARK: - CoreAudio Low-Level Property Helpers

    private func addPerProcessListener(objId: AudioObjectID, block: @escaping AudioObjectPropertyListenerBlock) {
        for selector in [kAudioProcessPropertyIsRunning, kAudioProcessPropertyIsRunningInput, kAudioProcessPropertyIsRunningOutput] {
            var addr = AudioObjectPropertyAddress(
                mSelector: selector,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectAddPropertyListenerBlock(objId, &addr, queue, block)
        }
    }

    private func removePerProcessListener(objId: AudioObjectID, block: @escaping AudioObjectPropertyListenerBlock) {
        for selector in [kAudioProcessPropertyIsRunning, kAudioProcessPropertyIsRunningInput, kAudioProcessPropertyIsRunningOutput] {
            var addr = AudioObjectPropertyAddress(
                mSelector: selector,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(objId, &addr, queue, block)
        }
    }

    private func removeAllProcessWatchers() {
        for (objId, block) in watchedProcessObjects {
            removePerProcessListener(objId: objId, block: block)
        }
        watchedProcessObjects.removeAll()
    }

    private static func fetchAllAudioProcessObjects() -> [AudioObjectID] {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyProcessObjectList,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var dataSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &dataSize) == noErr,
              dataSize > 0 else {
            return []
        }
        let count = Int(dataSize) / MemoryLayout<AudioObjectID>.size
        var ids = [AudioObjectID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &dataSize, &ids) == noErr else {
            return []
        }
        return ids
    }

    private static func readProcessPID(_ objId: AudioObjectID) -> pid_t {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioProcessPropertyPID,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var pid: pid_t = 0
        var sz = UInt32(MemoryLayout<pid_t>.size)
        guard AudioObjectGetPropertyData(objId, &addr, 0, nil, &sz, &pid) == noErr else { return 0 }
        return pid
    }

    private static func readProcessBundleID(_ objId: AudioObjectID) -> String? {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioProcessPropertyBundleID,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var cfStr: Unmanaged<CFString>?
        var sz = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        let st = withUnsafeMutablePointer(to: &cfStr) { ptr in
            AudioObjectGetPropertyData(objId, &addr, 0, nil, &sz, ptr)
        }
        guard st == noErr, let unm = cfStr else { return nil }
        return unm.takeRetainedValue() as String
    }

    private static func isProcessAudioRunning(_ objId: AudioObjectID) -> Bool {
        for selector in [kAudioProcessPropertyIsRunningInput, kAudioProcessPropertyIsRunningOutput, kAudioProcessPropertyIsRunning] {
            var addr = AudioObjectPropertyAddress(
                mSelector: selector,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            var val: UInt32 = 0
            var sz = UInt32(MemoryLayout<UInt32>.size)
            if AudioObjectGetPropertyData(objId, &addr, 0, nil, &sz, &val) == noErr && val != 0 {
                return true
            }
        }
        return false
    }

    public static func matchesTencent(bundleId: String?, name: String?) -> Bool {
        if let bid = bundleId?.lowercased(), !bid.isEmpty {
            if WindowFinder.tencentBundleIds.contains(bid) || bid.contains("tencent.meeting") || bid.contains("wemeet") || bid.contains("tencent.voov") {
                return true
            }
        }
        if let n = name?.lowercased(), !n.isEmpty {
            if n.contains("tencentmeeting") || n.contains("腾讯会议") || n.contains("voov") || n.contains("wemeet") {
                return true
            }
        }
        return false
    }
}
