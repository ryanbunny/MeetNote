import SwiftUI
import MeetCaptureCore

struct MenuBarPopoverActions {
    let onStartRecording: (String, UInt32?, UInt32?, String?, Bool) -> Void
    let onPauseRecording: () -> Void
    let onResumeRecording: () -> Void
    let onStopRecording: () -> Void
    let onSetVideoSource: (String) -> Void
    let onFinalizeMeetingNow: (String) -> Void
    let onBookmark: (String, String) -> Void
    let onToggleAutoSettings: (Bool, Bool, String) -> Void
    let onSelectDefaultTencentVideoSource: (String) -> Void
    let onSelectMicDevice: (String) -> Void
    let onToggleMicTest: () -> Void
    let onRefreshEnvironment: () -> Void
    let onToggleLaunchAtLogin: (Bool) -> Void
    let onOpenDashboard: () -> Void
    let onOpenMeeting: (String) -> Void
    let onOpenFolder: () -> Void
    let onRequestScreenPermission: () -> Void
    let onRequestMicPermission: () -> Void
    let onRefreshPermissions: () -> Void
    let onQuitApp: () -> Void
}

struct MenuBarPopoverView: View {
    @ObservedObject var state: AppBarState
    let actions: MenuBarPopoverActions

    @State private var bookmarkKind: String = "highlight"
    @State private var bookmarkNote: String = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            headerBar

            if let notice = state.inlineNotice {
                noticeBanner(notice)
                    .transition(.opacity.combined(with: .move(edge: .top)))
            }

            if !state.screenRecordingOK || state.micAuthStatus != "authorized" {
                permissionHealthBanner
            }

            if state.isRecording {
                recordingConsoleCard
            } else {
                if let waiting = state.waitingRejoinMeeting {
                    waitingRejoinCard(waiting)
                }
                if let proc = state.activeProcessingMeeting {
                    processingBanner(proc)
                }
                idleControlCard
                if !state.recentMeetings.isEmpty {
                    recentMeetingsCard
                }
            }

            Divider().opacity(0.6)
            footerBar
        }
        .padding(14)
        .frame(width: 336)
        .animation(.easeOut(duration: 0.16), value: state.inlineNotice)
        .animation(.easeOut(duration: 0.16), value: state.isRecording)
        .animation(.easeOut(duration: 0.16), value: state.isPaused)
        .animation(.easeOut(duration: 0.16), value: state.micTestActive)
    }

    // MARK: - Header

    private var headerBar: some View {
        HStack(spacing: 7) {
            Image(systemName: state.isRecording ? (state.isPaused ? "pause.circle.fill" : "record.circle.fill") : "waveform.circle.fill")
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(state.isRecording ? (state.isPaused ? Color.orange : Color.red) : Color.accentColor)

            Text("MeetNote")
                .font(.system(size: 14, weight: .semibold))

            Text("v2.3.0")
                .font(.system(size: 10, weight: .medium, design: .rounded))
                .foregroundStyle(.tertiary)

            Spacer()

            statusPill
        }
    }

    private var statusPill: some View {
        let (dotColor, label): (Color, String) = {
            if state.isRecording {
                if state.isPaused {
                    return (.orange, "已暂停")
                }
                return (.red, state.autoStarted ? "自动录制中" : "录制中")
            }
            if !state.backendConnected {
                return (.orange, "后端未连")
            }
            if state.hasWaitingRejoin {
                return (.orange, "等待续接")
            }
            if state.tencentInCall {
                return (.green, "通话中")
            }
            if state.tencentRunning {
                return (.teal, "腾讯会议就绪")
            }
            return (.secondary.opacity(0.6), "待机")
        }()

        return HStack(spacing: 5) {
            Circle()
                .fill(dotColor)
                .frame(width: 6, height: 6)
            Text(label)
                .font(.system(size: 11, weight: .medium))
                .foregroundStyle(.secondary)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 3)
        .background(Color.primary.opacity(0.05), in: Capsule())
    }

    // MARK: - Inline Notice (Replaces NSAlert.runModal)

    private func noticeBanner(_ notice: InlineNotice) -> some View {
        let (icon, tint): (String, Color) = {
            switch notice.kind {
            case .success: return ("checkmark.circle.fill", .green)
            case .warning: return ("exclamationmark.triangle.fill", .orange)
            case .error: return ("xmark.octagon.fill", .red)
            case .info: return ("info.circle.fill", .accentColor)
            }
        }()

        return HStack(spacing: 7) {
            Image(systemName: icon)
                .font(.system(size: 12))
                .foregroundStyle(tint)
            Text(notice.text)
                .font(.system(size: 11.5))
                .foregroundStyle(.primary)
                .lineLimit(2)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 7)
        .background(tint.opacity(0.11), in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(tint.opacity(0.24), lineWidth: 0.75)
        )
    }

    // MARK: - Inline Permission Health Bar

    private var permissionHealthBanner: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Image(systemName: "lock.shield")
                    .font(.system(size: 11.5, weight: .semibold))
                    .foregroundStyle(.orange)
                Text("系统录制权限未完整就绪")
                    .font(.system(size: 11.5, weight: .semibold))
                Spacer()
                Button(action: actions.onRefreshPermissions) {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 10.5))
                }
                .buttonStyle(.plain)
                .help("刷新权限状态")
            }

            if !state.screenRecordingOK {
                Text("点击后弹出置顶引导窗，可直接将 MeetNote 图标拖入系统设置")
                    .font(.system(size: 10.5))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }

            HStack(spacing: 6) {
                if !state.screenRecordingOK {
                    Button("授权录屏与系统音") {
                        actions.onRequestScreenPermission()
                    }
                    .controlSize(.small)
                    .buttonStyle(.borderedProminent)
                    .tint(.orange)
                    .help("打开系统设置并弹出置顶拖拽引导窗")
                }
                if state.micAuthStatus != "authorized" {
                    Button("授权麦克风") {
                        actions.onRequestMicPermission()
                    }
                    .controlSize(.small)
                    .buttonStyle(.bordered)
                }
            }
        }
        .padding(10)
        .background(Color.orange.opacity(0.08), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(Color.orange.opacity(0.22), lineWidth: 0.75)
        )
    }

    // MARK: - Recording Console Card

    private var videoSourceBadgeInfo: (label: String, icon: String, tint: Color) {
        switch state.activeVideoKind {
        case "self_share_window":
            let label = state.targetTitle.hasPrefix("自共享窗口：") ? state.targetTitle : "自共享窗口"
            return (label, "rectangle.on.rectangle", .indigo)
        case "self_share_display":
            return ("自共享屏幕（自动）", "display", .indigo)
        case "manual_display":
            return ("当前屏幕（手动）", "display", .orange)
        case "display":
            return ("整个屏幕", "display", .secondary)
        default:
            if state.videoSourceMode == "meeting_window" {
                return ("会议室窗口（锁定）", "macwindow", .teal)
            }
            return ("会议室窗口", "video.fill", .teal)
        }
    }

    private var recordingConsoleCard: some View {
        let badge = videoSourceBadgeInfo
        let micDisplayText: String = {
            if let mic = state.activeMicName, !mic.isEmpty {
                return "我 · \(mic)"
            }
            return "我 · 麦克风"
        }()

        return VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(state.targetTitle.isEmpty ? "正在录制会议" : state.targetTitle)
                        .font(.system(size: 12.5, weight: .semibold))
                        .lineLimit(1)

                    HStack(spacing: 5) {
                        HStack(spacing: 4) {
                            Image(systemName: badge.icon)
                                .font(.system(size: 9.5, weight: .semibold))
                            Text(badge.label)
                                .font(.system(size: 10.5, weight: .medium))
                                .lineLimit(1)
                        }
                        .foregroundStyle(badge.tint)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2.5)
                        .background(badge.tint.opacity(0.12), in: Capsule())
                        .overlay(
                            Capsule()
                                .strokeBorder(badge.tint.opacity(0.24), lineWidth: 0.6)
                        )

                        if state.isPaused {
                            HStack(spacing: 3) {
                                Image(systemName: "pause.fill")
                                    .font(.system(size: 8.5, weight: .bold))
                                Text("已暂停")
                                    .font(.system(size: 10, weight: .semibold))
                            }
                            .foregroundStyle(.orange)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2.5)
                            .background(Color.orange.opacity(0.16), in: Capsule())
                            .overlay(
                                Capsule()
                                    .strokeBorder(Color.orange.opacity(0.36), lineWidth: 0.7)
                            )
                        }
                    }
                }
                Spacer(minLength: 6)
                VStack(alignment: .trailing, spacing: 1) {
                    Text(formatDuration(state.elapsedSeconds))
                        .font(.system(size: 21, weight: .semibold, design: .rounded))
                        .monospacedDigit()
                        .foregroundStyle(state.isPaused ? .orange : .red)
                    if state.pausedSeconds >= 1.0 {
                        Text("暂停 \(formatDuration(state.pausedSeconds))")
                            .font(.system(size: 9.5, weight: .medium))
                            .monospacedDigit()
                            .foregroundStyle(.secondary)
                    }
                }
            }

            if state.recordingMode == "tencent_app" {
                let normalizedMode = ["auto", "meeting_window", "display"].contains(state.videoSourceMode)
                    ? state.videoSourceMode
                    : "auto"
                Picker("录制画面来源", selection: Binding(
                    get: { normalizedMode },
                    set: { newSource in
                        guard newSource != normalizedMode else { return }
                        state.videoSourceMode = newSource
                        actions.onSetVideoSource(newSource)
                    }
                )) {
                    Text("自动").tag("auto")
                    Text("仅会议室").tag("meeting_window")
                    Text("切录全屏").tag("display")
                }
                .pickerStyle(.segmented)
                .controlSize(.small)
                .labelsHidden()
            }

            // On-demand 60fps dual-track Canvas waveform (paused when popover closed, paused, or idle)
            VStack(spacing: 6) {
                HStack(spacing: 8) {
                    Label(micDisplayText, systemImage: "mic.fill")
                        .font(.system(size: 10.5, weight: .medium))
                        .foregroundStyle(state.isPaused ? Color.secondary : Color.green)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Spacer(minLength: 4)
                    Label("会议 · 参会人", systemImage: "speaker.wave.2.fill")
                        .font(.system(size: 10.5, weight: .medium))
                        .foregroundStyle(state.isPaused ? Color.secondary : Color.blue)
                        .fixedSize()
                }

                TimelineView(.animation(minimumInterval: 1.0 / 60.0, paused: !(state.isPopoverShown && state.isRecording && !state.isPaused))) { _ in
                    DualWaveformCanvas(
                        micSamples: state.micHistory,
                        remoteSamples: state.remoteHistory
                    )
                    .opacity(state.isPaused ? 0.35 : 1.0)
                    .frame(height: 48)
                }
            }
            .padding(8)
            .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 8, style: .continuous))

            if state.lowDiskWarning {
                HStack(spacing: 6) {
                    Image(systemName: "externaldrive.badge.exclamationmark")
                        .foregroundStyle(.orange)
                        .font(.system(size: 11.5))
                    Text("磁盘可用空间低于 2 GB，低于 500 MB 将自动安全停录")
                        .font(.system(size: 11))
                        .foregroundStyle(.primary)
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 6)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 7, style: .continuous))
            }

            if state.micMutedWarning && !state.isPaused {
                HStack(spacing: 6) {
                    Image(systemName: "mic.slash.fill")
                        .foregroundStyle(.orange)
                        .font(.system(size: 11.5))
                    Text("麦克风已持续静音 30 秒，请检查输入设备或静音键")
                        .font(.system(size: 11))
                        .foregroundStyle(.primary)
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 6)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 7, style: .continuous))
            }

            // A11: Inline bookmark bar with tag selector (重点 / 待办 / 疑问) + note input + Enter submit
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 5) {
                    bookmarkTagButton(kind: "highlight", title: "重点", icon: "star.fill", tint: .orange)
                    bookmarkTagButton(kind: "todo", title: "待办", icon: "checkmark.circle.fill", tint: .blue)
                    bookmarkTagButton(kind: "question", title: "疑问", icon: "questionmark.circle.fill", tint: .purple)
                    Spacer(minLength: 0)
                }

                HStack(spacing: 6) {
                    TextField("输入打点备注，回车提交...", text: $bookmarkNote)
                        .textFieldStyle(.roundedBorder)
                        .controlSize(.small)
                        .font(.system(size: 11.5))
                        .onSubmit {
                            submitInlineBookmark()
                        }

                    Button {
                        submitInlineBookmark()
                    } label: {
                        Text("打点")
                            .font(.system(size: 11, weight: .semibold))
                            .padding(.horizontal, 2)
                    }
                    .controlSize(.small)
                    .buttonStyle(.borderedProminent)
                    .tint(bookmarkTagTint(for: bookmarkKind))
                }
            }
            .padding(8)
            .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 8, style: .continuous))

            HStack(spacing: 8) {
                Button {
                    if state.isPaused {
                        actions.onResumeRecording()
                    } else {
                        actions.onPauseRecording()
                    }
                } label: {
                    HStack(spacing: 5) {
                        Image(systemName: state.isPaused ? "play.fill" : "pause.fill")
                            .font(.system(size: 11))
                        Text(state.isPaused ? "继续录制" : "暂停")
                            .font(.system(size: 12, weight: .semibold))
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 4)
                }
                .disabled(state.isBusyAction)
                .buttonStyle(.bordered)
                .tint(state.isPaused ? .green : .orange)

                Button(action: actions.onStopRecording) {
                    HStack(spacing: 5) {
                        Image(systemName: "stop.fill")
                            .font(.system(size: 11))
                        Text(state.isBusyAction ? "收尾中..." : "停止并生成")
                            .font(.system(size: 12, weight: .semibold))
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 4)
                }
                .disabled(state.isBusyAction)
                .buttonStyle(.borderedProminent)
                .tint(.red)
            }
        }
        .padding(11)
        .background(Color.primary.opacity(0.03), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 11, style: .continuous)
                .strokeBorder((state.isPaused ? Color.orange : Color.red).opacity(0.26), lineWidth: 0.85)
        )
    }

    private func bookmarkTagTint(for kind: String) -> Color {
        switch kind {
        case "todo": return .blue
        case "question": return .purple
        default: return .orange
        }
    }

    private func bookmarkTagButton(kind: String, title: String, icon: String, tint: Color) -> some View {
        let selected = (bookmarkKind == kind)
        return Button {
            bookmarkKind = kind
        } label: {
            HStack(spacing: 3) {
                Image(systemName: icon)
                    .font(.system(size: 9.5))
                Text(title)
                    .font(.system(size: 10.5, weight: selected ? .semibold : .medium))
            }
            .foregroundStyle(selected ? tint : .secondary)
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(selected ? tint.opacity(0.15) : Color.primary.opacity(0.04), in: Capsule())
            .overlay(
                Capsule()
                    .strokeBorder(selected ? tint.opacity(0.40) : Color.clear, lineWidth: 0.7)
            )
        }
        .buttonStyle(.plain)
    }

    private func submitInlineBookmark() {
        let note = bookmarkNote.trimmingCharacters(in: .whitespacesAndNewlines)
        actions.onBookmark(bookmarkKind, note)
        bookmarkNote = ""
    }

    // MARK: - Waiting Rejoin Countdown Card

    private func waitingRejoinCard(_ item: RecentMeetingItem) -> some View {
        let remainingSec = item.remainingRejoinSeconds(at: state.countdownNow)
        let countdownText = remainingSec.map { formatCountdown($0) } ?? "--:--"

        return VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .center, spacing: 7) {
                Image(systemName: "clock.arrow.circlepath")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(.orange)

                Text("等待 40 分钟重连续接 · 倒计时 \(countdownText)")
                    .font(.system(size: 11.5, weight: .semibold))
                    .monospacedDigit()
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)

                Spacer(minLength: 0)
            }

            HStack(spacing: 6) {
                Text(item.title)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                Spacer(minLength: 4)
                Text("已录 \(item.partCount) 段 · 重连自动续接第 \(item.partCount + 1) 段")
                    .font(.system(size: 10.5))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }

            HStack(spacing: 8) {
                Button {
                    actions.onFinalizeMeetingNow(item.id)
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: "sparkles")
                            .font(.system(size: 11, weight: .semibold))
                        Text(state.isBusyAction ? "正在启动..." : "立即生成纪要")
                            .font(.system(size: 11.5, weight: .semibold))
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 2)
                }
                .disabled(state.isBusyAction || !state.backendConnected)
                .buttonStyle(.borderedProminent)
                .tint(.orange)
                .controlSize(.regular)

                Button {
                    triggerStartRecording(forceNew: true)
                } label: {
                    Text("直接开启新会议")
                        .font(.system(size: 11.5, weight: .medium))
                        .padding(.vertical, 2)
                }
                .disabled(state.isBusyAction || !state.backendConnected)
                .buttonStyle(.bordered)
                .controlSize(.regular)
            }
        }
        .padding(10)
        .background(Color.orange.opacity(0.10), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(Color.orange.opacity(0.28), lineWidth: 0.8)
        )
    }

    // MARK: - Processing Progress Card

    private func processingBanner(_ item: RecentMeetingItem) -> some View {
        Button {
            actions.onOpenMeeting(item.id)
        } label: {
            HStack(spacing: 10) {
                MiniProgressRing(progress: Double(item.progress) / 100.0)
                    .frame(width: 24, height: 24)

                VStack(alignment: .leading, spacing: 2) {
                    HStack {
                        Text(item.title)
                            .font(.system(size: 12, weight: .semibold))
                            .lineLimit(1)
                        Spacer()
                        Text("\(item.progress)%")
                            .font(.system(size: 11, weight: .medium))
                            .monospacedDigit()
                            .foregroundStyle(.secondary)
                    }
                    Text(item.stageMessage.isEmpty ? item.stageShortLabel : item.stageMessage)
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
            .padding(9)
            .background(Color.accentColor.opacity(0.08), in: RoundedRectangle(cornerRadius: 9, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 9, style: .continuous)
                    .strokeBorder(Color.accentColor.opacity(0.20), lineWidth: 0.75)
            )
        }
        .buttonStyle(.plain)
    }

    // MARK: - Idle Control Card

    private var idleControlCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 7) {
                Image(systemName: state.tencentInCall ? "video.fill" : (state.tencentRunning ? "video" : "video.slash"))
                    .font(.system(size: 12))
                    .foregroundStyle(state.tencentInCall ? .green : (state.tencentRunning ? .teal : .secondary))
                Text(tencentStatusText)
                    .font(.system(size: 12, weight: .medium))
                    .lineLimit(1)
                Spacer()
            }

            Picker("捕获范围", selection: Binding(
                get: { state.defaultMode },
                set: { newMode in
                    state.defaultMode = newMode
                    actions.onToggleAutoSettings(state.autoRecordTencent, state.autoStopOnLeave, newMode)
                    if newMode == "window" || newMode == "display" {
                        actions.onRefreshEnvironment()
                    }
                }
            )) {
                Text("腾讯会议").tag("tencent_app")
                Text("整个屏幕").tag("display")
                Text("指定窗口").tag("window")
            }
            .pickerStyle(.segmented)
            .labelsHidden()

            if state.defaultMode == "tencent_app" {
                HStack(spacing: 6) {
                    Image(systemName: state.defaultTencentVideoSource == "meeting_window" ? "macwindow" : "video")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                    Text("画面策略")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .fixedSize()
                    Picker("默认画面策略", selection: Binding(
                        get: { state.defaultTencentVideoSource == "meeting_window" ? "meeting_window" : "auto" },
                        set: { newVal in
                            guard newVal != state.defaultTencentVideoSource else { return }
                            state.defaultTencentVideoSource = newVal
                            actions.onSelectDefaultTencentVideoSource(newVal)
                        }
                    )) {
                        Text("自动追踪").tag("auto")
                        Text("仅会议室").tag("meeting_window")
                    }
                    .pickerStyle(.segmented)
                    .controlSize(.small)
                    .labelsHidden()
                }
            }

            if state.defaultMode == "display" && !state.displays.isEmpty {
                HStack(spacing: 6) {
                    Image(systemName: "display")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                    Picker("显示器", selection: $state.selectedDisplayId) {
                        Text("主显示器（默认）").tag(UInt32(0))
                        ForEach(Array(state.displays.enumerated()), id: \.element.displayId) { idx, disp in
                            let name = disp.isMain ? "主显示器" : "显示器 \(idx + 1)"
                            Text("\(name) (\(disp.width)×\(disp.height))")
                                .tag(disp.displayId)
                        }
                    }
                    .labelsHidden()
                    .controlSize(.small)
                }
            }

            if state.defaultMode == "window" {
                HStack(spacing: 6) {
                    Image(systemName: "macwindow")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                    if state.shareableWindows.isEmpty {
                        Text("未检测到可选窗口，请刷新")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                        Spacer()
                    } else {
                        Picker("捕获窗口", selection: $state.selectedWindowId) {
                            ForEach(state.shareableWindows, id: \.windowId) { win in
                                Text(formatWindowOption(win))
                                    .tag(win.windowId)
                            }
                        }
                        .labelsHidden()
                        .controlSize(.small)
                    }
                    Button(action: actions.onRefreshEnvironment) {
                        Image(systemName: "arrow.clockwise")
                            .font(.system(size: 10.5))
                    }
                    .buttonStyle(.plain)
                    .foregroundStyle(.secondary)
                    .help("刷新窗口与设备列表")
                }
            }

            // Mic selector dropdown + 15s pre-meeting mic level test
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 6) {
                    Image(systemName: "mic.fill")
                        .font(.system(size: 11))
                        .foregroundStyle(state.micTestActive ? .green : .secondary)

                    Picker("麦克风", selection: Binding(
                        get: { state.selectedMicUid },
                        set: { newUid in
                            state.selectedMicUid = newUid
                            actions.onSelectMicDevice(newUid)
                        }
                    )) {
                        Text(defaultMicOptionLabel).tag("")
                        ForEach(state.audioInputs) { dev in
                            Text(dev.isDefault ? "\(dev.name)（默认）" : dev.name)
                                .tag(dev.uid)
                        }
                    }
                    .labelsHidden()
                    .controlSize(.small)

                    Button {
                        actions.onToggleMicTest()
                    } label: {
                        Text(state.micTestActive ? "停止" : "试音 15s")
                            .font(.system(size: 10.5, weight: .medium))
                    }
                    .controlSize(.small)
                    .buttonStyle(.bordered)
                    .tint(state.micTestActive ? .orange : .accentColor)
                    .fixedSize()
                }

                if state.micTestActive {
                    VStack(alignment: .leading, spacing: 3) {
                        MicTestLevelBar(level: state.micTestLevel, peak: state.micTestPeak)
                            .frame(height: 8)
                        HStack(spacing: 4) {
                            Text(state.micTestDeviceName.isEmpty ? "正在检测麦克风..." : "试音：\(state.micTestDeviceName)")
                                .font(.system(size: 10))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                            Spacer(minLength: 4)
                            Text("15s 自动关闭")
                                .font(.system(size: 9.5))
                                .foregroundStyle(.tertiary)
                        }
                    }
                    .padding(.top, 2)
                }
            }
            .padding(8)
            .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 8, style: .continuous))

            Button {
                triggerStartRecording(forceNew: false)
            } label: {
                HStack(spacing: 6) {
                    Image(systemName: "record.circle")
                        .font(.system(size: 13))
                    Text(startButtonTitle)
                        .font(.system(size: 12.5, weight: .semibold))
                }
                .frame(maxWidth: .infinity)
                .padding(.vertical, 4)
            }
            .disabled(state.isBusyAction || !state.backendConnected || (state.defaultMode == "window" && state.selectedWindowId == 0))
            .buttonStyle(.borderedProminent)

            VStack(spacing: 7) {
                popoverToggleRow(
                    "腾讯会议入会 \(Int(state.autoRecordDelaySec))s 自动开录",
                    isOn: Binding(
                        get: { state.autoRecordTencent },
                        set: { newVal in
                            state.autoRecordTencent = newVal
                            actions.onToggleAutoSettings(newVal, state.autoStopOnLeave, state.defaultMode)
                        }
                    )
                )

                popoverToggleRow(
                    "离会 \(Int(state.autoStopDelaySec))s 自动停录生成纪要",
                    isOn: Binding(
                        get: { state.autoStopOnLeave },
                        set: { newVal in
                            state.autoStopOnLeave = newVal
                            actions.onToggleAutoSettings(state.autoRecordTencent, newVal, state.defaultMode)
                        }
                    )
                )

                popoverToggleRow(
                    "开机自动启动 MeetNote",
                    isOn: Binding(
                        get: { state.launchAtLogin },
                        set: { newVal in
                            actions.onToggleLaunchAtLogin(newVal)
                        }
                    )
                )
            }
            .padding(.top, 2)
        }
        .padding(11)
        .background(Color.primary.opacity(0.03), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 11, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.75)
        )
    }

    private func popoverToggleRow(_ title: String, isOn: Binding<Bool>) -> some View {
        HStack(spacing: 8) {
            Text(title)
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)
                .lineLimit(1)
            Spacer(minLength: 8)
            Toggle("", isOn: isOn)
                .labelsHidden()
                .toggleStyle(.switch)
                .controlSize(.mini)
        }
    }

    private var defaultMicOptionLabel: String {
        if let active = state.activeMicName, !active.isEmpty {
            return "跟随系统默认 (\(active))"
        }
        return "跟随系统默认"
    }

    private func formatWindowOption(_ win: WindowInfo) -> String {
        let app = win.appName.trimmingCharacters(in: .whitespacesAndNewlines)
        let title = win.title.trimmingCharacters(in: .whitespacesAndNewlines)
        let combined: String
        if !app.isEmpty && !title.isEmpty && app.lowercased() != title.lowercased() {
            combined = "\(app) · \(title)"
        } else {
            combined = title.isEmpty ? app : title
        }
        if combined.count > 30 {
            return String(combined.prefix(30)) + "…"
        }
        return combined
    }

    private func triggerStartRecording(forceNew: Bool) {
        let mode = state.defaultMode
        let dispId: UInt32? = (mode == "display" && state.selectedDisplayId != 0) ? state.selectedDisplayId : nil
        let winId: UInt32? = (mode == "window" && state.selectedWindowId != 0) ? state.selectedWindowId : nil
        let micUid: String? = state.selectedMicUid.isEmpty ? nil : state.selectedMicUid
        actions.onStartRecording(mode, dispId, winId, micUid, forceNew)
    }

    private var startButtonTitle: String {
        if state.isBusyAction {
            return "正在启动捕获..."
        }
        if state.hasWaitingRejoin && state.defaultMode == "tencent_app" {
            return "续接上一场腾讯会议"
        }
        switch state.defaultMode {
        case "display":
            return "开始录制所选屏幕"
        case "window":
            return "开始录制所选窗口"
        default:
            return "开始录制腾讯会议"
        }
    }

    private var tencentStatusText: String {
        if state.tencentInCall {
            if let win = state.tencentActiveWindow, !win.isEmpty {
                return "正在通话 · \(win)"
            }
            return "检测到腾讯会议通话中"
        }
        if state.tencentRunning {
            if let win = state.tencentActiveWindow, !win.isEmpty {
                return "已检测到窗口：\(win)"
            }
            return "腾讯会议运行中（未入会）"
        }
        return "等待打开腾讯会议"
    }

    // MARK: - Recent 3 Meetings

    private var recentMeetingsCard: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("最近会议")
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(.secondary)
                .padding(.horizontal, 2)

            VStack(spacing: 4) {
                ForEach(state.recentMeetings.prefix(3)) { item in
                    Button {
                        actions.onOpenMeeting(item.id)
                    } label: {
                        HStack(spacing: 8) {
                            if item.isProcessing {
                                MiniProgressRing(progress: Double(item.progress) / 100.0)
                                    .frame(width: 14, height: 14)
                            } else if item.isWaitingRejoin {
                                Circle()
                                    .fill(Color.orange)
                                    .frame(width: 6, height: 6)
                                    .padding(.horizontal, 4)
                            } else {
                                Circle()
                                    .fill(item.stage == "failed" ? Color.red : Color.green.opacity(0.85))
                                    .frame(width: 6, height: 6)
                                    .padding(.horizontal, 4)
                            }

                            Text(item.title)
                                .font(.system(size: 12))
                                .foregroundStyle(.primary)
                                .lineLimit(1)

                            if item.partCount > 1 {
                                Text("\(item.partCount)段")
                                    .font(.system(size: 9.5, weight: .medium))
                                    .foregroundStyle(.secondary)
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 1)
                                    .background(Color.primary.opacity(0.06), in: Capsule())
                            }

                            Spacer(minLength: 6)

                            Text(item.isWaitingRejoin ? "等待续接" : (item.isProcessing ? "\(item.progress)%" : formatShortDuration(item.durationSeconds)))
                                .font(.system(size: 11))
                                .monospacedDigit()
                                .foregroundStyle(item.isWaitingRejoin ? .orange : .secondary)

                            Image(systemName: "chevron.right")
                                .font(.system(size: 9.5, weight: .semibold))
                                .foregroundStyle(.tertiary)
                        }
                        .padding(.horizontal, 8)
                        .padding(.vertical, 6)
                        .background(Color.primary.opacity(0.03), in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    // MARK: - Footer

    private var footerBar: some View {
        HStack(spacing: 8) {
            Button(action: actions.onOpenDashboard) {
                Label("工作台", systemImage: "macwindow")
                    .font(.system(size: 11.5))
            }
            .buttonStyle(.plain)
            .foregroundStyle(.secondary)

            Spacer()

            Button(action: actions.onOpenFolder) {
                Label("目录", systemImage: "folder")
                    .font(.system(size: 11.5))
            }
            .buttonStyle(.plain)
            .foregroundStyle(.secondary)

            Spacer()

            Button(action: actions.onQuitApp) {
                Label("退出", systemImage: "power")
                    .font(.system(size: 11.5))
            }
            .buttonStyle(.plain)
            .foregroundStyle(.secondary)
        }
        .padding(.horizontal, 2)
    }

    private func formatDuration(_ sec: Double) -> String {
        CaptureEngine.formatElapsedDuration(sec)
    }

    private func formatCountdown(_ sec: Int) -> String {
        let clamped = max(0, sec)
        let mins = clamped / 60
        let secs = clamped % 60
        return String(format: "%02d:%02d", mins, secs)
    }

    private func formatShortDuration(_ sec: Double) -> String {
        let total = max(0, Int(sec))
        if total == 0 { return "--:--" }
        let mins = total / 60
        let secs = total % 60
        if mins >= 60 {
            return String(format: "%dh%02dm", mins / 60, mins % 60)
        }
        return String(format: "%02d:%02d", mins, secs)
    }
}

private struct DualWaveformCanvas: View {
    let micSamples: [Float]
    let remoteSamples: [Float]

    var body: some View {
        Canvas { ctx, size in
            let midY = size.height / 2.0
            let count = max(micSamples.count, remoteSamples.count)
            guard count > 0 else { return }

            // Center baseline
            var baseline = Path()
            baseline.move(to: CGPoint(x: 0, y: midY))
            baseline.addLine(to: CGPoint(x: size.width, y: midY))
            ctx.stroke(baseline, with: .color(.primary.opacity(0.10)), lineWidth: 0.75)

            let step = size.width / CGFloat(count)
            let barW = max(1.5, step - 2.0)
            let maxHalfH = midY - 3.0

            for i in 0..<count {
                let x = CGFloat(i) * step + (step - barW) / 2.0
                let mVal = CGFloat(min(1.0, max(0.0, i < micSamples.count ? micSamples[i] : 0)))
                let rVal = CGFloat(min(1.0, max(0.0, i < remoteSamples.count ? remoteSamples[i] : 0)))

                let mH = max(2.0, mVal * maxHalfH)
                let mRect = CGRect(x: x, y: midY - mH - 1.0, width: barW, height: mH)
                ctx.fill(
                    Path(roundedRect: mRect, cornerRadius: barW / 2.0),
                    with: .color(Color(red: 0.06, green: 0.73, blue: 0.51).opacity(0.35 + 0.65 * mVal))
                )

                let rH = max(2.0, rVal * maxHalfH)
                let rRect = CGRect(x: x, y: midY + 1.0, width: barW, height: rH)
                ctx.fill(
                    Path(roundedRect: rRect, cornerRadius: barW / 2.0),
                    with: .color(Color(red: 0.15, green: 0.45, blue: 0.96).opacity(0.35 + 0.65 * rVal))
                )
            }
        }
    }
}

private struct MicTestLevelBar: View {
    let level: Float
    let peak: Float

    var body: some View {
        GeometryReader { geo in
            let w = max(1, geo.size.width)
            let clampedLvl = CGFloat(min(1.0, max(0.0, level)))
            let clampedPeak = CGFloat(min(1.0, max(0.0, peak)))
            ZStack(alignment: .leading) {
                Capsule()
                    .fill(Color.primary.opacity(0.09))
                Capsule()
                    .fill(
                        LinearGradient(
                            colors: [.green, .yellow, .orange, .red],
                            startPoint: .leading,
                            endPoint: .trailing
                        )
                    )
                    .frame(width: max(4, w * clampedLvl))
                    .animation(.linear(duration: 0.05), value: level)

                if clampedPeak > 0.04 {
                    RoundedRectangle(cornerRadius: 1)
                        .fill(Color.primary.opacity(0.65))
                        .frame(width: 2, height: geo.size.height)
                        .offset(x: min(w - 2, max(0, w * clampedPeak - 1)))
                }
            }
        }
    }
}

private struct MiniProgressRing: View {
    let progress: Double

    var body: some View {
        ZStack {
            Circle()
                .stroke(Color.primary.opacity(0.14), lineWidth: 2.2)
            Circle()
                .trim(from: 0, to: CGFloat(max(0.05, min(1.0, progress))))
                .stroke(Color.accentColor, style: StrokeStyle(lineWidth: 2.2, lineCap: .round))
                .rotationEffect(.degrees(-90))
        }
    }
}
