import AppKit
import WebKit

// MARK: - 完整面板：内嵌现有 Web 界面（无需切换到浏览器）
final class WebPanel {
    static let shared = WebPanel()
    private var window: NSWindow?
    private var webView: WKWebView?

    // WebPanel 持有窗口，关闭后重新打开时仍复用同一对象。
    static func makeWindow() -> NSWindow {
        let rect = NSRect(x: 0, y: 0, width: 900, height: 680)
        let win = NSWindow(contentRect: rect,
                           styleMask: [.titled, .closable, .miniaturizable,
                                       .resizable],
                           backing: .buffered, defer: false)
        win.title = "AI 听读助手"
        // 完整面板用普通窗口层级：悬浮窗（floating）始终在其之上，
        // 打开完整面板不会把悬浮窗盖住。
        win.level = .normal
        win.isReleasedWhenClosed = false
        return win
    }

    func show() {
        guard ServiceManager.ensureRunning() else {
            PlaybackStatusCenter.shared.showFailure(ServiceManager.previewConnectionError(), actions: [])
            return
        }
        if window == nil {
            let win = Self.makeWindow()
            let rect = win.contentLayoutRect
            let configuration = WKWebViewConfiguration()
            configuration.websiteDataStore = .nonPersistent()
            let web = WKWebView(frame: rect, configuration: configuration)
            win.contentView = web
            win.center()
            window = win
            webView = web
        }
#if !AI_READER_PUBLIC_PREVIEW
        _ = ServiceManager.ensureRunning()
#endif
        webView?.load(URLRequest(url: APIClient.base))
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
}
