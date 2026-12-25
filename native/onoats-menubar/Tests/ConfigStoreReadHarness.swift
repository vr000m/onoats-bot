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
// The harness writes only when both the user home and the resolved config
// path are inside the supplied test directory.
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
        let resolved = url.resolvingSymlinksInPath().path
        // On macOS Foundation may keep /private in a path until the file exists.
        let suppliedHome = URL(fileURLWithPath: arguments[2]).path
        guard resolved.hasPrefix(expectedHome + "/") || resolved.hasPrefix(suppliedHome + "/") else {
            FileHandle.standardError.write(Data("config \(resolved) is outside the test home \(expectedHome)\n".utf8))
            exit(3)
        }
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
