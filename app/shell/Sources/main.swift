import AppKit
import ApplicationServices
import Combine

// 自测标志先行解析（在任何 APIClient 访问前）：仅交互/契约自测允许环境变量
// 覆盖后端地址；正常生产启动路径不读环境变量。
let args = CommandLine.arguments
if args.contains("--selftest-interactive") || args.contains("--selftest-contract") {
    SelfTestOverrides.allowApiBaseOverride = true
}
#if AI_READER_PUBLIC_PREVIEW
if args.contains("--selftest-live-menu") {
    SelfTestOverrides.allowApiBaseOverride = true
}
#endif

// MARK: - 入口
let app = NSApplication.shared
app.setActivationPolicy(.accessory)

// 交互式自测：仅悬浮窗 GUI 运行时（无热键/服务/引擎拉起），供外部 AX 驱动
if args.contains("--selftest-interactive") {
    SelfTest.runInteractive(app)
}

// MARK: - 菜单栏常驻入口
final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate, NSMenuItemValidation {
    var statusItem: NSStatusItem!
    var miniPanel: MiniPanel!
    var serviceProvider: ServiceProvider!
    var hotKeys: HotKeys!
    var selectionWatcher: SelectionWatcher!
    private var shortcutAvailable = false
    private var selectionMenuItem: NSMenuItem!
    private var pauseResumeMenuItem: NSMenuItem!
    private var playbackMenuObservation: AnyCancellable?

#if AI_READER_DESKTOP
    private var setupWindow: SetupWindow?

    // 只迁移界面选择。权限由 macOS 对当前应用判断，菜单栏位置由新标识独立保存。
    static func migratePanelPreferences(_ defaults: UserDefaults = .standard,
                                        previous: [String: Any]? = nil) {
        let marker = "didMigratePanelPreferencesV1"
        guard !defaults.bool(forKey: marker) else { return }
        let old = previous ?? defaults.persistentDomain(forName: "io.aireader.shell") ?? [:]
        for key in ["miniPanelHidden", SelectionWatcher.enabledPreferenceKey] {
            if defaults.object(forKey: key) == nil, let value = old[key] as? Bool {
                defaults.set(value, forKey: key)
            }
        }
        defaults.set(true, forKey: marker)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if let setupWindow { setupWindow.show() }
        else if !flag { showWeb() }
        return true
    }
#endif

    func applicationDidFinishLaunching(_ notification: Notification) {
        ShellLog.write("shell launched")
#if AI_READER_DESKTOP
        // 访达可能列出归档副本。重复打开时保留先启动的实例及其播放位置。
        if let id = Bundle.main.bundleIdentifier,
           let existing = NSRunningApplication.runningApplications(withBundleIdentifier: id)
               .first(where: { !$0.isTerminated && $0.processIdentifier != ProcessInfo.processInfo.processIdentifier
                              && $0.isFinishedLaunching }) {
            existing.activate(options: [])
            NSApp.terminate(nil)
            return
        }
        Self.migratePanelPreferences()
        do {
            let setup = try DesktopSetup.packaged()
            if !setup.ready {
                setupWindow = SetupWindow(setup) { [weak self] in
                    self?.setupWindow = nil
                    self?.startListening(openPanel: true)
                }
                setupWindow?.show()
                return
            }
        } catch {
            let alert = NSAlert(error: error)
            alert.runModal()
            NSApp.terminate(nil)
            return
        }
#endif
        startListening(openPanel: false)
    }

    private func startListening(openPanel: Bool) {
        let engineReady = ServiceManager.ensureRunning()
        serviceProvider = ServiceProvider.install()
        hotKeys = HotKeys()
        shortcutAvailable = hotKeys.registerAll()["listenNow"] == true
        miniPanel = MiniPanel()
        PlaybackStatusCenter.shared.miniVisibility = { [weak self] in
            self?.miniPanel?.panel.isVisible ?? false
        }
        selectionWatcher = SelectionWatcher(trigger: { text, mode, origin in
            SelectionTrigger.handle(text: text, mode: mode, source: "selection", origin: origin)
        }, unavailable: { message in
            PlaybackStatusCenter.shared.showFailure(message, allowRetry: false)
        })
        selectionWatcher.start()

        installStatusMenu()
        miniPanel.restoreVisibility()
        if openPanel && engineReady { showWeb() }
        if !engineReady {
            PlaybackStatusCenter.shared.showFailure(ServiceManager.previewConnectionError(), actions: [])
        }
    }

    private func installStatusMenu() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        statusItem.autosaveName = "AIListenPlayback"
        if let btn = statusItem.button {
            btn.image = NSImage(systemSymbolName: "headphones",
                                accessibilityDescription: "AI 听读助手")
        }
        statusItem.menu = buildMenu()
        #if AI_READER_DESKTOP
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
            guard let item = self?.statusItem else { return }
            let onScreen = item.button?.window.map { win in
                NSScreen.screens.contains { $0.frame.intersects(win.frame) }
            } ?? false
            ShellLog.write("playback menu requested=\(item.isVisible) onScreen=\(onScreen) accessibility=\(AXIsProcessTrusted())")
        }
        #endif
    }

    func buildMenu() -> NSMenu {
        let menu = NSMenu()
        menu.addItem(withTitle: "显示迷你窗", action: #selector(showMini),
                     keyEquivalent: "")
        menu.addItem(withTitle: "打开完整面板", action: #selector(showWeb),
                     keyEquivalent: "")
        selectionMenuItem = NSMenuItem(title: "选中后显示听读条",
                                       action: #selector(toggleSelectionWatcher),
                                       keyEquivalent: "")
        menu.addItem(selectionMenuItem)
        updateSelectionMenu()
        menu.delegate = self
        menu.addItem(.separator())
#if AI_READER_PUBLIC_PREVIEW
        menu.addItem(withTitle: "▶ 朗读剪贴板",
                     action: #selector(readSelection), keyEquivalent: "")
#else
        let now = menu.addItem(withTitle: shortcutAvailable ? "听当前所选重点    ⌃⌥⌘L" : "听当前所选重点",
                               action: #selector(listenNow), keyEquivalent: "")
        now.target = self
        now.toolTip = shortcutAvailable ? "选中文字后可直接按 Control + Option + Command + L" : "未能注册快捷键，仍可使用此菜单或系统服务"
        menu.addItem(withTitle: "听剪贴板重点", action: #selector(readClipboardHighlights),
                     keyEquivalent: "")
        menu.addItem(withTitle: "▶ 朗读剪贴板（读到结尾）",
                     action: #selector(readToEnd), keyEquivalent: "")
        menu.addItem(withTitle: "▶ 只读剪贴板所选",
                     action: #selector(readSelection), keyEquivalent: "")
#endif
        pauseResumeMenuItem = NSMenuItem(title: "暂停播放", action: #selector(togglePauseResume),
                                         keyEquivalent: "")
        pauseResumeMenuItem.target = self
        menu.addItem(pauseResumeMenuItem)
        let model = miniPanel.model
        playbackMenuObservation = model.$isPlaying
            .combineLatest(model.$isPaused, model.$organizingHighlights)
            .sink { [weak self] isPlaying, isPaused, organizingHighlights in
                let item = self?.pauseResumeMenuItem
                item?.title = isPaused ? "继续播放" : "暂停播放"
                item?.image = NSImage(systemSymbolName: isPaused ? "play.fill" : "pause.fill",
                                      accessibilityDescription: nil)
                item?.isEnabled = (isPlaying || isPaused) && !organizingHighlights
            }
        menu.addItem(withTitle: "⏹ 停止播放", action: #selector(stopPlay),
                     keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "重启引擎服务", action: #selector(restartService),
                     keyEquivalent: "")
        menu.addItem(withTitle: "退出", action: #selector(quit), keyEquivalent: "q")
        return menu
    }

    @objc private func showMini() { miniPanel.show() }
    @objc private func showWeb() { WebPanel.shared.show() }

#if !AI_READER_PUBLIC_PREVIEW
    @objc private func listenNow() {
        DispatchQueue.main.async { SelectionAccess.listenNow() }
    }

    @objc private func readClipboardHighlights() {
        let text = NSPasteboard.general.string(forType: .string) ?? ""
        SelectionTrigger.handle(text: text, mode: "highlights_imported", source: "menu")
    }

    @objc private func readToEnd() {
        let text = NSPasteboard.general.string(forType: .string) ?? ""
        SelectionTrigger.handle(text: text, mode: "to_end", source: "menu")
    }
#endif

    @objc private func readSelection() {
        let text = NSPasteboard.general.string(forType: .string) ?? ""
        SelectionTrigger.handle(text: text, mode: "selection", source: "menu")
    }

    @objc private func toggleSelectionWatcher() {
        if !AXIsProcessTrusted() {
            selectionWatcher.setEnabled(true)
            selectionWatcher.promptForPermission()
        } else {
            let enabled = !UserDefaults.standard.bool(
                forKey: SelectionWatcher.enabledPreferenceKey)
            selectionWatcher.setEnabled(enabled)
        }
        updateSelectionMenu()
    }

    private func updateSelectionMenu() {
        guard let selectionMenuItem else { return }
        if AXIsProcessTrusted() {
            selectionMenuItem.title = "选中后显示听读条"
            selectionMenuItem.state = UserDefaults.standard.bool(
                forKey: SelectionWatcher.enabledPreferenceKey) ? .on : .off
        } else {
            selectionMenuItem.title = "启用选区听读（需辅助功能授权）"
            selectionMenuItem.state = .off
        }
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        updateSelectionMenu()
        miniPanel.model.refreshInBackground()
    }

    func validateMenuItem(_ menuItem: NSMenuItem) -> Bool {
        menuItem !== pauseResumeMenuItem || miniPanel.model.pauseEnabled
    }

    @objc private func togglePauseResume() {
        guard miniPanel.model.pauseEnabled else { return }
        miniPanel.model.togglePauseResume()
    }

    @objc private func stopPlay() { SelectionTrigger.stopPlayback() }

    @objc private func restartService() { SelectionTrigger.restartEngine() }

    @objc private func quit() {
        ShellLog.write("shell quit")
        NSApp.terminate(nil)
    }
}

let delegate = AppDelegate()
app.delegate = delegate

// 离线自测（FakeTransport，无网络、无副作用）
if args.contains("--selftest") { exit(SelfTest.run()) }
// 契约自测（真实隔离后端，需 AI_READER_API_BASE 指向非生产端口）
if args.contains("--selftest-contract") { exit(SelfTest.runContract()) }
if args.contains("--selftest-live-menu") { exit(SelfTest.runLiveMenu(delegate)) }
// 旧版联机自测（会拉起真实引擎服务，验证热键/服务声明/触发链路）
if args.contains("--selftest-live") {
#if AI_READER_PUBLIC_PREVIEW
    print("源码预览版请使用 --selftest 或在隔离端口运行 --selftest-contract。")
    exit(2)
#else
    exit(runLiveSelfTest())
#endif
}

app.run()

// MARK: - 旧版联机自测（--selftest-live）：经 GUI 验证热键注册、服务拉起与触发链路
#if !AI_READER_PUBLIC_PREVIEW
func runLiveSelfTest() -> Int32 {
    var report: [String: Any] = [:]
    let serviceOK = ServiceManager.ensureRunning()
    report["service_ready"] = serviceOK

    let hotkeys = HotKeys()
    report["hotkeys"] = hotkeys.registerAll()

    var selectionOK = false
    var reply: [String: Any]?
    if serviceOK {
        // 联机命令行自测直接校验真实响应，不与后台提交的 UI 入口竞态。
        reply = APIClient.post("api/play-selection", [
            "text": "这是一段用于自测选段续读的文字内容。", "mode": "selection",
        ])
        selectionOK = reply?["item_id"] != nil && reply?["error"] == nil
    }
    report["selection_pipeline"] = selectionOK

    // 服务注册检查：Info.plist 的 NSServices（由 build 阶段注入）
    let services = (Bundle.main.infoDictionary?["NSServices"] as? [[String: Any]])?
        .count ?? 0
    report["services_declared"] = services

    if let data = try? JSONSerialization.data(withJSONObject: report,
                                              options: .prettyPrinted),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    }
    ShellLog.write("selftest-live done: \(report)")
    return serviceOK && selectionOK && services >= 2 ? 0 : 1
}
#endif
