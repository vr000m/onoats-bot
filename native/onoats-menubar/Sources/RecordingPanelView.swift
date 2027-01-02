import AppKit
import SwiftUI

/// The primary, fixed-width recording surface. RecorderModel remains the sole
/// owner of lifecycle routing; this view only presents its authoritative state.
struct RecordingPanelView: View {
    @ObservedObject var model: RecorderModel
    @ObservedObject var launch: LaunchState
    @ObservedObject var setup: SetupModel
    let showSettings: () -> Void

    private enum FocusTarget: Hashable {
        case seminar, primary, flush, settings, appUpdate
    }

    @FocusState private var focus: FocusTarget?
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var grainBounce = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            header
            Divider()
            statusSection
            warningSection
            appUpdateNotices
            setupButton
            directoryDisclosure
            controls
        }
        .padding(16)
        .onAppear {
            focus = initialFocus
            model.refreshAudioDevices()
        }
        .onChange(of: isRunning) { _, running in
            if running && !reduceMotion { grainBounce.toggle() }
        }
    }

    @ViewBuilder
    private var appUpdateNotices: some View {
        let updates = model.updates
        if let version = updates.offeredVersion {
            Button("Onoats \(version) is available") { updates.checkForUpdates() }
                .focused($focus, equals: .appUpdate)
                .disabled(!updates.canCheck)
        }
        if let move = updates.moveNotice { appUpdateCaption(move) }
        if let duplicate = updates.duplicateNotice { appUpdateCaption(duplicate) }
        if let blocker = model.updateRestartBlocker { appUpdateCaption(blocker) }
    }

    private func appUpdateCaption(_ notice: String) -> some View {
        Text(notice)
            .font(.caption)
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
    }

    private var header: some View {
        let motionAllowed = !reduceMotion
        return HStack(spacing: 10) {
            OatsMarkView()
                .frame(width: 32, height: 32)
                .keyframeAnimator(initialValue: CGFloat.zero, trigger: grainBounce) { mark, lift in
                    mark.offset(y: motionAllowed ? lift : 0)
                } keyframes: { _ in
                    LinearKeyframe(-3, duration: 0.12)
                    CubicKeyframe(0, duration: 0.22)
                }
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 0) {
                Text("Oats").font(.headline)
                Text("Organized Transcript System")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Oats - Organized Transcript System")
            Spacer()
            Button(action: showSettings) {
                PanelIcon(name: "gearshape")
            }
            .buttonStyle(.plain)
            .focused($focus, equals: .settings)
            .accessibilityLabel("Settings")
            .help("Open Onoats settings and diagnostics")
        }
    }

    @ViewBuilder
    private var statusSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 7) {
                Circle()
                    .fill(statusColour)
                    .frame(width: 7, height: 7)
                    .accessibilityHidden(true)
                Text(statusTitle)
                    .font(.title3.weight(.semibold))
                    .accessibilityAddTraits(.isHeader)
                Spacer()
                if let start = model.startTime, isRunning {
                    Text(start, style: .timer)
                        .font(.system(.callout, design: .monospaced).weight(.medium))
                        .foregroundStyle(.secondary)
                        .accessibilityLabel("Recording elapsed time")
                }
            }

            if case .running(ours: false) = model.displayState {
                Text("Recording started outside the menu bar")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            if case .failed(let reason, let detail) = model.displayState {
                Text(model.seminarConfigurationFailure
                    ? "Seminar needs 'seminars' in config.toml [categories]"
                    : "Last session failed: \(reason)")
                    .font(.callout.weight(.medium))
                if !model.seminarConfigurationFailure, let detail, !detail.isEmpty {
                    Text(detail).font(.caption).foregroundStyle(.secondary)
                }
            }

            if isRunning {
                categoryBadge
                activityRows
                sttRow
                transcriptRow
            }
        }
    }

    @ViewBuilder
    private var categoryBadge: some View {
        if model.categoryForDisplay == RecorderModel.seminarCategory {
            Label("Seminar", systemImage: "lock.fill")
                .font(.caption.weight(.semibold))
                .padding(.horizontal, 8).padding(.vertical, 4)
                .background(.quaternary, in: Capsule())
                .accessibilityLabel("Seminar category locked")
        } else if model.categoryUnavailable {
            Label("Category unavailable", systemImage: "questionmark.circle")
                .font(.caption).foregroundStyle(.secondary)
        }
    }

    private var activityRows: some View {
        VStack(spacing: 6) {
            activityRow("Me", activity: model.meActivity)
            activityRow("Them", activity: model.themActivity)
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Audio activity")
    }

    private func activityRow(_ label: String, activity: UiTelemetryActivity?) -> some View {
        HStack(spacing: 8) {
            Text(label).font(.callout).frame(width: 38, alignment: .leading)
            if let activity, model.telemetryAvailable {
                ProgressView(value: activity.level, total: 1)
                    .progressViewStyle(.linear)
                    .tint(.teal)
                Text(activity.level > 0 ? "Signal" : "Silent")
                    .font(.caption).foregroundStyle(.secondary)
                    .frame(width: 67, alignment: .trailing)
            } else {
                ProgressView(value: 0, total: 1)
                    .progressViewStyle(.linear).opacity(0.45)
                Text(model.telemetryAvailable ? "No signal" : "Unavailable")
                    .font(.caption).foregroundStyle(.secondary)
                    .frame(width: 67, alignment: .trailing)
            }
        }
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder
    private var sttRow: some View {
        VStack(alignment: .leading, spacing: 3) {
            Divider()
            HStack(spacing: 6) {
                Text("STT").fixedSize()
                Spacer(minLength: 4)
                Circle().fill(sttColour).frame(width: 6, height: 6)
                    .accessibilityHidden(true)
                Text(sttSummary).multilineTextAlignment(.trailing)
            }
            .font(.callout)
            if let aggregate = model.aggregateStt, aggregate != .ready, sttWaiting == nil {
                if let me = model.meStt { sttDetail("Me", me) }
                if let them = model.themStt { sttDetail("Them", them) }
            }
        }
        .accessibilityElement(children: .combine)
    }

    private func sttDetail(_ label: String, _ branch: UiTelemetrySttBranch) -> some View {
        Text("\(label): \(branch.state.rawValue)\(branch.detail.map { " — \($0)" } ?? "")")
            .font(.caption).foregroundStyle(.secondary)
            .lineLimit(2)
    }

    @ViewBuilder
    private var transcriptRow: some View {
        if model.transcriptPreviewEnabled, let preview = model.transcriptPreview {
            let label = transcriptDisplayLabel(
                source: preview.source, speakerLabel: preview.speakerLabel)
            Text("\(label): \(preview.text)")
                .font(.caption)
                .lineLimit(1)
                .truncationMode(.tail)
                .accessibilityLabel("Latest transcript preview")
        }
    }

    @ViewBuilder
    private var warningSection: some View {
        let warnings = warningMessages
        if !warnings.isEmpty {
            VStack(alignment: .leading, spacing: 7) {
                CappedHeight(limit: 128) {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 5) {
                            ForEach(Array(warnings.enumerated()), id: \.offset) { _, warning in
                                ForEach(Array(hintCaptionLines(warning).enumerated()), id: \.offset) { i, line in
                                    Text(i == 0 ? "⚠ \(line)" : "   \(line)")
                                        .font(.caption)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                            }
                        }
                    }
                }

                HStack {
                    if model.canOpenLogForCurrentSurface {
                        Button("Open Log") { model.openLog() }
                    } else if case .running(ours: false) = model.displayState {
                        Text("Log not captured (started outside the menu bar)")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if model.seminarConfigurationFailure {
                        Button("Open Config") { model.openConfig() }
                    }
                }
            }
            .padding(9)
            .background(Color.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 8))
            .accessibilityElement(children: .contain)
        }
    }

    @ViewBuilder
    private var setupButton: some View {
        if !isActive, let action = SetupAction(setup) {
            Button(action.title) {
                if action.opensSettings { showSettings() } else { setup.open() }
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .frame(maxWidth: .infinity)
        }
    }

    @ViewBuilder
    private var directoryDisclosure: some View {
        if let active = model.activeDataDirDisplay,
           active != model.nextDataDirDisplay {
            VStack(alignment: .leading, spacing: 2) {
                Text("Recording to: \(active)")
                Text("Next recording: \(model.nextDataDirDisplay)")
            }
            .font(.caption).foregroundStyle(.secondary)
            .textSelection(.enabled)
        }
    }

    @ViewBuilder
    private var controls: some View {
        switch model.displayState {
        case .stopped, .failed:
            HStack(spacing: 10) {
                Image(systemName: "person.2")
                    .foregroundStyle(.secondary)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Seminar").font(.callout.weight(.semibold))
                    Text("Applies to the next recording")
                        .font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                Toggle(isOn: $model.seminarMode) { EmptyView() }
                    .labelsHidden()
                    .toggleStyle(.switch)
                    .focused($focus, equals: .seminar)
                    .accessibilityLabel("Seminar")
                    .accessibilityHint("Applies to the next recording only")
            }
            .padding(.vertical, 5)
            Button("Start Recording", systemImage: "record.circle") {
                if !launch.isQuitPending { model.start() }
            }
                .buttonStyle(PanelActionStyle(action: .start))
                .frame(maxWidth: .infinity)
                .focused($focus, equals: .primary)
                .keyboardShortcut(.defaultAction)
                .disabled(!model.canStart)
                .disabled(launch.isQuitPending)
                .help(model.startRefusal?.message
                      ?? (!model.cliAvailable ? "CLI unavailable; see Settings, Diagnostics"
                          : model.canStart ? "Start recording" : "Finishing previous recording"))
        case .running(let ours):
            HStack(spacing: 10) {
                Button("Flush") { model.flush() }
                    .buttonStyle(.bordered)
                    .controlSize(.large)
                    .focused($focus, equals: .flush)
                    .disabled(!model.cliAvailable)
                    .help("Rotate the current transcript and keep recording")
                Spacer(minLength: 12)
                Button("Stop Recording", systemImage: "stop.fill") {
                    if ours { model.stop() } else { model.stopExternal() }
                }
                .buttonStyle(PanelActionStyle(action: .stop))
                .focused($focus, equals: .primary)
                .keyboardShortcut(.defaultAction)
                .disabled(model.stopRequested || (!ours && !model.cliAvailable))
                .help("Stop recording and drain pending transcripts")
            }
        case .starting:
            if model.automaticRecoveryActive {
                Button("Cancel Recovery") { model.cancelAutomaticRecovery() }
                    .buttonStyle(.borderedProminent).controlSize(.large)
                    .frame(maxWidth: .infinity)
                    .focused($focus, equals: .primary)
                    .help("Cancel the automatic fresh-generation restart")
            } else if model.canCancelStart {
                Button("Cancel") { model.stop() }
                    .buttonStyle(.borderedProminent).controlSize(.large)
                    .frame(maxWidth: .infinity)
                    .focused($focus, equals: .primary)
                    .help("Stop waiting and do not record")
            } else {
                Button("Starting…") {}
                    .buttonStyle(.borderedProminent).controlSize(.large)
                    .frame(maxWidth: .infinity).disabled(true)
            }
        case .stopping:
            Button("Stopping and draining…") {}
                .buttonStyle(.borderedProminent).controlSize(.large)
                .frame(maxWidth: .infinity).disabled(true)
        }
    }

    private var initialFocus: FocusTarget {
        switch model.displayState {
        case .stopped, .failed: return .seminar
        case .running: return .primary
        case .starting, .stopping: return .settings
        }
    }

    private var isRunning: Bool {
        if case .running = model.displayState { return true }
        return false
    }

    private var warningMessages: [String] {
        var values: [String] = []
        if let micWarning = model.panelMicAccessWarning { values.append(micWarning) }
        if let warning = model.warning, !warning.isEmpty { values.append(warning) }
        if let detail = model.prestartDetail, !detail.isEmpty { values.append(detail) }
        if case .running(ours: false) = model.displayState, !model.cliAvailable {
            values.append("This app cannot stop this recording. Stop it where you started it.")
        }
        if !isActive {
            if let refusal = model.startRefusal, refusal != .checking {
                values.append(refusal.message)
            }
            values += model.startNotices
        }
        if model.schemaDrift { values.append("Status file schema drift — update onoats / this app") }
        if let note = model.flushNote, !note.isEmpty { values.append(note) }
        if let hint = launch.loginItemHint, !hint.isEmpty { values.append(hint) }
        if model.seminarConfigurationFailure {
            values.append("Seminar configuration needs attention")
        } else if case .failed = model.displayState, model.canOpenLogForCurrentSurface {
            values.append("The app-owned recorder exited unexpectedly")
        }
        return values
    }

    /// The panel shows a recorder instead of the Start button.
    private var isActive: Bool {
        switch model.displayState {
        case .stopped, .failed: return false
        case .starting, .running, .stopping: return true
        }
    }

    private var statusTitle: String {
        switch model.displayState {
        case .stopped:
            switch model.startRefusal {
            case .checking?: return "Checking…"
            case .some: return "Not ready to record"
            case nil: return model.cliAvailable ? "Ready to record" : "Recorder unavailable"
            }
        case .starting: return model.automaticRecoveryActive ? "Recovering…" : "Starting…"
        case .running: return model.stopRequested ? "Stopping (draining)…" : "Recording"
        case .stopping: return "Stopping (draining)…"
        case .failed: return "Recording failed"
        }
    }

    private var statusColour: Color {
        switch model.displayState {
        case .running: return model.warning == nil ? .red : .orange
        case .starting, .stopping: return .orange
        case .failed: return .red
        case .stopped:
            return model.cliAvailable ? .secondary : .orange
        }
    }

    private var sttWaiting: String? {
        sttWaitingForSpeech(me: model.meStt?.state, them: model.themStt?.state)
    }

    private var sttSummary: String {
        guard let state = model.aggregateStt else {
            return model.sttLabel.map { "\($0) — status unavailable" } ?? "Status unavailable"
        }
        if let waiting = sttWaiting { return waiting }
        if state == .unknown {
            return "status not reported (\(model.sttLabel ?? model.sttService))"
        }
        return state.rawValue.capitalized
    }

    private var sttColour: Color {
        switch model.aggregateStt {
        case .ready: return .green
        case .failed: return .red
        case .recovering, .starting: return .orange
        case .unknown, .none: return .secondary
        }
    }
}

/// Crops the standalone grain-wave mark out of the canonical header export so
/// transparent wordmark bounds never participate in panel layout.
private struct OatsMarkView: View {
    private static let mark: NSImage? = {
        guard let source = NSImage(named: NSImage.Name("OnoatsHeader")),
              let image = source.cgImage(forProposedRect: nil, context: nil, hints: nil)
        else { return nil }
        let side = image.height
        guard let crop = image.cropping(to: CGRect(x: 0, y: 0, width: side, height: side))
        else { return nil }
        return NSImage(
            cgImage: crop, size: NSSize(width: CGFloat(side), height: CGFloat(side)))
    }()

    @ViewBuilder
    var body: some View {
        if let mark = Self.mark {
            Image(nsImage: mark)
                .resizable()
                .scaledToFit()
        } else {
            Image(systemName: "waveform")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(Color.accentColor)
        }
    }
}
