// The language menu's data and rules for the speech-to-text choices.
//
// The lists are literals, pinned to the Python tables by
// `tests/test_native_contract_parity.py`: Deepgram's per-model languages
// (`onoats.stt.deepgram_models.DEEPGRAM_LANGUAGES`) and Whisper's codes
// (`onoats.runtime._WHISPER_LANGUAGES`). Python stays the one resolver of what a
// recorder uses (`_resolve_stt_language`, `_whisper_language`); the menu only
// offers values those functions accept, and never rewrites a value it did not
// choose: the current `[stt].language` is always an entry of its own.
import Foundation

/// One entry of the language menu.
struct LanguageChoice: Equatable, Identifiable, Sendable {
    /// The value written to `[stt].language`.
    let code: String
    /// What the menu shows.
    let label: String
    /// A short reason shown beside the label, when there is one.
    let note: String?
    var id: String { code }
}

enum SttLanguages {
    static let auto = "auto"
    static let multi = "multi"

    /// Deepgram's languages per model family: `onoats.stt.deepgram_models.DEEPGRAM_LANGUAGES`,
    /// pinned by `tests/test_native_contract_parity.py`. Keys are lowercase model names
    /// without `-general`.
    static let deepgram: [String: [String]] = [
        "nova-3": [
            "ab", "ady", "af", "ak", "am", "ar", "as", "az", "be", "bg", "bn", "brx",
            "bs", "ca", "ckb", "cs", "cy", "da", "dav", "de", "dv", "el", "en", "es",
            "et", "eu", "fa", "fi", "fr", "fy", "gl", "gu", "ha", "he", "hi", "hr",
            "hu", "hy", "id", "is", "it", "ja", "ka", "kab", "kbd", "kk", "kln", "kmr",
            "kn", "ko", "kok", "ks", "ky", "lg", "lt", "luo", "lv", "mhr", "mk", "ml",
            "mn", "mr", "ms", "multi", "ne", "nl", "no", "nr", "or", "pl", "ps", "pt",
            "ro", "ru", "rw", "sd", "si", "sk", "sl", "sq", "sr", "sv", "sw", "ta",
            "te", "th", "tl", "tn", "tr", "ug", "uk", "ur", "uz", "ve", "vi", "xh",
            "yo", "zh", "zu"
        ],
        "nova-3-medical": ["en", "multi"],
        "nova-2": [
            "bg", "ca", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr", "hi",
            "hu", "id", "it", "ja", "ko", "lt", "lv", "ms", "multi", "nl", "no", "pl",
            "pt", "ro", "ru", "sk", "sv", "th", "tr", "uk", "vi", "zh"
        ],
        "nova": ["en", "es", "hi"],
        "enhanced": [
            "da", "de", "en", "es", "fr", "hi", "it", "ja", "ko", "nl", "no", "pl",
            "pt", "sv", "ta", "taq"
        ],
        "base": [
            "da", "de", "en", "es", "fr", "hi", "id", "it", "ja", "ko", "nl", "no",
            "pl", "pt", "ru", "sv", "taq", "tr", "uk", "zh"
        ],
        "nova-3-pharma": ["en"],
        "nova-2-meeting": ["en"],
        "nova-2-phonecall": ["en"],
        "nova-2-finance": ["en"],
        "nova-2-conversationalai": ["en"],
        "nova-2-voicemail": ["en"],
        "nova-2-video": ["en"],
        "nova-2-medical": ["en"],
        "nova-2-drivethru": ["en"],
        "nova-2-automotive": ["en"],
        "nova-2-atc": ["en"],
        "nova-phonecall": ["en"],
        "nova-medical": ["en"],
        "enhanced-meeting": ["en"],
        "enhanced-phonecall": ["en"],
        "enhanced-finance": ["en"],
        "base-meeting": ["en"],
        "base-phonecall": ["en"],
        "base-finance": ["en"],
        "base-conversationalai": ["en"],
        "base-voicemail": ["en"],
        "base-video": ["en"],
    ]

    /// Whisper's language codes: the values of `runtime._WHISPER_LANGUAGES`, pinned by
    /// `tests/test_native_contract_parity.py`.
    static let whisperCodes: [String] = [
        "af", "am", "ar", "as", "az", "ba", "be", "bg", "bn", "bo", "br", "bs", "ca",
        "cs", "cy", "da", "de", "el", "en", "es", "et", "eu", "fa", "fi", "fo", "fr",
        "gl", "gu", "ha", "haw", "he", "hi", "hr", "ht", "hu", "hy", "id", "is", "it",
        "ja", "jw", "ka", "kk", "km", "kn", "ko", "la", "lb", "ln", "lo", "lt", "lv",
        "mg", "mi", "mk", "ml", "mn", "mr", "ms", "mt", "my", "ne", "nl", "nn", "no",
        "oc", "pa", "pl", "ps", "pt", "ro", "ru", "sa", "sd", "si", "sk", "sl", "sn",
        "so", "sq", "sr", "su", "sv", "sw", "ta", "te", "tg", "th", "tk", "tl", "tr",
        "tt", "uk", "ur", "uz", "vi", "yi", "yo", "yue", "zh"
    ]


    /// Locale codes that name a language by another code in the tables above.
    /// Every target is in both tables or in one of them; the parity test checks it.
    static let localeAliases: [String: String] = [
        "nb": "no", "nn": "no", "fil": "tl", "iw": "he", "in": "id",
    ]

    /// Whisper models older than large-v3 have no Cantonese
    /// (`runtime._WHISPER_WITHOUT_CANTONESE`).
    static let whisperWithoutCantonese = ["tiny", "base", "small", "medium", "large-v1", "large-v2"]

    /// Whisper's published model names, exactly (`config._WHISPER_MODEL_NAMES`): a
    /// local directory or a custom Deepgram model can have any other name.
    static let whisperModelNames: Set<String> = [
        "tiny", "tiny.en", "base.en", "small", "small.en", "medium", "medium.en",
        "large", "large-v1", "large-v2", "large-v3", "large-v3-turbo", "large-v3-turbo-q4",
        "turbo", "distil-small.en", "distil-medium.en", "distil-large-v2",
        "distil-large-v3", "distil-large-v3.5",
    ]

    /// Deepgram families whose `<family>-general` spelling is the family itself
    /// (`deepgram_models._FAMILIES`).
    static let deepgramFamilies = ["nova-3", "nova-2", "nova", "enhanced", "base"]

    /// Whether Deepgram publishes `name` (`deepgram_models.is_published_deepgram_model`).
    static func isPublishedDeepgramModel(_ name: String) -> Bool {
        let lower = name.lowercased()
        if deepgram[lower] != nil { return true }
        if deepgramFamilies.contains(where: { lower == $0 + "-general" }) { return true }
        return lower.range(
            of: #"^flux-general-(en|multi)(-v[0-9]+\.[0-9]+)?\z"#, options: .regularExpression) != nil
    }

    /// The service a model name clearly belongs to, or nil if unclear
    /// (`config.stt_model_owner`): a path or Hugging Face id is Whisper's, a custom
    /// name or a bare directory name has no owner, and `base` belongs to both.
    static func modelOwner(_ name: String) -> String? {
        let lower = name.lowercased()
        if lower == "base" { return nil }
        if name.contains("/") || whisperModelNames.contains(lower) { return "whisper" }
        return isPublishedDeepgramModel(name) ? "deepgram" : nil
    }

    /// `service`'s model in `config.toml` (`config.file_stt_model`): its own
    /// `[stt.<service>].model`, else the older shared `[stt].model` unless that name
    /// belongs to another service. Empty when there is none. `read` returns the
    /// string at a config path, or nil.
    static func fileModel(service: String, read: ([String]) -> String?) -> String {
        func name(_ path: [String]) -> String {
            (read(path) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        }
        let own = name(["stt", service, "model"])
        if !own.isEmpty { return own }
        let shared = name(["stt", "model"])
        let owner = modelOwner(shared)
        return owner == nil || owner == service ? shared : ""
    }

    /// Deepgram's default model (`deepgram_models.DEEPGRAM_DEFAULT_MODEL`).
    static let deepgramDefaultModel = "nova-3-general"

    /// Every code any Deepgram family lists: what a model that is not in the table
    /// may take (`deepgram_models.DEEPGRAM_ANY_LANGUAGE`).
    static var deepgramAnyLanguage: [String] {
        Array(Set(deepgram.values.flatMap { $0 })).sorted()
    }

    /// The codes Deepgram lists for `model`, or nil when the model is not in the
    /// table (Python then takes any code in any family).
    static func deepgramLanguages(model: String) -> [String]? {
        var name = model.lowercased()
        if name.hasSuffix("-general") { name.removeLast("-general".count) }
        return deepgram[name]
    }

    /// The codes Whisper has for `model` (a name or a path; only its last part counts).
    static func whisperLanguages(model: String) -> [String] {
        let tail = model.split(separator: "/").last.map(String.init)?.lowercased() ?? ""
        let withoutCantonese = whisperWithoutCantonese.contains { word in
            tail.range(of: "(^|[^a-z0-9_])" + NSRegularExpression.escapedPattern(for: word)
                + "($|[^a-z0-9_])", options: .regularExpression) != nil
        }
        return withoutCantonese ? whisperCodes.filter { $0 != "yue" } : whisperCodes
    }

    /// The menu for `service` and `model` (nil: the service's default model).
    /// `current` is the value now in `[stt].language`, listed whenever the service
    /// does not offer it, marked as kept from another service.
    static func choices(service: String, model: String?, current: String?) -> [LanguageChoice] {
        var codes: [String]
        var note: String? = nil
        switch service {
        case "websocket":
            // The server decides; Python maps `auto` to detection for every backend.
            codes = []
        case "deepgram":
            if let model {
                if let listed = deepgramLanguages(model: model) {
                    codes = listed
                } else {
                    codes = deepgramAnyLanguage
                    note = "Deepgram lists the languages of a custom model itself"
                }
            } else {
                codes = deepgramLanguages(model: deepgramDefaultModel) ?? []
            }
        default:
            codes = whisperLanguages(model: model ?? "")
        }
        // `multi` is Deepgram's word for detection; the menu's own entry is `auto`.
        let detection = LanguageChoice(
            code: auto, label: "Detect the language",
            note: service == "deepgram" && !codes.contains(multi)
                ? "this model cannot detect the language; Deepgram uses English" : nil)
        var entries = [detection]
        let named = codes.filter { $0 != multi }.map { code in
            LanguageChoice(code: code, label: displayName(code), note: nil)
        }.sorted { $0.label.localizedCaseInsensitiveCompare($1.label) == .orderedAscending }
        entries.append(contentsOf: named)
        if let current, !current.isEmpty, !isDetection(current),
            !entries.contains(where: { $0.code.lowercased() == current.lowercased() })
        {
            entries.append(
                LanguageChoice(
                    code: current, label: displayName(current),
                    note: "kept from another service"))
        }
        if let note, let index = entries.firstIndex(where: { $0.code == auto }) {
            let first = entries[index]
            entries[index] = LanguageChoice(
                code: first.code, label: first.label, note: first.note ?? note)
        }
        return entries
    }

    /// `auto` and `multi` both mean detection in `[stt].language`.
    static func isDetection(_ value: String) -> Bool {
        ["auto", "multi"].contains(value.lowercased())
    }

    /// The name of a language code in the user's own language, or the code.
    static func displayName(_ code: String, locale: Locale = .current) -> String {
        locale.localizedString(forIdentifier: code).map { "\($0) (\(code))" } ?? code
    }

    /// The preset for a first choice: the first of the user's preferred languages
    /// (macOS language identifiers such as `en-GB`, `zh-Hant-TW` or `pt-BR`) that
    /// the menu offers, as its primary code. Regions and scripts are dropped:
    /// both services take the primary code, and Whisper has no regions or scripts.
    /// Nil when none is offered; the menu then starts at detection.
    static func preset(preferred: [String], offered: [LanguageChoice]) -> String? {
        let codes = Set(offered.map { $0.code.lowercased() })
        for identifier in preferred {
            let primary = identifier.lowercased()
                .split(whereSeparator: { $0 == "-" || $0 == "_" }).first.map(String.init) ?? ""
            let mapped = localeAliases[primary] ?? primary
            if codes.contains(mapped) { return mapped }
        }
        return nil
    }
}
