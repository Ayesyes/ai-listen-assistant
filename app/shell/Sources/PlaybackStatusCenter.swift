import AppKit

/// 独立于迷你窗的反馈，不读取或显示原文。所有窗口操作均由主线程调用。
final class PlaybackStatusCenter: NSObject {
    static let shared = PlaybackStatusCenter()

    struct Action {
        let title: String
        let identifier: String
        let run: () -> Void
    }

    /// 由 AppDelegate 注入；自测默认可显示，避免依赖生产悬浮窗。
    var miniVisibility: () -> Bool = { false }

    private enum Kind { case preparing, success, error }

    private var panel: NSPanel?
    private var dismissWork: DispatchWorkItem?
    private var actions: [Action] = []
    private var shownText: String?
    private var shownKind: Kind?
    private override init() {}

    func begin(_ message: String = "正在准备朗读…", forceVisible: Bool = false) {
        let update = { [self] in
            if miniVisibility(), !forceVisible {
                dismiss()
            } else if shownText != message || shownKind != .preparing || panel?.isVisible != true {
                present(message: message, kind: .preparing)
            }
        }
        if Thread.isMainThread { update() } else { DispatchQueue.main.async(execute: update) }
    }

    func finishPassive(_ message: String) {
        guard !miniVisibility() else { dismiss(); return }
        present(message: message, kind: .success)
        let work = DispatchWorkItem { [weak self] in self?.dismiss() }
        dismissWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.0, execute: work)
    }

    func dismiss() {
        dismissWork?.cancel()
        dismissWork = nil
        panel?.orderOut(nil)
        panel = nil
        actions = []
        shownText = nil
        shownKind = nil
    }

    func showFailure(_ message: String, actions: [Action]) {
        present(message: message, kind: .error, actions: actions)
    }

    /// 读取选区失败、权限或原文播放等沿用通用提示；听重点传入自主的恢复操作。
    func showFailure(_ message: String, allowRetry: Bool = true) {
        let update = { [self] in
            let retry = Action(title: "重试", identifier: "status.retry") { SelectionTrigger.retryAudio() }
            let restart = Action(title: "重启引擎", identifier: "status.restart") { SelectionTrigger.restartEngine() }
            let open = Action(title: "打开面板", identifier: "status.open") { WebPanel.shared.show() }
            showFailure(message, actions: (allowRetry ? [retry] : []) + [restart, open])
        }
        if Thread.isMainThread { update() } else { DispatchQueue.main.async(execute: update) }
    }

    private func present(message: String, kind: Kind, actions: [Action] = []) {
        dismiss()
        shownText = message
        shownKind = kind
        self.actions = actions
        let isError = kind == .error
        let width: CGFloat = max(406, CGFloat(actions.count) * 116 + 40)
        let height: CGFloat = isError ? 98 : 50
        let tip = NSPanel(contentRect: NSRect(x: 0, y: 0, width: width, height: height),
                          styleMask: [.borderless, .nonactivatingPanel],
                          backing: .buffered, defer: false)
        tip.title = "听读状态"
        tip.level = .statusBar
        tip.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        tip.isOpaque = false
        tip.backgroundColor = .clear
        tip.hasShadow = true
        tip.hidesOnDeactivate = false
        tip.isMovableByWindowBackground = false

        let background = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        background.material = .popover
        background.state = .active
        background.wantsLayer = true
        background.layer?.cornerRadius = 12
        background.layer?.masksToBounds = true
        tip.contentView = background

        let label = NSTextField(wrappingLabelWithString: message)
        label.font = .systemFont(ofSize: 13, weight: .medium)
        label.textColor = .labelColor
        label.setAccessibilityIdentifier("status.message")
        label.lineBreakMode = .byWordWrapping
        label.maximumNumberOfLines = 3
        if isError {
            label.frame = NSRect(x: 16, y: 42, width: width - 50, height: 50)
        } else {
            let leading: CGFloat = kind == .preparing ? 46 : 16
            label.frame = NSRect(x: leading, y: 14, width: width - leading - 16, height: 22)
        }
        background.addSubview(label)

        if kind == .preparing {
            let spinner = NSProgressIndicator(frame: NSRect(x: 17, y: 16, width: 18, height: 18))
            spinner.style = .spinning
            spinner.controlSize = .small
            spinner.isIndeterminate = true
            spinner.startAnimation(nil)
            background.addSubview(spinner)
        }

        if isError {
            let close = makeButton("×", action: #selector(closeClicked), identifier: "status.close")
            close.setAccessibilityLabel("关闭提示")
            close.frame = NSRect(x: width - 30, y: 71, width: 22, height: 22)
            background.addSubview(close)
            let buttonWidth = min(108, (width - 32) / CGFloat(max(actions.count, 1)) - 8)
            for (i, action) in actions.enumerated() {
                let button = makeButton(action.title, action: #selector(actionClicked(_:)),
                                        identifier: action.identifier)
                button.tag = i
                button.frame = NSRect(x: 16 + CGFloat(i) * (buttonWidth + 8), y: 10,
                                      width: buttonWidth, height: 26)
                background.addSubview(button)
            }
        }

        if let screen = NSScreen.main {
            let frame = screen.visibleFrame
            tip.setFrameOrigin(NSPoint(x: frame.midX - width / 2,
                                       y: frame.maxY - height - 12))
        }
        tip.orderFrontRegardless()
        panel = tip
    }

    private func makeButton(_ title: String, action: Selector, identifier: String) -> NSButton {
        let button = FeedbackButton(title: title, target: self, action: action)
        button.bezelStyle = .rounded
        button.controlSize = .small
        button.setAccessibilityIdentifier(identifier)
        return button
    }

    @objc private func closeClicked() { dismiss() }

    @objc private func actionClicked(_ sender: NSButton) {
        guard actions.indices.contains(sender.tag) else { return }
        let action = actions[sender.tag].run
        dismiss()
        action()
    }
}

private final class FeedbackButton: NSButton {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}
