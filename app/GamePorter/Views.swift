import AppKit
import SwiftUI

struct ContentView: View {
    @ObservedObject var model: ConversionModel

    var body: some View {
        Group {
            switch model.screen {
            case .setup:
                SetupView(model: model)
            case .running:
                RunningView(model: model)
            case .result:
                if let result = model.result { ResultView(model: model, result: result) }
            }
        }
        .frame(minWidth: 560, minHeight: 500)
    }
}

// MARK: - Choosing folders

struct SetupView: View {
    @ObservedObject var model: ConversionModel

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 4) {
                Text("Turn a Windows game into a Mac app").font(.title2.bold())
                Text("Choose the Windows game and where to save the Mac version. "
                     + "You can also drag the game folder into this window.")
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding([.horizontal, .top], 20)

            Form {
                Section {
                    FolderRow(title: "Windows game", placeholder: "The folder with the game's .exe file",
                              url: model.gameFolder, highlighted: model.isDropTarget, choose: model.chooseGameFolder)
                    FolderRow(title: "Save to", placeholder: "Where the Mac app will be created",
                              url: model.outputFolder, highlighted: false, choose: model.chooseOutputFolder)
                }
                if model.gameFolder != nil { RequirementsSection(model: model) }
                Section {
                    Toggle(isOn: $model.bootTest) {
                        Text("Test-start the game after converting (a window opens for a few seconds)")
                        Text("It runs protected, so it can't change your saves.")
                    }
                    .toggleStyle(.checkbox)
                }
                if let notice = model.notice {
                    Section {
                        Label(notice, systemImage: "info.circle").foregroundStyle(.secondary)
                    }
                }
            }
            .formStyle(.grouped)

            Divider()
            HStack {
                Spacer()
                Button(model.isConvertingWithOverride ? "Convert Anyway" : "Convert", action: model.convert)
                    .keyboardShortcut(.defaultAction)
                    .disabled(!model.canConvert)
            }
            .padding()
        }
        .dropDestination(for: URL.self) { urls, _ in
            guard let url = urls.first, url.isFileURL else { return false }
            model.setGameFolder(url)
            return true
        } isTargeted: { model.isDropTarget = $0 }
    }
}

struct FolderRow: View {
    let title: String
    let placeholder: String
    let url: URL?
    let highlighted: Bool
    let choose: () -> Void

    var body: some View {
        HStack(spacing: 10) {
            Group {
                if let url {
                    Image(nsImage: NSWorkspace.shared.icon(forFile: url.path)).resizable()
                } else {
                    Image(systemName: "folder").font(.title2).foregroundStyle(.secondary)
                }
            }
            .frame(width: 28, height: 28)
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                Text(url.map { ($0.path as NSString).abbreviatingWithTildeInPath } ?? placeholder)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help(url?.path ?? "")
            }
            Spacer()
            Button("Choose…", action: choose)
        }
        .padding(4)
        .background(RoundedRectangle(cornerRadius: 6).stroke(Color.accentColor, lineWidth: highlighted ? 2 : 0))
    }
}

// MARK: - What the game needs

/// The preflight checklist for the chosen game.
struct RequirementsSection: View {
    @ObservedObject var model: ConversionModel

    var body: some View {
        Section {
            packageStatus  // first, so it is in view next to the package that was just added
            switch model.preflightState {
            case .idle:
                EmptyView()
            case .checking:
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Checking what this game needs…").foregroundStyle(.secondary)
                }
            case .unavailable:
                Text("This version of the converter can't check what a game needs first. You can still convert it.")
                    .foregroundStyle(.secondary)
            case .failed(let message):
                Label(message, systemImage: "xmark.octagon.fill")
                    .foregroundStyle(.red)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            case .loaded(let preflight):
                ForEach(preflight.blockingItems) { RequirementRow(model: model, requirement: $0) }
                let warnings = preflight.warningItems
                if warnings.count >= 3 {
                    let allPlugins = warnings.allSatisfy { $0.kind == "plugin" }
                    DisclosureGroup {
                        ForEach(warnings) { RequirementRow(model: model, requirement: $0) }
                    } label: {
                        HStack(spacing: 8) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(.yellow)
                                .frame(width: 16)
                                .accessibilityLabel("warning")
                            Text(allPlugins
                                 ? "\(warnings.count) unknown Windows plug-ins (features using them may not work)"
                                 : "\(warnings.count) warnings")
                        }
                    }
                } else {
                    ForEach(warnings) { RequirementRow(model: model, requirement: $0) }
                }
                ForEach(preflight.readyItems) { RequirementRow(model: model, requirement: $0) }
                let helpers = preflight.optionalHelpers
                if !helpers.isEmpty {
                    DisclosureGroup("\(helpers.count) optional Windows helper\(helpers.count == 1 ? "" : "s") (not needed)") {
                        ForEach(helpers) { RequirementRow(model: model, requirement: $0) }
                    }
                    .foregroundStyle(.secondary)
                }
            }
            if case .loaded(let preflight) = model.preflightState, !preflight.ok, preflight.canOverride {
                Toggle(isOn: $model.allowMissingPackages) {
                    Text("Convert anyway without missing or unsupported packages")
                    Text("Features that need them (such as sound or Steam) won't work in the Mac app.")
                }
                .toggleStyle(.checkbox)
            }
        } header: {
            HStack(alignment: .firstTextBaseline) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Requirements")
                    if case .loaded(let preflight) = model.preflightState {
                        Text(preflight.game.summary)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                    }
                }
                Spacer()
                Button("Re-check", action: model.recheck)
                    .controlSize(.small)
                    .disabled(model.preflightState == .checking || model.isImportingPackage)
            }
        }
    }

    /// How adding a package went.
    @ViewBuilder private var packageStatus: some View {
        if model.isImportingPackage {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("Adding the package…").font(.caption).foregroundStyle(.secondary)
            }
        } else if let notice = model.packageNotice {
            Label(notice, systemImage: "checkmark.circle.fill").font(.caption).foregroundStyle(.green)
        } else if let error = model.packageError {
            Label(error, systemImage: "exclamationmark.triangle.fill")
                .font(.caption)
                .foregroundStyle(.red)
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

struct RequirementRow: View {
    @ObservedObject var model: ConversionModel
    let requirement: PreflightRequirement

    static func icon(for status: PreflightRequirement.Status) -> (symbol: String, tint: Color) {
        switch status {
        case .ready: return ("checkmark.circle.fill", .green)
        case .missing: return ("arrow.down.circle.fill", .orange)
        case .unsupported: return ("xmark.octagon.fill", .red)
        case .warning: return ("exclamationmark.triangle.fill", .yellow)
        case .optional: return ("minus.circle", .secondary)
        }
    }

    var body: some View {
        let icon = Self.icon(for: requirement.status)
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: icon.symbol)
                .foregroundStyle(icon.tint)
                .frame(width: 16)
                .accessibilityLabel(requirement.status.rawValue)
            VStack(alignment: .leading, spacing: 3) {
                Text(requirement.name).fontWeight(.semibold).foregroundStyle(.primary)
                Text(requirement.summary).foregroundStyle(.secondary)
                if let detail = requirement.detail {
                    Text(detail).font(.caption).foregroundStyle(.secondary)
                }
                if let action = requirement.action, requirement.status == .missing || action.alwaysShown {
                    Text(action.instructions).font(.caption).padding(.top, 2)
                    buttons(for: action)
                }
            }
            .textSelection(.enabled)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    @ViewBuilder private func buttons(for action: PreflightAction) -> some View {
        if action.url != nil || action.canImport {
            HStack {
                if let url = action.url { Button("Download…") { model.openURL(url) } }
                if action.canImport {
                    Button(action.label) { model.importPackage(for: action) }.disabled(model.isImportingPackage)
                }
            }
            .controlSize(.small)
            .padding(.top, 2)
        }
    }
}

// MARK: - Converting

struct RunningView: View {
    @ObservedObject var model: ConversionModel

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Converting \(model.gameName)…").font(.title2.bold())
            ProgressView(value: model.progress)
            Text(model.status)
                .foregroundStyle(.secondary)
                .lineLimit(2)
            HStack {
                Spacer()
                Button(model.isStopping ? "Stopping…" : "Cancel", action: model.cancel)
                    .keyboardShortcut(.cancelAction)
                    .disabled(model.isStopping)
            }
            DetailsLog(lines: model.log)
            Spacer(minLength: 0)
        }
        .padding(20)
    }
}

/// The converter's own messages, hidden until asked for.
struct DetailsLog: View {
    let lines: [String]
    @AppStorage("showDetails") private var isExpanded = false

    var body: some View {
        DisclosureGroup("Details", isExpanded: $isExpanded) {
            ScrollViewReader { proxy in
                ScrollView {
                    Text(lines.joined(separator: "\n"))
                        .font(.system(.caption, design: .monospaced))
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(8)
                    Color.clear.frame(height: 1).id("end")
                }
                .frame(minHeight: 120, maxHeight: 220)
                .background(Color(nsColor: .textBackgroundColor))
                .clipShape(RoundedRectangle(cornerRadius: 6))
                .onAppear { proxy.scrollTo("end", anchor: .bottom) }
                .onChange(of: lines.count) { _ in proxy.scrollTo("end", anchor: .bottom) }
            }
            .padding(.top, 6)
        }
    }
}

// MARK: - Result

struct ResultView: View {
    @ObservedObject var model: ConversionModel
    let result: ConversionResult

    /// Built and every check that ran passed: a green check. Built but a check failed (`attention`), or
    /// unsupported: an orange warning. Failed: red.
    static func icon(for result: ConversionResult) -> (symbol: String, tint: Color) {
        switch result.outcome {
        case .built where result.attention: return ("exclamationmark.triangle.fill", .orange)
        case .built: return ("checkmark.circle.fill", .green)
        case .unsupported: return ("exclamationmark.triangle.fill", .orange)
        case .failed, .cancelled: return ("xmark.octagon.fill", .red)
        }
    }

    private var symbol: String { Self.icon(for: result).symbol }
    private var tint: Color { Self.icon(for: result).tint }

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    HStack(alignment: .top, spacing: 14) {
                        Image(systemName: symbol).font(.system(size: 34)).foregroundStyle(tint)
                        VStack(alignment: .leading, spacing: 6) {
                            Text(result.headline).font(.title2.bold())
                            if result.outcome == .built && !result.message.isEmpty {
                                Text(result.message).foregroundStyle(.secondary)
                            }
                        }
                        .fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)
                    }
                    if result.outcome != .built && !result.message.isEmpty {
                        Text(result.message)
                            .font(.title3)
                            .textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                            .padding(12)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(tint.opacity(0.12), in: RoundedRectangle(cornerRadius: 8))
                    }
                    BulletList(title: "What we did", items: result.whatWeDid)
                    CheckList(checks: result.checks)
                    BulletList(title: "What's missing", items: result.whatsMissing)
                    BulletList(title: "Next steps", items: result.nextSteps)
                    BulletList(title: "Warnings", items: result.warnings)
                    DetailsLog(lines: model.log)
                }
                .padding(20)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            Divider()
            HStack {
                Button("Convert Another Game", action: model.startOver)
                Spacer()
                if result.reportMD != nil { Button("Show Report", action: model.showReport) }
                if result.outcome == .built { Button("Show in Finder", action: model.showInFinder) }
                if result.app != nil {
                    Button("Open Game", action: model.openGame).keyboardShortcut(.defaultAction)
                }
            }
            .padding()
        }
    }
}

struct BulletList: View {
    let title: String
    let items: [String]

    var body: some View {
        if !items.isEmpty {
            VStack(alignment: .leading, spacing: 6) {
                Text(title).font(.headline)
                ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text("•").foregroundStyle(.secondary)
                        Text(item).fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            .textSelection(.enabled)
        }
    }
}

/// "Checks on this Mac": what the converter checked after building (or could not check, or was told to skip).
struct CheckList: View {
    let checks: [ConverterCheck]

    var body: some View {
        if !checks.isEmpty {
            VStack(alignment: .leading, spacing: 6) {
                Text("Checks on this Mac").font(.headline)
                ForEach(Array(checks.enumerated()), id: \.offset) { _, check in
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        mark(check.state)
                        Text(check.message.isEmpty ? "\(check.name): \(check.state.rawValue)" : check.message)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            .textSelection(.enabled)
        }
    }

    private func mark(_ state: ConverterCheck.State) -> some View {
        let (symbol, tint): (String, Color) = switch state {
        case .passed: ("checkmark.circle.fill", .green)
        case .failed: ("exclamationmark.triangle.fill", .orange)
        case .unavailable, .skipped: ("minus.circle", .secondary)
        }
        return Image(systemName: symbol).foregroundStyle(tint).accessibilityLabel(state.rawValue)
    }
}
