import Foundation

/// `GamePorter --headless [--no-boot-test] [--allow-missing-packages] <Windows game folder> <output folder>`: one
/// conversion without any window.
/// Prints every event as it arrives, then the result, and exits with the converter's exit code
/// (128 + signal if it was stopped; 2 if it could not start; 64 for bad arguments).
enum Headless {
    static func run(_ arguments: [String]) -> Never {
        let bootTest = !arguments.contains("--no-boot-test")
        let allowMissingPackages = arguments.contains("--allow-missing-packages")
        let args = arguments.filter { $0 != "--no-boot-test" && $0 != "--allow-missing-packages" }
        guard args.count == 2 else {
            FileHandle.standardError.write(Data(("usage: GamePorter --headless [--no-boot-test] "
                                                 + "[--allow-missing-packages] <Windows game folder> <output folder>\n").utf8))
            exit(64)
        }
        setvbuf(stdout, nil, _IOLBF, 0)
        let runner = ConverterRunner()
        // SIGINT cancels like the Cancel button. A caught signal (unlike SIG_IGN) is reset to default in the
        // converter process, so Python still gets its KeyboardInterrupt. Process starts the converter in its own
        // process group, so Ctrl-C in a terminal reaches only us and is always passed on.
        signal(SIGINT) { _ in }
        let sigint = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        sigint.setEventHandler { runner.cancel() }
        sigint.resume()

        let input = URL(fileURLWithPath: args[0]).absoluteURL.standardizedFileURL
        let output = URL(fileURLWithPath: args[1]).absoluteURL.standardizedFileURL
        Task.detached {
            let start = Date()
            var collector = ResultCollector()
            do {
                for try await event in runner.run(input: input, output: output, bootTest: bootTest,
                                                        allowMissingPackages: allowMissingPackages) {
                    print(String(format: "%6.2fs  ", Date().timeIntervalSince(start)) + describe(event))
                    collector.add(event)
                }
            } catch {
                printResult(.couldNotStart(error))
                exit(2)
            }
            guard let result = collector.result else { exit(2) }
            printResult(result)
            exit(result.exitCode)
        }
        withExtendedLifetime(sigint) { dispatchMain() }
    }

    private static func describe(_ event: ConverterEvent) -> String {
        switch event {
        case let .stage(name, message, progress):
            return "stage    \(name) \(Int((progress * 100).rounded()))% \(message)"
        case .check(let check):
            return "check    \(check.name) \(check.state.rawValue): \(check.message)"
        case .warning(let text):
            return "warning  \(text)"
        case .done(let done):
            return "done     \(done.result): \(done.headline)"
                + (done.message.isEmpty ? "" : " | \(done.message)")
                + " | app=\(done.app ?? "-") report_md=\(done.reportMD ?? "-") report_json=\(done.reportJSON ?? "-")"
                + " | evidence=\(done.evidence ?? "-") attention=\(done.attention)"
                + " existing_saves=\(done.existingSaves.count) test_mode=\(done.testMode ?? "-")"
        case .log(let line):
            return "log      \(line)"
        case .stderr(let line):
            return "stderr   \(line)"
        case let .exited(code, cancelled):
            return "exited   code \(code)" + (cancelled ? " (cancelled)" : "")
        }
    }

    private static func printResult(_ result: ConversionResult) {
        print("result   \(result.outcome.rawValue)")
        print("headline \(result.headline)")
        if !result.message.isEmpty { print("message  \(result.message)") }
        // The evidence state as the converter reported it; an older converter reports none.
        if let evidence = result.evidence {
            print("evidence \(evidence)" + (result.attention ? " – needs attention: a check failed" : ""))
        }
        let checks = result.checks.map { "\($0.mark) \($0.name) \($0.state.rawValue): \($0.message)" }
        for (title, items) in [("what we did", result.whatWeDid), ("checks on this Mac", checks),
                               ("what's missing", result.whatsMissing), ("next steps", result.nextSteps),
                               ("warnings", result.warnings), ("existing saves", result.existingSaves)]
            where !items.isEmpty {
            print("\(title):")
            items.forEach { print("  - \($0)") }
        }
        if let app = result.app { print("app      \(app.path)") }
        if let report = result.reportMD { print("report   \(report.path)") }
        if let testMode = result.testMode { print("test mode \(testMode.path)") }
    }
}
