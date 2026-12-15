import Foundation

// Runs ConfigStore.readValue over a JSON vector table so
// tests/test_native_contract_parity.py can compare it with the Python mirror
// (onoats.effective.read_app_config_value).
//
// Usage: CFFIXED_USER_HOME=<dir> harness <cases.json> <dir>
// cases.json: [{"text": ..., "section": ..., "key": ...}, ...]
// stdout: JSON array, one value (string or null) per case.
//
// Each case is written to ConfigStore.configURL, which is under
// NSHomeDirectory(). The harness exits 3 before writing anything unless that
// home is <dir>, so it can never overwrite the user's real config.toml.
@main
struct ConfigStoreReadHarness {
    static func main() throws {
        let arguments = CommandLine.arguments
        guard arguments.count == 3 else {
            FileHandle.standardError.write(Data("usage: harness <cases.json> <home>\n".utf8))
            exit(2)
        }
        let expectedHome = URL(fileURLWithPath: arguments[2]).resolvingSymlinksInPath().path
        let home = URL(fileURLWithPath: NSHomeDirectory()).resolvingSymlinksInPath().path
        guard home == expectedHome else {
            FileHandle.standardError.write(Data("home is \(home), not \(expectedHome)\n".utf8))
            exit(3)
        }
        let input = try Data(contentsOf: URL(fileURLWithPath: arguments[1]))
        guard let cases = try JSONSerialization.jsonObject(with: input) as? [[String: String]]
        else { exit(2) }
        let url = ConfigStore.configURL
        try FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        var values: [Any] = []
        for item in cases {
            guard let text = item["text"], let section = item["section"], let key = item["key"]
            else { exit(2) }
            try Data(text.utf8).write(to: url, options: .atomic)
            values.append(ConfigStore.readValue(section: section, key: key) ?? NSNull())
        }
        FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: values))
    }
}
