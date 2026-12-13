import AppKit
import Foundation

// MARK: - 日志（自测与排障证据）
enum ShellLog {
    static let dir = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/ai-listen-assistant")
    static let file = dir.appendingPathComponent("shell.log")

    static func write(_ message: String) {
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let line = "\(ISO8601DateFormatter().string(from: Date())) \(message)\n"
        if let handle = try? FileHandle(forWritingTo: file) {
            defer { try? handle.close() }
            _ = try? handle.seekToEnd()
            if let data = line.data(using: .utf8) { try? handle.write(contentsOf: data) }
        } else {
            try? line.data(using: .utf8)?.write(to: file)
        }
    }
}

// MARK: - API 传输层（自测可注入 FakeTransport，不依赖网络）
protocol APITransport {
    func request(_ method: String, _ path: String,
                 body: [String: Any]?, timeout: TimeInterval) -> [String: Any]?
}

struct URLSessionTransport: APITransport {
    func request(_ method: String, _ path: String,
                 body: [String: Any]?, timeout: TimeInterval) -> [String: Any]? {
        var req = URLRequest(url: APIClient.base.appendingPathComponent(path),
                             timeoutInterval: timeout)
        req.httpMethod = method
        if let body = body {
            req.httpBody = try? JSONSerialization.data(withJSONObject: body)
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let sem = DispatchSemaphore(value: 0)
        var result: [String: Any]?
        URLSession.shared.dataTask(with: req) { data, response, _ in
            let payload = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            // An occupied loopback port with a non-JSON response is also a conflict.
            if method == "GET", path == "api/status", response is HTTPURLResponse {
                result = payload ?? [:]
            } else {
                result = payload
            }

            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + timeout + 1)
        return result
    }
}

// MARK: - 自测开关（仅命令行自测标志启用；生产启动路径不读环境变量）
enum SelfTestOverrides {
    /// 允许隔离自测覆盖后端地址；正常启动保持默认 127.0.0.1:8765。
    static var allowApiBaseOverride = false
}

// MARK: - API 客户端（对接 Python 引擎服务）
enum APIClient {
    /// 默认 127.0.0.1:8765；仅在自测标志开启时可用环境变量覆盖。
    static var base: URL = {
        if SelfTestOverrides.allowApiBaseOverride,
           let override = ProcessInfo.processInfo.environment["AI_READER_API_BASE"],
           let url = URL(string: override) { return url }
        return URL(string: "http://127.0.0.1:8765")!
    }()

    /// 生产为 URLSessionTransport；--selftest 注入 FakeTransport（无网络、无副作用）。
    static var transport: APITransport = URLSessionTransport()

    static func request(_ method: String, _ path: String,
                        body: [String: Any]? = nil,
                        timeout: TimeInterval = 8) -> [String: Any]? {
        if transport is URLSessionTransport {
            if method == "GET", path == "api/status" {
                guard let status = engineStatus(timeout: timeout), isCompatible(status) else { return nil }
                return status
            }
            // Do not send content or commands to an unrelated service on the local port.
            guard let status = engineStatus(), isCompatible(status) else { return nil }
        }
        return transport.request(method, path, body: body, timeout: timeout)
    }

    static func engineStatus(timeout: TimeInterval = 1.5) -> [String: Any]? {
        transport.request("GET", "api/status", body: nil, timeout: timeout)
    }

    static func isPublicPreview(_ status: [String: Any]) -> Bool {
        status["public_preview"] as? Bool == true
    }

    static func isCompatible(_ status: [String: Any]) -> Bool {
        guard status["engine_api"] as? String == "ai-listen-assistant/v1" else { return false }
#if AI_READER_PUBLIC_PREVIEW
        return isPublicPreview(status)
#else
        return status["public_preview"] as? Bool == false
#endif
    }

    static func get(_ path: String) -> [String: Any]? {
        request("GET", path)
    }

    static func post(_ path: String, _ body: [String: Any] = [:]) -> [String: Any]? {
        request("POST", path, body: body)
    }

    static func status() -> [String: Any]? { get("api/status") }
}

// MARK: - 引擎服务进程管理
enum ServiceManager {
    private static let editionConflict = "本地端口已被另一个服务或旧版引擎占用。请关闭占用端口的服务，再打开听读助手。"

    static func previewConnectionError() -> String {
        if let status = APIClient.engineStatus(), !APIClient.isCompatible(status) {
            return editionConflict
        }
        if backendLaunchPaths() == nil {
#if AI_READER_DESKTOP
            return "本地语音组件未就绪。请退出并重新打开 AI 听读助手以完成安装。"
#else
            return "找不到本地引擎或 Python 环境。请按安装说明运行 app/setup.sh 并构建应用。"
#endif
        }
        return "本地引擎未就绪，请在耳机菜单重启引擎。"
    }

    private static func sourceBackend(in bundle: Bundle) -> URL? {
        guard let executable = bundle.executableURL else { return nil }
        // 开发时可直接运行 app/shell/build/AI听读助手。
        let app = executable.deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        return FileManager.default.fileExists(atPath: app.appendingPathComponent("ai_reader/cli.py").path)
            ? app : nil
    }

    static func backendLaunchPaths(in bundle: Bundle = .main) -> (backend: URL, python: URL)? {
        let files = FileManager.default
        let bundled = bundle.resourceURL?.appendingPathComponent("backend")
        let source = sourceBackend(in: bundle)
        guard let backend = [bundled, source].compactMap({ $0 }).first(where: {
            files.fileExists(atPath: $0.appendingPathComponent("ai_reader/cli.py").path)
        }) else { return nil }

#if AI_READER_DESKTOP
        guard let setup = try? DesktopSetup.packaged(), setup.ready else { return nil }
        return (backend, setup.interpreter)
#else
        let dataDir: URL
        if let override = ProcessInfo.processInfo.environment["AI_READER_DATA_DIR"], !override.isEmpty {
            dataDir = URL(fileURLWithPath: override)
        } else {
            dataDir = files.homeDirectoryForCurrentUser
                .appendingPathComponent("Library/Application Support/ai-listen-assistant")
        }
        let runtime = dataDir.appendingPathComponent("runtime/bin/python")
        if files.isExecutableFile(atPath: runtime.path) {
            return (backend, runtime)
        }
        let legacyPython = source?.deletingLastPathComponent()
            .appendingPathComponent("技术验证/tts/.venv/bin/python")
        if let legacyPython, files.isExecutableFile(atPath: legacyPython.path) {
            return (backend, legacyPython)
        }
        return nil
#endif
    }

    static func isRunning() -> Bool {
        APIClient.request("GET", "api/status", timeout: 1.5) != nil
    }

    /// 引擎服务未运行则拉起；返回是否就绪。
    @discardableResult
    static func ensureRunning() -> Bool {
        if let status = APIClient.engineStatus() {
            guard !(APIClient.transport is URLSessionTransport) || APIClient.isCompatible(status) else {
                ShellLog.write(editionConflict)
                return false
            }
            return true
        }
        guard let launch = backendLaunchPaths() else {
            ShellLog.write("service startup requires bundled backend and Python environment from app/setup.sh")
            return false
        }
        ShellLog.write("service not running; spawning")
        let proc = Process()
        proc.executableURL = launch.python
        proc.arguments = ["-B", "-s", "-E", "-m", "ai_reader.cli", "serve", "--port", "8765"]
#if AI_READER_DESKTOP
        // Desktop installs use the current Mac user's configuration and local model.
        proc.environment = ["HOME":FileManager.default.homeDirectoryForCurrentUser.path,
                            "PATH":"/usr/bin:/bin:/usr/sbin:/sbin", "LANG":"en_US.UTF-8",
                            "HF_HUB_OFFLINE":"1", "HF_HUB_DISABLE_TELEMETRY":"1"]
#endif
        proc.currentDirectoryURL = launch.backend
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
        } catch {
            ShellLog.write("spawn failed: \(error)")
            return false
        }
        for _ in 0..<40 {
            guard proc.isRunning else {
                ShellLog.write("service exited during startup: \(proc.terminationStatus)")
                return false
            }
            usleep(500_000)
            if isRunning() {
                ShellLog.write("service ready")
                return true
            }
        }
        ShellLog.write("service failed to become ready")
        return false
    }

    static func shutdown() {
        ShellLog.write("shutting down service")
        _ = APIClient.post("api/shutdown")
    }
}
