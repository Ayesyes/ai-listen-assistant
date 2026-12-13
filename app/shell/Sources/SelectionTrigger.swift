import Foundation

/// 只接受已知产品的 bundle ID，绝不根据窗口标题或听读助手自身前台状态猜来源。
enum HighlightsSource: String {
    case grok, codex, dsh

    init?(bundleIdentifier: String?) {
        switch bundleIdentifier?.lowercased() {
        case "com.anysphere.sand": self = .grok
        case "com.openai.codex": self = .codex
        case "com.deepseek.dsh": self = .dsh
        default: return nil
        }
    }
}

enum HighlightsScope: String { case reply, selection, imported }

struct HighlightsInput: Equatable {
    let text: String
    var scope: HighlightsScope
    let source: HighlightsSource?

    var body: [String: Any] {
        ["text": text, "scope": scope.rawValue, "source": source?.rawValue as Any? ?? NSNull(),
         "method": "ai"]
    }
}

/// 所有 UI 状态归主线程；提交/停止按顺序在后台执行，状态 GET 与提交队列分离。
/// 即使引擎启动或 POST 较慢，整理提示也先显示，鼠标与停止键保持可用。
enum SelectionTrigger {
    private enum Request: Equatable {
        case plain(text: String, mode: String)
        case highlights(HighlightsInput, itemID: String? = nil)
        case original(itemID: String?, text: String?)
        case retryAudio

        var highlights: HighlightsInput? {
            if case let .highlights(input, _) = self { return input }
            return nil
        }
    }

    private struct Attempt {
        let token: UUID
        let request: Request
        let startedAt = Date()
        var jobID: String?
        var itemID: String?
        var announcedPlayback = false
        var polling = false
    }

    private static let commands = DispatchQueue(label: "io.aireader.shell.playback-commands", qos: .userInitiated)
    private static let tokenLock = NSLock()
    private static var token: UUID?
    private static var current: Attempt?
    private static var pollTimer: Timer?
    private static var restartToken: UUID?
    private static var feedback: PlaybackStatusCenter { .shared }

    static func handle(text: String, mode: String, source: String, origin: HighlightsSource? = nil) {
        onMain {
#if AI_READER_PUBLIC_PREVIEW
            // Production exposes only literal selection playback. Offline fake-transport
            // tests still exercise the dormant development paths.
            if APIClient.transport is URLSessionTransport, mode != "selection" { return }
#endif
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            if APIClient.transport is URLSessionTransport {
                ShellLog.write("trigger source=\(source) mode=\(mode) len=\(trimmed.count)")
            }
            guard trimmed.count >= 4 else {
                feedback.showFailure("请先选择或复制至少 4 个字符", allowRetry: false)
                return
            }
            var scope: HighlightsScope?
            switch mode {
            case "highlights_reply": scope = .reply
            case "highlights_selection": scope = .selection
            case "highlights_imported": scope = .imported
            default: break
            }
            if let scope {
                guard scope != .reply || origin != nil else {
                    let input = HighlightsInput(text: trimmed, scope: .selection, source: nil)
                    showHighlightFailure(input, itemID: nil, code: "ambiguous_reply",
                                         message: "无法确定是哪条回复，请改用听所选重点")
                    return
                }
                submit(.highlights(HighlightsInput(text: trimmed, scope: scope,
                                                   source: scope == .imported ? nil : origin)))
            } else {
                submit(.plain(text: trimmed, mode: mode))
            }
        }
    }

    static func stopPlayback(completion: (() -> Void)? = nil) {
        onMain {
            if APIClient.transport is URLSessionTransport { ShellLog.write("trigger stop") }
            invalidateAttempt()
            feedback.dismiss()
            // 即使上一次 POST 正在返回，停止也在其之后提交，不能被晚到回执重启。
            commands.async {
                _ = APIClient.post("api/stop")
                if let completion { DispatchQueue.main.async(execute: completion) }
            }
        }
    }

    static func retryAudio() { onMain { submit(.retryAudio) } }

    static func restartEngine(completion: (() -> Void)? = nil) {
        onMain {
            invalidateAttempt()
            let ticket = UUID()
            restartToken = ticket
            feedback.begin("正在重启引擎…", forceVisible: true)
            commands.async {
                ServiceManager.shutdown()
                Thread.sleep(forTimeInterval: 1.0)
                let ready = ServiceManager.ensureRunning()
                DispatchQueue.main.async {
                    guard restartToken == ticket else { return }
                    restartToken = nil
                    if ready { feedback.finishPassive("引擎已重启，请重新触发朗读") }
                    else {
#if AI_READER_PUBLIC_PREVIEW
                        feedback.showFailure(ServiceManager.previewConnectionError(), actions: [])
#else
                        feedback.showFailure("引擎未能启动，请打开面板查看状态", allowRetry: false)
#endif
                    }
                    completion?()
                }
            }
        }
    }

    private static func submit(_ request: Request) {
        // 同一范围、方式及文本的重复点击不重发；自然结束或失败会释放去重。
        guard current?.request != request else { return }
        let supersedes = current != nil
        invalidateAttempt()
        let attempt = Attempt(token: UUID(), request: request)
        current = attempt
        setToken(attempt.token)
        if request.highlights != nil {
            feedback.begin("正在整理重点", forceVisible: true)
        } else {
            feedback.begin()
        }
        let ticket = attempt.token
        commands.async {
            guard isCurrent(ticket) else { return }
            guard ServiceManager.ensureRunning() else {
#if AI_READER_PUBLIC_PREVIEW
                let reason = ServiceManager.previewConnectionError()
                DispatchQueue.main.async { accept(["error": reason], ticket: ticket) }
#else
                DispatchQueue.main.async { accept(nil, ticket: ticket) }
#endif
                return
            }
            guard isCurrent(ticket) else { return }
            if supersedes { _ = APIClient.post("api/stop") }
            guard isCurrent(ticket) else { return }
            // 不因超时自动重发 POST：服务器可能已经受理，重发会打断或重复播放。
            let reply = send(request, ticket: ticket)
            DispatchQueue.main.async { accept(reply, ticket: ticket) }
        }
    }

    private static func send(_ request: Request, ticket: UUID) -> [String: Any]? {
        switch request {
        case let .plain(text, mode):
            return APIClient.post("api/play-selection", ["text": text, "mode": mode])
        case let .highlights(input, itemID):
            if let itemID {
                return APIClient.post("api/items/\(itemID)/listen-highlights", ["method": "ai"])
            }
            return APIClient.post("api/highlights-selection", input.body)
        case let .original(itemID, text):
            var itemID = itemID
            if itemID == nil, let text {
                guard let imported = APIClient.post("api/ingest", ["text": text]) else { return nil }
                if imported["error"] != nil { return imported }
                itemID = validItemID(imported["item_id"])
            }
            guard let itemID, isCurrent(ticket) else { return nil }
            return APIClient.post("api/items/\(itemID)/play", ["mode": "full"])
        case .retryAudio:
            return APIClient.post("api/retry-playback")
        }
    }

    private static func accept(_ response: [String: Any]?, ticket: UUID) {
        guard var attempt = current, attempt.token == ticket else { return }
        guard let response, response["error"] == nil else {
            let note = response?["error"] as? String ?? "引擎服务未响应，请重试或重启引擎"
            fail(attempt, itemID: nil, code: response?["code"] as? String, message: note)
            return
        }
        let data = response["job"] as? [String: Any] ?? response
        attempt.itemID = validItemID(data["item_id"] ?? (data["status"] as? [String: Any])?["item_id"])
        if attempt.request.highlights != nil {
            guard let jobID = identifier(data["id"]) else {
                fail(attempt, itemID: nil, code: nil, message: "引擎没有返回听重点任务，请重试")
                return
            }
            attempt.jobID = jobID
            if data["status"] as? String == "failed" {
                fail(attempt, itemID: attempt.itemID, code: data["code"] as? String,
                     message: data["message"] as? String ?? "整理重点失败，请重试")
                return
            }
        }
        current = attempt
        let timer = Timer(timeInterval: 0.45, repeats: true) { _ in poll() }
        timer.tolerance = 0.05
        pollTimer = timer
        RunLoop.main.add(timer, forMode: .common)
        poll()
    }

    private static func poll() {
        guard var attempt = current, !attempt.polling else { return }
        if !attempt.announcedPlayback, Date().timeIntervalSince(attempt.startedAt) > 180 {
            let ticket = attempt.token
            commands.async {
                if isCurrent(ticket) { _ = APIClient.post("api/stop") }
                DispatchQueue.main.async {
                    guard let current, current.token == ticket else { return }
                    fail(current, itemID: current.itemID, code: "timeout", message: "准备时间过长，请重试")
                }
            }
            attempt.polling = true
            current = attempt
            return
        }
        attempt.polling = true
        current = attempt
        let ticket = attempt.token
        DispatchQueue.global(qos: .userInitiated).async {
            let snapshot = APIClient.status()
            DispatchQueue.main.async { observe(snapshot, ticket: ticket) }
        }
    }

    private static func observe(_ snapshot: [String: Any]?, ticket: UUID) {
        guard var attempt = current, attempt.token == ticket else { return }
        attempt.polling = false
        current = attempt
        guard let player = snapshot?["player"] as? [String: Any] else { return }
        let state = player["state"] as? String ?? "idle"
        let preparing = (player["preparing"] as? NSNumber)?.boolValue ?? false
        var localExcerpt = false
        if let jobID = attempt.jobID {
            guard let job = player["highlight_job"] as? [String: Any], identifier(job["id"]) == jobID else {
                // Web 或其他入口已经切走了，不该把新任务显示成旧任务的成功/失败。
                invalidateAttempt(); feedback.dismiss(); return
            }
            localExcerpt = job["method"] as? String == "local"
            let jobStatus = job["status"] as? String
            switch jobStatus {
            case "cancelled":
                invalidateAttempt(); feedback.dismiss(); return
            case "completed":
                invalidateAttempt()
                if !attempt.announcedPlayback {
                    feedback.finishPassive(localExcerpt ? "本地摘句播放完成" : "播放完成")
                }
                return
            case "generating" where state != "error":
                feedback.begin(job["message"] as? String ?? "正在整理重点")
                return
            default: break
            }
            if state == "error" || jobStatus == "failed" {
                let error = player["error"] as? [String: Any]
                fail(attempt, itemID: validItemID(job["item_id"]) ?? attempt.itemID,
                     code: (job["code"] as? String) ?? (error?["code"] as? String),
                     message: (error?["message"] as? String) ?? (job["message"] as? String) ?? "整理重点失败，请重试")
                return
            }
        } else if let item = attempt.itemID, let now = identifier(player["item_id"]), item != now {
            invalidateAttempt(); feedback.dismiss(); return
        }
        if state == "error" {
            let error = player["error"] as? [String: Any]
            fail(attempt, itemID: attempt.itemID, code: error?["code"] as? String,
                 message: error?["message"] as? String ?? "播放失败，请重试", audioFailure: true)
        } else if state == "playing", preparing {
            if !attempt.announcedPlayback {
                feedback.begin(localExcerpt ? "正在准备本地摘句" : "正在准备朗读…")
            }
        } else if state == "playing" || state == "paused" {
            if !attempt.announcedPlayback {
                attempt.announcedPlayback = true
                current = attempt
                let message = state == "paused" ? "已暂停" : (localExcerpt ? "正在播放本地摘句" : "开始播放")
                feedback.finishPassive(message)
            }
        } else if state == "idle" || state == "stopped" {
            invalidateAttempt()
            if state == "stopped" { feedback.dismiss() }
            else if !attempt.announcedPlayback { feedback.finishPassive("播放完成") }
        }
    }

    private static func fail(_ attempt: Attempt, itemID: String?, code: String?, message: String,
                             audioFailure: Bool = false) {
        invalidateAttempt()
        if let input = attempt.request.highlights {
            showHighlightFailure(input, itemID: itemID, code: code, message: message)
        } else if audioFailure {
            feedback.showFailure(message)
        } else {
            feedback.showFailure(message, actions: [
                action("重试", "status.retry") { submit(attempt.request) },
                action("重启引擎", "status.restart") { restartEngine() },
                action("打开面板", "status.open") { WebPanel.shared.show() },
            ])
        }
    }

    private static func showHighlightFailure(_ input: HighlightsInput, itemID: String?,
                                             code: String?, message: String) {
        let ambiguous = code == "ambiguous_reply" || message.contains("无法确定是哪条回复")
        let longReply = input.scope == .reply && message.contains("全文超过")
        if ambiguous || longReply {
            var selected = input
            selected.scope = .selection
            let reason = ambiguous ? "无法确定是哪条回复，请改用听所选重点" : message
            feedback.showFailure(reason, actions: [
                action("听所选重点", "status.highlightsSelection") { submit(.highlights(selected)) },
            ])
            return
        }
        let needsSettings = code == "consent_required" || code == "missing_key"
        var actions: [PlaybackStatusCenter.Action] = needsSettings ? [
            action("打开面板设置", "status.highlightsSettings") { WebPanel.shared.show() },
        ] : [
            action("重试", "status.retry") { submit(.highlights(input, itemID: itemID)) },
        ]
        // 失败后只保留显式重试、配置和原文入口。整条听稿不可用选区替代。
        if let itemID {
            actions.append(action("听原文", "status.highlightsOriginal") { submit(.original(itemID: itemID, text: nil)) })
        } else if input.scope != .reply {
            actions.append(action("听原文", "status.highlightsOriginal") { submit(.original(itemID: nil, text: input.text)) })
        }
        let guidance: String
        if needsSettings {
            guidance = "\(message)。请在完整面板启用 AI 听稿或配置密钥。"
        } else if code == "validation_failed" {
            guidance = "AI 听稿未通过原文校验。你可以重试或听原文。"
        } else {
            guidance = message
        }
        feedback.showFailure(guidance, actions: actions)
    }

    private static func action(_ title: String, _ id: String, _ run: @escaping () -> Void) -> PlaybackStatusCenter.Action {
        .init(title: title, identifier: id, run: run)
    }

    private static func identifier(_ value: Any?) -> String? {
        value as? String ?? (value as? NSNumber)?.stringValue
    }

    private static func validItemID(_ value: Any?) -> String? {
        guard let id = identifier(value), !id.isEmpty,
              id.utf8.allSatisfy({ (48...57).contains($0) || (65...90).contains($0)
                || (97...122).contains($0) || $0 == 45 || $0 == 95 }) else { return nil }
        return id
    }

    private static func invalidateAttempt() {
        pollTimer?.invalidate()
        pollTimer = nil
        restartToken = nil
        current = nil
        setToken(nil)
    }

    private static func setToken(_ value: UUID?) {
        tokenLock.lock(); defer { tokenLock.unlock() }
        token = value
    }

    private static func isCurrent(_ value: UUID) -> Bool {
        tokenLock.lock(); defer { tokenLock.unlock() }
        return token == value
    }

    private static func onMain(_ action: @escaping () -> Void) {
        if Thread.isMainThread { action() } else { DispatchQueue.main.async(execute: action) }
    }
}
