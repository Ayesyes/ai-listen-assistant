// Local regression checks. No networking or real user folders.
import Foundation

@main
struct VerifySetup {
    static func main() throws {
        let fm = FileManager.default
        let dir = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try fm.createDirectory(at: dir, withIntermediateDirectories: false)
        defer { try? fm.removeItem(at: dir) }
        let url = URL(fileURLWithPath: CommandLine.arguments[1])
        let m = try DesktopManifest.load(url)
        let setup = DesktopSetup(m,base:dir)
        precondition(!setup.ready)
        setup.cancel()
        do { try setup.prepare(); fatalError("Expected cancellation") }
        catch SetupError.cancelled { }
        precondition(!fm.fileExists(atPath:setup.runtime.path))

        let original = try String(contentsOf:url, encoding:.utf8)
        for bad in [original.replacingOccurrences(of:"python.tar.gz",with:"../python.tar.gz"),
                    original.replacingOccurrences(of:"https://huggingface.co/",with:"https://unknown.invalid/")] {
            let path = dir.appendingPathComponent("test.json")
            try Data(bad.utf8).write(to:path)
            do { _ = try DesktopManifest.load(path); fatalError("Expected invalid download") }
            catch SetupError.invalid { }
        }

        // An existing model must never be replaced silently, even if its size is correct.
        let check = DesktopSetup(m,base:dir)
        try fm.createDirectory(at: check.interpreter.deletingLastPathComponent(), withIntermediateDirectories:true)
        try fm.copyItem(at:URL(fileURLWithPath:"/usr/bin/false"),to:check.interpreter)
        try fm.createDirectory(at: check.model,withIntermediateDirectories:true)
        let file = check.model.appendingPathComponent(m.model[0].filename)
        let wrong = Data(repeating:1,count:Int(m.model[0].size))
        try wrong.write(to:file)
        let history = dir.appendingPathComponent("history-sentinel")
        try Data("keep".utf8).write(to:history)
        do { try check.prepare(); fatalError("Expected checksum failure") }
        catch SetupError.existing { }
        let saved = try Data(contentsOf:file)
        precondition(saved==wrong && fm.fileExists(atPath:history.path))
        precondition(!check.ready)
        print("PASS cancellation, safe path, origin, corrupt model, retained files")
    }
}
