import Foundation

/// What the result screen (and headless mode) shows once a run is over.
struct ConversionResult {
    enum Outcome: String { case built, unsupported, failed, cancelled }

    var outcome: Outcome
    var headline: String
    var message: String
    var whatWeDid: [String] = []
    var whatsMissing: [String] = []
    var nextSteps: [String] = []
    var warnings: [String] = []
    var checks: [ConverterCheck] = []  // "Checks on this Mac", in the order they were reported
    var evidence: String?  // "boot-tested" or "built"; nil when the converter didn't say (before M4)
    var attention = false  // built, but a check failed
    var existingSaves: [String] = []
    var testMode: URL?
    var gameTitle: String?  // the game's own name, from report.json
    var app: URL?
    var reportMD: URL?
    var reportJSON: URL?
    var exitCode: Int32 = 2

    static func couldNotStart(_ error: Error) -> ConversionResult {
        ConversionResult(outcome: .failed, headline: "The conversion could not start",
                         message: error.localizedDescription)
    }
}

/// What Open Game does. The converted app keeps its saves where the real game does, so when the real game already
/// has saves on this Mac, Game Porter asks first and offers the protected test mode (when the converter made one).
enum OpenGamePlan: Equatable {
    case openApp
    case askAboutSaves(testMode: URL?)
}

extension ConversionResult {
    /// nil when there is no app to open.
    var openGamePlan: OpenGamePlan? {
        guard app != nil else { return nil }
        return existingSaves.isEmpty ? .openApp : .askAboutSaves(testMode: testMode)
    }

    /// The question Open Game asks when the real game already has saves on this Mac that this copy may use (the
    /// converter leaves them out when the test start showed that this copy saves in its own folder).
    var savesQuestion: (title: String, message: String) {
        let game = gameTitle ?? app?.deletingPathExtension().lastPathComponent ?? "This game"
        let found = existingSaves.joined(separator: "\n")
        let protected = testMode == nil ? "Back them up first if you want to keep them as they are."
            : "Test mode plays it with separate, empty saves and leaves yours as they are."
        return ("\(game) already has saves on this Mac",
                "Found:\n\(found)\n\nThis converted copy may use the same saves: opened normally, it could load "
                    + "them and change them as you play. \(protected)")
    }
}

/// `summary` (and the game's name) in the converter's report.json.
struct ReportSummary: Decodable {
    var status: String?
    var headline: String?
    var whatWeDid: [String]?
    var whatsMissing: [String]?
    var nextSteps: [String]?
    var product: String?  // from `profile`, not `summary`

    static func load(_ url: URL) -> ReportSummary? {
        struct Profile: Decodable { var product: String? }
        struct Report: Decodable { var summary: ReportSummary?; var profile: Profile? }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let data = try? Data(contentsOf: url), let report = try? decoder.decode(Report.self, from: data) else {
            return nil
        }
        var summary = report.summary ?? ReportSummary()
        summary.product = report.profile?.product
        return summary
    }
}

/// Folds the events of one run into a ConversionResult (available after `.exited`).
struct ResultCollector {
    private var done: ConverterDone?
    private var warnings: [String] = []
    private var checks: [ConverterCheck] = []
    private(set) var result: ConversionResult?

    mutating func add(_ event: ConverterEvent) {
        switch event {
        case .warning(let text): warnings.append(text)
        case .check(let check): checks.append(check)
        case .done(let event): done = event
        case .exited(let code, let cancelled): result = Self.make(done, warnings, checks, code, cancelled)
        default: break
        }
    }

    private static func make(_ done: ConverterDone?, _ warnings: [String], _ checks: [ConverterCheck], _ code: Int32,
                             _ cancelled: Bool) -> ConversionResult {
        if cancelled {  // a done event means the converter stopped cleanly; otherwise it had to be forced
            return ConversionResult(outcome: .cancelled, headline: "Conversion cancelled",
                                    message: done == nil ? "The output folder may contain unfinished files." : "",
                                    exitCode: code)
        }
        guard let done else {
            return ConversionResult(outcome: .failed, headline: "The conversion stopped unexpectedly",
                                    message: "The converter quit before it finished. Open Details to see what "
                                        + "it reported.", warnings: warnings, exitCode: code)
        }
        let outcome = ConversionResult.Outcome(rawValue: done.result) ?? .failed
        var result = ConversionResult(outcome: outcome, headline: done.headline, message: done.message,
                                      warnings: warnings, checks: checks, evidence: done.evidence,
                                      // a failed check needs attention even if the converter forgot to say so
                                      attention: done.attention || checks.contains { $0.state == .failed },
                                      existingSaves: done.existingSaves, testMode: existing(done.testMode),
                                      app: existing(done.app), reportMD: existing(done.reportMD),
                                      reportJSON: existing(done.reportJSON), exitCode: code)
        if let summary = result.reportJSON.flatMap(ReportSummary.load) {
            result.headline = summary.headline ?? result.headline
            result.whatWeDid = summary.whatWeDid ?? []
            result.whatsMissing = summary.whatsMissing ?? []
            result.nextSteps = summary.nextSteps ?? []
            result.gameTitle = summary.product
        }
        let listed = Set(result.whatWeDid + result.whatsMissing + result.nextSteps)
        result.warnings = warnings.filter { !listed.contains($0) }  // the summary often repeats them
        if result.headline.isEmpty {
            result.headline = outcome == .built ? "Your Mac app is ready" : "This game could not be converted"
        }
        if result.message == result.headline { result.message = "" }
        if outcome != .built { result.app = nil; result.testMode = nil }
        return result
    }

    private static func existing(_ path: String?) -> URL? {
        guard let path, !path.isEmpty, FileManager.default.fileExists(atPath: path) else { return nil }
        return URL(fileURLWithPath: path)
    }
}
