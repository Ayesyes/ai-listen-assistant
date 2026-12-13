import AppKit
import ApplicationServices

// MARK: - 选区听读条
//
// 轮询期间只读取焦点元素、AXSelectedTextRange 和 AXBoundsForRange；正文只在
// 用户点击听读条按钮时按原选区读取。这里刻意不访问剪贴板，
// 因而读取失败时也不可能把旧剪贴板内容误当成当前选区。

private final class SelectionBarPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

private final class SelectionBarButton: NSButton {
    // 第一次点击直接执行，即使源应用仍在前台、听读条从不成为 key window。
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

final class SelectionWatcher: NSObject {
    static let enabledPreferenceKey = "selectionWatcherEnabled"
    static let permissionPromptedPreferenceKey = "selectionWatcherPermissionPrompted"

    private static let unavailableMessage = SelectionAccess.hint
    private static let minimumSelectionLength = SelectionAccess.minimum
    private static let pollInterval: TimeInterval = 0.24
    private static let stabilityDelay: TimeInterval = 0.45
    private static let transientFailureGrace: TimeInterval = 0.40

    private let triggerHandler: (String, String, HighlightsSource?) -> Void
    private let unavailableHandler: (String) -> Void
    private let defaults: UserDefaults
    private let ownPID = ProcessInfo.processInfo.processIdentifier

    private enum Anchor {
        case rect(CGRect)       // AppKit 全局坐标（左下角原点）
        case point(NSPoint)     // 最近鼠标位置
    }

    private struct SelectionRef {
        let pid: pid_t
        let element: AXUIElement
        let range: CFRange
    }

    private struct Selection {
        let ref: SelectionRef
        var anchor: Anchor
    }

    private struct Candidate {
        var selection: Selection
        let firstSeen: TimeInterval
        var samples: Int
    }

    private enum ReadResult {
        case selected(SelectionRef)
        case noSelection
        case transientFailure
        case permissionLost
    }

    private var started = false
    private var pollTimer: Timer?
    private var permissionTimer: Timer?
    private var eventMonitors: [Any] = []
    private var workspaceObserver: NSObjectProtocol?
    private var panel: NSPanel?
#if !AI_READER_PUBLIC_PREVIEW
    enum Layout { case generic, recognized, preview }
    private var currentLayout: Layout = .generic
    private var visibleBoundary: AXUIElement?
#endif

    private var candidate: Candidate?
    private var visibleSelection: Selection?
    private var dismissedSelection: SelectionRef?
    private var transientFailureSince: TimeInterval?
    private var lastFrontAppPID: pid_t?

    private var suppressForMouse = false
    private var mouseDragged = false
    private var lastMouseDownAt: TimeInterval = 0
    private var lastMouseLocation: NSPoint?
    private var lastMouseEventAt: TimeInterval = 0

    /// defaults 可注入隔离 suite，便于测试开关和首次授权提示记录。
    init(trigger: @escaping (String, String, HighlightsSource?) -> Void,
         unavailable: @escaping (String) -> Void,
         defaults: UserDefaults = .standard) {
        self.triggerHandler = trigger
        self.unavailableHandler = unavailable
        self.defaults = defaults
        super.init()
        // register 不写入持久化偏好；已有选择不会被覆盖。
#if AI_READER_PUBLIC_PREVIEW
        defaults.register(defaults: [Self.enabledPreferenceKey: false])
#else
        defaults.register(defaults: [Self.enabledPreferenceKey: true])
#endif
    }

    // 保留旧隔离验收程序的双参数形式；生产入口使用带来源的重载。
    convenience init(trigger: @escaping (String, String) -> Void,
                     unavailable: @escaping (String) -> Void,
                     defaults: UserDefaults = .standard) {
        self.init(trigger: { text, mode, _ in trigger(text, mode) },
                  unavailable: unavailable, defaults: defaults)
    }

    deinit {
        if let observer = workspaceObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(observer)
        }
        for monitor in eventMonitors {
            NSEvent.removeMonitor(monitor)
        }
        let timer = pollTimer
        let permissionTimer = self.permissionTimer
        let bar = panel
        if Thread.isMainThread {
            timer?.invalidate()
            permissionTimer?.invalidate()
            bar?.orderOut(nil)
        } else {
            DispatchQueue.main.async {
                timer?.invalidate()
                permissionTimer?.invalidate()
                bar?.orderOut(nil)
            }
        }
    }

    // MARK: - 生命周期与权限

    func start() {
        performOnMain { [weak self] in self?.startOnMain() }
    }

    func stop() {
        performOnMain { [weak self] in
            guard let self = self else { return }
            self.started = false
            self.stopMonitoringOnMain()
            self.resetTransientState()
            self.dismissedSelection = nil
            self.lastFrontAppPID = nil
        }
    }

    func setEnabled(_ enabled: Bool) {
        performOnMain { [weak self] in
            guard let self = self else { return }
            self.defaults.set(enabled, forKey: Self.enabledPreferenceKey)
            guard self.started else { return }
            if enabled {
                // 开关本身不反复弹授权；显式授权走 promptForPermission()。
                self.startMonitoringIfPossibleOnMain()
            } else {
                self.stopMonitoringOnMain()
                self.resetTransientState()
            }
        }
    }

    /// 唯一可随时随地主动请求系统辅助功能授权的入口（start 的首次请求除外）。
    func promptForPermission() {
        performOnMain { [weak self] in
            guard let self = self else { return }
            if !AXIsProcessTrusted() {
                self.defaults.set(true, forKey: Self.permissionPromptedPreferenceKey)
                let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue(): true] as CFDictionary
                _ = AXIsProcessTrustedWithOptions(options)
            }
            self.startMonitoringIfPossibleOnMain()
        }
    }

    private var isEnabled: Bool {
        defaults.bool(forKey: Self.enabledPreferenceKey)
    }

    private func performOnMain(_ work: @escaping () -> Void) {
        if Thread.isMainThread {
            work()
        } else {
            DispatchQueue.main.async(execute: work)
        }
    }

    private func startOnMain() {
        guard !started else { return }
        started = true
        guard isEnabled else { return }

        // 自动请求最多一次；用户拒绝后，后续 start 不再反复打扰。
        if !AXIsProcessTrusted(),
           !defaults.bool(forKey: Self.permissionPromptedPreferenceKey) {
            defaults.set(true, forKey: Self.permissionPromptedPreferenceKey)
            let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue(): true] as CFDictionary
            _ = AXIsProcessTrustedWithOptions(options)
        }
        startMonitoringIfPossibleOnMain()
    }

    private func startMonitoringIfPossibleOnMain() {
        guard started, isEnabled else { return }
        guard AXIsProcessTrusted() else {
            schedulePermissionRetryOnMain()
            return
        }
        permissionTimer?.invalidate()
        permissionTimer = nil
        guard pollTimer == nil else { return }
        lastFrontAppPID = Self.frontmostApplicationPID()
        installEventMonitorsOnMain()

        let center = NSWorkspace.shared.notificationCenter
        workspaceObserver = center.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil, queue: .main
        ) { [weak self] _ in
            guard let self = self, self.started else { return }
            self.resetForApplicationSwitch()
            self.lastFrontAppPID = Self.frontmostApplicationPID()
            self.pollOnMain()
        }

        let timer = Timer(timeInterval: Self.pollInterval, repeats: true) {
            [weak self] _ in self?.pollOnMain()
        }
        timer.tolerance = 0.06
        pollTimer = timer
        RunLoop.main.add(timer, forMode: .common)
        pollOnMain()
    }

    private func schedulePermissionRetryOnMain() {
        guard started, isEnabled, permissionTimer == nil, pollTimer == nil,
              !AXIsProcessTrusted() else { return }
        // 系统授权面板是异步的；每秒只做一次无提示状态检查，授权后立即接管。
        let timer = Timer(timeInterval: 1.0, repeats: true) { [weak self] _ in
            guard let self = self, self.started, self.isEnabled else { return }
            if AXIsProcessTrusted() {
                self.startMonitoringIfPossibleOnMain()
            }
        }
        timer.tolerance = 0.2
        permissionTimer = timer
        RunLoop.main.add(timer, forMode: .common)
    }

    private func stopMonitoringOnMain() {
        pollTimer?.invalidate()
        pollTimer = nil
        permissionTimer?.invalidate()
        permissionTimer = nil
        if let observer = workspaceObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(observer)
            workspaceObserver = nil
        }
        for monitor in eventMonitors {
            NSEvent.removeMonitor(monitor)
        }
        eventMonitors.removeAll()
    }

    private func resetTransientState() {
        candidate = nil
        visibleSelection = nil
        transientFailureSince = nil
        suppressForMouse = false
        mouseDragged = false
        if panel?.isVisible == true { panel?.orderOut(nil) }
    }

    private func resetForApplicationSwitch() {
        // 切走立即收起，不把旧应用的听读条带到新应用上。
        if let current = visibleSelection?.ref ?? candidate?.selection.ref { dismissedSelection = current }
        resetTransientState()
    }

    // MARK: - 鼠标、Esc 与应用切换

    private func installEventMonitorsOnMain() {
        guard eventMonitors.isEmpty else { return }
        let mouseEvents: NSEvent.EventTypeMask = [
            .leftMouseDown, .rightMouseDown, .otherMouseDown,
            .leftMouseUp, .rightMouseUp, .otherMouseUp,
            .leftMouseDragged, .rightMouseDragged, .otherMouseDragged,
        ]

        if let monitor = NSEvent.addGlobalMonitorForEvents(
            matching: mouseEvents,
            handler: { [weak self] event in
                self?.handleOutsideMouseEvent(event)
            }) {
            eventMonitors.append(monitor)
        }

        if let monitor = NSEvent.addLocalMonitorForEvents(
            matching: mouseEvents,
            handler: { [weak self] event in
                guard let self = self else { return event }
                let eventWindowNumber = event.window?.windowNumber
                if eventWindowNumber != nil,
                   eventWindowNumber == self.panel?.windowNumber {
                    // 不能在下按时收起，否则按钮会收不到 mouse-up/action。
                    self.noteMouseLocation()
                } else {
                    self.handleOutsideMouseEvent(event)
                }
                return event
            }) {
            eventMonitors.append(monitor)
        }

        // 全局键盘监视在部分安全输入环境可能不可用；不可用时不申请额外权限，
        // 其余隐藏路径（选区变化、点击别处、切应用）仍然有效。
        if let monitor = NSEvent.addGlobalMonitorForEvents(
            matching: .keyDown,
            handler: { [weak self] event in
                if event.keyCode == 53 { self?.dismissForEscape() }
            }) {
            eventMonitors.append(monitor)
        }
        if let monitor = NSEvent.addLocalMonitorForEvents(
            matching: .keyDown,
            handler: { [weak self] event in
                if event.keyCode == 53 { self?.dismissForEscape() }
                return event
            }) {
            eventMonitors.append(monitor)
        }
    }

    private func handleOutsideMouseEvent(_ event: NSEvent) {
        guard started, isEnabled else { return }
        noteMouseLocation()
        switch event.type {
        case .leftMouseDown, .rightMouseDown, .otherMouseDown:
            suppressForMouse = true
            mouseDragged = false
            lastMouseDownAt = Self.now
            if let current = visibleSelection?.ref ?? candidate?.selection.ref { dismissedSelection = current }
            hidePanel()
        case .leftMouseDragged, .rightMouseDragged, .otherMouseDragged:
            if suppressForMouse { mouseDragged = true }
        case .leftMouseUp, .rightMouseUp, .otherMouseUp:
            finishMouseSuppression()
        default:
            break
        }
    }

    private func finishMouseSuppression() {
        // 拖动结束表示一次主动重选；即使范围恰好相同，也允许再次展示。
        if mouseDragged { dismissedSelection = nil }
        suppressForMouse = false
        mouseDragged = false
        candidate = nil
    }

    private func dismissForEscape() {
        guard started, isEnabled else { return }
        if let current = visibleSelection?.ref ?? candidate?.selection.ref { dismissedSelection = current }
        hidePanel()
        transientFailureSince = nil
    }

    private func noteMouseLocation() {
        lastMouseLocation = NSEvent.mouseLocation
        lastMouseEventAt = Self.now
    }

    private func recentMouseLocation() -> NSPoint {
        if let location = lastMouseLocation,
           Self.now - lastMouseEventAt <= 5.0 {
            return location
        }
        return NSEvent.mouseLocation
    }

    // MARK: - 低频轮询与稳定判定

    private func pollOnMain() {
        guard started else { return }
        guard isEnabled else {
            stopMonitoringOnMain()
            resetTransientState()
            return
        }
        guard AXIsProcessTrusted() else {
            stopMonitoringOnMain()
            resetTransientState()
            startMonitoringIfPossibleOnMain()  // 仅安排无提示的权限恢复检查
            return
        }

        if suppressForMouse {
            // 即使系统漏送 mouse-up，也能在按键实际松开后恢复，且不持续读 AX。
            if NSEvent.pressedMouseButtons == 0,
               Self.now - lastMouseDownAt > 0.08 {
                finishMouseSuppression()
            } else {
                return
            }
        }

        guard let frontPID = Self.frontmostApplicationPID() else {
            handleReadResult(.transientFailure)
            return
        }
        if frontPID != lastFrontAppPID {
            resetForApplicationSwitch()
            lastFrontAppPID = frontPID
        }
        guard frontPID != ownPID else {
            handleReadResult(.noSelection)
            return
        }
        handleReadResult(readSelectionReference(frontPID: frontPID))
    }

    private func handleReadResult(_ result: ReadResult) {
        switch result {
        case .permissionLost:
            stopMonitoringOnMain()
            resetTransientState()
            startMonitoringIfPossibleOnMain()  // 不重新弹窗，只等待权限恢复

        case .transientFailure:
            // 一次 AX cannotComplete/failure 不应造成隐藏—重显闪烁；但稳定期重新计时。
            candidate = nil
            if transientFailureSince == nil { transientFailureSince = Self.now }
            if let since = transientFailureSince,
               Self.now - since >= Self.transientFailureGrace {
                hidePanel()
            }

        case .noSelection:
            transientFailureSince = nil
            dismissedSelection = nil
            hidePanel()

        case .selected(let ref):
            transientFailureSince = nil
            if let dismissed = dismissedSelection {
                if Self.sameSelection(dismissed, ref) {
                    candidate = nil
                    hidePanel()
                    return
                }
                dismissedSelection = nil
            }

            let previous = visibleSelection ?? candidate?.selection
            let observed = makeSelection(ref, previous: previous)

            if let visible = visibleSelection {
                if Self.sameSelection(visible.ref, ref) {
                    // 用户正指向按钮时不要移动窗口；选区滚动后的定位可等鼠标移开。
                    if panel?.frame.contains(NSEvent.mouseLocation) != true {
                        visibleSelection = observed
                        positionPanel(for: observed.anchor)
                    }
                    candidate = nil
                    return
                }
                // 已确认换选区，旧面板立即消失，新选区重新经过稳定期。
                hidePanel()
            }

            if var existing = candidate,
               Self.sameSelection(existing.selection.ref, ref) {
                existing.selection = observed
                existing.samples += 1
                candidate = existing
                if existing.samples >= 2,
                   Self.now - existing.firstSeen >= Self.stabilityDelay {
                    showPanel(for: observed)
                }
            } else {
                candidate = Candidate(selection: observed,
                                      firstSeen: Self.now, samples: 1)
            }
        }
    }

    private func makeSelection(_ ref: SelectionRef,
                               previous: Selection?) -> Selection {
        if let rect = readBounds(for: ref) {
            return Selection(ref: ref, anchor: .rect(rect))
        }
        // 同一选区仅在第一次缺少坐标时取鼠标位置；后续沿用锚点，
        // 否则用户把鼠标移向按钮时，听读条也会跟着移走。
        if let previous, Self.sameSelection(previous.ref, ref) {
            return Selection(ref: ref, anchor: previous.anchor)
        }
        // 没有坐标也必须已有可靠的当前非空 range，才允许走到这里。
        return Selection(ref: ref, anchor: .point(recentMouseLocation()))
    }

    private func readSelectionReference(frontPID: pid_t) -> ReadResult {
        guard frontPID != ownPID else { return .noSelection }
        let systemWide = AXUIElementCreateSystemWide()
        var focusedValue: CFTypeRef?
        let focusedError = AXUIElementCopyAttributeValue(
            systemWide, kAXFocusedUIElementAttribute as CFString, &focusedValue)
        guard focusedError == .success else { return Self.readFailure(focusedError) }
        guard let focusedValue = focusedValue,
              CFGetTypeID(focusedValue) == AXUIElementGetTypeID() else {
            return .noSelection
        }
        let element = focusedValue as! AXUIElement

        var elementPID: pid_t = 0
        let pidError = AXUIElementGetPid(element, &elementPID)
        guard pidError == .success else { return Self.readFailure(pidError) }
        // 防止系统焦点元素短暂滞留时读到后台应用或本应用自己的窗口。
        guard elementPID == frontPID, elementPID != ownPID,
              SelectionAccess.permitted(element, pid: frontPID) else { return .noSelection }

        var rangeValue: CFTypeRef?
        let rangeError = AXUIElementCopyAttributeValue(
            element, kAXSelectedTextRangeAttribute as CFString, &rangeValue)
        guard rangeError == .success else { return Self.readFailure(rangeError) }
        guard let rangeValue = rangeValue,
              CFGetTypeID(rangeValue) == AXValueGetTypeID() else {
            return .noSelection
        }
        let axValue = rangeValue as! AXValue
        guard AXValueGetType(axValue) == .cfRange else { return .noSelection }
        var range = CFRange()
        guard AXValueGetValue(axValue, .cfRange, &range),
              range.location != kCFNotFound,
              range.location >= 0,
              range.length >= Self.minimumSelectionLength else {
            return .noSelection
        }
        return .selected(SelectionRef(pid: frontPID, element: element, range: range))
    }

    private static func readFailure(_ error: AXError) -> ReadResult {
        switch error {
        case .apiDisabled:
            return .permissionLost
        case .cannotComplete, .failure:
            return .transientFailure
        default:
            return .noSelection
        }
    }

    private static func sameSelection(_ lhs: SelectionRef,
                                      _ rhs: SelectionRef) -> Bool {
        lhs.pid == rhs.pid
            && lhs.range.location == rhs.range.location
            && lhs.range.length == rhs.range.length
            && CFEqual(lhs.element, rhs.element)
    }

    // MARK: - AXBoundsForRange（不读取正文）

    private func readBounds(for ref: SelectionRef) -> CGRect? {
        var range = ref.range
        guard let rangeParameter = AXValueCreate(.cfRange, &range) else { return nil }
        var boundsValue: CFTypeRef?
        let error = AXUIElementCopyParameterizedAttributeValue(
            ref.element, kAXBoundsForRangeParameterizedAttribute as CFString,
            rangeParameter, &boundsValue)
        guard error == .success, let value = boundsValue,
              CFGetTypeID(value) == AXValueGetTypeID() else { return nil }
        let axBounds = value as! AXValue
        guard AXValueGetType(axBounds) == .cgRect else { return nil }
        var axRect = CGRect.zero
        guard AXValueGetValue(axBounds, .cgRect, &axRect),
              Self.isFinite(axRect),
              axRect.width >= 0, axRect.height > 0,
              axRect.width < 100_000, axRect.height < 100_000,
              let primaryScreen = NSScreen.screens.first else { return nil }

        // Accessibility 使用主屏左上角原点；AppKit 使用主屏左下角原点。
        let rect = CGRect(x: axRect.minX,
                          y: primaryScreen.frame.maxY - axRect.maxY,
                          width: axRect.width, height: axRect.height)
        let onScreen = NSScreen.screens.contains { screen in
            screen.frame.intersects(rect)
                || screen.frame.contains(NSPoint(x: rect.midX, y: rect.midY))
        }
        return onScreen ? rect : nil
    }

    private static func isFinite(_ rect: CGRect) -> Bool {
        rect.origin.x.isFinite && rect.origin.y.isFinite
            && rect.size.width.isFinite && rect.size.height.isFinite
    }

    // MARK: - 非激活听读条

    private func makePanelIfNeeded() -> NSPanel {
        if let panel = panel { return panel }
#if AI_READER_PUBLIC_PREVIEW
        let size = NSSize(width: 132, height: 42)
#else
        let size = currentLayout == .generic ? NSSize(width: 246, height: 44)
            : NSSize(width: 324, height: 84)
#endif
        let bar = SelectionBarPanel(
            contentRect: NSRect(origin: .zero, size: size),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered, defer: false)
        bar.level = .floating
        bar.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        bar.hidesOnDeactivate = false
        bar.isOpaque = false
        bar.backgroundColor = .clear
        bar.hasShadow = true
        bar.isMovable = false
        bar.isReleasedWhenClosed = false
        bar.animationBehavior = .none
        bar.title = "选区听读条"
        bar.isExcludedFromWindowsMenu = true

        let background = NSVisualEffectView(frame: NSRect(origin: .zero, size: size))
        background.material = .popover
        background.blendingMode = .withinWindow
        background.state = .active
        background.wantsLayer = true
        background.layer?.cornerRadius = 10
        background.layer?.masksToBounds = true

        let selectionButton = SelectionBarButton(
            title: "朗读所选", target: self,
            action: #selector(readSelectionButtonClicked(_:)))
        selectionButton.bezelStyle = .rounded
        selectionButton.font = .systemFont(ofSize: 13, weight: .medium)
        selectionButton.setAccessibilityLabel("朗读所选")
        selectionButton.setAccessibilityIdentifier("selectionWatcher.readSelection")

#if AI_READER_PUBLIC_PREVIEW
        let stack = NSStackView(views: [selectionButton])
        let fullWidthViews = [selectionButton as NSView]
#else
        let toEndButton = SelectionBarButton(
            title: "从这里读到结尾", target: self,
            action: #selector(readToEndButtonClicked(_:)))
        toEndButton.bezelStyle = .rounded
        toEndButton.font = .systemFont(ofSize: 13, weight: .medium)
        toEndButton.setAccessibilityLabel("从这里读到结尾")
        toEndButton.setAccessibilityIdentifier("selectionWatcher.readToEnd")

        let replyHighlights = SelectionBarButton(
            title: "听整条回复重点", target: self,
            action: #selector(readReplyHighlightsClicked(_:)))
        replyHighlights.bezelStyle = .rounded
        replyHighlights.font = .systemFont(ofSize: 13, weight: .semibold)
        replyHighlights.setAccessibilityIdentifier("selectionWatcher.highlightsReply")
        let preview = SelectionBarButton(title: "预览所在回复…", target: self,
            action: #selector(previewReplyClicked(_:)))
        preview.bezelStyle = .rounded
        preview.setAccessibilityIdentifier("selectionWatcher.previewReply")

        let selectedHighlights = SelectionBarButton(
            title: "听所选重点", target: self,
            action: #selector(readSelectedHighlightsClicked(_:)))
        selectedHighlights.bezelStyle = .rounded
        selectedHighlights.font = .systemFont(ofSize: 13, weight: .medium)
        selectedHighlights.setAccessibilityIdentifier("selectionWatcher.highlightsSelection")

        func row(_ buttons: [NSButton]) -> NSStackView {
            let row = NSStackView(views: buttons)
            row.orientation = .horizontal
            row.alignment = .centerY
            row.distribution = .fillEqually
            row.spacing = 8
            row.detachesHiddenViews = true
            return row
        }
        let rows: [NSStackView]
        switch currentLayout {
        case .recognized:
            rows = [row([replyHighlights, selectedHighlights]), row([selectionButton, toEndButton])]
        case .preview:
            rows = [row([selectedHighlights, selectionButton]), row([preview])]
        case .generic:
            rows = [row([selectedHighlights, selectionButton])]
        }
        let stack = NSStackView(views: rows)
        let fullWidthViews = rows
#endif
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.distribution = .fillEqually
        stack.spacing = 4
        stack.translatesAutoresizingMaskIntoConstraints = false
        background.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: background.leadingAnchor, constant: 8),
            stack.trailingAnchor.constraint(equalTo: background.trailingAnchor, constant: -8),
            stack.topAnchor.constraint(equalTo: background.topAnchor, constant: 8),
            stack.bottomAnchor.constraint(equalTo: background.bottomAnchor, constant: -8),
        ] + fullWidthViews.map { $0.widthAnchor.constraint(equalTo: stack.widthAnchor) })
        bar.contentView = background
        panel = bar
        return bar
    }

#if !AI_READER_PUBLIC_PREVIEW
    func layoutButtonTitles(_ layout: Layout) -> [String] {
        currentLayout = layout
        panel = nil
        func labels(_ view: NSView) -> [String] {
            if let button = view as? NSButton { return [button.title] }
            return view.subviews.flatMap(labels)
        }
        return makePanelIfNeeded().contentView.map(labels) ?? []
    }
#endif

    private func showPanel(for selection: Selection) {
#if !AI_READER_PUBLIC_PREVIEW
        let ref = selection.ref
        let known = Self.source(for: ref.pid) != nil
        visibleBoundary = known ? nil : SelectionAccess.boundary(ref.element, pid: ref.pid)
        let layout: Layout = known ? .recognized : (visibleBoundary == nil ? .generic : .preview)
        if layout != currentLayout {
            panel?.orderOut(nil)
            panel = nil
            currentLayout = layout
        }
#endif
        let bar = makePanelIfNeeded()
        visibleSelection = selection
        candidate = nil
        positionPanel(for: selection.anchor)
        if !bar.isVisible {
            // nonactivatingPanel + canBecomeKey/Main=false；不调用 activate，也不自动朗读。
            bar.orderFrontRegardless()
        }
    }

    private func hidePanel() {
#if !AI_READER_PUBLIC_PREVIEW
        visibleBoundary = nil
#endif
        if panel?.isVisible == true { panel?.orderOut(nil) }
        visibleSelection = nil
        candidate = nil
    }

    private func positionPanel(for anchor: Anchor) {
        guard let bar = panel else { return }
        let size = bar.frame.size
        let anchorRect: CGRect
        let isPoint: Bool
        switch anchor {
        case .rect(let rect):
            anchorRect = rect
            isPoint = false
        case .point(let point):
            anchorRect = CGRect(x: point.x, y: point.y, width: 1, height: 1)
            isPoint = true
        }

        let screen = NSScreen.screens.first(where: { $0.frame.intersects(anchorRect) })
            ?? NSScreen.screens.first(where: {
                $0.frame.contains(NSPoint(x: anchorRect.midX, y: anchorRect.midY))
            })
            ?? NSScreen.main
            ?? NSScreen.screens.first
        guard let visibleFrame = screen?.visibleFrame else { return }

        var x = isPoint ? anchorRect.maxX + 14 : anchorRect.maxX - size.width
        var y = anchorRect.minY - size.height - (isPoint ? 14 : 10)
        if y < visibleFrame.minY + 6 {
            y = anchorRect.maxY + (isPoint ? 18 : 10)
        }
        let minX = visibleFrame.minX + 6
        let minY = visibleFrame.minY + 6
        let maxX = max(minX, visibleFrame.maxX - size.width - 6)
        let maxY = max(minY, visibleFrame.maxY - size.height - 6)
        x = min(max(x, minX), maxX)
        y = min(max(y, minY), maxY)
        let origin = NSPoint(x: x, y: y)
        if abs(bar.frame.origin.x - origin.x) > 0.5
            || abs(bar.frame.origin.y - origin.y) > 0.5 {
            bar.setFrameOrigin(origin)
        }
    }

    // MARK: - 点击时才读 AXSelectedText

    @objc private func readSelectionButtonClicked(_ sender: Any?) {
        activateVisibleSelection(mode: "selection")
    }

#if !AI_READER_PUBLIC_PREVIEW
    @objc private func readToEndButtonClicked(_ sender: Any?) {
        activateVisibleSelection(mode: "to_end")
    }

    @objc private func readReplyHighlightsClicked(_ sender: Any?) {
        activateVisibleSelection(mode: "highlights_reply")
    }

    @objc private func previewReplyClicked(_ sender: Any?) {
        activateVisibleSelection(mode: "preview_reply")
    }

    @objc private func readSelectedHighlightsClicked(_ sender: Any?) {
        activateVisibleSelection(mode: "highlights_selection")
    }
#endif

    private static func source(for pid: pid_t) -> HighlightsSource? {
        HighlightsSource(bundleIdentifier: NSRunningApplication(processIdentifier: pid)?.bundleIdentifier)
    }

    private func activateVisibleSelection(mode: String) {
        guard started, isEnabled,
              let expected = visibleSelection,
              panel?.isVisible == true else { return }
        guard AXIsProcessTrusted(),
              let frontPID = Self.frontmostApplicationPID(),
              frontPID == expected.ref.pid,
              frontPID != ownPID else {
            failActivation(expected.ref)
            return
        }

        // 先重新确认当前应用、焦点元素和 range，杜绝把已切换的旧选区交给回调。
        guard case .selected(let current) = readSelectionReference(frontPID: frontPID),
              Self.sameSelection(current, expected.ref) else {
            failActivation(expected.ref)
            return
        }

        guard let text = SelectionAccess.read(current.element, pid: current.pid, expected: current.range) else {
            failActivation(expected.ref)
            return
        }
        let source = Self.source(for: current.pid)
        guard (mode != "highlights_reply" && mode != "to_end") || source != nil else {
            failActivation(expected.ref)
            return
        }
        dismissedSelection = expected.ref
#if !AI_READER_PUBLIC_PREVIEW
        let target = visibleBoundary
#endif
        hidePanel()
#if !AI_READER_PUBLIC_PREVIEW
        if mode == "preview_reply" {
            guard let target, let now = SelectionAccess.boundary(current.element, pid: current.pid),
                  CFEqual(now, target),
                  let body = SelectionAccess.preview(target, pid: current.pid, selection: text),
                  Self.frontmostApplicationPID() == current.pid else {
                unavailableHandler("无法确认整条回复。请重新选中需要的内容，点「听所选重点」。")
                return
            }
            if SelectionAccess.approve(body) { triggerHandler(body, "highlights_imported", nil) }
            return
        }
#endif
        triggerHandler(text, mode, source)
    }

    private func failActivation(_ ref: SelectionRef) {
        dismissedSelection = ref
        hidePanel()
        unavailableHandler(Self.unavailableMessage)
    }

    private static func frontmostApplicationPID() -> pid_t? {
        NSWorkspace.shared.frontmostApplication?.processIdentifier
    }

    private static var now: TimeInterval {
        ProcessInfo.processInfo.systemUptime
    }
}
