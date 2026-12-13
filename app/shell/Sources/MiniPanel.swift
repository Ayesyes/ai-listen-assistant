import AppKit
import SwiftUI

// MARK: - 迷你悬浮窗（常驻、可拖动、置顶、全空间可见）
//
// 设计（2026-11-30 用户确认）：
// - 不展示正文预览，只展示「来源 · 模式」（哪个 Agent / 复制内容，全文/摘要/所选）
// - 状态文字化：待命中 / 准备中 / 播放中 / 已暂停 / 引擎未运行
// - 大号 暂停/继续、停止 按钮
// - 悬浮窗内切换人声（Menu）与语速（±0.1，0.8–1.5）
// - 右上角：打开完整面板 + ×（只隐藏，不退出；记住偏好，菜单栏可重新打开）
// - 剪贴板朗读保留在菜单栏菜单与全局热键，不在悬浮窗重复

// MARK: 状态
enum PanelStateKind {
    case idle, preparing, playing, paused, error, offline

    var color: Color {
        switch self {
        case .playing: return .green
        case .preparing: return .yellow
        case .paused: return .orange
        case .offline, .error: return .red
        case .idle: return .gray
        }
    }
}

// MARK: 视图模型（状态解析与动作均在此，供 --selftest 直接断言）
final class MiniModel: ObservableObject {
    @Published var stateLabel: String = "待命中"
    @Published var stateKind: PanelStateKind = .idle
    @Published var headline: String = ""
    @Published var voice: String = ""
    @Published var voices: [String] = []
    @Published var rate: Double = 1.0
    @Published var isPlaying: Bool = false
    @Published var isPaused: Bool = false
    @Published var preparing: Bool = false
    @Published var organizingHighlights: Bool = false

    var controlsEnabled: Bool { isPlaying || isPaused }
    var pauseEnabled: Bool { controlsEnabled && !organizingHighlights }
    var pauseResumeSymbol: String { isPaused ? "play.fill" : "pause.fill" }
    var rateLabel: String { String(format: "%.1f×", rate) }
    var voiceChoices: [String] {
        voices.isEmpty ? (voice.isEmpty ? [] : [voice]) : voices
    }

    private var refreshPending = false
    private var refreshRevision = 0

    /// 保留同步入口供离线自测和现有控制操作；面板的定时查询不占用主线程。
    func refresh() {
        refreshRevision += 1
        applyResponse(APIClient.status())
    }

    func refreshInBackground() {
        guard !refreshPending else { return }
        refreshPending = true
        let revision = refreshRevision
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let response = APIClient.status()
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.refreshPending = false
                guard revision == self.refreshRevision else { return }
                self.applyResponse(response)
            }
        }
    }

    private func applyResponse(_ response: [String: Any]?) {
        guard let st = response, st["error"] == nil else {
            stateKind = .offline
            stateLabel = "引擎未运行"
            headline = ""
            isPlaying = false
            isPaused = false
            preparing = false
            organizingHighlights = false
            return
        }
        apply(status: st)
    }

    /// 应用一份状态载荷（GET /api/status 与 POST /api/playback-settings 同形）。
    ///
    /// 后端在 idle/stopped 后仍保留 player.item_id/mode/voice（旧测试依赖），
    /// 因此 player 的生效值与标题只在 playing/paused 时采用；空闲/停止一律
    /// 回落到默认配置、不显示来源与模式。
    func apply(status st: [String: Any]) {
        let player = st["player"] as? [String: Any] ?? [:]
        let state = player["state"] as? String ?? "idle"
        preparing = (player["preparing"] as? NSNumber)?.boolValue ?? false
        let highlights = player["highlight_job"] as? [String: Any]
        organizingHighlights = preparing && player["mode"] as? String == "highlights"
            && highlights?["status"] as? String == "generating"
        let active = state == "playing" || state == "paused" || state == "error"

        if let choices = st["voices"] as? [String], !choices.isEmpty {
            voices = choices
        }
        let defaultVoice = (st["voice"] as? String) ?? ""
        let defaultRate = (st["rate"] as? NSNumber)?.doubleValue ?? 1.0
        // player.voice / player.rate 为播放生效值，仅 active 时采用；否则显示默认值
        if active, let effective = player["voice"] as? String, !effective.isEmpty {
            voice = effective
        } else if !defaultVoice.isEmpty {
            voice = defaultVoice
        }
        if active, let effective = (player["rate"] as? NSNumber)?.doubleValue {
            rate = effective
        } else {
            rate = defaultRate
        }

        isPlaying = state == "playing"
        isPaused = state == "paused"
        if preparing {
            stateKind = .preparing
            stateLabel = organizingHighlights ? "正在整理重点" : "准备中"
        } else {
            switch state {
            case "playing": stateKind = .playing; stateLabel = "播放中"
            case "paused": stateKind = .paused; stateLabel = "已暂停"
            case "error": stateKind = .error; stateLabel = "播放失败"
            default: stateKind = .idle; stateLabel = "待命中"
            }
        }

        // 标题（来源 · 模式）仅在 active 时展示，避免停止后残留旧 mode
        let source = active ? (st["source_label"] as? String) : nil
        let mode = active ? MiniModel.modeLabel(player["mode"] as? String,
                                                method: highlights?["method"] as? String) : nil
        headline = [source, mode]
            .compactMap { $0 }
            .filter { !$0.isEmpty }
            .joined(separator: " · ")
    }

    static func modeLabel(_ mode: String?, method: String? = nil) -> String? {
        guard let mode = mode else { return nil }
        if mode.hasPrefix("selection") { return "所选" }
        switch mode {
        case "highlights": return method == "local" ? "本地摘句" : "听重点"
        case "local_highlights": return "本地摘句"
        case "summary": return "摘要"
        case "full", "original_evidence": return "全文"
        default: return nil
        }
    }

    // MARK: 动作（与悬浮窗按钮共用同一入口，自测直接调用）

    /// 暂停/继续：暂停保留位置可续播；图标随状态切换。
    func togglePauseResume() {
        if isPaused {
            _ = APIClient.post("api/resume")
        } else {
            _ = APIClient.post("api/pause")
        }
        refresh()
    }

    /// 停止：结束本次播放。
    func stop() {
        SelectionTrigger.stopPlayback { [weak self] in self?.refreshInBackground() }
    }

    /// 切换人声：服务端从当前段落重新合成（播放中）或记为默认（空闲）。
    func setVoice(_ voiceName: String) {
        postSettings(["voice": voiceName])
    }

    func rateUp() { changeRate(by: 0.1) }
    func rateDown() { changeRate(by: -0.1) }

    /// 语速 0.8–1.5、步进 0.1；触及边界时不发请求。
    func changeRate(by delta: Double) {
        let target = ((rate + delta) * 10).rounded() / 10
        let clamped = min(1.5, max(0.8, target))
        if abs(clamped - rate) < 0.001 { return }
        postSettings(["rate": clamped])
    }

    private func postSettings(_ body: [String: Any]) {
        if let resp = APIClient.post("api/playback-settings", body),
           resp["error"] == nil {
            apply(status: resp)
        } else {
            refresh()
        }
    }
}

// MARK: 悬停提示
// 系统 tooltip 在这个 borderless NSPanel 上不会弹出（.help / NSView.toolTip 都无效），
// 而 SwiftUI onHover 能稳定收到悬停事件。因此用 onHover 感知具体控件，
// 由 MiniPanel 在光标附近弹出一个小提示窗（不抢焦点、不拦截点击）。
extension View {
    func hoverTip(_ text: String, onChange: @escaping (String?) -> Void) -> some View {
        onHover { inside in
            onChange(inside ? text : nil)
        }
    }
}

// MARK: 视图
struct MiniView: View {
    @ObservedObject var model: MiniModel
    var onExpand: () -> Void
    var onHide: () -> Void
    var onHoverTip: (String?) -> Void = { _ in }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            // 第一行：状态 + 来源·模式 + 展开/关闭
            HStack(spacing: 7) {
                Circle()
                    .fill(model.stateKind.color)
                    .frame(width: 9, height: 9)
                Text(model.stateLabel)
                    .font(.system(size: 12.5, weight: .semibold))
                    .accessibilityIdentifier("mini.state_label")
                if !model.headline.isEmpty {
                    Text(model.headline)
                        .font(.system(size: 12))
                        .foregroundColor(.secondary)
                        .lineLimit(1)
                        .accessibilityIdentifier("mini.headline")
                }
                Spacer()
                iconButton("macwindow", help: "打开完整面板（悬浮窗保留）", action: onExpand)
                    .accessibilityIdentifier("mini.expand")
                    .accessibilityLabel("打开完整面板")
                iconButton("xmark", help: "隐藏悬浮窗（不退出应用）", action: onHide)
                    .accessibilityLabel("隐藏悬浮窗")
                    .accessibilityIdentifier("mini.hide")
            }
            // 第二行：人声 + 语速 + 大号播放控制
            HStack(spacing: 10) {
                voiceMenu
                rateControls
                Spacer()
                controlButton(model.pauseResumeSymbol,
                              help: model.isPaused ? "继续播放" : "暂停播放",
                              enabled: model.pauseEnabled) {
                    model.togglePauseResume()
                }
                .accessibilityLabel(model.isPaused ? "继续播放" : "暂停播放")
                .accessibilityIdentifier("mini.pause_resume")
                controlButton("stop.fill",
                              help: "停止播放（⌥⌘.）",
                              enabled: model.controlsEnabled) {
                    model.stop()
                }
                .accessibilityLabel("停止播放")
                .accessibilityIdentifier("mini.stop")
            }
        }
        .padding(11)
        .frame(width: 340)
        .background(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .fill(.regularMaterial)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.5)
        )
    }

    // 人声切换（Menu）
    private var voiceMenu: some View {
        Menu {
            ForEach(model.voiceChoices, id: \.self) { choice in
                Button(choice) { model.setVoice(choice) }
            }
        } label: {
            HStack(spacing: 3) {
                Text(model.voice.isEmpty ? "音色" : model.voice)
                    .font(.system(size: 12, weight: .medium))
                    .accessibilityIdentifier("mini.voice")
                Image(systemName: "chevron.up.chevron.down")
                    .font(.system(size: 8, weight: .semibold))
                    .foregroundColor(.secondary)
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 4)
            .background(Color.secondary.opacity(0.12))
            .cornerRadius(6)
            .contentShape(Rectangle())
        }
        .menuStyle(.borderlessButton)
        .menuIndicator(.hidden)
        .disabled(model.voiceChoices.isEmpty)
        .help("点击切换人声")
        .hoverTip("点击切换人声", onChange: onHoverTip)
        .accessibilityLabel("切换人声")
        .accessibilityIdentifier("mini.voice_menu")
    }

    // 语速 − 1.0× ＋
    private var rateControls: some View {
        HStack(spacing: 3) {
            stepButton("minus", help: "语速减慢 0.1") { model.rateDown() }
                .accessibilityLabel("语速减")
                .accessibilityIdentifier("mini.rate_down")
            Text(model.rateLabel)
                .font(.system(size: 12, weight: .medium).monospacedDigit())
                .frame(minWidth: 38)
                .accessibilityIdentifier("mini.rate_label")
            stepButton("plus", help: "语速加快 0.1") { model.rateUp() }
                .accessibilityLabel("语速加")
                .accessibilityIdentifier("mini.rate_up")
        }
    }

    private func iconButton(_ symbol: String, help: String,
                            action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 11.5, weight: .medium))
                .frame(width: 24, height: 22)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(help)
        .hoverTip(help, onChange: onHoverTip)
    }

    private func stepButton(_ symbol: String, help: String,
                            action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 11, weight: .bold))
                .frame(width: 22, height: 22)
                .background(Color.secondary.opacity(0.12))
                .cornerRadius(5)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(help)
        .hoverTip(help, onChange: onHoverTip)
    }

    /// 大号播放控制按钮（约 36×32，旧版约 16px）
    private func controlButton(_ symbol: String, help: String, enabled: Bool,
                               action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 15, weight: .semibold))
                .foregroundColor(enabled ? .primary
                                         : .secondary.opacity(0.5))
                .frame(width: 36, height: 32)
                .background(Color.secondary.opacity(enabled ? 0.15 : 0.06))
                .cornerRadius(8)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!enabled)
        .help(help)
        .hoverTip(help, onChange: onHoverTip)
    }
}

// MARK: 窗口
final class MiniPanel {
    private static let hiddenPreferenceKey = "miniPanelHidden"

    /// 偏好存储：生产为 .standard；自测注入隔离 suite（不污染生产配置）
    static var defaults: UserDefaults = .standard

    let panel: NSPanel
    let model = MiniModel()
    private var timer: Timer?
    private var tipPanel: NSPanel?
    private var tipWork: DispatchWorkItem?
    private var clickMonitor: Any?

    init() {
        panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 340, height: 96),
                        styleMask: [.borderless, .nonactivatingPanel],
                        backing: .buffered, defer: false)
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.isMovableByWindowBackground = true
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.hidesOnDeactivate = false
        panel.acceptsMouseMovedEvents = true  // 非激活面板也需要接收悬停事件，才能弹出功能提示
        panel.title = "AI听读助手悬浮窗"

        let host = NSHostingView(rootView: MiniView(
            model: model,
            onExpand: { [weak self] in
                WebPanel.shared.show()
                // 完整面板打开后悬浮窗仍然保留，并浮到完整面板之上，
                // 避免被新窗口遮住而误以为悬浮窗被关闭。
                self?.present()
            },
            onHide: { [weak self] in self?.hide() },
            onHoverTip: { [weak self] text in
                if let text {
                    self?.scheduleTip(text)
                } else {
                    self?.hideTip()
                }
            }))
        host.frame = NSRect(x: 0, y: 0, width: 340, height: 96)
        panel.contentView = host

        // 初始位置：屏幕右上角
        if let screen = NSScreen.main {
            let top = screen.visibleFrame.maxY - 130
            let right = screen.visibleFrame.maxX - 372
            panel.setFrameOrigin(NSPoint(x: right, y: top))
        }
        timer = Timer.scheduledTimer(withTimeInterval: 1.5, repeats: true) {
            [weak self] _ in self?.model.refreshInBackground()
        }
        model.refreshInBackground()

        // 点击任意处立即收起提示（与系统 tooltip 行为一致）
        clickMonitor = NSEvent.addLocalMonitorForEvents(
            matching: [.leftMouseDown, .rightMouseDown]) { [weak self] event in
                self?.hideTip()
                return event
            }
    }

    // MARK: 悬停功能提示（自定义小窗，0.45 秒延迟，跟随光标）

    private func scheduleTip(_ text: String) {
        tipWork?.cancel()
        if tipPanel != nil {
            presentTip(text)  // 已显示时直接换文案
            return
        }
        let work = DispatchWorkItem { [weak self] in self?.presentTip(text) }
        tipWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.45, execute: work)
    }

    private func presentTip(_ text: String) {
        tipPanel?.orderOut(nil)
        let label = NSTextField(labelWithString: text)
        label.font = .systemFont(ofSize: 12)
        label.textColor = .labelColor
        label.sizeToFit()
        let width = label.frame.width + 16
        let height = label.frame.height + 10

        let tip = NSPanel(contentRect: NSRect(x: 0, y: 0, width: width, height: height),
                          styleMask: [.borderless, .nonactivatingPanel],
                          backing: .buffered, defer: false)
        tip.isOpaque = false
        tip.backgroundColor = .clear
        tip.hasShadow = true
        tip.level = .statusBar            // 浮在悬浮窗之上
        tip.ignoresMouseEvents = true     // 只展示，不影响点击
        tip.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        tip.title = "功能提示"

        let background = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        background.material = .popover
        background.state = .active
        background.wantsLayer = true
        background.layer?.cornerRadius = 6
        background.layer?.masksToBounds = true
        label.frame.origin = NSPoint(x: 8, y: 5)
        background.addSubview(label)
        tip.contentView = background

        // 放在光标下方，贴边时收回到屏幕内
        let mouse = NSEvent.mouseLocation
        var x = mouse.x - 10
        var y = mouse.y - height - 12
        if let screen = NSScreen.main {
            let frame = screen.visibleFrame
            x = min(max(x, frame.minX + 4), frame.maxX - width - 4)
            if y < frame.minY { y = mouse.y + 20 }
        }
        tip.setFrameOrigin(NSPoint(x: x, y: y))
        tip.orderFrontRegardless()
        tipPanel = tip
    }

    private func hideTip() {
        tipWork?.cancel()
        tipWork = nil
        tipPanel?.orderOut(nil)
        tipPanel = nil
    }

    /// 启动时恢复上次显隐：没有保存过偏好时保持默认显示。
    func restoreVisibility() {
        if !Self.defaults.bool(forKey: Self.hiddenPreferenceKey) {
            present()
        }
    }

    /// 菜单栏「显示迷你窗」：重新打开并记住为显示。
    func show() {
        Self.defaults.set(false, forKey: Self.hiddenPreferenceKey)
        present()
    }

    private func present() {
        panel.orderFrontRegardless()
        model.refreshInBackground()
    }

    /// ×：只隐藏悬浮窗，不退出应用、不打断播放；记住为隐藏。
    func hide() {
        hideTip()
        Self.defaults.set(true, forKey: Self.hiddenPreferenceKey)
        panel.orderOut(nil)
    }
}
