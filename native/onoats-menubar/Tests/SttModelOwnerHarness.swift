// Runs `SttLanguages.modelOwner` and `SttLanguages.fileModel` over the vectors a
// test hands in, so `tests/test_native_contract_parity.py` can compare them with
// `onoats.config.stt_model_owner` and `file_stt_model`.
//
// Usage: stt-model-owner <cases.json>
// cases: [{"name": "x"}] -> owner, or [{"service": "whisper", "stt": {...}}] -> model
import Foundation

@main
struct SttModelOwnerHarness {
    static func main() throws {
        let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
        let cases = try JSONSerialization.jsonObject(with: data) as! [[String: Any]]
        var out: [Any] = []
        for item in cases {
            if let name = item["name"] as? String {
                out.append(SttLanguages.modelOwner(name) ?? NSNull())
            } else {
                let service = item["service"] as! String
                let stt = item["stt"] as! [String: Any]
                let read: ([String]) -> String? = { path in
                    var node: Any? = stt
                    for part in path.dropFirst() {
                        node = (node as? [String: Any])?[part]
                    }
                    return node as? String
                }
                out.append(SttLanguages.fileModel(service: service, read: read))
            }
        }
        let json = try JSONSerialization.data(withJSONObject: out)
        FileHandle.standardOutput.write(json)
    }
}
