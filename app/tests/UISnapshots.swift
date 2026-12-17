import AppKit
import SwiftUI
import UniformTypeIdentifiers

/// Drives the window's ConversionModel through real runs of the stub converter and renders each screen to a
/// PNG, with no window server needed. Built from the app's sources (minus its entry point) by run_tests.sh.
///   UISnapshots <game folder> <output root> <png folder>      exit 0 if every run ends in the expected state
@main
enum UISnapshots {
    static var pngFolder = ""
    static var failures = 0

    @MainActor static func main() {
        let args = CommandLine.arguments
        pngFolder = args[3]
        UserDefaults.standard.removePersistentDomain(forName: ProcessInfo.processInfo.processName)
        UserDefaults.standard.set(true, forKey: "showDetails")  // render the log expanded
        setenv("GAMEPORT_PREFLIGHT_STUB", "ready", 1)
        let model = ConversionModel()
        check("ui-preflight-idle", model.preflightState == .idle && !model.canConvert, "no game chosen: nothing to check")
        check("ui-boot-test-default-on", model.bootTest, "bootTest \(model.bootTest)")
        model.gameFolder = URL(fileURLWithPath: args[1])
        model.outputFolder = URL(fileURLWithPath: "\(args[2])/ui-unused")
        check("ui-preflight-checking", model.preflightState == .checking && !model.canConvert, "Convert waits for the check")
        render(SetupView(model: model), "1-setup-checking")
        let ready = settle(model)
        check("ui-preflight-ready", ready?.ok == true && model.canConvert && ready?.optionalHelpers.count == 1
                  && ready?.checklist.map(\.id) == ["unity", "hlslcc"]
                  && ready?.game.summary == "Stub Game · Unity 2022.3.38f1 · Mono", ready?.game.summary ?? "no result")
        model.outputFolder = nil
        check("ui-preflight-needs-output", !model.canConvert, "ready, but no folder to save to")
        render(SetupView(model: model), "1-setup-empty-output")

        let runs: [(String, ConversionResult.Outcome)] = [("built", .built), ("unsupported", .unsupported),
                                                          ("failed", .failed), ("crash", .failed),
                                                          ("boot-tested", .built), ("check-failed", .built),
                                                          ("existing-saves", .built)]
        for (mode, expected) in runs {
            let result = convert(model, mode, output: "\(args[2])/ui-\(mode)", setupSnapshot: mode == "built")
            check("ui-\(mode)", result?.outcome == expected, "\(result?.outcome.rawValue ?? "no result"): "
                      + (result?.headline ?? ""))
            if let result {
                render(ResultView(model: model, result: result), "3-result-\(mode)")
                if mode == "built" || mode == "check-failed" {
                    render(ResultView(model: model, result: result), "3-result-\(mode)-dark", dark: true)
                }
                checkChecks(mode, result, output: "\(args[2])/ui-\(mode)")
                if mode == "existing-saves" { checkSaves(model, result) }
            }
            model.startOver()
        }

        // The checkbox: off passes --no-boot-test, and the choice is remembered like the folders.
        model.bootTest = false
        render(SetupView(model: model), "1-setup-no-boot-test")
        let skipped = convert(model, "boot-tested", output: "\(args[2])/ui-no-boot-test")
        let argv = (try? String(contentsOfFile: "\(args[2])/ui-no-boot-test/stub.argv", encoding: .utf8)) ?? ""
        check("ui-checkbox-off-passes-no-boot-test", argv.split(separator: "\n").contains("--no-boot-test")
                  && skipped?.checks.last == ConverterCheck(name: "boot", state: .skipped, message: "The game was not "
                                                            + "test-started (turned off).") && skipped?.evidence == "built",
              argv.split(separator: "\n").joined(separator: " "))
        check("ui-checkbox-remembered", ConversionModel().bootTest == false, "a new window starts with it off")
        let reopened = ConversionModel()
        check("ui-preflight-on-launch", settle(reopened)?.ok == true && reopened.gameFolder == model.gameFolder,
              "the remembered game is checked when the window opens")
        model.bootTest = true
        model.startOver()
        checkOpenGamePlans()
        checkPreflight(model, game: URL(fileURLWithPath: args[1]), work: args[2])

        setenv("GAMEPORT_STUB", "slow", 1)
        model.outputFolder = URL(fileURLWithPath: "\(args[2])/ui-cancel")
        model.convert()
        RunLoop.main.run(until: Date(timeIntervalSinceNow: 1))
        model.cancel()
        let deadline = Date(timeIntervalSinceNow: 4)
        while model.screen == .running && Date() < deadline { RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.02)) }
        check("ui-cancel", model.screen == .setup && model.notice != nil, model.notice ?? "still running")
        render(SetupView(model: model), "4-setup-after-cancel")

        UserDefaults.standard.removePersistentDomain(forName: ProcessInfo.processInfo.processName)
        exit(failures == 0 ? 0 : 1)
    }

    /// Waits for the check of the chosen game; returns its result (nil when it failed or is unavailable).
    @discardableResult
    @MainActor static func settle(_ model: ConversionModel) -> PreflightResult? {
        wait { model.preflightState != .checking }
        if case .loaded(let result) = model.preflightState { return result }
        return nil
    }

    /// Runs the main loop until `done` or 10 s have passed.
    @discardableResult
    @MainActor static func wait(_ done: () -> Bool) -> Bool {
        let deadline = Date(timeIntervalSinceNow: 10)
        while !done() && Date() < deadline { RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.02)) }
        return done()
    }

    /// Chooses the game again, with the stub's check in this mode.
    @discardableResult
    @MainActor static func choose(_ model: ConversionModel, _ game: URL, _ mode: String) -> PreflightResult? {
        setenv("GAMEPORT_PREFLIGHT_STUB", mode, 1)
        model.setGameFolder(game)
        return settle(model)
    }

    /// What the game needs: each kind of answer, converting anyway, adding packages, and changing the folder while
    /// a check runs. Leaves the model with a game that is ready.
    @MainActor static func checkPreflight(_ model: ConversionModel, game: URL, work: String) {
        let output = "\(work)/ui-allow-missing"
        model.outputFolder = URL(fileURLWithPath: output)

        let missing = choose(model, game, "missing-packages")
        render(SetupView(model: model), "1-setup-preflight-missing", height: 980)
        render(SetupView(model: model), "1-setup-preflight-missing-dark", dark: true, height: 980)
        let blocked = !model.canConvert && !model.isConvertingWithOverride
        model.convert()  // does nothing while something is missing
        let ignored = model.screen == .setup
        model.allowMissingPackages = true
        check("ui-preflight-missing", missing?.canOverride == true && blocked && ignored && model.canConvert
                  && model.isConvertingWithOverride
                  && missing?.checklist.map(\.id) == ["fmod", "steam", "plugin:groundsdk", "unity", "hlslcc"]
                  && missing?.checklist.first?.action?.acceptExtensions == ["unitypackage", "bundle"],
              missing?.checklist.map(\.id).joined(separator: " ") ?? "no result")
        render(SetupView(model: model), "1-setup-preflight-missing-override", height: 980)
        let converted = convert(model, "built", output: output)
        let argv = ((try? String(contentsOfFile: "\(output)/stub.argv", encoding: .utf8)) ?? "").split(separator: "\n")
        let before = (try? String(contentsOfFile: "\(work)/ui-built/stub.argv", encoding: .utf8)) ?? ""
        check("ui-allow-missing-packages-argv", converted?.outcome == .built && argv.contains("--allow-missing-packages")
                  && !before.isEmpty && !before.contains("--allow-missing-packages"), argv.joined(separator: " "))
        model.startOver()

        // Choosing a game again forgets the choice.
        let unsupported = choose(model, game, "unsupported-plugin")
        check("ui-preflight-unsupported", unsupported?.canOverride == true && !model.allowMissingPackages
                  && !model.canConvert && unsupported?.checklist.first?.status == .unsupported,
              unsupported?.checklist.first?.summary ?? "no result")
        render(SetupView(model: model), "1-setup-preflight-unsupported", height: 640)

        let engine = choose(model, game, "engine-blocker")
        model.allowMissingPackages = true
        check("ui-preflight-engine-blocker", engine?.ok == false && !model.canConvert && !model.isConvertingWithOverride,
              engine?.blockers.first ?? "no result")
        render(SetupView(model: model), "1-setup-preflight-engine-blocker")

        choose(model, game, "invalid")
        check("ui-preflight-invalid", model.preflightState == .failed("No Unity game data found.") && !model.canConvert,
              "\(model.preflightState)")
        render(SetupView(model: model), "1-setup-preflight-invalid")

        choose(model, game, "crash")
        check("ui-preflight-crash", !model.canConvert && model.preflightState == .failed(
                  "The check of this game didn't finish (exit code 1): RuntimeError: stub preflight crash"),
              "\(model.preflightState)")

        checkImport(model, game: game, work: work)
        checkFolderChange(model, game: game, work: work)
        checkOlderConverter(model, work: work)
        checkContentTypes(work: work)
        checkUnknownStatus()
        choose(model, game, "ready")
    }

    @MainActor static func checkImport(_ model: ConversionModel, game: URL, work: String) {
        choose(model, game, "missing-packages")
        model.importPackage(kind: "fmod", from: URL(fileURLWithPath: "\(work)/bad.unitypackage"))
        let busy = model.isImportingPackage && !model.canConvert
        wait { !model.isImportingPackage }
        check("ui-import-bad-package", busy && model.packageError == "This file is not a valid package."
                  && model.packageNotice == nil, model.packageError ?? "no error")
        render(SetupView(model: model), "1-setup-package-error", height: 980)

        setenv("GAMEPORT_PREFLIGHT_STUB", "ready", 1)  // what the check finds once the package is there
        model.importPackage(kind: "fmod", from: URL(fileURLWithPath: "\(work)/fmodstudio20220.unitypackage"))
        wait { !model.isImportingPackage }
        let result = settle(model)
        check("ui-import-package", model.packageNotice == "Added fmodstudio20220.unitypackage." && model.packageError == nil
                  && result?.ok == true && model.canConvert, model.packageNotice ?? model.packageError ?? "no notice")
        render(SetupView(model: model), "1-setup-package-added", height: 640)
        choose(model, game, "ready")
        check("ui-import-notice-cleared", model.packageNotice == nil, "choosing a game clears the notice")
    }

    /// A folder chosen while the last one is still being checked: the first check is stopped, not just ignored.
    @MainActor static func checkFolderChange(_ model: ConversionModel, game: URL, work: String) {
        let pidFile = "\(work)/preflight.pid"
        setenv("GAMEPORT_PREFLIGHT_PID", pidFile, 1)
        setenv("GAMEPORT_PREFLIGHT_STUB", "slow", 1)
        model.setGameFolder(game)
        var pid: pid_t?
        wait {
            pid = (try? String(contentsOfFile: pidFile, encoding: .utf8)).flatMap { pid_t($0) }
            return pid != nil
        }
        choose(model, game, "engine-blocker")
        let stopped = wait { pid.map { kill($0, 0) != 0 } ?? false }
        let settled = model.preflightState
        RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.3))  // the stopped check must not change the answer
        var isEngineBlocker = false
        if case .loaded(let result) = settled { isEngineBlocker = result.requirements.map(\.id) == ["engine"] }
        check("ui-preflight-folder-change", stopped && isEngineBlocker && model.preflightState == settled,
              "first check stopped: \(stopped)")
    }

    /// A converter from before preflight.py: nothing is checked, and Convert works as before.
    @MainActor static func checkOlderConverter(_ model: ConversionModel, work: String) {
        let current = String(cString: getenv("GAMEPORT_CONVERTER_PATH"))
        let older = "\(work)/older-converter"
        try? FileManager.default.createDirectory(atPath: "\(older)/gameport", withIntermediateDirectories: true)
        try? FileManager.default.copyItem(atPath: "\(current)/gameport/convert.py", toPath: "\(older)/gameport/convert.py")
        setenv("GAMEPORT_CONVERTER_PATH", older, 1)
        model.recheck()
        settle(model)
        check("ui-preflight-unavailable", model.preflightState == .unavailable && model.canConvert, "\(model.preflightState)")
        setenv("GAMEPORT_CONVERTER_PATH", current, 1)
    }

    /// The open panel for packages lets each kind be chosen: real files, and a .bundle folder as one item.
    @MainActor static func checkContentTypes(work: String) {
        let folder = URL(fileURLWithPath: "\(work)/packages")
        try? FileManager.default.createDirectory(at: folder.appendingPathComponent("fmodstudio.bundle/Contents/MacOS"),
                                                 withIntermediateDirectories: true)
        for name in ["fmod.unitypackage", "libsteam_api.dylib", "notes.txt"] {
            try? Data("x".utf8).write(to: folder.appendingPathComponent(name))
        }
        let allowed = ConversionModel.contentTypes(for: ["unitypackage", "bundle", "dylib"])
        let selectable = ["fmod.unitypackage", "fmodstudio.bundle", "libsteam_api.dylib", "notes.txt"].filter { name in
            let values = try? folder.appendingPathComponent(name).resourceValues(forKeys: [.contentTypeKey, .isDirectoryKey,
                                                                                          .isPackageKey])
            guard let values, let type = values.contentType else { return false }
            return (values.isDirectory == false || values.isPackage == true) && allowed.contains { type.conforms(to: $0) }
        }
        check("ui-package-panel-types", selectable == ["fmod.unitypackage", "fmodstudio.bundle", "libsteam_api.dylib"],
              "selectable: " + selectable.joined(separator: " "))
    }

    /// A status from a newer converter doesn't break the list.
    static func checkUnknownStatus() {
        let json = """
            {"id": "x", "name": "X", "kind": "plugin", "status": "from-the-future", "blocking": false, "overridable": true,
             "summary": "", "detail": null, "version_needed": null, "files": [], "action": null}
            """
        let need = try? PreflightResult.decoder.decode(PreflightRequirement.self, from: Data(json.utf8))
        check("ui-preflight-unknown-status", need?.status == .warning, need?.status.rawValue ?? "not decoded")
    }

    /// One conversion through the window's model; returns its result (nil for cancelled or no result).
    @MainActor static func convert(_ model: ConversionModel, _ mode: String, output: String,
                                   setupSnapshot: Bool = false) -> ConversionResult? {
        setenv("GAMEPORT_STUB", mode, 1)
        model.outputFolder = URL(fileURLWithPath: output)
        if setupSnapshot { render(SetupView(model: model), "1-setup-ready") }
        model.convert()
        var sawProgress = false
        while model.screen == .running {
            RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.02))
            if setupSnapshot, !sawProgress, model.progress >= 0.5 {  // once, in the run after 1-setup-ready
                sawProgress = true
                render(RunningView(model: model), "2-running")
            }
        }
        if setupSnapshot { check("ui-running", sawProgress, "progress seen while running: \(sawProgress)") }
        return model.result
    }

    /// The checks on this Mac, the evidence state and the top icon, per stub mode (built is a pre-M4 converter).
    @MainActor static func checkChecks(_ mode: String, _ result: ConversionResult, output: String) {
        let states = result.checks.map { "\($0.name)=\($0.state.rawValue)" }.joined(separator: " ")
        let icon = ResultView.icon(for: result).symbol
        let detail = "checks [\(states)] evidence=\(result.evidence ?? "nil") attention=\(result.attention) icon=\(icon)"
        let green = "checkmark.circle.fill", warning = "exclamationmark.triangle.fill"
        switch mode {
        case "built":
            let argv = (try? String(contentsOfFile: "\(output)/stub.argv", encoding: .utf8)) ?? ""
            check("ui-old-done-event", result.checks.isEmpty && result.evidence == nil && !result.attention
                      && result.testMode == nil && result.existingSaves.isEmpty && icon == green
                      && result.openGamePlan == .openApp && !argv.contains("--no-boot-test"), detail)
        case "boot-tested":
            check("ui-checks-boot-tested", states == "shaders=passed boot=passed" && result.evidence == "boot-tested"
                      && !result.attention && icon == green && result.testMode != nil
                      && result.openGamePlan == .openApp, detail)
        case "check-failed":
            check("ui-checks-attention-icon", states == "shaders=passed boot=failed" && result.evidence == "built"
                      && result.attention && icon == warning, detail)
        case "existing-saves":
            check("ui-checks-unavailable", states == "shaders=unavailable boot=unavailable"
                      && result.evidence == "built" && !result.attention && icon == green, detail)
        default:
            break
        }
    }

    /// Open Game when the real game already has saves: the question asked, and test mode really starts the
    /// launcher (the stub's only writes logs/stub-launch.log).
    @MainActor static func checkSaves(_ model: ConversionModel, _ result: ConversionResult) {
        let (title, message) = result.savesQuestion
        check("ui-saves-plan", result.testMode != nil && result.openGamePlan == .askAboutSaves(testMode: result.testMode)
                  && title == "Stub Game already has saves on this Mac"
                  && message.contains("~/Library/Application Support/Stub Co/Stub Game")
                  && message.contains("~/Library/Preferences/unity.Stub Co.Stub Game.plist"), title)
        let alert = ConversionModel.savesAlert(for: result)
        let buttons = keys(alert)
        check("ui-saves-alert-buttons", buttons == "Play in Test Mode [return], Play With My Saves [none], Cancel [escape]",
              buttons)
        render(alert, "5-open-game-saves-alert")

        guard let command = result.testMode else { return }
        let marker = command.deletingLastPathComponent().appendingPathComponent("logs/stub-launch.log")
        var launched = false
        do {
            try model.playInTestMode()
            let deadline = Date(timeIntervalSinceNow: 5)
            while !launched && Date() < deadline {
                RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.05))
                launched = FileManager.default.fileExists(atPath: marker.path)
            }
        } catch {
            print("  \(error)")
        }
        let wrote = (try? String(contentsOf: marker, encoding: .utf8)) ?? ""
        check("ui-test-mode-launch", launched && wrote.contains(command.path), wrote.trimmingCharacters(in: .newlines))
    }

    /// The Open Game decision for results the stub doesn't produce.
    @MainActor static func checkOpenGamePlans() {
        let app = URL(fileURLWithPath: "/nowhere/Stub.app")
        var result = ConversionResult(outcome: .built, headline: "", message: "", app: app)
        let noSaves = result.openGamePlan
        result.existingSaves = ["~/Library/Application Support/Stub Co/Stub Game"]
        let noTestMode = result.openGamePlan  // saves but no launcher: still ask, without the test-mode choice
        let alert = ConversionModel.savesAlert(for: result)
        let buttons = keys(alert)
        result.app = nil
        check("ui-open-game-plans", noSaves == .openApp && noTestMode == .askAboutSaves(testMode: nil)
                  && buttons == "Play With My Saves [none], Cancel [escape]" && result.openGamePlan == nil
                  && alert.messageText == "Stub already has saves on this Mac", "\(alert.messageText): \(buttons)")
    }

    /// "Title [key], …" for an alert's buttons, e.g. "Cancel [escape]".
    @MainActor static func keys(_ alert: NSAlert) -> String {
        let names = ["\r": "return", "\u{1b}": "escape", "": "none"]
        return alert.buttons.map { "\($0.title) [\(names[$0.keyEquivalent] ?? $0.keyEquivalent)]" }
            .joined(separator: ", ")
    }

    static func check(_ name: String, _ ok: Bool, _ detail: String) {
        print("\(ok ? "PASS" : "FAIL") \(name) (\(detail))")
        if !ok { failures += 1 }
    }

    @MainActor static func render<V: View>(_ view: V, _ name: String, dark: Bool = false,
                                                height: CGFloat = 460) {
        // A window would paint this background; offscreen it must be added, or dark mode renders on white.
        let host = NSHostingView(rootView: view.frame(width: 600, height: height)
            .background(Color(nsColor: .windowBackgroundColor)))
        host.frame = NSRect(x: 0, y: 0, width: 600, height: height)
        host.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        host.layoutSubtreeIfNeeded()
        save(host, name)
    }

    /// An alert's panel, laid out as runModal would show it.
    @MainActor static func render(_ alert: NSAlert, _ name: String) {
        alert.layout()
        guard let view = alert.window.contentView else { return }
        view.appearance = NSAppearance(named: .aqua)
        save(view, name)
    }

    @MainActor static func save(_ view: NSView, _ name: String) {
        guard let rep = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return }
        view.cacheDisplay(in: view.bounds, to: rep)
        try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: "\(pngFolder)/\(name).png"))
    }
}
