import AppKit
import SwiftUI

// MARK: - FakeTransport：--selftest 的离线脚本化后端（无网络、无副作用）
final class FakeTransport: APITransport {
    struct Recorded {
        let method: String
        let path: String
        let body: [String: Any]?
    }
    private let lock = NSLock()
    private var recorded: [Recorded] = []
    private var _statusResponse: [String: Any]?
    private var _settingsResponse: [String: Any]?
    private var _handler: ((Recorded) -> [String: Any]?)?

    var statusResponse: [String: Any]? {
        get { locked { _statusResponse } }
        set { locked { _statusResponse = newValue } }
    }
    var settingsResponse: [String: Any]? {
        get { locked { _settingsResponse } }
        set { locked { _settingsResponse = newValue } }
    }
    var handler: ((Recorded) -> [String: Any]?)? {
        get { locked { _handler } }
        set { locked { _handler = newValue } }
    }

    func request(_ method: String, _ path: String,
                 body: [String: Any]?, timeout: TimeInterval) -> [String: Any]? {
        let call = Recorded(method: method, path: path, body: body)
        let (handler, response) = locked {
            recorded.append(call)
            return (_handler, path == "api/playback-settings" ? _settingsResponse : _statusResponse)
        }
        return handler?(call) ?? response
    }

    func reset() { locked { recorded.removeAll() } }

    func calls(to path: String) -> [Recorded] {
        locked { recorded.filter { $0.path == path } }
    }

    private func locked<T>(_ work: () -> T) -> T {
        lock.lock(); defer { lock.unlock() }
        return work()
    }
}

// MARK: - 退出处理（--selftest-interactive 的最小状态栏菜单用）
final class QuitHandler: NSObject {
    @objc func quit() { NSApp.terminate(nil) }
}

// MARK: - 自测
enum SelfTest {
    struct TestResult {
        let name: String
        let outcome: String  // pass / fail / skipped
        let detail: String
    }

    private static var results: [TestResult] = []

    private static func check(_ name: String, _ pass: Bool,
                              _ detail: String = "") {
        results.append(TestResult(name: name,
                                  outcome: pass ? "pass" : "fail",
                                  detail: detail))
    }

    private static func skip(_ name: String, _ detail: String) {
        results.append(TestResult(name: name, outcome: "skipped",
                                  detail: detail))
    }

    private static func finish(extra: [String: Any] = [:]) -> Int32 {
        let failed = results.filter { $0.outcome == "fail" }.count
        let passed = results.filter { $0.outcome == "pass" }.count
        let skipped = results.filter { $0.outcome == "skipped" }.count
        var report: [String: Any] = [
            "passed": passed, "failed": failed, "skipped": skipped,
            "results": results.map {
                ["name": $0.name, "outcome": $0.outcome, "detail": $0.detail]
            },
        ]
        for (k, v) in extra { report[k] = v }
        if let data = try? JSONSerialization.data(
            withJSONObject: report, options: .prettyPrinted),
           let text = String(data: data, encoding: .utf8) {
            print(text)
        }
        return failed == 0 ? 0 : 1
    }

    // MARK: 状态夹具
    /// playerVoice / playerRate 缺省等于默认音色/语速；用不同值可构造
    /// 「idle 后仍保留旧生效值」的真实后端行为（见 MiniModel.apply 的门控）。
    private static func statusFixture(
        state: String, preparing: Bool = false,
        mode: String? = nil, source: String? = "DeepSeek Harness",
        voice: String = "Serena", rate: Double = 1.0,
        voices: [String] = ["Serena", "Uncle_Fu"],
        playerVoice: String? = nil, playerRate: Double? = nil
    ) -> [String: Any] {
        var player: [String: Any] = [
            "state": state, "preparing": preparing,
            "voice": playerVoice ?? voice, "rate": playerRate ?? rate,
        ]
        if let mode = mode { player["mode"] = mode }
        return ["player": player, "source_label": source as Any,
                "voices": voices, "voice": voice, "rate": rate]
    }

    /// 校验模型派生字段与原始 JSON 的一致性（防假阳性：逐项比对映射规则，
    /// 含「仅 playing/paused 采用 player 生效值与标题」的门控）。
    private static func mappingOK(_ model: MiniModel, raw: [String: Any]) -> Bool {
        let player = raw["player"] as? [String: Any] ?? [:]
        let state = player["state"] as? String ?? "idle"
        let prep = (player["preparing"] as? NSNumber)?.boolValue ?? false
        let active = state == "playing" || state == "paused" || state == "error"
        let job = player["highlight_job"] as? [String: Any]
        let organizing = player["mode"] as? String == "highlights"
            && job?["status"] as? String == "generating"
        let wantLabel = prep ? (organizing ? "正在整理重点" : "准备中")
            : (state == "playing" ? "播放中"
               : state == "paused" ? "已暂停"
               : state == "error" ? "播放失败" : "待命中")
        guard model.stateLabel == wantLabel else { return false }
        let source = active ? (raw["source_label"] as? String) : nil
        let mode = active ? MiniModel.modeLabel(player["mode"] as? String,
                                                method: job?["method"] as? String) : nil
        let wantHeadline = [source, mode].compactMap { $0 }
            .filter { !$0.isEmpty }.joined(separator: " · ")
        guard model.headline == wantHeadline else { return false }
        let defVoice = raw["voice"] as? String ?? ""
        let defRate = (raw["rate"] as? NSNumber)?.doubleValue ?? 1.0
        let wantVoice = (active ? (player["voice"] as? String) : nil)
            .flatMap { $0.isEmpty ? nil : $0 } ?? defVoice
        let wantRate = (active
            ? (player["rate"] as? NSNumber)?.doubleValue : nil) ?? defRate
        guard model.voice == wantVoice,
              abs(model.rate - wantRate) < 0.001 else { return false }
        return true
    }

    // MARK: 离线自测（FakeTransport，无网络；快照渲染真实 SwiftUI 控件）
    static func run() -> Int32 {
        results = []
        let fake = FakeTransport()
        APIClient.transport = fake
        let model = MiniModel()

#if AI_READER_DESKTOP
        let prefsSuite = "io.aireader.tests.\(UUID().uuidString)"
        if let prefs = UserDefaults(suiteName: prefsSuite) {
            defer { prefs.removePersistentDomain(forName: prefsSuite) }
            let enabled = SelectionWatcher.enabledPreferenceKey
            let old = ["miniPanelHidden": true, enabled: true, SelectionWatcher.permissionPromptedPreferenceKey: true]
            AppDelegate.migratePanelPreferences(prefs, previous: old)
            check("panel_preferences_only", prefs.bool(forKey: "miniPanelHidden") && prefs.bool(forKey: enabled)
                  && prefs.object(forKey: SelectionWatcher.permissionPromptedPreferenceKey) == nil)
            prefs.set(false, forKey: enabled)
            AppDelegate.migratePanelPreferences(prefs, previous: old)
            check("keep_new_user_choices", !prefs.bool(forKey: enabled))
        }
#endif
        // 关闭完整面板不会释放仍由 WebPanel 持有的 NSWindow。
        let fullPanel = WebPanel.makeWindow()
        check("web_panel_reusable_after_close", !fullPanel.isReleasedWhenClosed)
        if !fullPanel.isReleasedWhenClosed {
            for _ in 0..<3 {
                autoreleasepool { fullPanel.close() }
            }
            check("web_panel_survives_close", fullPanel.contentView != nil && !fullPanel.isVisible)
        }

        // 状态映射：暂停 / 准备中 / 播放中 / 待命中 / 引擎未运行 / 所选模式
        fake.statusResponse = statusFixture(state: "paused", mode: "full")
        model.refresh()
        check("paused_mapping", model.stateLabel == "已暂停"
              && model.headline == "DeepSeek Harness · 全文"
              && model.pauseResumeSymbol == "play.fill"
              && model.controlsEnabled,
              "label=\(model.stateLabel) headline=\(model.headline)")

        fake.statusResponse = statusFixture(state: "playing", preparing: true,
                                            mode: "summary", source: "Codex")
        model.refresh()
        check("preparing_mapping", model.stateLabel == "准备中"
              && model.headline == "Codex · 摘要"
              && model.stateKind == .preparing,
              "label=\(model.stateLabel)")

        fake.statusResponse = statusFixture(state: "playing", mode: "full")
        model.refresh()
        check("playing_mapping", model.stateLabel == "播放中"
              && model.pauseResumeSymbol == "pause.fill",
              "label=\(model.stateLabel)")

        fake.statusResponse = statusFixture(state: "idle", source: nil)
        model.refresh()
        check("idle_mapping", model.stateLabel == "待命中"
              && model.headline.isEmpty && !model.controlsEnabled,
              "label=\(model.stateLabel)")

        fake.statusResponse = statusFixture(state: "stopped", source: nil)
        model.refresh()
        check("stopped_mapping", model.stateLabel == "待命中"
              && !model.controlsEnabled)

        fake.statusResponse = statusFixture(state: "error", mode: "full")
        model.refresh()
        check("error_mapping", model.stateLabel == "播放失败"
              && model.stateKind == .error && !model.controlsEnabled
              && model.headline == "DeepSeek Harness · 全文")

        fake.statusResponse = nil
        model.refresh()
        check("offline_mapping", model.stateLabel == "引擎未运行"
              && model.stateKind == .offline && !model.controlsEnabled,
              "label=\(model.stateLabel)")

        fake.statusResponse = statusFixture(state: "playing",
                                            mode: "selection_to_end",
                                            source: "Grok Bot")
        model.refresh()
        check("selection_mode_mapping", model.headline == "Grok Bot · 所选",
              "headline=\(model.headline)")

        // 门控：后端在 stopped 后仍保留旧 mode 与旧生效音色/语速时，
        // 必须显示默认值、无标题（lead 指出的真实后端行为）
        fake.statusResponse = statusFixture(
            state: "stopped", mode: "full", source: "Codex",
            voice: "Uncle_Fu", rate: 1.0,
            playerVoice: "Serena", playerRate: 1.4)
        model.refresh()
        check("stopped_gate_defaults", model.stateLabel == "待命中"
              && model.headline.isEmpty
              && model.voice == "Uncle_Fu"
              && abs(model.rate - 1.0) < 0.001,
              "voice=\(model.voice) rate=\(model.rate) headline=\(model.headline)")
        check("stopped_gate_mapping_ok", mappingOK(model,
                                                   raw: fake.statusResponse!))

        // 播放控制动作：调用路径与按钮一致（Button action → MiniModel 方法）
        fake.reset()
        fake.statusResponse = statusFixture(state: "paused", mode: "full")
        model.refresh()
        model.togglePauseResume()
        check("resume_on_toggle_when_paused",
              fake.calls(to: "api/resume").count == 1
              && fake.calls(to: "api/pause").isEmpty)

        fake.reset()
        fake.statusResponse = statusFixture(state: "playing", mode: "full")
        model.refresh()
        model.togglePauseResume()
        check("pause_on_toggle_when_playing",
              fake.calls(to: "api/pause").count == 1
              && fake.calls(to: "api/resume").isEmpty)

        fake.reset()
        model.stop()
        check("stop_action", waitUntil { fake.calls(to: "api/stop").count == 1 })

        // 切换人声：POST /api/playback-settings，并按响应更新
        fake.reset()
        fake.statusResponse = statusFixture(state: "playing", mode: "full")
        model.refresh()
        fake.settingsResponse = statusFixture(state: "playing", mode: "full",
                                              voice: "Uncle_Fu")
        model.setVoice("Uncle_Fu")
        let voiceCall = fake.calls(to: "api/playback-settings").last
        check("set_voice_posts_settings",
              (voiceCall?.body?["voice"] as? String) == "Uncle_Fu"
              && model.voice == "Uncle_Fu",
              "voice=\(model.voice)")

        // 语速：步进、钳位、无漂移
        fake.reset()
        fake.statusResponse = statusFixture(state: "playing", mode: "full",
                                            rate: 1.0)
        model.refresh()
        fake.settingsResponse = statusFixture(state: "playing", mode: "full",
                                              rate: 1.1)
        model.rateUp()
        let rateCall = fake.calls(to: "api/playback-settings").last
        check("rate_up_posts_step",
              abs(((rateCall?.body?["rate"] as? NSNumber)?.doubleValue ?? 0) - 1.1) < 0.001
              && abs(model.rate - 1.1) < 0.001,
              "rate=\(model.rate)")

        fake.reset()
        fake.statusResponse = statusFixture(state: "playing", mode: "full",
                                            rate: 1.5)
        model.refresh()
        model.rateUp()
        check("rate_clamped_at_1_5",
              fake.calls(to: "api/playback-settings").isEmpty
              && abs(model.rate - 1.5) < 0.001)

        fake.reset()
        fake.statusResponse = statusFixture(state: "playing", mode: "full",
                                            rate: 0.8)
        model.refresh()
        model.rateDown()
        check("rate_clamped_at_0_8",
              fake.calls(to: "api/playback-settings").isEmpty
              && abs(model.rate - 0.8) < 0.001)

        fake.reset()
        fake.statusResponse = statusFixture(state: "playing", mode: "full",
                                            rate: 1.0)
        model.refresh()
        fake.settingsResponse = statusFixture(state: "playing", mode: "full",
                                              rate: 0.9)
        model.rateDown()
        let downCall = fake.calls(to: "api/playback-settings").last
        check("rate_down_exact_0_9",
              abs(((downCall?.body?["rate"] as? NSNumber)?.doubleValue ?? -1) - 0.9) < 0.0001,
              "posted=\(String(describing: downCall?.body?["rate"]))")

        // 隐藏偏好：注入隔离 suite，绝不触碰生产 UserDefaults
        let suite = "io.aireader.shell.selftest"
        if let testDefaults = UserDefaults(suiteName: suite) {
            testDefaults.removePersistentDomain(forName: suite)
            MiniPanel.defaults = testDefaults
            let panel = MiniPanel()
            check("hidden_by_default_until_restore", !panel.panel.isVisible)
            panel.restoreVisibility()
            check("restore_shows_when_no_pref", panel.panel.isVisible)
            panel.hide()
            check("hide_sets_pref_and_invisible",
                  testDefaults.bool(forKey: "miniPanelHidden")
                  && !panel.panel.isVisible)
            panel.restoreVisibility()
            check("restore_respects_hidden_pref", !panel.panel.isVisible)
            panel.show()
            check("show_clears_pref_and_visible",
                  !testDefaults.bool(forKey: "miniPanelHidden")
                  && panel.panel.isVisible)
            testDefaults.removePersistentDomain(forName: suite)
            MiniPanel.defaults = .standard
        } else {
            skip("hidden_preference_suite", "无法创建隔离 UserDefaults suite")
        }

        // 快照：渲染真实 SwiftUI 控件（播放中状态）为 PNG，验证非空白
        let snapshot = renderSnapshot(
            status: statusFixture(state: "playing", mode: "full",
                                  source: "DeepSeek Harness"))
        check("snapshot_rendered", snapshot.bytes > 800 && snapshot.colors >= 12,
              "bytes=\(snapshot.bytes) colors=\(snapshot.colors) path=\(snapshot.path)")

        testHighlights(fake: fake, model: model)
#if !AI_READER_PUBLIC_PREVIEW
        testUniversal(fake: fake)
#endif
#if AI_READER_PUBLIC_PREVIEW
        let previewDelegate = AppDelegate()
        previewDelegate.miniPanel = MiniPanel()
        let titles = previewDelegate.buildMenu().items.map(\.title)
        check("public_menu_playback_only",
              titles.contains("▶ 朗读剪贴板") && titles.contains("打开完整面板")
              && titles.contains("暂停播放") && titles.contains("⏹ 停止播放")
              && !titles.contains { $0.contains("重点") || $0.contains("到结尾") })
        check("public_backend_edition_required",
              APIClient.isPublicPreview(["public_preview": true])
              && !APIClient.isPublicPreview(["public_preview": false])
              && !APIClient.isPublicPreview([:]))
#endif
        return finish(extra: ["snapshot_path": snapshot.path,
                              "snapshot_bytes": snapshot.bytes,
                              "snapshot_colors": snapshot.colors,
                              "mode": "offline"])
    }

    private static func waitUntil(_ condition: () -> Bool) -> Bool {
        let deadline = Date().addingTimeInterval(2)
        while !condition(), Date() < deadline {
            _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.01))
        }
        return condition()
    }

    private static func feedbackView(_ identifier: String) -> NSView? {
        NSApp.windows.first(where: { $0.title == "听读状态" && $0.isVisible })?
            .contentView?.subviews.first(where: { $0.accessibilityIdentifier() == identifier })
    }

#if !AI_READER_PUBLIC_PREVIEW
    private static func testUniversal(fake: FakeTransport) {
        let watcher = SelectionWatcher(trigger: { _,_,_ in }, unavailable: { _ in })
        let base = Set(["朗读所选","听所选重点"])
        check("universal_two_actions", Set(watcher.layoutButtonTitles(.generic)) == base)
        check("universal_confirm_expansion", Set(watcher.layoutButtonTitles(.preview)) == base.union(["预览所在回复…"]))
        check("universal_existing_four_actions", Set(watcher.layoutButtonTitles(.recognized)) == base.union(["听整条回复重点","从这里读到结尾"]))
        check("universal_secure_input", SelectionAccess.isProtected(role: "AXTextField", subrole: "AXSecureTextField", protected: false)
            && SelectionAccess.isProtected(role: "AXTextArea", subrole: nil, protected: true))
        check("universal_nonstandard_selection", SelectionAccess.sameRange(nil, nil)
            && !SelectionAccess.sameRange(CFRange(location: 0, length: 5), CFRange(location: 4, length: 5))
            && !SelectionAccess.sameRange(nil, CFRange(location: 4, length: 5)))
        check("universal_decision_not_by_name", ["dev.zcode.app","com.apple.Terminal","com.google.Chrome","com.tencent.xinWeChat","com.kingsoft.wpsoffice.mac","com.example.agent"].allSatisfy { HighlightsSource(bundleIdentifier: $0) == nil })
        check("universal_explicit_boundary", SelectionAccess.isReply(role:"AXGroup", tags:["assistant-message"])
            && !SelectionAccess.isReply(role:"AXWebArea", tags:["assistant-message"])
            && !SelectionAccess.isReply(role:"AXTextArea", tags:["assistant-response"])
            && !SelectionAccess.isReply(role:"AXGroup", tags:["assistant-message","user-message"])
            && !SelectionAccess.isReply(role:"AXGroup", tags:["message"]))
        check("universal_expansion_unique", SelectionAccess.includesSelection("首段。\n仅用示例。后文。","仅用示例")
            && !SelectionAccess.includesSelection("仅用示例仅用示例","仅用示例")
            && !SelectionAccess.includesSelection("仅用示例","仅用示例")
            && !SelectionAccess.includesSelection("首段。其他回答。","仅用示例")
            && !SelectionAccess.includesSelection(String(repeating:"长",count:20000)+"仅用示例","仅用示例"))
        check("universal_port_conflict", !APIClient.isCompatible([:])
            && !APIClient.isCompatible(["engine_api":"ai-listen-assistant/v1", "public_preview":true])
            && APIClient.isCompatible(["engine_api":"ai-listen-assistant/v1","public_preview":false]))
        let services = Bundle.main.infoDictionary?["NSServices"] as? [[String: Any]] ?? []
        let provider = ServiceProvider()
        check("universal_native_service", services.contains { $0["NSMessage"] as? String == "listenHighlightsService" }
              && provider.responds(to: NSSelectorFromString("listenHighlightsService:userData:error:")))
        let board = NSPasteboard.withUniqueName()
        defer { board.releaseGlobally() }
        fake.reset()
        var error: NSString?
        provider.listenHighlightsService(board, userData:nil, error:&error)
        check("universal_empty_service", error != nil && fake.calls(to:"api/highlights-selection").isEmpty)
        let selected = "这是来自未接入应用的虚构选区。"
        board.setString(selected, forType:.string)
        fake.handler = { call in
            guard call.path == "api/highlights-selection" else { return nil }
            return ["id": "neutral", "item_id":"generic", "scope":"selection", "method":"ai", "status":"generating"]
        }
        error = nil
        provider.listenHighlightsService(board, userData:nil, error:&error)
        let received = waitUntil { !fake.calls(to:"api/highlights-selection").isEmpty }
        let body = fake.calls(to:"api/highlights-selection").first?.body
        check("universal_service_only_selection", received && error == nil
            && body?["text"] as? String == selected && body?["method"] as? String == "ai"
            && body?["scope"] as? String == "selection" && body?["source"] is NSNull)
        var stopped = false
        SelectionTrigger.stopPlayback { stopped = true }
        _ = waitUntil { stopped }
        fake.handler = nil
        fake.reset()
    }
#endif

    private static func testHighlights(fake: FakeTransport, model: MiniModel) {
        let sourceCases: [(String, HighlightsSource?)] = [
            ("com.anysphere.sand", .grok), ("com.openai.codex", .codex),
            ("com.deepseek.dsh", .dsh), ("io.aireader.shell", nil), ("org.example.grok", nil),
        ]
        check("highlights_known_origins_only", sourceCases.allSatisfy {
            HighlightsSource(bundleIdentifier: $0.0) == $0.1
        })
        let aiJob: [String: Any] = ["id": "jobA", "item_id": "itemA",
                                    "scope": "reply", "method": "ai", "status": "generating"]
        let localJob: [String: Any] = ["id": "jobB", "item_id": "itemB",
                                       "scope": "selection", "method": "local", "status": "playing"]
        model.apply(status: ["source_label": "Grok Bot", "player": [
            "state": "playing", "preparing": true, "mode": "highlights", "highlight_job": aiJob,
        ]])
        check("highlights_mini_generating_can_stop", model.stateLabel == "正在整理重点"
              && model.headline == "Grok Bot · 听重点" && model.controlsEnabled && !model.pauseEnabled)
        model.apply(status: ["source_label": "Codex", "player": [
            "state": "playing", "preparing": false, "mode": "local_highlights", "highlight_job": localJob,
        ]])
        check("highlights_mini_local_title", model.headline == "Codex · 本地摘句" && model.pauseEnabled)

        let text = "这是听重点的离线模拟文本。"
        let release = DispatchSemaphore(value: 0)
        fake.reset()
        fake.statusResponse = ["player": ["state": "idle"]]
        fake.handler = { call in
            guard call.path == "api/highlights-selection" else { return nil }
            if Thread.isMainThread { return ["error": "错误地阻塞了主线程"] }
            _ = release.wait(timeout: .now() + 3)
            return aiJob
        }
        SelectionTrigger.handle(text: text, mode: "highlights_reply", source: "selftest", origin: .grok)
        let message = feedbackView("status.message") as? NSTextField
        check("highlights_feedback_before_response", message?.stringValue == "正在整理重点")
        SelectionTrigger.handle(text: text, mode: "highlights_reply", source: "selftest", origin: .grok)
        check("highlights_async_payload", waitUntil { fake.calls(to: "api/highlights-selection").count == 1 }
              && fake.calls(to: "api/highlights-selection").last?.body?["source"] as? String == "grok"
              && fake.calls(to: "api/highlights-selection").last?.body?["scope"] as? String == "reply")
        var stopped = false
        SelectionTrigger.stopPlayback { stopped = true }
        release.signal()
        check("highlights_stop_ignores_late_receipt_and_dedupes", waitUntil { stopped }
              && fake.calls(to: "api/highlights-selection").count == 1
              && fake.calls(to: "api/stop").count == 1 && feedbackView("status.message") == nil)

        fake.reset()
        fake.handler = { call in
            guard call.path == "api/highlights-selection" else { return nil }
            if call.body?["scope"] as? String == "reply" {
                return ["error": "无法确定是哪条回复，请改用听所选重点"]
            }
            var selected = localJob
            selected["method"] = "ai"
            selected["status"] = "failed"
            selected["code"] = "missing_key"
            selected["message"] = "未配置 AI 密钥"
            return selected
        }
        SelectionTrigger.handle(text: text, mode: "highlights_reply", source: "selftest", origin: .dsh)
        check("highlights_ambiguity_no_automatic_fallback", waitUntil { feedbackView("status.highlightsSelection") != nil }
              && fake.calls(to: "api/highlights-selection").count == 1
              && feedbackView("status.highlightsOriginal") == nil)
        (feedbackView("status.highlightsSelection") as? NSButton)?.performClick(nil)
        check("highlights_explicit_selected_fallback", waitUntil { feedbackView("status.highlightsSettings") != nil }
              && fake.calls(to: "api/highlights-selection").last?.body?["scope"] as? String == "selection"
              && fake.calls(to: "api/highlights-selection").last?.body?["source"] as? String == "dsh"
              && feedbackView("status.highlightsLocal") == nil && feedbackView("status.highlightsOriginal") != nil)

        fake.reset()
        fake.handler = { call in
            guard call.path == "api/highlights-selection" || call.path == "api/items/itemB/listen-highlights" else { return nil }
            var failed = localJob
            failed["method"] = "ai"
            failed["scope"] = "imported"
            failed["status"] = "failed"
            failed["code"] = "test_failure"
            failed["message"] = "模拟无法生成听稿"
            return failed
        }
        SelectionTrigger.handle(text: text, mode: "highlights_imported", source: "selftest", origin: .grok)
        check("highlights_clipboard_has_no_source", waitUntil { feedbackView("status.retry") != nil }
              && fake.calls(to: "api/highlights-selection").last?.body?["scope"] as? String == "imported"
              && fake.calls(to: "api/highlights-selection").last?.body?["source"] is NSNull)
        (feedbackView("status.retry") as? NSButton)?.performClick(nil)
        check("highlights_retry_is_ai", waitUntil { feedbackView("status.highlightsOriginal") != nil }
              && fake.calls(to: "api/items/itemB/listen-highlights").last?.body?["method"] as? String == "ai"
              && fake.calls(to: "api/highlights-selection").count == 1
              && feedbackView("status.highlightsLocal") == nil)
        (feedbackView("status.highlightsOriginal") as? NSButton)?.performClick(nil)
        check("highlights_original_uses_bound_item", waitUntil {
            fake.calls(to: "api/items/itemB/play").last?.body?["mode"] as? String == "full"
        } && fake.calls(to: "api/play-selection").isEmpty)
        var done = false
        SelectionTrigger.stopPlayback { done = true }
        _ = waitUntil { done }
        fake.reset()
        fake.handler = { call in call.path == "api/highlights-selection" ? aiJob : nil }
        fake.statusResponse = ["player": ["state": "playing", "preparing": true,
                                             "mode": "highlights", "highlight_job": aiJob]]
        SelectionTrigger.handle(text: text, mode: "highlights_reply", source: "selftest", origin: .codex)
        let polled = waitUntil { fake.calls(to: "api/status").count >= 2 }
        var failedJob = aiJob
        failedJob["status"] = "failed"
        failedJob["code"] = "generation_failed"
        failedJob["message"] = "模拟异步整理失败"
        fake.statusResponse = ["player": ["state": "error", "highlight_job": failedJob,
                                             "error": ["kind": "highlights", "message": "模拟异步整理失败"]]]
        check("highlights_polled_failure_retains_bound_actions", polled && waitUntil {
            (feedbackView("status.message") as? NSTextField)?.stringValue == "模拟异步整理失败"
        } && feedbackView("status.retry") != nil && feedbackView("status.highlightsOriginal") != nil)

        fake.statusResponse = ["player": ["state": "error", "highlight_job": [
            "id": "another-job", "status": "failed", "message": "其他入口的错误",
        ]]]
        SelectionTrigger.handle(text: text, mode: "highlights_selection", source: "selftest")
        check("highlights_ignores_other_job", waitUntil { feedbackView("status.message") == nil })
        fake.reset()
        var rejectedJob = aiJob
        rejectedJob["status"] = "failed"
        rejectedJob["scope"] = "selection"
        rejectedJob["code"] = "validation_failed"
        let failure = rejectedJob
        fake.handler = { call in
            switch call.path {
            case "api/highlights-selection", "api/items/itemA/listen-highlights": return failure
            default: return nil
            }
        }
        SelectionTrigger.handle(text: text, mode: "highlights_selection", source: "selftest", origin: .grok)
        check("highlights_no_excerpt_after_rejection", waitUntil {
            feedbackView("status.retry") != nil
        } && feedbackView("status.highlightsLocal") == nil
          && fake.calls(to: "api/items/itemA/listen-highlights").isEmpty)
        (feedbackView("status.retry") as? NSButton)?.performClick(nil)
        check("highlights_reject_retry_uses_original_id_and_ai", waitUntil {
            fake.calls(to: "api/items/itemA/listen-highlights").last?.body?["method"] as? String == "ai"
                && feedbackView("status.retry") != nil
        } && feedbackView("status.highlightsLocal") == nil)
        done = false
        SelectionTrigger.stopPlayback { done = true }
        _ = waitUntil { done }
        fake.handler = nil
    }

    // MARK: 快照渲染
    static func renderSnapshot(status: [String: Any]) -> (path: String, bytes: Int, colors: Int) {
        let model = MiniModel()
        model.apply(status: status)
        let host = NSHostingView(rootView: MiniView(model: model,
                                                    onExpand: {}, onHide: {}))
        host.frame = NSRect(x: 0, y: 0, width: 340, height: 96)
        guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds)
        else { return ("", 0, 0) }
        host.cacheDisplay(in: host.bounds, to: rep)
        let env = ProcessInfo.processInfo.environment
        let path = env["AI_READER_SNAPSHOT_PATH"]
            ?? NSTemporaryDirectory() + "ai-reader-mini-snapshot.png"
        var bytes = 0
        if let data = rep.representation(using: .png, properties: [:]) {
            try? data.write(to: URL(fileURLWithPath: path))
            bytes = data.count
        }
        var colors: Set<UInt32> = []
        let w = rep.pixelsWide, h = rep.pixelsHigh
        if w > 0, h > 0 {
            let stepX = max(w / 80, 1), stepY = max(h / 24, 1)
            for x in stride(from: 0, to: w, by: stepX) {
                for y in stride(from: 0, to: h, by: stepY) {
                    if let c = rep.colorAt(x: x, y: y) {
                        var r: CGFloat = 0, g: CGFloat = 0, b: CGFloat = 0, a: CGFloat = 0
                        c.getRed(&r, green: &g, blue: &b, alpha: &a)
                        colors.insert((UInt32(UInt8(clamping: Int(r * 255))) << 24)
                                      | (UInt32(UInt8(clamping: Int(g * 255))) << 16)
                                      | (UInt32(UInt8(clamping: Int(b * 255))) << 8)
                                      | UInt32(UInt8(clamping: Int(a * 255))))
                    }
                }
            }
        }
        return (path, bytes, colors.count)
    }

    /// 「稳定的播放中」：排除准备期（夹具刻意延迟合成 1s，preparing 期间
    /// state 已是 playing，直接断言 播放中 会过早命中）
    private static func settledPlaying(_ status: [String: Any]) -> Bool {
        let player = status["player"] as? [String: Any] ?? [:]
        return (player["state"] as? String) == "playing"
            && !((player["preparing"] as? NSNumber)?.boolValue ?? false)
    }

    // 运行与安装版共用的菜单动作，避免注册第二个同应用标识的系统状态项。
    static func runLiveMenu(_ delegate: AppDelegate) -> Int32 {
        results = []
#if AI_READER_PUBLIC_PREVIEW
        let testURL = APIClient.base
        guard let host = testURL.host, ["127.0.0.1", "localhost", "::1"].contains(host),
              let port = testURL.port, port > 0, port != 8765 else {
            check("isolated_base", false, "请将 AI_READER_API_BASE 指向本机非 8765 测试端口")
            return finish()
        }
#endif
        guard let initial = APIClient.status()?["player"] as? [String: Any],
              let state = initial["state"] as? String, ["idle", "stopped"].contains(state) else {
            check("engine_available_and_idle", false)
            return finish()
        }
        delegate.miniPanel = MiniPanel()
        let menu = delegate.buildMenu()
        guard let item = menu.item(withTitle: "暂停播放") else {
            check("pause_menu_present", false)
            return finish()
        }
        menu.update()
        check("idle_pause_disabled", !item.isEnabled)

        let text = "蓝色纸船。小河边有一排低矮的石阶。早上看见一只纸船，顺着台阶下的水面慢慢向东漂。过了小桥，纸船经过三棵柳树，绕过一块浅色石头。我们在桥边等一会儿，等它穿过最后一道水纹，到河湾安静的地方。"
        guard let reply = APIClient.post("api/play-selection", ["text": text, "mode": "selection"]),
              let itemID = reply["item_id"] as? String else {
            check("selection_started", false)
            return finish()
        }
        func player() -> [String: Any] {
            APIClient.status()?["player"] as? [String: Any] ?? [:]
        }
        defer {
            if player()["item_id"] as? String == itemID { _ = APIClient.post("api/stop") }
        }
        let deadline = Date().addingTimeInterval(30)
        var started = player()
        while started["preparing"] as? Bool == true && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.1)
            started = player()
        }
        guard started["item_id"] as? String == itemID,
              started["state"] as? String == "playing", started["preparing"] as? Bool == false,
              let segment = started["segment_index"] as? Int else {
            check("audio_started", false)
            return finish()
        }
        Thread.sleep(forTimeInterval: 1.6)
        delegate.miniPanel.model.refresh()
        menu.update()
        check("playing_pause_enabled", item.isEnabled && item.title == "暂停播放")
        menu.performActionForItem(at: menu.index(of: item))
        let paused = player()
        check("paused_same_item_and_segment", paused["state"] as? String == "paused"
              && paused["item_id"] as? String == itemID && paused["segment_index"] as? Int == segment)
        check("resume_enabled", item.isEnabled && item.title == "继续播放")
        Thread.sleep(forTimeInterval: 2.0)
        menu.performActionForItem(at: menu.index(of: item))
        let resumed = player()
        check("resumed_same_item_and_segment", resumed["state"] as? String == "playing"
              && resumed["item_id"] as? String == itemID && resumed["segment_index"] as? Int == segment)
        check("pause_enabled_after_resume", item.isEnabled && item.title == "暂停播放")
        check("mini_panel_stayed_hidden", !delegate.miniPanel.panel.isVisible)
        Thread.sleep(forTimeInterval: 2.4)
        return finish(extra: ["item_id": itemID, "mode": "live-menu"])
    }

    // MARK: 契约自测：真实隔离后端（AI_READER_API_BASE），不拉起任何进程
    static func runContract() -> Int32 {
        results = []
        let env = ProcessInfo.processInfo.environment

        // 0 隔离基址校验：必须是自测标志开启后的 loopback 非生产端口，
        //   否则拒绝对后端发起任何写请求
        let baseURL = APIClient.base
        let host = baseURL.host ?? ""
        let port = baseURL.port ?? -1
        let loopback = ["127.0.0.1", "localhost", "::1"].contains(host)
        guard SelfTestOverrides.allowApiBaseOverride,
              env["AI_READER_API_BASE"] != nil,
              loopback, port > 0, port != 8765 else {
            check("isolated_base", false,
                  "需 --selftest-contract 标志且 AI_READER_API_BASE 指向 "
                  + "loopback 非 8765 端口；base=\(baseURL)")
            return finish(extra: ["base": "\(baseURL)", "mode": "contract"])
        }
        let base = "\(baseURL)"
        check("isolated_base", true, base)

        guard let st = APIClient.status() else {
            check("connect", false, "GET \(base)/api/status 无响应")
            return finish(extra: ["base": base, "mode": "contract"])
        }

        // 1 状态载荷形状
        let player = st["player"] as? [String: Any]
        check("shape_player_dict", player != nil)
        check("shape_state_string", (player?["state"] as? String) != nil)
        check("shape_preparing_bool",
              (player?["preparing"] as? NSNumber) != nil)
        let sourceLabel = st["source_label"]
        check("shape_source_label_null_or_string",
              sourceLabel == nil || sourceLabel is NSNull || sourceLabel is String,
              "type=\(type(of: sourceLabel))")
        check("shape_voices_list",
              (st["voices"] as? [String])?.isEmpty == false)
        check("shape_voice_string", (st["voice"] as? String) != nil)
        check("shape_rate_number", (st["rate"] as? NSNumber) != nil)

        // 2 用真实 JSON 驱动真实 MiniModel：映射一致性（含 idle 门控）
        let model = MiniModel()
        model.apply(status: st)
        check("mapping_real_json", mappingOK(model, raw: st),
              "label=\(model.stateLabel) headline=\(model.headline)")

        // 3 语速回环：空闲时改为 1.2 再还原；验证门控下默认值立即生效
        let origRate = (st["rate"] as? NSNumber)?.doubleValue ?? 1.0
        if let resp = APIClient.post("api/playback-settings", ["rate": 1.2]) {
            let echo = (resp["rate"] as? NSNumber)?.doubleValue ?? -1
            check("rate_roundtrip", abs(echo - 1.2) < 0.001, "echo=\(echo)")
            model.apply(status: resp)
            check("rate_roundtrip_mapping", mappingOK(model, raw: resp),
                  "rate=\(model.rate)")
        } else {
            check("rate_roundtrip", false, "无响应")
        }
        _ = APIClient.post("api/playback-settings", ["rate": origRate])

        // 4 人声回环：空闲时切到另一音色再还原（覆盖「停止后切音色看似无效」场景）
        let origVoice = st["voice"] as? String ?? ""
        let choices = st["voices"] as? [String] ?? []
        if let other = choices.first(where: { $0 != origVoice }) {
            if let resp = APIClient.post("api/playback-settings",
                                         ["voice": other]) {
                check("voice_roundtrip",
                      (resp["voice"] as? String) == other,
                      "echo=\(String(describing: resp["voice"]))")
                model.apply(status: resp)
                check("voice_roundtrip_mapping", mappingOK(model, raw: resp)
                      && model.voice == other,
                      "voice=\(model.voice)")
            } else {
                check("voice_roundtrip", false, "无响应")
            }
            _ = APIClient.post("api/playback-settings", ["voice": origVoice])
        } else {
            skip("voice_roundtrip", "音色不足两个，跳过")
        }

        // 5 端点冒烟：暂停/继续/停止均返回 JSON 无错误（空闲为无害空操作）
        for ep in ["api/pause", "api/resume", "api/stop"] {
            let resp = APIClient.post(ep)
            check("endpoint_\(ep)", resp != nil && resp?["error"] == nil)
        }

        // 6 来源标签与状态流转：lead 预置夹具条目为硬要求（不用 skipped 兜底）
        let fixturePath = env["AI_READER_FIXTURE_JSON"]
        var fixtureItems: [String: String]?
        if let fixturePath,
           let data = try? Data(contentsOf: URL(fileURLWithPath: fixturePath)),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            fixtureItems = obj["items"] as? [String: String]
        }
        let expectedLabels = ["dsh": "DeepSeek Harness", "codex": "Codex",
                              "grok": "Grok Bot", "manual": "复制内容"]
        guard let items = fixtureItems, !items.isEmpty else {
            check("fixture_json", false,
                  "缺少有效的 AI_READER_FIXTURE_JSON（含 items 映射）")
            return finish(extra: ["base": base, "mode": "contract"])
        }
        check("fixture_json", true, fixturePath ?? "")
        for key in ["dsh", "codex", "grok", "manual"] {
            guard let itemId = items[key] else {
                check("source_label_\(key)", false, "夹具缺少条目 \(key)")
                continue
            }
            _ = APIClient.post("api/items/\(itemId)/play", ["mode": "full"])
            guard let playing = pollStatus(8.0, where: settledPlaying) else {
                check("source_label_\(key)", false,
                      "8 秒内未进入稳定 playing（排除准备期）")
                _ = APIClient.post("api/stop")
                continue
            }
            model.apply(status: playing)
            check("source_label_\(key)", mappingOK(model, raw: playing)
                  && (playing["source_label"] as? String) == expectedLabels[key]
                  && model.headline == "\(expectedLabels[key]!) · 全文",
                  "source=\(String(describing: playing["source_label"])) "
                  + "headline=\(model.headline)")
            if key == "dsh" {
                _ = APIClient.post("api/pause")
                if let paused = pollStatus(3.0, where: { s in
                    (s["player"] as? [String: Any])?["state"] as? String == "paused"
                }) {
                    model.apply(status: paused)
                    check("fixture_paused_mapping",
                          mappingOK(model, raw: paused)
                          && model.stateLabel == "已暂停")
                    _ = APIClient.post("api/resume")
                    let resumed = pollStatus(3.0, where: settledPlaying)
                    check("fixture_resumed_mapping", resumed != nil)
                } else {
                    check("fixture_paused_mapping", false,
                          "暂停后 3 秒内未进入 paused")
                }
            }
            _ = APIClient.post("api/stop")
            if let settled = pollStatus(3.0, where: { s in
                let st = (s["player"] as? [String: Any])?["state"] as? String
                return st == "idle" || st == "stopped"
            }) {
                model.apply(status: settled)
                check("fixture_stopped_mapping_\(key)",
                      mappingOK(model, raw: settled)
                      && model.stateLabel == "待命中"
                      && model.headline.isEmpty,
                      "label=\(model.stateLabel)")
            } else {
                check("fixture_stopped_mapping_\(key)", false,
                      "停止后状态未回落")
            }
        }

        // 7 自导入夹具（额外覆盖 ingest 链路；同样硬断言）
        let fixture = "合同测试夹具文本。这是一段用于验证听读助手悬浮窗状态流转的固定文本，" +
            "包含多个句子以便切分成多个朗读片段。第二句继续补充长度，第三句再补充，" +
            "第四句用于保证播放持续时间足够完成暂停与恢复的合同断言，最后一句收尾。"
        if let ing = APIClient.post("api/ingest", ["text": fixture]),
           let itemId = ing["item_id"] as? String {
            _ = APIClient.post("api/items/\(itemId)/play", ["mode": "full"])
            if let playing = pollStatus(8.0, where: settledPlaying) {
                model.apply(status: playing)
                check("ingest_playing_mapping", mappingOK(model, raw: playing)
                      && model.stateLabel == "播放中"
                      && (playing["source_label"] as? String) == "复制内容",
                      "label=\(model.stateLabel) headline=\(model.headline)")
            } else {
                check("ingest_playing_mapping", false, "未进入稳定 playing")
            }
            _ = APIClient.post("api/stop")
        } else {
            check("ingest_fixture", false, "ingest 未返回 item_id")
        }

        return finish(extra: ["base": base, "mode": "contract"])
    }

    // MARK: 交互式自测：仅悬浮窗 GUI 运行时（供外部 AX 驱动点击）
    //
    // - 仅创建迷你悬浮窗与最小状态栏（退出项）；不注册热键、不安装系统服务、
    //   不拉起引擎服务；
    // - 后端地址经 AI_READER_API_BASE 覆盖（由 main 的自测标志门控开启）；
    // - 偏好使用隔离 suite，不触碰生产配置；
    // - 打印 "interactive_ready pid=<pid>" 供外部驱动定位进程。
    private static var interactivePanel: MiniPanel?
    private static var interactiveStatusItem: NSStatusItem?
    private static var interactiveQuitHandler: QuitHandler?

    static func runInteractive(_ app: NSApplication) -> Never {
        let suite = "io.aireader.shell.selftest"
        if let testDefaults = UserDefaults(suiteName: suite) {
            testDefaults.removePersistentDomain(forName: suite)
            MiniPanel.defaults = testDefaults
        }

        let panel = MiniPanel()
        panel.panel.title = "AI听读助手-自测悬浮窗"
        panel.restoreVisibility()
        // 放到屏幕左上角，避免与生产悬浮窗视觉重叠（AX 按 PID 定位不受影响）
        if let screen = NSScreen.main {
            panel.panel.setFrameOrigin(NSPoint(
                x: screen.visibleFrame.minX + 40,
                y: screen.visibleFrame.maxY - 170))
        }
        interactivePanel = panel

        let statusItem = NSStatusBar.system
            .statusItem(withLength: NSStatusItem.squareLength)
        if let btn = statusItem.button {
            btn.image = NSImage(systemSymbolName: "headphones",
                                accessibilityDescription: "AI听读助手自测")
        }
        let handler = QuitHandler()
        let quitItem = NSMenuItem(title: "退出自测",
                                  action: #selector(QuitHandler.quit),
                                  keyEquivalent: "q")
        quitItem.target = handler
        let menu = NSMenu()
        menu.addItem(quitItem)
        statusItem.menu = menu
        interactiveStatusItem = statusItem
        interactiveQuitHandler = handler

        let ready = "interactive_ready pid="
            + "\(ProcessInfo.processInfo.processIdentifier)\n"
        FileHandle.standardOutput.write(Data(ready.utf8))
        app.run()
        exit(0)
    }

    /// 轮询 /api/status 直到满足条件或超时（秒）
    private static func pollStatus(_ timeout: TimeInterval,
                                   where pred: ([String: Any]) -> Bool)
        -> [String: Any]? {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if let st = APIClient.status(), pred(st) { return st }
            usleep(200_000)
        }
        return nil
    }
}
