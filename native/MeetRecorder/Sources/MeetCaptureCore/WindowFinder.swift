import Foundation
import ScreenCaptureKit
import CoreGraphics
import AppKit

public struct DisplayInfo: Codable, Sendable {
    public let displayId: UInt32
    public let width: Int
    public let height: Int
    public let isMain: Bool
}

public struct WindowInfo: Codable, Sendable {
    public let windowId: UInt32
    public let title: String
    public let appName: String
    public let bundleId: String
    public let width: Int
    public let height: Int
    public let isOnScreen: Bool
    public let isTencentMeeting: Bool
    public let isMeetingRoom: Bool
    public let isScreenShare: Bool

    public init(
        windowId: UInt32,
        title: String,
        appName: String,
        bundleId: String,
        width: Int,
        height: Int,
        isOnScreen: Bool,
        isTencentMeeting: Bool,
        isMeetingRoom: Bool = false,
        isScreenShare: Bool = false
    ) {
        self.windowId = windowId
        self.title = title
        self.appName = appName
        self.bundleId = bundleId
        self.width = width
        self.height = height
        self.isOnScreen = isOnScreen
        self.isTencentMeeting = isTencentMeeting
        self.isMeetingRoom = isMeetingRoom
        self.isScreenShare = isScreenShare
    }
}

/// Pure value-type descriptor of a candidate window used by both ScreenCaptureKit,
/// CGWindowList inspection, and deterministic unit tests.
public struct MeetingWindowCandidate: Sendable, Equatable {
    public let windowId: UInt32
    public let ownerPid: pid_t
    public let windowLayer: Int
    public let x: Double
    public let y: Double
    public let width: Double
    public let height: Double
    public let title: String
    public let appName: String
    public let isOnScreen: Bool

    public var frame: CGRect {
        CGRect(x: x, y: y, width: max(0, width), height: max(0, height))
    }

    public var area: Double {
        max(0, width) * max(0, height)
    }

    public init(
        windowId: UInt32,
        ownerPid: pid_t,
        windowLayer: Int,
        x: Double = 0,
        y: Double = 0,
        width: Double,
        height: Double,
        title: String,
        appName: String = "",
        isOnScreen: Bool = true
    ) {
        self.windowId = windowId
        self.ownerPid = ownerPid
        self.windowLayer = windowLayer
        self.x = x
        self.y = y
        self.width = width
        self.height = height
        self.title = title
        self.appName = appName
        self.isOnScreen = isOnScreen
    }
}

/// Pure value-type descriptor of a display used by self-screen-share detection and unit tests.
public struct DisplayCandidate: Sendable, Equatable {
    public let displayId: UInt32
    public let frame: CGRect
    public let isMain: Bool

    public var area: Double {
        Double(max(0, frame.width) * max(0, frame.height))
    }

    public init(displayId: UInt32, frame: CGRect, isMain: Bool = false) {
        self.displayId = displayId
        self.frame = frame
        self.isMain = isMain
    }
}

/// Resolved video target from automatic Tencent Meeting & local self-screen-share tracking.
public enum SelfScreenShareTarget: Sendable, Equatable {
    case meetingWindow(UInt32)
    case sharedAppWindow(UInt32, String)
    case sharedDisplay(UInt32)
}

public struct EnvironmentSnapshot: Codable, Sendable {
    public let permissions: PermissionStatus
    public let tencentMeetingRunning: Bool
    public let tencentMeetingInCall: Bool
    public let tencentMeetingBundleId: String?
    public let tencentMeetingWindowCount: Int
    public let tencentMeetingActiveWindow: String?
    public let displays: [DisplayInfo]
    public let tencentWindows: [WindowInfo]
    public let audioInputs: [AudioInputDeviceInfo]
    public let shareableWindows: [WindowInfo]
    public let error: String?
}

public enum WindowFinder {
    public static let tencentBundleIds: Set<String> = [
        "com.tencent.meeting",
        "com.tencent.wemeet",
        "com.tencent.voov"
    ]

    public static func isTencentApp(_ app: SCRunningApplication?) -> Bool {
        guard let app = app else { return false }
        return MeetingAudioDetector.matchesTencent(bundleId: app.bundleIdentifier, name: app.applicationName)
    }

    /// Returns ALL running Tencent Meeting processes (main app + renderer/screen-share helpers).
    public static func findTencentApps(in content: SCShareableContent) -> [SCRunningApplication] {
        return content.applications.filter { isTencentApp($0) }
    }

    public static func findTencentApp(in content: SCShareableContent) -> SCRunningApplication? {
        return findTencentApps(in: content).first
    }

    // MARK: - Smart Meeting Room Window Filtering & Scoring

    public static func isScreenShareTitle(_ rawTitle: String) -> Bool {
        let lower = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return false }
        return lower.contains("共享")
            || lower.contains("正在查看")
            || lower.contains("screen share")
            || lower.contains("sharing")
    }

    /// Matches titles that specifically belong to a local self-screen-share floating toolbar or green border overlay.
    /// Excludes remote-viewer titles ("正在查看...") and active-speaker pills ("正在讲话: ...").
    public static func isSelfShareOverlayTitle(_ rawTitle: String) -> Bool {
        let lower = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return false }
        if lower.contains("正在查看")
            || lower.contains("viewing")
            || lower.contains("正在讲话")
            || lower.contains("发言")
            || lower.contains("speaking") {
            return false
        }
        let keywords = [
            "正在共享",
            "停止共享",
            "结束共享",
            "暂停共享",
            "共享屏幕",
            "屏幕共享",
            "共享控制",
            "新共享",
            "screen sharing",
            "sharing screen",
            "you are sharing",
            "stop share",
            "stop sharing",
            "pause share"
        ]
        return keywords.contains { lower.contains($0) }
    }

    public static func rectIoU(_ a: CGRect, _ b: CGRect) -> Double {
        guard a.width > 0, a.height > 0, b.width > 0, b.height > 0 else { return 0 }
        let inter = a.intersection(b)
        guard !inter.isNull, inter.width > 0, inter.height > 0 else { return 0 }
        let interArea = Double(inter.width * inter.height)
        let unionArea = Double(a.width * a.height) + Double(b.width * b.height) - interArea
        guard unionArea > 0 else { return 0 }
        return interArea / unionArea
    }

    public static func isExplicitLoginTitle(_ rawTitle: String) -> Bool {
        let lower = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return false }
        let loginKeywords = ["登录", "登入", "账号", "login", "log in", "sign in", "扫码"]
        return loginKeywords.contains { lower.contains($0) }
    }

    /// Auxiliary / non-room panels inside Tencent Meeting (history list, schedule, settings, login, etc.).
    /// Never treated as a meeting topic and always excluded when a real room candidate exists.
    public static func isNonRoomAuxiliaryTitle(_ rawTitle: String) -> Bool {
        let lower = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return false }
        if isScreenShareTitle(lower) { return false }
        if isExplicitLoginTitle(lower) { return true }
        let auxExact: Set<String> = [
            "全部会议",
            "历史会议",
            "预定会议",
            "预约会议",
            "加入会议",
            "快速会议",
            "特邀会议",
            "周期性会议",
            "通讯录",
            "联系人",
            "回顾",
            "录制",
            "云录制",
            "录音笔",
            "会议纪要",
            "妙记",
            "设置",
            "偏好设置",
            "个人中心",
            "消息",
            "通知",
            "关于",
            "检查更新",
            "帮助",
            "反馈",
            "主窗口",
            "主页",
            "首页",
            "大厅",
            "腾讯会议窗口",
            "main",
            "home",
            "lobby",
            "settings",
            "preferences",
            "all meetings",
            "history",
            "schedule",
            "join meeting",
            "contacts",
            "recordings",
            "about"
        ]
        return auxExact.contains(lower)
    }

    /// Exact Chinese main launcher / home lobby window title ("腾讯会议").
    public static func isChineseHomeLobbyTitle(_ rawTitle: String) -> Bool {
        let lower = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return lower == "腾讯会议"
    }

    /// Default in-call room window title on Chinese Tencent Meeting macOS/Windows clients
    /// (the persistent home launcher is titled "腾讯会议", while the spawned call room is "TencentMeeting").
    public static func isDedicatedRoomDefaultTitle(_ rawTitle: String) -> Bool {
        let lower = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return lower == "tencentmeeting" || lower == "tencent meeting" || lower == "wemeet" || lower == "voov meeting"
    }

    /// Returns true when this candidate is the dedicated English-titled room window ("TencentMeeting")
    /// inside a Chinese Tencent Meeting client (appName == "腾讯会议" or alongside a "腾讯会议" lobby window).
    public static func isDedicatedChineseRoomWindow(
        _ candidate: MeetingWindowCandidate,
        in pool: [MeetingWindowCandidate] = []
    ) -> Bool {
        guard isDedicatedRoomDefaultTitle(candidate.title) else { return false }
        let appLower = candidate.appName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if appLower == "腾讯会议" {
            return true
        }
        return pool.contains { $0.windowId != candidate.windowId && isChineseHomeLobbyTitle($0.title) }
    }

    public static func isGenericLobbyTitle(_ rawTitle: String) -> Bool {
        let lower = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if lower.isEmpty { return true }
        let genericExact: Set<String> = [
            "腾讯会议",
            "tencentmeeting",
            "tencent meeting",
            "wemeet",
            "voov",
            "voov meeting"
        ]
        return genericExact.contains(lower) || isNonRoomAuxiliaryTitle(lower)
    }

    public static func containsNineDigitMeetingId(_ rawTitle: String) -> Bool {
        let compact = rawTitle.filter { !$0.isWhitespace && $0 != "-" && $0 != "_" }
        var consecutiveDigits = 0
        for ch in compact {
            if ch.isASCII && ch.isNumber {
                consecutiveDigits += 1
                if consecutiveDigits >= 9 {
                    return true
                }
            } else {
                consecutiveDigits = 0
            }
        }
        return false
    }

    public static func hasMeetingTopicOrId(_ rawTitle: String) -> Bool {
        let trimmed = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.count >= 2 else { return false }
        if containsNineDigitMeetingId(trimmed) {
            return true
        }
        if isNonRoomAuxiliaryTitle(trimmed) {
            return false
        }
        return !isGenericLobbyTitle(trimmed)
    }

    public static func scoreMeetingRoomCandidate(
        _ candidate: MeetingWindowCandidate,
        in pool: [MeetingWindowCandidate] = []
    ) -> Double {
        var score = max(1.0, candidate.area)
        // Landscape meeting room preference over portrait panels
        if candidate.width >= candidate.height {
            score *= 1.25
            let aspect = candidate.width / max(1.0, candidate.height)
            // Classic 16:9 / widescreen room aspect bonus (e.g. 1280x720 = 1.778)
            if aspect >= 1.55 && aspect <= 1.92 {
                score *= 1.15
            }
        } else {
            score *= 0.5
        }

        if isScreenShareTitle(candidate.title) {
            score *= 6.0
        } else if hasMeetingTopicOrId(candidate.title) {
            score *= 3.0
        } else if isDedicatedChineseRoomWindow(candidate, in: pool) {
            // Chinese Tencent Meeting room window ("TencentMeeting") decisively beats home lobby ("腾讯会议")
            // even if the user stretched the home lobby window larger than 1280x720.
            score *= 3.2
        } else if isChineseHomeLobbyTitle(candidate.title) {
            let hasOtherLandscapeRoom = pool.contains { other in
                other.windowId != candidate.windowId
                    && other.width >= other.height
                    && !isNonRoomAuxiliaryTitle(other.title)
                    && !other.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            }
            if hasOtherLandscapeRoom {
                score *= 0.18
            }
        } else if isNonRoomAuxiliaryTitle(candidate.title) {
            score *= 0.10
        }

        if candidate.isOnScreen {
            score *= 1.12
        }

        // Tie-breaker when two comparable generic windows exist: newer windowID (spawned on join) wins
        if !pool.isEmpty && !isScreenShareTitle(candidate.title) && !hasMeetingTopicOrId(candidate.title) {
            let maxOtherComparableId = pool
                .filter { other in
                    other.windowId != candidate.windowId
                        && other.width >= other.height
                        && !isNonRoomAuxiliaryTitle(other.title)
                        && !isChineseHomeLobbyTitle(other.title)
                        && other.area <= candidate.area * 1.65
                        && candidate.area <= other.area * 1.65
                }
                .map(\.windowId)
                .max()
            if let otherMax = maxOtherComparableId, candidate.windowId > otherMax {
                score *= 1.35
            }
        }
        return score
    }

    /// Pure selection algorithm shared by ScreenCaptureKit, CGWindowList, and unit tests.
    /// Hard rules: matching PID, windowLayer == 0, width >= 420 && height >= 280, not in `excludingWindowIds`.
    /// When >= 2 normal-layer windows exist, excludes auxiliary/portrait/home-lobby windows without
    /// ever blacklisting a legitimate 16:9 "TencentMeeting" room window merely for smaller area.
    public static func selectBestMeetingRoomCandidate(
        from candidates: [MeetingWindowCandidate],
        matchingPids pidSet: Set<pid_t>,
        excludingWindowIds: Set<UInt32> = []
    ) -> MeetingWindowCandidate? {
        guard !pidSet.isEmpty else { return nil }
        let eligible = candidates.filter { c in
            pidSet.contains(c.ownerPid)
                && c.windowLayer == 0
                && c.width >= 420
                && c.height >= 280
                && !excludingWindowIds.contains(c.windowId)
        }
        guard !eligible.isEmpty else { return nil }

        let pool: [MeetingWindowCandidate]
        if eligible.count >= 2 {
            let maxArea = eligible.map(\.area).max() ?? 0
            let hasOtherLandscapeRoom = eligible.contains { c in
                !isChineseHomeLobbyTitle(c.title)
                    && !isNonRoomAuxiliaryTitle(c.title)
                    && c.width >= c.height
                    && (isScreenShareTitle(c.title)
                        || hasMeetingTopicOrId(c.title)
                        || isDedicatedRoomDefaultTitle(c.title)
                        || (c.width >= 640 && c.height >= 360))
            }
            let nonLobby = eligible.filter { c in
                if isScreenShareTitle(c.title) {
                    return true
                }
                if isNonRoomAuxiliaryTitle(c.title) {
                    return false
                }
                // Portrait windows (e.g. account login / all-meetings list / home lobby panel)
                if c.width < c.height {
                    return false
                }
                // Chinese Tencent Meeting home launcher ("腾讯会议") when a real room window exists
                if isChineseHomeLobbyTitle(c.title) && hasOtherLandscapeRoom {
                    return false
                }
                // Tiny empty-title square helper window (e.g. 500x500) alongside a real room window
                let trimmedTitle = c.title.trimmingCharacters(in: .whitespacesAndNewlines)
                if trimmedTitle.isEmpty && c.width < 720 && c.area < maxArea * 0.45 {
                    return false
                }
                return true
            }
            pool = nonLobby.isEmpty ? eligible : nonLobby
        } else {
            pool = eligible
        }

        return pool.max { lhs, rhs in
            let ls = scoreMeetingRoomCandidate(lhs, in: pool)
            let rs = scoreMeetingRoomCandidate(rhs, in: pool)
            if ls != rs { return ls < rs }
            if lhs.area != rhs.area { return lhs.area < rhs.area }
            return lhs.windowId < rhs.windowId
        }
    }

    /// Identifies account login / home lobby / auxiliary window IDs among Tencent Meeting windows
    /// so self-screen-share detection never falls back to the lobby window when the meeting room hides,
    /// while NEVER blacklisting a legitimate room window (such as "TencentMeeting" 1280x720) merely
    /// because the user stretched the "腾讯会议" home lobby larger.
    public static func identifyLobbyWindowIds(
        from candidates: [MeetingWindowCandidate],
        matchingPids pidSet: Set<pid_t>
    ) -> Set<UInt32> {
        guard !pidSet.isEmpty else { return [] }
        let normalWindows = candidates.filter { c in
            pidSet.contains(c.ownerPid)
                && c.windowLayer == 0
                && c.width >= 200
                && c.height >= 200
        }
        guard !normalWindows.isEmpty else { return [] }

        var lobbyIds = Set<UInt32>()

        // Explicit login & auxiliary non-room panels ("全部会议", "设置", "预定会议", etc.) are always lobby/aux
        for c in normalWindows {
            if !isScreenShareTitle(c.title) && isNonRoomAuxiliaryTitle(c.title) {
                lobbyIds.insert(c.windowId)
            }
        }

        let eligible = normalWindows.filter { $0.width >= 420 && $0.height >= 280 }
        if eligible.count >= 2 {
            let maxArea = eligible.map(\.area).max() ?? 0
            let hasOtherLandscapeRoom = eligible.contains { c in
                !isChineseHomeLobbyTitle(c.title)
                    && !isNonRoomAuxiliaryTitle(c.title)
                    && c.width >= c.height
                    && (isScreenShareTitle(c.title)
                        || hasMeetingTopicOrId(c.title)
                        || isDedicatedRoomDefaultTitle(c.title)
                        || (c.width >= 640 && c.height >= 360))
            }

            let nonLobby = eligible.filter { c in
                if isScreenShareTitle(c.title) {
                    return true
                }
                if isNonRoomAuxiliaryTitle(c.title) {
                    return false
                }
                if c.width < c.height {
                    return false
                }
                if isChineseHomeLobbyTitle(c.title) && hasOtherLandscapeRoom {
                    return false
                }
                let trimmedTitle = c.title.trimmingCharacters(in: .whitespacesAndNewlines)
                if trimmedTitle.isEmpty && c.width < 720 && c.area < maxArea * 0.45 {
                    return false
                }
                return true
            }

            if !nonLobby.isEmpty {
                let nonLobbySet = Set(nonLobby.map(\.windowId))
                for c in eligible where !nonLobbySet.contains(c.windowId) {
                    lobbyIds.insert(c.windowId)
                }
            }
        }

        // Also capture narrower portrait lobby/login windows (e.g. 360x640) alongside a real landscape room window
        let hasLandscapeRoom = eligible.contains {
            $0.width >= $0.height && !lobbyIds.contains($0.windowId)
        }
        if hasLandscapeRoom {
            for c in normalWindows where c.width < c.height && !isScreenShareTitle(c.title) {
                lobbyIds.insert(c.windowId)
            }
        }

        return lobbyIds
    }

    /// Convenience wrapper over `SCShareableContent` to record excluded Tencent lobby/login window IDs.
    public static func identifyLobbyWindowIds(
        for apps: [SCRunningApplication],
        in content: SCShareableContent
    ) -> Set<UInt32> {
        let pidSet = Set(apps.map { $0.processID })
        guard !pidSet.isEmpty else { return [] }
        let candidates = buildWindowCandidates(forPids: pidSet, in: content)
        return identifyLobbyWindowIds(from: candidates, matchingPids: pidSet)
    }

    public static func buildWindowCandidate(from w: SCWindow) -> MeetingWindowCandidate? {
        guard let pid = w.owningApplication?.processID else { return nil }
        return MeetingWindowCandidate(
            windowId: w.windowID,
            ownerPid: pid,
            windowLayer: Int(w.windowLayer),
            x: Double(w.frame.origin.x),
            y: Double(w.frame.origin.y),
            width: Double(w.frame.width),
            height: Double(w.frame.height),
            title: w.title ?? "",
            appName: w.owningApplication?.applicationName ?? "",
            isOnScreen: w.isOnScreen
        )
    }

    public static func buildWindowCandidates(
        forPids pidSet: Set<pid_t>? = nil,
        in content: SCShareableContent
    ) -> [MeetingWindowCandidate] {
        var result: [MeetingWindowCandidate] = []
        result.reserveCapacity(content.windows.count)
        for w in content.windows {
            guard let cand = buildWindowCandidate(from: w) else { continue }
            if let pids = pidSet, !pids.contains(cand.ownerPid) { continue }
            result.append(cand)
        }
        return result
    }

    public static func buildDisplayCandidates(in content: SCShareableContent) -> [DisplayCandidate] {
        let mainId = CGMainDisplayID()
        return content.displays.map { d in
            DisplayCandidate(
                displayId: d.displayID,
                frame: d.frame,
                isMain: d.displayID == mainId
            )
        }
    }

    private static func bestDisplay(for rect: CGRect, in displays: [DisplayCandidate]) -> DisplayCandidate? {
        guard !displays.isEmpty else { return nil }
        let center = CGPoint(x: rect.midX, y: rect.midY)
        if let containing = displays.first(where: { $0.frame.contains(center) }) {
            return containing
        }
        let overlapping = displays.max { lhs, rhs in
            let i0 = lhs.frame.intersection(rect)
            let i1 = rhs.frame.intersection(rect)
            let a0 = i0.isNull ? 0 : Double(i0.width * i0.height)
            let a1 = i1.isNull ? 0 : Double(i1.width * i1.height)
            return a0 < a1
        }
        if let best = overlapping {
            let inter = best.frame.intersection(rect)
            if !inter.isNull && inter.width > 0 && inter.height > 0 {
                return best
            }
        }
        return displays.first(where: { $0.isMain }) ?? displays.first
    }

    private static func isExplicitSelfShareOverlay(_ w: MeetingWindowCandidate) -> Bool {
        return w.windowLayer > 0
            && w.isOnScreen
            && w.width >= 80
            && w.height >= 20
            && isSelfShareOverlayTitle(w.title)
    }

    private static func isEligibleUntitledOrShareOverlay(_ w: MeetingWindowCandidate) -> Bool {
        guard w.windowLayer > 0, w.isOnScreen else { return false }
        let trimmed = w.title.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty || isSelfShareOverlayTitle(trimmed)
    }

    private static func isUntitledShareControlDock(_ w: MeetingWindowCandidate, displays: [DisplayCandidate]) -> Bool {
        guard w.windowLayer > 0,
              w.isOnScreen,
              w.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return false
        }
        let aspect = w.width / max(1.0, w.height)
        // Form 1: Expanded 10-button screen-share toolbar (valid anywhere on screen, even dragged to bottom)
        if w.width >= 460 && w.height >= 28 && w.height <= 96 && aspect >= 5.8 {
            return true
        }
        // Form 2: Collapsed thin top-edge screen-share strip
        if w.width >= 240 && w.height >= 18 && w.height <= 38 && aspect >= 6.2 {
            let topOffset: Double
            if let disp = bestDisplay(for: w.frame, in: displays) {
                topOffset = w.y - Double(disp.frame.minY)
            } else {
                topOffset = w.y
            }
            if topOffset >= -8.0 && topOffset <= 44.0 {
                return true
            }
        }
        return false
    }

    private static func findMatchedSharedAppWindow(
        tencentWindows: [MeetingWindowCandidate],
        allWindows: [MeetingWindowCandidate],
        displays: [DisplayCandidate],
        tencentPids: Set<pid_t>,
        tencentIds: Set<UInt32>
    ) -> MeetingWindowCandidate? {
        let borderOverlays = tencentWindows.filter { b in
            isEligibleUntitledOrShareOverlay(b) && b.width >= 380 && b.height >= 240
        }
        guard !borderOverlays.isEmpty else { return nil }

        let nonTencentApps = allWindows.filter { w in
            !tencentPids.contains(w.ownerPid)
                && !tencentIds.contains(w.windowId)
                && w.windowLayer == 0
                && w.isOnScreen
                && w.width >= 360
                && w.height >= 220
        }
        guard !nonTencentApps.isEmpty else { return nil }

        var bestMatch: (iou: Double, window: MeetingWindowCandidate)? = nil
        for border in borderOverlays {
            for appWin in nonTencentApps {
                let disp = bestDisplay(for: appWin.frame, in: displays)
                let dispArea = disp?.area ?? 0
                if dispArea > 0 {
                    guard appWin.area < dispArea * 0.92, border.area < dispArea * 0.92 else {
                        continue
                    }
                }
                let bf = border.frame
                let af = appWin.frame
                guard abs(Double(bf.minX - af.minX)) <= 24.0,
                      abs(Double(bf.minY - af.minY)) <= 24.0,
                      abs(Double(bf.maxX - af.maxX)) <= 24.0,
                      abs(Double(bf.maxY - af.maxY)) <= 24.0 else {
                    continue
                }
                let iou = rectIoU(bf, af)
                guard iou >= 0.84 else { continue }
                if let current = bestMatch {
                    if iou > current.iou || (iou == current.iou && appWin.area > current.window.area) {
                        bestMatch = (iou, appWin)
                    }
                } else {
                    bestMatch = (iou, appWin)
                }
            }
        }
        return bestMatch?.window
    }

    private static func findFullDisplayShareBorder(
        tencentWindows: [MeetingWindowCandidate],
        displays: [DisplayCandidate],
        onScreenRoomCandidates: [MeetingWindowCandidate]
    ) -> DisplayCandidate? {
        guard !displays.isEmpty else { return nil }
        var best: (iou: Double, display: DisplayCandidate)? = nil
        for b in tencentWindows where isEligibleUntitledOrShareOverlay(b) {
            let isUntitled = b.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            for disp in displays {
                let dw = Double(disp.frame.width)
                let dh = Double(disp.frame.height)
                guard dw > 0, dh > 0 else { continue }
                guard b.width >= dw * 0.90, b.height >= dh * 0.84 else { continue }
                let iou = rectIoU(b.frame, disp.frame)
                guard iou >= 0.80 else { continue }
                // Guard against an untitled watermark/annotation overlay sitting atop Tencent's own full-screen room window
                if isUntitled && onScreenRoomCandidates.contains(where: { rectIoU($0.frame, disp.frame) >= 0.75 }) {
                    continue
                }
                if let cur = best {
                    if iou > cur.iou {
                        best = (iou, disp)
                    }
                } else {
                    best = (iou, disp)
                }
            }
        }
        return best?.display
    }

    /// Pure, deterministic detector for automatic hot-switching between Tencent Meeting room window
    /// and local self-screen-sharing (either the exact shared app window or the shared display).
    /// Strictly positive-evidence-only: switching Spaces or minimizing into floating speaker/PiP pills
    /// never triggers desktop capture.
    public static func detectSelfScreenShareTarget(
        tencentWindows: [MeetingWindowCandidate],
        allWindows: [MeetingWindowCandidate],
        displays: [DisplayCandidate],
        knownLobbyIds: Set<UInt32>,
        previousMeetingWindowId: UInt32?,
        tencentInCall: Bool
    ) -> SelfScreenShareTarget? {
        _ = previousMeetingWindowId
        let tencentPids = Set(tencentWindows.map(\.ownerPid))
        let tencentIds = Set(tencentWindows.map(\.windowId))
        let dynamicLobbyIds = identifyLobbyWindowIds(from: tencentWindows, matchingPids: tencentPids)
        let excludedLobbyIds = knownLobbyIds.union(dynamicLobbyIds)

        let anyRoomCandidates = tencentWindows.filter { w in
            w.windowLayer == 0
                && w.width >= 420
                && w.height >= 280
                && !excludedLobbyIds.contains(w.windowId)
        }
        let onScreenRoomCandidates = anyRoomCandidates.filter { $0.isOnScreen }

        let explicitOverlays = tencentWindows.filter { isExplicitSelfShareOverlay($0) }
        let shareControlDocks = tencentWindows.filter { isUntitledShareControlDock($0, displays: displays) }
        let canMatchSingleWindowBorder = !explicitOverlays.isEmpty || !shareControlDocks.isEmpty || anyRoomCandidates.isEmpty
        let fallbackMainDisplayId = (displays.first(where: { $0.isMain }) ?? displays.first)?.displayId

        // Rule B1: Green border overlay tightly hugging all 4 edges of a single non-Tencent app window
        if canMatchSingleWindowBorder,
           let matched = findMatchedSharedAppWindow(
               tencentWindows: tencentWindows,
               allWindows: allWindows,
               displays: displays,
               tencentPids: tencentPids,
               tencentIds: tencentIds
           ) {
            let rawTitle = matched.title.trimmingCharacters(in: .whitespacesAndNewlines)
            let rawApp = matched.appName.trimmingCharacters(in: .whitespacesAndNewlines)
            let displayTitle = !rawTitle.isEmpty ? rawTitle : (!rawApp.isEmpty ? rawApp : "共享窗口")
            return .sharedAppWindow(matched.windowId, displayTitle)
        }

        // Rule B2: Full-display green share border overlay
        if let sharedDisp = findFullDisplayShareBorder(
            tencentWindows: tencentWindows,
            displays: displays,
            onScreenRoomCandidates: onScreenRoomCandidates
        ) {
            return .sharedDisplay(sharedDisp.displayId)
        }

        // Rule A: Explicit local self-share toolbar/overlay title
        if let explicit = explicitOverlays.first {
            if let dispId = bestDisplay(for: explicit.frame, in: displays)?.displayId ?? fallbackMainDisplayId {
                return .sharedDisplay(dispId)
            }
        }

        // Rule C: Main room vanished during active call AND an untitled ultra-wide share control dock is visible
        if anyRoomCandidates.isEmpty, tencentInCall, let dock = shareControlDocks.first {
            if let dispId = bestDisplay(for: dock.frame, in: displays)?.displayId ?? fallbackMainDisplayId {
                return .sharedDisplay(dispId)
            }
        }

        // Not self-sharing: prefer valid on-screen meeting room / remote screen-share window,
        // falling back to off-screen meeting room window (preserves cross-Space occlusion immunity).
        if let bestOnScreen = selectBestMeetingRoomCandidate(
            from: onScreenRoomCandidates,
            matchingPids: tencentPids,
            excludingWindowIds: excludedLobbyIds
        ) {
            return .meetingWindow(bestOnScreen.windowId)
        }
        if let bestAny = selectBestMeetingRoomCandidate(
            from: anyRoomCandidates,
            matchingPids: tencentPids,
            excludingWindowIds: excludedLobbyIds
        ) {
            return .meetingWindow(bestAny.windowId)
        }
        return nil
    }

    /// Finds the true Tencent Meeting room / screen-share window, excluding account login/lobby
    /// windows and floating toolbars/popups (windowLayer != 0 or too small).
    public static func findBestMeetingRoomWindow(
        for apps: [SCRunningApplication],
        in content: SCShareableContent,
        excludingWindowIds: Set<UInt32> = []
    ) -> SCWindow? {
        let pidSet = Set(apps.map { $0.processID })
        guard !pidSet.isEmpty else { return nil }

        var byId: [UInt32: SCWindow] = [:]
        var candidates: [MeetingWindowCandidate] = []
        candidates.reserveCapacity(content.windows.count)

        for w in content.windows {
            guard let pid = w.owningApplication?.processID, pidSet.contains(pid) else { continue }
            byId[w.windowID] = w
            candidates.append(
                MeetingWindowCandidate(
                    windowId: w.windowID,
                    ownerPid: pid,
                    windowLayer: Int(w.windowLayer),
                    x: Double(w.frame.origin.x),
                    y: Double(w.frame.origin.y),
                    width: Double(w.frame.width),
                    height: Double(w.frame.height),
                    title: w.title ?? "",
                    appName: w.owningApplication?.applicationName ?? "",
                    isOnScreen: w.isOnScreen
                )
            )
        }

        guard let best = selectBestMeetingRoomCandidate(
            from: candidates,
            matchingPids: pidSet,
            excludingWindowIds: excludingWindowIds
        ) else {
            return nil
        }
        return byId[best.windowId]
    }

    /// Picks the best display for Tencent Meeting across all matching processes.
    /// Prioritizes the display containing `findBestMeetingRoomWindow`, falling back to largest Tencent window.
    public static func findBestDisplayForApps(_ apps: [SCRunningApplication], in content: SCShareableContent) -> SCDisplay? {
        let bestWindow: SCWindow?
        if let roomWin = findBestMeetingRoomWindow(for: apps, in: content) {
            bestWindow = roomWin
        } else {
            let pidSet = Set(apps.map { $0.processID })
            let candidates = content.windows.filter { w in
                guard let pid = w.owningApplication?.processID, pidSet.contains(pid) else { return false }
                return w.windowLayer == 0 && w.frame.width >= 160 && w.frame.height >= 120
            }
            bestWindow = candidates.max(by: { lhs, rhs in
                let lScore = Double(lhs.frame.width * lhs.frame.height) * (lhs.isOnScreen ? 1.5 : 1.0)
                let rScore = Double(rhs.frame.width * rhs.frame.height) * (rhs.isOnScreen ? 1.5 : 1.0)
                return lScore < rScore
            })
        }

        if let best = bestWindow {
            let center = CGPoint(x: best.frame.midX, y: best.frame.midY)
            if let matchingDisplay = content.displays.first(where: { $0.frame.contains(center) }) {
                return matchingDisplay
            }
            // Fallback: display with largest intersection area
            if let overlapping = content.displays.max(by: {
                let i0 = $0.frame.intersection(best.frame)
                let i1 = $1.frame.intersection(best.frame)
                let a0 = i0.isNull ? 0 : i0.width * i0.height
                let a1 = i1.isNull ? 0 : i1.width * i1.height
                return a0 < a1
            }) {
                return overlapping
            }
        }
        let mainId = CGMainDisplayID()
        return content.displays.first(where: { $0.displayID == mainId }) ?? content.displays.first
    }

    public static func activeTencentWindowTitle(in content: SCShareableContent) -> String? {
        let apps = findTencentApps(in: content)
        if let roomWin = findBestMeetingRoomWindow(for: apps, in: content) {
            let t = (roomWin.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            return t.isEmpty ? (roomWin.owningApplication?.applicationName ?? "腾讯会议") : t
        }
        let pidSet = Set(apps.map { $0.processID })
        let wins = content.windows.filter {
            guard let pid = $0.owningApplication?.processID, pidSet.contains(pid) else { return false }
            return $0.windowLayer == 0 && $0.frame.width >= 160 && $0.frame.height >= 120
        }
        let best = wins.max { lhs, rhs in
            let la = (lhs.isOnScreen ? 1.5 : 1.0) * Double(lhs.frame.width * lhs.frame.height)
            let ra = (rhs.isOnScreen ? 1.5 : 1.0) * Double(rhs.frame.width * rhs.frame.height)
            return la < ra
        }
        let t = (best?.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return t.isEmpty ? best?.owningApplication?.applicationName : t
    }

    /// Lightweight (<1ms) CGWindowList inspection for dynamic cross-display tracking during active capture.
    public static func bestDisplayIdForPids(_ pids: Set<pid_t>) -> CGDirectDisplayID? {
        guard !pids.isEmpty,
              let infoList = CGWindowListCopyWindowInfo([.excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }

        var candidates: [MeetingWindowCandidate] = []
        var rectById: [UInt32: CGRect] = [:]

        for info in infoList {
            guard let ownerPid = info[kCGWindowOwnerPID as String] as? pid_t,
                  pids.contains(ownerPid),
                  let boundsDict = info[kCGWindowBounds as String] as? NSDictionary,
                  let rect = CGRect(dictionaryRepresentation: boundsDict),
                  rect.width >= 200, rect.height >= 140 else {
                continue
            }
            let wid = (info[kCGWindowNumber as String] as? NSNumber)?.uint32Value ?? 0
            let layer = (info[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0
            let name = (info[kCGWindowName as String] as? String) ?? ""
            let onScreen = (info[kCGWindowIsOnscreen as String] as? Bool) ?? false
            rectById[wid] = rect
            candidates.append(
                MeetingWindowCandidate(
                    windowId: wid,
                    ownerPid: ownerPid,
                    windowLayer: layer,
                    width: Double(rect.width),
                    height: Double(rect.height),
                    title: name,
                    isOnScreen: onScreen
                )
            )
        }

        let targetRect: CGRect?
        if let best = selectBestMeetingRoomCandidate(from: candidates, matchingPids: pids) {
            targetRect = rectById[best.windowId]
        } else if let fallback = candidates.filter({ $0.windowLayer == 0 }).max(by: { $0.area < $1.area }) {
            targetRect = rectById[fallback.windowId]
        } else {
            targetRect = nil
        }

        guard let rect = targetRect else { return nil }
        let center = CGPoint(x: rect.midX, y: rect.midY)

        var displayCount: UInt32 = 0
        var activeDisplays = [CGDirectDisplayID](repeating: 0, count: 16)
        guard CGGetActiveDisplayList(16, &activeDisplays, &displayCount) == .success else { return nil }
        let displays = Array(activeDisplays.prefix(Int(displayCount)))

        for did in displays {
            if CGDisplayBounds(did).contains(center) {
                return did
            }
        }
        return displays.max { d0, d1 in
            let i0 = CGDisplayBounds(d0).intersection(rect)
            let i1 = CGDisplayBounds(d1).intersection(rect)
            let a0 = i0.isNull ? 0 : i0.width * i0.height
            let a1 = i1.isNull ? 0 : i1.width * i1.height
            return a0 < a1
        }
    }

    /// Lightweight (<1ms) pre-call baseline snapshot of idle Tencent Meeting lobby/launcher windows.
    /// Excludes any dedicated room / screen-share / titled meeting window so a late snapshot never
    /// blacklists a real meeting room.
    public static func snapshotPreCallLobbyWindowIdsViaCGWindowList(pids: Set<pid_t>) -> Set<UInt32> {
        guard !pids.isEmpty,
              let infoList = CGWindowListCopyWindowInfo([.excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        var result = Set<UInt32>()
        for info in infoList {
            guard let ownerPid = info[kCGWindowOwnerPID as String] as? pid_t,
                  pids.contains(ownerPid),
                  let boundsDict = info[kCGWindowBounds as String] as? NSDictionary,
                  let rect = CGRect(dictionaryRepresentation: boundsDict),
                  rect.width >= 200, rect.height >= 200 else {
                continue
            }
            let layer = (info[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0
            guard layer == 0 else { continue }
            let wid = (info[kCGWindowNumber as String] as? NSNumber)?.uint32Value ?? 0
            guard wid != 0 else { continue }
            let name = (info[kCGWindowName as String] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            if isScreenShareTitle(name) || hasMeetingTopicOrId(name) || isDedicatedRoomDefaultTitle(name) {
                continue
            }
            result.insert(wid)
        }
        return result
    }

    public static func activeTencentWindowTitleViaCGWindowList(pids: Set<pid_t>) -> String? {
        guard !pids.isEmpty,
              let infoList = CGWindowListCopyWindowInfo([.excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }
        var candidates: [MeetingWindowCandidate] = []
        var ownerById: [UInt32: String] = [:]

        for info in infoList {
            guard let ownerPid = info[kCGWindowOwnerPID as String] as? pid_t,
                  pids.contains(ownerPid),
                  let boundsDict = info[kCGWindowBounds as String] as? NSDictionary,
                  let rect = CGRect(dictionaryRepresentation: boundsDict),
                  rect.width >= 160, rect.height >= 120 else {
                continue
            }
            let wid = (info[kCGWindowNumber as String] as? NSNumber)?.uint32Value ?? 0
            let layer = (info[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0
            let name = (info[kCGWindowName as String] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let owner = (info[kCGWindowOwnerName as String] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let onScreen = (info[kCGWindowIsOnscreen as String] as? Bool) ?? false
            ownerById[wid] = owner
            candidates.append(
                MeetingWindowCandidate(
                    windowId: wid,
                    ownerPid: ownerPid,
                    windowLayer: layer,
                    width: Double(rect.width),
                    height: Double(rect.height),
                    title: name,
                    isOnScreen: onScreen
                )
            )
        }

        if let best = selectBestMeetingRoomCandidate(from: candidates, matchingPids: pids) {
            if !best.title.isEmpty { return best.title }
            if let owner = ownerById[best.windowId], !owner.isEmpty { return owner }
        }

        if let fallback = candidates.filter({ $0.windowLayer == 0 }).max(by: { $0.area < $1.area }) {
            if !fallback.title.isEmpty { return fallback.title }
            if let owner = ownerById[fallback.windowId], !owner.isEmpty { return owner }
        }
        return nil
    }

    public static func backingScale(for displayId: CGDirectDisplayID) -> Double {
        for screen in NSScreen.screens {
            if let num = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber,
               num.uint32Value == displayId {
                return Double(screen.backingScaleFactor)
            }
        }
        return 2.0
    }

    public static func backingScale(forWindowFrame frame: CGRect) -> Double {
        let center = CGPoint(x: frame.midX, y: frame.midY)
        var displayCount: UInt32 = 0
        var activeDisplays = [CGDirectDisplayID](repeating: 0, count: 16)
        if CGGetActiveDisplayList(16, &activeDisplays, &displayCount) == .success {
            for did in activeDisplays.prefix(Int(displayCount)) {
                if CGDisplayBounds(did).contains(center) {
                    return backingScale(for: did)
                }
            }
        }
        return backingScale(for: CGMainDisplayID())
    }

    private static let excludedShareableBundleIds: Set<String> = [
        "com.meetnote.menubar",
        "com.apple.dock",
        "com.apple.WindowManager",
        "com.apple.controlcenter",
        "com.apple.notificationcenterui",
        "com.apple.systemuiserver"
    ]

    public static func inspectEnvironment(meetingState: TencentMeetingState? = nil) async -> EnvironmentSnapshot {
        let perms = Permissions.currentStatus()
        let audioInputs = AudioDeviceManager.listInputDevices()
        let fallbackRunning = meetingState?.isRunning ?? isTencentRunningViaNSWorkspace()
        let fallbackInCall = meetingState?.isInCall ?? false
        let fallbackBundle = meetingState?.bundleId ?? runningTencentBundleId()
        let activeWinFallback = meetingState.flatMap { activeTencentWindowTitleViaCGWindowList(pids: Set($0.pids)) }

        guard perms.screenRecording else {
            return EnvironmentSnapshot(
                permissions: perms,
                tencentMeetingRunning: fallbackRunning,
                tencentMeetingInCall: fallbackInCall,
                tencentMeetingBundleId: fallbackBundle,
                tencentMeetingWindowCount: 0,
                tencentMeetingActiveWindow: activeWinFallback,
                displays: [],
                tencentWindows: [],
                audioInputs: audioInputs,
                shareableWindows: [],
                error: "尚未授予屏幕录制权限，请在「系统设置 → 隐私与安全性 → 录屏与系统录音」中勾选本应用。"
            )
        }

        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            let mainId = CGMainDisplayID()
            let displays = content.displays.map { d in
                DisplayInfo(
                    displayId: d.displayID,
                    width: d.width,
                    height: d.height,
                    isMain: d.displayID == mainId
                )
            }

            let tencentApps = findTencentApps(in: content)
            let bestRoomWin = findBestMeetingRoomWindow(for: tencentApps, in: content)
            let bestRoomId = bestRoomWin?.windowID

            let tencentWindows: [WindowInfo] = content.windows.compactMap { w in
                guard isTencentApp(w.owningApplication),
                      w.windowLayer == 0,
                      w.frame.width >= 160,
                      w.frame.height >= 120 else {
                    return nil
                }
                let rawTitle = (w.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                let isBest = (bestRoomId != nil && w.windowID == bestRoomId)
                let isShare = isScreenShareTitle(rawTitle)
                let displayTitle: String
                if !rawTitle.isEmpty {
                    displayTitle = rawTitle
                } else if isBest {
                    displayTitle = "腾讯会议室"
                } else {
                    displayTitle = "腾讯会议窗口"
                }
                return WindowInfo(
                    windowId: w.windowID,
                    title: displayTitle,
                    appName: w.owningApplication?.applicationName ?? "TencentMeeting",
                    bundleId: w.owningApplication?.bundleIdentifier ?? "",
                    width: Int(w.frame.width),
                    height: Int(w.frame.height),
                    isOnScreen: w.isOnScreen,
                    isTencentMeeting: true,
                    isMeetingRoom: isBest,
                    isScreenShare: isShare
                )
            }.sorted { lhs, rhs in
                if lhs.isMeetingRoom != rhs.isMeetingRoom {
                    return lhs.isMeetingRoom
                }
                if lhs.isScreenShare != rhs.isScreenShare {
                    return lhs.isScreenShare
                }
                return (lhs.width * lhs.height) > (rhs.width * rhs.height)
            }

            let shareableWindows: [WindowInfo] = Array(
                content.windows.compactMap { w -> WindowInfo? in
                    guard w.windowLayer == 0,
                          w.isOnScreen,
                          w.frame.width >= 300,
                          w.frame.height >= 200 else {
                        return nil
                    }
                    let bundleId = (w.owningApplication?.bundleIdentifier ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    let appName = (w.owningApplication?.applicationName ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    if !bundleId.isEmpty && excludedShareableBundleIds.contains(bundleId) {
                        return nil
                    }
                    if appName == "Window Server" || appName == "Dock" {
                        return nil
                    }
                    let rawTitle = (w.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    let displayTitle = !rawTitle.isEmpty ? rawTitle : appName
                    guard !displayTitle.isEmpty else { return nil }
                    let isTencent = isTencentApp(w.owningApplication)
                    let isBest = (bestRoomId != nil && w.windowID == bestRoomId)
                    let isShare = isTencent && isScreenShareTitle(rawTitle)
                    return WindowInfo(
                        windowId: w.windowID,
                        title: displayTitle,
                        appName: appName.isEmpty ? displayTitle : appName,
                        bundleId: bundleId,
                        width: Int(w.frame.width),
                        height: Int(w.frame.height),
                        isOnScreen: w.isOnScreen,
                        isTencentMeeting: isTencent,
                        isMeetingRoom: isBest,
                        isScreenShare: isShare
                    )
                }
                .sorted { lhs, rhs in
                    let la = lhs.width * lhs.height
                    let ra = rhs.width * rhs.height
                    if la != ra { return la > ra }
                    return lhs.windowId < rhs.windowId
                }
                .prefix(40)
            )

            let activeWin: String?
            if let roomWin = bestRoomWin {
                let t = (roomWin.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                activeWin = t.isEmpty ? (roomWin.owningApplication?.applicationName ?? "腾讯会议") : t
            } else {
                activeWin = activeTencentWindowTitle(in: content) ?? activeWinFallback
            }
            return EnvironmentSnapshot(
                permissions: perms,
                tencentMeetingRunning: !tencentApps.isEmpty || fallbackRunning,
                tencentMeetingInCall: fallbackInCall,
                tencentMeetingBundleId: tencentApps.first?.bundleIdentifier ?? fallbackBundle,
                tencentMeetingWindowCount: tencentWindows.count,
                tencentMeetingActiveWindow: activeWin,
                displays: displays,
                tencentWindows: tencentWindows,
                audioInputs: audioInputs,
                shareableWindows: shareableWindows,
                error: nil
            )
        } catch {
            return EnvironmentSnapshot(
                permissions: perms,
                tencentMeetingRunning: fallbackRunning,
                tencentMeetingInCall: fallbackInCall,
                tencentMeetingBundleId: fallbackBundle,
                tencentMeetingWindowCount: 0,
                tencentMeetingActiveWindow: activeWinFallback,
                displays: [],
                tencentWindows: [],
                audioInputs: audioInputs,
                shareableWindows: [],
                error: error.localizedDescription
            )
        }
    }

    public static func isTencentRunningViaNSWorkspace() -> Bool {
        return runningTencentBundleId() != nil
    }

    public static func runningTencentBundleId() -> String? {
        for app in NSWorkspace.shared.runningApplications {
            if MeetingAudioDetector.matchesTencent(bundleId: app.bundleIdentifier, name: app.localizedName) {
                return app.bundleIdentifier ?? app.localizedName
            }
        }
        return nil
    }
}
