import Foundation

// Runs ConfigStore over a JSON vector table so
// tests/test_native_contract_parity.py can compare it with the Python mirrors.
// A case without "value" is a readValue; one with it is a writeValue, whose
// result is the new file text, or null when the writer refused.
//
// Usage: CFFIXED_USER_HOME=<dir> harness <cases.json> <dir>
// cases.json: [{"text": ..., "section": ..., "key": ..., "value"?: ...}, ...]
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
            guard let value = item["value"] else {
                values.append(ConfigStore.readValue(section: section, key: key) ?? NSNull())
                continue
            }
            do {
                try ConfigStore.writeValue(section: section, key: key, value: value)
                values.append(try String(contentsOf: url, encoding: .utf8))
            } catch { values.append(NSNull()) }
        }
        FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: values))
    }
}
