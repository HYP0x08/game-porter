import Foundation

/// What `python3 -m gameport.preflight … --json` answers: everything a game needs before it can be converted.
/// The contract is in converter/gameport/preflight.py. Decode with `PreflightResult.decoder`.
struct PreflightResult: Decodable, Sendable, Equatable {
    var ok: Bool  // nothing blocks the conversion
    var canOverride: Bool  // not ok, but --allow-missing-packages would convert without the parts that block
    var game: PreflightGame
    var requirements: [PreflightRequirement]
    var blockers: [String]
    var missingPackages: [String]
    var unsupportedPackages: [String]
    var warnings: [String]

    static var decoder: JSONDecoder {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return decoder
    }

    /// Requirements that stop the conversion unless overridden (or at all).
    var blockingItems: [PreflightRequirement] { requirements.filter(\.blocking) }

    /// Non-blocking warnings (e.g. unknown Windows-only plug-ins).
    var warningItems: [PreflightRequirement] {
        requirements.filter { !$0.blocking && $0.status != .ready && $0.status != .optional }
    }

    /// Requirements that are already satisfied on this Mac.
    var readyItems: [PreflightRequirement] { requirements.filter { !$0.blocking && $0.status == .ready } }

    /// The rows to show: what blocks the conversion first, then warnings, then what is ready.
    var checklist: [PreflightRequirement] { blockingItems + warningItems + readyItems }

    /// Windows helpers that a Mac app doesn't need.
    var optionalHelpers: [PreflightRequirement] { requirements.filter { !$0.blocking && $0.status == .optional } }
}

struct PreflightGame: Decodable, Sendable, Equatable {
    var product: String?
    var company: String?
    var unity: String?
    var backend: String?  // "mono", "il2cpp" or "unknown"
    var architecture: String?
    var packedData: Bool?
    var shaderCount: Int?
    var videoClips: Int?

    /// "Stub Game · Unity 2022.3.38f1 · Mono"
    var summary: String {
        let backends = ["mono": "Mono", "il2cpp": "IL2CPP"]
        return [product, unity.map { "Unity \($0)" }, backend.flatMap { backends[$0] }]
            .compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
    }
}

struct PreflightRequirement: Decodable, Sendable, Equatable, Identifiable {
    enum Status: String, Decodable, Sendable {
        case ready, missing, unsupported, warning, optional

        /// A status this app doesn't know yet is shown as a warning; `blocking` still says whether it blocks.
        init(from decoder: Decoder) throws {
            self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .warning
        }
    }

    var id: String
    var name: String
    var kind: String  // "engine", "tool", "package" or "plugin"
    var status: Status
    var blocking: Bool
    var overridable: Bool
    var summary: String
    var detail: String?
    var versionNeeded: String?
    var files: [String]
    var action: PreflightAction?  // what the user can do about a missing one
}

struct PreflightAction: Decodable, Sendable, Equatable {
    var kind: String  // "steam", "fmod", "unity", "unity_player" or "tool"
    var label: String
    var instructions: String
    var url: String?
    var installDir: String?
    var acceptExtensions: [String]

    /// The converter can add this package itself from a downloaded file (--install-package).
    var canImport: Bool { kind == "steam" || kind == "fmod" || kind == "unity_player" }

    /// Offered whatever the requirement's status: a Mac player that will be downloaded can come from a file instead.
    var alwaysShown: Bool { kind == "unity_player" }
}

/// The answer of `--install-package` when the package was added.
struct PreflightInstallResult: Decodable, Sendable, Equatable {
    var ok: Bool
    var kind: String
    var installedTo: String
    var version: String?
    var source: String?
}

/// The answer when the folder, the package or the arguments can't be used.
struct PreflightFailure: Decodable {
    var ok: Bool
    var error: String
}

enum PreflightError: LocalizedError, Equatable {
    case invalid(String)  // this folder can't be used
    case unavailable  // an older converter, without preflight.py
    case failed(String)

    var errorDescription: String? {
        switch self {
        case .invalid(let message), .failed(let message): return message
        case .unavailable: return "This version of the converter can't check what a game needs before converting it."
        }
    }
}
