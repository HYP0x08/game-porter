import Foundation

/// Runs the Python converter (`python3 -m gameport.convert … --progress-json`) and streams what it reports, and asks
/// its preflight check (`python3 -m gameport.preflight … --json`) what a game needs first.
/// Foundation only, so the app window and the headless mode share it.

/// One thing the converter reported, in the order it happened. `.exited` always comes last.
enum ConverterEvent: Sendable {
    case stage(name: String, message: String, progress: Double)
    case check(ConverterCheck)
    case warning(String)
    case done(ConverterDone)
    case log(String)  // a stdout line that is not a known JSON event
    case stderr(String)
    case exited(code: Int32, cancelled: Bool)
}

/// One check the converter ran on this Mac after building the app (or could not run, or was told to skip).
struct ConverterCheck: Sendable, Equatable {
    enum State: String, Sendable { case passed, failed, unavailable, skipped }

    var name: String  // "shaders" or "boot"
    var state: State
    var message: String

    /// For plain-text output: passed ✓, failed ⚠, unavailable or skipped –.
    var mark: String {
        switch state {
        case .passed: return "✓"
        case .failed: return "⚠"
        case .unavailable, .skipped: return "–"
        }
    }
}

struct ConverterDone: Sendable {
    var result: String  // "built", "unsupported" or "failed"
    var headline: String
    var message: String
    var app: String?
    var reportMD: String?
    var reportJSON: String?
    // From M4 on; an older converter sends none of these, which reads as "nothing was checked".
    var evidence: String?  // "boot-tested" or "built" for a built app
    var attention = false  // a check failed
    var existingSaves: [String] = []  // display paths (with ~) of saves the real game already has on this Mac
    var testMode: String?  // the protected test-mode launcher (.command) next to the app
}

enum RunnerError: LocalizedError {
    case noPython
    case noConverter(String?)

    var errorDescription: String? {
        switch self {
        case .noPython:
            return "Game Porter needs Python 3.10 or newer. Install it from python.org or with Homebrew "
                + "(brew install python), then try again."
        case .noConverter(let override?):
            return "The converter was not found at \(override) (set by GAMEPORT_CONVERTER_PATH)."
        case .noConverter(nil):
            return "The converter files could not be found. Rebuild Game Porter with app/build_app.sh."
        }
    }
}

final class ConverterRunner: @unchecked Sendable {
    static let pythonCandidates = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
    /// Cancel first sends SIGINT so Python can unwind and clean up, then SIGTERM after this many seconds.
    static let stopGrace: TimeInterval = 5

    private let lock = NSLock()
    private var process: Process?
    private var cancelRequested = false

    /// Starts one conversion. Throws (through the stream) only if the converter could not be started.
    /// `bootTest: false` asks the converter to skip test-starting the game (`--no-boot-test`).
    /// `allowMissingPackages: true` converts without the packages the game needs but this Mac doesn't have, or that
    /// have no Mac version (`--allow-missing-packages`).
    func run(input: URL, output: URL, bootTest: Bool = true,
             allowMissingPackages: Bool = false) -> AsyncThrowingStream<ConverterEvent, Error> {
        lock.withLock { cancelRequested = false }
        return AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    try await self.execute(input: input, output: output, bootTest: bootTest,
                                           allowMissingPackages: allowMissingPackages, continuation)
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { termination in
                if case .cancelled = termination {
                    task.cancel()
                    self.cancel()
                }
            }
        }
    }

    /// Asks the running converter to stop (SIGINT, unless the caller knows it already got one); forces it after
    /// `stopGrace` seconds.
    func cancel(interrupt: Bool = true) {
        let running: Process? = lock.withLock {
            cancelRequested = true
            return process
        }
        guard let running, running.isRunning else { return }
        if interrupt { running.interrupt() }
        DispatchQueue.global().asyncAfter(deadline: .now() + Self.stopGrace) {
            if running.isRunning { running.terminate() }
        }
    }

    /// Stops the converter at once, for when the app quits.
    func stopNow() {
        lock.withLock { process }?.terminate()
    }

    private func execute(input: URL, output: URL, bootTest: Bool, allowMissingPackages: Bool,
                         _ continuation: AsyncThrowingStream<ConverterEvent, Error>.Continuation) async throws {
        let process = Process()
        process.executableURL = try Self.findPython()
        let converter = try Self.findConverter()
        process.currentDirectoryURL = converter
        process.arguments = ["-m", "gameport.convert", input.path, output.path, "--progress-json"]
            + (bootTest ? [] : ["--no-boot-test"])
            + (allowMissingPackages ? ["--allow-missing-packages"] : [])
        process.environment = Self.environment(converter: converter)
        process.standardInput = FileHandle.nullDevice
        let out = Pipe(), err = Pipe()
        process.standardOutput = out
        process.standardError = err
        let exited = AsyncStream<Void> { stream in process.terminationHandler = { _ in stream.finish() } }

        try lock.withLock {
            try process.run()
            self.process = process
            if cancelRequested { process.interrupt() }  // Cancel was pressed while we were still starting
        }
        async let stdoutDone: Void = Self.forEachLine(out.fileHandleForReading) { continuation.yield(Self.parse($0)) }
        async let stderrDone: Void = Self.forEachLine(err.fileHandleForReading) { continuation.yield(.stderr($0)) }
        for await _ in exited {}
        await stdoutDone
        await stderrDone

        let cancelled = lock.withLock {
            self.process = nil
            return cancelRequested
        }
        let status = process.terminationStatus
        let code = process.terminationReason == .uncaughtSignal ? 128 + status : status
        continuation.yield(.exited(code: code, cancelled: cancelled))
    }

    // MARK: Preflight

    /// Checks what a game needs before converting it. Cancelling the calling task stops the check.
    /// Throws `.invalid` when the folder can't be used, `.unavailable` when the converter has no preflight check.
    func preflight(input: URL) async throws -> PreflightResult {
        let answer = try await runPreflight([input.path])
        if answer.status == 0 || answer.status == 1,
           let result = try? PreflightResult.decoder.decode(PreflightResult.self, from: answer.stdout) {
            return result
        }
        if let failure = try? PreflightResult.decoder.decode(PreflightFailure.self, from: answer.stdout) {
            throw PreflightError.invalid(failure.error)
        }
        throw PreflightError.failed(Self.unreadable("The check of this game didn't finish", answer))
    }

    /// Adds a downloaded Mac package ("steam" or "fmod") to where conversions look for it.
    func installPackage(kind: String, source: URL) async throws -> PreflightInstallResult {
        let answer = try await runPreflight(["--install-package", kind, source.path])
        if answer.status == 0,
           let result = try? PreflightResult.decoder.decode(PreflightInstallResult.self, from: answer.stdout), result.ok {
            return result
        }
        if let failure = try? PreflightResult.decoder.decode(PreflightFailure.self, from: answer.stdout) {
            throw PreflightError.failed(failure.error)
        }
        throw PreflightError.failed(Self.unreadable("\(source.lastPathComponent) could not be added", answer))
    }

    private typealias PreflightAnswer = (status: Int32, stdout: Data, stderr: Data)

    private func runPreflight(_ arguments: [String]) async throws -> PreflightAnswer {
        let converter = try Self.findConverter()
        guard FileManager.default.fileExists(atPath: converter.appendingPathComponent("gameport/preflight.py").path) else {
            throw PreflightError.unavailable
        }
        let process = Process()
        process.executableURL = try Self.findPython()
        process.currentDirectoryURL = converter
        process.arguments = ["-m", "gameport.preflight"] + arguments + ["--json"]
        process.environment = Self.environment(converter: converter)
        process.standardInput = FileHandle.nullDevice
        let out = Pipe(), err = Pipe()
        process.standardOutput = out
        process.standardError = err
        let exited = AsyncStream<Void> { stream in process.terminationHandler = { _ in stream.finish() } }

        return try await withTaskCancellationHandler {
            try lock.withLock {  // either this sees the cancellation, or onCancel sees the running process
                try Task.checkCancellation()
                try process.run()
            }
            async let stdout = Self.readAll(out.fileHandleForReading)
            async let stderr = Self.readAll(err.fileHandleForReading)
            let output = await (stdout, stderr)
            for await _ in exited {}
            process.waitUntilExit()  // a cancelled task leaves the loop above before the process has ended
            try Task.checkCancellation()
            return (process.terminationStatus, output.0, output.1)
        } onCancel: {
            lock.withLock {
                guard process.isRunning else { return }
                process.interrupt()  // like Cancel: lets Python delete its temporary folder
                DispatchQueue.global().asyncAfter(deadline: .now() + Self.stopGrace) {
                    if process.isRunning { process.terminate() }
                }
            }
        }
    }

    /// The pipe's whole content, read on its own thread (see forEachLine).
    private static func readAll(_ handle: FileHandle) async -> Data {
        await withCheckedContinuation { (finished: CheckedContinuation<Data, Never>) in
            Thread.detachNewThread { finished.resume(returning: handle.readDataToEndOfFile()) }
        }
    }

    /// The message for an answer that isn't the JSON it should be, such as a crash: with the last line of stderr.
    private static func unreadable(_ what: String, _ answer: PreflightAnswer) -> String {
        let lastLine = String(decoding: answer.stderr, as: UTF8.self).split(whereSeparator: \.isNewline).last
        return "\(what) (exit code \(answer.status))" + (lastLine.map { ": \($0)" } ?? ".")
    }

    // MARK: Helpers

    /// Calls `body` with each non-empty line as soon as it arrives, until end of file. Each pipe gets its own
    /// thread: FileHandle.bytes runs all reads one after another, so stdout events waited for the next stderr line.
    private static func forEachLine(_ handle: FileHandle, _ body: @escaping @Sendable (String) -> Void) async {
        await withCheckedContinuation { (finished: CheckedContinuation<Void, Never>) in
            Thread.detachNewThread {
                let fd = handle.fileDescriptor
                var pending = Data(), chunk = [UInt8](repeating: 0, count: 65536)
                func emit(_ bytes: Data) {
                    var line = String(decoding: bytes, as: UTF8.self)
                    if line.hasSuffix("\r") { line.removeLast() }
                    if !line.isEmpty { body(line) }
                }
                while true {
                    let n = read(fd, &chunk, chunk.count)
                    if n < 0 && errno == EINTR { continue }
                    if n <= 0 { break }
                    pending.append(contentsOf: chunk[0..<n])
                    while let newline = pending.firstIndex(of: 0x0A) {
                        emit(pending[pending.startIndex..<newline])
                        pending.removeSubrange(pending.startIndex...newline)
                    }
                }
                if !pending.isEmpty { emit(pending) }
                finished.resume()
            }
        }
    }

    /// Decodes one stdout line; anything that is not a known event is kept as a log line.
    static func parse(_ line: String) -> ConverterEvent {
        struct Raw: Decodable {
            var event: String
            var stage, message, result, headline, app, reportMd, reportJson: String?
            var progress: Double?
            var name, state, evidence, testMode: String?  // check events, and done from M4 on
            var attention: Bool?
            var existingSaves: [String]?
        }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard line.hasPrefix("{"), let raw = try? decoder.decode(Raw.self, from: Data(line.utf8)) else {
            return .log(line)
        }
        switch raw.event {
        case "stage":
            return .stage(name: raw.stage ?? "", message: raw.message ?? "",
                          progress: min(max(raw.progress ?? 0, 0), 1))
        case "check":  // a state this app doesn't know yet is shown as neutral, like "unavailable"
            return .check(ConverterCheck(name: raw.name ?? "", state: .init(rawValue: raw.state ?? "") ?? .unavailable,
                                         message: raw.message ?? ""))
        case "warning":
            return .warning(raw.message ?? "")
        case "done":
            return .done(ConverterDone(result: raw.result ?? "failed", headline: raw.headline ?? "",
                                       message: raw.message ?? "", app: raw.app,
                                       reportMD: raw.reportMd, reportJSON: raw.reportJson, evidence: raw.evidence,
                                       attention: raw.attention ?? false, existingSaves: raw.existingSaves ?? [],
                                       testMode: raw.testMode))
        default:
            return .log(line)
        }
    }

    /// The first python3 that is 3.10 or newer. Fixed paths, because apps opened from Finder have no shell PATH.
    static func findPython() throws -> URL {
        for path in pythonCandidates where FileManager.default.isExecutableFile(atPath: path) {
            let check = Process()
            check.executableURL = URL(fileURLWithPath: path)
            check.arguments = ["-c", "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"]
            check.standardOutput = FileHandle.nullDevice
            check.standardError = FileHandle.nullDevice
            guard (try? check.run()) != nil else { continue }
            check.waitUntilExit()
            if check.terminationReason == .exit && check.terminationStatus == 0 {
                return URL(fileURLWithPath: path)
            }
        }
        throw RunnerError.noPython
    }

    /// The converter inside a standalone app (build_app.sh --bundle).
    static func bundledConverter(_ bundle: Bundle) -> URL {
        bundle.bundleURL.appendingPathComponent("Contents/Resources/converter")
    }

    /// The folder holding `gameport/`: GAMEPORT_CONVERTER_PATH (tests), then the one inside a standalone app, then
    /// the Info.plist key of a development build, then a search near the app (in case the repo was moved).
    static func findConverter(bundle: Bundle = .main) throws -> URL {
        let isConverter = { (dir: URL) in
            FileManager.default.fileExists(atPath: dir.appendingPathComponent("gameport/convert.py").path)
        }
        if let override = ProcessInfo.processInfo.environment["GAMEPORT_CONVERTER_PATH"], !override.isEmpty {
            let dir = URL(fileURLWithPath: override)
            guard isConverter(dir) else { throw RunnerError.noConverter(override) }
            return dir
        }
        var candidates = [bundledConverter(bundle)]
        if let path = bundle.object(forInfoDictionaryKey: "GamePortConverterPath") as? String {
            candidates.append(URL(fileURLWithPath: path))
        }
        var dir = bundle.bundleURL
        for _ in 0..<4 {
            dir.deleteLastPathComponent()
            candidates.append(dir.appendingPathComponent("converter"))
        }
        guard let found = candidates.first(where: isConverter) else { throw RunnerError.noConverter(nil) }
        return found
    }

    /// The same environment whether started from Finder or Terminal: unbuffered UTF-8 output, a fixed PATH
    /// (the converter calls codesign by name) and no inherited PYTHON* settings.
    /// The converter inside a standalone app also gets that app's helper programs and a data folder it can write to;
    /// GAMEPORT_* settings that are already there win.
    static func environment(converter: URL, bundle: Bundle = .main) -> [String: String] {
        var env = ProcessInfo.processInfo.environment.filter { !$0.key.hasPrefix("PYTHON") }
        env["PYTHONUNBUFFERED"] = "1"  // events must arrive as they happen, not when a pipe buffer fills
        env["PYTHONIOENCODING"] = "utf-8"
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        guard converter.standardizedFileURL.path == bundledConverter(bundle).standardizedFileURL.path else { return env }

        env["PYTHONDONTWRITEBYTECODE"] = "1"  // a __pycache__ inside the app would break its signature
        func setDefault(_ key: String, _ path: String) {
            if (env[key] ?? "").isEmpty { env[key] = path }
        }
        if let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first {
            setDefault("GAMEPORT_DATA_DIR", support.appendingPathComponent("Game Porter").path)
        }
        let resources = converter.deletingLastPathComponent()
        for (key, name) in [("GAMEPORT_HLSLCC", "hlslcc_cli"), ("GAMEPORT_METALCHECK", "metalcheck"),
                            ("GAMEPORT_LAUNCHER", "gameport-launcher")] {
            let tool = resources.appendingPathComponent("bin/\(name)").path
            if FileManager.default.isExecutableFile(atPath: tool) { setDefault(key, tool) }
        }
        let pydeps = resources.appendingPathComponent("pydeps").path
        if FileManager.default.fileExists(atPath: pydeps) { setDefault("GAMEPORT_LIFT_PYTHONPATH", pydeps) }
        return env
    }
}

/// The converter's test-mode launcher (`<Name>-test-mode/Play <Name> in test mode.command`). It starts the converted
/// game protected (its own home folder and a sandbox profile), so the game can't read or change the real game's
/// saves. The launcher writes its own log into `<Name>-test-mode/logs/`.
enum TestMode {
    static func launch(_ command: URL) throws {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/zsh")
        process.arguments = [command.path]
        process.currentDirectoryURL = command.deletingLastPathComponent()
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"  // the same whether Game Porter was started from Finder or not
        process.environment = env
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        // Not waited for: the game keeps running if Game Porter quits. Process starts it in its own process group
        // and reaps it when it ends.
        try process.run()
    }
}
