#if AI_READER_DESKTOP
import AppKit
import CryptoKit
import Darwin

/// All downloads are identified by the signed manifest, never by a saved user preference.
struct DesktopManifest: Decodable {
    struct File: Decodable {
        let filename, url, sha256: String
        let size: Int64
    }
    let engine, modelName, revision: String
    let python: File
    let wheels, model: [File]

    static func load(_ url: URL) throws -> DesktopManifest {
        let m = try JSONDecoder().decode(Self.self, from: Data(contentsOf: url))
        guard m.engine.hasPrefix("desktop-"), !m.wheels.isEmpty, !m.model.isEmpty else { throw SetupError.invalid }
        for name in [m.engine, m.modelName] + ([m.python] + m.wheels + m.model).map(\.filename) {
            guard !name.hasPrefix("/"), name.split(separator: "/", omittingEmptySubsequences: false)
                .allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." }) else { throw SetupError.invalid }
        }
        for file in [m.python] + m.wheels + m.model {
            guard let url = URL(string: file.url), url.scheme == "https", file.size > 0,
                  ["files.pythonhosted.org", "releases.astral.sh", "huggingface.co"].contains(url.host ?? ""),
                  file.sha256.count == 64 else { throw SetupError.invalid }
        }
        return m
    }
}

enum SetupError: LocalizedError {
    case invalid, busy, cancelled, disk, unpack, dependencies, existing
    case network(String), checksum(String)
    var errorDescription: String? {
        switch self {
        case .invalid: return "安装清单不完整。请重新下载官方安装包。"
        case .busy: return "另一份听读助手正在安装。请等它结束后再试。"
        case .cancelled: return "安装已暂停。下次将继续下载。"
        case .disk: return "本机可用空间不足，请留出至少 4 GB 后重试。"
        case .unpack: return "无法解压运行组件。请检查磁盘空间和文件夹权限。"
        case .dependencies: return "运行组件安装未通过检查。请确认系统版本和可用空间后重试。"
        case .existing: return "现有文件不完整或路径异常。为保护原文件，安装已停止。请检查本机数据文件夹。"
        case .network(let host): return "下载未完成。请检查网络能否访问 \(host)，然后点「重试」。"
        case .checksum(let name): return "文件校验未通过，未使用这份下载。请重试（\(name)）。"
        }
    }
}

final class DesktopSetup {
    typealias Asset = DesktopManifest.File
    typealias Report = (String, String, Double) -> Void
    let base: URL
    let assets: DesktopManifest
    private let fm = FileManager.default
    private let lock = NSLock()
    private var cancelled = false
    private let post: Report
    private var stage: URL { base.appendingPathComponent(".install-" + assets.engine) }
    var runtime: URL { base.appendingPathComponent(assets.engine) }
    var interpreter: URL { runtime.appendingPathComponent("bin/python3.11") }
    var model: URL { base.appendingPathComponent("models").appendingPathComponent(assets.modelName) }
    private var marker: URL { runtime.appendingPathComponent(".ready-" + assets.revision) }
    static var dataDirectory: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/ai-listen-assistant")
    }
    static func packaged() throws -> DesktopSetup {
        guard let file = Bundle.main.url(forResource: "Setup", withExtension: "json") else { throw SetupError.invalid }
        return DesktopSetup(try DesktopManifest.load(file), base: dataDirectory)
    }

    init(_ assets: DesktopManifest, base: URL, report: @escaping Report = {_,_,_ in}) {
        self.assets = assets
        self.base = base
        self.post = report
    }

    private func size(_ file: URL) -> Int64 {
        let a = try? fm.attributesOfItem(atPath: file.path)
        return a?[.type] as? FileAttributeType == .typeRegular ? (a?[.size] as? NSNumber)?.int64Value ?? -1 : -1
    }
    var ready: Bool {
        fm.isExecutableFile(atPath: interpreter.path) && size(marker) == 0 &&
            assets.model.allSatisfy { size(model.appendingPathComponent($0.filename)) == $0.size }
    }
    func cancel() { lock.lock(); cancelled = true; lock.unlock() }
    private func checkpoint() throws {
        lock.lock(); defer { lock.unlock() }
        if cancelled { throw SetupError.cancelled }
    }
    private func directory(_ url: URL) throws {
        guard (try? url.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink) != true else { throw SetupError.existing }
        try fm.createDirectory(at: url, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    }
    private func valid(_ file: URL, _ item: Asset) throws -> Bool {
        guard size(file) == item.size else { return false }
        let input = try FileHandle(forReadingFrom: file)
        defer { try? input.close() }
        var hash = SHA256()
        while let chunk = try input.read(upToCount: 1_048_576), !chunk.isEmpty {
            try checkpoint()
            hash.update(data: chunk)
        }
        return hash.finalize().map { String(format: "%02x", $0) }.joined() == item.sha256
    }

    @discardableResult
    private func run(_ executable: URL, _ args: [String], progress: () -> Void = {}) throws -> Int32 {
        try checkpoint()
        let p = Process()
        p.currentDirectoryURL = stage
        p.executableURL = executable
        p.arguments = args
        p.environment = ["PATH":"/usr/bin:/bin:/usr/sbin:/sbin", "HOME":stage.path, "LANG":"en_US.UTF-8"]
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try p.run()
        while p.isRunning {
            do { try checkpoint() }
            catch {
                if p.isRunning { p.terminate() }
                p.waitUntilExit()
                throw error
            }
            progress()
            Thread.sleep(forTimeInterval: 0.18)
        }
        try checkpoint()
        return p.terminationStatus
    }

    private func download(_ file: Asset, into folder: URL, progress: @escaping (Int64) -> Void) throws -> URL {
        try checkpoint()
        let target = folder.appendingPathComponent(file.filename)
        try directory(target.deletingLastPathComponent())
        let part = target.appendingPathExtension("partial")
        for url in [target, part] where (try? url.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink) == true {
            throw SetupError.existing
        }
        if try valid(target, file) { progress(file.size); return target }
        if fm.fileExists(atPath: target.path) { try fm.removeItem(at: target) }
        if size(part) >= file.size {
            if try valid(part, file) {
                try fm.moveItem(at: part, to: target); progress(file.size); return target
            }
            try fm.removeItem(at: part)
        }
        let args = ["-q", "--proto", "=https", "--proto-redir", "=https", "--fail", "--silent",
                    "--location", "--connect-timeout", "25", "--speed-time", "55", "--speed-limit", "1024",
                    "--retry", "2", "--output", part.path, "--max-filesize", String(max(1_048_576, file.size))]
        func fetch(_ resume: Bool) throws -> Int32 {
            try run(URL(fileURLWithPath: "/usr/bin/curl"), args + (resume ? ["--continue-at", "-"] : []) + [file.url]) {
                progress(max(0, self.size(part)))
            }
        }
        let resume = size(part) > 0
        var code = try fetch(resume)
        if resume && [22, 33, 36].contains(code) {
            try? fm.removeItem(at: part)
            code = try fetch(false)
        }
        guard code == 0 else {
            if code == 23 { throw SetupError.disk }
            throw SetupError.network(URL(string: file.url)?.host ?? "下载站点")
        }
        guard try valid(part, file) else {
            try? fm.removeItem(at: part)
            throw SetupError.checksum(file.filename)
        }
        try fm.moveItem(at: part, to: target)
        progress(file.size)
        return target
    }

    private func prepareRuntime() throws {
        if fm.isExecutableFile(atPath: interpreter.path) { return }
        guard !fm.fileExists(atPath: runtime.path) else { throw SetupError.existing }
        let title = "1 / 3   准备本机运行环境"
        let package = try download(assets.python, into: stage) { count in
            self.post(title, "下载并校验预编译运行组件", 0.06 * Double(count) / Double(self.assets.python.size))
        }
        let wheelDir = stage.appendingPathComponent("packages")
        try directory(wheelDir)
        var wheels = [String]()
        for (index, file) in assets.wheels.enumerated() {
            let path = try download(file, into: wheelDir) { count in
                let fraction = (Double(index) + Double(count)/Double(file.size)) / Double(self.assets.wheels.count)
                self.post(title, "本地语音组件  \(index+1) / \(self.assets.wheels.count)", 0.06 + fraction * 0.24)
            }
            wheels.append(path.path)
        }
        let python = stage.appendingPathComponent("python")
        let bin = python.appendingPathComponent("bin/python3.11")
        if fm.fileExists(atPath: python.path) { try fm.removeItem(at: python) }
        post(title, "正在安装已校验的组件", 0.31)
        guard try run(URL(fileURLWithPath: "/usr/bin/tar"), ["-xzf", package.path]) == 0 else { throw SetupError.unpack }
        let pip = ["-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir"]
        guard try run(bin, pip + ["install", "--no-index", "--no-deps", "--only-binary=:all:", "--no-compile",
                                  "--no-warn-script-location"] + wheels) == 0,
              try run(bin, pip + ["check"]) == 0 else { throw SetupError.dependencies }
        try fm.moveItem(at: python, to: runtime)
    }

    func prepare() throws {
        try checkpoint()
        try directory(base)
        let fd = open(base.appendingPathComponent(".desktop-setup.lock").path, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw SetupError.existing }
        defer { close(fd) }
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw SetupError.busy }
        if ready { return }
        try directory(stage)
        try directory(model.deletingLastPathComponent())
        let existing = fm.fileExists(atPath: model.path)
        if !existing, let free = try? base.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]).volumeAvailableCapacityForImportantUsage, free < 4_000_000_000 {
            throw SetupError.disk
        }
        try prepareRuntime()
        let title = "2 / 3   准备本地语音模型"
        let total = assets.model.reduce(Int64(0)) { $0 + $1.size }
        var done: Int64 = 0
        let partial = stage.appendingPathComponent("model")
        try directory(partial)
        for item in assets.model {
            if existing {
                post(title, "正在核对已有模型，保留历史记录", 0.34 + 0.64 * Double(done) / Double(total))
                guard try valid(model.appendingPathComponent(item.filename), item) else { throw SetupError.existing }
            } else {
                let offset = done
                _ = try download(item, into: partial) { bytes in
                    let mb = min(total, offset + bytes) / 1_000_000
                    self.post(title, "已下载 \(mb) / \(total / 1_000_000) MB，完成后自动校验",
                              0.34 + 0.64 * Double(offset + bytes) / Double(total))
                }
            }
            done += item.size
        }
        try checkpoint()
        if !existing { try fm.moveItem(at: partial, to: model) }
        post("3 / 3   检查安装结果", "确认语音组件可以启动", 0.99)
        guard try run(interpreter, ["-I", "-B", "-c", "import ssl, sqlite3, zstandard, numpy, soundfile, sounddevice, mlx.core"]) == 0 else {
            throw SetupError.dependencies
        }
        try Data().write(to: marker, options: .atomic)
        try? fm.removeItem(at: stage)
        post("准备完成", "可以开始听读了", 1)
    }
}
#endif
