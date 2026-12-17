import AppKit
import Combine
import UniformTypeIdentifiers

/// What the check of the chosen game (`gameport.preflight`) has found so far.
enum PreflightState: Equatable {
    case idle  // no game chosen
    case checking
    case loaded(PreflightResult)
    case unavailable  // an older converter without the check: it converts as before
    case failed(String)  // this folder can't be used, or the check itself failed
}

/// State of the window: folder choices, the running conversion, and its result.
@MainActor
final class ConversionModel: ObservableObject {
    enum Screen { case setup, running, result }

    @Published var gameFolder: URL? {
        didSet {
            Self.remember(gameFolder, key: "gameFolder")
            allowMissingPackages = false
            recheck()
        }
    }
    @Published var outputFolder: URL? { didSet { Self.remember(outputFolder, key: "outputFolder") } }
    /// Test-start the converted game once, protected, after converting (off: `--no-boot-test`).
    @Published var bootTest = true { didSet { UserDefaults.standard.set(bootTest, forKey: "bootTest") } }
    @Published private(set) var screen = Screen.setup
    @Published private(set) var progress = 0.0
    @Published private(set) var status = ""
    @Published private(set) var isStopping = false
    @Published private(set) var log: [String] = []
    @Published private(set) var result: ConversionResult?
    @Published private(set) var notice: String?
    @Published var isDropTarget = false  // a folder is being dragged over the window

    @Published private(set) var preflightState = PreflightState.idle
    /// Convert without the packages that are missing or have no Mac version (`--allow-missing-packages`).
    @Published var allowMissingPackages = false
    @Published private(set) var packageNotice: String?  // a package was just added
    @Published private(set) var packageError: String?  // a package could not be added
    @Published private(set) var isImportingPackage = false

    private let runner = ConverterRunner()
    private var preflightTask: Task<Void, Never>?
    private var lastStage = ""

    init() {
        gameFolder = Self.recall("gameFolder")
        outputFolder = Self.recall("outputFolder")
        bootTest = UserDefaults.standard.object(forKey: "bootTest") as? Bool ?? true
        NotificationCenter.default.addObserver(forName: NSApplication.willTerminateNotification, object: nil,
                                               queue: nil) { [runner] _ in runner.stopNow() }
        refreshPreflight()  // didSet doesn't run in init
    }

    var canConvert: Bool {
        guard gameFolder != nil, outputFolder != nil, !isImportingPackage else { return false }
        switch preflightState {
        case .loaded(let preflight): return preflight.ok || isConvertingWithOverride
        case .unavailable: return true
        case .idle, .checking, .failed: return false
        }
    }

    /// Convert would leave out the packages this game needs, as the user asked.
    var isConvertingWithOverride: Bool {
        guard case .loaded(let preflight) = preflightState else { return false }
        return !preflight.ok && preflight.canOverride && allowMissingPackages
    }

    var gameName: String { gameFolder?.lastPathComponent ?? "the game" }

    // MARK: Choosing folders

    /// A dropped or chosen .exe stands for the folder that holds it.
    func setGameFolder(_ url: URL) {
        gameFolder = url.pathExtension.lowercased() == "exe" ? url.deletingLastPathComponent() : url
        notice = nil
    }

    func chooseGameFolder() {
        if let url = Self.pickFolder(message: "Choose the Windows game folder: the one with the game's .exe file "
                                         + "and its _Data folder.", near: gameFolder) {
            setGameFolder(url)
        }
    }

    func chooseOutputFolder() {
        if let url = Self.pickFolder(message: "Choose where to save the Mac version of the game.",
                                     near: outputFolder) {
            outputFolder = url
            notice = nil
        }
    }

    // MARK: What the game needs

    /// Checks the chosen game again, for example after installing Unity.
    func recheck() {
        packageNotice = nil
        packageError = nil
        refreshPreflight()
    }

    /// Checks the chosen game; a check that is still running is stopped and its answer ignored.
    func refreshPreflight() {
        preflightTask?.cancel()
        guard let game = gameFolder else {
            preflightState = .idle
            return
        }
        preflightState = .checking
        preflightTask = Task { [weak self, runner] in
            let state: PreflightState
            do {
                state = .loaded(try await runner.preflight(input: game))
            } catch PreflightError.unavailable {
                state = .unavailable
            } catch {
                state = .failed(error.localizedDescription)
            }
            guard !Task.isCancelled, let self else { return }
            self.preflightState = state
            // The choice goes away with its checkbox, so it can't come back unseen.
            if case .loaded(let preflight) = state, !preflight.ok, preflight.canOverride { return }
            self.allowMissingPackages = false
        }
    }

    /// Asks for the downloaded package and adds it.
    func importPackage(for action: PreflightAction) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.treatsFilePackagesAsDirectories = false  // a .bundle is chosen as one item
        panel.allowsMultipleSelection = false
        if !action.acceptExtensions.isEmpty {
            panel.allowedContentTypes = Self.contentTypes(for: action.acceptExtensions)
            panel.message = "Choose the package you downloaded ("
                + action.acceptExtensions.map { ".\($0)" }.joined(separator: ", ") + ")."
        }
        panel.prompt = "Add"
        panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        if panel.runModal() == .OK, let url = panel.url { importPackage(kind: action.kind, from: url) }
    }

    func importPackage(kind: String, from url: URL) {
        guard !isImportingPackage else { return }
        isImportingPackage = true
        packageNotice = nil
        packageError = nil
        Task {
            defer { isImportingPackage = false }
            do {
                let added = try await runner.installPackage(kind: kind, source: url)
                packageNotice = "Added \(added.source ?? url.lastPathComponent)."
                packageError = nil
                refreshPreflight()
            } catch {
                packageNotice = nil
                packageError = error.localizedDescription
            }
        }
    }

    /// The types an open panel has to allow for these file name extensions. Each extension is looked up twice: as a
    /// file (.unitypackage, .dylib) and as a folder shown as one item, because "bundle" on its own gives a made-up
    /// file type that real .bundle packages don't have.
    static func contentTypes(for extensions: [String]) -> [UTType] {
        extensions.flatMap { name in
            [UTType(filenameExtension: name), UTType(filenameExtension: name, conformingTo: .package)].compactMap { $0 }
        }
    }

    func openURL(_ urlString: String) {
        if let url = URL(string: urlString) { NSWorkspace.shared.open(url) }
    }

    // MARK: Running

    func convert() {
        guard canConvert, let game = gameFolder, let output = outputFolder, screen != .running else { return }
        screen = .running
        progress = 0
        status = "Starting…"
        isStopping = false
        log = []
        lastStage = ""
        result = nil
        notice = nil
        Task {
            var collector = ResultCollector()
            do {
                for try await event in runner.run(input: game, output: output, bootTest: bootTest,
                                                        allowMissingPackages: allowMissingPackages) {
                    collector.add(event)
                    apply(event)
                }
            } catch {
                finish(.couldNotStart(error))
                return
            }
            finish(collector.result ?? ConversionResult(outcome: .failed, headline: "The conversion stopped "
                                                            + "unexpectedly", message: ""))
        }
    }

    func cancel() {
        isStopping = true
        status = "Stopping…"
        runner.cancel()
    }

    private func apply(_ event: ConverterEvent) {
        switch event {
        case let .stage(name, message, value):
            progress = value
            if !isStopping { status = message }
            if name != lastStage { appendLog("▸ \(message)") }  // one log line per stage, not per file
            lastStage = name
        case .check(let check):
            appendLog("\(check.mark) Check \(check.name) \(check.state.rawValue): \(check.message)")
        case .warning(let text):
            appendLog("Warning: \(text)")
        case .log(let line), .stderr(let line):
            appendLog(line)
        case .done, .exited:
            break
        }
    }

    private func appendLog(_ line: String) {
        log.append(line)
        if log.count > 5000 { log.removeFirst(1000) }
    }

    private func finish(_ result: ConversionResult) {
        if result.outcome == .cancelled {
            notice = result.message.isEmpty ? "\(result.headline)." : "\(result.headline). \(result.message)"
            screen = .setup
        } else {
            self.result = result
            screen = .result
        }
    }

    func startOver() {
        result = nil
        screen = .setup
    }

    // MARK: Result actions

    /// Opens the app, unless the real game already has saves here: then it asks first (see OpenGamePlan).
    func openGame() {
        guard let result, let app = result.app else { return }
        guard case .askAboutSaves(let testMode)? = result.openGamePlan else {
            NSWorkspace.shared.open(app)
            return
        }
        let response = Self.savesAlert(for: result).runModal()
        switch (testMode, response) {
        case (_?, .alertFirstButtonReturn):
            do { try playInTestMode() } catch { NSAlert(error: error).runModal() }
        case (_?, .alertSecondButtonReturn), (nil, .alertFirstButtonReturn):
            NSWorkspace.shared.open(app)
        default:  // Cancel
            break
        }
    }

    /// The question Open Game asks when saves exist: Play in Test Mode (the default, when there is a test mode),
    /// Play With My Saves, Cancel.
    static func savesAlert(for result: ConversionResult) -> NSAlert {
        let alert = NSAlert()
        alert.alertStyle = .warning
        (alert.messageText, alert.informativeText) = result.savesQuestion
        if result.testMode != nil { alert.addButton(withTitle: "Play in Test Mode") }  // the first button is the default
        let mySaves = alert.addButton(withTitle: "Play With My Saves")
        alert.addButton(withTitle: "Cancel")  // a button titled Cancel also answers Escape
        if result.testMode == nil { mySaves.keyEquivalent = "" }  // Return must not risk the saves
        return alert
    }

    /// Starts the game through its protected test-mode launcher, which keeps the real saves out of reach.
    func playInTestMode() throws {
        guard let command = result?.testMode else { return }
        try TestMode.launch(command)
    }

    func showReport() {
        guard let report = result?.reportMD else { return }
        if NSWorkspace.shared.urlForApplication(toOpen: report) != nil {
            NSWorkspace.shared.open(report)
        } else {  // no app claims .md files on this Mac
            NSWorkspace.shared.open([report], withApplicationAt: URL(fileURLWithPath: "/System/Applications/TextEdit.app"),
                                    configuration: NSWorkspace.OpenConfiguration())
        }
    }

    func showInFinder() {
        let target = result?.app ?? result?.reportMD ?? outputFolder
        if let target { NSWorkspace.shared.activateFileViewerSelecting([target]) }
    }

    // MARK: Helpers

    private static func pickFolder(message: String, near folder: URL?) -> URL? {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        panel.message = message
        panel.prompt = "Choose"
        panel.directoryURL = folder?.deletingLastPathComponent()
        return panel.runModal() == .OK ? panel.url : nil
    }

    private static func remember(_ url: URL?, key: String) {
        UserDefaults.standard.set(url?.path, forKey: key)
    }

    private static func recall(_ key: String) -> URL? {
        var isFolder: ObjCBool = false
        guard let path = UserDefaults.standard.string(forKey: key),
              FileManager.default.fileExists(atPath: path, isDirectory: &isFolder), isFolder.boolValue else { return nil }
        return URL(fileURLWithPath: path)
    }
}
